"""Normalize places and attendance arrangements supplied by posting sources."""

from __future__ import annotations

import re
from collections.abc import Iterable

from ats_scrapers.models import JobLocation, WorkplaceType

# Many are also country codes: "GA" is Gabon, "IN" India.
US_STATE_CODES = frozenset({
    "AK", "AL", "AR", "AZ", "CA", "CO", "CT", "DC", "DE", "FL", "GA", "HI", "IA", "ID", "IL",
    "IN", "KS", "KY", "LA", "MA", "MD", "ME", "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE",
    "NH", "NJ", "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VA", "VT", "WA", "WI", "WV", "WY",
})

# English country names: ISO 3166-1 short names and their common forms.
COUNTRY_NAMES = {
    "afghanistan": "AF", "albania": "AL", "algeria": "DZ", "american samoa": "AS", "andorra": "AD",
    "angola": "AO", "anguilla": "AI", "antarctica": "AQ", "antigua and barbuda": "AG",
    "argentina": "AR", "armenia": "AM", "aruba": "AW", "australia": "AU", "austria": "AT",
    "azerbaijan": "AZ", "bahamas": "BS", "bahrain": "BH", "bangladesh": "BD", "barbados": "BB",
    "belarus": "BY", "belgium": "BE", "belize": "BZ", "benin": "BJ", "bermuda": "BM",
    "bhutan": "BT", "bolivia": "BO", "bolivia, plurinational state of": "BO",
    "bonaire, sint eustatius and saba": "BQ", "bosnia and herzegovina": "BA", "botswana": "BW",
    "bouvet island": "BV", "brazil": "BR", "british indian ocean territory": "IO",
    "brunei darussalam": "BN", "bulgaria": "BG", "burkina faso": "BF", "burundi": "BI",
    "cabo verde": "CV", "cambodia": "KH", "cameroon": "CM", "canada": "CA", "cayman islands": "KY",
    "central african republic": "CF", "chad": "TD", "chile": "CL", "china": "CN",
    "christmas island": "CX", "cocos (keeling) islands": "CC", "colombia": "CO", "comoros": "KM",
    "congo": "CG", "congo, the democratic republic of the": "CD", "cook islands": "CK",
    "costa rica": "CR", "croatia": "HR", "cuba": "CU", "curaçao": "CW", "cyprus": "CY",
    "czech republic": "CZ", "czechia": "CZ", "côte d'ivoire": "CI", "denmark": "DK",
    "djibouti": "DJ", "dominica": "DM", "dominican republic": "DO", "ecuador": "EC", "egypt": "EG",
    "el salvador": "SV", "equatorial guinea": "GQ", "eritrea": "ER", "estonia": "EE",
    "eswatini": "SZ", "ethiopia": "ET", "falkland islands (malvinas)": "FK", "faroe islands": "FO",
    "fiji": "FJ", "finland": "FI", "france": "FR", "french guiana": "GF", "french polynesia": "PF",
    "french southern territories": "TF", "gabon": "GA", "gambia": "GM", "georgia": "GE",
    "germany": "DE", "ghana": "GH", "gibraltar": "GI", "greece": "GR", "greenland": "GL",
    "grenada": "GD", "guadeloupe": "GP", "guam": "GU", "guatemala": "GT", "guernsey": "GG",
    "guinea": "GN", "guinea-bissau": "GW", "guyana": "GY", "haiti": "HT",
    "heard island and mcdonald islands": "HM", "holy see (vatican city state)": "VA",
    "honduras": "HN", "hong kong": "HK", "hungary": "HU", "iceland": "IS", "india": "IN",
    "indonesia": "ID", "iran": "IR", "iran, islamic republic of": "IR", "iraq": "IQ",
    "ireland": "IE", "isle of man": "IM", "israel": "IL", "italy": "IT", "jamaica": "JM",
    "japan": "JP", "jersey": "JE", "jordan": "JO", "kazakhstan": "KZ", "kenya": "KE",
    "kiribati": "KI", "korea, democratic people's republic of": "KP", "korea, republic of": "KR",
    "kuwait": "KW", "kyrgyzstan": "KG", "lao people's democratic republic": "LA", "laos": "LA",
    "latvia": "LV", "lebanon": "LB", "lesotho": "LS", "liberia": "LR", "libya": "LY",
    "liechtenstein": "LI", "lithuania": "LT", "luxembourg": "LU", "macao": "MO",
    "madagascar": "MG", "malawi": "MW", "malaysia": "MY", "maldives": "MV", "mali": "ML",
    "malta": "MT", "marshall islands": "MH", "martinique": "MQ", "mauritania": "MR",
    "mauritius": "MU", "mayotte": "YT", "mexico": "MX", "micronesia, federated states of": "FM",
    "moldova": "MD", "moldova, republic of": "MD", "monaco": "MC", "mongolia": "MN",
    "montenegro": "ME", "montserrat": "MS", "morocco": "MA", "mozambique": "MZ", "myanmar": "MM",
    "namibia": "NA", "nauru": "NR", "nepal": "NP", "netherlands": "NL", "new caledonia": "NC",
    "new zealand": "NZ", "nicaragua": "NI", "niger": "NE", "nigeria": "NG", "niue": "NU",
    "norfolk island": "NF", "north korea": "KP", "north macedonia": "MK",
    "northern mariana islands": "MP", "norway": "NO", "oman": "OM", "pakistan": "PK",
    "palau": "PW", "palestine, state of": "PS", "panama": "PA", "papua new guinea": "PG",
    "paraguay": "PY", "peru": "PE", "philippines": "PH", "pitcairn": "PN", "poland": "PL",
    "portugal": "PT", "puerto rico": "PR", "qatar": "QA", "romania": "RO",
    "russian federation": "RU", "rwanda": "RW", "réunion": "RE", "saint barthélemy": "BL",
    "saint helena, ascension and tristan da cunha": "SH", "saint kitts and nevis": "KN",
    "saint lucia": "LC", "saint martin (french part)": "MF", "saint pierre and miquelon": "PM",
    "saint vincent and the grenadines": "VC", "samoa": "WS", "san marino": "SM",
    "sao tome and principe": "ST", "saudi arabia": "SA", "senegal": "SN", "serbia": "RS",
    "seychelles": "SC", "sierra leone": "SL", "singapore": "SG", "sint maarten (dutch part)": "SX",
    "slovakia": "SK", "slovenia": "SI", "solomon islands": "SB", "somalia": "SO",
    "south africa": "ZA", "south georgia and the south sandwich islands": "GS",
    "south korea": "KR", "south sudan": "SS", "spain": "ES", "sri lanka": "LK", "sudan": "SD",
    "suriname": "SR", "svalbard and jan mayen": "SJ", "sweden": "SE", "switzerland": "CH",
    "syria": "SY", "syrian arab republic": "SY", "taiwan": "TW", "taiwan, province of china": "TW",
    "tajikistan": "TJ", "tanzania": "TZ", "tanzania, united republic of": "TZ", "thailand": "TH",
    "timor-leste": "TL", "togo": "TG", "tokelau": "TK", "tonga": "TO", "trinidad and tobago": "TT",
    "tunisia": "TN", "turkey": "TR", "turkmenistan": "TM", "turks and caicos islands": "TC",
    "tuvalu": "TV", "türkiye": "TR", "uganda": "UG", "ukraine": "UA", "united arab emirates": "AE",
    "united kingdom": "GB", "united states": "US", "united states minor outlying islands": "UM",
    "uruguay": "UY", "uzbekistan": "UZ", "vanuatu": "VU", "venezuela": "VE",
    "venezuela, bolivarian republic of": "VE", "viet nam": "VN", "vietnam": "VN",
    "virgin islands, british": "VG", "virgin islands, u.s.": "VI", "wallis and futuna": "WF",
    "western sahara": "EH", "yemen": "YE", "zambia": "ZM", "zimbabwe": "ZW", "åland islands": "AX",
}

