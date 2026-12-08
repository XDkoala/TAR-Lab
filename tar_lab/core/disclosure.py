"""AI-use disclosure, built from the project ledger (requirements §11).

Everything in it comes from recorded events: which models did what in which stage, which
decisions the user made (and where they overrode an AI review), and which checks ran. The
evidence file carries those events and the SHA-256 of the ledger and the main deliverables,
so a reader can check the statement against the record. Nothing is inferred that the ledger
does not show; what it does not record is said to be unrecorded.

Formats: ``generic`` (full statement), ``paper`` (a paragraph for a paper's methods or
acknowledgements section) and ``thesis`` (the fields thesis guidelines ask for: tool name,
version, official site, purpose, stage, parameters, verification).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .charter import Charter
from .families import family
from .ledger import Event, OrderState

FORMATS = ("generic", "paper", "thesis")
_PROVIDERS = {"openai": ("OpenAI", "https://openai.com"),
              "anthropic": ("Anthropic", "https://www.anthropic.com"),
              "deepseek": ("DeepSeek", "https://www.deepseek.com"),
              "google": ("Google", "https://ai.google.dev")}
_TOOLS = {"codex": ("Codex CLI", "https://github.com/openai/codex"),
          "devin": ("Devin CLI", "https://devin.ai")}
_STAGES = {"researcher": ("文献调研与新颖性检查", "literature survey and novelty checks"),
           "designer": ("选题与实验设计", "topic and experiment design"),
           "engineer": ("代码编写与实验执行", "code and experiments"),
           "analyst": ("结果分析与统计", "result analysis and statistics"),
           "writer": ("报告与论文写作", "writing reports and the paper"),
           "reviewer": ("模拟审稿与核查", "simulated review and checks"),
           "main": ("规划、派工与验收（主 Agent）", "planning, dispatch and acceptance (main agent)")}
EVIDENCE_KINDS = frozenset({
    "project.created", "project.revision", "project.charter", "project.charter_changed", "project.finished",
    "project.derived",
    "intake.questions", "intake.answers", "intake.draft", "pi.decision", "pi.memory",
    "order.created", "order.finished", "order.reassigned", "user.question", "user.reply",
    "lab.human_input", "lab.human_review_answer", "user.override", "eval.sealed",
    "lab.charter_proposal", "lab.charter_proposal_answer",
    "eval.verified", "review.same_family", "memory.attached", "memory.accepted",
    "memory.recalled", "memory.picked", "memory.used", "memory.profile"})
HASHED = ("paper/main.pdf", "paper/main.tex", "paper/refs.bib")
EVIDENCE_FILE = "ai_disclosure_evidence.jsonl"


@dataclass(frozen=True)
class Tool:
    executor: str
    model: str
    roles: tuple[str, ...]
    orders: int
    calls: int  # main-agent calls (decisions, intake steps)
    input_tokens: int
    output_tokens: int

    def name(self) -> str:
        if self.executor == "main":
            return "TAR-Lab main agent"
        if self.executor.startswith("api"):
            return f"OpenAI-compatible API ({self.executor})"
        return _TOOLS.get(self.executor, (self.executor, ""))[0]


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect(events: Sequence[Event], orders: Mapping[str, OrderState],
            describe: Callable[[str], Mapping[str, str]], workspace: Path) -> dict[str, Any]:
    """The disclosure's facts. ``describe(executor)`` gives what the current configuration
    knows about an executor (``url``, ``params``), used where the ledger has no record."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def slot(executor: str, model: str) -> dict[str, Any]:
        return by_key.setdefault((executor, model), {"roles": set(), "orders": 0, "calls": 0,
                                                     "in": 0, "out": 0})

    for st in orders.values():
        model = str(st.order.params.get("recorded_model") or st.order.executor)
        s = slot(st.order.executor, model)
        s["roles"].add(st.order.role)
        s["orders"] += 1
        s["in"] += st.usage.input_tokens
        s["out"] += st.usage.output_tokens
    for e in events:
        if e.kind in ("pi.decision", "intake.questions", "intake.draft", "pi.memory",
                      "pi.escalated") and ("usage" in e.payload or e.payload.get("model")):
            s = slot("main", str(e.payload.get("model") or "unrecorded model"))
            s["roles"].add("main")
            s["calls"] += 1
            usage = e.payload.get("usage") or {}
            s["in"] += int(usage.get("input_tokens", 0))
            s["out"] += int(usage.get("output_tokens", 0))
    tools = []
    for (executor, model), s in sorted(by_key.items()):
        t = Tool(executor, model, tuple(sorted(s["roles"])), s["orders"], s["calls"], s["in"],
                 s["out"])
        info = describe(executor) if executor != "main" else {}
        provider, site = _PROVIDERS.get(family(model), ("", ""))
        tools.append({"tool": t.name(), "executor": executor, "model": model,
                      "provider": provider, "provider_url": site,
                      "tool_url": info.get("url") or _TOOLS.get(executor, ("", ""))[1],
                      "params": info.get("params", ""), "roles": list(t.roles),
                      "orders": t.orders, "main_agent_calls": t.calls,
                      "input_tokens": t.input_tokens, "output_tokens": t.output_tokens})
    replies = {e.payload["qid"]: e for e in events if e.kind == "user.reply"}
    decisions: list[dict[str, Any]] = []
    agent_changes: list[dict[str, Any]] = []
    for e in events:
        if e.kind == "project.charter":
            c = Charter.from_dict(e.payload["charter"])
            decisions.append({"ts": e.ts.isoformat(), "what": "charter confirmed",
                              "detail": f"autonomy {c.autonomy}; approval points "
                                        f"{', '.join(c.approval_points) or 'none'}"})
        elif e.kind == "project.revision":
            decisions.append({"ts": e.ts.isoformat(), "what": "review round opened",
                              "detail": f"round {e.payload['round']}; letter SHA-256 {e.payload['sha256']}"})
        elif e.kind == "project.charter_changed":
            # Events written before changes needed the user's yes carry no "by": a reply
            # (``qid``) settled them, otherwise the main agent did.
            by = e.payload.get("by") or ("user" if e.payload.get("qid") else "main_agent")
            entry = {"ts": e.ts.isoformat(), "what": "charter changed",
                     "detail": json.dumps(e.payload.get("changes", []), ensure_ascii=False)}
            if by == "user":
                decisions.append(entry)
            elif e.payload.get("changes"):
                agent_changes.append(entry)
        elif e.kind == "user.question" and e.payload.get("kind") == "approval":
            r = replies.get(e.payload["qid"])
            what = e.payload.get("point") or e.payload.get("purpose") or "approval"
            decisions.append({
                "ts": e.ts.isoformat(), "what": f"approval: {what}",
                "question": str(e.payload.get("asked", e.payload["text"]))[:300],
                "answer": None if r is None else r.payload["answer"],
                "by": None if r is None else ("timeout default" if r.payload.get("auto")
                                              else "user")})
        elif e.kind == "lab.human_input":
            decisions.append({"ts": e.ts.isoformat(), "what": f"user's own {e.payload['point']}",
                              "detail": e.payload.get("file") or e.payload.get("text", "")[:300]})
    overrides = [{"ts": e.ts.isoformat(), "point": e.payload["point"],
                  "review": e.payload["review"], "reason": e.payload["reason"]}
                 for e in events if e.kind == "user.override"]
    reviews: dict[str, int] = {}
    for st in orders.values():
        if st.order.role == "reviewer":
            kind = str(st.order.params.get("review", "other"))
            reviews[f"{kind} ({st.status})"] = reviews.get(f"{kind} ({st.status})", 0) + 1
    checks = {
        "sealed_final_evaluations": [
            {"order": e.order_id, "changed": e.payload["changed"],
             "rerun": e.payload["rerun"]} for e in events if e.kind == "eval.verified"],
        "reviews": reviews,
        "same_family_reviews": [e.order_id for e in events if e.kind == "review.same_family"],
        "literature_calls": sum(1 for e in events
                                if e.kind in ("undermind.call", "literature.call")),
        "memory_entries_used": sorted({i for e in events
                                       if e.kind in ("memory.attached", "memory.recalled")
                                       for i in e.payload.get("ids", [])}),
        "memory_uses": [{"id": u["id"], "how": u["how"]} for e in events
                        if e.kind == "memory.used" for u in e.payload["uses"]],
        "profile_versions": [e.payload["sha256"] for e in events
                             if e.kind == "memory.profile"],
        "parent_projects": next(([{"title": p["title"], "root": p["root"], "files": p["files"],
                                   "manifest_sha256": p["manifest_sha256"]}
                                  for p in e.payload["parents"]]
                                 for e in reversed(events) if e.kind == "project.derived"), []),
        "reference_check_recorded": False,  # `tarlab refs check` runs outside the ledger
    }
    return {"tools": tools, "human_decisions": decisions, "agent_charter_changes": agent_changes,
            "overrides": overrides,
            "checks": checks,
            # The ledger keeps growing (this export is recorded in it too), so a hash of the
            # whole file is stale at once. The evidence file is fixed instead: it can be
            # rebuilt from the ledger's events up to ``ledger_seq`` and must match its hash.
            "ledger_seq": max((e.seq for e in events), default=0),
            "hashes": {EVIDENCE_FILE: hashlib.sha256(evidence(events).encode()).hexdigest(),
                       **{rel: h for rel in HASHED if (h := _sha256(workspace / rel))}}}


