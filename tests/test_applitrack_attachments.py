from __future__ import annotations

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.scrapers import AppliTrackScraper
from tests._pdf import pdf

TENANT = "hertford"
LISTING_URL = "https://www.applitrack.com/hertford/onlineapp/JobPostings/Output.asp?all=1"
FILES = "https://www.applitrack.com/hertford/onlineapp/1BrowseFile.aspx?id="
DUTIES = [
    "Mechanic I",
    "The mechanic keeps the district's buses safe and",
    "ready for the road.",
    "Duties include brake work, oil changes and inspections of",
    "every bus in the fleet.",
    "Reports to the transportation director.",
]
DUTIES_TEXT = (
    "Mechanic I\n"
    "The mechanic keeps the district's buses safe and ready for the road.\n"
    "Duties include brake work, oil changes and inspections of every bus in the fleet.\n"
    "Reports to the transportation director."
)


def _posting(
    job_id: str = "287",
    *,
    text: str | None = "<p>See attached job description</p><p>Starting pay is $21.64 per hour.</p>",
    label: str = "",
    files: tuple[tuple[str, str], ...] = (("78", "Mechanic I.docx"),),
) -> str:
    """A posting as the listing shows one without a ``DescriptionText``."""
    shown = (
        f"{label}<span class=\"normal\">{text}</span>" if text is not None else ""
    )
    attachments = (
        '<div class="AppliTrackJobPostingAttachments">Attachment(s):<ul>'
        + "".join(
            f'<li><a rel="nofollow" target="_blank" href="{_href(ref)}">{name}</a></li>'
            for ref, name in files
        )
        + "</ul></div>"
        if files
        else ""
    )
    return (
        f"<ul class='postingsList' id='p{job_id}_'>"
        "<table class='title'><tr>"
        f"<td id='wrapword'>Mechanic I</td><td>JobID: {job_id}</td>"
        "</tr></table>"
        "<li><span class='label'>Position Type:</span><br/>"
        "<span class='normal'>Transportation/</span></li>"
        "<li><span class=\"label\" >Date Posted:</span><br/>"
        "<span class=\"normal\">7/9/2026</span></li>"
        f"<span>&nbsp&nbsp</span>{shown}"
        "<br /><img src='https://www.applitrack.com/clear.gif' height=8><br />"
        f"{attachments}"
        "I thought you would be interested in an employment opportunity I "
        "found at Hertford County Schools. The position is Mechanic I."
        "</ul>"
    )


def _href(ref: str) -> str:
    return ref if "/" in ref else FILES + ref


def _payload(*postings: str) -> str:
    return (
        "document.write('<div id=\"AppliTrackOutput\">"
        f"Viewing All Types&nbsp;(<b>{len(postings)}</b> openings)"
        f"{''.join(postings)}</div>');"
    )


def _file(httpx_mock, ref: str, data: bytes, content_type: str = "application/pdf") -> None:
    httpx_mock.add_response(url=_href(ref), content=data, headers={"Content-Type": content_type})


@pytest.mark.parametrize("label", ["", '<span class="label" >Description:</span><br />&nbsp;&nbsp;'])
def test_text_shown_without_a_toggle_is_the_description(httpx_mock, label: str) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(text="<p>CDL required.</p><p>Hours are 6-9 am.</p>", label=label, files=())),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.description == "CDL required.\nHours are 6-9 am."
    assert "attachments" not in (job.raw or {})


def test_the_page_break_script_is_not_part_of_the_listing_text(httpx_mock) -> None:
    page_breaks = (
        "');\nfunction setUpPageBreaks(){h = 0; try{}catch(ex){}}\nvar h = 0\n"
        'setTimeout("setUpPageBreaks()",100)\ndocument.write(\''
    )
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(text=f"{page_breaks}<p>CDL required.</p>", files=())),
    )

    assert AppliTrackScraper(TENANT).fetch()[0].description == "CDL required."


