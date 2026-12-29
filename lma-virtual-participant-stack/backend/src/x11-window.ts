/**
 * Picking the X11 window to send a key to, from xdotool's output.
 *
 * The Virtual Participant's display runs no window manager, so the window that
 * has the keyboard focus is read with `xdotool getwindowfocus` (a core X11 call)
 * and the browser's windows are listed with `xdotool search --onlyvisible`.
 */

const windowIds = (text: string): string[] =>
    text
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => /^\d+$/.test(line) && Number(line) > 1);

/**
 * The focused window, when it is one of the browser's visible windows; else the
 * browser window listed last (the most recently mapped, which is the dialog when
 * one is open); else ''. `focused` is getwindowfocus's output and `visible`
 * search's, one decimal id per line; a focus of None or PointerRoot (0 or 1) is
 * not a window.
 */
export const chooseDialogWindow = (focused: string, visible: string): string => {
    const browser = windowIds(visible);
    const [focus] = windowIds(focused);
    if (focus && browser.includes(focus)) return focus;
    return browser.length ? browser[browser.length - 1] : '';
};
