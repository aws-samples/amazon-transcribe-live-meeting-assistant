"""The meeting assistant's ``business_context`` tool, backed by AWS Context.

An Admin registers one or more Agent Contexts (this deployment's own, another
team's, another LMA deployment's), each with a name and a description the agent
reads to choose between them. The tool runs ``AgenticRetrieve`` against the one
the agent names and returns the answer with its sources.

The client is created per request by ``client_for`` (see ``user_session``) so
each call signs as the user who asked. When no user identity is available (a
request with no ID token), the tool is not offered.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_ANSWER_CHARS = 6000
MAX_SOURCES = 8


@dataclass(frozen=True)
class RegisteredContext:
    name: str
    agent_context_arn: str
    description: str


def describe(contexts: list[RegisteredContext]) -> str:
    """The tool description: what each registered Agent Context knows about."""
    lines = [
        (
            "Answer questions about the organization's own data and documents (business terms, metrics, "
            "accounts, policies, past meetings) from AWS Context, with sources. Choose the context by name:"
        )
    ]
    lines += [f"- {c.name}: {c.description}" for c in contexts]
    return "\n".join(lines)


def _sources(response: dict) -> list[str]:
    by_id = {}
    for item in response.get("retrievedContext") or []:
        key = item.get("documentId") or item.get("nodeId")
        if key and key not in by_id:
            props = item.get("properties") or {}
            label = (props.get("MeetingUrl") or {}).get("stringValue") or item.get("summary") or key
            by_id[key] = str(label)[:200]
    cited = []
    for citation in response.get("citations") or []:
        for ref in citation.get("references") or []:
            key = ref.get("documentId") or ref.get("nodeId")
            if key and key not in cited:
                cited.append(key)
    ordered = cited or list(by_id)
    return [by_id.get(key, key) for key in ordered][:MAX_SOURCES]


def format_answer(response: dict) -> str:
    """The tool result: the answer, then its numbered sources."""
    auth = response.get("authorizationRequired")
    if auth:
        return (
            "This answer needs data from a source the user has not signed in to yet. "
            f"Ask the user to sign in at {auth.get('authorizationUrl')} and then ask again."
        )
    answer = (response.get("answer") or "").strip()
    if not answer:
        return "AWS Context found nothing this user can read that answers the question."
    if len(answer) > MAX_ANSWER_CHARS:
        answer = answer[:MAX_ANSWER_CHARS] + " [truncated]"
    sources = _sources(response)
    if sources:
        answer += "\n\nSources:\n" + "\n".join(f"[{i}] {s}" for i, s in enumerate(sources, 1))
    return answer


def make_business_context_tool(
    contexts: list[RegisteredContext],
    client_for: Callable[[], Any],
    *,
    session_id: str = "",
    max_iterations: int = 6,
) -> Callable[[str, str], str]:
    """The tool function; the caller wraps it with strands' ``@tool``."""
    by_name = {c.name: c for c in contexts}

    def business_context(question: str, context_name: str = "") -> str:
        context = by_name.get(context_name) or (contexts[0] if len(contexts) == 1 else None)
        if context is None:
            return f"Name one of these contexts: {', '.join(by_name)}"
        request = {
            "agentContextId": context.agent_context_arn,
            "messages": [{"role": "USER", "content": question}],
            "retrievalConfiguration": {"maxIterations": max_iterations},
        }
        if session_id:
            request["sessionId"] = session_id
        try:
            response = client_for().agentic_retrieve(**request)
        except PermissionError:
            return "AWS Context is not available for this request: no signed-in user identity."
        return format_answer(response)

    business_context.__doc__ = describe(contexts)
    return business_context
