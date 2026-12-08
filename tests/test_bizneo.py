from __future__ import annotations

import asyncio
import logging
import socket

import httpx
import pytest

from ats_scrapers import resolve
from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import BizneoScraper, bizneo
from ats_scrapers.scrapers.base import ScraperRegistry

OWN = "https://empleo.lactalis.es"
LIST = f"{OWN}/jobs"
VENDOR = "https://jobs.aireuropaexpress.bizneo.cloud"
JOB_PAGE = f"{OWN}/jobs/beca-departamento-de-produccion"


def _card(slug: str, title: str, *details: str, host: str = OWN, category: str | None = None, grid: bool = False) -> str:
    spans = (f'<span class="aggregation">{category}</span>' if category else "") + "".join(
        f"<span>\n {detail}\n </span>" for detail in details
    )
    kind = "job-card card-grid-image" if grid else "job-card"
    return (
        f'<a class="{kind}" target="_blank" rel="noopener noreferrer" href="{host}/jobs/{slug}">'
        '<div class="job-logo-wrapper"><img alt="" src="https://assets.bizneo.com/default.png" /></div>'
        f'<div class="content"><div class="info"><div class="title">{title}</div>'
        f'<div class="details">{spans}</div></div>'
        '<span class="button ghost is-square is-small job-details-button">'
        '<i class="huge-icon huge-arrow-right-02-stroke-standard is-xsmall text-current "></i></span>'
        "</div></a>"
    )


def _list(cards: list[str], *, pages: int = 1, name: str = "Lactalis Iberia") -> str:
    pager = "".join(f'<li><a class="" href="/jobs?page={n}">{n}</a></li>' for n in range(2, pages + 1))
    return (
        f"<!DOCTYPE html><html lang=\"es\"><head><title>{name}</title></head>"
        '<body class="career-site headhunter_jobs index bg-beige-50"><main><section class="jobs">'
        '<div id="jobs-header" class="jobs-header"><h2 class="title">Ofertas de empleo</h2></div>'
        '<div id="job-board" class="job-board"><div class="job-collection list">'
        f'{"".join(cards)}</div>'
        f'<div hx-boost="true"><ul class="pagination"><li><a class="active" href="#">1</a></li>{pager}</ul></div>'
        "</div></section></main></body></html>"
    )


def _row(icon: str, label: str, *values: str) -> str:
    spans = "".join(f'<span class="font-bold text-xl">{value}</span>' for value in values)
    return (
        f'<div title="{label}" class="flex items-center gap-4 p-4">'
        f'<i class="huge-icon huge-{icon} is-small text-current "></i>'
        f'<div class="flex flex-wrap gap-x-4 gap-y-1">{spans}</div></div>'
    )


DEFAULT_ROWS = (
    _row("location-01-stroke-rounded", "Ubicación", "Villarrobledo")
    + _row("coins-01-stroke-rounded", "Salario", "38.000 € - 45.000 €", "Bruto/año")
    + _row("folder-01-stroke-rounded", "Categoría", "Calidad, producción e I+D")
    + _row("structure-folder-stroke-rounded", "Subcategoría", "Gestión de productos")
    + _row("clock-01-stroke-rounded", "Jornada laboral", "Completa")
    + _row("laptop-stroke-rounded", "Modalidad de trabajo", "Presencial")
    + _row("layers-01-stroke-rounded", "Nivel profesional", "Becario-Prácticas")
    + _row("departement-stroke-rounded", "Departamento", "Otros")
)


