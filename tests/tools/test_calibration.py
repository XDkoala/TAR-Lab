from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tar_lab.tools import calibration as C
from tar_lab.tools.datacache import DataUnavailable


def item(i: int, status: str, ratings: str, title: str = "", track: str = "main"
         ) -> dict[str, Any]:
    return {"id": f"p{i}", "title": title or f"paper {i} about graphs", "status": status,
            "track": track, "rating": ratings, "keywords": "graphs;networks",
            "abstract": "graph networks", "openreview": f"https://openreview.net/forum?id=p{i}",
            "soundness": "3;2"}


def dataset(rejected: int = 60) -> list[dict[str, Any]]:
    rows = [item(i, "Poster", "6;6;8") for i in range(60)]
    rows += [item(100 + i, "Reject", "3;3;5") for i in range(rejected)]
    rows += [item(200 + i, "Reject", "5;5;6") for i in range(10)]
    rows += [item(300, "Withdraw", "1;3"), item(301, "Desk Reject", ""),
             item(302, "Poster", "8;8", track="Datasets and Benchmarks")]
    rows.append(item(400, "Oral", "8;8;10", title="Imagined planning with a world model memory"))
    rows.append(item(401, "Reject", "3;5", title="World model memory for planning in MiniGrid"))
    return rows


def test_outcomes() -> None:
    assert [C.outcome(s) for s in ("Poster", "Accept (Oral)", "Reject", "Desk Reject",
                                   "Withdraw", "")] == [
        "accepted", "accepted", "rejected", "desk_rejected", "withdrawn", "pending"]


def test_summary_bands_threshold_and_scale() -> None:
    papers = C.parse(dataset())
    assert all(p.id != "p302" for p in papers)  # other tracks skipped
    s = C.summarize(papers)
    assert s["scale"] == [1.0, 3.0, 5.0, 6.0, 8.0, 10.0]
    assert s["outcomes"]["accepted"] == 61 and s["outcomes"]["rejected"] == 71
    assert s["threshold_band"] == 6.5  # mean 6.67 accepted, 5.33 rejected
    band = C.p_accept(s, 5.4)
    assert band is not None and band["decided"] == 10 and band["rate"] == 0
    assert not s["warnings"]


def test_few_public_rejections_are_flagged() -> None:
    s = C.summarize(C.parse(dataset(rejected=0)))
    assert any("biased upwards" in w for w in s["warnings"])


def test_similar_submissions_rank_by_text() -> None:
    near = C.similar(C.parse(dataset()), "world model memory and imagined planning", k=2)
    assert {p.id for p, _ in near} == {"p400", "p401"}


def test_paper_query_reads_title_and_abstract(tmp_path: Path) -> None:
    (tmp_path / "main.tex").write_text(
        "\\title{Remembered Cues}\n\\begin{document}\\begin{abstract}A small \\emph{world} "
        "model.\\end{abstract}", encoding="utf-8")
    q = C.paper_query(tmp_path)
    assert "Remembered Cues" in q and "world" in q and "emph" not in q


def test_calibrate_skips_lfs_pointers_and_unusable_years(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch
                                                         ) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    calls = []

    def get(url: str) -> bytes:
        calls.append(url)
        if "2027" in url:
            return json.dumps([item(1, "", "5;6")]).encode()  # no decisions yet
        if "media" in url:
            return b"version https://git-lfs.github.com/spec/v1\n"
        return json.dumps(dataset()).encode()

    cal = C.calibrate("iclr", [2027, 2026], "world model planning", score=6.7, get=get)
    assert cal.year == 2026 and cal.source["url"].startswith("https://raw.")
    assert cal.score is not None and cal.score["rate"] == 1.0
    assert cal.similar[0]["id"] in ("p400", "p401")
    assert any("fewer than" in n for n in cal.notes)
    assert any("OpenReview account" in n for n in cal.notes)
    md = cal.render()
    assert "rating scale used: 1, 3, 5, 6, 8, 10" in md and "Most similar" in md
    with pytest.raises(DataUnavailable):
        C.calibrate("iclr", [2027], "x", get=get)


def test_review_texts_with_an_account() -> None:
    async def post(url: str, body: Mapping[str, Any]) -> tuple[int, Any]:
        assert url.endswith("/login") and body == {"id": "me", "password": "pw"}
        return 200, {"token": "t"}

    async def get(url: str, params: Mapping[str, Any], headers: Mapping[str, str]
                  ) -> tuple[int, Any]:
        assert headers["Authorization"] == "Bearer t"
        if params["forum"] == "bad":
            return 403, {"name": "ForbiddenError"}
        inv = "ICLR.cc/2026/Conference/Submission1/-/"
        return 200, {"notes": [
            {"invitations": [inv + "Official_Review"],
             "content": {"rating": {"value": "4: reject"}, "weaknesses": {"value": "weak"}}},
            {"invitations": [inv + "Decision"], "content": {"decision": {"value": "Reject"}}},
            {"invitations": [inv + "Meta_Review"], "content": {"metareview": {"value": "m"}}}]}

    out = asyncio.run(C.reviews(["ok", "bad"], "me", "pw", post=post, get=get))
    assert out["ok"]["reviews"] == [{"rating": "4: reject", "weaknesses": "weak"}]
    assert out["ok"]["decision"] == "Reject" and out["ok"]["meta_review"] == "m"
    assert out["bad"] == {"error": "HTTP 403 ForbiddenError"}

    async def refused(url: str, body: Mapping[str, Any]) -> tuple[int, Any]:
        return 400, {"name": "LoginError"}

    assert "login failed" in asyncio.run(C.reviews(["ok"], "me", "x", post=refused, get=get)
                                         )["error"]
