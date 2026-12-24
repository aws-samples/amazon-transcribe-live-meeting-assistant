#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The LMA troubleshooting agent.

Answers "why did this fail" about a deployed LMA stack by reading its
CloudWatch logs, its virtual participant records and its CloudFormation
parameters, and reports a cause with the evidence it rests on.

ENTRY POINTS
------------
The web UI reaches this function through the AI stack's troubleshooting
resolver (``lma-ai-stack/source/lambda_functions/troubleshooting_resolver``),
behind the ``startTroubleshooting`` and ``getTroubleshootingJob`` AppSync
fields: the Troubleshooting page and the Diagnose button on a meeting or
Virtual Participant, both for the Admin group. That resolver checks the
caller's group before it records a job; its role is the one
the stack grants ``lambda:InvokeFunction`` on this function, and it invokes it
synchronously, once per job. There is no function URL and no API Gateway
route. (A principal with a broad account-level policy, such as an
administrator role, can also invoke it directly with the AWS CLI or SDK.)

The event shape:

    {
      "query":      "why did virtual participant <id> fail to join?",
      "vpId":       "<optional virtual participant id>",
      "callId":     "<optional meeting id, also the AppSync stream channel>",
      "messageId":  "<optional; streams tokens when present>",
      "requester":  "<optional; the signed-in user the stream is delivered to>"
    }

GUARDRAILS
----------
Four bounds, all enforced in this file rather than asked for in the prompt,
because a model that is asked to stop after eight tool calls sometimes makes
nine:

* ``max_iterations`` — tool calls, counted in the wrapper that every tool goes
  through. Past the limit a tool returns a stop instruction instead of doing
  work, which lets the model write its answer. A tool call in a *later* model
  turn means the model did not take that instruction, and it ends the loop
  instead of asking again — see ``RunBudget.admit`` for what counts as a turn
  and ``build_tools`` for how the loop is ended.
* ``token_budget`` — cumulative input + output tokens, read from the agent's
  own accumulated usage between tool calls and checked at the same point.
* ``wall_clock_seconds`` — a deadline computed at the start of the run and
  checked both in the wrapper and inside each tool, because one Logs Insights
  query can outlast the budget by itself.
* ``max_output_tokens`` — passed to Bedrock as the per-turn output cap.

And one thing deliberately absent: **there is no whole-run retry.** Restarting
a diagnosis from the original question re-pays for every tool call it already
made, for a question whose answer did not change. A failed run reports the
failure; asking again is the operator's decision, not this function's.

Cost attribution for the Bedrock usage this agent incurs is reported in the
run's own log line rather than as a metric. LMA does publish custom metrics
(see ``metrics_utils`` in the AI stack's layer), but this function does not
emit any in this release, so it holds no ``METRIC_NAMESPACE`` and no
``cloudwatch:PutMetricData`` grant. Publishing ``usage`` below as a metric is
a follow-up, and would go through that catalogue and its namespace gate.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import boto3
import troubleshooting_prompt
from bedrock_compat import accepts_temperature, claude_major_version
from botocore.config import Config as BotoCoreConfig

from configuration_settings import read_setting, resolve_model_id
from troubleshooting_config import AgentLimits
from troubleshooting_discovery import classify_log_group
from troubleshooting_tools import ToolError, TroubleshootingTools

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# ── Configuration ───────────────────────────────────────────────────────────

LMA_STACK_NAME = os.environ.get("LMA_STACK_NAME", "")
VP_TABLE_NAME = os.environ.get("VIRTUAL_PARTICIPANT_TABLE_NAME", "")
PROMPT_TABLE_NAME = os.environ.get("LLM_PROMPT_TEMPLATE_TABLE_NAME", "")
APPSYNC_GRAPHQL_URL = os.environ.get("APPSYNC_GRAPHQL_URL", "")
# Whether this function can call the LMA API: the REST API (LMA_API_URL, with
# LMA_API_TRANSPORT) or, on a stack that predates it, AppSync. Every feature that
# writes through the API (streamed answers, thinking steps, tools) checks this.
LMA_API_CONFIGURED = bool(APPSYNC_GRAPHQL_URL or os.environ.get('LMA_API_URL'))
#: This deployment's AppSync API id. Names the service-managed log
#: group /aws/appsync/apis/<apiId>, and is the same value the IAM grant
#: for that group is scoped to.
APPSYNC_API_ID = os.environ.get("APPSYNC_API_ID", "")
#: The model when the configuration cannot be read; the same value as the
#: setting's shipped default in setting_defaults.json.
FALLBACK_MODEL_ID = "global.anthropic.claude-haiku-5-5"
BEDROCK_GUARDRAIL_ID = os.environ.get("BEDROCK_GUARDRAIL_ID", "").strip()
BEDROCK_GUARDRAIL_VERSION = os.environ.get("BEDROCK_GUARDRAIL_VERSION", "").strip()

# Diagnosis is extractive, not conversational: the same evidence should produce
# the same cause. Zero on the models that accept a temperature at all.
AGENT_TEMPERATURE = 0.0

#: The per-turn output ceiling for a model that is not Claude (the Amazon Nova
#: models). It is the value the agent has always run them with, and it stays
#: there rather than following TROUBLESHOOTING_MAX_OUTPUT_TOKENS up, because
#: their own output limits are below the Claude default and Bedrock rejects a
#: request whose ceiling is above the model's limit. They do not reason before
#: answering, so they do not need the larger figure.
NON_CLAUDE_MAX_OUTPUT_TOKENS = 4096

CLIENT_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 3})
# Bedrock gets the project's aggressive profile: cross-region inference
# profiles make a first attempt fail often enough that a low budget turns a
# working deployment into an intermittent one.
BEDROCK_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 50})

BOTO3_SESSION = boto3.Session()
LOGS_CLIENT = BOTO3_SESSION.client("logs", config=CLIENT_CONFIG)
DYNAMODB_CLIENT = BOTO3_SESSION.client("dynamodb", config=CLIENT_CONFIG)
CLOUDFORMATION_CLIENT = BOTO3_SESSION.client("cloudformation", config=CLIENT_CONFIG)


