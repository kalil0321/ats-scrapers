"""SuccessFactors ``get_details`` on recorded job pages: recruiting-marketing
sites (a live posting, closed ones in two templates, an id the site never had)
and legacy career pages (a live requisition and a removed one)."""

from __future__ import annotations

import re
import ssl
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import successfactors
from ats_scrapers.scrapers.successfactors import SuccessFactorsScraper

FIXTURES = Path(__file__).parent / "fixtures" / "successfactors_details"

SITE = "careers.adnovum.com"
LIVE_URL = "https://careers.adnovum.com/job/Zurich-IAM-Engineer-%28a%29/1164976855/"
# Open in 2026, filled since.
CLOSED_URL = "https://careers.adnovum.com/job/Singapore-Senior-Mobile-Engineer-%28a%29/1164950855/"
# Open in 2024, filled since.
CLOSED_DE_URL = "https://careers.sbb.ch/job/Muttenz-Rangierlokf%C3%BChrerin/893307301/"
# Open in December 2026, filled since: its page keeps the JobPosting type.
CLOSED_TYPED_URL = (
    "https://careers.sumitomocorp.com/job/Washington-Policy-Research-Intern-DC-20006/1438346500/"
)
# An id the site never had.
UNKNOWN_URL = "https://careers.adnovum.com/job/Zurich-Nothing/1000000055/"

LEGACY_SLUG = "https://career8.successfactors.com/career?company=amkor"
LEGACY_LIVE_URL = (
    "https://career8.successfactors.com/sfcareer/jobreqcareer?jobId=29113&company=amkor"
)
# Open once, removed since.
LEGACY_CLOSED_URL = (
    "https://career8.successfactors.com/sfcareer/jobreqcareer?jobId=29023&company=amkor"
)
AHOLD_SLUG = "https://career2.successfactors.eu/career?company=ADPROD"
AHOLD_URL = "https://career2.successfactors.eu/sfcareer/jobreqcareer?jobId=573190&company=ADPROD"
AHOLD_POSTED_AT = datetime(2026, 12, 19, 13, 17, 17, tzinfo=UTC)

# A site's redirect from a posting id to its requisition.
MOVED_URL = "https://careers.wipro.com/job/Bath-Client-Services-Administrator-GBR/1377432855/"
MOVED_TO = "https://careers.wipro.com/job/Bath-Client-Services-Administrator-GBR/220190-en_US/"
MOVED_CLOSED_URL = "https://careers.wipro.com/job/Chennai-TECHNICAL-LEAD-L1-IND-600119/1369578355/"
MOVED_CLOSED_TO = "https://careers.wipro.com/job/Chennai-TECHNICAL-LEAD-L1-IND-600119/204935-en_US/"
UNTYPED_URL = "https://karriere.rewe-group.com/rewe_dortmund/job/Marl-Weiterbildung-45770/1445433333/"
LEGACY_MOVED_URL = (
    "https://career55.sapsf.eu/sfcareer/jobreqcareer?jobId=220190&company=wiprolimitP2"
)
INVITE_URL = "https://careers.wipro.com/job-invite/220190/?locale=en%5fUS"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _job(url: str = LIVE_URL, **fields: Any) -> Job:
    """A job as a caller holds it from an earlier listing: no raw payload."""
    values: dict[str, Any] = {
        "url": url,
        "title": "IAM Engineer (a)",
        "company": "Adnovum AG",
        "ats_type": ATSType.SUCCESSFACTORS,
        "ats_id": url.rstrip("/").rsplit("/", 1)[-1],
        "location": "Zurich, CH",
    }
    return Job(**{**values, **fields})


def _legacy_job(url: str = LEGACY_LIVE_URL, **fields: Any) -> Job:
    values: dict[str, Any] = {
        "title": "Administrative Assistant",
        "company": "amkor",
        "ats_id": "amkor:29113",
        "location": "Peoria, AZ (ATA-PE)",
    }
    return _job(url, **{**values, **fields})


def _ahold_job(**fields: Any) -> Job:
    values: dict[str, Any] = {
        "title": "Old title",
        "company": "ADPROD",
        "ats_id": "ADPROD:573190",
        "location": None,
    }
    return _job(AHOLD_URL, **{**values, **fields})


# --- Recruiting-marketing sites ----------------------------------------------


def test_live_posting_is_returned_filled(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, text=_fixture("site_live.html"))
    job = _job(title="Old title", location=None, company="Adnovum")
    before = job.model_copy(deep=True)

    result = SuccessFactorsScraper(SITE).get_details(job)

    assert result.title == "IAM Engineer (a)"
    assert result.location == "Zurich, CH"
    assert result.country_iso == "CH"
    assert result.company == "Adnovum AG"
    assert result.posted_at is None
    assert result.application_deadline == datetime(2027, 3, 1, tzinfo=UTC)
    assert result.description is not None
    assert "80-100% Zurich What you're going to do In an era where" in result.description
    assert result.description.endswith("Very good command of German and English")
    assert "max-width" not in result.description
    assert (str(result.url), result.ats_id) == (LIVE_URL, "1164976855")
    assert result.fetched_at is not None
    assert job == before
    assert len(httpx_mock.get_requests()) == 1


