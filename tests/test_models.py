"""Tests for the Pydantic models that define the public schema.

Field renames here are breaking changes — these tests pin the contract.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from ats_scrapers.models import ATSType, Company, Job, Salary

# --- ATSType -----------------------------------------------------------------

def test_ats_type_includes_every_supported_platform() -> None:
    expected = {
        # Multi-tenant ATS systems
        "adp", "applitrack", "apploi", "ashby", "avature", "beisen", "beisen_legacy", "betterteam", "bite", "careerplug", "catsone",
        "clearcompany", "compleo", "concludis", "cornerstone", "crelate",
        "darwinbox", "dayforce", "easycruit", "eightfold", "factorial", "feishu_hire", "gem", "gr8people", "greenhouse", "greeting",
        "gupy", "gusto", "harri", "herp", "higherme", "hrmos",
        "hireology", "hiretrue", "hiringthing",
        "icims", "isolved_hire", "jibe", "jobscore", "join_com", "jobvite", "kallidus", "keka", "lever", "manatal", "mercor", "moka", "neogov", "oracle", "pageup", "paycom", "paycor", "paylocity",
        "peopleadmin", "personio", "phenom",
        "applicantpro", "applicantstack",
        "pinpoint", "quickin", "recruiterbox", "recruiterflow", "refline", "rippling", "smartrecruiters", "softgarden", "solides",
        "successfactors", "talentio", "traffit", "ukg", "workable", "workable_marketplace", "workday",
        "wintalent", "zoho_recruit", "pandape", "onlyfy", "onapply", "reachmee", "coveto",
        "rexx",
        "homerun", "comeet", "brassring", "dvinci", "emply", "eploy",
        "bizneo",
        "jobtoolz",
        "paradox", "paradox_olivia",
        "career_site",
        # Big-tech custom careers systems
        "amazon", "apple", "bending_spoons", "bytedance", "google", "jd", "magnit", "meta",
        "pingan", "shopify", "tesla", "tiktok", "uber", "usajobs",
        # National / supranational public-sector aggregators
        "bundesagentur", "arbetsformedlingen", "edjoin", "eures",
        # Hybrid jobboards (companies post directly)
        "welcometothejungle", "getonbrd", "wanted", "wantedly", "remoteok",
        "weworkremotely", "programathor", "builtin", "jobsch",
        "jobs_cz", "manfred", "thehub", "ycombinator", "wellfound",
        "infojobs_es", "jobbankca", "seek", "mycareersfuture", "taiwanjobs", "teaching_vacancies",
        "jobberman", "brightermonday", "emploitic",
        # Additional multi-tenant ATSes
        "ninehire",
        "bamboohr", "breezy", "jazzhr",
        "recruitee", "talentbrew", "talentsoft", "taleo", "taleo_enterprise", "teamtailor",
        "varbi",
        # Catch-all
        "custom",
    }
    assert {a.value for a in ATSType} == expected


def test_ats_type_is_string_enum() -> None:
    assert ATSType.GREENHOUSE == "greenhouse"
    assert str(ATSType.GREENHOUSE) == "greenhouse"


def test_ats_type_can_be_constructed_from_string() -> None:
    assert ATSType("lever") is ATSType.LEVER


# --- Salary ------------------------------------------------------------------

def test_salary_minimal() -> None:
    s = Salary(currency="USD")
    assert s.currency == "USD"
    assert s.period == "YEAR"
    assert s.min_amount is None


def test_salary_full() -> None:
    s = Salary(currency="EUR", period="MONTH", min_amount=4000, max_amount=6000, summary="4-6k")
    assert s.period == "MONTH"
    assert s.summary == "4-6k"


def test_salary_currency_must_be_three_chars() -> None:
    for bad in ["DOLLAR", "$$", "U", ""]:
        with pytest.raises(ValidationError):
            Salary(currency=bad)


def test_salary_period_must_be_one_of_known_values() -> None:
    with pytest.raises(ValidationError):
        Salary(currency="USD", period="FORTNIGHT")  # type: ignore[arg-type]


def test_salary_is_frozen() -> None:
    s = Salary(currency="USD")
    with pytest.raises(ValidationError):
        s.currency = "EUR"  # type: ignore[misc]


# --- Company -----------------------------------------------------------------

def test_company_minimal() -> None:
    c = Company(slug="acme", name="Acme", ats=ATSType.GREENHOUSE)
    assert c.slug == "acme"
    assert c.careers_url is None


def test_company_with_urls() -> None:
    c = Company(
        slug="acme",
        name="Acme",
        ats=ATSType.GREENHOUSE,
        careers_url="https://acme.example/careers",
        website="https://acme.example",
    )
    assert str(c.careers_url).startswith("https://acme.example/careers")


def test_company_rejects_invalid_url() -> None:
    with pytest.raises(ValidationError):
        Company(slug="x", name="X", ats=ATSType.LEVER, careers_url="ftp://nope")


def test_company_is_frozen() -> None:
    c = Company(slug="x", name="X", ats=ATSType.LEVER)
    with pytest.raises(ValidationError):
        c.name = "Y"  # type: ignore[misc]


# --- Job ---------------------------------------------------------------------

def _minimal_job(**overrides) -> Job:
    base = {
        "url": "https://example.com/job/1",
        "title": "Engineer",
        "company": "acme",
        "ats_type": ATSType.GREENHOUSE,
        "ats_id": "123",
    }
    base.update(overrides)
    return Job(**base)


def test_job_minimal_construction() -> None:
    job = _minimal_job()
    assert job.title == "Engineer"
    assert job.ats_type is ATSType.GREENHOUSE
    assert job.salary is None


def test_source_fields_keep_distinct_events_and_explicit_zero() -> None:
    job = _minimal_job(
        source_created_at="2026-03-03T10:00:00+02:00", workload_percentages=[0, 80, 100],
        compensation_components=[{"kind": "equity", "unit": "percent", "minimum": 0, "maximum": 1.5}],
        job_category="Software development",
        engagement_type="fixed_term", education_requirements=[{"label": "Bachelor or equivalent"}],
    )
    assert job.source_created_at == datetime(2026, 3, 3, 8, tzinfo=UTC)
    assert job.posted_at is None and job.source_updated_at is None
    assert job.workload_percentages.values == [0, 80, 100]
    assert job.compensation_components[0].minimum == 0
    assert job.education_requirements[0].requirement == "unspecified"
    assert job == Job.model_validate_json(job.model_dump_json())


@pytest.mark.parametrize("fields", [
    {"source_updated_at": "2026-03-03T10:00:00"}, {"source_created_at": "2026-03-03"},
    {"workload_percentages": [True]}, {"workload_percentages": [110]},
    {"workload_percentages": {"values": [80], "minimum": 50}},
    {"workload_percentages": {"minimum": 100, "maximum": 80}},
    {"workload_percentages": {"values": []}}, {"workload_percentages": {}},
    {"workload_percentages": "80–100%"}, {"workload_percentages": {"maximum": True}},
    {"job_category": {"label": "Software development"}}, {"job_category": ""},
    {"workplace_type": "unknown"}, {"locations": [{"city": "Paris"}]},
    {"skill_requirements": [{"label": "SQL", "requirement": "yes"}]},
    {"compensation_components": [{"kind": "commission", "maximum": float("inf")}]},
])
def test_source_fields_reject_ambiguous_or_invalid_values(fields) -> None:
    with pytest.raises(ValidationError):
        _minimal_job(**fields)


def test_a_job_takes_its_primary_places_country_and_names_every_place() -> None:
    job = _minimal_job(locations=[
        {"label": "Paris, France", "country_iso": "FR"},
        {"label": "London, UK", "country_iso": "uk", "is_primary": True},
    ])
    assert job.country_iso == "GB"
    assert job.location == "Paris, France; London, UK"
    # Without marks, the first country named; a scraper's own values stay.
    assert _minimal_job(locations=[{"label": "Lyon"}, {"label": "Bonn", "country_iso": "DE"}]).country_iso == "DE"
    assert _minimal_job(locations=[{"label": "Lyon", "country_iso": "FR"}]).country_iso == "FR"
    kept = _minimal_job(location="Lyon or Bonn", country_iso="DE", locations=[{"label": "Lyon", "country_iso": "FR"}])
    assert (kept.location, kept.country_iso) == ("Lyon or Bonn", "DE")


@pytest.mark.parametrize(("code", "expected"), [("gb", "GB"), (" UK ", "GB"), ("EL", "GR"), ("USA", None), ("", None)])
def test_country_codes_are_iso_alpha_2(code, expected) -> None:
    assert _minimal_job(country_iso=code).country_iso == expected


def test_work_terms_preserve_ranges_and_qualification_priority() -> None:
    job = _minimal_job(
        workload_percentages={"minimum": 80, "maximum": 100},
        workplace_type="hybrid", locations=[{"label": "Paris"}, {"label": "Berlin"}],
        education_requirements=[{"label": "Degree or equivalent", "requirement": "optional"}],
        skill_requirements=[{"label": "SQL", "requirement": "required"}, {"label": "Python"}],
    )
    assert job.workload_percentages.model_dump(exclude_none=True) == {"minimum": 80, "maximum": 100}
    assert _minimal_job(workload_percentages={"maximum": 80}).workload_percentages.minimum is None
    assert [place.label for place in job.locations] == ["Paris", "Berlin"]
    assert [item.requirement for item in job.skill_requirements] == ["required", "unspecified"]
    assert job.education_requirements[0].requirement == "optional"
    assert Job.model_validate_json(job.model_dump_json()) == job


def test_job_with_salary_returns_salary_object() -> None:
    job = _minimal_job(
        ats_type=ATSType.ASHBY,
        salary_currency="USD",
        salary_min=100_000,
        salary_max=180_000,
    )
    salary = job.salary
    assert isinstance(salary, Salary)
    assert salary.currency == "USD"
    assert salary.period == "YEAR"
    assert salary.min_amount == 100_000


def test_job_salary_period_propagates_to_salary_object() -> None:
    job = _minimal_job(salary_currency="USD", salary_period="HOUR", salary_min=50)
    assert job.salary is not None
    assert job.salary.period == "HOUR"


def test_job_rejects_invalid_url() -> None:
    with pytest.raises(ValidationError):
        _minimal_job(url="not-a-url")


def test_job_posted_at_accepts_datetime() -> None:
    when = datetime(2026, 1, 15, 12, 0, 0)
    job = _minimal_job(posted_at=when)
    assert job.posted_at == when


def test_job_posted_at_accepts_iso_string() -> None:
    job = _minimal_job(posted_at="2026-01-15T12:00:00")
    assert job.posted_at == datetime(2026, 1, 15, 12, 0, 0)


def test_job_application_deadline_defaults_to_none() -> None:
    job = _minimal_job()
    assert job.application_deadline is None


def test_job_application_deadline_accepts_datetime() -> None:
    when = datetime(2026, 9, 14, 23, 59, 59, tzinfo=UTC)
    job = _minimal_job(application_deadline=when)
    assert job.application_deadline == when


def test_job_application_deadline_round_trips() -> None:
    job = _minimal_job(application_deadline="2026-09-14T23:59:59Z")
    payload = job.model_dump(mode="json")
    restored = Job.model_validate(payload)
    assert restored.application_deadline == job.application_deadline


def test_job_accepts_ats_type_via_alias() -> None:
    job = Job.model_validate(
        {
            "url": "https://example.com/job/1",
            "title": "Engineer",
            "company": "acme",
            "ats_type": "lever",
            "ats_id": "abc",
        }
    )
    assert job.ats_type is ATSType.LEVER


def test_job_round_trips_through_model_dump() -> None:
    original = _minimal_job(salary_currency="USD", salary_min=100_000)
    payload = original.model_dump(mode="json")
    restored = Job.model_validate(payload)
    assert restored.salary_min == 100_000


def test_job_lat_lon_optional() -> None:
    job = _minimal_job(lat=37.7749, lon=-122.4194)
    assert job.lat == pytest.approx(37.7749)


# --- Job.global_id -----------------------------------------------------------
#
# The global_id is the cross-ATS unique identifier for a posting.
# Format: f"{ats_type}:{ats_id}". Falls back to a UUID4 when ats_id is
# missing or contains characters that would corrupt CSV / JSON output.


def test_global_id_default_format() -> None:
    job = _minimal_job(ats_type=ATSType.ASHBY, ats_id="abc-123")
    assert job.global_id == "ashby:abc-123"


def test_global_id_preserves_case() -> None:
    """Workday and a few other ATSes use mixed-case requisition IDs.
    Lowercasing them would collapse legitimately distinct postings."""
    job = _minimal_job(ats_type=ATSType.WORKDAY, ats_id="R0136150")
    assert job.global_id == "workday:R0136150"


def test_global_id_strips_whitespace_from_ats_id() -> None:
    """Apple's careers API occasionally trails an ats_id with a single
    space. Strip it both from ats_id and from the derived global_id."""
    job = _minimal_job(ats_type=ATSType.APPLE, ats_id="  200544316  ")
    assert job.ats_id == "200544316"
    assert job.global_id == "apple:200544316"


def test_global_id_keeps_internal_colons() -> None:
    """Some Taleo URLs encode multiple colons inside ats_id. The
    contract documents 'split on FIRST colon' so consumers can
    recover ats_type + ats_id."""
    job = _minimal_job(ats_type=ATSType.TALEO, ats_id="acme:req:12345")
    assert job.global_id == "taleo:example.com:acme:req:12345"


def test_global_id_keeps_special_chars() -> None:
    """Dashes, dots, slashes, parens etc. are common in ATS IDs and
    are preserved verbatim — they're meaningful, not delimiters."""
    job = _minimal_job(
        ats_type=ATSType.ICIMS, ats_id="job-2026.04/eng_(remote)"
    )
    assert job.global_id == "icims:example.com:job-2026.04/eng_(remote)"


