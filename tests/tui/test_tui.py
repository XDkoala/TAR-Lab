import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from tar_lab.cli import main as cli_main
from tar_lab.core.ledger import Ledger
from tar_lab.core.pricing import estimate_usd
from tar_lab.core.workorder import Limits, Usage, WorkOrder, WorkResult
from tar_lab.orchestration.kernel import Project
from tar_lab.tui import render
from tar_lab.tui.activity import ActivityTail
from tar_lab.tui.app import Tui
from tar_lab.tui.state import ProjectState

CHARTER = {"idea": "idea", "title": "小型世界模型", "goal": "workshop paper",
           "target_venue": "workshop", "constraints": "8 GB GPU", "budget_usd": 20,
           "deadline_hours": 24, "approval_points": ["topic"], "max_deep_searches": 2}
QUESTION = {"qid": "q9-1", "kind": "approval", "text": "批准候选 A？",
            "options": ["批准", "暂不批准"], "default": "暂不批准"}


def _order(oid: str, role: str = "engineer") -> WorkOrder:
    return WorkOrder(oid, role, "codex", f"{role} goal", ("reports/x.md",), "ok", Limits(600))


def _item(kind: str, status: str, **fields: Any) -> str:
    event = "item.started" if status == "in_progress" else "item.completed"
    return json.dumps({"type": event, "item": {"id": fields.pop("id"), "type": kind,
                                               "status": status, **fields}})


@pytest.fixture
def project(tmp_path: Path) -> Path:
    p = Project(tmp_path / "proj")
    p.init()
    ledger = Ledger(p.ledger_path)
    ledger.append("project.charter", None, {"charter": CHARTER,
                                             "usage": {"input_tokens": 1000}})
    ledger.append("order.created", "o1-1-researcher",
                  {"order": _order("o1-1-researcher", "researcher").to_dict()})
    ledger.append("order.started", "o1-1-researcher", {"attempt": 1})
    result = WorkResult("done", "调研完成", usage=Usage(2_000_000, 1_000_000, 10_000),
                        session_id="s1", wall_seconds=300)
    ledger.append("order.finished", "o1-1-researcher", {"result": result.to_dict()})
    ledger.append("order.created", "o5-1-engineer", {"order": _order("o5-1-engineer").to_dict()})
    ledger.append("order.started", "o5-1-engineer", {"attempt": 1})
    ledger.append("order.process", "o5-1-engineer", {"pgid": 4242})
    ledger.append("user.question", None, QUESTION)
    ledger.append("user.message", None, {"text": "将预算提高到 $50", "now": False})
    ledger.close()
    d = p.attempt_dir("o5-1-engineer", 1)
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text("\n".join([
        _item("command_execution", "completed", id="i1",
              command="/bin/bash -lc 'nvidia-smi\nexit 0'", exit_code=0),
        _item("file_change", "completed", id="i2",
              changes=[{"path": str(p.workspace / "code/run.py"), "kind": "add"}]),
        _item("command_execution", "in_progress", id="i3",
              command="/bin/bash -lc \"python code/run.py --steps 10\""),
    ]) + "\n")
    return p.root


def _state(root: Path) -> ProjectState:
    return ProjectState(root, {"codex": "gpt-6.1-sol"}, "gpt-6.1-sol")


