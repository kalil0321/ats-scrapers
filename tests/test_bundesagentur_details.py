"""Bundesagentur ``get_details`` on answers shaped as the detail API gives
them: a live posting, one taken down (404 ``STELLENANGEBOT_NICHT_GEFUNDEN``)
and failures."""

from __future__ import annotations

import base64
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import BundesagenturScraper

REFERENCE = "10001-1004118581-S"
DETAIL = (
    "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service/pc/v4/jobdetails/"
    + base64.b64encode(REFERENCE.encode()).decode()
)
PAGE = f"https://www.arbeitsagentur.de/jobsuche/jobdetail/{REFERENCE}"
# The body of a 404 for a posting taken down, as the API sent it on 15 Dec 2026.
GONE_BODY = (
    '{\n  "timestamp" : "2026-12-15T19:19:24.233577180Z",\n'
    '  "messages" : [ {\n    "code" : "STELLENANGEBOT_NICHT_GEFUNDEN"\n  } ]\n}'
)


def _live() -> dict:
    return {
        "stellenangebotsart": "ARBEIT",
        "stellenangebotsTitel": "Reinigungskraft (m/w/d)",
        "stellenangebotsBeschreibung": "Reinigung von Büroräumen.",
        "arbeitszeitTeilzeitNachmittag": True,
        "arbeitszeitVollzeit": False,
        "vertragsdauer": "UNBEFRISTET",
        "stellenlokationen": [{
            "adresse": {
                "plz": "38108", "ort": "Braunschweig", "region": "NIEDERSACHSEN", "land": "DEUTSCHLAND",
            },
            "breite": 52.3050538,
            "laenge": 10.570343,
        }],
        "datumErsteVeroeffentlichung": "2026-12-07",
        "aenderungsdatum": "2026-12-09T07:48:37.553",
        "istBetreut": True,
        "hauptberuf": "Helfer/in - Reinigung",
        "firma": "Hentrich GmbH Gebäudereinigung",
        "allianzpartnerName": "arbeitsagentur.de",
        "referenznummer": REFERENCE,
    }


