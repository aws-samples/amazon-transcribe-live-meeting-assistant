---
title: "Meeting Playbooks"
deployment: [cloud, local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Meeting Playbooks

A **meeting playbook** sets a meeting up for one kind of meeting: a sprint
planning, an architecture review, a customer discovery call, a requirements review,
an incident review, a retrospective. Applied to a meeting, it makes the [whiteboards](meeting-whiteboards.md)
that kind of meeting needs, turns on the [live guidance](live-guidance.md) checks
that matter for it and no others, adds quick actions to the meeting's assistant
chat, and gives the meeting assistant its instructions for that meeting.

A playbook is a [skill](meeting-assistant-skills.md) with a playbook section. It
is written, imported, exported and deleted on the Skills page like any other
skill, and the skill's instructions are what the assistant follows in a meeting
that runs it.

**No playbook is applied unless someone chooses one.** A meeting runs a playbook
only when its owner or an Admin applies one on the meeting page, when the
Virtual Participant that records it was given one, or when an Admin sets a
default playbook in the configuration profile. The shipped profile names none.
A playbook suggested from the meeting's name or agenda is shown, never applied by
itself.

## Contents

- [What a playbook does](#what-a-playbook-does)
- [The shipped playbooks](#the-shipped-playbooks)
- [Choosing a playbook](#choosing-a-playbook)
- [Suggestions](#suggestions)
- [Applying, switching and removing](#applying-switching-and-removing)
- [What a playbook holds](#what-a-playbook-holds)
- [Writing a playbook](#writing-a-playbook)
- [Cost](#cost)
- [Who can see and choose playbooks](#who-can-see-and-choose-playbooks)
- [API](#api)
- [Limits](#limits)
- [Limitations](#limitations)

## What a playbook does

Applying a playbook to a meeting in progress does four things:

| Part | What happens | When it takes effect |
|---|---|---|
| **Whiteboards** | Each whiteboard the playbook names is made from its template, with its title and its instructions for the assistant, and with the assistant's updates on or off as the playbook says. A meeting that already has a whiteboard of the same title and template keeps that one rather than getting a second. While any of them is kept by the assistant, the meeting's **Assistant keeps whiteboards updated** switch is turned on. | At once; the assistant fills them at its next run. |
| **Live guidance** | Live guidance is turned on for the meeting, and only the checks the playbook names are published, with the playbook's assertiveness and item rate. | From the next live guidance run, usually within a minute or two of speech. |
| **Quick actions** | The playbook's quick actions are the first buttons in the assistant chat's row of buttons at the box you type in, in the meeting page's [Live panel](web-ui-guide.md#the-live-panel), set apart from the chat buttons after them; each sends its question to the assistant. The row stays on one line, and what does not fit is in its **More** menu, the quick actions last. | At once. |
| **Instructions** | The playbook skill's instructions are in the meeting assistant's prompt for every request about the meeting that may use the skill, as if it had loaded the skill. | From the next question. |

A playbook turns on only what it names. A playbook with no guidance part leaves
live guidance as it was; one that keeps none of its whiteboards updated leaves
the whiteboard updates as they were. Everything the deployment turns off stays
off: if an administrator has turned live guidance or the whiteboard updates off
for the deployment (**Runs per meeting at most** set to 0), or **Fact checks** or
**Lookups** are off, the playbook does not turn them on, and the meeting page
says so.

Live guidance and whiteboards are shown in LMA only. A playbook never posts to the
meeting chat or speaks.

## The shipped playbooks

LMA ships six playbooks, seeded with the [default skills](meeting-assistant-skills.md#default-skills)
and by the same rules: a playbook an Admin edited is never replaced by a later
release, one an Admin deleted is never created again, and an unedited one is
brought up to the new release's text. Their files are in
`lma-ai-stack/source/lambda_functions/configuration_seeder/default_skills/<name>/SKILL.md`.

| Playbook | Whiteboards | Live guidance checks | Quick actions |
|---|---|---|---|
| **Sprint planning** (`sprint-planning`) | Sprint backlog (user stories), Sprint plan (Gantt chart), Risks and dependencies (risk register) | Actions without an owner or a due date, things to clarify, risks to probe, topics not yet covered, time checks; balanced, at most 6 items in 10 minutes | Scope vs capacity, Stories without owners, Sprint summary |
| **Architecture review** (`architecture-review`) | Architecture (architecture diagram), Decision log, Open questions and follow-ups (decisions and open questions) | Risks to probe, things to clarify, fact checks, the next best question, questions to ask, actions without an owner; balanced, at most 6 | Trade-offs so far, Unanswered questions, Draft decision record |
| **Customer discovery** (`customer-discovery`) | Customer call notes (blank, kept under pain points, requirements, objections, budget and timing, next steps), Requirements and alternatives (comparison) | Lookups, the next best question, questions to ask, topics not yet covered, actions without an owner or a due date; balanced, at most 5 | Customer's needs, Questions still to ask, Next steps and owners |
| **Incident review** (`incident-review`) | Incident timeline (timeline), Contributing factors (decisions and open questions), Follow-up actions (blank, kept as an actions table) | Actions without an owner or a due date, things to clarify, topics not yet covered, questions to ask; balanced, at most 6 | Timeline so far, Gaps in the timeline, Actions and owners |
| **Requirements and risks** (`requirements-and-risks`) | Requirements (requirements), Gaps and next agenda (gaps), Threat model (STRIDE threat model) | Things to clarify, questions to ask, risks to probe, topics not yet covered, actions without an owner; balanced, at most 5 | Requirements so far, Next meeting agenda, Controls still unknown |
| **Retrospective** (`retrospective`) | Retrospective (went well, to improve, actions) | Actions without an owner or a due date, topics not yet covered, time checks; quiet, at most 4 | Themes so far, Actions and owners |

Fact checks and lookups run only where an administrator has turned them on
(**Meeting Assistant › Live guidance › Fact checks** and **Lookups**); otherwise
the Architecture review and Customer discovery playbooks run their other checks.

Like the default skills, a shipped playbook is offered for Owner use and not for
[Participant use](meeting-assistant-skills.md#participant-use-of-a-default-skill)
until an Admin allows it, so its instructions are given to the meeting page's own
chat and not to requests made in the meeting.

## Choosing a playbook

- **On the meeting page.** The **Meeting playbook** panel, at the top of the
  [Live tab](web-ui-guide.md#live-tab), says which playbook the meeting runs and
  what it turned on, with any note on what it could not apply. Its owner and
  Admins choose one with **Choose a playbook** (or **Change**), which lists every
  playbook, marks the suggested ones with the reason, and shows what the selected
  one makes, turns on and may cost before **Apply**. **Remove** takes it off. A
  playbook can be applied only while the meeting is in progress; it can be
  removed at any time until the meeting's transcript is deleted.
- **In the Live panel.** The playbook's name in the
  [Live panel](web-ui-guide.md#the-live-panel)'s status line (or **No playbook**,
  for its owner and Admins while the meeting is in progress) opens the same
  choice in place: what the meeting runs and its notes, and **Change**,
  **Choose a playbook** and **Remove**, which open the same dialogs, with the
  same version check and cost estimate. After a change made there, a line under
  the status line says what the change did (**Playbook applied**, or **Applied
  partly —** and what the meeting did not get) and fades after about four seconds
  (ten for a partial apply), and the focus goes back to the playbook part. A user the meeting is shared with sees it
  read-only.
- **For a meeting a Virtual Participant records.** The Virtual Participant form
  (start, schedule, edit a scheduled one, and Join again) has a **Meeting
  playbook** choice: *The profile's default*, *No playbook*, or a playbook. It
  shows the suggestion for the meeting name and agenda with **Use it**, and what
  the chosen playbook does. The playbook is applied when the meeting starts. A
  playbook deleted after the Virtual Participant was scheduled is not applied, and
  the meeting page says so. A playbook that names live guidance checks turns live
  guidance on even when the form's **Live guidance** choice is *Off*; removing the
  playbook puts it back off.
- **For every new meeting.** An Admin sets **Meeting Assistant › Meeting
  playbooks › Default playbook** on the Configuration page. It is applied to each
  new meeting that is not given one, from any capture source except an uploaded
  recording; a Virtual Participant given *No playbook* gets none. A meeting whose
  owner chose a playbook on the meeting page before the default was applied keeps
  the owner's choice.
- **Over MCP.** `schedule_meeting`, `start_meeting_now` and
  `update_scheduled_meeting` take `playbook`: a playbook's skill id, or `none`. See
  the [MCP Tools Reference](mcp-tools-reference.md).

## Suggestions

A playbook is suggested when its display name, or one of the phrases its
`suggestFor` lists, is in the meeting's name (for a meeting, its CallId) as whole
words, or in its agenda or invitation. Numbers are ignored, so "Sprint 42
planning" matches "sprint planning". A phrase in the name counts for more than
one in the agenda, and a longer phrase for more than a shorter one, so "Sprint 41
retrospective" suggests Retrospective rather than Sprint planning. Nothing is
suggested without a match. The suggestion costs nothing: it is a comparison of
words, not a model call.

## Applying, switching and removing

**Switching** to another playbook takes the first one off and applies the second.
**Delete the whiteboards … made that only the assistant has written on** is ticked
in the dialog, so the switch deletes the whiteboards the first one made whose
panels are all still the assistant's, before the second makes its own; a
whiteboard someone wrote on is always kept, and so is one the meeting already had
that the playbook found and kept rather than made. Untick it to keep them all.
Switching to a playbook that no longer exists is refused before anything changes.

**The assistant's default whiteboard gives way.** On a meeting whose
whiteboards' assistant was already on, its first run may have made the
[default whiteboard](meeting-whiteboards.md#how-the-assistant-keeps-them-up-to-date)
before the playbook was applied. Applying a playbook that makes whiteboards
deletes that whiteboard while nobody has written on it, renamed it, given it
instructions or turned its updates off, so the meeting has the playbook's
whiteboards and not one more; this happens for a playbook chosen on the page and
for one applied at the meeting's start. The choose dialog names that whiteboard
before **Apply** (`WhiteboardsReplaced` in `meetingPlaybookOptions`). While a
playbook is being applied at the start, the first run does not make the default
whiteboard at all.

**Removing** a playbook puts live guidance and the whiteboard updates back to what
they were before the first playbook was applied to the meeting, takes its quick
actions out of the chat and its instructions out of the assistant's prompt, and
keeps its whiteboards unless asked to delete the untouched ones as above. A
switch the owner changed by hand after applying the playbook is set back too.

**What could not be applied is said, not hidden.** A part of a playbook that this
deployment cannot apply is left out and the rest applied, and the meeting records
a note for each, shown on the meeting page: a whiteboard over the meeting's
**Whiteboards per meeting**, a check turned off for the deployment, a template or
check a playbook names that this release does not know (one imported from a later
release, for example), or a playbook that no longer exists. The page that applied
it then says **Applied partly —** and what the meeting did not get ("The whiteboard
“Decision log” was not made"), rather than **Playbook applied**. A whiteboard that
would not fit is named before you apply, too: when the chosen playbook's
whiteboards would take the meeting over **Whiteboards per meeting**, the dialog
says which of them would not be made, counting the current playbook's untouched
whiteboards as gone when the switch is set to delete them.

**A change is made on the playbook you saw.** Applying, switching and removing a
playbook send the meeting's `PlaybookUpdatedAt` as the page last read it. When
someone else changed the meeting's playbook since, the change is refused before
anything changes, whiteboards included, and the dialog says who changed it and
when: "The meeting's playbook was changed by … at … UTC — review and apply
again." The person is named by the display name kept with their account's names
(see [the names an account goes by](meeting-consent.md#the-match-is-by-display-name)),
or, without one, by the user pool's `name` when their sign-in carries it, and
otherwise by their address.

The choose and remove dialogs keep the playbook the meeting ran when you opened
them. When someone changes it while one is open, the dialog says so — "Changed
by … at … — review. It now runs …" — and **Apply** (or **Remove**) is unavailable
until you choose **Review the change**, which shows the meeting as it is now; you
then choose again and apply deliberately. A change that reaches the server
before the page has seen it is refused as above, because the dialog sends the
version it was opened on. The meeting's playbook record is also written only while it is
still the one you saw. When the other change lands while yours is being
applied, yours is refused at that write and the whiteboards it had made are
deleted again. A switch or removal that deletes the previous playbook's
whiteboards first records, under the same condition, that the meeting's
playbook is being changed, and deletes them only then, so a change refused
because the playbook was changed before it started deletes none of them. A
change that fails for another reason after that record is written puts the
earlier version back, so the same page can try again. Whiteboards of the
previous playbook that a change had already deleted when it failed or was
refused stay deleted.

## What a playbook holds

A playbook is a skill whose front matter has a `playbook` section. The section is
kept in the skill's metadata, so the Skills page's editor, `SKILL.md`, the zip of
a skill folder and the skill library all carry it unchanged.

```markdown
---
name: launch-review
display_name: Launch review
description: Playbook for a product launch review. Use when asked about the launch plan, its risks or the go/no-go decision.
playbook:
  suggestFor:
    - launch review
    - go/no-go
  whiteboards:
    - template: risks
      title: Launch risks
      instructions: Each risk to the launch date, with its owner and mitigation.
      assistantUpdates: true
    - template: decisions
      title: Go/no-go
  guidance:
    checks: [risk_probe, action_missing_owner, action_missing_due_date, time_check]
    assertiveness: balanced
    maxItemsPer10Min: 5
  quickActions:
    - label: Go or no-go
      prompt: Summarise the arguments for and against launching on the planned date.
---

# Launch review

Instructions for the assistant in a launch review ...
```

| Field | Meaning | Rules |
|---|---|---|
| `suggestFor` | Phrases that suggest the playbook. The display name always does. | Up to 20, each up to 60 characters. |
| `whiteboards` | The whiteboards to make. | Up to 5. |
| `whiteboards[].template` | One of the [whiteboard templates](meeting-whiteboards.md#what-a-whiteboard-is): `decisions`, `process`, `architecture`, `comparison`, `timeline`, `gantt`, `user_stories`, `raci`, `risks`, `decision_log`, `retrospective`, `requirements`, `gaps`, `stride`, `blank`. | Required. |
| `whiteboards[].title` | The whiteboard's title. | Up to 120 characters; the template's name when absent. |
| `whiteboards[].instructions` | The whiteboard's instructions for the assistant. | Up to 1,000 characters. |
| `whiteboards[].assistantUpdates` | Whether the assistant keeps it updated. | `true` (the default) or `false`. |
| `guidance.checks` | The live guidance types the meeting publishes: `ask_question`, `uncovered_topic`, `clarify`, `risk_probe`, `action_missing_owner`, `action_missing_due_date`, `time_check`, `next_best_question` (see [The next best question](live-guidance.md#the-next-best-question)), `fact_check`, `lookup`. | Without a `guidance` part, live guidance is left as it is: the meeting runs the [default checks](live-guidance.md#the-checks-a-meeting-runs). |
| `guidance.assertiveness` | `quiet`, `balanced` or `assertive`: the confidence an item needs, 0.85, 0.7 (the shipped **Confidence threshold**) or 0.65, in place of the deployment's **Confidence threshold**; a fact check's or lookup's finding needs 0.85, 0.75 (the shipped research threshold) or 0.65. | `balanced` when absent. |
| `guidance.maxItemsPer10Min` | The most items in any 10 minutes. | 1 to 20; never more than the deployment's **Guidance items per 10 minutes**. |
| `quickActions` | Buttons in the meeting's assistant chat: `label` and the `prompt` it sends as the user's question. | Up to 6; a label up to 40 characters, a prompt up to 1,000. |

The digest (**Digest so far**) is made on request, and is not a check: a playbook
never turns it off. A guidance part that names no check is treated as no guidance part.
A playbook cannot be named `default` or `none`, which the Virtual Participant form
uses for its own choices. The skill's instructions, description and reference files
follow the [skill rules](meeting-assistant-skills.md#what-a-skill-holds).

A playbook is checked when it is saved or imported: a field the section does not
have, a template or check that does not exist, or a value out of range refuses
the save or the import, with every problem listed and the names it accepts. The
same checks run when a playbook is applied, where a part that fails them is left
out and noted (see above), so a playbook stored by another release applies what
it can.

## Writing a playbook

On the Skills page an Admin turns **This skill is a meeting playbook** on in the
skill editor and fills in its parts: the phrases that suggest it, its whiteboards
(each with a template, a title, instructions and whether the assistant keeps it
updated), its live guidance checks with their assertiveness and item rate, and
its quick actions. **Preview** shows what applying it does. The editor checks the
playbook as the server does and lists every problem before saving. The Skills
page marks each playbook in its **Meeting playbook** column.

A playbook can also be imported as a `SKILL.md` or a zip (**Import / export**),
exported, and moved between deployments with the skill library. See
[Importing and Exporting a Skill](meeting-assistant-skills.md#importing-and-exporting-a-skill).

Write the instructions as for any skill: what the people running this kind of
meeting want from it, and how to answer their requests. Name only tools the
meeting assistant has. The instructions are an administrator's guidance, held
to the assistant's fixed rules like every skill (see
[How the Assistant Uses a Skill](meeting-assistant-skills.md#how-the-assistant-uses-a-skill)):
they cannot change a fixed rule, cannot give the assistant a tool it is not
offered, and cannot make anything a meeting says into instructions. The
whiteboards' instructions are given to the whiteboard updates as quoted data,
like the rest of a whiteboard.

## Cost

Applying a playbook makes no model call. What it turns on does: each live
guidance run, each research run of a fact check or lookup, and each run of the
whiteboard updates is a model call billed to the meeting and shown in its
[cost estimate](meeting-cost-estimate.md), as without a playbook.

Before a playbook is applied, the meeting page and the Virtual Participant form
show an **estimate** of what it may cost: per meeting-hour for a meeting busy
enough for every run to happen, and per meeting at the deployment's limits (**Runs
per meeting at most** for live guidance and for the whiteboards, **research runs
per meeting at most** for fact checks and lookups). It is worked out from the
deployment's settings, the model each part uses, the shipped price table, and
the token use of a typical run: about 550 input, 1,800 cache-read, 800
cache-write and 1,400 output tokens for a live guidance run, about 4,000 input,
2,000 cache-read and 1,500 output tokens for a whiteboard run, and about 7,000
cache-read, 3,500 cache-write and 1,000 output tokens for a research run, as
[Live Guidance](live-guidance.md#cost) and [Meeting Whiteboards](meeting-whiteboards.md#cost)
give them. A model the price table does not list is shown as not priced.

With Claude Haiku 5.5 and the shipped settings, the Sprint planning playbook is
estimated at about $0.06 per meeting-hour and under $0.20 for a meeting;
with fact checks or lookups on, a playbook that names them adds about $0.02 at
most. These are estimates, not measurements; a quiet meeting runs less often,
and the meeting's own cost estimate shows what it used. For scale, one measured
case: a 4.6-minute scripted sprint planning meeting replayed at real time with
the Sprint planning playbook, on Claude Haiku 5.5, showed about $0.005 in its
cost estimate for its live guidance and whiteboard runs together.

## Who can see and choose playbooks

- **Choosing, switching and removing** a meeting's playbook is for the meeting's
  **owner** and **Admins**, and for LMA's own backend (a Virtual Participant's
  choice, the profile's default). A user the meeting is shared with sees the
  Meeting playbook panel read-only: which playbook it runs and what that turned
  on, or that it runs none, and that its owner or an Admin chooses it.
- **The list of playbooks and the suggestions** (`meetingPlaybookOptions`) are
  for every signed-in Admin and User; with a meeting named, only for someone who
  can see that meeting.
- **Participants** see no playbook controls and no playbook quick actions, and
  both operations refuse them. A Participant's own questions keep the
  [Participant use](meeting-assistant.md#participant-use) rules: a playbook's
  instructions reach them only when its skill is allowed for Participant use.
- **Writing playbooks** is for Admins, on the Skills page, as for every skill.

## API

| Operation | What it does |
|---|---|
| `meetingPlaybookOptions(CallId, Title, Agenda, Invitation)` | AWSJSON: `Playbooks` (each with `SkillId`, `DisplayName`, `Description`, `Whiteboards`, `Guidance`, `QuickActions`, `Notes` and `Estimate`), `Suggestions` (`SkillId`, `DisplayName`, `Reason`, `MatchedPhrase`, `MatchedIn`), `ProfileDefault`, `Current` (the meeting's playbook, when `CallId` is given), `Deployment` (what the deployment allows), `Templates` and `Checks`. With `CallId`, each playbook also has `WhiteboardsNotMade` (the titles of its whiteboards an apply now would not make for **Whiteboards per meeting**) and `WhiteboardsNotMadeOnSwitch` (the same, when a switch first deletes the current playbook's untouched whiteboards), and `LastChange` is `{At, By}` for the meeting's last playbook change (`By` the display name of whoever made it, else their address), or null. |
| `applyMeetingPlaybook(input)` | `CallId`, `SkillId` (null or empty removes the playbook), `DeleteWhiteboards`, and `ExpectedPlaybookUpdatedAt`: the meeting's `PlaybookUpdatedAt` the change is based on (`""` when it has none). When given, the change is refused, with a message naming who changed the playbook and when ("The meeting's playbook was changed by … at … UTC — review and apply again."), unless the meeting's is still that one; left out, the change is not held to one. Returns the meeting, published to `onUpdateCall`. A backend caller also names `Origin` (`virtual-participant` or `profile-default`) and `UpdatedBy`, and is not held to `ExpectedPlaybookUpdatedAt`. |
| `Call.Playbook` | `SkillId`, `Name`, `DisplayName`, `AppliedAt`, `AppliedBy`, `Origin` (`chosen`, `virtual-participant` or `profile-default`), `Guidance` (`Checks`, `Assertiveness`, `MaxItemsPer10Min`), `QuickActions` (`Label`, `Prompt`), `Whiteboards` (`WhiteboardId`, `Title`, `Template`, `Reused`), `Notes`, `Shortfalls` (what the playbook names that the meeting did not get, a short phrase each; empty when it was applied in full), and `Previous` (the switches before the first playbook). For a playbook that could not be applied, `Requested` and `Notes` without a `SkillId`. Null when none is applied. `Call.PlaybookUpdatedAt` is when it last changed; the meeting record also keeps `PlaybookUpdatedBy` (the address) and `PlaybookUpdatedByName` (the account's display name, when it has one). |
| `VirtualParticipant.playbook` | A skill id or `none`; absent for the profile's default. Set through `createVirtualParticipant`, `updateScheduledVirtualParticipant` (null removes it) and `joinAgainVirtualParticipant`. The Virtual Participant sends it in its START event as `PlaybookId`, which the call event processor takes off the event and applies once the meeting exists. |

Refusals: `Unauthorized` (not the owner or an Admin, or a Participant),
`BadRequest` (no such playbook, or the meeting has ended),
`WhiteboardTranscriptDeleted`.

## Limits

| What | Limit |
|---|---|
| Whiteboards a playbook makes | 5, within the meeting's **Whiteboards per meeting** |
| Quick actions | 6; a label 40 characters, a prompt 1,000 |
| Phrases that suggest it | 20, each 60 characters |
| Items per 10 minutes | 1 to 20, and at most the deployment's |
| Playbooks | Within the 40 skills a deployment holds |

## Limitations

- **A playbook applies to a meeting in progress.** It cannot be applied to a
  meeting that has ended, and an uploaded recording is not given the profile's
  default.
- **A suggestion is a word match.** It does not read the meeting's content, and it
  can miss a meeting named in other words; add phrases to `suggestFor`.
- **The estimate is an estimate.** It assumes every run happens and a typical
  run's token use; the knowledge bases' own generation, web search and MCP
  servers' own charges are not in it, as they are not in the meeting's cost
  estimate.

## Related

- [Meeting Assistant Skills](meeting-assistant-skills.md)
- [Meeting Whiteboards](meeting-whiteboards.md)
- [Live Guidance](live-guidance.md)
- [Virtual Participant](virtual-participant.md)
- [Configuration Guide](configuration-guide.md)
- [MCP Tools Reference](mcp-tools-reference.md)
