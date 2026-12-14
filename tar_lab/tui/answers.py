"""Inline question picker and reply editor. The chat buffer stays untouched."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.utils import get_cwidth
from rich.console import Console
from rich.text import Text

from tar_lab.i18n import tr
from tar_lab.orchestration.lab import OVERRIDE, OVERRIDE_EN, OWN, OWN_EN

from .render import Fragments, clip

RULE = "class:answer-edge"
DIM = "class:dim"
ACCENT = "class:answer-label"
ACTIVE = "class:answer-active"


@dataclass(frozen=True)
class Choice:
    label: str
    action: str = "reply"
    prefix: str = ""


def _choices(question: dict[str, Any]) -> list[Choice]:
    choices = []
    for option in question.get("options", []):
        if option in (OWN, OWN_EN):
            choices.append(Choice(tr("提交自己的方案", "Propose my own plan"), "own"))
        elif option in (OVERRIDE, OVERRIDE_EN):
            choices.append(Choice(tr("不采纳，填写理由", "Decline and explain"),
                                  "override", option + " "))
        else:
            choices.append(Choice(option))
    return [*choices, Choice(tr("自定义回答", "Write an answer"), "custom"),
            Choice(tr("先和主 Agent 讨论，暂不回答", "Discuss first, keep open"), "discuss")]


class Answers:
    def __init__(self) -> None:
        self.questions: dict[str, dict[str, Any]] = {}
        self.qid = ""
        self.choices: list[Choice] = []
        self.index = 0
        self.offset = 0
        self.page = 1
        self.editing = False
        self.editor = Buffer(multiline=True)
        self.error = ""
        self._console = Console()

    def select(self, qid: str) -> None:
        self.qid = qid
        self.choices = _choices(self.questions[qid]) if qid else []
        self.index = self.offset = 0
        self.editing = False
        self.editor.reset()
        self.error = ""

    def move(self, index: int) -> None:
        self.index = index % len(self.choices)
        self.offset = 0
        self.error = ""

    @property
    def choice(self) -> Choice:
        return self.choices[self.index]

    def _wrap(self, text: str, width: int) -> list[str]:
        return [line.plain for line in Text(text).wrap(self._console, max(1, width))]

    def render(self, width: int, rows: int) -> FormattedText:
        if not self.qid:
            return FormattedText()
        width = max(10, width)
        q = self.questions[self.qid]
        title = (tr("待审批", "Approval") if q.get("kind") == "approval"
                 else tr("主 Agent 提问", "Question"))
        count = len(self.questions)
        switch = f"  {list(self.questions).index(self.qid) + 1}/{count}  Tab ⇥" if count > 1 else ""
        label = clip(f"{title}  ·  {self.qid}", width - 6 - get_cwidth(switch))
        rule = "─" * max(0, width - get_cwidth(label + switch) - 5)
        out: Fragments = [(RULE, "╭─ "), (ACCENT, label), (RULE, "  " + rule), (ACCENT, switch)]
        # Leave room for the live transcript. The question scrolls independently
        # of the selected answer, including on narrow terminals.
        room = max(2, rows * 3 // 4 - 2 - (4 if self.editing else 0))
        lines = self._wrap(str(q["text"]).strip(), width - 4)
        choices = self.choices
        n = 0 if self.editing else min(len(choices), max(1, room // 2))
        if not self.editing and get_cwidth(self.choice.label) > width - 9:
            lines += self._wrap(f"{self.index + 1}. {self.choice.label}", width - 4)
        self.page = max(1, room - n)
        self.offset = min(max(0, self.offset), max(0, len(lines) - self.page))
        for line in lines[self.offset:self.offset + self.page]:
            out += [(RULE, "\n│  "), ("", line)]
        more = len(lines) > self.page
        if self.editing:
            hint = tr("Enter 发送  ·  Shift+Enter 换行  ·  Esc 返回",
                      "Enter send  ·  Shift+Enter newline  ·  Esc back")
        else:
            start = max(0, min(self.index - n // 2, len(choices) - n))
            item_width = min(width - 9, max(get_cwidth(item.label) for item in choices))
            if room - len(lines) > n:
                out.append((RULE, "\n│"))
            for i in range(start, start + n):
                selected = i == self.index
                prefix = f" {'›' if selected else ' '} {i + 1:>2}  "
                item = choices[i]
                text = clip(item.label, item_width)
                is_default = item.action == "reply" and item.label == q.get("default")
                if selected or is_default:
                    text += " " * max(0, item_width - get_cwidth(text))
                style = "" if item.action == "reply" else "class:answer-action"
                out += [(RULE, "\n│"), (ACTIVE if selected else DIM, prefix),
                        (ACTIVE if selected else style, text + " ")]
                default = tr("  超时默认", "  timeout default")
                if is_default and get_cwidth(text + default) + 9 <= width:
                    out.append((DIM, default))
            hint = tr("↑↓ 或数字选择  ·  Enter 确认  ·  Esc 收起",
                      "↑↓ or digits to select  ·  Enter confirm  ·  Esc close")
        if more:
            hint = f"PgUp/Dn {self.offset + 1}–{self.offset + self.page}/{len(lines)}   " + hint
        if width < get_cwidth(hint) + 4:
            hint = ("PgUp/Dn  " if more else "") + ("" if self.editing else "↑↓  ") + "Enter  Esc"
        out += [(RULE, "\n╰─ "), ("class:warn" if self.error else DIM,
                                clip(self.error or hint, width - 4))]
        return FormattedText(out)

    def prompt(self) -> FormattedText:
        action = self.choice.action if self.qid else ""
        label = {"custom": tr("你的回答", "Answer"), "own": tr("你的方案", "Your plan"),
                 "override": tr("不采纳的理由", "Reason"),
                 "discuss": tr("先讨论", "Discuss")}.get(action, "")
        return FormattedText([(ACCENT, f" {label} › ")])
