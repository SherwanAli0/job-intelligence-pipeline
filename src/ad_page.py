"""
ad_page.py - is the page read for a web-search or Brave row the ad itself?
(2026-12-11)

In the twelve runs of 10 and 11 December, 7 of the 11 web-search rows that
were judged were scored on a page that is not the ad, and 5 of the 16 jobs
emailed rested on their title and place only: a home page that names none of
the three title words, two job lists and two search pages whose lines are
mostly short job titles, and two career pages whose header was read in place
of the ad. The only test was a length of 500 characters
(web_search.MIN_PAGE_CHARS). The page reader now also hands over what the
same answer says about itself (scrapers._fetch_full_description with
`facts`: the page's headings, every schema.org JobPosting in it, and where
its text came from), and verdict() below decides whether the text is the ad:

1. the text of an applicant system's own interface (SmartRecruiters) or of
   XING's JobPosting, when it is long enough;
2. else the first JobPosting of the page whose title matches the reported
   title and whose text is long enough;
3. else the page text, when it is long enough, the reported title matches a
   heading, a JobPosting's title or the first 1,500 characters, the text does
   not read as a list of jobs (a page that names itself as this job's ad, and
   whose text has sections of its own, is not read as one: names_a_list,
   own_sections), and it reads as an ad;
4. else no text, with the reason.

A row without text keeps the summary or snippet it was found with and goes to
the list to check by hand, with one plain sentence saying why (`_hand_note`,
hand_note()). This module asks for nothing: it reads the answer already
fetched through the robots guard. JOBHUNTER_WEB_AD_CHECK=off keeps the
500-character rule of before.
"""
from __future__ import annotations

import os
import re
import unicodedata

MIN_CHARS = 500          # the text an ad needs, as web_search.MIN_PAGE_CHARS and main._WEB_MIN_CHARS
HEAD_CHARS = 1500        # the start of the text the reported title may stand in
SHORT_LINE = 120         # a line of a list of jobs is at most this long
HEADING_LINE = 60        # a line this short that holds a section word is a heading

WHY_SHORT = "too little text"
WHY_TITLE = "the reported title is not on the page"
WHY_LIST = "a list of jobs"
WHY_MENU = "a menu or home page"
WHY_POSTINGS = "its JobPostings name other jobs"

_NOTES = {
    WHY_SHORT: "Its page gave too little text to judge, so it has no score.",
    WHY_TITLE: "Its page does not name this job, so it has no score.",
    WHY_LIST: "Its page is a list of jobs, not the ad, so it has no score.",
    WHY_MENU: "Its page is a menu or home page, not the ad, so it has no score.",
    WHY_POSTINGS: "Its page describes other jobs, not this one, so it has no score.",
}


def check_on() -> bool:
    """JOBHUNTER_WEB_AD_CHECK=off switches the check off: a page of 500
    characters or more is scored, as before."""
    return os.environ.get("JOBHUNTER_WEB_AD_CHECK", "on").strip().lower() != "off"


def hand_note(why: str) -> str:
    """The sentence a row listed by hand carries for `why`."""
    return _NOTES.get(why) or "Its page could not be read as the ad, so it has no score."


# -- Title words ----------------------------------------------------------------------
# Gender marks in every form: (m/w/d), (w/m/div.), (F/H/NB), (wmd), (gn),
# (alle Geschlechter), (all genders), m/w/d without brackets, and the endings
# *in, :in, _in, /in, /-in, (in), and In or Innen inside a word
# ("WerkstudentInnen"; case matters there).
_GENDER_BRACKET = re.compile(
    r"[(\[]\s*(?:"
    r"[mwfdxh]\s*[/|,]\s*[mwfdxh*](?:\s*[/|,]\s*(?:[mwfdxh*]|div\.?|divers|nb|inter))*\.?"
    r"|mwd|wmd|mfd|fmd|dmw|dwm|mwx|wmx|mfx|fmx"
    r"|gn\*?|all\s+genders?|alle\s+geschlechter|any\s+gender|geschlechtsneutral|div\.?|divers"
    r")\s*[)\]]", re.IGNORECASE)
