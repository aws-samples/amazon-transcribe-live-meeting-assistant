using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using System.Windows.Shell;
using Hardcodet.Wpf.TaskbarNotification;

namespace LMA;

/// <summary>
/// System-tray UI for the LMA Desktop Capture App — mirrors macOS MenuBarApp.swift.
///
/// Tray-only when idle (no taskbar button, no window). Left-click the tray icon →
/// popup panel; right-click → context menu with Quit (kept out of the panel so it
/// can't be confused with Stop). While recording, the tray icon turns red.
///
/// While recording the app also takes a **taskbar button** (the Windows analog of
/// the macOS Dock tile added in the macOS client): a red dot overlay on the icon,
/// a yellow paused wash when paused, thumbnail-toolbar buttons for Pause/Stop, and
/// a JumpList of quick actions. It appears when recording starts and disappears
/// when it stops, so the idle app stays out of the way — but you always have a
/// visible, always-on-screen way to see and stop a live recording even if Windows
/// tucks the tray icon into the ▲ overflow.
///
/// Thin view layer over CaptureController (the same engine the CLI uses). Only
/// launched when the app starts with NO CLI args (see Program.Main).
/// </summary>
public sealed class TrayApp
{
    private readonly CaptureController _controller;
    private TaskbarIcon _tray = null!;
    private Window _flyout = null!;
    private PanelView _panel = null!;
    private Application _app = null!;

    // The recording-time taskbar presence: a normal (titled, minimizable) window
    // that is only ever *shown* while recording, so the taskbar button exists
    // exactly while there's something to show state for.
    private Window _taskbarWindow = null!;
    private TaskbarItemInfo _taskbarInfo = null!;
    private ThumbButtonInfo _thumbPause = null!;
    private ThumbButtonInfo _thumbStop = null!;

    // PanelView is a single instance shared by both windows. WPF allows an element
    // exactly one parent, so it is moved between them rather than duplicated; this
    // is the host that currently owns it.
    private Window? _panelHost;

    // Cached images (frozen, so re-assigning them is cheap).
    private BitmapSource _iconIdleImage = null!;
    private BitmapSource _iconRecordingImage = null!;
    private BitmapSource _overlayRecording = null!;
    private BitmapSource _overlayPaused = null!;
    private BitmapSource _thumbPauseImage = null!;
    private BitmapSource _thumbResumeImage = null!;

    // Last applied taskbar visuals, so the 100 ms level callback doesn't rewrite
    // the shell's overlay/progress state on every audio buffer.
    private bool? _shownStreaming;
    private bool? _shownPaused;

    // Set by Quit so the taskbar window's Closing handler stops intercepting the
    // close (it normally cancels it to keep a recording alive).
    private bool _shuttingDown;

    // Guards the "click the tray icon to close" race: clicking the icon while the
    // flyout is open first fires Deactivated (which hides it), then TrayLeftMouseUp
    // — without this the toggle would immediately reopen it. Set in Deactivated.
    private DateTime _hiddenAt = DateTime.MinValue;

    // Icons: a neutral (idle) and a red (recording) generated GDI+ icon.
    private System.Drawing.Icon _idleIcon = null!;
    private System.Drawing.Icon _recordingIcon = null!;

    // A JumpList verb that launched this process because no instance was running
    // (see Program.Main); applied once the UI is up.
    private readonly string? _pendingCommand;

    // Settings lives in its own window (opened from the panel's gear).
    private SettingsWindow? _settingsWindow;
    /// <summary>
    /// True when Settings was opened from a visible panel, so closing Settings
    /// should bring that panel back instead of leaving nothing on screen.
    /// </summary>
    private bool _restorePanelAfterSettings;

    /// <summary>
    /// Opening width for both panel hosts. Wide enough for the meeting-name row
    /// and the capture-inputs summary without wrapping every label; see the
    /// SizeToContent note where the windows are created.
    /// </summary>
    private const double DefaultPanelWidth = 360;

    // URL carried by the most recent notification, opened if the user clicks it.
    private string? _pendingNotifyUrl;
    // Action carried by the balloon on screen (the auto-stop warning's Keep
    // recording), run if the user clicks it.
    private Action? _pendingNotifyAction;

    // True while a DragMove loop is running, so Deactivated doesn't hide the panel.
    private bool _dragging;

    private TrayApp(Config config, string? pendingCommand)
    {
        _controller = new CaptureController(config);
        _pendingCommand = pendingCommand;
    }

    public static int Run(Config config, string? pendingCommand = null)
    {
        var trayApp = new TrayApp(config, pendingCommand);
        return trayApp.Launch();
    }

