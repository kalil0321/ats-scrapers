import pytest

from ats_scrapers.scrapers.personio import PersonioScraper


@pytest.mark.parametrize(
    ("label", "schedule", "expected"),
    [
        ("Colaborador efetivo", "A tempo inteiro", None),
        ("Lavoro a tempo determinato", "Full-time", "FULL_TIME"),
        ("Contrat à durée indéterminée (CDI)", "Temps plein", None),
        ("Temporary", "Full-time", "TEMPORARY"),
        ("Temporaire", "Temps partiel", "TEMPORARY"),
        ("Permanent employee", "Part-time", "PART_TIME"),
        ("Empleado permanente", "Tiempo parcial", "PART_TIME"),
        ("Permanent employee", "Full or part-time", "FULL_TIME"),
        ("Intern / Student", "Part-time", "INTERN"),
    ],
)
def test_employment_type(label: str, schedule: str, expected: str | None) -> None:
    item = {"id": 1, "name": "Role", "employment_type": label, "schedule": schedule}

    job = PersonioScraper("acme")._parse_job(item, "https://acme.jobs.personio.com")

    assert job.employment_type == expected