def get_guardrail_config() -> Dict[str, str]:
    """The Bedrock guardrail id and version, or an empty dict.

    Mirrors the meeting assistant's accessor: a guardrail is only usable when
    both values are present, and an empty dict spread into the model
    configuration leaves the request exactly as it would have been.
    """
    if BEDROCK_GUARDRAIL_ID and BEDROCK_GUARDRAIL_VERSION:
        return {
            "guardrail_id": BEDROCK_GUARDRAIL_ID,
            "guardrail_version": BEDROCK_GUARDRAIL_VERSION,
        }
    return {}


# ── Budget ──────────────────────────────────────────────────────────────────


class RunBudget:
    """Tracks one run against its iteration, token and wall-clock limits.

    Deliberately not a Strands concept. The counters are incremented by the
    wrapper every tool goes through, so the limits hold whether or not the
    SDK's hook events fire with the shape this version expects — and they are
    checked at the one point where stopping is cheap and the model can still
    write an answer: immediately before a tool does any work.
    """

    def __init__(
        self,
        limits: AgentLimits,
        monotonic: Callable[[], float] = time.monotonic,
        remaining_seconds: Optional[float] = None,
    ):
        """Bound this run.

        Args:
            limits: The resolved limits.
            monotonic: Clock, injected for the tests.
            remaining_seconds: How long this Lambda invocation has left, from
                ``context.get_remaining_time_in_millis()``. When supplied it
                caps the wall clock: the configured budget is a *request*, and
                a request longer than the invocation has left would be a
                deadline the run could never reach, so the agent would be
                killed mid-answer instead of reporting that it ran out of time.
                A reserve is held back for the final model turn, which happens
                after the last tool returns.
        """
        self._limits = limits
        self._monotonic = monotonic
        self.started_at = monotonic()

        budget = float(limits.wall_clock_seconds)
        self.capped_by_invocation = False
        if remaining_seconds is not None:
            available = remaining_seconds - limits.answer_reserve_seconds
            # A floor of one second rather than zero or a negative: a deadline
            # already in the past makes the first tool refuse, which produces
            # "ran out of time" instead of an empty answer with no reason.
            available = max(1.0, available)
            if available < budget:
                budget = available
                self.capped_by_invocation = True

        self.wall_clock_seconds = budget
        self.deadline = self.started_at + budget
        self.tool_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        #: Why the model was first told to stop gathering evidence, if it was.
        self.stopped_because: Optional[str] = None
        #: The model turn that stop instruction was given in. See ``admit``.
        self.stopped_in_turn: Any = None
        #: Why the loop itself was ended, if it was: set only when the model
        #: called a tool in a turn after the one it was told to stop in.
        self.ended_because: Optional[str] = None
        # Strands runs a turn's parallel tool calls concurrently, each sync tool
        # on a worker thread (asyncio.to_thread in its @tool decorator), so the
        # count-then-decide step in ``admit`` has to be atomic.
        self._lock = threading.Lock()

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def elapsed_seconds(self) -> float:
        return self._monotonic() - self.started_at

    def note_tool_call(self) -> None:
        """Count one tool call. ``admit`` is the caller that takes the lock."""
        self.tool_calls += 1

    def note_usage(self, input_tokens: int, output_tokens: int) -> None:
        """Record cumulative usage. Values are absolute totals, not deltas."""
        self.input_tokens = max(self.input_tokens, int(input_tokens or 0))
        self.output_tokens = max(self.output_tokens, int(output_tokens or 0))

    def exhausted_reason(self) -> Optional[str]:
        """Why this run must stop gathering evidence, or None."""
        if self.tool_calls > self._limits.max_iterations:
            return (
                f"the {self._limits.max_iterations}-tool-call limit for one "
                "diagnosis has been reached"
            )
        if self.total_tokens > self._limits.token_budget:
            return (
                f"the {self._limits.token_budget}-token budget for one diagnosis "
                "has been reached"
            )
        if self._monotonic() >= self.deadline:
            return (
                f"the {self.wall_clock_seconds:.0f}-second time budget for one "
                "diagnosis has been reached"
            )
        return None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "toolCalls": self.tool_calls,
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
            "elapsedSeconds": round(self.elapsed_seconds, 1),
            "wallClockSeconds": round(self.wall_clock_seconds, 1),
            "wallClockCappedByInvocation": self.capped_by_invocation,
            "stoppedBecause": self.stopped_because,
            "endedBecause": self.ended_because,
        }

    def admit(self, turn: Any) -> Tuple[str, Optional[str]]:
        """Count one tool call and decide what it may do.

        Returns ``(decision, reason)`` where decision is one of ``PROCEED``,
        ``STOP_INSTRUCTION`` (refuse, and tell the model to write its answer)
        or ``END_RUN`` (refuse, and end the loop).

        ``turn`` identifies the model turn that issued the call. The
        distinction it makes is the whole point of this method: a model can
        issue several tool calls in one turn, and those calls are made before
        the model has seen any of their results. So every call in the turn
        that first crosses a limit gets the stop instruction — none of them
        can have ignored it — and only a call from a later turn, which the
        model issued after reading the instruction, ends the run.

        An unknown turn (``None``) never matches, so without a turn identifier
        the second refusal ends the run. That is the strict reading, and the
        safe one: it can end a run one turn early, never let one run on.
        """
        with self._lock:
            self.note_tool_call()
            reason = self.exhausted_reason()
            if reason is None:
                return PROCEED, None
            if self.stopped_because is None:
                self.stopped_because = reason
                self.stopped_in_turn = turn
                return STOP_INSTRUCTION, reason
            if turn is not None and turn == self.stopped_in_turn:
                return STOP_INSTRUCTION, reason
            if self.ended_because is None:
                self.ended_because = reason
            return END_RUN, reason


#: The three outcomes of ``RunBudget.admit``.
PROCEED = "proceed"
STOP_INSTRUCTION = "stop_instruction"
END_RUN = "end_run"