    private int Launch()
    {
        // WinExe crashes go to Windows Error Reporting, not a console — log any
        // startup/dispatcher exception to a file next to %TEMP% so failures are
        // diagnosable.
        AppDomain.CurrentDomain.UnhandledException += (_, e) => LogCrash(e.ExceptionObject as Exception);
        _app = new Application { ShutdownMode = ShutdownMode.OnExplicitShutdown };
        _app.DispatcherUnhandledException += (_, e) => { LogCrash(e.Exception); e.Handled = false; };
        _app.Startup += (_, _) =>
        {
            try { Setup(); }
            catch (Exception ex) { LogCrash(ex); throw; }
        };
        return _app.Run();
    }

    private static void LogCrash(Exception? ex)
    {
        try
        {
            var path = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "lma-tray-crash.log");
            System.IO.File.AppendAllText(path, $"[{DateTime.Now:u}] {ex}\n\n");
        }
        catch { }
    }

    private void Setup()
    {
        _idleIcon = IconFactory.Make(recording: false);
        _recordingIcon = IconFactory.Make(recording: true);

        _iconIdleImage = TaskbarImages.AppIcon(recording: false);
        _iconRecordingImage = TaskbarImages.AppIcon(recording: true);
        _overlayRecording = TaskbarImages.RecordingOverlay();
        _overlayPaused = TaskbarImages.PausedOverlay();
        _thumbPauseImage = TaskbarImages.ThumbPause();
        _thumbResumeImage = TaskbarImages.ThumbResume();

        _panel = new PanelView(_controller);
        // The gear opens a dedicated Settings window (see SettingsWindow).
        _panel.OpenSettingsWindow = ShowSettingsWindow;

        // Host the panel in a real borderless Window (NOT a Popup). A standalone
        // WPF Popup never gets an activated top-level HWND, so TextBox/PasswordBox
        // inside it cannot receive keyboard focus — you can click the fields but
        // can't type. A Window gets a proper HWND and activates, so input works.
        _flyout = new Window
        {
            WindowStyle = WindowStyle.None,
            // CanResizeWithGrip (not NoResize): the panel's height varies a lot
            // (consent gate, meters, errors) and a fixed flyout clipped content
            // with no way to get at it. Combined with the panel's ScrollViewer
            // and MaxHeight, content is always reachable — and the user can make
            // the window bigger if they prefer.
            ResizeMode = ResizeMode.CanResizeWithGrip,
            AllowsTransparency = true,
            Background = System.Windows.Media.Brushes.Transparent,
            ShowInTaskbar = false,
            Topmost = true,
            // Height only, for the same reason as the taskbar window below: with
            // WidthAndHeight, WPF measures the wrapping TextBlocks unwrapped and
            // the flyout opens much wider than intended.
            SizeToContent = SizeToContent.Height,
            Width = DefaultPanelWidth,
            ShowActivated = true,
        };
        // Borderless windows have no title bar to drag, which left a clipped or
        // awkwardly-placed panel stuck where it was. Dragging is offered from the
        // panel's HEADER only (dragging from anywhere would start a window move
        // when the user clicks body text), and the deactivate-to-hide behaviour is
        // suppressed for the duration — DragMove runs a modal move loop that can
        // itself raise Deactivated, which would make the panel vanish mid-drag.
        _panel.DragHandle.MouseLeftButtonDown += (_, e) =>
        {
            if (e.ButtonState != System.Windows.Input.MouseButtonState.Pressed) return;
            try
            {
                _dragging = true;
                _flyout.DragMove();
            }
            catch { /* DragMove throws if the button was already released */ }
            finally { _dragging = false; }
        };
        // Close when the user clicks away (flyout behavior). Not while the panel has
        // been handed to the taskbar window — then the flyout owns nothing and any
        // deactivation is somebody else's business.
        _flyout.Deactivated += (_, _) =>
        {
            if (_panelHost != _flyout) return;
            if (_dragging) return; // a window move can deactivate; don't vanish
            _hiddenAt = DateTime.Now;
            _flyout.Hide();
        };

        SetupTaskbarWindow();

        _tray = new TaskbarIcon
        {
            Icon = _idleIcon,
            ToolTipText = AppIdentity.DisplayName,
        };
        _tray.TrayLeftMouseUp += (_, _) => TogglePopup();
        _tray.ContextMenu = BuildContextMenu();

        // Ask Windows to keep our tray icon out of the overflow (▲) flyout so it's
        // always visible — especially the red recording icon. Best-effort. The
        // shell records the icon a moment after it first appears, so re-assert on
        // short delays to catch that first registration.
        TrayIconVisibility.PromoteToTaskbar();
        foreach (var ms in new[] { 3000, 10000 })
        {
            var t = new System.Windows.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(ms) };
            t.Tick += (_, _) => { t.Stop(); TrayIconVisibility.PromoteToTaskbar(); };
            t.Start();
        }

        // Bind state → icon + panel refresh. Marshal engine callbacks onto the UI thread.
        _controller.OnStateChange = s => _app.Dispatcher.Invoke(() =>
        {
            _panel.OnState(s);
            bool streaming = s.Kind == CaptureController.StateKind.Streaming;
            _tray.Icon = streaming ? _recordingIcon : _idleIcon;
            _tray.ToolTipText = streaming
                ? $"{AppIdentity.DisplayName} — {(_controller.IsPaused ? "paused" : "recording")} {_panel.ElapsedText}"
                : AppIdentity.DisplayName;
            // Re-assert promotion when recording starts so the red icon is visible.
            if (streaming) TrayIconVisibility.PromoteToTaskbar();
            SyncTaskbar();
        });
        _controller.OnLevels = (m, k, c, p) => _app.Dispatcher.Invoke(() =>
        {
            _panel.OnLevels(m, k, c, p);
            // Pause/resume can also be driven from the thumbnail toolbar or jump
            // list, so track the mixer's paused flag here rather than only in the
            // panel's click handler. SyncTaskbar() no-ops unless something changed.
            SyncTaskbar();
        });
        _controller.OnLog = msg => _app.Dispatcher.Invoke(() => _panel.OnLog(msg));
        _controller.OnAutoStopWarning = secondsLeft => _app.Dispatcher.Invoke(() => _panel.OnAutoStopWarning(secondsLeft));
        _controller.OnAutoStopped = reason => _app.Dispatcher.Invoke(() => _panel.OnAutoStopped(reason));
        _controller.OnConsentState = state => _app.Dispatcher.Invoke(() => _panel.OnConsentState(state));
        // Surface a video-source fallback (chosen window closed -> whole screen):
        // privacy-relevant, so it gets a notification, not just a log line.
        _controller.OnVideoFallback = msg => _app.Dispatcher.Invoke(() =>
        {
            _panel.OnLog(msg);
            Notifier.Notify("Screen video changed", msg);
        });

        // Route notifications through the tray icon's balloon. Clicking the
        // balloon opens the meeting in LMA when a URL was supplied.
        // Only ONE balloon can be pending at a time and clicks carry no identity,
        // so a later URL-less notification must not clobber a pending "your
        // recording is ready" link (and vice versa). Keep the most recent URL,
        // but never let a URL-less balloon erase one that is still actionable.
        // A balloon's action belongs to that balloon only, so each new balloon
        // replaces it (a later balloon is the one on screen).
        Notifier.Sink = (title, body, url, onClick) =>
        {
            try
            {
                if (!string.IsNullOrEmpty(url)) _pendingNotifyUrl = url;
                _pendingNotifyAction = onClick;
                _tray.ShowBalloonTip(title, body, BalloonIcon.Info);
            }
            catch { /* balloons can be suppressed by policy; never fatal */ }
        };
        Notifier.DismissSink = () =>
        {
            if (_pendingNotifyAction == null) return;   // another balloon replaced it
            _pendingNotifyAction = null;
            try { _tray.HideBalloonTip(); } catch { /* best-effort */ }
        };
        _tray.TrayBalloonTipClicked += (_, _) =>
        {
            var action = _pendingNotifyAction;
            _pendingNotifyAction = null;
            if (action != null) { action(); return; }
            var url = _pendingNotifyUrl;
            _pendingNotifyUrl = null;
            if (!string.IsNullOrEmpty(url)) OpenUrl(url!);
            else ShowControlPanel();
        };
        // A dismissed/expired balloon should not leave its URL or action armed for
        // the next unrelated one.
        _tray.TrayBalloonTipClosed += (_, _) => { _pendingNotifyUrl = null; _pendingNotifyAction = null; };

        _panel.RequestClosePopup = () => { if (_panelHost == _flyout) _flyout.Hide(); };

        // Accept verbs forwarded by a JumpList launch (see TrayIpc / Program.Main).
        TrayIpc.StartServer(cmd => _app.Dispatcher.Invoke(() => HandleCommand(cmd)));
        BuildJumpList();

        // Prefill remembered email.
        _panel.InitFromSettings();
        MovePanelTo(_flyout);

        // Launched by a jump-list verb with no instance running: nothing was
        // recording, so the only sensible verbs are Start (needs a saved session,
        // else the panel explains why) and Open Control Panel. Both land in the
        // panel, which is also the right answer for a cold "Stop".
        if (_pendingCommand != null)
        {
            if (_pendingCommand == TrayIpc.CmdStart) HandleCommand(TrayIpc.CmdStart);
            else ShowPopup();
        }
    }

    // MARK: - Recording-time taskbar presence (Windows analog of the macOS Dock tile)

    /// <summary>
    /// Create the window that owns the taskbar button. It is a normal titled window
    /// (so it has a real HWND and keyboard input works, same reason the flyout is a
    /// Window and not a Popup) and is only ever shown while recording.
    /// </summary>
    private void SetupTaskbarWindow()
    {
        _thumbPause = new ThumbButtonInfo
        {
            ImageSource = _thumbPauseImage,
            Description = "Pause recording",
            DismissWhenClicked = false,
        };
        _thumbPause.Click += (_, _) => TogglePause();

        _thumbStop = new ThumbButtonInfo
        {
            ImageSource = TaskbarImages.ThumbStop(),
            Description = "Stop recording",
            DismissWhenClicked = false,
        };
        _thumbStop.Click += (_, _) => StopRecording();

        _taskbarInfo = new TaskbarItemInfo { Description = AppIdentity.DisplayName };
        _taskbarInfo.ThumbButtonInfos.Add(_thumbPause);
        _taskbarInfo.ThumbButtonInfos.Add(_thumbStop);

        _taskbarWindow = new Window
        {
            Title = AppIdentity.DisplayName,
            Icon = _iconIdleImage,
            // CanResize, not CanMinimize: the panel's height varies with state and
            // a non-resizable window left the user no recourse if it didn't fit.
            ResizeMode = ResizeMode.CanResize,
            // Height only. SizeToContent.WidthAndHeight measured the wrapping
            // TextBlocks at their UNWRAPPED ideal width, so the window opened far
            // wider than intended (the Windows twin of the macOS popover adopting
            // SwiftUI's 505pt ideal width). Fixing the width and auto-sizing the
            // height makes the text wrap as designed.
            SizeToContent = SizeToContent.Height,
            Width = DefaultPanelWidth,
            MinWidth = 320,
            MinHeight = 260,
            WindowStartupLocation = WindowStartupLocation.CenterScreen,
            ShowInTaskbar = true,
            TaskbarItemInfo = _taskbarInfo,
            Background = new SolidColorBrush(Color.FromRgb(0xFA, 0xFA, 0xFA)),
        };

        // Clicking the taskbar button restores the window — that's when it needs the
        // panel. Taking it on restore (rather than up front) keeps the flyout usable
        // for the whole recording, since only one window can own the panel.
        _taskbarWindow.StateChanged += (_, _) =>
        {
            if (_taskbarWindow.WindowState == WindowState.Normal)
            {
                MovePanelTo(_taskbarWindow);
                // Bound the height for THIS window too; otherwise it inherits
                // whatever the last flyout show computed and clips its content.
                _panel.MaxHeight = MaxFlyoutHeight();
                _panel.FocusFirstField();
            }
        };

        // Closing or minimizing the window must NEVER stop the recording — that
        // would make the taskbar's X button a silent "discard my meeting" control.
        // Minimize instead of hide so the taskbar button (and its recording overlay)
        // stays on screen; the tray icon remains the way back in either way.
        _taskbarWindow.Closing += (_, e) =>
        {
            if (_shuttingDown) return;
            e.Cancel = true;
            if (_controller.CurrentState.Kind == CaptureController.StateKind.Streaming)
            {
                _taskbarWindow.WindowState = WindowState.Minimized;
            }
            else
            {
                _taskbarWindow.Hide();
            }
        };
    }

    /// <summary>
    /// Reflect the engine state on the taskbar button: show/hide it, set the icon
    /// overlay (red dot recording, amber pause badge paused), and mirror the same
    /// thing in the progress bar so the state is readable even when the icon is
    /// small — Paused renders yellow, Normal green.
    /// </summary>
    private void SyncTaskbar()
    {
        bool streaming = _controller.CurrentState.Kind == CaptureController.StateKind.Streaming;
        bool paused = streaming && _controller.IsPaused;
        if (_shownStreaming == streaming && _shownPaused == paused) return;
        _shownStreaming = streaming;
        _shownPaused = paused;

        if (streaming)
        {
            _taskbarInfo.Overlay = paused ? _overlayPaused : _overlayRecording;
            // ProgressValue must be non-zero for the wash to render at all; a full
            // bar reads as "a session is running", tinted by ProgressState.
            _taskbarInfo.ProgressValue = 1.0;
            _taskbarInfo.ProgressState = paused ? TaskbarItemProgressState.Paused
                                                : TaskbarItemProgressState.Normal;
            _taskbarInfo.Description = paused
                ? $"{AppIdentity.DisplayName} — Paused {_panel.ElapsedText}"
                : $"{AppIdentity.DisplayName} — Recording {_panel.ElapsedText}";
            _taskbarWindow.Title = _taskbarInfo.Description;
            _taskbarWindow.Icon = _iconRecordingImage;
            _thumbPause.ImageSource = paused ? _thumbResumeImage : _thumbPauseImage;
            _thumbPause.Description = paused ? "Resume recording" : "Pause recording";
            ShowTaskbarButton();
        }
        else
        {
            _taskbarInfo.Overlay = null;
            _taskbarInfo.ProgressState = TaskbarItemProgressState.None;
            _taskbarInfo.ProgressValue = 0;
            _taskbarInfo.Description = AppIdentity.DisplayName;
            _taskbarWindow.Title = AppIdentity.DisplayName;
            _taskbarWindow.Icon = _iconIdleImage;
            HideTaskbarButton();
        }
        BuildJumpList();
    }

    /// <summary>
    /// Give the app a taskbar button. A window only gets one once it's been shown,
    /// so start it minimized: the button (with its recording overlay) appears
    /// without stealing focus from the meeting app the user is actually in.
    /// </summary>
    private void ShowTaskbarButton()
    {
        if (_taskbarWindow.IsVisible) return;
        // Shown minimized and initially empty: the button's appearance comes from
        // Window.Icon + TaskbarItemInfo, not from its content, and the panel stays
        // with the flyout (which may be open right now — the user just clicked
        // Start in it). The panel moves over only when this window is restored.
        _taskbarWindow.WindowState = WindowState.Minimized;
        _taskbarWindow.Show();
    }

    /// <summary>Back to tray-only: no taskbar button when nothing is recording.</summary>
    private void HideTaskbarButton()
    {
        if (!_taskbarWindow.IsVisible) return;
        _taskbarWindow.Hide();
        MovePanelTo(_flyout);
    }

    /// <summary>
    /// Move the shared PanelView between the two host windows. WPF gives an element
    /// exactly one logical parent, so the previous host must release it first — the
    /// same constraint PanelView.Row()/Detach() works around when rebuilding rows.
    /// </summary>
    private void MovePanelTo(Window host)
    {
        if (_panelHost == host) return;
        if (_panelHost != null)
        {
            _panelHost.Content = null;
            // An empty flyout would linger as a stray (transparent, topmost) window,
            // so close it out rather than leave a contentless shell on screen.
            if (_panelHost == _flyout) _flyout.Hide();
        }
        host.Content = _panel;
        _panelHost = host;
        _panel.Refresh();
        // Whenever the panel is shown: the meeting consent settings in force.
        _panel.RefreshConsentSettings();
    }

    /// <summary>
    /// Right-click menu on the taskbar button, matching the macOS Dock menu. A
    /// JumpTask can only relaunch the exe with arguments, so each task passes a verb
    /// that the new process forwards to this instance over a named pipe (TrayIpc).
    /// </summary>
    private void BuildJumpList()
    {
        try
        {
            var exe = Environment.ProcessPath;
            if (string.IsNullOrEmpty(exe)) return;

            bool streaming = _controller.CurrentState.Kind == CaptureController.StateKind.Streaming;
            var list = new JumpList { ShowRecentCategory = false, ShowFrequentCategory = false };

            JumpTask Task(string title, string args, string description) => new()
            {
                Title = title,
                ApplicationPath = exe,
                Arguments = args,
                IconResourcePath = exe,
                Description = description,
                CustomCategory = "Recording",
            };

            if (streaming)
            {
                list.JumpItems.Add(_controller.IsPaused
                    ? Task("Resume Recording", TrayIpc.CmdPause, "Resume the paused recording")
                    : Task("Pause Recording", TrayIpc.CmdPause, "Pause the recording"));
                list.JumpItems.Add(Task("Stop Recording", TrayIpc.CmdStop, "Stop and finalize the recording"));
            }
            else
            {
                list.JumpItems.Add(Task("Start Recording", TrayIpc.CmdStart, "Start capturing this meeting"));
            }
            list.JumpItems.Add(Task("Open Control Panel", TrayIpc.CmdPanel, $"Show the {AppIdentity.DisplayName} controls"));

            JumpList.SetJumpList(_app, list);
            list.Apply();
        }
        catch (Exception ex)
        {
            // The shell rejects jump lists in some contexts (no registered file
            // association, policy). Cosmetic — never let it break the tray.
            LogCrash(ex);
        }
    }

    /// <summary>Handle a verb from the thumbnail buttons, jump list, or a forwarded launch.</summary>
    private void HandleCommand(string cmd)
    {
        switch (cmd)
        {
            case TrayIpc.CmdStart:
                if (_controller.IsAuthenticated &&
                    _controller.CurrentState.Kind != CaptureController.StateKind.Streaming)
                {
                    // The same checks as the panel's Start button — the meeting
                    // consent step, then the first-ever recording disclaimer — so a
                    // JumpList start shows the panel when either needs the user
                    // rather than starting without it.
                    _panel.StartFromCommand(ShowControlPanel);
                }
                else
                {
                    // Not signed in (or already recording) — show the panel so the
                    // user can see why nothing happened.
                    ShowPopup();
                }
                break;
            case TrayIpc.CmdPause: TogglePause(); break;
            case TrayIpc.CmdStop: StopRecording(); break;
            case TrayIpc.CmdPanel: ShowControlPanel(); break;
        }
    }

    private void TogglePause()
    {
        if (_controller.CurrentState.Kind != CaptureController.StateKind.Streaming) return;
        _controller.SetPaused(!_controller.IsPaused);
        _panel.Refresh();
        SyncTaskbar();
    }

    private void StopRecording()
    {
        if (_controller.CurrentState.Kind == CaptureController.StateKind.Streaming) _controller.Stop();
    }

    /// <summary>
    /// Bring up the controls. While recording the taskbar window already exists, so
    /// restore that (keeping the taskbar button); otherwise use the tray flyout.
    ///
    /// Also the "show me the app" entry point for a second launch (Start Menu, a
    /// pinned taskbar shortcut, double-clicked exe): rather than starting a duplicate
    /// tray icon, that process forwards Open-Control-Panel here and exits, so
    /// clicking the app again does what the user expects — the UI appears.
    /// </summary>
    /// <summary>
    /// Show (or re-focus) the Settings window. The settings controls are owned by
    /// PanelView and re-parented into this window, so there is one implementation
    /// of each setting; the window is rebuilt if it was closed.
    ///
    /// Opening Settings from the tray flyout DISMISSES that flyout: it hides on
    /// Deactivated, which is exactly what happens when the settings window takes
    /// focus. That left the user with nothing to come back to after closing
    /// Settings, so remember that the flyout was the opener and bring the panel
    /// back on close. Mirrors the macOS windowWillClose handling.
    /// </summary>
    private void ShowSettingsWindow()
    {
        // Capture BEFORE the settings window opens and steals focus.
        _restorePanelAfterSettings = _flyout.IsVisible || _taskbarWindow.IsVisible;
        if (_settingsWindow != null)
        {
            if (_settingsWindow.WindowState == WindowState.Minimized)
                _settingsWindow.WindowState = WindowState.Normal;
            _settingsWindow.Activate();
            ForceForeground(_settingsWindow);
            return;
        }
        var w = new SettingsWindow(_panel.BuildSettingsContent());
        w.Closed += (_, _) =>
        {
            _settingsWindow = null;
            if (!_restorePanelAfterSettings) return;
            _restorePanelAfterSettings = false;
            // Shows the taskbar window if one is up (recording), else the tray
            // flyout — and refreshes the panel, so the capture-inputs summary
            // picks up any mic/video-source change made in Settings.
            ShowControlPanel();
        };
        _settingsWindow = w;
        w.Show();
        w.Activate();
        ForceForeground(w);
    }

    private static void OpenUrl(string url)
    {
        try
        {
            System.Diagnostics.Process.Start(
                new System.Diagnostics.ProcessStartInfo(url) { UseShellExecute = true });
        }
        catch { /* no browser / blocked — nothing useful to do */ }
    }

    private void ShowControlPanel()
    {
        if (_taskbarWindow.IsVisible)
        {
            // MovePanelTo already repaints, so state changed since this window
            // last held the panel (e.g. a mic/video-source edit in Settings) is
            // picked up here.
            MovePanelTo(_taskbarWindow);
            _taskbarWindow.WindowState = WindowState.Normal;
            _taskbarWindow.Activate();
            ForceForeground(_taskbarWindow);
            _panel.FocusFirstField();
        }
        else
        {
            ShowPopup();
        }
    }

    /// <summary>
    /// Nudge a window to the actual foreground. Window.Activate() is a no-op when
    /// another process owns the foreground, which is exactly the case when a relaunch
    /// forwards Open-Control-Panel to us — so ask Win32 directly. The relaying process
    /// calls AllowSetForegroundWindow first (see TrayIpc.TrySend), which is what makes
    /// this permitted rather than a silent taskbar flash.
    /// </summary>
    private static void ForceForeground(Window w)
    {
        try
        {
            var hwnd = new System.Windows.Interop.WindowInteropHelper(w).Handle;
            if (hwnd != IntPtr.Zero) SetForegroundWindow(hwnd);
        }
        catch { /* cosmetic */ }
    }

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr hWnd);

    private ContextMenu BuildContextMenu()
    {
        var menu = new ContextMenu();
        var open = new MenuItem { Header = $"Open {AppIdentity.DisplayName}" };
        open.Click += (_, _) => ShowControlPanel();
        var quit = new MenuItem { Header = $"Quit {AppIdentity.DisplayName}" };
        quit.Click += (_, _) =>
        {
            // Stop cleanly if streaming, then shut down.
            if (_controller.CurrentState.Kind == CaptureController.StateKind.Streaming) _controller.Stop();
            _shuttingDown = true;   // let the taskbar window actually close
            try { _flyout.Close(); } catch { }
            try { _taskbarWindow.Close(); } catch { }
            _tray.Dispose();
            _app.Shutdown();
        };
        menu.Items.Add(open);
        menu.Items.Add(new Separator());
        menu.Items.Add(quit);
        return menu;
    }

    private void TogglePopup()
    {
        // If we just hid it via Deactivated (from this same click on the tray
        // icon), don't immediately reopen — treat it as a close.
        if ((DateTime.Now - _hiddenAt).TotalMilliseconds < 250) return;
        if (_flyout.IsVisible && _panelHost == _flyout) _flyout.Hide();
        else ShowPopup();
    }

    private void ShowPopup()
    {
        MovePanelTo(_flyout);
        // Bound the height to the screen's work area so tall content scrolls
        // inside the panel rather than running off the screen.
        _panel.MaxHeight = MaxFlyoutHeight();
        _panel.Refresh();
        // Show first so SizeToContent has measured the window, then position it
        // near the tray, clamped to the working area of the screen the tray is on.
        _flyout.Show();

        double dpiScale = GetDpiScale();
        // Use the screen under the cursor (that's where the tray icon just got
        // clicked) rather than always the primary — otherwise the panel jumps to
        // another monitor, or is positioned off-screen entirely.
        var screen = ScreenUnderCursor();
        var wa = screen.WorkingArea;
        // The working area does NOT start at (0,0) when the taskbar is on the
        // top/left edge, or on secondary monitors with negative coordinates. All
        // four edges must come from the work area, or the window lands under the
        // taskbar / off the top of the screen and can't be moved back.
        double waLeftDip = wa.Left / dpiScale;
        double waTopDip = wa.Top / dpiScale;
        double waRightDip = wa.Right / dpiScale;
        double waBottomDip = wa.Bottom / dpiScale;

        double w = _flyout.ActualWidth > 0 ? _flyout.ActualWidth : DefaultPanelWidth;
        double h = _flyout.ActualHeight > 0 ? _flyout.ActualHeight : 420;

        // Anchor near the notification area with a small margin, then clamp to
        // the work area on BOTH axes so no edge is ever off-screen. Clamping the
        // lower bound to the work-area origin (not 0) is what keeps the title/top
        // of the panel reachable when the taskbar is at the top of the screen.
        _flyout.Left = Math.Max(waLeftDip, waRightDip - w - 12);
        _flyout.Top = Math.Max(waTopDip, waBottomDip - h - 12);

        _flyout.Activate();
        ForceForeground(_flyout);
        _panel.FocusFirstField();
    }

    /// <summary>
    /// The screen containing the mouse cursor — i.e. the one whose tray icon was
    /// just clicked. Falls back to the primary screen.
    /// </summary>
    /// <summary>
    /// DPI scale without an instance (used by the static work-area helper).
    /// Falls back to 1.0, which is correct for 100% displays.
    /// </summary>
    private static double GetDpiScaleStatic()
    {
        try
        {
            var w = System.Windows.Application.Current?.Windows;
            if (w != null)
            {
                foreach (Window candidate in w)
                {
                    if (System.Windows.PresentationSource.FromVisual(candidate) != null)
                    {
                        return VisualTreeHelper.GetDpi(candidate).DpiScaleX;
                    }
                }
            }
        }
        catch { /* fall through */ }
        return 1.0;
    }

    private static System.Windows.Forms.Screen ScreenUnderCursor()
    {
        try
        {
            return System.Windows.Forms.Screen.FromPoint(System.Windows.Forms.Cursor.Position);
        }
        catch
        {
            return System.Windows.Forms.Screen.PrimaryScreen
                   ?? System.Windows.Forms.Screen.AllScreens[0];
        }
    }

    /// <summary>
    /// Largest height the flyout may occupy on the screen it is being shown on,
    /// so tall content scrolls inside the window instead of overflowing the
    /// screen (the panel's ScrollViewer honours this via MaxHeight).
    /// </summary>
    private static double MaxFlyoutHeight()
    {
        try
        {
            var wa = ScreenUnderCursor().WorkingArea;
            return Math.Max(320, (wa.Height / GetDpiScaleStatic()) - 40);
        }
        catch
        {
            return 720;
        }
    }

    /// <summary>
    /// DPI scale of the flyout's screen. The previous implementation looked at
    /// Application.Current.MainWindow — never set here (ShutdownMode is
    /// OnExplicitShutdown) — so it allocated a throwaway Window, got null from
    /// FromVisual, and ALWAYS returned 1.0, mis-positioning the panel on every
    /// non-100% display. VisualTreeHelper.GetDpi works off a real visual.
    /// </summary>
    private double GetDpiScale()
    {
        try
        {
            if (_flyout != null && System.Windows.PresentationSource.FromVisual(_flyout) != null)
            {
                return VisualTreeHelper.GetDpi(_flyout).DpiScaleX;
            }
        }
        catch { /* fall through to the neutral default */ }
        return 1.0;
    }
}

