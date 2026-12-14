"""The interactive session: scrollback feed, live sub-agent panel, input line, status bar.

The interactive screen lays out the transcript, live work orders and editor separately.
The interface never runs the project itself: it reads the ledger and writes user events, so it can be closed and
reopened at any time while ``tarlab run`` keeps working in the background.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import ConditionalContainer, HSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import BeforeInput
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.search import stop_search
from prompt_toolkit.shortcuts import choice
from prompt_toolkit.styles import Style
from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from tar_lab.i18n import Terms, language, set_language, tr
from tar_lab.orchestration.lab import Lab

from . import render
from .answers import Answers
from .clipboard import copy_text
from .keyboard import CANCEL_KEYS, CTRL_ENTER, SHIFT_ENTER, bind_editing, chat_keyboard
from .selection import SelectableLayout, Selection
from .state import ProjectState, ProjectView
from .system import GpuInfo, gpu_info, runner_pids, start_background
from .transcript import Transcript

STYLE = Style.from_dict({
    "accent": "ansicyan", "role": "bold", "dim": "#8a8a8a", "ok": "ansigreen",
    "warn": "ansiyellow", "fail": "ansired", "rule": "#4e4e4e",
    "answer-edge": "#408d90", "answer-label": "bold #55ced0",
    "answer-active": "bold bg:#164e55 #deffff", "answer-action": "#9ec6cb",
    "drag-selection": "noreverse bg:#b0e6e5 #102a32",
    "bottom-toolbar": "noreverse bg:default", "bottom-toolbar.text": "",
})

COMMANDS = Terms({
    "/help": ("命令和快捷键", "commands and keys"),
    "/status": ("项目章程与进度", "charter and progress"),
    "/agents": ("所有工单（子 Agent）", "all work orders (sub-agents)"),
    "/agent": ("某个子 Agent 的详情：/agent <工单号>", "one sub-agent in detail: /agent <order>"),
    "/approve": ("回答待审批的问题（Ctrl+A）", "answer a pending question (Ctrl+A)"),
    "/inbox": ("列出待你回答的问题", "list questions waiting for you"),
    "/note": ("给主 Agent 留言：/note <消息>", "leave a note: /note <text>"),
    "/now": ("立即发送给主 Agent：/now <消息>", "send now: /now <text>"),
    "/cost": ("花费明细（按 API 标价估算）", "spend by role (API list-price estimate)"),
    "/reports": ("列出报告", "list reports"),
    "/report": ("查看报告：/report <文件名>", "show a report: /report <file>"),
    "/pause": ("当前工单完成后暂停", "pause after the current order"),
    "/stop": ("立刻停止当前工单并暂停", "stop running orders now and pause"),
    "/resume": ("恢复已暂停的项目", "resume a suspended project"),
    "/run": ("在后台启动项目运行器", "start the project runner in the background"),
    "/lang": ("切换界面语言：/lang zh 或 /lang en", "interface language: /lang zh or /lang en"),
    "/clear": ("清屏", "clear the screen"),
    "/quit": ("退出界面（项目继续在后台运行）", "leave (the project keeps running)"),
})
REFRESH_SECONDS = 1.0
GPU_SECONDS = 5.0
HISTORY_ITEMS = 12


def _history_file() -> History:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    path = Path(base) / "tar-lab" / "history"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return FileHistory(str(path))
    except OSError:
        return InMemoryHistory()


class TuiCompleter(Completer):
    def __init__(self, tui: Tui) -> None:
        self.tui = tui

    def get_completions(self, document: Document, complete_event: CompleteEvent
                        ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            for name, meta in COMMANDS.items():
                if name.startswith(text):
                    yield Completion(name, -len(text), display_meta=meta)
            return
        if text.startswith("/") and text.count(" ") == 1:
            cmd, arg = text.split(" ")
            yield from (Completion(c, -len(arg), display_meta=m)
                        for c, m in self.tui.arguments(cmd) if c.startswith(arg))
            return
        word = document.get_word_before_cursor(WORD=True)
        if word.startswith("@"):
            yield from (Completion("@" + p, -len(word))
                        for p in self.tui.workspace_paths(word[1:]))


@dataclass
class Tui:
    state: ProjectState
    lab_factory: Callable[[], Lab]
    console: Console
    history: History | None = None
    refresh_seconds: float = REFRESH_SECONDS
    gpu: Callable[[], GpuInfo | None] = gpu_info
    runners: Callable[[Path], list[int]] = runner_pids

    def __post_init__(self) -> None:
        self.view: ProjectView | None = None
        self.verbose = False
        self.tick = 0
        self.flash = ""
        self._flash_until = 0.0
        self._seq = 0
        self._lab: Lab | None = None
        self._print_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._gpu: GpuInfo | None = None
        self._gpu_at = 0.0
        self._runner_alive = False
        self._last_interrupt = 0.0
        self._transcript: Transcript | None = None
        self._selection = Selection()
        self._live = FormattedTextControl(self._message)
        self.answers = Answers()
        self._picker = FormattedTextControl(self._answer_panel, focusable=True, show_cursor=False)
        self._editor = BufferControl(buffer=self.answers.editor,
                                     input_processors=[BeforeInput(self.answers.prompt)])
        self.session: PromptSession[Any] = PromptSession(
            message=self._inline_prompt, bottom_toolbar=self._toolbar, style=STYLE,
            completer=TuiCompleter(self), complete_while_typing=True,
            history=self.history or InMemoryHistory(), key_bindings=self._bindings(),
            refresh_interval=0.5, erase_when_done=True, reserve_space_for_menu=0)
        self.session.default_buffer.on_text_changed += lambda _: self._selection.clear()
        self.answers.editor.on_text_changed += lambda _: self._selection.clear()

    # ---- data ---------------------------------------------------------------------------

    @property
    def lab(self) -> Lab:
        if self._lab is None:
            self._lab = self.lab_factory()
        return self._lab

    @property
    def root(self) -> Path:
        return self.state.project.root

    def refresh(self) -> None:
        # A key press and the background refresh can see the same new reply.
        with self._refresh_lock:
            self._refresh_view()

    def _refresh_view(self) -> None:
        now = time.monotonic()
        if now - self._gpu_at >= GPU_SECONDS:
            self._gpu, self._gpu_at = self.gpu(), now
            self._runner_alive = bool(self.runners(self.root))
        self.view = self.state.snapshot(self._gpu)
        fresh = [e for e in self.state.ledger.events() if e.seq > self._seq]
        if fresh:
            self._seq = fresh[-1].seq
            self.emit(*(r for e in fresh
                        if (r := render.feed_item(e, self.view.orders)) is not None))

    def _refresher(self) -> None:
        while not self._stop.wait(self.refresh_seconds):
            try:
                self.refresh()
                self.tick += 1
            except Exception as exc:  # noqa: BLE001 - a bad read must not kill the interface
                self.say_flash(tr("刷新失败：", "Refresh failed: ") + str(exc))

    def arguments(self, cmd: str) -> list[tuple[str, str]]:
        view = self.view
        if view is None:
            return []
        if cmd == "/agent":
            return [(oid, f"{render.role(s.order.role)} · {render.STATUSES.get(s.status)}")
                    for oid, s in view.orders.items()]
        if cmd == "/approve":
            return [(qid, render.clip(str(q.get("text", "")), 40))
                    for qid, q in view.questions.items()]
        if cmd == "/report":
            return [(p, "") for p in self.reports()]
        if cmd == "/lang":
            return [("zh", "中文"), ("en", "English")]
        return []

    def reports(self) -> list[str]:
        d = self.state.project.workspace / "reports"
        return sorted(str(p.relative_to(d)) for p in d.rglob("*.md")) if d.is_dir() else []

    def workspace_paths(self, prefix: str) -> list[str]:
        ws = self.state.project.workspace
        base = ws / prefix if prefix.endswith("/") else (ws / prefix).parent
        try:
            entries = sorted(base.iterdir())[:200]
        except OSError:
            return []
        out = []
        for p in entries:
            if p.name.startswith("."):
                continue
            rel = str(p.relative_to(ws)) + ("/" if p.is_dir() else "")
            if rel.startswith(prefix):
                out.append(rel)
        return out[:50]

    # ---- output -------------------------------------------------------------------------

    def emit(self, *items: RenderableType) -> None:
        with self._print_lock:
            if self._transcript is not None:
                self._transcript.items.extend(items)
                return
            for item in items:
                self.console.print(item, soft_wrap=isinstance(item, (Text, Group)))

    def say_flash(self, text: str, seconds: float = 4.0) -> None:
        self.flash, self._flash_until = text, time.monotonic() + seconds

    def _width(self) -> int:
        try:
            return get_app().output.get_size().columns - 1
        except Exception:  # noqa: BLE001 - no running app (e.g. while printing)
            return self.console.width - 1

    def _message(self) -> FormattedText:
        if self.flash and time.monotonic() > self._flash_until:
            self.flash = ""
        return FormattedText(render.panel(self.view, self.tick, self._width(), self.verbose,
                                          self.flash))

    def _inline_prompt(self) -> FormattedText:
        return FormattedText([*self._message(), ("class:accent bold", "\n› ")])

    def _toolbar(self) -> FormattedText:
        if self._selection.active:
            return FormattedText([("class:rule", "─" * self._width() + "\n"),
                                  ("class:answer-label", self._selection_hint())])
        return FormattedText(render.toolbar(self.view, self._runner_alive, self._width()))

    def _selection_hint(self) -> str:
        return render.clip(tr("Ctrl+C 复制  ·  Esc 取消选择", "Ctrl+C copy  ·  Esc deselect"),
                           max(1, self._width() - 4))

    def _answer_panel(self) -> FormattedText:
        size = self.session.output.get_size()
        panel = self.answers.render(size.columns - 1, size.rows)
        if panel and self._selection.active:
            panel[-1] = ("class:answer-label", self._selection_hint())
        return panel

    def _scroll(self, rows: int) -> None:
        self._selection.clear()
        if self.answers.qid:
            self.answers.offset -= rows
        elif self._transcript is not None:
            self._transcript.scroll(rows)

    # ---- keys ---------------------------------------------------------------------------

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        answering = Condition(lambda: bool(self.answers.qid))
        picking = answering & Condition(lambda: not self.answers.editing)

        def paste_failed() -> None:
            message = tr("剪贴板无可用文本，可用 Ctrl+Shift+V 从终端粘贴",
                         "No clipboard text available. Try Ctrl+Shift+V in the terminal.")
            if self.answers.editing:
                self.answers.error = message
            else:
                self.say_flash(message)

        bind_editing(kb, paste_failed)

        @kb.add("c-c", filter=answering)
        def _dismiss(event: KeyPressEvent) -> None:
            self._close_answers()

        @kb.add("c-c", filter=Condition(lambda: self._selection.active), eager=True)
        def _copy(event: KeyPressEvent) -> None:
            text = self._selection.text()
            self._selection.clear()
            self._last_interrupt = 0.0
            if text.strip():
                message = (tr("已复制到剪贴板", "Copied to clipboard") if copy_text(text) else
                           tr("剪贴板不可用，请按住 Shift 拖选后用终端复制",
                              "Clipboard unavailable. Shift-drag and use terminal copy."))
                if self.answers.qid:
                    self.answers.error = message
                else:
                    self.say_flash(message, 2)

        @kb.add("up", filter=picking)
        @kb.add("down", filter=picking)
        def _move(event: KeyPressEvent) -> None:
            self._selection.clear()
            delta = 1 if event.key_sequence[-1].key == "down" else -1
            self.answers.move(self.answers.index + delta)

        def _number(event: KeyPressEvent) -> None:
            self._selection.clear()
            i = int(event.data) - 1
            if i < len(self.answers.choices):
                self.answers.move(i)

        for digit in "123456789":
            kb.add(digit, filter=picking)(_number)

        @kb.add("tab", filter=picking)
        @kb.add("s-tab", filter=picking)
        @kb.add("left", filter=picking)
        @kb.add("right", filter=picking)
        def _switch(event: KeyPressEvent) -> None:
            ids = list(self.answers.questions)
            if len(ids) > 1:
                delta = -1 if event.key_sequence[-1].key in ("left", "s-tab") else 1
                self._select_question(ids[(ids.index(self.answers.qid) + delta) % len(ids)])

        @kb.add("escape", eager=True)
        def _cancel(event: KeyPressEvent) -> None:
            if self._selection.frame is not None:
                self._selection.clear()
                return
            if self.answers.qid:
                if self.answers.editing:
                    self.answers.editing = False
                    self.answers.error = ""
                    self.session.layout.focus(self._picker)
                else:
                    self._close_answers()
                return
            buffer = event.current_buffer
            if buffer.complete_state is not None:
                buffer.cancel_completion()
            elif event.app.layout.is_searching:
                stop_search()
            elif buffer.selection_state is not None:
                buffer.exit_selection()

        scrollable = answering | Condition(lambda: self._transcript is not None)

        @kb.add("pageup", filter=scrollable)
        @kb.add("pagedown", filter=scrollable)
        def _scroll_history(event: KeyPressEvent) -> None:
            if self.answers.qid:
                page = self.answers.page
                self._scroll(page if event.key_sequence[-1].key == "pageup" else -page)
                return
            assert self._transcript is not None
            rows = max(1, self._transcript.page_height - 1)
            self._scroll(rows if event.key_sequence[-1].key == "pageup" else -rows)

        @kb.add("c-a", save_before=lambda _: False)
        def _approve(event: KeyPressEvent) -> None:
            if self.answers.qid:
                self._close_answers()
            else:
                self.cmd_approve("")

        @kb.add("c-o", filter=~answering)
        def _toggle(event: KeyPressEvent) -> None:
            self._selection.clear()
            self.verbose = not self.verbose

        @kb.add("c-j", filter=~picking)
        def _newline(event: KeyPressEvent) -> None:
            event.current_buffer.insert_text("\n")

        @kb.add("enter", eager=True)
        def _enter(event: KeyPressEvent) -> None:
            if self._selection.active:
                self._selection.clear()
                return
            b = event.current_buffer
            key = event.key_sequence[-1].data
            if self.answers.qid:
                if key in SHIFT_ENTER:
                    if self.answers.editing:
                        self.answers.editor.insert_text("\n")
                elif key not in CTRL_ENTER:
                    self._answer()
                return
            if key in SHIFT_ENTER:
                b.insert_text("\n")
                return
            if key in CTRL_ENTER:
                if b.text.strip():
                    b.append_to_history()
                    event.app.exit(result=("note", b.text.strip()))
                return
            cmd, _, arg = b.text.strip().partition(" ")
            if cmd == "/approve":
                b.reset(append_to_history=True)
                self.cmd_approve(arg.strip())
                return
            b.validate_and_handle()

        return kb

    # ---- main loop ----------------------------------------------------------------------

    def header(self) -> RenderableType:
        view = self.view
        t = Text()
        t.append("TAR-Lab", style="bold cyan")
        t.append(f"  {view.title if view else self.root.name}\n", style="bold")
        t.append(f"{self.root}\n", style="grey62")
        t.append(tr("Enter 立即发送 · Ctrl+Enter 留言 · Shift+Enter 换行 · "
                    "/ 命令 · @ 文件 · Ctrl+A 审批 · Ctrl+O 子 Agent · 拖选后 Ctrl+C 复制",
                    "Enter send now · Ctrl+Enter leave a note · Shift+Enter newline · "
                    "/ commands · @ files · Ctrl+A approve · Ctrl+O sub-agents · drag then Ctrl+C to copy"),
                 style="grey62")
        vte = os.environ.get("VTE_VERSION", "")
        if vte.isdecimal() and int(vte) < 7700:
            t.append(tr("\n此终端会把组合回车当作 Enter。用 /note 消息 留言，用 Ctrl+J 换行。",
                        "\nThis terminal sends plain Enter for modified Enter. "
                        "Use /note to leave a note and Ctrl+J for a newline."), style="yellow")
        return Panel(t, border_style="cyan", expand=False)

    def start(self) -> None:
        self.view = self.state.snapshot()
        events = self.state.ledger.events()
        self._seq = events[-1].seq if events else 0
        self.emit(self.header())
        history = [r for e in events if (r := render.feed_item(e, self.view.orders)) is not None]
        if len(history) > HISTORY_ITEMS:
            older = len(history) - HISTORY_ITEMS
            self.emit(Text(tr(f"… 更早的 {older} 条记录用 /status、/agents 查看",
                              f"… {older} older items: see /status, /agents"), style="grey50"))
        self.emit(*history[-HISTORY_ITEMS:])
        self._gpu_at = 0.0
        self.refresh()
        self._thread = threading.Thread(target=self._refresher, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Stop the refresher; the ledger must not be closed while it is reading."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def run(self, patch: bool = True) -> int:
        app = self.session.app
        layout = self.session.layout
        answering = Condition(lambda: bool(self.answers.qid))
        chat = layout.container
        if patch:
            self._transcript = Transcript()
            app.full_screen = app.renderer.full_screen = True
            self.session.message = FormattedText([("class:accent bold", "› ")])
            self.session.mouse_support = True
            chat = HSplit([
                Window(self._live, wrap_lines=False,
                       dont_extend_height=True,
                       height=lambda: Dimension(max=max(1, app.output.get_size().rows // 2))),
                chat,
            ])
        controls = HSplit([
            ConditionalContainer(chat, filter=~answering),
            ConditionalContainer(Window(self._picker, dont_extend_height=True), filter=answering),
            ConditionalContainer(Window(self._editor, wrap_lines=True, dont_extend_height=True,
                                        height=Dimension(min=1, max=4)),
                                 filter=Condition(lambda: self.answers.editing)),
        ])
        if self._transcript is not None:
            layout.container = SelectableLayout([
                Window(self._transcript, height=lambda: Dimension(
                    preferred=1 if answering() else app.output.get_size().rows)),
                controls,
            ], self._selection, (self._transcript, self._live), self._picker, self._scroll)
        else:
            layout.container = controls
        self.start()
        try:
            if patch:
                with patch_stdout(raw=True):
                    self._loop()
            else:
                self._loop()
        finally:
            self.close()
            if self._transcript is not None:
                items = self._transcript.items
                self._transcript = None
                self.emit(*items)
        alive = bool(self.runners(self.root))
        self.console.print(Text(tr("已退出界面。", "Left the interface. ") + (
            tr("项目在后台继续运行，随时用 tarlab 重新打开。",
               "The project keeps running; reopen it any time with tarlab.")
            if alive else ""), style="grey62"))
        return 0

    def _loop(self) -> None:
        while True:
            try:
                with chat_keyboard(self.session.output):
                    result = self.session.prompt()
            except KeyboardInterrupt:
                if time.monotonic() - self._last_interrupt < 2.0:
                    return
                self._last_interrupt = time.monotonic()
                self.say_flash(tr("再按一次 Ctrl+C 退出界面（项目不会停止）",
                                   "Press Ctrl+C again to leave (the project keeps running)"), 2.0)
                continue
            except EOFError:
                return
            if isinstance(result, tuple):
                kind, text = result
                if kind == "note":
                    self.send(text, now=False)
                    continue
                result = text
            if not self.handle(str(result)):
                return

    # ---- actions ------------------------------------------------------------------------

    def handle(self, text: str) -> bool:
        """Process one input line; returns False to quit."""
        text = text.strip()
        if not text:
            return True
        if not text.startswith("/"):
            self.send(text, now=True)
            return True
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        if cmd in ("/quit", "/exit", "/q"):
            return False
        handler = getattr(self, "cmd_" + cmd[1:].replace("-", "_"), None)
        if handler is None or cmd not in COMMANDS:
            self.emit(Text(tr(f"未知命令 {cmd}，输入 /help 查看命令",
                              f"Unknown command {cmd}; see /help"), style="red"))
            return True
        try:
            handler(arg)
        except (KeyError, RuntimeError, OSError, ValueError) as exc:
            self.emit(Text(f"{cmd} " + tr("失败：", "failed: ") + str(exc), style="red"))
        return True

    def send(self, text: str, *, now: bool) -> None:
        if not text:
            return
        self.lab.say(text, now=now)
        self.refresh()
        busy = bool(self.view and any(a.status == "running" for a in self.view.agents))
        if not self._runner_alive:
            note = tr("已记录。后台未运行，用 /run 启动后主 Agent 才会处理。",
                      "Recorded. The runner is stopped; start it with /run to get an answer.")
        elif now:
            note = tr("已发送，正在唤醒主 Agent。", "Sent. Waking the main agent.")
        elif busy:
            note = tr("已留言，主 Agent 会在下一次决策时读到。",
                      "Note queued for the main agent's next decision.")
        else:
            note = tr("已留言。", "Note queued.")
        self.emit(render._sub(note))

    def _choose(self, message: str, options: list[tuple[str, str]],
                default: str | None = None) -> str | None:
        try:
            return choice(message=message, options=options, default=default, style=STYLE,
                          key_bindings=CANCEL_KEYS)
        except (KeyboardInterrupt, EOFError):
            return None

    def cmd_help(self, _: str) -> None:
        t = Table(box=None, padding=(0, 2), show_header=False)
        t.add_column(style="cyan", no_wrap=True)
        t.add_column()
        for name, meta in COMMANDS.items():
            t.add_row(name, meta)
        for key, meta in (
                ("Enter", tr("立即发送，唤醒主 Agent", "send now and wake the main agent")),
                ("Ctrl+V", tr("粘贴到光标处，不发送", "paste at the cursor without sending")),
                ("Ctrl+Z", tr("撤销编辑", "undo edit")),
                ("Ctrl+Shift+Z / Ctrl+Y", tr("重做编辑", "redo edit")),
                ("Esc", tr("取消操作或关闭菜单", "cancel or close a menu")),
                ("Ctrl+Enter / /note", tr("留言，等主 Agent 下次决策时处理",
                                          "leave a note for the next decision")),
                ("Shift+Enter / Ctrl+J", tr("在输入框内换行", "insert a newline")),
                ("PgUp / PgDn", tr("翻阅聊天记录", "scroll chat history")),
                (tr("拖选 + Ctrl+C", "Drag + Ctrl+C"),
                 tr("复制选中文字，Esc 取消选择", "copy selection, Esc deselects")),
                ("Ctrl+A", tr("在聊天中回答，Tab 切题，Esc 收起",
                              "answer inline, Tab switches questions, Esc closes")),
                ("Ctrl+O", tr("展开/收起子 Agent 最近步骤", "show/hide sub-agents' recent steps")),
                (tr("@路径", "@path"), tr("引用工作区里的文件", "refer to a workspace file")),
                ("↑ / ↓", tr("历史输入", "input history")),
                (tr("Ctrl+C 两次 / Ctrl+D", "Ctrl+C twice / Ctrl+D"), tr("退出界面", "leave"))):
            t.add_row(key, meta)
        self.emit(t)

    def cmd_status(self, _: str) -> None:
        charter = self.lab.charter()
        if charter is not None:
            self.emit(render.charter_panel(charter))
        if self.view is not None:
            self.emit(Text(tr("阶段：", "Phase: ")
                           + render.PHASES.get(self.view.phase, self.view.phase)),
                      render.orders_table(self.view, self._costs()))

    def _costs(self) -> dict[str, float | None]:
        assert self.view is not None
        return {oid: self.state.order_cost(s) for oid, s in self.view.orders.items()}

    def cmd_agents(self, _: str) -> None:
        if self.view is not None:
            self.emit(render.orders_table(self.view, self._costs()))

    def cmd_agent(self, arg: str) -> None:
        assert self.view is not None
        if not arg:
            running = [a.id for a in self.view.agents]
            arg = running[-1] if running else ""
        state = self.view.orders.get(arg)
        if state is None:
            raise KeyError(tr(f"没有工单 {arg or '（无运行中的工单）'}，用 /agents 查看",
                              f"no order {arg or '(nothing running)'}; see /agents"))
        self.emit(render.agent_detail(self.state.order_view(arg, state, self._gpu), state,
                                      self.console.width))

    def cmd_inbox(self, _: str) -> None:
        assert self.view is not None
        if not self.view.questions:
            self.emit(Text(tr("没有待你回答的问题。", "No questions waiting."), style="grey62"))
        self.emit(*(render.question_panel(q, p) for q, p in self.view.questions.items()))

    def cmd_approve(self, arg: str) -> None:
        self.refresh()
        assert self.view is not None
        questions = self.view.questions
        if not questions:
            self.say_flash(tr("没有待你回答的问题。", "No questions waiting."))
            return
        if arg and arg not in questions:
            self.say_flash(tr(f"没有待回答的问题 {arg}", f"No open question {arg}"))
            return
        if self.session.layout.is_searching:
            stop_search()
        self.session.default_buffer.cancel_completion()
        self.answers.questions = questions
        self._select_question(arg or next(iter(questions)))

    def _select_question(self, qid: str) -> None:
        self._selection.clear()
        self.answers.select(qid)
        if self._transcript is not None:
            self._transcript.open_question = qid
        self.session.layout.focus(self._picker if qid else self.session.default_buffer)

    def _close_answers(self) -> None:
        self._select_question("")
        self.answers.questions = {}

    def _answer(self) -> None:
        panel = self.answers
        qid, choice = panel.qid, panel.choice
        if not panel.editing and choice.action != "reply":
            panel.editing = True
            panel.editor.reset()
            self.session.layout.focus(self._editor)
            return
        text = panel.editor.text.strip() if panel.editing else choice.label
        if not text:
            panel.error = tr("请先输入内容", "Enter some text first")
            return
        try:
            self.refresh()
            if self.view is None or self.view.questions.get(qid) != panel.questions[qid]:
                raise KeyError(qid)
            if choice.action == "discuss":
                self.lab.say(f"[{qid}] {text}", now=True)
            else:
                self.lab.reply(qid, choice.prefix + text, own=choice.action == "own")
        except KeyError:
            self._close_answers()
            self.say_flash(tr("问题已更新或关闭，未提交。", "Question changed or closed. Nothing sent."))
            return
        except (ValueError, OSError, RuntimeError) as exc:
            panel.error = str(exc)
            return
        self._close_answers()
        self.refresh()

    def cmd_note(self, arg: str) -> None:
        self.send(arg, now=False)

    def cmd_now(self, arg: str) -> None:
        self.send(arg, now=True)

    def cmd_cost(self, _: str) -> None:
        assert self.view is not None
        t = Table(box=None, padding=(0, 2), header_style="grey62")
        t.add_column(tr("项", "Item"))
        t.add_column("token", justify="right")
        t.add_column(tr("≈ 美元", "≈ USD"), justify="right")
        by_role: dict[str, list[float]] = {}
        for s in self.view.orders.values():
            row = by_role.setdefault(render.role(s.order.role), [0.0, 0.0])
            row[0] += s.usage.total_tokens
            row[1] += self.state.order_cost(s) or 0.0
        for name, (tok, usd) in by_role.items():
            t.add_row(name, render.tokens(int(tok)), f"{usd:.2f}")
        main = self.view.spent_usd - sum(v[1] for v in by_role.values())
        t.add_row(tr("主 Agent（立项与决策）", "Main agent (intake, decisions)"), "", f"{main:.2f}")
        t.add_row(Text(tr("合计", "Total"), style="bold"), "",
                  Text(f"{self.view.spent_usd:.2f} / {self.view.budget_usd:g}", style="bold"))
        self.emit(t, Text(tr("按 API 标价估算。走订阅时不另外付费，只消耗订阅额度；运行中的工单"
                             "结束后才计入。",
                             "Estimated at API list prices; a subscription uses its quota and "
                             "is not billed per token. Running orders count once they end."),
                          style="grey62"))

    def cmd_reports(self, _: str) -> None:
        names = self.reports()
        self.emit(Text("\n".join(names) or tr("还没有报告。", "No reports yet."), style="cyan" if names else "grey62"))

    def cmd_report(self, arg: str) -> None:
        if not arg:
            self.cmd_reports("")
            return
        d = self.state.project.workspace / "reports"
        path = (d / arg).resolve()
        if not path.is_relative_to(d.resolve()) or not path.is_file():
            raise KeyError(tr(f"没有报告 {arg}，用 /reports 查看", f"no report {arg}; see /reports"))
        text = path.read_text(errors="replace")
        limit = 30000
        self.emit(Panel(Markdown(text[:limit]), title=arg, title_align="left",
                        border_style="grey50"))
        if len(text) > limit:
            self.emit(render._sub(tr(f"只显示了前 {limit} 个字符，全文：{path}",
                                     f"Showing the first {limit} characters; full text: {path}")))

    def cmd_pause(self, _: str) -> None:
        self.lab.pause()
        self.emit(render._sub(tr("当前工单完成后暂停。", "Pausing after the current order.")))

    def cmd_stop(self, _: str) -> None:
        if self._choose(tr("立刻停止正在运行的工单并暂停项目？",
                           "Stop the running orders now and pause the project?"),
                        [("yes", tr("停止", "Stop")), ("no", tr("取消", "Cancel"))], "no") == "yes":
            stopped = ", ".join(self.lab.stop())
            self.emit(render._sub(tr(f"已停止 {stopped or '（无运行中的工单）'}，项目将暂停。",
                                     f"Stopped {stopped or '(nothing running)'}; pausing.")))

    def cmd_resume(self, _: str) -> None:
        self.lab.resume()
        self.emit(render._sub(tr("已恢复。", "Resumed.")))
        if not self.runners(self.root):
            self.cmd_run("")

    def cmd_run(self, _: str) -> None:
        pids = self.runners(self.root)
        if pids:
            joined = ", ".join(map(str, pids))
            self.emit(render._sub(tr(f"后台已在运行（PID {joined}）。",
                                     f"The runner is already on (PID {joined}).")))
            return
        note = start_background(self.root)
        self._runner_alive = True
        self.emit(render._sub(note))

    def cmd_lang(self, arg: str) -> None:
        if arg not in ("zh", "en"):
            raise ValueError(tr(f"当前是 {language()}；用 /lang zh 或 /lang en",
                                f"current: {language()}; use /lang zh or /lang en"))
        set_language(arg)
        self.emit(render._sub(tr("界面语言：中文", "Interface language: English")))

    def cmd_clear(self, _: str) -> None:
        if self._transcript is not None:
            self._transcript.clear()
        else:
            self.console.clear()