# Other ways employers write a country.
COUNTRY_ALIASES = {
    "britain": "GB", "british virgin islands": "VG", "brunei": "BN", "burma": "MM",
    "cape verde": "CV", "democratic republic of the congo": "CD", "east timor": "TL",
    "great britain": "GB", "holland": "NL", "ivory coast": "CI", "macau": "MO", "macedonia": "MK",
    "micronesia": "FM", "palestine": "PS", "republic of the congo": "CG", "russia": "RU",
    "swaziland": "SZ", "turkiye": "TR", "u.s. virgin islands": "VI", "uae": "AE", "uk": "GB",
    "united kingdom of great britain and northern ireland": "GB",
    "u.s.a.": "US", "united states of america": "US", "us": "US", "usa": "US", "vatican city": "VA",
    "virgin islands (u.s.)": "VI",
}

# ISO 3166-1 assigned alpha-2 codes. Regional labels such as EU have no
# country code, even when supplied in a provider's country field.
_ALPHA2 = {
    "AD", "AE", "AF", "AG", "AI", "AL", "AM", "AO", "AQ", "AR", "AS", "AT", "AU", "AW", "AX", "AZ",
    "BA", "BB", "BD", "BE", "BF", "BG", "BH", "BI", "BJ", "BL", "BM", "BN", "BO", "BQ", "BR", "BS",
    "BT", "BV", "BW", "BY", "BZ", "CA", "CC", "CD", "CF", "CG", "CH", "CI", "CK", "CL", "CM", "CN",
    "CO", "CR", "CU", "CV", "CW", "CX", "CY", "CZ", "DE", "DJ", "DK", "DM", "DO", "DZ", "EC", "EE",
    "EG", "EH", "ER", "ES", "ET", "FI", "FJ", "FK", "FM", "FO", "FR", "GA", "GB", "GD", "GE", "GF",
    "GG", "GH", "GI", "GL", "GM", "GN", "GP", "GQ", "GR", "GS", "GT", "GU", "GW", "GY", "HK", "HM",
    "HN", "HR", "HT", "HU", "ID", "IE", "IL", "IM", "IN", "IO", "IQ", "IR", "IS", "IT", "JE", "JM",
    "JO", "JP", "KE", "KG", "KH", "KI", "KM", "KN", "KP", "KR", "KW", "KY", "KZ", "LA", "LB", "LC",
    "LI", "LK", "LR", "LS", "LT", "LU", "LV", "LY", "MA", "MC", "MD", "ME", "MF", "MG", "MH", "MK",
    "ML", "MM", "MN", "MO", "MP", "MQ", "MR", "MS", "MT", "MU", "MV", "MW", "MX", "MY", "MZ", "NA",
    "NC", "NE", "NF", "NG", "NI", "NL", "NO", "NP", "NR", "NU", "NZ", "OM", "PA", "PE", "PF", "PG",
    "PH", "PK", "PL", "PM", "PN", "PR", "PS", "PT", "PW", "PY", "QA", "RE", "RO", "RS", "RU", "RW",
    "SA", "SB", "SC", "SD", "SE", "SG", "SH", "SI", "SJ", "SK", "SL", "SM", "SN", "SO", "SR", "SS",
    "ST", "SV", "SX", "SY", "SZ", "TC", "TD", "TF", "TG", "TH", "TJ", "TK", "TL", "TM", "TN", "TO",
    "TR", "TT", "TV", "TW", "TZ", "UA", "UG", "UM", "US", "UY", "UZ", "VA", "VC", "VE", "VG", "VI",
    "VN", "VU", "WF", "WS", "YE", "YT", "ZA", "ZM", "ZW",
}