/// <summary>
/// Generates simple tray icons at runtime via GDI+ (no image assets needed).
/// Idle = neutral gray disc with a white waveform; recording = red disc with a
/// white dot — mirrors the macOS menu-bar icon turning red while recording.
/// </summary>
internal static class IconFactory
{
    public static System.Drawing.Icon Make(bool recording)
    {
        const int size = 32;
        using var bmp = new System.Drawing.Bitmap(size, size);
        using (var g = System.Drawing.Graphics.FromImage(bmp))
        {
            g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
            g.Clear(System.Drawing.Color.Transparent);
            Draw(g, size, recording);
        }
        // Bitmap → HICON → managed Icon (cloned so we can free the GDI handle).
        var hicon = bmp.GetHicon();
        using var tmp = System.Drawing.Icon.FromHandle(hicon);
        return (System.Drawing.Icon)tmp.Clone();
    }

    /// <summary>
    /// Draw the LMA glyph into an existing surface at an arbitrary size. Shared by
    /// the tray icon and the taskbar-button image (TaskbarImages) so the two can't
    /// drift apart; tools/make-icon-images.ps1 reproduces the same geometry for the
    /// docs screenshot. Coordinates are authored for 32px and scaled from there.
    /// </summary>
    public static void Draw(System.Drawing.Graphics g, int size, bool recording)
    {
        float k = size / 32f;
        var bg = recording ? System.Drawing.Color.FromArgb(0xD4, 0x2A, 0x2A)
                           : System.Drawing.Color.FromArgb(0x53, 0x5B, 0x66);
        using var bgBrush = new System.Drawing.SolidBrush(bg);
        g.FillEllipse(bgBrush, 1 * k, 1 * k, (size - 2 * k), (size - 2 * k));
        using var fg = new System.Drawing.SolidBrush(System.Drawing.Color.White);
        if (recording)
        {
            g.FillEllipse(fg, size / 2f - 6 * k, size / 2f - 6 * k, 12 * k, 12 * k);
        }
        else
        {
            int[] heights = { 6, 12, 9, 14, 7 };
            float x = 7 * k;
            foreach (var h in heights)
            {
                g.FillRectangle(fg, x, (size - h * k) / 2f, 3 * k, h * k);
                x += 4.5f * k;
            }
        }
    }
}

