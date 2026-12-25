"""EURES query partitioning: split planning and coverage checks."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.scrapers import eures
from ats_scrapers.scrapers.eures import EuresScraper, _plan_split, _Reread, _rereads

_API = re.compile(r"^https://europa\.eu/eures/api/jv-searchengine/public/jv-search/search")
_ISCO = "http://data.europa.eu/esco/isco/C"


@pytest.fixture(autouse=True)
def _partial_crawls_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """These crawls leave vacancies out on purpose; the read share check
    has its own tests."""
    monkeypatch.setattr(eures, "MIN_READ_SHARE", 0)


def _entries(counts: dict[str, int]) -> dict:
    return {"facetEntriesList": [{"code": c, "count": n} for c, n in counts.items()]}


def _locations(tree: dict[str, tuple[int, dict[str, int]]]) -> dict:
    return {
        "facetEntriesList": [
            {
                "code": country,
                "count": count,
                "childrenList": [{"code": r, "count": n} for r, n in regions.items()],
            }
            for country, (count, regions) in tree.items()
        ]
    }


# --- planning ----------------------------------------------------------------


def test_unlocated_slice_splits_by_country_including_unlocated_bucket() -> None:
    facets = {
        "POSITION_LOCATION": _locations({
            "de": (60_000, {"de1": 60_000}),
            "fr": (40_000, {"fr10": 40_000}),
            "NS": (500, {}),
        }),
        "POSITION_OFFERING": _entries({"directhire": 90_000, "NS": 10_500}),
    }

    split = _plan_split(facets, {}, 100_500)

    assert split is not None
    assert split.dimension.name == "location"
    assert [(c.values, c.count) for c in split.children] == [
        (("de",), 60_000), (("fr",), 40_000), (("NS",), 500),
    ]


def test_country_splits_into_its_regions_and_region_does_not_split_again() -> None:
    facets = {
        "POSITION_LOCATION": _locations({
            "de": (30_000, {"de1": 12_000, "de2": 15_000, "de-NS": 3_000}),
            "fr": (9_000, {"fr10": 9_000}),
        }),
    }

    split = _plan_split(facets, {"locationCodes": ["de"]}, 30_000)
    assert split is not None
    assert [c.values[0] for c in split.children] == ["de1", "de2", "de-NS"]

    below = _plan_split(facets, {"locationCodes": ["de1"]}, 12_000)
    assert below is not None
    assert below.dimension.name == "occupation"


def test_prefers_the_split_that_leaves_least_above_the_cap() -> None:
    facets = {
        # 20k left above the cap.
        "POSITION_OFFERING": _entries({"directhire": 30_000, "temporary": 10_000}),
        # 2k left above the cap.
        "REQUIRED_EXPERIENCE": _entries(
            {"NS": 12_000, "none_required": 9_000, "up_to_1_year": 9_000,
             "between_1_and_2_years": 10_000}
        ),
    }

    split = _plan_split(facets, {"locationCodes": ["de1"]}, 40_000)

    assert split is not None
    assert split.dimension.name == "experience"


def test_duplicates_of_a_multi_valued_facet_count_against_it() -> None:
    facets = {
        # Every child fits, but the schedules repeat 25k vacancies.
        "POSITION_SCHEDULE": _entries({"fulltime": 9_000, "parttime": 9_000,
                                        "flextime": 9_000, "NS": 8_000}),
        "POSITION_OFFERING": _entries({"directhire": 6_000, "temporary": 4_001}),
    }

    split = _plan_split(facets, {"locationCodes": ["de1"]}, 10_001)

    assert split is not None
    assert split.dimension.name == "contract"


def test_skips_facets_already_filtered_or_that_do_not_narrow_the_slice() -> None:
    facets = {
        "POSITION_OFFERING": _entries({"directhire": 15_000, "temporary": 15_000}),
        "EURES_FLAG": _entries({"WITHOUT": 30_000}),
        "NACE_CODE": _entries({"o": 30_000, "n": 2_000}),
        "POSITION_SCHEDULE": _entries({"fulltime": 20_000, "parttime": 10_000}),
    }
    base = {"locationCodes": ["de1"], "positionOfferingCodes": ["directhire"]}

    split = _plan_split(facets, base, 30_000)

    assert split is not None
    assert split.dimension.name == "schedule"


def test_prefers_a_facet_whose_counts_reach_the_parent_total() -> None:
    facets = {
        # Sums to 18k of 20k: 2k vacancies would fall outside.
        "POSITION_OFFERING": _entries({"directhire": 9_000, "temporary": 9_000}),
        "POSITION_SCHEDULE": _entries({"fulltime": 14_000, "NS": 6_000}),
    }

    split = _plan_split(facets, {"locationCodes": ["de1"]}, 20_000)

    assert split is not None
    assert split.dimension.name == "schedule"


def test_education_groups_map_to_the_levels_the_filter_accepts() -> None:
    facets = {
        "EDUCATION_AND_QUALIFICATION_LEVEL": _entries(
            {"bachelor": 8_000, "basic": 7_000, "NS": 9_000}
        ),
    }

    split = _plan_split(facets, {"locationCodes": ["be2"]}, 24_000)

    assert split is not None
    assert split.dimension.field == "educationAndQualificationLevelCodes"
    assert [c.values for c in split.children] == [
        ("isced_6", "eqf_6"),
        ("isced_0", "isced_1", "isced_2", "eqf_1", "eqf_2", "eqf_3"),
        ("NS",),
    ]


def test_language_split_adds_one_child_for_languages_the_facet_omits() -> None:
    facets = {
        "LANGUAGE_SKILLS": _entries({"nl": 7_000, "NS": 5_000, "en": 11, "de": 0}),
    }

    split = _plan_split(facets, {"locationCodes": ["nl36"]}, 12_000)

    assert split is not None
    assert split.dimension.field == "requiredLanguages"
    listed, unlisted = split.children[:3], split.children[3]
    assert [c.values for c in listed] == [
        ({"isoCode": "nl", "level": "C2"},),
        ({"isoCode": "NS", "level": "C2"},),
        ({"isoCode": "en", "level": "C2"},),
    ]
    codes = {v["isoCode"] for v in unlisted.values}
    assert {"ru", "lb", "uk"} <= codes
    assert not codes & {"nl", "en", "de", "NS"}
    assert unlisted.count is None


def test_one_listed_language_and_the_unlisted_rest_still_split_the_slice() -> None:
    # 3,000 of the 12,000 require only languages the facet does not list.
    facets = {"LANGUAGE_SKILLS": _entries({"nl": 9_000, "de": 0})}

    split = _plan_split(facets, {"locationCodes": ["nl36"]}, 12_000)

    assert split is not None
    assert split.dimension.field == "requiredLanguages"
    assert len(split.children) == 2


def test_no_unlisted_language_child_when_the_facet_lists_every_code() -> None:
    every = dict.fromkeys(eures._ISO_639_1, 400)
    facets = {"LANGUAGE_SKILLS": _entries({**every, "nl": 9_000, "NS": 3_000})}

    split = _plan_split(facets, {"locationCodes": ["nl36"]}, 12_000)

    assert split is not None
    assert split.dimension.field == "requiredLanguages"
    # An empty child would send no language filter and repeat its parent.
    assert all(child.values for child in split.children)


def test_falls_back_to_the_isco_tree_down_to_unit_groups() -> None:
    split = _plan_split({}, {"locationCodes": ["nl36"]}, 12_000)
    assert split is not None
    assert split.dimension.field == "occupationUris"
    assert [c.values[0] for c in split.children] == [f"{_ISCO}{d}" for d in range(10)]
    assert all(c.count is None for c in split.children)

    deeper = _plan_split({}, {"occupationUris": [f"{_ISCO}25"]}, 12_000)
    assert deeper is not None
    assert [c.values[0] for c in deeper.children][:2] == [f"{_ISCO}250", f"{_ISCO}251"]

    assert _plan_split({}, {"occupationUris": [f"{_ISCO}2512"]}, 12_000) is None


def _rows(*rows: tuple[str, int]) -> list[dict]:
    return [{"id": i, "lastModificationDate": stamp} for i, stamp in rows]


def test_a_short_tied_run_around_a_repeat_is_read_in_one_window() -> None:
    # Positions 47-49 and 50-51 share a timestamp; t3 came back on both pages.
    page_1 = _rows(*((f"p{i}", 100 - i) for i in range(47)),
                   ("t1", 5), ("t2", 5), ("t3", 5))
    page_2 = _rows(("t3", 5), ("t4", 5),
                   *((f"q{i}", 4 - i) for i in range(48)))

    # Page 2 of 33 results holds positions 33-65: the run with 14 positions
    # of room on each side.
    assert _rereads({1: page_1, 2: page_2}) == [
        _Reread(page=2, size=33, stamp=5, rows=5, first=47, last=51),
    ]


def test_a_tied_run_longer_than_a_page_gets_its_pages_read_again() -> None:
    page_1 = _rows(*((f"p{i}", 100 - i) for i in range(20)),
                   *((f"t{i}", 5) for i in range(30)))
    page_2 = _rows(("t29", 5), *((f"u{i}", 5) for i in range(30)),
                   *((f"q{i}", 4 - i) for i in range(19)))
    page_3 = _rows(*((f"r{i}", 1) for i in range(50)))

    assert _rereads({1: page_1, 2: page_2, 3: page_3}) == [_Reread(1), _Reread(2)]


def test_nothing_is_read_again_without_a_repeat() -> None:
    page_1 = _rows(*((f"p{i}", 5) for i in range(50)))
    page_2 = _rows(*((f"q{i}", 5) for i in range(10)))

    assert _rereads({1: page_1, 2: page_2}) == []


def test_a_repeat_around_other_timestamps_is_an_arrival_not_a_tie() -> None:
    # p47 moved down two places after page 1 was read: nothing was skipped.
    page_1 = _rows(*((f"p{i}", 100 - i) for i in range(50)))
    page_2 = _rows(("p48", 52), ("p49", 51), ("p47", 53),
                   *((f"q{i}", 40 - i) for i in range(47)))

    assert _rereads({1: page_1, 2: page_2}) == []


def test_a_window_holds_its_run_only_with_room_on_both_sides() -> None:
    reread = _Reread(page=2, size=4, stamp=5, rows=2, first=5, last=6)

    assert reread.holds_run(_rows(("e", 16), ("x", 5), ("y", 5), ("f", 3)))
    # Shifted by arrivals: y fell out of the window.
    assert not reread.holds_run(_rows(("c", 18), ("d", 17), ("e", 16), ("x", 5)))
    # The run may go on past the window's last row.
    assert not reread.holds_run(_rows(("d", 17), ("e", 16), ("x", 5), ("y", 5)))


# --- end to end against a fake portal ------------------------------------------


@dataclass
class _Vacancy:
    id: str
    country: str
    region: str
    contract: str = "directhire"
    schedules: tuple[str, ...] = ("fulltime",)
    occupations: tuple[str, ...] = ()
    languages: tuple[str, ...] = ("NS",)
    modified: int = 0


_FILTERS = {
    "locationCodes": lambda v, codes: v.country in codes or v.region in codes,
    "positionOfferingCodes": lambda v, codes: v.contract in codes,
    "positionScheduleCodes": lambda v, codes: bool(set(v.schedules) & set(codes)),
    "requiredLanguages": lambda v, langs: bool(
        set(v.languages) & {lang["isoCode"] for lang in langs}
    ),
    "occupationUris": lambda v, uris: any(
        o.startswith(u.removeprefix(_ISCO)) for o in v.occupations for u in uris
    ),
}
# Like the portal, the language facet lists a fixed set of languages.
_FACET_LANGUAGES = ("de", "en", "nl", "NS")


@dataclass
class _FakePortal:
    """In-memory search API with the portal's semantics: values of one
    filter are ORed, filters are ANDed, each facet ignores its own filter,
    and a page ending past ``max_results`` is rejected. With
    ``shuffle_ties``, vacancies sharing ``modified`` swap order on every
    other read of a page number. ``failing_unions`` names a filter whose
    multi-value queries fail."""

    vacancies: list[_Vacancy]
    max_results: int
    rejected: set[str] = field(default_factory=set)
    shuffle_ties: bool = False
    failing_unions: str | None = None
    # Vacancies that arrive when the first custom-size window is read.
    arriving: list[_Vacancy] = field(default_factory=list)
    # Counted in ``numberRecords`` but never returned.
    phantoms: int = 0
    # Filter values whose queries fail with 503.
    unavailable: set[str] = field(default_factory=set)
    # Requests it returns true for fail with 503.
    failing: Callable[[dict], bool] | None = None
    # Requests it returns true for are refused with 400.
    refusing: Callable[[dict], bool] | None = None
    # Runs once, right after the first page 1 is served.
    after_first_page: Callable[[], None] | None = None
    bodies: list[dict] = field(default_factory=list)
    reads: dict[int, int] = field(default_factory=dict)

    def _matching(self, body: dict, skip: str | None = None) -> list[_Vacancy]:
        out = []
        for v in self.vacancies:
            if all(
                not body.get(key) or match(v, body[key])
                for key, match in _FILTERS.items()
                if key != skip
            ):
                out.append(v)
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read())
        self.bodies.append(body)
        if body["page"] * body["resultsPerPage"] > self.max_results or any(
            value in self.rejected for values in body.values()
            if isinstance(values, list) for value in values if isinstance(value, str)
        ):
            return httpx.Response(400, json={"error": "bad request"})
        if self.failing_unions and len(body.get(self.failing_unions) or []) > 1:
            return httpx.Response(400, json={"error": "bad request"})
        if any(body.get("locationCodes") == [v] for v in self.unavailable):
            return httpx.Response(503, text="unavailable")
        if self.failing is not None and self.failing(body):
            return httpx.Response(503, text="unavailable")
        if self.refusing is not None and self.refusing(body):
            return httpx.Response(400, json={"error": "bad request"})
        if self.arriving and body["resultsPerPage"] != eures.PAGE_SIZE:
            self.vacancies.extend(self.arriving)
            self.arriving = []
        hits = sorted(self._matching(body), key=lambda v: -v.modified)
        number = body["page"]
        self.reads[number] = self.reads.get(number, 0) + 1
        if self.shuffle_ties and (number + self.reads[number]) % 2:
            position = {v.id: i for i, v in enumerate(hits)}
            hits.sort(key=lambda v: (-v.modified, -position[v.id]))
        size = body["resultsPerPage"]
        page = hits[(number - 1) * size: number * size]

        def counts(key: str, values, listed=None) -> dict:
            out: dict[str, int] = dict.fromkeys(listed or (), 0)
            for v in self._matching(body, skip=key):
                for value in values(v):
                    if listed is None or value in listed:
                        out[value] = out.get(value, 0) + 1
            return _entries(out)

        located = self._matching(body, skip="locationCodes")
        tree: dict[str, tuple[int, dict[str, int]]] = {}
        for v in located:
            count, regions = tree.get(v.country, (0, {}))
            regions[v.region] = regions.get(v.region, 0) + 1
            tree[v.country] = (count + 1, regions)
        response = httpx.Response(200, json={
            "numberRecords": len(hits) + self.phantoms,
            "jvs": [
                {
                    "id": v.id,
                    "title": f"Job {v.id}",
                    "locationMap": {},
                    "lastModificationDate": v.modified,
                }
                for v in page
            ],
            "facets": {
                "POSITION_LOCATION": _locations(tree),
                "POSITION_OFFERING": counts(
                    "positionOfferingCodes", lambda v: [v.contract],
                ),
                "POSITION_SCHEDULE": counts(
                    "positionScheduleCodes", lambda v: v.schedules,
                ),
                "LANGUAGE_SKILLS": counts(
                    "requiredLanguages", lambda v: v.languages, _FACET_LANGUAGES,
                ),
            },
        })
        if number == 1 and self.after_first_page is not None:
            changed, self.after_first_page = self.after_first_page, None
            changed()
        return response


@pytest.fixture
def small_pages(monkeypatch):
    """Cap every query at 4 results (2 per page, 2 pages)."""
    monkeypatch.setattr(eures, "PAGE_SIZE", 2)
    monkeypatch.setattr(eures, "PAGE_LIMIT", 2)
    monkeypatch.setattr(eures, "PAGINATION_CAP", 4)


def _serve(httpx_mock, portal: _FakePortal) -> None:
    httpx_mock.add_callback(portal, method="POST", url=_API, is_reusable=True)


def _ids(jobs) -> set[str]:
    return {j.ats_id for j in jobs}


def test_collects_every_vacancy_through_nested_splits(
    httpx_mock, small_pages, caplog,
) -> None:
    vacancies = [
        _Vacancy("ns1", "NS", "NS"),
        *(_Vacancy(f"fr{i}", "fr", "fr10") for i in range(3)),
        # 14 vacancies in one region: contract, then occupation narrow
        # them below the cap.
        *(
            _Vacancy(
                f"de{i}", "de", "de1",
                contract=("directhire", "temporary")[i % 2],
                schedules=(("fulltime",), ("parttime", "fulltime"))[i % 3 == 0],
                occupations=(f"{2 + i % 4}{i % 3}11",),
            )
            for i in range(14)
        ),
        *(_Vacancy(f"dx{i}", "de", "de-NS") for i in range(2)),
    ]
    portal = _FakePortal(vacancies, max_results=4)
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(b["occupationUris"] for b in portal.bodies)
    # Each split was checked with one query ORing all of its children,
    # which only needs the count.
    unions = [b for b in portal.bodies if len(b["locationCodes"]) > 1]
    assert unions
    assert all(b["resultsPerPage"] == 1 for b in unions)


@pytest.fixture
def six_per_page(monkeypatch):
    monkeypatch.setattr(eures, "PAGE_SIZE", 6)
    monkeypatch.setattr(eures, "PAGE_LIMIT", 3)
    monkeypatch.setattr(eures, "PAGINATION_CAP", 18)


def _tied_slice() -> list[_Vacancy]:
    # x and y share a timestamp across the page 2|3 boundary (positions
    # 11, 12); the regular pages return y twice and skip x.
    stamps = (*((f"p{i}", 30 - i) for i in range(11)),
              ("x", 5), ("y", 5), ("f", 3), ("g", 2), ("h", 1))
    return [_Vacancy(v, "mt", "mt001", modified=stamp) for v, stamp in stamps]


def test_tied_vacancies_skipped_between_pages_are_read_in_one_window(
    httpx_mock, six_per_page,
) -> None:
    portal = _FakePortal(_tied_slice(), max_results=18, shuffle_ties=True)
    _serve(httpx_mock, portal)

    jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in _tied_slice()}
    # Positions 10-14: the run with room on each side.
    assert any(b["resultsPerPage"] == 5 and b["page"] == 3 for b in portal.bodies)


def test_a_window_that_misses_a_shifted_run_falls_back_to_the_pages(
    httpx_mock, six_per_page, caplog,
) -> None:
    arriving = [
        _Vacancy(v, "mt", "mt001", modified=stamp)
        for v, stamp in (("n1", 99), ("n2", 98), ("n3", 97))
    ]
    portal = _FakePortal(
        _tied_slice(), max_results=18, shuffle_ties=True, arriving=arriving,
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) >= {v.id for v in _tied_slice()}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_slice_still_short_after_rereads_is_a_warning(
    httpx_mock, six_per_page, caplog,
) -> None:
    portal = _FakePortal(_tied_slice()[:8], max_results=18, phantoms=1)
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        EuresScraper("eures").fetch()

    assert any(
        r.levelno == logging.WARNING
        and "slice (all) returned 8 of 9 vacancies" in r.getMessage()
        for r in caplog.records
    )


def test_language_split_reaches_vacancies_in_languages_the_facet_omits(
    httpx_mock, small_pages, caplog,
) -> None:
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        *(_Vacancy(f"n{i}", "nl", "nl36", languages=("nl",)) for i in range(4)),
        *(_Vacancy(f"x{i}", "nl", "nl36") for i in range(3)),
        _Vacancy("ru", "nl", "nl36", languages=("ru",)),
        _Vacancy("lb", "nl", "nl36", languages=("lb", "de")),
    ]
    portal = _FakePortal(vacancies, max_results=4)
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not any(b["occupationUris"] for b in portal.bodies)


def test_vacancies_outside_every_occupation_are_reported_and_read_from_the_slice(
    httpx_mock, small_pages, caplog,
) -> None:
    unclassified = [_Vacancy(f"c{i}", "nl", "nl36") for i in range(2)]
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        _Vacancy("n0", "nl", "nl11"),
        *(_Vacancy(f"a{i}", "nl", "nl36", occupations=("2512",)) for i in range(2)),
        # Second page of the nl36 slice, so only the slice itself returns them.
        *unclassified,
        _Vacancy("a2", "nl", "nl36", occupations=("2512",)),
        *(_Vacancy(f"b{i}", "nl", "nl36", occupations=("5223",)) for i in range(3)),
    ]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4))

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert any(
        "split of locationCodes=nl36 by occupation covers 6 of 8" in r.getMessage()
        and "2 fall outside it" in r.getMessage()
        for r in caplog.records
    )


def test_slice_is_read_when_the_occupation_coverage_check_fails(
    httpx_mock, small_pages, caplog,
) -> None:
    unclassified = [_Vacancy(f"c{i}", "nl", "nl36") for i in range(2)]
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        _Vacancy("n0", "nl", "nl11"),
        *(_Vacancy(f"a{i}", "nl", "nl36", occupations=("2512",)) for i in range(2)),
        # Second page of the nl36 slice, so only the slice itself returns them.
        *unclassified,
        _Vacancy("a2", "nl", "nl36", occupations=("2512",)),
        *(_Vacancy(f"b{i}", "nl", "nl36", occupations=("5223",)) for i in range(3)),
    ]
    portal = _FakePortal(vacancies, max_results=4, failing_unions="occupationUris")
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert any(
        "could not check the split of locationCodes=nl36 by occupation"
        in r.getMessage()
        for r in caplog.records
    )


def test_slices_reading_pages_at_once_are_bounded(
    httpx_mock, small_pages, monkeypatch,
) -> None:
    monkeypatch.setattr(eures, "MAX_ACTIVE_SLICES", 2, raising=False)
    vacancies = [
        _Vacancy(f"{c}{i}", c, f"{c}1") for c in ("at", "be", "cz", "dk", "ee", "fi")
        for i in range(4)
    ]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4))
    active = {"now": 0, "peak": 0}
    read_pages = EuresScraper._fan_out_pages

    async def counted(self, *args, **kwargs):
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        try:
            await read_pages(self, *args, **kwargs)
        finally:
            active["now"] -= 1

    monkeypatch.setattr(EuresScraper, "_fan_out_pages", counted)

    jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert active["peak"] == 2


def test_warns_when_a_slice_cannot_be_split_below_the_cap(
    httpx_mock, small_pages, caplog,
) -> None:
    vacancies = [_Vacancy(f"x{i}", "mt", "mt001", occupations=("9112",)) for i in range(6)]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4))

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert len(jobs) == 4
    assert any(
        "holds 6 vacancies and cannot be split further; 2 beyond the first 4"
        in r.getMessage()
        for r in caplog.records
    )


def test_a_slice_the_api_keeps_refusing_fails_the_crawl_and_is_named(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(3)),
        *(_Vacancy(f"e{i}", "de", "de2") for i in range(3)),
    ]
    portal = _FakePortal(vacancies, max_results=4, rejected={"de2"})
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING), pytest.raises(
        ScraperError, match=r"could not read 1 of its slices in 2 more rounds: locationCodes=de2$",
    ):
        EuresScraper("eures").fetch()

    # Once in the crawl, twice after it.
    assert sum(b["locationCodes"] == ["de2"] for b in portal.bodies) == 3
    assert _not_read_whole(caplog) == [
        "EURES slice locationCodes=de2 was not read whole",
    ]


def test_vacancies_modified_after_planning_are_read_from_a_fresh_page_one(
    httpx_mock, monkeypatch, caplog,
) -> None:
    monkeypatch.setattr(eures, "PAGE_SIZE", 2)
    monkeypatch.setattr(eures, "PAGE_LIMIT", 3)
    monkeypatch.setattr(eures, "PAGINATION_CAP", 6)
    stamps = (("a", 9), ("b", 8), ("c", 7), ("d", 6), ("e", 5), ("f", 4))
    vacancies = [_Vacancy(v, "mt", "mt001", modified=s) for v, s in stamps]

    def modify() -> None:
        # c and d move to the top, onto the page 1 read while planning.
        vacancies[2].modified, vacancies[3].modified = 11, 10

    _serve(httpx_mock, _FakePortal(vacancies, max_results=6, after_first_page=modify))

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {"a", "b", "c", "d", "e", "f"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_slice_that_grew_past_the_cap_after_planning_is_split(
    httpx_mock, small_pages,
) -> None:
    vacancies = [
        *(_Vacancy(f"a{i}", "at", "at1") for i in range(3)),
        _Vacancy("b0", "be", "be1"),
    ]

    def grow() -> None:
        vacancies.extend(_Vacancy(f"b{i}", "be", "be1") for i in (1, 2))

    _serve(httpx_mock, _FakePortal(vacancies, max_results=4, after_first_page=grow))

    jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {"a0", "a1", "a2", "b0", "b1", "b2"}


def test_a_failed_slice_is_named_with_its_announced_count(
    httpx_mock, small_pages, caplog,
) -> None:
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(3)),
        *(_Vacancy(f"e{i}", "de", "de2") for i in range(3)),
    ]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4, unavailable={"de2"}))

    with caplog.at_level(logging.WARNING), pytest.raises(ScraperError, match="could not read 1 of its slices"):
        EuresScraper("eures").fetch()

    assert any(
        "location subtask failed" in r.getMessage()
        and "locationCodes=de2 (3 announced)" in r.getMessage()
        for r in caplog.records
    )


# --- reads that failed ---------------------------------------------------------


@pytest.fixture
def one_attempt(monkeypatch):
    """A request that fails is not sent again by the fetch layer."""
    monkeypatch.setattr(eures.fetch_mod, "DEFAULT_RETRIES", 1)


def _first(times: int, matches: Callable[[dict], bool]) -> Callable[[dict], bool]:
    """True for the first ``times`` requests that ``matches`` accepts."""
    left = [times]

    def failing(body: dict) -> bool:
        if not matches(body) or not left[0]:
            return False
        left[0] -= 1
        return True

    return failing


def _not_read_whole(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if "was not read whole" in r.getMessage()
    ]


def test_a_page_that_failed_is_read_again_within_its_slice(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [_Vacancy(f"m{i}", "mt", "mt001") for i in range(4)]
    portal = _FakePortal(
        vacancies, max_results=4, failing=_first(1, lambda b: b["page"] == 2),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert [b["page"] for b in portal.bodies] == [1, 1, 2, 2]
    assert not _not_read_whole(caplog)


def test_a_page_the_cdn_drops_goes_out_again_at_once_through_the_next_route(
    httpx_mock, small_pages, monkeypatch,
) -> None:
    vacancies = [_Vacancy(f"m{i}", "mt", "mt001") for i in range(4)]
    portal = _FakePortal(vacancies, max_results=4)
    scraper = EuresScraper("eures", proxy="http://a.test:1")
    scraper.retry_routes = ["http://b.test:1"]
    fetchers = []
    make = scraper.make_fetcher

    def keep(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", keep)
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetchers[-1].proxy)
        if len(sent) == 1:
            return httpx.Response(307, text="<html>Network Error</html>")
        return portal(request)

    httpx_mock.add_callback(answer, method="POST", url=_API, is_reusable=True)
    waits: list[float] = []
    sleep = eures.asyncio.sleep

    async def waited(seconds: float) -> None:
        waits.append(seconds)
        await sleep(0)

    monkeypatch.setattr(eures.asyncio, "sleep", waited)

    jobs = scraper.fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    # The later pages stay on the route that answered.
    assert len(sent) > 2
    assert sent == ["http://a.test:1"] + ["http://b.test:1"] * (len(sent) - 1)
    assert waits == []


def test_the_opening_query_gets_another_chance_after_the_cdn_drops_every_try(
    httpx_mock, small_pages, monkeypatch,
) -> None:
    vacancies = [_Vacancy(f"m{i}", "mt", "mt001") for i in range(4)]
    portal = _FakePortal(vacancies, max_results=4)
    dropped = [eures.fetch_mod.DEFAULT_RETRIES]

    def answer(request: httpx.Request) -> httpx.Response:
        if dropped[0]:
            dropped[0] -= 1
            return httpx.Response(307, text="<html>Network Error</html>")
        return portal(request)

    httpx_mock.add_callback(answer, method="POST", url=_API, is_reusable=True)
    waits: list[float] = []
    sleep = eures.asyncio.sleep

    async def waited(seconds: float) -> None:
        waits.append(seconds)
        await sleep(0)

    monkeypatch.setattr(eures.asyncio, "sleep", waited)

    assert _ids(EuresScraper("eures").fetch()) == {v.id for v in vacancies}
    assert waits[-1] == eures.fetch_mod.DEFAULT_MAX_RETRY_DELAY


def test_an_opening_query_the_cdn_keeps_dropping_still_fails_the_crawl(
    httpx_mock, small_pages, one_attempt, monkeypatch,
) -> None:
    sent: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.read()))
        return httpx.Response(307, text="<html>Network Error</html>")

    httpx_mock.add_callback(answer, method="POST", url=_API, is_reusable=True)
    sleep = eures.asyncio.sleep

    async def waited(seconds: float) -> None:
        await sleep(0)

    monkeypatch.setattr(eures.asyncio, "sleep", waited)

    with pytest.raises(ScraperError, match="307"):
        EuresScraper("eures").fetch()
    assert len(sent) == 2


def test_a_slice_whose_page_keeps_failing_is_read_again_after_the_crawl(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(4)),
    ]
    portal = _FakePortal(
        vacancies, max_results=4,
        failing=_first(2, lambda b: b["locationCodes"] == ["de"] and b["page"] == 2),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    # Planned, read, then read once more from its first page.
    germany = [b["page"] for b in portal.bodies if b["locationCodes"] == ["de"]]
    assert germany == [1, 1, 2, 2, 1, 1, 2]
    assert not _not_read_whole(caplog)


def test_a_slice_that_failed_at_once_is_read_after_the_crawl(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [
        *(_Vacancy(f"f{i}", "fr", "fr10") for i in range(3)),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(3)),
    ]
    portal = _FakePortal(
        vacancies, max_results=4,
        failing=_first(1, lambda b: b["locationCodes"] == ["de"]),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert any(
        "locationCodes=de (3 announced)" in r.getMessage() for r in caplog.records
    )
    assert not _not_read_whole(caplog)


def test_a_slice_lost_again_after_the_crawl_gets_one_more_reading(
    httpx_mock, small_pages, one_attempt, monkeypatch, caplog,
) -> None:
    vacancies = [
        *(_Vacancy(f"f{i}", "fr", "fr10") for i in range(3)),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(3)),
    ]
    portal = _FakePortal(
        vacancies, max_results=4,
        failing=_first(2, lambda b: b["locationCodes"] == ["de"]),
    )
    _serve(httpx_mock, portal)
    waits: list[float] = []
    sleep = eures.asyncio.sleep

    async def waited(seconds: float) -> None:
        waits.append(seconds)
        await sleep(0)

    monkeypatch.setattr(eures.fetch_mod, "DEFAULT_MAX_RETRY_DELAY", 30.0)
    monkeypatch.setattr(eures.asyncio, "sleep", waited)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert waits == [30.0]
    assert not _not_read_whole(caplog)


def test_a_slice_that_never_answers_fails_the_crawl_and_is_named(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(3)),
        *(_Vacancy(f"e{i}", "de", "de2") for i in range(3)),
    ]
    portal = _FakePortal(vacancies, max_results=4, unavailable={"de2"})
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING), pytest.raises(
        ScraperError, match=r"could not read 1 of its slices in 2 more rounds: locationCodes=de2$",
    ):
        EuresScraper("eures").fetch()

    # Once in the crawl, twice after it.
    assert sum(b["locationCodes"] == ["de2"] for b in portal.bodies) == 3
    assert _not_read_whole(caplog) == [
        "EURES slice locationCodes=de2 was not read whole",
    ]


def test_a_page_refused_within_the_cap_is_read_again(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [_Vacancy(f"m{i}", "mt", "mt001") for i in range(4)]
    portal = _FakePortal(
        vacancies, max_results=4, refusing=_first(1, lambda b: b["page"] == 2),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert [b["page"] for b in portal.bodies] == [1, 1, 2, 2]
    assert not _not_read_whole(caplog)


def test_a_refused_page_is_retried_before_it_counts_as_lost(httpx_mock, small_pages) -> None:
    vacancies = [_Vacancy(f"m{i}", "mt", "mt001") for i in range(4)]
    portal = _FakePortal(
        vacancies, max_results=4, refusing=_first(2, lambda b: b["page"] == 2),
    )
    _serve(httpx_mock, portal)

    jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert [b["page"] for b in portal.bodies] == [1, 1, 2, 2, 2]


def test_a_crawl_that_read_too_few_of_the_announced_vacancies_fails(
    httpx_mock, small_pages, monkeypatch,
) -> None:
    monkeypatch.setattr(eures, "MIN_READ_SHARE", 0.95)
    # One slice above the cap that no filter splits: no slice is lost, but
    # two vacancies are out of reach.
    vacancies = [_Vacancy(f"x{i}", "mt", "mt001", occupations=("9112",)) for i in range(6)]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4))

    with pytest.raises(ScraperError, match="read 4 of the 6 vacancies it announces"):
        EuresScraper("eures").fetch()


def test_a_whole_crawl_passes_the_read_share_check(httpx_mock, small_pages, monkeypatch) -> None:
    monkeypatch.setattr(eures, "MIN_READ_SHARE", 0.95)
    vacancies = [
        _Vacancy("f0", "fr", "fr10"),
        *(_Vacancy(f"d{i}", "de", "de1") for i in range(3)),
    ]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4))

    assert _ids(EuresScraper("eures").fetch()) == {v.id for v in vacancies}


def test_a_slice_read_past_its_cap_gets_its_first_pages_again(
    httpx_mock, small_pages, one_attempt, caplog,
) -> None:
    vacancies = [
        _Vacancy(f"x{i}", "mt", "mt001", occupations=("9112",), modified=9 - i)
        for i in range(6)
    ]
    unit_group = [f"{_ISCO}9112"]
    portal = _FakePortal(
        vacancies, max_results=4,
        failing=_first(
            2, lambda b: b["occupationUris"] == unit_group and b["page"] == 2,
        ),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {"x0", "x1", "x2", "x3"}
    slice_pages = [
        b["page"] for b in portal.bodies if b["occupationUris"] == unit_group
    ]
    # Its two failed readings of page 2, then pages 1 and 2 once more,
    # without planning the slice again.
    assert slice_pages == [1, 2, 2, 1, 2]
    assert sum("cannot be split further" in r.getMessage() for r in caplog.records) == 1
    assert not _not_read_whole(caplog)



def test_a_window_that_failed_is_read_in_the_next_round(
    httpx_mock, six_per_page, one_attempt, caplog,
) -> None:
    portal = _FakePortal(
        _tied_slice(), max_results=18, shuffle_ties=True,
        failing=_first(1, lambda b: b["resultsPerPage"] == 5),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in _tied_slice()}
    assert sum(b["resultsPerPage"] == 5 for b in portal.bodies) == 2
    assert not _not_read_whole(caplog)


def test_a_slice_whose_window_keeps_failing_is_read_again_after_the_crawl(
    httpx_mock, six_per_page, one_attempt, caplog,
) -> None:
    portal = _FakePortal(
        _tied_slice(), max_results=18, shuffle_ties=True,
        failing=_first(eures._REREAD_ROUNDS, lambda b: b["resultsPerPage"] == 5),
    )
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.INFO, logger=eures.log.name):
        jobs = EuresScraper("eures").fetch()

    assert _ids(jobs) == {v.id for v in _tied_slice()}
    assert any("reads 1 slices again" in r.getMessage() for r in caplog.records)
    assert not _not_read_whole(caplog)


# --- changes since a time -------------------------------------------------------


def _at(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def test_changes_are_read_until_a_page_reaches_an_older_vacancy(httpx_mock, small_pages) -> None:
    vacancies = [_Vacancy(f"v{i}", "fr", "fr10", modified=i * 1000) for i in range(1, 7)]
    portal = _FakePortal(vacancies, max_results=4)
    _serve(httpx_mock, portal)

    scraper = EuresScraper("eures", changed_since=_at(5000))
    jobs = scraper.fetch()

    assert _ids(jobs) == {"v6", "v5"}
    assert max(b["page"] for b in portal.bodies) == 2
    assert scraper.changes_complete


def test_tied_changes_skipped_between_pages_are_read_in_one_window(
    httpx_mock, six_per_page,
) -> None:
    portal = _FakePortal(_tied_slice(), max_results=18, shuffle_ties=True)
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(5))

    jobs = scraper.fetch()

    assert {"x", "y"} <= _ids(jobs)
    assert not _ids(jobs) & {"f", "g", "h"}
    assert any(b["resultsPerPage"] == 5 and b["page"] == 3 for b in portal.bodies)
    assert scraper.changes_complete


def test_changed_since_needs_a_time_zone() -> None:
    with pytest.raises(ValueError, match="time zone"):
        EuresScraper("eures", changed_since=datetime(2026, 12, 11, 12))


def test_a_slice_with_changes_past_its_deep_page_is_split_first(
    httpx_mock, monkeypatch, caplog,
) -> None:
    monkeypatch.setattr(eures, "PAGE_SIZE", 2)
    monkeypatch.setattr(eures, "PAGE_LIMIT", 4)
    monkeypatch.setattr(eures, "PAGINATION_CAP", 8)
    monkeypatch.setattr(eures, "_CHANGED_PAGES_IN_A_ROW", 2)
    vacancies = [
        _Vacancy(f"{country}{i}", country, f"{country}1", modified=1000 * (10 * n + i))
        for n, country in enumerate(("de", "fr", "nl"), start=1)
        for i in range(3)
    ]
    portal = _FakePortal(vacancies, max_results=8)
    _serve(httpx_mock, portal)

    with caplog.at_level(logging.WARNING):
        jobs = EuresScraper("eures", changed_since=_at(0)).fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # Pages 3 and 4 were not read: page 2 asked for the split.
    assert [b["page"] for b in portal.bodies if not b["locationCodes"]] == [1, 2]


def test_a_slice_whose_changes_fail_fails_the_read(httpx_mock, small_pages, one_attempt) -> None:
    vacancies = [
        _Vacancy(f"{country}{i}", country, f"{country}1", modified=1000 * (10 * n + i))
        for n, country in enumerate(("de", "fr"), start=1)
        for i in range(3)
    ]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4, unavailable={"de"}))

    with pytest.raises(ScraperError, match="without 1 of its 2 slices"):
        EuresScraper("eures", changed_since=_at(0)).fetch()


def test_changes_past_the_cap_of_a_slice_that_cannot_split_are_reported(
    httpx_mock, small_pages, caplog,
) -> None:
    vacancies = [_Vacancy(f"v{i}", "fr", "fr10", modified=1000 * (i + 1)) for i in range(6)]
    _serve(httpx_mock, _FakePortal(vacancies, max_results=4))
    scraper = EuresScraper("eures", changed_since=_at(0))

    with caplog.at_level(logging.WARNING):
        jobs = scraper.fetch()

    assert _ids(jobs) == {"v5", "v4", "v3", "v2"}
    assert scraper.changes_complete is False
    assert any("the others are not read" in r.getMessage() for r in caplog.records)


def test_changes_past_a_regions_cap_are_read_by_a_checked_facet(
    httpx_mock, small_pages,
) -> None:
    vacancies = [
        _Vacancy(f"v{i}", "de", "de7", contract="directhire" if i % 2 else "temporary",
                 modified=i * 1000)
        for i in range(1, 8)
    ]
    portal = _FakePortal(vacancies, max_results=4)
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(2000))

    jobs = scraper.fetch()

    assert _ids(jobs) == {f"v{i}" for i in range(2, 8)}
    assert len(jobs) == 6
    assert scraper.changes_complete
    assert any(len(b["positionOfferingCodes"]) == 2 and b["resultsPerPage"] == 1
               for b in portal.bodies)
    assert all(b["page"] * b["resultsPerPage"] <= 4 for b in portal.bodies)


@pytest.mark.parametrize("missing", [False, True])
def test_a_region_with_one_sector_can_split_by_occupation_only_if_all_are_covered(
    httpx_mock, small_pages, missing,
) -> None:
    vacancies = [
        _Vacancy(f"v{i}", "de", "dea", modified=i * 1000,
                 occupations=() if missing and i == 1 else ("71",) if i % 2 else ("31",))
        for i in range(1, 7)
    ]
    portal = _FakePortal(vacancies, max_results=4)
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(0))

    jobs = scraper.fetch()

    assert scraper.changes_complete == (not missing)
    assert _ids(jobs) == {f"v{i}" for i in range(3 if missing else 1, 7)}
    assert any(len(b["occupationUris"]) == 10 for b in portal.bodies)


@pytest.mark.parametrize("refused", [True, False])
def test_changes_keep_the_checkpoint_when_a_facet_cannot_prove_coverage(
    httpx_mock, small_pages, one_attempt, refused,
) -> None:
    # Six schedule entries for six vacancies, but v0 is counted twice and
    # v5 has no schedule. The union query is the only way to see the gap.
    schedules = [("fulltime", "parttime"), ("fulltime",), ("fulltime",),
                 ("parttime",), ("parttime",), ()]
    portal = _FakePortal(
        [_Vacancy(f"v{i}", "de", "de7", schedules=values, modified=(i + 1) * 1000)
         for i, values in enumerate(schedules)],
        max_results=4,
        failing_unions="positionScheduleCodes" if refused else None,
    )
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(0))

    assert _ids(scraper.fetch()) == {"v5", "v4", "v3", "v2"}
    assert not scraper.changes_complete
    assert any(len(b["positionScheduleCodes"]) == 2 for b in portal.bodies)
    assert not any(len(b["positionScheduleCodes"]) == 1 for b in portal.bodies)


def test_a_large_tied_batch_is_read_with_different_page_boundaries(
    httpx_mock, six_per_page,
) -> None:
    vacancies = [_Vacancy(f"v{i}", "lu", "lu0", modified=5000) for i in range(10)]
    portal = _FakePortal(vacancies, max_results=18, shuffle_ties=True)
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(5000))

    jobs = scraper.fetch()

    assert _ids(jobs) == {v.id for v in vacancies}
    assert len(jobs) == len(vacancies)
    assert scraper.changes_complete
    assert any(b["resultsPerPage"] < 6 for b in portal.bodies)


def test_an_unresolved_tie_keeps_the_checkpoint(httpx_mock, six_per_page) -> None:
    vacancies = [_Vacancy(f"v{i % 9}", "lu", "lu0", modified=5000) for i in range(10)]
    portal = _FakePortal(vacancies, max_results=18)
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(5000))

    assert len(scraper.fetch()) == 9
    assert not scraper.changes_complete
    assert sum(b["page"] == 1 and b["resultsPerPage"] == 6
               for b in portal.bodies) == 1 + eures._LOST_ROUNDS


def test_a_tied_batch_that_moves_gets_fresh_positions_without_duplicate_jobs(
    httpx_mock, six_per_page,
) -> None:
    vacancies = [_Vacancy(f"v{i}", "lu", "lu0", modified=5000) for i in range(8)]
    vacancies.append(_Vacancy("older", "lu", "lu0", modified=1000))
    portal = _FakePortal(
        vacancies, max_results=18, arriving=[_Vacancy("new", "lu", "lu0", modified=6000)],
    )
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(5000))

    jobs = scraper.fetch()
    assert _ids(jobs) == {f"v{i}" for i in range(8)} | {"new"}
    assert len(jobs) == 9
    assert scraper.changes_complete


def test_a_moving_tie_restarts_only_the_affected_slice(
    httpx_mock, six_per_page, monkeypatch,
) -> None:
    monkeypatch.setattr(eures, "_CHANGED_PAGES_IN_A_ROW", 1)
    vacancies = [_Vacancy(f"v{i}", "lu", "lu0", modified=5000) for i in range(8)]
    vacancies.append(_Vacancy("other", "se", "se1", modified=4000))
    portal = _FakePortal(
        vacancies, max_results=18, arriving=[_Vacancy("new", "lu", "lu0", modified=6000)],
    )
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(4000))

    jobs = scraper.fetch()
    assert _ids(jobs) == {f"v{i}" for i in range(8)} | {"new", "other"}
    assert len(jobs) == 10
    assert scraper.changes_complete
    assert sum(b["locationCodes"] == ["se"] for b in portal.bodies) == 1


@pytest.mark.parametrize("status", [400, 503])
def test_a_change_page_gets_another_chance_after_exhausting_its_retries(
    httpx_mock, small_pages, status,
) -> None:
    vacancies = [_Vacancy(f"v{i}", "de", "deb", modified=i * 1000) for i in range(1, 5)]
    portal = _FakePortal(vacancies, max_results=4)
    fail = _first(eures.fetch_mod.DEFAULT_RETRIES, lambda b: b["page"] == 2)
    if status == 400:
        portal.refusing = fail
    else:
        portal.failing = fail
    _serve(httpx_mock, portal)
    scraper = EuresScraper("eures", changed_since=_at(0))

    assert _ids(scraper.fetch()) == {v.id for v in vacancies}
    assert scraper.changes_complete
    assert sum(b["page"] == 1 for b in portal.bodies) == 1
    assert sum(b["page"] == 2 for b in portal.bodies) == eures.fetch_mod.DEFAULT_RETRIES + 1


def test_a_persistent_refusal_still_fails_the_changes_read(
    httpx_mock, small_pages, one_attempt,
) -> None:
    portal = _FakePortal(
        [_Vacancy(f"v{i}", "de", "deb", modified=i * 1000) for i in range(1, 5)],
        max_results=4, refusing=lambda b: b["page"] == 2,
    )
    _serve(httpx_mock, portal)
    with pytest.raises(ScraperError, match="answered 400"):
        EuresScraper("eures", changed_since=_at(0)).fetch()
    assert [b["page"] for b in portal.bodies] == [1, 2, 2]