_STOP_INSTRUCTION = (
    "STOP GATHERING EVIDENCE: {reason}. Do not call any further tools. Write "
    "your answer now from the evidence you already have, in the three-section "
    "format. If that evidence does not establish a cause, report the Root Cause "
    "as 'Not determined' and name the evidence that was still missing."
)


#: Written by run_diagnosis when the loop was ended, so the caller still gets
#: the contract's three sections rather than an error page.
#:
#: Names only what this function's log actually holds: the resolved limits,
#: how much of each was spent, and any tool call that was refused or failed.
#:
#: Two things it deliberately does not name, because neither is guaranteed to
#: be there and sending a reader to something absent is worse than sending them
#: nowhere: the thinking-step trace, which exists only when the caller supplies
#: a callId, a messageId and a requester; and what a successful tool returned, which is
#: never logged.
_TRUNCATED_ANSWER = """## Root Cause
**Confidence:** LOW
Not determined. The investigation was stopped before it reached a conclusion: \
{reason}. What was missing is whatever the next step would have read.

## Recommendations
1. Ask again with a narrower question, naming the component or the virtual \
participant id, so the available tool calls are spent on one thing.
2. If the question genuinely needs a wider search, raise the limit that was \
reached on the troubleshooting function before asking again.
3. This function's CloudWatch log for this request records the limits it ran \
under, how much of each was spent, and any tool call that was refused or \
failed. It does not record what a successful tool returned.

<details>
<summary><strong>Evidence</strong></summary>

**Source:** this diagnosis run
```
{usage}
```
</details>
"""


#: The output contract's first section, and any section heading as the fallback
#: anchor. Both are matched at the start of a line and with exactly two hashes,
#: so a "###" sub-heading or a "##" inside a sentence is not taken for one.
_ROOT_CAUSE_HEADING = re.compile(r"^## Root Cause\b", re.MULTILINE)
_ANY_SECTION_HEADING = re.compile(r"^## ", re.MULTILINE)


def strip_preamble(answer: str) -> str:
    """Drop anything the model wrote before the answer's first section.

    The output contract is three sections and nothing else, and the prompt
    says so; some models still open with a line of their own ("I now have all
    the evidence I need...") before ``## Root Cause``. That line is not part of
    the diagnosis, and the reader pasting the answer into an issue should not
    have to delete it. So it is removed here rather than left to the prompt.

    The anchor is ``## Root Cause``, so a preamble with a ``##`` heading of its
    own is dropped too. An answer without that heading is cut at its first
    ``##`` heading instead, which still removes an opening sentence when the
    model has renamed or skipped the first section.

    An answer with no section heading at all is returned whole (stripped of
    surrounding whitespace): with nothing to anchor on there is no telling
    which part is preamble, and losing the model's whole answer would be worse
    than showing it unformatted.
    """
    match = _ROOT_CAUSE_HEADING.search(answer) or _ANY_SECTION_HEADING.search(answer)
    if match is None:
        return answer.strip()
    return answer[match.start():].strip()


# ── AppSync streaming ───────────────────────────────────────────────────────

_ADD_CHAT_TOKEN = """
mutation AddChatToken($input: AddChatTokenInput!) {
    addChatToken(input: $input) {
        CallId
        MessageId
        Token
        IsComplete
        Sequence
        Requester
        ThinkingStep {
            Type
            Content
            ToolName
            ToolInput
            ToolResult
            Success
        }
    }
}
"""


#: One AppSync client and one parsed mutation per execution environment. A
#: diagnosis publishes two steps per tool call, and building a fresh SigV4
#: client and re-parsing the document each time pays for a connection setup per
#: step for no benefit.
_APPSYNC_CLIENT: Any = None
_PARSED_MUTATION: Any = None


def _appsync_publisher() -> tuple[Any, Any]:
    """The cached AppSync client and parsed mutation, built on first use."""
    global _APPSYNC_CLIENT, _PARSED_MUTATION  # noqa: PLW0603
    if _APPSYNC_CLIENT is None:
        from asst_gql_client import AppsyncRequestsGqlClient
        from gql import gql

        _APPSYNC_CLIENT = AppsyncRequestsGqlClient(
            url=APPSYNC_GRAPHQL_URL, fetch_schema_from_transport=False
        )
        _PARSED_MUTATION = gql(_ADD_CHAT_TOKEN)
    return _APPSYNC_CLIENT, _PARSED_MUTATION


def send_thinking_step(
    call_id: str,
    message_id: str,
    step: Dict[str, Any],
    sequence: int,
    requester: str = "",
) -> None:
    """Publish one tool-call trace to the UI, reusing addChatToken.

    Best-effort by design: a diagnosis that completed but could not narrate
    itself is still a diagnosis, so every failure here is logged and swallowed.
    This is the same channel and the same piggyback-on-an-empty-token shape the
    meeting assistant uses, so the existing thinking-step panel renders these
    without any UI change. onAddChatToken delivers a step only to the
    signed-in user named as its Requester, so without one nothing is published.
    """
    if not (LMA_API_CONFIGURED and call_id and message_id and requester):
        return
    try:
        client, mutation = _appsync_publisher()
        client.execute(
            mutation,
            variable_values={
                "input": {
                    "CallId": call_id,
                    "MessageId": message_id,
                    "Token": "",
                    "IsComplete": False,
                    "Sequence": sequence,
                    "Requester": requester,
                    "ThinkingStep": {
                        "Type": step.get("type", "tool_use"),
                        "Content": step.get("content"),
                        "ToolName": step.get("tool_name"),
                        # A summary, not the arguments -- see
                        # summarise_input -- and JSON-encoded because
                        # ThinkingStepData.ToolInput is declared AWSJSON in
                        # schema.graphql, which rejects a bare string.
                        "ToolInput": json.dumps(
                            {"summary": step["tool_input_summary"]}
                        )
                        if step.get("tool_input_summary")
                        else None,
                        "ToolResult": step.get("result"),
                        "Success": step.get("success", True),
                    },
                }
            },
        )
    except Exception as exc:  # noqa: BLE001 - narration must not fail a run
        logger.warning("could not publish a thinking step: %s", exc)


