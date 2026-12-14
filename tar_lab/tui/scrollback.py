"""Render chat prose as logical lines so the terminal can reflow its scrollback."""

from collections.abc import Iterable
from typing import ClassVar

from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import BlockQuote, CodeBlock, ListItem, Markdown, MarkdownElement
from rich.segment import Segment
from rich.syntax import Syntax


def _prefix_lines(segments: Iterable[Segment], first: Segment, rest: Segment) -> RenderResult:
    for i, line in enumerate(Segment.split_lines(segments)):
        if line:
            yield rest if i else first
        yield from line
        yield Segment.line()


class _Code(CodeBlock):
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        code = self.text.plain
        text = Syntax(code, self.lexer_name, theme=self.theme).highlight(code)
        text.expand_tabs()
        yield from text.render(console, end="" if text.plain.endswith("\n") else "\n")


class _Quote(BlockQuote):
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        marker = Segment("▌ ", self.style)
        yield from _prefix_lines(console.render(self.elements, options), marker, marker)


class _Item(ListItem):
    def render_bullet(self, console: Console, options: ConsoleOptions) -> RenderResult:
        bullet = Segment(" • ", console.get_style("markdown.item.bullet"))
        yield from _prefix_lines(console.render(self.elements, options), bullet, Segment("   "))

    def render_number(self, console: Console, options: ConsoleOptions, number: int,
                      last_number: int) -> RenderResult:
        marker = f"{number:>{len(str(last_number))}}. "
        numeral = Segment(marker, console.get_style("markdown.item.number"))
        yield from _prefix_lines(console.render(self.elements, options), numeral,
                                 Segment(" " * len(marker)))


class _FlowMarkdown(Markdown):
    # These Rich elements normally hard-wrap their children into fixed-width rows.
    elements: ClassVar[dict[str, type[MarkdownElement]]] = {
        **Markdown.elements, "list_item_open": _Item, "blockquote_open": _Quote,
        "fence": _Code, "code_block": _Code,
    }


class ChatMarkdown:
    def __init__(self, markup: str) -> None:
        self.markdown = _FlowMarkdown(markup, hyperlinks=False)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        inner = options.update(width=max(1, options.max_width - 2), no_wrap=True, overflow="ignore")
        indent = Segment("  ")
        yield from _prefix_lines(console.render(self.markdown, inner), indent, indent)