def test_reads_the_attached_pdf_after_the_listing_text(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))
    _file(httpx_mock, "78", pdf(DUTIES))

    job = AppliTrackScraper(TENANT).fetch()[0]

    # The line that only points to the file is left out.
    assert job.description == f"Starting pay is $21.64 per hour.\n\n{DUTIES_TEXT}"
    assert (job.raw or {})["attachments"] == [{"name": "Mechanic I", "url": FILES + "78"}]


def test_only_the_sentences_pointing_to_the_files_are_left_out(httpx_mock) -> None:
    text = (
        "<p>See attached job description. This is a 0.5 FTE position requiring a CDL.</p>"
        "<p>Applicants must attach a valid license and three references.</p>"
        "<p>Resumes must be attached to the online application.</p>"
    )
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting(text=text)))
    _file(httpx_mock, "78", pdf(DUTIES))

    assert AppliTrackScraper(TENANT).fetch()[0].description == (
        "This is a 0.5 FTE position requiring a CDL.\n"
        "Applicants must attach a valid license and three references.\n"
        "Resumes must be attached to the online application.\n\n"
        f"{DUTIES_TEXT}"
    )


def test_listing_only_mode_reads_no_attachment(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(), _posting("288", text="<p>Apply online.</p>", files=())),
    )

    jobs = AppliTrackScraper(TENANT, include_descriptions=False).fetch()

    assert [job.description for job in jobs] == [None, "Apply online."]
    assert (jobs[0].raw or {})["listing_text"] == (
        "See attached job description\nStarting pay is $21.64 per hour."
    )
    assert len(httpx_mock.get_requests()) == 1


def test_get_description_reads_the_attachments_of_one_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))
    scraper = AppliTrackScraper(TENANT, include_descriptions=False)
    job = scraper.fetch()[0]
    _file(httpx_mock, "78", pdf(DUTIES))

    assert scraper.get_description(job) == f"Starting pay is $21.64 per hour.\n\n{DUTIES_TEXT}"


def test_replacing_an_attachment_drops_only_the_old_description(httpx_mock) -> None:
    def detail(ref: str) -> str:
        posting = _posting(files=((ref, "Mechanic I.docx"),)).replace("'", r"\'")
        return f"document.write('{posting}');"

    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))
    _file(httpx_mock, "78", pdf(DUTIES))
    scraper = AppliTrackScraper(TENANT)
    [job] = scraper.fetch()
    url = str(job.url).replace("/view.asp?", "/Output.asp?")
    httpx_mock.add_response(url=url, text=detail("78"))
    assert scraper.get_details(job).description == job.description

    httpx_mock.add_response(url=url, text=detail("79"))
    read = scraper.get_details(job)
    assert read.description is None
    assert DUTIES_TEXT in job.description
    assert len(httpx_mock.get_requests()) == 4
    _file(httpx_mock, "79", pdf([*DUTIES, "A current driving licence is required."]))
    assert "A current driving licence is required." in scraper.get_description(read)
    assert str(httpx_mock.get_requests()[-1].url) == FILES + "79"


def test_get_description_fails_when_a_file_cannot_be_read(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))
    scraper = AppliTrackScraper(TENANT, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=FILES + "78", status_code=500, is_reusable=True)

    with pytest.raises(ScraperError):
        scraper.get_description(job)


def test_a_listing_keeps_its_postings_when_a_file_cannot_be_read(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))
    httpx_mock.add_response(url=FILES + "78", status_code=500, is_reusable=True)

    jobs = AppliTrackScraper(TENANT).fetch()

    assert [job.description for job in jobs] == [None]


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (pdf([]), "application/pdf"),
        (b"Unable to log into your application. Error code 100.", "text/html"),
    ],
)
def test_a_scan_or_an_error_page_gives_only_the_listing_text(
    httpx_mock, data: bytes, content_type: str
) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))
    _file(httpx_mock, "78", data, content_type)

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.description == "Starting pay is $21.64 per hour."