def test_global_id_uuid_when_ats_id_none(caplog) -> None:
    import logging
    with caplog.at_level(logging.ERROR, logger="ats_scrapers.models"):
        job = _minimal_job(ats_type=ATSType.LEVER, ats_id=None)
    assert ":" not in job.global_id  # not the formatted shape
    # Standard UUID4 string length is 36 chars (8-4-4-4-12 hex + dashes)
    assert len(job.global_id) == 36
    assert any(
        "missing/invalid ats_id" in r.getMessage() for r in caplog.records
    )


def test_global_id_uuid_when_ats_id_empty_string() -> None:
    job = _minimal_job(ats_type=ATSType.LEVER, ats_id="")
    assert ":" not in job.global_id
    assert len(job.global_id) == 36


def test_global_id_uuid_when_ats_id_only_whitespace() -> None:
    """A ats_id of just spaces is empty after strip, treat as missing."""
    job = _minimal_job(ats_type=ATSType.LEVER, ats_id="    ")
    assert ":" not in job.global_id
    assert len(job.global_id) == 36


def test_global_id_strips_trailing_crlf_and_keeps_valid() -> None:
    """\\r\\n at the end of ats_id is stripped — once gone, the
    remaining value is fine, no UUID fallback needed."""
    job = _minimal_job(ats_type=ATSType.LEVER, ats_id="abc\r\n")
    assert job.global_id == "lever:abc"
    assert job.ats_id == "abc"


