"""Optional Claude provider for the AI Analyst: two gates (site API key + Org Admin switch), audited, and the real
analyst loop on a real PX4 log with the Anthropic client scripted at the HTTP-response level (no network in CI)."""

import json
from types import SimpleNamespace

from test_runs import REAL, _setup, stores  # noqa: F401

from app import analyst, analyst_claude, worker


def test_conversion_groups_tool_results_and_replays_claude_blocks_verbatim():
    raw = [{"type": "thinking", "thinking": "", "signature": "sig"},
           {"type": "tool_use", "id": "toolu_1", "name": "channel_stats", "input": {"run_id": "r"}}]
    msgs = [{"role": "system", "content": "SYS"}, {"role": "user", "content": "q1"},
            {"role": "assistant", "content": ""},  # empty local-model turn: skipped, not sent as empty text
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": "", "tool_calls": [], "_raw": raw},
            {"role": "tool", "tool_call_id": "toolu_1", "name": "channel_stats", "content": "{}"},
            {"role": "tool", "tool_call_id": "toolu_2", "name": "channel_stats", "content": "{}"}]
    tools = [{"type": "function", "function": {"name": "channel_stats", "description": "d", "parameters": {
        "type": "object", "properties": {"run_id": {"type": "string"}}}}}]
    system, conv, ctools = analyst_claude.to_claude(msgs, tools)
    assert system == "SYS" and ctools[0]["name"] == "channel_stats" and ctools[0]["input_schema"]["type"] == "object"
    assert [m["role"] for m in conv] == ["user", "assistant", "user"]
    assert [b["text"] for b in conv[0]["content"]] == ["q1", "q2"]
    assert conv[1]["content"] is raw  # thinking + tool_use exactly as Claude produced them
    assert [b["tool_use_id"] for b in conv[2]["content"]] == ["toolu_1", "toolu_2"]  # one message for one step


def test_mid_output_fallback_echo_rule():
    blocks = [{"type": "thinking"}, {"type": "text", "text": "a"}, {"type": "tool_use", "id": "x"},
              {"type": "fallback"}, {"type": "thinking"}, {"type": "tool_use", "id": "y"}]
    assert [b["type"] for b in analyst_claude._echo(blocks)] == ["text", "fallback", "thinking", "tool_use"]


def test_provider_switch_is_gated_and_audited(client, as_user, org, monkeypatch):
    admin, lead = as_user(org, "admin", "org_admin"), as_user(org, "lead", "program_lead")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert client.put("/analyst/provider", json={"provider": "claude"}, headers=lead).status_code == 403
    assert client.put("/analyst/provider", json={"provider": "claude"}, headers=admin).status_code == 409  # air-gapped
    monkeypatch.setenv("ANTHROPIC_API_KEY", "set-by-site-operator")
    assert client.put("/analyst/provider", json={"provider": "claude"}, headers=admin).json()["provider"] == "claude"
    st = client.get("/analyst/status", headers=lead).json()
    assert st["provider"] == "claude" and st["model"] == analyst_claude.MODEL and st["can_configure"] is False
    monkeypatch.delenv("ANTHROPIC_API_KEY")  # operator removes the key: the org falls back to the local model
    assert client.get("/analyst/status", headers=lead).json()["provider"] == "local"
    audit = client.get("/audit", headers=admin).json()
    assert any(a["action"] == "analyst.provider.set" and a["detail"]["before"] == "local"
               and a["detail"]["after"] == "claude" and a["detail"]["key_changed"] is False for a in audit)


def test_claude_runs_the_same_hardened_tool_loop_on_a_real_log(client, as_user, org, stores, monkeypatch):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    run = client.post(f"/programs/{pid}/runs", files={"file": ("sortie.ulg", (REAL / "sample.ulg").read_bytes())},
                      headers=lead).json()
    worker.ingest(stores.queued[-1])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "set-by-site-operator")
    assert client.put("/analyst/provider", json={"provider": "claude"},
                      headers=as_user(org, "admin", "org_admin")).status_code == 200
    sent = []

    def block(**d):
        return SimpleNamespace(to_dict=lambda: d)

    def create(**req):
        sent.append(req)
        results = [b for m in req["messages"] if m["role"] == "user"
                   for b in m["content"] if b["type"] == "tool_result"]
        if not results:
            content = [block(type="thinking", thinking="", signature="s1"),
                       block(type="tool_use", id="toolu_1", name="channel_stats",
                             input={"run_id": run["id"], "channel": "sensor_combined.accelerometer_m_s2[2]"})]
            return SimpleNamespace(stop_reason="tool_use", content=content, model=analyst_claude.MODEL)
        stats = json.loads(results[-1]["content"])
        return SimpleNamespace(stop_reason="end_turn", model=analyst_claude.MODEL, content=[
            block(type="text", text=f"Peak vertical accel: {stats['min']:.2f} m/s² in {stats['run']}.")])

    fake = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setattr(analyst_claude, "_get", lambda api_key=None: fake)
    monkeypatch.setattr(analyst, "_llm", lambda m, t: (_ for _ in ()).throw(AssertionError("local model used")))
    out = client.post("/analyst/chat", headers=lead, json={
        "run_id": run["id"], "messages": [{"role": "user", "content": "What was the peak vertical acceleration?"}]})
    assert out.status_code == 200, out.text
    out = out.json()
    assert out["provider"] == "claude" and out["reply"].startswith("Peak vertical accel: -14.11 m/s²")  # real IMU
    assert out["trace"][0]["tool"] == "channel_stats" and out["trace"][0]["ok"]
    second = sent[1]
    assert second["model"] == analyst_claude.MODEL and second["fallbacks"] == "default"
    assert second["messages"][1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "s1"}  # verbatim
    assert second["system"] == sent[0]["system"] and second["tools"] == sent[0]["tools"]  # frozen prefix
    audit = client.get("/audit", headers=as_user(org, "admin", "org_admin")).json()
    q = next(a for a in audit if a["action"] == "analyst.query")
    assert q["detail"]["provider"] == "claude" and q["detail"]["model"] == analyst_claude.MODEL


def test_silently_truncated_local_prompt_fails_loudly(monkeypatch):
    """Measured on Ollama: an 18k-token prompt came back as prompt_tokens=2050 (its 2048 default window)."""
    import io

    import pytest
    from fastapi import HTTPException

    reply = {"choices": [{"message": {"content": "The JSON shows actuator outputs..."}}],
             "usage": {"prompt_tokens": 2050}}
    monkeypatch.setattr(analyst, "LLM_URL", "http://model.local/v1")
    monkeypatch.setattr(analyst.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(json.dumps(reply).encode()))
    big = [{"role": "user", "content": "x " * 20000}]
    with pytest.raises(HTTPException) as e:
        analyst._llm(big, [])
    assert e.value.status_code == 503 and "truncated the prompt to 2050 tokens" in e.value.detail
    reply["usage"]["prompt_tokens"] = 9000  # window big enough: the answer passes through
    assert analyst._llm([{"role": "user", "content": "x " * 10000}], [])["content"].startswith("The JSON")