def test_a_file_that_is_only_pointed_to_and_unreadable_gives_no_description(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL, text=_payload(_posting(text="<p>Please see the attachment.</p>"))
    )
    _file(httpx_mock, "78", pdf([]))

    assert AppliTrackScraper(TENANT).fetch()[0].description is None


def test_documents_besides_the_posting_are_not_read(httpx_mock) -> None:
    files = (("90", "Job Family 1A Salary Schedule 2026-2027.pdf"), ("78", "Mechanic I.docx"))
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting(text=None, files=files)))
    _file(httpx_mock, "78", pdf(DUTIES))

    assert AppliTrackScraper(TENANT).fetch()[0].description == DUTIES_TEXT


def test_several_files_are_each_headed_by_their_name(httpx_mock) -> None:
    files = (("78", "Mechanic I.pdf"), ("79", "Bus Shop"))
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting(text=None, files=files)))
    _file(httpx_mock, "78", pdf(DUTIES))
    _file(httpx_mock, "79", pdf(["Bus Shop", *DUTIES[1:]]))

    assert AppliTrackScraper(TENANT).fetch()[0].description == (
        f"Mechanic I\n{DUTIES_TEXT}\n\n"
        f"Bus Shop\n{DUTIES_TEXT.replace('Mechanic I', 'Bus Shop', 1)}"
    )


def test_only_the_file_named_as_the_job_description_is_read(httpx_mock) -> None:
    files = (("77", "Pedagogy Poster"), ("78", "Mechanic I - Job Description"))
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting(text=None, files=files)))
    _file(httpx_mock, "78", pdf(DUTIES))

    assert AppliTrackScraper(TENANT).fetch()[0].description == DUTIES_TEXT


def test_a_file_named_as_the_job_description_is_read_whatever_the_role(httpx_mock) -> None:
    files = (("77", "Benefits Handbook"), ("78", "Benefits Coordinator Job Description"))
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting(text=None, files=files)))
    _file(httpx_mock, "78", pdf(DUTIES))

    assert AppliTrackScraper(TENANT).fetch()[0].description == DUTIES_TEXT


def test_a_consortium_member_file_is_read_from_the_member_path(httpx_mock) -> None:
    href = (
        "https://www.applitrack.com/[phlaptsql3.aesopprod.com].northchicago"
        "/onlineapp/1BrowseFile.aspx?id=92662"
    )
    httpx_mock.add_response(
        url=LISTING_URL, text=_payload(_posting(text=None, files=((href, "Job description"),)))
    )
    _file(httpx_mock, "https://www.applitrack.com/northchicago/onlineapp/1BrowseFile.aspx?id=92662", pdf(DUTIES))

    assert AppliTrackScraper(TENANT).fetch()[0].description == DUTIES_TEXT


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.example/hertford/onlineapp/1BrowseFile.aspx?id=78",
        "http://www.applitrack.com/hertford/onlineapp/1BrowseFile.aspx?id=78",
        "https://www.applitrack.com/hertford/onlineapp/Login.aspx?id=78",
        "https://www.applitrack.com/hertford/onlineapp/1BrowseFile.aspx?id=78&next=evil",
    ],
)
def test_links_to_anything_but_a_board_file_are_not_followed(httpx_mock, href: str) -> None:
    httpx_mock.add_response(
        url=LISTING_URL, text=_payload(_posting(text="<p>Apply online.</p>", files=((href, "Flyer"),)))
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.description == "Apply online."
    assert "attachments" not in (job.raw or {})


def test_a_file_attached_to_many_postings_is_read_once(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL, text=_payload(_posting("287"), _posting("288"), _posting("289"))
    )
    _file(httpx_mock, "78", pdf(DUTIES))

    jobs = AppliTrackScraper(TENANT).fetch()

    assert {job.description for job in jobs} == {f"Starting pay is $21.64 per hour.\n\n{DUTIES_TEXT}"}
    assert len(httpx_mock.get_requests()) == 2