/// <summary>
/// Best-effort control over whether our tray icon sits on the taskbar (always
/// visible) versus tucked into the overflow (▲) flyout.
///
/// Windows 11 hides newly-seen tray icons in the overflow by default. It records
/// each icon's placement under HKCU\Control Panel\NotifyIconSettings\{hash}, keyed
/// by the icon's ExecutablePath, with an IsPromoted DWORD (1 = shown on the
/// taskbar). We set IsPromoted=1 for our executable so the icon — especially the
/// red recording icon — stays visible. This is undocumented and version-specific,
/// so it's wrapped in try/catch; if it fails, the user can still drag the icon out
/// of the overflow or toggle it in Settings ▸ Personalization ▸ Taskbar.
/// </summary>
internal static class TrayIconVisibility
{
    public static void PromoteToTaskbar()
    {
        try
        {
            var exe = Environment.ProcessPath;
            if (string.IsNullOrEmpty(exe)) return;
            using var root = Microsoft.Win32.Registry.CurrentUser.OpenSubKey(
                @"Control Panel\NotifyIconSettings", writable: true);
            if (root == null) return;

            bool matchedExisting = false;
            foreach (var subName in root.GetSubKeyNames())
            {
                using var sub = root.OpenSubKey(subName, writable: true);
                var path = sub?.GetValue("ExecutablePath") as string;
                if (path != null && string.Equals(path, exe, StringComparison.OrdinalIgnoreCase))
                {
                    sub!.SetValue("IsPromoted", 1, Microsoft.Win32.RegistryValueKind.DWord);
                    matchedExisting = true;
                }
            }

            // If Windows hasn't recorded our icon yet (first run before the shell
            // registers it), seed an entry so the first placement is "promoted".
            if (!matchedExisting)
            {
                // Key name is a shell-computed hash we can't reproduce reliably;
                // seeding a guessable name won't be picked up, so we skip creating
                // one and rely on the re-assert on the next launch/record. This
                // keeps the call side-effect-free when there's nothing to update.
            }
        }
        catch
        {
            // Undocumented/opportunistic — never let it break the tray.
        }
    }
}
