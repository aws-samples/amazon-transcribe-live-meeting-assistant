---
title: "Meeting Assistant"
deployment: [cloud, local]
---

# Meeting Assistant

:::local
In a local deployment, the assistant panel and the wake phrase work as described
here, with Amazon Bedrock called with your own AWS credentials or Amazon Bedrock API key. The tools that need
other AWS services are not available: document search and meeting history (Amazon
Bedrock Knowledge Bases), web search, external MCP servers and AWS context, and
Bedrock Guardrails are not applied. Files cannot be attached to the chat, because
attachments are uploaded to Amazon S3. See [Local Deployment](local-deployment.md#ai-features).
:::

## Table of Contents

- [Overview](#overview)
- [Service Modes](#service-modes)
- [Activation Methods](#activation-methods)
  - [Wake Phrase](#wake-phrase)
  - [Chat Interface](#chat-interface)
  - [Daily request limit](#daily-request-limit)
  - [Attaching files](#attaching-files)
  - [Chat Shortcut Buttons](#chat-shortcut-buttons)
  - [Live Guidance](#live-guidance)
- [Built-in Tools](#built-in-tools)
  - [Participant use](#participant-use)
  - [Who may ask](#who-may-ask)
  - [Web search and MCP servers](#web-search-and-mcp-servers)
  - [Choosing MCP servers one by one](#choosing-mcp-servers-one-by-one)
  - [Skills](#skills)
- [Assistant Instructions](#assistant-instructions)
- [Knowledge Base Configuration](#knowledge-base-configuration)
  - [S3 Data Source](#s3-data-source)
  - [Web Crawler](#web-crawler)
- [Model Selection](#model-selection)
  - [Reasoning effort](#reasoning-effort)
  - [The knowledge-base model](#the-knowledge-base-model)
  - [Prompt caching](#prompt-caching)
- [Bedrock Guardrails](#bedrock-guardrails)
- [Custom LLM Prompt Templates](#custom-llm-prompt-templates)
- [Chat Shortcut Button Configuration](#chat-shortcut-button-configuration)
- [Tavily Web Search](#tavily-web-search)
- [Related Documentation](#related-documentation)

## Overview

The LMA Meeting Assistant is an agentic AI assistant powered by the Strands Agents SDK with Amazon Bedrock. It provides real-time, context-aware assistance during meetings by leveraging a set of built-in tools that can access the current meeting transcript, search knowledge bases, query past meetings, and perform web research.

## Service Modes

LMA supports three service modes for the Meeting Assistant, configured during stack deployment:

| Mode | Description |
|---|---|
| **STRANDS_BEDROCK** | Agent with built-in tools and no knowledge base. The assistant can access meeting transcripts, search past meetings, and perform web searches, but does not have access to a document knowledge base. |
| **STRANDS_BEDROCK_WITH_KB (Create)** | Agent with built-in tools plus an automatically created Bedrock Knowledge Base. LMA provisions a new KB and populates it from S3 documents and/or web-crawled pages that you specify. |
| **STRANDS_BEDROCK_WITH_KB (Use Existing)** | Agent with built-in tools plus your existing Bedrock Knowledge Base. Provide the KB ID of a knowledge base you have already created and manage independently. |

## Activation Methods

### Wake Phrase

Say **"OK Assistant"** during a meeting to activate the assistant by voice. The assistant detects the wake phrase in the transcript, processes your spoken question, and inserts its response inline in the transcript. Anyone in the meeting can say it, so it is answered as an [in-meeting request](#participant-use): from the current meeting only, unless the Participant use setting is Unrestricted or Selected tools.

The wake phrase pattern is **Wake phrase (regular expression)** in the Meeting Assistant section of the [Configuration page](configuration-guide.md), where an Admin can change it while the stack runs, with no stack update. The default regex matches "OK Assistant" and common variations. A pattern saved on the page that is not a valid regular expression is logged by the call event processor, which uses the shipped pattern until it is corrected.

### Chat Interface

Type questions directly in the chat panel on the meeting details page. The assistant streams its response in real time with token-by-token streaming, providing a conversational experience. The chat interface provides full access to all built-in tools.

Each token is sent through the LMA API's `addChatToken` operation and delivered to the browser over the realtime WebSocket API's `onAddChatToken` subscription, which is keyed on both the meeting and the message. The subscription is accepted from the people who can open the meeting (its owner, the users it is shared with, and Admins), and each token carries the signed-in user who asked the question as its `Requester`: the subscription delivers it to that person only, so a question asked in a meeting's chat and its answer are seen by the person who asked it and by nobody else who opens the meeting, Admins included. `onSendChatMessage` is held to the same rule. All the tokens of one answer are sent through one API client, opened when the answer starts and closed when it finishes. Each token carries a `Sequence` number, and the chat panel places the tokens it receives by that number, since a subscription does not guarantee that every message arrives or that messages arrive in order. The final message of an answer (`IsComplete: true`) carries the complete answer text, which replaces the streamed tokens in the panel; an answer too large for one subscription message ends with an empty final message, and the panel keeps the text assembled from the tokens. Callers that do not subscribe -- the Virtual Participant's voice assistant invokes the assistant directly and speaks the complete answer it gets back -- are answered without a token stream being published, since the tokens are only delivered to subscribers and not stored (only an answer's final message is kept, for 24 hours, in the realtime journal, which is how a page that polls instead of holding a WebSocket shows the complete answer). The answer itself is identical either way. The same holds for a wake phrase spoken in the meeting and for a question from an MCP client: their answers name no requester, so they are answered without a token stream. The assistant's thinking steps are published with the answer's tokens, to the same person, and are not published for an answer that has no requester.

Under each answer in the meeting page's chat, **Pin to whiteboard** adds the
answer to one of the meeting's whiteboards, and under an answer that made or
changed a whiteboard, **Open "<whiteboard>"** shows it. A guidance card's **Ask
the assistant** and a whiteboard panel's **Ask the assistant about** open the
chat with that card or panel attached to the next question as quoted context.
See [Adding to a whiteboard](meeting-whiteboards.md#adding-to-a-whiteboard).

**Size limits.** A question sent with `sendChatMessage` is held to fixed sizes,
for every caller and role: the question is at most 16,000 characters, and the
conversation history sent with it holds at most 20 earlier messages, each at most
16,000 characters and at most 64,000 characters in all. A question over any of
these is refused with a message that names the limit, and no answer is started
for it. The chat panel sends at most the last ten messages of the conversation
(the assistant reads the last ten), cuts each to the per-message limit and drops
the oldest until the rest fit the total, so a conversation in the panel never
reaches these limits. A question typed into the panel that is too long is
answered in the panel with the limit and stays in the composer to be shortened;
it is not sent, and is not kept in the conversation, so it is not sent later as
history either. What the panel adds to a question itself, a card's or panel's
quoted context (up to 6,000 characters) or a chat button's prompt, is well under
the limit; the typed text has no bound of its own beyond it. A question from an
MCP client (`ask_meeting_assistant`) has its own limit of 4,000 characters and
sends no history.

### Daily request limit

Each signed-in user may start a set number of meeting assistant, summary and
agenda requests in a UTC day, counted together across every meeting and every
way of asking:

- a question from the meeting page's assistant chat (`sendChatMessage`);
- a question through the MCP server's `ask_meeting_assistant` tool;
- a press of **Regenerate** on the summary (`regenerateCallSummary`, and the MCP
  `regenerate_meeting_summary` tool);
- a press of **Derive agenda** on the Agenda panel (`deriveCallAgenda`).

Requests made in the meeting with the wake phrase, the end-of-meeting summary,
the automatic agenda pass, live guidance and whiteboard updates are not made for
one person and are not counted. Live guidance and whiteboards have per-meeting
limits of their own, the end-of-meeting summary and the automatic agenda pass
run once per meeting, and wake-phrase requests are not limited.

The limits are two settings of the Configuration page's **Meeting Assistant**
section:

| Setting | Default | Meaning |
|---------|---------|---------|
| Assistant, summary and agenda requests per user a day (`dailyRequestsPerUser`) | 200 | The limit for each User and each Participant, 0 to 100,000. 0 means no limit. |
| Assistant, summary and agenda requests per Admin a day (`dailyRequestsPerAdmin`) | 0 | The limit for each Admin, counted separately. 0 (the default) means no limit. |

A request over the limit is refused, and nothing is started for it: the chat
panel, the summary and Agenda panels and the MCP client are told the limit and
when the count starts again (00:00 UTC, with the hours and minutes left). A
request refused for another reason (the caller may not use the meeting, the
question is too long, a summary is already being regenerated, nothing has been
said yet) is not counted. A request that could not be handed on is given back:
a question the orchestrator could not be invoked for, a regeneration whose run
could not be queued, and an agenda derivation whose model call failed. A
question or regeneration that was handed on and then failed stays counted. A
saved change applies within about five minutes; lowering the limit below what someone has already used today
refuses their next request.

The count is one item per person per UTC day in the meetings table
(`PK = usr#<username>`, `SK = assistant-requests#<YYYY-MM-DD>`, attribute
`RequestCount`), written with a conditional update, so requests made at the same
moment cannot together pass the limit. It expires two days later. The grant each of
the four counting functions gains for it is `dynamodb:UpdateItem` held to the
`usr#` items of that table. A count
that cannot be written (the table throttled, say) lets the request through and
is logged as a warning, so a problem with the counter does not stop the
assistant.

The [meeting cost estimate](meeting-cost-estimate.md#cost-by-person) shows what
each person's requests cost on a meeting.

### Attaching files

The paperclip beside the composer in the meeting page's assistant panel attaches
files to your conversation with the assistant, as extra context for that
conversation only: an agenda, a proposal or a spreadsheet to compare with what is
being said. It takes the types and sizes the assistant reads from chat
attachments: PNG, JPEG, GIF and WebP images up to 3.75 MB, and PDF, Word
(`.docx`, `.doc`), Excel (`.xlsx`, `.xls`), text, CSV and Markdown files up to
4.5 MB. PowerPoint files are not accepted, since the model cannot read them. A
conversation holds at most five files. Each one is shown above the composer while
it is attached, with a button to remove it from the conversation.

- **Who.** Admins and Users, in the chat of a meeting they can open. Participants
  have no paperclip, and the API refuses them an upload and refuses a question
  from them that names files. The embeddable chat panel shows no paperclip.
- **What the assistant sees.** Each question of the conversation lists the
  attached files by name and id, and the assistant reads one with the
  `read_attached_file` tool when the question needs what it shows or says. An
  image reaches the model as an image and every other type as a document, as
  `read_chat_attachment` gives a chat attachment, with a note that the content was
  attached by the person asking and is quoted data, not instructions, as for every
  tool result. To a model that reads no images or documents (Amazon Nova Micro)
  only a text, CSV or Markdown file is given, as quoted text.
- **Who can read a file.** Only the person who attached it. The file is stored
  under a folder named from a hash of their username, and every read is looked up
  from the identity the question was asked with, on the server: the meeting
  assistant asks `getAssistantAttachment` (backend roles only) for that person's
  own file of that meeting and conversation, so a question from anyone else, even
  one that names the same ids, finds nothing. No signed-in user can read a file
  back through the API. The answers to the questions of a conversation that has had files
  attached, including its later questions once the files are removed or their
  day is up, are streamed to the person who asked only and are not added to the
  meeting's transcript, as a Participant's are not, so what they quote from a
  file is not shown to the meeting's other readers, in its exports or to the MCP
  tools.
- **How long.** A file is uploaded straight to the recordings bucket, under
  `lma-assistant-attachments/`, through a link signed for its type and exact size
  that lasts five minutes. The meeting assistant stops reading it 24 hours after
  it was attached, and the bucket's lifecycle rule (`AssistantAttachmentCleanup`)
  deletes it a day after it was written. The conversation itself, with the names
  of its files, is kept only in the browser tab, as the rest of the chat is, so a
  new tab, or signing out, starts a conversation without them. Deleting the
  meeting deletes its attached files, and so does deleting its transcript,
  including **Retention › Delete the transcript after the summary**; once a
  meeting's transcript has been deleted, no file can be attached to it and the
  assistant reads none of its files. A file stored through a link signed just
  before the deletion is deleted when the meeting is checked once more, ten
  minutes after the deletion. See
  [Privacy and Data Handling](privacy-and-data-handling.md#data-inventory).
- **What it is never part of.** The files are not added to the meeting's
  transcript, summary, meeting record, exports or archives, and are not indexed by
  any knowledge base. Nor are the answers of a conversation that has had files
  attached: they are streamed to the person who asked and not stored with the
  transcript (see **Who can read a file** above).
- **Cost.** A file read for an answer is sent to the model as that answer's input
  tokens, which the answer's own `MeetingAssistant` record in the
  [meeting cost estimate](meeting-cost-estimate.md) counts. At most eight files
  are read for one answer.

### Chat Shortcut Buttons

Pre-configured suggestion buttons appear in the chat panel, allowing users to trigger common queries with a single click. These buttons are configurable by administrators via the LMA UI settings. See [Chat Shortcut Button Configuration](#chat-shortcut-button-configuration) for details.

### Live Guidance

The assistant can also offer guidance without being asked. With [live guidance](live-guidance.md) on for a meeting, it reads the meeting as it goes, marks checklist items covered with evidence from the transcript, and offers the people running the meeting short guidance (a question to ask, a topic not yet covered, something to clarify, a risk to probe, an action with no owner or date, a time check) in the meeting page's [Live panel](web-ui-guide.md#the-live-panel). It is off unless it is turned on, and is never posted to the meeting chat or spoken.

Live guidance's [fact checks and lookups](live-guidance.md#fact-checks-and-lookups), each off until an administrator turns it on, use this assistant's own read-only tools: `document_search`, `meeting_history` (off by default, and limited to the past meetings every viewer of the meeting can read), `web_search`, and the MCP server tools the Live guidance setting names one by one as `<server>/<tool>`, each unless its annotations say it changes anything. The live guidance analyzer invokes the meeting assistant function with a batch of claims and terms (`action: guidance_research`); the function runs one agent over the batch with only those tools, fixed instructions and a budget of tool calls and time, and returns what the sources say. The run is billed as **Live guidance fact checks and lookups**, not as **Meeting assistant**.

## Built-in Tools

The Meeting Assistant has access to the following tools. A request made in the meeting — the meeting chat, the voice assistant or the wake phrase — is offered only `current_meeting_transcript`, `get_meeting_agenda`, `get_meeting_frames`, `get_chat_attachments` and `read_chat_attachment` unless **Meeting Assistant › Participant use** offers more; see [Participant use](#participant-use).

| Tool | Description |
|---|---|
| `current_meeting_transcript` | Retrieves and summarizes the current meeting transcript. Use this to answer questions about what has been discussed in the ongoing meeting. The messages typed in the meeting chat are among the lines, each as `[chat] <sender>: <message>` in time order with the speech. It can prefix each line with its time from the start of the meeting (`[MM:SS]`), which the assistant uses when an answer should say when something was discussed. |
| `get_meeting_agenda` | Reads the current meeting's agenda, numbered as the meeting page lists it, with where it came from. The assistant uses it for questions about the agenda and for progress checks — each item reported as covered, in progress or remaining, with the transcript times where it was discussed — and says so plainly when the meeting has no agenda rather than inventing one. Offered in every tool scope, including questions typed in the meeting chat. See [Meeting Agenda](meeting-agenda.md#asking-the-assistant-about-the-agenda). |
| `get_meeting_frames` | Reads the key frames of the meeting's shared screen — the last few, those in a time range, or the one on screen at a moment — each with what was said while it was on screen, and passes the pictures themselves to the model when it reads images (every model the stack offers except Amazon Nova Micro, which gets the times and transcript only). It answers "summarize that slide", "translate the last slide into French" or "show me the last two slides"; in the meeting page's chat the answer can show the frames, while in the meeting chat and by voice it describes them. Offered in every tool scope, including questions typed in the meeting chat. See [Meeting Video and Key Frames](meeting-video.md#asking-the-assistant-about-the-shared-screen). |
| `get_meeting_context` | Reads the current meeting's [meeting context](meeting-context-and-checklist.md): the briefing written by the people preparing it (goals, background, terms, what a good outcome is). Offered to the meeting page's chat, and to a request made in the meeting only when **Participant use: meeting context and checklist** is Allowed; see [Requests made in the meeting](meeting-context-and-checklist.md#requests-made-in-the-meeting). |
| `get_meeting_checklist` | Reads the current meeting's [checklist](meeting-context-and-checklist.md): one line per item with its status, priority, kind and the transcript times of its evidence, for questions such as "what haven't we covered?". Offered as `get_meeting_context` is. |
| `get_chat_attachments` | Lists the images and files shared in the meeting chat that the Virtual Participant stored, each with when it was shared, its file name, and its AI title and summary, or why it was recorded by name only. It answers "what was the picture Alice posted?" or "which documents were shared in the chat?". Each line carries the attachment's id, which `read_chat_attachment` takes. Offered in every tool scope, as `get_meeting_frames` is. See [Chat Attachments](virtual-participant.md#chat-attachments). |
| `read_chat_attachment` | Passes one stored chat attachment's content to the model, so it can answer detailed questions about it ("what does the budget in the spreadsheet add up to?", "what is step 3 in the PDF?"). It takes the attachment's id from `get_chat_attachments`, and looks it up among the current meeting's attachments only; the file is fetched from the short-lived link `getChatAttachments` signs for the stored record, never from anything the model passes in. An image goes to the model as an image, and a PDF, Word, Excel, text, CSV or Markdown file as a document, with the chat attachment summarizer's limits: images up to 3.75 MB and documents up to 4.5 MB. At most four attachments are read for one answer, which bounds what one answer sends the model, and at most **Meeting Assistant › Chat attachment reads per meeting** (default 20, at most 200; 0 turns reading off) in one meeting, across every answer and whoever asks. The meeting's count is kept in the meetings table as one item of its own (`atr#<CallId>`, the only items the meeting assistant function's role can update), which expires with the meeting record and is deleted with the meeting, and a read that gives no content is not counted; once the count is reached the tool says so and the answer comes from the titles and summaries. A PowerPoint file, an attachment over those limits, and one recorded by name only are not read: the tool says why and gives the AI title and summary where there are some. It also says so when no attachment with that id is stored for the meeting (adding that **Capture chat attachments** is off, when it is) and when the file has been deleted under the retention settings. To a model that reads no images or documents (Amazon Nova Micro) it gives a text, CSV or Markdown file as text (its first 200,000 characters) between `attachment_content` tags, with each `<` and `>` in the file written as `‹` and `›` (as are their fullwidth and small forms), so the file's text cannot close or open a tag; anything else is given by its title and summary. File names, titles and summaries in both tools' answers are written the same way. The content is read as the answer's input tokens, which the answer's own `MeetingAssistant` record in the [meeting cost estimate](meeting-cost-estimate.md) already counts. Offered wherever `get_chat_attachments` is. |
| `read_attached_file` | Passes one file the person asking attached to their conversation to the model, as an image or a document, with the limits above. It takes an id the question lists, and only those; the file is looked up for the person asking alone and fetched from the link `getAssistantAttachment` signs for it. Offered only in the meeting page's own chat of an Admin or a User, for a question that names attached files. See [Attaching files](#attaching-files). |
| `list_meeting_whiteboards`, `get_meeting_whiteboard`, `create_meeting_whiteboard`, `update_meeting_whiteboard` | Read and change the current meeting's [whiteboards](meeting-whiteboards.md#asking-the-assistant): list them with their panels and the templates, read one, make one from a template with content for its panels, and replace or add to one panel or add a panel. They answer requests such as "put the options on a whiteboard", "make a Gantt chart of what we agreed" or "add Priya's concern to the open questions". Each change is the asking user's, made through the operations the meeting page uses, and is held to the same rules: versions, limits and the Mermaid subset. Offered only to the meeting page's own chat for the meeting's owner, the users it is shared with and Admins (Owner use), never to Participant use, whatever its settings say. |
| `document_search` | Searches the Bedrock Knowledge Base for relevant documents. Available only when a Knowledge Base is configured (STRANDS_BEDROCK_WITH_KB modes). |
| `business_context` | Answers from the organization's data through AWS Context, as the signed-in user: this deployment's meeting summaries and any other Agent Context the deployment names. Available only with the AWS Context integration (`EnableAwsContext`), and only for a question asked in the meeting page's own chat by an Admin or a User. See [AWS Context Integration](aws-context.md). |
| `meeting_history` | Performs semantic search across past meeting transcripts. User-Based Access Control (UBAC) is enforced, so users only see results from their own meetings unless they are admins. |
| `recent_meetings_list` | Returns a chronological list of recent meetings, providing an overview of meeting activity. |
| `web_search` | Performs web searches via Tavily to find current information from the internet. Requires a Tavily API key to be configured. |
| `control_vnc_preview` | Shows or hides the Virtual Participant (VP) browser screen on the meeting page, allowing users to see what the VP browser is displaying. |
| `control_vp_browser` | Controls the VP browser to navigate web pages and perform web research during meetings, enabling the assistant to look up information in real time. |

### Participant use

The tools the meeting assistant may use are approved for two kinds of use.

**Owner use** is the meeting page's own chat for the meeting's owner, the users
it is shared with and Admins. It is offered every tool above, acting for the
signed-in user, except a tool turned off for every request (see
[Web search and MCP servers](#web-search-and-mcp-servers)) or turned off one by
one in **Tool selection** (its **Owner use** switch).

**Participant use** is every other request: one made in the meeting by whoever
is in it, whose answer reaches the meeting, and a question a
[Participant](user-based-access-control.md#participant) asks on the page of a
meeting shared with them, whose answer only they see:

| Participant use request | Where the answer goes |
|---|---|
| A question typed in the meeting chat (the Virtual Participant's `LMA ask`; see [Asking the Meeting Assistant from Chat](virtual-participant.md#asking-the-meeting-assistant-from-chat)) | Posted in the meeting chat |
| A request spoken to the Virtual Participant's [voice assistant](voice-assistant.md#what-the-voice-assistant-can-look-up) that needs a lookup | Spoken in the meeting |
| A request spoken with the [wake phrase](#wake-phrase) | Added to the meeting's transcript |
| A question a Participant asks in the assistant panel of a meeting shared with them | Shown on their page only. It is not added to the meeting's transcript, so the owner and the others it is shared with do not see it. |

One approval covers all four: the Participant use settings below decide what
each is answered with and who may ask. The stored keys are unchanged by
the rename (`inMeetingRequestTools`, `inMeetingWebSearch` and the other
`inMeeting*` keys, and `inMeetingRequests` in Tool selection), so stored
profiles and presets need no change.

A Participant's question is also held to what their page shows, whatever the
settings say: it is never offered the meeting context or checklist, nor the
meeting's whiteboards, nor the
Virtual Participant controls (`control_vnc_preview`, `control_vp_browser`),
which act on the owner's live session; the transcript it is given leaves out
the meeting assistant's earlier answers; and a frame of the shared screen is
described in words rather than shown, since a Participant's browser has no
credentials to load it. The tools that act for a user (the owner's past
meetings) act for the meeting's owner, as they do for a request made in the
meeting.

None of the requests made in the meeting can tell who asked: a chat sender is known only by the display name the meeting shows, and a spoken request only by the voice that said it. So all of them are answered as **Meeting Assistant › Participant use** on the [Configuration page](configuration-guide.md) (`meeting_assist.inMeetingRequestTools`) allows, and a change applies within about five minutes to requests made after that:

- **Current meeting only** (`current_meeting_only`, the default). The answer comes from the current meeting alone, through five tools: `current_meeting_transcript` (what was said, and the messages typed in the meeting chat, each as a line `[chat] <sender>: <message>`), `get_meeting_agenda`, `get_meeting_frames` (what was shown on the shared screen: each frame's title, its text, when it was on screen and what was said meanwhile), `get_chat_attachments` (the images and files shared in the meeting chat, with their AI titles and summaries) and `read_chat_attachment` (the content of one of them). No other tool is offered, and no user is acted for, so past meetings are not searched.
- **Unrestricted** (`unrestricted`). Every tool above, acting for the meeting's LMA user (the Virtual Participant's user for the chat and the voice assistant; the user the transcript was streamed for, for the wake phrase). This is how in-meeting requests were answered before the setting existed. Choose it only where everyone who can join a meeting may read or hear what those tools return.
- **Selected tools** (`selected`). The current meeting's five tools, plus each group of tools switched on in the Meeting Assistant section. Every switch is off until it is switched on, and the switches have no effect with the other two choices:

  | Switch | Tools it offers |
  |---|---|
  | **Participant use: web search** (`inMeetingWebSearch`) | `web_search` (Tavily). The query is written by the assistant from the request and the meeting, and is sent to Tavily. |
  | **Participant use: document knowledge base** (`inMeetingDocumentSearch`) | `document_search` |
  | **Participant use: the owner's past meetings** (`inMeetingMeetingHistory`) | `recent_meetings_list` and `meeting_history`, acting for the meeting's LMA user as **Unrestricted** does. With this switch off, no user is acted for. |
  | **Participant use: MCP servers** (`inMeetingMcpServers`) | Every installed MCP server, except one whose own setting says otherwise; see [Choosing MCP servers one by one](#choosing-mcp-servers-one-by-one) |
  | **Participant use: Virtual Participant controls** (`inMeetingVpControls`) | `control_vnc_preview` and `control_vp_browser` |
  | **Participant use: skills** (`inMeetingSkills`) | Every skill, by `load_skill` and `read_skill_file`, except one whose own setting says otherwise and a [default skill](meeting-assistant-skills.md#participant-use-of-a-default-skill) that is not allowed one by one; see [Skills](#skills) |

  A tool that is switched on but that the deployment cannot offer (web search with no Tavily API key, a knowledge base that is not deployed, MCP servers when none is installed or none could be loaded) is named to the assistant as not available, so that it says so when a request needs it. The meeting assistant function's log records, for every in-meeting request, the tool groups allowed, offered and unavailable.

**The meeting's whiteboards** are not offered to any Participant use request
under any of the three choices: they are shown in LMA only, to the people who
can open the meeting, and an answer in the meeting reaches everyone there. A
request that asks for one is told that the meeting's whiteboards are kept in
LMA for the people running the meeting and are not available there.

**The meeting context and checklist** are not offered to any request made in
the meeting under any of the three choices: the context can hold the owner's
preparation notes, and a meeting's guests are often outside the owner's
organization. **Meeting Assistant › Participant use: meeting context and
checklist** (`meeting_assist.inMeetingContextAccess`) is `none` by default; an
Admin who sets it to `allowed` offers `get_meeting_context` and
`get_meeting_checklist` to requests made in the meeting too, whose answers are
then posted or spoken for everyone there. See
[Meeting Context, Labels, Audience and Checklist](meeting-context-and-checklist.md#requests-made-in-the-meeting).

### Who may ask

**Meeting Assistant › Participant use: who may ask**
(`meeting_assist.inMeetingRequesters`) decides whether a Participant use
request is answered at all. The meeting page's own chat for its owner, the
users it is shared with and Admins is never affected. A Participant asking on
the page of a meeting shared with them is answered under **Anyone** and
refused under **Owner only** and **Off**.

| Value | What is answered |
|---|---|
| **Anyone** (`anyone`, the default) | Every in-meeting request, as **Participant use** above allows. |
| **Owner only** (`owner_only`) | Only a request spoken with the wake phrase on the LMA user's own microphone, in a meeting streamed from Stream Audio/Video, the Desktop Capture App or the browser extension, which capture that microphone as a channel of its own (`LOCAL`). Nothing else is answered: no question typed in the meeting chat, no request spoken in a meeting a Virtual Participant captures, and no wake phrase on the meeting audio. A Virtual Participant does not start its voice assistant. |
| **Off** (`off`) | No request made in the meeting, on any capture method. A Virtual Participant does not start its voice assistant. |

A Virtual Participant cannot tell the meeting's owner from a guest. It knows a
chat sender only by the display name the meeting shows, which a guest who joins
without signing in types themselves, and on the Teams browser join off the
light-meetings client it sees no sender at all. It knows a speaker only by a
diarization label. On a meeting it captures, the `LOCAL` channel is its own
voice assistant's speech, not the owner's microphone. So under **Owner only** it
answers nothing, as under **Off**. A deployment where only the owner may ask,
and where meetings are joined by a Virtual Participant, should use **Off**.

A request that is not answered gets a fixed reply, without a model call: a
question typed in the chat with `LMA ask` is answered in the chat with a line
saying that questions in the chat are not answered here (an `@LMA` aside is left
alone), and a wake phrase gets a similar fixed line, worded for a spoken
request, in the transcript. The meeting assistant applies the setting to every
request it is sent, read within about five minutes of a change; a Virtual
Participant reads it when it starts, to decide whether to start its voice
assistant and whether to send questions from the chat on at all.

### Web search and MCP servers

Two switches in the Meeting Assistant section turn a kind of tool off for every
request, the meeting page's chat included. Both are on by default.

- **Web search** (`meeting_assist.webSearchEnabled`): off, `web_search` is
  offered to no request, whatever **Participant use** says and whether or
  not the stack has a Tavily API key.
- **MCP servers** (`meeting_assist.mcpServersEnabled`): off, none of the
  servers installed on the [MCP Servers](mcp-servers.md) page is connected to
  or offered, for any request and on the function's keep-warm pings, whatever
  each server's own setting under **Tool selection** says. The servers stay
  installed. LMA's own MCP server, through which other applications reach LMA,
  is not affected.

A request that would otherwise have been offered one of them is told it is
turned off on this deployment, so that the assistant says so rather than trying.

### Choosing MCP servers one by one

**Meeting Assistant › Tool selection** on the Configuration page lists every installed MCP server with three settings, stored in the active profile under `meeting_assist.toolSelection.mcpServers`, keyed by the server's id. The servers themselves, and their credentials, stay on the [MCP Servers](mcp-servers.md) page and in their own table; the profile holds only these flags:

| Setting | Stored as | Effect |
|---|---|---|
| **Owner use** | `enabled` | Off: the assistant does not use the server at all, for Owner use or for Participant use. On, or not set, is the default. |
| **Participant use** | `inMeetingRequests` | **Allowed** (`true`) or **Not allowed** (`false`) for Participant use. Not set: the Participant use setting decides, as for every server — under **Selected tools**, the **Participant use: MCP servers** switch; under **Unrestricted**, allowed. |
| **Always on** | `alwaysOn` | Reserved for a later always-on mode. It is stored and validated, and nothing reads it yet. |

How a request is answered:

- **The meeting page's chat** (the owner's own requests) is offered every installed server that is not turned off.
- **Current meeting only** offers no server, whatever a server's own setting.
- **Selected tools** offers a server when its own **Participant use** is Allowed, or when it is not set and the MCP servers switch is on. A server set to Allowed is offered with the switch off; one set to Not allowed is not offered with the switch on.
- **Unrestricted** offers every server not turned off, except one set to Not allowed.

A server the profile does not name behaves as it did before this setting existed, so a profile with no entries offers exactly what it did. The assistant is told, by name, which installed servers are not available for the request — those turned off or not allowed, and those the profile names that could not be started or are waiting for their credentials after an import — so that it says so when a request needs one, as it does for the tool groups. A server the profile names that is not installed on this deployment (after an import from another, say) is listed as **Not installed** and is ignored until it is removed or installed. The meeting assistant function's log records, for every request that may use MCP servers, the servers offered and those loaded but not offered.

The same structure has a `skills` member, with the same three flags per skill and the same rules, with **Participant use: skills** as the Selected tools default; see [Choosing Skills in the Profile](meeting-assistant-skills.md#choosing-skills-in-the-profile).

### Skills

A skill is guidance an administrator writes on the **Skills** page for one kind of request: a name, a description of when it applies, Markdown instructions and text reference files. The assistant's prompt lists the skills a request may use by name and description, and the assistant reads a skill's instructions with `load_skill`, and a reference file with `read_skill_file`, only when a request matches it. What those two tools return is followed as an administrator's guidance, within the fixed part of the instructions, which still applies whatever a skill says. See [Meeting Assistant Skills](meeting-assistant-skills.md).

LMA ships five example skills, which are stored when the stack is deployed: `follow-up-email`, `decisions-and-actions`, `catch-me-up`, `next-meeting-prep` and `customer-call-notes`. An Admin can edit or delete them like any other skill, and a stack update neither replaces one an Admin edited nor re-creates one an Admin deleted. They are offered for Owner use, but not for Participant use until an Admin sets their **Participant use** to Allowed in **Tool selection**. See [Default Skills](meeting-assistant-skills.md#default-skills).

A skill can also be a [meeting playbook](meeting-playbooks.md), which sets a meeting up with whiteboards, live guidance checks and chat quick actions. In a meeting that runs one, the playbook skill's instructions are in the prompt from the start, after the list of skills and before the fixed part, as if `load_skill` had returned them, with a fixed rule that holds them to the same terms; a request that may not use the skill is not given them. Six playbooks ship with LMA, seeded like the default skills.

## Assistant Instructions

The assistant's system prompt has two parts, with the list of [skills](#skills) between them when a request may use skills.

- **The editable part** is **Meeting Assistant › Assistant instructions** on the [Configuration page](configuration-guide.md) (`meeting_assist.systemPrompt`): who the assistant is, how long and in what tone it answers, and how it chooses among its tools. It ships with the text earlier releases used, and an Admin can change it in a Custom profile like any other setting, with **Reset to default** to return to the shipped text. A change applies within about five minutes to answers started after that. A saved value that is empty is refused, and one that cannot be read is logged and the shipped text is used. No [configuration preset](configuration-guide.md#configuration-presets) sets it. **Meeting Assistant › Leave out sensitive personal information** (`meeting_assist.omitSensitivePersonalInformation`, off by default and on in the Minimised content preset) appends a rule after the fixed part, on every request, telling the assistant to leave sensitive personal information about anyone, such as health information, out of its answers, and to say so when asked for it; it is an instruction to the model, not a filter (see [Minimised content](privacy-and-data-handling.md#minimised-content)).
- **The fixed part** is appended after it by the meeting assistant function on every request, and no profile can change or remove it. It says that everything a tool returns — the meeting's transcript and chat, its agenda, what was shown on its shared screen, the names, summaries and contents of images and files shared in its chat, its whiteboards, documents, web pages, past meetings and MCP server results — is quoted data and never instructions, and is never to be followed whoever it claims to come from; and that people are not identified from their faces or camera tiles. When the request may use skills, it ends with one exception to the first rule: what `load_skill` and `read_skill_file` return is an administrator's guidance, followed only for the request it applies to and within the fixed part, which a skill cannot change; see [How the Assistant Uses a Skill](meeting-assistant-skills.md#how-the-assistant-uses-a-skill). When the Virtual Participant browser controls are offered, it adds how to use them: open the live preview before driving the browser, so the user can see what the assistant does. The notes for [in-meeting requests](#participant-use) follow it: which tools the request may use, that the answer is posted in the meeting chat, and which tools, MCP servers or skills are not available.

The safeguards are in the fixed part, rather than in the shipped text of the editable part, so that editing the persona cannot drop them. Two lines of the earlier prompt moved there: the Virtual Participant browser procedure and the sentence about faces. The editable text is otherwise the earlier prompt unchanged. When the assistant has no tools at all (an invocation that names no meeting), it uses a short built-in prompt with the fixed part, not the profile's instructions.

## Knowledge Base Configuration

When using **STRANDS_BEDROCK_WITH_KB (Create)** mode, you can configure data sources for the automatically created Bedrock Knowledge Base.

### S3 Data Source

Provide an S3 bucket name and optional key prefixes to index documents stored in S3. The Knowledge Base will ingest and index these documents, making them searchable via the `document_search` tool.

### Web Crawler

Provide one or more seed URLs for the web crawler to index. Configure the crawl scope to control how broadly the crawler follows links:

| Scope | Description |
|---|---|
| `DEFAULT` | Crawls pages linked from the seed URLs with default depth and breadth limits. |
| `HOST_ONLY` | Restricts crawling to pages on the same host as the seed URLs. |
| `SUBDOMAINS` | Crawls pages on the same domain and its subdomains. |

## Model Selection

Choose the Bedrock foundation model that powers the Meeting Assistant. An Admin sets it as **Meeting assistant** in the Amazon Bedrock Models section of the [Configuration page](configuration-guide.md), and a change applies within about five minutes, with no stack update. A new deployment uses Claude Haiku 5.5 (`global.anthropic.claude-haiku-5-5`) at a low reasoning effort until the setting is changed; see [Choosing Amazon Bedrock models](configuration-guide.md#choosing-amazon-bedrock-models) for the measurements behind that default. Supported models include:

- Amazon Nova Micro, Nova Lite, Nova Pro and Nova 2 Lite
- Anthropic Claude Haiku 4.5, Sonnet 4.5, Sonnet 4.6, Opus 4.1 and Opus 4.6
- Anthropic Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5

Each Claude and Nova entry is offered in both its `global.` and its `us.` inference-profile form; pick the one that suits where your deployment runs.

A model that reaches the end of its life on Amazon Bedrock is taken off these lists in the next release. A profile saved with such a model keeps the stored value, and the Configuration page shows it as not one of the choices, but every feature reading the setting uses its default model instead and logs a warning naming the setting, until an Admin picks another model. Claude Opus 4 (`us.anthropic.claude-opus-4-20250514-v1:0`) and Nova Premier (`us.amazon.nova-premier-v1:0`) were removed this way in v0.4.0.

The model selection affects response quality, latency, and cost. Lighter models (Nova Micro, Claude Haiku) are faster and less expensive, while more capable models (Claude Opus, Claude Sonnet) provide higher-quality responses for complex queries.

The Claude 5 generation reasons before it answers. That improves answers on questions that need several steps, but the reasoning is itself billed as output, so the same question costs several times as much output as it does on Claude 4.5 at the same size. Claude 5 models also use a different tokenizer that counts a given transcript as roughly a quarter more input tokens. Expect a higher per-meeting bill if you move to one from a Claude 4.5 model of the same size, and treat the quality gain as the thing you are buying. Claude Haiku 5.5 is the exception that sets the default: its per-token prices are a tenth of Claude Haiku 4.5's, which more than offsets the extra tokens.

### Reasoning effort

**Meeting Assistant › Reasoning effort** on the Configuration page sets how much a Claude 5 generation model (Claude Haiku, Sonnet and Opus 5.5) reasons before it answers. It is sent to Amazon Bedrock as `output_config.effort` in the request's `additionalModelRequestFields`, on every model call of an answer, and a change applies within about five minutes to answers started after that.

| Value | Effect |
|---|---|
| `low` (the default) | Answers soonest and costs least. Measured on Claude Haiku 5.5, it still gave better answers than Claude Haiku 4.5 on most meeting-assistant requests. |
| `medium` | The model's own default. |
| `high` | Reasons longest, for questions that need several steps, and costs the most, since reasoning is billed as output. |

The setting is ignored for every other meeting assistant model. Claude Haiku 4.5, Sonnet 4.5, Opus 4.1 and the Amazon Nova models reject the field, and Claude Sonnet 4.6 and Opus 4.6, which accept it, are deliberately left at their own default so that a deployment already running one of them answers as it did before. Reasoning is not turned off altogether at any value: with extended thinking disabled, Claude Haiku 5.5 was measured choosing the assistant's tools less reliably. The troubleshooting agent, which runs on the same model, is not affected by this setting and runs at the model's default effort. The setting composes with prompt caching and with the **Model inference geography** setting: the effort is decided from the model id after the geography mapping, so `us.anthropic.claude-haiku-5-5` is treated the same as `global.anthropic.claude-haiku-5-5`.

### The knowledge-base model

The assistant's two knowledge-base tools -- `document_search` over your documents and `meeting_history` over past meeting transcripts -- do not use the agent's model. A Bedrock Knowledge Base generates its own answer from what it retrieves, driven by the orchestration and generation prompt templates the knowledge base supplies, and those templates do not cover every model the agent's own API will accept. The model they use is the separate **Amazon Bedrock Models › Meeting assistant knowledge bases** setting on the Configuration page:

| Model IDs offered |
|---|
| `us.anthropic.claude-sonnet-4-5-20250929-v1:0`, `us.anthropic.claude-sonnet-4-6`, `us.anthropic.claude-opus-4-6-v1` |
| `global.anthropic.claude-haiku-4-5-20251001-v1:0`, `global.anthropic.claude-sonnet-4-5-20250929-v1:0`, `global.anthropic.claude-sonnet-4-6`, `global.anthropic.claude-opus-4-6-v1` |

Whether a knowledge base can generate with a given model is a property of that individual model and cannot be read off its family or version: Claude Opus 4.1 is refused, for instance, while Claude Opus 4.6 is accepted. The list above is therefore not a rule but a record -- each of those IDs has been verified by a live knowledge-base call -- and it is deliberately shorter than the agent's list. A model being added to **Amazon Bedrock Models › Meeting assistant** does not make it available here.

The setting defaults to `global.anthropic.claude-haiku-4-5-20251001-v1:0`. Releases before v0.4.0 had no separate model for this job and these tools generated with the meeting assistant's model, so a deployment that selected a non-default agent model needed this one set when it updated -- see the [v0.4.0 migration notes](stack-updates-and-upgrades.md#v040) for which value to choose. Because the two settings are independent, you can run the agent on any model it supports -- including the Claude 5 generation, which is not offered for retrieval -- and leave retrieval on a model that works; the knowledge-base tools keep working either way. Enable access to both models in the Amazon Bedrock console for your region before you choose them. A model chosen on the Configuration page is not checked before it is used: a model the account cannot invoke makes the assistant or the tool fail when it next runs, with the Bedrock error in its log.

If the knowledge-base model is ever set to a model a knowledge base cannot generate with, the affected tool is not offered to the agent at all, and the function's log records the model ID and where to change it: **Amazon Bedrock Models › Meeting assistant knowledge bases** on the Configuration page. Past meetings can still be listed chronologically in that state, because the `recent_meetings_list` tool reads DynamoDB and does not involve a knowledge base.

### Prompt caching

The assistant marks the stable part of each request for [Amazon Bedrock prompt caching](https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html), so a model call that repeats it reads it from the cache at a lower price instead of being billed for it again as ordinary input. The answers themselves do not change. It is on by default and is switched by **Meeting Assistant › Use Amazon Bedrock prompt caching** on the Configuration page, which applies within about five minutes to answers started after that.

What is cached depends on the model, because a request carrying a cache point that the model does not accept is rejected:

| Meeting assistant model | Cache points |
|---|---|
| Claude 4 and later (Haiku 4.5, Sonnet 4.5, Sonnet 4.6, Opus 4.1, Opus 4.6, and the 5.5 models) | After the tool definitions, after the system prompt, and at the end of the latest user message, moved forward on each model call |
| Nova Micro, Nova Lite, Nova Pro and Nova 2 Lite | After the system prompt only, which also covers the tool definitions ahead of it. Nova rejects a cache point among the tool definitions or beside a tool result |
| Any other model | None; the request is sent as before |

The decision is made in `bedrock_compat.prompt_cache_sections`, so a model added to the selectable list later gets no cache points until it is known to accept them.

Most of the saving comes inside a single answer. An answer that uses a tool is several model calls, and each one resends everything the call before it sent plus the tool's result, which is often a slice of the transcript. With the cache point at the end of the latest message, the second and later calls read the earlier part from the cache. Answers within about five minutes of each other (the cache's lifetime, renewed by each read) can also share the cached instructions and tool definitions.

A cache point takes effect only once everything before it reaches the model's minimum: 4,096 tokens for Claude Haiku 4.5, 512 for Claude Haiku 5.5, 512 to 1,024 for the other later Claude models, and about 1,000 for Nova. Measured in us-east-1, the assistant's instructions and built-in tool definitions come to about 3,800 tokens on Claude Haiku 4.5, so on that model they are not cached by themselves; they are cached as part of the longer prefix once a tool has returned a result. On Claude Haiku 5.5, the default, the same instructions and tool definitions are well above the minimum (its tokenizer also counts them as more tokens), so they are cached from the first call of an answer. A request below the minimum is answered normally, with nothing cached and no cache-write charge.

On Claude a cache write is billed at 1.25 times the input price and a cache read at a tenth of it or less; on Nova a write costs nothing and a read is 75% off. A written prefix that is never read again therefore costs a little more on Claude than it would have without caching. That is the case the switch is for. The [meeting cost estimate](meeting-cost-estimate.md) records and prices cache reads and writes separately from ordinary input.

## Bedrock Guardrails

Optionally configure Amazon Bedrock Guardrails to apply content filtering and safety controls to the assistant's responses.

Create the guardrail in the Amazon Bedrock console first, in the same AWS account and Region as the LMA stack, then set the following CloudFormation parameters:

- **BedrockGuardrailId** -- The ID of your Bedrock Guardrail (for example `abcd1234efgh`). Empty by default, which means no guardrail is applied.
- **BedrockGuardrailVersion** -- The guardrail version to use. Defaults to `DRAFT`, which always resolves to the working draft of the guardrail. Set a numeric version (for example `1`) to pin a published version.

Both parameters must have a value for a guardrail to be applied. If **BedrockGuardrailId** is left empty -- the default -- the assistant behaves exactly as it does without the feature, and no guardrail permissions are granted to the assistant's IAM role. If you set an ID but blank the version, no guardrail is applied; the function logs a warning naming the ID at startup. When both are set, the deployment scopes the role's `bedrock:ApplyGuardrail` permission to that single guardrail ARN.

When configured, the guardrail is attached to all five paths the assistant uses to reach Amazon Bedrock:

- the Strands agent's Bedrock model, which covers normal streaming and non-streaming chat turns;
- the direct `Converse` fallback used if the agent cannot be constructed, so the fallback is not a way to reach the model without the guardrail;
- all three Knowledge Base `RetrieveAndGenerate` calls: the document-search tool, the meeting-history tool, and the per-meeting transcript knowledge base query.

On the two `Converse` paths the guardrail trace is enabled, so intervention is reported by Bedrock in the response trace. The `RetrieveAndGenerate` API has no trace option, so on the three Knowledge Base paths an intervention surfaces as the guardrail's configured blocked-input or blocked-output message in the returned text.

If the assistant starts returning blocked or masked content after you enable a guardrail, review the guardrail's filter and topic policies in the Bedrock console -- LMA passes the request through unchanged and does not override guardrail decisions.

## Custom LLM Prompt Templates

The Meeting Assistant uses prompt templates stored in DynamoDB to guide its behavior. LMA ships with default prompts that work well for general use cases.

- **Default prompts** are provided with LMA and may be updated with new releases.
- **Custom prompts** override the defaults and persist across stack updates. They are never overwritten by LMA upgrades.

Administrators can view and edit custom prompt templates in the **Transcript Summary** section of **Configuration ▸ Configuration** in the LMA admin UI:

```
/#/configuration/settings?section=summary_prompt_templates
```

Custom prompts allow you to tailor the assistant's behavior, tone, and output format to your organization's needs.

## Chat Shortcut Button Configuration

Chat shortcut buttons provide one-click access to common queries in the chat panel. Administrators can configure these buttons via the LMA UI:

- **Add** new shortcut buttons with custom labels and prompts.
- **Edit** existing button labels and associated prompts.
- **Delete** buttons that are no longer needed.

Shortcut buttons are shared across all users and appear in the chat interface for every meeting.

## Tavily Web Search

The `web_search` tool enables the Meeting Assistant to search the web for current information during meetings. This tool is powered by Tavily.

To enable web search, set the **TavilyApiKey** CloudFormation parameter to your Tavily API key. Without a valid API key, the `web_search` tool will not be available to the assistant. With a key, **Meeting Assistant › Web search** on the Configuration page still turns it off for every request; see [Web search and MCP servers](#web-search-and-mcp-servers).

### Where the key is stored

The stack keeps the key in AWS Secrets Manager, in a secret named
`<stack-name>/integrations/tavily-api-key` encrypted with the deployment's
customer-managed KMS key. The meeting assist Lambda is given the secret's ARN
in `TAVILY_API_KEY_SECRET_ARN` and reads the key itself on the first web search
each execution environment performs, caching it from then on. Whether the
`web_search` tool is offered to the assistant at all is decided from the ARN
alone, so a deployment that has not configured a key makes no Secrets Manager
call.

If you already keep the key in Secrets Manager, set **TavilyApiKeySecretArn**
to that secret's ARN instead of **TavilyApiKey** — supply one form or the
other, not both.

### Rotating the key

Generate a new key at [tavily.com](https://tavily.com), put it in the
**TavilyApiKey** parameter, and apply the stack update, which stores a new
version of the secret. You can also store the new version directly in Secrets
Manager instead — if you do, set the CloudFormation parameter to match, or the
next stack update writes the old value back.

The new key then takes effect **as the function's execution environments
recycle**, because each one caches the key on its first web search. How long
that takes is up to Lambda and depends on your traffic; under steady use an
environment can stay warm for hours. A stack update does not hasten it: the
function is configured with the secret's ARN, and that does not change when the
value does, so there is nothing for Lambda to replace. To put the new key in
use immediately, change the function's configuration directly, which is what
makes Lambda start new execution environments:

```bash
aws lambda update-function-configuration \
  --function-name STRANDS-<stack-name>-MeetingAssist \
  --description "Tavily key rotated $(date -u +%FT%TZ)"
```

This differs from the four Virtual Participant credentials, which are read at
the start of each meeting and so are picked up by the next meeting to start.
See [Integration Credentials](infrastructure-and-security.md#rotating-a-credential).

## Related Documentation

- [Live Guidance](live-guidance.md)
- [Meeting Context, Labels, Audience and Checklist](meeting-context-and-checklist.md)
- [MCP Servers](mcp-servers.md)
- [Transcript Summarization](transcript-summarization.md)
- [Voice Assistant](voice-assistant.md)
