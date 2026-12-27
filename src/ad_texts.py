"""
ad_texts.py - what an ad's own text says about it (28 December 2026).

Repeats. The memory of emailed jobs knows a job by its employer and title. The
same ad comes back under another name: the group instead of the company
("BoschGroup", "Bosch"), the industry instead of the employer (Adzuna writes
"Baugewerbe/-industrie"), or the board that copied it. Of the 815 jobs emailed
from 20 November to 27 December, 80 were such repeats, 60 of them under a name
the memory could not connect. Two copies of one ad share nearly every run of
five words, whatever the name above them, so the texts are compared (same_ad).
An employer also uses one text for several jobs ("Software Engineer - Kafka" and
"... - OpenSearch"; an internship and a working-student job in one team), so for
one employer the titles must say the same too, and a 500-character preview, which
often holds nothing but the employer's introduction, needs titles that agree.

Invented employers. Since the middle of December a series of ads by employers that
do not seem to exist fills the emails (invented_series): different names and
titles, one pattern of text. They look like the best jobs there are, junior data
work in English, remote from anywhere in Germany, and ask for personal data.

main.py does the rest: which ads are compared, the towns, the merge and the line
in the email. JOBHUNTER_TEXT_REPEATS=off and JOBHUNTER_INVENTED=off switch the
two checks off.
"""
from __future__ import annotations

import os
import re
from typing import NamedTuple

_WORD = re.compile(r"[a-z0-9äöüß]+")
# Words of a title that say nothing about the job: gender marks, the form of
# address, the start, and what boards add ("Sofort einstellen", "New").
_FILLER = frozenset(
    "m w d f x i gn div divers all alle genders gender human mensch in innen r e en er s a an as at of the and for to or "
    "und oder der die das den dem des im am bei mit von zum zur für fuer auf ab ca sofort einstellen gesucht jetzt bewerben "
    "erfolgreich minuten new neu start starting beginn januar februar märz april mai juni juli august september oktober "
    "november dezember january february march may june july october december 2026 2027 germany deutschland remote hybrid "
    "inklusionsjob".split())
_RUN = 5                  # words that must stand together
_LEAST = 50               # runs a text needs to be compared at all
_PREVIEW = 120            # below this a text is a preview (Adzuna's have 60 to 80)


def _off(name: str) -> bool:
    return os.environ.get(name, "on").strip().lower() == "off"


def repeats_on() -> bool:
    return not _off("JOBHUNTER_TEXT_REPEATS")


def invented_on() -> bool:
    return not _off("JOBHUNTER_INVENTED")


class AdText(NamedTuple):
    title: frozenset
    runs: frozenset


def title_words(title: str, company: str = "", place: str = "") -> frozenset:
    """The words that name the job: without fillers, numbers, the employer and the place."""
    words = [w for w in _WORD.findall((title or "").lower()) if w not in _FILLER and not w.isdigit()]
    around = set(_WORD.findall(f"{company or ''} {place or ''}".lower()))
    kept = frozenset(w for w in words if w not in around)
    return kept or frozenset(words)


def ad_text(job: dict) -> AdText:
    words = _WORD.findall((job.get("description") or "").lower())
    return AdText(title_words(job.get("title") or "", job.get("company") or "", job.get("location") or ""),
                  frozenset(hash(tuple(words[i:i + _RUN])) for i in range(len(words) - _RUN + 1)))


def same_ad(a: AdText, b: AdText, same_employer: bool) -> bool:
    """Are these two copies of one ad? See the module's head for the three cases."""
    size = min(len(a.runs), len(b.runs))
    if size < _LEAST or not a.title or not b.title:
        return False
    common = len(a.title & b.title)
    contained = common == min(len(a.title), len(b.title))
    alike = common / len(a.title | b.title)
    if not contained and alike < 0.8:
        return False
    overlap = len(a.runs & b.runs) / size
    if size < _PREVIEW:
        return overlap >= 0.9 and alike >= 0.8
    if not same_employer:
        return overlap >= 0.8 and contained
    return (overlap >= 0.8 and alike >= 0.9) or (overlap >= 0.95 and contained)


# -- The series of invented employers --------------------------------------------------
# What its ads have in common, in changing words: the work can be done from anywhere in
# Germany, the team sits hours away in the United States, and a German pension or 30
# days off are promised. On the ads judged from 20 November to 27 December the three
# together are in all 32 ads of the series and in none of the 4,580 others; each alone
# is common.
_ANYWHERE = re.compile(
    r"anywhere in (?:germany|the country)|any city in germany|working remotely within germany"
    r"|remote(?:ly)? (?:from )?(?:anywhere )?(?:with)?in germany",
    re.IGNORECASE)
_HOURS_AWAY = re.compile(
    r"\b(?:five|six|seven|eight|nine|ten|\d{1,2}) hours? (?:behind|ahead|difference)|hours? behind german"
    r"|runs \w+ hours behind|overlap with (?:our |the )?(?:US\b|United States|[A-Z][a-z]+(?: [A-Z][a-z]+)?)",
    re.IGNORECASE)
_GERMAN_PERKS = re.compile(
    r"\bbAV\b|pension|30 (?:days|vacation|holidays|paid)|thirty (?:days|vacation)", re.IGNORECASE)


def invented_series(text: str) -> bool:
    text = text or ""
    return bool(_ANYWHERE.search(text) and _HOURS_AWAY.search(text) and _GERMAN_PERKS.search(text))