def _job_page(
    title: str = "Beca departamento de producción ",
    *,
    employer: str = "Lactalis",
    rows: str = DEFAULT_ROWS,
    body: str = "<p><strong>¿Por qué LACTALIS?</strong></p><ul><li>Toma de muestras.</li></ul>",
) -> str:
    return (
        f'<!DOCTYPE html><html lang="es"><head><title>{employer} | {title.strip()}</title></head>'
        '<body class="career-site headhunter_jobs show bg-beige-50"><main>'
        '<section id="job-show-section"><div id="job-details">'
        f'<aside><div class="card"><div class="flex-1 min-w-0">{rows}</div></div>'
        '<button data-copy-clipboard="x" data-copy-clipboard-alert="Enlace copiado"><span>Copiar</span></button></aside>'
        '<div class="content flex-1"><div class="card"><div class="flex-1 min-w-0 flex flex-col gap-4 p-2">'
        f'<h1 class="text-[28px]">\n {title}\n </h1>'
        '<span class="tag"><span>Publicada <i>12 de Noviembre</i></span></span>'
        f'<div class="flex flex-col gap-6"><div class="general-content">{body}</div></div>'
        '<div class="flex flex-col gap-6"><p class="font-bold text-[28px]">Requisitos mínimos</p>'
        '<div class="general-content"><ul><li>Nivel medio de inglés.</li></ul></div></div>'
        "</div></div></div></div>"
        '<div id="job-inscription" hx-get="/registration/new?job_id=beca-departamento-de-produccion"></div>'
        "</section></main></body></html>"
    )


MISSING_PAGE = (
    '<!DOCTYPE html><html lang="es"><head><title>Bizneo</title></head><body>'
    "<h1>Página no encontrada</h1><p>Lo sentimos, la página solicitada no está disponible.</p></body></html>"
)


def test_registry_and_addresses_resolve_bizneo() -> None:
    assert ScraperRegistry.get(ATSType.BIZNEO) is BizneoScraper
    resolved = resolve_careers_url("https://sivsa.bizneo.cloud/jobs/envianos-tu-cv")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.BIZNEO, "sivsa")
    resolved = resolve_careers_url(f"{VENDOR}/jobs?page=2")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.BIZNEO, VENDOR)
    for platform in (
        "https://ats.bizneo.cloud", "https://www.bizneo.cloud", "https://jobs.staging.bizneo.cloud",
        "https://www.sivsa.bizneo.cloud", "https://career-demo.bizneo.cloud",
    ):
        assert resolve_careers_url(platform) is None


def test_the_resolver_and_the_scraper_skip_the_same_hosts() -> None:
    assert resolve._BIZNEO_PLATFORM_LABELS == bizneo._PLATFORM_LABELS
    assert resolve._BIZNEO_TEST_ZONES == bizneo._TEST_ZONES


@pytest.mark.parametrize(
    ("slug", "host"),
    [
        ("sivsa", "sivsa.bizneo.cloud"),
        ("https://SIVSA.bizneo.cloud/jobs", "sivsa.bizneo.cloud"),
        (OWN, "empleo.lactalis.es"),
        (f"{OWN}:443/jobs?page=2", "empleo.lactalis.es"),
        ("https://empleo.firsthunting.es.careers.ats.bizneo.cloud", "empleo.firsthunting.es.careers.ats.bizneo.cloud"),
    ],
)
def test_reads_the_site_host_from_its_name_or_address(slug: str, host: str) -> None:
    assert BizneoScraper(slug).host == host


@pytest.mark.parametrize(
    "slug",
    [
        "", "www", "ats", "staging", "evil.com/x",
        "http://empleo.lactalis.es", "ftp://empleo.lactalis.es",
        "https://127.0.0.1", "https://[::1]", "https://169.254.169.254/latest", "https://localhost",
        "https://empleo.lactalis.es:8443", "https://user:secret@empleo.lactalis.es",
        "https://ats.bizneo.cloud", "https://jobs.staging.bizneo.cloud",
    ],
)
def test_rejects_an_address_that_is_not_a_public_site(slug: str) -> None:
    with pytest.raises(ScraperError):
        BizneoScraper(slug)


