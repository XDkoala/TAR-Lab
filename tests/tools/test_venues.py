from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tar_lab.tools import venues as V
from tar_lab.tools.paper_check import FAIL, PASS, WARN, content_page_check

YAML = b"""\
- title: ICLR
  description: International Conference on Learning Representations
  sub: AI
  rank: {ccf: A, core: A*, thcpl: A}
  dblp: iclr
  confs:
    - year: 2027
      link: https://iclr.cc/Conferences/2027
      timeline:
        - abstract_deadline: '2026-09-18 23:59:59'
          deadline: '2026-09-25 23:59:59'
      timezone: AoE
      date: April 26-28, 2027
- title: IJCAI
  description: International Joint Conference on Artificial Intelligence
  sub: AI
  rank: {ccf: A, core: A*, thcpl: B}
  confs:
    - year: 2027
      timeline:
        - deadline: '2027-01-11 23:59:59'
      timezone: UTC-12
- title: AAMAS
  sub: AI
  rank: {ccf: B}
  confs:
    - year: 2027
      timeline:
        - deadline: '2026-12-12 23:59:59'
      timezone: UTC+8
- title: ICCV
  sub: AI
  rank: {ccf: A}
  confs:
    - year: 2027
      timeline:
        - deadline: TBD
      timezone: AoE
- title: SIGMOD
  sub: DB
  rank: {ccf: A}
  confs:
    - year: 2027
      timeline:
        - deadline: '2027-01-15 23:59:59'
      timezone: UTC-12
"""
NOW = datetime(2026, 12, 4, tzinfo=UTC)


@pytest.fixture
def cat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> V.Catalog:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return V.catalog(get=lambda url: YAML)


def test_deadlines_are_converted_to_utc() -> None:
    assert V.parse_deadline("2026-09-25 23:59:59", "AoE") == "2026-09-26T11:59:59+00:00"
    assert V.parse_deadline("2026-12-12 23:59:59", "UTC+8") == "2026-12-12T15:59:59+00:00"
    assert V.parse_deadline("TBD", "AoE") is None


def test_local_ccf_rank_wins_and_the_conflict_is_reported(cat: V.Catalog) -> None:
    ijcai = cat.find("IJCAI 2027")
    assert ijcai is not None and ijcai.ccf == "B" and ijcai.template == "ijcai/2027"
    assert any("ccfddl says A" in w for w in ijcai.warnings)


def test_resolve_names_aliases_workshops_and_journals(cat: V.Catalog) -> None:
    def name(text: str) -> str | None:
        v = V.resolve(text, cat)[0]
        return v.name if v else None

    assert name("NeurIPS 2027 workshop on world models") == "NeurIPS"
    assert V.resolve("NeurIPS 2027 workshop", cat)[1] is True
    assert name("NIPS") == name("neurips") == "NeurIPS"
    assert name("IEEE TRO") == "T-RO"
    assert V.resolve("a CCF B venue", cat)[0] is None


def test_facts_warn_about_a_passed_deadline_and_workshops(cat: V.Catalog) -> None:
    f = V.facts("ICLR 2027", NOW, cat)
    assert f["resolved"] == "ICLR"
    assert any("deadline passed on 2026-09-26" in w for w in f["warnings"])
    w = V.facts("NeurIPS 2027 workshop", NOW, cat)
    assert any("workshop" in x for x in w["warnings"])


def test_ccf_level_without_a_venue_lists_upcoming_deadlines(cat: V.Catalog) -> None:
    f = V.facts("CCF B", NOW, cat)
    text = "\n".join(f["lines"])
    assert f["resolved"] is None and f["ccf_level"] == "B"
    assert text.index("AAMAS") < text.index("IJCAI")  # by deadline
    assert "ICCV 2027" in text and "TBD" in text and "SIGMOD" not in text  # AI area only
    assert "ICLR" not in text  # past


def test_intake_brief(cat: V.Catalog) -> None:
    text = V.intake_brief("帮我完成一篇世界模型的论文，要求达到 CCF A", NOW, cat)
    assert "today is 2026-12-04" in text and "ICCV" in text and "AAMAS" not in text


def test_offline_without_cache_keeps_local_entries(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    cat = V.catalog(offline=True)
    assert cat.find("TPAMI") is not None and cat.find("ICLR") is not None
    assert cat.warnings and "no deadline data" in cat.warnings[0]


def test_local_venue_lookup() -> None:
    assert (V.local_venue("iclr 2027") or {})["pages"] == 9
    assert (V.local_venue("ICRA 2027") or {})["pages_include_refs"] is True
    assert V.local_venue("Unknown Conf") is None


def test_content_page_check() -> None:
    def text(refs_page: int, pages: int) -> str:
        return "\f".join("References\n" if i == refs_page else "body" for i in
                         range(1, pages + 1))

    assert content_page_check(12, 9, text(9, 12)).status == PASS
    assert content_page_check(12, 9, text(10, 12)).status == WARN
    assert content_page_check(12, 9, text(11, 12)).status == FAIL
    assert content_page_check(12, 9, "no heading").status == WARN
