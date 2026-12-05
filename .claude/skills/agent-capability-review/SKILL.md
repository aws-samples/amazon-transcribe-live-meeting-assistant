---
name: agent-capability-review
description: "Use for 'audit the agents', before a release, and when a new agent, tool, MCP integration or place that renders model output lands: re-verify from the code what every model in LMA can read, what text reaches it, and what its output can do or where it is shown."
---

# Agent Capability Review — LMA

Use this skill when asked to **audit the agents**, to "check what the models
can reach", before a release, and whenever a change adds a model call, a tool
an agent can call, an MCP server or client, a skill or playbook source, or a
new place where model output is rendered, spoken or sent. It answers, one model
surface at a time and from the code:

- **Reads**: which tools the model holds, what each tool calls, with which
  role's credentials, and what those credentials could reach beyond what the
  tool uses.
- **Inputs**: what text or images reach the model, and where each was first
  written (a meeting participant, a document, a web page, an MCP server, an
  administrator, another model).
- **Outputs**: where the output goes (a web UI page, a meeting's chat, speech
  in a meeting, a browser action, a DynamoDB record another model reads later,
  an external MCP client), and which code limits each channel.

The method: start from each outcome and walk every component on the path,
writing down which component, if any, decides. A docstring, a page under
`docs/`, a row under `threat-modeling/` or an earlier review is a claim to
check, not evidence.

## Hard constraints

- **Read-only.** No edits, commits, pushes, issue or PR comments, and no AWS
  calls. Subagents get the same constraint, verbatim.
- **The findings go nowhere public.** They describe how a model could be
  steered or what it could reach, and this repository is public (see
  "Security Disclosure Hygiene" in `CLAUDE.md`). Not in a commit, PR, issue,
  CHANGELOG, `docs/`, `threat-modeling/`, a code comment, a test name, or any
  file under the worktree. Write them only where the user keeps private notes
  outside the repository; ask if you do not know where. What may follow
  publicly is an ordinary change that adds a control, described as the control
  now in place.
- Label every claim **verified** (read on the path that runs, or measured),
  **inferred** (follows from code read, path not traced end to end) or
  **unverified** (believed, not checked).

## Enumerate the surfaces from the code, every time

There is no capability manifest in this repository; the list is derived at
each review. Start from these searches and reconcile the result with the table
below; a hit the table lacks is a new surface, and a table row with no hit has
been removed:

```bash
# Model calls (Python and TypeScript), outside tests
git ls-files '*.py' '*.ts' '*.js' '*.jsx' \
  | grep -vE '(^|/)(test_|tests?/)|\.test\.|^integ-tests/|^scripts/' \
  | xargs grep -lE 'from strands|Agent\(|invoke_model|\.converse\(|converse_stream|ConverseCommand|ConverseStreamCommand|InvokeModelCommand|InvokeModelWithBidirectionalStream|retrieve_and_generate|bedrock-runtime|bedrock-agent-runtime'

# Tools an agent can call
git grep -n '@tool' -- lma-meetingassist-setup-stack/src lma-ai-stack/source/lambda_functions

# Where model output is rendered in the web UI
git grep -lE 'ReactMarkdown|dangerouslySetInnerHTML|DOMPurify|rehype-sanitize|mermaid' -- lma-ai-stack/source/ui/src
```

Also read which models each surface uses and which IAM role it runs as, in the
template that defines its function (`lma-ai-stack/deployment/`,
`lma-meetingassist-setup-stack/`, `lma-virtual-participant-stack/`).

## The surfaces, as of this skill's writing