@pytest.mark.parametrize("bad", ["abc\n123", "abc\tdef", "x\x00y"])
def test_global_id_uuid_when_ats_id_has_control_chars(
    bad: str, caplog
) -> None:
    """Control characters in the middle of ats_id would corrupt
    CSV/JSON output if they made it into global_id. UUID-fallback
    when present. Trailing whitespace (including \\r\\n) is stripped
    earlier and not counted as malformed."""
    import logging
    with caplog.at_level(logging.ERROR, logger="ats_scrapers.models"):
        job = _minimal_job(ats_type=ATSType.LEVER, ats_id=bad)
    assert ":" not in job.global_id
    assert len(job.global_id) == 36
    assert any(
        "missing/invalid ats_id" in r.getMessage() for r in caplog.records
    )


def test_global_id_uniqueness_across_uuid_fallbacks() -> None:
    """Two malformed jobs must not collide on the UUID fallback."""
    j1 = _minimal_job(ats_type=ATSType.LEVER, ats_id=None,
                      url="https://x/1")
    j2 = _minimal_job(ats_type=ATSType.LEVER, ats_id=None,
                      url="https://x/2")
    assert j1.global_id != j2.global_id


def test_global_id_round_trips_through_model_dump() -> None:
    """The computed global_id is preserved across serialization, and
    re-parsing produces the same value (validator runs on validate())."""
    original = _minimal_job(ats_type=ATSType.ASHBY, ats_id="abc-123")
    assert original.global_id == "ashby:abc-123"
    payload = original.model_dump(mode="json")
    restored = Job.model_validate(payload)
    assert restored.global_id == "ashby:abc-123"