class ThinkingStepHookProvider:
    """Streams tool-call traces to the UI and records token usage.

    Duck-typed against the Strands hook registry, matching the meeting
    assistant's provider: the only contract is ``register_hooks(registry)``.
    Every callback swallows its own exceptions — an observability failure must
    not end a diagnosis — and the budget counters it feeds are a *supplement*
    to the wrapper's own, never the only copy.
    """

    def __init__(
        self,
        budget: RunBudget,
        call_id: str = "",
        message_id: str = "",
        vp_id: str = "",
        requester: str = "",
    ):
        self._budget = budget
        self._call_id = call_id
        self._message_id = message_id
        # The signed-in user the steps are delivered to; see send_thinking_step.
        self._requester = requester
        # The virtual participant this diagnosis was asked about, from the
        # invocation. Used to tell "the agent passed the id it was given"
        # from "the agent passed an id of its own", which decides whether the
        # value is this function's to publish.
        self._vp_id = vp_id
        # Starts high so these never collide with the token sequence numbers a
        # streaming response would use on the same channel.
        self._sequence = 100

    def register_hooks(self, registry: Any) -> None:
        from strands.hooks.events import AfterToolCallEvent, BeforeToolCallEvent

        registry.add_callback(BeforeToolCallEvent, self.on_before_tool_call)
        registry.add_callback(AfterToolCallEvent, self.on_after_tool_call)

    @staticmethod
    def _field(container: Any, name: str) -> Any:
        """Read one field whether it is a mapping key or an attribute.

        The Strands Agents SDK models a tool use and a tool result as
        ``TypedDict``s — plain dicts at runtime — while the hook *events* that
        carry them are objects. So the outer event needs attribute access and
        its payload needs key access, and a reader that assumes either one
        everywhere silently gets ``None`` from the other. Trying both is
        cheaper than depending on which it is, and survives the SDK changing
        its mind.
        """
        if container is None:
            return None
        if isinstance(container, Mapping):
            return container.get(name)
        return getattr(container, name, None)

    @classmethod
    def _tool_name(cls, event: Any) -> str:
        for container in (
            getattr(event, "selected_tool", None),
            getattr(event, "tool_use", None),
        ):
            name = cls._field(container, "tool_name") or cls._field(container, "name")
            if name:
                return str(name)
        return "unknown"

    @classmethod
    def _result_text(cls, result: Any) -> str:
        """The text a tool returned, out of a ToolResult's content blocks.

        ``ToolResult`` carries ``content`` as a list of blocks, each of which
        may hold ``text``, ``json``, an image or a document. Only the text and
        JSON blocks are of interest here, and they are joined so a tool that
        split its output across blocks still summarises correctly.
        """
        content = cls._field(result, "content")
        if content is None:
            content = cls._field(result, "output")
        if isinstance(content, str):
            return content
        if isinstance(content, (list, tuple)):
            parts: List[str] = []
            for block in content:
                text = cls._field(block, "text")
                if text is None:
                    text = cls._field(block, "json")
                if text is not None:
                    parts.append(text if isinstance(text, str) else json.dumps(text))
                elif isinstance(block, str):
                    parts.append(block)
            return "".join(parts)
        if content is None:
            return ""
        return str(content)

    @classmethod
    def _result_succeeded(cls, result: Any) -> bool:
        """Whether a tool reported success.

        **The payload is checked before the SDK's own status, and the order
        matters.** A tool that refused or faulted still *returns* — it does not
        raise — so the ``@tool`` decorator sets ``status: "success"`` on it like
        any other result. Reading the status first therefore short-circuits
        every refusal and every ToolError into a success, which is the whole
        thing this method exists to prevent. Only the payload knows.

        ``status`` and ``is_error`` are then the fallbacks, for a result this
        function did not produce — the SDK's own error path, or the shape the
        meeting assistant's hook provider reads. Unknown counts as success,
        because a narration that reported every call as failed would be worse
        than one that reported none.
        """
        try:
            payload = json.loads(cls._result_text(result) or "{}")
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and (
            "stopped" in payload or "error" in payload
        ):
            return False

        status = cls._field(result, "status")
        if isinstance(status, str):
            return status.lower() != "error"
        return not cls._field(result, "is_error")

    def on_before_tool_call(self, event: Any) -> None:
        try:
            tool_use = getattr(event, "tool_use", None)
            tool_input = self._field(tool_use, "input")
            if tool_input is None:
                tool_input = self._field(tool_use, "arguments")
            send_thinking_step(
                self._call_id,
                self._message_id,
                {
                    "type": "tool_use",
                    "tool_name": self._tool_name(event),
                    "tool_input_summary": self.summarise_input(tool_input),
                },
                self._sequence,
                requester=self._requester,
            )
            self._sequence += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("before-tool hook failed: %s", exc)

    #: Tool arguments whose values are safe to publish: numbers, which cannot
    #: carry log content whatever the model puts in them. Everything else is
    #: published as a length, a count, or not at all.
    _PUBLISHABLE_INPUT_FIELDS = frozenset({"lookback_hours", "limit"})

    def summarise_input(self, tool_input: Any) -> Optional[str]:
        """Describe a tool call's arguments without reproducing free text.

        The same rule as ``summarise_result``, and for the same reason: this
        stream reaches the UI without the model in the loop, so nothing the
        prompt says about what to quote applies to it. Publish a shape, a
        count, or text written by this codebase; never text the model wrote.

        Every argument here is model-written, so none is echoed.
        ``query_string``, ``search_terms`` and ``components`` appear as a
        length. Log group names appear as a count plus the components they
        classify as — a closed set, and the more useful thing for a progress
        panel. ``vp_id`` is published only when it matches the identifier the
        invocation itself supplied, which makes it this function's own value
        rather than the model's.
        """
        if not isinstance(tool_input, Mapping):
            return None
        parts: List[str] = []
        groups = tool_input.get("log_group_names")
        if groups:
            # Counted and classified, never echoed. This runs in the
            # before-tool hook, so a name here has not been checked against
            # discovery yet -- it is whatever the model wrote. The component
            # each one classifies as comes from a closed set, and is the more
            # useful thing for a progress panel anyway: "in
            # virtual-participant" rather than a path.
            names = [n.strip() for n in str(groups).split(",") if n.strip()]
            plural = "" if len(names) == 1 else "s"
            described = f"{len(names)} log group{plural}"
            components = sorted({classify_log_group(n) for n in names})
            if components:
                # One part, so the line reads "3 log groups in x, y" rather
                # than "3 log groups, in x, y".
                described += f" in {', '.join(components)}"
            parts.append(described)
        for field in ("query_string", "search_terms", "components"):
            value = tool_input.get(field)
            if value:
                # Length only. The content is the model's words, and may echo
                # a log line it has just read.
                parts.append(f"{field} ({len(str(value))} chars)")
        for field in sorted(self._PUBLISHABLE_INPUT_FIELDS):
            value = tool_input.get(field)
            if value:
                parts.append(f"{field}={value}")
        vp_id = tool_input.get("vp_id")
        if vp_id:
            # Published only when it is the identifier this invocation was
            # given. Any other value is the model's, and goes the way the
            # other model-written arguments do.
            if self._vp_id and str(vp_id) == self._vp_id:
                parts.append(f"vp_id={vp_id}")
            else:
                parts.append(f"vp_id ({len(str(vp_id))} chars)")
        return ", ".join(parts) if parts else None

    @staticmethod
    def summarise_result(content: Any) -> str:
        """Describe a tool result's shape without reproducing its content.

        The thinking-step stream is published to the UI without the model in
        the loop, so anything put here bypasses every instruction the prompt
        gives the agent about what to quote. ``search_logs`` returns raw log
        lines, and a log line can contain whatever the component that wrote it
        put there — so a prefix of the raw result is the one thing this must
        not publish.

        A shape summary is also the more useful thing to render: "read 42 rows
        from 2 log groups" is what a reader wants from a progress panel, and
        the evidence itself belongs in the diagnosis, where the agent has been
        told how to quote it.
        """
        try:
            payload = json.loads(str(content))
        except (TypeError, ValueError):
            return "completed"
        if not isinstance(payload, dict):
            return "completed"
        if "stopped" in payload:
            return f"refused: {str(payload['stopped'])[:200]}"
        if "error" in payload:
            if payload.get("fault"):
                # An unexpected exception. Its type is published and its text
                # is not: botocore messages can carry account-specific ARNs,
                # and this stream reaches the UI without the model in the loop.
                # The full text still goes to the model and to the log.
                return f"failed: {payload['fault']}"
            # A ToolError's author-written label, never its message: some of
            # those embed botocore text or a name the model supplied.
            summary = payload.get("errorSummary")
            if isinstance(summary, str) and summary:
                return f"could not gather evidence: {summary}"
            return "could not gather evidence"
        parts: List[str] = []
        for label, key in (
            ("log groups", "logGroupCount"),
            ("rows", "rowCount"),
            ("bytes scanned", "bytesScanned"),
        ):
            if isinstance(payload.get(key), int):
                parts.append(f"{payload[key]} {label}")
        if "found" in payload:
            parts.append("record found" if payload["found"] else "no record")
        if "architectureParameters" in payload:
            parts.append(
                f"{len(payload['architectureParameters'])} architecture parameters"
            )
        return ", ".join(parts) if parts else "completed"

    def on_after_tool_call(self, event: Any) -> None:
        try:
            self._record_usage(event)
            result = getattr(event, "result", None)
            send_thinking_step(
                self._call_id,
                self._message_id,
                {
                    "type": "tool_result",
                    "tool_name": self._tool_name(event),
                    "result": self.summarise_result(self._result_text(result)),
                    "success": self._result_succeeded(result),
                },
                self._sequence,
                requester=self._requester,
            )
            self._sequence += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("after-tool hook failed: %s", exc)

    def _record_usage(self, event: Any) -> None:
        """Feed the agent's accumulated token usage into the budget.

        Read from the SDK's own metrics rather than counted here, so the figure
        is whatever Bedrock actually billed. Attribute names are probed rather
        than assumed: a metrics-shape change in the SDK should cost the token
        budget its precision, not end the run.
        """
        usage = getattr(
            getattr(getattr(event, "agent", None), "event_loop_metrics", None),
            "accumulated_usage",
            None,
        )
        if not usage:
            return
        get = usage.get if isinstance(usage, dict) else lambda k, d=0: getattr(usage, k, d)
        self._budget.note_usage(
            get("inputTokens", 0) or get("input_tokens", 0),
            get("outputTokens", 0) or get("output_tokens", 0),
        )