def test_reads_a_site_list(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _card("beca-departamento-de-produccion", "Beca departamento de producción ", "Villarrobledo", "Presencial",
              category="Calidad"),
        _card("marketing-manager-57b2387f-23db-4595-a7a6-2e422e120a68", "MARKETING MANAGER", "Cornellà de Llobregat",
              "Híbrido", grid=True),
        _card("analista-remoto", "Analista", "Remoto"),
    ]))

    first, second, third = BizneoScraper(OWN, include_descriptions=False).fetch()

    assert first.global_id == "bizneo:empleo.lactalis.es/beca-departamento-de-produccion"
    assert str(first.url) == JOB_PAGE
    assert (first.title, first.company, first.location) == (
        "Beca departamento de producción", "Lactalis Iberia", "Villarrobledo",
    )
    assert (first.job_category, first.workplace_type, first.is_remote) == ("Calidad", "onsite", False)
    assert first.description is None
    assert second.ats_id == "empleo.lactalis.es/marketing-manager-57b2387f-23db-4595-a7a6-2e422e120a68"
    assert (second.location, second.workplace_type) == ("Cornellà de Llobregat", "hybrid")
    assert (third.location, third.workplace_type, third.is_remote) == (None, "remote", True)
    assert len(httpx_mock.get_requests()) == 1