ISO3_TO_ISO2 = {
    "ABW": "AW", "AFG": "AF", "AGO": "AO", "AIA": "AI", "ALA": "AX",
    "ALB": "AL", "AND": "AD", "ARE": "AE", "ARG": "AR", "ARM": "AM",
    "ASM": "AS", "ATA": "AQ", "ATF": "TF", "ATG": "AG", "AUS": "AU",
    "AUT": "AT", "AZE": "AZ", "BDI": "BI", "BEL": "BE", "BEN": "BJ",
    "BES": "BQ", "BFA": "BF", "BGD": "BD", "BGR": "BG", "BHR": "BH",
    "BHS": "BS", "BIH": "BA", "BLM": "BL", "BLR": "BY", "BLZ": "BZ",
    "BMU": "BM", "BOL": "BO", "BRA": "BR", "BRB": "BB", "BRN": "BN",
    "BTN": "BT", "BVT": "BV", "BWA": "BW", "CAF": "CF", "CAN": "CA",
    "CCK": "CC", "CHE": "CH", "CHL": "CL", "CHN": "CN", "CIV": "CI",
    "CMR": "CM", "COD": "CD", "COG": "CG", "COK": "CK", "COL": "CO",
    "COM": "KM", "CPV": "CV", "CRI": "CR", "CUB": "CU", "CUW": "CW",
    "CXR": "CX", "CYM": "KY", "CYP": "CY", "CZE": "CZ", "DEU": "DE",
    "DJI": "DJ", "DMA": "DM", "DNK": "DK", "DOM": "DO", "DZA": "DZ",
    "ECU": "EC", "EGY": "EG", "ERI": "ER", "ESH": "EH", "ESP": "ES",
    "EST": "EE", "ETH": "ET", "FIN": "FI", "FJI": "FJ", "FLK": "FK",
    "FRA": "FR", "FRO": "FO", "FSM": "FM", "GAB": "GA", "GBR": "GB",
    "GEO": "GE", "GGY": "GG", "GHA": "GH", "GIB": "GI", "GIN": "GN",
    "GLP": "GP", "GMB": "GM", "GNB": "GW", "GNQ": "GQ", "GRC": "GR",
    "GRD": "GD", "GRL": "GL", "GTM": "GT", "GUF": "GF", "GUM": "GU",
    "GUY": "GY", "HKG": "HK", "HMD": "HM", "HND": "HN", "HRV": "HR",
    "HTI": "HT", "HUN": "HU", "IDN": "ID", "IMN": "IM", "IND": "IN",
    "IOT": "IO", "IRL": "IE", "IRN": "IR", "IRQ": "IQ", "ISL": "IS",
    "ISR": "IL", "ITA": "IT", "JAM": "JM", "JEY": "JE", "JOR": "JO",
    "JPN": "JP", "KAZ": "KZ", "KEN": "KE", "KGZ": "KG", "KHM": "KH",
    "KIR": "KI", "KNA": "KN", "KOR": "KR", "KWT": "KW", "LAO": "LA",
    "LBN": "LB", "LBR": "LR", "LBY": "LY", "LCA": "LC", "LIE": "LI",
    "LKA": "LK", "LSO": "LS", "LTU": "LT", "LUX": "LU", "LVA": "LV",
    "MAC": "MO", "MAF": "MF", "MAR": "MA", "MCO": "MC", "MDA": "MD",
    "MDG": "MG", "MDV": "MV", "MEX": "MX", "MHL": "MH", "MKD": "MK",
    "MLI": "ML", "MLT": "MT", "MMR": "MM", "MNE": "ME", "MNG": "MN",
    "MNP": "MP", "MOZ": "MZ", "MRT": "MR", "MSR": "MS", "MTQ": "MQ",
    "MUS": "MU", "MWI": "MW", "MYS": "MY", "MYT": "YT", "NAM": "NA",
    "NCL": "NC", "NER": "NE", "NFK": "NF", "NGA": "NG", "NIC": "NI",
    "NIU": "NU", "NLD": "NL", "NOR": "NO", "NPL": "NP", "NRU": "NR",
    "NZL": "NZ", "OMN": "OM", "PAK": "PK", "PAN": "PA", "PCN": "PN",
    "PER": "PE", "PHL": "PH", "PLW": "PW", "PNG": "PG", "POL": "PL",
    "PRI": "PR", "PRK": "KP", "PRT": "PT", "PRY": "PY", "PSE": "PS",
    "PYF": "PF", "QAT": "QA", "REU": "RE", "ROU": "RO", "RUS": "RU",
    "RWA": "RW", "SAU": "SA", "SDN": "SD", "SEN": "SN", "SGP": "SG",
    "SGS": "GS", "SHN": "SH", "SJM": "SJ", "SLB": "SB", "SLE": "SL",
    "SLV": "SV", "SMR": "SM", "SOM": "SO", "SPM": "PM", "SRB": "RS",
    "SSD": "SS", "STP": "ST", "SUR": "SR", "SVK": "SK", "SVN": "SI",
    "SWE": "SE", "SWZ": "SZ", "SXM": "SX", "SYC": "SC", "SYR": "SY",
    "TCA": "TC", "TCD": "TD", "TGO": "TG", "THA": "TH", "TJK": "TJ",
    "TKL": "TK", "TKM": "TM", "TLS": "TL", "TON": "TO", "TTO": "TT",
    "TUN": "TN", "TUR": "TR", "TUV": "TV", "TWN": "TW", "TZA": "TZ",
    "UGA": "UG", "UKR": "UA", "UMI": "UM", "URY": "UY", "USA": "US",
    "UZB": "UZ", "VAT": "VA", "VCT": "VC", "VEN": "VE", "VGB": "VG",
    "VIR": "VI", "VNM": "VN", "VUT": "VU", "WLF": "WF", "WSM": "WS",
    "YEM": "YE", "ZAF": "ZA", "ZMB": "ZM", "ZWE": "ZW",
}