def _stages(roles: Sequence[str], lang: str) -> str:
    i = 0 if lang == "zh" else 1
    return "; ".join(_STAGES.get(r, (r, r))[i] for r in roles)


def render(data: Mapping[str, Any], charter: Charter | None, fmt: str, lang: str) -> str:
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    zh = lang == "zh"
    title = charter.title if charter else ""
    tools, checks = data["tools"], data["checks"]
    sealed = checks["sealed_final_evaluations"]
    lines: list[str]
    if fmt == "paper":
        used = "; ".join(f"{t['model']} ({_stages(t['roles'], lang)})" for t in tools)
        humans = [d for d in data["human_decisions"] if d.get("by") == "user"
                  or d["what"].startswith(("charter", "user's own"))]
        if zh:
            text = (f"本研究使用 TAR-Lab 多智能体平台辅助完成。使用的模型及环节：{used or '无'}。"
                    f"研究者做出了 {len(humans)} 项决定（立项与审批点，见声明附件）。")
            if sealed:
                text += f"最终评估在封存后运行 {len(sealed)} 次，" + (
                    "运行期间封存文件有改动，已在正文披露。" if any(s["changed"] for s in sealed)
                    else "封存文件未被改动。")
            if data["overrides"]:
                text += f"研究者有 {len(data['overrides'])} 处未采纳 AI 审查意见，理由见附件。"
            text += "全部过程记录在项目账本中，可供核查。"
        else:
            text = (f"This work was carried out with the help of the TAR-Lab multi-agent "
                    f"platform. Models and the stages they were used in: {used or 'none'}. "
                    f"The researchers made {len(humans)} decisions (charter and approval "
                    "points; see the attached statement).")
            if sealed:
                text += (f" The final evaluation ran {len(sealed)} time(s) after sealing; "
                         + ("sealed files changed during a run, as disclosed in the text."
                            if any(s["changed"] for s in sealed) else
                            "no sealed file changed."))
            if data["overrides"]:
                text += (f" In {len(data['overrides'])} case(s) the researchers did not adopt "
                         "an AI review; the reasons are attached.")
            text += " The full process is recorded in the project ledger for inspection."
        return text + "\n"
    if fmt == "thesis":
        head = ("| 工具名称 | 版本号（模型） | 官方网址 | 具体用途 | 具体环节 | 参数设置 | 验证过程 |"
                if zh else "| Tool | Version (model) | Official site | Purpose | Stage | "
                           "Parameters | Verification |")
        verify = ("引用与审稿见附件；最终评估封存核对" if zh else
                  "references and reviews: see attachment; sealed final evaluation checked")
        lines = [f"# {'人工智能使用声明' if zh else 'AI-use statement'}: {title}", "", head,
                 "|" + "---|" * 7]
        for t in tools:
            site = t["tool_url"] or t["provider_url"]
            lines.append(f"| {t['tool']} | {t['model']} | {site or '-'} | "
                         f"{_stages(t['roles'], lang)} | {', '.join(t['roles'])} | "
                         f"{t['params'] or '-'} | {verify if sealed else '-'} |")
        lines += ["", *_decision_lines(data, zh), "", *_check_lines(data, zh)]
        return "\n".join(lines) + "\n"
    lines = [f"# {'AI 使用声明' if zh else 'AI-use statement'}: {title}", "",
             ("本声明由 TAR-Lab 从项目账本生成，所列内容都有记录可查（见证据文件）。" if zh else
              "Generated by TAR-Lab from the project ledger; everything listed is recorded "
              "(see the evidence file)."), "",
             f"## {'使用的模型' if zh else 'Models used'}"]
    for t in tools:
        lines.append(f"- {t['tool']}: {t['model']}"
                     + (f" ({t['provider']}, {t['provider_url']})" if t["provider"] else "")
                     + (f"; {t['tool_url']}" if t["tool_url"] else "")
                     + f"; {_stages(t['roles'], lang)}; "
                     + (f"{t['orders']} 张工单，{t['main_agent_calls']} 次主 Agent 调用"
                        if zh else f"{t['orders']} work orders, {t['main_agent_calls']} "
                                   "main-agent calls")
                     + f"; tokens {t['input_tokens']} in / {t['output_tokens']} out"
                     + (f"; {t['params']}" if t["params"] else ""))
    if not tools:
        lines.append("- " + ("账本中没有模型调用记录。" if zh else "No model call is recorded."))
    lines += ["", *_decision_lines(data, zh), "", *_check_lines(data, zh), "",
              f"## {'文件指纹 (SHA-256)' if zh else 'Fingerprints (SHA-256)'}",
              (f"证据文件取自账本第 1 至第 {data['ledger_seq']} 条事件，可从账本重新生成并核对指纹。"
               if zh else f"The evidence file covers ledger events 1 to {data['ledger_seq']}; "
                          "it can be rebuilt from the ledger and checked against its hash."),
              *(f"- {k}: {v}" for k, v in data["hashes"].items())]
    return "\n".join(lines) + "\n"