def test_activity_tail_is_incremental_and_skips_partial_lines(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text(_item("command_execution", "in_progress", id="a",
                          command="/bin/bash -lc 'ls -la'") + "\n" + '{"type": "item.comp')
    tail = ActivityTail(path)
    steps = tail.poll()
    assert [(s.kind, s.text, s.status) for s in steps] == [("command", "ls -la", "running")]
    with path.open("w") as f:  # the agent finishes the half-written line and the command
        f.write(_item("command_execution", "in_progress", id="a",
                      command="/bin/bash -lc 'ls -la'") + "\n")
        f.write(_item("command_execution", "failed", id="a", command="ls -la",
                      exit_code=1) + "\n")
        f.write(_item("mcp_tool_call", "completed", id="b", server="undermind",
                      tool="search_papers", arguments={"query": "world models"}) + "\n")
    tail = ActivityTail(path)
    assert [(s.text, s.status) for s in tail.poll()] == [
        ("ls -la", "failed"), ("undermind.search_papers(world models)", "ok")]


def test_snapshot_phase_cost_agents_and_gpu(project: Path) -> None:
    from tar_lab.tui.system import GpuInfo

    state = _state(project)
    view = state.snapshot(GpuInfo(30, 2048, 8151, {4242: 1536}))
    assert view.title == "小型世界模型" and view.phase == "approval"
    assert list(view.questions) == ["q9-1"] and view.unread == 1
    assert view.deep_max == 2 and view.deadline_h == 24 and view.budget_usd == 20
    [engineer] = view.agents
    assert engineer.id == "o5-1-engineer" and engineer.status == "running"
    assert engineer.gpu_mib == 1536 and engineer.model == "gpt-6.1-sol"
    assert [s.text for s in engineer.steps] == [
        "nvidia-smi …", "add code/run.py", "python code/run.py --steps 10"]
    expected = (estimate_usd("gpt-6.1-sol", Usage(2_000_000, 1_000_000, 10_000)) or 0) + \
        (estimate_usd("gpt-6.1-sol", Usage(1000)) or 0)
    assert view.spent_usd == pytest.approx(expected) and expected == pytest.approx(2.202)
    state.close()


def test_main_agent_shows_while_deciding(project: Path) -> None:
    d = project / "pi" / "decision-001"
    d.mkdir(parents=True)
    (d / "prompt.md").write_text("p")
    (d / "events.jsonl").write_text(_item("command_execution", "in_progress", id="x",
                                          command="cat reports/topic_report.md") + "\n")
    state = _state(project)
    agents = state.snapshot().agents
    assert agents[0].id == "main" and agents[0].steps[0].text == "cat reports/topic_report.md"
    (d / "answer.json").write_text("{}")
    assert state.snapshot().agents[0].id != "main"
    state.close()


def test_clip_counts_wide_characters() -> None:
    assert render.clip("一二三四五", 6) == "一二…"
    assert render.clip("abc", 6) == "abc"


def test_panel_and_toolbar_render(project: Path) -> None:
    state = _state(project)
    view = state.snapshot()
    text = "".join(t for _, t in render.panel(view, 0, 80, verbose=True))
    assert "工程师 · o5-1-engineer" in text and "python code/run.py" in text
    assert "1 条消息" in text
    bar = "".join(t for _, t in render.toolbar(view, runner_alive=False, width=80))
    assert "等待你审批" in bar and "/run" in bar and "$20" in bar
    state.close()


def test_feed_items_render_every_kind(project: Path) -> None:
    state = _state(project)
    console = Console(file=io.StringIO(), width=100)
    orders = state.ledger.orders()
    rendered = [render.feed_item(e, orders) for e in state.ledger.events()]
    for r in rendered:
        if r is not None:
            console.print(r)
    out = console.file.getvalue()  # type: ignore[attr-defined]
    assert "调研员 · o1-1-researcher 完成" in out and "需要你审批 · q9-1" in out
    assert "将预算提高到 $50" in out
    state.close()


@dataclass
class FakeLab:
    ledger: Ledger
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def say(self, text: str, *, now: bool = False) -> None:
        self.calls.append(("say", (text, now)))
        self.ledger.append("user.message", None, {"text": text, "now": now})

    def reply(self, qid: str, answer: str, *, own: bool = False) -> None:
        self.calls.append(("reply", (qid, answer)))
        self.ledger.append("user.reply", None, {"qid": qid, "answer": answer, "auto": False})

    def pause(self) -> None:
        self.calls.append(("pause", None))


@pytest.fixture
def session(project: Path) -> Iterator[tuple[Tui, FakeLab, Any, io.StringIO]]:
    state = _state(project)
    lab = FakeLab(state.ledger)
    out = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        tui = Tui(state, lambda: lab, Console(file=out, width=120), refresh_seconds=0.05,  # type: ignore[arg-type, return-value]
                  gpu=lambda: None, runners=lambda _: [1])
        yield tui, lab, pipe, out
        tui.close()
    state.close()


def test_history_writes_logical_lines_at_any_width(
        session: tuple[Tui, FakeLab, Any, io.StringIO]) -> None:
    tui, lab, _, out = session
    paragraph = "复核 **配对任务** 和 `run.py` " + "中文内容 " * 9 + "结束"
    plain = paragraph.replace("**", "").replace("`", "")
    # Explicit paragraph breaks, list markers and code indentation belong to the transcript.
    message = f"{paragraph}\n\n- {paragraph}\n\n> {paragraph}\n\n```py\n    x = 42\n```"
    events = [lab.ledger.append("pi.message", None, {"text": message}),
              lab.ledger.append("user.message", None, {"text": plain}),
              lab.ledger.append("order.finished", "o5-1-engineer", {
                  "result": {"status": "done", "summary": plain}})]
    orders = lab.ledger.orders()
    transcripts = []
    for width in (120, 26, 120):
        tui.console.width = width
        out.seek(0)
        out.truncate()
        for event in events:
            item = render.feed_item(event, orders)
            assert item is not None
            tui.emit(item)
        transcripts.append(out.getvalue())
    assert transcripts[0] == transcripts[1] == transcripts[2]
    assert transcripts[0].count(plain) == 5
    assert f"{plain}\n\n" in transcripts[0]
    assert f" • {plain}" in transcripts[0] and "    x = 42" in transcripts[0]


def _drive(tui: Tui, pipe: Any, *keys: str) -> None:
    def feed() -> None:
        for k in keys:
            time.sleep(0.3)
            pipe.send_text(k)
    t = threading.Thread(target=feed, daemon=True)
    t.start()
    tui.run(patch=False)
    t.join(5)


def test_transcript_scroll_and_resize() -> None:
    from rich.text import Text

    from tar_lab.tui.transcript import Transcript

    history = Transcript()
    history.items.extend(Text(f"消息 {i}") for i in range(8))

    def visible(width: int = 24) -> list[str]:
        content = history.create_content(width, 3)
        return ["".join(text for _, text, *_ in content.get_line(i))
                for i in range(content.line_count)]

    assert visible() == ["消息 5", "消息 6", "消息 7"]
    history.scroll(2)
    history.items.append(Text("后来收到的消息"))
    assert visible() == ["消息 3", "消息 4", "消息 5"]
    history.scroll(-2)
    assert visible()[-1] == "后来收到的消息"
    assert visible(6)[-1] != "后来收到的消息"
    assert visible()[-1] == "后来收到的消息"
    history.clear()
    assert visible() == [""]
    history.scroll(3)
    assert visible() == [""]
    history.items.append(Text("第一条消息"))
    assert visible() == ["第一条消息"]


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a tmux pseudo-terminal")
def test_resizing_a_running_order_does_not_leave_live_rows(project: Path) -> None:
    # Exercise terminal reflow and SIGWINCH while an actual prompt is being redrawn.
    command = (
        "from pathlib import Path; from rich.console import Console; "
        "from tar_lab.tui.app import Tui; from tar_lab.tui.state import ProjectState; "
        "from tar_lab.tui import app, keyboard; "
        "app.copy_text = lambda text: bool((Path(sys.argv[1])/'test.clip').write_text(text)); "
        "keyboard.paste_text = lambda: (Path(sys.argv[1])/'test.clip').read_text(); "
        "keyboard._shift_for_legacy_z = lambda: False; "
        "import sys; state = ProjectState(Path(sys.argv[1]), {}, 'test'); "
        "Tui(state, lambda: None, Console(), gpu=lambda: None, runners=lambda _: []).run()"
    )
    with tempfile.TemporaryDirectory(prefix="tar-tui-") as d:
        def tmux(*args: str) -> str:
            return subprocess.check_output(["tmux", "-S", f"{d}/tmux", "-f", "/dev/null", *args],
                                           text=True, timeout=5)

        def wait_for(check: Callable[[str], bool]) -> str:
            deadline = time.monotonic() + 8
            while True:
                screen = tmux("capture-pane", "-p", "-S", "-", "-t", "chat")
                if check(screen):
                    return screen
                assert time.monotonic() < deadline, screen
                time.sleep(.05)

        tmux("new-session", "-d", "-s", "chat", "-x", "132", "-y", "42", "env",
             "TERM=xterm-256color", f"XDG_STATE_HOME={d}", sys.executable, "-c", command,
             str(project))
        try:
            wait_for(lambda screen: "o5-1-engineer" in screen and
                     "python code/run.py" in screen)
            tmux("send-keys", "-t", "chat", "-l", "draftABC")
            ledger = Ledger(project / "ledger.sqlite")
            message = "窄屏时收到这段话，拉宽后应当重新排版。" * 2
            for width in (*range(132, 28, -3), *range(30, 133, 3)):
                tmux("resize-window", "-t", "chat", "-x", str(width), "-y", "42")
                if width == 30 and not any(e.kind == "pi.message" for e in ledger.events()):
                    ledger.append("pi.message", None, {"text": message})
                    wait_for(lambda text: "窄屏时收到" in text)
                time.sleep(.02)
            screen = wait_for(lambda text: "draftABC" in text and message in text)
            assert screen.count("python code/run.py") == 1
            ledger.append("order.finished", "o5-1-engineer",
                          {"result": WorkResult("done", "resize-test-done").to_dict()})
            ledger.close()
            screen = wait_for(lambda text: "resize-test-done" in text)
            assert "python code/run.py" not in screen
            assert screen.count("draftABC") == 1
            # The exact SGR mouse sequences sent by a terminal. The fake
            # clipboard above never accesses the user's desktop.
            lines = tmux("capture-pane", "-p", "-t", "chat").splitlines()
            y = next(i for i, s in enumerate(lines, 1) if "resize-test-done" in s)
            x = lines[y - 1].index("resize-test-done") + 1
            drag = f"\x1b[<0;{x};{y}M\x1b[<32;{x+5};{y}M\x1b[<0;{x+5};{y}m"
            tmux("send-keys", "-t", "chat", "-l", drag)
            wait_for(lambda text: "Ctrl+C 复制" in text and "取消选择" in text)
            tmux("send-keys", "-t", "chat", "Escape")
            wait_for(lambda text: "取消选择" not in text)
            assert not (project / "test.clip").exists()
            tmux("send-keys", "-t", "chat", "-l", drag)
            wait_for(lambda text: "取消选择" in text)
            tmux("send-keys", "-t", "chat", "C-c")
            wait_for(lambda text: "已复制到剪贴板" in text and "draftABC" in text)
            assert (project / "test.clip").read_text() == "resize"
            tmux("send-keys", "-t", "chat", "C-v")
            wait_for(lambda text: "draftABCresize" in text)
            tmux("send-keys", "-t", "chat", "C-z")
            wait_for(lambda text: "draftABC" in text and "draftABCresize" not in text)
            # A mouse motion in the gap must not invalidate redo.
            tmux("send-keys", "-t", "chat", "-l", "\x1b[<35;5;3M\x1b[122;6u")
            wait_for(lambda text: "draftABCresize" in text)
            tmux("send-keys", "-t", "chat", "C-z")
            wait_for(lambda text: "draftABC" in text and "draftABCresize" not in text)
            for width in (50, 132):
                tmux("send-keys", "-t", "chat", "C-a")
                tmux("resize-window", "-t", "chat", "-x", str(width), "-y", "24")
                screen = wait_for(lambda text: "自定义回答" in text and "Esc" in text
                                   and "resize-test-done" in text and "draftABC" not in text)
                assert screen.count("批准候选 A？") == 1
                assert tmux("display-message", "-p", "-t", "chat",
                            "#{alternate_on}").strip() == "1"
                tmux("send-keys", "-t", "chat", "3", "Enter", "draftReply")
                wait_for(lambda text: "你的回答" in text and "draftReply" in text)
                tmux("send-keys", "-t", "chat", "C-a")
                screen = wait_for(lambda text: "draftABC" in text and "自定义回答" not in text)
                assert "draftReply" not in screen
        finally:
            tmux("kill-server")


def test_chat_escape_preserves_draft_and_never_sends(session: tuple[Tui, FakeLab, Any, io.StringIO]) -> None:
    tui, lab, pipe, out = session
    _drive(tui, pipe, "\x1b", "换成 MiniGrid\r", "马上停下!\r", "先看日志", "\x1b",
           "再决定\r", "/pause\r", "/nope\r", "/help\r", "/quit\r")
    assert lab.calls == [("say", ("换成 MiniGrid", True)), ("say", ("马上停下!", True)),
                         ("say", ("先看日志再决定", True)), ("pause", None)]
    text = out.getvalue()
    assert "TAR-Lab" in text and "需要你审批 · q9-1" in text  # header and history
    assert "› 先看日志再决定" in text
    assert "紧急" not in text and "Enter / Esc" not in text and not tui.flash
    assert "取消操作或关闭菜单" in text
    assert "未知命令 /nope" in text


def test_escape_cancels_dialogs(session: tuple[Tui, FakeLab, Any, io.StringIO]) -> None:
    tui, lab, pipe, _ = session
    _drive(tui, pipe, "\x01", "\x1b", "/stop\r", "\x1b", "/quit\r")
    assert not lab.calls
    assert tui.view is not None and "q9-1" in tui.view.questions


@pytest.mark.parametrize(("shift", "ctrl"), [
    ("\x1b[13;2u", "\x1b[13;5u"), ("\x1b[27;2;13~", "\x1b[27;5;13~"),
])
def test_modified_enter_in_chat(session: tuple[Tui, FakeLab, Any, io.StringIO],
                                shift: str, ctrl: str) -> None:
    tui, lab, pipe, _ = session
    _drive(tui, pipe, "甲乙", "\x1b[D", shift, "中", ctrl, ctrl,
           "直接!\r", "/note 稍后!\r", "/quit\r")
    assert lab.calls == [("say", ("甲\n中乙", False)), ("say", ("直接!", True)),
                         ("say", ("稍后!", False))]


def test_ctrl_a_answers_the_open_approval(session: tuple[Tui, FakeLab, Any, io.StringIO]
                                          ) -> None:
    tui, lab, pipe, out = session
    _drive(tui, pipe, "\x01", "\r", "/quit\r")  # Ctrl+A, then Enter on the first option
    assert lab.calls == [("reply", ("q9-1", "批准"))]
    assert "你已回答 q9-1：批准" in out.getvalue()


@pytest.mark.parametrize("redo", ["\x19", "\x1b[122;6u", "\x1b[27;6;90~"])
def test_paste_undo_redo(session: tuple[Tui, FakeLab, Any, io.StringIO],
                         monkeypatch: pytest.MonkeyPatch, redo: str) -> None:
    from tar_lab.tui import keyboard

    tui, lab, pipe, _ = session
    monkeypatch.setattr(keyboard, "paste_text", lambda: "第一行\r\n/quit\r第三行")
    monkeypatch.setattr(keyboard, "_shift_for_legacy_z", lambda: False)
    _drive(tui, pipe, "甲乙\x1b[D\x16\x1a\r", "甲乙\x1b[D\x16\x1a", redo + "\r",
           "a\x16\x1a新\x19\r", "/quit\r")
    assert lab.calls == [("say", ("甲乙", True)),
                         ("say", ("甲第一行\n/quit\n第三行乙", True)),
                         ("say", ("a新", True))]


def test_legacy_redo_and_independent_answer_editing(
        session: tuple[Tui, FakeLab, Any, io.StringIO], monkeypatch: pytest.MonkeyPatch) -> None:
    from tar_lab.tui import keyboard

    tui, lab, pipe, _ = session
    shifts = iter([False, False, True, True])
    monkeypatch.setattr(keyboard, "_shift_for_legacy_z", lambda: next(shifts))
    monkeypatch.setattr(keyboard, "paste_text", lambda: "回答\n第二行")
    _drive(tui, pipe, "草稿\x1a", "\x01", "3\r\x16\x1a\x1a\r", "\x1a\r", "/quit\r")
    assert lab.calls == [("reply", ("q9-1", "回答\n第二行")), ("say", ("草稿", True))]


def test_bracketed_paste_and_missing_clipboard(
        session: tuple[Tui, FakeLab, Any, io.StringIO], monkeypatch: pytest.MonkeyPatch) -> None:
    from tar_lab.tui import keyboard

    tui, lab, pipe, _ = session
    monkeypatch.setattr(keyboard, "paste_text", lambda: None)
    _drive(tui, pipe, "输入\x1b[200~多行\r\n粘贴\x1b[201~", "\x1b[122;5u\x16\x19\r", "/quit\r")
    assert lab.calls == [("say", ("输入多行\n粘贴", True))]


def test_inline_answer_preserves_chat_and_cursor(session: tuple[Tui, FakeLab, Any, io.StringIO]
                                                ) -> None:
    tui, lab, pipe, out = session
    _drive(tui, pipe, "甲乙\x1b[D", "\x01", "3\r", "第一行\x1b[13;2u第二行\r",
           "中\r", "/quit\r")
    assert lab.calls == [("reply", ("q9-1", "第一行\n第二行")), ("say", ("甲中乙", True))]
    assert out.getvalue().count("批准候选 A？") == 1


def test_approve_command_discuss_and_switch(session: tuple[Tui, FakeLab, Any, io.StringIO]
                                           ) -> None:
    tui, lab, pipe, _ = session
    lab.ledger.append("user.question", None, {**QUESTION, "qid": "q9-2", "text": "第二个？"})
    _drive(tui, pipe, "/approve q9-2\r", "4\r", "有备选吗？\r",
           "\x01", "\t", "\x1b[B\r", "/quit\r")
    assert lab.calls == [("say", ("[q9-2] 有备选吗？", True)), ("reply", ("q9-2", "暂不批准"))]
    assert tui.view and list(tui.view.questions) == ["q9-1"]


def test_answer_layout_pages_long_questions_and_reflows() -> None:
    from prompt_toolkit.utils import get_cwidth

    from tar_lab.tui.answers import Answers

    panel = Answers()
    panel.questions = {"q9-1": {**QUESTION, "text": "开始 " + "路径/test/" * 30 + " 结束"}}
    panel.select("q9-1")

    def draw(width: int, rows: int) -> str:
        text = "".join(t for _, t, *_ in panel.render(width, rows))
        assert max(map(get_cwidth, text.splitlines())) <= width
        assert len(text.splitlines()) <= rows
        assert "批准" in text and "Esc" in text
        return text

    assert "PgUp/Dn" in draw(38, 14)
    panel.offset = 999
    assert "结束" in draw(38, 14)
    wide = draw(132, 32)
    assert "开始" in wide and "结束" in wide and "PgUp/Dn" not in wide


def test_completion_lists_commands_and_files(session: tuple[Tui, FakeLab, Any, io.StringIO]
                                             ) -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from tar_lab.tui.app import TuiCompleter

    tui, *_ = session
    tui.refresh()
    (tui.state.project.workspace / "reports").mkdir()
    (tui.state.project.workspace / "reports" / "survey.md").write_text("# s")
    comp = TuiCompleter(tui)

    def texts(s: str) -> list[str]:
        return [c.text for c in comp.get_completions(Document(s), CompleteEvent())]
    assert "/approve" in texts("/ap") and texts("/agent o5") == ["o5-1-engineer"]
    assert texts("看 @rep") == ["@reports/"] and texts("看 @reports/") == ["@reports/survey.md"]
    assert texts("/report s") == ["survey.md"]


def test_cli_routes_bare_project_to_the_interface(monkeypatch: pytest.MonkeyPatch,
                                                  project: Path) -> None:
    seen: list[tuple[Path | None, str | None]] = []

    def fake_tui(p: Path | None, lang: str | None = None) -> int:
        seen.append((p, lang))
        return 0
    monkeypatch.setattr("tar_lab.cli._tui", fake_tui)
    assert cli_main([str(project)]) == 0 and cli_main([]) == 0 and cli_main(["ui"]) == 0
    assert cli_main(["--lang", "en", str(project)]) == 0
    assert seen == [(project, None), (None, None), (None, None), (project, "en")]


def test_stale_decision_dir_is_not_thinking(project: Path) -> None:
    import os

    d = project / "pi" / "decision-001"
    d.mkdir(parents=True)
    (d / "events.jsonl").write_text("")
    old = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    os.utime(d / "events.jsonl", (old, old))
    state = _state(project)
    assert all(a.id != "main" for a in state.snapshot().agents)
    state.close()


def test_new_project_intake_in_the_terminal(tmp_path: Path) -> None:
    from tar_lab.agents.main_agent import Question
    from tar_lab.core.charter import Charter
    from tar_lab.tui.launch import create_project

    answers: list[str] = []
    created: list[Path] = []

    @dataclass
    class IntakeLab:
        root: Path

        def start(self, idea: str, ask: Any, confirm: Any) -> Charter | None:
            answers.append(idea)
            answers.append(ask(Question("budget", "预算？", ("$20", "$50"), "$20")))
            answers.append(ask(Question("venue", "目标会议？", ("workshop",), "workshop")))
            charter = Charter.from_dict(CHARTER)
            return charter if confirm(charter) else None

    out = io.StringIO()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        # idea, directory (accept default), budget: down + Enter, venue: custom answer, confirm
        for k in ("世界模型论文\r", "\r", "\x1b[B\r", "\x1b[B\r", "ICLR workshop\r", "\r"):
            pipe.send_text(k)
        root = create_project(Console(file=out, width=100), tmp_path,
                              lambda r: IntakeLab(r),  # type: ignore[arg-type, return-value]
                              lambda r: created.append(r), lambda lab, c: None)
    assert answers == ["世界模型论文", "$50", "ICLR workshop"]
    assert root is not None and created == [root] and root.parent == tmp_path / "projects"
    assert "小型世界模型" in out.getvalue()


def test_toolbar_shows_literature_use_and_undermind_trouble(project: Path) -> None:
    ledger = Ledger(project / "ledger.sqlite")
    ledger.append("undermind.call", "o1-1-researcher", {"tool": "search_papers",
                                                        "is_error": False})
    ledger.append("undermind.call", "o1-1-researcher", {"tool": "search_papers",
                                                        "is_error": True})
    ledger.append("undermind.degraded", "o1-1-researcher",
                  {"reason": "quota", "tool": "search_papers", "detail": "quota reached"})
    ledger.append("literature.call", "o1-1-researcher", {"tool": "search_papers"})
    ledger.close()
    state = _state(project)
    view = state.snapshot()
    bar = "".join(t for _, t in render.toolbar(view, runner_alive=True, width=200))
    assert "文献 Undermind 2，错 1 / 开放源 1" in bar and "额度用完，已改用开放文献源" in bar
    state.close()


def test_interface_language_switches_to_english(project: Path) -> None:
    from tar_lab.i18n import choose, set_language

    state = ProjectState(project, {"codex": "gpt-6.1-sol"}, "gpt-6.1-sol")
    try:
        set_language("en")
        bar = "".join(t for _, t in render.toolbar(state.snapshot(), False, 120))
        assert "awaiting approval" in bar and "runner stopped" in bar
        assert render.ROLES["engineer"] == "engineer"
        assert choose(None, "en") == "en" and choose("zh", "en") == "zh"
    finally:
        set_language("zh")
        state.close()
    assert render.ROLES["engineer"] == "工程师"