_MODE_LABELS = {"remote", "telecommute", "hybrid", "on-site", "on site", "onsite"}

_WORKPLACE_TYPES: dict[str, WorkplaceType] = {
    "onsite": "onsite", "on_site": "onsite", "on-site": "onsite", "on site": "onsite",
    "onsite or remote": "onsite_or_remote", "on-site or remote": "onsite_or_remote",
    "remote": "remote", "hybrid": "hybrid", "onsite_or_remote": "onsite_or_remote",
}


def workplace_type(value: object) -> WorkplaceType | None:
    return _WORKPLACE_TYPES.get(value.strip().lower()) if isinstance(value, str) else None


def _text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def country_from_name(value: object, *, alpha3: bool = True) -> str | None:
    """The country a country field names: an English name, a common alias or,
    unless ``alpha3`` is off, an ISO 3166-1 alpha-3 code ("DEU")."""
    if not isinstance(value, str) or not (text := " ".join(value.split())):
        return None
    key = text.casefold()
    if alpha3 and len(text) == 3 and (code := ISO3_TO_ISO2.get(text.upper())):
        return code
    return COUNTRY_NAMES.get(key) or COUNTRY_ALIASES.get(key)


# A place that ends in "Georgia" is far more often in the US state.
_STATE_NAMES = frozenset({"georgia"})
_JOINS = (" and ", " & ")