# ── Tool registration ───────────────────────────────────────────────────────


def _turn_of(tool_context: Any) -> Any:
    """The model turn a tool call belongs to, or None if it cannot be read.

    Strands assigns ``invocation_state["event_loop_cycle_id"]`` a fresh UUID at
    the start of every event-loop cycle (``strands/event_loop/event_loop.py``,
    ``event_loop_cycle``, in strands-agents 1.61.1), and a cycle is exactly one
    model response plus the execution of the tool calls in it. So every call a
    model issued in one response sees the same id, and the next response gets a
    new one. Read through the ``ToolContext`` the SDK injects, which carries
    the same ``invocation_state`` dict the event loop writes to.
    """
    state = getattr(tool_context, "invocation_state", None)
    if isinstance(state, Mapping):
        return state.get("event_loop_cycle_id")
    return None


def _request_loop_stop(tool_context: Any) -> bool:
    """Ask the Strands event loop to stop once this turn's results are recorded.

    Sets ``request_state["stop_event_loop"]``, which the event loop checks in
    ``_handle_tool_execution`` (``strands/event_loop/event_loop.py`` in
    strands-agents 1.61.1) *after* it has appended every tool result of the
    turn to the conversation and before it would call the model again. That
    ordering is why this, and not an exception, is how the loop is ended: an
    exception raised inside a tool is dropped by the concurrent executor along
    with that call's result, and the next model request then carries a
    ``toolUse`` with no ``toolResult``, which Bedrock rejects.

    Returns whether the request could be made. It cannot without a tool
    context, which only a direct call (not one from the agent) lacks.
    """
    state = getattr(tool_context, "invocation_state", None)
    if not isinstance(state, dict):
        return False
    request_state = state.setdefault("request_state", {})
    if not isinstance(request_state, dict):
        return False
    request_state["stop_event_loop"] = True
    return True


