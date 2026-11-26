"""Profile-page and portrait enrichment: acquisition planning, extraction, exclusion of
private-life fields, defensive cross-checking, and graceful portrait-failure isolation.
"""

from __future__ import annotations

from datetime import UTC, datetime

from datasets.gh_parliament.crawler import (
    DECLARED_PAGE_COUNT,
    MEMBERS_URL,
    GhParliamentConnector,
)
from datasets.gh_parliament.profile_crawler import enrichment_targets_from_occupancy_rows
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.model import (
    Artifact,
    CompletenessEvidence,
    CompletenessKind,
    DistributionRestriction,
)
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)


def _card(member_id: int) -> str:
    return f"""
      <a class="col-10" href="members?mp={member_id}">
        <div><h5> Synthetic Member {member_id} </h5></div>
        <p>Synthetic Constituency {member_id}<br>National Democratic Congress </p>
      </a>
    """


def _profile_page(
    member_id: int, *, committees: bool = True, education_and_employment: bool = True
) -> str:
    committee_rows = (
        """
        <li class="list-group-item">Sanitation and Water Resources - Member</li>
        <li class="list-group-item">House - Member</li>
        """
        if committees
        else ""
    )
    education_table = (
        """<table><thead><tr><th>Institution</th><th>Qualification</th><th>Completed</th></tr></thead>
      <tbody><tr><td>Synthetic University</td><td>BA Politics</td><td>05-2005</td></tr></tbody></table>"""
        if education_and_employment
        else ""
    )
    employment_table = (
        """<table><thead><tr><th>Institution</th><th>Position</th></tr></thead>
      <tbody><tr><td>Synthetic Employer</td><td>Manager</td></tr></tbody></table>"""
        if education_and_employment
        else ""
    )
    return f"""
    <html><body>
    <div class="card-body"><img class="img-fluid" src="cspics/mps/{member_id}.jpg" /></div>
    <div class="card-footer text-muted">
      <h1 class="display-7 text-uppercase">Hon. Synthetic Member {member_id}</h1>
      <h2 class="display-10">Member of Parliament for Synthetic Constituency {member_id}</h2>
    </div>
    <ul class="list-group list-group-flush">
      <li class="list-group-item"><div class="row">
        <div class="col-4"><h6>Hometown</h6></div><div class="col-8 text-muted">Testville</div>
      </div></li>
      <li class="list-group-item"><div class="row">
        <div class="col-4"><h6>Date of Birth</h6></div>
        <div class="col-8 text-muted">Wednesday, 1st January, 1980</div>
      </div></li>
      <li class="list-group-item"><div class="row">
        <div class="col-4"><h6>Religion</h6></div><div class="col-8 text-muted">Should Not Appear</div>
      </div></li>
      <li class="list-group-item"><div class="row">
        <div class="col-4"><h6>Email</h6></div>
        <div class="col-8 text-muted">nobody@parliament.gh</div>
      </div></li>
      <li class="list-group-item"><div class="row">
        <div class="col-4"><h6>Telephone</h6></div><div class="col-8 text-muted">+233000000</div>
      </div></li>
    </ul>
    <div class="card"><div class="card-header"><h3 class="text-white">Member of the following previous Parliaments</h3></div>
      <div class="card-body"><h3>NONE</h3></div></div>
    <div class="card"><div class="card-header"><h3 class="text-white">Education</h3></div>
      <div class="card-body">{education_table}</div></div>
    <div class="card"><div class="card-header"><h3 class="text-white">Employment</h3></div>
      <div class="card-body">{employment_table}</div></div>
    <div class="card"><div class="card-header"><h3 class="text-white">Committee Membership</h3></div>
      <div class="card-body"><ul class="list-group list-group-flush">{committee_rows}</ul></div></div>
    </body></html>
    """


def _minimal_jpeg_bytes(width: int = 64, height: int = 64) -> bytes:
    sof0 = bytes(
        [
            0xFF, 0xC0, 0x00, 0x0B, 0x08,
            (height >> 8) & 0xFF, height & 0xFF,
            (width >> 8) & 0xFF, width & 0xFF,
            0x01, 0x01, 0x11, 0x00,
        ]
    )
    return b"\xff\xd8" + sof0 + b"\xff\xd9" + (b"\x00" * 1200)