def test_a_page_whose_address_is_a_lone_code_takes_that_country(httpx_mock) -> None:
    page = _fixture("site_live.html").replace('content="Zurich, CH"', 'content="IN"', 1)
    httpx_mock.add_response(url=LIVE_URL, text=page)

    result = SuccessFactorsScraper(SITE).get_details(_job(location=None))

    assert (result.location, result.country_iso) == ("IN", "IN")


def test_page_on_a_site_whose_employer_tag_names_its_vendor_keeps_the_company(httpx_mock) -> None:
    url = "https://jobpostings.alberta.ca/job/Edmonton-Intake-Officer/608728417/"
    httpx_mock.add_response(url=url, text=_fixture("site_live.html"))
    job = _job(url, company="Government of Alberta")
    result = SuccessFactorsScraper("jobpostings.alberta.ca").get_details(job)
    assert (result.title, result.company) == ("IAM Engineer (a)", "Government of Alberta")


def test_page_naming_the_account_id_keeps_the_company(httpx_mock) -> None:
    page = _fixture("site_live.html").replace('content="Adnovum AG"', 'content="adnovumag"', 1)
    httpx_mock.add_response(url=LIVE_URL, text=page)
    result = SuccessFactorsScraper(SITE).get_details(_job(company="Adnovum"))
    assert result.company == "Adnovum"


def test_live_posting_without_an_id_gets_the_url_one(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, text=_fixture("site_live.html"))

    job = _job(ats_id=None)
    result = SuccessFactorsScraper(SITE).get_details(job)

    assert result.ats_id == "1164976855"
    assert result.global_id != job.global_id
    assert result.global_id == _job().global_id


def test_a_job_whose_id_is_unchanged_keeps_its_global_id(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, text=_fixture("site_live.html"))
    job = _job()

    assert SuccessFactorsScraper(SITE).get_details(job).global_id == job.global_id


@pytest.mark.parametrize(
    ("url", "page", "message"),
    [
        (CLOSED_URL, "site_closed.html", "Sorry, this position has been filled."),
        (CLOSED_DE_URL, "site_closed_de.html", "Diese Stelle wurde leider bereits besetzt."),
        (CLOSED_TYPED_URL, "site_closed_typed.html", "Sorry, this position has been filled."),
    ],
)
def test_closed_posting_raises_posting_closed(httpx_mock, url, page, message) -> None:
    httpx_mock.add_response(url=url, text=_fixture(page))

    with pytest.raises(PostingClosedError, match=message):
        SuccessFactorsScraper(SITE).get_details(_job(url))


def test_unknown_id_redirect_is_not_followed_nor_closed(httpx_mock) -> None:
    # The site sends an id it never had, and a server error, to this page.
    errorpage = "https://careers.adnovum.com/errorpage/?errortype=Exception"
    httpx_mock.add_response(url=UNKNOWN_URL, status_code=302, headers={"Location": errorpage})

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(SITE).get_details(_job(UNKNOWN_URL))

    assert caught.value.status_code == 302
    assert errorpage in str(caught.value)
    assert len(httpx_mock.get_requests()) == 1


def _redirect(httpx_mock, url: str, target: str, status: int = 302) -> None:
    httpx_mock.add_response(url=url, status_code=status, headers={"Location": target})


def test_a_posting_moved_to_its_requisition_is_read_there(httpx_mock) -> None:
    _redirect(httpx_mock, MOVED_URL, MOVED_TO)
    httpx_mock.add_response(url=MOVED_TO, text=_fixture("site_moved_live.html"))

    detail = SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_URL))

    assert detail.title == "Client Services Administrator (12 Months FTC)"
    assert detail.description == "Client services in Bath."
    assert (str(detail.url), detail.ats_id) == (MOVED_URL, "1377432855")


def test_a_posting_moved_to_an_unavailable_requisition_is_closed(httpx_mock) -> None:
    _redirect(httpx_mock, MOVED_CLOSED_URL, MOVED_CLOSED_TO)
    httpx_mock.add_response(url=MOVED_CLOSED_TO, text=_fixture("site_moved_closed.html"))

    with pytest.raises(PostingClosedError, match="not available at this time"):
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_CLOSED_URL))