_GENDER_BARE = re.compile(r"(?<![\w/])[mwf]\s*/\s*[mwf]\s*/\s*(?:[dx]|div\.?|divers)(?![\w/])", re.IGNORECASE)
_GENDER_ENDING = re.compile(r"(?<=[a-zäöüß])(?:[*:_·]|/-?|\()in(?:nen)?\)?(?![a-zäöüß])", re.IGNORECASE)
_GENDER_BINNEN_I = re.compile(r"(?<=[a-zäöüß])In(?:nen)?(?![a-zäöüß])")
# A bracket group with a digit, or a slash code of short parts, is a code,
# not words of the title: "(Req 1234)", "(20h/Woche)", a cut-off "(26/Intern",
# "(DE/EN)", "(B.Sc./M.Sc.)". "(Data/AI)" keeps its words.
_BRACKET = re.compile(r"[(\[]([^()\[\]]*)(?:[)\]]|$)")


def _code(match) -> str:
    inner = match.group(1)
    if re.search(r"\d", inner) or ("/" in inner and all(
            len(re.sub(r"[^a-zäöüß]", "", part.lower())) <= 3 for part in inner.split("/"))):
        return " "
    return match.group(0)


# Two words that are one term: both spellings meet in one word.
_PAIRS = {
    ("kunstliche", "intelligenz"): "ai", ("kunstlicher", "intelligenz"): "ai",
    ("kunstlichen", "intelligenz"): "ai", ("artificial", "intelligence"): "ai",
    ("maschinelles", "lernen"): "ml", ("maschinellen", "lernen"): "ml", ("maschinelle", "lernen"): "ml",
    ("machine", "learning"): "ml",
    ("working", "student"): "werkstudent", ("working", "students"): "werkstudent",
    ("student", "assistant"): "werkstudent", ("student", "job"): "werkstudent",
    ("entry", "level"): "junior",
    # 2026-12-11: "Werkstudent BI" and "Working Student Business Intelligence",
    # "Working Student QA" and "Quality Assurance" missed each other.
    ("business", "intelligence"): "bi", ("quality", "assurance"): "qa",
}
# German compounds read as their two words (2026-12-11): "Werkstudent
# Datenanalyse" missed "Working Student Data Analysis", "Softwareentwicklung"
# missed "Software Development".
_COMPOUNDS = {
    "datenanalyse": ("daten", "analyse"), "datenanalysen": ("daten", "analyse"),
    "datenanalyst": ("daten", "analyst"), "datenanalytik": ("daten", "analytik"),
    "softwareentwicklung": ("software", "entwicklung"), "softwareentwickler": ("software", "entwickler"),
    "softwareentwicklerin": ("software", "entwickler"),
    "webentwicklung": ("web", "entwicklung"), "webentwickler": ("web", "entwickler"),
}
# A short list of words that stand for each other.
_SYNONYMS = {
    "ki": ("ki", "ai"), "ai": ("ai", "ki"),
    "daten": ("daten", "data"), "data": ("data", "daten"),
    "analyse": ("analyse", "analytics", "analysis"), "analytics": ("analytics", "analyse", "analysis"),
    "analysis": ("analysis", "analyse", "analytics"),
    "statistik": ("statistik", "statistics"), "statistics": ("statistics", "statistik"),
    # 2026-12-11: "Praktikant*in KI-Entwicklung" missed "Intern AI Development",
    # "Werkstudent Qualitätssicherung" missed "Working Student QA".
    "entwicklung": ("entwicklung", "development", "engineering"), "development": ("development", "entwicklung"),
    "engineering": ("engineering", "entwicklung"),
    "entwickler": ("entwickler", "developer", "engineer"), "developer": ("developer", "entwickler"),
    "engineer": ("engineer", "entwickler"),
    "qa": ("qa", "qualitatssicherung"), "qualitatssicherung": ("qualitatssicherung", "qa"),
}
# Role words are reduced to their kind; titles of different kinds never match.
# A senior title (senior, lead, head, principal) is its own kind and meets
# only another senior title, never a junior, student or plain one
# (2026-12-11: "Junior Data Analyst" met "Senior Data Analyst").
SENIOR = "senior"
_KINDS = {}
for _w in ("werkstudent werkstudentin werkstudenten werkstudierende werkstudierender studentische studentischer "
           "studentin student students studierende hilfskraft hilfskrafte shk whk hiwi studentenjob").split():
    _KINDS[_w] = "student job"
for _w in ("praktikum praktika praktikant praktikantin praktikanten pflichtpraktikum praxissemester intern interns "
           "internship internships").split():
    _KINDS[_w] = "internship"
for _w in ("thesis abschlussarbeit abschlussarbeiten masterarbeit bachelorarbeit masterthesis bachelorthesis "
           "diplomarbeit").split():
    _KINDS[_w] = "thesis"
