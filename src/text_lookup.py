"""
text_lookup.py - the text of a LinkedIn ad from another copy of the same ad
(28 December 2026).

LinkedIn's result pages give a title, an employer and a place. The text needs the ad's own
page, one request each, and LinkedIn answers only some 40 to 80 requests in a read: every
job page took the place of a search page, and 198 LinkedIn ads were waiting for a text on
25 December. Most of these ads stand somewhere else too. Of 70 student, internship and
junior ads with tech work in the title that LinkedIn listed from 19 to 27 December, 38
(54%) had their full text in the open index (open_index.py) or among Indeed's ads.

So before a job page is asked, the same ad is looked for in this run's rows from Indeed,
which cost nothing, and then in the open index, one small request per ad. A text of another
job would mean a score for another job, so the rule is strict (_same, _one_text): the same
employer and the same words in the title, apart from fillers; the title must name the work
("Werkstudent (m/w/d)" does not), and a short one ("Werkstudent IT") needs the same town as
well. A copy for another town counts only when two of them have the same text, which shows
that the employer uses one text for all towns. When the copies found have different texts, as
the German and the English version of one ad do, only one with exactly this title counts, or
none. Tried on a week of Indeed's ads as if they had come from
LinkedIn without a text: 3,711 got their own text, 12 none, and none that of another ad. Of
125 whose own copy was taken away first, 109 got the text of the same ad in another entry; the
others mostly the version in the other language, under the same title.
What comes without a match is asked at LinkedIn as before.

JOBHUNTER_TEXT_LOOKUP=off asks LinkedIn for every text, as before.
"""
from __future__ import annotations

import os
import re
import time

import ad_texts
import open_index
import scrapers

_LEAST = 400                 # characters a text needs, as for a page's own text
_MOST = 80                   # ads looked up in the index in one run
_SECONDS = 240               # for all of them
_PAUSE = 0.7                 # as for the index's own searches
_OPEN_DAYS = 45              # the index is asked for ads recorded in this many days

# Words of an employer's name that name no employer.
_COMPANY_FILLER = frozenset(
    "gmbh ag se kg kgaa co mbh ohg ug ev e v inc ltd llc plc bv sa group gruppe holding deutschland germany europe "
    "international services service the und and".split())
_WORD = re.compile(r"[a-z0-9äöüß]+")
# Words of a title that name the form of the job and not the work, and those of an
# employer's collective entry ("Aktuelle Jobangebote weltweit").
_FORM_WORDS = frozenset(
    "werkstudent werkstudentin werkstudentinnen werkstudenten werkstudierende werkstudierender working student students "
    "studentische studentischer studentisches hilfskraft hilfskräfte aushilfe mitarbeiter mitarbeiterin mitarbeitende "
    "praktikum praktikant praktikantin praktika pflichtpraktikum praxissemester intern interns internship internships "
    "trainee traineeprogramm junior graduate absolvent absolventin absolventen berufseinsteiger berufseinstieg associate "
    "teilzeit vollzeit part full time job jobs stelle stellen aktuelle jobangebote stellenangebote initiativbewerbung "
    "weltweit bereich team".split())
# How a title addresses people tells the language of its ad: "(m/w/d)", "(Mensch)",
# "Mitarbeiter:in" or "(m/f/d)", "(human)", "(all genders)" in a German or an English version.
_GERMAN_MARK = re.compile(r"(?<!\w)(?:[mdx]\W{1,2})?w\W{1,2}[mdx]\b|(?<!\w)m\W{1,2}w\b|\bmensch\b|\w[:*/_]-?in(?:nen)?\b", re.IGNORECASE)
_ENGLISH_MARK = re.compile(r"(?<!\w)(?:[mdx]\W{1,2})?f\W{1,2}[mdx]\b|(?<!\w)m\W{1,2}f\b|\bhuman\b", re.IGNORECASE)
# The towns LinkedIn writes in English.
_TOWNS = {"munich": "münchen", "cologne": "köln", "nuremberg": "nürnberg", "hanover": "hannover",
          "dusseldorf": "düsseldorf", "brunswick": "braunschweig"}

REPORT: dict = {}            # asked, from Indeed, from the index, stopped
_state: dict = {"spent": 0.0, "tried": set(), "stopped": "", "rows": -1, "by_name": {}}


def switched_on() -> bool:
    return os.environ.get("JOBHUNTER_TEXT_LOOKUP", "on").strip().lower() != "off"


def begin() -> None:
    """Start of a run: the limits and the report start afresh."""
    REPORT.clear()
    REPORT.update({"wanted": 0, "indeed": 0, "index": 0, "asked": 0})
    _state.update(spent=0.0, tried=set(), stopped="", rows=-1, by_name={})


def _employer(name: str) -> tuple:
    words = [w for w in _WORD.findall((name or "").lower()) if w not in _COMPANY_FILLER]
    return tuple(dict.fromkeys(words))


def _language(title: str) -> str:
    german, english = bool(_GERMAN_MARK.search(title or "")), bool(_ENGLISH_MARK.search(title or ""))
    return "" if german == english else "de" if german else "en"


def _town(place: str) -> str:
    """The first word of a place that names a town: 'Greater Munich Metropolitan Area', 'München, BY, DE'."""
    for word in _WORD.findall((place or "").split(",")[0].lower()):
        if word not in ("greater", "metropolitan", "area", "region", "bad", "sankt", "st", "germany", "deutschland",
                        "de", "remote", "home", "office", "homeoffice"):
            return _TOWNS.get(word, word)
    return ""