def _capture(store: MemoryBlobStore, *, url: str, body: bytes, content_type: str) -> Artifact:
    return Acquirer(
        store, crawler_version="test-v1", parser_version="gh-parliament-roster-html-v2",
        runtime_version="test-runtime",
    ).capture_response(
        source_key="gh_parliament",
        response=FetchResponse(
            request_url=url, status=200, headers={"content-type": content_type}, body=body
        ),
        retrieved_at=FIXED_TIME,
        restriction=DistributionRestriction.PUBLIC,
    )


def _roster_page_body(page: int, *, cards_per_page: int = 30) -> bytes:
    start = (page - 1) * cards_per_page
    return ("<html><body>" + "".join(
        _card(94000 + start + offset) for offset in range(cards_per_page)
    ) + "</body></html>").encode()


def _build_with_enrichment(
    *,
    member_id: int = 94000,
    portrait_body: bytes | None = None,
    committees: bool = True,
    education_and_employment: bool = True,
):
    build, _store = _build_with_enrichment_and_store(
        member_id=member_id,
        portrait_body=portrait_body,
        committees=committees,
        education_and_employment=education_and_employment,
    )
    return build


def _build_with_enrichment_and_store(
    *,
    member_id: int = 94000,
    portrait_body: bytes | None = None,
    committees: bool = True,
    education_and_employment: bool = True,
):
    connector = GhParliamentConnector()
    profile_url = f"{MEMBERS_URL}?mp={member_id}"
    connector.enrichment_targets = ((str(member_id), profile_url),)

    store = MemoryBlobStore()
    requests = connector.acquisition_requests()
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=len(requests))
    for page in range(1, DECLARED_PAGE_COUNT + 1):
        artifact = _capture(
            store,
            url=MEMBERS_URL if page == 1 else f"{MEMBERS_URL}?page={page}",
            body=_roster_page_body(page),
            content_type="text/html; charset=UTF-8",
        )
        assembler.add(artifact)

    profile_body = _profile_page(
        member_id, committees=committees, education_and_employment=education_and_employment
    ).encode()
    profile_artifact = _capture(
        store, url=profile_url, body=profile_body, content_type="text/html; charset=UTF-8",
    )
    assembler.add(profile_artifact)

    portrait_body = portrait_body if portrait_body is not None else _minimal_jpeg_bytes()
    portrait_artifact = _capture(
        store, url=f"{MEMBERS_URL.rsplit('/', 1)[0]}/cspics/mps/{member_id}.jpg",
        body=portrait_body, content_type="image/jpeg",
    )
    assembler.add(portrait_artifact)

    snapshot = assembler.finalize(
        CompletenessEvidence(
            CompletenessKind.DECLARED_PAGES_FETCHED,
            {"expected_parts": len(requests), "received_parts": len(requests)},
        )
    )
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME), store


def test_acquisition_plan_includes_profile_and_portrait_when_targets_are_set() -> None:
    connector = GhParliamentConnector()
    connector.enrichment_targets = (("94000", f"{MEMBERS_URL}?mp=94000"),)
    requests = connector.acquisition_requests()
    urls = [request.url for request in requests]
    assert len(requests) == DECLARED_PAGE_COUNT + 2
    assert f"{MEMBERS_URL}?mp=94000" in urls
    assert any("cspics/mps/94000.jpg" in url for url in urls)


def test_default_singleton_acquisition_plan_is_unchanged() -> None:
    from datasets.gh_parliament.crawler import connector

    requests = connector.acquisition_requests()
    assert len(requests) == DECLARED_PAGE_COUNT
    assert connector.enrichment_targets == ()


