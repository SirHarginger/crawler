"""Individual MP profile page parsing and enrichment-target discovery.

The official roster (`crawler.py`) only ever visits the 7 listing pages. This module extracts
the materially richer biography facts an individual member profile page
(`https://www.parliament.gh/members?mp=<id>`) actually publishes, confirmed by direct
inspection of a real profile page on 2026-08-27.

Deliberately never captured (data-minimization, not an oversight -- these are private-life or
contact details, not compliance-relevant identity/public-office facts): Religion, Email,
Telephone. If a future page revision moves these into a section this parser does read, they
still would not be picked up here, because none of the label/value or table-column matching
below is keyed on those specific labels at all.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

_SECTION_PRIOR_PARLIAMENTS = "Member of the following previous Parliaments"
_SECTION_EDUCATION = "Education"
_SECTION_EMPLOYMENT = "Employment"
_SECTION_COMMITTEES = "Committee Membership"


def _clean(value: str) -> str:
    return " ".join(value.split())


class _ProfileHtmlParser(HTMLParser):
    """Structural, not semantic: keys off the page's Bootstrap card/list-group shape (an `<h1>`
    for the official name, a labeled list-group for the summary facts, per-section cards for
    prior parliaments/education/employment/committees) rather than exact publisher wording, so
    a copy edit does not silently break extraction. Multiple independent open/close flags --
    the same technique `_RosterHtmlParser` (crawler.py) already uses -- track each capture
    region; none of these tag types nest inside themselves on this page, so a flag is enough
    without a full tag stack.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.full_name = ""
        self.portrait_relative_url: str | None = None
        self.detail_rows: dict[str, str] = {}
        self.prior_parliaments: list[str] = []
        self.education: list[dict[str, str]] = []
        self.employment_history: list[dict[str, str]] = []
        self.committees: list[dict[str, str]] = []

        self._section: str | None = None

        self._h1_open = 0
        self._name_buf: list[str] = []

        self._h3_open = 0
        self._h3_is_section = False
        self._h3_buf: list[str] = []

        self._li_open = 0
        self._h6_open = 0
        self._value_div_open = 0
        self._li_label_buf: list[str] = []
        self._li_value_buf: list[str] = []
        self._li_text_buf: list[str] = []

        self._tr_open = 0
        self._td_open = 0
        self._td_buf: list[str] = []
        self._row_cells: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        classes = values.get("class", "").split()

        if tag == "h1" and "display-7" in classes:
            self._h1_open += 1
            self._name_buf = []
        elif tag == "h3":
            self._h3_open += 1
            self._h3_is_section = "text-white" in classes
            self._h3_buf = []
        elif tag == "img" and "cspics/mps/" in values.get("src", ""):
            self.portrait_relative_url = values.get("src") or None
        elif tag == "li" and "list-group-item" in classes:
            self._li_open += 1
            self._li_label_buf = []
            self._li_value_buf = []
            self._li_text_buf = []
        elif tag == "h6" and self._li_open:
            self._h6_open += 1
        elif tag == "div" and "col-8" in classes and self._li_open:
            self._value_div_open += 1
        elif tag == "tr":
            self._tr_open += 1
            self._row_cells = []
        elif tag == "td":
            self._td_open += 1
            self._td_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1" and self._h1_open:
            self._h1_open -= 1
            if self._h1_open == 0:
                self.full_name = _clean("".join(self._name_buf))
        elif tag == "h3" and self._h3_open:
            self._h3_open -= 1
            if self._h3_open == 0:
                text = _clean("".join(self._h3_buf))
                if self._h3_is_section:
                    self._section = text
                elif self._section == _SECTION_PRIOR_PARLIAMENTS and text and text.upper() != "NONE":
                    self.prior_parliaments.append(text)
        elif tag == "h6" and self._h6_open:
            self._h6_open -= 1
        elif tag == "div" and self._value_div_open and self._li_open:
            self._value_div_open -= 1
        elif tag == "li" and self._li_open:
            self._li_open -= 1
            if self._li_open == 0:
                self._end_li()
        elif tag == "td" and self._td_open:
            self._td_open -= 1
            if self._td_open == 0:
                self._row_cells.append(_clean("".join(self._td_buf)))
        elif tag == "tr" and self._tr_open:
            self._tr_open -= 1
            if self._tr_open == 0:
                self._end_row()

    def _end_li(self) -> None:
        label = _clean("".join(self._li_label_buf))
        if label:
            self.detail_rows[label] = _clean("".join(self._li_value_buf))
            return
        text = _clean("".join(self._li_text_buf))
        if not text:
            return
        if self._section == _SECTION_COMMITTEES:
            name, _, role = text.rpartition(" - ")
            self.committees.append({"name": name or text, "role": role or ""})
        elif self._section == _SECTION_PRIOR_PARLIAMENTS and text.upper() != "NONE":
            self.prior_parliaments.append(text)

    def _end_row(self) -> None:
        cells = self._row_cells
        if not cells:
            return  # header row (<th>, not <td>) or an empty spacer row
        if self._section == _SECTION_EDUCATION:
            self.education.append(
                {
                    "institution": cells[0] if len(cells) > 0 else "",
                    "qualification": cells[1] if len(cells) > 1 else "",
                    "completed": cells[2] if len(cells) > 2 else "",
                }
            )
        elif self._section == _SECTION_EMPLOYMENT:
            self.employment_history.append(
                {
                    "institution": cells[0] if len(cells) > 0 else "",
                    "role": cells[1] if len(cells) > 1 else "",
                }
            )

    def handle_data(self, data: str) -> None:
        if self._h1_open:
            self._name_buf.append(data)
        if self._h3_open:
            self._h3_buf.append(data)
        if self._li_open:
            self._li_text_buf.append(data)
            if self._h6_open:
                self._li_label_buf.append(data)
            if self._value_div_open:
                self._li_value_buf.append(data)
        if self._td_open:
            self._td_buf.append(data)