def test_an_unavailable_page_open_to_search_engines_is_unknown(httpx_mock) -> None:
    page = _fixture("site_moved_closed.html").replace('content="noindex"', 'content="index"')
    page = page.replace(
        'itemscope="itemscope">',
        'itemscope="itemscope" itemtype="http://schema.org/JobPosting"><h1 itemprop="title">Lead</h1>',
        1,
    )
    _redirect(httpx_mock, MOVED_CLOSED_URL, MOVED_CLOSED_TO)
    httpx_mock.add_response(url=MOVED_CLOSED_TO, text=page)

    with pytest.raises(DetailFetchError, match="message without a job") as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_CLOSED_URL))

    assert not isinstance(caught.value, PostingClosedError)


def test_a_requisition_asked_in_one_language_is_not_closed(httpx_mock) -> None:
    # The page is the same when the job is open in another language only.
    httpx_mock.add_response(url=MOVED_CLOSED_TO, text=_fixture("site_moved_closed.html"))

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_CLOSED_TO))

    assert not isinstance(caught.value, PostingClosedError)


def test_a_requisition_asked_in_one_language_on_a_renamed_host_is_not_closed(httpx_mock) -> None:
    renamed = MOVED_CLOSED_TO.replace("careers.wipro.com", "jobs.example.com")
    _redirect(httpx_mock, MOVED_CLOSED_TO, renamed, 301)
    httpx_mock.add_response(url=renamed, text=_fixture("site_moved_closed.html"))

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_CLOSED_TO))

    assert not isinstance(caught.value, PostingClosedError)


def test_a_legacy_requisition_is_read_on_the_employer_site(httpx_mock) -> None:
    _redirect(httpx_mock, LEGACY_MOVED_URL, INVITE_URL)
    _redirect(httpx_mock, INVITE_URL, MOVED_TO)
    httpx_mock.add_response(url=MOVED_TO, text=_fixture("site_moved_live.html"))

    detail = SuccessFactorsScraper("careers.wipro.com").get_details(
        _legacy_job(LEGACY_MOVED_URL, ats_id="wiprolimitP2:220190")
    )

    assert detail.title == "Client Services Administrator (12 Months FTC)"
    assert (detail.ats_id, detail.requisition_id) == ("wiprolimitP2:220190", "220190")


@pytest.mark.parametrize("url, target", [
    (MOVED_CLOSED_URL, "https://careers.wipro.com/errorpage/?errortype=Exception"),
    (MOVED_CLOSED_URL, "https://careers.wipro.com/job/Chennai-Other-IND-600119/1369578356/"),
    (MOVED_CLOSED_URL, "https://jobs.example.com/job/Chennai-Other-IND-600119/204935-en_US/"),
    (MOVED_CLOSED_URL, "https://jobs.example.com/job/Chennai-Nurse-IND-600119/1369578355/"),
    (MOVED_CLOSED_URL, "https://careers.wipro.com/job-invite/204935/"),
    (LEGACY_MOVED_URL, "https://careers.wipro.com/job-invite/220191/?locale=en%5fUS"),
    (LEGACY_MOVED_URL, "https://careers.wipro.com/search/"),
    (MOVED_CLOSED_URL, "http://careers.wipro.com/job/Chennai-IND-600119/1369578355/"),
    (MOVED_CLOSED_URL, "https://[careers.wipro.com/job/Chennai-IND-600119/1369578355/"),
])
def test_a_redirect_elsewhere_is_not_followed(httpx_mock, url: str, target: str) -> None:
    _redirect(httpx_mock, url, target)

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(url))

    assert not isinstance(caught.value, PostingClosedError)
    assert caught.value.status_code == 302


@pytest.mark.parametrize("asked, hops", [
    (LEGACY_MOVED_URL, [INVITE_URL, MOVED_CLOSED_TO]),
    (INVITE_URL.replace("220190", "204935"), [MOVED_URL, MOVED_TO]),
])
def test_an_invitation_to_another_requisition_is_not_followed(httpx_mock, asked, hops) -> None:
    for url, target in zip([asked, *hops], hops, strict=False):
        _redirect(httpx_mock, url, target)

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(asked))

    assert not isinstance(caught.value, PostingClosedError)


@pytest.mark.parametrize("typed", [False, True])
def test_another_text_in_the_box_of_a_moved_posting_is_unknown(httpx_mock, typed: bool) -> None:
    page = _fixture("site_moved_closed.html")
    text = "You can't view this job because it's not available at this time."
    assert text in page
    _redirect(httpx_mock, MOVED_CLOSED_URL, MOVED_CLOSED_TO)
    page = page.replace(text, "An error occurred. Please try again later.")
    if typed:
        page = page.replace(
            '<div class="jobDisplayShell" itemscope="itemscope">',
            '<div class="jobDisplayShell" itemscope="itemscope" '
            'itemtype="http://schema.org/JobPosting"><h1 itemprop="title">Technical Lead</h1>',
        )
    httpx_mock.add_response(url=MOVED_CLOSED_TO, text=page)

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_CLOSED_URL))

    assert not isinstance(caught.value, PostingClosedError)


