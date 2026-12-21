"""
domain_scraper_map.py — Full ATS Scraper Source Map.

Maps job categories / domains to relevant ATS scraper keys.
By default, includes ALL available high-yield ATS scrapers across the entire project
to maximize live job coverage on every search.
"""

ALL_SOURCES = [
    "greenhouse",
    "lever",
    "ashby",
    "bamboohr",
    "workday",
    "smartrecruiters",
    "personio",
    "workable",
    "rippling",
    "icims",
    "jobvite",
    "recruitee",
    "teamtailor",
    "adp",
    "breezy",
    "jazzhr",
]

DEFAULT_SCRAPERS = ALL_SOURCES

DOMAIN_SCRAPER_MAP = {
    "default": ALL_SOURCES,
    "engineering": ALL_SOURCES,
    "technology": ALL_SOURCES,
    "design": ALL_SOURCES,
    "marketing": ALL_SOURCES,
    "finance": ALL_SOURCES,
    "healthcare": ALL_SOURCES,
    "sales": ALL_SOURCES,
    "education": ALL_SOURCES,
    "hospitality": ALL_SOURCES,
    "all": ALL_SOURCES,
}


def get_scrapers_for_domain(domain: str) -> list[str]:
    """Get the full list of ATS scraper keys for a given domain/category."""
    key = (domain or "").strip().lower()
    return DOMAIN_SCRAPER_MAP.get(key, ALL_SOURCES)
