import json
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core import preflight, pricing
from tar_lab.core.workorder import Attempt, Limits, McpServer, Usage, WorkOrder
from tar_lab.integrations.api import ApiConfig, ApiExecutor, conversation, executors, smoke
from tar_lab.integrations.api.client import ApiError, chat
from tar_lab.integrations.api.policy import Policy
from tar_lab.integrations.cli_agents.process import quota_error
from tests.fake_openai import KEY, FakeOpenAI, call, message, secret_free, write_config


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_API_KEY", KEY)
    monkeypatch.setattr(conversation, "_effective_mode", {})


def _executor(tmp_path: Path, url: str, extra: str = "") -> ApiExecutor:
    cfg = write_config(tmp_path / "models.toml", url, extra=extra)
    return executors(ApiConfig.load(cfg))["api"]


def test_config_prices_in_dollars_and_rejects_unpriced(tmp_path: Path) -> None:
    ex = _executor(tmp_path, "http://x/v1")
    assert ex.name == "api:main" and ex.model == "fake-model"
    assert ex.profile.price is not None and ex.profile.price.input == 1.0  # 2 CNY * 0.5
    assert ex.cost(Usage(1_000_000, 0, 0)) == pytest.approx(1.0)
    assert ex.unavailable() is None
    config = ApiConfig.parse({"profiles": {
        "free": {"base_url": "u", "model": "m", "key_env": "K"},
        "yen": {"base_url": "u", "model": "m", "key_env": "K",
                "price": {"input": 1, "cached_input": 1, "output": 1, "currency": "JPY"}},
        "inline": {"base_url": "u", "model": "m", "api_key": "sk-x",
                   "price": {"input": 1, "cached_input": 1, "output": 1}}}})
    assert "no price" in (config.profiles["free"].error or "")
    assert "exchange rate for JPY" in (config.profiles["yen"].error or "")
    assert "keys do not belong" in (config.profiles["inline"].error or "")
    assert config.default is None  # several profiles and no default: no plain "api"