@pytest.mark.parametrize("target, followed", [
    ("/India/job/TECHNICAL-LEAD-L1/204935-en_US/", True),
    ("/job/Bath-Client-Services-Administrator-GBR/220190-en_US/", False),
    ("/job//204935-en_US/", False),
    ("/job/204935-en_US/", False),
    ("/job/Chennai-IND-600119/204935-en_US/", False),
    ("/job/Chennai/204935-en_US/", False),
    ("/job/Chennai-TECHNICAL-LEAD-L10-IND-600119/204935-en_US/", False),
])
def test_a_posting_is_followed_only_to_a_job_of_its_name(httpx_mock, target, followed) -> None:
    _redirect(httpx_mock, MOVED_CLOSED_URL, target)
    if followed:
        httpx_mock.add_response(
            url=f"https://careers.wipro.com{target}", text=_fixture("site_moved_closed.html")
        )

    with pytest.raises(PostingClosedError if followed else DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_CLOSED_URL))

    assert isinstance(caught.value, PostingClosedError) is followed


def test_a_posting_redirected_to_itself_is_asked_once(httpx_mock) -> None:
    _redirect(httpx_mock, MOVED_URL, MOVED_URL)

    with pytest.raises(DetailFetchError):
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_URL))

    assert len(httpx_mock.get_requests()) == 1


def test_a_requisition_moved_to_another_is_not_followed(httpx_mock) -> None:
    _redirect(httpx_mock, MOVED_URL, MOVED_TO)
    _redirect(httpx_mock, MOVED_TO, MOVED_CLOSED_TO)

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_URL))

    assert not isinstance(caught.value, PostingClosedError)


@pytest.mark.parametrize("url", [
    "https://careers.wipro.com/job-invite/204935/?locale=en_US",
    f"{MOVED_CLOSED_URL}?locale=en_US",
    LEGACY_MOVED_URL.replace("220190", "204935") + "&rcm_site_locale=en_US",
])
def test_an_address_asked_in_one_language_is_not_closed(httpx_mock, url: str) -> None:
    if "sfcareer" in url:
        invite = INVITE_URL.replace("220190", "204935")
        _redirect(httpx_mock, LEGACY_MOVED_URL.replace("220190", "204935"), invite)
        _redirect(httpx_mock, invite, MOVED_CLOSED_TO)
    else:
        _redirect(httpx_mock, url, MOVED_CLOSED_TO)
    httpx_mock.add_response(url=MOVED_CLOSED_TO, text=_fixture("site_moved_closed.html"))

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper("careers.wipro.com").get_details(_job(url))

    assert not isinstance(caught.value, PostingClosedError)


def test_a_moved_posting_without_an_id_takes_the_one_asked(httpx_mock) -> None:
    _redirect(httpx_mock, MOVED_URL, MOVED_TO.removeprefix("https://careers.wipro.com"))
    httpx_mock.add_response(url=MOVED_TO, text=_fixture("site_moved_live.html"))

    detail = SuccessFactorsScraper("careers.wipro.com").get_details(_job(MOVED_URL, ats_id=None))

    assert detail.ats_id == "1377432855"


def test_a_posting_moved_to_a_corrected_address_is_followed(httpx_mock) -> None:
    corrected = CLOSED_URL.replace("Senior-Mobile", "Mobile")
    _redirect(httpx_mock, CLOSED_URL, corrected, 301)
    httpx_mock.add_response(url=corrected, text=_fixture("site_closed.html"))

    with pytest.raises(PostingClosedError, match="has been filled"):
        SuccessFactorsScraper(SITE).get_details(_job(CLOSED_URL))


def test_a_renamed_host_keeping_the_posting_is_followed(httpx_mock) -> None:
    renamed = CLOSED_URL.replace(SITE, "jobs.example.com")
    _redirect(httpx_mock, CLOSED_URL, renamed, 301)
    httpx_mock.add_response(url=renamed, text=_fixture("site_closed.html"))

    with pytest.raises(PostingClosedError, match="has been filled"):
        SuccessFactorsScraper(SITE).get_details(_job(CLOSED_URL))


def test_an_untyped_page_that_takes_applications_is_live(httpx_mock) -> None:
    httpx_mock.add_response(url=UNTYPED_URL, text=_fixture("site_live_untyped.html"))

    detail = SuccessFactorsScraper("karriere.rewe-group.com").get_details(_job(UNTYPED_URL))

    assert detail.title == "Weiterbildung zur Führungskraft (Abi Programm) - Handelsfachwirt (m/w/d)"
    assert detail.description == "Handelsfachwirt in Marl."


