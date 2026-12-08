"""Comparing the model's paper reviews with a venue's human reviewers (``tarlab eval
review``): the sample, what is stripped from a paper's text, and the scores."""

from pathlib import Path
from typing import Any

import pytest

from tar_lab.core.workorder import Usage
from tar_lab.evals import review
from tar_lab.tools.calibration import Paper


def papers() -> list[Paper]:
    out = []
    for i in range(12):
        accepted = i % 2 == 0
        out.append(Paper(f"id{i:02d}", f"Paper {i}", "Poster" if accepted else "Reject",
                         "accepted" if accepted else "rejected",
                         [7.0 + i / 10, 6.0] if accepted else [4.0, 3.0 + i / 10]))
    out.append(Paper("pending", "Pending", "", "pending", [5.0]))
    out.append(Paper("unrated", "Unrated", "Reject", "rejected", []))
    return out


def test_sample_is_balanced_and_stable() -> None:
    chosen = review.sample(papers(), 6, seed=1)
    assert len(chosen) == 6 and sum(p.outcome == "accepted" for p in chosen) == 3
    assert all(p.ratings and p.outcome in ("accepted", "rejected") for p in chosen)
    assert [p.id for p in chosen] == [p.id for p in review.sample(papers()[::-1], 6, seed=1)]
    assert [p.id for p in chosen] != [p.id for p in review.sample(papers(), 6, seed=2)]
    assert sum(p.outcome == "accepted" for p in review.sample(papers(), 5)) == 3


def test_anonymise_removes_what_gives_the_decision_away() -> None:
    text = """Published as a conference paper at ICLR 2024
A GREAT TITLE
Jane Doe, John Roe
University of Somewhere

Abstract
We study world models.
Published as a conference paper at ICLR 2024

1 Introduction
Body text mentions that results were published as tables.

Acknowledgments
We thank our funders and the reviewers.

References
[1] Someone. Something.
"""
    clean = review.anonymise(text)
    assert clean.startswith("Abstract") and "Jane Doe" not in clean
    assert "conference paper at ICLR" not in clean and "thank our funders" not in clean
    assert "results were published as tables" in clean  # ordinary sentences stay
    assert "[1] Someone" in clean
    assert len(review.anonymise("Abstract\n" + "x" * 100_000)) == review.TEXT_LIMIT
    assert review.anonymise("no abstract heading here") == "no abstract heading here"


def test_spearman() -> None:
    assert review.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert review.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert review.spearman([1, 2, 2, 3], [1, 2, 2, 3]) == pytest.approx(1.0)  # ties
    assert review.spearman([1, 2], [1, 2]) is None and review.spearman([1, 1, 1], [1, 2, 3]) is None


class Reviewer:
    """Rates by a number written in the paper; accepts from 6 up."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def ask(self, prompt: str, schema: dict[str, Any], **_: Any) -> tuple[dict[str, Any], Usage]:
        assert schema is review.SCHEMA
        self.prompts.append(prompt)
        quality = float(prompt.split("quality=")[1].split()[0])
        return {"rating": quality, "decision": "accept" if quality >= 6 else "reject",
                "weaknesses": ["one seed"] * 9}, Usage(100, 0, 20)


def test_reviews_are_scored_against_the_human_ratings(tmp_path: Path) -> None:
    chosen = [p for p in papers() if p.id in ("id00", "id02", "id01", "id03", "id05")]
    texts = {"id00": 8, "id02": 7, "id01": 3, "id03": 6.5}  # id03: a rejected paper accepted
    for pid, quality in texts.items():
        (tmp_path / f"{pid}.txt").write_text(
            f"Jane Doe\nAbstract\nquality={quality} \nPublished as a conference paper at X\n")
    model = Reviewer()
    score = review.run_review(model, chosen, tmp_path, venue="ICLR 2024", scale=[1, 3, 5, 6, 8],
                              threshold=5.5, log_dir=tmp_path / "log")
    m = score.metrics
    assert m["reviewed"] == 4 and m["skipped"] == 1 and score.usage.total_tokens == 480
    assert m["decision_agreement"] == 0.75 and m["rejected_papers_accepted"] == 0.5
    assert m["accepted_papers_rejected"] == 0.0
    assert m["spearman_with_human_mean"] > 0.5
    assert m["mean_rating_accepted_minus_rejected"] == pytest.approx(7.5 - 4.75)
    row = next(r for r in score.cases if r["id"] == "id03")
    assert row["decision"] == "accept" and row["outcome"] == "rejected" and len(row["weaknesses"]) == 5
    assert "skipped" in next(r for r in score.cases if r["id"] == "id05")
    assert all("Jane Doe" not in p and "conference paper at X" not in p for p in model.prompts)
    assert "about 5.5 or more were mostly accepted" in model.prompts[0]
    assert "1, 3, 5, 6, 8" in model.prompts[0]
    none = review.run_review(model, chosen[:1], tmp_path / "empty", venue="v", scale=[1],
                             threshold=None, log_dir=tmp_path / "log")
    assert none.metrics["reviewed"] == 0 and "spearman_with_human_mean" not in none.metrics