def test_a_given_name_is_the_company_until_the_job_page_names_one(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", "A", "Madrid")], name="Ofertas"))

    (job,) = BizneoScraper(OWN, company_name=" Lactalis  Iberia ", include_descriptions=False).fetch()

    assert job.company == "Lactalis Iberia"


def test_a_job_listed_on_a_bizneo_cloud_site_is_read_and_named_there(httpx_mock) -> None:
    slug = "tripulantes-de-cabina-de-pasajeros-air-europa-express-base-madrid"
    httpx_mock.add_response(url=LIST, text=_list([_card(slug, "Tripulantes de Cabina", "Madrid", host=VENDOR)]))
    httpx_mock.add_response(url=f"{VENDOR}/jobs/{slug}", text=_job_page("Tripulantes de Cabina", employer="Air Europa Express"))

    (job,) = BizneoScraper(OWN).fetch()

    assert job.ats_id == f"jobs.aireuropaexpress.bizneo.cloud/{slug}"
    assert str(job.url) == f"{VENDOR}/jobs/{slug}"
    assert job.company == "Air Europa Express"


def test_skips_cards_that_are_not_jobs_of_the_site(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _card("a", "A", "Madrid"),
        _card("b", "B", host="https://evil.example"),
        _card("c", "C", host="http://empleo.lactalis.es"),
        _card("d", "D", host="https://empleo.lactalis.es:8443"),
        _card("e", "E", host="https://ats.bizneo.cloud"),
        _card("f/apply", "F"),
        _card("g", "  "),
        _card("Mayúsculas", "H"),
    ]))

    jobs = BizneoScraper(OWN, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["empleo.lactalis.es/a"]


def test_reads_only_the_job_board(httpx_mock) -> None:
    page = _list([_card("a", "A")]).replace(
        "<main>", f'<main><a class="job-card" href="{OWN}/jobs/featured">Destacada</a>'
    )
    httpx_mock.add_response(url=LIST, text=page)

    assert [job.ats_id for job in BizneoScraper(OWN, include_descriptions=False).fetch()] == ["empleo.lactalis.es/a"]


def test_turns_every_page_and_keeps_a_job_once(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", "A"), _card("b", "B")], pages=3))
    httpx_mock.add_response(url=f"{LIST}?page=2", text=_list([_card("b", "B"), _card("c", "C")], pages=3))
    httpx_mock.add_response(url=f"{LIST}?page=3", text=_list([_card("d", "D")], pages=3))

    jobs = BizneoScraper(OWN, include_descriptions=False).fetch()

    assert [job.ats_id.split("/")[1] for job in jobs if job.ats_id] == ["a", "b", "c", "d"]


def test_reads_the_page_count_from_the_pager_only(httpx_mock) -> None:
    page = _list([_card("a", "A")]).replace("</main>", '<a href="/blog?page=9">Blog</a></main>')
    httpx_mock.add_response(url=LIST, text=page)

    assert len(BizneoScraper(OWN, include_descriptions=False).fetch()) == 1


def test_a_list_with_too_many_pages_fails(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(bizneo, "MAX_PAGES", 2)
    httpx_mock.add_response(url=LIST, text=_list([_card("a", "A")], pages=3))

    with pytest.raises(ScraperError, match="more than 2 pages"):
        BizneoScraper(OWN).fetch()


@pytest.mark.parametrize(
    "title",
    [
        "Autocandidatura", "AUTOCANDIDATURA - Únete a Azzar Group", "Candidatura espontánea",
        "Candidatura expontánea", "Envíanos tu CV", "¿No encuentras tu perfect match? Déjanos tu CV",
        "Déjanos tu hoja de vida", "Banco de Talentos", "Deixe aqui o seu currículo",
        "¿Quieres trabajar con nosotros? Aplica aquí", "Trabaja con Nosotros | KrediYA Costa Rica",
        "¡Únete a nuestro equipo!", "UNEIX-TE AL NOSTRE EQUIP / JOIN WITH US", "Vols treballar a les nostres botigues?",
        "Envíenos su CV", "Candidatura spontanea", "Candidature spontanée Soft", "Junte-se à wecamp Portugal",
        "BOLSA DE EMPLEO PERMANENTE DOCENTES", "Cadastre seu currículo aqui", "PRUEBA - Administrativo/a",
        "Banco Currículos Cattis Medical", "Base de Talento Oxfam – Coordinación", "Trabaja con nosotr@s",
        "¿No encuentras ninguna oferta acorde a tu perfil? Aplica aquí.", "¡Sumate a nuestro Equipo!",
        "¡Queremos conocerte!", "Join to the team - Open positions", "Trabaja con nosotros/as (España)",
        "[Pruebas] ¡Únete a nuestro equipo!", "Join Our Talent Community", "No encuentras trabajo para ti?",
        "Self-Application: Join Our MiiN Store Teams!", "Oferta Espontánea", "Únéte a nuestro equipo",
        "Data Talent Pool – Perfiles de Datos", "Programa de Referidos I2B TECH.-", "TREBALLA AMB NOSALTRES",
        "¿No hay una oferta acorde a tu perfil? Inscríbete", "Work with us", "¿No hay match? ¡Cuéntanos igual!",
        "None of our openings match your interests? Send us your resume!", "Parli italiano? ¡Déjanos conocerte!",
        "Laissez-nous votre CV", "Submit your CV", "Voluntariado Contra el Cáncer - Salamanca", "Envia el teu CV!",
        "Candidatura Libre", "En GF Hoteles ¡Buscamos Tu Talento!", "Interested in Working With Us", "AUTOCANDIDATURE", "Spontaneous Applications", "Candidaturas Espontâneas",
        "TEST", "Analista de Gestión Humana - Prueba", "Consultor(a) de Control-M (teste)", "Borsa de talent - Oficines",
        "Enviar CV", "JCC Autocandidaturas 2026", "PUESTOS EN OBRA (AUTO CANDIDATURA)", "General Application",
        "Aquí puedes hacernos llegar tu Cv.", "Hostelería Isla Canela#envíanostuCV", "LEAVE US YOUR CV",
        "Envie-nos o seu CV para Portugal!", "Can't Find your Job Offer? Apply Here",
        "Si tu perfil no se ajusta a ninguna de nuestras vacantes, ¡postúlate aquí!", "¿Te interesa trabajar con nosotros?",
        "Spontaneous Candidature", "¡Inscríbete aquí!", "Trabaja en Record Go", "Vem Trabalhar Connosco na Bresfor",
        "Trabaja con nosotros en O7 Hotels - Hotel Colombo", "Buscamos Talento. ¡Únete a nuestro equipo!",
        "¿Eres freelance? ¡Únete a nosotros!", "Evento: Lidera tu futuro en el sector inmobiliario de lujo",
        "JORNADA DE CAPTACIÓN DE TALENTO H10 HOTELS", 'Internal Referral Program ("Bring More Talent")',
        "Plexus - Candidatos referenciados", "BANCO - Consultor(a) SAP Basis", "[Talentos] Dev Backend .NET - Pleno (IA)",
        "Base de Datos - Soldador/a", "Bolsa empleo - Asistentes personales", "Perfiles técnicos - Ingeniería Naval",
        "JOIN ZEPO & GROW WITH US", "Join our eseOese jobs", "Candidati come impresa partner nei nostri cantieri",
        "Offerta prova", "Oferta de prueba",
    ],
)
def test_leaves_out_open_applications(httpx_mock, title: str) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", title), _card("b", "Responsable de Candidaturas")]))

    jobs = BizneoScraper(OWN, include_descriptions=False).fetch()

    assert [job.title for job in jobs] == ["Responsable de Candidaturas"]


@pytest.mark.parametrize(
    "title",
    ["Trabajador social", "Pasantía en Gestión de Talento", "Médico/a especialista en medicina del trabajo",
     "TELEOPERADOR/A (Teletrabajo)", "Técnico/a de RRHH Generalista", "Test Engineer", "Técnico de pruebas - QA",
     "¡Trabaja con nosotros como Asesor/a Energético!", "¡Únete a Oxfam Intermón! Captador/a F2F (890 € bruto/mes)",
     "Técnico/a de Voluntariado", "Hardware Test Engineer", "Administrador/a Base de Datos - DBA",
     "Bolsa de Investigação (BI)", "Técnico/a de Selección y Talento", "Trabajador/a Social en Emergencias sociales",
     "QA Tester – Pruebas manuales y automatización (Playwright, Postman, CI/CD)",
     "Join our team as Senior Software Engineer"],
)
def test_keeps_jobs_that_only_mention_work_or_talent(httpx_mock, title: str) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", title)]))

    assert [job.title for job in BizneoScraper(OWN, include_descriptions=False).fetch()] == [title]


def test_an_empty_site_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([]))

    assert BizneoScraper(OWN).fetch() == []


def test_a_site_with_only_an_open_application_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", "Autocandidatura")]))

    assert BizneoScraper(OWN).fetch() == []


def test_a_list_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", "  ")]))

    with pytest.raises(ScraperError, match="none could be read"):
        BizneoScraper(OWN).fetch()


def test_follows_a_redirect_within_the_host(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, status_code=301, headers={"location": "/jobs/"})
    httpx_mock.add_response(url=f"{LIST}/", text=_list([_card("a", "A")]))

    assert len(BizneoScraper(OWN, include_descriptions=False).fetch()) == 1


@pytest.mark.parametrize(
    "location",
    [
        "https://www.lactalis.es/empleo", "http://empleo.lactalis.es/jobs",
        "https://empleo.lactalis.es:8443/jobs", "http://169.254.169.254/latest/meta-data", "",
        "https://empleo.lactalis.es:99999/jobs",
    ],
)
def test_a_redirect_off_the_host_is_a_site_that_moved(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=LIST, status_code=302, headers={"location": location})

    with pytest.raises(CompanyNotFoundError, match="redirects"):
        BizneoScraper(OWN).fetch()

    assert len(httpx_mock.get_requests()) == 1


def test_endless_redirects_within_the_host_fail(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, status_code=302, headers={"location": "/jobs"}, is_reusable=True)

    with pytest.raises(ScraperError, match="redirects more than"):
        BizneoScraper(OWN).fetch()


def test_a_site_without_a_job_list_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, status_code=404, text=MISSING_PAGE)

    with pytest.raises(CompanyNotFoundError):
        BizneoScraper(OWN).fetch()


def test_a_host_that_does_not_resolve_is_not_found(httpx_mock) -> None:
    try:
        raise httpx.ConnectError("connect failed") from socket.gaierror(
            socket.EAI_NONAME, "Name or service not known"
        )
    except httpx.ConnectError as exc:
        httpx_mock.add_exception(exc, url=LIST, is_reusable=True)

    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        BizneoScraper(OWN).fetch()


def test_a_page_that_is_not_a_job_list_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text="<html><title>Iniciar sesión</title></html>")

    with pytest.raises(ScraperError, match="not a job list"):
        BizneoScraper(OWN).fetch()