@pytest.mark.parametrize("old, new", [
    (": 1445433333", ": 1445433334"),
    ("/apply/1445433333/", "/apply/1445433334/"),
    ('<a class="btn apply dialogApplyBtn" href="/talentcommunity/apply/1445433333/?locale=de_DE">',
     '<a class="apply-container">'),
    ('class="btn apply dialogApplyBtn" href="/talentcommunity/apply/1445433333/', 'href="/x/'),
])
def test_an_untyped_page_without_its_own_apply_button_is_unknown(httpx_mock, old, new) -> None:
    page = _fixture("site_live_untyped.html")
    assert old in page
    httpx_mock.add_response(url=UNTYPED_URL, text=page.replace(old, new))

    with pytest.raises(DetailFetchError, match="without a closed notice"):
        SuccessFactorsScraper("karriere.rewe-group.com").get_details(_job(UNTYPED_URL))


def test_forbidden_is_a_failure_with_its_body(httpx_mock) -> None:
    # Synthesized: some sites refuse datacenter or foreign addresses.
    httpx_mock.add_response(url=LIVE_URL, status_code=403, text=_fixture("forbidden_403.html"))

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(SITE).get_details(_job())

    assert caught.value.status_code == 403
    assert caught.value.url == LIVE_URL
    assert caught.value.body is not None
    assert "403 Forbidden" in caught.value.body


def test_not_found_keeps_its_status(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, status_code=404, text="Not Found")

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(SITE).get_details(_job())

    assert caught.value.status_code == 404


def test_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=LIVE_URL)

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(SITE).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)


def test_page_without_a_job_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, text="<html><body><h1>Oops</h1></body></html>")

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(SITE).get_details(_job())

    assert caught.value.status_code == 200
    assert not isinstance(caught.value, PostingClosedError)


def test_untyped_job_with_a_description_is_not_closed(httpx_mock) -> None:
    page = _fixture("site_live.html").replace(' itemtype="http://schema.org/JobPosting"', "", 1)
    httpx_mock.add_response(url=LIVE_URL, text=page)

    with pytest.raises(DetailFetchError, match="untyped job") as caught:
        SuccessFactorsScraper(SITE).get_details(_job())

    assert caught.value.status_code == 200


def test_closed_notice_in_a_box_with_more_classes_is_closed(httpx_mock) -> None:
    page = _fixture("site_closed_typed.html").replace('class="job"', 'class="job clearfix"', 1)
    httpx_mock.add_response(url=CLOSED_TYPED_URL, text=page)

    with pytest.raises(PostingClosedError):
        SuccessFactorsScraper(SITE).get_details(_job(CLOSED_TYPED_URL))


@pytest.mark.parametrize("more", [
    '<a href="/talentcommunity/apply/1438346500/?locale=en_US">Send</a>',
    '<button class="btn apply dialogApplyBtn">Apply now</button>',
    '<span itemprop="description">Research trade policy.</span>',
])
def test_typed_job_with_a_short_text_and_more_is_live(httpx_mock, more: str) -> None:
    page = _fixture("site_closed_typed.html").replace("</body>", f"{more}</body>")
    httpx_mock.add_response(url=CLOSED_TYPED_URL, text=page)

    result = SuccessFactorsScraper(SITE).get_details(_job(CLOSED_TYPED_URL))

    assert result.title == "Policy Research Intern"


def test_typed_job_with_a_short_text_that_search_engines_may_index_is_live(httpx_mock) -> None:
    page = _fixture("site_closed_typed.html").replace('content="noindex"', 'content="index"', 1)
    httpx_mock.add_response(url=CLOSED_TYPED_URL, text=page)

    result = SuccessFactorsScraper(SITE).get_details(_job(CLOSED_TYPED_URL))

    assert result.title == "Policy Research Intern"


def test_typed_job_whose_text_a_script_loads_is_live(httpx_mock) -> None:
    page = _fixture("site_closed_typed.html").replace(
        "<p><strong>Sorry, this position has been filled.</strong></p>",
        '<div role="region"><span id="jobDescRegion">Stellenbeschreibung</span>'
        '<csb-loader path="de_DE" page="posting"></csb-loader></div>',
        1,
    )
    httpx_mock.add_response(url=CLOSED_TYPED_URL, text=page)

    assert SuccessFactorsScraper(SITE).get_details(_job(CLOSED_TYPED_URL)).title == "Policy Research Intern"


@pytest.mark.parametrize("inside", [
    '<h1><span itemprop="title">Praktikum - Kommunikation E-Mobility (d/m/w)</span></h1>',
    "<p><strong>&nbsp;</strong></p>",
    '</div><div class="job"><p><strong>Other jobs</strong></p>',
])
def test_untyped_job_with_another_short_text_is_not_closed(httpx_mock, inside: str) -> None:
    page = _fixture("site_closed.html").replace(
        "<p><strong>Sorry, this position has been filled.</strong></p>", inside, 1
    )
    httpx_mock.add_response(url=CLOSED_URL, text=page)

    with pytest.raises(DetailFetchError, match="without a closed notice") as caught:
        SuccessFactorsScraper(SITE).get_details(_job(CLOSED_URL))

    assert not isinstance(caught.value, PostingClosedError)