def test_global_id_user_supplied_value_is_overwritten() -> None:
    """global_id is derived. Even if a caller passes their own value,
    the validator computes a fresh one — keeps the field source-of-truth
    consistent across the codebase."""
    job = Job(
        url="https://example.com/job/1",
        title="Engineer",
        company="acme",
        ats_type=ATSType.GREENHOUSE,
        ats_id="123",
        global_id="some-bogus-value",
    )
    assert job.global_id == "greenhouse:123"


# --- Job.country_iso, region, language --------------------------------------
#
# Three new optional fields scrapers populate when the source ATS
# exposes them structured. Heuristic derivation from free text is
# deliberately out of scope — that's the LLM enrichment's job.


def test_country_iso_defaults_to_none() -> None:
    """Most scrapers don't have a structured country, so None is the
    common case."""
    job = _minimal_job()
    assert job.country_iso is None


@pytest.mark.parametrize("code", ["US", "FR", "DE", "BR", "JP", "IN", "GB"])
def test_country_iso_accepts_alpha_2_codes(code: str) -> None:
    job = _minimal_job(country_iso=code)
    assert job.country_iso == code


def test_country_iso_round_trips() -> None:
    job = _minimal_job(country_iso="DE")
    payload = job.model_dump(mode="json")
    restored = Job.model_validate(payload)
    assert restored.country_iso == "DE"