def test_a_missing_later_page_is_an_error_not_a_gone_site(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("a", "A")], pages=2))
    httpx_mock.add_response(url=f"{LIST}?page=2", status_code=404, text=MISSING_PAGE)

    with pytest.raises(ScraperError) as raised:
        BizneoScraper(OWN).fetch()

    assert not isinstance(raised.value, CompanyNotFoundError)


def test_a_failed_page_ends_the_read_with_no_page_read_left_running(monkeypatch) -> None:
    started: list[int] = []
    finished: list[int] = []

    async def page(self, fetch, number: int) -> str:
        started.append(number)
        if number == 1:
            return _list([_card("a", "A")], pages=6)
        if number == 2:
            raise ScraperError("page 2 failed")
        await asyncio.sleep(0.05)
        finished.append(number)
        return _list([_card(str(number), "B")])

    monkeypatch.setattr(BizneoScraper, "_page", page)

    async def read_then_wait() -> None:
        with pytest.raises(ScraperError, match="page 2 failed"):
            await BizneoScraper(OWN, include_descriptions=False).afetch()
        await asyncio.sleep(0.2)

    asyncio.run(read_then_wait())

    assert started[:2] == [1, 2]
    assert finished == []


def test_reads_the_job_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _card("beca-departamento-de-produccion", "BECA", "Madrid", "Remoto", category="Calidad"),
    ]))
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page())

    (job,) = BizneoScraper(OWN).fetch()

    assert job.title == "Beca departamento de producción"
    assert job.company == "Lactalis"
    assert job.description == (
        "¿Por qué LACTALIS?\nToma de muestras.\n\nRequisitos mínimos\nNivel medio de inglés."
    )
    assert (job.location, job.job_category, job.department) == ("Villarrobledo", "Calidad, producción e I+D", "Otros")
    assert (job.employment_type, job.workplace_type, job.is_remote) == ("FULL_TIME", "onsite", False)
    assert job.salary_summary == "38.000 € - 45.000 € Bruto/año"
    assert job.posted_at is None