def test_untyped_job_without_a_message_is_not_closed(httpx_mock) -> None:
    page = _fixture("site_closed.html").replace(
        "<p><strong>Sorry, this position has been filled.</strong></p>", "", 1
    )
    httpx_mock.add_response(url=CLOSED_URL, text=page)

    with pytest.raises(DetailFetchError, match="without a closed notice") as caught:
        SuccessFactorsScraper(SITE).get_details(_job(CLOSED_URL))

    assert caught.value.status_code == 200


def test_untyped_job_with_a_body_in_place_of_a_notice_is_not_closed(httpx_mock) -> None:
    body = "<p>" + "Build and run identity services for our clients. " * 20 + "</p>"
    page = _fixture("site_closed.html").replace(
        "<p><strong>Sorry, this position has been filled.</strong></p>", body, 1
    )
    httpx_mock.add_response(url=CLOSED_URL, text=page)

    with pytest.raises(DetailFetchError, match="without a closed notice") as caught:
        SuccessFactorsScraper(SITE).get_details(_job(CLOSED_URL))

    assert not isinstance(caught.value, PostingClosedError)


def test_a_typed_job_without_a_title_is_not_live(httpx_mock) -> None:
    page = _fixture("site_live.html").replace('itemprop="title"', 'data-was="title"', 1)
    httpx_mock.add_response(url=LIVE_URL, text=page)

    with pytest.raises(DetailFetchError, match="without a title") as caught:
        SuccessFactorsScraper(SITE).get_details(_job())

    assert caught.value.status_code == 200
    assert not isinstance(caught.value, PostingClosedError)


def test_an_async_only_transport_is_left_to_its_loop(httpx_mock) -> None:
    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("a synchronous detail read must not drive it")

    httpx_mock.add_response(url=LIVE_URL, text=_fixture("site_live.html"))
    scraper = SuccessFactorsScraper(SITE)
    scraper.transport = AsyncOnly()

    assert scraper.get_details(_job()).title == "IAM Engineer (a)"


def _certificate_failure() -> httpx.ConnectError:
    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    try:
        raise httpx.ConnectError("certificate verify failed") from error
    except httpx.ConnectError as exc:
        return exc


def test_lapsed_certificate_reads_the_page_from_sap(httpx_mock, monkeypatch) -> None:
    async def canonical_name(host: str) -> str | None:
        return {"careers.adnovum.com": "rmk12.jobs2web.com"}.get(host)

    monkeypatch.setattr(successfactors, "_canonical_name", canonical_name)
    httpx_mock.add_exception(_certificate_failure(), url=LIVE_URL)
    httpx_mock.add_response(
        url=LIVE_URL.replace(SITE, "rmk12.jobs2web.com"),
        match_headers={"Host": SITE},
        text=_fixture("site_live.html"),
    )

    result = SuccessFactorsScraper(SITE).get_details(_job())

    assert result.title == "IAM Engineer (a)"


# --- Legacy career pages -------------------------------------------------------


def test_live_requisition_is_returned_filled(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_LIVE_URL, text=_fixture("legacy_live.html"))
    job = _legacy_job(title="Old title")
    before = job.model_copy(deep=True)

    result = SuccessFactorsScraper(LEGACY_SLUG, company_name="Amkor Technology").get_details(job)

    assert result.title == "Administrative Assistant"
    assert result.company == "Amkor Technology"
    assert result.location == "Peoria, AZ (ATA-PE)"
    # "AZ" is a state here: the row names no country.
    assert result.country_iso is None
    assert (result.ats_id, result.requisition_id) == ("amkor:29113", "29113")
    assert result.posted_at == datetime(2026, 10, 7, 19, 50, 22, tzinfo=UTC)
    assert result.description is not None
    assert result.description.startswith("Amkor Technology, Inc. (Nasdaq: AMKR)")
    assert "Position Summary Amkor is recruiting for an Administrative Assistant" in (
        result.description
    )
    assert result.fetched_at is not None
    assert job == before


def test_the_requisition_row_gives_a_missing_location(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_LIVE_URL, text=_fixture("legacy_live.html"))

    result = SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job(location=None))

    assert result.location == "Peoria, AZ (ATA-PE)"