for _w in ("junior trainee graduate einsteiger berufseinsteiger berufseinsteigerin absolvent absolventin absolventen "
           "berufseinstieg direkteinstieg").split():
    _KINDS[_w] = "junior"
for _w in ("senior", "sr", "lead", "head", "principal"):
    _KINDS[_w] = SENIOR
_STOP = set("""
in im am an auf aus bei beim fur mit von vom zu zum zur und oder der die das den dem des ein eine einer eines einem
einen als ab sofort nach uber unter sowie bzw the of for at on to with by from as de la le et en or and
remote hybrid onsite vollzeit teilzeit full part time fulltime parttime bereich area field schwerpunkt focus
gender genders all alle divers div geschlechter gn mwd wmd nb
job jobs stelle stellen stellenangebot position role new neu karriere career careers vacancy
gmbh ag kg se inc ltd llc co
januar februar marz april mai juni juli august september oktober november dezember january february march may
june july october december befristet unbefristet
""".split())


def _fold(text: str) -> str:
    """Lower case without accents, ß as ss, and the umlaut spellings ae, oe,
    ue as a, o, u, so that "Künstliche" and "Kuenstliche" meet."""
    s = unicodedata.normalize("NFKD", str(text or "").casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.replace("ae", "a").replace("oe", "o").replace("ue", "u")


def _unmarked(text: str, codes: bool) -> str:
    s = _GENDER_BRACKET.sub(" ", str(text or ""))
    s = _GENDER_BARE.sub(" ", s)
    s = _GENDER_BINNEN_I.sub("", s)
    s = _GENDER_ENDING.sub("", s)
    return _BRACKET.sub(_code, s) if codes else s


def _tokens(text: str, codes: bool = True) -> list[str]:
    """The folded words of a text, gender marks dropped (and code brackets,
    with `codes`), known compounds split, word pairs joined."""
    raw = [part for word in re.findall(r"[a-z0-9]+", _fold(_unmarked(text, codes)))
           for part in _COMPOUNDS.get(word, (word,))]
    out, i = [], 0
    while i < len(raw):
        joined = _PAIRS.get(tuple(raw[i:i + 2]))
        out.append(joined or raw[i])
        i += 2 if joined else 1
    return out


def title_tokens(title: str) -> tuple[list[str], set]:
    """(content words, role kinds) of a job title: folded, umlauts met both
    ways, gender marks and code brackets dropped, role words reduced to their
    kind (student job, internship, thesis, junior, senior), stop words left
    out."""
    words, kinds = [], set()
    for t in _tokens(title, codes=True):
        kind = _KINDS.get(t)
        if kind:
            kinds.add(kind)
        elif len(t) > 1 and not t.isdigit() and t not in _STOP and t not in words:
            words.append(t)
    return words, kinds


def _same_start(a: str, b: str) -> bool:
    """A shared prefix of five letters or more that covers at least two
    thirds of the shorter word: "Analyst" and "Analytics", "Scientist" and
    "Science", "Engineer" and "Engineering", not "Internal" and "Interface"."""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= 5 and 3 * n >= 2 * min(len(a), len(b))


def _found(word: str, bag: set) -> bool:
    """One title word in a set of words: the same word, its plural, a shared
    prefix of five letters or more, or a word of the synonym list."""
    for form in _SYNONYMS.get(word, (word,)):
        if form in bag or form + "s" in bag or (form.endswith("s") and form[:-1] in bag):
            return True
        if len(form) >= 5 and any(_same_start(form, t) for t in bag):
            return True
    return False


# A heading often carries more than the title: "... | Lead Group GmbH",
# "... - Head Office Bonn", "... at Principal Financial". Until 2026-12-17 a
# senior word in such a part stopped a heading from naming its own job. Now
# seniority is read only on the parts that hold a word of the reported title,
# or role words alone ("Data Engineer - Senior").
_PART = re.compile(r"\s+(?:[|–—·@-]|at|bei)\s+", re.IGNORECASE)


def _parts(heading: str) -> list[tuple[str, list[str], set]]:
    """(text, content words, role kinds) of each part of a heading."""
    return [(part, *title_tokens(part)) for part in _PART.split(_unmarked(heading, True)) if part.strip()]


def _seniority_differs(words: list, kinds: set, heading: str) -> bool:
    """Is one of the two titles a senior one and the other not? A title is
    senior when that is its only kind: "Junior/Senior Data Analyst" and
    "Werkstudent Lead Generation" are not, and meet both (2026-12-17)."""
    titled = set()
    for _, own, roles in _parts(heading):
        if not own or any(_found(w, set(own)) for w in words):
            titled |= roles
    if kinds == {SENIOR}:
        return SENIOR not in titled
    return SENIOR not in kinds and titled == {SENIOR}


def _matches(words: list, kinds: set, candidate: str, text: bool = False) -> bool:
    tokens = _tokens(candidate, codes=not text)
    other = {_KINDS[t] for t in tokens if t in _KINDS}
    if not text:
        if SENIOR in kinds | other and _seniority_differs(words, kinds, candidate):
            return False                                   # a senior job is no junior, student or plain job
        role, role_other = kinds - {SENIOR}, other - {SENIOR}
        if role and role_other and not role & role_other:
            return False                                   # a student job is no internship
    if not words:
        # A title of role words only ("Werkstudent (m/w/d)") names a page
        # only where its role is named too: before 2026-12-11 it met any
        # heading ("Karriere bei uns", "Offene Stellen"), and a title of no
        # words at all met everything.
        return bool(kinds & other)
    bag = set(tokens)
    found = sum(1 for w in words if _found(w, bag))
    need = len(words) if len(words) <= 2 else -(-2 * len(words) // 3)
    return found >= need


def title_matches(reported: str, candidate: str, text: bool = False) -> bool:
    """Does `candidate` (a heading, a JobPosting's title, a line, or with
    `text` running text) name the job of the title `reported`? All its
    content words when it has one or two, else at least two thirds, in any
    order; a title of role words only needs its role named. Titles of
    different role kinds never match, nor a senior title and one that is
    not (_seniority_differs); running text is not asked for a kind."""
    words, kinds = title_tokens(reported)
    return _matches(words, kinds, candidate, text)


# -- Lists of jobs and ads --------------------------------------------------------------
# A job title in a list carries a gender mark or names a job; it speaks to no
# one. Read on folded lines.
_JOB_NOUN = re.compile(
    r"\b(?:werkstudent\w*|werkstudierend\w*|praktikant\w*|praktikum|pflichtpraktikum|intern|internship|trainee"
    r"|junior|senior|azubi"
    r"|\w*(?:manager|entwickler|ingenieur|berater|referent|techniker|spezialist|koordinator|architekt"
    r"|administrator|analyst)(?:in)?"
    r"|engineer|developer|consultant|scientist|specialist|technician|associate|assistant|assistenz|director"
    r"|direktor(?:in)?|executive|architect|officer|coordinator|designer(?:in)?|controller(?:in)?"
    r"|mitarbeiter(?:in)?|sachbearbeiter(?:in)?|(?:team|projekt|abteilungs|bereichs|gruppen)?leiter(?:in)?"
    r"|head\s+of)\b")
_SPEAKS_TO_SOMEONE = re.compile(r"\b(?:du|dich|dir|dein\w*|sie|ihr|ihre\w*|wir|uns|unser\w*|ich|you|your|we|our)\b")
# The ending form marks a title line only on a role word: "Werkstudent:in",
# not "Kolleg:innen" in a sentence of the ad. Since 2026-12-11 only on a line
# that reads as a title: one that speaks to someone, is longer than
# ROLE_LINE or ends in a full stop is a sentence of the ad ("Als
# Praktikant:in bist du ab März verfügbar."); three such sentences made a
# real ad a list of jobs. A mark in brackets (m/w/d) counts as before. Since
# 2026-12-17 a line with a full stop is a title when it opens with the role in
# the singular and speaks to no one ("Werkstudent:in Einkauf in Bonn."): a list
# that ends its titles in full stops had none.
_ROLE_ENDING = re.compile(r"(?:werkstudent|praktikant|student|absolvent)(?:[*:_·]|/-?|\()in", re.IGNORECASE)
_ROLE_OPENS = re.compile(r"\W*(?:werkstudent|praktikant|absolvent)(?:[*:_·]|/-?|\()in(?!nen)", re.IGNORECASE)
ROLE_LINE = 80


def _title_mark(line: str) -> bool:
    if _GENDER_BRACKET.search(line) or _GENDER_BARE.search(line):
        return True
    return bool(_ROLE_ENDING.search(line) and len(line) <= ROLE_LINE
                and (not line.endswith(".") or _ROLE_OPENS.match(line))
                and not _SPEAKS_TO_SOMEONE.search(_fold(_unmarked(line, False))))


# The name of a list of jobs (2026-12-17): "Werkstudent Jobs in Bonn", "Alle
# Stellenangebote", "Offene Stellen", "Open Positions", "120 Stellen". An ad
# for two people says "2 Stellen", so a number needs two digits, and no year
# is one.
_LIST_NAME = re.compile(r"\w*jobs\b|\b(?:stellenangebote|stellenanzeigen|jobangebote|open\s+(?:positions|roles)"
                        r"|(?:offene|freie|aktuelle)\s+stellen)\b"
                        r"|\b(?!20\d\d\b)\d{2,}\s+(?:stellen|positions|open)\b", re.IGNORECASE)


def names_a_list(title: str, heading: str = "") -> bool:
    """Is the reported title, or a heading of its page, the name of a list of
    jobs? Only the part that names the job is read, the first one that holds a
    word of the title (or its role, for a title of role words only): the site
    behind it ("Werkstudent Data (m/w/d) | Jobs bei Muster") says nothing."""
    words, kinds = title_tokens(title)
    for part, own, roles in _parts(heading or title):
        if not heading:
            here = bool(own or roles)
        elif words:
            here = any(_found(w, set(own)) for w in words)
        else:
            here = bool(kinds & roles)
        if here:
            return bool(_LIST_NAME.search(part))
    return False


# The ad's own sections, by kind, on short heading lines (2026-12-11). A page
# with sections of two kinds, one of them its tasks or its profile, and a
# heading that names the job is the ad, whatever list of titles it carries:
# 4 of 1,191 saved real ads were read as a list of jobs, a block of similar
# jobs after the ad, the trades a school internship can be done in, or
# sentences with "Praktikant:in". The pages of 10 and 11 December and of
# 30 November to 4 December that are lists have no such sections. A line of
# an account menu or a link ("Mein Profil", "Company profile") is no
# section.
# 2026-12-17: two saved lists of jobs passed as the ad again, because the
# snippets of their jobs carry such headings ("Aufgaben", "Profil"), and so did
# career-site headers whose menu holds "Benefits" and "Profil anlegen". The
# rule now asks more of the page (verdict: neither the reported title nor the
# page's own title names a list) and of its sections (own_sections).
_OWN_SECTIONS = (
    ("tasks", re.compile(
        r"\b(?:aufgaben|aufgabengebiet|tatigkeiten|tasks|responsibilities|duties|what you will do"
        r"|das erwartet dich|was dich erwartet|deine rolle|ihre rolle|your role|about the role"
        r"|(?:deine|ihre|die) aufgabe|das erwartet sie|was sie erwartet|was sie bei uns tun|was du bei uns tust"
        r"|uber die rolle|das lernst du bei uns|das lernen sie bei uns|hier sorgst du fur veranderung"
        r"|hier sorgen sie fur veranderung)\b|^dein impact$")),
    ("profile", re.compile(
        r"\b(?:profil|profile|was du mitbringst|was sie mitbringen|das bringst du mit|das bringen sie mit"
        r"|anforderungen|qualifikation|qualifikationen|requirements|qualifications|what you bring|who you are"
        r"|about you|what we are looking for|what you will bring|hiermit bringst du dich ein"
        r"|hiermit bringen sie sich ein|dafur brauchen wir (?:dich|sie)|das zeichnet (?:dich|sie) aus"
        r"|das uberzeugt uns)\b|^dein skillset$")),
    ("offer", re.compile(r"\b(?:wir bieten|das bieten wir|we offer|what we offer|benefits"
                         r"|was wir fur dich bereithalten|was wir fur sie bereithalten)\b|^deine chance$")),
)
_OWN_SECTION_WORDS = 6          # a heading line of the ad's own sections has at most this many words
_ACCOUNT_LINE = re.compile(r"(?:mein|meine|my|company|employer|view|edit|create|update|complete|manage)\b"
                           r"|.*\b(?:anlegen|erstellen|bearbeiten|verwalten|ansehen|hochladen)\b")
# One bare word names a section only when the line is its heading (2026-12-17):
# nothing but words of a heading beside it ("Key tasks and responsibilities"),
# or a word to the reader ("Zu deinen Aufgaben zählen"). "Unser Profil" and
# "Aufgaben und Projekte" are lines of a company's menu.
_BARE_SECTION = re.compile(r"\b(?:aufgaben?|aufgabengebiet|tatigkeiten|tasks|responsibilities|duties|profile?"
                           r"|anforderungen|qualifikation(?:en)?|requirements|qualifications)\b")
_BESIDE_SECTION = frozenset("""
aufgabe aufgaben aufgabengebiet tatigkeiten tasks responsibilities duties profil profile anforderungen qualifikation
qualifikationen requirements qualifications qualification
und and oder or the die das der den zu an bei for fur in im of within sind ist this dieser folgende folgenden
role roles rolle position job stelle key main core typical possible essential basic minimum mandatory required
preferred desired additional typische mogliche erforderliche gewunschte fachliche skills skill experience experiences
erfahrung erfahrungen kenntnisse fahigkeiten kompetenzen verantwortung verantwortlichkeiten verantwortungsbereiche
description scope uberblick gehoren zahlen umfasst umfassen
""".split())
_TO_THE_READER = re.compile(r"\b(?:du|dich|dein\w*|sie|ihre?n?|you|your)\b")
CARD_LINE = 40                  # a line of a job's card in a list (employer, place, date) is at most this long
CARD_LINES = 5                  # a card's first section heading is at most this many lines below its title
KIND_HEADINGS = 3               # one ad has at most this many headings of its tasks, and of its profile


def _own_section(line: str) -> set:
    """The kinds of the ad's own sections the plain line is a heading of."""
    if len(line.split()) > _OWN_SECTION_WORDS or _ACCOUNT_LINE.match(line):
        return set()
    kinds = {kind for kind, pattern in _OWN_SECTIONS if pattern.search(line)}
    if _BARE_SECTION.search(line) and not _TO_THE_READER.search(line) and not set(line.split()) <= _BESIDE_SECTION:
        kinds &= {"offer"}
    return kinds


def _another_job(reported: str, line: str) -> bool:
    """Does a title line name another job than the reported one? An ad often
    has its title shorter or in other words in its text, so half of the
    line's words are enough for the same job."""
    own, words = set(title_tokens(reported)[0]), title_tokens(line)[0]
    if title_matches(reported, line) or (not words and title_matches(line, reported)):
        return False
    return 2 * sum(_found(w, own) for w in words) < len(words) or not words


def _in_another_card(lines: list, i: int, reported: str) -> bool:
    """Does the heading lines[i] stand in the card of another job: its title,
    then at most a few short lines (employer, place, date)? The last line of a
    plain list of titles is no card, unless that title stands there a second
    time: a school internship names the trades it can be done in right above
    its profile."""
    def title(line):
        return (len(line) <= SHORT_LINE and _title_mark(line) and not line.startswith("(")
                and not _SPEAKS_TO_SOMEONE.search(_fold(_unmarked(line, False))))
    for j in range(i - 1, max(i - CARD_LINES, 0) - 1, -1):
        line = lines[j]
        if title(line):
            if j and title(lines[j - 1]) and line not in lines[:j]:
                return False
            return _another_job(reported, line)
        if len(line) > CARD_LINE:
            return False
    return False


def own_sections(text: str, reported: str = "") -> bool:
    """Headings of two kinds of the ad's own sections (tasks, profile, what
    is offered), one of them its tasks or its profile. Since 2026-12-17 one of
    those two is no line of a menu: a phrase ("Das erwartet dich"), or a bare
    word with text under it ("Profil" in a menu is followed by the next short
    line). None stands in the card of a job other than `reported`, and neither
    kind comes more than KIND_HEADINGS times, as in a list whose snippets have
    them (none of 2,498 saved real ads has four)."""
    lines = [line for line in (" ".join(x.split()) for x in str(text or "").split("\n")) if _plain(_fold(line))]
    found, told = {"tasks": 0, "profile": 0, "offer": 0}, False
    for i, line in enumerate(lines):
        plain = _plain(_fold(line))
        here = _own_section(plain)
        if here and _in_another_card(lines, i, reported):
            return False
        for kind in here:
            found[kind] += 1
        if here & {"tasks", "profile"}:
            after = lines[i + 1] if i + 1 < len(lines) else ""
            told = told or not _BARE_SECTION.search(plain) or len(after.split()) >= 4 or after.endswith(".")
    return told and sum(n > 0 for n in found.values()) >= 2 and max(found["tasks"], found["profile"]) <= KIND_HEADINGS


def reads_as_list(text: str, reported: str, headed: bool = False) -> bool:
    """Three or more different short lines with a gender mark, or six or more
    short job-title lines, that do not name the reported job. With `headed`
    (the page names itself as this job's ad, verdict) a text with its own
    sections (own_sections) is the ad and no list."""
    if headed and own_sections(text, reported):
        return False
    words, kinds = title_tokens(reported)
    marked, titles = set(), set()
    for line in str(text or "").split("\n"):
        line = " ".join(line.split())
        if not line or len(line) > SHORT_LINE or line in titles:
            continue
        mark = _title_mark(line)
        if not mark:
            folded = _fold(_unmarked(line, False))
            if not _JOB_NOUN.search(folded) or _SPEAKS_TO_SOMEONE.search(folded):
                continue
        if _matches(words, kinds, line):
            continue
        titles.add(line)
        if mark:
            marked.add(line)
    return len(marked) >= 3 or len(titles) >= 6


# The parts an ad has. These phrases mark one wherever they stand; the single
# words only on a heading line or at the start of a line.
_SECTION_PHRASE = re.compile(
    r"\b(?:deine aufgaben|ihre aufgaben|dein profil|ihr profil|was du mitbringst|was sie mitbringen"
    r"|das bringst du mit|das bringen sie mit|dein aufgabengebiet|ihr aufgabengebiet|das erwartet dich"
    r"|was dich erwartet|was wir bieten|das bieten wir|your tasks|your responsibilities|key responsibilities"
    r"|your profile|what you will do|what you ll do|what you bring|what we offer|about the role|who you are"
    r"|your qualifications|job description|stellenbeschreibung|what we are looking for|what we re looking for)\b")
_SECTION_WORD = re.compile(
    r"\b(?:aufgaben|aufgabengebiet|tatigkeiten|anforderungen|qualifikation|qualifikationen|profil"
    r"|responsibilities|requirements|qualifications|duties|benefits|wir bieten|we offer|deine rolle|ihre rolle"
    r"|your role|about you)\b")
# Headings that mark a section only on a heading line (2026-12-11): 21 of
# 1,191 saved real ads did not read as an ad, among them headings in the
# Sie form ("Das erwartet Sie"), "Das ist die Aufgabe", "Tasks", "What
# you'll bring", "Über die Rolle", "Voraussetzungen" and the headings of the
# Fraunhofer ads ("Hier sorgst Du für Veränderung", "Hiermit bringst Du Dich
# ein", "Was wir für Dich bereithalten"). "Why join" stays out: it is the
# site header of a career portal read on 10 December, not the ad.
# 2026-12-17: "Dein Impact", "Dein Skillset" and "Das ist der Job" alone on
# their line are headings too (16 of 2,951 saved real ads had no other).
_SECTION_HEADING = re.compile(
    r"\b(?:(?:main|key|core) tasks|(?:deine|ihre|die) aufgabe|das erwartet sie|was sie erwartet|was sie bei uns tun"
    r"|was du bei uns tust|what you will bring|what you will need|uber die rolle"
    r"|das lernst du bei uns|das lernen sie bei uns|hier sorgst du fur veranderung|hier sorgen sie fur veranderung"
    r"|hiermit bringst du dich ein|hiermit bringen sie sich ein|was wir fur dich bereithalten"
    r"|was wir fur sie bereithalten|dafur brauchen wir (?:dich|sie)|das zeichnet (?:dich|sie) aus"
    r"|das uberzeugt uns)\b|^(?:dein impact|dein skillset|das ist der job)$")
# These words also stand in a filter ("Arbeitsgebiet"), in the tabs of a
# project site ("Tasks") and on the page of a university course
# ("Voraussetzungen"). Since 2026-12-17 a line with one marks an ad only with a
# second sign: an ad phrase on the page, or a word to the reader on the same
# line ("Welche Voraussetzungen musst du erfüllen?"). "Deine Chance" is a
# heading of some ads and a slogan elsewhere, so it needs the ad phrase.
_WEAK_HEADING = re.compile(r"\b(?:tasks|voraussetzungen|arbeitsgebiet)\b")
_SLOGAN = "deine chance"
# A text with fewer than FLAT_BREAKS line breaks has its headings glued into
# its lines: "... Aufgaben Pflege der Daten ... Qualifikationen Laufendes
# Studium ...". Such a word before a colon or a capital is a heading
# (2026-12-17), one sign of an ad like a phrase; "abwechslungsreiche Aufgaben,
# ..." is none.
FLAT_BREAKS = 5
_GLUED_HEADING = re.compile(
    r"(?<![A-ZÄÖÜ-])(Aufgaben(?:gebiet)?|Tätigkeiten|Anforderungen|Qualifikation(?:en)?|Profil|Responsibilities"
    r"|Requirements|Qualifications|Duties)(?=\s*[:A-ZÄÖÜ]|\s+[•*–-])")
_AD_PHRASE = re.compile(
    r"\b(wir suchen|we are looking for|you will|du wirst|sie werden|bewirb dich|jetzt bewerben|apply now|apply"
    r"|bewerbung|kenntnisse|experience|erfahrung|studium|student|enrolled|eingeschrieben|skills|you have|du hast"
    r"|sie haben|bewerbungsfrist|bewerbungsschluss)\b")
# "you'll" and "we're" are read as "you will" and "we are" (2026-12-11):
# the apostrophe became a space, and "you ll" was no ad phrase.
_CONTRACTED = re.compile(r"\b(you|we|they) (ll|re)\b")


def _plain(text: str) -> str:
    plain = " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())
    return _CONTRACTED.sub(lambda m: m.group(1) + (" will" if m.group(2) == "ll" else " are"), plain)


def reads_as_ad(text: str) -> bool:
    """A section of an ad (Aufgaben, Dein Profil, Wir bieten, Responsibilities,
    Requirements, Your tasks and the like), or two different signs of one: ad
    phrases, a heading that other pages have too (_WEAK_HEADING), headings
    glued into a text without lines (_GLUED_HEADING)."""
    text = str(text or "")
    folded = _fold(text)
    flat = _plain(folded)
    if _SECTION_PHRASE.search(flat):
        return True
    signs = {m.group(1) for m in _AD_PHRASE.finditer(flat)}
    for line in folded.split("\n"):
        line = _plain(line)
        if line and _SECTION_WORD.match(line):
            return True
        if not line or len(line) > HEADING_LINE:
            continue
        weak = _WEAK_HEADING.search(line)
        if _SECTION_WORD.search(line) or _SECTION_HEADING.search(line) or (weak and _TO_THE_READER.search(line)):
            return True
        if weak or line == _SLOGAN:
            signs.add("a heading other pages have too")
    if text.count("\n") < FLAT_BREAKS:
        signs.update(m.group(1) for m in _GLUED_HEADING.finditer(text))
    return len(signs) >= 2


# -- The verdict --------------------------------------------------------------------------
def verdict(reported: str, page: str, facts: dict | None, min_chars: int = MIN_CHARS) -> tuple[str, str]:
    """(text, why): the text to score for a row reported as `reported`, read
    from `page` and the `facts` its fetch gave, or ("", why) when there is
    none; why is WHY_SHORT, WHY_TITLE, WHY_LIST, WHY_MENU or WHY_POSTINGS.
    Facts left empty (a fake reader) count as a page's."""
    facts = facts if isinstance(facts, dict) else {}
    page = page if isinstance(page, str) else ""
    long_enough = len(page.strip()) >= min_chars
    if facts.get("kind") in ("api", "xing"):
        return (page, "") if long_enough else ("", WHY_SHORT)
    words, kinds = title_tokens(reported)
    postings = [p for p in facts.get("postings") or [] if isinstance(p, dict)]
    named = [p for p in postings if _matches(words, kinds, str(p.get("title") or ""))]
    for p in named:
        text = p.get("text") if isinstance(p.get("text"), str) else ""
        if len(text.strip()) >= min_chars:
            return text, ""
    heads = [h for h in facts.get("heads") or [] if isinstance(h, str) and _matches(words, kinds, h)]
    titled = bool(named or heads) or _matches(words, kinds, page[:HEAD_CHARS], text=True)
    # Does the page name itself as this job's ad? Until 2026-12-17 any heading
    # with the title's words would do, also "Werkstudent Controlling (m/w/d) und
    # weitere Jobs in Bonn". Now the reported title is no list's name, and either
    # the page has JobPostings of this job only, or the first heading that names
    # the job (its <title> comes before its h1) is no list's name.
    own_posting = bool(named) and len(named) == len(postings)
    headed = not names_a_list(reported) and (own_posting or bool(heads) and not names_a_list(reported, heads[0]))
    listed = reads_as_list(page, reported, headed)
    ad = reads_as_ad(page)
    if long_enough and titled and not listed and ad:
        return page, ""
    if postings and not named:
        return "", WHY_POSTINGS
    if not long_enough:
        return "", WHY_SHORT
    if listed:
        return "", WHY_LIST
    if not ad:
        return "", WHY_MENU
    return "", WHY_TITLE