def test_region_defaults_to_none() -> None:
    job = _minimal_job()
    assert job.region is None


@pytest.mark.parametrize(
    "continent",
    ["Europe", "North America", "South America", "Asia", "Africa", "Oceania"],
)
def test_region_accepts_continent_strings(continent: str) -> None:
    job = _minimal_job(region=continent)
    assert job.region == continent


def test_language_defaults_to_none() -> None:
    job = _minimal_job()
    assert job.language is None


@pytest.mark.parametrize("code", ["en", "fr", "de", "pt", "es", "ja", "zh"])
def test_language_accepts_iso_639_1_codes(code: str) -> None:
    job = _minimal_job(language=code)
    assert job.language == code


def test_new_fields_are_in_model_fields() -> None:
    """Pin the public schema — these fields must show up on every
    Job instance and in the published CSV columns."""
    fields = set(Job.model_fields.keys())
    assert {"country_iso", "region", "language"}.issubset(fields)


def test_new_fields_round_trip_together() -> None:
    job = _minimal_job(
        country_iso="FR",
        region="Europe",
        language="fr",
    )
    payload = job.model_dump(mode="json")
    restored = Job.model_validate(payload)
    assert restored.country_iso == "FR"
    assert restored.region == "Europe"
    assert restored.language == "fr"


def test_the_primary_country_follows_the_marks_a_source_gives() -> None:
    from ats_scrapers.models import JobLocation, primary_country

    def at(label: str, country: str | None, primary: bool | None = None) -> JobLocation:
        return JobLocation(label=label, country_iso=country, is_primary=primary)

    assert primary_country([at("Berlin", "DE", False), at("Wien", "AT", True)]) == "AT"
    # Marked places without a primary: the primary was dropped, no other place stands in.
    assert primary_country([at("Berlin", "DE", False)]) is None
    # No marks: the first country named, past a place abroad with no known country.
    assert primary_country([at("Ausland", None), at("Ulm", "DE"), at("Wien", "AT")]) == "DE"
    assert primary_country(None) is None
