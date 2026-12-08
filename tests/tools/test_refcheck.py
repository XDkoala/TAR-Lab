import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anyio
import httpx2

from tar_lab.integrations.literature.sources import LiteratureConfig
from tar_lab.tools import refcheck as rc
from tar_lab.tools.paper_check import FAIL, PASS, WARN, reference_check

BIB = r"""
@string{iclr = "ICLR"}
@inproceedings{iris,
  title = {Transformers are {Sample-Efficient} World Models},
  author = {Micheli, Vincent and Alonso, Eloi and Fleuret, Fran{\c{c}}ois},
  booktitle = iclr # " 2023", year = 2023,
}
@article{dv3, title="Mastering Diverse Domains through World Models",
  author={Danijar Hafner and others}, journal={arXiv preprint arXiv:2301.04104}, year={2023}}
@article{wake, title={Ileal-lymphoid-nodular hyperplasia}, author={Wakefield, A. J.},
  doi={10.1016/S0140-6736(97)11096-0}, year={1998}}
@inproceedings{fake, title={Gated Latent Memory for Imagination}, author={Smith, John},
  year={2024}}
@misc{gym, title={Minigrid}, author={Chevalier-Boisvert, Maxime},
  url={https://github.com/Farama-Foundation/Minigrid}, year={2023}}
"""


def entries() -> dict[str, rc.BibEntry]:
    return {e.key: e for e in rc.parse_entries(BIB)}


def test_parse_entries_reads_values_and_normalizes_names() -> None:
    e = entries()
    assert set(e) == {"iris", "dv3", "wake", "fake", "gym"}
    assert e["iris"].get("title") == "Transformers are {Sample-Efficient} World Models"
    assert e["iris"].get("booktitle") == "iclr 2023" and e["iris"].get("year") == "2023"
    assert rc.bib_authors(e["iris"]) == ["micheli", "alonso", "fleuret"]
    assert rc.bib_authors(e["dv3"]) == ["hafner"]
    assert rc.entry_arxiv(e["dv3"]) == "2301.04104" and rc.entry_doi(e["dv3"]) is None
    assert rc.entry_doi(e["wake"]) == "10.1016/S0140-6736(97)11096-0"
    assert rc.norm_title(e["iris"].get("title")) == \
        "transformers are sample efficient world models"


def rec(title: str, *authors: str, source: str = "openalex", **kw: Any) -> rc.Record:
    return rc.Record(title=title, source=source, authors=list(authors), **kw)


def test_judge() -> None:
    e = entries()
    iris = rec("Transformers are sample-efficient world models", "Vincent Micheli", year=2022)
    assert rc.judge(e["iris"], [iris]).status == rc.VERIFIED
    wrong = rec("Transformers are sample-efficient world models", "Someone Else")
    v = rc.judge(e["iris"], [wrong])
    assert v.status == rc.MISMATCH and "Someone Else" in v.detail
    other = rec("Mastering diverse control tasks through world models", "Danijar Hafner",
                source="arxiv")
    assert rc.judge(e["dv3"], [other], arxiv="2301.04104").status == rc.MISMATCH
    retracted = rec("Ileal-lymphoid-nodular hyperplasia", "Wakefield", retracted=True,
                    source="crossref")
    assert rc.judge(e["wake"], [retracted]).status == rc.RETRACTED
    assert rc.judge(e["fake"], []).status == rc.NOT_FOUND
    assert rc.judge(e["gym"], []).status == rc.UNVERIFIABLE
    # A real title with another paper's identifier is a mismatch, whichever source knows
    # the title; the right identifier, or a renamed preprint by the same author, is not.
    clip = rec("Learning Transferable Visual Models From Natural Language Supervision",
               "Alec Radford", source="arxiv")
    v = rc.judge(e["iris"], [iris, clip], arxiv="2103.00020")
    assert v.status == rc.MISMATCH and "arXiv 2103.00020" in v.detail and "Radford" in v.detail
    dqn = rec("Human-level control through deep reinforcement learning", "Volodymyr Mnih",
              source="crossref", doi="10.1038/nature14236")
    v = rc.judge(e["iris"], [iris, dqn], doi="10.1038/nature14236")
    assert v.status == rc.MISMATCH and "DOI 10.1038/nature14236" in v.detail
    own = rec("Transformers are sample-efficient world models", "Vincent Micheli",
              source="crossref", doi="10.1/iris")
    assert rc.judge(e["iris"], [dqn, own], doi="10.1/iris").status == rc.VERIFIED
    renamed = rec("Transformers are sample efficient world models for Atari", "Vincent Micheli",
                  source="arxiv")
    assert rc.judge(e["iris"], [iris, renamed], arxiv="2209.00588").status == rc.VERIFIED
    old = rec("Transformers are sample-efficient world models", "V. Micheli", year=2019)
    assert rc.judge(e["iris"], [old]).notes == ["year 2023 in the bib, 2019 in openalex"]