def _same(a: dict, b: dict) -> bool:
    """The same employer and the same words in the title. One word more is another job often
    enough ("Data Analyst Sales" and "Junior Data Analyst Sales", "Werkstudent Data Science"
    and "Werkstudent Data Science Marketing"). A title with one word for the work, and an
    employer whose name holds the other's ("Siemens", "Siemens Energy"), need the same town."""
    ours, theirs = _employer(a.get("company")), _employer(b.get("company"))
    if not ours or not theirs or ours[0] != theirs[0]:
        return False
    if not (set(ours) <= set(theirs) or set(theirs) <= set(ours)):
        return False
    x = ad_texts.title_words(a.get("title") or "", a.get("company") or "", a.get("location") or "")
    y = ad_texts.title_words(b.get("title") or "", b.get("company") or "", b.get("location") or "")
    if x != y or {_language(a.get("title")), _language(b.get("title"))} == {"de", "en"}:
        return False
    work = len(x - _FORM_WORDS)
    if work >= 2 and set(ours) == set(theirs):
        return True
    return work >= 1 and _town(a.get("location")) == _town(b.get("location")) != ""


def _one_text(row: dict, copies: list[dict]) -> str:
    """The text the copies of this ad agree on; "" when they do not."""
    def plain(title) -> str:
        return " ".join(str(title or "").lower().split())

    town = _town(row.get("location"))
    here = [c for c in copies if not town or _town(c.get("location")) in ("", town)]      # "": all of Germany
    if not here and len(copies) < 2:
        return ""                                # one ad for another town: it can be another team
    copies = here or copies
    if len(copies) > 1:
        copies = [c for c in copies if plain(c.get("title")) == plain(row.get("title"))] or copies
    texts = [str(c["description"]) for c in copies]
    runs = [ad_texts.ad_text({"description": t}).runs for t in texts]
    for other in runs[1:]:
        if len(runs[0] & other) < 0.6 * min(len(runs[0]), len(other)):
            return ""
    return max(texts, key=len, default="")


def _from_indeed(row: dict) -> str:
    """Indeed's rows of this run, by the first word of the employer. Indeed is read beside
    LinkedIn, so the list grows while this is asked."""
    rows = scrapers._JOBSPY_PARTIAL
    if _state["rows"] != len(rows):
        by_name: dict[str, list] = {}
        for other in list(rows):
            name = _employer(other.get("company"))
            if name and len(other.get("description") or "") >= _LEAST:
                by_name.setdefault(name[0], []).append(other)
        _state.update(rows=len(rows), by_name=by_name)
    return _one_text(row, [other for first in _employer(row.get("company"))[:1]
                           for other in _state["by_name"].get(first, ()) if _same(row, other)])


def _from_index(row: dict) -> str:
    """One request to the index, unless the run's limits are used up or it has refused."""
    if (_state["stopped"] or REPORT.get("asked", 0) >= _MOST or _state["spent"] >= _SECONDS
            or open_index._switched_off("JOBHUNTER_OPEN_INDEX")):
        return ""
    employer = " ".join(_employer(row.get("company"))[:3])
    title = " ".join(re.findall(r"\w+", re.sub(r"\([^)]*\)", " ", row.get("title") or ""))[:7])
    if not employer or not title:
        return ""
    began = time.monotonic()
    time.sleep(_PAUSE)
    REPORT["asked"] = REPORT.get("asked", 0) + 1
    data, status = open_index._ask(open_index.INDEX_API, {
        "countries": "DE", "q": f"{employer} {title}", "limit": 10, "open_within_days": _OPEN_DAYS,
        "description_format": "text"}, began + 30)
    _state["spent"] += time.monotonic() - began
    if status in open_index._REFUSED:
        _state["stopped"] = f"refused ({status})"
    found = data.get("data") if data else None
    return _one_text(row, [r for r in found if isinstance(r, dict) and len(str(r.get("description") or "")) >= _LEAST
                           and _same(row, r)] if isinstance(found, list) else [])


def fill(row: dict) -> bool:
    """Give `row` the text of another copy of the same ad. True when it has one now."""
    if not switched_on() or not isinstance(row.get("id"), str):
        return False
    if len(row.get("description") or "") >= _LEAST and not row.get("_stub"):
        return True
    if not REPORT:
        begin()
    first_time = row["id"] not in _state["tried"]
    _state["tried"].add(row["id"])
    try:
        text, where = _from_indeed(row), "indeed"
        if not text and first_time:
            text, where = _from_index(row), "index"
    except Exception as e:                   # never the reason that an ad gets no page
        print(f"  [Texts] another copy could not be looked for ({type(e).__name__})")
        return False
    REPORT["wanted"] = REPORT.get("wanted", 0) + first_time
    if not text:
        return False
    row["description"] = text[:5000]
    row["_text_from"] = "Indeed" if where == "indeed" else open_index.INDEX
    row.pop("_stub", None)
    REPORT[where] = REPORT.get(where, 0) + 1
    return True


def line() -> str:
    """For the run log; "" when nothing was looked up."""
    if not REPORT.get("wanted"):
        return ""
    return (f"  [Texts] {REPORT['indeed'] + REPORT['index']} of {REPORT['wanted']} LinkedIn ads got their text from "
            f"another copy ({REPORT['indeed']} from Indeed, {REPORT['index']} from {REPORT['asked']} requests to the "
            f"open index)" + (f"; the index was left alone: {_state['stopped']}" if _state["stopped"] else ""))