def test_missing_key_makes_profile_unavailable(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FAKE_API_KEY")
    assert "FAKE_API_KEY is not set" in (_executor(tmp_path, "http://x/v1").unavailable() or "")


def test_ask_corrects_once_and_sums_usage(tmp_path: Path) -> None:
    schema = {"type": "object", "required": ["questions"],
              "properties": {"questions": {"type": "array"}}}
    with FakeOpenAI([message('{"nope": 1}'), message('{"questions": []}')]).running() as fake:
        answer, usage = _executor(tmp_path, fake.url).ask(
            "Ask the user.", schema, cwd=tmp_path, log_dir=tmp_path / "log")
    assert answer == {"questions": []} and usage == Usage(200, 40, 20)
    first, second = fake.requests
    assert first["path"] == "/v1/chat/completions"
    assert first["headers"]["Authorization"] == f"Bearer {KEY}"
    assert first["body"]["response_format"] == {"type": "json_object"}
    assert "'questions' is a required property" in second["body"]["messages"][-1]["content"]
    assert secret_free(tmp_path / "log") == []


def test_rate_limit_retries_then_reads_as_quota(tmp_path: Path) -> None:
    with FakeOpenAI([(429, {"error": "slow down"}), message("ok")]).running() as fake:
        profile = _executor(tmp_path, fake.url).profile
        msg, _ = chat(profile, [{"role": "user", "content": "hi"}], sleep=lambda _s: None)
        assert msg["content"] == "ok"
        fake.replies = [(429, {"error": KEY})] * 4
        with pytest.raises(ApiError) as err:
            chat(profile, [{"role": "user", "content": "hi"}], sleep=lambda _s: None)
    assert quota_error(str(err.value)) and KEY not in str(err.value)


def test_policy_rules(tmp_path: Path) -> None:
    policy = Policy.build(tmp_path, allow=["make"], deny=[r"^make\s+deploy"])
    assert policy.command("python train.py --out=results/a.json")[0] == "python"
    assert policy.command("make all") == ["make", "all"]
    for line, reason in [("curl http://x", "not on the allowed"),
                         ("python a.py | tee log", "no shell"),
                         ("git push origin main", "denied by rule"),
                         ("make deploy", "denied by rule"),
                         ("cat /etc/passwd", "outside the workspace"),
                         ("cat ../secret", "outside the workspace"),
                         ("rm -rf .git", ".git"),
                         ("sudo ls", "not on the allowed")]:
        with pytest.raises(PermissionError, match=reason):
            policy.command(line)
    assert policy.command("ls /tmp/x")
    assert policy.command(f"{sys.executable} -m tar_lab.cli baselines check")
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    assert policy.command(".venv/bin/python3 run.py")
    for line in (f"{sys.executable} script.py", "/usr/bin/python3 -c 1"):
        with pytest.raises(PermissionError, match="outside the workspace"):
            policy.command(line)
    with pytest.raises(PermissionError):
        policy.path("../x")


MCP_SERVER = textwrap.dedent("""\
    import anyio
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    TOOL = types.Tool(name="lookup", description="Look a word up.",
                      input_schema={"type": "object", "properties": {"word": {"type": "string"}},
                                    "required": ["word"]})

    async def on_list(_ctx, _params):
        return types.ListToolsResult(tools=[TOOL])

    async def on_call(_ctx, params):
        word = (params.arguments or {})["word"]
        return types.CallToolResult(content=[types.TextContent(type="text",
                                                               text=f"{word}: found")])

    async def main():
        server = Server("fake", on_list_tools=on_list, on_call_tool=on_call)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(main)
""")


def _order() -> WorkOrder:
    return WorkOrder("o1", "researcher", "api", "Write notes.", ("notes.md",), "notes exist",
                     Limits(600))


def test_executor_runs_tool_loop_with_policy_and_mcp(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    server = tmp_path / "mcp_server.py"
    server.write_text(MCP_SERVER)
    report = {"status": "done", "summary": "Wrote notes.", "deliverables": ["notes.md"],
              "sources": ["fake"]}
    script = [
        message(tool_calls=[call("write_file", {"path": "notes.md", "content": "hello\n"}),
                            call("run_command", {"command": "curl http://x"}, "c2")]),
        message(tool_calls=[call("run_command", {"command": "cat notes.md"}, "c3"),
                            call("lit__lookup", {"word": "dreamer"}, "c4"),
                            call("read_file", {"path": "../outside"}, "c5")]),
        message("I am done."),  # no tool call, no report: nudged once
        message(tool_calls=[call("submit_report", report, "c6")]),
    ]
    events: list[tuple[str, Any]] = []
    with FakeOpenAI(script).running() as fake:
        ex = _executor(tmp_path, fake.url)
        attempt = Attempt(_order(), 1, ws, tmp_path / "attempt", 120.0,
                          mcp_servers={"lit": McpServer(sys.executable, (str(server),))})
        result = ex.run(attempt, lambda kind, payload: events.append((kind, payload)))
    assert result.status == "done", result.error
    assert result.deliverables == ("notes.md",) and (ws / "notes.md").read_text() == "hello\n"
    assert result.usage == Usage(400, 80, 40)
    assert result.cost_usd == pytest.approx(ex.cost(Usage(400, 80, 40)) or -1)
    tools = [json.loads(line) for line in
             (tmp_path / "attempt" / "tools.jsonl").read_text().splitlines()]
    decisions = {t["tool"] + ":" + str(t.get("args", {}).get("command", "")): t["decision"]
                 for t in tools}
    assert decisions["run_command:curl http://x"] == "denied"
    assert decisions["run_command:cat notes.md"] == "allowed"
    assert {t["tool"]: t["decision"] for t in tools}["read_file"] == "denied"
    tool_replies = [m["content"] for r in fake.requests for m in r["body"]["messages"]
                    if m.get("role") == "tool"]
    assert any("exit code 0\nhello" in c for c in tool_replies)
    assert any(c == "dreamer: found" for c in tool_replies)
    assert any("lit__lookup" == t["function"]["name"] for t in fake.requests[0]["body"]["tools"])
    assert ("order.session", {"session_id": str((tmp_path / "attempt").resolve())}) in events
    assert ex.session_usage(str(tmp_path / "attempt")) == Usage(400, 80, 40)
    assert secret_free(tmp_path / "attempt") == [] and secret_free(ws) == []


def test_command_env_has_no_secrets(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    script = [message(tool_calls=[call("run_command", {"command": "python3 -c "
                                                       "\"import os; print(sorted(os.environ))\""})]),
              message(tool_calls=[call("submit_report", {"status": "done", "summary": "s",
                                                          "deliverables": [], "sources": []})])]
    with FakeOpenAI(script).running() as fake:
        result = _executor(tmp_path, fake.url).run(
            Attempt(_order(), 1, ws, tmp_path / "attempt", 60.0), lambda _k, _p: None)
        env_out = next(m["content"] for m in fake.requests[1]["body"]["messages"]
                       if m.get("role") == "tool")
    assert result.status == "done"
    assert "FAKE_API_KEY" not in env_out and "PATH" in env_out


def test_api_failure_crashes_with_quota_error(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("TARLAB_API_BACKOFF", "0.01")  # the worker process retries once
    with FakeOpenAI([(429, {"error": "quota"})] * 2).running() as fake:
        ex = _executor(tmp_path, fake.url)
        result = ex.run(Attempt(_order(), 1, ws, tmp_path / "attempt", 120.0),
                        lambda _k, _p: None)
    assert result.status == "crashed" and quota_error(result.error)


def test_configured_price_and_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = write_config(tmp_path / "models.toml", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("TARLAB_MODELS_CONFIG", str(cfg))
    assert pricing.estimate_usd("fake-model", Usage(1_000_000, 0, 0)) == pytest.approx(1.0)
    reqs = {r.name: r for r in preflight.requirements(["api"])}
    assert reqs["API model api"].check() is None
    monkeypatch.delenv("FAKE_API_KEY")
    assert "not set" in (reqs["API model api"].check() or "")


def test_registry_moves_everything_to_api_without_cli_agents(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tar_lab.integrations.cli_agents import codex, devin
    from tar_lab.orchestration import executors as registry

    monkeypatch.setenv("TARLAB_MODELS_CONFIG",
                       str(write_config(tmp_path / "models.toml", "http://127.0.0.1:9/v1")))
    for name in ("TARLAB_CODEX_BIN", "TARLAB_DEVIN_BIN", "TARLAB_TIERS", "TARLAB_MAIN",
                 "TARLAB_DISPATCHER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(codex, "BUNDLED_CODEX", tmp_path / "missing")
    monkeypatch.setattr(devin, "BUNDLED_DEVIN", tmp_path / "missing")
    found = registry.build()
    assert registry.unavailable(found["codex"]) and registry.unavailable(found["devin"])
    assert registry.tiers(found) == {"high": "api", "medium": "api", "low": "api"}
    assert registry.main_executor(found) == "api"
    assert registry.dispatcher_executor(found, "api") is None
    monkeypatch.setenv("TARLAB_MAIN", "api:main")
    assert registry.main_executor(found) == "api:main"


def test_key_from_dotenv_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tar_lab.integrations.api import Profile

    monkeypatch.delenv("FAKE_API_KEY")
    env = tmp_path / ".env"
    env.write_text(f"# local\nOTHER=x\nexport FAKE_API_KEY=\"{KEY}\"\n")
    profile = Profile("p", "u", "m", key_env="FAKE_API_KEY", key_file=str(env))
    assert profile.api_key() == KEY
    monkeypatch.setenv("FAKE_API_KEY", "from-env")
    assert profile.api_key() == "from-env"  # the environment wins
    raw = tmp_path / "key"
    raw.write_text(KEY + "\n")
    assert Profile("p", "u", "m", key_file=str(raw)).api_key() == KEY


RESPONSES = 'wire = "responses"\njson_mode = "json_schema"'


def test_responses_wire_ask_uses_text_format_and_chains(tmp_path: Path) -> None:
    from tests.fake_openai import response

    schema = {"type": "object", "additionalProperties": False, "required": ["questions"],
              "properties": {"questions": {"type": "array", "items": {"type": "string"}}}}
    with FakeOpenAI([response("r1", "not json"),
                     response("r2", '{"questions": ["Budget?"]}')]).running() as fake:
        answer, usage = _executor(tmp_path, fake.url, RESPONSES).ask(
            "Ask.", schema, cwd=tmp_path, log_dir=tmp_path / "log")
    assert answer == {"questions": ["Budget?"]} and usage == Usage(200, 40, 20)
    first, second = (r["body"] for r in fake.requests)
    assert fake.requests[0]["path"] == "/v1/responses"
    assert first["text"]["format"] == {"type": "json_schema", "name": "answer",
                                       "schema": schema, "strict": True}
    assert "previous_response_id" not in first and second["previous_response_id"] == "r1"
    assert len(second["input"]) == 1 and "not valid" in second["input"][0]["content"]


def test_responses_wire_runs_the_tool_loop(tmp_path: Path) -> None:
    from tests.fake_openai import response

    ws = tmp_path / "ws"
    ws.mkdir()
    report = {"status": "done", "summary": "ok", "deliverables": ["a.txt"], "sources": []}
    script = [response("r1", calls=[("c1", "write_file", {"path": "a.txt", "content": "x"}),
                                    ("c2", "run_command", {"command": "curl x"})]),
              response("r2", calls=[("c3", "submit_report", report)])]
    with FakeOpenAI(script).running() as fake:
        ex = _executor(tmp_path, fake.url, RESPONSES)
        result = ex.run(Attempt(_order(), 1, ws, tmp_path / "attempt", 60.0),
                        lambda _k, _p: None)
    assert result.status == "done" and (ws / "a.txt").read_text() == "x"
    assert result.usage == Usage(200, 40, 20)
    first, second = (r["body"] for r in fake.requests)
    tool = next(t for t in first["tools"] if t["name"] == "read_file")
    assert tool["type"] == "function" and tool["strict"] is False
    assert second["previous_response_id"] == "r1"
    outputs = {i["call_id"]: i["output"] for i in second["input"]
               if i.get("type") == "function_call_output"}
    assert outputs["c1"].startswith("Wrote") and outputs["c2"].startswith("Denied")
    assert secret_free(tmp_path / "attempt") == []


SCHEMA = {"type": "object", "required": ["questions"],
          "properties": {"questions": {"type": "array"}}}


def test_rejected_json_mode_steps_down_and_is_remembered(tmp_path: Path) -> None:
    rejected = (400, {"error": {"message": "response_format json_schema is not supported"}})
    replies = [rejected, message('{"questions": []}'), message('{"questions": [1]}')]
    with FakeOpenAI(replies).running() as fake:
        ex = _executor(tmp_path, fake.url, 'json_mode = "json_schema"\njson_strict = false')
        assert ex.ask("Ask.", SCHEMA, cwd=tmp_path, log_dir=tmp_path / "a")[0] == {"questions": []}
        assert ex.ask("Ask.", SCHEMA, cwd=tmp_path, log_dir=tmp_path / "b")[0] == \
            {"questions": [1]}
    formats = [r["body"]["response_format"] for r in fake.requests]
    assert formats[0]["json_schema"]["strict"] is False
    assert [f["type"] for f in formats] == ["json_schema", "json_object", "json_object"]
    assert conversation.json_mode(ex.profile) == "json_object"


def test_unrelated_400_is_not_stepped_down(tmp_path: Path) -> None:
    with FakeOpenAI([(400, {"error": {"message": "bad model"}})]).running() as fake:
        ex = _executor(tmp_path, fake.url, 'json_mode = "json_schema"')
        with pytest.raises(ApiError, match="bad model"):
            ex.ask("Ask.", SCHEMA, cwd=tmp_path, log_dir=tmp_path / "a")
    assert len(fake.requests) == 1 and conversation.json_mode(ex.profile) == "json_schema"


def _thinking(content: str = "", calls: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    reply = message(content, calls)
    reply["choices"][0]["message"]["reasoning_content"] = "thinking..."
    return reply


@pytest.mark.parametrize("replay", [False, True])
def test_reasoning_is_replayed_only_when_asked(tmp_path: Path, replay: bool) -> None:
    replies = [_thinking(calls=[call("add", {"a": 1, "b": 2})]), _thinking("3")]
    with FakeOpenAI(replies).running() as fake:
        ex = _executor(tmp_path, fake.url, f"replay_reasoning = {str(replay).lower()}")
        chat_ = conversation.open_conversation(ex.profile)
        chat_.user("add")
        turn = chat_.send(tools=[smoke.ADD_TOOL])
        chat_.tool_result(turn.calls[0], "3")
        chat_.send(tools=[smoke.ADD_TOOL])
    assistant = fake.requests[1]["body"]["messages"][1]
    assert ("reasoning_content" in assistant) is replay


def test_smoke_reports_each_check(tmp_path: Path) -> None:
    replies = [message("ok"), message('{"product": 51, "confidence": "high"}'),
               message(tool_calls=[call("add", {"a": 1234, "b": 5678})]), message("6,912")]
    with FakeOpenAI(replies).running() as fake:
        ex = _executor(tmp_path, fake.url)
        checks = smoke.run(ex)
    assert [(c.name, c.ok) for c in checks] == [("reply", True), ("json", True), ("tools", True)]
    assert fake.requests[3]["body"]["messages"][-1] == \
        {"role": "tool", "tool_call_id": "c1", "content": "6912"}
    assert "$" in checks[0].line(ex)
    no_usage = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    with FakeOpenAI([no_usage]).running() as fake:
        reply = smoke._plain(_executor(tmp_path, fake.url))
    assert not reply.ok and "no token usage" in reply.detail
