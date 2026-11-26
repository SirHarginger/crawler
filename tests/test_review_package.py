"""Deterministic rendering of the human-review Markdown package (review_package.py). Only the
pure renderer is exercised here (no filesystem access) -- tests/test_gh_pep_datasets.py already
guards that the real shipped intake files stay EVIDENCED-only and never self-published; this
file guards that the review package built from arbitrary entries renders correctly and never
mutates anything."""

from __future__ import annotations

from screening_crawler.review_package import render_review_package

_ENTRY = {
    "subject_key": "synthetic-subject-1",
    "published_name": "Synthetic Reviewee",
    "published_position": "Synthetic Office",
    "valid_from": "1990",
    "valid_to": None,
    "precision": "year",
    "source_document_id": "synthetic-doc",
    "source_url_or_receipt": "https://example.test/synthetic",
    "locator": "page 1",
    "supporting_passage_or_region": "Synthetic Reviewee, 1990-present",
    "retrieval_timestamp": "2026-01-01T00:00:00+00:00",
    "state": "EVIDENCED",
    "asserted_by": "asserter",
    "reviewed_by": "PENDING_HUMAN_REVIEW",
}


def test_evidenced_entry_is_included_with_blank_review_fields() -> None:
    doc = render_review_package("synthetic_key", "Synthetic Publisher", [_ENTRY])
    assert "Synthetic Reviewee" in doc
    assert "Synthetic Office" in doc
    assert "https://example.test/synthetic" in doc
    assert "Synthetic Reviewee, 1990-present" in doc
    assert "Review decision:" in doc
    assert "_(blank -- fill in during review)_" in doc


def test_already_published_entries_are_counted_but_not_listed_for_review() -> None:
    published = dict(_ENTRY, subject_key="synthetic-subject-2", state="PUBLISHED", reviewed_by="a-real-reviewer")
    doc = render_review_package("synthetic_key", "Synthetic Publisher", [_ENTRY, published])
    assert "Entries awaiting review:** 1" in doc
    assert "Entries already PUBLISHED:** 1" in doc
    assert doc.count("### Synthetic Reviewee") == 1


def test_rendering_never_mutates_the_input_entries() -> None:
    entry = dict(_ENTRY)
    original = dict(entry)
    render_review_package("synthetic_key", "Synthetic Publisher", [entry])
    assert entry == original


def test_entries_are_sorted_by_subject_key_for_determinism() -> None:
    first = dict(_ENTRY, subject_key="zzz-last")
    second = dict(_ENTRY, subject_key="aaa-first")
    doc = render_review_package("synthetic_key", "Synthetic Publisher", [first, second])
    assert doc.index("aaa-first") < doc.index("zzz-last")
