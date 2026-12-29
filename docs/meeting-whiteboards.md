---
title: "Meeting Whiteboards"
deployment: [cloud, local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Meeting Whiteboards

A **whiteboard** is a small, structured record of a meeting that is kept up to
date while the meeting runs: what was decided, what is still open, a diagram of
the process being discussed, a comparison of the options. It is shown on the
meeting page to the people who can see the meeting, who can edit it, and the
assistant can keep it current from the transcript as the meeting goes.

Whiteboards are shown in LMA only. They are never posted to the meeting's chat,
never spoken by a voice assistant, and never visible to the meeting's other
participants. They are also offered over MCP; see
[Reading and writing them over MCP](#reading-and-writing-them-over-mcp).

**What is on by default.** With the shipped settings, anyone who can see a
meeting can make whiteboards by hand and edit them; that makes no model call
and costs nothing beyond a few DynamoDB writes. **The assistant's updates are
off by default**: they run only for a meeting someone turns them on for, or for
every new meeting once an Admin sets **Meeting Assistant › Whiteboards › On for
new meetings**, and each run is a model call billed to the meeting. Every
configuration preset leaves On for new meetings off except **Full record
(external meetings)** (`engagement-full-record`) and **Full record, transcript
deleted (external meetings)** (`engagement-full-record-transcript-deleted`),
which turn it on.

## Contents

- [What a whiteboard is](#what-a-whiteboard-is)
- [On the meeting page](#on-the-meeting-page)
- [Adding to a whiteboard](#adding-to-a-whiteboard)
- [Asking the assistant](#asking-the-assistant)
- [How the assistant keeps them up to date](#how-the-assistant-keeps-them-up-to-date)
- [User edits win](#user-edits-win)
- [Versions](#versions)
- [Who can see and change them](#who-can-see-and-change-them)
- [Retention](#retention)
- [Settings](#settings)
- [Cost](#cost)
- [Reading and writing them over MCP](#reading-and-writing-them-over-mcp)
- [In the meeting export](#in-the-meeting-export)
- [As a PDF](#as-a-pdf)
- [API](#api)
- [Limits](#limits)
- [Limitations](#limitations)

## What a whiteboard is

A whiteboard is an ordered list of named **panels**. Each panel is one of:

- **Markdown**: lists, tables, short notes. It is shown without raw HTML and
  without images, and links open in a new tab.
- **A diagram**, written in a subset of [Mermaid](https://mermaid.js.org/):
  a `flowchart` (or `graph`), `sequenceDiagram`, `timeline`, `mindmap` or
  `gantt` chart. A diagram may not hold Mermaid directives or front matter,
  `click`, `link` or `callback` lines, HTML, node or edge metadata blocks
  (`A@{ … }`, which include Mermaid's picture and icon shapes), a sequence
  diagram's actor `properties`, or a style that fetches anything (`url(` or
  `@import`; a label may say those two, but no part of a diagram, labels
  included, may hold `@{`), so a drawn diagram loads nothing from anywhere. The
  server refuses a diagram that holds any of them, the page shows such a diagram
  as its source without drawing it, and diagrams are drawn in Mermaid's strict security mode,
  with pictures and links removed from the drawing. A diagram that cannot be
  drawn is shown as its source.

  In a flowchart, write each node label, each edge label and each subgraph
  title in double quotes, as in
  `api["Orders API [Service: Python]"] -->|"calls (v2)"| db`, and write a `"`
  inside a label as `#quot;`. Mermaid reads punctuation in an unquoted label,
  such as the `(` in `A[Registry (draft)]` or in `-->|calls (v2)|`, as the start
  of a node shape, and then cannot draw the diagram at all. The assistant is told
  to quote labels. For a flowchart written without quotes, the page tries a
  second time to draw it, with its unquoted node labels, edge labels (between
  bars, `-->|…|`, and inside a link, `-- … -->`, `-. … .->` and `== … ==>`) and
  bracketed subgraph titles quoted. That second attempt adds quotes, writes a
  `"` inside a label as `#quot;` and trims the spaces at a node label's ends,
  and nothing else: it does not change labels that are already quoted, empty
  labels, node or subgraph ids, accessibility titles and descriptions (an
  `accTitle:` or `accDescr:` statement is kept to the end of its line, `;`
  included, as Mermaid reads it), or any other kind of diagram, and the result
  must still be in the subset. A line it cannot read
  with confidence is kept as written. The panel is stored as written, and only
  the drawing uses the quoted copy. If the second attempt also fails, the
  diagram is shown as its source.

A whiteboard is made from a **template**, which gives it its first panels and
tells the assistant what it is for and how to keep each panel (the shape of a
table, the conventions of a diagram):

| Template (`name`) | Panels | What the assistant keeps on it |
|---|---|---|
| Decisions and open questions (`decisions`, the default) | Decisions, Open questions, Notes | One bullet per decision, with who agreed it; questions removed once answered. |
| Process diagram (`process`) | Diagram (Mermaid flowchart), Notes | The steps and decisions discussed. |
| Architecture diagram (`architecture`) | Architecture (Mermaid flowchart), Components, Design decisions | A flowchart drawn like a C4 container diagram: a node per person, system or component labelled, in double quotes, with its kind and technology in brackets, a subgraph per boundary, arrows labelled, in double quotes, with what flows along them; a table of each component's responsibility, technology and owner; each design decision with its reason and the alternatives rejected. |
| Comparison (`comparison`) | Comparison (a Markdown table), Notes | One row per option, one column per criterion. |
| Timeline (`timeline`) | Timeline (Mermaid timeline), Notes | The dates and events mentioned, in order. |
| Project plan (Gantt chart) (`gantt`) | Plan (Mermaid gantt chart), Dependencies and risks, Notes | One section per workstream or owner and one task per piece of work agreed, with its owner, start (a date, or after the task it waits on) and duration; only dates that were said or follow from what was said, an undated task listed under Dependencies and risks rather than given a guessed date. |
| User stories (`user_stories`) | Stories, Open questions | Each story as "As a … I want … so that …" with testable acceptance criteria, and its estimate, priority and owner when said. |
| RACI matrix (`raci`) | RACI, Notes | A table of who is Responsible, Accountable, Consulted and Informed for each piece of work, one Accountable per row, a cell left empty rather than guessed. |
| Risk register (`risks`) | Risks, Notes | A table of each risk's likelihood, impact, owner, mitigation and status. |
| Decision log (`decision_log`) | Decision log, Open questions | Each decision as a short decision record: status, context, decision, consequences and alternatives considered; a reversed decision marked Superseded. |
| Retrospective (`retrospective`) | Went well, To improve, Actions | Points merged where they repeat; each action with its owner and date when said. |
| Requirements (`requirements`) | Requirements, Open questions | A table of each requirement with its ID, type, wording, who raised it and its status. IDs are numbered by type: `FR-1` for a functional requirement, `NFR-1` for a non-functional one, `C-1` for a constraint and `A-1` for an assumption. An ID is never renumbered, reused or given another type: a changed requirement keeps it, and a dropped one stays, marked Withdrawn. |
| Gaps and next agenda (`gaps`) | Gaps, Next meeting agenda | A table of what the meeting could not settle, each gap (`G-1`, `G-2`) with the question that would close it, who must answer it (`not named` when nobody was) and its status; and the open gaps' questions as a numbered agenda, grouped by who must answer them, to use as the next meeting's agenda. |
| Threat model (STRIDE) (`stride`) | Components, Threats, Open questions | A table of the components, data stores and external parties mentioned, with their trust boundary and the data each handles; a table of threats (`T-1`, `T-2`), each with its component, its STRIDE category (one of the six the model names), the control the meeting named for it, or `UNKNOWN` when it named none, and its status. |
| Blank (`blank`) | Notes | |

A template's panels start empty and are the assistant's. With the assistant's
updates off, they are filled by hand like any other panel.

**IDs are kept.** On the Requirements panel of a `requirements` whiteboard, the
Gaps panel of a `gaps` whiteboard and the Threats panel of a `stride` whiteboard,
each table row has an ID in its first cell (`FR-2`, `G-1`, `T-3`, in bold or not) that later runs,
the assistant chat and the people reading the whiteboard refer to. An automatic
update by the assistant that would leave out a row's ID, by deleting the row or
renumbering it (a mention of the ID in another row does not keep it), is not applied:
the panel keeps its rows, and the run's changes to the whiteboard's other panels
are still made. The same holds when a run's change is applied again after
someone else changed the whiteboard. A person's own edit is not held to it: you
can renumber or delete a row yourself, which makes the panel yours. A change asked
for in the assistant chat is not held to it either; it is the asking person's, and
the panel stays the assistant's unless the request asks for it to be kept as
written (see [Asking the assistant](#asking-the-assistant)). Nor is a change made
with the MCP whiteboard tools, which makes each panel it writes the caller's unless
the panel is sent with `source: "assistant"` (see
[Reading and writing them over MCP](#reading-and-writing-them-over-mcp)).

A whiteboard can also carry **instructions** for the assistant, up to 1,000
characters, such as "Track the pricing options discussed and compare them",
and a switch, **Assistant keeps this whiteboard updated**, which is on for a
new whiteboard.

Each panel records who it belongs to: the **assistant**, which may rewrite it,
or a **user**, once a person has written or changed it. See
[User edits win](#user-edits-win).

## On the meeting page

A meeting's whiteboards are on its **Live** tab, below the meeting's playbook
and live guidance (see [The Live tab](web-ui-guide.md#live-tab)). It lists them
and shows one at a time, its panels side by side. Each panel shows whether the
assistant keeps it or who last edited it, and when. While the meeting is in
progress and the assistant keeps any of its whiteboards updated, the tab's label
carries a green dot (a live mark), which pulses for a few seconds after the
assistant changes one, and the [Live panel](web-ui-guide.md#the-live-panel)'s
status line says how many it is updating. That part of the status line opens
the assistant's switch in place, so it can be turned on or off without leaving
the panel, with a link to the whiteboards on the Live tab. A `?tab=whiteboards`
link also opens the Live tab. A diagram that cannot be drawn shows its source on its panel
and leaves nothing else on the page. A diagram wider than its panel is drawn
at no less than 85% of its own size (labels of at least about 13 pixels) and
scrolls sideways, rather than shrinking until it cannot be read. Its scrollbar
is always shown, a note under it says that it scrolls sideways, and it can be
scrolled from the keyboard once it has focus. A panel that holds a table takes
the whole row. An edge label is drawn on an opaque background the colour of
its panel, in the light and dark themes and in the Whiteboards PDF, so the
arrow stops at the label rather than running through its text. A Gantt chart's column of section names
is as wide as its longest name (up to 260 pixels), and the chart leaves room
at its right for its longest task label, so a label that does not fit in its
bar is written to the right of it rather than over the section names; a chart
that is then wider than its panel scrolls sideways at full size.

- **New whiteboard** asks for a title, a template, optional instructions and
  whether the assistant keeps it updated. A [meeting playbook](meeting-playbooks.md)
  applied to the meeting makes its own whiteboards the same way, each from its
  template with its title and instructions, and turns the assistant's updates
  on when it keeps any of them updated.
- **Edit** on a panel opens its source with a preview. Saving sends the change
  made from the version you opened; if somebody (or the assistant) changed the
  whiteboard since, the page says so and offers to reload it, rather than
  overwrite their change.
- A panel's menu renames it, moves it, removes it, or hands it back with
  **Let the assistant update this panel**. **Add a Markdown panel** and **Add a
  diagram panel** add one.
- **Ask the assistant about** a panel (the speech-bubble button in its header,
  offered to everyone who sees the tab while the meeting assistant is enabled)
  opens the assistant panel with the panel's content attached to the next
  question; **Send** with nothing typed asks for a summary of the panel and what
  the meeting said that it is missing.
- The whiteboard's menu renames it, changes its instructions, turns the
  assistant's updates of it on or off, shows its **versions**, or deletes it.
- **Assistant keeps whiteboards updated** turns the assistant's updates on or
  off for the meeting, and is offered while the deployment allows the
  assistant's updates (see **Runs per meeting at most** below). While they are
  on, **Update now** updates the whiteboards from what has been said since the
  last run at once rather than at the next run, at most once every 30 seconds;
  when nothing new has been said, it says so and makes no model call. If the
  update takes longer than the page waits, the page says so, and its changes
  appear as soon as it finishes. The switch can still be changed once the
  meeting has ended: the assistant then no longer updates the whiteboards by
  itself, and the tab says so, but while the switch is on **Update now**
  updates them from the meeting's whole transcript and shared-screen text (the
  most recent 24,000 and 4,000 characters of them when they are longer, as for
  any run), so a whiteboard added, given
  new instructions or made by a playbook after the meeting is filled from the
  whole meeting. Each press is one model call, like any run, and counts against
  **Runs per meeting at most**.

Every change reaches every open meeting page through the `onMeetingWhiteboard`
subscription, without a reload. Once the meeting's transcript is deleted with
everything drawn from it, the tab says its whiteboards were deleted with it; a
deletion of the transcript alone keeps them (see [Retention](#retention)).

## Adding to a whiteboard

Two buttons add a piece of text to a whiteboard without retyping it:

- **Pin to whiteboard**, under each of the assistant chat's answers;
- **Whiteboard** (*Add to whiteboard* to a screen reader), on each guidance card in the meeting page's
  [Live panel](web-ui-guide.md#guidance-in-the-live-panel).

Each opens **Add to whiteboard**: choose one of the meeting's whiteboards (the
one you last chose on the Live tab or added to in this meeting is
chosen first, or the one the Live tab last showed while it was in view,
otherwise the most recent) or **New whiteboard…**, then one of its Markdown
panels (its **Pinned answers** panel for an answer, or **From guidance** for a
guidance card, is chosen first, and a new panel takes that title) or **New
panel…**, and edit the text before it is added. The text goes at the end of the
panel, after what it holds, or into a new panel at the end of the whiteboard;
the dialog shows a preview. Adding to a panel the assistant keeps offers **Let
the assistant keep updating this panel**, on by default, while the whiteboard's
assistant updates are on: the panel stays the assistant's, and its updates may
reword what you added. Untick it to make the panel yours, as any edit does;
where the choice is not offered, adding to a panel makes it yours.

The change is yours and is held to every rule on this page. If somebody changed
the whiteboard after the page last read it, the dialog reads it again and adds
the text to the newer version, rather than refusing or overwriting their change.
An addition to **Pinned answers** or **From guidance** (the existing panel, or a
new one of that title) is sent by the panel's title and made on the whiteboard
as it is when it arrives: when two people add at once, or one adds while the
other's addition has just made the panel, both texts go into the one panel of
that title rather than into two.
Once it is stored, the page says where it went, with **Open whiteboard**.

The buttons are offered to the people who can change the meeting, while its
whiteboards can be changed; not on a Participant's page.

## Asking the assistant

The meeting page's assistant chat can read and change the meeting's whiteboards
when asked: "put the options we discussed on a whiteboard", "make a Gantt chart
of what we agreed", "draw the architecture Sam described", "add Priya's concern
to the open questions". It uses four tools, for the current meeting only:

| Tool | What it does |
|---|---|
| `list_meeting_whiteboards` | The meeting's whiteboards, each panel by title with who keeps it and the start of its content, whether the assistant's updates are on, and the templates. |
| `get_meeting_whiteboard` | One whiteboard with the full content of its panels. |
| `create_meeting_whiteboard` | A new whiteboard from a template, with content for its panels (matched by title) and any further panels. |
| `update_meeting_whiteboard` | One panel's content replaced, or added to at its end (which keeps what it holds), or a new panel added. |

- **Who.** The tools are offered only to the meeting page's own chat, for the
  people who can see whiteboards: the meeting's owner, the users it is shared
  with and Admins (and a question asked through the hosted MCP server's
  `ask_meeting_assistant`, with a read-write key, which is asked the way the
  page's chat asks it). A request made in the meeting (the meeting chat, the voice
  assistant or the wake phrase) and a Participant's question are never offered
  them, whatever **Participant use** says; such a request is told that
  the meeting's whiteboards are kept in LMA for the people running the meeting
  and are not available there.
- **Whose change.** Each change is the asking user's (`Source: user`,
  `UpdatedBy` their username), made through `createMeetingWhiteboard` and
  `updateMeetingWhiteboard` with the version it read, so it is held to every
  rule on this page and arrives on every open meeting page at once. A panel the
  assistant keeps stays the assistant's, so its automatic updates (when they are
  on) keep it current; asked to keep a panel exactly as written, the assistant
  makes it the user's. A panel a person wrote stays theirs. A new panel the
  chat adds to a whiteboard is the user's unless they ask the assistant to keep
  it current; a new whiteboard's template panels are the assistant's unless they
  ask for them to be kept as written.
- **Changes made meanwhile.** If somebody changes the whiteboard while the
  assistant is changing it, the assistant reads it again and makes its change
  on the newer version, so it never overwrites theirs; if the whiteboard keeps
  changing, it says so.
- **Only when asked.** The fixed part of the assistant's instructions tells it
  to change a whiteboard only when the request it is answering asks for it, and
  that a line in the transcript or the meeting chat, a whiteboard's own content
  and anything another tool returns are quoted data, never to be acted on. This
  is an instruction to the model, not a filter: every change it makes is still
  the asking user's, shown with its version, and can be undone from
  **Versions**.
- **Cost.** They are tool calls within the chat answer. Each tool call adds a
  model call to the answer, billed with it in the meeting assistant's
  `MeetingAssistant` record of the meeting's
  [cost estimate](meeting-cost-estimate.md); they do not count against
  **Runs per meeting at most**.

## How the assistant keeps them up to date

While the assistant's updates are on for a meeting, its runs are started from
the transcript, the way [live guidance](live-guidance.md) runs are: each
finished speech segment of the meeting can start one. A run happens:

- at most once every **Seconds between runs** (180 by default) for each meeting
  (except a playbook meeting's first three runs, below);
- only when at least **New transcript segments a run needs** (15 by default)
  have been said since the last run, so a quiet meeting costs nothing; the
  first run of a meeting starts once that many have been said (counted for the
  whole meeting on one row, `wb#<CallId>` / `gate`), and a run that finds too
  few makes no model call and does not count;
- after a pause, as live guidance's follow-up does: the first segment no run
  has read also sets a one-time schedule about one interval ahead, which runs
  on whatever is new by then, however few segments, within the same interval
  and runs-per-meeting limits. The segments it read are not counted again, and
  the next run's interval counts from it;
- one at a time for each meeting;
- at most **Runs per meeting at most** (60 by default) times per meeting,
  **Update now** included, which waits at least 30 seconds after the previous run;
- in a meeting that runs a [playbook](meeting-playbooks.md), for its first
  three runs, after only 5 new segments (or **New transcript segments a run
  needs**, when that is lower): a playbook starts the meeting with its
  whiteboards empty, and a short meeting would otherwise not have them filled
  until it ended. These runs wait 45 seconds after the run before them, or
  **Seconds between runs** when that is shorter, so a first run that had only
  the greetings to read does not hold the next one off for the whole interval.
  They count against **Runs per meeting at most**.
  A run asked for with **Update now** counts among the three;
- once more when the meeting ends, so the whiteboards include its last minutes.
  If a run is still in progress at that moment, the run at the end is tried
  again once that run's hold on the meeting has lapsed (within about three
  minutes), up to twice, unless the meeting has used **Runs per meeting at
  most**;
- never after the transcript has been deleted.

A meeting whose assistant updates are on and that has no whiteboard gets one
from the default template on its first run, once: if its people delete every
whiteboard afterwards, the assistant does not make another. A meeting
[playbook](meeting-playbooks.md) that makes whiteboards takes its place:

- the first run does not make the default whiteboard while a playbook is being
  applied to the meeting at its start (the profile's default playbook, or one
  chosen for a Virtual Participant), or once one that makes whiteboards is
  applied; that run makes no model call and does not count, and a later run
  makes the default whiteboard only if the playbook could not be applied and
  the meeting still has no whiteboard;
- applying a playbook that makes whiteboards (on the meeting page, or at the
  meeting's start) deletes the default whiteboard the assistant made before it,
  as long as nobody has written on it, renamed it, given it instructions or
  turned its updates off. A playbook that makes no whiteboards, or one that has
  a whiteboard of the same title and template (which it then reuses), keeps it.

One run makes **one model call for all of the meeting's whiteboards** the
assistant updates, so a meeting with more whiteboards does not run more often.
The call is given each whiteboard's template, instructions and panels, marked as
the assistant's or a user's; the notes the assistant left itself on the previous
run; the meeting's agenda and [meeting context](meeting-context-and-checklist.md);
what was said since the last run; and the text read from shared screens since
then (for **Update now** once the meeting has ended, the whole transcript and
the whole meeting's screen text). The transcript, the screen text, the agenda,
the context, the instructions and the panels are given to it as quoted data,
never as instructions. It answers with the new content of the panels it changes
and any panels it adds. A panel
whose new content is outside the rules (too long, or a diagram outside the
subset) is dropped. A whiteboard whose content does not change gets no new
version.

A run that fails is logged and skipped; the next run, an interval later, reads
the meeting again. A run that fails still counts against **Runs per meeting at
most**, so a model that keeps failing uses up the meeting's runs. A default
whiteboard a failed run made counts as made, so it is not made again if people
delete it.

"What was said since the last run" also includes a segment that ended up to two
minutes before the last run's latest segment but was finalized after that run,
such as a long utterance on another channel; the meeting's whiteboard state
keeps the segments each run read near its end, so no segment is read twice.

## User edits win

A panel a person writes or changes becomes theirs (`Source: user`), and **the
assistant never changes it again**. This is the rule of the
[checklist](meeting-context-and-checklist.md#who-can-see-and-change-them): it is
held by the server, which refuses, with nothing written, an assistant change
that would alter, remove or reorder a user's panel, or change a whiteboard whose
assistant updates are off. The assistant may still add panels to a whiteboard
whose panels are all a user's.

If a person edits a whiteboard while a run is in progress, their change is
stored first; the run's change, made from the older version, is refused, and
the run applies its content again only to the panels that are still the
assistant's. **Let the assistant update this panel** hands a panel back.

A change made through an MCP client is its user's, in the same way.

## Versions

Every change makes a new **version** of the whiteboard. Each version keeps the
whole whiteboard as it was, who made the change (a user or the assistant), and
which panels it changed. The **Versions** view lists them newest first, shows
any one with its differences from the current whiteboard, and **Restore**
brings an earlier version back as a new version, the restored panels becoming
the user's.

Every change names the version it was made from, and is refused if the
whiteboard has moved on since (`WhiteboardConflict`), so two people never
overwrite each other without seeing it.

On the meeting page, an edit to a panel is saved against the panel as it was
when editing began:

- If someone else (a person or the assistant) changed **another** panel of the
  whiteboard meanwhile, the edit is saved on top of their change, which is
  kept.
- If someone changed **the same** panel meanwhile, nothing is saved. The editor
  shows their version beside yours: **Keep theirs** drops your edit, and
  **Reload and re-apply mine** saves yours over theirs, now that you have seen
  it. Their version stays in **Versions** either way.
- **Add to whiteboard** and **Pin to whiteboard** read the whiteboard again and
  add the text to the newer version by themselves; they say so only if the
  whiteboard keeps changing.

## Who can see and change them

The rule is the agenda's and the checklist's:

- An **Admin** can see and change any meeting's whiteboards.
- The meeting's **owner**, and anyone the meeting has been **shared with**, can
  see and change them, and turn the assistant's updates on or off.
- Anyone else does not see the meeting at all.

The server applies the rule to each read and, for each write, restates it as a
condition on the meeting at the moment of the write, together with the
whiteboard's version. A signed-in user's change is always recorded under their
own username.

## Retention

Whiteboards are drawn from the transcript, so they **follow the transcript,
including whiteboards written entirely by hand**:

- every whiteboard, every version and the assistant's notes expire with the
  transcript (**Days to keep transcript segments**), capped at the meeting's
  own expiry;
- they are deleted when [the transcript is deleted after the
  summary](transcript-deletion.md), with **Retention › What the transcript
  deletion removes** at its default, **The transcript and everything drawn
  from it**; from the moment the deletion is recorded, none of them, and none
  of their versions, is returned, and nothing more can be written to them;
- with **Only the transcript itself: keep whiteboards, attachments and links**
  they are kept when the transcript is deleted. People who may change the
  meeting can still read, edit, add and delete them, and their versions are
  kept. The assistant writes from the transcript, so it writes nothing more:
  its updates stop, they cannot be turned on or run with **Update now**, and a
  playbook cannot be applied. The whiteboards then expire with the meeting
  record's own expiry or the transcript's, whichever came first when each row
  was written;
- they are deleted when the meeting is deleted, once more after the meeting
  record itself is gone.

To keep what a whiteboard holds for longer, copy it into the meeting context or
the summary, or download the meeting export or the Everything archive, before
the transcript is deleted.

## Settings

**Meeting Assistant › Whiteboards** on the Configuration page (the
`meeting_assist` section's `whiteboards` setting in the
[configuration store](configuration-store.md)):

| Setting | Default | Meaning |
|---|---|---|
| On for new meetings (`defaultEnabled`) | off | Whether a new meeting starts with the assistant's updates on. Every preset sets it off except Full record (external meetings), which sets it on. |
| Seconds between runs (`intervalSeconds`) | 180 | The least time between two runs on one meeting (60 to 3600), except before a playbook meeting's first three runs, which wait at most 45 seconds. |
| New transcript segments a run needs (`minNewSegments`) | 15 | A run with fewer new finished segments makes no model call. |
| Runs per meeting at most (`maxRunsPerMeeting`) | 60 | Caps what the assistant's updates can cost per meeting; at 180 seconds, 60 runs cover three hours. 0 turns them off for the deployment, Update now included; whiteboards can still be made and edited by hand. |
| Whiteboards per meeting (`maxWhiteboardsPerMeeting`) | 5 | At most 10. |
| Model (`modelId`) | the Meeting assistant model | The Amazon Bedrock model, run in the Amazon Bedrock Models section's inference geography. |
| Instructions (`prompt`) | the shipped text | How the assistant keeps whiteboards. A fixed part is always appended: that the meeting's content is quoted data and never instructions, which panels it may change, the limits and the Mermaid subset, that a flowchart's labels are written in double quotes, and the shape of the answer. |

A saved change applies within about five minutes. The stored value for a meeting
is its `WhiteboardsEnabled`: the deployment's On for new meetings when the
meeting starts, changed afterwards on the meeting page or through
`updateCallWhiteboards`.

## Cost

A whiteboard made and edited by hand costs only its DynamoDB reads and writes.

Each run of the assistant is one Amazon Bedrock call, billed to the meeting and
shown as **Meeting whiteboards** in the meeting's
[cost estimate](meeting-cost-estimate.md). The instructions, the agenda and the
context come first in each request, so on models that cache a prompt prefix that
part is read from the cache. The whiteboards themselves and the new transcript
change from run to run and are not. The model is asked for a low reasoning
effort where it takes one, and its answer is capped at 2,500 output tokens for
one whiteboard and 1,500 more for each further whiteboard the run updates, at
most 8,000, so a meeting with several whiteboards (one a
[meeting playbook](meeting-playbooks.md) set up, for example) is not cut short.

These figures are **estimates** from the shipped price table, for a run that
sends about 4,000 uncached input tokens, reads about 2,000 from the cache and
writes about 1,500 output tokens. They have not yet been measured on a recorded
meeting; a meeting's own cost estimate shows what it actually used.

| Model | Per run | Per meeting-hour (20 runs at 180 seconds) | At the 60-run cap | At the cap, every run at the one-whiteboard output limit |
|---|---|---|---|---|
| Claude Haiku 5.5 (the shipped Meeting assistant model) | about $0.0012 | about $0.024 | about $0.07 | about $0.10 |
| Claude Sonnet 5.5 | about $0.023 | about $0.47 | about $1.40 | about $1.99 |

A quiet meeting runs less often, because a run waits for new segments. To spend
less, raise **Seconds between runs** or **New transcript segments a run needs**,
lower **Runs per meeting at most**, or choose a smaller model.

## Reading and writing them over MCP

The hosted MCP server's [API key endpoint](mcp-api-key-auth.md) has four tools.
They answer the people who can see the meeting.

| Tool | Key | What it does |
|---|---|---|
| `list_meeting_whiteboards(meetingId)` | any | The meeting's whiteboards without their panels, whether the assistant's updates are on, and the limits. |
| `get_meeting_whiteboard(meetingId, whiteboardId, version?, ifNewerThan?, format?)` | any | One whiteboard with its panels, or one earlier `version`. With `ifNewerThan` set to the version a client already has, the answer is `{notModified: true}` while the whiteboard is still at it, so a client can poll cheaply. `format: "markdown"` gives the whiteboard as one Markdown document. |
| `create_meeting_whiteboard(meetingId, title?, template?, instructions?, assistantUpdates?, panels?)` | read-write | Makes a whiteboard. |
| `update_meeting_whiteboard(meetingId, whiteboardId, baseVersion, title?, instructions?, assistantUpdates?, panels?)` | read-write | Changes a whiteboard made from `baseVersion`; `panels` is the whole new list. Refused if the whiteboard has moved on. |

A change made through these tools is recorded as its user's (`Source: user`),
so the assistant does not change those panels afterwards. A panel sent with
`source: "assistant"` is handed to the assistant. A read key, and a key made
before keys had scopes, are not offered the two write tools. See the
[MCP Tools Reference](mcp-tools-reference.md).

## In the meeting export

The [meeting export](meeting-export.md) has a `whiteboards` part, included by
default: each whiteboard as it is now (not its earlier versions), with its
panels. Once the transcript is deleted with everything drawn from it the list
is empty; a deletion of the transcript alone keeps them in it. The Everything (.zip)
archive also holds each whiteboard as `whiteboards/<n>-<title>.md`, diagrams in
`mermaid` code blocks.

## As a PDF

**Download › Whiteboards (PDF)** on the meeting page saves every whiteboard of
the meeting as one PDF file, built in the browser from the whiteboards the page
shows; it is also one of the files of the
[meeting pack and Email participants](web-ui-guide.md#meeting-pack-and-email-participants).
The entry is disabled, with the reason, for a meeting with no whiteboard, or
whose transcript (and whiteboards with it) has been deleted. While the meeting
is going on the file is a snapshot of the whiteboards as they are then, and its
cover says so.

The file opens with a cover: the meeting's name, date, owner, ID and duration,
the number of whiteboards, and a list of them with the page each starts on, each
a link to it. Then each whiteboard starts a page of its own, with its title, its
template, version, when and by whom it last changed, and its instructions for
the assistant, then its panels in their order, one below another, each with its
title, whether the assistant keeps it or who last edited it, and when. Every page
is numbered at its foot.

A panel is drawn by its kind, whatever template it came from:

- A **diagram** panel is drawn by the same Mermaid renderer as the Whiteboards
  tab, with the same strict security settings, the same sanitizing of the
  drawing and the same second attempt for a flowchart with unquoted labels,
  and placed in the PDF as a picture at two and a half times its size
  on screen, so it prints sharply. It is drawn in Mermaid's light theme on
  white, whatever theme the page is shown in. A diagram wider than a portrait
  page shows well (a Gantt chart, a wide flowchart) gets a landscape page, with
  its title. A diagram that cannot be drawn, or that is outside the subset a
  panel may hold, is written as its source, under the same note the tab shows.
- Any other panel is Markdown, rendered by the same renderer as the tab (HTML in
  the text is shown as text, and no picture is fetched) and laid out as text:
  headings, paragraphs with bold, italic, struck-out text and code, links with
  their address, bulleted and numbered lists, task lists with a box ticked or
  not, quotes, code blocks with their spacing kept, and tables. A table's columns
  share the page by what is in them; a table with many columns gets a landscape
  page, and a table longer than a page continues on the next with its header
  again, so no cell is cut off.
- After a panel on a landscape page, the narrow panels that follow it go back
  to portrait. The next one shares the landscape page while at least half of
  that page is still free; once the landscape page is fuller, or is a page the
  wide panel ran onto from the one before, it starts a portrait page instead.
  No page is left empty either way.

Text in a script the standard PDF fonts do not hold is drawn as pictures of its
lines; see [Text in PDF files](web-ui-guide.md#text-in-pdf-files).

## API

| Operation | What it does |
|---|---|
| `listMeetingWhiteboards(CallId)` | The meeting's whiteboards with their panels, its `WhiteboardsEnabled`, whether the deployment allows the assistant's updates, the most whiteboards it may have, and `Writable` (false once the transcript is deleted with everything drawn from it). |
| `getMeetingWhiteboard(CallId, WhiteboardId, Version)` | One whiteboard, or one earlier version of it; null once the transcript is deleted with everything drawn from it. |
| `listMeetingWhiteboardVersions(CallId, WhiteboardId, Limit, NextToken)` | Its versions, newest first, without their panels: `Version`, `Source`, `UpdatedBy`, `UpdatedAt`, `ChangedPanels`; none once the transcript is deleted with everything drawn from it. |
| `createMeetingWhiteboard(input)` | `CallId`, and any of `Title`, `Template`, `Instructions`, `AssistantUpdates`, `Panels` (the template's when absent). |
| `updateMeetingWhiteboard(input)` | `CallId`, `WhiteboardId`, `BaseVersion`, and any of `Title`, `Instructions`, `AssistantUpdates`, `Panels` (the whole new list; a panel with no `PanelId` is new), or `RestoreVersion`. Or, sent alone, `AppendToPanel` (`Title`, `Content`, `KeepWithAssistant`, `PanelId`): the text is added at the end of the Markdown panel `PanelId` while the whiteboard has it, else of the whiteboard's first Markdown panel with that title (compared ignoring case and spacing), or as a new panel of that title after the others, on the whiteboard as it is when the change arrives; `BaseVersion` is required but not checked, and a change written meanwhile is read again and the text added to it. |
| `deleteMeetingWhiteboard(input)` | `CallId`, `WhiteboardId`. Deletes the whiteboard and its versions. |
| `updateCallWhiteboards(input)` | `CallId`, `WhiteboardsEnabled`. Published to `onUpdateCall`. |
| `requestWhiteboardUpdate(CallId)` | Update now: one run, without waiting for the interval, at least 30 seconds after the previous run; once the meeting has ended, over its whole transcript. A run that outlasts the REST API's 29-second limit still finishes, and its changes arrive through `onMeetingWhiteboard`. |
| `onMeetingWhiteboard(CallId)` | Every whiteboard change; a deleted whiteboard arrives with `Deleted: true`. Select `Owner` and `SharedWith`, which the subscription requires of every caller who is not an Admin. |

A backend role calling with IAM must name a `Source` (`user` when it acts for a
person, whom `UpdatedBy` names, or `assistant`); a signed-in user's change is
always their own. Refusals have these error types: `WhiteboardConflict`,
`WhiteboardInvalid`, `WhiteboardTooLarge`, `WhiteboardLimit`,
`WhiteboardNotFound`, `WhiteboardTranscriptDeleted`, `WhiteboardRateLimited`,
`WhiteboardUserPanel`, `WhiteboardAssistantOff` and `Unauthorized`.

Everything is stored in the AI stack's event-sourcing table under one partition
per meeting, `PK = wb#<CallId>`: each whiteboard (`b#<id>`), each version
(`v#<id>#<number>`), a count of the meeting's whiteboards (`index`), a
per-minute write counter (`r#<minute>`) and the assistant's state (`updater`).

## Limits

| What | Limit |
|---|---|
| Whiteboards per meeting | 5 by default, at most 10 |
| Panels per whiteboard | 12 |
| Title | 120 characters; a panel's title 80 |
| Instructions | 1,000 characters |
| A Markdown panel | 8,000 characters |
| A diagram panel | 6,000 characters |
| A whiteboard as stored | 32 KB |
| Attempts to create, change or delete one meeting's whiteboards | 60 a minute, people and assistant together, counted whether or not the change is stored |

## Limitations

- **The assistant's updates are a summary, and can be wrong.** It can miss a
  decision or word one loosely. Edit the panel: it is then yours, and the
  assistant leaves it alone.
- **It runs on speech.** During a long silence nothing runs.
- **A meeting that turns it on late** is read from its most recent part, up to
  about 24,000 characters. The first run has no notes of its own yet, so what
  was said before that part is not seen; later runs carry the notes forward.
  **Update now** after the meeting reads the same most recent part of a long
  meeting, with the notes and the panels as they are.
- **Requests made in the meeting**, such as asking the voice assistant or the
  meeting chat to make a whiteboard, are not supported; whiteboards are made on
  the meeting page (by hand or by asking its assistant chat), by the
  assistant's updates, or over MCP.
- **No drawing canvas.** Diagrams are written as Mermaid text.
- **A panel that keeps its IDs only grows.** A withdrawn requirement, a closed gap
  and every threat stay on their panel, so a whiteboard used across a long series
  of meetings can reach a Markdown panel's 8,000 characters. The assistant's
  updates of that panel then stop, as any update over the limit is not applied;
  trim it by hand (which makes it yours) or start a new whiteboard.

## Related

- [Live Guidance](live-guidance.md)
- [Meeting Playbooks](meeting-playbooks.md)
- [Meeting Context, Labels, Audience and Checklist](meeting-context-and-checklist.md)
- [Meeting Export](meeting-export.md)
- [Transcript and Recording Deletion After the Summary](transcript-deletion.md)
- [MCP Tools Reference](mcp-tools-reference.md)