def _decision_lines(data: Mapping[str, Any], zh: bool) -> list[str]:
    lines = [f"## {'人做出的决定' if zh else 'Decisions made by people'}"]
    for d in data["human_decisions"]:
        if "answer" in d:
            by = d["by"] or ("未回答" if zh else "unanswered")
            lines.append(f"- {d['ts'][:16]} {d['what']}: {d['answer'] or '-'} ({by})")
        else:
            lines.append(f"- {d['ts'][:16]} {d['what']}: {d.get('detail', '')}")
    if data.get("agent_charter_changes"):
        lines.append("## " + ("主 Agent 对立项书的修改（只收紧约束）" if zh else
                              "Charter changes by the main agent (tightening only)"))
        lines += [f"- {d['ts'][:16]} {d['detail']}" for d in data["agent_charter_changes"]]
    if data["overrides"]:
        lines.append(f"## {'未采纳的 AI 审查意见' if zh else 'AI reviews not adopted'}")
        lines += [f"- {o['point']} ({o['review']}): {o['reason']}" for o in data["overrides"]]
    return lines


def _check_lines(data: Mapping[str, Any], zh: bool) -> list[str]:
    c = data["checks"]
    lines = [f"## {'核验' if zh else 'Verification'}"]
    for s in c["sealed_final_evaluations"]:
        changed = ", ".join(s["changed"]) or ("无改动" if zh else "unchanged")
        lines.append(f"- {'封存的最终评估' if zh else 'sealed final evaluation'} {s['order']}: "
                     f"{changed}{' (rerun)' if s['rerun'] else ''}")
    if c["reviews"]:
        lines.append(f"- {'审稿' if zh else 'reviews'}: "
                     + ", ".join(f"{k} x{v}" for k, v in sorted(c["reviews"].items())))
    if c["same_family_reviews"]:
        lines.append(("- 与写作者同一模型家族的审稿：" if zh else
                      "- reviews by the writer's model family: ")
                     + ", ".join(c["same_family_reviews"]))
    lines.append(f"- {'文献检索调用' if zh else 'literature tool calls'}: {c['literature_calls']}")
    for p in c.get("parent_projects", []):
        lines.append(f"- 本项目延续自早先的项目“{p['title'] or p['root']}”，继承了其中 {p['files']} 个文件"
                      f"（清单 SHA-256 {p['manifest_sha256'][:12]}）；那个项目里 AI 的使用见它自己的声明。"
                      if zh else
                      f"- this project continues the earlier project \"{p['title'] or p['root']}\" "
                      f"and inherited {p['files']} of its files (manifest SHA-256 "
                      f"{p['manifest_sha256'][:12]}); the use of AI in that project is in its "
                      "own statement.")
    if c.get("profile_versions"):
        lines.append(("- 提供给 Agent 的研究者画像（SHA-256）：" if zh else
                      "- research profile given to the agents (SHA-256): ")
                     + ", ".join(h[:12] for h in c["profile_versions"]))
    if c["memory_entries_used"]:
        lines.append(f"- {'提供给 Agent 的科研记忆条目' if zh else 'research-memory entries shown to the agents'}: "
                     + ", ".join(c["memory_entries_used"]))
    for u in c.get("memory_uses", []):
        lines.append(f"  - {'主 Agent 用到' if zh else 'used by the main agent'} {u['id']}: "
                     f"{u['how']}")
    lines.append("- " + ("引用核验（`tarlab refs check`）不记入账本，请附上它的输出。" if zh else
                         "The reference check (`tarlab refs check`) is not recorded in the "
                         "ledger; attach its output."))
    return lines


def evidence(events: Sequence[Event]) -> str:
    """The recorded events the statement rests on, one JSON object per line."""
    return "".join(json.dumps({"seq": e.seq, "ts": e.ts.isoformat(), "kind": e.kind,
                               "order": e.order_id, "payload": e.payload},
                              ensure_ascii=False, default=str) + "\n"
                   for e in events if e.kind in EVIDENCE_KINDS)