def _job(*, ats_id: str | None = REFERENCE) -> Job:
    """A job as a caller holds it from an earlier listing."""
    return Job(
        url=PAGE,
        title="Reinigungskraft",
        company="Hentrich",
        ats_type=ATSType.BUNDESAGENTUR,
        ats_id=ats_id,
        location="Braunschweig",
        fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_live_posting_is_returned_filled_from_its_detail(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json=_live())
    job = _job()
    before = job.model_dump()

    result = BundesagenturScraper("bundesagentur").get_details(job)

    assert result.title == "Reinigungskraft (m/w/d)"
    assert result.company == "Hentrich GmbH Gebäudereinigung"
    assert result.description == "Reinigung von Büroräumen."
    assert result.location == "38108 Braunschweig, Niedersachsen, Deutschland"
    assert result.locations == [
        JobLocation(
            label="38108 Braunschweig, Niedersachsen, Deutschland",
            city="Braunschweig",
            region="Niedersachsen",
            country_iso="DE",
        )
    ]
    assert result.country_iso == "DE"
    assert result.employment_type == "PART_TIME"
    assert result.engagement_type == "permanent"
    assert result.posted_at == datetime(2026, 12, 7)
    assert result.raw is not None and result.raw["allianzpartnerName"] == "arbeitsagentur.de"
    assert result.fetched_at is not None and result.fetched_at > job.fetched_at
    assert result.global_id == f"bundesagentur:{REFERENCE}"
    assert job.model_dump() == before
    request = httpx_mock.get_request()
    assert request is not None and request.headers["X-API-Key"] == "jobboerse-jobsuche"


def test_live_posting_is_read_from_its_job_search_url_alone(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json=_live())

    result = BundesagenturScraper("bundesagentur").get_details(_job(ats_id=None))

    assert result.ats_id == REFERENCE
    assert str(result.url) == PAGE


def test_posting_taken_down_is_a_404_with_the_api_error_code(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL, status_code=404, text=GONE_BODY, headers={"Content-Type": "application/json"}
    )

    with pytest.raises(DetailFetchError) as excinfo:
        BundesagenturScraper("bundesagentur").get_details(_job())

    error = excinfo.value
    assert error.status_code == 404
    assert error.error_code == "STELLENANGEBOT_NICHT_GEFUNDEN"
    assert error.url == DETAIL
    assert error.body is not None and "STELLENANGEBOT_NICHT_GEFUNDEN" in error.body
    assert len(httpx_mock.get_requests()) == 1


def test_a_refusal_is_not_read_again_through_another_route(httpx_mock) -> None:
    import ats_scrapers.scrapers.bundesagentur as ba

    httpx_mock.add_response(url=DETAIL, status_code=403)
    scraper = BundesagenturScraper("bundesagentur", proxies=[None, "http://a.example:3128"])

    with pytest.raises(DetailFetchError) as excinfo:
        scraper.get_details(_job())

    assert excinfo.value.status_code == 403
    assert excinfo.value.error_code is None
    assert len(httpx_mock.get_requests()) == 1
    # The refused route rests: the next posting goes through the other one.
    assert ba._pick_route(scraper._resting_until) == 1
    assert scraper.detail_failures == {"403": 1}


def test_after_a_refusal_the_next_posting_goes_through_a_retry_route(httpx_mock) -> None:
    routes: list[int] = []

    def serve(request: httpx.Request) -> httpx.Response:
        routes.append(request.extensions["route"])
        return httpx.Response(403) if len(routes) == 1 else httpx.Response(200, json=_live())

    httpx_mock.add_callback(serve, url=DETAIL, is_reusable=True)
    scraper = BundesagenturScraper("bundesagentur", proxy="http://a.example:3128")
    scraper.retry_routes = ["http://b.example:3128"]

    with pytest.raises(DetailFetchError):
        scraper.get_details(_job())
    scraper.get_details(_job())

    assert routes == [0, 1]


def test_a_network_error_has_no_status_and_is_not_sent_again(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("proxy down"), url=DETAIL)
    scraper = BundesagenturScraper("bundesagentur", proxies=[None, "http://a.example:3128"])

    with pytest.raises(DetailFetchError) as excinfo:
        scraper.get_details(_job())

    assert excinfo.value.status_code is None
    assert isinstance(excinfo.value.__cause__, httpx.ConnectError)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"text": "<html>maintenance</html>"}, "non-JSON"),
        ({"json": {**_live(), "referenznummer": "10001-1-S"}}, "does not name it"),
        ({"json": {"stellenangebotsBeschreibung": "Text."}}, "does not name it"),
        ({"json": {**_live(), "stellenangebotsTitel": None, "hauptberuf": None}}, "without a title"),
    ],
)
def test_an_answer_that_is_not_the_posting_fails(httpx_mock, answer, reason) -> None:
    httpx_mock.add_response(url=DETAIL, **answer)

    with pytest.raises(DetailFetchError, match=reason) as excinfo:
        BundesagenturScraper("bundesagentur").get_details(_job())

    assert excinfo.value.status_code == 200


def test_a_job_without_a_reference_sends_nothing(httpx_mock) -> None:
    job = _job(ats_id=None).model_copy(update={"url": "https://www.arbeitsagentur.de/jobsuche/"})

    with pytest.raises(DetailFetchError, match="no reference number") as excinfo:
        BundesagenturScraper("bundesagentur").get_details(job)

    assert excinfo.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_the_paced_route_carries_the_detail(httpx_mock) -> None:
    class _Pacer:
        starts = 0

        def expected_wait(self, url: str) -> float:
            return 0.0

        def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
            self.starts += 1

    httpx_mock.add_response(url=DETAIL, json=_live())
    pacer = _Pacer()
    scraper = BundesagenturScraper("bundesagentur", pacers=[pacer], include_descriptions=False)

    scraper.get_details(_job())

    assert pacer.starts == 1
