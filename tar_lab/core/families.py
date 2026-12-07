"""Model families, so a reviewer does not review its own family's writing (requirements §6)."""

from __future__ import annotations

import re

_FAMILIES = (
    ("openai", r"\bgpt|\bo[1-9]\b|codex|davinci"),
    ("anthropic", r"claude|opus|sonnet|haiku"),
    ("google", r"gemini|gemma|palm"),
    ("deepseek", r"deepseek"),
    ("qwen", r"qwen|qwq"),
    ("zhipu", r"\bglm|chatglm"),
    ("pangu", r"pangu"),
    ("meta", r"llama"),
    ("mistral", r"mistral|mixtral|codestral"),
    ("moonshot", r"kimi|moonshot"),
)


def family(model: str) -> str:
    """The vendor family of a model name; the lowercased name when unknown."""
    name = model.lower()
    for fam, pattern in _FAMILIES:
        if re.search(pattern, name):
            return fam
    return name.strip() or "unknown"