_END_RUN_RESULT = (
    "This diagnosis has ended: {reason}, and a tool was called after the "
    "instruction to stop. No further tools will run and no further turns will "
    "be taken."
)


def build_tools(tools: TroubleshootingTools, budget: RunBudget) -> List[Any]:
    """Wrap the four evidence tools as Strands tools, behind the budget.

    Each wrapper does three things before the tool runs: counts the call,
    refuses to do work once a limit is reached, and converts a ``ToolError``
    into readable text. That last one matters — a tool that raises into the
    agent loop gives the model an opaque failure, while a sentence saying which
    log group was not found gives it a next action.

    **Every call returns a result, including a refused one.** Bedrock rejects a
    request whose history holds a ``toolUse`` without a matching
    ``toolResult``, so a wrapper that raised instead of returning would fail
    the run rather than end it. Ending the loop is requested from Strands
    instead, through ``_request_loop_stop``, which takes effect only after
    every result of the turn has been recorded.

    Each tool takes ``tool_context`` (``@tool(context=True)``), which Strands
    injects and leaves out of the tool spec the model sees. It is annotated
    ``Any`` rather than ``ToolContext`` because the decorator resolves
    annotations with ``get_type_hints``, and ``ToolContext`` would be imported
    in this function's scope, not the module's.

    The ``strands`` import is local, matching the house pattern: the layer is
    absent in the unit-test environment, and the tools themselves are plain
    methods that the tests exercise directly.
    """
    from strands import tool

    def guarded(
        name: str, call: Callable[..., str], tool_context: Any, **kwargs: Any
    ) -> str:
        decision, reason = budget.admit(_turn_of(tool_context))
        if decision == END_RUN:
            # The model was told to stop in an earlier turn and called a tool
            # anyway. Asking again would buy another full turn, so the loop is
            # ended once this turn's results are in and run_diagnosis writes
            # the answer.
            requested = _request_loop_stop(tool_context)
            logger.warning(
                "ending the run: %s was called in a turn after the stop "
                "instruction (%s); loop stop requested=%s",
                name,
                reason,
                requested,
            )
            return json.dumps(
                {"stopped": reason, "instruction": _END_RUN_RESULT.format(reason=reason)}
            )
        if decision == STOP_INSTRUCTION:
            logger.info("refusing %s: %s", name, reason)
            # JSON rather than bare text so the thinking-step stream can tell
            # a refusal from a successful call: a plain string summarises as
            # "completed" and reads as a success in the UI.
            return json.dumps(
                {
                    "stopped": reason,
                    "instruction": _STOP_INSTRUCTION.format(reason=reason),
                }
            )
        try:
            return call(**kwargs)
        except ToolError as exc:
            logger.info("%s could not gather evidence: %s", name, exc)
            return json.dumps(
                {
                    "error": str(exc),
                    # The author-written label, safe for the thinking-step
                    # stream. Several of these messages embed a botocore
                    # exception's text or a log group name the model supplied.
                    "errorSummary": exc.summary,
                    "tool": name,
                }
            )
        except Exception as exc:  # noqa: BLE001 - the model gets to see this
            logger.exception("%s failed", name)
            return json.dumps(
                {
                    "error": f"{type(exc).__name__}: {exc}",
                    # The exception type alone, for the thinking-step stream.
                    # The message above can carry account-specific ARNs from
                    # botocore, and the model and the log are the right readers
                    # for that, not a UI panel.
                    "fault": type(exc).__name__,
                    "tool": name,
                    "note": "This is a fault in the tool, not evidence about LMA.",
                }
            )

    @tool(context=True)
    def discover_log_groups(components: str = "", tool_context: Any = None) -> str:
        """List this LMA deployment's CloudWatch log groups and what each holds.

        Call this before any log search. Log group names in this solution are
        not derivable from the stack name, so the names returned here are the
        only ones that can be queried.

        Args:
            components: Optional comma-separated component filter, e.g.
                "virtual-participant,vp-launch-state-machine". Omit to list
                everything.

        Returns:
            The log groups with their owning component, whether CloudWatch
            currently stores bytes for each, and a note on what each
            component's logs contain. A group with no stored bytes is a hint
            about where to look first and NOT proof that the path is unused —
            a group reports none once everything in it has aged past the
            retention period — so never skip a group on that alone. Use
            get_stack_parameters to find the paths this deployment genuinely
            does not run.
        """
        return guarded(
            "discover_log_groups",
            tools.discover_log_groups,
            tool_context,
            components=components or None,
        )

    @tool(context=True)
    def search_logs(
        log_group_names: str,
        search_terms: str = "",
        query_string: str = "",
        lookback_hours: int = 0,
        limit: int = 0,
        tool_context: Any = None,
    ) -> str:
        """Run one CloudWatch Logs Insights query over one or more log groups.

        Use this for every "why", every timeline and every count. Supply
        search_terms to read matching lines; supply query_string for
        aggregation, field extraction or time bucketing.

        Args:
            log_group_names: Comma-separated log group names, exactly as
                discover_log_groups returned them.
            search_terms: Comma-separated literal substrings. A line matching
                any of them is returned, so put alternatives (an id and the
                markers you expect) in one call rather than one call each.
                Ignored if query_string is given.
            query_string: A complete Logs Insights query, for example
                'fields @message | filter @message like "VP exit:"
                | parse @message /trigger=(?<t>[^\\s"]+)/ | stats count() by t'.
            lookback_hours: How far back to search. Defaults to the
                deployment's configured window.
            limit: Maximum rows. Defaults to the configured maximum.

        Returns:
            The resolved query, the time window searched, the matching rows and
            the bytes scanned. A row that is a log line carries the logGroup
            and @logStream it came from; quote those, not a name you searched.
        """
        return guarded(
            "search_logs",
            tools.search_logs,
            tool_context,
            log_group_names=log_group_names,
            search_terms=search_terms or None,
            query_string=query_string or None,
            lookback_hours=lookback_hours or None,
            limit=limit or None,
        )

    @tool(context=True)
    def get_vp_record(vp_id: str, tool_context: Any = None) -> str:
        """Read one virtual participant's current record.

        Gives the current status, the prose status detail, the structured
        exit code, and, when it was ended from outside, when and why
        (endedAt, endReason). It does NOT give a timeline, and most of the exit
        taxonomy is not stored here — search the virtual-participant log group
        for that.

        Args:
            vp_id: The virtual participant id.

        Returns:
            The record, an endAssessment saying what the record shows about how
            the participant ended and the one search that corroborates it, and
            the field-level notes needed to read the record correctly.
        """
        return guarded("get_vp_record", tools.get_vp_record, tool_context, vp_id=vp_id)

    @tool(context=True)
    def get_stack_parameters(tool_context: Any = None) -> str:
        """Read this deployment's CloudFormation parameters.

        Call this first. It says which components are deployed and therefore
        where evidence can exist at all — in particular VPLaunchType, which
        decides whether the virtual participant's logs are in the MicroVM group
        or the Fargate one.

        Returns:
            The parameters that determine the architecture, annotated, then the
            rest.
        """
        return guarded("get_stack_parameters", tools.get_stack_parameters, tool_context)

    return [get_stack_parameters, discover_log_groups, get_vp_record, search_logs]