def test_profile_and_committee_and_portrait_records_are_extracted() -> None:
    build = _build_with_enrichment()
    kinds = {record.record_kind for record in build.source_records}
    assert kinds == {"occupancy", "member_profile", "member_committee", "member_portrait"}

    profile = next(r for r in build.source_records if r.record_kind == "member_profile")
    assert profile.parsed["hometown"] == "Testville"
    assert profile.parsed["date_of_birth"] == "Wednesday, 1st January, 1980"
    assert profile.parsed["education"] == [
        {"institution": "Synthetic University", "qualification": "BA Politics", "completed": "05-2005"}
    ]
    assert profile.parsed["employment_history"] == [
        {"institution": "Synthetic Employer", "role": "Manager"}
    ]
    assert profile.parsed["prior_parliaments"] == []

    committees = [r for r in build.source_records if r.record_kind == "member_committee"]
    assert {c.parsed["committee_name"] for c in committees} == {
        "Sanitation and Water Resources",
        "House",
    }

    portrait = next(r for r in build.source_records if r.record_kind == "member_portrait")
    assert portrait.parsed["mime_type"] == "image/jpeg"
    assert portrait.parsed["width"] == 64
    assert portrait.parsed["byte_size"] > 0


def test_a_member_with_no_education_or_employment_published_is_not_quarantined() -> None:
    """Real live-source finding: not every MP's profile page publishes an education or
    employment table. process_snapshot must accept the resulting empty lists cleanly (a
    QuarantineRequired here would be a field_inventory.py fields.yml gap, not a real anomaly)."""
    build = _build_with_enrichment(education_and_employment=False)
    profile = next(r for r in build.source_records if r.record_kind == "member_profile")
    assert profile.parsed["education"] == []
    assert profile.parsed["employment_history"] == []


def test_religion_email_and_telephone_never_appear_in_any_parsed_record() -> None:
    build = _build_with_enrichment()
    for record in build.source_records:
        serialized = str(record.parsed)
        assert "Should Not Appear" not in serialized
        assert "nobody@parliament.gh" not in serialized
        assert "+233000000" not in serialized


def test_corrupt_portrait_is_skipped_without_affecting_profile_or_roster_records() -> None:
    build = _build_with_enrichment(portrait_body=b"<html>not an image</html>" * 60)
    kinds = {record.record_kind for record in build.source_records}
    assert kinds == {"occupancy", "member_profile", "member_committee"}
    assert any(r.record_kind == "occupancy" for r in build.source_records)


def test_enrichment_record_for_a_member_absent_from_the_real_roster_is_dropped() -> None:
    # A profile/portrait target sourced from a stale previous release, for a member the fresh
    # roster fetch in this same run no longer names, must never surface as an orphan record.
    connector = GhParliamentConnector()
    stale_member_id = 88888
    connector.enrichment_targets = ((str(stale_member_id), f"{MEMBERS_URL}?mp={stale_member_id}"),)

    store = MemoryBlobStore()
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=DECLARED_PAGE_COUNT + 2)
    for page in range(1, DECLARED_PAGE_COUNT + 1):
        # A full, real-sized roster that never happens to include stale_member_id.
        assembler.add(_capture(
            store, url=MEMBERS_URL if page == 1 else f"{MEMBERS_URL}?page={page}",
            body=_roster_page_body(page), content_type="text/html; charset=UTF-8",
        ))
    assembler.add(_capture(
        store, url=f"{MEMBERS_URL}?mp={stale_member_id}",
        body=_profile_page(stale_member_id).encode(), content_type="text/html; charset=UTF-8",
    ))
    assembler.add(_capture(
        store, url=f"{MEMBERS_URL.rsplit('/', 1)[0]}/cspics/mps/{stale_member_id}.jpg",
        body=_minimal_jpeg_bytes(), content_type="image/jpeg",
    ))
    snapshot = assembler.finalize(
        CompletenessEvidence(
            CompletenessKind.DECLARED_PAGES_FETCHED,
            {"expected_parts": DECLARED_PAGE_COUNT + 2, "received_parts": DECLARED_PAGE_COUNT + 2},
        )
    )
    build = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    kinds = {record.record_kind for record in build.source_records}
    assert kinds == {"occupancy"}


def test_enrichment_targets_from_occupancy_rows_extracts_pairs_and_ignores_other_record_types() -> None:
    rows = [
        {"record_type": "occupancy", "payload": {"member_id": "2", "profile_url": "https://x/?mp=2"}},
        {"record_type": "occupancy", "payload": {"member_id": "1", "profile_url": "https://x/?mp=1"}},
        {"record_type": "member_profile", "payload": {"member_id": "1"}},
    ]
    targets = enrichment_targets_from_occupancy_rows(rows)
    assert targets == (("1", "https://x/?mp=1"), ("2", "https://x/?mp=2"))