@pytest.mark.parametrize(
    ("employer", "company"),
    [("🌐CS: EnSuma", "EnSuma"), ("🌐Neolith", "Neolith"), ("(ABC) Corp", "(ABC) Corp"), ("Bizneo", "Lactalis Iberia")],
)
def test_reads_the_employer_without_the_marks_bizneo_adds(httpx_mock, employer: str, company: str) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("beca-departamento-de-produccion", "BECA")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page(employer=employer))

    (job,) = BizneoScraper(OWN).fetch()

    assert job.company == company


def test_a_page_with_a_short_sidebar_keeps_what_the_list_gave(httpx_mock) -> None:
    rows = _row("location-01-stroke-rounded", "Ubicación", "Lisboa", "Porto") + _row(
        "clock-01-stroke-rounded", "Jornada", "Turnos",
    )
    httpx_mock.add_response(url=LIST, text=_list([
        _card("beca-departamento-de-produccion", "BECA", "Madrid", "Híbrido", category="Calidad"),
    ]))
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page(rows=rows))

    (job,) = BizneoScraper(OWN).fetch()

    assert (job.location, job.job_category, job.workplace_type) == ("Lisboa; Porto", "Calidad", "hybrid")
    assert (job.employment_type, job.salary_summary, job.department) == (None, None, None)


@pytest.mark.parametrize(
    ("status", "body"),
    [(403, "Forbidden"), (429, "Too Many Requests"), (503, "Down"), (200, "<html><h1>Algo</h1></html>"),
     (404, MISSING_PAGE)],
)
def test_a_job_page_that_cannot_be_read_leaves_the_job_as_listed(httpx_mock, caplog, status: int, body: str) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("beca-departamento-de-produccion", "BECA", "Madrid")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=status, text=body, is_reusable=True)

    with caplog.at_level(logging.WARNING, logger="ats_scrapers.scrapers.bizneo"):
        (job,) = BizneoScraper(OWN, company_name="Lactalis Iberia").fetch()

    assert (job.title, job.description, job.company, job.location) == ("BECA", None, "Lactalis Iberia", "Madrid")
    assert JOB_PAGE in caplog.text


def test_a_job_page_redirected_off_the_host_leaves_the_job_as_listed(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("beca-departamento-de-produccion", "BECA")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=302, headers={"location": "https://evil.example/x"})

    (job,) = BizneoScraper(OWN).fetch()

    assert job.description is None
    assert len(httpx_mock.get_requests()) == 2


