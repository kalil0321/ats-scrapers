"""Open applications: postings that take a candidate's interest but offer no
job ("Initiativbewerbung", "Open application", "Öppen ansökan").

The phrases are the ones the platform readers leave out, in the languages
their boards use: open applications, talent pools and calls to send a CV.
Their test postings and calls for volunteers are not open applications and
stay with them. A phrase that also starts real job titles ("Open Application
Security Engineer", "Talent Pool Manager", "Join our team as a nurse")
counts only as the whole title or set off by a separator ("Open application
- Stockholm").
"""

from __future__ import annotations

import re

_SEPARATOR = r"[-–—:|/,()\[\]]"

_ANYWHERE = (
    # German.
    r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\binitiativstelle\b|^\s*initiativ\s*(?:\(|$)"
    r"|\bspontan\s*-?\s*bewerbung\b|\bspontane\s+bewerbung\b"
    # Swedish, Norwegian and Danish.
    r"|^\s*(?:generell\s+)?intresseanmälan\b|\(intresseanmälan\)|\bspontan\s?ansökan\b|\böppen\s+ansökan\b"
    r"|\båpen\s+søknad\b|\buopfordret\s+ansøgning\b"
    # Dutch.
    r"|\b(?:open|vrije)\s+(?:job\s+)?sollicitatie\b|\bspontane?\s+(?:sollicitatie|sollizitatie|sollizitation)\b"
    r"|\bsollicitatieformulier\b"
    r"|\bopen\s+kandidatuur\b|\bspontane?\s+kandidatuur\b|^\s*solliciteer\b"
    # French, Spanish, Catalan, Portuguese and Italian.
    r"|\bcandidatures?\s+(?:spontan[ée]e|libre)s?\b|\bauto[-\s]?candidatur(?:as?|es?)\b"
    r"|\bcandidaturas?\s+e?[sx]pont[aâá]ne[ao]s?\b|\bcandidatura\s+libre\b|\boferta\s+espont[aá]nea\b"
    r"|\bcandidatos\s+referenciados\b|\b(?:banco|base)\s+(?:de\s+)?(?:talentos?|curr[ií]culos?)\b"
    r"|\b(?:bolsa|borsa)\s+(?:de\s+)?(?:empleo|trabajo|talent|treball)\b|\bbuscamos\s+(?:tu\s+)?talento\b"
    r"|\btalento\s+como\s+el\s+tuyo\b|\bcadastre\s+seu\s+curr[ií]culo\b|\benvia\s+el\s+teu\s+cv\b"
    r"|\benviar\s+cv\b|\bpost[uú]late\s+aqu[ií]\b|\bd[eé]janos\s+conocerte\b"
    r"|\bno\s+(?:encuentras|ves|hay)\b.*\b(?:oferta|trabajo)"
    # English phrases no real job title carries.
    r"|\b(?:unsolicited|spontaneous|self)[-\s]applications?\b|\binterested\s+in\s+working\s+with\s+us\b"
    r"|\bget\s+in\s+touch\b|\bapply\s+here\b|\bjoin\s+our\s+talent\s+(?:community|pool|network)\b"
    rf"|\btalent\s+(?:pool|community)\s*(?:$|{_SEPARATOR})|\bgrow\s+with\s+us\W*$"
    r"|(?:\b(?:tu|su|your|seu|votre)|nostu)\s*(?:cv|curr[ií]cul(?:um|o)|resume|hoja\s+de\s+vida)\b"
)
_WHOLE_PHRASE = (
    rf"(?:^|{_SEPARATOR})\s*"
    r"(?:(?:open|general)\s+(?:job\s+)?applications?|talent\s+(?:pool|community)|expressions?\s+of\s+interest"
    r"|join\s+(?:us|our\s+team|the\s+team)|work\s+with\s+us|inscr[ií]bete\s+aqu[ií]"
    r"|(?:[úu]n[eé]te|s[úu]mate)(?:\s+a\s+(?:nosotr[oa]s|nuestro\s+equipo))?|trabaja\s+con\s+nosotros"
    r"|treballa\s+amb\s+nosaltres|trabalhe\s+conosco)[!.]?"
    rf"\s*(?:$|{_SEPARATOR})"
)
_OPEN_APPLICATION = re.compile(f"{_ANYWHERE}|{_WHOLE_PHRASE}", re.IGNORECASE)


def is_open_application(title: str) -> bool:
    """Whether a posting titled ``title`` is an open application."""
    return _OPEN_APPLICATION.search(title) is not None