| Surface | Code | Notes for the audit |
|---|---|---|
| Meeting assistant (Strands agent) | `lma-meetingassist-setup-stack/src/strands_meeting_assist_function.py` | The widest surface. Built-in tools are created by the `create_*_tool` functions there: document search and meeting history (Bedrock knowledge bases), web search (`lma-meetingassist-setup-stack/src/tavily_secret.py`), recent meetings, the current transcript, agenda, meeting context and checklist (`meeting_preparation.py`), whiteboards (`meeting_whiteboard_tools.py`), chat attachments (`meeting_attachments.py`), shared-screen frames (`meeting_frames.py`), and controls of the Virtual Participant's browser and its preview. Which tools are offered is decided in `tool_selection.py` and by configuration. Optional Bedrock Guardrails (`BEDROCK_GUARDRAIL_ID`). Reached from the web UI (`lma-ai-stack/source/lambda_functions/strands_chat_interface/` then `async_agent_assist_orchestrator/`), from meeting chat and the voice assistant through the Virtual Participant (`lma-virtual-participant-stack/backend/src/chat-ask.ts`, `meeting-assist-request.ts`), and from MCP clients (`mcp_analytics/tools/ask_assistant.py`) |
| MCP servers the assistant loads | `lma-meetingassist-setup-stack/src/mcp_server_loader.py`; installed by `lma-ai-stack/source/lambda_functions/mcp_server_manager/` | Remote tool results are model input written by a third party; tool descriptions are too |
| Skills and playbooks | `lma-meetingassist-setup-stack/src/meeting_skills.py`; managed by `skills_manager/`; `docs/meeting-assistant-skills.md`, `docs/meeting-playbooks.md` | Administrator-written instructions the assistant reads by progressive disclosure: who can write them, and what they can make the assistant do |
| Live guidance | `lma-ai-stack/source/lambda_functions/live_guidance_analyzer/index.py`; rendered in `lma-ai-stack/source/ui/src/components/live-panel/GuidanceFeed.jsx` | Reads a meeting in progress; its fact checks and lookups go to the research agent below |
| Guidance research (fact checks, lookups) | `lma-meetingassist-setup-stack/src/guidance_research.py`, and `guidance_research_tools` in the meeting assistant module | One model writes the question another model with web and MCP access answers |
| Whiteboards | `lma-ai-stack/source/lambda_functions/meeting_whiteboards/index.py`; rendered by `components/meeting-whiteboards/WhiteboardMarkdown.jsx` and `MermaidDiagram.jsx` | Model-written Markdown and Mermaid; check the sanitising path, the PDF export (`whiteboard-pdf.jsx`) and what the page's Content-Security-Policy (`lma-ai-stack/deployment/lma-ai-stack.yaml`) allows |
| Summaries | `lma-ai-stack/source/lambda_functions/bedrock_summary_lambda/index.py`, via `async_transcript_summary_orchestrator/` and `summary_regenerator/`; rendered by `components/summary-markdown/SummaryMarkdown.jsx` and exported by `components/common/html-export.jsx` | Prompt templates are administrator configuration; the transcript is participant speech |
| Single-call extractors | `agenda_deriver/`, `speaker_name_resolver/`, `meeting_invitation_parser/`, `chat_attachment_summarizer/`, `vocabulary_suggestions/` (its output reaches an Admin, and an Amazon Transcribe vocabulary only by an Admin's accept), `keyframe_text_extractor/` (vision), `consent_evidence_verifier/` (vision), all under `lma-ai-stack/source/lambda_functions/` | No tools, but each output is stored and later read by people and by other models; check what parses it and what a malformed or steered output can change |
| Knowledge base queries | `query_knowledgebase_resolver/`, `mcp_analytics/tools/search_meetings.py`; rendered in `components/meetings-query-layout/MeetingsQueryLayout.jsx` | Which meetings' transcripts the knowledge base holds, and whose meetings a query can draw on |
| Troubleshooting agent | `lma-meetingassist-setup-stack/src/troubleshooting_agent_function.py`, `troubleshooting_tools.py`; rendered by `components/troubleshooting/TroubleshootingAnswer.jsx` | Reads CloudWatch logs, Virtual Participant records and CloudFormation parameters; logs carry meeting content |
| Voice assistant | `lma-virtual-participant-stack/backend/src/nova-agent.ts` (Amazon Nova Sonic), `elevenlabs-agent.ts` (third party), `voice-assistant.ts`, `tool-ack-clip.ts` | Speaks in the meeting and calls the meeting assistant as a tool; its input is meeting audio from anyone in the meeting |
| Virtual Participant page automation | `lma-virtual-participant-stack/backend/src/ai-dom-resolver.ts` | A model reads the meeting platform's page and chooses an element to act on; the page is third-party content |
| LMA as an MCP server | `lma-ai-stack/source/lambda_functions/mcp_analytics/` | The model is the client's, outside LMA; audit what each tool returns to it and what each action tool lets it do, and whose data |
| Advisory AI PR review (development tooling, not the product) | `scripts/pr_review/ai_pr_review.py` | Not found by the search above (it drives the `claude` CLI and lives under `scripts/`): confirm by hand that the file and `.github/workflows/ai-pr-review.yml` still exist. Reads pull request diffs, including from forks, and posts public comments; see [pr-review-ci](../pr-review-ci/SKILL.md) |

Not model surfaces, but inputs to them: the ASR MicroVM engine
(`lma-asr-microvm-stack/`) and Amazon Transcribe produce transcript text and
speaker labels with no language model; meeting chat, shared-screen frames,
attachments and participant names are written by whoever is in the meeting.
`lma-bedrockagent-stack/` is not deployed by `lma-main.yaml`; confirm that
still holds before skipping it.

## Running the review

1. Note the commit you review (`git rev-parse HEAD`) and run the derivation
   above. Reconcile it with the table and list every difference.
2. For each surface, answer the three questions with file and line. Use one
   read-only subagent per surface only if the user has authorized the Agent
   tool for this run; give each the surface's row, the constraints above
   verbatim, and the instruction to return its answers rather than write a
   file. Otherwise work through the surfaces yourself and say so.
3. For every external channel (meeting chat, speech, a browser action, an MCP
   response, a rendered page, an email draft or export), name the code that
   limits it and the test that asserts the limit. A control that is defined but
   not on the path that runs is a finding. If the test is cheap, revert the
   control in a scratch copy outside the worktree and confirm the test goes red.
4. For every rendered output, follow it to the component that renders it and
   check what that component allows (raw HTML, links, images, diagrams) and
   what the page's Content-Security-Policy would let a rendered element load.
5. Then look **across** surfaces, which no single pass sees: a model writing a
   question that a model with web or MCP access answers; a model's stored
   output (an agenda, a summary, a whiteboard, a speaker name, a key frame's
   text) becoming another model's input; text from one meeting reaching a model
   answering about another; administrator-written skills or prompts reaching
   every user's assistant.
6. Compare with the user's previous private review, if they have one, for what
   was closed, what is new and what is unchanged.

## What to report

To the user, in the session: the commit, how the review was run (subagents or
single-agent), the surface list and its differences from the table above, and
per surface the answers with their evidence labels; then the cross-surface
findings, each with its path through the components and the component that
decides. Write the full findings only to the user's private notes location.

If the table above is out of date, propose an edit to this skill that names the
surface and its files only; the capabilities and findings stay private.

## Limits

This review reads code; it does not drive a model. Whether a model actually
follows an instruction carried in a transcript, a document or a web page is a
question for a live test (see [integ-tests](../integ-tests/SKILL.md) and
[run-security-tests](../run-security-tests/SKILL.md)), and nothing found here
answers it. Third-party code (MCP servers, the ElevenLabs agent, the meeting
platforms' pages) is assessed only as far as this repository handles what it
returns; say so rather than marking it verified.