# ── Run ─────────────────────────────────────────────────────────────────────


def build_question(event: Dict[str, Any]) -> str:
    """Turn the invocation into the question the agent is asked.

    The scope identifiers are restated as facts rather than left in the prose,
    because the agent has to pass them to a tool verbatim and a model that has
    to extract an id from a sentence sometimes extracts it wrongly.
    """
    query = str(event.get("query") or "").strip()
    if not query:
        query = "Diagnose the most recent failure in this deployment."
    lines = [f"QUESTION: {query}", "", f"LMA stack: {LMA_STACK_NAME or '(not configured)'}"]
    if event.get("vpId"):
        lines.append(f"Virtual participant id in scope: {event['vpId']}")
    if event.get("callId"):
        lines.append(f"Meeting id in scope: {event['callId']}")
    lines.append(f"Current time (UTC): {datetime.now(timezone.utc).isoformat()}")
    return "\n".join(lines)


def remaining_seconds(context: Any) -> Optional[float]:
    """Seconds left in this Lambda invocation, or None if it cannot be read.

    Read from the context rather than from the function's configured Timeout,
    because the Timeout is a template value an operator can change and the
    agent's own budget has to stay inside whatever it currently is.
    """
    getter = getattr(context, "get_remaining_time_in_millis", None)
    if not callable(getter):
        return None
    try:
        return float(getter()) / 1000.0
    except Exception:  # noqa: BLE001 - an unreadable clock is not fatal
        return None


def configured_model_id() -> str:
    """The model the agent runs on: the meeting assistant's.

    The Amazon Bedrock Models section's value on the Configuration page, else
    the shipped default in setting_defaults.json, run within the section's Model
    inference geography.
    """
    return resolve_model_id(
        read_setting(
            "language_models",
            "meetingAssistModelId",
            default=FALLBACK_MODEL_ID,
        ),
        region=os.environ.get("AWS_REGION", ""),
    )


def output_token_ceiling(model_id: str, limits: AgentLimits) -> int:
    """The ``max_tokens`` the agent's model is given for one turn.

    The configured limit for Claude, whose output limits are all above its
    maximum, and at most NON_CLAUDE_MAX_OUTPUT_TOKENS for anything else. A
    lowered value is logged, for the same reason ``_read`` logs a clamp: a limit
    that quietly became a different one is an hour of somebody's debugging.
    """
    configured = limits.max_output_tokens
    if claude_major_version(model_id) is not None or configured <= NON_CLAUDE_MAX_OUTPUT_TOKENS:
        return configured
    logger.info(
        "using an output limit of %d per turn for %s rather than the configured %d",
        NON_CLAUDE_MAX_OUTPUT_TOKENS,
        model_id,
        configured,
    )
    return NON_CLAUDE_MAX_OUTPUT_TOKENS


#: Appended to an answer that stopped at the output ceiling, so a reader does
#: not take a missing section for one the model chose to leave out.
_CUT_OFF_NOTE = (
    "\n\n---\n*This answer stopped at the {limit}-token output limit for one model "
    "turn, so it may be incomplete. Ask again with a narrower question, or raise "
    "`TROUBLESHOOTING_MAX_OUTPUT_TOKENS` on the troubleshooting function.*"
)


def answer_at_output_limit(messages: Any, max_tokens: int, budget: RunBudget) -> str:
    """What the caller gets when the model's turn stopped at ``max_tokens``.

    Strands appends that turn to the conversation before it raises
    ``MaxTokensReachedException``. When the turn had begun the answer — its
    text has a section heading — that answer is returned as far as it got,
    marked as incomplete. Otherwise (the turn stopped while reasoning, or while
    asking for a tool, which Strands rewrites as a sentence saying so) the
    caller gets the same three-section "Not determined" answer as a run ended
    at any other limit. Only ``text`` blocks are read, so the model's reasoning
    is never returned. The run is not resumed: see the module docstring.
    """
    text = ""
    last = messages[-1] if messages else None
    if isinstance(last, Mapping) and last.get("role") == "assistant":
        text = "".join(
            str(block.get("text") or "")
            for block in last.get("content") or []
            if isinstance(block, Mapping) and "text" in block
        )
    if _ANY_SECTION_HEADING.search(text):
        return strip_preamble(text) + _CUT_OFF_NOTE.format(limit=max_tokens)
    return _TRUNCATED_ANSWER.format(
        reason=budget.ended_because, usage=json.dumps(budget.as_dict(), indent=2)
    )


