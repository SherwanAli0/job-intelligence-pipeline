"""
main.py - daily job hunt orchestrator.

Run locally:  python src/main.py   (from the top folder of the repository)
Run on CI:    triggered by GitHub Actions (.github/workflows/daily.yml)
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

# Secrets must be in the environment before any module that reads them is
# imported (config/scorer/notifier all consult os.environ). No-op unless
# JOBHUNTER_SSM_PREFIX is set, so laptop and GitHub Actions runs are unchanged.
import secrets_loader

secrets_loader.load()

import storage
from config import MAX_RESULTS, MIN_SCORE
from notifier import add_to_notion, send_email
from scrapers import scrape_all
from scorer import score_jobs, _classify_track, _requires_fluent_german

# -- A1 diversity quotas - guaranteed minimum digest slots per track -----------
# The market skews AI-heavy (a recent run scored 93 AI vs 4 ML), so a pure
# score sort buries the DS/ML/DA roles the candidate actually asked for. We reserve
# the top-N of each track first, then fill the rest by score.
_TRACK_QUOTA = {"DS": 6, "ML": 6, "DA": 4, "AI": 8}

# -- B6 ghost-job detection ----------------------------------------------------
# Postings older than this are likely stale/reposted "zombie" ads that rarely
# convert. We don't drop them (age data is imperfect) - we penalise the score
# and dim them in the digest so fresh roles rank above them.
_GHOST_AGE_DAYS = 45
_GHOST_PENALTY = 8

# -- C9 skill-demand radar vocabulary ------------------------------------------
# Skills we scan every JD for, to report what the market wants most vs the CV.
_RADAR_SKILLS = (
    "python", "sql", "pytorch", "tensorflow", "scikit-learn", "xgboost",
    "pandas", "numpy", "spark", "airflow", "dbt", "kafka", "snowflake",
    "databricks", "tableau", "power bi", "looker", "docker", "kubernetes",
    "terraform", "aws", "gcp", "azure", "mlflow", "langchain", "langgraph",
    "llm", "rag", "vector database", "hugging face", "fastapi", "git",
    "ci/cd", "statistics", "a/b test", "nlp", "computer vision", "transformers",
    "java", "scala", "go", "rust", "javascript", "typescript", "react",
    "mlops", "vertex ai", "bedrock", "sagemaker", "observability",
)
# Skills already on the CV (so the radar can flag GAPS specifically).
_CV_SKILLS = {
    "python", "sql", "javascript", "typescript", "pytorch", "tensorflow",
    "scikit-learn", "xgboost", "pandas", "numpy", "docker", "git", "ci/cd",
    "fastapi", "react", "llm", "rag", "langchain", "hugging face", "nlp",
    "computer vision", "transformers", "statistics", "a/b test",
}


# -- Cross-source dedup --------------------------------------------------------
# Same job listed on LinkedIn + the company's Greenhouse board + a web search
# creates three competing entries. Normalize (company, title) and keep ONE,
# preferring the most direct source.

# Higher number = preferred source. ATSs > aggregators > web search.
_SOURCE_PRIORITY: dict[str, int] = {
    # Tier 1 - direct company ATSs (cleanest, full descriptions)
    "Greenhouse":      100,
    "Lever":            95,
    "Ashby":            90,
    "Workday-CXS":      85,
    "Workday":          80,
    "Personio":         80,
    "SmartRecruiters":  78,
    "Amazon":           76,
    "Recruitee":        74,
    # Tier 2 - government / aggregator job boards
    # Stellenwerk and the research institutes outrank the aggregators: they are
    # the university's own board and the employers' own postings, so the text
    # is first-hand and the roles are aimed at exactly this candidate.
    "Stellenwerk":      72,
    "Fraunhofer":       70,
    "DLR":              70,
    "BWI":              70,
    "UniBonn":          75,
    "Igus":             70,
    "REWE":             65,
    "Zurich":           62,
    "Bayer":            62,
    "DEUTZ":            62,
    "Generali":         62,
    "RheinEnergie":     62,
    "DER":              55,
    "HDI":              62,
    "NRWBANK":          62,
    "StadtKoeln":       60,
    "GIZ":              64,
    "LVR":              62,
    "BaFin":            62,
    "BARMER":           55,
    "BundDE":           65,
    "WDR":              60,
    "Lufthansa":        62,
    "DZNE":             70,
    "Uniper":           62,
    "SWD":              62,
    "1und1":            62,
    "Vodafone":         62,
    "UKB":              70,
    "rhenag":           62,
    "DeutscheBahn":     58,
    "INVERTO":          62,
    "Deloitte":         60,
    "EY":               60,
    "RWE":              60,
    "E.ON":             60,
    # Added 2026-11-13: employer ATS feeds with the full ad rank with the other
    # ATSs; stub-only feeds (Breezy, the research XML/RSS) below them.
    "Workable":         92,
    "Teamtailor":       92,
    "Breezy":           72,
    "KIT":              70,
    "DKFZ":             70,
    "Watchlist":        70,
    "Helmholtz":        66,
    "MaxPlanck":        66,
    "Arbeitsagentur":   60,
    "GetInIT":          58,
    # The open index holds the employer's own text, often copied from a board that
    # stands above (2026-12-27); the student board gives a summary only.
    "FreeHire":         57,
    "Absolventa":       56,
    "HiringCafe":       42,
    "Arbeitnow":        55,
    "Remotive":         50,
    # Tier 3 - HN, search
    "HN-Hiring":        40,
    "WorkingStudentJobs": 30,
    "EntryJobsDACH":    29,             # a link to the employer's page, no text (2026-12-28)
    "Adzuna":           38,
    "BraveSearch":      20,
    "DuckDuckGoSearch": 18,
}

# Gender/seniority noise tokens to strip from titles before key construction
_TITLE_NOISE_RE = re.compile(
    r"\(\s*(m/w/d|m/f/d|w/m/d|d/m/w|f/m/x|m/f/x|x/m/f|all\s+genders?)\s*\)"
    r"|\b(m/w/d|m/f/d|w/m/d|d/m/w|f/m/x|m/f/x|all\s+genders?)\b",
    re.IGNORECASE,
)
# Legal-form suffixes only - these are clearly the same company with/without
# the corporate-form word ("X GmbH" = "X"). We do NOT strip generic words
# like "group", "tech", "labs", "ai" - those identify genuinely different
# companies (e.g. "Acme AI" and "Acme" may be unrelated, "Foo Group" is a
# distinct entity from "Foo"). Over-aggressive stripping caused false merges.
_COMPANY_SUFFIX_RE = re.compile(
    r"\s+(gmbh|ag|se|kg|ohg|inc|incorporated|ltd|limited|llc)\.?$",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")


def _normalize(s: str) -> str:
    """lowercase, strip gender markers, collapse whitespace."""
    s = (s or "").lower()
    s = _TITLE_NOISE_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def _normalize_company(s: str) -> str:
    """
    Conservative dedup key: lowercase, whitespace trim, strip ONLY legal forms.
    No non-alphanumeric stripping - that was collapsing genuinely different
    companies into one. When two rows aren't clearly the same company, we
    prefer to keep both rather than merge them.
    """
    s = _normalize(s)
    # Strip trailing legal form once
    s = _COMPANY_SUFFIX_RE.sub("", s).strip()
    return s


# A looser identity for "is this the same job?". The strict key (normalized
# company + title) missed real repeats: on 2026-10-06 "Working Student Test
# Automation and Software Development" came back from "Hannover Rück SE"
# (Indeed) a day after it was emailed from "Hannover Re, ..., 3329" (LinkedIn),
# and one Intel internship arrived twice in the same digest as "intel" and
# "Intel Corporation". The loose key keeps the company's first word (two when
# the first is generic, so Deutsche Bahn and Deutsche Börse stay apart) and
# drops a trailing requisition number from the title.
_REQ_ID_TAIL = re.compile('[\\s,;|#\u2013-]*\\(?\\b(?:req(?:uisition)?|job|ref|id|r)?[\\s#:.-]*\\d{3,}\\)?\\s*$',
                          re.IGNORECASE)
_GENERIC_FIRST_WORD = frozenset({
    "deutsche", "deutscher", "deutsches", "die", "der", "das", "the", "de", "la",
    "le", "les", "universität", "universitaet", "university", "stadt", "city",
    "max", "dr", "st", "sankt", "new", "bank", "institut", "institute",
    "hochschule", "technische", "fraunhofer", "helmholtz", "leibniz", "sap",
})


def _loose_company(c: str) -> str:
    toks = re.findall(r"[a-z0-9äöüß]+", _normalize_company(c))
    if not toks:
        return ""
    if toks[0] in _GENERIC_FIRST_WORD and len(toks) > 1:
        return " ".join(toks[:2])
    return toks[0]


# Gender markers in any order and spelling: (f/m/d), (w/m/x), (m/w/divers),
# (gn), (all genders) ... Two copies of one job often differ only here.
_ANY_GENDER_MARKER = re.compile(
    r"\(\s*(?:[mwfdxi*]{1,6}\s*/\s*[mwfdxi*]{1,6}(?:\s*/\s*[mwfdxi*]{1,7})?|gn|all\s+genders?"
    r"|alle\s+geschlechter)\s*\)|\b[mwfdx]\s*/\s*[mwfdx]\s*/\s*[mwfdx*]\b",
    re.IGNORECASE)


def _loose_title(t: str) -> str:
    t = _ANY_GENDER_MARKER.sub(" ", _normalize(t))
    t = _REQ_ID_TAIL.sub("", t.strip())
    return re.sub(r"[^a-z0-9äöüß]+", " ", t).strip()


def _loose_key(j: dict) -> str:
    return f"{_loose_company(j.get('company', ''))}::{_loose_title(j.get('title', ''))}"


def _loose_from_key(k: str) -> str:
    """Loose key from a stored strict key ("company::title")."""
    c, _, t = (k or "").partition("::")
    return f"{_loose_company(c)}::{_loose_title(t)}"


# -- One row per job, across sources and languages (2026-12-01) ----------------
# The loose key still let one job reach the inbox two or three times in the
# week of 25 November to 1 December 2026, because its copies differ in
# language or in how the employer is named:
#   "Werkstudent (AI & Software Engineering)" (LinkedIn) and "Working Student
#   (AI & Software Engineering)" (Indeed), Endress+Hauser, in one email;
#   "Student assistant (f/m/x) - Virtual laboratory for AI in automated
#   driving" from "DLR" in the morning and from "German Aerospace Center
#   (DLR)" in the evening, with its German version "Werkstudent (w/m/d) -
#   Virtuelles Labor für KI im autonomen Fahren" in the same evening email;
#   "... Data Analytics in Master Data Governance" from the Arbeitsagentur and
#   from Airbus's Workday board, whose rows carry the board name "ag";
#   "Werkstudent KI & Datenanalyse Firmenkundengeschäft - Düsseldorf" and
#   "... - Münster" (Provinzial): one role at two sites, two rows.
# One identity for the three places that decide it: the merge of copies
# before the filters, the filter for jobs already emailed, and a last merge
# among the jobs of one email (node_rank). Two tiers:
#   1. The loose key, as before; or the same employer and the same title once
#      the role word is said one way (Werkstudent = Working Student;
#      Praktikum = Praktikant = Intern = Internship; studentische Hilfskraft =
#      SHK = HiWi = Student Assistant), gender markers and a requisition number
#      are left out and a place at the end of the title is cut. The title must
#      name the work besides the role word. The employer is the company's
#      leading word (two when the first says nothing, as in the loose key) or
#      the employer behind a Workday board name; an acronym, in brackets or as
#      a first word in capitals ("German Aerospace Center (DLR)", "DLR"),
#      counts only at the same place. No date limit, like the loose key.
#   2. Two versions of one ad at the same employer and place, seen within
#      _LANG_COPY_DAYS days, with the same kind of role: the same role word and
#      the same title words in the same order once filler words go and German
#      title words are put into English ("Praktikum im Bereich Customer
#      Analytics & Insights", "Internship Customer Analytics & Insights"); or a
#      German and an English title with the same words in any order, every
#      word with its counterpart ("autonomen Fahren" against "automated
#      driving" through a short phrase list; since 2026-12-04 no word may
#      differ).
# A wrong merge hides a job for good, a missed one repeats a row, so every
# condition errs towards two rows: two different jobs of one employer ("AI
# Security and Compliance Intern" and "Data Analytics and HSE Engagement
# Intern", DHL, Bonn) meet none of them, two titles in one language must keep
# their word order, and copies are joined only when every copy on each side
# names the same employer.
# JOBHUNTER_SAME_JOB=off restores the loose key alone in all three places.
def _same_job_on() -> bool:
    return os.environ.get("JOBHUNTER_SAME_JOB", "on").strip().lower() != "off"


# Copies found in one run always count as seen together; against the emailed
# memory this is the distance to the day the other copy was emailed or posted.
_LANG_COPY_DAYS = 4

# The employment-form word, said one way. A compulsory internship
# ("Pflichtpraktikum") is advertised apart from a voluntary one, so it stays a
# word of the title (Bosch, Abstatt, had both ads in the week to 1 December).
# Werkstudent and studentische Hilfskraft are one kind of role, joined only
# between two languages: DLR advertises one job as "Student assistant" in
# English and as "Werkstudent" in German.
_GENDER_SUFFIX = r"(?:\s?[:*_/]\s?in(?:nen)?\b|\(in(?:nen)?\)|\b)"
_ROLE_WORDS = (
    ("werkstudent", re.compile(
        r"\bwerk\s?student(?:in(?:nen)?|en)?" + _GENDER_SUFFIX
        + r"|\bwerkstudierende[nr]?\b|\bworking\s+students?\b")),
    ("praktikum", re.compile(
        r"\bpraktik(?:um|ums|a)\b|\bpraktikant(?:in(?:nen)?|en)?" + _GENDER_SUFFIX
        + r"|\binterns?\b|\binternships?\b")),
    ("hilfskraft", re.compile(
        r"\bstudentische[nr]?\s+(?:hilfskr(?:aft|äfte)|aushilfen?|mitarbeiter(?:in(?:nen)?)?)\b"
        r"|\bstudent(?:ische[nr]?)?\s+(?:assistants?|assistenz)\b|\bshk\b|\bhiwis?\b")),
)
_ROLE_KIND = {"werkstudent": "student", "hilfskraft": "student", "praktikum": "intern"}
_ROLE_IN_ENGLISH = re.compile(r"working|intern|student\s+assistant")

# Workday boards are read by board name, and scrapers.scrape_workday_cxs keeps
# that name as the company. Where it is not the employer's leading word:
_WORKDAY_BOARD_EMPLOYER = {
    "ag": "airbus", "db": "deutsche bank", "freseniusmedicalcare": "fresenius",
    "analogdevices": "analog", "thermofisher": "thermo", "gevernova": "ge",
}
# "German Aerospace Center (DLR)" and "DLR": an acronym in brackets, or a first
# word in capitals, is a second name for the employer. Short names collide
# across employers, so tier 1 trusts one only at the same place. Country,
# legal-form and department codes are no names.
_BRACKET_ACRONYM = re.compile(r"\(\s*([A-Z][A-Z0-9&+.\-]{1,9})\s*\)")
_CAPITALS_FIRST_WORD = re.compile(r"\s*([A-Z][A-Z0-9&+]{1,9})(?![\w.])")
_NOT_AN_ACRONYM = frozenset({
    "DE", "GER", "DEU", "EU", "EMEA", "DACH", "USA", "US", "UK", "GB", "CH", "AT", "NL", "FR",
    "AG", "SE", "KG", "OHG", "GMBH", "MBH", "EV", "E.V.", "INC", "LTD", "LLC", "PLC", "NRW",
    "HQ", "IT", "HR", "R&D", "RD", "QA", "PR", "AI", "KI", "ML", "BI", "DI", "CT", "BU", "NA",
    "THE", "DIE", "DER", "DAS",
})
# A first word that names a country says nothing about the employer: "German
# Aerospace Center" and "German Research Center for Artificial Intelligence"
# are two employers. (The loose key, which tier 1 still includes, keeps
# "german" alone, so it joins nothing less than before.)
_COUNTRY_FIRST_WORD = frozenset({"german", "european", "europäische", "europäisches", "international"})
# A staffing agency or a job platform advertises its clients' jobs under its
# own name (the week to 1 December had Randstad, Akkodis, Michael Page, Hays,
# Brunel, Haystack): one title at two sites is often two clients. Only the
# loose key joins their ads, as before.
_RE_STAFFING_AGENCY = re.compile(
    r"randstad|adecco|manpower|\bhays\b|robert\s*half|michael\s*page|page\s*personnel|akkodis|brunel|"
    r"amadeus\s*fire|\bgulp\b|orizon|experis|\bmodis\b|grafton|kelly\s*services|trenkwalder|tempton|"
    r"haystack|personal(?:dienst|service|vermittlung|beratung|berater|management|leasing|partner)|"
    r"\bpersonal\b|zeitarbeit|arbeitnehmer(?:ü|ue)berlassung|recruit|staffing|headhunt",
    re.IGNORECASE)


def _company_ids(company: str, source: str = "") -> tuple[frozenset, frozenset]:
    """(the leading-word names tier 1 knows an employer by, its acronyms);
    none for a staffing agency."""
    if _RE_STAFFING_AGENCY.search(company or ""):
        return frozenset(), frozenset()
    toks = re.findall(r"[a-z0-9äöüß]+", _normalize_company(company))
    names = set()
    if toks:
        # A one-letter first word ("E.ON" -> "e") is no name on its own either.
        generic = (toks[0] in _GENERIC_FIRST_WORD or toks[0] in _COUNTRY_FIRST_WORD
                   or len(toks[0]) == 1)
        names.add(" ".join(toks[:2]) if generic and len(toks) > 1 else toks[0])
    raw = company or ""
    found = [m.group(1) for m in _BRACKET_ACRONYM.finditer(raw)]
    first = _CAPITALS_FIRST_WORD.match(raw)
    if first:
        found.append(first.group(1))
    acronyms = set()
    for name in found:
        name = name.rstrip(".-")
        if len(name) >= 2 and name.upper() not in _NOT_AN_ACRONYM:
            acronyms.add(name.lower())
    if source == "Workday-CXS":
        employer = _WORKDAY_BOARD_EMPLOYER.get(raw.strip().lower())
        if employer:
            names.add(employer)
    return frozenset(names), frozenset(acronyms)


def _fold_place(s: str) -> str:
    s = (s or "").lower().replace("ß", "ss")
    for a, b in (("ä", "a"), ("ö", "o"), ("ü", "u"), ("ae", "a"), ("oe", "o"), ("ue", "u")):
        s = s.replace(a, b)
    return s


_PLACE_ALIAS = {"munich": "munchen", "cologne": "koln", "nuremberg": "nurnberg",
                "hanover": "hannover", "brunswick": "braunschweig"}
_PLACE_NOT_A_TOWN = (
    "germany", "deutschland", "federal republic of germany", "nrw", "north rhine-westphalia",
    "north rhine westphalia", "nordrhein-westfalen", "nordrhein westfalen", "remote", "hybrid",
    "homeoffice", "home office", "home-office", "mobile", "europe", "europa", "emea", "dach",
    "worldwide", "anywhere", "bundesweit", "deutschlandweit", "germany-wide", "multiple locations",
    "various locations", "locations", "location", "standorte", "standort", "kreis", "landkreis",
    "region", "metropolregion", "area", "greater",
)
_PLACE_CACHE: dict = {}


def _place_lists() -> tuple[frozenset, frozenset]:
    """(words that are no town, town names a title may end with), folded."""
    if not _PLACE_CACHE:
        from filters import GERMAN_PLACES, OTHER_STATE_NAMES
        _PLACE_CACHE["drop"] = frozenset(_fold_place(w) for w in _PLACE_NOT_A_TOWN + tuple(OTHER_STATE_NAMES))
        _PLACE_CACHE["towns"] = frozenset(
            _fold_place(w) for w in tuple(GERMAN_PLACES) + _COMMUTABLE_FROM_BONN
            + _NON_COMMUTABLE_DE_CITIES + tuple(_PLACE_ALIAS) + ("frankfurt am main",))
    return _PLACE_CACHE["drop"], _PLACE_CACHE["towns"]


def _place_keys(location: str) -> frozenset:
    """The towns a location names, folded: "Düsseldorf, North Rhine-Westphalia,
    Germany" -> {"dusseldorf"}; "Germany" and "Remote" name none."""
    drop, _ = _place_lists()
    keys = set()
    for part in re.split(r"[,;/|·()]|\s[-–—]\s", (location or "").lower()):
        p = re.sub(r"\bst\.?\s+", "sankt ", part.strip())
        p = _fold_place(re.sub(r"\d+", " ", p))
        p = re.split(r"\s(?:am|an der|an|im|bei|a\.\s?d\.)\s", f" {' '.join(p.split())} ")[0]
        p = p.strip(" .-")
        if len(p) > 2 and p not in drop:
            keys.add(_PLACE_ALIAS.get(p, p))
    return frozenset(keys)


# "... - Düsseldorf", "... (Münster)", "... in Köln oder remote": a place at the
# end of a title. Only a separated tail made of nothing but place names goes,
# so "Remote Sensing", "Data Analyst - Marketing" and "Developer - Mobile" (the
# apps, not the way of working) keep their words.
_TITLE_TAIL_SEP = re.compile(r"\s[-–—|]\s|,\s|\s\(|\sin\s")
_TITLE_TAIL_SPLIT = re.compile(r"\s*(?:/|,|&|\+|\bund\b|\boder\b|\bor\b|\band\b)\s*")
_TITLE_TAIL_FILLER = re.compile(r"\b(?:standorte?|locations?|in|am|im)\b|100\s?%")
_TITLE_TAIL_MODE = frozenset({"remote", "hybrid", "homeoffice", "home office", "vor ort",
                              "onsite", "on site", "bundesweit", "deutschlandweit"})


def _strip_title_tail(t: str, location: str = "") -> str:
    _, towns = _place_lists()
    places = towns | _place_keys(location)
    for _ in range(2):
        cut = None
        for cut in _TITLE_TAIL_SEP.finditer(t):
            pass
        if cut is None:
            break
        tail = _TITLE_TAIL_FILLER.sub(" ", t[cut.end():].strip(" )"))
        parts = [" ".join(p.split()) for p in _TITLE_TAIL_SPLIT.split(tail)]
        parts = [_fold_place(p) for p in parts if p]
        head = t[:cut.start()].strip(" -–—|,(")
        if not parts or not head or not all(p in places or p in _TITLE_TAIL_MODE for p in parts):
            break
        t = head
    return t


# Gender markers _ANY_GENDER_MARKER does not know: "(m/v/x)", "(w/m/div.)".
_MORE_GENDER_MARKER = re.compile(
    r"\(\s*(?:[mwfdxvin*]|div\.?|divers)(?:\s*/\s*(?:[mwfdxvin*]|div\.?|divers)){1,3}\s*\)")


def _title_parts(title: str, location: str = "") -> tuple[tuple, list, int, int]:
    """(role words said one way, the other words of the title in order, how
    many role words were written in German, how many in English)."""
    t = _ANY_GENDER_MARKER.sub(" ", _normalize(title))
    t = _MORE_GENDER_MARKER.sub(" ", t)
    t = _REQ_ID_TAIL.sub("", t.strip())
    t = _strip_title_tail(t, location)
    t = _REQ_ID_TAIL.sub("", t.strip())
    roles, german, english = [], 0, 0
    for canon, rx in _ROLE_WORDS:
        for m in rx.finditer(t):
            if _ROLE_IN_ENGLISH.match(m.group(0)):
                english += 1
            else:
                german += 1
        t, n = rx.subn(" ", t)
        if n:
            roles.append(canon)
    return tuple(roles), re.findall(r"[a-z0-9äöüß]+", t), german, english


# German title words in English, for tier 2 only. Inflected forms ("virtuelles",
# "autonomen") and two-part compounds ("datenanalyse", "softwareentwicklung")
# are found from these. Kept small and one-to-one: a word that has two
# translations would make two different titles look alike.
_DE_TITLE_WORDS = {
    "daten": "data", "analyse": "analysis", "analysen": "analysis", "analytik": "analytics",
    "ki": "ai", "künstlich": "artificial", "intelligenz": "intelligence", "maschinell": "machine",
    "lernen": "learning", "entwicklung": "development", "entwickler": "developer",
    "entwicklerin": "developer", "anwendung": "application", "anwendungen": "application",
    "forschung": "research", "wissenschaft": "science", "wissenschaften": "science",
    "wissenschaftlich": "scientific", "informatik": "computer science",
    "wirtschaftsinformatik": "business informatics", "automatisierung": "automation",
    "digitalisierung": "digitalization", "prozess": "process", "prozesse": "process",
    "optimierung": "optimization", "sicherheit": "security", "qualität": "quality",
    "qualitätssicherung": "quality assurance", "virtuell": "virtual", "labor": "laboratory",
    "autonom": "autonomous", "fahren": "driving", "fahrzeug": "vehicle", "fahrzeuge": "vehicle",
    "steuerung": "control", "bild": "image", "verarbeitung": "processing", "sprach": "language",
    "sprache": "language", "modell": "model", "modelle": "model", "modellierung": "modeling",
    "berichtswesen": "reporting", "bericht": "report", "berichte": "report", "vertrieb": "sales",
    "einkauf": "procurement", "beschaffung": "procurement", "logistik": "logistics",
    "produktion": "production", "fertigung": "manufacturing", "energie": "energy",
    "kunde": "customer", "kunden": "customer", "finanzen": "finance",
    "rechnungswesen": "accounting", "technologie": "technology", "technologien": "technology",
    "technik": "engineering", "strategie": "strategy", "projekt": "project", "projekte": "project",
    "unterstützung": "support", "werkzeug": "tool", "werkzeuge": "tool", "plattform": "platform",
    "infrastruktur": "infrastructure", "architektur": "architecture", "system": "system",
    "systeme": "system", "schnittstelle": "interface", "schnittstellen": "interface",
    "visualisierung": "visualization", "stammdaten": "master data", "agent": "agent",
    "agenten": "agent", "generativ": "generative", "robotik": "robotics",
    "elektrotechnik": "electrical engineering", "maschinenbau": "mechanical engineering",
    "maschine": "machine", "maschinen": "machine", "netz": "network", "netze": "network",
    "netzwerk": "network", "absicherung": "validation", "geschäft": "business",
    "mathematik": "mathematics", "statistik": "statistics", "physik": "physics",
    "medizin": "medicine", "medizinisch": "medical", "gesundheit": "health",
    "nachhaltigkeit": "sustainability", "mobilität": "mobility", "luftfahrt": "aviation",
    "raumfahrt": "space", "kommunikation": "communication", "betrieb": "operations",
    "wartung": "maintenance", "überwachung": "monitoring", "lösung": "solution",
    "lösungen": "solution", "dokumentation": "documentation", "industrie": "industry",
    "digital": "digital", "global": "global", "intelligent": "intelligent",
    "innovation": "innovation", "innovationen": "innovation",
}
# English words that German compounds borrow ("Datenmanagement",
# "Softwareentwicklung"); a compound needs at least one German part.
_EN_COMPOUND_PARTS = frozenset({
    "software", "management", "engineering", "integration", "governance", "cloud", "data", "test",
    "service", "web", "it", "app", "analytics", "controlling", "marketing", "design", "business",
    "security", "simulation", "plattform", "tool", "tools",
})
# Words that carry no topic. The German and the English ones also tell the
# language of a title ("Praktikum im Bereich ...", "... for AI in ...").
_DE_FILLER = frozenset({
    "und", "oder", "sowie", "für", "fur", "fuer", "im", "der", "die", "das", "des", "dem", "den",
    "von", "vom", "zur", "zum", "mit", "bei", "auf", "am", "als", "aus", "ein", "eine", "einen",
    "einer", "eines", "bereich", "bereichen", "schwerpunkt", "fokus",
})
_EN_FILLER = frozenset({
    "and", "or", "for", "the", "of", "with", "at", "on", "to", "as", "a", "area", "field", "focus",
    "within", "into",
})
_TITLE_FILLER = _DE_FILLER | _EN_FILLER | {"in", "an"}
_EN_SYNONYM = {"lab": "laboratory", "labs": "laboratory"}
_EN_BIGRAM = {("artificial", "intelligence"): "ai", ("machine", "learning"): "ml"}


def _fold_de(w: str) -> str:
    return w.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")


_DE_EN = {_fold_de(k): v for k, v in _DE_TITLE_WORDS.items()}
_WORD_EN_CACHE: dict = {}


def _de_word(w: str):
    """(English, is it German) for a folded German title word, inflected or
    not; None if unknown. A word spelled the same in both languages ("system",
    "digital", "agents") proves nothing about the language; "systeme" does."""
    if w in _DE_EN:
        return _DE_EN[w], _DE_EN[w] != w
    for end in ("en", "er", "es", "em", "e", "n", "s"):
        stem = w[:-len(end)]
        if w.endswith(end) and len(stem) >= 3 and stem in _DE_EN:
            return _DE_EN[stem], end != "s" or _DE_EN[stem] != stem
    return None


def _title_word_en(w: str) -> tuple[tuple, bool]:
    """(English words for one title word, whether the word was German)."""
    hit = _WORD_EN_CACHE.get(w)
    if hit is not None:
        return hit
    f = _fold_de(w)
    found = _de_word(f)
    out = (tuple(found[0].split()), found[1]) if found else None
    if out is None:
        # Two-part compounds, with or without the linking s: "datenanalyse",
        # "softwareentwicklung", "qualitaetsmanagement".
        for i in range(3, len(f) - 3):
            a, b = f[:i], f[i:]
            a_de = _de_word(a) or (_de_word(a[:-1]) if a.endswith("s") else None)
            b_de = _de_word(b)
            if ((a_de or a in _EN_COMPOUND_PARTS) and (b_de or b in _EN_COMPOUND_PARTS)
                    and (a_de or b_de)):
                out = (tuple((a_de[0] if a_de else a).split())
                       + tuple((b_de[0] if b_de else b).split()), True)
                break
    if out is None:
        out = ((_EN_SYNONYM.get(w, w),), bool(re.search(r"[äöüß]", w)))
    _WORD_EN_CACHE[w] = out
    return out


def _singular(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if w.endswith(("sses", "xes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is", "ics")):
        return w[:-1]
    return w


def _title_tokens(words: list) -> tuple[tuple, float, int, int, int]:
    """The title's words in English and in order, filler words left out; the
    share of them that were German; how many were German; how many filler
    words were German, and how many English. One-letter words stay: "E/E",
    "C++" and "R" tell two titles apart."""
    out, german, counted, de_fill, en_fill = [], 0, 0, 0, 0
    for w in words:
        if w in _TITLE_FILLER:
            de_fill += w in _DE_FILLER
            en_fill += w in _EN_FILLER
            continue
        en, de = _title_word_en(w)
        counted += 1
        german += de
        out.extend(en)
    toks, i = [], 0
    while i < len(out):
        pair = tuple(out[i:i + 2])
        if pair in _EN_BIGRAM:
            toks.append(_EN_BIGRAM[pair])
            i += 2
            continue
        toks.append(_singular(out[i]))
        i += 1
    seq = tuple(t for t in toks if t not in _TITLE_FILLER)
    return seq, german / max(1, counted), german, de_fill, en_fill


def _title_language(german: int, english: int, share: float) -> str:
    """"en" for a title with an English word (role or filler) and no German
    one; "de" for one with no English word and two German words, or mostly
    German title words; "" for mixed or unknown titles."""
    if english and not german:
        return "en"
    if german and not english and (german >= 2 or share >= 0.5):
        return "de"
    return ""


def _iso_day(value):
    """Day number of an ISO date or timestamp ("2026-11-25", "2026-11-25T13:56:36Z"); None otherwise."""
    m = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", str(value or ""))
    if not m:
        return None
    from datetime import date as _date
    try:
        return _date(int(m.group(1)), int(m.group(2)), int(m.group(3))).toordinal()
    except ValueError:
        return None


class _Ident:
    """What the two tiers compare. Built once per copy."""
    __slots__ = ("loose", "names", "acronyms", "title", "roles", "kind", "seq", "tokens", "share",
                 "lang", "place", "days")


def _ident(j: dict, seen_day=None) -> _Ident:
    i = _Ident()
    i.loose = _loose_key(j)
    i.names, i.acronyms = _company_ids(j.get("company") or "", j.get("source") or "")
    roles, words, role_de, role_en = _title_parts(j.get("title") or "", j.get("location") or "")
    i.seq, i.share, de_words, de_fill, en_fill = _title_tokens(words)
    i.tokens = frozenset(i.seq)
    # The title must name the work besides the role word: "Werkstudent
    # (m/w/d)" and "Working Student (m/f/d)" of one employer can be two jobs.
    i.title = " ".join(roles + tuple(words)) if i.seq else ""
    i.roles = frozenset(roles)
    i.kind = frozenset(_ROLE_KIND[r] for r in roles)
    i.lang = _title_language(role_de + de_fill + de_words, role_en + en_fill, i.share)
    i.place = _place_keys(j.get("location") or "")
    days = {seen_day} if seen_day is not None else set()
    posted = _iso_day(j.get("posted_at"))
    if posted is not None:
        days.add(posted)
    i.days = frozenset(days)
    return i


def _exact_keys(i: _Ident) -> list:
    """Tier 1: the loose key; employer and title for every leading-word name
    of the employer, and for every acronym at each of its places."""
    keys = [("L", i.loose)] if i.loose.strip(":") else []
    if i.title:
        keys.extend(("C", c, i.title) for c in i.names)
        keys.extend(("A", c, i.title, p) for c in i.acronyms for p in i.place)
    return keys


def _same_employer(a: _Ident, b: _Ident) -> bool:
    """The same leading-word name, or the same acronym at the same place."""
    return bool(a.names & b.names) or bool(a.acronyms & b.acronyms and a.place & b.place)


def _language_copies(a: _Ident, b: _Ident) -> bool:
    """Tier 2: two versions of one ad (see the block comment above)."""
    if not (a.place & b.place) or a.kind != b.kind or not _same_employer(a, b):
        return False
    if not any(abs(x - y) <= _LANG_COPY_DAYS for x in a.days for y in b.days):
        return False
    if len(a.seq) < 2 or len(b.seq) < 2:
        return False
    if a.roles == b.roles and a.seq == b.seq:
        return True                       # filler words, spelling, a word put into English
    # Otherwise only a German and an English title: in one language a
    # different word order or role word can be another job ("Intern Service
    # Sales" and "Intern Sales Service", KONE; Werkstudent and studentische
    # Hilfskraft at one institute).
    if {a.lang, b.lang} != {"de", "en"}:
        return False
    if a.tokens == b.tokens:
        return True
    # Otherwise every word of one title must have its counterpart in the
    # other, through the word list above (2026-12-04). Until then one word in
    # five could differ, and two jobs of one employer became one row:
    # "Werkstudent Datenanalyse und KI Entwicklung im Vertrieb" and "Working
    # Student Data Analysis and AI Development in Marketing" (the check of 4
    # December 2026; the Vertrieb ad was marked seen with no verdict). The
    # word that differs is mostly the one that names the department, the
    # field, the product, the technology or the place, so no word may differ:
    # when in doubt, two rows. DLR's "autonomen Fahren" against "automated
    # driving" is a counterpart of its own (_EN_COUNTERPART_PHRASES).
    return _counterpart_tokens(a.seq) == _counterpart_tokens(b.seq)


# Established English words that the one-to-one word list cannot give: the
# English ad of a job can use another word than the translation of the German
# ad's word. DLR advertised "Virtuelles Labor für KI im autonomen Fahren" as
# "Virtual laboratory for AI in automated driving" (30 November 2026). Kept as
# phrases, so "Automated Systems" and "Autonome Systeme" stay two jobs.
_EN_COUNTERPART_PHRASES = {("automated", "driving"): ("autonomous", "driving")}


def _counterpart_tokens(seq: tuple) -> frozenset:
    """The title's English words with each counterpart phrase said one way."""
    out, i = [], 0
    while i < len(seq):
        for phrase, same in _EN_COUNTERPART_PHRASES.items():
            if tuple(seq[i:i + len(phrase)]) == phrase:
                out.extend(same)
                i += len(phrase)
                break
        else:
            out.append(seq[i])
            i += 1
    return frozenset(out)


def _one_job(a: _Ident, b: _Ident) -> bool:
    return bool(set(_exact_keys(a)) & set(_exact_keys(b))) or _language_copies(a, b)


def _group_copies(jobs: list[dict], identity: bool = True, ready=None) -> list[list[dict]]:
    """The copies of each job, in input order; groups in the order of their
    first copy. Rows with neither company nor title are left out, as the
    loose-key merge always did. `ready(job)`: may this row be joined by more
    than the loose key (None: every row may)."""
    if not identity:
        by_key: dict[str, list] = {}
        for j in jobs:
            key = _loose_key(j)
            if key.strip(":"):
                by_key.setdefault(key, []).append(j)
        return list(by_key.values())
    from datetime import date as _date
    today = _date.today().toordinal()
    rows, ids = [], []
    for j in jobs:
        ident = _ident(j, today)
        if ident.loose.strip(":"):
            rows.append(j)
            ids.append(ident)
    parent = list(range(len(rows)))
    members = {i: [i] for i in range(len(rows))}
    ok = [ready is None or bool(ready(j)) for j in rows]

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(a, b):
        ra, rb = sorted((find(a), find(b)))
        if ra != rb:
            parent[rb] = ra
            members[ra].extend(members.pop(rb))

    def may_join(ra, rb):
        """Every copy on each side is ready and names the same employer: the
        loose key joins "German Aerospace Center" and "German Research Center"
        ads of one title, and DLR's own copy must not follow into that pair."""
        return (all(ok[p] for p in members[ra] + members[rb])
                and all(_same_employer(ids[p], ids[q]) for p in members[ra] for q in members[rb]))

    # The loose key joins what it always joined.
    first: dict = {}
    for i, ident in enumerate(ids):
        if ident.loose in first:
            join(first[ident.loose], i)
        else:
            first[ident.loose] = i
    # Employer and title (tier 1 beyond the loose key).
    holders: dict = {}
    for i, ident in enumerate(ids):
        for key in _exact_keys(ident):
            if key[0] != "L":
                holders.setdefault(key, []).append(i)
    for held in holders.values():
        for n, i in enumerate(held):
            for k in held[:n]:
                ra, rb = find(k), find(i)
                if ra == rb:
                    break
                if may_join(ra, rb):
                    join(ra, rb)
                    break
    # Tier 2 compares copies of one employer at one place only.
    buckets: dict = {}
    for i, ident in enumerate(ids):
        if ident.place and len(ident.seq) >= 2:
            for name in [("N", c) for c in ident.names] + [("A", c) for c in ident.acronyms]:
                for p in ident.place:
                    buckets.setdefault((name, p), []).append(i)

    def tells(i):
        return bool(ids[i].place) and len(ids[i].seq) >= 2

    for bucket in buckets.values():
        for x in range(len(bucket)):
            for y in range(x + 1, len(bucket)):
                a, b = bucket[x], bucket[y]
                ra, rb = find(a), find(b)
                if ra == rb or not _language_copies(ids[a], ids[b]):
                    continue
                # Every copy with the words to tell agrees as well, so versions
                # never chain two different jobs.
                if may_join(ra, rb) and all(
                        _one_job(ids[p], ids[q]) for p in members[ra] if tells(p)
                        for q in members[rb] if tells(q)):
                    join(ra, rb)
    return [[rows[i] for i in sorted(members[r])] for r in sorted(members)]


def _own_site(j: dict) -> bool:
    """The employer's own board or ATS, not a job board or a web search."""
    src = j.get("source", "")
    return src in _LONG_LIVED_SOURCES or src in _EMPLOYER_ATS_SOURCES


def _ad_language(j: dict) -> str:
    """"en" when the ad text reads as English, "de" when it is long enough to
    judge and does not, "" when it is too short to tell."""
    body = (j.get("description") or "").lower()
    if j.get("_stub") or len(re.findall(r"[a-zäöüß]+", body)) < _BODY_MIN_WORDS:
        return ""
    return "en" if _reads_as_english(body) else "de"


def _text_judged(j: dict) -> bool:
    """May this copy be joined before the filters by more than the loose key?
    Only when its text can be judged, or when it is known by title only (it
    wins against a copy with text only where that copy's place would drop it,
    _better_copy). The copy kept must pass the language
    filter wherever the other would: a German ad kept against an English copy
    that is still a stub is dropped for a full-time role while the stub is
    marked seen with it, and a stub kept against an ad with text is lost when
    its page cannot be fetched. Such copies stay two rows until the last merge
    in node_rank, after both were read and scored."""
    return _title_only(j) or _ad_language(j) != ""


def _title_only(j: dict) -> bool:
    """Known by title only: its site refuses the page (_by_hand), or, since
    2026-12-11 (follow-up), its page is not the ad and it keeps only a snippet
    (_page_not_ad). Such a copy gives way to a copy with its ad text: an English
    snippet kept over a German copy with the whole ad listed the job by hand
    instead of judging it. Since 2026-12-17 it stays when only its own place
    passes the place checks (_better_copy). JOBHUNTER_WEB_AD_CHECK=off reads
    _by_hand alone."""
    return bool(j.get("_by_hand")) or _page_not_ad(j)


def _copy_note(j: dict) -> dict:
    """What the email row and the emailed memory keep of a merged copy (the
    title since 2026-12-04, for a town that only the title names)."""
    return {"id": j.get("id") or "", "key": _digest_key(j), "url": j.get("url") or "",
            "source": j.get("source") or "", "location": j.get("location") or "",
            "title": (j.get("title") or "")[:160]}


def _merged_note(j: dict) -> dict:
    """What the audit row of a merged copy names (2026-12-04)."""
    return {"id": j.get("id") or "", "title": (j.get("title") or "")[:160],
            "company": (j.get("company") or "")[:80], "location": (j.get("location") or "")[:80],
            "source": j.get("source") or "", "url": j.get("url") or ""}


def _merged_audit_row(copy: dict, kept: dict, step: str, **extra) -> dict:
    """The audit row of a copy merged into `kept`: which copy it went with."""
    return _audit_row(copy, "merged", why=step, into_id=kept.get("id", ""),
                      into_title=(kept.get("title") or "")[:160], into_source=kept.get("source", ""),
                      into_url=kept.get("url", ""), **extra)


def _merge_copies(kept: dict, group: list[dict], identity: bool = True) -> None:
    """Record every copy of the job on the kept one."""
    # Every source the job was seen on survives on the kept copy
    # (2026-11-13): until then only the winner's source was recorded, so
    # per-source yield credited company boards with jobs LinkedIn and
    # Indeed had found too (both have priority 0 and lose every tie).
    kept["_seen_on"] = sorted({s for c in group for s in (c.get("_seen_on") or [c.get("source", "")])})
    # Every id merged into the kept copy (2026-11-17). The copies that
    # lose are the same job, and node_persist marks them seen with it.
    # Until then a losing copy stayed unseen: when it turned up alone on
    # a later day it looked like a job the pipeline had never read.
    merged = {i for c in group for i in (c.get("_merged_ids") or [])} | {c.get("id") for c in group}
    kept["_merged_ids"] = sorted(i for i in merged if i and i != kept.get("id"))
    # Each merged copy as it was read, for its audit row (2026-12-04): it is
    # marked seen with the kept one, and without a row of its own a wrong
    # merge left no trace (node_filter and _one_row_per_job write the rows).
    rows, have = [], {kept.get("id")}
    for c in group:
        for r in list(c.get("_merged_from") or []) + ([] if c is kept else [_merged_note(c)]):
            if r.get("id") and r["id"] not in have:
                have.add(r["id"])
                rows.append(r)
    kept["_merged_from"] = rows
    if not identity:
        return
    # Each other copy's link, source, place and company+title key (2026-12-01):
    # the email row says where else the job stands, and node_persist records
    # the keys as emailed, so a copy that comes back alone is blocked.
    also, seen = [], set()
    for c in group:
        notes = list(c.get("_also") or []) + ([] if c is kept else [_copy_note(c)])
        for e in notes:
            mark = (e.get("id"), e.get("url"))
            if e.get("id") == kept.get("id") or mark in seen:
                continue
            seen.add(mark)
            also.append(e)
    kept["_also"] = also
    # One role at several sites: the other places, for the email row. The
    # towns a title ends with count too (2026-12-04): one employer's "Event
    # Coordinator - <town>" ads all said "Remote, Germany" and became one row
    # with no word about the other towns.
    here = _named_places(str(kept.get("title") or ""), str(kept.get("location") or ""))
    places = []
    for e in also:
        loc, title = str(e.get("location") or ""), str(e.get("title") or "")
        keys = _named_places(title, loc)
        # The town as written: "Nordrhein-Westfalen, Münster" -> "Münster";
        # from the title when the place names none.
        name = next((p.strip() for p in loc.split(",") if _place_keys(p)), "")
        if not name and _title_towns(title, loc):
            name = _RE_TITLE_TAIL_TEXT.split(title)[-1].strip(" ()")
        if keys and not keys & here and name and name not in places:
            places.append(name)
            here = here | keys
    kept["_also_places"] = places


def _in_focus(j: dict) -> bool:
    """Would this copy survive the focus-area rule? Probes a copy, so the job
    itself is not tagged here. Unknown wins, as in the filter itself. A row whose
    page is not the ad is read with the text its page gave, as the filter reads
    it (2026-12-17, _with_page_text)."""
    try:
        probe = dict(j)
        _tag_where_with_page(probe)
        return _in_focus_with_page(probe)
    except Exception:
        return True


def _place_kept(j: dict) -> bool:
    """Would the place checks of node_filter keep this copy (2026-12-17, for
    _better_copy): the Location filter and the focus-area rule, with the form of
    its title and text, as an internship passes anywhere in Germany? Unknown wins."""
    try:
        probe = dict(j, _form=_job_form(j))
        return _attendable_with_page(probe) and _in_focus(probe)
    except Exception:
        return True


def _dedup_cross_source(jobs: list[dict]) -> list[dict]:
    """
    Collapse duplicates across sources keyed on (normalized company, title).
    Keeps one row per logical job.

    Which copy survives matters, because the key carries no location and this
    runs BEFORE the geography filters. An employer that posts the same title
    in Munich and in Köln produced one survivor; when that was the Munich
    copy, the focus-area filter then dropped it and the Köln job was gone -
    every day, for as long as the Munich copy stayed listed. So the copy that
    is inside the focus area wins first; source priority and description
    length only break ties between copies that are equally reachable.

    Since 2026-12-01 the copies are found by the identity above (one employer,
    one title in any of its spellings and languages), and among copies that
    are equally reachable the one with an English ad text wins, then the
    employer's own site, then, between two job boards, the copy with more
    text: a 500-character Adzuna snippet no longer beats a full LinkedIn ad.
    """
    identity = _same_job_on()
    try:
        groups = _group_copies(jobs, identity, ready=_text_judged)
    except Exception as e:                    # a run is never lost to the identity: the loose key as before
        print(f"[One row per job] merge before the filters fell back to the loose key: {type(e).__name__}")
        identity = False
        groups = _group_copies(jobs, False)
    out = []
    for group in groups:
        kept = group[0]
        for j in group[1:]:
            if _better_copy(j, kept, identity):
                kept = j
        if len(group) > 1:
            _merge_copies(kept, group, identity)
        out.append(kept)
    return out


def _better_copy(j: dict, prior: dict, identity: bool = True) -> bool:
    """Should copy j be kept instead of prior? Decided before any score."""
    if bool(j.get("_known_ad")) != bool(prior.get("_known_ad")):
        # A Workday ad judged in an earlier run comes back without its text
        # (2026-12-28, scrapers._wd_known_skipped) and is dropped by its id. A
        # copy from another source never goes with it: it is judged by its own
        # text, or stopped by the emailed memory, which knows the merged copy.
        return not j.get("_known_ad")
    if _title_only(j) != _title_only(prior):
        # One copy is known by title only (its site refuses the page, or its
        # page is not the ad), the other can be read and scored: the readable
        # one stays.
        # 2026-12-17: unless its place would drop it and the other's would not.
        # The key of a job names no town, so a role in Bonn known by its snippet
        # lost to the same title's ad in München, on-site; the focus-area rule then
        # dropped that ad, both ids were marked seen and the Bonn role was gone.
        # It stays now and is listed by hand. For a row whose site refuses the page
        # (_by_hand) JOBHUNTER_BY_HAND_MEMORY=off keeps the readable copy as on 10
        # December; a row whose page is not the ad had no mark then, and the copy
        # in the focus area won.
        stub, full = (j, prior) if _title_only(j) else (prior, j)
        if ((_page_not_ad(stub) or _by_hand_memory_on())
                and _place_kept(stub) and not _place_kept(full)):
            return stub is j
        return full is j
    cur_focus, prv_focus = _in_focus(j), _in_focus(prior)
    if cur_focus != prv_focus:
        return cur_focus
    if identity:
        # Only when both texts can be judged: an English stub never beats a
        # German ad with text, whose job would be lost if the stub's page
        # could not be fetched.
        langs = (_ad_language(j), _ad_language(prior))
        if set(langs) == {"en", "de"}:
            return langs[0] == "en"
        cur_own, prv_own = _own_site(j), _own_site(prior)
        if cur_own != prv_own:
            return cur_own
        if not cur_own:
            cur_len, prv_len = len(j.get("description") or ""), len(prior.get("description") or "")
            if cur_len != prv_len:
                return cur_len > prv_len
    cur_pri = _SOURCE_PRIORITY.get(j.get("source", ""), 0)
    prv_pri = _SOURCE_PRIORITY.get(prior.get("source", ""), 0)
    if cur_pri != prv_pri:
        return cur_pri > prv_pri
    # Tie-break: prefer the row with the longer description (more signal)
    return len(j.get("description") or "") > len(prior.get("description") or "")


def _one_row_per_job(good: list[dict]) -> list[dict]:
    """The last merge (2026-12-01), among the jobs that passed the score
    threshold: copies the merge before the filters did not join (a body that
    arrived late, a copy from a list read between the runs) become one row.
    Shown: the English ad before the German one, the employer's own site
    before a job board, then the higher score; with the highest score of the
    copies. The others are marked seen and emailed with it (node_persist)."""
    if not _same_job_on() or len(good) < 2:
        return good
    try:
        groups = _group_copies(good)
    except Exception as e:                    # a repeated row, never a lost email
        print(f"[One row per job] last merge skipped: {type(e).__name__}")
        return good
    out = []
    for group in groups:
        if len(group) == 1:
            out.append(group[0])
            continue
        kept = max(group, key=lambda c: (not c.get("_german_ad"), _own_site(c), c.get("score", 0)))
        top_copy = max(group, key=lambda c: c.get("score", 0))
        best = top_copy.get("score", 0)
        _merge_copies(kept, group)
        for c in group:                       # each folded copy names the row shown (2026-12-04)
            if c is not kept:
                _RUN_AUDIT.append(_merged_audit_row(c, kept, "merged into one email row",
                                                    score=c.get("score", 0)))
        # The row says the role was emailed for another site when any copy did.
        sites = [s for c in [kept] + group for s in (c.get("_other_site") or [])]
        if sites:
            kept["_other_site"] = [s for n, s in enumerate(sites) if s not in sites[:n]][:3]
        if best > kept.get("score", 0):
            kept["_own_score"] = kept.get("score", 0)
            kept["score"] = best
            # The reason shown is this copy's own, which can name a cap below
            # the score: the row says whose score it is (2026-12-02).
            kept["_score_from"] = str(top_copy.get("source") or "another source")
        print(f"[One row per job] {kept.get('title', '')[:60]} @ {kept.get('company', '')[:30]}: "
              f"{len(group)} copies, shown from {kept.get('source', '')} with {kept.get('score', 0)}")
        out.append(kept)
    return out


def _note_row(j: dict) -> None:
    """Facts for two tags in the email row (2026-12-01; notifier._build_html):
    how much ad text the score rests on, and for a German ad the wording that
    says German is not needed. JOBHUNTER_ROW_TAGS=off leaves both out."""
    if os.environ.get("JOBHUNTER_ROW_TAGS", "on").strip().lower() == "off":
        return
    text = j.get("description") or ""
    try:
        import scorer as _sc
        shown = getattr(_sc, "SNIPPET_CHARS", 0)
    except Exception:
        shown = 0
    j["_scored_chars"] = min(len(text), shown) if isinstance(shown, int) and shown > 0 else len(text)
    if j.get("_german_ad"):
        try:
            import evidence
            quote = evidence.german_not_required(text)
        except Exception:
            quote = ""
        if quote:
            j["_german_optional"] = quote

# German words anywhere in the title = German-language role
_GERMAN_TITLE_KEYWORDS = {
    "künstliche", "intelligenz", "entwicklung", "algorithmen",
    "wissenschaft", "kenntnisse", "wissenschaftler", "analytiker",
    "datenanalyse", "maschinelles", "verarbeitung", "forschung",
    "ausbildung", "gestützte", "gestützt", "bereich", "weiterentwicklung",
    "automatisierung", "digitalisierung", "daten", "geschlechter",
    "abschlussarbeit", "projektionsoptiken", "datenerfassung",
    "berichterstattung", "lieferkette", "alle", "statistiken",
}

# German function words - used constantly in German prose, essentially never in
# English prose, so their density is a reliable language signal.
_GERMAN_FUNCTION_WORDS = {
    "und", "oder", "der", "die", "das", "den", "dem", "des", "ein", "eine",
    "einen", "einem", "einer", "eines", "mit", "für", "von", "bei", "aus",
    "auf", "über", "unter", "durch", "nach", "vor", "zum", "zur", "im", "am",
    "ist", "sind", "war", "wird", "werden", "wurde", "haben", "hat", "hast",
    "sich", "wir", "uns", "unser", "unsere", "unseren", "unserem", "du",
    "dein", "deine", "deinen", "deinem", "dich", "dir", "sie", "ihre", "ihren",
    "nicht", "auch", "sowie", "wie", "als", "aber", "wenn", "dass", "damit",
    "kannst", "kann", "sollst", "willst", "bringst", "arbeitest", "gerne",
    "bereich", "erfahrung", "kenntnisse", "aufgaben", "profil", "stelle",
}
# Share of German function words above which the body is treated as German.
# Calibrated on real digests: German postings land around 0.15-0.30, English
# postings near 0.00-0.02, and English postings that merely mention German as a
# nice-to-have stay well under this.
_GERMAN_BODY_THRESHOLD = 0.08

# German gender markers, any bracket style: (m/w/d) (w/m/d) (d/m/w) (gn)
# (f/m/x) (m/f/x) (F/M/*) (m/w/x) (all genders)
_RE_GENDER_MARKER = re.compile(
    r"\(\s*(?:"
    r"[mwdfxgn](?:\s*/\s*[mwdfxgn*])+"      # m/w/d, f/m/x, F/M/*, m/w/x
    r"|gn"                                   # (gn) = geschlechtsneutral
    r"|all\s+genders?"
    r")\s*\)",
    re.IGNORECASE,
)

# If the title contains any of these → almost certainly German-language
_GERMAN_TITLE_FRAGMENTS = (
    "ki-", "-ki", "ki ", " ki ", "künstlich", "entwickl", "daten",
    "gestütz", "automatisier", "digitalisi", "bereich", "geschlecht",
    "abschluss", "statistik",
    # German-market employment terms - a title using these is a German posting
    # aimed at the German system, whatever language the rest of it is in.
    #
    # "werkstudent" and "studentische" were REMOVED here in the Bonn pivot.
    # They are German-law employment terms that appear in the title of
    # essentially every target role, including ones whose body is written
    # entirely in English, so treating them as language evidence silently
    # deleted most of the market. The body-language test (_german_share)
    # remains the real language signal.
    "praktikum", "praktikant",
    "ausbildung", "duales", "dualer", "berufserfahren",
)

# -- Location filter - Germany on-site OR remote that covers Germany ----------
# Jobs must be actually doable FROM Germany - F2F/hybrid in Germany, OR a remote role that
# explicitly allows Germany-based hires. A Poland F2F job is useless even
# though Poland is in the EU; a "Spain HQ, fully remote in EU" job IS useful
# because Germany is covered.

# Shared with scorer.py's hard disqualifier - single source of truth in
# filters.py so the two stages can never drift apart again.
from filters import (
    is_german_location as _is_german_location,
    mentions_germany as _mentions_germany,
    whole_world_location as _whole_world_location,
    GERMANY_TERMS as _GERMANY_TERMS,
    NRW_PLACES as _NRW_PLACES,
    is_nrw_excluded as _is_nrw_excluded,
    is_nrw_code as _is_nrw_code,
    REMOTE_COVERS_GERMANY_SIGNALS as _REMOTE_COVERS_GERMANY_SIGNALS,
    REMOTE_LOCKED_OUT_SIGNALS as _REMOTE_LOCKED_OUT_SIGNALS,
    junior_qualifier_in_title as _junior_qualifier_in_title,
    junior_qualifier_in_text as _junior_qualifier_in_text,
    employer_history as _employer_history,
    graduate_designed_title as _is_graduate_designed,
)


# Specific non-EU cities/countries - positive identification triggers drop.
# Anything NOT in this list and NOT in _GERMANY_TERMS is treated as "unknown"
# and KEPT, so the scorer can decide from the description.
_NON_EU_LOCATIONS = (
    # USA
    "united states", " usa ", "(usa)", "/usa",
    "new york", "san francisco", "boston", "chicago", "los angeles",
    "seattle", "austin", "denver", "atlanta", "washington d.c.",
    "washington dc", "miami", "philadelphia", "houston", "dallas",
    # UK
    "london", "manchester", "birmingham", "united kingdom", " uk ",
    "(uk)", "/uk", "edinburgh", "glasgow", "leeds",
    # Canada
    "toronto", "vancouver", "montreal", "canada",
    # Australia / NZ
    "sydney", "melbourne", "brisbane", "australia", "new zealand",
    # Latin America
    "brazil", "brasil", "colombia", "mexico", "méxico",
    "argentina", "chile", "peru",
    "são paulo", "rio de janeiro", "buenos aires",
    "bogotá", "bogota", "medellín", "medellin",
    "santiago", "lima", "mexico city",
    "latin america", "latam",
    # Middle East (non-EU)
    "dubai", "abu dhabi", "saudi arabia", "qatar", "bahrain",
    "kuwait", "oman", "united arab emirates", " uae ",
    # Asia
    "singapore", "hong kong", "tokyo",
    "bangalore", "bengaluru", "hyderabad", "mumbai", "delhi",
    "chennai", "pune", " india ", "(india)",
    "china", " japan ", "south korea", "taiwan",
    "philippines", "vietnam", "thailand", "indonesia",
    "malaysia", "pakistan",
    # Africa
    "nigeria", "kenya", "south africa", "egypt",
    "nairobi", "lagos", "cape town", "johannesburg",
)


def _onsite_outside_germany(j: dict) -> bool:
    """True when the body states the role is fully onsite in a non-German city,
    regardless of what the location field claims."""
    desc = j.get("description") or ""
    m = _RE_ONSITE_ELSEWHERE.search(desc)
    if not m:
        return False
    # A German city mentioned in the same sentence means it is a multi-office
    # posting rather than a relocation demand.
    window = desc[max(0, m.start() - 120): m.end() + 120].lower()
    return not any(t in window for t in _GERMANY_TERMS)


def _phrase_in(text: str, phrase: str) -> bool:
    """`phrase` occurs in `text` bounded by non-letters on both sides."""
    phrase = phrase.strip()
    if not phrase:
        return False
    return re.search(r"(?<![a-zäöüß])" + re.escape(phrase) + r"(?![a-zäöüß])", text) is not None


def _is_attendable_from_germany(j: dict) -> bool:
    """
    Recall-friendly location filter:
      - Empty / unknown location          → KEEP (let scorer decide)
      - Hard veto (US-only / UK-only etc) → DROP
      - Germany / DACH / EU coverage      → KEEP
      - Positively non-EU city            → DROP (Bangalore, NYC, São Paulo, etc.)
      - Anything else                     → KEEP (unknown wins)

    The change from the previous behaviour: a location string we don't
    recognise (e.g. "Some Town, Some Country" with no clear signal) used to
    be dropped. Now it passes through. Recall over precision; the scorer is
    smart enough to read the description.

    One exception to "unknown wins": if the body explicitly says the role is
    fully onsite in a non-German city, that beats any Germany-looking location
    field. A real digest carried an Air Apps role listed against Germany whose
    description read "fully onsite position, based at our office in Lisbon".
    """
    if _onsite_outside_germany(j):
        return False

    loc  = (j.get("location")    or "").strip().lower()
    desc = (j.get("description") or "").lower()[:2000]

    # Empty location → KEEP (let scorer judge from description)
    if not loc:
        return True

    combined = f"{loc} {desc}"

    # Hard veto: explicit lock to non-EU region
    # Whole-phrase match: as a substring "us only" also fired on "bonus only".
    if any(_phrase_in(combined, s) for s in _REMOTE_LOCKED_OUT_SIGNALS):
        return False

    # Germany or DACH signal in location → keep. A German town, state or code
    # the location names counts too ("Heidelberg, GER": 2026-11-24, two jobs
    # whose ads read "Heidelberg (Germany) or San Francisco Bay Area (USA)"
    # were dropped for the US city in the ad's first lines).
    if any(t in loc for t in _GERMANY_TERMS) or _is_german_location(loc):
        return True

    # "Remote" in location → keep if Germany/EU coverage signal exists
    if "remote" in loc:
        if any(t in combined for t in _GERMANY_TERMS):
            return True
        if any(s in desc for s in _REMOTE_COVERS_GERMANY_SIGNALS):
            return True
        # Plain "Remote" with no coverage signal - could still be EU/global.
        # Recall over precision: KEEP and let the scorer judge.
        return True

    # Positively-identified non-EU city/country → drop
    # (use loc + first 200 chars of desc to catch JDs like "based in Mumbai")
    # Whole-word match: as substrings "lima" hit "climate" and "oman" hit "woman".
    in_loc = any(_phrase_in(f" {loc} ", s) for s in _NON_EU_LOCATIONS)
    # A location that names the whole world and no foreign place ("Anywhere in
    # the World", "Worldwide", "Global") includes Germany.
    if not in_loc and _whole_world_location(loc):
        return True
    if in_loc or any(_phrase_in(f" {desc[:200]} ", s) for s in _NON_EU_LOCATIONS):
        # Non-EU positively identified - only keep if description says
        # explicit remote-from-EU coverage, or (the foreign place standing in
        # the ad only) the same lines name Germany as well: a choice of offices.
        if any(s in desc for s in _REMOTE_COVERS_GERMANY_SIGNALS):
            return True
        if not in_loc and _mentions_germany(desc[:200]):
            return True
        return False

    # Location is unknown to us - could be a small German town, EU city, etc.
    # Default KEEP so the scorer can decide.
    return True


# Softening phrases - if one appears near a years-of-experience mention, the
# requirement is a wish, not a wall. German ads inflate requirements; a
# softened "2-3 years" routinely interviews fresh grads with internships.
# "Several years of experience" written in words rather than digits. German
# postings overwhelmingly phrase it this way, which made them invisible to the
# numeric patterns.
_RE_EXP_GERMAN_WORDS = re.compile(
    r"\b("
    r"mehrj[äa]hrige?[nrs]?|"
    r"mehrere\s+jahre|"
    r"langj[äa]hrige?[nrs]?|"
    r"fundierte\s+(?:berufs)?erfahrung|"
    r"einschl[äa]gige\s+(?:berufs)?erfahrung|"
    r"nachgewiesene\s+(?:berufs)?erfahrung|"
    r"umfangreiche\s+(?:berufs)?erfahrung|"
    r"several\s+years|"
    r"multiple\s+years|"
    r"proven\s+track\s+record\s+of\s+several"
    r")\b",
    re.IGNORECASE,
)

_EXP_SOFTENERS = (
    "ideally", "idealerweise", "preferabl", "preferred",
    "wünschenswert", "wuenschenswert", "von vorteil", "a plus",
    "nice to have", "or equivalent", "oder vergleichbar",
    "desirable", "bonus", "would be great", "would be a plus",
)

# -- Words about the company, its staff or its customers (2026-12-02) ---------
# "langjährig" and "mehrjährig" ask for experience only when the noun they go
# with is an experience word ("mehrjährige Berufserfahrung", "langjährige
# Praxis", "Berufserfahrung: mehrjährig"). Otherwise they describe others: in
# the week of 25 November 2026 working-student ads were dropped for "viele
# langjährige Kolleg:innen sind schon im Studium bei uns ..." and for
# "langjähriges Netzwerk". With an experience word they still describe others
# when the company or its own people have that experience: a working-student
# ad near Bonn was dropped for "ein mittelständisches Unternehmen bei Bonn mit
# langjähriger Erfahrung". That last test also covers "several years" and
# "mehrere Jahre" ("Our customers have trusted us for several years").
# JOBHUNTER_EXP_CONTEXT=off reads every such word as a requirement again.
import filters as _filters

_RE_EXP_ADJECTIVE = re.compile(r"(?:mehr|lang)j[äa]hrig", re.IGNORECASE)
_RE_EXP_NOUN = re.compile(r"erfahrung|praxis|t[äa]tigkeit|expertise|kenntnis|know-?how|routine",
                          re.IGNORECASE)
_RE_EXP_TOKEN = re.compile(r"[a-zäöüß][a-zäöüß0-9:*_/-]*", re.IGNORECASE)
_EXP_LINK_WORDS = frozenset({"und", "oder", "bzw", "sowie", "and", "or"})
# Where the words that go with a mention end: the end of a sentence or list
# item, a bracket, a heading's colon ("Kunden: Siemens"; "Kolleg:innen" is one
# word), a dash set off by spaces ("Netzwerk – Zusammenarbeit").
_RE_EXP_PHRASE_END = re.compile(r"[.;!?\n•|()\[\]]|:(?=\s)|\s[-–—]\s")
_RE_EXP_SENTENCE_END = re.compile(r"[.;!?\n•|]|\s[-–—]\s")
# The company describing itself: "Acme ist ein mittelständisches Unternehmen
# bei Bonn mit ...", "Acme is a company with ...". It has to name a kind of
# company, as a whole word or the end of one ("Familienunternehmen", not
# "Unternehmensberater"): "Wichtig ist ein Background mit ...", "Er ist ein
# Betriebswirt mit ..." and "He is a team player with ..." are requirements.
_RE_EXP_IS_A_WITH = re.compile(
    r"\b(?:ist|is)\s+(?:ein\w*|an?)\s+[^.;!?\n•|]{0,40}?"
    r"(?:unternehmen|firma|konzern|gruppe|arbeitgeber|start-?up|mittelst[äa]ndler|dienstleister|anbieter"
    r"|hersteller|beratung|agentur|institut|betrieb|company|firm|employer|organi[sz]ation|provider"
    r"|manufacturer|agency|consultancy|institute)\b[^.;!?\n•|]{0,40}?\b(?:mit|with)\s+$",
    re.IGNORECASE)
# The company's own people: "unsere Kolleg:innen", "our customers"
_RE_EXP_OWN_PEOPLE = re.compile(
    r"\b(?:unser\w*|our)\s+(?:kolleg\w*(?::innen)?|mitarbeit\w*(?::innen)?|teammitglied\w*|team\s+members?"
    r"|teams?|kund\w*(?::innen)?|partner\w*(?::innen)?|mandant\w*|klient\w*"
    r"|colleagues?|employees?|staff|people|customers?|clients?|partners?)\b",
    re.IGNORECASE)
# Words for the applicant, or for a demand, that filters.py's list leaves out
# ("Der/die Kandidat:in ist ...", "Er ist ein Experte für Unternehmen mit ...",
# "Für unser Team wichtig: mehrjährige ...").
_RE_EXP_APPLICANT_MORE = re.compile(
    r"\b(?:kandidat\w*|pers[öo]nlichkeit\w*|verst[äa]rkung|er|he|she|wichtig\w*|entscheidend\w*"
    r"|notwendig\w*|unerl[äa]sslich\w*|important|essential|crucial|necessary|matters?)\b",
    re.IGNORECASE)


def _exp_words_not_asked(text: str, start: int, end: int) -> bool:
    """True when the words at text[start:end] ("langjährige", "mehrere
    Jahre", "several years", ...) describe the company, its staff or its
    customers instead of asking something of the applicant. Anything it
    cannot decide is read as a requirement, as before."""
    if os.environ.get("JOBHUNTER_EXP_CONTEXT", "on").strip().lower() == "off":
        return False
    try:
        lead_from = max(0, start - 120)
        for m in _RE_EXP_SENTENCE_END.finditer(text, lead_from, start):
            lead_from = m.end()
        lead = text[lead_from:start]
        if _RE_EXP_ADJECTIVE.match(text, start):
            after = text[end:end + 80]
            stop = _RE_EXP_PHRASE_END.search(after)
            words = [w for w in _RE_EXP_TOKEN.findall(after[:stop.start()] if stop else after)
                     if w.lower() not in _EXP_LINK_WORDS][:3]
            if not words:               # the adjective ends its phrase: "Berufserfahrung: mehrjährig"
                words = [w for w in _RE_EXP_TOKEN.findall(lead) if w.lower() not in _EXP_LINK_WORDS][-3:]
            if not any(_RE_EXP_NOUN.search(w) for w in words):
                return True             # colleagues, customers, a network, projects ...
        tail = text[end:end + 60]
        stop = _RE_EXP_SENTENCE_END.search(tail)
        if _filters._RE_EXP_REQUIRED_AFTER.search(tail[:stop.start()] if stop else tail):
            return False                # "... Erfahrung setzen wir voraus", "... required"
        if not (_RE_EXP_OWN_PEOPLE.search(lead) or _RE_EXP_IS_A_WITH.search(lead)):
            return False
        # Their own people are not the applicant; anyone else in the clause is.
        clause = _RE_EXP_OWN_PEOPLE.sub(" ", text[lead_from:end])
        return not (_filters._RE_EXP_APPLICANT_VOICE.search(clause) or _RE_EXP_APPLICANT_MORE.search(clause))
    except Exception:
        return False


def _drop_noted(j: dict, text: str, start: int, end: int, before: int = 60, after: int = 40) -> bool:
    """Remember the words a text rule tripped on and return False, the verdict
    of the filter. node_filter writes the note into the audit line of the
    drop, so the next misread sentence can be found in the log (the C&A one
    could only be reconstructed by running the filters again on the ad)."""
    j["_drop_note"] = " ".join(text[max(0, start - before):end + after].split())
    return False


# Titles written for beginners skip the experience filter, and years that
# describe the employer are no requirement: both tests live in filters.py,
# shared with the scorer's own experience check.


def _no_experience_overload(j: dict) -> bool:
    """
    Tiered experience filter (recall-friendly):
      - 4+ years          → DROP always (clearly senior-targeted)
      - 3 years           → DROP unless softened nearby (ideally/preferred/…)
      - 2 years           → DROP only when HARD-required ("minimum", "at least",
                            "must", a "+" sign, "mindestens") AND not softened
      - under 2 / vague   → KEEP ("1-2 years", "0-2 years", "up to 2 years",
                            bare "2 years experience" without a hard word)

    Graduate immunity: titles containing graduate/trainee/VIE/intern/
    Praktikum/Absolvent/entry-level/junior are designed for fresh grads -
    body-text year mentions are boilerplate there, so they always KEEP.
    (Werkstudent roles are still dropped by the scorer's own check.)

    Guards: calendar years (2024), team sizes ("team of 25"), "24/7", salary
    figures never match - the number must sit next to year(s)/Jahre in an
    experience context, and range right-hand sides don't count.
    """
    import re
    if _is_graduate_designed(j.get("title", "")):
        return True
    desc = (j.get("description") or "").lower()

    written = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
               "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

    def _softened(start: int, end: int) -> bool:
        window = desc[max(0, start - 70):end + 70]
        return any(s in window for s in _EXP_SOFTENERS)

    def _violates(n: int, start: int, end: int, hard: bool, number_at: int | None = None) -> bool:
        """Apply the tier rules to one matched mention. True = job must drop.

        2 years used to be kept unless hard-required. The owner reviewed a real
        digest and named "wants 2 years experience" as a reason he could not
        apply to any of them, so 2 is now treated like 3: dropped unless the
        surrounding text softens it ("ideally", "nice to have", "of advantage").

        Years that describe the employer are no requirement at all
        (_employer_history): "more than 180 years of experience in the
        fashion industry".
        """
        if _employer_history(desc, start if number_at is None else number_at, end, n):
            return False
        if n >= 4:
            return True
        if n >= 2:
            return not _softened(start, end)
        return False

    # German multi-year phrases carry NO DIGIT, so every numeric pattern below
    # misses them and the job reads as junior-friendly. Real examples from a
    # delivered digest: DKB's "Mehrjährige Berufserfahrung" and paretos'
    # "Mehrere Jahre Erfahrung". Softeners still apply, so "idealerweise
    # mehrjährige Erfahrung" survives, and so does the employer speaking of
    # itself ("dank unserer langjährigen Erfahrung").
    for m in _RE_EXP_GERMAN_WORDS.finditer(desc):
        if (_softened(m.start(), m.end()) or _employer_history(desc, m.start(), m.end())
                or _exp_words_not_asked(desc, m.start(), m.end())):
            continue
        return _drop_noted(j, desc, m.start(), m.end())

    # (pattern, hard_requirement, value_extractor) - value from group(1)
    checks = [
        # "N+ years" - the + sign is itself a hard minimum
        (r"(?<![-\d])(\d+)\+\s*years?\b", True, int),
        # "N-M years" / "N to M years" - range; lower bound, treated as soft
        # unless a hard word appears nearby (handled via the hard patterns too)
        ('(?<![-\\d])(\\d+)\\s*(?:[-\u2013]|to)\\s*\\d+\\s*years?\\b', False, int),
        # "minimum N years" / "at least N years" - hard by definition
        (r"\b(?:minimum|at\s+least)\s+(?:of\s+)?(\d+)\+?\s*years?\b", True, int),
        # bare "N years (of) experience" - soft unless preceded by hard words
        (r"(?<![-\d])(?<!up to )(?<!maximum )(?<!max )"
         r"(\d+)\s*years?\s+(?:of\s+)?(?:[\w-]+\s+){0,3}experience\b", False, int),
        # "experience: N years" in a requirements table - hard
        (r"\bexperience\s*:?\s*(\d+)\+?\s*years?\b", True, int),
        # German: "N+ Jahre" hard; "N Jahre Berufserfahrung" bare soft;
        # "mindestens N Jahre" hard
        (r"(?<![-\d])(\d+)\+\s*jahre\b", True, int),
        (r"(?<![-\d])(\d+)\s*jahre\s+berufserfahrung", False, int),
        (r"\bmindestens\s+(\d+)\+?\s*jahre\b", True, int),
        # Written-out English: bare soft, minimum/at-least hard
        (r"\b(one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:\(\d+\)\s+)?"
         r"years?\s+(?:of\s+)?(?:[\w-]+\s+){0,3}experience\b",
         False, lambda w: written[w]),
        (r"\b(?:minimum|at\s+least)\s+(?:of\s+)?"
         r"(one|two|three|four|five|six|seven|eight|nine|ten)\s+"
         r"(?:\(\d+\)\s+)?years?\b",
         True, lambda w: written[w]),
    ]

    for pattern, hard, to_int in checks:
        for m in re.finditer(pattern, desc):
            n = to_int(m.group(1))
            if _violates(n, m.start(), m.end(), hard, m.start(1)):
                return _drop_noted(j, desc, m.start(), m.end())

    return True


# Senior-title detector - robust against ALL the ways recruiters format titles:
#   "Senior AI Engineer", "Senior_AI_Engineer" (LinkedIn slug),
#   "Senior-Engineer", "(Senior)", "AI Engineer, Senior",
#   "Lead/Principal Data Scientist", "Engineer III/IV"
# Negative lookbehind/lookahead use [a-z] only (NOT \w which includes "_"),
# so underscores, hyphens, slashes, parens, and brackets all act as boundaries.
import re as _re_senior

_RE_SENIOR_IN_TITLE = _re_senior.compile(
    r"(?<![a-z])"
    r"(expert|senior|sr\.?|lead|principal|staff|"
    r"head[\s_\-]of|director|vice[\s_\-]president|\bvp\b|"
    r"chief|architect|"
    r"engineer[\s_\-]+(ii|iii|iv|v)|"
    r"manager|leiter|leiterin|führung|fuehrung|bereichsleiter)"
    r"(?![a-z])",
    _re_senior.IGNORECASE,
)


# "(Senior)" as a PARENTHESIZED prefix is German-ad convention for "senior
# OPTIONAL - mid/junior candidates also considered" (e.g. "(Senior) Applied
# Scientist"). Strip that token before the seniority test so those roles
# survive; a bare "Senior Applied Scientist" still drops.
_RE_OPTIONAL_SENIOR = _re_senior.compile(r"\(\s*senior\s*\)", _re_senior.IGNORECASE)


# Recruiter and agency posts often carry a generic title while the body
# advertises the actual seniority. Real case: title "Machine Learning Engineer",
# body headline "Senior AI/ML Engineers - Autonomous Systems". Only the opening
# of the body is inspected, because "senior stakeholders" or "senior management"
# appear incidentally further down in plenty of junior-suitable posts.
_RE_SENIOR_IN_BODY = _re_senior.compile(
    r"(?:^|\n)\s*(?:[#*\-\s]*)?"
    r"(?:senior|sr\.?|lead|principal|staff)\s+"
    r"[a-z/\s]{0,30}(?:engineer|scientist|developer|analyst|architect)s?\b",
    _re_senior.IGNORECASE,
)
_BODY_SENIORITY_SCAN_CHARS = 400

# "Fully onsite in <somewhere not Germany>" defeats a Germany-looking location
# field. Real case: an Air Apps role listed against Germany that is onsite in
# Lisbon.
_RE_ONSITE_ELSEWHERE = re.compile(
    r"\b(?:fully\s+)?on-?site\s+(?:position|role|job)?[^.]{0,40}?\b"
    r"(?:in|at|based\s+in)\s+(?:our\s+office\s+in\s+)?"
    r"(lisbon|porto|madrid|barcelona|paris|london|dublin|amsterdam|zurich|"
    r"zürich|vienna|wien|warsaw|krakow|prague|budapest|bucharest|milan|rome|"
    r"stockholm|copenhagen|oslo|helsinki|tallinn|riga|vilnius|athens|lisboa|"
    r"new\s+york|san\s+francisco|boston|austin|toronto|bangalore|tel\s+aviv)",
    re.IGNORECASE,
)


def _not_fulltime_senior(j: dict) -> bool:
    """
    Drop senior/lead/principal/manager/architect/director roles.

    The candidate is targeting roles with ≤ 2 years of experience. The experience
    check (_no_experience_overload) already blocks "3+ years" requirements;
    this filter catches title-level seniority signals even when the JD
    doesn't state an explicit year count.

    Allows the role through ONLY if a junior/entry/intern/graduate qualifier
    is also present in the title (e.g. "Junior Engineering Manager" is rare
    but legitimate) - or if the ONLY seniority marker is a parenthesized
    "(Senior)" prefix, which in German ads means the level is optional.
    """
    title = j.get("title", "")
    # Neutralize the optional "(Senior)" token before testing
    title = _RE_OPTIONAL_SENIOR.sub(" ", title)
    title_lower = title.lower()

    if _RE_SENIOR_IN_TITLE.search(title):
        # Pass-through if explicitly qualified as junior/entry-level. Whole
        # words only ("International" is not "intern"), and "Associate
        # Director" is not a junior title (filters.junior_qualifier_in_title).
        # "working student / werkstudent" are judged by the employment-form
        # gate, not here.
        if _junior_qualifier_in_title(title_lower):
            return True
        return False

    # Title looks fine - check whether the body advertises a senior role. Only
    # the opening is scanned; "senior stakeholders" deeper in a post is common
    # and harmless, so a wider scan would kill junior-suitable jobs.
    head = (j.get("description") or "")[:_BODY_SENIORITY_SCAN_CHARS]
    if _RE_SENIOR_IN_BODY.search(head):
        if not _junior_qualifier_in_text(head):
            return False

    return True


# Trigger phrases for Masters / MSc / PhD detection
_MASTERS_TRIGGER_PATTERNS = (
    r"\bmaster(?:'s|s)?\s+degree\b",
    r"\bmsc\b",
    r"\bm\.sc\.?\b",
    r"\bphd\b",
    r"\bph\.\s?d\.?\b",
    r"\bdoctorate\b",
    r"\bdoctoral\b",
    r"\bmasterabschluss\b",
)

# More ways of saying "is studying for it" (2026-11-17: seven internship and
# working-student ads dropped on "currently pursuing a Master's degree" and
# "current enrolment in a Master's program"). The degree has to be named with
# the verb: "candidates pursuing excellence" and "our enrollment process" say
# nothing about studies.
_RE_STUDYING_FOR_DEGREE = re.compile(
    r"pursuing\s+(?:an?\s+|your\s+|their\s+|the\s+)?(?:[\w'-]+\s+){0,2}"
    r"(?:master|bachelor|degree|ph\.?\s?d|m\.?\s?sc|studies|studium)"
    r"|enrol+ment\s+(?:in|at)\s+(?:an?\s+|the\s+)?(?:[\w'-]+\s+){0,3}"
    r"(?:master|bachelor|degree|university|ph\.?\s?d|m\.?\s?sc)"
    r"|working\s+towards?\s+(?:an?\s+|your\s+|their\s+)?(?:[\w'-]+\s+){0,2}"
    r"(?:master|bachelor|degree|ph\.?\s?d|m\.?\s?sc)",
    re.IGNORECASE,
)

# Words that say a degree has to be finished already (see _no_masters_required).
_RE_DEGREE_FINISHED = re.compile(
    r"completed|abgeschlossen\w*|finished|graduated|\bholds?\s+an?\b|\bholding\s+an?\b|erfolgreich\w*\s+absolviert",
    re.IGNORECASE,
)

# ...unless a negation stands before the word (2026-12-11). Four Munich Re
# internships from LinkedIn were dropped at 01:17 on 11 December, two of them AI
# engineering, on "the first master's degree may not have been completed
# before/during the entire internship": the bare word "completed" counted as a
# finished degree, so the exemption for an internship held by a student was
# skipped, while the sentence asks for someone still studying. Now, in an
# internship or student job, a finished-word counts only when it stands in the
# degree's own clause (the 80 characters around it, cut at the end of a sentence
# or a semicolon) and no negation ("not", "not yet", "must not", "may not",
# "nicht", "noch nicht", "kein") stands in the 30 characters before it; without
# one the degree is the one being studied for, as before. "A completed master's
# degree is required" still drops. JOBHUNTER_MASTERS_NOT_YET=off reads the 80
# characters around the degree as before.
_RE_DEGREE_NEGATION = re.compile(r"\b(?:not|nicht|kein\w*)\b")
_RE_NEGATION_LIFTED = re.compile(r"\bunless\b|\bes\s+sei\s+denn\b")
_RE_CLAUSE_END = re.compile(r"[;!?\n•]|\.(?=\s|$)")
# A dot that ends a short abbreviation ends no sentence: "M.Sc.", "e.g.", "z.B.", "Dr.".
_RE_ABBREVIATION_END = re.compile(r"(?:^|[\s(./])[a-z]{1,2}$")
_NEGATION_REACH = 30


def _masters_not_yet_on() -> bool:
    return os.environ.get("JOBHUNTER_MASTERS_NOT_YET", "on").strip().lower() != "off"


def _degree_clause(text: str, start: int, end: int, reach: int = 80) -> tuple[int, int]:
    """Where the clause of the degree named at text[start:end] begins and ends:
    the `reach` characters around it, cut at the end of a sentence or a semicolon."""
    lo, hi = max(0, start - reach), min(len(text), end + reach)

    def ends_here(m) -> bool:
        return m.group() != "." or not _RE_ABBREVIATION_END.search(text[max(0, m.start() - 4):m.start()])
    a = lo
    for m in _RE_CLAUSE_END.finditer(text, lo, start):
        if ends_here(m):
            a = m.end()
    b = hi
    for m in _RE_CLAUSE_END.finditer(text, end, hi):
        if ends_here(m):
            b = m.start()
            break
    return a, b


def _finished_in_clause(text: str, a: int, b: int) -> bool:
    """A finished-word in text[a:b] without a negation in the 30 characters before
    it (in the clause). "not ... unless ... completed" lifts the negation."""
    for f in _RE_DEGREE_FINISHED.finditer(text, a, b):
        before = text[max(a, f.start() - _NEGATION_REACH):f.start()]
        negations = list(_RE_DEGREE_NEGATION.finditer(before))
        if negations and not _RE_NEGATION_LIFTED.search(before[negations[-1].end():]):
            continue
        return True
    return False

# Softening / preference phrases - if any appear in the surrounding window
# (±80 chars), the degree mention is treated as nice-to-have, not required.
_MASTERS_SOFTENING = (
    "preferred", "is a plus", "would be a plus", "is preferred",
    "nice to have", "would be nice", "would be welcome",
    "advantageous", "is an advantage", "is advantageous", "of advantage",
    "desirable", "is desirable", "is welcome",
    "von vorteil", "wäre von vorteil", "wünschenswert",
)

# A Bachelor alternative next to the Master's mention ("Bachelor's or Master's",
# "BSc/MSc", "or equivalent") means the Master's is not required. Entry-level
# full-time ads say this all the time; student ads said "enrolled" instead.
_RE_BACHELOR_ALT = re.compile(
    # "Bachelor's or Master's", "Master's or Bachelor's" - the two degrees
    # within one clause (no sentence break between them), not merely both
    # somewhere in the window ("Master's degree required; Bachelor's students
    # may apply for internships" is still a Master's requirement)
    r"bachelor[^.;:\n]{0,25}?(?:master|\bm\.?\s?sc\b)"
    r"|(?:master|\bm\.?\s?sc\b)[^.;:\n]{0,25}?bachelor"
    r"|(?:master|\bm\.?\s?sc\b)[^.;:\n]{0,45}?\b(?:or|oder)\s+(?:a\s+|an\s+)?bachelor"
    r"|\bb\.?\s?sc\.?\s*(?:/|,|or|oder|und|and)\s*m\.?\s?sc"
    r"|\bm\.?\s?sc\.?\s*(?:/|,|or|oder|und|and)\s*b\.?\s?sc"
    r"|\bba/bs\b|\bbs/ms\b",
    re.IGNORECASE,
)
# ...unless the ad says the Bachelor is NOT enough
_RE_BACHELOR_NOT_ENOUGH = re.compile(
    r"(?:bachelor|\bb\.?\s?sc\b)[^.;\n]{0,40}?(?:not|n't|never)\s+(?:be\s+)?"
    r"(?:sufficient|enough|accepted|considered|eligible|possible)"
    r"|(?:no|without|kein\w*)\s+(?:a\s+)?bachelor",
    re.IGNORECASE,
)

# Exclusion contexts - these contain the trigger phrase but aren't degree
# requirements at all. If detected in the surrounding window, skip the match.
_MASTERS_EXCLUSION_CONTEXTS = (
    # Werkstudent ads describe ENROLLMENT ("enrolled in a Bachelor's or
    # Master's programme"), which is the target situation,
    # not a completed-degree requirement.
    "enrolled", "immatrikuliert", "eingeschrieben", "studium", "studying",
    "student of", "study programme", "study program", "degree program",
    "master's student", "masters student", "master student", "masterstudent",
    "bachelor's or master", "bachelor or master", "bachelor- oder master",
    "scrum master", "master data", "master class", "masterclass",
    "master branch", "master node", "master/slave", "master plan",
    "master key", "headmaster", "grandmaster", "master of ceremonies",
)


def _no_masters_required(j: dict) -> bool:
    """
    DROP jobs that require a Master's, MSc, PhD, or Doctorate.

    Trigger phrases (case-insensitive): "master's degree", "msc", "m.sc",
    "phd", "ph.d", "doctorate", "doctoral", "Masterabschluss".

    Each trigger occurrence is examined in a ±80-char window. We KEEP when:
      - The window contains a softening phrase ("preferred", "is a plus",
        "nice to have", "advantageous", "desirable", "von Vorteil", …)
      - The window contains an exclusion phrase ("scrum master", "master
        data", "masterclass", "master branch", …)

    A Bachelor's requirement on its own is NOT a trigger here - we only
    react to Master/PhD mentions. A mention that sits next to a Bachelor
    alternative ("Bachelor's or Master's", "BSc/MSc", "or equivalent") is not
    a requirement either.
    """
    import re
    title = (j.get("title") or "").lower()
    desc  = (j.get("description") or "").lower()
    # A typographic apostrophe is the same word: "master’s student".
    text  = f"{title}\n{desc}".replace("’", "'")
    # An internship or student job is held by someone who is still studying.
    # A degree named in such an ad is the one being studied for ("We are
    # looking for a Master's student", "suited to students considering a
    # future PhD") unless the words next to it say it has to be finished.
    studying = j.get("_form") in ("student", "internship")
    not_yet = studying and _masters_not_yet_on()

    for pat in _MASTERS_TRIGGER_PATTERNS:
        for m in re.finditer(pat, text):
            start = max(0, m.start() - 80)
            end   = min(len(text), m.end() + 80)
            window = text[start:end]

            if not_yet:
                # Finished only by a finished-word of its own clause that no negation
                # comes before ("may not have been completed"): 2026-12-11, see above.
                if not _finished_in_clause(text, *_degree_clause(text, m.start(), m.end())):
                    continue
            elif studying and not _RE_DEGREE_FINISHED.search(window):
                continue

            # Exclusion context? skip this occurrence.
            if any(excl in window for excl in _MASTERS_EXCLUSION_CONTEXTS):
                continue
            if _RE_STUDYING_FOR_DEGREE.search(window):
                continue
            # Softened? skip this occurrence.
            if any(soft in window for soft in _MASTERS_SOFTENING):
                continue
            # A Bachelor alternative in the same breath? Not required.
            if _RE_BACHELOR_ALT.search(window) and not _RE_BACHELOR_NOT_ENOUGH.search(window):
                continue
            # Real Master/PhD requirement found → drop. The 120 characters
            # around the degree go to the audit line (2026-12-02): these drops
            # left no words, and four Munich Re internships dropped in the week
            # of 25 November could not be judged afterwards.
            return _drop_noted(j, text, m.start(), m.end(), after=60)

    return True


def _german_share(text: str) -> float:
    """Rough share of German function words in the text (0.0-1.0).

    Counting common German words is a far better language signal than looking
    for the string "english": a German posting that ends with "Englischkenntnisse
    von Vorteil" contains English-ish tokens while being entirely German.
    Function words ("und", "der", "mit", "für") are used constantly in German
    prose and essentially never in English prose, so their density separates
    the two reliably without a language-detection dependency.
    """
    words = re.findall(r"[a-zäöüß]+", text.lower())
    if len(words) < 25:               # too short to judge
        return 0.0
    hits = sum(1 for w in words if w in _GERMAN_FUNCTION_WORDS)
    return hits / len(words)


def _reads_as_english(text: str) -> bool:
    """Long enough to judge AND almost free of German function words.

    Deliberately stricter than 'not German': it demands positive evidence, so
    a two-line stub description can never qualify. Bilingual ads - German
    version first and English version second, or the reverse - are judged
    on each half as well, so an ad that carries a full English version is
    kept even though the whole text is half German.
    """
    if len(re.findall(r"[a-zäöüß]+", text)) < 25:
        return False
    if _german_share(text) < _GERMAN_BODY_THRESHOLD / 2:
        return True
    half = len(text) // 2
    for part in (text[:half], text[half:]):
        if (len(re.findall(r"[a-zäöüß]+", part)) >= 60
                and _german_share(part) < _GERMAN_BODY_THRESHOLD / 2):
            return True
    return False


def _is_english_friendly(j: dict) -> bool:
    """Send only ads whose body positively reads as English.

    HISTORY - this rule has now flipped FOUR times. Read this before touching
    it, because each flip was a deliberate owner decision, not a bug:
      1. Originally German bodies were dropped for every role.
      2. 2026-08-15: student roles EXEMPTED. The ad-language test had killed
         82% of the commutable Werkstudent market and produced an empty digest.
      3. 2026-08-16: exemption REVERSED to English-only ("only english from
         now") after a digest full of German ads.
      4. 2026-08-18: exemption RESTORED after three zero-email days; the
         language test was removing ~75% of reachable student roles.
         2026-09-03 extended the exemption to part-time roles.
      5. 2026-09-07: ENGLISH-ONLY FOR EVERY ROLE TYPE, on the owner's explicit
         instruction after three weeks of digests full of German ads: "if the
         description is not in english don't send it to me". The candidate
         will not work through German ads. Paired with the
         Germany-wide search (_tag_where) so the English pool is as large as
         it can be. Do not flip this again without his instruction.
      6. 2026-11-11: German ads RE-ADMITTED FOR STUDENT, INTERNSHIP AND
         PART-TIME roles, on the owner's instruction ("fix all") after a run
         where this test dropped 134 of 178 jobs (75%) and one job was
         emailed. Full-time roles stay English-only. An ad that demands
         fluent German is still dropped here (_requires_fluent_german), and
         the scorer's german_required pre-screen backs that up. The digest
         marks these ads "German ad". JOBHUNTER_GERMAN_ADS=off restores
         rule 5 without a code change.

    The test is positive evidence, not absence of German: at least 25 words
    and under half the German-body threshold in German function words
    (_reads_as_english, which also judges bilingual ads on their halves).
    Empty and stub bodies fail - node_filter fetches the full ad for those
    first (_fill_missing_bodies), so an English ad that arrived as a snippet
    is not thrown away unread. There is no student exemption and no C1
    special case any more; the scorer's pre-screen still drops an English ad
    that demands fluent German.

    A row still flagged `_stub` carries source metadata, not the ad
    (SmartRecruiters builds "Industry: ... Function: ..." from the listing).
    That text is English whatever language the ad is in, so it is never
    judged: the ad stays out until its real body has been fetched.
    """
    if j.get("_stub"):
        return _english_drop(j, None)
    body = (j.get("description") or "").lower()
    if _reads_as_english(body):
        return True
    if (os.environ.get("JOBHUNTER_GERMAN_ADS", "student").strip().lower() != "off"
            and j.get("_form") in ("student", "internship", "part-time")
            and len(re.findall(r"[a-zäöüß]+", body)) >= 25
            and not _requires_fluent_german(body)):
        j["_german_ad"] = True
        return True
    return _english_drop(j, body)


# -- Why the English filter dropped an ad (2026-12-02) --------------------------
# These drops left no words in the audit line: 164 wanted-looking ads in the
# week of 25 November 2026, and nobody could judge a single one afterwards.
# The note names the German demand with its level, or the measured share of
# German words. It is written after the verdict and never changes it.
_CEFR = {1: "A1", 2: "A2", 3: "B1", 4: "B2", 5: "C1", 6: "C2"}


def _english_drop(j: dict, body: str | None) -> bool:
    """Leave the reason for an English-filter drop and return False, the verdict."""
    try:
        note = _english_drop_note(j, body)
        if note:
            j["_drop_note"] = note
    except Exception:
        pass
    return False


def _english_drop_note(j: dict, body: str | None) -> str:
    if body is None:
        return "stub: the ad's own text was not fetched"
    n = len(re.findall(r"[a-zäöüß]+", body))
    if n < 25:
        return f"too short to judge: {n} words"
    share = f"German words {_german_share(body):.0%} of {n} words"
    if (j.get("_form") in ("student", "internship", "part-time")
            and os.environ.get("JOBHUNTER_GERMAN_ADS", "student").strip().lower() != "off"):
        return f"{_german_demand_words(body) or 'German demanded (wording not found again)'}; {share}"
    return f"{share}; English ads stay under {_GERMAN_BODY_THRESHOLD / 2:.0%}"


def _german_demand_words(body: str) -> str:
    """The German demand that made _requires_fluent_german true, with its level:
    the level the ad states (evidence.required_level), else the phrase-list hit
    or wording that decided (scorer._german_demand_hit, the same call the check
    makes, so a hit the check sets aside is never quoted: 2026-12-02).
    Empty when it cannot be found again."""
    try:
        import evidence
        import scorer
        own = scorer._candidate_german_rank()
        rank, wording = evidence.required_level(body, "german")
        # The level is the code's reading when the words state none ("sehr gute
        # Ausdrucksfähigkeit ... (Deutsch und Englisch)" reads as C1): the note
        # says so (2026-12-04).
        if rank > own and wording:
            return (f'German {_CEFR.get(rank, "above B1")} demanded: "{wording}"'
                    + ("" if re.search(r"\b[abc][12]\b", wording, re.I) else _READ_LEVEL))
        hit = scorer._german_demand_hit(body)
        if hit is None:
            return ""
        at, end, phrase = hit
        level = evidence._demand_level_in(phrase)
        lo, hi = max(0, at - 30), min(len(body), end + 30)
        cut = body.find(" ", lo, at)                    # whole words only
        lo = cut + 1 if lo and cut != -1 else lo
        cut = body.rfind(" ", end, hi)
        hi = cut if hi < len(body) and cut != -1 else hi
        quote = " ".join(body[lo:hi].split())
        if level and level[0] in _CEFR:
            return (f'German {_CEFR[level[0]]} demanded: "{quote}"'
                    + ("" if re.search(r"\b[abc][12]\b", phrase, re.I) else _READ_LEVEL))
        return f'German demanded, no level stated: "{quote}"'
    except Exception:
        pass
    return ""


_READ_LEVEL = " (level read from the words)"     # the audit note is cut at 200 characters


# -- Werkstudent mode: student roles only, commutable from Bonn or DE-remote --
# Student-role eligibility is a configured search policy. The
# pipeline hunted EXCLUSIVELY for Werkstudent-class roles that are workable
# alongside those studies; since 2026-10-14 internships, part-time and
# entry-level full-time roles are in the pool too (see _is_eligible_form).
#
# "Commutable" is an EXPLICIT list of places within roughly one hour by train
# from Bonn Hbf, not a blanket NRW match - NRW includes Bielefeld and Münster
# at 2+ hours. Anchors verified by rail time: Köln ~19-26 min, Koblenz ~32-47,
# Düsseldorf ~35-57; Aachen checked and EXCLUDED at 1h11+. The rest are the
# stations on those same lines.
_COMMUTABLE_FROM_BONN = (
    "bonn", "bad godesberg", "beuel", "bornheim",
    "köln", "cologne", "koeln", "porz", "deutz", "hürth", "huerth",
    "brühl", "bruehl", "wesseling", "cologne bonn airport", "köln/bonn",
    "siegburg", "sankt augustin", "st. augustin", "troisdorf", "hennef",
    # Wachtberg, Meckenheim, Rheinbach and Alfter are Bonn's immediate
    # hinterland (15-25 min). Wachtberg matters specifically: Fraunhofer FHR
    # and FKIE are there, and they post student research roles constantly.
    "wachtberg", "meckenheim", "rheinbach", "alfter", "swisttal",
    "königswinter", "koenigswinter", "bad honnef", "unkel", "linz am rhein",
    "remagen", "andernach", "koblenz",
    "euskirchen", "leverkusen", "bergisch gladbach", "dormagen", "neuss",
    "düsseldorf", "duesseldorf", "dusseldorf",
)

# German cities that are definitely NOT commutable from Bonn alongside studies.
# On-site/hybrid roles here are dropped unless the posting is genuinely remote.
_NON_COMMUTABLE_DE_CITIES = (
    "berlin", "münchen", "munich", "muenchen", "hamburg", "frankfurt",
    "stuttgart", "leipzig", "dresden", "nürnberg", "nuremberg", "hannover",
    "karlsruhe", "mannheim", "heidelberg", "münster", "muenster", "bielefeld",
    "dortmund", "essen", "duisburg", "wuppertal", "aachen", "bremen", "kiel",
    "freiburg", "augsburg", "regensburg", "ulm", "kassel", "erfurt", "jena",
    "braunschweig", "wolfsburg", "ingolstadt", "darmstadt", "wiesbaden",
    "mainz", "saarbrücken", "rostock", "magdeburg", "potsdam",
)

# Full-remote signals (German market phrasings included). Deliberately does
# NOT count plain "hybrid" or "remote möglich": hybrid still requires office
# days, which only works if the office is commutable.
# FULL-remote signals. The owner's rule (2026-08-17): "germany wide search then
# focus on the remote and home office ones and the face to face must be in
# places around bonn". So a genuinely remote role is in scope wherever the
# employer sits, while anything requiring presence must be in the belt.
#
# German ads rarely say "fully remote" - they say Homeoffice, mobiles Arbeiten
# or ortsunabhängig, and the old list caught almost none of that.
_DE_REMOTE_SIGNALS = (
    "100% remote", "100 % remote", "fully remote", "vollständig remote",
    "komplett remote", "deutschlandweit", "remote in germany",
    "remote within germany", "remote (germany", "germany-remote",
    "remote-first", "remote first", "work from anywhere in germany",
    "bundesweit remote", "remote deutschland", "ortsunabhängig",
    # German-market phrasings for genuinely location-independent work
    "vollständig im homeoffice", "komplett im homeoffice", "100% homeoffice",
    "100 % homeoffice", "reines homeoffice", "dauerhaft homeoffice",
    "vollzeit remote", "remote arbeiten", "remote-arbeit", "telearbeit",
    "mobiles arbeiten deutschlandweit", "homeoffice deutschlandweit",
    "standortunabhängig", "arbeitsort: remote", "arbeitsort remote",
    "remote möglich", "full remote", "voll remote",
)

# Partial-presence signals. These BEAT the remote signals above: "Teilweise
# Home-Office" is the single most common phrase on German job ads and it means
# hybrid, not remote - there are office days, so the office has to be
# reachable. Treating it as remote would let Munich and Berlin hybrid roles
# back in through the side door.
_HYBRID_SIGNALS = (
    "teilweise home", "teilweise remote", "hybrid", "hybrides arbeiten",
    "tage vor ort", "tage im büro", "tage pro woche im", "anwesenheit vor ort",
    "days in the office", "days on site", "days per week in the office",
    "presence in the office", "vor ort und remote", "anteilig homeoffice",
)


_RE_HYBRID_NOISE = re.compile(r"hybridmultilevel|hybrid\s+cloud|hybrid\s+(?:ai|app)\b", re.IGNORECASE)


def _has_hybrid_signal(blob: str) -> bool:
    """Hybrid wording in an ad - without Word's 'hybridMultilevel' list markup
    (21 Arbeitnow ads carried it) or 'hybrid cloud', which are not about work."""
    blob = _RE_HYBRID_NOISE.sub(" ", blob or "")
    return any(h in blob for h in _HYBRID_SIGNALS)


def _is_full_remote(loc: str, desc: str) -> bool:
    """True only for genuinely location-independent roles. Hybrid wording
    anywhere in the ad disqualifies, because hybrid needs a reachable office."""
    blob = f"{loc} {desc}"
    if _has_hybrid_signal(blob):
        return False
    return any(sig in blob for sig in _DE_REMOTE_SIGNALS)


def _is_commutable_or_remote(j: dict) -> bool:
    """Keep only: on-site/hybrid within ~1h of Bonn, or genuinely DE-remote.
    Unknown location is kept - absence of evidence is not Berlin."""
    loc = (j.get("location") or "").lower()
    desc = (j.get("description") or "").lower()

    if any(c in loc for c in _COMMUTABLE_FROM_BONN):
        return True                     # on-site, and reachable
    if _is_full_remote(loc, desc):
        return True                     # remote: the employer's city is moot
    if "remote" in loc and not any(c in loc for c in _NON_COMMUTABLE_DE_CITIES):
        return True                     # location field itself says remote
    if any(c in loc for c in _NON_COMMUTABLE_DE_CITIES):
        return False                    # on-site elsewhere in Germany
    return True                         # unknown → let the scorer judge



# -- Focus area (2026-09-07, second decision of the day) ---------------------
# The morning's rule was Germany-wide with the belt only ordering the digest.
# After the first English-only digest (55 jobs, mostly Berlin and Munich
# on-site) the owner narrowed it: "from now on we focus on hybrid, remote and
# NRW and Bonn only". So:
#   REMOTE   anywhere in Germany            -> kept, rank 0
#   ON-SITE / HYBRID in the Bonn belt       -> kept, rank 1 ("near Bonn")
#   ON-SITE / HYBRID elsewhere in NRW       -> kept, rank 2 ("NRW")
#   HYBRID elsewhere in Germany             -> kept, rank 3 (city shown)
#   ON-SITE with a known city outside NRW   -> DROPPED (_is_in_focus_area)
#   unknown location                        -> kept (absence of evidence)
# The belt reaches into Rhineland-Palatinate (Koblenz, Remagen, Andernach),
# which is why the belt list is checked before the NRW list.
_NRW_SIGNALS = (
    "nordrhein-westfalen", "nordrhein westfalen", "north rhine-westphalia", "nrw", ", nw,", ", nw ",
    "köln", "cologne", "koeln", "bonn", "düsseldorf", "duesseldorf", "dusseldorf",
    "dortmund", "essen", "duisburg", "bochum", "wuppertal", "bielefeld", "münster",
    "muenster", "gelsenkirchen", "mönchengladbach", "moenchengladbach", "aachen",
    "krefeld", "oberhausen", "hagen", "hamm", "mülheim", "muelheim", "leverkusen",
    "solingen", "herne", "neuss", "paderborn", "recklinghausen", "bottrop",
    "remscheid", "moers", "siegen", "bergisch gladbach", "witten", "iserlohn",
    "gütersloh", "guetersloh", "lüdenscheid", "düren", "dueren", "ratingen",
    "lünen", "marl", "velbert", "minden", "viersen", "rheine", "troisdorf",
    "dorsten", "castrop-rauxel", "arnsberg", "detmold", "gladbeck", "bocholt",
    "bergheim", "dinslaken", "unna", "herford", "grevenbroich", "sankt augustin",
    "st. augustin", "siegburg", "hürth", "huerth", "euskirchen", "meckenheim",
    "wachtberg", "rheinbach", "brühl", "bruehl", "wesseling", "bornheim",
    "königswinter", "koenigswinter", "bad honnef", "hennef", "pulheim", "kerpen",
    "frechen", "langenfeld", "hilden", "erkrath", "monheim", "dormagen", "kaarst",
    "meerbusch", "willich", "kempen", "jülich", "juelich", "eschweiler", "stolberg",
    "alsdorf", "würselen", "herzogenrath", "bad godesberg", "sankt augustin",
)
# Known German cities and states OUTSIDE NRW. Only these drop an on-site role;
# "Deutschland" or an empty field is unknown and stays.
_OUTSIDE_NRW_SIGNALS = (
    "berlin", "münchen", "muenchen", "munich", "hamburg", "frankfurt", "stuttgart",
    "leipzig", "dresden", "nürnberg", "nuernberg", "nuremberg", "hannover",
    "hanover", "karlsruhe", "mannheim", "heidelberg", "bremen", "kiel", "freiburg",
    "augsburg", "regensburg", "ulm", "kassel", "erfurt", "jena", "braunschweig",
    "wolfsburg", "ingolstadt", "darmstadt", "wiesbaden", "mainz", "saarbrücken",
    "saarbruecken", "rostock", "magdeburg", "potsdam", "lübeck", "luebeck",
    "würzburg", "wuerzburg", "göttingen", "goettingen", "walldorf", "heilbronn",
    "tübingen", "tuebingen", "konstanz", "oberkochen", "garching", "erlangen",
    "ludwigshafen", "chemnitz", "halle", "cottbus", "oldenburg", "osnabrück",
    "osnabrueck", "hildesheim", "parsdorf", "ottobrunn", "taufkirchen",
    "friedrichshafen", "stade", "manching", "bayern", "bavaria",
    "baden-württemberg", "baden-wuerttemberg", "baden wuerttemberg", "hessen",
    "hesse", "niedersachsen", "lower saxony", "sachsen", "saxony", "thüringen",
    "thuringia", "schleswig-holstein", "brandenburg", "mecklenburg", "saarland",
    "rheinland-pfalz", "rhineland-palatinate", "sachsen-anhalt",
    # Indeed's state codes
    ", by,", ", be,", ", hh,", ", bw,", ", he,", ", ni,", ", sn,", ", th,",
    ", sh,", ", bb,", ", mv,", ", sl,", ", rp,", ", st,", ", hb,",
)


_PLACE_RES: dict = {}


def _place_in(loc: str, terms: tuple) -> bool:
    """Does `loc` name any of `terms` as a whole word? Substring matching made
    "Langenhagen" (Lower Saxony) count as Hagen and "Hessen" as Essen, so
    on-site roles outside NRW passed the focus-area rule. Letters are the word
    boundary; a term that starts or ends with punctuation (", nw,") is
    matched as written on that side."""
    rx = _PLACE_RES.get(id(terms))
    if rx is None:
        parts = []
        for t in sorted(set(terms), key=len, reverse=True):
            p = re.escape(t)
            if t[:1].isalpha():
                p = r"(?<![a-zäöüß])" + p
            if t[-1:].isalpha():
                p = p + r"(?![a-zäöüß])"
            parts.append(p)
        rx = re.compile("|".join(parts))
        _PLACE_RES[id(terms)] = rx
    return bool(rx.search(loc or ""))


# "Remote" in a title says where the work is done, except where it names the
# field or the product: "Remote Sensing", "Remote Control Software".
_RE_REMOTE_IN_TITLE = re.compile(
    r"\bremote\b(?![\s-]+(?:sensing|control|monitoring|access|support|desktop|device))", re.IGNORECASE)


def _tag_where(j: dict) -> dict:
    """Annotate j with _where (REMOTE / HYBRID / ON-SITE), _belt, _nrw and
    _where_rank (0 remote, 1 belt, 2 NRW, 3 elsewhere). Mutates and returns j."""
    loc = (j.get("location") or "").lower()
    # The title counts as ad text here. "Data Scientist - Hybrid - Frankfurt",
    # "[Remote] Werkstudent:in Data Analytics" and "... | 100 % Home-Office
    # möglich" were read as ON-SITE and dropped by the focus-area rule, because
    # only the location field and the ad body were searched (2026-11-17).
    title = (j.get("title") or "").lower()
    desc = f"{title}\n{(j.get('description') or '').lower()}"
    blob = f"{loc} {desc}"
    belt = _place_in(loc, _COMMUTABLE_FROM_BONN)
    # The long NRW town list applies to the LOCATION field only. Applied to ad
    # text, short names (Soest, Olpe, Verl ...) would match German prose.
    # A town name counts as NRW only when the location does not also name
    # another German state or a foreign place: "Borken, Hessen", "Gronau
    # (Leine), Niedersachsen" and "Soest, Utrecht, Netherlands" are not NRW.
    # The belt (Koblenz, Remagen ...) is checked separately above.
    nrw_name = (_place_in(loc, _NRW_SIGNALS) or _place_in(loc, _NRW_PLACES)
                or _is_nrw_code(loc))
    nrw = belt or (nrw_name and not _is_nrw_excluded(loc))
    far_city = _place_in(loc, _NON_COMMUTABLE_DE_CITIES)
    if _is_full_remote(loc, desc) or ("remote" in loc and not far_city):
        where = "REMOTE"
    elif ("remote" in loc or _has_hybrid_signal(blob)
            or re.search(r"home[- ]?office|mobiles arbeiten|mobile work", blob)
            or _RE_REMOTE_IN_TITLE.search(title)):
        where = "HYBRID"              # an office exists; the city matters
    else:
        where = "ON-SITE"
    j["_where"] = where
    j["_belt"] = belt
    j["_nrw"] = nrw
    j["_where_rank"] = 0 if where == "REMOTE" else (1 if belt else (2 if nrw else 3))
    return j


_BARE_COUNTRY_LOCATIONS = {"", "germany", "deutschland", "de", "ger", "germany de",
                           "deutschland de", "bundesweit", "nationwide", "nan", "none"}

# A remark in brackets that says the place is not known (2026-12-11). The web
# search writes a place it did not find with a remark: "Germany (site not stated
# in result)", "Germany (location not confirmed in snippet)", "Germany (location
# not stated in the search result)". The bare-country test below compared the
# whole cleaned place with the set above, so three working-student rows (AI and
# automation, data and analytics, prompting and AI roll-out; 00:24, 03:52 and
# 06:26 on 11 December) were dropped as on-site outside North Rhine-Westphalia
# while a bare "Germany" would have been kept as unknown. A bracket whose words
# say so (not, unknown, unclear, several, multiple, various, tbd, nicht,
# unbekannt) is now cut before that test; a bracket that names a place stays,
# and a named place is judged earlier in the function, as before. A row known by
# title only then goes to the list to check by hand with its place unknown, a row
# with its text on to the next filters and the scorer's location pre-screen.
# JOBHUNTER_PLACE_REMARK=off compares the place as before.
_PLACE_UNKNOWN_WORDS = frozenset({"not", "unknown", "unclear", "several", "multiple", "various", "tbd",
                                  "nicht", "unbekannt"})
_RE_PLACE_REMARK = re.compile(r"\(([^()]*)(?:\)|$)")


def _place_remark_on() -> bool:
    return os.environ.get("JOBHUNTER_PLACE_REMARK", "on").strip().lower() != "off"


def _without_place_remark(loc: str) -> str:
    """The place without a bracketed remark that says it is not known (see above)."""
    def cut(m):
        words = set(re.findall(r"[a-zäöüß]+", m.group(1).lower()))
        return " " if words & _PLACE_UNKNOWN_WORDS else m.group(0)
    return _RE_PLACE_REMARK.sub(cut, loc or "")


def _is_in_focus_area(j: dict) -> bool:
    """Owner's rule (2026-09-07, restated 2026-10-06): remote or hybrid
    anywhere in Germany, on-site only in NRW or the Bonn belt.

    An on-site role must SHOW it is in NRW. Until 2026-10-06 an unknown
    location ("", "Germany", a town on no list) was kept for the scorer, and
    on-site roles with no stated city reached the digest (NEUPLANER, no
    location; DLR in Oberpfaffenhofen, Bavaria). Now the location field or
    the ad itself has to name a place in NRW or the Bonn belt."""
    if j.get("_where") in ("REMOTE", "HYBRID"):
        return True
    if j.get("_nrw"):
        return True
    loc = (j.get("location") or "").lower()
    # Internship lane (owner, 2026-11-11: "Yes, all Germany"): he would
    # relocate for a fixed-term internship, so an on-site internship in a
    # German city outside NRW is kept and marked for the digest. A foreign
    # city is not covered by this and falls through to the rules below.
    import config as _cfg
    if (_cfg.internship_lane_on() and j.get("_form") == "internship"
            and (_place_in(loc, _OUTSIDE_NRW_SIGNALS) or _is_german_location(loc))):
        j["_relocate"] = True
        return True
    if _place_in(loc, _OUTSIDE_NRW_SIGNALS):
        return False
    desc = (j.get("description") or "")[:4000].lower()
    if _place_in(desc, _COMMUTABLE_FROM_BONN) or _place_in(desc, _NRW_SIGNALS):
        return True
    # 2026-11-11 (owner: "fix all"): a location that names NO place at all
    # ("", "Germany", "Deutschland") is no longer read as "on-site far away".
    # The run of that day lost 197 of 375 jobs here, and a missing workplace
    # line is far more often an omission than an on-site role in Bavaria. The
    # ad still has to pass the scorer's location pre-screen, and the digest
    # shows the job as ON-SITE with its bare location. A NAMED place outside
    # NRW is still dropped above. JOBHUNTER_UNKNOWN_LOCATION=drop restores
    # the 2026-10-06 behaviour.
    if os.environ.get("JOBHUNTER_UNKNOWN_LOCATION", "keep").strip().lower() == "drop":
        return False
    # "Germany (site not stated in result)" is a bare country too (2026-12-11, see above).
    if _place_remark_on():
        loc = _without_place_remark(loc)
    bare = re.sub(r"[^a-zäöüß]+", " ", loc).strip()
    if bare in _BARE_COUNTRY_LOCATIONS:
        j["_where_unknown"] = True
        return True
    return False


_BODY_FETCH_CAP = 300            # HTTP requests per run; no Claude tokens
_FORM_PAGES_MAX = 20             # pages of LinkedIn cards that wait for their form, in one run (2026-12-17)
_BODY_MIN_WORDS = 25             # below this the language test cannot judge


def _fill_missing_bodies(jobs: list[dict]) -> list[str]:
    try:
        import scrapers as _s
        with _s._BODY_LOCK:             # the per-host report covers this step only
            _s._BODY_OUTCOMES.clear()
    except Exception:
        pass
    return _fill_missing_bodies_inner(jobs)


def _texts_elsewhere(rows: list[dict]) -> None:
    """The texts of other copies of these ads (2026-12-28, text_lookup.py): what it finds
    needs no page, and LinkedIn answers few."""
    try:
        import text_lookup
        found = sum(1 for j in rows if _without_ad_text(j) and text_lookup.fill(j))
        if found:
            print(f"[Body fetch] {found} texts from another copy of the ad")
    except Exception as e:
        print(f"[Body fetch] other copies could not be looked for ({type(e).__name__})")


def _fill_missing_bodies_inner(jobs: list[dict]) -> list[str]:
    """Fetch the full ad for candidates whose body is too short for the
    language test to judge. Under the English-only rule a stub body is a
    drop, so without this step an English ad that arrived as a two-line
    snippet (a quarter of the pool on some days) would be lost unread.
    Uses the aggregators' paced fetcher (LinkedIn slow lane included).
    Mutates in place.

    Returns the ids whose body is STILL unresolved - the fetch failed, or the
    ad was beyond the per-run cap. node_persist keeps those ids out of
    seen_jobs for a few runs (_body_retry_update), because a failed fetch is
    not a verdict on the job. Measured in production over 14 runs: 154 of 387
    fetches failed (40%), about 11 student-form candidates a day, and every
    one was marked seen and never looked at again.
    """
    from scrapers import _enrich_jobspy_descriptions

    def _words(j):
        return len(re.findall(r"[a-zäöüß]+", (j.get("description") or "").lower()))

    # A web-search or Brave row whose page is not the ad keeps its snippet: its
    # page was read minutes before and is not asked again, in this run or a later
    # one (2026-12-11, follow-up: _page_not_ad).
    need = [j for j in jobs
            if (j.get("_stub") or _words(j) < _BODY_MIN_WORDS)
            and (j.get("url") or "").startswith("http")
            and not _page_not_ad(j)]
    # A LinkedIn row whose form waits for its text (2026-12-11, _form_waits_for_text)
    # is asked after the others: its title does not pass the Full-time title filter, so
    # it never takes the place of a row whose title does, at the cap below or in the
    # text fetch. Since 2026-12-17 in a part of its own (_ask_form_pages), the oldest
    # first: a kept row before this run's cards, as the kept rows come back in the order
    # they were kept (_body_retry_rows_update).
    form = [j for j in need if j.get("_form_waits")]
    form = [j for j in form if j.get("_body_kept")] + [j for j in form if not j.get("_body_kept")]
    need = [j for j in need if not j.get("_form_waits")]
    # The wanted titles first, at the cap below and in each site's queue (2026-12-25).
    if _text_order_on():
        need.sort(key=lambda j: _text_rank(j.get("title") or ""))
    # A catch-up day re-reads weeks of employer boards at once; the normal
    # cap would leave most of that backlog unread.
    from config import is_catchup
    cap = _BODY_FETCH_CAP * 5 if is_catchup() else _BODY_FETCH_CAP
    over = need[cap:]
    need = need[:cap]
    if not need and not form:
        print("[Body fetch] nothing to fetch \u2014 every candidate already has a body")
        return []
    before = {id(j): (j.get("description") or "") for j in need + form}
    _texts_elsewhere([j for j in need + form if "linkedin.com" in (j.get("url") or "")])

    def without_text(rows):
        """The rows no text has come for; the others are marked as having theirs."""
        left = []
        for j in rows:
            changed = (j.get("description") or "") != before[id(j)]
            if _words(j) >= _BODY_MIN_WORDS and (changed or not j.get("_stub")):
                j.pop("_stub", None)         # a real body arrived
                j["_text_fetched"] = True    # (2026-12-09, follow-up: counted for the kept rows)
            else:
                left.append(j)
        return left

    # No title screen here: these rows already passed the employment-form
    # filter, so a seniority word in the title is no reason to skip them.
    if need:
        _enrich_jobspy_descriptions(need, quiet=True, screen_titles=False)
    unresolved = without_text(need)
    if form:
        _ask_form_pages(form, min(_FORM_PAGES_MAX, cap - len(need)), need, unresolved)
        unresolved += without_text(form)
    if unresolved:
        # What no page gave: another copy of the ad (2026-12-28, text_lookup.py).
        _texts_elsewhere(unresolved)
        unresolved = without_text(unresolved)
    got = len(need) + len(form) - len(unresolved)
    unresolved += over
    for j in unresolved:
        j["_body_unresolved"] = True
    try:
        import scrapers as _s
        if _s.text_fetch_waits():
            for j in over:
                j["_text_unasked"] = True    # its page was not asked: it keeps its count (2026-12-09, follow-up)
    except Exception:
        pass
    print(f"[Body fetch] {got}/{len(need) + len(form)} stub-body ads fetched"
          + (f" ({len(over)} over the {cap} cap)" if over else "")
          + (f"; {len(unresolved)} unresolved, eligible for a retry" if unresolved else ""))
    try:
        import scrapers as _s
        report = _s.body_fetch_report()
        if report:
            # Which hosts fail and why (fix list 2026-11-13, item 9).
            print(f"[Body fetch] failures by host: {report}")
    except Exception:
        pass
    return [j["id"] for j in unresolved if j.get("id")]


# -- Whose page is asked first (2026-12-25) -----------------------------------------------
# LinkedIn answers few job pages a day, and they went to ads in the order found: on 25
# December 230 rows waited for their text, 46 of the 198 from LinkedIn with a title
# (senior, lead, manager and the like) that the Senior-title filter drops whatever the ad says. Now such a title
# is dropped before the text fetch asks its page (_senior_by_title), and the wanted ads are asked
# first: here, and in the LinkedIn lane (scrapers.WAITING_TEXTS, scrapers.TEXT_RANK),
# which begins with wanted ads that wait from earlier runs. No request is added.
# A page the lane was answered without a text (an ad taken down) is counted in
# linkedin_text_misses.json and offered to the lane _LANE_MISSES_MAX times at most; the
# text fetch still asks it under its own count. JOBHUNTER_TEXT_ORDER=off: as before.
_LANE_MISSES_FILE = "linkedin_text_misses.json"
_LANE_MISSES_MAX = 2


def _text_order_on() -> bool:
    return os.environ.get("JOBHUNTER_TEXT_ORDER", "on").strip().lower() != "off"


def _text_rank(title: str) -> int:
    """How soon the page of an ad with this title is asked: 0 a student or internship
    title that names tech work, 1 a junior one, 2 other tech work, 3 a student or
    internship title without it, 4 the rest."""
    tech = _is_tech_relevant({"title": title, "description": ""})
    if _RE_STUDENT_ROLE.search(title) or _RE_STUDENT_WORK_MARKER.search(title):
        return 0 if tech else 3
    if not tech:
        return 4
    return 1 if _junior_qualifier_in_title(title.lower()) else 2


def _senior_by_title(j: dict) -> bool:
    """Does the Senior-title filter drop the row whatever its ad says?"""
    return not _not_fulltime_senior({"title": j.get("title") or "", "description": ""})


def _lane_misses() -> dict:
    try:
        raw = json.loads(storage.read_text(_LANE_MISSES_FILE) or "{}")
        return {str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _offer_waiting_texts(seen, inbox: list[dict], reads: dict | None = None) -> None:
    """Hand the LinkedIn lane its order and the wanted ads still without their text: the
    rows kept by earlier runs and those of the reads in between. Never raises: without
    them the lane reads as before. A file read here goes into `reads`, so an email run
    still reads it once; one that could not be read is tried again after the scrape."""
    import scrapers as _scrapers
    _scrapers.TEXT_RANK = _text_rank if _text_order_on() else None
    _scrapers.WAITING_TEXTS = []
    if not _text_order_on():
        return
    try:
        kept = {}
        if _body_retry_rows_on():
            raw = _retry_text("body_retry_jobs.json", reads)
            if isinstance(reads, dict):
                reads["body_retry_jobs.json"] = raw
            kept = json.loads(raw) if raw else {}
        rows = {i: dict({k: r[k] for k in _BODY_ROW_FIELDS if k in r}, id=i)
                for i, r in kept.items() if isinstance(r, dict) and not r.get("_text_by_hand")}
        for r in inbox:
            rows.setdefault(r["id"], dict(r))
        have = {r["id"] for r in inbox if len(r.get("description") or "") >= 400}
        misses = _lane_misses()
        out = [r for i, r in rows.items()
               if i not in seen and i not in have and r.get("source") == "linkedin"
               and "linkedin.com" in str(r.get("url")) and _without_ad_text(r)
               and misses.get(i, 0) < _LANE_MISSES_MAX
               and _text_rank(str(r.get("title") or "")) <= 1
               and _is_eligible_form(r) and not _senior_by_title(r)
               and _filters.title_is_worth_fetching(str(r.get("title") or ""))]
        out.sort(key=lambda r: str(r.get("posted_at") or ""), reverse=True)      # the newest first
        out.sort(key=lambda r: _text_rank(str(r.get("title") or "")))
        _scrapers.WAITING_TEXTS = out
    except Exception as e:
        print(f"[LinkedIn] the ads that wait for their text could not be offered ({type(e).__name__})")


def _note_lane_misses(dry_run: bool) -> None:
    """Count the pages the lane was answered without a text (see above)."""
    import scrapers as _scrapers
    failed = (_scrapers.LINKEDIN_REPORT.get("waiting_texts") or {}).get("failed") or []
    if dry_run or not failed:
        return
    try:
        misses = _lane_misses()
        for i in failed:
            misses[i] = misses.pop(i, 0) + 1                 # the latest last
        storage.write_text(_LANE_MISSES_FILE, json.dumps(dict(list(misses.items())[-500:])))
    except Exception as e:
        print(f"[LinkedIn] the pages without a text could not be counted ({type(e).__name__})")


# -- The pages of LinkedIn cards that wait for their form, asked last (2026-12-17) --------
# In one queue with the other rows these cards (_form_waits_for_text) cost them asks: the
# text fetch puts a refused page at the end of its host's queue, then behind every card,
# and leaves the host alone after four refusals. LinkedIn refused two to four pages in the
# text fetch of each of the twelve runs of 10 and 11 December, so a row whose title passes
# every filter would often have waited a run longer for its second ask, and with many cards
# waiting one run asked 184 pages where 36 rows needed theirs. The other rows are now asked
# alone, as on 10 December, and the cards after them:
# - at most _FORM_PAGES_MAX a run, the oldest first, one at a time at the LinkedIn lane's
#   pace (at its slowest once LinkedIn has refused in this fetch), inside the text fetch's
#   time;
# - none when LinkedIn refused in this fetch and a row with a page there still has no text,
#   and none after a lane that gave up;
# - the first one after the wait the lane still owed LinkedIn (scrapers, "The wait the lane
#   still owes"), unless a page before it has waited it out;
# - LinkedIn's first refusal ends them for the run.
# So a LinkedIn that refuses is asked nothing more for them than for the other rows alone,
# and one page a run when no other row waits. A card refused or not asked keeps its count.
def _ask_form_pages(cards: list[dict], most: int, rows: list[dict], missing: list[dict]) -> None:
    """The last part of the text fetch (see above). `cards` in the order they are asked, `most`
    the pages that may be asked, `rows` the rows asked before them and `missing` those of them
    still without a text. Fills in the texts and marks each card `_text_unasked` while LinkedIn
    has not answered its page (_body_retry_plan then keeps its count)."""
    for j in cards:
        j["_text_unasked"] = True
    asked, why = 0, ""
    try:
        import scrapers as _s
        fetch = _s.TEXT_FETCH_REPORT if rows else {}
        refused = any("linkedin.com" in host for host in _s.refused_hosts())
        pace = max(_s._LI_PACE, _s._LI_PACE_MAX) if refused else _s._text_linkedin_pace()
        pause = pace
        owed = _s.LINKEDIN_REPORT.get("wait_owed") if _s.linkedin_handover_on() else None
        if refused and any("linkedin.com" in f"{j.get('url')} {j.get('apply_url')}" for j in missing):
            most, why = 0, "LinkedIn refused a page of the rows before them"
        elif isinstance(owed, dict) and fetch.get("linkedin_first_ask_s") is None:
            if owed.get("gave_up"):
                most, why = 0, "LinkedIn refused the lane to its end"
            try:
                pause = max(pace, float(owed["until_mono"]) - _s._li_clock())
            except (KeyError, TypeError, ValueError):
                pass
        clock = _s._TextClock()
        deadline = (clock.now() + _s._seconds_setting("JOBHUNTER_TEXT_FETCH_SECONDS", _s._TEXT_FETCH_SECONDS)
                    - float(fetch.get("seconds") or 0))
        for j in cards[:max(0, most)]:
            if clock.now() + pause > deadline:
                why = "the time of the text fetch was up"
                break
            answer: list = []
            _s._enrich_jobspy_descriptions([j], quiet=True, screen_titles=False, stats=[0, 0, 0],
                                           linkedin_workers=1, linkedin_pause=pause, once=answer,
                                           leave_refused=False)
            asked, pause = asked + 1, pace
            if answer and _s._is_refusal(j["url"], answer[0]):
                _s._text_refuse(j["url"])
                why = "LinkedIn refused one"
                break
            j["_text_unasked"] = False
        _s.TEXT_FETCH_REPORT["form_cards"] = {"waiting": len(cards), "asked": asked}
    except Exception as e:
        # Never a run lost to this step: a card not read waits for the next run.
        why = f"stopped early, {type(e).__name__}"
    print(f"[Body fetch] {len(cards)} LinkedIn cards whose title names no form waited for their text: {asked} "
          f"pages asked after the other rows" + (f" ({why})" if why else ""))


# -- Retry memory for unresolved bodies ---------------------------------------
# node_persist marks every scraped id as seen. For an ad whose body could not
# be fetched that turned one throttled LinkedIn response into a permanent
# loss. These ids are therefore left OUT of seen_jobs for a bounded number of
# runs; this file only counts the attempts so a page that can never be
# fetched (JavaScript-only, login wall) stops being retried.
_BODY_RETRY_FILE = Path("body_retry.json")
_BODY_RETRY_MAX = 3              # total attempts, including the first


# -- The retry files, read once a run (2026-12-10) ----------------------------------------------------------
# The files of jobs kept for a later try (body_retry.json and body_retry_jobs.json for
# ads without their text, score_retry.json and score_retry_jobs.json for jobs without a
# score) were read anew by every step that needed them, and a step whose read failed
# went on as if the file were empty: a failed read at the end of a run lost the rows of
# that run, and a count file that could not be read was written over with this run's
# entries only. Now what a run reads of them is kept in the run state (`retry_reads`,
# name -> text, None for no file). node_scrape reads the two count files before any
# site is asked (_retry_reads_at_start) and keeps what it could read of the two files
# of kept rows; node_filter reads the rest before anything is scored, sent or written.
# A file read there that cannot be read in _RETRY_READ_TRIES tries stops the run
# (storage.StorageUnavailable), as a failed read of seen_jobs.json does: nothing is
# asked, spent, sent or written after it, and the next run reads the files again and
# covers the window (the email names a missed run only when no run delivered for
# _MISSED_RUN_HOURS). Every later step takes the text the run read; nothing else writes
# these files during a run. JOBHUNTER_RETRY_READ_ONCE=off never stops a run for them:
# a file that cannot be read is left to the steps that need it, which read it
# themselves and go on as if it were empty, as before.
_RETRY_READ_TRIES = 3
_RETRY_READ_PAUSE = 5.0          # seconds between two tries


def _retry_read_once_on() -> bool:
    return os.environ.get("JOBHUNTER_RETRY_READ_ONCE", "on").strip().lower() != "off"


def _retry_path(name: str) -> Path:
    """The path of a retry file by its name (tests point these files at a temporary folder)."""
    return {"body_retry.json": Path(_BODY_RETRY_FILE), "body_retry_jobs.json": _body_retry_rows_file(),
            "score_retry.json": Path(_SCORE_RETRY_FILE),
            "score_retry_jobs.json": _score_retry_rows_file()}[name]


def _retry_text(name: str, reads: dict | None = None):
    """The text of a retry file as this run read it (`reads`), or read now when the run has not."""
    if isinstance(reads, dict) and name in reads:
        return reads[name]
    return storage.read_text(str(_retry_path(name)))


def _retry_read_strict(name: str):
    """The text of a retry file, read in up to _RETRY_READ_TRIES tries; when none
    succeeds, storage.StorageUnavailable (see above)."""
    import time as _time
    last = None
    for attempt in range(_RETRY_READ_TRIES):
        try:
            return storage.read_text(str(_retry_path(name)))
        except Exception as e:
            last = e
            if attempt + 1 < _RETRY_READ_TRIES:
                _time.sleep(_RETRY_READ_PAUSE)
    print(f"[Retry files] {name} could not be read in {_RETRY_READ_TRIES} tries ({type(last).__name__}): the run "
          "stops before anything more is asked, sent or written; the next run reads it again")
    raise storage.StorageUnavailable(f"could not read the retry file {name}: {last}") from last


def _retry_reads_at_start() -> dict:
    """node_scrape, before any site is asked: the two count files (see above). The
    two files of kept rows are read by _score_retry_rows and _body_retry_rows; one
    that fails there leaves the run `unread` and node_filter reads it again."""
    reads: dict = {}
    if _retry_read_once_on():
        for name in ("body_retry.json", "score_retry.json"):
            reads[name] = _retry_read_strict(name)
    return reads


def _retry_reads_for_run(state: dict) -> dict:
    """The run's reads of the retry files, completed (node_filter, see above). A file
    node_scrape could not read, or did not need, is read now; when it cannot be read,
    storage.StorageUnavailable stops the run before anything is scored, sent or written.
    With JOBHUNTER_RETRY_READ_ONCE=off such a file is left out, as before."""
    reads = dict(state.get("retry_reads") or {})
    names = ["body_retry.json", "score_retry.json"]
    if _body_retry_rows_on():
        names.append("body_retry_jobs.json")
    if _score_retry_rows_on():
        names.append("score_retry_jobs.json")
    for name in names:
        if name in reads:
            continue
        if not _retry_read_once_on():
            try:
                reads[name] = storage.read_text(str(_retry_path(name)))
            except Exception as e:
                print(f"[Retry files] {name} could not be read ({type(e).__name__}): left to the steps that "
                      "need it (JOBHUNTER_RETRY_READ_ONCE=off)")
            continue
        reads[name] = _retry_read_strict(name)
    return reads


def _body_retry_ids(reads: dict | None = None) -> set[str]:
    """Ids carried over from earlier runs because their body could not be
    fetched. node_filter lets them past the age check: each one was fresh
    when the pipeline first found it, and the delay is the pipeline's own
    failure, not the posting's. Without this a LinkedIn ad retried the next
    morning is over 24 hours old and is dropped before the retry can help.
    Given the run's reads (2026-12-10), the file as the run read it."""
    try:
        raw = _retry_text("body_retry.json", reads)
        return set(json.loads(raw)) if raw else set()
    except Exception:
        return set()


def _retry_counts(ids: list[str], attempts: dict, max_attempts: int, hold=frozenset(),
                  carry=frozenset(), prior: dict | None = None) -> tuple[set, dict, list]:
    """One more attempt for each id, worked out without writing: (the ids that
    still have attempts left, the counts to write, the ids of `carry` kept).
    An id in `prior` counts from that number instead of its own entry
    (2026-12-09, follow-up: a row and the copies merged into it, _body_retry_plan)."""
    keep: set[str] = set()
    nxt: dict[str, int] = {}
    for i in ids:
        before = prior[i] if prior is not None and i in prior else attempts.get(i, 0)
        n = int(before or 0) + (0 if i in hold else 1)
        if n < max_attempts:
            nxt[i] = n
            keep.add(i)
    carried = [i for i in carry if i in attempts and i not in ids]
    for i in carried:
        nxt[i] = int(attempts.get(i, 0) or 0)
        keep.add(i)
    return keep, nxt, carried


def _retry_write(path: Path, max_attempts: int, label: str, what: str, ids: list[str],
                 attempts: dict, keep: set, nxt: dict, carried: list, hold=frozenset(),
                 keep_on_failure: bool = False) -> set[str]:
    """Write the counts of _retry_counts when they changed, and say what they
    mean. Returns `keep`, or nothing when the counts cannot be saved, unless
    `keep_on_failure` (2026-12-10, the kept rows: _body_retry_write)."""
    try:
        # Only ids that failed in THIS run are carried: anything that resolved,
        # vanished or aged out drops off by itself, so the file stays tiny.
        # (Since 2026-12-09 also the ids in `carry`, see _body_retry_update.)
        if nxt != attempts:             # nothing to record: do not create the file
            storage.write_text(str(path), json.dumps(nxt, indent=1))
    except Exception as e:
        if keep_on_failure:
            # 2026-12-10: marked seen, the rows of this run without their text were
            # gone. They stay unseen and their rows are kept (_body_retry_rows_update);
            # the next run reads the counts as they were, and a kept row without a
            # count comes back from a count of 0 (_body_retry_rows).
            print(f"  [{label}] could not save retry state ({type(e).__name__}): the {what} stay unseen, "
                  "their counts as they were")
            return keep
        # If the attempt count cannot be remembered, fall back to the old
        # behaviour (mark seen) rather than risk retrying forever.
        print(f"  [{label}] could not save retry state ({e}) \u2014 marking seen")
        return set()
    if ids:
        held = sum(1 for i in ids if i in hold and i in keep)
        print(f"[{label}] {len(keep) - len(carried)} {what} left unseen for a retry, "
              f"{len(ids) - (len(keep) - len(carried))} given up after {max_attempts} attempts"
              + (f" ({held} keep their count: their page was refused or not asked in this run)"
                 if held else ""))
    if carried:
        print(f"[{label}] {len(carried)} {what} of earlier runs keep their count: "
              "their source or their employer's list was not read in this run")
    return keep


def _retry_update(ids_in: list[str], path: Path, max_attempts: int,
                  label: str, what: str, hold=frozenset(), carry=frozenset()) -> set[str]:
    """Record one more attempt for each id. Returns the ids that still have
    attempts left and must therefore NOT be marked seen. An id in `hold` keeps
    its count, and an id of the file in `carry` that did not fail in this run
    is kept with its count (2026-12-09, _body_retry_update)."""
    ids = [i for i in dict.fromkeys(ids_in or []) if i]
    try:
        raw = storage.read_text(str(path))
        attempts = dict(json.loads(raw)) if raw else {}
    except Exception:
        attempts = {}
    keep, nxt, carried = _retry_counts(ids, attempts, max_attempts, hold, carry)
    return _retry_write(path, max_attempts, label, what, ids, attempts, keep, nxt, carried, hold)


# An ad without text used to lose its count whenever it did not fail in THIS
# run (2026-12-09): a run that leaves Workday out on purpose (source_cadence)
# erased every Workday entry, and an employer whose list was refused erased its
# own, so the ad came back as new (159 Workday ads more than three times from 4
# to 9 December). An entry now keeps its count when its source was left out of
# this run, when its Workday employer's list did not answer or was cut short
# (refused, an error, the time limit), and when its site refused in this run so
# that its page was not asked (scrapers: refusals are left alone). The three
# attempts still end every entry that was asked; an entry first kept more than
# _BODY_RETRY_KEEP_DAYS ago counts as before. Where each entry comes from (its
# source, the host of its link, the day it was first kept) is kept in
# body_retry_from.json beside body_retry.json, whose form is unchanged.
# JOBHUNTER_BODY_RETRY_KEEP_COUNT=off restores the old counting.
_BODY_RETRY_KEEP_DAYS = 14


def _body_retry_keep_count_on() -> bool:
    return os.environ.get("JOBHUNTER_BODY_RETRY_KEEP_COUNT", "on").strip().lower() != "off"


def _body_retry_from_file() -> Path:
    """Next to body_retry.json (tests point that file at a temporary folder)."""
    return Path(_BODY_RETRY_FILE).with_name("body_retry_from.json")


def _body_retry_plan(unresolved_ids: list[str], state: dict | None = None) -> dict:
    """What _body_retry_update records for this run, worked out without writing
    (2026-12-09, follow-up): node_filter needs to know which rows without text
    end in this run, and node_persist then writes exactly this. Keys: ids,
    attempts (the file as read), keep, nxt, carried, hold, and known/after (the
    origin file as read and as it will be; None when origins are not kept).

    Since the follow-up a row the later text fetch has seen says itself whether
    its page got any answer but a refusal (`_text_unasked`); a row without that
    mark is judged by its host, as on 9 December. With the kept rows
    (_body_retry_rows_on) a row counts from the highest count of the copies
    merged into it, and is first kept on the earliest day of any of them."""
    ids = [i for i in dict.fromkeys(unresolved_ids or []) if i]
    try:
        # As the run read it (2026-12-10, _retry_reads_for_run).
        raw = _retry_text("body_retry.json", state.get("retry_reads") if isinstance(state, dict) else None)
        attempts = dict(json.loads(raw)) if raw else {}
    except Exception:
        attempts = {}
    plan = {"ids": ids, "attempts": attempts, "hold": set(), "known": None, "after": None}
    # The kept rows could not be read in this run (2026-12-10, _body_retry_rows):
    # every entry this run did not meet keeps its count, as nothing tells which
    # of them are kept rows.
    unread = isinstance(state, dict) and bool(state.get("body_rows_unread"))
    if not isinstance(state, dict) or not _body_retry_keep_count_on():
        lost = frozenset()
        if unread:
            jobs = [j for j in state.get("all_jobs") or [] if isinstance(j, dict)]
            met_ids = {j.get("id") for j in jobs} | {str(i) for j in jobs for i in (j.get("_merged_ids") or ())}
            lost = {i for i in attempts if i not in met_ids}
        plan["keep"], plan["nxt"], plan["carried"] = _retry_counts(ids, attempts, _BODY_RETRY_MAX, carry=lost)
        return plan
    import urllib.parse
    from datetime import date, timedelta
    today = date.today()
    oldest = today - timedelta(days=_BODY_RETRY_KEEP_DAYS)
    try:
        raw = storage.read_text(str(_body_retry_from_file()))
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    known = {str(k): v for k, v in (data.items() if isinstance(data, dict) else ()) if isinstance(v, dict)}
    rows = {j["id"]: j for j in state.get("all_jobs") or [] if isinstance(j, dict) and j.get("id")}
    met = set(rows) | {str(i) for j in rows.values() for i in (j.get("_merged_ids") or ())}
    try:
        import scrapers as _s
        refused = _s.refused_hosts()
        lists_read, lists_cut = _s.workday_lists()
    except Exception:
        refused, lists_read, lists_cut = set(), set(), set()
    skipped = set(state.get("sources_skipped") or ())
    merged = _body_retry_rows_on()

    def _host(j: dict) -> str:
        return urllib.parse.urlsplit(str(j.get("url") or "")).netloc.lower()

    def _copies(i: str) -> list:
        if not merged or i not in rows:
            return [i]
        return [i] + [str(k) for k in (rows[i].get("_merged_ids") or ()) if k]

    def _since(i: str):
        """The day the entry was first kept; None (counts as before) when unreadable."""
        days, unreadable = [], False
        for k in _copies(i):
            raw_day = (known.get(k) or {}).get("since")
            if raw_day is None:
                continue
            try:
                days.append(date.fromisoformat(str(raw_day)))
            except ValueError:
                unreadable = True
        if days:
            return min(days)
        return None if unreadable else today

    def _young(i: str) -> bool:
        day = _since(i)
        return day is not None and day >= oldest

    def _not_read(ctx: dict) -> bool:
        source, host = ctx.get("source"), ctx.get("host")
        if source in skipped:
            return True
        return source == "Workday-CXS" and (host not in lists_read or host in lists_cut)

    def _unasked(j: dict) -> bool:
        flag = j.get("_text_unasked")
        return _host(j) in refused if flag is None else bool(flag)

    hold = {i for i in ids if i in rows and _unasked(rows[i]) and _young(i)}
    carry = {i for i, ctx in known.items() if i not in met and _young(i) and _not_read(ctx)}
    if unread:
        # However long it has been kept: its row may wait in the file unread, and
        # only a run that reads it can let it end, on the list to check by hand.
        carry |= {i for i in attempts if i not in met}
    prior = None
    if merged:
        prior = {}
        for i in ids:
            counts = []
            for k in _copies(i):
                try:
                    counts.append(int(attempts.get(k, 0) or 0))
                except (TypeError, ValueError):
                    counts.append(0)
            prior[i] = max(counts)
    keep, nxt, carried = _retry_counts(ids, attempts, _BODY_RETRY_MAX, hold, carry, prior)
    after = {}
    for i in keep:
        if i in rows:
            day = _since(i) or today
            after[i] = {"source": str(rows[i].get("source") or ""), "host": _host(rows[i]),
                        "since": day.isoformat()}
        elif i in known:
            after[i] = known[i]
    plan.update(keep=keep, nxt=nxt, carried=carried, hold=hold, known=known, after=after)
    return plan


def _body_retry_write(plan: dict) -> set[str]:
    """Write a plan of _body_retry_plan. Returns the ids to leave unseen."""
    keep = _retry_write(_BODY_RETRY_FILE, _BODY_RETRY_MAX, "Body retry", "unresolved ads", plan["ids"],
                        plan["attempts"], plan["keep"], plan["nxt"], plan["carried"], plan["hold"],
                        keep_on_failure=_body_retry_rows_on())
    if plan.get("after") is None:
        return keep
    after = {i: v for i, v in plan["after"].items() if i in keep}
    if after != plan.get("known"):      # nothing to record: do not create the file
        try:
            storage.write_text(str(_body_retry_from_file()), json.dumps(after, indent=1))
        except Exception as e:
            print(f"  [Body retry] could not save where the kept ads come from ({type(e).__name__})")
    return keep


def _body_retry_update(unresolved_ids: list[str], state: dict | None = None) -> set[str]:
    """Record one more attempt for each unresolved id. Returns the ids that
    still have attempts left and must therefore NOT be marked seen. Given the
    run's state (node_persist), entries this run did not ask or did not meet
    keep their count (see above); the counts node_filter worked out for the
    rows without text are written as they are (2026-12-09, follow-up)."""
    plan = ((state.get("text_retry") or {}).get("plan")) if isinstance(state, dict) else None
    if not isinstance(plan, dict):
        plan = _body_retry_plan(unresolved_ids, state)
    return _body_retry_write(plan)


# Jobs the model returned no score for (API outage, malformed response) used to
# be scored 0 and marked seen like any other, so they were never looked at
# again. They now stay unseen for a bounded number of runs, same pattern as
# the body retry above. A retried job still goes through every filter except
# the freshness filter (since 2026-12-02, _score_retry_ids). Only meaningful
# for real runs: node_persist is the only caller and only reaches it when the
# digest was delivered.
_SCORE_RETRY_FILE = Path("score_retry.json")
_SCORE_RETRY_MAX = 3             # total attempts, including the first

# The row of each such job is kept too (2026-12-04), so that the next runs
# judge it even when its source does not list it again: the sources asked by
# time window (JobSpy, the Arbeitsagentur, Adzuna, the second run of a day)
# never do, and a job kept as an id only was never judged nor named (the check
# of 4 December 2026). Bounded: the fields a filter or the model reads, as much
# ad text as the scored archive keeps, and one run's jobs at most.
# JOBHUNTER_SCORE_RETRY_ROWS=off keeps ids only, as before.
_SCORE_RETRY_TEXT_CHARS = 8000
_SCORE_RETRY_ROWS_MAX = 300      # a run judges up to about 140 new jobs
_RETRY_ROW_FIELDS = ("id", "title", "company", "location", "url", "apply_url", "source", "description",
                     "posted_at", "salary", "contact", "_seen_on", "_merged_ids", "_also", "_merged_from",
                     "_tech", "_origin")               # the open index's marks (2026-12-28)


def _score_retry_rows_on() -> bool:
    return os.environ.get("JOBHUNTER_SCORE_RETRY_ROWS", "on").strip().lower() != "off"


def _score_retry_rows_file() -> Path:
    """Next to score_retry.json (tests point that file at a temporary folder)."""
    return Path(_SCORE_RETRY_FILE).with_name("score_retry_jobs.json")


def _score_retry_attempts(reads: dict | None = None):
    """{id: attempts so far} from score_retry.json, {} when there is none,
    None when it cannot be read. Old or odd contents count as none. Given the
    run's reads (2026-12-10), the file as the run read it."""
    try:
        raw = _retry_text("score_retry.json", reads)
        data = json.loads(raw) if raw else {}
    except Exception:
        return None
    out: dict[str, int] = {}
    for k, v in (data.items() if isinstance(data, dict) else ()):
        try:
            out[str(k)] = int(v or 0)
        except (TypeError, ValueError):
            out[str(k)] = 0
    return out


def _score_attempt(job, attempts: dict) -> int:
    """This run's attempt for a job (a row or an id): one more than any of its
    copies had. The copy kept can change from run to run (2026-12-04): the
    count went 1, 1, 1 when another copy was kept each time."""
    ids = [job.get("id")] + list(job.get("_merged_ids") or []) if isinstance(job, dict) else [job]
    return max([int(attempts.get(str(i), 0) or 0) for i in ids if i] or [0]) + 1


def _retry_row(j: dict) -> dict:
    row = {k: j[k] for k in _RETRY_ROW_FIELDS if k in j}
    if isinstance(row.get("description"), str):
        row["description"] = row["description"][:_SCORE_RETRY_TEXT_CHARS]
    return row


def _score_retry_update(failed, state: dict | None = None) -> set[str]:
    """Record one more attempt for each job the model gave no score (rows, or
    ids as before). Returns the ids with attempts left, which must NOT be
    marked seen; their rows are kept for the next runs (see above).

    When the files cannot be written the jobs still stay unseen (2026-12-04):
    the email has said so, and a job marked seen is never looked at again.

    Given the run's state (node_persist) and the kept rows could not be read
    when the run began (`score_rows_unread`, 2026-12-10), none of them came
    back: every job of score_retry.json this run did not meet keeps its count
    and its row, and the rows file is not written unless it is read here."""
    jobs, have = [], set()
    for f in failed or []:
        i = f.get("id") if isinstance(f, dict) else f
        if i and i not in have:
            have.add(i)
            jobs.append(f)
    # The files as the run read them (2026-12-10, _retry_reads_for_run).
    reads = state.get("retry_reads") if isinstance(state, dict) else None
    attempts = _score_retry_attempts(reads)
    counts_read = attempts is not None
    attempts = {} if attempts is None else attempts
    keep: set[str] = set()
    nxt: dict[str, int] = {}
    rows: dict[str, dict] = {}
    for f in jobs:
        i = f.get("id") if isinstance(f, dict) else f
        n = _score_attempt(f, attempts)
        if n < _SCORE_RETRY_MAX:
            nxt[i] = n
            keep.add(i)
            if isinstance(f, dict) and _score_retry_rows_on() and len(rows) < _SCORE_RETRY_ROWS_MAX:
                rows[i] = _retry_row(f)
    write_rows = _score_retry_rows_on()
    unread = isinstance(state, dict) and bool(state.get("score_rows_unread"))
    if unread and not counts_read:
        write_rows = False              # nothing tells which rows are kept: the file stays as it is
    elif unread and attempts:
        now = [j for j in state.get("all_jobs") or [] if isinstance(j, dict)]
        met = {j.get("id") for j in now} | {str(k) for j in now for k in (j.get("_merged_ids") or ())}
        old_rows = None
        if write_rows:
            try:
                raw = _retry_text("score_retry_jobs.json", reads)
                old_rows = json.loads(raw) if raw else {}
                old_rows = old_rows if isinstance(old_rows, dict) else {}
            except Exception as e:
                print(f"  [Score retry] the kept rows could not be read ({type(e).__name__}): the file is left "
                      "as it is")
                write_rows = False
        carried = 0
        for i, n in attempts.items():
            if i in nxt or i in met:
                continue
            nxt[i] = n                  # not asked in this run: the count stays
            keep.add(i)
            carried += 1
            if old_rows and isinstance(old_rows.get(i), dict) and len(rows) < _SCORE_RETRY_ROWS_MAX:
                rows[i] = old_rows[i]
        if carried:
            print(f"  [Score retry] {carried} jobs waiting for a score were not met in this run: their counts "
                  "and rows are kept")
    try:
        # Only jobs that failed in THIS run are carried: anything that was
        # judged, vanished or ran out of attempts drops off by itself (apart
        # from the jobs not met in a run that could not read their rows, above).
        if nxt != attempts:             # nothing to record: do not create the files
            storage.write_text(str(_SCORE_RETRY_FILE), json.dumps(nxt, indent=1))
            if write_rows:
                storage.write_text(str(_score_retry_rows_file()), json.dumps(rows, ensure_ascii=False))
    except Exception as e:
        print(f"  [Score retry] could not save the retry state ({type(e).__name__}): "
              f"{len(keep)} unscored jobs stay unseen without a new count")
        return keep
    if jobs:
        print(f"[Score retry] {len(keep)} unscored jobs left unseen for a retry"
              f"{f' ({len(rows)} with their row)' if rows else ''}, "
              f"{len(jobs) - len(keep)} given up after {_SCORE_RETRY_MAX} attempts")
    return keep


# A source that lists a kept job again gives the fresh row. When that row comes
# without the ad's text, it takes the text kept for the job (2026-12-09). Since
# that day a Workday employer that refuses in a run has none of its single ads
# asked, and the later text fetch asks nothing more of a host that refused in
# the run (LinkedIn included), so the fresh row of a kept job can well be a
# stub. Such a row went to the retry of ads without text instead of to the
# model, and the kept text was dropped with the kept row: the job then waited
# for its site to give the page in a later run. Only a row the body fetch would
# ask the page for (a stub, or under _BODY_MIN_WORDS words) takes the kept
# text, never a row to check by hand. JOBHUNTER_SCORE_RETRY_TEXT=off gives the
# fresh row as it comes, as before.
def _score_retry_text_on() -> bool:
    return os.environ.get("JOBHUNTER_SCORE_RETRY_TEXT", "on").strip().lower() != "off"


def _without_ad_text(j: dict) -> bool:
    """A row whose page the body fetch would ask for: a stub, or too few words to judge."""
    words = len(re.findall(r"[a-zäöüß]+", str(j.get("description") or "").lower()))
    return bool(j.get("_stub")) or words < _BODY_MIN_WORDS


def _score_retry_rows(seen: dict, jobs: list[dict], report: dict | None = None,
                      reads: dict | None = None) -> list[dict]:
    """The kept rows of jobs still waiting for a score that no source lists in
    this run (2026-12-04): node_scrape adds them before the merge of copies,
    so they go through the filters (the age rule lets them past) and to the
    model again. A source that lists the job again gives the fresh row, with
    the kept text when it comes without the ad's text (2026-12-09, above).

    When the file cannot be read, `report["unread"]` is set (2026-12-10): the
    run then keeps the count and the row of every job of it that it does not
    meet (_score_retry_update), as for the rows without text. What it could
    read goes into `reads`, the run's reads of the retry files (2026-12-10)."""
    if not _score_retry_rows_on():
        return []
    try:
        raw = _retry_text("score_retry_jobs.json", reads)
        if isinstance(reads, dict):
            reads["score_retry_jobs.json"] = raw
        rows = json.loads(raw) if raw else {}
    except Exception as e:
        print(f"[Score retry] the kept rows could not be read ({type(e).__name__}): they and their counts "
              "are kept for the next run")
        if isinstance(report, dict):
            report["unread"] = True
        return []
    # A kept row normally has its count (they are written together); when the
    # count cannot be read at all, every kept row comes back rather than none, and
    # since 2026-12-10 so does a row whose count is missing (the count file was
    # replaced or written apart from it): a job judged or given up meanwhile is
    # seen, and the check of `seen` below leaves it out.
    try:
        raw = _retry_text("score_retry.json", reads)
        if isinstance(reads, dict):
            reads["score_retry.json"] = raw
        attempts = _score_retry_attempts({"score_retry.json": raw})
    except Exception:
        attempts = None
    listed: dict = {}
    for j in jobs:
        listed.setdefault(j.get("id"), []).append(j)
    out, filled, uncounted, back = [], 0, 0, []
    for i, r in (rows.items() if isinstance(rows, dict) else ()):
        if not isinstance(r, dict) or i in seen:
            continue
        if attempts is not None and i not in attempts:
            uncounted += 1
        back.append(i)                                # back as its row or as a source's fresh row
        if i in listed:
            text = r.get("description")
            if (_score_retry_text_on() and isinstance(text, str)
                    and not _without_ad_text({"description": text})):
                for j in listed[i]:
                    if not j.get("_by_hand") and _without_ad_text(j):
                        j["description"] = text
                        j.pop("_stub", None)
                        filled += 1
            continue
        row = {k: r[k] for k in _RETRY_ROW_FIELDS if k in r}
        row.update(id=i, score=0, reason="", _retry_row=True)
        if isinstance(row.get("title"), str) and isinstance(row.get("url"), str):
            out.append(row)
    if filled:
        print(f"[Score retry] {filled} jobs waiting for a score are listed again without the ad's text: "
              "they take the text kept for them")
    if uncounted:
        print(f"[Score retry] {uncounted} kept rows had no count in score_retry.json: they come back and are "
              "judged again")
    if isinstance(report, dict):
        report["back"] = back                         # past the age rule in node_filter (2026-12-10)
    if out:
        print(f"[Score retry] {len(out)} jobs still waiting for a score are judged again from their kept rows")
    return out


def _score_retry_ids(reads: dict | None = None) -> set[str]:
    """Ids carried over because the model gave them no score. node_filter
    lets them past the age check, as it does the body retries: each one
    passed every filter, the age check included, in the run that tried to
    score it, and an ad that was a day old when it was found is past the
    48-hour limit by the next morning, before the retry can help (2026-12-02).
    JOBHUNTER_SCORE_RETRY_EXEMPT=off puts them through the age check again.
    Given the run's reads (2026-12-10), the file as the run read it."""
    if os.environ.get("JOBHUNTER_SCORE_RETRY_EXEMPT", "on").strip().lower() == "off":
        return set()
    try:
        raw = _retry_text("score_retry.json", reads)
        return set(json.loads(raw)) if raw else set()
    except Exception:
        return set()


# -- Rows without their own ad text, kept for the next runs (2026-12-09, follow-up) ----------
# A row whose ad text could not be fetched (its site refused, its page failed, the
# text fetch ran out of time, or it was never asked) was kept as an id only
# (body_retry.json): it came back only when a source listed it again, which LinkedIn
# ads rarely are, so a wanted job could be lost without a word. A row that has passed
# every check not needing the text (the filters before the English filter, which
# drops a row for lack of text: "stub: the ad's own text was not fetched", "too short
# to judge"; since 2026-12-10 the checks that read the text wait for it, see
# _rows_wait_for_text_on) is now kept whole in body_retry_jobs.json beside body_retry.json, like
# the rows of jobs without a score (score_retry_jobs.json). node_scrape adds it to
# the next runs after the source counts, so it counts neither as its source
# delivering nor in the dead-source checks, and before the merge of copies, so a
# copy listed again joins it; the text fetch asks its page again under its rules,
# until it has its text (then it goes through every filter and to the model like any
# row) or its attempts are used up: three failed asks, or for a page its site would
# not answer, the 14 days of _BODY_RETRY_KEEP_DAYS. Then it goes to the list to check
# by hand in the email, with its link and a note, instead of being dropped, and is
# marked seen once listed. A row is never scored without its text. Kept rows of a
# source left out of a run stay kept. JOBHUNTER_BODY_RETRY_ROWS=off keeps ids only
# and drops a row whose attempts end, as before.
_BODY_RETRY_ROWS_MAX = 300
# 2026-12-17: LinkedIn cards that wait for their text only because their title names no
# form (_form_waits_for_text) have a share of their own in the file and stand at its end,
# the oldest first. Held at their count while LinkedIn refuses, they would fill the file:
# with 40 new ones a run, 16 of 36 rows whose title passes every filter were cut from it
# after twelve refused runs and never emailed.
_FORM_ROWS_MAX = 100
_BODY_ROW_FIELDS = tuple(f for f in _RETRY_ROW_FIELDS if f != "_merged_from") + ("_stub", "_student")
_TEXT_BY_HAND_NOTE = "Its ad text could not be fetched, so it has no score."
_TEXT_BY_HAND_WARN = 5           # more rows by hand than this in one run: a line in the email


def _body_retry_rows_on() -> bool:
    return os.environ.get("JOBHUNTER_BODY_RETRY_ROWS", "on").strip().lower() != "off"


# A row without its text waits for it before the checks that read the text
# (2026-12-10). The Tech-relevance and Focus-area filters read the ad text when
# there is one; without it they judged a row on its title and place alone and
# dropped it for good: from 4 to 9 December 1,479 rows without text in 63 runs
# (median 18 a run, 94% of the failed pages Workday's) went that way, and only 52 reached the
# English filter and were kept. Of the 153 jobs scored 45 or more in those days,
# 58 would have failed these two checks without their text (a remote or hybrid
# job outside North Rhine-Westphalia whose title does not say so, a data job whose
# title names no tech word). Such a row now passes both checks while it has no
# text and is kept whole for the next runs (_text_waiting); once its page gives
# the text it goes through every check like any row, and when its attempts end it
# must pass the checks a title and a place can pass (_by_hand_kept) to reach the
# list to check by hand; one that does not is dropped with an audit row, as
# before. The Location filter still drops a row whose place it knows is outside
# the EU (a place elsewhere in Europe waits for the text like any other).
# JOBHUNTER_ROWS_WAIT_FOR_TEXT=off judges such rows on title and place, as before.
def _rows_wait_for_text_on() -> bool:
    return (_body_retry_rows_on()
            and os.environ.get("JOBHUNTER_ROWS_WAIT_FOR_TEXT", "on").strip().lower() != "off")


def _body_retry_rows_file() -> Path:
    """Next to body_retry.json (tests point that file at a temporary folder)."""
    return Path(_BODY_RETRY_FILE).with_name("body_retry_jobs.json")


def _body_row(j: dict) -> dict:
    row = {k: j[k] for k in _BODY_ROW_FIELDS if k in j}
    if isinstance(row.get("description"), str):
        row["description"] = row["description"][:_SCORE_RETRY_TEXT_CHARS]
    return row


def _body_retry_rows(seen: dict, jobs: list[dict], report: dict | None = None,
                     reads: dict | None = None) -> list[dict]:
    """The kept rows of ads still without their own text that no source lists in
    this run (see above), for node_scrape. A row whose attempts have ended and
    that waits for a place in the list to check by hand comes back for that
    list; a source that lists it again without the ad's text sends its fresh
    row there too. Since 2026-12-11 so does every other row that waited for a
    place in that list (JOBHUNTER_BY_HAND_MEMORY, _body_retry_rows_update).

    When the file cannot be read, `report["unread"]` is set (2026-12-10): the
    run then keeps every count of body_retry.json it does not meet
    (_body_retry_plan), never writes the file over without having read it, and
    keeps every row of it that the run did not meet (_body_retry_rows_update),
    so one failed read loses no kept row. What it could read goes into
    `reads`, the run's reads of the retry files (2026-12-10)."""
    if not _body_retry_rows_on():
        return []
    try:
        raw = _retry_text("body_retry_jobs.json", reads)
        if isinstance(reads, dict):
            reads["body_retry_jobs.json"] = raw
        rows = json.loads(raw) if raw else {}
    except Exception as e:
        print(f"[Body retry] the kept rows could not be read ({type(e).__name__}): they and their counts "
              "are kept for the next run")
        if isinstance(report, dict):
            report["unread"] = True
        return []
    if not isinstance(rows, dict) or not rows:
        return []
    # A kept row normally has its count (they are written together); when the
    # count cannot be read at all, every kept row comes back rather than none, and
    # since 2026-12-10 so does a row whose count is missing (the count file was
    # replaced or written apart from it): it is asked again and counts from 0. A
    # row that got its text or was listed meanwhile is seen and left out.
    try:
        raw = _retry_text("body_retry.json", reads)
        if isinstance(reads, dict):
            reads["body_retry.json"] = raw
        counts = json.loads(raw) if raw else {}
        counts = counts if isinstance(counts, dict) else {}
    except Exception:
        counts = None
    listed: dict = {}
    for j in jobs:
        listed.setdefault(j.get("id"), []).append(j)
    out, to_hand, uncounted, back = [], 0, 0, []
    for i, r in rows.items():
        if not isinstance(r, dict) or i in seen:
            continue
        hand = bool(r.get("_text_by_hand"))
        note = str(r.get("_text_note") or _TEXT_BY_HAND_NOTE)
        # A row that waited for a place in the list comes first in it (2026-12-11,
        # _by_hand_once). One kept without a text note (_hand_held: known by title only,
        # or a web-search row whose page was not the ad) keeps its own note, if any.
        held = hand and _by_hand_memory_on()
        plain = held and bool(r.get("_hand_held")) and not r.get("_text_note")
        hand_note = str(r.get("_hand_note") or "")
        # ...and a web-search or Brave row whose page is not the ad its reason and the
        # text its page gave, which the place checks read (2026-12-11, _with_page_text).
        page = {k: r[k] for k in ("_page_not_ad", "_page_text")
                if plain and isinstance(r.get(k), str) and r[k] and _page_check_on()}
        back.append(i)                                # back as its row or as a source's fresh row
        if i in listed:
            for j in listed[i] if hand else ():
                if held:
                    j["_hand_held"] = True
                if not j.get("_by_hand") and _without_ad_text(j):
                    if plain:
                        j.update(_by_hand=True, _body_kept=True)
                        if hand_note and not j.get("_hand_note"):
                            j["_hand_note"] = hand_note
                    else:
                        j.update(_by_hand=True, _text_note=note, _body_kept=True)
                    to_hand += 1
                # A fresh row without ad text whose page gave nothing this time keeps the text kept.
                if page.get("_page_text") and not j.get("_page_text") and (j.get("_by_hand") or j.get("_page_not_ad")):
                    j["_page_text"] = page["_page_text"]
            continue
        if not hand and counts is not None and i not in counts:
            uncounted += 1
        row = {k: r[k] for k in _BODY_ROW_FIELDS if k in r}
        if not isinstance(row.get("title"), str) or not isinstance(row.get("url"), str):
            continue
        row.update(id=i, score=0, reason="", _body_kept=True)
        if hand:
            if plain:
                row.update(_by_hand=True, _hand_held=True, **page)
                if hand_note:
                    row["_hand_note"] = hand_note
            else:
                row.update(_by_hand=True, _text_note=note)
                if held:
                    row["_hand_held"] = True
            to_hand += 1
        out.append(row)
    if uncounted:
        print(f"[Body retry] {uncounted} kept rows had no count in body_retry.json: they come back and are asked "
              "again from a count of 0")
    if isinstance(report, dict):
        report["back"] = back                         # past the age rule in node_filter (2026-12-10)
    if out or to_hand:
        print(f"[Body retry] {len(out)} kept rows without their ad text come back"
              + (f"; {to_hand} of them wait for the list to check by hand" if to_hand else "")
              + "; the others have their pages asked again")
    return out


def _text_waiting(new_jobs: list[dict], body_unresolved: list[str], state: dict,
                  all_jobs: list[dict]) -> dict:
    """The rows still without their own ad text that reach the English filter,
    having passed every check before it or waited past the checks that read the
    text (node_filter, 2026-12-10). Works out this run's
    retry counts, which node_persist writes as they are, and names the rows
    whose attempts end in this run: they go to the list to check by hand.
    Returns {"waiting": ids, "by_hand": ids, "plan": counts}, or {} with
    JOBHUNTER_BODY_RETRY_ROWS=off or nothing waiting."""
    if not _body_retry_rows_on():
        return {}
    waiting = [j for j in new_jobs if j.get("_body_unresolved") and j.get("id")]
    if not waiting:
        return {}
    plan = _body_retry_plan(body_unresolved, {"all_jobs": all_jobs,
                                              "sources_skipped": state.get("sources_skipped") or {},
                                              "body_rows_unread": bool(state.get("body_rows_unread")),
                                              "retry_reads": state.get("retry_reads")})
    ended = [j["id"] for j in waiting if j["id"] not in plan["keep"]]
    return {"waiting": [j["id"] for j in waiting], "by_hand": ended, "plan": plan}


def _body_retry_rows_update(state: dict, keep) -> None:
    """Write body_retry_jobs.json (node_persist, a delivered run): the rows of this
    run still without their ad text whose count goes on, the rows listed by hand
    that wait for a place in the next email, and the kept rows of earlier runs
    whose count this run carried without meeting them. Only when it changes."""
    if not _body_retry_rows_on():
        return
    text_retry = state.get("text_retry") or {}
    seen = state.get("seen") or {}
    keep = set(keep or ())
    by_id = {j["id"]: j for j in state.get("all_jobs") or [] if isinstance(j, dict) and j.get("id")}
    try:
        # As the run read it (2026-12-10, _retry_reads_for_run): no read at the end of a run.
        raw = _retry_text("body_retry_jobs.json", state.get("retry_reads"))
        old = json.loads(raw) if raw else {}
        old = old if isinstance(old, dict) else {}
    except Exception as e:
        # Written over unread, the file would lose every row kept before
        # (2026-12-10): it stays as it is, and this run's rows keep their counts.
        print(f"  [Body retry] the kept rows could not be read ({type(e).__name__}): the file is left as it "
              "is; this run's rows without text keep their counts")
        return
    rows: dict = {}
    # LinkedIn cards that wait for their form (2026-12-17, _FORM_ROWS_MAX), apart from the
    # rows whose title passes every filter: written last, marked for the next runs.
    form: dict = {}
    for i in text_retry.get("waiting") or []:
        if i in keep and i in by_id and i not in seen:
            if by_id[i].get("_form_waits"):
                form[i] = dict(_body_row(by_id[i]), _form_waits=True)
            else:
                rows[i] = _body_row(by_id[i])
    held = set(state.get("held_over") or [])
    memory = _by_hand_memory_on()
    # The rows to check by hand kept since 2026-12-11 (those without a text note)
    # are written after every kind of row kept before, the carried rows of earlier
    # runs included, so that at the cap below they push none of those out
    # (2026-12-11, follow-up: 200 rows waiting for their text and 100 such rows
    # left no place for any of 50 carried rows).
    plain: dict = {}
    for j in state.get("by_hand") or []:
        i = j.get("id") if isinstance(j, dict) else None
        if not i or i not in held or i in seen:
            continue
        if j.get("_text_note"):
            rows[i] = dict(_body_row(j), _text_by_hand=True, _text_note=str(j["_text_note"]))
        elif memory:
            # Every role that waits for the next email is kept whole (2026-12-11): a row
            # known by title only or a web-search row was left unseen only, and came back
            # only if its source listed it again (run B of 10 December: 15 of 16 listed,
            # the 16th stored nowhere). It comes back first in the next list (_by_hand_once).
            plain[i] = dict(_body_row(j), _text_by_hand=True, _hand_held=True)
            if j.get("_hand_note"):
                plain[i]["_hand_note"] = str(j["_hand_note"])
            # ...a row whose page is not the ad with its reason and the text its page
            # gave, which the place checks read when it comes back (_with_page_text).
            for k in ("_page_not_ad", "_page_text"):
                if isinstance(j.get(k), str) and j[k]:
                    plain[i][k] = j[k]

    def carry(i, r):
        """A kept row this run did not meet stays as it is, in its own group."""
        (form if r.get("_form_waits") and not r.get("_text_by_hand") else rows)[i] = r

    for i, r in old.items():
        if (i not in rows and i not in form and i not in plain and i in keep and i not in by_id
                and i not in seen and isinstance(r, dict)):
            carry(i, r)                  # its count was carried: its source was not read
    if state.get("body_rows_unread"):
        # The file could not be read when this run began, so none of its rows came
        # back and the run cannot tell which of them have ended. Each one this run
        # did not meet stays as it is: the rows waiting for a place in the list to
        # check by hand and those kept longer than _BODY_RETRY_KEEP_DAYS as well,
        # which keep no count to carry. They come after this run's rows, so that at
        # the cap below this run's rows are kept first, as in any run.
        met = set(by_id) | {str(k) for j in by_id.values() for k in (j.get("_merged_ids") or ())}
        for i, r in old.items():
            if (i not in rows and i not in form and i not in plain and isinstance(r, dict)
                    and i not in seen and i not in met):
                carry(i, r)
    for i, r in plain.items():
        rows.setdefault(i, r)
    # The cards that wait for their form come last, the oldest first: in the order of the
    # file as it was, then this run's new ones (2026-12-17). Those past their share, or past
    # the cap below, are cut before any other row; a cut card stays unseen, so LinkedIn can
    # list it again.
    if form:
        place = {i: n for n, i in enumerate(old)}
        share = max(0, min(_FORM_ROWS_MAX, _BODY_RETRY_ROWS_MAX - len(rows)))
        oldest = sorted(form, key=lambda i: place.get(i, len(place)))
        rows.update((i, form[i]) for i in oldest[:share])
        if len(form) > share:
            print(f"  [Body retry] {len(form) - share} of {len(form)} LinkedIn cards whose title names no form are "
                  f"past the {share} kept for their text: they stay unseen and come back when LinkedIn lists "
                  "them again")
    if len(rows) > _BODY_RETRY_ROWS_MAX:
        # Such a row cut here has no count to keep: it stays unseen, as on 10 December.
        cut_plain = sum(1 for i in list(rows)[_BODY_RETRY_ROWS_MAX:] if i in plain)
        print(f"  [Body retry] {len(rows) - _BODY_RETRY_ROWS_MAX} rows without text past the "
              f"{_BODY_RETRY_ROWS_MAX} kept: they keep their count only"
              + (f" ({cut_plain} of them wait for a place in the list to check by hand: they stay unseen and "
                 "come back when their source lists them again)" if cut_plain else ""))
        rows = dict(list(rows.items())[:_BODY_RETRY_ROWS_MAX])
    if rows == old:                      # nothing to record: do not create the file
        return
    try:
        storage.write_text(str(_body_retry_rows_file()), json.dumps(rows, ensure_ascii=False))
    except Exception as e:
        print(f"  [Body retry] could not save the kept rows ({type(e).__name__}); their counts stay")
        return
    hand = sum(1 for r in rows.values() if r.get("_text_by_hand"))
    print(f"[Body retry] {len(rows) - hand} rows without their ad text kept whole for the next runs"
          + (f", {hand} waiting for a place in the list to check by hand" if hand else ""))


def _text_retry_stats(state: dict) -> dict:
    """The rows without text of this run, for the run statistics (2026-12-09, follow-up)."""
    jobs = [j for j in state.get("all_jobs") or [] if isinstance(j, dict)]
    text_retry = state.get("text_retry") or {}
    hand = {j.get("id") for j in state.get("by_hand") or [] if isinstance(j, dict) and j.get("_text_note")}
    held = set(state.get("held_over") or [])
    try:
        import scrapers as _s
        fetch = dict(_s.TEXT_FETCH_REPORT)
    except Exception:
        fetch = {}
    waiting = set(text_retry.get("waiting") or [])
    dropped = set(text_retry.get("dropped") or [])
    return {"back": sum(1 for j in jobs if j.get("_body_kept")),
            "got_text": sum(1 for j in jobs if j.get("_body_kept") and j.get("_text_fetched")),
            "kept": len(waiting - set(text_retry.get("by_hand") or []) - dropped),
            "by_hand": len(hand - held), "by_hand_waiting": len(hand & held),
            # attempts ended and the title and place checks failed: dropped (2026-12-10)
            "ended_on_title": len(dropped),
            # without their text, dropped by the checks before the English filter
            # on title and place alone (since 2026-12-10 a place outside the EU only,
            # JOBHUNTER_ROWS_WAIT_FOR_TEXT): kept as ids only, as before
            "ids_only": len(set(state.get("body_unresolved") or []) - waiting),
            "text_fetch": fetch}


# -- Roles to check by hand: kept while they wait, listed once (2026-12-11) ---------------------
# One email lists 15 roles to check by hand and the rest wait for the next one. Only a
# row whose ad text could not be fetched was kept while it waited: a row known by title
# only, or a web-search row whose page was not the ad, was just left unseen and came
# back only if its source listed it again, which a web search rarely does (run B of 10
# December listed 15 of its 16 roles; the 16th was stored nowhere). And only emailed
# jobs enter the emailed memory, so one role was listed in three emails under three
# spellings: UNFCCC's "Mitigation Division, Mitigation Data Service Unit" internship at
# 23:31, 00:24 and 02:58 (the last email held nothing else). Now:
# - every row that waits is kept whole in body_retry_jobs.json (_body_retry_rows_update)
#   and comes first in the next list (_hand_held);
# - one email lists a role once: the first row of each _hand_key and of each link;
# - a delivered email remembers the roles it listed in by_hand_listed.jsonl, beside
#   body_retry.json, and a row of a role found there (by hand key or link, the last
#   _BY_HAND_LISTED_DAYS days) is not listed by hand again; an audit row says when it
#   was. A row of the role that has its ad text is judged as usual: the file only stops
#   a second listing by hand, never a score or the email.
# Follow-up (2026-12-11): the key named the employer by its first words and dropped every
# bracket group with a slash, and no place was compared, so a different role was left out
# for 60 days and marked seen: two Bundesamt employers, two Max Planck institutes, DLR in
# Köln and DZNE in Bonn ("deutsches zentrum"), one employer's role in Köln and in Bonn,
# "IT (Python/SQL)" and "IT (Java/Spring)". Now the key holds the employer's whole name
# (_hand_employer) and cuts only bracket groups that hold a digit; the file keeps the towns
# of each row (_hand_places), and a row of the same key is left out only when the towns
# overlap or one side names none, as the emailed memory decides (_site_verdict). The same
# link is the same role wherever it is. The memory reads and writes by one clock, UTC.
# Nothing is asked of any site for this. JOBHUNTER_BY_HAND_MEMORY=off lists by hand as before.
# 2026-12-17: a bracket part with a digit leaves the key only when it is a code, hours, a
# length or pay (_hand_without_codes): "(Level 1)" and "(Level 2)" of one employer were one
# role. One role still came twice under another name of its employer ("DLR", "German
# Aerospace Center (DLR)"), under a link with "?utm_source=x" or a slash at its end, and with
# its employer at the end of the title: the acronym of an employer is a key of its own beside
# the name (_hand_keys), links are compared without such parts (_hand_links), and the employer
# is cut from the end of the title (_hand_title).
_BY_HAND_LISTED_FILE = "by_hand_listed.jsonl"
_BY_HAND_LISTED_DAYS = 60


def _by_hand_memory_on() -> bool:
    return os.environ.get("JOBHUNTER_BY_HAND_MEMORY", "on").strip().lower() != "off"


def _by_hand_listed_file() -> Path:
    """Next to body_retry.json (tests point that file at a temporary folder)."""
    return Path(_BODY_RETRY_FILE).with_name(_BY_HAND_LISTED_FILE)


# Parts of a bracket group, between commas, that hold a digit and do not say which role it is:
# - a vacancy code: four digits or more ("R12345", "SHK_DRS_2026_032"), two or more in a word
#   joined by a slash, a hyphen or an underscore ("26/Intern-03", "26/Inte" cut off at the end
#   of a title), a number after "Ref", "ID" and the like, a number of three digits alone;
# - hours, a share of full time, a length or pay ("20 Std./Woche", "50 %", "6 months", "$70/hr").
# Until 2026-12-17 every group with a digit went. A level, a team, a product or a start date
# stays in the key: "(Level 2)", "(B2B)", "(Industrie 4.0)", "(May to July 2027)". Since
# 2026-12-11 (follow-up) a group holding only a slash stays: "IT (Python/SQL)" and "IT
# (Java/Spring)" are two roles.
_RE_HAND_TERMS = re.compile(
    r"[€$£]\s*\d|\d[\s.,+-]*(?:[%€$£]|(?:prozent|(?:wochen)?stunden|h|std|hours?|hrs?|days?|tagen?|tage?|weeks?"
    r"|wochen?|months?|monate?n?|years?|jahre?n?|eur|euro|usd)\b)")
_RE_HAND_REF = re.compile(r"\b(?:ref|id|nr|no|req|job|code|kennziffer|kennnummer|stellennummer)\b\W{0,3}\w*\d\d")
_RE_HAND_DATE = re.compile(r"(?:\d{1,2}[./-]){0,2}(?:19|20)\d\d|(?:19|20)\d\d[./-]\d{2,4}|(?:\d{1,2}[./-]){2}\d\d")


def _hand_code(part: str) -> bool:
    """Does this part of a bracket group, in lower case, say nothing about which role
    it is (see above)?"""
    if not re.search(r"\d", part):
        return False
    if _RE_HAND_TERMS.search(part) or _RE_HAND_REF.search(part):
        return True
    for word in part.split():
        word = word.strip(".:")
        digits = sum(c.isdigit() for c in word)
        if _RE_HAND_DATE.fullmatch(word):
            continue
        if digits >= 4 or (digits >= 2 and re.search(r"[a-zäöüß]", word) and re.search(r"[/_-]", word)):
            return True
        if digits >= 3 and word.isdigit() and word == part.strip():
            return True
    return False


def _hand_without_codes(t: str) -> str:
    """The title without the bracket parts that are codes and the like (see above)."""
    def cut(m):
        parts = re.split(r"[,;|]|\s[-–—]\s", m.group(0).strip("()"))
        return f" ({', '.join(p.strip() for p in parts if not _hand_code(p))}) "
    return _RE_HAND_GROUP.sub(cut, t)


# What the gender-mark patterns leave of a longer mark, and marks they do not know: "( /x)" of
# "(m/w/d/x)", "( /k.a.)", "(m/f/diverse)", "(f/h/nb)", "(m|w|d)", "(m/" at the cut-off end of
# a title. The slash rule cut them with the codes until 2026-12-11 (follow-up); a bracket
# group made of nothing but such parts between slashes or bars still goes, as a gender mark.
_RE_HAND_GROUP = re.compile(r"\([^()]*(?:\)|$)")
_HAND_MARK_PARTS = frozenset({"", "m", "w", "f", "d", "x", "h", "i", "o", "nb", "ka", "og", "div", "divers",
                              "diverse", "inter", "-", "*"})


def _hand_cut_marks(t: str) -> str:
    """The title without bracket groups that are only a gender mark (see above)."""
    def cut(m):
        parts = re.split(r"[/|]", m.group(0).strip("()"))
        if len(parts) > 1 and all(re.sub(r"[\s.]", "", p) in _HAND_MARK_PARTS for p in parts):
            return " "
        return m.group(0)
    return _RE_HAND_GROUP.sub(cut, t)


# Gender endings left in a word: "Entwickler*in", "Berater:innen", "Analyst(in)",
# "Studentische:r", "MitarbeiterInnen".
_RE_HAND_GENDER_END = re.compile(r"(?<=[a-zäöüß])(?:[:*_/]in(?:nen)?|[:*_]r|\(in(?:nen)?\))(?![a-zäöüß])")
_RE_HAND_INNEN = re.compile(r"(?<=[a-zäöüß])Innen\b")
# Words at the end of an employer's name that do not make it another employer (2026-12-11,
# follow-up): a legal form, a group or secretariat, a country. "UNFCCC", "UNFCCC secretariat"
# and "UNFCCC secretariat (UN Climate Change)" are one employer, as are "BMW" and "BMW Group",
# and a name with or without "GmbH & Co. KG" or "Deutschland" (forms of the saved rows of 10
# and 11 December).
_HAND_EMPLOYER_TAIL = frozenset({
    "gmbh", "mbh", "ggmbh", "ag", "se", "kg", "kgaa", "ohg", "ug", "eg", "ev", "e", "v", "co", "amp",
    "aoer", "vvag", "aktiengesellschaft", "inc", "incorporated", "ltd", "limited", "llc", "plc", "corp",
    "corporation", "sa", "bv", "nv", "group", "gruppe", "konzern", "holding", "secretariat", "sekretariat",
    "deutschland", "germany", "de", "europe", "europa", "dach", "international", "and", "und", "in", "of",
})


def _hand_employer(company: str) -> str:
    """The employer of a hand key (2026-12-11, follow-up): its whole name, lower case
    and folded, without its bracket groups (a second name: "German Aerospace Center
    (DLR)") and without the words at its end that name a legal form, a group or a
    country (_HAND_EMPLOYER_TAIL). A bracket stays when the name says nothing without
    it ("Fraunhofer (IAIS)"). Two employers with the same first words stay two:
    "Bundesamt für Sicherheit in der Informationstechnik" and "Bundesamt für
    Naturschutz", where the loose key named both "bundesamt"."""
    name = _normalize_company(company)
    words = re.findall(r"[a-z0-9äöüß]+", _RE_HAND_GROUP.sub(" ", name))
    if len(words) < 2 and all(w in _GENERIC_FIRST_WORD for w in words):
        words = re.findall(r"[a-z0-9äöüß]+", name)
    words = [_fold_de(w) for w in words]
    while len(words) > 1 and words[-1] in _HAND_EMPLOYER_TAIL:
        words.pop()
    return " ".join(words)


def _hand_acronyms(company: str) -> frozenset:
    """The acronyms an employer is also written as (2026-12-17): one in brackets
    ("German Aerospace Center (DLR)"), or a name that is nothing else ("DLR e.V."). Not
    the first word of a longer name: "REWE digital" and "REWE Markt" are two employers."""
    if _RE_STAFFING_AGENCY.search(company):
        return frozenset()
    found = [m.group(1) for m in _BRACKET_ACRONYM.finditer(company)]
    first = _CAPITALS_FIRST_WORD.match(company)
    if first and len(_hand_employer(company).split()) == 1:
        found.append(first.group(1))
    found = [name.rstrip(".-") for name in found]
    return frozenset(name.lower() for name in found if len(name) >= 2 and name.upper() not in _NOT_AN_ACRONYM)


# The last part of a title: behind " - ", " | ", " @ ", "bei" or "at".
_RE_HAND_TITLE_END = re.compile(r"(.*\S)(?:\s+(?:[-–—·•@]|bei|at)\s+|\s*\|\s*)(\S.*)", re.IGNORECASE | re.DOTALL)


def _hand_title(j: dict) -> str:
    """The row's title without its employer at its end, as search results write it
    ("... - Beispiel Energie", "... | Beispiel Energie GmbH": 2026-12-17)."""
    title, company = str(j.get("title") or "").strip(), str(j.get("company") or "")
    end = _RE_HAND_TITLE_END.fullmatch(title)
    if end:
        last = _hand_employer(end.group(2)).replace(" ", "")
        if last and last in {_hand_employer(company).replace(" ", "")} | _hand_acronyms(company):
            return end.group(1)
    return title


def _hand_key(j: dict) -> str:
    """One role however its title is spelled: the employer's whole name
    (_hand_employer; until 2026-12-11, follow-up, its first words as the loose key
    names it), and the set of the title's words without gender marks, codes and the
    like in brackets (_hand_code), the employer at its end (_hand_title), punctuation
    and filler words, each role word said as its kind (Werkstudent = Working Student,
    Praktikum = Intern). The three spellings of the UNFCCC internship give one key;
    two roles of one employer share it only when they share every word. The key holds
    no place: the towns are compared beside it (_hand_places). "" for a row without an
    employer, or whose title names no work besides the role word: only its link counts
    then."""
    company = _hand_employer(str(j.get("company") or ""))
    title = _RE_HAND_INNEN.sub("", _hand_title(j))
    t = _MORE_GENDER_MARKER.sub(" ", _ANY_GENDER_MARKER.sub(" ", _normalize(title)))
    t = _RE_HAND_GENDER_END.sub("", _hand_without_codes(_hand_cut_marks(t)))
    kinds = set()
    for canon, rx in _ROLE_WORDS:
        t, n = rx.subn(" ", t)
        if n:
            kinds.add(_ROLE_KIND[canon])
    words = {_fold_de(w) for w in re.findall(r"[a-z0-9äöüß]+", t)} - _TITLE_FILLER
    if not company or not words:
        return ""
    return f"{company}::" + " ".join(sorted(words) + sorted(f"@{k}" for k in kinds))


def _hand_keys(j: dict) -> list:
    """Every key of a row: its _hand_key, and one for each acronym of its employer,
    "(dlr)::..." (2026-12-17). An acronym can be two employers', so a key with one
    counts only where both rows name the same town (_hand_known)."""
    key = _hand_key(j)
    return [key] + [f"({name})::{key.split('::', 1)[1]}"
                    for name in sorted(_hand_acronyms(str(j.get("company") or "")))] if key else []


def _hand_known(store: dict, keys: list, here: frozenset):
    """What `store` ({hand key: [(towns, what)]}) holds for a row with these keys and
    towns; None when none of its rows stands for this one."""
    for key in keys:
        for towns, what in store.get(key) or ():
            if (towns & here) if key.startswith("(") else _hand_same_site(towns, here):
                return what
    return None


# Parameters that say where a visitor came from, never which ad it is.
_RE_HAND_TRACKING = re.compile(
    r"(?:utm_\w*|[gw]braid|gclid|dclid|fbclid|msclkid|yclid|mc_[ce]id|_hs\w+|mkt_tok|gh_src|wt_[mz]+c)=", re.IGNORECASE)


def _hand_links(j: dict) -> list:
    """The link of a row as the memory compares it: the hash every log uses
    (_url_hash), and since 2026-12-17 that of the link without "http(s)://", "www.",
    an anchor, tracking parameters and a slash at its end. The rest of the query
    stays: it can be the ad's id. So does a fragment that holds a digit or a path
    ("#/jobs/123", "#!/job/AB12"): some career sites name the ad there."""
    import hashlib
    import urllib.parse
    plain = _url_hash(j)
    if not plain:
        return []
    try:
        u = urllib.parse.urlsplit(str(j.get("url")).strip().lower())
        query = "&".join(q for q in u.query.split("&") if q and not _RE_HAND_TRACKING.match(q))
        bare = re.sub(r"^www\.", "", u.netloc) + u.path.rstrip("/") + (f"?{query}" if query else "")
        if re.match(r"[/!]", u.fragment) or re.search(r"\d", u.fragment):
            bare += "#" + u.fragment
        return [plain, hashlib.md5(bare.encode()).hexdigest()]
    except ValueError:
        return [plain]


# Parts of a place that say how the work is done, or that no town is stated, not where
# (2026-12-11, follow-up): web-search rows write "Bonn, Germany (on-site)", "(flexible:
# partly on-site, partly remote)" or "Germany (site not stated in result)", and _place_keys
# keeps such a part as a place, so two sites of one role would share "on-site".
_RE_HAND_NOT_A_TOWN = re.compile(
    r"site|remote|hybrid|flexib|partly|\bort\b|home|office|stated|listed|location|confirmed|aggregator|"
    r"\bother|several|cities|country|anywhere|various|multiple|working|\barea\b|metropolitan|region|greater")
# The other words of such a part that name no place either (2026-12-17): "not ... in the search
# result", "to be confirmed in ad", "remote-friendly".
_PLACE_REMARK_WORDS = frozenset("""
a ad ads all an and any as at based be by city day days detail details economic employer european exact exactly
for friendly from full fully german germany given in is job jobs mode modality named near no not of on one only open
or page per place places possible posting required result results search see snippet source specified tba tbd text the
time to town towns travel unclear unknown unspecified via week with within work workplace
angabe angegeben auf das dem den der des deutsche deutschen deutschland die genannt kein keine mit nach nicht oder
stadt staedte stadte unbekannt und
""".split())


def _places_named(keys) -> frozenset:
    """The towns and regions among folded places (_place_keys). A part that says how the
    work is done or that no town is stated (_RE_HAND_NOT_A_TOWN) counts for the known towns
    in it ("munich office" -> munchen, "on-site" -> none). Since 2026-12-17 one without a
    known town counts for what its other words name: "rhein-neckar region" counted as no
    place, so a role emailed or listed there stood for every town and kept the same title
    in Bonn out. Nothing is left of "on-site" or "site not stated in result"."""
    drop, towns = _place_lists()
    known = towns | frozenset(_PLACE_ALIAS.values())
    out = set()
    for key in keys:
        if key in known or not _RE_HAND_NOT_A_TOWN.search(key):
            out.add(key)
            continue
        found = {_PLACE_ALIAS.get(w, w) for w in re.findall(r"[a-z]+", key)} & known
        if not found:
            words = ("-".join(p for p in re.findall(r"(?:[^\W\d_]|['.])+", word)
                              if p not in _PLACE_REMARK_WORDS and not _RE_HAND_NOT_A_TOWN.search(p))
                     for word in key.split())
            rest = " ".join(w for w in words if w)
            found = {rest} if len(rest) > 2 and rest not in drop else set()
        out |= found
    return frozenset(out)


def _hand_places(j: dict) -> frozenset:
    """The towns a row to check by hand names (2026-12-11, follow-up), read as the
    emailed memory reads a place: in its place, at the end of its title and after
    "bei" (_named_places, _near_towns). A part that says how the work is done or that
    no town is stated counts only for the place in it (_places_named: "Munich office"
    -> München, "on-site" -> none). Empty when the row names no town."""
    loc = str(j.get("location") or "")
    return _places_named(_named_places(str(j.get("title") or ""), loc) | _near_towns(loc))


def _hand_same_site(earlier: frozenset, here: frozenset) -> bool:
    """True when an earlier row of the same hand key stands for this one: one of
    the two names no town, or they share one, as _site_verdict decides for the
    emailed memory (2026-12-11, follow-up). Rows that name different towns are
    two roles: the same title of one employer in Köln and in Bonn."""
    return not earlier or not here or bool(earlier & here)


def _by_hand_now():
    """The one clock of the memory (2026-12-11, follow-up): UTC, for the day a role
    is listed and for the days that count. The reader took the local day and the
    writer the UTC one, so on a machine in Germany between midnight and 01:00 the
    two disagreed about a listing at the edge of the window."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def _by_hand_listed() -> dict:
    """The roles listed by hand in the last _BY_HAND_LISTED_DAYS days (UTC days),
    read beside the emailed memory (node_filter): {"keys": {hand key: [(towns,
    day)]}, "urls": {link hash: day}}, every listing of a key with the towns of
    its row (2026-12-11, follow-up) and the first day each link was listed. A line
    written before the follow-up names no town and holds the key of the employer's
    first words: it counts under that key and under the key its saved title and
    employer give now, wherever the new row is. Since 2026-12-17 a line also holds the
    keys by the employer's acronyms and the link's second hash (_hand_keys,
    _hand_links). A file that cannot be read gives
    none and the run says so: a role may then be listed by hand again, which costs
    less than a run that stops."""
    from datetime import timedelta
    out: dict = {"keys": {}, "urls": {}}
    try:
        raw = storage.read_text(str(_by_hand_listed_file()))
    except Exception as e:
        print(f"[By hand] {_BY_HAND_LISTED_FILE} could not be read ({type(e).__name__}): a role listed by hand "
              "before may be listed again in this run")
        return out
    oldest = (_by_hand_now().date() - timedelta(days=_BY_HAND_LISTED_DAYS)).isoformat()
    roles = 0
    for line in (raw or "").splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        day = str(rec.get("listed_at") or "")[:10]
        if day < oldest:
            continue
        urls = [u for u in (rec.get("url_hash"), rec.get("link_hash")) if isinstance(u, str) and u]
        places, title, company = rec.get("places"), rec.get("title"), rec.get("company")
        keys = [rec.get("hand_key")] + _str_list(rec.get("acronym_keys"))
        if not isinstance(places, list) and isinstance(title, str) and isinstance(company, str):
            keys.append(_hand_key({"title": title, "company": company}))       # a line without towns
        keys = {k for k in keys if isinstance(k, str) and k}
        towns = frozenset(p for p in places if isinstance(p, str) and p) if isinstance(places, list) else frozenset()
        for key in keys:
            out["keys"].setdefault(key, []).append((towns, day))
        for url in urls:
            out["urls"].setdefault(url, day)
        roles += bool(keys or urls)
    if roles:
        print(f"[By hand] {roles} roles listed by hand in the last {_BY_HAND_LISTED_DAYS} days are not listed by "
              "hand again (the same title of the employer in another town is)")
    return out


def _by_hand_once(by_hand: list[dict], listed: dict) -> list[dict]:
    """The list to check by hand in its order (node_filter, 2026-12-11): the rows
    that waited for this email first, then the rows whose ad text could not be
    fetched, then the rest. A role listed by hand in an earlier email (`listed`,
    _by_hand_listed) is left out, and so is a second row of a role in this email:
    the same link, or the same hand key where the towns overlap or one of the rows
    names none (since 2026-12-11, follow-up: another town is another role,
    _hand_same_site). The first row is kept, so a row that waited wins. Each row
    left out gets an audit row and is marked seen like any row the run is done
    with: its role was listed."""
    ordered = ([j for j in by_hand if j.get("_hand_held")]
               + [j for j in by_hand if not j.get("_hand_held") and j.get("_text_note")]
               + [j for j in by_hand if not j.get("_hand_held") and not j.get("_text_note")])
    keys, urls = listed.get("keys") or {}, listed.get("urls") or {}
    out, have_keys, have_urls = [], {}, {}
    before = again = 0
    for j in ordered:
        own, links, here = _hand_keys(j), _hand_links(j), _hand_places(j)
        day = _hand_known(keys, own, here) or next((urls[u] for u in links if u in urls), "")
        if day:
            _RUN_AUDIT.append(_audit_row(j, "filter", filter="By-hand memory", why=f"listed by hand on {day}"))
            before += 1
            continue
        first = _hand_known(have_keys, own, here) or next((have_urls[u] for u in links if u in have_urls), None)
        if first:
            _RUN_AUDIT.append(_audit_row(j, "filter", filter="By-hand memory",
                                         why=f"the same role is listed in this email: "
                                             f"{str(first.get('title') or '')[:80]}"))
            again += 1
            continue
        for key in own:
            have_keys.setdefault(key, []).append((here, j))
        have_urls.update((u, j) for u in links)
        out.append(j)
    if before:
        print(f"[By hand] {before} roles were listed by hand in an earlier email: not listed again")
    if again:
        print(f"[By hand] {again} rows are a second row of a role in this list: the role is listed once")
    return out


def _by_hand_listed_save(rows: list[dict]) -> None:
    """Remember the roles a delivered email listed by hand (node_persist,
    2026-12-11): hand keys, link hashes, the towns of the row (since the follow-up of
    2026-12-11, _hand_places), title, company, host, the row's note and when (UTC,
    _by_hand_now). The file keeps the last _BY_HAND_LISTED_DAYS days. One that
    cannot be read is not written over: the roles of this email are then not
    remembered, and the log says so."""
    rows = [j for j in rows or [] if isinstance(j, dict)]
    if not rows:
        return
    import urllib.parse
    from datetime import timedelta
    now = _by_hand_now()
    path = str(_by_hand_listed_file())
    try:
        raw = storage.read_text(path) or ""
    except Exception as e:
        print(f"  [By hand] {_BY_HAND_LISTED_FILE} could not be read ({type(e).__name__}): the {len(rows)} roles "
              "of this email are not remembered")
        return
    oldest = (now.date() - timedelta(days=_BY_HAND_LISTED_DAYS)).isoformat()      # as _by_hand_listed reads it
    kept = []
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict) and str(rec.get("listed_at") or "")[:10] >= oldest:
            kept.append(line.strip())
    stamp = now.isoformat(timespec="seconds")
    new = [json.dumps({"hand_key": _hand_key(j), "acronym_keys": _hand_keys(j)[1:], "url_hash": _url_hash(j),
                       "link_hash": (_hand_links(j) or [""])[-1], "places": sorted(_hand_places(j)),
                       "title": str(j.get("title") or "")[:160], "company": str(j.get("company") or "")[:80],
                       "host": urllib.parse.urlsplit(str(j.get("url") or "")).netloc.lower(),
                       "note": str(j.get("_text_note") or j.get("_hand_note") or "")[:200],
                       "listed_at": stamp}, ensure_ascii=False) for j in rows]
    try:
        storage.write_text(path, "\n".join(kept + new) + "\n")
    except Exception as e:
        print(f"  [By hand] could not save {_BY_HAND_LISTED_FILE} ({type(e).__name__}): the {len(rows)} roles of "
              "this email are not remembered")
        return
    print(f"  [By hand] {len(new)} roles listed in this email remembered in {_BY_HAND_LISTED_FILE}: not listed by "
          f"hand again for {_BY_HAND_LISTED_DAYS} days")


# -- Tech-relevance gate (free) -----------------------------------------------
# Measured 2026-09-04: of 252 jobs sent to Claude, 20 reached the digest and
# 20 of 24 batches averaged under 30 points. The sector-sweep sources are
# broad by design (GIZ, LVR, WDR, Lufthansa, service.bund.de) and their
# student ads are mostly legal clerkships, nursing, social work and marketing
# - every one of which passed the employment-form filter and then cost money
# to be scored near zero. This gate asks the one question the scorer was
# answering at ~$0.0006 a time: is there ANY tech content here at all?
#
# The vocabulary is built from the candidate's private scoring profiles and the
# skill radar: his stack, the four target tracks, and their German forms. It
# is deliberately a positive gate only - off-target roles that mention a
# tech term still go to the scorer, whose off-target cap handles them.
#
# Case-sensitive tokens are matched on the RAW text because "it" is one of the
# most common English words; "IT" as a capitalised token is unambiguous.
_TECH_TOKENS_CASED = re.compile(
    r"\b(IT|KI|AI|ML|BI|NLP|SQL|ETL|API|CRM|ERP|SAP|ROS|AWS|GCP|RPA|IoT|LLM|GenAI|"
    r"DevOps|MLOps|M365)\b"
)
_TECH_TERMS_LOWER = re.compile(
    # tracks / role words
    r"data\b|daten|analytic|analys|statisti|machine learning|maschinelle[sn]? lernen"
    r"|deep learning|artificial intelligence|k[üu]nstliche intelligenz|neural|"
    r"transformer|computer vision|bildverarbeitung|nlp\b|sprachverarbeitung"
    r"|recommender|a/b[- ]test|experiment|hypothes|regression|classification"
    r"|klassifikation|quantitat|mathemat|algorithm|simulation|model+ing|modellier"
    # software / engineering
    r"|software|programm(ier|ing)|develop(er|ment)|entwickl|engineer|informatik"
    r"|computer science|backend|frontend|full[- ]?stack|web ?dev|app ?dev|python"
    r"|java\b|typescript|javascript|react|node\.?js|fastapi|rest api|microservice"
    r"|docker|kubernetes|container|linux|cloud|azure|devops|ci/cd|github|gitlab"
    r"|automatisierung|automation|robotic|robotik|process mining|digitalisierung"
    r"|cyber ?security|it-sicherheit|informationssicherheit|network|netzwerk"
    # data platform / BI
    r"|pipeline|airflow|dbt\b|spark|databricks|snowflake|tableau|power ?bi|looker"
    r"|dashboard|business intelligence|reporting|datenbank|database|data ?warehouse"
    r"|power platform|microsoft 365|sharepoint|salesforce|erp\b|platform|plattform|\bsystem(?!gastro)"
    # LLM / GenAI
    r"|llm|large language|genai|generative|prompt|rag\b|chatbot|conversational"
    r"|hugging ?face|pytorch|tensorflow|scikit|xgboost|pandas|numpy|jupyter",
    re.IGNORECASE,
)


def _is_tech_relevant(j: dict) -> bool:
    title = j.get("title") or ""
    desc = (j.get("description") or "")[:2500]
    raw = f"{title}\n{desc}"
    if _TECH_TOKENS_CASED.search(raw):
        return True
    return bool(_TECH_TERMS_LOWER.search(raw.lower()))


# -- The open index lists every internship in Germany (2026-12-27) ---------------------
# A student or internship ad has no check for tech work in its title here: the boards
# read until now bring few others, and the scorer judges those. The open index
# (open_index.py) brings care, restaurant and sales internships from all of Germany:
# 506 of the 896 ads of its week to 27 December that passed every filter. So a row that
# only it or the student board holds must name tech work in its title, be marked as a
# tech job there, or name one of these tools or methods in its text.
_OPEN_INDEX_SOURCES = frozenset({"FreeHire", "WorkingStudentJobs", "EntryJobsDACH"})


def _whole_lists() -> frozenset:
    """The sources that hand over whole lists of student and beginner ads, whatever the
    work: the ones above, and since they are read that way Indeed, the Bundesagentur and Adzuna."""
    try:
        import ba_lists
        import indeed_lists
        import scrapers as _scrapers
        return (_OPEN_INDEX_SOURCES | ({"indeed"} if indeed_lists.switched_on() else set())
                | ({"Arbeitsagentur"} if ba_lists.switched_on() else set())
                | ({"Adzuna"} if _scrapers.adzuna_lists_on() else set()))
    except Exception:
        return _OPEN_INDEX_SOURCES


_RE_DATA_TOOLS = re.compile(
    r"\bpython\b|\bsql\b|machine[\s-]+learning|maschinelle\w*\s+lernen|data\s+science|power\s?bi\b|\btableau\b",
    re.IGNORECASE,
)
# For the big boards that are read as whole lists: their keyword searches of before found an
# ad by any word of its text, so a "Werkstudent (m/w/d)" whose text names Java or a dashboard
# still goes to the scorer. 26 more ads in the first week of Indeed and the Bundesagentur, 109
# instead of 83; without any check 313.
_RE_TECH_TOOLS = re.compile(
    _RE_DATA_TOOLS.pattern + r"|power\s?(?:platform|automate|apps|query)\b|\bjava(?:script)?\b|\btypescript\b"
    r"|\breact\b|\bangular\b|\bnode\.?js\b|\bc\+\+|\bc#|(?<![\w.])\.net\b|\bphp\b|\bkotlin\b|\bmatlab\b|\bvba\b"
    r"|\bdocker\b|\bkubernetes\b|\blinux\b|\bazure\b|\baws\b|\bgit(?:hub|lab)?\b|\bdatenbank\w*|\bdatabases?\b"
    r"|\bdashboards?\b|\bdatenanaly\w+|\bdata\s+analy\w+|\bcomputer\s+vision\b|\bmachine\s+vision\b|\bllms?\b"
    r"|\b(?:generative|k[üu]nstliche\w*|artificial)\s+(?:ai|ki|intelligen\w*)\b|\bprogrammier\w*|\bprogramming\b"
    r"|\binformatik\w*|\bcomputer\s+science\b|\bsoftwareentwickl\w*", re.IGNORECASE)
# Title words of tech work that the check of the LinkedIn cards does not know.
_RE_INDEX_TITLE = re.compile(r"\bweb\w*|digital|\bsap\b|\bcrm\b|\berp\b|robot|cyber|\binformati\w*", re.IGNORECASE)


def _index_row_is_tech(j: dict) -> bool:
    sources = set(j.get("_seen_on") or [j.get("source")])
    if not sources <= _whole_lists():
        return True
    tools = _RE_DATA_TOOLS if sources <= _OPEN_INDEX_SOURCES else _RE_TECH_TOOLS
    return bool(j.get("_tech") or _title_names_tech(j) or _RE_INDEX_TITLE.search(j.get("title") or "")
                or tools.search(j.get("description") or ""))


# Student-role requirement: Werkstudent-class roles AND internships.
# Still excluded: full-time posts, Ausbildung, and thesis positions
# (Abschlussarbeit / Masterarbeit), which are a different search.
_RE_STUDENT_ROLE = re.compile(
    r"werkstudent\w*|working\s+student|studentische\w*\s+(hilfskraft|mitarbeiter\w*)"
    r"|student\s+(assistant|employee|job)|studentenjob|hiwi\b"
    # Internships added on request (2026-08-16). German ads say Praktikum
    # / Praktikant; Pflichtpraktikum and Praxissemester are the university-
    # mandated variants a Master's student is a natural fit for. "intern"
    # needs the \b guard or it matches "international", "internal" and
    # "Internet", which appear in a large share of tech postings.
    r"|praktikum|praktikant\w*|praxissemester"
    r"|\binterns?\b|internship\w*",
    re.IGNORECASE,
)


# -- Employment form: read from the TITLE (2026-10-06) -----------------------
# _RE_STUDENT_ROLE used to be searched in the title AND the first 3,000
# characters of the ad. Full-time ads mention these words all the time:
# "experience through academic projects, internships" (Accenture, Junior
# Applied AI Engineer), "full-time or part-time" (Interval, Platform
# Engineer), levels "from working student to senior" (NEUPLANER, Software
# Engineer, all Level). Of 502 jobs emailed between 2026-08-16 and 10-06, the
# 33 whose title named no student, internship or part-time form were almost
# all full-time; the few genuine ones said "Student", "Students",
# "Studentische Hilfskräfte" or "50%" in the title, which the old pattern
# did not know. So the title decides, with that wider vocabulary; an ad whose
# title is silent qualifies only through an explicit statement of the form
# and only if it never says full-time.
_RE_FORM_TITLE_STUDENT = re.compile(
    r"werkstud\w*|wersktud\w*|working[\s-]+students?|\bstudents?\b|studentische\w*"
    r"|studentenjob\w*|studierende\w*|\bhiwi\b|\bshk\b|\bwhk\b|\bwhb\b|\bwhf\b"
    r"|hilfskr\w*|praktik\w*|praxissemester|\binterns?\b|internship\w*",
    re.IGNORECASE,
)
_RE_FORM_TITLE_PART = re.compile(
    r"teilzeit|part[\s-]?time|minijob|aushilfe|\b\d{1,2}\s?%"
    r"|\b(?:1\d|2[0-5])\s?(?:h|std\.?|stunden|hours)\b",
    re.IGNORECASE,
)
_RE_FORM_BODY_STUDENT = re.compile(
    r"\b(?:this is|this role is|the role is|the position is|we are looking for"
    r"|we're looking for|we are hiring|we're hiring|looking for|seeking"
    r"|join (?:us|our team) as|you will join (?:us )?as)\s+(?:an?\s+|our\s+)?"
    r"(?:working student|werkstudent\w*|student assistant|student employee"
    r"|intern\b|internship|praktikant\w*)"
    r"|\b(?:working student|werkstudent\w*|internship|praktikums?|student assistant)"
    r"\s*(?:position|role|job|contract|stelle|platz|vertrag)\b"
    r"|\bals\s+(?:werkstudent\w*|praktikant\w*|studentische\w*|hilfskraft)"
    r"|werkstudententätigkeit|werkstudentenstelle|werkstudentenjob|pflichtpraktikum"
    r"|praxissemester|\b(?:mandatory|compulsory|curricular)\s+internship"
    r"|\binternship\s+(?:of|for|lasting)\s+\d|\b\d{1,2}[- ]months?\s+internship",
    re.IGNORECASE,
)
_RE_FORM_BODY_PART = re.compile(
    r"\bin teilzeit\b|teilzeitstelle|teilzeitbasis|\bteilzeit\s*\("
    r"|\bpart[- ]time\s+(?:position|role|job|basis|contract|employment)"
    r"|\bon a part[- ]time basis|\b(?:this is|this role is|the position is)\s+(?:a\s+)?part[- ]time"
    r"|\b(?:1\d|2[0-5])\s*(?:hours|hrs|h|std\.?|stunden)\s*(?:per|/|a|pro|in der|die)\s*(?:week|woche)",
    re.IGNORECASE,
)
_RE_FULL_TIME = re.compile(
    r"\bfull[- ]?time\b|\bvollzeit\b|festanstellung|\bunbefristet\w*"
    r"|\bpermanent (?:position|contract|role|employment)"
    r"|\b(?:3[5-9]|40)\s*(?:hours|h|std\.?|stunden)\s*(?:per|/|pro|die)\s*(?:week|woche)",
    re.IGNORECASE,
)


def _is_student_role(j: dict) -> bool:
    """Student or internship role: said in the title, flagged by the source,
    or stated explicitly in an ad that never says full-time."""
    if _RE_FORM_TITLE_STUDENT.search(j.get("title") or "") or j.get("_student"):
        return True
    desc = (j.get("description") or "")[:4000]
    if _RE_FULL_TIME.search(f"{j.get('title') or ''} {desc}"):
        return False
    return bool(_RE_FORM_BODY_STUDENT.search(desc))


# Part-time (Teilzeit) regular employment, added 2026-09-03 on request: "add
# the part time jobs". A part-time IT role fits alongside Master's studies exactly as
# a Werkstudent contract does, and every sector has an IT department that
# posts them. Two deliberate differences from the student path:
#   1. A TECH gate. "Teilzeit" appears on thousands of retail, care and
#      admin ads in the belt; without a topical check the scorer would be
#      paid to reject them all. Student roles keep their gate-free path -
#      that volume is small and the scorer's off-target cap handles it.
#   2. Language: SAME exemption as student ads (decided 2026-09-03 after
#      measuring that 49 of 50 reachable part-time IT ads were German-
#      language, i.e. a strict rule would have made the addition
#      pointless). Only an explicit fluent-German demand drops them.
_RE_PART_TIME = re.compile(r"\bteilzeit\b|\bpart[\s-]?time\b", re.IGNORECASE)
_RE_PART_TIME_TECH = re.compile(
    r"data|daten|informatik|software|entwickl|develop|analyt|\bKI\b|\bAI\b"
    r"|machine learning|python|engineer|cloud|digital|\bIT\b|devops|database"
    r"|datenbank|statist|business intelligence|\bBI\b|automatisier|automation",
    re.IGNORECASE,
)


def _is_part_time_tech(j: dict) -> bool:
    """Part-time tech role: part-time said in the title or flagged by the
    source, or stated explicitly in an ad that never says full-time."""
    title = j.get("title") or ""
    desc = (j.get("description") or "")[:4000]
    if not _RE_PART_TIME_TECH.search(f"{title} {desc[:1500]}"):
        return False
    if _RE_FORM_TITLE_PART.search(title) or j.get("_part_time"):
        return True
    if _RE_FULL_TIME.search(f"{title} {desc}"):
        return False
    return bool(_RE_FORM_BODY_PART.search(desc))


# -- Employment form (2026-10-14: full-time roles are in) --------------------
# Owner: "we will add the full time jobs as well to our pool in nrw or remote
# germany or hybrid germany". The gate therefore accepts every regular form -
# student work, internship, part-time AND full-time - and keeps out only the
# kinds that are not a job for him: thesis, Ausbildung / dual study, PhD,
# professorships and freelance work. A title that ALSO says working student or
# internship ("Working Student AI / Bachelor's or Master's Thesis") stays in.
# The experience (>=2 years), senior-title and completed-Master's filters that
# follow were built for exactly this population and still apply, so the
# full-time roles that reach the scorer are entry-level and junior ones.
_RE_NOT_A_JOB_TITLE = re.compile(
    r"\bausbildung|auszubildende\w*|\bazubi\b|\bapprentice\w*|berufsausbildung"
    r"|\bdual(?:e[rsn]?)?\s+(?:studium|student\w*|studiengang|studierende\w*|study|degree|programm?e?)\b"
    r"|\bduales\b|\(\s*dual\s*\)|verbundstudium|studium\s+plus"
    r"|abschlussarbeit|masterarbeit|bachelorarbeit|diplomarbeit|studienarbeit|forschungsarbeit"
    r"|\b(?:master|bachelor|diplom)?thesis\b"
    r"|\bph\.?d\.?\b|doktorand\w*|doctoral|promotionsstelle|promotionsstudent\w*"
    r"|\bpromotion\s+(?:im|in|zum|zur)\b|postdoc\w*|post-doc\b"
    r"|professor\w*|\bprofessur\b|juniorprofessur|freelanc\w*|freiberuf\w*|werkvertrag"
    ,
    re.IGNORECASE,
)
# Pages that are not postings at all - pay guides, courses, degree programmes.
# They arrive through web search (Brave / DuckDuckGo) only, so the rule is
# applied to those sources only: "Part-time Python Developer, Online Courses
# Platform" from an ATS is a real job.
_RE_NOT_A_POSTING_TITLE = re.compile(
    r"\bgehalt\b|\bsalary\b|\bsalaries\b|\bcourses?\b|\bkurs\b|\bbootcamp\b|\bscholarship\b"
    r"|\bstipendium\b|summer\s+school|\bstudiengang\b|degree[\s-]+program\w*|gehaltsrechner",
    re.IGNORECASE,
)
_RE_INTERNSHIP_TITLE = re.compile(r"praktik|praxissemester|\binterns?\b|internship", re.IGNORECASE)
_RE_INTERNSHIP_WORD = re.compile(r"\bintern(?:s|ship)?\b|praktik|praxissemester", re.IGNORECASE)

# For a regular full-time role the TITLE must name tech work. Student and
# part-time rows keep the broader gate below (their volume is small and the
# scorer's off-target cap handles them); full-time ads are thousands a day
# across the ATS feeds and every one costs a scoring call. No bare "IT" and no
# bare "analyst": those let IT-helpdesk, finance and HR titles through.
_RE_FULLTIME_TECH_TITLE = re.compile(
    r"\bdata\b|\bdaten\w*|machine[\s-]+learning|deep[\s-]+learning|maschinell\w*"
    r"|\bml\b|\bai\b|\bki\b|artificial\s+intelligence|k(?:ü|ue)nstliche\s+intelligenz"
    r"|\bllm\b|\bgenai\b|\bnlp\b|computer\s+vision|bildverarbeitung"
    r"|speech\s+(?:recogni|synth|process)\w*|perception\s+engineer|reinforcement|federated"
    r"|foundation[\s-]+model|prompt[\s-]+engineer\w*|agentic|agent\s+engineer|recommender"
    r"|ranking\s+engineer|knowledge[\s-]+graph|algorithm\w*|applied\s+research\w*"
    r"|analytic\w*|(?:product|insights?|reporting|quantitative|pricing)\s+analyst\w*"
    r"|\bbi\b|business\s+intelligence|scientist\w*"
    r"|python|software|developer\w*|programmer\w*|entwickl\w*|programmier\w*|back-?end|front-?end|full[\s-]?stack"
    r"|\bjava\b|\bios\b|android|typescript|javascript|golang|kotlin|\.net\b|c\+\+"
    r"|devops|mlops|\bsdet\b|site\s+reliability|\bsre\b|\bcloud\b|informatik\w*|informatics"
    r"|automati\w*|robotic\w*|robotik|digitali\w*|\bquant(?:itative)?\b|statistic\w*|statistik\w*"
    r"|research\s+(?:engineer|scientist)|platform\s+engineer|\bapi\b|\bsql\b"
    # 2026-11-17, from a review of dropped ads: tech titles in words the list
    # did not know ("Forward Deployed Engineer", "LLMOps Engineer", "GIS &
    # Database Engineer", "Business-Intelligence Consultant", "Business Analyst
    # Energiedatenmanagement", "Robot Learning Engineer", "Junior Technology
    # Analyst", "Trainee Informationstechnologie ... Azure"). Each is narrow on
    # purpose: "Stammdatenpflege", "Database Marketing Manager", "Robot
    # Operator" and "Field Ops Engineer" are not tech work.
    r"|forward[\s-]+deployed|\b(?:llm|ai|data|devsec|cloud)ops\b"
    r"|database\s+(?:engineer|developer|administrator|architect)\w*|datenbank(?:entwickl|administrat|architekt)\w*"
    r"|business[\s-]+intelligence|informationstechnolog\w*|\bazure\b|\baws\b|robot\s+learning"
    r"|technology\s+analyst\w*",
    re.IGNORECASE,
)
# "IT" alone is no tech work ("IT Sales", "IT Helpdesk", "Junior IT
# Administrator"), but a trainee or graduate programme built on it is how
# employers name their entry into IT ("Trainee IT - International Graduate
# Program", "Trainee - Central IT"). Case-sensitive: the English word "it" is
# not the department.
_RE_IT_WORD = re.compile(r"\bIT\b")
_RE_TRAINEE_PROGRAMME = re.compile(r"\btrainee\w*|\bgraduate\s+program\w*|\babsolventenprogramm\w*", re.IGNORECASE)
# "(Junior / Mid-Level)": the title itself opens the role to juniors.
_RE_JUNIOR_WORD = re.compile(r"\b(?:junior|jr\.?)\b", re.IGNORECASE)
# A German compound with "daten" inside ("Energiedatenmanagement") names data
# work only next to an analyst or engineer word: "Business Analyst
# Energiedatenmanagement" yes, "Stammdatenmanagement Specialist" and
# "Kundendatenanalyse Sachbearbeiter" no.
_RE_DATA_COMPOUND = re.compile(
    r"\w+daten(?:management|analyse|analytik|verarbeitung|modell|plattform|architekt)\w*", re.IGNORECASE)
_RE_ANALYST_OR_ENGINEER = re.compile(
    r"analyst\w*|analytiker\w*|engineer\w*|ingenieur\w*|scientist\w*|entwickler\w*|developer\w*", re.IGNORECASE)
# ...but a hook word inside a clearly non-tech title ("Software Sales Executive",
# "Data Entry Clerk", "Datenschutzbeauftragter") does not make it tech work,
# unless the title ALSO names real data/ML/software work ("Sales Data Analyst").
_RE_FULLTIME_NON_TECH_TITLE = re.compile(
    r"\bsales\b|vertrieb\w*|account\s+(?:manager|executive|director)|recruit\w*|\bcontroller\b"
    r"|\bauditor\b|surveyor|data\s+entry|datenerfass\w*|data[\s-]+protection|datenschutz\w*"
    r"|data\s+cent(?:er|re)|\bsupport\b|lehrer\w*|\bteacher\b"
    r"|annotat\w*|\blabel(?:er|ler)s?\b|\braters?\b|data\s+collect\w*|transcri\w*"
    r"|automatisierungstechnik\w*|mechatronik\w*|data[\s-]+privacy",
    re.IGNORECASE,
)
# A full-time ad is wanted at entry or junior level; these title markers say
# the level is higher ("Data Scientist II", "Mid-level", "Teamleiter ...").
_RE_MIDLEVEL_TITLE = re.compile(
    r"mid[\s-]?level|\bintermediate\b|\bmedior\b|\bexperienced\b|\berfahren\w*|\bsnr\b"
    r"|\b(?:engineer|developer|scientist|analyst|entwickler\w*)\s*(?:ii|iii|iv|[2-5])\b"
    r"|\blevel\s*[2-9]\b|\bl[3-9]\b|teamleiter\w*|projektleiter\w*|abteilungsleiter\w*|\(\s*professional\s*\)",
    re.IGNORECASE,
)
_RE_FULLTIME_STRONG_TECH_TITLE = re.compile(
    r"machine[\s-]+learning|deep[\s-]+learning|\bml\b|\bai\b|\bki\b|data\s+(?:scien|engineer|analy)\w*"
    r"|python|\bnlp\b|\bllm\b|genai|software\s+(?:engineer|developer)|\bdeveloper\b"
    # "Softwareentwickler IPS / Integrated Product Support": the German word
    # for software developer outweighs the hook word "support" as the English
    # one does.
    r"|software\s*entwickl\w*",
    re.IGNORECASE,
)

# Web search (Brave / DuckDuckGo) returns pay guides, course pages and blog posts
# next to real postings. Student rows were screened by the student gate; a
# full-time row from those sources must at least have a job-posting URL.
# 2026-12-04: the web search through the Claude API (web_search.py) as well.
_WEB_SEARCH_SOURCES = ("BraveSearch", "WebSearch", "ClaudeWebSearch")
_RE_JOB_URL_PATH = re.compile(
    r"/(?:jobs?|job-details?|jobdetail\w*|stellen\w*|karriere\w*|careers?|vacanc\w*|vacatures?"
    r"|positions?|openings?|apply|offers?)(?:[/_.?#-]|$)",
    re.IGNORECASE,
)
_RE_JOB_URL_HOST = re.compile(r"(?:^|\.)(?:jobs?|karriere|careers?|stellen)\.", re.IGNORECASE)


def _looks_like_posting_url(j: dict) -> bool:
    if j.get("source") not in _WEB_SEARCH_SOURCES:
        return True
    from urllib.parse import urlparse
    u = urlparse(j.get("url") or "")
    return bool(_RE_JOB_URL_PATH.search(u.path or "") or _RE_JOB_URL_HOST.search(u.netloc or ""))


# -- Web-search rows that are not one job ad (2026-12-01) ---------------------
# The Arbeitsagentur's own search page "Jobs in Teilzeit in Herten, Westfalen |
# Jobsuche der BA" was scored 78 and emailed as a job on 30 Nov; the score came
# from the first ad listed on it. Three rules let it through: the link test
# above (_looks_like_posting_url) runs for full-time rows only, and the title
# said "Teilzeit"; _RE_NOT_A_POSTING_TITLE knows pay guides and courses, not
# lists; and the scraper's _WEB_LISTING_TITLE_RE wants a number before "Jobs".
# These rules read the title and the link of web-search rows of every form.
# Tried on the 7,248 titles and links of 24 Nov to 1 Dec, they matched 61 of
# the 197 web-search rows (search pages, lists and articles about jobs, not
# one single ad) and none of the 7,051 rows from the other sources. A title
# with a gender marker ("(m/w/d)") names one role for applicants, so only the
# link rule applies to it. Two marks that look tempting are not used: "|
# Jobsuche der BA" also ends the titles of the Arbeitsagentur's single ads
# ("Working Student - Data & AI (all genders) | Jobsuche der BA",
# /jobsuche/jobdetail/...), and a search word in the link path also serves
# single ads ("/jobs/search?gh_jid=", "db.jobs/de-de/Suche/<title>-<id>").
_RE_WEB_LIST_TITLE = re.compile(
    # A plural job word and a preposition open the title: "Jobs in Teilzeit in
    # Herten", "Jobs für KI in Vollzeit", "Stellenangebote für Werkstudenten".
    r"^\W*(?:(?:alle|aktuelle|neue|offene|freie|top)\s+)?"
    r"(?:\w*jobs|stellen|stellenangebote|stellenanzeigen|jobangebote|vacancies|internships|praktika"
    r"|job\s+openings|open\s+positions|current\s+openings)"
    r"\s+(?:in|im|f(?:ü|ue)r|for|bei|at|near|mit|ohne|von|zum|zur|der|des)\b"
    # German plural compounds name a list wherever they stand ("Minijobs
    # Bielefeld"), but not as the name of a site ("Minijobs.de").
    r"|\b(?:mini|neben|ferien|studenten|werkstudenten|teilzeit|aushilfs)jobs\b(?!\.\w)"
    # A plural job word after another word, then a place or a group: "Werkstudent
    # Jobs in München", "Remote Jobs for Students", "Careers & Jobs in Germany".
    r"|(?<=[\w):&])\s+(?:\w*jobs|stellenangebote|stellenanzeigen|jobangebote)"
    r"(?:\s+(?:&|und|and)\s+[\w-]+)?\s+(?:in|im|near|f(?:ü|ue)r|for|with|mit|ohne)\s"
    # A count of jobs or results: "127 Werkstudent Jobs", "50 Open Positions",
    # "1.234 Jobs gefunden", "57 Stellenangebote". Under ten Stellen can be one
    # ad for several people ("Data Engineer (2 Stellen)"), and a year is no
    # count ("ab März 2026 - Stellenausschreibung").
    r"|\b\d{1,3}(?:[.,]\d{3})*\+?\s+(?:[\w-]+\s+){0,3}jobs\b"
    r"|\b\d{2,3}(?:[.,]\d{3})*\+?\s+(?:[\w-]+\s+){0,2}"
    r"(?:stellen|stellenangebote|stellenanzeigen|positions|vacancies|openings|adverts|roles|results"
    r"|ergebnisse|treffer|jobangebote)\b"
    r"|\b(?:jobs|stellen|stellenangebote|results?|ergebnisse|treffer|positions|vacancies)\s+(?:found|gefunden)\b"
    # "Jobs" before a bracket or as the end of a site's title: "Remote
    # Reinforcement Learning Jobs (RL, RLHF)", "Umwelt, Politik | Jobs", "Kultur
    # Jobs - academics". Not ".jobs" or "eJobs": those are names of sites.
    r"|(?<![.\w])jobs\s*\(|\|\s*jobs\s*$|(?<![.\w])jobs\s+[-–—]\s+\w+\s*$",
    re.IGNORECASE,
)
# A link with the fields of a search ("?was=Data+Science&wo=Köln", "?q=...")
# on a list address ("/jobsuche/suche", "/jobs", "/") is a search page. A
# posting id in the query ("?gh_jid=", "?jobId=") or a longer path is not:
# a single ad can carry the search it was found with.
_RE_WEB_SEARCH_FIELD = re.compile(
    r"(?:^|&)(?:q|s|query|keywords?|search|searchterm|search_term|suchbegriff|was|wo|what|where|kw"
    r"|suchbereich|arbeitszeit|umkreis|radius)=", re.IGNORECASE)
_RE_WEB_LIST_PATH = re.compile(
    r"^/?(?:[a-z]{2}(?:[-_][a-z]{2})?/)?"
    r"(?:(?:jobs?|stellen|stellenangebote|stellenanzeigen|stellenmarkt|stellenboerse|stellensuche|karriere"
    r"|careers?|jobboerse|jobsearch|job-search|search-jobs|vacancies|openings|positions|search|suche"
    r"|jobsuche)/?){0,2}$", re.IGNORECASE)
_RE_POSTING_ID_FIELD = re.compile(
    r"(?:^|&)(?:gh_jid|jid|job_?id|id|job|ref|refnr|req\w*|posting\w*|vacancy\w*|stelle\w*|anzeige\w*"
    r"|ad_?id)=", re.IGNORECASE)


def _web_search_link(url: str) -> bool:
    from urllib.parse import urlsplit
    u = urlsplit(url or "")
    query = u.query or ""
    return bool(_RE_WEB_SEARCH_FIELD.search(query) and _RE_WEB_LIST_PATH.match(u.path or "")
                and not _RE_POSTING_ID_FIELD.search(query))


# A JobLeads page names the city in its title ("... | Stuttgart | JobLeads.com")
# and in no text a program gets (2026-12-01): the scraper found no place for
# the Stuttgart internship, and for "Werkstudent Gesundheitsmanagement (m/w/d)
# | Düsseldorf | JobLeads.com" it took Bonn from the teaser of another job. The
# city of the title is the row's place, so the location rules can judge it:
# "Business Intelligence Analyst | Sankt Gallen | JobLeads.com", a job in
# Switzerland that was scored 68 and emailed on 1 Dec, now stops at the
# focus-area rule.
_RE_JOBLEADS_TITLE_CITY = re.compile(r"\|\s*([^|]{2,60}?)\s*\|\s*jobleads(?:\.com)?\s*$", re.IGNORECASE)


def _jobleads_place(j: dict) -> None:
    from urllib.parse import urlsplit
    host = (urlsplit(j.get("url") or "").hostname or "").lower()
    if host == "jobleads.com" or host.endswith(".jobleads.com"):
        m = _RE_JOBLEADS_TITLE_CITY.search(j.get("title") or "")
        if m:
            j["location"] = m.group(1).strip()


def _web_page_filter_on() -> bool:
    """JOBHUNTER_WEB_PAGE_FILTER=off switches the step below off."""
    return os.environ.get("JOBHUNTER_WEB_PAGE_FILTER", "on").strip().lower() != "off"


def _web_row_is_one_ad(j: dict) -> bool:
    """Web-search page filter: False for a web-search row whose title or link
    shows a search page or a list of jobs; what it found goes to the audit
    line. A JobLeads row that passes takes the city of its title as place."""
    if j.get("source") not in _WEB_SEARCH_SOURCES or not _web_page_filter_on():
        return True
    title = j.get("title") or ""
    m = None if _RE_GENDER_MARKER.search(title) else _RE_WEB_LIST_TITLE.search(title)
    if m:
        j["_drop_note"] = f"search or list page, not one ad (title: {m.group(0).strip()})"
        return False
    if _web_search_link(j.get("url") or ""):
        j["_drop_note"] = "search or list page, not one ad (the link is a search)"
        return False
    _jobleads_place(j)
    return True


# A web-search row whose page gave little more than the search snippet
# (2026-12-01). The scraper keeps the longer of page text and snippet, so a
# page it could not read leaves the snippet, 250 to 360 characters, and a
# score on it rests on the title. From 24 Nov to 1 Dec eight such rows were
# scored: three from JobLeads, whose pages show the ad to members only, at 79
# (the Stuttgart internship, emailed on 26 Nov), 68 (Sankt Gallen, emailed)
# and 0, and five others at 40, 15, 8, 5 and 0. Every page that gave the ad
# itself had 2,400 characters or more. A score on a snippet means nothing,
# but the job behind it can be real and wanted (the Stuttgart internship came
# through no other source), so such a row is not dropped: it takes every
# check as before, on its title and snippet, and when it passes them all it
# goes to the list to check by hand (title, place and link, no score) instead
# of to the scorer. The pipeline's body fetch has run by then; it fetches
# rows under 25 words, and the page of a longer snippet is not asked again:
# the scraper asked for it minutes before and got a paywall, a cookie notice
# or a page built by script, which a second request in the same run would
# most likely get again. JOBHUNTER_WEB_MIN_CHARS sets the limit, 0 sends
# such rows to the scorer again.
_WEB_MIN_CHARS = 500


def _web_min_chars() -> int:
    raw = os.environ.get("JOBHUNTER_WEB_MIN_CHARS", "").strip()
    try:
        return max(0, int(raw)) if raw else _WEB_MIN_CHARS
    except ValueError:
        return _WEB_MIN_CHARS


def _web_text_too_short(j: dict) -> bool:
    limit = _web_min_chars()
    return (limit > 0 and j.get("source") in _WEB_SEARCH_SOURCES
            and len((j.get("description") or "").strip()) < limit)


# A web-search or Brave row whose page is not the ad (2026-12-11, follow-up). The
# page check (ad_page.verdict) gives it no ad text: its page is a list of jobs, a
# menu or home page, another job's page or too little text, or (web search) it was
# not read in the run's time. Such a row was marked as known by title only
# (_by_hand) where it was made, so it skipped every filter that reads the text: a
# German snippet demanding "verhandlungssichere Deutschkenntnisse", a Senior Data
# Engineer and a row demanding five years would all have been listed by hand (in
# nine runs of 30 November to 4 December the English filter dropped 44 Brave rows
# and the experience filter 5, against 19 scored). Now the row carries the reason
# (_page_not_ad) and its note (_hand_note) and takes every check on its snippet or
# summary, with three differences: no step asks its page again
# (_fill_missing_bodies_inner leaves it out, so no later run retries it either);
# the place checks also read the text its page gave (_page_text, _with_page_text);
# and the English filter keeps a snippet too short to judge but drops one that
# demands German above the candidate's level, as these rows never meet the
# scorer's German check (_page_not_ad_english). The rows that pass every check go
# to the list to check by hand below, after all of them, whatever the length of
# their text, as short web-search rows did on 10 December: a summary is never
# scored as the ad. JOBHUNTER_WEB_AD_CHECK=off switches the page check off; no row
# has the mark then.
def _page_check_on() -> bool:
    import ad_page
    return ad_page.check_on()


def _page_not_ad(j: dict) -> bool:
    """A web-search or Brave row whose page is not the ad (see above)."""
    return bool(j.get("_page_not_ad")) and _page_check_on()


# What the web search must have said for a row to be worth a look by hand (2026-12-28).
# No ad text was read of these rows, and of the 34 entries listed from 18 to 27 December
# 14 were news, lists of jobs, a program's page or jobs abroad. The title must name a job,
# and the title, the place, the snippet or the address must show that it is in Germany or
# remote without a country.
# JOBHUNTER_HAND_CHECK=off lists them all.
_RE_HAND_JOB = re.compile(
    r"werkstud|student|praktik|\bintern(?:ship)?s?\b|trainee|junior|hilfskraft|\bhiwi\b|aushilfe|mitarbeit|engineer"
    r"|analyst|scientist|developer|entwickl|programmier|informatiker|administrator|consultant|berater|manager"
    r"|spe[cz]ialist|researcher|referent|controller|architect|architekt|koordinator|coordinator|support",
    re.IGNORECASE)
_RE_HAND_ARTICLE = re.compile(
    r"^\W*github\b|\?|\b(?:what|why|how|warum|wieso|lohnt)\b|(?<![.\w])jobs\s+(?:worldwide|weltweit|[—–]\s)",
    re.IGNORECASE)
_RE_HAND_GERMANY = re.compile(
    r"german|deutsch|\bgmbh\b|\bmbh\b|\be\.\s?v\.|werkstud|praktik|hilfskraft|studentische|mitarbeit|\ball genders?\b",
    re.IGNORECASE)
_RE_HAND_ABROAD = re.compile(r"\b[Uu]nited [Ss]tates\b|\bu\.?s\.?a\b|\bnyc\b|,\s?(?:CA|NY|TX|WA|MA|IL|FL|NJ|VA|GA|NC|CO|AZ)\b")


def _not_worth_a_look(j: dict) -> str:
    """Why a web-search row without its ad text is not listed by hand; "" when it is."""
    if os.environ.get("JOBHUNTER_HAND_CHECK", "on").strip().lower() == "off":
        return ""
    import urllib.parse
    from filters import FOREIGN_CITIES, FOREIGN_COUNTRIES, is_german_location
    title = str(j.get("title") or "")
    marked = bool(_RE_GENDER_MARKER.search(title))       # "(m/w/d)": an ad, whatever else the title says
    if not marked and (_RE_HAND_ARTICLE.search(title) or not _RE_HAND_JOB.search(title)):
        return "its title names no job"
    _, towns = _place_lists()

    def names_a_town(text: str) -> bool:
        folded = f" {' '.join(re.findall(r'[a-z]+', _fold_place(text)))} "
        return any(f" {t} " in folded for t in towns if len(t) > 3)

    words = f" {' '.join(re.findall(r'[a-z]+', _fold_place(title)))} "
    german_town = names_a_town(title) or is_german_location(str(j.get("location") or ""))
    abroad = (_RE_HAND_ABROAD.search(title)
              or any(f" {_fold_place(c)} " in words for c in tuple(FOREIGN_COUNTRIES) + tuple(FOREIGN_CITIES) if len(c) > 3))
    if abroad and not german_town and not re.search(r"german|deutschland", title, re.IGNORECASE):
        return "its title names a place outside Germany"
    host = (urllib.parse.urlsplit(str(j.get("url") or "")).hostname or "").lower()
    said = f"{title} {j.get('description') or ''}"
    if (german_town or marked or host.endswith(".de") or _RE_HAND_GERMANY.search(said) or names_a_town(said)
            # remote work without a country may be open to Germany
            or (re.search(r"\bremote\b", said, re.IGNORECASE) and not _RE_HAND_ABROAD.search(said))):
        return ""
    return "nothing says that it is in Germany"


def _web_rows_by_hand(jobs: list[dict], by_hand: list[dict]) -> tuple[list[dict], list[dict]]:
    """Move the web-search rows with too little text to judge from `jobs` to
    the end of `by_hand`, and since 2026-12-11 every web-search or Brave row
    whose page is not the ad (_page_not_ad, see above), whatever the length of
    its text. Returns (jobs, by_hand)."""
    not_ad = [j for j in jobs if _page_not_ad(j)]
    short = [j for j in jobs if not _page_not_ad(j) and _web_text_too_short(j)]
    if not not_ad and not short:
        return jobs, by_hand
    if not_ad:
        from collections import Counter
        whys = Counter(str(j.get("_page_not_ad")) for j in not_ad)
        print(f"[By hand] {len(not_ad)} web-search or Brave rows whose page is not the ad passed every check on "
              "their snippet: listed by title with the reason, not scored ("
              + ", ".join(f"{n} {why}" for why, n in whys.most_common()) + ")")
        for j in not_ad[:5]:
            print(f"  - {j.get('title', '')[:90]} @ {j.get('company', '')} ({j.get('_page_not_ad')})")
    if short:
        print(f"[By hand] {len(short)} web-search rows have under {_web_min_chars()} characters of text: "
              "listed by title, not scored")
        for j in short[:5]:
            print(f"  - {j.get('title', '')[:90]} ({len((j.get('description') or '').strip())} characters)")
    moved = {id(j) for j in not_ad + short}
    listed = []
    for j in not_ad + short:
        why = _not_worth_a_look(j)
        if why:
            print(f"  - not listed, {why}: {j.get('title', '')[:90]}")
            _RUN_AUDIT.append(_audit_row(j, "filter", filter="By-hand check", why=why))
        else:
            listed.append(id(j))
    return ([j for j in jobs if id(j) not in moved],
            list(by_hand) + [j for j in jobs if id(j) in listed])


def _job_form(j: dict) -> str:
    """student / internship / part-time / full-time, for the digest label."""
    if _is_student_role(j):
        title = j.get("title") or ""
        if _RE_INTERNSHIP_TITLE.search(title):
            return "internship"
        if _RE_FORM_TITLE_STUDENT.search(title) or j.get("_student"):
            return "student"
        # qualified through the ad body only: label by what the body said
        hit = _RE_FORM_BODY_STUDENT.search((j.get("description") or "")[:4000])
        return "internship" if hit and _RE_INTERNSHIP_WORD.search(hit.group(0)) else "student"
    if _is_part_time_tech(j):
        return "part-time"
    return "full-time"


# A real student-WORK marker. The bare word "student" is not one: "Dual Student"
# is dual study, "PhD Student" is a doctorate.
_RE_STUDENT_WORK_MARKER = re.compile(
    r"werkstud\w*|working[\s-]+students?|student\w*\s+(?:assistant|employee|worker|job)"
    r"|studentische\w*|studentenjob\w*|\bhiwi\b|\bshk\b|\bwhk\b|hilfskr\w*|praktik\w*"
    r"|praxissemester|\binterns?\b|internship\w*",
    re.IGNORECASE,
)


# "(MSc/PhD)", "(BSc, MSc or PhD)", "(Master/PhD)": the degrees an ad accepts,
# listed together in brackets after the job title. Without the brackets it is
# the position itself ("MSc/PhD Position Computer Vision", "Master or PhD
# Student"), and a PhD named on its own is one too.
_RE_DEGREE_LIST_IN_TITLE = re.compile(
    r"\(\s*(?:b\.?\s?sc\.?|m\.?\s?sc\.?|bs|ms|ba|ma|bachelor(?:'s)?|master(?:'s)?|diplom)"
    r"(?:\s*(?:/|,|or|oder|und|and)\s*(?:b\.?\s?sc\.?|m\.?\s?sc\.?|bs|ms|bachelor(?:'s)?|master(?:'s)?))*"
    r"\s*(?:/|,|or|oder|und|and)\s*ph\.?\s?d\.?\s*\)",
    re.IGNORECASE,
)


# School pupils' placements, the practical year of a vocational secondary school (FOS),
# placements before a degree, and apprenticeships whose title adds "Praktikum
# möglich": the word Praktikum let them pass as internships. The open index brings
# them from all of Germany (2026-12-27: 122 of the 896 ads of its week that passed
# every filter). A title that also names students stays ("Praktikum für Schüler und
# Studierende").
_RE_SCHOOL_PLACEMENT_TITLE = re.compile(
    r"^\W*(?:berufs)?(?:ausbildung|auszubildende|azubi|umschulung)"
    r"|\bsch(?:ü|ue)ler\W{0,3}(?:innen|in)?\W?(?:betriebs)?praktik|praktik\w*\W[^|]{0,30}\bsch(?:ü|ue)ler"
    r"|(?<!hoch)schulprakti|schnupperprakti|vorprakti|\bfos\b|fachoberschul",
    re.IGNORECASE,
)
_RE_STUDENTS_NAMED = re.compile(r"student|studier|werkstud|pflichtprakti", re.IGNORECASE)


def _is_eligible_form(j: dict) -> bool:
    """Employment-form gate: every regular form, except thesis, Ausbildung /
    dual study, PhD, professorships and freelance work (and pages that are not
    postings at all). A title that ALSO names real student work ("Working
    Student AI / Bachelor's or Master's Thesis", "ML Intern (PhD)") stays in.

    Known narrowing: a PART-TIME tech role whose title also carries one of the
    excluded words ("Teilzeit ... Freelancer Marketplace") is dropped too. None
    was seen in 17,000 scraped rows, and rescuing it would also rescue a
    part-time Ausbildung."""
    title = j.get("title") or ""
    if j.get("source") in _WEB_SEARCH_SOURCES and _RE_NOT_A_POSTING_TITLE.search(title):
        return False
    # A list of accepted degrees is not a doctorate: "Graduate Software
    # Engineer - STEM Graduate (MSc/PhD)" is a regular entry-level job.
    title = _RE_DEGREE_LIST_IN_TITLE.sub(" ", title)
    if _RE_NOT_A_JOB_TITLE.search(title) and not _RE_STUDENT_WORK_MARKER.search(title):
        return False
    return not (_RE_SCHOOL_PLACEMENT_TITLE.search(title) and not _RE_STUDENTS_NAMED.search(title))


def _fulltime_title_ok(j: dict) -> bool:
    """Free title gate for regular full-time roles: the title must name tech
    work (_RE_FULLTIME_TECH_TITLE) and not be a non-tech title with a hook word
    in it; a web-search hit must also look like a posting URL."""
    if j.get("_form") != "full-time":
        return True
    title = j.get("title") or ""
    if not (_RE_FULLTIME_TECH_TITLE.search(title)
            or (_RE_IT_WORD.search(title) and _RE_TRAINEE_PROGRAMME.search(title))
            or (_RE_DATA_COMPOUND.search(title) and _RE_ANALYST_OR_ENGINEER.search(title))):
        return False
    # "Robotics Software Engineer (Junior / Mid-Level)" is open to juniors.
    if _RE_MIDLEVEL_TITLE.search(title) and not _RE_JUNIOR_WORD.search(title):
        return False
    if _RE_FULLTIME_NON_TECH_TITLE.search(title) and not _RE_FULLTIME_STRONG_TECH_TITLE.search(title):
        return False
    return _looks_like_posting_url(j)


# -- Digest memory by company+title, not just URL -----------------------------
# seen_jobs.json remembers URLs (ids), but some sources mint a NEW url for the
# same posting on every scrape - Adzuna's redirect links carry per-request
# tracking tokens - so "RWE AG / AI & Data Engineer" was emailed on consecutive
# days as a "new" job. Once a job has been in a digest, its normalized
# (company, title) is remembered here and it never appears again, whatever URL
# or source it arrives through next time.
DIGESTED_FILE = Path("digested_keys.json")
_DIGESTED_RETENTION_DAYS = 30


def _digest_key(j: dict) -> str:
    return f"{_normalize_company(j.get('company',''))}::{_normalize(j.get('title',''))}"


def load_digested() -> dict[str, str]:
    raw = storage.read_text(DIGESTED_FILE.name)
    if raw:
        try:
            return dict(json.loads(raw))
        except Exception:
            return {}
    return {}


def save_digested(d: dict[str, str]) -> None:
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=_DIGESTED_RETENTION_DAYS)).isoformat()
    kept = {k: v for k, v in d.items() if str(v) >= cutoff}
    storage.write_text(DIGESTED_FILE.name, json.dumps(dict(sorted(kept.items())), indent=2))


# -- O2: shown-jobs log - the join data the tracker's promise depends on ------
# track.py's docstring promises "after ~30 applications you KNOW which tracks/
# channels actually convert", but nothing recorded WHAT was shown with which
# features: digested_keys.json is only company::title→date. This log captures
# every digested job with track/source/score-band/age, so `track.py stats` can
# compute applied-per-shown and interview-per-applied by source and track.
# Gitignored and S3-side like the other state files.
SHOWN_FILE = Path("shown_jobs.jsonl")


def _url_hash(j: dict) -> str:
    """md5 of the lower-cased link: the same key track.py and the emailed log use."""
    import hashlib as _hl
    url = (j.get("url") or "").strip()
    return _hl.md5(url.lower().encode()).hexdigest() if url else ""


def _shown_record(j: dict, band: str, shown_at: str) -> dict:
    import hashlib as _hl
    url = (j.get("url") or "").strip()
    rec = {
        "id": j.get("id", ""),
        # track.py keys applied jobs by md5(url) - record it so the join works
        # even though pipeline ids hash url+title+company.
        "url_hash": _url_hash(j),
        "key": _digest_key(j),
        "title": (j.get("title") or "")[:120],
        "company": (j.get("company") or "")[:80],
        "source": j.get("source", ""),
        "track": j.get("_track", "?"),
        "score": j.get("score", 0),
        "form": j.get("_form", ""),        # student / internship / part-time / full-time
        "band": band,                      # "top" or "near"
        "age_days": _job_age_days(j),
        "shown_at": shown_at,
        # Place and posting date (2026-12-01): a language version of this job
        # is recognised by employer, place and date (_language_copies).
        "location": (j.get("location") or "")[:80],
        "posted_at": str(j.get("posted_at") or "")[:25],
    }
    # The copies merged into this one count as emailed too (_merge_copies):
    # _ever_shown_keys and _ever_shown_url_hashes read these fields.
    also = [e for e in (j.get("_also") or []) if isinstance(e, dict)]
    if also:
        rec["also_keys"] = sorted({e["key"] for e in also if e.get("key") and e["key"] != rec["key"]})
        rec["also_url_hashes"] = sorted({_url_hash(e) for e in also if _url_hash(e)} - {rec["url_hash"]})
    # The other sites of one role shown in this row ("also in Münster"): the
    # emailed filter counts them as emailed places too (2026-12-04).
    places = [str(p)[:80] for p in (j.get("_also_places") or []) if p]
    if places:
        rec["also_places"] = places
    return rec


def _archive_postings(top: list[dict], near: list[dict]) -> None:
    """Keep the TEXT of every emailed posting (postings_<date>.jsonl in the
    state bucket; gitignored locally). Postings disappear within days, and the
    ad is what a CV or cover letter is tailored from. Never raises."""
    from datetime import datetime, timezone
    jobs = [j for j in (top or []) + (near or [])]
    if not jobs:
        return
    now = datetime.now(timezone.utc)
    name = f"postings_{now.date().isoformat()}.jsonl"
    try:
        existing = storage.read_text(name) or ""      # two sends on one day append, not overwrite
        lines = [json.dumps({
            "id": j.get("id", ""), "url": j.get("url", ""), "title": j.get("title", ""),
            "company": j.get("company", ""), "location": j.get("location", ""),
            "source": j.get("source", ""), "score": j.get("score", 0), "form": j.get("_form", ""),
            "posted_at": str(j.get("posted_at") or ""), "archived_at": now.isoformat(timespec="seconds"),
            "description": (j.get("description") or "")[:8000],
        }, ensure_ascii=False) for j in jobs]
        if existing and not existing.endswith("\n"):
            existing += "\n"
        storage.write_text(name, existing + "\n".join(lines) + "\n")
        print(f"  [Postings] kept the text of {len(lines)} emailed postings in {name}")
    except Exception as e:
        print(f"  [Postings] could not archive the posting texts: {e}")


def _archive_scored(scored: list[dict], skip_ids=()) -> None:
    """Keep the text and the verdict of every posting that reached the scoring
    stage (scored_<date>.jsonl in the state bucket; gitignored locally).

    The audit file has every score without the ad text, and the postings
    archive has the text of emailed ads only, so neither can show what a low
    score was given to: of 9,266 ads scored up to 2026-11-16, the text of 346
    was kept, every one of them scored 45 or more. Checking the scorer against
    hand labels, or fitting anything to its scores, needs the low end too.

    Postings a pre-screen rule dropped are kept as well, with the rule's name
    and no model score. `skip_ids` are the jobs node_persist leaves unseen for
    another try (the ad body could not be fetched, or the model returned no
    score): they are judged again on the next run and kept then, once, with
    the text that verdict was based on. Never raises."""
    from datetime import datetime, timezone
    from scorer import HAIKU_MODEL, SCORER_FAILED_PREFIX, SNIPPET_CHARS
    skip = set(skip_ids or ())
    jobs = [j for j in (scored or [])
            if j.get("id") not in skip
            and not str(j.get("reason", "")).startswith(SCORER_FAILED_PREFIX)]
    if not jobs:
        return
    now = datetime.now(timezone.utc)
    name = f"scored_{now.date().isoformat()}.jsonl"
    stamp = now.isoformat(timespec="seconds")
    try:
        existing = storage.read_text(name) or ""      # a second run on one day appends
        lines = []
        for j in jobs:
            by_rule = bool(j.get("disqualified_category"))
            lines.append(json.dumps({
                "id": j.get("id", ""), "url": j.get("url", ""), "title": j.get("title", ""),
                "company": j.get("company", ""), "location": j.get("location", ""),
                "source": j.get("source", ""), "form": j.get("_form", ""),
                "where": j.get("_where", ""), "track": j.get("_track", ""),
                "german_ad": bool(j.get("_german_ad")),
                "posted_at": str(j.get("posted_at") or ""),
                # score: what the digest used (after the stale-posting penalty).
                # model_score: what the model returned; None when a rule decided.
                # A copy shown with the higher score of another copy of the job
                # (_one_row_per_job) keeps its own here: this line is the verdict
                # on this text (2026-12-02). The postings archive and the shown
                # log keep the score the email showed.
                "score": j.get("_own_score", j.get("score", 0)),
                "model_score": None if by_rule else j.get("_model_score", j.get("score", 0)),
                "cap": j.get("cap"),                # hard cap the model named, None if none (2026-12-01)
                # What the cap was about and the model's score without it; True
                # when the scorer did not apply it (a place in Germany, or German
                # with no German demand in the ad). 2026-12-02.
                "cap_kind": j.get("cap_kind"),
                "uncapped_score": j.get("uncapped_score"),
                "cap_refused": bool(j.get("cap_refused")),
                "category": j.get("disqualified_category") or "",
                "model": "" if by_rule else (j.get("_scored_by") or HAIKU_MODEL),   # the fallback's, after a refusal (2026-12-04)
                "reason": str(j.get("reason", ""))[:1000],
                "shown_chars": SNIPPET_CHARS,       # how much of the text the model saw
                "evidence": bool(j.get("evidence")),
                "scored_at": stamp,
                "description": (j.get("description") or "")[:8000],
            }, ensure_ascii=False))
        if existing and not existing.endswith("\n"):
            existing += "\n"
        storage.write_text(name, existing + "\n".join(lines) + "\n")
        print(f"  [Scored] kept the text and score of {len(lines)} judged postings in {name}")
    except Exception as e:
        print(f"  [Scored] could not archive the judged postings: {type(e).__name__}")


def _record_shown(top: list[dict], near: list[dict]) -> None:
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        for j in top:
            storage.append_line(SHOWN_FILE.name, json.dumps(_shown_record(j, "top", ts), ensure_ascii=False))
        for j in near:
            storage.append_line(SHOWN_FILE.name, json.dumps(_shown_record(j, "near", ts), ensure_ascii=False))
    except Exception as e:
        print(f"  [Shown] could not record shown jobs: {e}")


# -- Freshness cap for the digest ---------------------------------------------
# The point of running twice a day is applying FAST. A posting the pipeline
# discovers 6 days after it went up has hundreds of applicants already, so
# jobs with a KNOWN posting age beyond this never reach the digest. Unknown
# ages are kept - several boards omit dates, and absent evidence is not age.
# Base value only - _is_fresh_enough consults config.max_posting_age_hours(),
# which widens to 7 days during the one-time 2026-08-16 catch-up window.
_MAX_POSTING_AGE_HOURS = 48     # log label only; the live value is config.max_filter_age_hours()

# ...with one exception, for a reason the aggregator-era rule did not foresee.
#
# The 24h cap was built to stop two specific failures: the same job arriving on
# consecutive days because an aggregator re-minted its URL, and six-day-old
# listings with hundreds of applicants already. Both are aggregator behaviours.
#
# The sources below are employers' and universities' OWN boards, where a
# posting stays up until the role is filled. BWI's open Werkstudent roles carry
# datePosted values three to six months old and are still live and accepting
# applications; Fraunhofer and DLR publish no date at all. Applying the cap to
# them deletes the best-matched roles in the region - the entire point of
# adding these sources - while protecting against a problem they do not have.
#
# Showing a still-open role once is safe: digested_keys.json guarantees he
# never sees the same company+title twice, so there is no repeat risk here.
# Aggregators keep the strict 24h rule.
_LONG_LIVED_SOURCES = frozenset({
    "BWI", "Fraunhofer", "DLR", "Stellenwerk",
    # Same reasoning for the rest of the employer-own boards: a posting
    # stays up until filled, and its datePosted (when present at all) says
    # when the search began, not whether applying still makes sense.
    "UniBonn", "Igus", "REWE", "Zurich", "Bayer", "DEUTZ",
    "Generali", "RheinEnergie", "DER",
    "HDI", "NRWBANK", "StadtKoeln", "GIZ", "LVR", "BaFin", "BARMER", "BundDE",
    "WDR", "Lufthansa", "DZNE", "Uniper", "SWD", "1und1", "Vodafone",
    "UKB", "rhenag", "DeutscheBahn", "INVERTO", "Deloitte", "EY", "RWE", "E.ON",
    "Watchlist",
    # Research feeds and research-centre boards (2026-11-13)
    "Helmholtz", "MaxPlanck", "KIT", "DKFZ",
})


# Employer-own boards reached through an ATS feed. They keep the freshness cap
# on a normal day (they carry thousands of rows and a real posting date), but
# on a CATCH-UP day they are re-evaluated without it: a role that a since-
# fixed scraper bug hid for weeks is still open and still worth one look,
# and the block-list below keeps anything already emailed from coming back.
_EMPLOYER_ATS_SOURCES = frozenset({
    "Greenhouse", "Lever", "Ashby", "Personio", "Recruitee",
    "SmartRecruiters", "Workday-CXS", "Workday", "Amazon",
    "Workable", "Teamtailor", "Breezy",
})


def _ever_shown_keys() -> set[str]:
    """company::title of every job ever emailed, from the append-only shown
    log (state/shown_jobs.jsonl). digested_keys.json keeps only 30 days, so a
    still-open role emailed earlier came back whenever its posting got a new
    id. node_filter blocks this set on EVERY run. Raises
    storage.StorageUnavailable rather than return an empty set, because an
    empty block-list means resending everything."""
    keys: set[str] = set()
    for rec in _ever_shown_records():
        # also_keys: the copies of the job merged into the emailed one (2026-12-01).
        # Text only: a line whose key was a number stopped the run (2026-12-04).
        for k in [rec.get("key")] + _str_list(rec.get("also_keys")):
            if k and isinstance(k, str):
                keys.add(k)
    return keys


def _ever_shown_url_hashes() -> set[str]:
    """url_hash of every job ever emailed. A posting whose TITLE was edited
    after it was emailed ("... - Berlin" became "... - Berlin - March 2027")
    has a new company+title key but the same link: still the same job."""
    out: set[str] = set()
    for rec in _ever_shown_records():
        for h in [rec.get("url_hash")] + _str_list(rec.get("also_url_hashes")):
            if h and isinstance(h, str):
                out.add(h)
    return out


def _ever_shown_records() -> list[dict]:
    """Every record of the emailed log. Raises storage.StorageUnavailable like
    _ever_shown_keys: an empty memory means resending everything."""
    raw = storage.read_text(SHOWN_FILE.name)
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _str_list(value) -> list:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _emailed_identity(keys, records):
    """A test for "this job was emailed before" by the identity of
    _dedup_cross_source (2026-12-01). The stored company+title keys give tier 1
    by the employer's leading word; the records of the emailed log give tier 1
    with every name of the employer (an acronym where they carry a place) and
    tier 2 for the versions of an ad. The loose key is tested by node_filter
    itself. Returns a function that gives the emailed job it matched ("" for
    none)."""
    from datetime import date as _date
    today = _date.today().toordinal()
    exact: dict = {}
    by_employer: dict = {}
    for k in keys:
        c, _, t = (k or "").partition("::")
        for key in _exact_keys(_ident({"company": c, "title": t})):
            if key[0] != "L":
                exact.setdefault(key, f"{t[:60]} @ {c[:40]}")
    for rec in records:
        job = {f: str(rec.get(f) or "") for f in ("company", "title", "location", "source", "posted_at")}
        ident = _ident(job, _iso_day(rec.get("shown_at")))
        label = f"{job['title'][:60]} @ {job['company'][:40]}, emailed {str(rec.get('shown_at') or '')[:10]}"
        for key in _exact_keys(ident):
            if key[0] != "L":
                exact.setdefault(key, label)
        if ident.place and len(ident.seq) >= 2:
            for name in [("N", c) for c in ident.names] + [("A", c) for c in ident.acronyms]:
                by_employer.setdefault(name, []).append((ident, label))

    def emailed(j: dict) -> str:
        ident = _ident(j, today)
        for key in _exact_keys(ident):
            if key[0] != "L" and key in exact:
                return exact[key]
        for name in [("N", c) for c in ident.names] + [("A", c) for c in ident.acronyms]:
            for other, label in by_employer.get(name, ()):
                if _language_copies(ident, other):
                    return label
        return ""
    return emailed


# -- The same role at another site (2026-12-04) ---------------------------------
# A role emailed for one town blocked the same title of the employer in every
# other town for good, without a word (the replay check of 4 December 2026:
# "Werkstudent Data Science - München" emailed blocked "... - Köln" and the
# same title in Bonn; a role emailed for Düsseldorf in August hid the
# employer's new ad for several sites in November). A job in Köln or Bonn
# is what the owner wants most. Now, when the emailed record and the new ad
# both name a place and the places differ, the ad goes on and its row says it
# is the same role at another site, with the earlier town. A record written
# before 2026-12-01 carries no place: it blocks what main blocks (the same
# company and title key, the loose key, the link) and nothing more, so a copy
# under another name of a job emailed before then can come once more.
# JOBHUNTER_OTHER_SITE=off blocks as before.
def _other_site_on() -> bool:
    return os.environ.get("JOBHUNTER_OTHER_SITE", "on").strip().lower() != "off"


_RE_TITLE_TAIL_TEXT = re.compile(r"\s[-–—|]\s|,\s|\s\(|\sin\s")


def _title_towns(title: str, location: str = "") -> frozenset:
    """The towns a title ends with ("... - Köln", "... in Bonn oder Köln"),
    folded as _place_keys folds them; the same tails _strip_title_tail cuts."""
    _, towns = _place_lists()
    places = towns | _place_keys(location)
    t = _MORE_GENDER_MARKER.sub(" ", _ANY_GENDER_MARKER.sub(" ", _normalize(title)))
    t = _REQ_ID_TAIL.sub("", t.strip())
    found: set = set()
    for _ in range(2):
        cut = None
        for cut in _TITLE_TAIL_SEP.finditer(t):
            pass
        if cut is None:
            break
        tail = _TITLE_TAIL_FILLER.sub(" ", t[cut.end():].strip(" )"))
        parts = [_fold_place(" ".join(p.split())) for p in _TITLE_TAIL_SPLIT.split(tail) if p.strip()]
        head = t[:cut.start()].strip(" -–—|,(")
        if not parts or not head or not all(p in places or p in _TITLE_TAIL_MODE for p in parts):
            break
        found |= {_PLACE_ALIAS.get(p, p) for p in parts if p not in _TITLE_TAIL_MODE}
        t = head
    return frozenset(found)


def _named_places(title: str, location: str) -> frozenset:
    """The towns an ad names, in its place and at the end of its title."""
    return _place_keys(location) | _title_towns(title, location)


# A town named after "bei" (2026-12-11). _place_keys cuts a place at "bei", as it
# cuts "Frankfurt am Main", so "Unterföhring (bei München), Germany" named
# Unterföhring only, and the Allianz internship emailed for München on 7 December
# was emailed again at 00:24 on 11 December as the same role at another site (the
# run log: "this ad is for Unterföhring (bei München), Germany, so it goes on").
# For the emailed memory a place now also names the known town after "bei", "nahe",
# "near", "close to", "Raum" or "Region", on both sides: the new ad and the emailed
# record. The repeat is blocked; a real second site (München against Köln) still
# goes on. JOBHUNTER_PLACE_NEAR=off reads the places as before.
def _place_near_on() -> bool:
    return os.environ.get("JOBHUNTER_PLACE_NEAR", "on").strip().lower() != "off"


_RE_NEAR_TOWN = re.compile(r"(?:^|\s)(?:bei|nahe|near|close\s+to|raum|region)\s+(?=\S)", re.IGNORECASE)


def _near_towns(location: str) -> frozenset:
    """The known towns a place names after a word for "near", folded as
    _place_keys folds them: "Unterföhring (bei München)" -> {"munchen"}. Only
    towns of the place lists count, so "bei Bedarf remote" names none."""
    if not _place_near_on():
        return frozenset()
    _, towns = _place_lists()
    found: set = set()
    for part in re.split(r"[,;/|·()]|\s[-–—]\s", location or ""):
        for m in _RE_NEAR_TOWN.finditer(part):
            found |= {k for k in _place_keys(part[m.end():]) if k in towns or k in _PLACE_ALIAS.values()}
    return frozenset(found)


# A part of a place that says how the work is done or that no town is stated
# ("on-site", "flexible: partly on-site", "site not stated in result") is no town
# for the emailed memory (2026-12-11, follow-up). Web-search rows write their place
# that way, and _place_keys kept such a part as a place, so an emailed record
# "Bonn, Germany (on-site)" and a new ad "Köln, Germany (on-site)" shared "on-site"
# and the Köln role was blocked as emailed before. Only a town or a region in such
# a part counts, as for the roles listed by hand (_places_named). A side left
# without one names none, as a record without a place. JOBHUNTER_PLACE_REMARK=off
# keeps such parts as places, as before.
def _site_towns(keys) -> frozenset:
    keys = frozenset(keys or ())
    return _places_named(keys) if _place_remark_on() else keys


def _record_places(rec: dict):
    """The towns an emailed record names (its place, its title, the other
    sites merged into it), or None when it names none: records written
    before 2026-12-01 carry no place at all. Since 2026-12-11 also a town
    named after "bei" and the like (_near_towns), and no remark such as
    "on-site" (_site_towns)."""
    if not isinstance(rec.get("location"), str):
        return None
    places = set(_named_places(str(rec.get("title") or ""), rec["location"])) | _near_towns(rec["location"])
    for p in _str_list(rec.get("also_places")):
        places |= _place_keys(p) | _near_towns(p)
    return _site_towns(places) or None


def _record_site(rec: dict) -> dict:
    """The earlier town(s) as written and the day, for the email row; the place as
    written when it names no town ("Remote, Germany": 2026-12-17)."""
    names = []
    loc = str(rec.get("location") or "")
    name = next((p.strip() for p in loc.split(",") if _place_keys(p)), "")
    title = str(rec.get("title") or "")
    if not name and _title_towns(title, loc):
        name = _RE_TITLE_TAIL_TEXT.split(title)[-1].strip(" ()")
    for n in [name] + _str_list(rec.get("also_places")):
        if n and n not in names:
            names.append(n)
    return {"towns": ", ".join(names or [loc.strip() or "a place it did not name"])[:120],
            "date": str(rec.get("shown_at") or "")[:10]}


def _emailed_sites(records) -> dict:
    """{company+title key: [(towns or None, site)]} of the emailed log. The
    key of a copy merged into an emailed job counts with no place: that copy
    was shown with the job, wherever it is."""
    sites: dict = {}
    for rec in records:
        site = _record_site(rec)
        key = rec.get("key")
        if isinstance(key, str) and key:
            sites.setdefault(key, []).append((_record_places(rec), site))
        for k in _str_list(rec.get("also_keys")):
            sites.setdefault(k, []).append((None, site))
    return sites


def _emailed_identity_sites(records):
    """The identity test of _emailed_identity over the records that name a
    place only (2026-12-04). Returns a function that gives, for a job, every
    emailed record it matches: [(towns, label, site)]. A record whose place names
    no town ("Germany", "Germany (site not stated in result)") matches with no towns
    (2026-12-17): the other-language title of its role in a town went on without a
    word, now its row says when the role was emailed. It is not blocked for that, as
    the same title is: the town can be a second site."""
    from datetime import date as _date
    today = _date.today().toordinal()
    exact: dict = {}
    by_employer: dict = {}
    for rec in records:
        places = _record_places(rec)
        if places is None:
            if not isinstance(rec.get("location"), str) or not _place_remark_on():
                continue                      # a record without a place blocks what main blocks
            places = frozenset()
        job = {f: str(rec.get(f) or "") for f in ("company", "title", "location", "source", "posted_at")}
        ident = _ident(job, _iso_day(rec.get("shown_at")))
        hit = (places, f"{job['title'][:60]} @ {job['company'][:40]}, emailed {str(rec.get('shown_at') or '')[:10]}",
               _record_site(rec))
        for key in _exact_keys(ident):
            if key[0] != "L":
                exact.setdefault(key, []).append(hit)
        if ident.place and len(ident.seq) >= 2:
            for name in [("N", c) for c in ident.names] + [("A", c) for c in ident.acronyms]:
                by_employer.setdefault(name, []).append((ident, hit))

    def matches(j: dict) -> list:
        ident = _ident(j, today)
        out = []
        for key in _exact_keys(ident):
            if key[0] != "L":
                out.extend(exact.get(key, ()))
        for name in [("N", c) for c in ident.names] + [("A", c) for c in ident.acronyms]:
            out.extend(hit for other, hit in by_employer.get(name, ()) if _language_copies(ident, other))
        return out
    return matches


def _site_verdict(sources, here: frozenset):
    """None to block, or the earlier sites when every emailed record behind a
    match names a place and none of them is a place of the new ad. Since
    2026-12-11 the places of both take the town named after "bei" and the
    like (_near_towns): "Unterföhring (bei München)" is a place of München."""
    sources = list(sources or [(None, None)])
    if not here or any(p is None for p, _ in sources) or any(p & here for p, _ in sources):
        return None
    return [s for _, s in sources]


def _is_fresh_enough(j: dict) -> bool:
    """Fresh by the date it prints, or let past the age rule because it is new
    on a board that was read before (flag set by _mark_new_on_read_boards)."""
    return _fresh_by_date(j) or bool(j.get("_new_on_board"))


def _fresh_by_date(j: dict) -> bool:
    if j.get("source") in _LONG_LIVED_SOURCES:
        return True
    from config import is_catchup
    if is_catchup() and j.get("source") in _EMPLOYER_ATS_SOURCES:
        return True
    age_days = _job_age_days(j)
    if age_days is None:
        return True
    # Internship lane (2026-11-11): a programme posting stays open for weeks,
    # and a 48h cap meant one failed source day lost it for good.
    import config as _cfg
    if _cfg.internship_lane_on() and _RE_INTERNSHIP_TITLE.search(j.get("title") or ""):
        return age_days <= _cfg.INTERNSHIP_MAX_AGE_DAYS
    from config import max_filter_age_hours
    return age_days * 24 <= max_filter_age_hours()


# -- New on a board that was read before (owner, 2026-11-17: "keep them") ------
# The freshness rule reads the date an ad prints. That date is not always the
# day the ad appeared: a re-opened posting keeps its first date, some boards
# print the day the requisition was created, XING postings with a brand-new id
# carried dates days back. Such an ad was dropped as old on the day it showed
# up, although the pipeline could not have seen it earlier.
#
# Where the pipeline can tell that an ad is new, the printed date no longer
# decides. It can tell on a board it reads as a whole (scrapers._board_read:
# Greenhouse, Lever, Ashby, Personio, Recruitee, Workable, Teamtailor, Breezy,
# the LinkedIn lists for NRW)
# and on XING by the posting id: the board was read by an earlier delivered
# run not longer ago than the freshness rule allows, and this ad was not on
# it then, or it would be in seen_jobs. A board read for the first time has
# no such earlier read (see below). Everything else (keyword searches,
# Indeed, Adzuna) keeps the date rule: there the pipeline sees a part, and an
# ad it has not seen may be old.
#
# A limit per run, because the inference rests on seen_jobs: if that file is
# ever emptied, or a board changes every link at once, each old ad on it looks
# new. Past the limit an ad waits: it is left out of seen_jobs, so the next
# run meets it again, and the digest says how many are waiting. Not more than
# _NEW_ON_BOARD_WAIT of them: waiting without an end would turn the limit
# into a throttle, and after a lost seen_jobs every old ad on every board
# would get past the age rule, 60 a run, for months. Past the waiting list
# the printed date decides, as it did before ads could wait.
#
# A board read for the first time (owner, 2026-11-17: yes). What stands on a
# newly added board is not new, but the pipeline could not have seen it
# earlier: on 14 November 2026 three new feeds lost 642 ads to the age rule on
# their first day, 40 of them wanted. Such a board has no earlier read; its
# ads now pass the age rule too, behind the ads that are new on known boards
# and within the same limit, so a large board is worked through over several
# runs. Not for lists that are asked for a time window (LinkedIn) or XING,
# which tells new postings by their id: neither has such a backlog.
_NEW_ON_BOARD_CAP = 60
_NEW_ON_BOARD_WAIT = 600        # ten runs' worth; the three feeds of 14 November held 642 ads
# The lists of Indeed and the Bundesagentur (2026-12-28, indeed_lists.py, ba_lists.py) are
# asked for a stretch of time: a week the first time, after that only the newer hours. So an
# ad that is new on them and older than the age rule allows, most of all the backlog of their
# first reading, cannot
# wait for a later run, and it has a limit of its own. Measured on that day: 983 ads of the
# week with tech work were past the age rule, and of the first 200 in the order below 16
# reached the model, of all 983 25.
_TIMED_LISTS = ("board|indeed|", "board|arbeitsagentur|")
_TIMED_FIRST_CAP = 400


def _board_standing(j: dict) -> str:
    """'' (the printed date decides), 'new' (new on a board that was read
    before) or 'first' (the board is read for the first time)."""
    key = j.get("_board")
    if not key or not isinstance(key, str) or j.get("_board_new") is False:
        return ""
    try:
        import sweep
        from config import max_filter_age_hours
        read = sweep.covered_until(key)             # by an earlier delivered run
        if read is None:
            return "first" if key.startswith("board|") and "_board_new" not in j else ""
        hours = (sweep.run_start() - read).total_seconds() / 3600.0
        # Indeed's and the Bundesagentur's lists ask for all the time since their last complete
        # read. So whatever they show that no run has seen is new, also after a gap of days and
        # while a first reading goes on over several runs.
        if key.startswith(_TIMED_LISTS):
            return "new" if hours > 0 else ""
        return "new" if 0 < hours <= max_filter_age_hours() else ""
    except Exception:
        return ""


def _new_on_a_read_board(j: dict) -> bool:
    return _board_standing(j) == "new"


def _title_names_tech(j: dict) -> bool:
    """Tech work named in the title alone (the check the LinkedIn lane uses
    for its cards)."""
    try:
        return bool(_is_tech_relevant({"title": j.get("title") or "", "description": ""}))
    except Exception:
        return False


# Who gets the run's limit first (2026-12-28). It went to every title that names tech work,
# in the order the boards were read. With 52 boards added on one day (2,639 ads) 35 of the 93
# fitting ones stood behind the waiting list and would have been dropped as old, 30 of them
# student or junior jobs, and 22 would have come through in the first run. Now the ads a later
# filter drops whatever they say (a place abroad, a senior title) go last. An ad that is new
# on a known board and names tech work goes first of all: it is really new. Then comes the
# backlog of the new boards, student and junior jobs before the others: 44 fitting ones in
# the first run, 76 after three, no student or junior job lost.
# JOBHUNTER_NEW_BOARD_ORDER=old: tech titles first, as before.
_QUEUE_RANK = {0: 0, 1: 1, 3: 2, 2: 3, 4: 4}      # _text_rank, with student jobs before other tech work


def _board_queue(j: dict, backlog: bool = False) -> tuple:
    if os.environ.get("JOBHUNTER_NEW_BOARD_ORDER", "on").strip().lower() == "old":
        return (not _title_names_tech(j), backlog)
    try:
        from filters import is_foreign_location
        last = is_foreign_location(j.get("location") or "") or _senior_by_title(j)
        rank = _QUEUE_RANK[_text_rank(j.get("title") or "")]
    except Exception:
        last, rank = False, 4
    return (last, backlog or rank in (2, 4), rank, backlog)      # 2 and 4 name no tech work


def _mark_new_on_read_boards(jobs: list[dict], skip_ids=()) -> tuple[int, int]:
    """Flag the jobs the age rule would drop for their printed date although
    they are new on a board that was read before, or stand on a board that is
    read for the first time. Returns (flagged, waiting for a later run because
    the run's limit was reached)."""
    new, first = [], []
    for j in jobs:
        if j.get("id") in skip_ids or _fresh_by_date(j):
            continue
        standing = _board_standing(j)
        if standing == "new":
            new.append(j)
        elif standing == "first":
            first.append(j)
    def timed(j: dict) -> bool:
        return str(j.get("_board") or "").startswith(_TIMED_LISTS)

    once = sorted((j for j in new + first if timed(j)), key=lambda j: _board_queue(j, True))
    for n, j in enumerate(once):
        if n < _TIMED_FIRST_CAP:
            j["_new_on_board"] = j["_first_read"] = True
        else:
            j["_new_on_board_past"] = True          # the printed date decides
    if once:
        new, first = [j for j in new if not timed(j)], [j for j in first if not timed(j)]
        print(f"[Freshness] {min(len(once), _TIMED_FIRST_CAP)} older ads kept that are new on the complete lists of "
              f"Indeed and the Bundesagentur ({len(once)} were older than the rule allows)")
    # Who gets the run's limit first: the ads most likely to be wanted
    # (_board_queue), so a large backlog does not use it up on ads the later
    # checks drop anyway (a new board of 600 ads would otherwise take five days
    # in the order the board lists them). An ad that is new on a known board
    # goes before a new board's backlog; among equals the order the boards were
    # read in.
    backlog_ids = {id(j) for j in first}
    late = sorted(new + first, key=lambda j: _board_queue(j, id(j) in backlog_ids))
    kept, rest = late[:_NEW_ON_BOARD_CAP], late[_NEW_ON_BOARD_CAP:]
    over, past = rest[:_NEW_ON_BOARD_WAIT], rest[_NEW_ON_BOARD_WAIT:]
    for j in kept:
        j["_new_on_board"] = True
        if id(j) in backlog_ids:
            j["_first_read"] = True
    for j in over:
        j["_new_on_board_over"] = True
    for j in past:
        j["_new_on_board_past"] = True              # the printed date decides
    if kept:
        from collections import Counter
        by_source = Counter(j.get("source", "?") for j in kept)
        backlog = sum(1 for j in kept if j.get("_first_read"))
        print(f"[Freshness] {len(kept)} ads kept although the date they print is older than the "
              f"rule allows: {len(kept) - backlog} new on a board that was read before, {backlog} on a "
              f"board read for the first time ("
              + ", ".join(f"{s} {n}" for s, n in by_source.most_common()) + ")")
    if over:
        print(f"[Freshness] {len(over)} more wait for a later run: {_NEW_ON_BOARD_CAP} a run get past "
              f"the age rule this way")
    if past:
        print(f"[Freshness] {len(past)} more than the {_NEW_ON_BOARD_WAIT} that may wait: "
              f"for these the printed date decides")
    return len(kept), len(over)


def _fresh_or_noted(j: dict) -> bool:
    """_is_fresh_enough, and for a drop the date the ad carried.

    The audit line of an age drop held no date until 2026-11-17, so nobody
    could say afterwards how old a dropped ad had been, or whether the ad was
    old or the pipeline had found it late."""
    if _is_fresh_enough(j):
        return True
    age = _job_age_days(j)
    if age is not None:
        j["_drop_note"] = (f"dated {str(j.get('posted_at') or '').strip()[:10]}, "
                           f"{age:.1f} days old when first seen"
                           + ("; waits for a later run (the limit of ads let past the age rule "
                              "was reached)" if j.get("_new_on_board_over") else "")
                           + ("; not kept waiting (the waiting list was full)"
                              if j.get("_new_on_board_past") else ""))
    return False


# The two state files that are committed (the GitHub Actions fallback keeps them in
# the repository) live in data/. On AWS only the file name counts: storage.py maps
# it to the same S3 key as before the files moved.
SEEN_FILE = Path("data") / "seen_jobs.json"
# Prune ids not re-seen for this long. Postings that vanished 60+ days ago can
# only reappear as genuine reposts, which deserve a fresh look anyway (the
# ghost tag will mark them stale if they carry an old posted_at).
_SEEN_RETENTION_DAYS = 60


def load_seen() -> dict[str, str]:
    """{job_id: last-seen ISO date}. Transparently migrates the legacy flat
    id list (all legacy ids get today's date, so nothing re-surfaces early)."""
    from datetime import date
    raw = storage.read_text(str(SEEN_FILE))
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list):  # legacy format
                today = date.today().isoformat()
                return {i: today for i in data}
            return dict(data)
        except Exception:
            return {}
    return {}


def save_seen(seen: dict[str, str]) -> None:
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=_SEEN_RETENTION_DAYS)).isoformat()
    kept = {k: v for k, v in seen.items() if str(v) >= cutoff}
    if len(kept) < len(seen):
        print(f"  [Seen] pruned {len(seen) - len(kept)} ids not re-seen for {_SEEN_RETENTION_DAYS}+ days")
    storage.write_text(str(SEEN_FILE), json.dumps(dict(sorted(kept.items())), indent=2))


# -- T1d: run-stats history + silent-scraper-death detection ------------------
# Every run appends one JSON line (per-source counts, filter drops, scores,
# digest size, email flag) to run_stats.jsonl - committed by CI, so pipeline
# behaviour is trendable long after Actions logs expire. On each run, any
# source that historically delivered jobs but has now returned 0 for several
# consecutive runs raises a warning that lands IN the digest email.

STATS_FILE = Path("data") / "run_stats.jsonl"
_DEAD_RUNS = 3          # consecutive zero-runs (incl. current) that trigger the alarm
_DEAD_MIN_MEDIAN = 10   # only alarm for sources that historically deliver >= this
_HISTORY_WINDOW = 30    # runs of history considered for the median


def _load_run_history() -> list[dict]:
    try:
        raw = storage.read_text(str(STATS_FILE))
    except storage.StorageUnavailable as e:
        # Health telemetry only: never worth aborting a run for.
        print(f"  [Stats] run history unavailable: {e}")
        return []
    if not raw:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out[-_HISTORY_WINDOW:]


# -- Second run of the day ------------------------------------------------------
# See config.since_last_run_requested. The window is never under two hours,
# so a manual run started right after another one still asks for something.
_MIN_SOURCE_HOURS = 2


def _previous_run_start(history: list[dict]):
    """UTC start of the last run in the history that completed and delivered.

    A stats line is written at the END of a run, so the start is its timestamp
    minus the phase times. A run whose digest could not be sent left the state
    untouched and is skipped: its postings still count as unseen."""
    import math
    from datetime import datetime, timedelta, timezone
    for h in reversed(history or []):
        if not isinstance(h, dict) or h.get("email_ok") is False:
            continue
        try:
            end = datetime.fromisoformat(str(h.get("ts", "")).replace("Z", "+00:00"))
        except Exception:
            continue
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        # Phase times are seconds. Anything else in their place (a list, a
        # flag, NaN, a negative or absurd number) counts as no time at all:
        # the window then starts a little late, and the hour of slack covers it.
        phases = h.get("phases")
        took = sum(float(v) for v in (phases.values() if isinstance(phases, dict) else ())
                   if isinstance(v, (int, float)) and not isinstance(v, bool)
                   and math.isfinite(v) and 0 <= v <= 86400)
        return end - timedelta(seconds=took)
    return None


def _since_last_run_hours(history: list[dict], now=None):
    """Hours a since-last-run window has to cover: from the start of the last
    delivered run until now, rounded up, plus an hour of slack (the sources
    are read at different minutes of a run). None when the history cannot
    say; config.set_source_window_hours caps the result at the normal window."""
    import math
    from datetime import datetime, timezone
    start = _previous_run_start(history)
    if start is None:
        return None
    hours = ((now or datetime.now(timezone.utc)) - start).total_seconds() / 3600.0
    if hours <= 0:
        return None
    return max(_MIN_SOURCE_HOURS, math.ceil(hours) + 1)


def _source_hours():
    """Hours the time-range sources were asked for in this run (run stats)."""
    try:
        import config as _cfg
        return _cfg.max_posting_age_hours()
    except Exception:
        return None


def _linkedin_lane_stats() -> dict:
    """The LinkedIn lane's report of this run (run stats); empty when it did not run."""
    try:
        import scrapers as _scrapers
        return dict(_scrapers.LINKEDIN_REPORT)
    except Exception:
        return {}


def _lists_stats(module: str) -> dict:
    """What the complete lists read by indeed_lists or ba_lists gave in this run (run stats);
    empty when they did not run."""
    try:
        import importlib
        return dict(importlib.import_module(module).REPORT)
    except Exception:
        return {}


def _workday_legacy_stats() -> dict:
    """What the employers of the older Workday source answered in this run (run
    stats, 2026-12-11): employers asked and with jobs, how each read ended
    ("read", "refused", "no data centre", "not asked"), the answers by status and
    the employers that refused. Empty when the source did not run, or with
    JOBHUNTER_WORKDAY_LEGACY_REFUSALS=off. Since the follow-up of 2026-12-11 a
    report of another shape never stops the record: answers that are not a dict
    of dicts and counts that are no number are left out, and anything else that
    fails gives an empty entry (node_persist calls this after the email and the
    seen file, and a raise lost the run's statistics line)."""
    try:
        import scrapers as _scrapers
        report = dict(_scrapers.WORKDAY_LEGACY_REPORT)
    except Exception:
        return {}
    try:
        ends: dict = {}
        answers: dict = {}
        refused: list = []
        with_jobs = 0
        for name, note in report.items():
            if not isinstance(note, dict):
                continue
            end = str(note.get("end") or "")
            kind = "not asked" if end.startswith("not asked") else (end or "read")
            ends[kind] = ends.get(kind, 0) + 1
            if end == "refused":
                refused.append(str(name))
            if note.get("jobs"):
                with_jobs += 1
            hosts = note.get("answers")
            for per in (hosts.values() if isinstance(hosts, dict) else ()):
                for status, n in (per.items() if isinstance(per, dict) else ()):
                    try:
                        answers[str(status)] = answers.get(str(status), 0) + int(n)
                    except (TypeError, ValueError, OverflowError):
                        continue
        if not ends:
            return {}
        return {"employers": sum(ends.values()), "with_jobs": with_jobs, "ends": ends,
                "answers": dict(sorted(answers.items())), "refused": sorted(refused)}
    except Exception as e:
        print(f"[Run stats] the older Workday source's report could not be read ({type(e).__name__}): "
              "recorded as empty")
        return {}


def _detect_platform() -> str:
    """Which compute platform produced this run. Both runtimes set these vars
    themselves, so no configuration is needed. Recorded in run_stats.jsonl so
    per-source counts can be compared across a platform migration - some
    sources (notably LinkedIn/Indeed via JobSpy) rate-limit datacenter IP
    ranges differently, and a degraded source looks identical to a quiet day
    unless you can group runs by where they ran."""
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return "aws-lambda"
    # ECS/Fargate sets both of these itself. Without this branch the migration
    # runs were recorded as 'local', which silently defeats the whole point of
    # the tag: compare_sources.py could not tell a Fargate run from a laptop
    # run, so the parity check had no target platform to compare.
    if (os.environ.get("ECS_CONTAINER_METADATA_URI_V4")
            or os.environ.get("ECS_CONTAINER_METADATA_URI")
            or "ECS" in os.environ.get("AWS_EXECUTION_ENV", "")):
        return "aws-fargate"
    if os.environ.get("GITHUB_ACTIONS"):
        return "github-actions"
    return "local"


def _scraper_timings() -> dict:
    """Per-scraper wall time from the last scrape_all(), if available."""
    try:
        from scrapers import SCRAPER_TIMINGS
        return dict(SCRAPER_TIMINGS)
    except Exception:
        return {}


def _record_run_stats(stats: dict) -> None:
    try:
        stats.setdefault("platform", _detect_platform())
        storage.append_line(str(STATS_FILE), json.dumps(stats, ensure_ascii=False))
    except Exception as e:
        print(f"  [Stats] could not record run stats: {e}")


# Sources switched off ON PURPOSE. Removing a scraper does not silence its
# alarms: the median check keeps firing until enough zero runs dilute the
# window, and the registry below never forgets a source at all - HiringCafe
# was disabled on 2026-09-04 and still raised a warning in every digest a
# month later. A warning that is always there teaches the reader to skip the
# warning line, which is the opposite of what it is for. Both checks skip
# these names. Remove a name from this set when its source is re-enabled.
_RETIRED_SOURCES = frozenset({
    "HiringCafe",   # Cloudflare challenge since 2026-09-01; no bot-evasion in this repo
    "SAP",          # generic company-page entry, dead since 2026-09-22 (see config.COMPANY_PAGES)
    "BundDE",       # robots.txt disallows the service.bund.de job search (2026-11-13)
    "Bosch",        # company page disallowed by robots.txt; Bosch stays via SmartRecruiters (2026-11-13)
    "WebSearch",    # duckduckgo_search sent to bing.com/search, disallowed by robots.txt; Brave stays (2026-11-19)
})

# Sources this run left out ON PURPOSE (2026-12-04, source_cadence.py and
# web_search.py): Brave while it is switched off, the slow sources between
# their reads, the web search once its date has passed or its cap is spent.
# Set by node_scrape for its run. The three checks below skip them, and a run
# that left a source out (run_stats "sources_skipped") is no zero for it.
_SKIPPED_SOURCES: frozenset = frozenset()


def _skipped_in(h) -> set:
    """The sources a run-history line names as left out on purpose."""
    names = h.get("sources_skipped") if isinstance(h, dict) else None
    if isinstance(names, dict):
        return set(names)
    if isinstance(names, list):
        return {n for n in names if isinstance(n, str)}
    return set()


def _dead_source_warnings(history: list[dict], current: dict) -> list[str]:
    """Sources whose history says they deliver, but which have now been at
    zero for _DEAD_RUNS consecutive runs - the silent-death signature."""
    if len(history) < _DEAD_RUNS:
        return []
    import statistics
    warnings = []
    known = set()
    for h in history:
        known.update((h.get("sources") or {}).keys())
    for src in sorted(known):
        if src in _RETIRED_SOURCES or src in _SKIPPED_SOURCES:
            continue
        # Only the runs that asked the source say anything about it.
        read = [h for h in history if src not in _skipped_in(h)]
        if len(read) < _DEAD_RUNS:
            continue
        series = [int((h.get("sources") or {}).get(src, 0)) for h in read]
        med = statistics.median(series)
        if med < _DEAD_MIN_MEDIAN:
            continue
        recent = read[-(_DEAD_RUNS - 1):]
        recent_zero = all(int((h.get("sources") or {}).get(src, 0)) == 0 for h in recent)
        if recent_zero and int(current.get(src, 0)) == 0:
            warnings.append(
                f"Source '{src}' has returned 0 jobs for {_DEAD_RUNS} straight runs "
                f"(historical median {int(med)}) \u2014 probably broken."
            )
    return warnings


# -- A missed email run (2026-12-01) --------------------------------------------
# A run that never starts sends no email and writes no line in the run
# history, and nothing in AWS says so. The next email says it instead. The
# email runs are at 10:00 and 17:00 Berlin time every day, and a run writes
# its record when it ends, about 45 minutes in. From one record to the start
# of the next run there are therefore about 16 hours at most (16.3 in every
# run from 18 to 30 November), 17 on the night the clocks go back; a missed
# run makes it about 23. A wait longer than the limit means a run did not
# start, stopped before writing its record, or started very late, and the
# line names the time of the last record and the start of this run, so the
# reader can tell which. Every record counts, also one whose email failed:
# that run took place. (_previous_run_start skips such runs and measures from
# the start of a run, which on the night the clocks go back already comes to
# 18 hours.) The line goes first in the banner, which shows five lines, and
# the next run repeats it while no email has carried it (nothing to send, or
# the email failed). JOBHUNTER_MISSED_RUN_HOURS sets the limit, 0 or "off"
# switches the line off. Without the afternoon run the normal wait is about
# 23 hours, and the limit must then be raised (26).
_MISSED_RUN_HOURS = 18.0
_MISSED_RUN_PREFIX = "Missed run? "
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _missed_run_hours():
    """The limit in hours, or None when the line is switched off."""
    import math
    raw = os.environ.get("JOBHUNTER_MISSED_RUN_HOURS", "").strip().lower()
    if raw == "off":
        return None
    try:
        hours = float(raw) if raw else _MISSED_RUN_HOURS
    except ValueError:
        return _MISSED_RUN_HOURS
    if not math.isfinite(hours):
        return _MISSED_RUN_HOURS
    return hours if hours > 0 else None


def _berlin_clock(when) -> str:
    """'Mon 30 Nov 17:46 Berlin time'; in UTC if the time-zone data is missing."""
    try:
        from zoneinfo import ZoneInfo
        local, zone = when.astimezone(ZoneInfo("Europe/Berlin")), "Berlin time"
    except Exception:
        from datetime import timezone
        local, zone = when.astimezone(timezone.utc), "UTC"
    return f"{_WEEKDAYS[local.weekday()]} {local.day} {_MONTHS[local.month - 1]} {local:%H:%M} {zone}"


def _missed_run_warnings(history: list[dict], now=None) -> list[str]:
    """A line for the warning banner when the newest run record is older than
    the limit at the start of this run (`now`), and the same lines of the last
    run again when that run sent no email. Nothing for an empty history (the
    first run) or one without a readable time."""
    from datetime import datetime, timezone
    limit = _missed_run_hours()
    if not limit or not history:
        return []
    newest = last = None
    for h in history:
        if not isinstance(h, dict):
            continue
        try:
            ts = datetime.fromisoformat(str(h.get("ts", "")).replace("Z", "+00:00"))
        except Exception:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if last is None or ts > last:
            newest, last = h, ts
    if newest is None:
        return []
    lines = []
    # An email also goes out without rows when jobs got no score (node_notify,
    # 2026-12-01); run_stats records that as scoring.unscored.
    scoring = newest.get("scoring") if isinstance(newest.get("scoring"), dict) else {}
    sent = newest.get("email_ok") is not False and (
        any(isinstance(newest.get(k), int) and newest.get(k) > 0 for k in ("digest", "near", "by_hand"))
        or (isinstance(scoring.get("unscored"), int) and scoring.get("unscored") > 0))
    earlier = newest.get("warnings")
    if not sent and isinstance(earlier, list):
        lines = [w for w in earlier if isinstance(w, str) and w.startswith(_MISSED_RUN_PREFIX)]
    now = now or datetime.now(timezone.utc)
    hours = (now - last).total_seconds() / 3600.0
    if hours > limit:
        lines.append(f"{_MISSED_RUN_PREFIX}The last run record was written on {_berlin_clock(last)}, "
                     f"and this run started on {_berlin_clock(now)}, {int(round(hours))} hours later. "
                     "The email runs are due at 10:00 and 17:00 Berlin time, so a run did not start, "
                     "stopped before its end, or started very late.")
    return list(dict.fromkeys(lines))


# -- Absent-source registry ---------------------------------------------------
# The median alarm above has a blind spot that let THREE sources die silently
# in one week: it judges against the last _HISTORY_WINDOW runs, so a source
# dead for longer than the window - or dead since before a state migration,
# as Arbeitsagentur was (the S3-era history begins 2026-08-10, the very day
# it broke) - has a median of zero and is never even ELIGIBLE for its own
# alarm.
#
# The registry is the long-term memory the window lacks: every source that
# has ever delivered is recorded with a typical volume and the last time it
# delivered anything. A registered source that stays quiet past the grace
# period is flagged regardless of what the recent median says.
_SOURCE_REGISTRY_FILE = Path("source_registry.json")
_REGISTRY_GRACE_HOURS = 36      # ~3 scheduled runs of silence before alarming
_REGISTRY_MIN_TYPICAL = 10      # sources that never delivered much stay quiet


def _load_source_registry() -> dict:
    try:
        raw = storage.read_text(str(_SOURCE_REGISTRY_FILE))
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def _absent_source_warnings_from(registry: dict, current: dict, now=None) -> list[str]:
    """Pure part, testable without storage. `current` maps source -> count
    for THIS run; a registered source missing from it counts as zero."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    out = []
    for src, e in sorted(registry.items()):
        if src in _RETIRED_SOURCES or src in _SKIPPED_SOURCES:
            continue
        if int(e.get("typical", 0)) < _REGISTRY_MIN_TYPICAL:
            continue
        if int(current.get(src, 0)) > 0:
            continue
        try:
            last = datetime.fromisoformat(str(e.get("last_nonzero", "")))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        silent_h = (now - last).total_seconds() / 3600
        if silent_h >= _REGISTRY_GRACE_HOURS:
            out.append(
                f"Source '{src}' has delivered nothing since "
                f"{last.date().isoformat()} (typically ~{int(e['typical'])} "
                f"jobs/run) \u2014 check whether its API or layout changed."
            )
    return out


def _quiet_today(registry: dict, current: dict) -> list[str]:
    """Registered sources that normally deliver but returned nothing in THIS
    run. One empty day is not an alarm (the two checks above wait for three),
    but the digest names them so a quiet source is visible the same day."""
    return sorted(src for src, e in registry.items()
                  if src not in _RETIRED_SOURCES and src not in _SKIPPED_SOURCES
                  and int(e.get("typical", 0)) >= _REGISTRY_MIN_TYPICAL
                  and int(current.get(src, 0)) <= 0)


def _update_source_registry(current: dict) -> None:
    """Record which sources delivered this run. Called for real runs only:
    a dry run must not write state, and health bookkeeping is state."""
    from datetime import datetime, timezone
    try:
        reg = _load_source_registry()
        now = datetime.now(timezone.utc).isoformat()
        for src, n in current.items():
            n = int(n)
            if n <= 0:
                continue
            e = reg.setdefault(src, {"typical": n, "last_nonzero": now})
            # Slow-moving typical: yesterday's spike must not raise the bar
            # a normal day then fails to clear.
            e["typical"] = int(round(0.7 * int(e.get("typical", n)) + 0.3 * n))
            e["last_nonzero"] = now
        storage.write_text(str(_SOURCE_REGISTRY_FILE),
                           json.dumps(reg, ensure_ascii=False, indent=1))
    except Exception as e:
        print(f"  [Registry] could not update source registry: {e}")


def _job_age_days(j: dict):
    """Age of a posting in days from posted_at, or None if unknown/unparseable."""
    from datetime import datetime, timezone
    s = str(j.get("posted_at") or "").strip()
    if not s or s.lower() in ("nan", "none", "nat"):
        return None
    try:
        if "T" in s:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        elif " " in s and ":" in s:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        else:
            # A date with no time (LinkedIn guest cards, JobSpy Indeed,
            # Arbeitsagentur) could be any moment of that day. Ageing it from
            # midnight made yesterday's postings 32h old at the 10:00 run and
            # dropped them; it is aged from the END of its day instead.
            from datetime import timedelta
            dt = (datetime.strptime(s[:10], "%Y-%m-%d")
                  + timedelta(days=1) - timedelta(seconds=1))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    except Exception:
        return None


def _apply_ghost_penalty(scored: list[dict]) -> int:
    """B6: penalise + tag stale postings. Returns how many were flagged."""
    n = 0
    for j in scored:
        age = _job_age_days(j)
        if age is not None and age > _GHOST_AGE_DAYS:
            j["score"] = max(0, j.get("score", 0) - _GHOST_PENALTY)
            j["ghost"] = True
            n += 1
    return n


# Go the language, not the English word (2026-11-13: "go" counted 13% of all
# ads, second only to Python, from "go the extra mile", "go-live" and
# "go-to-market"). Case-sensitive on the original text: golang, Go next to a
# developer word, or Go in a list with another language.
_GO_LANG_RE = re.compile(
    r"(?i:\bgolang\b)"
    r"|\bGo\b(?=\s*(?:\(golang\)|developer|engineer|programmier|programming|backend|microservices?|entwickl))"
    r"|(?:Python|Java|Rust|C\+\+|C#|Kotlin|Scala|TypeScript|JavaScript|Node(?:\.js)?|Ruby|PHP)"
    r"\s*(?:,|/|\bor\b|\band\b|\bund\b|\boder\b)\s*Go\b"
    r"|\bGo\s*(?:,|/|\bor\b|\band\b|\bund\b|\boder\b)\s*"
    r"(?:Python|Java|Rust|C\+\+|C#|Kotlin|Scala|TypeScript|JavaScript|Node|Ruby|PHP)\b")


def _skill_pattern(skill: str):
    """Whole-token match. Plain substring counted "rag" inside "Vertrag",
    "git" inside "digital", "rust" inside "trust" and "scala" inside
    "scalable", which put rag at 43% of all ads."""
    return re.compile(r"(?<![a-z0-9äöüß])" + re.escape(skill.strip()) + r"(?![a-z0-9äöüß])")


def _profile_skill_text() -> str:
    """The loaded candidate profile as lowercase text, for 'is it on the CV'.
    The radar used a hardcoded list that drifted from the real profile and
    reported AWS as a gap although the profile lists it."""
    try:
        import config as _cfg
        parts = [_cfg.CV_PROFILE_AI, _cfg.CV_PROFILE_ML, _cfg.CV_PROFILE_DS, _cfg._CV_SHARED,
                 _cfg.CANDIDATE_FACTS]
        return " ".join(x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
                        for x in parts).lower()
    except Exception:
        return ""


def _skill_radar(jobs: list[dict], top_n: int = 15) -> None:
    """C9: report the most-requested skills across all JDs, flagging CV gaps."""
    from collections import Counter
    counts = Counter()
    patterns = {skill.strip(): _skill_pattern(skill) for skill in _RADAR_SKILLS}
    for j in jobs:
        raw = (j.get("title") or "") + " " + (j.get("description") or "")
        blob = raw.lower()
        for skill, pat in patterns.items():
            if (_GO_LANG_RE.search(raw) if skill == "go" else pat.search(blob)):
                counts[skill] += 1
    profile_text = _profile_skill_text()
    on_cv = {s for s in patterns if s in _CV_SKILLS
             or (profile_text and (re.search(r"\bgolang\b", profile_text) if s == "go"
                                   else patterns[s].search(profile_text)))}
    if not counts:
        return
    total = len(jobs)
    print(f"\n\u2500\u2500 C9 skill-demand radar (across {total} scraped JDs) \u2500\u2500")
    for skill, c in counts.most_common(top_n):
        pct = 100 * c / total
        have = skill in on_cv
        tag = "  ✓ on CV" if have else "  ← GAP (not on CV)"
        bar = "█" * min(int(pct / 2), 40)
        print(f"  {skill:18s} {pct:4.0f}%  {bar}{tag}")
    gaps = [s for s, _ in counts.most_common(top_n) if s not in on_cv]
    if gaps:
        print(f"  Top demand gaps to consider learning: {', '.join(gaps[:6])}")


def _diversify(good: list[dict], cap: int) -> list[dict]:
    """
    A1: build the digest so no single track dominates. Reserve the top
    _TRACK_QUOTA[track] of each track first (in score order), then fill the
    remaining slots by pure score. Preserves overall score ordering within
    the guaranteed set as much as possible.
    """
    by_track: dict[str, list[dict]] = {}
    for j in good:  # good is already score-sorted desc
        by_track.setdefault(j.get("_track", "AI"), []).append(j)

    picked_ids: set[str] = set()
    picked: list[dict] = []
    # Phase 1: quota per track
    for track, quota in _TRACK_QUOTA.items():
        for j in by_track.get(track, [])[:quota]:
            if j["id"] not in picked_ids:
                picked_ids.add(j["id"]); picked.append(j)
    # Phase 2: fill remaining capacity by score
    for j in good:
        if len(picked) >= cap:
            break
        if j["id"] not in picked_ids:
            picked_ids.add(j["id"]); picked.append(j)
    # Return in score order for a clean digest
    picked.sort(key=lambda x: x.get("score", 0), reverse=True)
    return picked[:cap]


# -- Pipeline stages as graph nodes -------------------------------------------
# Each node takes the shared RunState and returns a partial update. They
# delegate to the same functions the linear pipeline used, so scoring,
# filtering and notification keep their existing test coverage; what changed is
# that the stages and their dependencies are now declared rather than implied
# by statement order (see graph.py).


def node_scrape(state: dict) -> dict:
    from datetime import datetime as _dt, timezone as _tz
    run_started = _dt.now(_tz.utc)          # the missed-run line measures to here
    seen = load_seen()
    # The two count files of the jobs kept for a later try, before any site is
    # asked: one that cannot be read stops the run here (2026-12-10, _retry_path).
    retry_reads = _retry_reads_at_start()
    print(f"Previously seen jobs: {len(seen)}")

    # Let JobSpy skip description downloads for postings seen on earlier days.
    import scrapers as _scrapers
    _scrapers.KNOWN_JOB_IDS = set(seen)

    # The LinkedIn lane remembers how far each search has been read (sweep.py)
    # and keeps, from its lists of every student or junior posting, only the
    # cards whose title names tech work: the tech gate, asked of the title.
    import sweep as _sweep
    _sweep.begin()
    _scrapers.TITLE_IS_TECH = lambda title: _is_tech_relevant({"title": title, "description": ""})
    # It asks no job page for a card that node_filter drops on its title alone,
    # whatever its ad says (2026-12-11, scrapers' text gate): the Employment-form
    # filter (read_linkedin_only sets the same). Since later on 2026-12-11 no
    # longer a non-tech, lead, manager or consultant title as well: the Full-time
    # title filter drops such a row only as a full-time one, and its ad can say
    # Werkstudent or Teilzeit ("IT Support (m/w/d)").
    _scrapers.TITLE_FORM_OK = lambda title: _is_eligible_form({"title": title, "source": "linkedin"})
    _scrapers.LINKEDIN_REPORT.clear()
    # The web search's figures and the sources left out on purpose are this
    # run's alone (2026-12-04, web_search.py, source_cadence.py).
    import source_cadence as _cadence
    import web_search as _web
    _web.REPORT.clear()
    _cadence.reset()

    # A second run on the same day asks the boards only for what was published
    # since the previous run started (config.since_last_run_requested).
    import config as _cfg
    _cfg.set_source_window_hours(None)
    if _cfg.since_last_run_requested() and not _cfg.is_catchup():
        # The window is a refinement. Whatever goes wrong while working it out,
        # the run goes on with the normal window instead of stopping.
        try:
            hours = _since_last_run_hours(_load_run_history())
            _cfg.set_source_window_hours(hours)
            if hours is None:
                print("[Window] since_last_run was asked for, but the run history names "
                      "no completed run: normal window")
            else:
                print(f"[Window] since last run: sources that take a time range are asked "
                      f"for the last {_cfg.max_posting_age_hours()} hours")
        except Exception as e:
            _cfg.set_source_window_hours(None)
            print(f"[Window] could not work out the since-last-run window "
                  f"({type(e).__name__}): normal window")

    # The wanted ads still without their text, kept by earlier runs or found by the
    # LinkedIn reads in between, for the lane to begin with (2026-12-25).
    import li_inbox as _li_inbox
    _offer_waiting_texts(seen, _li_inbox.load(skip_ids=set(seen)) if _text_order_on() else [], retry_reads)
    all_jobs = scrape_all()
    _note_lane_misses(bool(state.get("dry_run")))

    from collections import Counter as _Counter
    src_counts = _Counter(j.get("source", "?") for j in all_jobs)
    # The ads a board still lists whose pages an earlier run has read (2026-12-28).
    src_counts.update({source: len(pages) for source, pages in _scrapers.PAGES_BEFORE.items()})
    src_counts = dict(src_counts)
    global _SKIPPED_SOURCES
    skipped = dict(_cadence.SKIPPED)
    _SKIPPED_SOURCES = frozenset(skipped)       # the checks below leave these out
    history = _load_run_history()
    # A missed email run comes first: the banner shows five lines (2026-12-01).
    try:
        health_warnings = _missed_run_warnings(history, run_started)
    except Exception as e:
        print(f"[Missed run] could not read the run history ({type(e).__name__})")
        health_warnings = []
    health_warnings += _dead_source_warnings(history, src_counts)
    # Registry pass: catches sources dead for longer than the history
    # window can see (the failure mode the median check misses).
    # A JobSpy lane that returned nothing is said the same day (2026-11-13):
    # python-jobspy >= 1.2.0 reports a blocked board instead of raising.
    try:
        health_warnings.extend(_scrapers.jobspy_lane_warnings())
        import ba_lists as _ba
        import indeed_lists as _indeed
        health_warnings.extend(_indeed.warnings() + _ba.warnings())
    except Exception:
        pass
    # A LinkedIn search that has gone unread for longer than the freshness
    # rule allows is said in the digest: what it finds later is dropped as old.
    try:
        health_warnings.extend(_scrapers.linkedin_lane_warnings())
        health_warnings.extend(_scrapers.workday_warnings())
    except Exception:
        pass
    _flagged = {w.split("'")[1] for w in health_warnings if "'" in w}
    for w in _absent_source_warnings_from(_load_source_registry(), src_counts):
        if "'" in w and w.split("'")[1] in _flagged:
            continue                    # median check already reported it
        health_warnings.append(w)
    # The internship watchlist is checked by employer, every run. A page that
    # could not be read is reported the same day, with the address to check by
    # hand, instead of after three silent runs.
    run_notes: list[str] = []
    wl = dict(getattr(_scrapers, "WATCHLIST_STATUS", {}) or {})
    wl_ok = [f"{name} {st['kept']} of {st['listed']}" for name, st in wl.items() if st.get("ok")]
    for name, st in wl.items():
        if not st.get("ok"):
            health_warnings.append(
                f"Internship watchlist: {name} could not be read today "
                f"({st.get('error', 'no rows')}). Check by hand: {st.get('url', '')}")
    if wl_ok:
        run_notes.append("Internship watchlist read today (student roles of all listed): "
                         + ", ".join(wl_ok) + ".")
    quiet = _quiet_today(_load_source_registry(), src_counts)
    run_notes.append(f"Sources that delivered today: {len(src_counts)}."
                     + (f" Usually active but empty today: {', '.join(quiet)}." if quiet else "")
                     + (f" Left out on purpose: {_cadence.note(skipped)}." if skipped else ""))
    web_line = _web.email_line(dict(_web.REPORT))
    if web_line:
        run_notes.append(web_line)
    if _cfg.source_window_narrowed():
        run_notes.append("Second run of the day: the job boards were asked only for postings "
                         f"of the last {_cfg.max_posting_age_hours()} hours.")
    try:
        import ba_lists as _ba
        import indeed_lists as _indeed
        run_notes.extend(n for n in (_scrapers.linkedin_lane_note(), _indeed.note(), _ba.note()) if n)
    except Exception:
        pass
    try:
        # Once a week the pipeline is held against a list made by others (2026-12-28).
        import coverage_check as _coverage
        _coverage.REPORT.clear()
        if _coverage.due(not _cfg.source_window_narrowed()):
            _coverage.check(all_jobs, lambda title: _text_rank(title) <= 1 and not _senior_by_title({"title": title})
                            and _is_eligible_form({"title": title, "source": ""}))
            if _coverage.note():
                run_notes.insert(0, _coverage.note())
    except Exception as e:
        print(f"[Coverage] the weekly check could not be made ({type(e).__name__})")
    for n in run_notes:
        print(f"NOTE: {n}")
    for w in health_warnings:
        print(f"WARNING: {w}")

    before = len(all_jobs)
    # Jobs still waiting for a score that no source lists now (2026-12-04),
    # after the source counts, which they must not inflate. The same for the
    # rows still waiting for their ad text (2026-12-09, follow-up).
    score_read: dict = {}
    all_jobs = all_jobs + _score_retry_rows(seen, all_jobs, score_read, retry_reads)
    body_read: dict = {}
    all_jobs = all_jobs + _body_retry_rows(seen, all_jobs, body_read, retry_reads)
    all_jobs = _dedup_cross_source(all_jobs)
    after = len(all_jobs)
    print(f"Cross-source dedup: merged {before} jobs, {after} after dedup")

    out = {"seen": seen, "all_jobs": all_jobs, "src_counts": src_counts,
           "health_warnings": health_warnings, "run_notes": run_notes,
           "scraped": before, "deduped": after,
           "web_search": dict(_web.REPORT), "sources_skipped": skipped,
           "source_marks": _cadence.run_marks(), "retry_reads": retry_reads,
           "retry_rows_back": {"score": list(score_read.get("back") or []),
                               "body": list(body_read.get("back") or [])}}
    if body_read.get("unread"):
        # Nothing of them is lost (2026-12-10, _body_retry_rows), but a file
        # that keeps failing would hold them back: the email says so.
        line = ("The jobs kept for a later try because their ad text could not be fetched could not be read "
                "in this run: they and their counts are kept for the next run.")
        print(f"WARNING: {line}")
        out["health_warnings"] = list(out["health_warnings"]) + [line]
        out["body_rows_unread"] = True
    if score_read.get("unread"):
        # The same for the jobs the model gave no score (2026-12-10, _score_retry_update).
        line = ("The jobs kept for a later try because the model gave them no score could not be read in this "
                "run: they and their counts are kept for the next run.")
        print(f"WARNING: {line}")
        out["health_warnings"] = list(out["health_warnings"]) + [line]
        out["score_rows_unread"] = True
    return out


# Every job a filter dropped and every job the scorer judged, for this run.
# Written to audit_<date>.jsonl by node_persist. Until 2026-11-11 a run kept
# three example titles per filter and no score below the send threshold, so
# "18 of 19 scored under 35" could not be explained after the fact.
_RUN_AUDIT: list[dict] = []


def _audit_row(j: dict, stage: str, **extra) -> dict:
    row = {"stage": stage, "id": j.get("id", ""), "title": (j.get("title") or "")[:160],
           "company": (j.get("company") or "")[:80], "location": (j.get("location") or "")[:80],
           "source": j.get("source", ""), "form": j.get("_form", ""),
           "where": j.get("_where", ""), "url": j.get("url", ""),
           "seen_on": ",".join(j.get("_seen_on") or [j.get("source", "")])}
    if j.get("_origin"):                    # where the open index found it (2026-12-27)
        row["origin"] = j["_origin"]
    row.update(extra)
    return row


def _write_audit() -> None:
    """Append this run's audit rows to audit_<date>.jsonl. Never raises."""
    if not _RUN_AUDIT:
        return
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    name = f"audit_{now.date().isoformat()}.jsonl"
    try:
        existing = storage.read_text(name) or ""
        if existing and not existing.endswith("\n"):
            existing += "\n"
        stamp = now.isoformat(timespec="seconds")
        lines = [json.dumps({**r, "run": stamp}, ensure_ascii=False) for r in _RUN_AUDIT]
        storage.write_text(name, existing + "\n".join(lines) + "\n")
        print(f"  [Audit] {len(lines)} dropped/scored jobs recorded in {name}")
    except Exception as e:
        print(f"  [Audit] could not write the audit file: {type(e).__name__}")


# -- The place of a row whose page is not the ad (2026-12-11, follow-up) ----------------
# The page check can read a real ad as a list of jobs (a block of similar jobs at its
# end) or as a menu; the row then keeps its snippet only (_page_not_ad, see
# _web_rows_by_hand). Judged on that snippet, an English working-student ad in Berlin
# whose page says "100% remote within Germany" was dropped for good by the focus-area
# rule and marked seen, while the same row with its page text was kept. The text read
# from the page is kept on the row (_page_text) and read after the snippet by the place
# checks: the Location filter keeps a row that passes on its snippet or on snippet and
# page text (a foreign town that a list of other jobs names drops nothing), and the
# remote, hybrid and North Rhine-Westphalia tags and the focus-area rule read both,
# which can only keep more. Every other check reads the snippet alone: the page may well
# be a list of other jobs. A row on the list to check by hand costs a look; a wanted job
# dropped is lost. JOBHUNTER_WEB_AD_CHECK=off reads the snippet alone, as on 10 December.
_WHERE_TAGS = ("_where", "_belt", "_nrw", "_where_rank", "_where_unknown", "_relocate")


def _with_page_text(j: dict) -> dict:
    """The row as the place checks read it (see above): with the text its page gave
    after its snippet, when it has such a text; else the row itself."""
    page = j.get("_page_text")
    if not isinstance(page, str) or not page.strip() or not _page_check_on():
        return j
    return dict(j, description=f"{j.get('description') or ''}\n{page}")


def _attendable_with_page(j: dict) -> bool:
    """The Location filter on the snippet, or on snippet and page text (see above)."""
    if _is_attendable_from_germany(j):
        return True
    view = _with_page_text(j)
    return view is not j and _is_attendable_from_germany(view)


def _tag_where_with_page(j: dict) -> dict:
    """_tag_where on snippet and page text (see above). Mutates and returns j."""
    view = _with_page_text(j)
    _tag_where(view)
    if view is not j:
        j.update({k: view[k] for k in _WHERE_TAGS if k in view})
    return j


def _in_focus_with_page(j: dict) -> bool:
    """_is_in_focus_area on snippet and page text (see above), j tagged before. The
    rule looks for a town of the region in the first 4,000 characters of a text; since
    2026-12-17 the end of a longer text of snippet and page is read too."""
    view = _with_page_text(j)
    ok = _is_in_focus_area(view)
    if view is not j:
        ok = ok or _is_in_focus_area(dict(view, description=view["description"][-4000:]))
        j.update({k: view[k] for k in ("_where_unknown", "_relocate") if k in view})
    return ok


def _page_not_ad_english(j: dict) -> bool:
    """The English filter for a row whose page is not the ad (see _web_rows_by_hand):
    its snippet or summary is judged as any text, except that one demanding German
    above the candidate's level is dropped (the scorer's German check, which these
    rows never meet) and one too short to judge is kept for the list to check by hand."""
    body = j.get("description") or ""
    if _requires_fluent_german(body.lower(), body):
        try:
            demand = _german_demand_words(body.lower())
        except Exception:
            demand = ""
        j["_drop_note"] = f"{demand or 'German above the candidate level demanded'} (snippet; its page is not the ad)"
        return False
    if len(re.findall(r"[a-zäöüß]+", body.lower())) < _BODY_MIN_WORDS:
        return True
    return _is_english_friendly(j)


# -- A LinkedIn row waits for its text before the Full-time title filter (2026-12-11) ----
# A LinkedIn card carries a title and a place; the ad text comes from the job page,
# asked by the lane or, for a card it handed over without it, by the later text fetch
# (_fill_missing_bodies). The Full-time title filter ran before that fetch and read the
# form from the title alone, so a card whose title names no form counted as full-time
# and was dropped for good when its title names no tech work ("IT Support (m/w/d)"),
# also when its ad says Werkstudent: "IT-Service-Mitarbeiter (m/w/d)", a working-student
# ad, was emailed at 60 on 10 December only because the lane had read its page. Since
# 11 December a lane that ends on a refusal (10 of the 12 runs of 10 and 11 December)
# hands every card still without text over. Now such a row (from LinkedIn, without ad
# text, full-time by its title alone, and no full-time word in the title, which no text
# could overturn) passes the filter untouched; the text fetch asks its page, after the
# wait LinkedIn is owed, and the filter judges it once the text has come, with its form
# read again from the text. Still without its text it waits as rows wait before the
# Tech-relevance and Focus-area filters (_rows_wait_for_text_on), and when its attempts
# end the filter judges it on its title (_by_hand_kept). JOBHUNTER_FORM_WAITS_FOR_TEXT=off
# judges it on its title before the fetch, as on 10 December.
# 2026-12-17: a card waits only when the LinkedIn lane's own title screen would ask its page
# (filters.title_is_worth_fetching). Without it "Head of Applied Science", "Office
# Manager*in (m/w/d)" and the like, which the lane never asks, were asked by the text fetch,
# and again in every run while LinkedIn refused; they are judged on their title at once now,
# as on 10 December. The text fetch asks at most _FORM_PAGES_MAX waiting cards a run, the
# oldest first, and body_retry_jobs.json keeps at most _FORM_ROWS_MAX of them, after every
# other row.
def _form_waits_on() -> bool:
    return os.environ.get("JOBHUNTER_FORM_WAITS_FOR_TEXT", "on").strip().lower() != "off"


def _form_waits_for_text(j: dict) -> bool:
    """Does the row wait for its text before the Full-time title filter (see
    above)? Such a row is marked (_form_waits)."""
    if (j.get("source") == "linkedin" and j.get("_form") == "full-time" and not j.get("_by_hand")
            and _without_ad_text(j) and not _RE_FULL_TIME.search(j.get("title") or "")
            and _filters.title_is_worth_fetching(j.get("title") or "")):
        j["_form_waits"] = True
        return True
    return False


def _by_hand_kept(rows: list[dict]) -> list[dict]:
    """The checks a title and a place can pass, for rows known by nothing
    else: tech work in the title, a place in Germany, and inside the focus
    area. A row without text counts as on-site, so that means North
    Rhine-Westphalia and the Bonn belt. Since 2026-12-11 the place checks also
    read the text a page gave that is not the ad (_with_page_text), and a
    LinkedIn row that waited for its text before the Full-time title filter
    (_form_waits) must pass that filter on its title."""
    kept = []
    for j in rows:
        if j.get("_form_waits") and not _fulltime_title_ok(j):
            why = "Full-time title filter"
        elif not _is_tech_relevant(j):
            why = "Tech-relevance filter"
        elif not _attendable_with_page(j):
            why = "Location filter"
        else:
            _tag_where_with_page(j)
            why = "" if _in_focus_with_page(j) else "Focus-area filter"
        if why:
            _RUN_AUDIT.append(_audit_row(j, "filter", filter=why, why="known by title only"))
        else:
            kept.append(j)
    return kept


# -- An ad's text against the emailed ones (2026-12-28, ad_texts.py) ---------------------
# After every other filter, on the few ads that are left: an ad of the series of
# invented employers goes, a copy of an emailed ad goes, and copies of one ad in this
# run become one row before the model is paid for each. The texts of the emailed ads are
# in postings_<date>.jsonl; the last _EMAILED_TEXT_DAYS of them are read. What was left
# out is said in one line of the email, the first kind with its links, as a rule about
# texts can be wrong about an ad.
_EMAILED_TEXT_DAYS = 45
_LEFT_OUT_NAMED = 4          # of each kind in that line


def _emailed_texts(today=None) -> list[dict]:
    """The emailed ads of the last weeks with what their texts are compared by, newest
    first. Empty when they cannot be read: this check is a refinement, and the memory of
    employers and titles has blocked what it knows by now."""
    from datetime import datetime, timedelta, timezone
    import ad_texts
    day = today or datetime.now(timezone.utc).date()
    out: list[dict] = []
    try:
        for back in range(_EMAILED_TEXT_DAYS + 1):
            for line in reversed((storage.read_text(f"postings_{day - timedelta(days=back)}.jsonl") or "").splitlines()):
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("description"):
                    out.append({"rec": rec, "text": ad_texts.ad_text(rec), "ident": _ident(rec, day.toordinal())})
    except Exception as e:
        print(f"[Repeats] the texts of the emailed ads could not be read ({type(e).__name__}): "
              "no comparison by text in this run")
        return []
    return out


def _another_town(j: dict, earlier: dict) -> bool:
    """The same ad for another town is another job (the owner's rule, _other_site_on),
    also when its text names the first town alone: that can be the head office."""
    if not _other_site_on():
        return False
    here, there = (_site_towns(_named_places(str(a.get("title") or ""), str(a.get("location") or ""))
                               | _near_towns(str(a.get("location") or ""))) for a in (j, earlier))
    if not here or not there or here & there:
        return False
    # "Hannover-Stöcken" is in Hannover
    return not any(a.startswith(f"{b}-") or b.startswith(f"{a}-") for a in here for b in there)


def _copy_of(j: dict, text, ident, others: list[dict]) -> dict | None:
    """The first of `others` (as _emailed_texts gives them) that `j` is a copy of."""
    import ad_texts
    for o in others:
        if ad_texts.same_ad(text, o["text"], _same_employer(ident, o["ident"])) and not _another_town(j, o["rec"]):
            return o["rec"]
    return None


def _ad_name(j: dict) -> str:
    return f"{str(j.get('title') or '?')[:70]} at {str(j.get('company') or '?')[:40]}"


def _text_checks(jobs: list[dict], apply_filter) -> tuple[list[dict], list[str]]:
    """The checks above on the jobs that passed every filter. Returns (the jobs left, the
    lines for the email)."""
    from datetime import date as _date
    import ad_texts
    lines: list[str] = []

    def more(items):
        return f" and {len(items) - _LEFT_OUT_NAMED} more" if len(items) > _LEFT_OUT_NAMED else ""

    if jobs and ad_texts.invented_on():
        hits = [j for j in jobs if ad_texts.invented_series(j.get("description") or "")]
        for j in hits:
            j["_drop_note"] = "remote from anywhere in Germany, a team hours away and German benefits: the series"
        marked = {id(j) for j in hits}
        jobs = apply_filter(jobs, lambda j: id(j) not in marked, "Invented-employer filter (one text pattern, many names)")
        if hits:
            lines.append(f"Left out {len(hits)} ad{'' if len(hits) == 1 else 's'} of the series by employers that do not "
                         "seem to exist: "
                         + "; ".join(f"{_ad_name(j)} {j.get('url') or ''}".strip() for j in hits[:_LEFT_OUT_NAMED])
                         + more(hits) + ".")
    if not jobs or not ad_texts.repeats_on():
        return jobs, lines
    emailed = _emailed_texts()
    today = _date.today().toordinal()
    mine = {id(j): {"rec": j, "text": ad_texts.ad_text(j), "ident": _ident(j, today)} for j in jobs}
    repeats: list[dict] = []

    def not_a_copy(j: dict) -> bool:
        rec = _copy_of(j, mine[id(j)]["text"], mine[id(j)]["ident"], emailed)
        if rec is None:
            return True
        j["_drop_note"] = (f"the text of {_ad_name(rec)} ({rec.get('source') or '?'}), "
                           f"emailed {str(rec.get('archived_at') or '')[:10]}")
        repeats.append(j)
        return False

    jobs = apply_filter(jobs, not_a_copy, "Repeat filter (the text of an emailed ad under another name)")
    if repeats:
        lines.append(f"Left out {len(repeats)} cop{'y' if len(repeats) == 1 else 'ies'} of jobs you already got, under "
                     "another name: " + "; ".join(_ad_name(j) for j in repeats[:_LEFT_OUT_NAMED]) + more(repeats) + ".")
    # Copies of one ad within the run: one row, the best copy of them (_better_copy).
    groups: list[list[dict]] = []
    for j in jobs:
        for g in groups:
            if _copy_of(j, mine[id(j)]["text"], mine[id(j)]["ident"], [mine[id(g[0])]]) is not None:
                g.append(j)
                break
        else:
            groups.append([j])
    kept_jobs = []
    for g in groups:
        kept = g[0]
        for j in g[1:]:
            if _better_copy(j, kept):
                kept = j
        if len(g) > 1:
            _merge_copies(kept, g)
            for c in g:
                if c is not kept:
                    _RUN_AUDIT.append(_merged_audit_row(c, kept, "the same ad text in one run"))
            print(f"[Repeats] {_ad_name(kept)}: {len(g)} copies of one ad in this run, one row")
        kept_jobs.append(kept)
    return kept_jobs, lines


def node_filter(state: dict) -> dict:
    _RUN_AUDIT.clear()
    # The retry files the start of the run could not read are read now; a read
    # that fails stops the run before anything is scored, sent or written
    # (2026-12-10, _retry_reads_for_run). Every later step uses what was read.
    retry_reads = _retry_reads_for_run(state)
    state = dict(state, retry_reads=retry_reads)
    seen, all_jobs = state["seen"], state["all_jobs"]
    # A copy merged into another before the filters (_dedup_cross_source) is
    # marked seen with it by node_persist: its row names the copy it went with
    # (2026-12-04). A copy seen in an earlier run left its trace then.
    for j in all_jobs:
        for c in j.get("_merged_from") or []:
            if c.get("id") and c["id"] not in seen:
                _RUN_AUDIT.append(_merged_audit_row(c, j, "merged before the filters"))
    new_jobs = [j for j in all_jobs if j["id"] not in seen]
    print(f"New (unseen) jobs: {len(new_jobs)}")

    from collections import Counter, defaultdict
    drop_by_filter_track: dict = defaultdict(Counter)

    def _apply_filter(jobs: list[dict], fn, label: str) -> list[dict]:
        kept, dropped = [], []
        for j in jobs:
            if fn(j):
                j.pop("_drop_note", None)
                kept.append(j)
            else:
                dropped.append(j)
                drop_by_filter_track[label][_classify_track(j)] += 1
                # The words a text rule tripped on, when the rule left them.
                note = j.pop("_drop_note", "")
                _RUN_AUDIT.append(_audit_row(j, "filter", filter=label.split(" (")[0],
                                             **({"why": note[:200]} if note else {})))
        if dropped:
            print(f"[{label}] dropped {len(dropped)} jobs, e.g.:")
            for ex in dropped[:3]:
                print(f"  - {ex.get('title', '')[:90]} @ {ex.get('company', '')}")
        else:
            print(f"[{label}] dropped 0 jobs")
        print(f"After {label}: {len(kept)}")
        return kept

    # Already emailed under another URL? (Adzuna re-mints links daily.)
    # Every run blocks everything EVER emailed, not only the 30-day memory.
    # The owner's rule is "no repeated jobs, ever", and a 30-day memory broke
    # it whenever a still-open posting came back under a new id: a scraper
    # change on 2026-10-05 gave two Bayer internships (emailed 08-21 and
    # 09-04) new links, and the dry run would have sent both again.
    blocked = set(load_digested())
    ever = _ever_shown_keys()
    print(f"[Emailed memory] blocking {len(blocked | ever)} company+title keys "
          f"({len(ever)} from the full emailed log, {len(blocked)} from the 30-day memory)")
    blocked |= ever
    blocked_loose = {_loose_from_key(k) for k in blocked}
    ever_urls = _ever_shown_url_hashes()
    # ...and the roles listed by hand before, which only stop a second listing
    # by hand (2026-12-11, _by_hand_once).
    memory = _by_hand_memory_on()
    listed_by_hand = _by_hand_listed() if memory else {}
    # The same job under another name, in another language or at another site
    # (2026-12-01): the identity of _dedup_cross_source, on top of the keys.
    # The log is read first: a storage outage still stops the run, as above.
    emailed_as = None
    sites = None                              # the place rule (2026-12-04), see _other_site_on
    if _same_job_on():
        records = _ever_shown_records()
        try:
            if _other_site_on():
                key_sites = _emailed_sites(records)
                loose_sites: dict = {}
                for k in blocked:
                    loose_sites.setdefault(_loose_from_key(k), []).extend(key_sites.get(k) or [(None, None)])
                sites = (key_sites, loose_sites, _emailed_identity_sites(records))
            else:
                emailed_as = _emailed_identity(blocked, records)
        except Exception as e:                # the keys above still block
            sites = None
            print(f"[Emailed memory] same-job test off for this run: {type(e).__name__}")

    def _same_job_emailed(j: dict) -> str:
        try:
            return emailed_as(j) if emailed_as else ""
        except Exception:
            return ""

    def _another_site(j: dict):
        """None: emailed before, block. False: not emailed. A list of earlier
        sites: the same role was emailed for other towns only."""
        key_sites, loose_sites, identity = sites
        # ...with the town after "bei" and the like (2026-12-11, _near_towns).
        here = _site_towns(_named_places(j.get("title") or "", j.get("location") or "")
                           | _near_towns(j.get("location") or ""))
        found, checks = [], []
        if _digest_key(j) in blocked:
            checks.append((key_sites.get(_digest_key(j)), here, ""))
        if _loose_key(j) in blocked_loose:
            checks.append((loose_sites.get(_loose_key(j)), here, ""))
        for e in j.get("_also") or []:
            if not isinstance(e, dict):
                continue
            copy_note = f"emailed before as its copy from {e.get('source') or '?'}"
            if _url_hash(e) in ever_urls:
                j["_drop_note"] = copy_note
                return None
            key = str(e.get("key") or "")
            copy_here = _site_towns(_place_keys(str(e.get("location") or ""))
                                    | _near_towns(str(e.get("location") or "")))
            if key in blocked:
                checks.append((key_sites.get(key), copy_here, copy_note))
            elif key and _loose_from_key(key) in blocked_loose:
                checks.append((loose_sites.get(_loose_from_key(key)), copy_here, copy_note))
        try:
            for places, label, site in identity(j):
                checks.append(([(places, site)], here, f"same job as {label}"))
        except Exception:
            pass                              # the keys still block
        for sources, where, why in checks:
            earlier = _site_verdict(sources, where)
            if earlier is None:
                if why:
                    j["_drop_note"] = why
                return None
            found += [s for s in earlier if s and s not in found]
        return found[:3] if found else False

    def _not_emailed(j: dict) -> bool:
        if sites is not None:
            if _url_hash(j) in ever_urls:
                return False
            earlier = _another_site(j)
            if earlier is None:
                return False
            if earlier:
                j["_other_site"] = earlier
                print(f"  [Emailed memory] {(j.get('title') or '')[:60]} @ {(j.get('company') or '')[:30]}: "
                      f"the same role was emailed for {earlier[0]['towns']} ({earlier[0]['date']}); "
                      f"this ad is for {j.get('location') or 'another site'}, so it goes on")
            return True
        if (_digest_key(j) in blocked or _loose_key(j) in blocked_loose
                or _url_hash(j) in ever_urls):
            return False
        # ...nor under the key or link of a copy merged into it: the copy kept
        # can be another one than in an earlier run, and a saved key must go
        # on blocking the job it blocked.
        for e in j.get("_also") or []:
            key = str(e.get("key") or "")
            if (key in blocked or (key and _loose_from_key(key) in blocked_loose)
                    or _url_hash(e) in ever_urls):
                j["_drop_note"] = f"emailed before as its copy from {e.get('source') or '?'}"
                return False
        match = _same_job_emailed(j)
        if match:
            j["_drop_note"] = f"same job as {match}"
        return not match
    new_jobs = _apply_filter(new_jobs, _not_emailed, "Already-digested filter (company+title)")
    # Stale postings never reach the digest; the whole point is applying fast.
    # Ads carried over for a body or score retry were fresh when first found.
    retrying = _body_retry_ids(retry_reads) | _score_retry_ids(retry_reads)
    # ...and every kept row that came back, as its row or as a source's fresh
    # row, also one whose count is missing (2026-12-10, _score_retry_rows,
    # _body_retry_rows), also when another copy of the job is kept and the kept
    # row is merged into it (below). The score side follows
    # JOBHUNTER_SCORE_RETRY_EXEMPT, as _score_retry_ids does.
    back = state.get("retry_rows_back") or {}
    if isinstance(back, dict):
        retrying |= set(back.get("body") or ())
        if os.environ.get("JOBHUNTER_SCORE_RETRY_EXEMPT", "on").strip().lower() != "off":
            retrying |= set(back.get("score") or ())
    # ...also when this run keeps another copy of the job and merges the
    # retried one into it (_dedup_cross_source): the retry files hold the id of
    # the copy kept in the earlier run (2026-12-02).
    retrying |= {j["id"] for j in new_jobs if retrying.intersection(j.get("_merged_ids") or ())}
    # ...and a row kept for its ad text, also one waiting for the list to check
    # by hand, which has no count left (2026-12-09, follow-up).
    retrying |= {j["id"] for j in new_jobs if j.get("_body_kept")}
    new_jobs = _apply_filter(new_jobs, _index_row_is_tech,
                             "Whole-list filter (tech work in the title, the index's mark or the text)")
    # An ad that is new on a board read before is new, whatever date it prints.
    _, over_the_limit = _mark_new_on_read_boards(new_jobs, retrying)
    new_jobs = _apply_filter(new_jobs, lambda j: j["id"] in retrying or _fresh_or_noted(j),
                             f"Freshness filter (<={_MAX_POSTING_AGE_HOURS}h or unknown)")
    new_jobs = _apply_filter(new_jobs, _is_eligible_form,
                             "Employment-form filter (any form except thesis, Ausbildung, PhD, freelance)")
    new_jobs = _apply_filter(new_jobs, _web_row_is_one_ad,
                             "Web-search page filter (search results and job lists)")
    for j in new_jobs:
        j["_form"] = _job_form(j)
    # A LinkedIn row without its ad text whose title names no form passes until
    # its text has come or its attempts end (2026-12-11, _form_waits_for_text).
    form_waits = _form_waits_on()
    new_jobs = _apply_filter(new_jobs, lambda j: _fulltime_title_ok(j) or (form_waits and _form_waits_for_text(j)),
                             "Full-time title filter (tech work named in the title)")
    # Fetch the full ad for stub bodies BEFORE the tech gate and the language
    # test, so neither judges an English ad on a two-line snippet. Ids whose
    # body could not be fetched are remembered for node_persist.
    # Rows known by title, place and link only, because their site refuses
    # the page to a program (DLR's bot defence since 2026-11-17,
    # scrapers._rmk_stub). They leave the chain here: asking for the page
    # again is what the site refused, and every check after this one reads
    # the ad text. They go to the digest as a list to check by hand, without
    # a score, once they have passed what a title and a place can pass.
    # A web-search or Brave row whose page is not the ad stays (2026-12-11,
    # _page_not_ad): it takes the checks below on its snippet, and the text
    # fetch leaves it out.
    by_hand = [j for j in new_jobs if j.get("_by_hand")]
    new_jobs = [j for j in new_jobs if not j.get("_by_hand")]
    if _text_order_on():
        # No page is asked for a title the Senior-title filter below drops whatever
        # the ad says (2026-12-25, _senior_by_title).
        new_jobs = _apply_filter(new_jobs, lambda j: not (_without_ad_text(j) and _senior_by_title(j)),
                                 "Senior-title filter (before the text fetch)")
    body_unresolved = _fill_missing_bodies(new_jobs)
    # A row still without its text waits for it before the two checks that
    # read the text (2026-12-10, _rows_wait_for_text_on).
    waits = _rows_wait_for_text_on()
    # The rows that waited for their text before the Full-time title filter
    # (2026-12-11, _form_waits_for_text): with it, their form is read again and
    # the filter judges them; still without it they wait as rows wait before the
    # two checks below (without that waiting the filter judges them on their
    # title now), and when their attempts end it judges them on their title
    # (_by_hand_kept).
    waited = [j for j in new_jobs if j.get("_form_waits")]
    if waited:
        for j in waited:
            if not j.get("_body_unresolved"):
                j.pop("_form_waits", None)
                j["_form"] = _job_form(j)
        judged = {id(j) for j in waited if not (waits and j.get("_form_waits"))}
        new_jobs = _apply_filter(new_jobs, lambda j: id(j) not in judged or _fulltime_title_ok(j),
                                 "Full-time title filter (tech work named in the title, after the text fetch)")
    new_jobs = _apply_filter(new_jobs, lambda j: (waits and j.get("_body_unresolved")) or _is_tech_relevant(j),
                             "Tech-relevance filter (CV keywords)")
    # A row whose page is not the ad is judged on its snippet and on the text its
    # page gave as well (2026-12-11, _with_page_text): a real ad read as a list
    # of jobs is not dropped for its place.
    new_jobs = _apply_filter(new_jobs, _attendable_with_page, "Location filter (Germany-attendable)")
    # Every job is labelled REMOTE / HYBRID / ON-SITE plus belt/NRW here, then
    # the focus-area rule keeps remote + hybrid anywhere in Germany and
    # on-site only in NRW or the Bonn belt (owner, 2026-09-07).
    for j in new_jobs:
        _tag_where_with_page(j)
    new_jobs = _apply_filter(new_jobs, lambda j: (waits and j.get("_body_unresolved"))
                             or (_in_focus_with_page(j) if j.get("_page_text") else _is_in_focus_area(j)),
                             "Focus-area filter (remote/hybrid DE, on-site NRW+Bonn)")
    by_hand = _by_hand_kept(by_hand)
    # The email lists the first 15 of them (notifier._BY_HAND_MAX). The rest
    # wait for the next email: node_persist leaves them out of seen_jobs, so
    # a role is never marked as seen without having been listed.
    import notifier as _notifier
    by_hand_later = by_hand[_notifier._BY_HAND_MAX:]
    if by_hand:
        # Since 2026-12-11 the rows that wait for the next email are named after the
        # list's final order (below): counted here, before rows are added and
        # ordered, they were not the ones that waited.
        print(f"[By hand] {len(by_hand)} roles are listed by title only "
              + ("(no ad text):" if memory else "(the site refuses the page):"))
        for j in by_hand[:5]:
            print(f"  - {j.get('title', '')[:90]} @ {j.get('company', '')} ({j.get('location', '')})")
        if by_hand_later and not memory:
            print(f"  {len(by_hand_later)} of them wait for the next email "
                  f"({_notifier._BY_HAND_MAX} are listed in one email)")
    # Rows still without their own ad text have passed every check that does
    # not need it (since 2026-12-10 the Tech-relevance and Focus-area filters
    # wait for the text too): they are kept whole for the next runs (the English
    # filter below drops them for this run), and those whose attempts end in
    # this run go to the list to check by hand instead of being dropped, once
    # they pass the checks of title and place (2026-12-09, follow-up,
    # _body_retry_rows, _rows_wait_for_text_on).
    text_retry = _text_waiting(new_jobs, body_unresolved, state, all_jobs)
    if text_retry.get("by_hand"):
        ended = set(text_retry["by_hand"])
        moved = [j for j in new_jobs if j.get("id") in ended]
        new_jobs = [j for j in new_jobs if j.get("id") not in ended]
        if waits:
            # They waited for their text past the checks that read it: now the
            # checks a title and a place can pass decide (2026-12-10).
            listed = _by_hand_kept(moved)
            text_retry["dropped"] = [j["id"] for j in moved if not any(j is k for k in listed)]
            text_retry["by_hand"] = [j["id"] for j in listed]
            if text_retry["dropped"]:
                print(f"[By hand] {len(text_retry['dropped'])} roles whose ad text could not be fetched in their "
                      "last attempt fail the checks of title and place: dropped")
            moved = listed
        for j in moved:
            j["_text_note"] = _TEXT_BY_HAND_NOTE
        by_hand = moved + list(by_hand)
        print(f"[By hand] {len(moved)} roles whose ad text could not be fetched in their last attempt "
              "go to the list to check by hand:")
        for j in moved[:5]:
            print(f"  - {j.get('title', '')[:90]} @ {j.get('company', '')} ({j.get('url', '')})")
    if text_retry.get("waiting"):
        ended_now = len(text_retry.get("by_hand") or []) + len(text_retry.get("dropped") or [])
        print(f"[Body retry] {len(text_retry['waiting']) - ended_now} rows without their ad text "
              + ("wait for it: " if waits else "passed every check before the English filter: ")
              + "kept for the next runs")
    # A row whose page is not the ad: its snippet, except that one too short to judge
    # stays and one demanding German above the candidate's level goes (2026-12-11,
    # _page_not_ad_english).
    new_jobs = _apply_filter(new_jobs, lambda j: _page_not_ad_english(j) if _page_not_ad(j) else _is_english_friendly(j),
                             "English filter (ad must read as English)")
    new_jobs = _apply_filter(new_jobs, _no_experience_overload, "ExperienceFilter (>=2 years)")
    new_jobs = _apply_filter(new_jobs, _not_fulltime_senior, "Senior-title filter")
    new_jobs = _apply_filter(new_jobs, _no_masters_required, "MastersFilter")
    left_out: list[str] = []
    try:
        new_jobs, left_out = _text_checks(new_jobs, _apply_filter)
    except Exception as e:                    # a repeated row, never a lost run
        print(f"[Repeats] the checks of the ad texts stopped in this run ({type(e).__name__}): the jobs go on without them")
    # Web-search rows with too little text to judge are listed by hand after
    # every check, not scored (2026-12-01, _web_rows_by_hand), and since
    # 2026-12-11 every web-search or Brave row whose page is not the ad.
    new_jobs, by_hand = _web_rows_by_hand(new_jobs, by_hand)
    if memory:
        # The rows that waited for this email first, then those whose ad text could
        # not be fetched; a role listed by hand before, or twice in this list, once
        # (2026-12-11, _by_hand_once). Then the first 15 are taken.
        by_hand = _by_hand_once(by_hand, listed_by_hand)
    else:
        # Rows whose ad text could not be fetched come first: no source brings them
        # back, while a site that refuses its pages lists its rows again (2026-12-09,
        # follow-up).
        by_hand = ([j for j in by_hand if j.get("_text_note")]
                   + [j for j in by_hand if not j.get("_text_note")])
    by_hand_later = by_hand[_notifier._BY_HAND_MAX:]
    if memory and by_hand_later:
        # Each row that waits is named, with its host: it is kept whole and comes
        # first in the next email (_body_retry_rows_update).
        import urllib.parse as _up
        print(f"[By hand] {len(by_hand)} roles to check by hand, {len(by_hand_later)} of them wait for the next "
              f"email ({_notifier._BY_HAND_MAX} are listed in one email):")
        for j in by_hand_later:
            print(f"  - {str(j.get('title') or '')[:90]} @ {j.get('company') or ''} "
                  f"({_up.urlsplit(str(j.get('url') or '')).netloc or '?'})")
    text_warnings = []
    by_hand_text = sum(1 for j in by_hand if j.get("_text_note"))
    if by_hand_text > _TEXT_BY_HAND_WARN:
        text_warnings.append(
            f"{by_hand_text} jobs are in the list to check by hand because their ad text could not be "
            "fetched in several runs (their sites refused, or their pages gave no text); they have no "
            "score. The run log names the hosts.")

    if drop_by_filter_track:
        print("\n-- A2 per-track drop matrix (which filter kills which track) --")
        print(f"  {'filter':32s} {'AI':>4s} {'ML':>4s} {'DS':>4s} {'DA':>4s}")
        for label, c in drop_by_filter_track.items():
            print(f"  {label[:32]:32s} {c['AI']:4d} {c['ML']:4d} {c['DS']:4d} {c['DA']:4d}")

    _skill_radar(all_jobs)

    if not new_jobs:
        print("Nothing new today - skipping scoring"
              + (" (the list to check by hand is still sent)." if by_hand else " and notification."))

    # Ads past the run's limit wait: node_persist leaves them out of seen_jobs.
    held_over = [j["id"] for j in all_jobs if j.get("_new_on_board_over") and j.get("id")]
    waiting = set(held_over)
    held_over += [j["id"] for j in by_hand_later if j.get("id") and j["id"] not in waiting]
    out = {"new_jobs": new_jobs, "drop_by_filter_track": drop_by_filter_track,
           "body_unresolved": body_unresolved, "by_hand": by_hand, "held_over": held_over,
           "retry_reads": retry_reads}
    if not new_jobs and not by_hand and _quiet_email_on():
        out["quiet_note"] = True         # the graph goes to node_notify for its one line
    if text_retry:
        out["text_retry"] = text_retry
    if left_out:                         # first: the email shows five notes
        for line in left_out:
            print(f"NOTE: {line}")
        out["run_notes"] = left_out + list(state.get("run_notes") or [])
    if over_the_limit:
        # A newly added board with many ads, or far more new ads than usual
        # on known boards: seen_jobs emptied, or a board that changed every link.
        past = sum(1 for j in all_jobs if j.get("_new_on_board_past"))
        out["health_warnings"] = list(state.get("health_warnings") or []) + [
            f"{over_the_limit} older ads that are new to the pipeline wait for the next runs: "
            f"{_NEW_ON_BOARD_CAP} a run are let past the age rule (a newly added job board is worked "
            f"through this way). If no board was added, the memory of seen ads may have been reset."
            + (f" {past} more were judged by their printed date: not more than "
               f"{_NEW_ON_BOARD_WAIT} wait." if past else "")]
    if text_warnings:
        out["health_warnings"] = list(out.get("health_warnings") or state.get("health_warnings") or []) \
            + text_warnings
    return out


def node_score(state: dict) -> dict:
    scored = score_jobs(state["new_jobs"])

    # What the model itself returned, before the stale-posting penalty below
    # changes it: _archive_scored keeps both numbers. A score the scorer held
    # to the cap the model named keeps the model's own number (2026-12-01).
    for j in scored:
        if not j.get("disqualified_category"):
            j["_model_score"] = j.get("_score_before_cap", j.get("score", 0))

    ghosts = _apply_ghost_penalty(scored)
    if ghosts:
        print(f"\nB6 ghost-job penalty: flagged {ghosts} stale postings "
              f"(>{_GHOST_AGE_DAYS}d, -{_GHOST_PENALTY})")

    from collections import Counter
    dq_counts = Counter(j.get("disqualified_category") or "(passed)" for j in scored)
    print("\n-- Pre-screen disqualification histogram --")
    for category, count in dq_counts.most_common():
        print(f"  {category:22s} {count:4d}  {'#' * min(count, 40)}")

    # Every judged job with its score and reason: to the log, and to the audit.
    print("\n-- All scored jobs (score, pre-screen category, title) --")
    for j in sorted(scored, key=lambda x: -x.get("score", 0)):
        cat = j.get("disqualified_category") or ""
        print(f"  [{j.get('score', 0):3d}] {cat:16s} {(j.get('title') or '')[:70]} @ "
              f"{(j.get('company') or '')[:30]} | {str(j.get('reason', ''))[:140]}")
        _RUN_AUDIT.append(_audit_row(j, "score", score=j.get("score", 0), category=cat,
                                     track=j.get("_track", ""),
                                     german_ad=bool(j.get("_german_ad")),
                                     reason=str(j.get("reason", ""))[:400],
                                     # judged although its printed date is old
                                     **({"kept": "first read of its board" if j.get("_first_read")
                                         else "new on a board read before"}
                                        if j.get("_new_on_board") else {})))

    out = {"scored": scored, "dq_counts": dq_counts}
    # A job the model gave no score must not disappear quietly (2026-12-01: 16
    # were saved as judged and never looked at again). node_persist keeps it
    # unseen for _SCORE_RETRY_MAX runs. The digest says so, first among the
    # warnings (it shows five), and names with their links the jobs on their
    # last attempt, which are not tried again.
    from scorer import SCORER_FAILED_PREFIX
    unscored = [j for j in scored if str(j.get("reason", "")).startswith(SCORER_FAILED_PREFIX)]
    if unscored:
        def named(jobs):
            # With the links of the copies merged into each job, so no copy is
            # marked seen without its link in the email (2026-12-04).
            def links(j):
                other = [str(e.get("url")) for e in (j.get("_also") or []) if isinstance(e, dict) and e.get("url")
                         and e.get("url") != j.get("url")][:3]
                return f" (also {', '.join(other)})" if other else ""
            return "; ".join(f"{(j.get('title') or '?')[:80]} at {(j.get('company') or '?')[:40]} "
                             f"{j.get('url') or ''}".strip() + links(j) for j in jobs)

        # The attempt is counted as node_persist counts it (_score_attempt), so
        # the jobs named here are the ones it gives up (2026-12-04).
        tries = _score_retry_attempts(state.get("retry_reads"))
        lines = []
        if tries is None:
            # The count cannot be read: which job is on its last attempt is not
            # known, so every one is named (2026-12-04).
            n = len(unscored)
            lines.append(f"{n} job{'' if n == 1 else 's'} got no score from the model in this run, and the "
                         f"count of earlier attempts could not be read. Please look at "
                         f"{'it' if n == 1 else 'them'} by hand if {'it does' if n == 1 else 'they do'} not "
                         f"come back: " + named(unscored))
            last, again = [], []
        else:
            last = [j for j in unscored if _score_attempt(j, tries) >= _SCORE_RETRY_MAX]
            again = [j for j in unscored if _score_attempt(j, tries) < _SCORE_RETRY_MAX]
        rows = _score_retry_rows_on()
        # Rows past the store's bound are not kept: named now, they cannot vanish.
        unkept = again[_SCORE_RETRY_ROWS_MAX:] if rows else []
        if again:
            n = len(again)
            lines.append(f"{n} job{'' if n == 1 else 's'} got no score from the model in this run. "
                         f"{'It stays' if n == 1 else 'They stay'} unseen, so the next "
                         + (f"runs try {'it' if n == 1 else 'them'} again, also if the source no longer "
                            f"lists {'it' if n == 1 else 'them'} ({_SCORE_RETRY_MAX} runs in all)."
                            if rows else
                            f"run tries {'it' if n == 1 else 'them'} again if the source still lists "
                            f"{'it' if n == 1 else 'them'}."))
        if unkept:
            lines.append(f"{len(unkept)} of them could not be kept for another try. Please look at them by "
                         f"hand: " + named(unkept))
        if last:
            lines.append(f"{len(last)} job{'' if len(last) == 1 else 's'} got no score from the model in "
                         f"{_SCORE_RETRY_MAX} runs and {'is' if len(last) == 1 else 'are'} not tried "
                         f"again. Please look at {'it' if len(last) == 1 else 'them'} by hand: "
                         + named(last))
        for w in lines:
            print(f"WARNING: {w}")
        out["health_warnings"] = lines + list(state.get("health_warnings") or [])
    return out


def node_evidence(state: dict) -> dict:
    """Optional stage (JOBHUNTER_EVIDENCE=1): attach per-requirement evidence
    matches to each new job before scoring. Never fails the run, and prints
    counts only: the corpus is private candidate text."""
    import evidence
    try:
        corpus = evidence.load_corpus()
        n = evidence.attach_evidence(state["new_jobs"], corpus)
        print(f"\n[Evidence] corpus chunks: {len(corpus)} | jobs with matches: {n}/{len(state['new_jobs'])}")
        return {"evidence_jobs": n}
    except Exception as e:
        print(f"\n[Evidence] skipped, scoring continues without it ({type(e).__name__})")
        return {"evidence_jobs": 0}


def node_rank(state: dict) -> dict:
    scored = state["scored"]

    good = [j for j in scored if j.get("score", 0) >= MIN_SCORE]
    good.sort(key=lambda x: x["score"], reverse=True)
    # Drop postings the employer has already taken down (definitive 404 / 410
    # from the employer's own API only; see liveness.py). Done BEFORE the digest
    # cap so a dead posting cannot take a slot from a live one. Dropped ones are
    # still marked seen by node_persist, so they are not re-evaluated tomorrow.
    closed: list[dict] = []
    live_warnings: list[str] = []
    try:
        import liveness
        good, closed = liveness.drop_closed(good)
        live_warnings = list(liveness.LAST_WARNINGS)
        if closed:
            print(f"[Liveness] {len(closed)} posting(s) already closed, not sent: "
                  + "; ".join(f"{j['title'][:40]} @ {j['company'][:25]}" for j in closed[:8]))
    except Exception as e:
        print(f"  [Liveness] skipped: {e}")
    # One row per job (2026-12-01): copies that both passed the threshold
    # become one row before the cap, so a repeat cannot take a slot.
    good = _one_row_per_job(good)
    good.sort(key=lambda x: x["score"], reverse=True)
    import config as _cfg
    # A catch-up day delivers a backlog once; cutting it at the daily cap
    # would bury the overflow for good (it is marked seen like everything else).
    cap = MAX_RESULTS * 3 if _cfg.is_catchup() else MAX_RESULTS
    top = _diversify(good, cap)
    if len(good) > len(top):
        print(f"[Digest cap] {len(good) - len(top)} jobs scored >= {MIN_SCORE} "
              f"but were cut by the {cap}-job cap")
        live_warnings.append(f"{len(good) - len(top)} more jobs reached {MIN_SCORE} points than one email holds "
                             f"({cap}). The ones with the lowest scores were left out.")
    # Digest order (2026-09-07): remote, then the Bonn belt, then the rest of
    # NRW, then hybrid elsewhere; score decides within each group.
    top.sort(key=lambda x: (x.get("_where_rank", 3), -x.get("score", 0)))
    for j in top:
        _note_row(j)

    from collections import Counter as _C
    mix = dict(_C(j.get("_track", "?") for j in top))
    print("Digest track mix (A1 quotas applied): "
          + ", ".join(f"{k}={v}" for k, v in sorted(mix.items())))

    # Near misses (35-44) are no longer sent. Owner decision 2026-09-04:
    # "never found anything useful there". The band still shows up in the
    # log line below so a day's shape stays visible; it just never reaches
    # the inbox, and never counts as "shown" for the repeat memory.
    near_count = sum(1 for j in scored if 35 <= j.get("score", 0) < MIN_SCORE)
    near: list[dict] = []

    print(f"\nJobs scoring >= {MIN_SCORE}: {len(good)}")
    print(f"Near misses (35-{MIN_SCORE - 1}): {near_count} (not sent)")
    print(f"Sending top {len(top)} to notifications\n")
    for j in top[:10]:
        where = (j.get("_where") or "?") + (" · near Bonn" if j.get("_belt")
                                            else " · NRW" if j.get("_nrw") else "")
        print(f"  [{j['score']:3d}] {j['title']} @ {j['company']} "
              f"({j['source']}; {where}; {j.get('location', '')})")

    try:
        from application_kit import enrich_with_kits
        if state.get("dry_run"):
            enrich_with_kits(top, persist=False)    # a dry run must not write the answer bank
        else:
            enrich_with_kits(top)
    except Exception as e:
        print(f"  [AppKit] skipped: {e}")

    out = {"top": top, "near": near, "track_mix": mix, "closed_dropped": len(closed)}
    if live_warnings:
        out["health_warnings"] = list(state.get("health_warnings") or []) + live_warnings
    return out


# -- An email also when there is nothing (2026-12-28) ------------------------------------
# On 27 December the 10:00 run found nothing for the first time and sent nothing, which
# looks the same as a run that did not take place. It now sends one line: what was read
# and how close the best ad came. The email is a courtesy: when it cannot be sent, the run
# still counts as delivered. JOBHUNTER_QUIET_EMAIL=off sends nothing, as before.
def _quiet_email_on() -> bool:
    return os.environ.get("JOBHUNTER_QUIET_EMAIL", "on").strip().lower() != "off"


def _quiet_line(state: dict) -> str:
    seen = state.get("seen") or {}
    new = sum(1 for j in state.get("all_jobs") or [] if j.get("id") not in seen)
    judged = [j for j in state.get("scored") or [] if not j.get("disqualified_category")]
    line = (f"No new job for you in this run. {len(state.get('src_counts') or {})} sources delivered, "
            f"{new:,} ads were new to the pipeline, {len(judged)} passed your rules and were scored")
    if judged:
        line += f"; the best got {max(j.get('score', 0) for j in judged)} points ({MIN_SCORE} are needed)"
    return line + "."


def node_notify(state: dict) -> dict:
    top, near = state.get("top", []), state.get("near", [])
    by_hand = state.get("by_hand") or []
    if state.get("dry_run"):
        print("\n[DRY RUN] Skipping email + Notion. Pipeline complete.")
        return {"email_ok": True}
    # Jobs the model gave no score send the digest even without matches: its
    # warning is the only place that names them (2026-12-01; with the model
    # down for three runs they would otherwise be given up unseen).
    from scorer import SCORER_FAILED_PREFIX
    unscored = any(str(j.get("reason", "")).startswith(SCORER_FAILED_PREFIX)
                   for j in state.get("scored") or [])
    if top or near or by_hand or unscored:
        ok = send_email(top + near, warnings=state.get("health_warnings"),
                        notes=state.get("run_notes"), by_hand=by_hand)
        if top:
            add_to_notion(top)
        return {"email_ok": ok}
    if _quiet_email_on():
        try:
            from notifier import send_quiet_note
            sent = send_quiet_note(_quiet_line(state), warnings=state.get("health_warnings"),
                                   notes=state.get("run_notes"))
        except Exception as e:
            print(f"  [Email] the short email about a run without matches failed: {type(e).__name__}")
            sent = False
        print("No jobs above threshold - " + ("a short email says so." if sent else "no notifications sent."))
        return {"email_ok": True}
    print("No jobs above threshold - no notifications sent.")
    return {"email_ok": True}


def node_persist(state: dict) -> dict:
    """Mark jobs seen and record run stats.

    Reached on BOTH paths, including "nothing new today". As a linear function
    that case called sys.exit() before the stats write, so quiet days left no
    trace in the run history at all.
    """
    dry_run = state.get("dry_run", False)
    seen, all_jobs = state["seen"], state.get("all_jobs", [])
    email_ok = state.get("email_ok", True)

    if dry_run:
        print("\n[DRY RUN] seen_jobs.json NOT updated.")
    elif email_ok:
        # Refresh EVERY id seen this run so still-listed postings keep a current
        # last-seen date and only genuinely vanished ids age into pruning.
        from datetime import date as _date
        today = _date.today().isoformat()
        # ...except ads whose body could not be fetched this run: those stay
        # unseen for a bounded number of retries (_body_retry_update), and those
        # that passed every check before the English filter keep their rows
        # (2026-12-09, follow-up).
        body_keep = _body_retry_update(state.get("body_unresolved") or [], state)
        _body_retry_rows_update(state, body_keep)
        # The roles this email listed by hand (the first 15 of the list) are
        # remembered, so that no later row of them is listed by hand again
        # (2026-12-11, _by_hand_once). A failed send or a dry run records nothing.
        if _by_hand_memory_on():
            import notifier as _notifier
            _by_hand_listed_save((state.get("by_hand") or [])[:_notifier._BY_HAND_MAX])
        retry = set(body_keep)
        # ...and jobs the model returned no score for (see _score_retry_update),
        # with their rows for the next runs (2026-12-04).
        from scorer import SCORER_FAILED_PREFIX
        retry |= _score_retry_update(
            [j for j in state.get("scored", [])
             if str(j.get("reason", "")).startswith(SCORER_FAILED_PREFIX)], state)
        # ...and ads that wait for a later run because this run had let its
        # limit of older ads past the age rule (_mark_new_on_read_boards).
        retry |= set(state.get("held_over") or [])
        seen.update({j["id"]: today for j in all_jobs if j["id"] not in retry})
        # ...and the copies of the same job that were merged into the kept
        # one (_dedup_cross_source): read is read, under whichever link.
        seen.update({i: today for j in all_jobs if j["id"] not in retry
                     for i in (j.get("_merged_ids") or [])})
        # ...and the pages these ads were read from, with those an earlier run had read and
        # the boards still list (2026-12-28, scrapers.PAGES_BEFORE).
        import scrapers as _pages
        read_now = {i for j in all_jobs if j["id"] not in retry for i in [j["id"], *(j.get("_merged_ids") or [])]}
        seen.update({page: today for i, page in _pages.PAGE_OF_ROW.items() if i in read_now})
        for pages in (*_pages.PAGES_BEFORE.values(), *_pages.PAGES_EMPTY.values()):
            seen.update(dict.fromkeys(pages, today))
        save_seen(seen)
        # Remember what was actually EMAILED by company+title, so the same
        # posting can never return under a fresh tracking URL or via another
        # source. Near-misses count too - shown is shown.
        digested = load_digested()
        digested.update({_digest_key(j): today
                         for j in state.get("top", []) + state.get("near", [])})
        # ...and the copies merged into an emailed job (2026-12-01).
        digested.update({e["key"]: today for j in state.get("top", []) + state.get("near", [])
                         for e in (j.get("_also") or []) if isinstance(e, dict) and e.get("key")})
        save_digested(digested)
        # O2: log what was shown, with features, for the conversion join
        _record_shown(state.get("top", []), state.get("near", []))
        _archive_postings(state.get("top", []), state.get("near", []))
        _archive_scored(state.get("scored", []), skip_ids=retry)
        _write_audit()
        # How far each search was read (sweep.py). Saved here and nowhere
        # else: a run that did not deliver has, for the next one, read nothing.
        import sweep as _sweep
        _sweep.save()
        # The same for when the slow sources and the web-search groups were
        # read (source_cadence.py, 2026-12-04).
        import source_cadence as _cadence
        _cadence.save(state.get("source_marks") or {})
        # Source-health long-term memory (see _update_source_registry).
        _update_source_registry(state.get("src_counts", {}))
        print("\nDone. seen_jobs.json + digested_keys.json updated.")
    else:
        # B2 guard: a failed send must not bury the day's matches.
        print("\nEmail delivery FAILED - seen_jobs.json NOT updated so today's "
              "matches are retried next run instead of being buried.")

    if not dry_run:
        from datetime import datetime as _dt, timezone as _tz
        try:
            import scorer as _sc
            llm_cost, token_usage = _sc.estimated_cost_usd(), dict(_sc.TOKEN_USAGE)
        except Exception:
            llm_cost, token_usage = 0.0, {}
        # Web search is paid to the same API (2026-12-04, web_search.py).
        web = state.get("web_search") if isinstance(state.get("web_search"), dict) else {}
        try:
            llm_cost = round(llm_cost + float(web.get("cost_run_usd") or 0), 4)
        except (TypeError, ValueError):
            pass
        print(f"Measured LLM cost this run: ${llm_cost:.4f}")

        drops = state.get("drop_by_filter_track") or {}
        dq = state.get("dq_counts")
        _record_run_stats({
            "ts": _dt.now(_tz.utc).isoformat(timespec="seconds"),
            "sources": state.get("src_counts", {}),
            "scraped": state.get("scraped", 0), "deduped": state.get("deduped", 0),
            "new": len(state.get("new_jobs", [])),
            "drops": {label: sum(c.values()) for label, c in drops.items()},
            "dq": dict(dq.most_common(8)) if dq else {},
            "digest": len(state.get("top", [])), "near": len(state.get("near", [])),
            "by_hand": len(state.get("by_hand") or []), "held_over": len(state.get("held_over") or []),
            "closed": state.get("closed_dropped", 0),
            "track_mix": state.get("track_mix", {}),
            "email_ok": email_ok,
            "warnings": state.get("health_warnings", []),
            "phases": state.get("phases", {}),
            # Hours the time-range sources were asked for: 24 on a normal run,
            # fewer on a second run of the day (config.since_last_run_requested).
            "source_hours": _source_hours(),
            # What the LinkedIn lane read: searches done and cut short,
            # requests, refusals, and the size of every full list.
            "linkedin_lane": _linkedin_lane_stats(),
            # The complete lists of Indeed and the Bundesagentur (2026-12-28).
            "indeed_lists": _lists_stats("indeed_lists"), "ba_lists": _lists_stats("ba_lists"),
            "coverage": _lists_stats("coverage_check"),           # the weekly check from outside
            # Web search through the Claude API, and the sources this run left
            # out on purpose: skipped, not zero (2026-12-04).
            "web_search": web,
            "sources_skipped": state.get("sources_skipped") or {},
            "scrapers": dict(sorted(_scraper_timings().items(), key=lambda x: -x[1])[:10]),
            "llm_cost_usd": round(llm_cost, 4),
            "batch_means": getattr(_sc, "SCORE_BATCH_MEANS", []),
            # What went wrong or was corrected while scoring (scorer.SCORE_CHECKS,
            # 2026-12-01): jobs left without a score, jobs an answer left out,
            # answers cut off, extra requests, scores lowered to the model's own
            # cap, and caps named only in the cap field (2026-12-02), only in
            # words or outside the prompt's caps.
            "scoring": dict(getattr(_sc, "SCORE_CHECKS", {})),
            "tokens": {k: v for k, v in token_usage.items() if k != "by_model"},
            # Rows without their own ad text (2026-12-09, follow-up): kept rows
            # back in this run and how many got their text, rows kept for the
            # next runs, rows listed by hand, and what the text fetch waited for.
            "text_retry": _text_retry_stats(state),
            # What each employer of the older Workday source answered, and those
            # that refused and were left alone for the run (2026-12-11).
            "workday_legacy": _workday_legacy_stats(),
        })

        # CloudWatch (no-op unless JOBHUNTER_METRICS=1)
        phases = state.get("phases", {})
        import metrics
        metrics.publish(
            duration_seconds=sum(phases.values()),
            llm_cost_usd=llm_cost,
            scraped=state.get("scraped", 0),
            digest=len(state.get("top", [])),
            near=len(state.get("near", [])),
            email_ok=email_ok,
            phases=phases,
        )

    return {}


# -- LinkedIn read between the email runs (owner, 2026-11-18) -------------------
# "i want all jobs frm linkedin all of them to be in the run so i dont miss
# anything". LinkedIn lets one address read only so much at a time (seven
# refusals in the run of 18 November 10:00, a refusal after 20 requests at
# noon, an address refused for more than an hour after that). The lists could
# not be read to their end in two big reads a day, so LinkedIn is also read on
# its own between the email runs (handler.py, JOBHUNTER_MODE=linkedin; the
# schedules job-hunter-linkedin-0630, -1330 and -2230), in smaller portions.
# Such a read uses the same lane, plan and search marks as an email run. What
# it finds waits in li_inbox for the next email run; it scores nothing, sends
# nothing and leaves seen_jobs alone.
_LINKEDIN_READS_FILE = "linkedin_reads.jsonl"


def read_linkedin_only(dry_run: bool = False) -> dict:
    """One read of LinkedIn between two email runs. Returns what it found and
    how many postings now wait for the next email run (None: not kept)."""
    import math
    from datetime import datetime as _dt, timezone as _tz

    import config as _cfg
    import li_inbox
    import scrapers as _scrapers
    import sweep as _sweep

    print("=" * 60)
    print("  LinkedIn read between the email runs" + ("  [DRY RUN]" if dry_run else ""))
    print("=" * 60)
    seen = load_seen()
    waiting = li_inbox.load(skip_ids=set(seen))
    if li_inbox.LOAD_FAILED:
        # Writing now would put this read's postings over the ones still
        # waiting, and they would be lost. LinkedIn is not asked: the search
        # marks stay, so the next read or email run covers these hours.
        print("[LinkedIn read] the postings waiting from earlier reads could not be read: "
              "this read stops before asking LinkedIn, nothing is overwritten")
        return {"found": 0, "kept": None}
    # No text is fetched again for a posting seen before or already waiting with one.
    _scrapers.KNOWN_JOB_IDS = set(seen) | {r["id"] for r in waiting
                                            if len(r.get("description") or "") >= 400}
    _sweep.begin()
    _scrapers.TITLE_IS_TECH = lambda title: _is_tech_relevant({"title": title, "description": ""})
    # No job page for a card the next email run drops on its title alone, whatever
    # its ad says, as set in node_scrape (2026-12-11, scrapers' text gate).
    _scrapers.TITLE_FORM_OK = lambda title: _is_eligible_form({"title": title, "source": "linkedin"})
    _scrapers.LINKEDIN_REPORT.clear()
    # The keyword searches ask for the time since LinkedIn was last read, like
    # the second email run of the day, not for a whole day or an internship week.
    since = _sweep.hours_unread(_scrapers.linkedin_first_list())
    _cfg.set_source_window_hours(math.ceil(since) + _sweep.SLACK_HOURS if since else None)
    _offer_waiting_texts(seen, waiting)
    found = _scrapers.scrape_linkedin(with_inbox=False)
    _note_lane_misses(dry_run)
    report = dict(_scrapers.LINKEDIN_REPORT)
    if dry_run:
        print(f"[LinkedIn read] {len(found)} postings found; dry run: nothing kept, no search marks moved")
        return {"found": len(found), "kept": None}
    kept = li_inbox.save(waiting, found, skip_ids=set(seen))
    # The marks move only when what was found is kept: a read whose postings
    # reach nobody has read nothing.
    if kept is not None and report.get("recorded"):
        _sweep.save()
    print(f"[LinkedIn read] {len(found)} postings found; "
          + (f"{kept} wait for the next email run" if kept is not None
             else "they could not be kept, the search marks stay where they were"))
    try:
        storage.append_line(_LINKEDIN_READS_FILE, json.dumps({
            "ts": _dt.now(_tz.utc).isoformat(timespec="seconds"), "found": len(found),
            "waiting": kept, "lane": _linkedin_lane_stats()}, ensure_ascii=False, default=str))
    except Exception as e:
        print(f"[LinkedIn read] could not record this read ({type(e).__name__})")
    return {"found": len(found), "kept": kept}


def main(dry_run: bool = False) -> None:
    print("=" * 60)
    print("  Daily Job Hunter - starting run" + ("  [DRY RUN]" if dry_run else ""))
    print("=" * 60)

    from graph import build_graph, describe
    print(describe())
    print("=" * 60)

    nodes = {
        "scrape": node_scrape, "filter": node_filter, "score": node_score,
        "rank": node_rank, "notify": node_notify, "persist": node_persist,
    }
    import evidence
    if evidence.enabled():
        nodes["evidence"] = node_evidence
    app = build_graph(nodes)
    # Recursion limit guards a malformed graph; this pipeline is a straight
    # line with one branch, so the default would suffice.
    final = app.invoke({"dry_run": dry_run}, {"recursion_limit": 25})

    # A digest that could not be sent used to end the run with status "ok" and
    # exit code 0 - identical, from the outside, to a quiet day with nothing
    # to send. node_persist has already run by now and left seen_jobs
    # untouched, so raising here changes only what the run REPORTS.
    if not dry_run and isinstance(final, dict) and final.get("email_ok") is False:
        raise RuntimeError("digest email could not be delivered; state was left "
                           "untouched so today's matches are retried next run")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Daily Job Hunter")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=bool(os.environ.get("DRY_RUN")),
        help="Run the full pipeline but skip email/Notion delivery and don't update seen_jobs.json. Useful for local testing.",
    )
    args = parser.parse_args()
    main(dry_run=args.dry_run)