def test_requisition_with_a_brand_place_and_category(httpx_mock) -> None:
    httpx_mock.add_response(url=AHOLD_URL, text=_fixture("legacy_row_brand_place.html"))
    job = _ahold_job()
    before = job.model_copy(deep=True)

    result = SuccessFactorsScraper(AHOLD_SLUG, company_name="Ahold Delhaize USA").get_details(job)

    assert result.title == "PT Cake Decorator"
    assert result.company == "Ahold Delhaize USA"
    assert result.requisition_id == "573190"
    assert (result.location, result.country_iso) == ("Augusta, GA", "US")
    assert result.locations is None
    assert result.posted_at == AHOLD_POSTED_AT
    assert job == before


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            ["Food Lion", "USA-GA-Augusta-365 S. Belair Rd", "Retail Operations"],
            ("Augusta, GA", "US"),
        ),
        (
            ["Supply Chain Services", "USA-PA-Greencastle-200 Commerce Ave", "Distribution"],
            ("Greencastle, PA", "US"),
        ),
        (["Canada", "USA-MD-Glen Burnie", "USA-GA-Augusta"], ("Glen Burnie, MD", "US")),
        (["Brand", "USA-NC-Winston-Salem-123 Main St"], ("Winston-Salem, NC", "US")),
        (["Brand", "USA-NC-Winston-Salem"], ("Winston-Salem, NC", "US")),
        (["Brand", "USA-NC-123 Main St"], None),
        (["Peoria, AZ (ATA-PE)", "FRA-75-Paris"], ("Paris, 75", "FR")),
        (["Brand", "Peoria, AZ (ATA-PE)", "France"], ("Peoria, AZ (ATA-PE)", None)),
        (["Brand", "Canada", "Distribution"], ("Canada", "CA")),
        (
            ["&nbsp;", "Sao Paulo - Avenida Presidente Juscelino"],
            ("Sao Paulo - Avenida Presidente Juscelino", None),
        ),
        (["Food Lion", "Retail Operations"], None),
        (["Brand", "XYZ-GA-Augusta", "USA-G.A.-Augusta", "UAE-DU-Dubai"], None),
    ],
)
def test_legacy_row_location(values, expected) -> None:
    fields = " - ".join(f"<b>{value}</b>" for value in values)
    page = f"<div><b>573190</b> - Posted <b id='postedOnDate'></b> - {fields}</div>"

    assert successfactors._legacy_row_location(page, "573190") == expected


def test_requisition_without_a_recognizable_place_keeps_the_listing_location(httpx_mock) -> None:
    page = _fixture("legacy_row_brand_place.html").replace("USA-GA-Augusta-365 S. Belair Rd", "")
    httpx_mock.add_response(url=AHOLD_URL, text=page)

    result = SuccessFactorsScraper(AHOLD_SLUG).get_details(_ahold_job(location="Augusta"))

    assert result.location == "Augusta"


@pytest.mark.parametrize(
    ("place", "country"), [("Paris, France", "FR"), ("Augusta, AGS", "US")]
)
def test_requisition_title_takes_precedence_over_the_row(httpx_mock, place, country) -> None:
    page = _fixture("legacy_row_brand_place.html").replace("PT Cake Decorator", f"Baker ({place})")
    httpx_mock.add_response(url=AHOLD_URL, text=page)

    result = SuccessFactorsScraper(AHOLD_SLUG).get_details(_ahold_job())

    assert (result.location, result.country_iso) == (place, country)


def test_an_out_of_range_posting_date_is_left_out(httpx_mock) -> None:
    page = _fixture("legacy_live.html").replace('value="1791402622000"', 'value="99999999999999999999"')
    httpx_mock.add_response(url=LEGACY_LIVE_URL, text=page)

    result = SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job())

    assert result.title


def test_removed_requisition_raises_posting_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_CLOSED_URL, text=_fixture("legacy_closed.html"))

    with pytest.raises(PostingClosedError, match="29023"):
        SuccessFactorsScraper(LEGACY_SLUG).get_details(
            _legacy_job(LEGACY_CLOSED_URL, ats_id="amkor:29023")
        )


@pytest.mark.parametrize("heading", ["", '<h1 id="candidateProfileTitle">Career Opportunities</h1>'])
def test_removed_requisition_under_another_heading_is_closed(httpx_mock, heading: str) -> None:
    page = re.sub(r"<h1\b.*?</h1>", heading, _fixture("legacy_closed.html"), flags=re.DOTALL)
    assert page.count("<h1") == bool(heading)
    httpx_mock.add_response(url=LEGACY_CLOSED_URL, text=page)

    with pytest.raises(PostingClosedError):
        SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job(LEGACY_CLOSED_URL))


def test_requisition_under_the_site_own_heading_is_named_by_the_page(httpx_mock) -> None:
    page = _fixture("legacy_live.html")
    title = re.search(r"<h1\b[^>]*>(.*?)</h1>", page, re.DOTALL)
    page = page.replace(title[0], "<h1>Let's begin!</h1>")
    page = re.sub(r"<title>.*?</title>", "", page, flags=re.DOTALL)
    page = page.replace("<head>", f"<head><title>{title[1].strip()}</title>", 1)
    httpx_mock.add_response(url=LEGACY_LIVE_URL, text=page)

    detail = SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job())

    assert detail.title.startswith("Administrative Assistant")