def run_diagnosis(event: Dict[str, Any], context: Any = None) -> Dict[str, Any]:
    """Diagnose one question and return the answer with its run metadata."""
    model_id = configured_model_id()
    limits = AgentLimits()
    budget = RunBudget(limits, remaining_seconds=remaining_seconds(context))
    logger.info(
        "troubleshooting run starting: limits=%s budget=%s",
        json.dumps(limits.as_dict()),
        json.dumps(budget.as_dict()),
    )

    system_prompt = troubleshooting_prompt.get_system_prompt(
        DYNAMODB_CLIENT, PROMPT_TABLE_NAME
    )

    tools_impl = TroubleshootingTools(
        logs_client=LOGS_CLIENT,
        dynamodb_client=DYNAMODB_CLIENT,
        cloudformation_client=CLOUDFORMATION_CLIENT,
        stack_name=LMA_STACK_NAME,
        vp_table_name=VP_TABLE_NAME,
        limits=limits,
        appsync_api_id=APPSYNC_API_ID,
        deadline=budget.deadline,
    )

    from strands import Agent
    from strands.models import BedrockModel
    from strands.types.exceptions import MaxTokensReachedException

    max_tokens = output_token_ceiling(model_id, limits)
    model_kwargs: Dict[str, Any] = {
        "model_id": model_id,
        "max_tokens": max_tokens,
        # The project's aggressive Bedrock retry profile, passed explicitly:
        # BedrockModel builds its own client, so a config left on the module
        # would simply not be used and the model would run on the SDK's
        # defaults. Cross-region inference profiles make a first attempt fail
        # often enough that the difference is a working deployment versus an
        # intermittent one.
        "boto_client_config": BEDROCK_CONFIG,
        **get_guardrail_config(),
    }
    if accepts_temperature(model_id):
        model_kwargs["temperature"] = AGENT_TEMPERATURE

    hook = ThinkingStepHookProvider(
        budget,
        call_id=str(event.get("callId") or ""),
        message_id=str(event.get("messageId") or ""),
        vp_id=str(event.get("vpId") or ""),
        requester=str(event.get("requester") or ""),
    )
    agent = Agent(
        model=BedrockModel(**model_kwargs),
        system_prompt=system_prompt,
        tools=build_tools(tools_impl, budget),
        hooks=[hook],
    )

    try:
        try:
            result: Any = agent(build_question(event))
        except MaxTokensReachedException:
            # Not an error either: the model's turn stopped at its output
            # ceiling. The evidence behind it has already been paid for, so the
            # caller gets what the model wrote, or the three sections saying
            # which limit was reached, rather than a failed run.
            result = None
            budget.ended_because = (
                f"the {max_tokens}-token output limit for one model turn was reached"
            )
            budget.stopped_because = budget.stopped_because or budget.ended_because
            logger.warning("troubleshooting run stopped: %s", budget.ended_because)
        if result is None:
            answer = answer_at_output_limit(agent.messages, max_tokens, budget)
        elif budget.ended_because is not None:
            # Not an error: the run reached a limit, the model kept calling
            # tools, and the loop was ended rather than paying for another
            # turn. The agent's final message is then the turn that asked for
            # those tools, not an answer, so it is replaced: the caller still
            # gets the output contract's three sections, saying plainly that
            # nothing was concluded.
            answer = _TRUNCATED_ANSWER.format(
                reason=budget.ended_because, usage=json.dumps(budget.as_dict(), indent=2)
            )
        else:
            answer = strip_preamble(str(result))
    finally:
        # In a `finally` so a run that raised still records what it spent. A
        # failed diagnosis has usually made several Bedrock calls, and that is
        # exactly the cost somebody wants to see.
        #
        # Formatted into the message rather than passed as `extra`: this
        # function logs through the stdlib logger to a log group with no JSON
        # format, where `extra` fields are dropped. These numbers are the only
        # record of what a diagnosis cost, so they have to be in the line.
        logger.info(
            "troubleshooting run finished: model=%s budget=%s",
            model_id,
            json.dumps(budget.as_dict()),
        )

    return {
        "answer": answer,
        "modelId": model_id,
        "usage": budget.as_dict(),
        "truncated": budget.stopped_because is not None,
    }


def handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """Lambda entry point.

    Returns 200 with the diagnosis, 400 when the deployment is not configured
    for diagnosis, or 500 when the run itself failed. A failure is not retried:
    see the module docstring.

    **An error body carries a fixed message and an exception type, never the
    exception's text.** The same rule the thinking-step stream follows: the
    troubleshooting resolver forwards ``error`` to the browser, and a botocore
    message can carry an account-specific ARN. The full text goes to the log, which is where someone
    diagnosing the diagnoser should be looking anyway.
    """
    try:
        result = run_diagnosis(event or {}, context)
    except troubleshooting_prompt.PromptUnavailableError as exc:
        logger.error("refusing to diagnose without a system prompt: %s", exc)
        return {
            "statusCode": 400,
            "body": json.dumps(
                {
                    "error": "The troubleshooting agent's system prompt is not "
                    "available, so it will not run. The function's log says "
                    "which item could not be read.",
                    "errorType": type(exc).__name__,
                }
            ),
        }
    except Exception as exc:  # noqa: BLE001 - one failed run, reported as one
        logger.exception("the troubleshooting run failed")
        return {
            "statusCode": 500,
            "body": json.dumps(
                {
                    "error": "The diagnosis could not be completed. The "
                    "function's log carries the failure.",
                    "errorType": type(exc).__name__,
                }
            ),
        }
    return {"statusCode": 200, "body": json.dumps(result)}