def label_country(label: object, *, alpha3: bool = False) -> str | None:
    """The country a label for one place ends with ("Budapest, Hungary",
    "Kinshasa, Congo, the Democratic Republic of the"), or None when the label
    may name several places or ends in no country. Alpha-3 codes count only
    for sources that write them: in free text "Indianapolis, IND" is Indiana."""
    if not isinstance(label, str) or any(
        sep in label.casefold() for sep in (";", "|", "/", " or ")
    ):
        return None
    parts = [part.strip() for part in label.split(",")]
    # The longest ending that names a country: some names hold a comma.
    for start in range(len(parts)):
        ending = ", ".join(parts[start:])
        if ending.casefold() not in _STATE_NAMES and (
            code := country_from_name(ending, alpha3=alpha3)
        ):
            break
    else:
        return None
    before = parts[:start]
    if any(join in part.casefold() for part in before for join in _JOINS):
        return None  # "Paris, France and Madrid, Spain"
    # "New York, United States, London, United Kingdom" is two places, while a
    # leading city may share a country's name ("Lebanon, Ohio, United States").
    if any(
        country_from_name(part, alpha3=alpha3)
        for part in before[1:] if part.casefold() not in _STATE_NAMES
    ):
        return None
    return code


def job_location(
    label: object = None, *, city: object = None, region: object = None,
    country: object = None, country_code: object = None, primary: object = None,
) -> JobLocation | None:
    city_name, area, nation = _text(city), _text(region), _text(country)
    if city_name and city_name.casefold() in _MODE_LABELS:
        city_name = None
    code = _text(country_code) or nation
    iso = None
    if code and code.isascii() and code.upper() in _ALPHA2:
        iso = code.upper()
    elif nation:
        iso = country_from_name(nation)
    name = _text(label)
    if name and name.casefold() in _MODE_LABELS:
        name = None
    name = name or ", ".join(part for part in (city_name, area, nation or iso) if part)
    if not name:
        return None
    return JobLocation(label=name, city=city_name, region=area, country_iso=iso,
                       is_primary=primary if isinstance(primary, bool) else None)


