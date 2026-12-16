from __future__ import annotations

import pytest

from ats_scrapers.scrapers._open_application import is_open_application


@pytest.mark.parametrize(
    "title",
    [
        "Initiativbewerbung",
        "Initiativbewerbung Business Services (Hamburg)",
        "Initiativ-Bewerbung (m/w/d)",
        "Initiative Bewerbung Pflege",
        "Initiativ (m/w/d)",
        "Spontanbewerbung",
        "Öppen ansökan Kronoberg",
        "Spontan ansökan till Individ- och familjeomsorgen",
        "Generell intresseanmälan",
        "Åpen søknad SalMar Farming AS",
        "Uopfordret ansøgning",
        "Open sollicitatie",
        "Spontane kandidatuur",
        "Candidature spontanée",
        "Autocandidatura",
        "Candidatura espontánea",
        "Open application",
        "Open Application / Stockholm",
        "Engineering - Open application",
        "General application, Malmö",
        "Unsolicited application for our Munich office",
        "Spontaneous Applications",
        "Talent Pool",
        "Talent Pool - Engineering",
        "Expression of Interest",
        "Open job application",
        "Spontane Sollizitatie",
        "Banco de Talentos",
        "Bolsa empleo - Asistentes personales",
        "Cadastre seu currículo aqui",
        "Send us your CV",
        "Let's get in touch!",
        "Join us!",
        "Únete a nuestro equipo",
        "Join Our Talent Community",
        "Data Talent Pool – Perfiles de Datos",
        "JOIN ZEPO & GROW WITH US",
    ],
)
def test_finds_open_applications(title: str) -> None:
    assert is_open_application(title)


@pytest.mark.parametrize(
    "title",
    [
        "Application Engineer",
        "Senior Applications Developer",
        "Open Application Security Engineer",
        "Talent Pool Manager",
        "Head of Talent Community Programs",
        "Initiative Lead Sustainability",
        "Projektleiter Initiativen (m/w/d)",
        "Bewerbungsmanager (m/w/d)",
        "Kandidaatbeheerder",
        "Ausbildung Fachlagerist (m/w/d)",
        "Join our team as a nurse",
        "Work with us on payments infrastructure",
        "Banco Santander Analyst",
        "Volunteer Coordinator",
        "Talent Pool Lead",
    ],
)
def test_keeps_jobs(title: str) -> None:
    assert not is_open_application(title)