CROSSREF_WAKE = {"message": {
    "title": ["RETRACTED: Ileal-lymphoid-nodular hyperplasia"], "DOI": "10.1016/x",
    "author": [{"family": "Wakefield"}], "issued": {"date-parts": [[1998, 2]]},
    "updated-by": [{"type": "retraction", "source": "retraction-watch"}]}}
OA = {"display_name": "Mastering diverse control tasks through world models",
      "publication_year": 2025, "authorships": [{"author": {"display_name": "Danijar Hafner"}}],
      "doi": "https://doi.org/10.1038/x", "is_retracted": False}
ARXIV_FEED = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"
 xmlns:arxiv="http://arxiv.org/schemas/atom"><entry>
 <id>http://arxiv.org/abs/2301.04104v1</id><title>Mastering Diverse Domains through World
 Models</title><published>2023-01-10T00:00:00Z</published><summary>x</summary>
 <author><name>Danijar Hafner</name></author></entry></feed>"""


class Http:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.urls: list[str] = []

    async def __call__(self, url: str, params: Mapping[str, Any], headers: Mapping[str, str]
                       ) -> httpx2.Response:
        self.urls.append(url)
        req = httpx2.Request("GET", url)
        if self.fail:
            return httpx2.Response(503, text="down", request=req)
        if "crossref" in url:
            return httpx2.Response(200, json=CROSSREF_WAKE, request=req)
        if "openalex" in url and "/works/doi:" in url:
            return httpx2.Response(200, json=OA, request=req)
        if "openalex" in url or "semanticscholar" in url:
            return httpx2.Response(200, json={"results": [], "data": []}, request=req)
        if "dblp" in url:
            return httpx2.Response(200, json={"result": {"hits": {}}}, request=req)
        return httpx2.Response(200, text=ARXIV_FEED, request=req)


def checker(http: Http, tmp_path: Path) -> rc.RefChecker:
    return rc.RefChecker(http, config=LiteratureConfig(env={}, file={}),
                         cache=tmp_path / "cache.json", limiters={}, backoff_seconds=0)


def test_checker_against_fake_sources(tmp_path: Path) -> None:
    e = entries()
    http = Http()
    out = {v.key: v for v in anyio.run(checker(http, tmp_path).check,
                                       [e["wake"], e["dv3"], e["fake"]])}
    assert out["wake"].status == rc.RETRACTED
    # OpenAlex files the arXiv id under the renamed journal version: arXiv decides.
    assert out["dv3"].status == rc.VERIFIED and out["dv3"].record is not None
    assert out["dv3"].record.title.startswith("Mastering Diverse Domains")
    assert out["fake"].status == rc.NOT_FOUND
    cached = json.loads((tmp_path / "cache.json").read_text())
    assert len(cached) == 2  # positives only
    calls = len(http.urls)
    again = anyio.run(checker(http, tmp_path).check, [e["wake"], e["dv3"]])
    assert [v.status for v in again] == [rc.RETRACTED, rc.VERIFIED] and len(http.urls) == calls


def test_network_failure_is_an_error_not_a_verdict(tmp_path: Path) -> None:
    [v] = anyio.run(checker(Http(fail=True), tmp_path).check, [entries()["fake"]])
    assert v.status == rc.ERROR
    assert reference_check([v]).status == WARN


def test_reference_check_status() -> None:
    ok = rc.Verdict("a", rc.VERIFIED, "openalex: A")
    assert reference_check([ok]).status == PASS
    bad = rc.Verdict("b", rc.NOT_FOUND, "unknown")
    check = reference_check([ok, bad])
    assert check.status == FAIL and check.details == ["b: not_found: unknown"]
    assert "1 verified, 1 not found" in check.summary
    assert reference_check([]).status == PASS