def distinct_places(places: Iterable[JobLocation | None]) -> list[JobLocation] | None:
    return list(dict.fromkeys(place for place in places if place is not None)) or None


_ROLLUP = re.compile(
    r"\d+\s+(?:locations?|places|sites|offices|standorte)|(?:multiple|several|various) locations?"
    r"|mehrere standorte",
    re.IGNORECASE,
)


_MODE_WORD = re.compile(r"\b(?:remote|hybrid|anywhere)\b", re.IGNORECASE)


def places_text(text: object, places: Iterable[JobLocation] | None, sep: str = "; ") -> str | None:
    """``location`` naming every place: the source's own text, then the label of
    each place it does not name yet. A rollup such as "3 Locations" gives way
    to the places it stands for.

    The text stays as it is for the primary place alone, and a primary whose
    label is only a country stays out of a text naming a work mode:
    ``job_location`` makes such a label from "Remote" and a country code."""
    places = list(places or ())
    # As ``primary_country``: once a source marks any place, only a place marked primary is.
    marked = any(place.is_primary is not None for place in places)
    entries = [place for place in places if not _ROLLUP.fullmatch(place.label)]
    own = _text(text)
    if own and entries and _ROLLUP.fullmatch(own):
        own = None
    if own and len(entries) == 1 and entries[0].is_primary is not False:
        return own
    if own and " | " in own:
        sep = " | "
    out = [own] if own else []
    written = (own or "").casefold()
    for place in entries:
        label = place.label.casefold()
        primary = place.is_primary or (not marked and place is entries[0])
        if _names(written, label) or (primary and _only_country(place) and _MODE_WORD.search(written)):
            continue
        out.append(place.label)
        written += f"{sep.casefold()}{label}"
    return sep.join(out) or None


def _names(text: str, label: str) -> bool:
    """Whether ``text`` already names the place ``label``: as one of its parts,
    or as a part the label only completes ("Berlin" for "Berlin, Germany").
    Not as any substring: "MO, United States" is a place of its own beside
    "Kansas City, MO, United States"."""
    parts = [part.strip() for part in re.split(r"[;|]", text) if part.strip()]
    return any(label == part or label.startswith(f"{part},") for part in parts)


def _only_country(place: JobLocation) -> bool:
    if not place.country_iso or place.city or place.region:
        return False
    return place.label.upper() == place.country_iso or country_from_name(place.label) == place.country_iso