def test_empty_requisition_page_in_another_language_is_not_closed(httpx_mock) -> None:
    page = _fixture("legacy_closed.html").replace(
        "It has either been deleted or is no longer available for application.",
        "Sie wurde entweder gelöscht oder steht nicht mehr zur Verfügung.",
    )
    httpx_mock.add_response(url=LEGACY_CLOSED_URL, text=page)

    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job(LEGACY_CLOSED_URL))

    assert caught.value.status_code == 200


def test_career_form_url_reads_the_requisition_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_LIVE_URL, text=_fixture("legacy_live.html"))
    url = (
        "https://career8.successfactors.com/career?company=amkor"
        "&career_ns=job_listing&career_job_req_id=29113"
    )

    result = SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job(url))

    assert result.requisition_id == "29113"


def test_legacy_url_without_a_requisition_sends_nothing(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        SuccessFactorsScraper(LEGACY_SLUG).get_details(_legacy_job(LEGACY_SLUG))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


# --- get_description -----------------------------------------------------------


def test_get_description_keeps_the_listing_text_without_a_request(httpx_mock) -> None:
    job = _job(description="From the feed.")

    assert SuccessFactorsScraper(SITE).get_description(job) == "From the feed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page_when_missing(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, text=_fixture("site_live.html"))
    job = _job(location=None)

    description = SuccessFactorsScraper(SITE).get_description(job)

    assert description is not None
    assert description.endswith("Very good command of German and English")
    assert (job.location, job.country_iso) == ("Zurich, CH", "CH")
    assert job.posted_at is None
    assert job.description is None


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("Thu Nov 19 00:00:00 UTC 2026", datetime(2026, 11, 19, tzinfo=UTC)),
        ("Thu Nov 19 02:00:00 UTC 2026", None),
        ("Thu Nov 19 02:01:00 UTC 2026", None),
    ],
)
def test_the_time_of_a_scheduled_repost_is_not_a_posting_date(httpx_mock, written, expected) -> None:
    page = _fixture("site_live.html").replace("Thu Nov 19 02:00:00 UTC 2026", written)
    httpx_mock.add_response(url=LIVE_URL, text=page)

    assert SuccessFactorsScraper(SITE).get_details(_job()).posted_at == expected


def test_a_page_clears_only_the_repost_time_it_gives(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_URL, text=_fixture("site_live.html"), is_reusable=True)
    reposted, fed = datetime(2026, 11, 19, 2, tzinfo=UTC), datetime(2026, 11, 3, tzinfo=UTC)

    assert SuccessFactorsScraper(SITE).get_details(_job(posted_at=reposted)).posted_at is None
    assert SuccessFactorsScraper(SITE).get_details(_job(posted_at=fed)).posted_at == fed


def test_get_description_fills_the_missing_requisition_place_and_date(httpx_mock) -> None:
    httpx_mock.add_response(url=AHOLD_URL, text=_fixture("legacy_row_brand_place.html"))
    job = _ahold_job()

    description = SuccessFactorsScraper(AHOLD_SLUG).get_description(job)

    assert description == "pt cake deco"
    assert (job.location, job.country_iso) == ("Augusta, GA", "US")
    assert job.posted_at == AHOLD_POSTED_AT
    assert job.description is None


def test_get_description_keeps_the_listing_location_and_fills_the_country(httpx_mock) -> None:
    httpx_mock.add_response(url=AHOLD_URL, text=_fixture("legacy_row_brand_place.html"))
    job = _ahold_job(location="Augusta, Georgia")

    SuccessFactorsScraper(AHOLD_SLUG).get_description(job)

    assert (job.location, job.country_iso) == ("Augusta, Georgia", "US")


def test_get_description_keeps_the_listing_country_and_date(httpx_mock) -> None:
    httpx_mock.add_response(url=AHOLD_URL, text=_fixture("legacy_row_brand_place.html"))
    posted = datetime(2026, 12, 18, tzinfo=UTC)
    job = _ahold_job(country_iso="CA", posted_at=posted)

    SuccessFactorsScraper(AHOLD_SLUG).get_description(job)

    assert job.location == "Augusta, GA"
    assert (job.country_iso, job.posted_at) == ("CA", posted)


def test_get_description_leaves_a_removed_requisition_unchanged(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_CLOSED_URL, text=_fixture("legacy_closed.html"))
    job = _legacy_job(LEGACY_CLOSED_URL, ats_id="amkor:29023")
    before = job.model_copy(deep=True)

    assert SuccessFactorsScraper(LEGACY_SLUG).get_description(job) is None
    assert job == before


@pytest.mark.parametrize(
    "answer",
    [
        {"text": _fixture("site_closed.html")},
        {"status_code": 429, "text": "Too Many Requests"},
    ],
)
def test_get_description_is_none_when_the_page_is_not_the_posting(httpx_mock, answer) -> None:
    httpx_mock.add_response(url=CLOSED_URL, **answer)
    job = _job(CLOSED_URL)
    before = job.model_copy(deep=True)

    assert SuccessFactorsScraper(SITE).get_description(job) is None
    assert job == before