def _listed(httpx_mock) -> tuple[BizneoScraper, object]:
    httpx_mock.add_response(url=LIST, text=_list([_card("beca-departamento-de-produccion", "BECA", "Madrid")]))
    scraper = BizneoScraper(OWN, include_descriptions=False)
    (job,) = scraper.fetch()
    return scraper, job


def test_get_description_fills_the_job_from_its_page(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page())

    assert scraper.get_description(job) == job.description
    assert job.description is not None and job.description.startswith("¿Por qué LACTALIS?")
    assert job.company == "Lactalis"


def test_get_description_is_none_when_the_page_cannot_be_read(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=JOB_PAGE, status_code=404, text=MISSING_PAGE)

    assert scraper.get_description(job) is None


def test_get_details_returns_a_filled_copy(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page())

    detail = scraper.get_details(job)

    assert detail is not job
    assert (job.description, job.company) == (None, "Lactalis Iberia")
    assert (detail.company, detail.location, detail.ats_id) == ("Lactalis", "Villarrobledo", job.ats_id)
    assert detail.fetched_at is not None


def test_get_details_keeps_no_figure_of_a_previous_place_or_pay(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    enriched = job.model_copy(update={
        "country_iso": "ES", "lat": 40.4, "lon": -3.7, "salary_summary": "20.000 €",
        "salary_min": 20_000.0, "salary_currency": "EUR",
    })
    rows = _row("location-01-stroke-rounded", "Ubicación", "Lisboa") + _row(
        "coins-01-stroke-rounded", "Salario", "30.000 €",
    )
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page(rows=rows))

    detail = scraper.get_details(enriched)

    assert (detail.location, detail.salary_summary) == ("Lisboa", "30.000 €")
    assert (detail.country_iso, detail.lat, detail.lon) == (None, None, None)
    assert (detail.salary_min, detail.salary_currency) == (None, None)
    assert (detail.ats_id, detail.uuid) == (job.ats_id, job.uuid)


def test_get_description_reads_no_page_of_another_host(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    for url in ("http://169.254.169.254/latest/meta-data/", "https://evil.example/jobs/a"):
        assert scraper.get_description(job.model_copy(update={"url": url})) is None

    assert len(httpx_mock.get_requests()) == 1


def test_a_job_address_may_name_the_default_port(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=JOB_PAGE, text=_job_page())

    detail = scraper.get_details(job.model_copy(update={"url": JOB_PAGE.replace(".es/", ".es:443/")}))

    assert detail.title == "Beca departamento de producción"


def test_get_details_reports_a_job_the_site_no_longer_shows(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=JOB_PAGE, status_code=404, text=MISSING_PAGE)

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


@pytest.mark.parametrize(
    ("status", "body", "headers"),
    [
        (404, "<html><title>Not Found</title></html>", {}),
        (429, "Too Many Requests", {}),
        (500, "Error", {}),
        (301, "", {"location": f"{OWN}/jobs"}),
        (200, "<html><h1>Algo</h1></html>", {}),
    ],
)
def test_get_details_reports_an_answer_that_is_not_the_job(
    httpx_mock, status: int, body: str, headers: dict[str, str],
) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=JOB_PAGE, status_code=status, text=body, headers=headers)

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(job)

    assert raised.value.status_code == status


def test_get_details_reads_no_page_of_another_host(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    for url in ("https://evil.example/jobs/a", f"{OWN}/admin", "https://ats.bizneo.cloud/jobs/a"):
        with pytest.raises(DetailFetchError):
            scraper.get_details(job.model_copy(update={"url": url}))

    assert len(httpx_mock.get_requests()) == 1


def test_get_details_reads_a_job_on_a_bizneo_cloud_site(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    url = f"{VENDOR}/jobs/tripulantes"
    httpx_mock.add_response(url=url, text=_job_page("Tripulantes", employer="Air Europa Express"))

    detail = scraper.get_details(job.model_copy(update={"url": url}))

    assert (detail.title, detail.company) == ("Tripulantes", "Air Europa Express")