def parse_profile_page(body: str) -> dict[str, Any]:
    """Parse one MP's profile page HTML into the native fields captured for it."""
    parser = _ProfileHtmlParser()
    parser.feed(body)
    return {
        "full_name": parser.full_name,
        "hometown": parser.detail_rows.get("Hometown", ""),
        "date_of_birth": parser.detail_rows.get("Date of Birth", ""),
        "prior_parliaments": parser.prior_parliaments,
        "education": parser.education,
        "employment_history": parser.employment_history,
        "committees": parser.committees,
        "portrait_relative_url": parser.portrait_relative_url,
    }


def member_id_from_profile_url(profile_url: str) -> str | None:
    query = parse_qs(urlparse(profile_url).query)
    values = query.get("mp", [])
    return values[0] if len(values) == 1 and values[0].isdigit() else None


def portrait_url_for(member_id: str, *, base_url: str) -> str:
    """The one deterministic, live-confirmed portrait path Parliament serves for a member id --
    observed identically on both the roster thumbnail and the individual profile page's own
    `<img>` tag, not a guessed pattern."""
    return urljoin(base_url, f"cspics/mps/{member_id}.jpg")


def enrichment_targets_from_occupancy_rows(
    rows: list[dict[str, Any]],
) -> tuple[tuple[str, str], ...]:
    """Derive (member_id, profile_url) pairs from a previously published release's occupancy
    raw_records -- the input to this run's profile/portrait acquisition plan. Reading a
    disk-local previous release (not a live re-fetch) is what keeps
    `GhParliamentConnector.acquisition_requests()` a pure, network-free, testable function; see
    `crawler.py`'s `prepare_for_run`.
    """
    targets: dict[str, str] = {}
    for row in rows:
        if row.get("record_type") != "occupancy":
            continue
        payload = row.get("payload") or {}
        member_id = payload.get("member_id")
        profile_url = payload.get("profile_url")
        if isinstance(member_id, str) and isinstance(profile_url, str):
            targets[member_id] = profile_url
    return tuple(sorted(targets.items(), key=lambda item: int(item[0])))
