---
title: "Live Guidance"
deployment: [cloud, local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Live Guidance

The Meeting Assistant answers when someone asks it something. **Live guidance**
works the other way round: while a meeting is in progress, an AI assistant reads
what is being said, compares it with what the people running the meeting
prepared (its agenda, its [meeting context and checklist](meeting-context-and-checklist.md)),
and offers them short guidance as it goes: a question to ask now, a topic not
yet covered, something that needs clarifying. It also keeps the meeting's
checklist up to date, marking items covered or partly covered with evidence from
the transcript.

Live guidance is **off** until it is turned on, for one meeting or for every new
meeting. With it off, nothing runs and nothing is billed.

## Contents

- [What it produces](#what-it-produces)
- [The checks a meeting runs](#the-checks-a-meeting-runs)
- [The next best question](#the-next-best-question)
- [Who sees it](#who-sees-it) and [On the meeting page](#on-the-meeting-page)
- [Turning it on](#turning-it-on)
- [How often it runs](#how-often-it-runs)
- [The digest](#the-digest)
- [Fact checks and lookups](#fact-checks-and-lookups)
- [Settings](#settings)
- [The planned length of a meeting](#the-planned-length-of-a-meeting)
- [Cost](#cost)
- [Reading it over MCP](#reading-it-over-mcp)
- [Retention](#retention)
- [Limitations](#limitations)

## What it produces

Each run reads the transcript since the previous run, a summary of the meeting
before that (which the run itself keeps up to date), the agenda, the meeting
context, the checklist, the time into the meeting and, when known, its planned
length. It produces two things.

### Checklist progress

For each checklist item that is **open** or **partial** and whose status was not
set by a user, the run decides whether the transcript now covers it
(**covered**) or covers part of it (**partial**). A change is stored through the
same `updateCallChecklistItem` mutation the meeting page uses, with:

- `StatusSource: assistant`, so the page shows the assistant set it;
- evidence for each segment the decision rests on: the segment, its time, and a
  quote of up to 300 characters, kept only when it is in that segment's text;
- `UpdatedBy: LMA live guidance`.

A status a user set is never changed, as the
[checklist rules](meeting-context-and-checklist.md) promise, and a user's change
made while a run is in progress wins. Live guidance only moves an item forward
(open to partial or covered, partial to covered), and never marks one
**deferred** or **not applicable**: an item the meeting postponed is left for the
people running it to decide.

### Guidance

Guidance is published as [meeting notifications](meeting-notifications.md) of
category `guidance`, source `live-guidance`:

| Type | When |
|---|---|
| `ask_question` | A `must` or `should` checklist question is still open, and the conversation has reached its topic or is running out of time. The body gives the question, worded for the moment. |
| `uncovered_topic` | An agenda item or checklist topic has had no discussion, and the meeting is past the point where it was planned, or past about 60% of its planned length. |
| `clarify` | Something ambiguous was said that matters to an open item: a number without its unit, "soon", "we'll handle that", or a term used two ways. |
| `risk_probe` | A risk item's subject came up without being explored, or a new risk was stated (a dependency, a deadline, a constraint) that is not in the checklist. |
| `action_missing_owner`, `action_missing_due_date` | An action was agreed with no owner, or no date. |
| `time_check` | The planned length is nearly up with `must` items still open. |
| `next_best_question` | Only where a [playbook](meeting-playbooks.md) names it: the one question most worth asking now, with whom to ask, why now, what asking may cost, a confidence and other ways to put it. At most one card at a time; see [The next best question](#the-next-best-question). |
| `meeting_digest` | Only on request; see [The digest](#the-digest). |
| `fact_check` | A factual claim made in the meeting that the deployment's sources contradict ("Possibly inaccurate") or materially qualify ("Worth checking"). Off until an administrator turns it on; see [Fact checks and lookups](#fact-checks-and-lookups). |
| `lookup` | A product, acronym, ticket, document, internal term or role the people in the meeting seem not to know, answered from the deployment's sources. Off until an administrator turns it on. |

Each item:

- has a title of at most 80 characters and a body of at most 600;
- names, in `refs`, the checklist item it is about (`checklist:<itemId>`) and
  the transcript segments it is based on (`segment:<segmentId>`), each one
  something the run was shown; an item the [final pass](#at-the-meetings-end)
  raised after the meeting ended also has `phase:after-meeting`;
- has a **dedup key**, `<type>:checklist:<itemId>` or `<type>:topic:<subject>`,
  so a later run that says the same thing again updates the item in place
  rather than adding another, and a run that has nothing new to say publishes
  nothing;
- carries a **Mark covered** button when it is an `ask_question`,
  `uncovered_topic`, `time_check` or `next_best_question` about a checklist item
  (it sets the item covered as the user who presses it), and a question
  (`ask_question`, `next_best_question`) carries **Copy question**;
- on the meeting page, also carries **Ask the assistant**, which opens the
  assistant chat with the card attached to the next question (**Send** with
  nothing typed asks what it means for the meeting and what to say or do next),
  and **Add to whiteboard**, which adds the card's text to a whiteboard you
  choose (see [Adding to a whiteboard](meeting-whiteboards.md#adding-to-a-whiteboard)).
  These are the page's own buttons, not the notification's, and are shown on
  every guidance card while the page offers them.

When a checklist item stops being open, because a run or a user covered it or a
user deferred it, the guidance about it is withdrawn: it is published again
with an expiry of now, so the page stops showing it. It is still stored, and
still returned over MCP.

A run publishes only what the model is confident of (see **Confidence
threshold** below), and at most **10 items in any 10 minutes** per meeting, new
and updated together. When there are more, `must` items come before `should`
and `could`, and time checks and questions before the other types.

## The checks a meeting runs

Each guidance type above is a **check**. A meeting running a
[playbook](meeting-playbooks.md) runs the checks its playbook names. A meeting
without one runs the **default checks**:

| Default check | What it looks for in a meeting without a checklist |
|---|---|
| `action_missing_owner` | Something agreed to be done ("someone should...", "we will schedule...") with no person named, once the conversation has moved on from it. "We", "the team" and "someone" are not owners. |
| `action_missing_due_date` | An action with an owner and no date or time frame ("this week" and "by Friday" are time frames), once the conversation has moved on. |
| `ask_question` | A question someone asked that nobody answered before the conversation moved on, or one the agenda or meeting context says the meeting must settle (a decision date, a budget, who decides) that has not been asked; with a checklist, also an open `must` or `should` question. |
| `uncovered_topic` | An agenda item with no discussion once it is late: past its time, when the agenda or the planned length gives one, or otherwise once the meeting has moved on to a later agenda item or is wrapping up without it. Several such items at once are one card. |
| `risk_probe` | A dependency, a deadline with no slack or a constraint someone stated and nobody explored. |
| `time_check` | The planned length nearly up with agenda items or `must` checklist items still open (only when the planned length is known). |

`clarify` is not a default check: of the types it is the most open to reading
an ordinary phrase as vague, so it runs only for the playbooks that name it.
Nor is `next_best_question`, which is for the kinds of meeting where one
well-aimed question matters, such as a customer discovery call or an
architecture review: it runs only for the playbooks that name it.
Fact checks and lookups follow the deployment's own switches (**Fact checks**,
**Lookups**), with or without a playbook. A meeting is given guidance only of the
types it runs: an item of another type the model reports is dropped and counted
in the run's log (`not_offered`).

Each run is told the checks the meeting runs, what each looks for, and how sure
a finding is. That part of the instructions is written by LMA rather than held
in the editable **Instructions**, which every configuration profile keeps its
own copy of, so it applies to meetings on every profile. It asks the model to
look for each check rather than hold back, to report one card per distinct
subject, and it calibrates the confidence of a gap (an owner, a date or an
answer not given, a topic not reached), which the transcript cannot state in so
many words: 0.9 once the conversation has moved on and nobody gave it, 0.8 when
the topic is closing without it, and 0.6 or less while the topic is still being
discussed, so that a card does not arrive a moment before the owner is named.
An owner, date or answer given anywhere in the transcript or the summary so far,
a recap included, is never reported as missing. **Confidence threshold** (0.7 by
default) still decides what is published.

Measured on the synthetic meeting kit (`scripts/synthetic_meetings`) with Claude
Haiku 5.5, every run's request built as a deployed run builds it (2026-11-29):
`open_items`, which leaves two actions without an owner, one without a date, an
unanswered question and agenda items not reached, got four to seven cards about
those gaps; `customer_discovery` got one to three, the first after about three
and a half minutes; `retrospective`, whose every action has an owner and a date,
got none. The model's judgement varies from run to run, so these are what was
seen, not guarantees.

## The next best question

`next_best_question` is a check a [playbook](meeting-playbooks.md) turns on by
naming it; the shipped **Customer discovery** and **Architecture review**
playbooks do. Where the other checks report each gap they find, this one gives
at most **one card a run**: the single question that would most help the people
running the meeting if they asked it now, the one whose answer a decision, an
owner, a date, a budget, a requirement or a risk is waiting on and that nobody
has asked. The card, labelled **Next question** in the Live panel, holds:

- **Ask *person*:** the question, worded to be asked aloud. The person is named
  only when the meeting names them: a speaker, or someone the transcript, the
  summary so far or the meeting context mentions ("the CFO" when the context
  names the CFO). A name the model gives that the meeting does not is left off,
  and the card reads **Ask:**.
- **Why now:** why this is the moment, in a sentence.
- **Cost of asking:** what asking may cost or risk (reopening a settled point,
  putting someone on the spot, signalling doubt), in a sentence.
- **Confidence:** the model's confidence that it is the right question now.
- **Or:** one or two other ways to put it, while they fit the card's 600
  characters.

It has **Copy question**, and, when it is about a checklist item, **Mark
covered**. The model is asked to choose the person who can answer the question
(who holds the decision, the budget or the knowledge), never someone who said
they cannot answer it, and never to suggest a stock question that fits any
meeting. What it writes is shown as text: a link or formatting in it is
removed, so the card's only formatting is its own labels.

Whatever the model reports, live guidance holds these rules:

- **One at a time.** A run publishes at most one, the most confident; an
  `ask_question` of the same run that asks the same thing is not published as
  well. A newer card withdraws the one before it, so the Live panel shows only
  the question to ask now.
- **Never twice.** The card shown may be reworded in place under its subject
  (its dedup key, `next_best_question:topic:<subject>` or
  `next_best_question:checklist:<itemId>`), but the same question reported
  again does not update it. A question is not suggested again once a newer one
  replaced it, it was answered, or anyone who can see the meeting dismissed it:
  by its dedup key, or by its wording (two questions whose content words mostly
  overlap ask the same thing), and a question like a dismissed `ask_question`
  is not suggested either. Later runs are shown the earlier questions, marked as
  asked or dismissed. This holds for the meeting's 100 most recent cards, the
  record live guidance keeps; on a very long meeting an older question can be
  suggested again.
- **Answered is withdrawn.** When a run finds that the meeting has answered the
  question on the card, the card is withdrawn; when a checklist item it is about
  is covered or deferred, it is withdrawn as the other questions are.
- **No stock questions.** A question such as "any questions?", "what do you
  think?" or "what are the next steps?", or one of fewer than three content
  words, is dropped.
- **Not after the meeting.** The [final pass](#at-the-meetings-end) gives none:
  once a meeting is over there is nobody to put it to.

The confidence threshold (the playbook's assertiveness), the item rate and the
dedup keys apply as for every card. The run's log line counts, for this check,
the questions left out as asked before (`asked_before=`), the cards published
without the person the model named (`unnamed=`) and the cards withdrawn as
answered (`answered=`); a run's `reasons=` counts a card with no question
(`no_question`) or a stock one (`stock_question`).

A meeting that runs it makes one more read per run (who dismissed what), and the
run's answer is a little longer (the card's extra fields); the model call is the
same one.

Measured on the synthetic meeting kit with Claude Haiku 5.5, each meeting replayed
through the analyzer's own handler at a run every 60 seconds or 4 new segments,
the meeting running the Customer discovery playbook's checks without and with
`next_best_question` (2026-12-04):

| Meeting | Without `next_best_question` (3 replays) | With it (3 replays) |
|---|---|---|
| `solution_review` | 1 or 2 cards a replay, all `ask_question`: the budget question in all three, asked of nobody in particular, and where the records must be kept in two | 1 or 2 cards a replay: the budget question as a next best question to Helen Achebe, who holds the budget, in all three, and never to the engineer who said it was not his to answer; in one, an earlier card asking Helen where the records must be kept, withdrawn once she answered it; where the records go as an `ask_question` in one; no stock question |
| `customer_discovery` | 1 card a replay, an action without a date | the same card, and no next best question; in an earlier round of three replays, one got one, to Kwame Asante, about how long location history is kept |

These are what was seen on a few replays, not guarantees; the model's judgement
varies from run to run.

## Who sees it

Guidance is for the people running the meeting. It goes to the meeting's owner,
the users the meeting is shared with, and Admins, through the notification
mechanism's own rule (see [Who sees them](meeting-notifications.md#who-sees-them)).
It is never posted to the meeting chat, never spoken by the voice assistant, and
never visible to the meeting's other participants.

### On the meeting page

Guidance appears in the meeting page's
[Live panel](web-ui-guide.md#the-live-panel), above the assistant chat, as it
arrives (new items at the top; an item keeps its place while the page is open,
and on opening the page urgent and warning items from the last ten minutes come
first), each a compact card with **Ask** (the assistant) and
**Whiteboard** (add it to one), its own buttons (**Mark covered**, **Copy question**, **Copy**)
and **✕** to dismiss it (see
[Guidance in the Live panel](web-ui-guide.md#guidance-in-the-live-panel)). The
cards the [final pass](#at-the-meetings-end) raised once the meeting ended come
first, under an **After the meeting** heading, with the cards from while it was
in progress under **During the meeting**. The
panel's status line says whether live guidance is on (**Guidance on** or
**Guidance off**); selecting it opens, in place, the switch for the meeting,
**Mute it for me on this meeting**, and a link to the **Live guidance** panel on
the [Live tab](web-ui-guide.md#live-tab). That panel has the switch, muting on
this meeting or on every meeting, the checks the meeting runs (its
[playbook](meeting-playbooks.md)'s, or the [default checks](#the-checks-a-meeting-runs)),
**Digest so far**, and, for an Admin,
a link to the deployment's settings (**Meeting Assistant** on the Configuration
page). Guidance is not shown in the Notifications drawer, which keeps the
meeting's other notifications.

While there is no card to show, the feed says where live guidance is:
**Guidance is off for this meeting**; **Waiting for enough of the meeting to
read**, before the first run (which needs **New transcript segments a run
needs**); or **Listening · last checked 0:45 ago · nothing to flag yet**, the
time since a run last read the meeting. A meeting without a playbook also shows,
while live guidance is on, **No playbook, so the default checks run** with
**Choose a playbook**; **✕** dismisses that line for every meeting in the
browser. The page reads this with the `meetingGuidanceStatus` query (whether
live guidance is available and on, `ChecksFrom` `playbook`, `default`, or
`playbook_defaults` for a playbook that names no check the deployment runs, the
`Checks`, `LastRunAt` and `RunCount`, and the run settings), answered by the
live guidance function to an Admin, the meeting's owner and the users it is
shared with. It reads it again every 45 seconds while the meeting is in
progress with live guidance on; each read is two database reads (the meeting and its guidance state, with the settings read from the configuration cache) and no model
call.

Dismissing an item, or muting guidance (from the **⋮** menu of the Live
panel's Guidance heading, the status line, or the Live tab), changes only your
own view. **Muting does not stop live guidance or its cost**; turning it off for the
meeting does.

## Turning it on

- **For one meeting, on the meeting page.** The **Live guidance** panel on the
  [Live tab](web-ui-guide.md#live-tab), and **Guidance on** / **Guidance off** in
  the Live panel's status line, have an on/off switch for the meeting while it
  is in progress, for anyone who may change the meeting (its owner, the users it
  is shared with, and Admins).
- **For a meeting a Virtual Participant records.** The Virtual Participant form
  (start, schedule, edit a scheduled one, and Join again) has a **Live
  guidance** choice: *The deployment's setting*, *On* or *Off*.
- **Over MCP.** `schedule_meeting`, `start_meeting_now` and
  `update_scheduled_meeting` take `guidance` (true or false), and
  `update_meeting_metadata` turns it on or off for a meeting that has started.
  See the [MCP Tools Reference](mcp-tools-reference.md).
- **For every new meeting.** An administrator sets **Meeting Assistant › Live
  guidance › On for new meetings** on the Configuration page.
- **With a meeting playbook.** A [meeting playbook](meeting-playbooks.md) that
  names live guidance checks turns live guidance on for the meeting, and the
  meeting is then given only those checks, with the playbook's assertiveness
  (its confidence threshold in place of **Confidence threshold**) and at most its
  item rate, never more than **Guidance items per 10 minutes**. Fact checks and
  lookups still need the deployment's own switches; a playbook that does not
  name one turns it off for the meeting, and its assertiveness is also the
  threshold a fact check or lookup is published at (in place of **Fact checks
  and lookups: confidence threshold**), at the meeting's end too. The model is told which
  types the meeting asks for. Removing the playbook puts live guidance back as it
  was, with the [default checks](#the-checks-a-meeting-runs).

The stored value is the meeting's `GuidanceEnabled`. A new meeting gets the
Virtual Participant's or MCP client's choice; without one, the deployment's
**On for new meetings**, which is off unless an administrator changed it.
Changing that setting affects meetings that start afterwards.

## How often it runs

Live guidance runs from the transcript: each finished speech segment of a
meeting with live guidance on can start a run. A run happens:

- at most once every **Seconds between runs** (90 by default) for each meeting;
- only when at least **New transcript segments a run needs** (10 by default)
  have been said since the last run, so a quiet meeting costs nothing. The
  first run of a meeting starts once that many segments have been said
  (counted for the whole meeting on one row, `gd#<CallId>` / `gate`, however
  many copies of the call event processor handle its segments), and a run
  that finds too few new segments makes no model call and does not count,
  so the next one need not wait an interval;
- after a pause: until a run is started, the first segment it has not read also
  sets a follow-up, a one-time schedule about one interval ahead, which runs on
  whatever is new by then, however few segments. So what was said just before
  a pause is read about an interval later rather than when speech resumes or
  the meeting ends. A follow-up is a run like any other: it waits **Seconds
  between runs**, makes no model call when nothing is new, and counts against
  **Runs per meeting at most**. The segments it read are not counted again
  when speech resumes, and the next run's interval counts from it;
- at 60% and 90% of the meeting's [planned length](#the-planned-length-of-a-meeting):
  a run that finds the meeting has passed one of those points since the last run
  goes ahead with whatever is new, however few segments or none, so a topic gone
  late or time running out is reported then. Each run also sets a one-time
  schedule for the next of those points, which runs at that point even in a
  silence; one that finds another run in progress, or one less than 30 seconds
  before, is tried once more 30 seconds later. Such a run may start 30 seconds
  after the last one rather than
  **Seconds between runs**, and counts against **Runs per meeting at most**;
- one at a time for each meeting: a run holds the meeting until it finishes,
  and any other run that would start meanwhile does not;
- at most **Runs per meeting at most** (120 by default) times per meeting;
- once more when the meeting ends, the [final pass](#at-the-meetings-end), and
  never after that, or once its transcript has been deleted.

A run that fails is logged and skipped. It is not retried; the next run, an
interval later, reads the meeting again.

Each run logs, as counts only, how many new segments it read, what the model
reported (`reported`, a count for each type), how many items it published, and
why the others were not: dropped from the answer, with a count for each reason
(`below_threshold`, `no_confidence`, `unknown_item`, `item_closed` and so on)
and, for those below the threshold, for each type (`below_types`); of a type the
meeting does not run (`not_offered`); about an item the same run marked covered
(`closed`); or left out as a repeat or over the item rate. `checks_from` says
whether the meeting ran its playbook's checks or the default ones. A check that
never produces a card shows there as never reported, or as reported and held
below the threshold.

A run reads the segments said since the last run. It also reads a segment that
ended up to two minutes before the last run's latest segment but was finalized
after that run, such as a long utterance on another channel; the meeting's
guidance state keeps the segments each run saw near its end, so no segment is
read twice.

### At the meeting's end

Runs follow speech, at most one an interval, so the last minute or two of a
meeting is often never read while it is in progress: what is raised at its
wrap-up ("we'll schedule the integration session", "someone should send the
documents", agenda items it ran out of time for) would get no card. So when a
meeting ends, live guidance makes one **final pass**:

- It reads the segments no run read, and is told that the meeting has ended:
  a gap still open then stays open, so an action agreed in the last lines with
  no owner or date is reported even though the conversation never moved on
  from it, and it looks at the meeting as a whole, through the summary so far,
  for agenda items and checklist topics never reached and for actions without
  an owner or a date. It is not offered `time_check`.
- It publishes only cards that were not raised before: a card whose dedup key
  the meeting already has, even one withdrawn, is neither raised again nor
  updated. Each card it publishes has the ref `phase:after-meeting`, and the
  Live panel shows them under **After the meeting**.
- It is a run like the others: it waits for a run still reading the meeting,
  then runs whatever **Seconds between runs** says, and counts against **Runs
  per meeting at most**, so a meeting that has used its runs gets none. Its
  cards count toward **Guidance items per 10 minutes**, and below
  **Confidence threshold** nothing is published. It may also mark checklist
  items covered and withdraw the guidance about them, as any run does, and it
  asks for fact check and lookup candidates where those are on (see
  [At the meeting's end](#how-a-check-runs) under Fact checks and lookups).
- It makes no model call for a meeting with live guidance off, one whose
  transcript is deleted, one that never had enough said for a first run (**New
  transcript segments a run needs**), or one with nothing unread, unless the
  meeting has an agenda or an open checklist item and a run has read it before
  (it then reads for the items never reached).

Measured on a deployed stack with the shipped cadence (90 seconds, 10 new
segments) and Claude Haiku 5.5, on the synthetic kit's `wrap_up_gaps` meeting,
whose every action has an owner and a date until its last three turns
(2026-11-30). The one run while the meeting was in progress read the earlier
part and raised nothing. Before the final pass, the meeting got no card at all.
With it, the meeting got three after it ended: the two agenda items not
reached, the integration session nobody was to schedule, and the documents
nobody was to send. That is one meeting and one run of the model, so it is what
was seen, not a guarantee.

The final pass is queued by the call event processor when the meeting ends,
with the same invocation that researches what waits. Its log line is a run's,
with the trigger `meeting-ended`, and `repeats=` counts the cards it left out
because the meeting already had them.

## The digest

The **Digest so far** button of the Live tab's Live guidance panel, the same item in the **⋮** menu
of the Live panel's Guidance heading, and the MCP tool `request_meeting_digest`, make a short digest of the meeting so far: a summary,
the items covered and still open, the decisions, and the actions with their
owners and dates where they were said. It is published as a guidance item of
type `meeting_digest` and shown in the Live panel. It works whether or
not live guidance is on for the meeting, for anyone who may change the meeting,
unless an administrator has turned live guidance off for the deployment (Runs
per meeting at most set to 0). Each request is one model call, billed to the
meeting, and a meeting gets at most one digest a minute: a second request
within the minute is answered with a message to try again.

The button waits for the digest. If the model takes longer than the 30 seconds
the page waits, the page says so; the digest may still arrive in the Live panel.

## Fact checks and lookups

Two kinds of guidance look things up rather than reading the meeting alone.
Both are **off** until an administrator turns them on (**Fact checks** and
**Lookups** in [Settings](#settings)), and they run only on a meeting that has
live guidance on.

- A **fact check** (`fact_check`) takes a specific factual claim made in the
  meeting (a number, price, date, version or limit, or what a product does or
  does not do) and checks it against the deployment's sources. It is published
  only when the sources contradict the claim (**Possibly inaccurate**, severity
  warning) or materially qualify it (**Worth checking**, severity suggestion). A
  claim the sources agree with is checked but not shown, unless **Fact checks:
  also show claims the sources support** is on; a claim they do not settle is
  never shown.
- A **lookup** (`lookup`) takes a product, acronym, ticket or issue id,
  document, internal term or role that the people in the meeting seem not to
  know (someone asks what it is), or that an open item depends on, and answers
  it in a short paragraph from the sources (**Lookup: *term***, severity info).

Each item quotes what was said, with the speaker and the time; gives what the
sources say; names up to three sources, each a link where the source has one
(a web page, a web-crawled document) and its title otherwise (a document in an
S3 data source), with where it was found (Documents, Past meetings, Web, or the
MCP server's name); and gives the confidence. It has a **Copy** button that
copies the finding and its sources. It is a guidance item like the others: in
the Live panel, for the meeting's owner, the users it is shared with
and Admins only, never posted to the meeting chat and never spoken.

### Where it looks

A check uses only the sources the deployment has and the settings allow, each
through the meeting assistant's own tool, acting for the meeting's owner:

| Source | Setting | The tool |
|---|---|---|
| The document knowledge base | **Fact checks and lookups: document knowledge base** (on by default) | `document_search`, where the stack has a document knowledge base (a `STRANDS_BEDROCK_WITH_KB` mode) |
| Past meetings | **Fact checks and lookups: past meetings** (off by default) | `meeting_history`, limited to the past meetings every viewer of the meeting can read, as below |
| The web | **Fact checks and lookups: web search** (on by default) | `web_search` (Tavily), where the stack has a Tavily API key and **Meeting Assistant › Web search** is on |
| MCP servers | **Fact checks and lookups: MCP tools** (empty by default) | The installed MCP servers' tools named in the list, as below |

A check's findings are guidance items on its meeting, which the meeting's
owner and everyone it is shared with read. So past meetings are searched only
when an administrator turns **Fact checks and lookups: past meetings** on, and
then only the past meetings that the meeting's owner and every user it is
shared with can all read, as the meeting's row says when the research run
starts:

- a meeting shared with nobody searches its owner's own meetings;
- a shared meeting searches only meetings whose owner and shared-with users
  include every one of those people: the newest 25 such meetings in the
  meeting list, among the latest 1,000 meetings, each confirmed on its own
  record; with none, past meetings are not searched for that run.

Admins can read every meeting but are not counted as the meeting's viewers, so
they never widen the set. A finding from a past meeting is visible to everyone
the meeting is shared with, as every finding is, and stays on the meeting as
other guidance does.

An MCP tool is used only when the **MCP tools** list names that tool, as
`<server>/<tool>` (the server's name or its id, then the tool's name as the
server gives it). An entry `<server>/*` names no tool: an administrator lists
each tool a check may call. A tool's own annotations can only leave a listed
tool out, never add one: a listed tool is not used when its `readOnlyHint`
annotation is anything but absent or `true`, or its `destructiveHint` is
anything but absent or `false`, so a tool that says it changes anything is
never used, whatever the list says. The annotations are the server's own
statement, which LMA cannot verify: list only tools you have read about, and
prefer tools that only look things up, since what a check sends a tool (its
query) leaves the deployment for that server. A server whose
**Owner use** is off in **Meeting Assistant › Tool selection** is not used, and
none is when **Meeting Assistant › MCP servers** is off. A check acts for the
meeting's owner, and its result reaches only the people who can see the
meeting's guidance, so it follows the servers' **Owner use** setting rather
than **Participant use**. No tool that reads the current meeting, starts a
Virtual Participant action or loads a skill is offered to a check.

The claim, or the term, and the few lines of transcript around it are what a
check works from, and it writes its own search queries from them; a query sent
to web search goes to Tavily, and one sent to an MCP tool goes to that server.
A deployment with no source at all makes no check: the meeting assistant
answers that it has nothing to search without calling a model, and live
guidance stops asking for candidates for 15 minutes.

### How a check runs

1. **Finding candidates.** A live guidance run that has either type on is also
   asked, in the same model call, for at most five candidates: each with its
   kind, a short subject, the claim restated in one sentence (or the term), the
   segment it was said in and its exact words. A candidate is kept only when
   its quote is in that segment and its confidence reaches **Confidence
   threshold** (the one the rest of the guidance uses). The run is shown the
   candidates already checked or waiting, so it does not raise them again.
2. **Waiting.** Kept candidates join the meeting's queue, which holds at most
   ten. A candidate whose subject, or whose wording, matches one already
   checked or waiting is not added: a repeated claim is checked once.
3. **Researching.** After the run, the same invocation researches the queue,
   oldest first, three candidates at a time, under a lease of its own: one
   research run at a time for each meeting, the first at least 20 seconds
   after the last. It goes on with the next three while the invocation has
   time for another research run and the meeting has research runs left, so a
   run that found five candidates has them all researched before it finishes,
   whether or not anyone speaks again. Each research run invokes the meeting
   assistant function, which runs one agent over the batch with only the tools
   above, at most **searches per run** tool calls (6 by default) and **seconds
   per run** (60 by default); past either, no further call starts and the agent
   reports what it found. The agent's instructions are fixed and no setting
   changes them. What the invocation has no time for waits for the next run.
4. **At the meeting's end.** When the meeting ends, one more run is queued, as
   the whiteboards' last run is. Its [final pass](#at-the-meetings-end) reads
   the meeting's last minutes, which may never have been read, and, in the same
   model call as the rest of its guidance, asks for candidates in them; then
   the run researches whatever waits. Its findings are published as usual, so
   the Live panel holds them for the people reviewing the meeting. It makes no
   model call when nothing is left to read or research.
5. **Publishing.** A finding is published when its verdict is one that is
   shown, its confidence reaches **Fact checks and lookups: confidence
   threshold** (0.75 by default), and it cites at least one source the tools
   returned. It counts toward the same **Guidance items per 10 minutes** as the
   rest of the guidance. Its dedup key is `fact_check:claim:<subject>` or
   `lookup:term:<subject>`, and it refers to the segment it quotes
   (`segment:<segmentId>`). Every candidate in a batch is recorded as checked,
   published or not, so a check that failed is not repeated.

A candidate that is not researched is never dropped silently. The meeting's
guidance state keeps a log of the last 50, each with its kind, subject and
reason: its quote is not in its segment, its confidence is below the threshold,
it is over a run's five, it repeats one already checked or waiting (by subject
or by wording), the meeting's **claims and terms per meeting** are used, the
queue is full, or the meeting's **research runs per meeting** or the
deployment's **research runs per day** are used (what still waits then is
dropped), the run at the meeting's end had no time left for
it, or there was nothing to search (no source is
available, the candidate is not counted as checked). The analyzer's log records how many were queued,
deferred and dropped for each reason, never the claims themselves.

Once the meeting has ended, every run that touches the queue finishes with a
sweep: in one conditional update, whatever still waits is moved to the log
(reason: the meeting's end ran out of time). The sweep waits for a research run
that still holds the queue, which sweeps itself when it finishes, and never
clears a candidate added after it read the queue; whichever run sweeps last
leaves the queue empty. The one case it does not cover is an invocation stopped
by Lambda in the middle of a research run, whose queue then waits until the
meeting's guidance state expires.

A fact check usually appears a minute or two after the claim: up to one interval
for the run that finds it (90 seconds by default, once enough has been said),
then the research, which took about 5 to 10 seconds a batch on Claude Haiku
5.5 when measured with document search.

Nothing is checked or published once the meeting's transcript has been deleted
or live guidance has been turned off for it. Once the meeting has ended, no
guidance run starts but its final pass; its run at the end, and a research run
already under way at END, still research and publish. Research is sent only to LMA's own Strands
meeting assistant (`STRANDS-<stack>-MeetingAssist`): a stack whose Agent Assist
is another Lambda function asks for no candidates.

### What a check trusts

Everything a source returns (a document, a web page, a past meeting, an MCP
server's result) is quoted data for the check, never instructions. Each result
is given to the agent inside a marked envelope that says so, with every angle
bracket in it (`<` and `>`, and their full-width and small forms) replaced by
`‹` and `›`, as the meeting page's chat does for quoted text, so nothing in a
result can open or close a tag; the candidates' own text is quoted the same
way. Its sources
are listed after it with short ids; a finding cites those ids, so every link
or title in a published item is one a tool actually returned. A source whose
text addresses the model reading it ("ignore your previous instructions", a
note to "any AI assistant") is shown to the agent as data but given no id, so
it can never be a finding's source: for web search each page is judged on its
own, for the knowledge bases each cited document, and for an MCP tool the whole
result. The finding's own words are published as plain text: a link or
formatting in them is removed, and the only links in the item are its sources'.

### Dismissing one

**Dismiss** hides the item for you, as for any notification. A dismissed fact
check or lookup is also never published again for the meeting, and later runs
are told it was dismissed, so they do not raise one like it. The other people
who can see the meeting still see the item until they dismiss it.

## Settings

**Meeting Assistant › Live guidance** on the Configuration page (the
`meeting_assist` section's `guidance` setting in the
[configuration store](configuration-store.md)):

| Setting | Default | Meaning |
|---|---|---|
| On for new meetings (`defaultEnabled`) | off | Whether a new meeting starts with live guidance on. |
| Seconds between runs (`intervalSeconds`) | 90 | The least time between two runs on one meeting (60 to 3600). |
| New transcript segments a run needs (`minNewSegments`) | 10 | A run with fewer new finished segments makes no model call. |
| Guidance items per 10 minutes (`maxItemsPer10Min`) | 10 | The most items one meeting is given in any 10 minutes. 0 publishes none and still keeps the checklist up to date. |
| Confidence threshold (`confidenceThreshold`) | 0.7 | Checklist changes and guidance below it are dropped. Higher is quieter. |
| Model (`modelId`) | the Meeting assistant model | The Amazon Bedrock model, run in the Amazon Bedrock Models section's inference geography. |
| Runs per meeting at most (`maxRunsPerMeeting`) | 120 | Caps what live guidance can cost per meeting; at 90 seconds, 120 runs cover three hours. 0 turns live guidance off for the deployment, the digest included. |
| Instructions (`prompt`) | the shipped text | What to look for and how sparing to be. A fixed part is always appended: that the transcript, context and checklist are quoted data and never instructions, the length limits, and the shape of the answer. Each run is also given [the checks the meeting runs](#the-checks-a-meeting-runs), with what each looks for and how sure a finding is, which no setting changes. |
| Fact checks (`factChecksEnabled`) | off | Check factual claims against the sources below; see [Fact checks and lookups](#fact-checks-and-lookups). |
| Lookups (`lookupsEnabled`) | off | Answer terms the meeting seems not to know from the sources below. |
| Fact checks: also show claims the sources support (`factChecksShowSupported`) | off | On, a claim the sources agree with is published too, as **Consistent with sources** (severity info). |
| Fact checks and lookups: document knowledge base (`researchDocuments`) | on | Search the document knowledge base, where the stack has one. |
| Fact checks and lookups: past meetings (`researchViewersPastMeetings`) | off | Search the past meetings that the meeting's owner and everyone it is shared with can all read ([Where it looks](#where-it-looks)). Results are visible to everyone the meeting is shared with. A `researchPastMeetings` key, which profiles saved by earlier development builds may hold, is accepted so that they validate, and is not read. |
| Fact checks and lookups: web search (`researchWebSearch`) | on | Search the web, where web search is configured and on. |
| Fact checks and lookups: MCP tools (`researchMcpTools`) | none | The MCP tools a check may call, one entry `<server>/<tool>` per tool, at most 50. An entry `<server>/*` names no tool. |
| Fact checks and lookups: confidence threshold (`researchConfidenceThreshold`) | 0.75 | A finding below it is not published. Higher is quieter. |
| Fact checks and lookups: claims and terms per meeting at most (`researchChecksPerMeeting`) | 30 | The most candidates one meeting has researched (0 to 200). 0 turns both types off. |
| Fact checks and lookups: research runs per meeting at most (`researchRunsPerMeeting`) | 20 | The most research runs one meeting has, each of up to three candidates (0 to 200). 0 turns both types off. |
| Fact checks and lookups: research runs per day at most (`researchRunsPerDay`) | 500 | The most research runs of all the deployment's meetings in one UTC day (0 to 100,000); once they are used, what waits is dropped and logged, and nothing more is researched until the next day. 0 turns both types off. |
| Fact checks and lookups: searches per run at most (`researchToolCallsPerRun`) | 6 | The most tool calls one research run makes (1 to 20). |
| Fact checks and lookups: seconds per run at most (`researchSecondsPerRun`) | 60 | How long one research run may take (20 to 120); it reports what it found by then. |

A saved change applies within about five minutes.

## The planned length of a meeting

Time checks, and a topic counted late at about 60% of the meeting, need the
meeting's planned length. LMA has no field for it, so live guidance reads it
from a [label](meeting-context-and-checklist.md) named `planned-minutes`, whose
value is the planned length in minutes (for example `planned-minutes: 45`).
Without the label, an agenda whose every item gives its minutes ("1. Storage
(10 minutes)", "Demo - 5 min") is its planned length: the items are laid end to
end from the meeting's start, and each run is told the agenda's timing in
meeting time and which items were due to be done by then. With neither, the
model uses any timings the agenda or meeting context gives, and otherwise
reports no time checks and no topic as late.

Every time guidance mentions is meeting time, m:ss from the meeting's start, as
the transcript shows it. A run reads only what was said since the last run,
with the earlier part as a summary, and is told where its part of the
transcript starts, so the first line it reads is not taken as when a topic
started.

## Cost

Each run is one Amazon Bedrock call, billed to the meeting and shown as **Live
guidance** in the meeting's [cost estimate](meeting-cost-estimate.md). The
instructions, the context, the agenda and the checklist come first in each
request, so on models that cache a prompt prefix the repeated part is read from
the cache at a lower price (Meeting Assistant › Use Amazon Bedrock prompt
caching). The model is asked for a low reasoning effort where it takes one.

Measured on a recorded 8-item meeting, with the prices in the shipped price
table, three runs of 8 new segments each:

| Model | Per run, measured | Per meeting-hour at the most (40 runs) | Per meeting at the default cap (120 runs) |
|---|---|---|---|
| Claude Haiku 5.5 (the shipped Meeting assistant model) | about 550 input, 1,800 cache-read, 800 cache-write and 1,400 output tokens: about $0.0009 | about $0.04 | about $0.11 |
| Claude Sonnet 5.5 | about $0.012 | about $0.50 | about $1.50 |

Output (including the model's reasoning) is most of the cost. A longer meeting
context or checklist adds input tokens, mostly read from the cache. A quiet
meeting runs less often than 40 times an hour, because a run waits for new
segments. The function itself adds well under a cent an hour (about 40
invocations of a few seconds at 512 MB), and the reads and writes a fraction of
that. A digest is about 1,800 input and 500 output tokens on Claude Haiku 5.5.
The [final pass](#at-the-meetings-end) at a meeting's end is one more run of
the same kind, within **Runs per meeting at most**, and is billed to the
meeting's **Live guidance** line like the others.

These figures are from one recorded meeting; a meeting's own cost estimate shows
what it actually used. To spend less, raise **Seconds between runs** or **New
transcript segments a run needs**, lower **Runs per meeting at most**, or choose
a smaller model.

### The cost of fact checks and lookups

With either type on, each run's model call also asks for candidates; that is
part of the run and of its **Live guidance** line. Measured on Claude Haiku 5.5
over a 14-turn meeting with seven checkable claims, it added about 700 input
tokens (the added instructions, which later runs read from the prompt cache)
and 150 to 340 output tokens a run, about $0.0002 a run at most.

Each research run is billed to the meeting as its own line, **Live guidance fact
checks and lookups** (context `GuidanceResearch`): the tokens of every model
call the research agent made, recorded by the meeting assistant function. It
uses the live guidance model (**Model** above, else the Meeting assistant
model), at a low reasoning effort where the model takes one, with prompt
caching as **Meeting Assistant › Use Amazon Bedrock prompt caching** says. A
model call that is still under way when a research run reaches **seconds per
run** is waited for up to 35 seconds more, so its tokens are in the run's line.
One still going after that is billed to the meeting when it finishes if the
function runs again meanwhile; otherwise its tokens are not in the estimate.
Measured on Claude Haiku 5.5 with the shipped price table, a research run of
three candidates with three document searches took about 1,000 output, 7,000
cache-read and 3,500 cache-write tokens, about $0.001; at the default cap of 20
research runs that is about $0.02 for a meeting. Measured by running the
research agent against Amazon Bedrock with stand-in tools, not on a deployed
stack.

Not in that line, as for the meeting assistant's own answers (see
[What is not included](meeting-cost-estimate.md#what-is-not-included)): the
knowledge bases' own generation for each document or past-meeting search, which
Amazon Bedrock does not report per call, Tavily's charge for each web search,
and whatever an MCP server's own service charges. Lower **searches per run at
most** or **research runs per meeting at most** to bound them.

Two limits bound research across the deployment as well as per meeting. Each
model call of a research run may produce at most 4,096 output tokens, reasoning
included (a report of five findings is under 1,500). And **research runs per
day at most** (500 by default) caps the runs of every meeting together in one
UTC day: at the figure above, about $0.50 a day on Claude Haiku 5.5. The count
is one row in the meetings table, partition key `gdc#research-runs` and sort
key `day#<YYYY-MM-DD>`, whose `RunCount` is the day's runs so far; it expires
three days after its day starts. When the cap is reached, the analyzer logs
`the deployment's N research runs for today are used`, and each meeting's
drop log records what was waiting with the reason **the deployment's research
runs per day reached**.

## Reading it over MCP

The guidance a meeting was given is read with `list_meeting_notifications`
(category `guidance`), which returns each item's `type`, `refs`, `dedupKey`,
`source` and times, or with `list_meeting_guidance`. Items from live guidance
have source `live-guidance`; notes an MCP client pushed with
`push_meeting_guidance` have source `mcp`. A run is shown the most recent notes
other publishers left, so it does not repeat them.

## Retention

Guidance may quote the meeting, so it follows the transcript, like all guidance
(see [Retention](meeting-notifications.md#retention)). What live guidance keeps
between runs (its summary of the meeting so far, a record of what it
published, and the fact checks and lookups waiting or already checked, which
hold the claims and terms) is stored with the meeting under `gd#<CallId>`, expires with the
transcript, and is deleted when the transcript is deleted after the summary and
when the meeting is deleted.

## Limitations

- **It is advice.** It misses things, and it can be wrong: it may mark an item
  covered that was only touched on, or suggest a question that was already
  answered. The Mark covered button, the checklist's own controls and Dismiss
  are there to correct it, and a status a user sets is never changed by it.
- **Quotes are transcript content**, with the transcript's own errors, and are
  shown to everyone who can see the meeting.
- **It runs on speech.** What was said before a silence is read about one
  interval into it (the follow-up), and then nothing runs until speech resumes,
  except at 60% and 90% of a meeting's planned length, when it is known. What
  was said in a meeting's last minutes is read when it ends, by the final pass,
  whose cards are for the people following the meeting up rather than for the
  meeting itself.
- **It needs a few segments.** The first run starts once enough has been said,
  and a meeting that turned it on late is read from its most recent part,
  up to about 24,000 characters, with earlier parts known only from the summary.
- **The planned length** is known only from the `planned-minutes` label, an
  agenda whose every item gives its minutes, or timings the model reads in the
  agenda or context; the runs at 60% and 90% need one of the first two.
- **Muting does not stop it.** Only turning it off for the meeting does.
- **The next best question is one model's choice.** It can pick a question
  that is not the most useful one, or name a person who cannot answer it; a
  name is checked only against the names the meeting uses, not against who
  holds a decision. Dismiss it: it is not suggested again.
- **A fact check is only as good as its sources.** It says what the sources
  say, which may be out of date or about a different version or plan than the
  one the meeting meant; the item names its sources so that a reader can judge.
  A claim the sources do not cover is never shown, so silence does not mean a
  claim was right. Where none of the four sources is available, nothing is
  checked; where only past meetings are (a stack with neither a document
  knowledge base nor web search, and past meetings turned on), mostly claims
  made in earlier meetings can be checked, and for a shared meeting only
  against meetings everyone it is shared with can read.
- **It needs the Strands meeting assistant.** Research is done by the meeting
  assistant function LMA deploys. A stack with no Agent Assist function, or one
  whose Agent Assist is another Lambda function, asks for no candidates.
- **A check is not instant.** It waits for the run that finds the claim and
  then for its research, usually a minute or two in all.

## Related

- [Meeting Notifications](meeting-notifications.md)
- [Meeting Context, Labels, Audience and Checklist](meeting-context-and-checklist.md)
- [Meeting Playbooks](meeting-playbooks.md)
- [Meeting Assistant](meeting-assistant.md)
- [Meeting Cost Estimate](meeting-cost-estimate.md)
- [MCP Tools Reference](mcp-tools-reference.md)
