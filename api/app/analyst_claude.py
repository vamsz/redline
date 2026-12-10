"""Optional cloud model for the AI Analyst: Anthropic Claude.

Off unless BOTH gates are open: the site operator sets ANTHROPIC_API_KEY (air-gapped installs never do, so nothing can
leave the site), and an Org Admin switches the org's provider to "claude" (audited). Every query records the provider.

Speaks the same OpenAI-shaped messages as the local model server, so the analyst loop - tool allow-list, prompt
injection screening, grounding check - is shared. Within a turn the history is append-only and Claude's own content
blocks (thinking included) go back verbatim; across turns only text is replayed, i.e. each turn is a fresh conversation,
which is what preserved thinking requires."""

import json
import os

MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("CLAUDE_EFFORT", "medium")  # Opus 5.5's own default, set explicitly
_clients: dict = {}  # anthropic is imported on first use: 55 MB per API process that most sites never need


def available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def api_error() -> type[Exception]:
    """anthropic.APIError, for except clauses (evaluated only when an exception is already propagating)."""
    import anthropic

    return anthropic.APIError


def _get(api_key: str | None = None):
    """The site's key (ANTHROPIC_API_KEY) or an org's own key; one client per key."""
    import anthropic

    k = api_key or ""
    if k not in _clients:
        _clients[k] = anthropic.Anthropic(api_key=api_key, timeout=180.0) if api_key else anthropic.Anthropic(
            timeout=180.0)
    return _clients[k]


def check(api_key: str) -> None:
    """Cheap authenticated call; raises anthropic.APIError if the key is refused."""
    _get(api_key).models.list(limit=1)


def to_claude(messages: list[dict], tools: list[dict]) -> tuple[str, list[dict], list[dict]]:
    """OpenAI chat messages + function tools -> Claude system, messages, tools."""
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    conv: list[dict] = []
    for m in messages:
        role = m["role"]
        if role == "system":
            continue
        if role == "assistant":
            content = m.get("_raw") or [
                *([{"type": "text", "text": m["content"]}] if m.get("content") else []),
                *[{"type": "tool_use", "id": tc["id"], "name": tc["function"]["name"],
                   "input": json.loads(tc["function"].get("arguments") or "{}")} for tc in m.get("tool_calls") or []],
            ]
            if content:
                conv.append({"role": "assistant", "content": content})
            continue
        block = ({"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]} if role == "tool"
                 else {"type": "text", "text": m["content"]})
        if conv and conv[-1]["role"] == "user":
            conv[-1]["content"].append(block)  # all tool results of one step go back in ONE user message
        else:
            conv.append({"role": "user", "content": [block]})
    ctools = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
               "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}} for t in tools]
    return system, conv, ctools


def _echo(blocks: list[dict]) -> list[dict]:
    """After a mid-output fallback, blocks before the last `fallback` block lose thinking / tool_use (API rule)."""
    cut = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=-1)
    drop = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(blocks) if i >= cut or b.get("type") not in drop]


def chat(messages: list[dict], tools: list[dict], api_key: str | None = None, model: str | None = None) -> dict:
    system, conv, ctools = to_claude(messages, tools)
    r = _get(api_key).beta.messages.create(
        model=model or MODEL,
        max_tokens=16000,
        system=system,
        messages=conv,
        tools=ctools,
        output_config={"effort": EFFORT},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # a classifier decline re-runs on Anthropic's recommended model instead of failing
    )
    if r.stop_reason == "refusal":
        return {"content": "The cloud model declined this request. Rephrase it, or switch to the local model."}
    raw = _echo([b.to_dict() for b in r.content])
    calls = [{"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
             for b in raw if b.get("type") == "tool_use"]
    text = "".join(b["text"] for b in raw if b.get("type") == "text")
    return {"content": text, "tool_calls": calls, "_raw": raw, "model": r.model}
