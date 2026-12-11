"""Rows whose page is not the ad, LinkedIn cards without their text, and the rows that wait for a place in
the list to check by hand (follow-up of 11 December 2026).

1. A web-search or Brave row whose page is not the ad (a list of jobs, a menu or home page, another job's
   page, too little text, or not read in the run's time) carries its reason (`_page_not_ad`) and its note,
   not the mark of a row known by title only (`_by_hand`). It takes every check on its snippet or summary
   (the English, experience, senior-title and master's filters and the rest), no step asks its page again,
   and the rows that pass go to the list to check by hand after every check, with their note, as short
   web-search rows did on 10 December. A snippet too short to judge is not dropped for that; one that
   demands German above the candidate's level is, as these rows never meet the scorer's German check.
2. The text read from such a page is kept on the row (`_page_text`), and the place checks read it after
   the snippet: a real ad with a block of similar jobs, read as a list of jobs, is not dropped for its
   place, also when it waits for a place in the list and comes back in the next run.
3. A LinkedIn card without its text whose title names no form waits for the text before the Full-time
   title filter, as rows wait before the Tech-relevance and Focus-area filters since 10 December: a card
   handed over while the lane owed LinkedIn a wait is asked after the wait and judged on its ad.
4. At the 300-row cap of body_retry_jobs.json the rows that wait for a place in the list come after the
   older rows kept for their text.
5. With the switches off (JOBHUNTER_WEB_AD_CHECK, JOBHUNTER_FORM_WAITS_FOR_TEXT, JOBHUNTER_BY_HAND_MEMORY)
   everything is as on 10 December.

No test asks the model or a site: the real graph runs over storage in memory (the world of
test_fixes_1209_text_fetch), the model is a fake, and every page answers from a script. Employers, titles,
pages and addresses are invented.
"""
import json
import time
from datetime import datetime, timezone

import pytest

import ad_page
import main
import notifier
import scrapers
import web_search
from test_fixes_1204_web_search import _posting
from test_fixes_1209_text_fetch import BONN, LI, _Resp, _board, _li, _row, _seed
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_text_fetch import world  # noqa: F401  (the whole run over storage in memory)

SWITCHES = ("JOBHUNTER_WEB_AD_CHECK", "JOBHUNTER_PAGE_CHARSET", "JOBHUNTER_FORM_WAITS_FOR_TEXT",
            "JOBHUNTER_BY_HAND_MEMORY", "JOBHUNTER_LINKEDIN_HANDOVER", "JOBHUNTER_PLACE_REMARK")
BRAVE_API = "https://api.search.brave.com/res/v1/web/search"
LIST_NOTE = ad_page.hand_note(ad_page.WHY_LIST)


@pytest.fixture(autouse=True)
def _defaults(monkeypatch, tmp_path):
    """Every switch at its default; the retry files in a temporary folder."""
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")


# -- pages and rows -----------------------------------------------------------------------------------------
# A real ad that ends with a block of similar jobs inside its <main>: the page check of 11 December reads it
# as a list of jobs. The ad says the work is remote within Germany; the search snippet names Berlin only.
WS_TITLE = "Working Student Data Science (m/f/d)"
WS_URL = "https://karriere.beispiel-daten.de/jobs/working-student-data-science"
_SIMILAR = ["Working Student Marketing", "Working Student Sales", "Intern Controlling", "Working Student HR"]
WS_PAGE = (f"<html><head><title>{WS_TITLE} | Beispiel Daten GmbH</title></head><body><main><h1>{WS_TITLE}</h1>"
           "<h2>Your tasks</h2><ul><li>You support our data team with analyses in Python and SQL</li>"
           "<li>You build dashboards for our product teams and prepare data sets for experiments</li></ul>"
           "<h2>Your profile</h2><ul><li>You are enrolled in computer science, statistics or a similar programme</li>"
           "<li>You have first experience with Python and pandas; English is our working language</li></ul>"
           "<h2>What we offer</h2><p>This position is 100% remote within Germany. Flexible hours, 16 to 20 hours a "
           "week, and a friendly team that works together online every day.</p>"
           "<section><h3>Similar jobs</h3>"
           + "".join(f'<a href="/jobs/{i}"><p>{t} (m/f/d)</p></a>' for i, t in enumerate(_SIMILAR))
           + "</section></main></body></html>")
WS_SNIPPET = "Beispiel Daten GmbH is looking for a Working Student Data Science in Berlin. Python, SQL and dashboards."

# A plain list of jobs: forty short lines with a gender mark and no part of an ad.
LIST_PAGE = ("<html><head><title>Karriere | Beispiel</title></head><body><main>"
             + "".join(f"<p>Sachbearbeiter Abteilung {i} (m/w/d)</p>" for i in range(40)) + "</main></body></html>")


def _result(url, title, snippet):
    return {"url": url, "title": title, "description": snippet}


def _brave(monkeypatch, results, pages):
    """The rows scrape_brave_search makes of `results`, each link answered with its page from `pages`;
    the world's own pages are put back afterwards. Returns (rows by link, links asked)."""
    asked = []

    def get(url, **kw):
        asked.append(url)
        if url.startswith(BRAVE_API):
            return _Resp(200, "{}", data={"web": {"results": list(results)}})
        return _Resp(200, pages[url]) if url in pages else _Resp(404, "")
    before = scrapers._guarded_get
    monkeypatch.setenv("BRAVE_API_KEY", "test-key")
    monkeypatch.setattr(scrapers, "_brave_query_slice", lambda: ["werkstudent data"])
    monkeypatch.setattr(scrapers, "_guarded_get", get)
    try:
        rows = scrapers.scrape_brave_search()
    finally:
        monkeypatch.setattr(scrapers, "_guarded_get", before)
    return {r["url"]: r for r in rows}, asked


def _web_row(monkeypatch, posting, page):
    """The row web_search._row makes of one reported posting whose page is `page`."""
    def get(url, **kw):
        return _Resp(200, page) if url == posting["url"] else _Resp(404, "")
    before = scrapers._guarded_get
    monkeypatch.setattr(scrapers, "_guarded_get", get)
    try:
        shared = web_search._Shared([])
        links = {web_search._norm_url(posting["url"]): posting["url"]}
        return web_search._row(dict(posting), links, shared, datetime.now(timezone.utc), time.monotonic())
    finally:
        monkeypatch.setattr(scrapers, "_guarded_get", before)


def _read_as_a_list(monkeypatch):
    """The page check reads every page as a list of jobs, as it read the ad above on 11 December; the
    text the page reader gave is kept all the same."""
    monkeypatch.setattr(ad_page, "verdict", lambda reported, page, facts, min_chars=500: ("", ad_page.WHY_LIST))


def _audit(world) -> dict:
    return {r["id"]: r for name, text in sorted(world.store.items()) if name.startswith("audit_")
            for r in map(json.loads, text.splitlines()) if r.get("stage") == "filter"}


# Five results whose links all lead to the list page above: one wanted row and four that the filters
# reading the text drop on their snippets.
WANTED = _result("https://karriere.beispiel-energie.de/jobs/werkstudent-data-analytics",
                 "Working Student Data Analytics (m/f/d) - Beispiel Energie",
                 "Working student in data analytics in Bonn: Python, SQL and dashboards for our grid team, "
                 "15 to 20 hours a week, English-speaking team.")
GERMAN = _result("https://karriere.beispiel-werke.de/jobs/werkstudent-datenanalyse",
                 "Werkstudent Datenanalyse (m/w/d) - Beispiel Werke Köln",
                 "Für unser Team in Köln suchen wir einen Werkstudenten für die Datenanalyse. Sie verfügen über "
                 "verhandlungssichere Deutschkenntnisse in Wort und Schrift und sind eingeschriebener Student der "
                 "Informatik oder Statistik.")
SENIOR = _result("https://karriere.beispiel-logistik.de/jobs/senior-data-engineer",
                 "Senior Data Engineer (m/w/d) Köln - Beispiel Logistik",
                 "Senior Data Engineer in Köln for our data platform team, Spark and Python.")
YEARS = _result("https://karriere.beispiel-ai.de/jobs/machine-learning-engineer",
                "Machine Learning Engineer (m/f/d) - Beispiel AI",
                "Python, PyTorch and MLOps for our forecasting platform in Bonn. You bring 5+ years of professional "
                "experience as a machine learning engineer. Professional working proficiency in English.")
GERMAN_DEMANDED = _result("https://karriere.beispiel-bank.de/jobs/working-student-data",
                          "Working Student Data Analytics (m/f/d) - Beispiel Bank",
                          "Working student in data analytics in Bonn. Fluent German (C1) and English are required.")
FIVE = [WANTED, GERMAN, SENIOR, YEARS, GERMAN_DEMANDED]


# -- 1. a row whose page is not the ad ------------------------------------------------------------------------
class TestARowWhosePageIsNotTheAd:
    def test_the_brave_row_carries_its_reason_note_and_page_text_not_the_mark_of_a_row_known_by_title(
            self, world, monkeypatch):
        rows, asked = _brave(monkeypatch, [WANTED], {WANTED["url"]: LIST_PAGE})
        row = rows[WANTED["url"]]
        assert "_by_hand" not in row
        assert row["_page_not_ad"] in (ad_page.WHY_LIST, ad_page.WHY_MENU)
        assert row["_hand_note"] == ad_page.hand_note(row["_page_not_ad"])
        assert row["description"] == WANTED["description"]                # the snippet, never the page
        assert row["_page_text"].startswith("Sachbearbeiter Abteilung 0 (m/w/d)")
        assert asked == [BRAVE_API, WANTED["url"]]

    def test_it_takes_every_check_on_its_snippet_and_only_a_row_that_passes_is_listed_by_hand(
            self, world, monkeypatch):
        rows, _ = _brave(monkeypatch, FIVE, {r["url"]: LIST_PAGE for r in FIVE})
        mail = world(list(rows.values()))
        wanted = rows[WANTED["url"]]
        assert mail["by_hand"] == [wanted["id"]] and mail["jobs"] == []
        assert world.model.calls == []                                     # a snippet is never scored
        audit = _audit(world)
        assert audit[rows[GERMAN["url"]]["id"]]["filter"] == "English filter"
        assert audit[rows[SENIOR["url"]]["id"]]["filter"] == "Senior-title filter"
        assert audit[rows[YEARS["url"]]["id"]]["filter"] == "ExperienceFilter"
        demanded = audit[rows[GERMAN_DEMANDED["url"]]["id"]]
        assert demanded["filter"] == "English filter" and "German" in demanded["why"]
        assert ad_page.hand_note(wanted["_page_not_ad"]) in mail["html"]

    def test_no_step_asks_its_page_again_and_no_later_run_retries_it(self, world, monkeypatch):
        short = _result("https://karriere.beispiel-netz.de/jobs/werkstudent-it", "Werkstudent IT (m/w/d) - Beispiel Netz",
                        "Werkstudent IT in Bonn.")                          # under 25 words: the body fetch's size
        rows, _ = _brave(monkeypatch, [WANTED, short], {WANTED["url"]: LIST_PAGE, short["url"]: LIST_PAGE})
        mail = world(list(rows.values()))
        assert sorted(mail["by_hand"]) == sorted(r["id"] for r in rows.values())
        assert world.sites.asked == []                                     # neither the text fetch nor anything
        assert world.file("body_retry.json") == {} and world.file("body_retry_jobs.json") == {}
        assert {r["id"] for r in rows.values()} <= set(world.seen())       # listed, so done with

    def test_a_snippet_too_short_to_judge_is_not_dropped_for_that(self, world, monkeypatch):
        short = _result("https://karriere.beispiel-netz.de/jobs/werkstudent-data", "Werkstudent Data (m/w/d) - Beispiel",
                        "Werkstudent Data Analytics in Bonn, Python.")
        rows, _ = _brave(monkeypatch, [short], {short["url"]: LIST_PAGE})
        mail = world(list(rows.values()))
        assert mail["by_hand"] == [rows[short["url"]]["id"]]
        assert "English filter" not in {r["filter"] for r in _audit(world).values()}

    def test_a_web_search_summary_of_500_characters_is_still_not_scored(self, world, monkeypatch):
        summary = ("Working student in data science at Beispiel Mobilität in Bonn. The team builds forecasting models "
                   "for passenger numbers with Python, SQL and dashboards, and the student helps with data "
                   "preparation, model evaluation and reports for the product teams. ") * 3
        posting = _posting("https://karriere.beispiel-mobil.de/jobs/ws-data-science", title=WS_TITLE,
                           company="Beispiel Mobilität", location="Bonn", summary=summary)
        row = _web_row(monkeypatch, posting, LIST_PAGE)
        assert len(row["description"]) >= 500 and "_by_hand" not in row and row["_page_not_ad"]
        mail = world([row])
        assert mail["by_hand"] == [row["id"]] and mail["jobs"] == [] and world.model.calls == []

    def test_a_web_search_row_past_the_time_limit_carries_its_reason(self, monkeypatch):
        posting = _posting("https://karriere.beispiel-mobil.de/jobs/ws-data", title=WS_TITLE, location="Bonn")
        shared = web_search._Shared([])
        links = {web_search._norm_url(posting["url"]): posting["url"]}
        started = time.monotonic() - web_search.TIME_LIMIT_SECONDS - 5
        row = web_search._row(dict(posting), links, shared, datetime.now(timezone.utc), started)
        assert row["_page_not_ad"] == web_search.NOT_READ and row["_hand_note"] == web_search.NOT_READ_NOTE
        assert "_by_hand" not in row and "_page_text" not in row

    def test_with_the_check_off_brave_keeps_the_longer_text_as_on_10_december(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        rows, _ = _brave(monkeypatch, [WANTED], {WANTED["url"]: LIST_PAGE})
        row = rows[WANTED["url"]]
        assert not {"_by_hand", "_page_not_ad", "_page_text", "_hand_note"} & set(row)
        assert row["description"].startswith("Sachbearbeiter Abteilung 0")


# -- 2. the page text decides the place --------------------------------------------------------------------
class TestThePageTextDecidesThePlace:
    def test_a_real_ad_read_as_a_list_is_not_dropped_for_its_place(self, world, monkeypatch):
        rows, asked = _brave(monkeypatch, [_result(WS_URL, f"{WS_TITLE} | Beispiel Daten", WS_SNIPPET)],
                             {WS_URL: WS_PAGE})
        row = rows[WS_URL]
        if row.get("_page_not_ad"):                    # read as a list: its place is the snippet's
            assert row["location"] == "Berlin"
        mail = world([row])
        assert mail is not None and row["id"] in mail["jobs"] + mail["by_hand"]     # in the email, not lost
        assert "Focus-area filter" not in {r["filter"] for r in _audit(world).values()}
        assert asked.count(WS_URL) == 1 and world.sites.asked == []

    def test_the_row_listed_by_hand_says_why_and_the_place_checks_read_the_page(self, world, monkeypatch):
        _read_as_a_list(monkeypatch)
        rows, _ = _brave(monkeypatch, [_result(WS_URL, f"{WS_TITLE} | Beispiel Daten", WS_SNIPPET)],
                         {WS_URL: WS_PAGE})
        row = rows[WS_URL]
        assert "100% remote within Germany" in row["_page_text"]
        mail = world([row])
        assert mail["by_hand"] == [row["id"]] and LIST_NOTE in mail["html"]

    def test_the_web_search_row_too(self, world, monkeypatch):
        _read_as_a_list(monkeypatch)
        posting = _posting(WS_URL, title=WS_TITLE, company="Beispiel Daten GmbH", location="Berlin",
                           summary=WS_SNIPPET)
        row = _web_row(monkeypatch, posting, WS_PAGE)
        mail = world([row])
        assert mail["by_hand"] == [row["id"]] and LIST_NOTE in mail["html"]

    def test_without_the_page_text_the_snippet_alone_still_decides(self, world, monkeypatch):
        _read_as_a_list(monkeypatch)
        rows, _ = _brave(monkeypatch, [_result(WS_URL, f"{WS_TITLE} | Beispiel Daten", WS_SNIPPET)],
                         {WS_URL: WS_PAGE})
        row = dict(rows[WS_URL])
        row.pop("_page_text")
        assert world([row]) is None                                        # on-site in Berlin by its snippet
        assert _audit(world)[row["id"]]["filter"] == "Focus-area filter"

    def test_a_foreign_place_on_the_page_drops_no_row_that_passes_on_its_snippet(self):
        row = scrapers.job(WS_TITLE, "Beispiel Daten", "Bonn", WS_URL, "BraveSearch", WS_SNIPPET)
        row.update(_page_not_ad=ad_page.WHY_LIST, _page_text="Fully onsite position, based at our office in Lisbon.")
        assert main._is_attendable_from_germany(dict(row, description=row["_page_text"])) is False
        assert main._attendable_with_page(row) is True

    def test_with_the_check_off_the_page_text_is_not_read(self, monkeypatch):
        row = scrapers.job(WS_TITLE, "Beispiel Daten", "Berlin", WS_URL, "BraveSearch", WS_SNIPPET)
        row.update(_page_not_ad=ad_page.WHY_LIST, _page_text="This position is 100% remote within Germany.")
        assert main._in_focus_with_page(main._tag_where_with_page(dict(row))) is True
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        assert main._in_focus_with_page(main._tag_where_with_page(dict(row))) is False


def _fifteen(world):
    """Fifteen rows whose last attempt to fetch their ad text fails in the next run: they fill the list."""
    rows = [_row(f"b{i:02d}", _board(i), "Personio") for i in range(15)]
    _seed(world, rows, 2)
    world.sites.scripts = {_board(i): [404] for i in range(15)}
    return rows


class TestARowThatWaitsKeepsItsPageText:
    def test_the_sixteenth_row_waits_whole_and_is_listed_first_in_the_next_email(self, world, monkeypatch):
        _read_as_a_list(monkeypatch)
        rows, _ = _brave(monkeypatch, [_result(WS_URL, f"{WS_TITLE} | Beispiel Daten", WS_SNIPPET)],
                         {WS_URL: WS_PAGE})
        row = rows[WS_URL]
        fifteen = _fifteen(world)
        first = world([row])
        assert first["by_hand"] == [r["id"] for r in fifteen] + [row["id"]]          # 15 listed, the 16th waits
        kept = world.file("body_retry_jobs.json")[row["id"]]
        assert kept["_hand_held"] and kept["_hand_note"] == LIST_NOTE
        assert kept["_page_not_ad"] == ad_page.WHY_LIST and "100% remote within Germany" in kept["_page_text"]
        assert row["id"] not in world.seen()
        second = world([])                                                   # its source does not list it again
        assert second["by_hand"] == [row["id"]] and LIST_NOTE in second["html"]
        assert row["id"] in world.seen() and world.file("body_retry_jobs.json") == {}
        assert world.sites.count(WS_URL) == 0


# -- 3. a LinkedIn card without its text waits for it before the Full-time title filter ---------------------
IT_SUPPORT = "IT Support (m/w/d)"
LI_PAGE = ('<html><head><script type="application/ld+json">'
           + json.dumps({"@context": "https://schema.org", "@type": "JobPosting", "title": IT_SUPPORT,
                         "description": "<p>We are looking for a working student for our IT team in Bonn. You support "
                                        "colleagues with Python scripts, SQL queries and first-level IT support, 16 "
                                        "to 20 hours per week next to your studies. You are enrolled at a university "
                                        "in computer science or a related field and you speak English fluently.</p>"})
           + "</script></head><body></body></html>")
LI_FULLTIME = LI_PAGE.replace("We are looking for a working student", "We are looking for a full-time colleague")


def _serve(monkeypatch, world, pages):
    """These links answer with their own page whenever the world's script for them says 200."""
    def get(url, **kw):
        r = world.sites.get(url, **kw)
        return _Resp(200, pages[url]) if url in pages and r.status_code == 200 else r
    monkeypatch.setattr(scrapers, "_guarded_get", get)


def _lane_owes(monkeypatch, left=200):
    """The LinkedIn lane ended on a refusal and owes LinkedIn a wait of which `left` seconds are left."""
    monkeypatch.setattr(scrapers, "_li_clock", lambda: 1000.0)
    return lambda: scrapers.LINKEDIN_REPORT.update(
        pace_end=3.0, wait_owed={"wait_s": 240, "ladder": 3, "gave_up": False, "until_mono": 1000.0 + left})


class TestALinkedInCardWaitsForItsText:
    def test_a_handed_over_it_support_card_is_asked_after_the_owed_wait_and_scored(self, world, monkeypatch):
        card = _row("li7", _li(7), title=IT_SUPPORT, company="Beispiel Systemhaus GmbH")
        _serve(monkeypatch, world, {_li(7): LI_PAGE})
        mail = world([card], before_scrape=_lane_owes(monkeypatch))
        assert world.sites.times(LI) == [200.0]                             # after the wait the lane owed
        assert mail["jobs"] == ["li7"] and world.model.asked_for(IT_SUPPORT) == 1
        assert "li7" in world.seen()

    def test_it_is_asked_after_the_cards_whose_title_passes(self, world, monkeypatch):
        card = _row("li7", _li(7), title=IT_SUPPORT, company="Beispiel Systemhaus GmbH")
        data = _row("li8", _li(8), title="Working Student Data Science (m/f/d)", company="Beispiel Daten GmbH")
        _serve(monkeypatch, world, {_li(7): LI_PAGE})
        mail = world([card, data])
        assert [u for _t, u, _s in world.sites.asked] == [_li(8), _li(7)]
        assert sorted(mail["jobs"]) == ["li7", "li8"]

    def test_its_ad_saying_full_time_drops_it_after_the_text_arrives(self, world, monkeypatch):
        card = _row("li7", _li(7), title=IT_SUPPORT, company="Beispiel Systemhaus GmbH")
        _serve(monkeypatch, world, {_li(7): LI_FULLTIME})
        assert world([card]) is None
        assert world.sites.count(_li(7)) == 1 and world.model.calls == []
        assert _audit(world)["li7"]["filter"] == "Full-time title filter"

    def test_a_title_that_says_full_time_is_not_asked(self, world, monkeypatch):
        card = _row("li8", _li(8), title="IT Support (m/w/d) Vollzeit", company="Beispiel Systemhaus GmbH")
        _serve(monkeypatch, world, {_li(8): LI_PAGE})
        assert world([card]) is None
        assert world.sites.asked == [] and _audit(world)["li8"]["filter"] == "Full-time title filter"

    def test_a_card_whose_page_never_answers_waits_and_is_dropped_on_its_title_when_its_attempts_end(
            self, world, monkeypatch):
        card = _row("li9", _li(9), title=IT_SUPPORT, company="Beispiel Systemhaus GmbH")
        world.sites.scripts = {_li(9): [404] * 20}
        asks = []
        assert world([card]) is None
        asks.append(world.sites.count(_li(9)))
        assert world.file("body_retry.json") == {"li9": 1}                  # kept whole for its text
        assert list(world.file("body_retry_jobs.json")) == ["li9"] and "li9" not in world.seen()
        assert world([]) is None and world.file("body_retry.json") == {"li9": 2}
        asks.append(world.sites.count(_li(9)))
        assert world([]) is None                                             # the third attempt fails too
        asks.append(world.sites.count(_li(9)))
        assert 0 < asks[0] < asks[1] < asks[2]                              # its page asked in each run
        assert _audit(world)["li9"]["filter"] == "Full-time title filter"   # not listed by hand
        assert "li9" in world.seen() and world.file("body_retry_jobs.json") == {}

    def test_switched_off_the_card_is_dropped_on_its_title_and_not_asked(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_FORM_WAITS_FOR_TEXT", "off")
        card = _row("li7", _li(7), title=IT_SUPPORT, company="Beispiel Systemhaus GmbH")
        _serve(monkeypatch, world, {_li(7): LI_PAGE})
        assert world([card], before_scrape=_lane_owes(monkeypatch)) is None
        assert world.sites.asked == [] and _audit(world)["li7"]["filter"] == "Full-time title filter"


# -- 4. the 300-row cap of body_retry_jobs.json -------------------------------------------------------------
@pytest.fixture
def store(monkeypatch):
    files = {}
    monkeypatch.setattr(main.storage, "read_text", lambda name: files.get(str(name).replace("\\", "/").split("/")[-1]))
    monkeypatch.setattr(main.storage, "write_text",
                        lambda name, text: files.__setitem__(str(name).replace("\\", "/").split("/")[-1], text))
    return files


def _plain(i, **kw):
    return dict({"id": i, "title": f"Role {i}", "company": "Beispiel GmbH", "url": f"https://jobs.example.org/{i}",
                 "location": BONN, "source": "S", "description": ""}, **kw)


def _cap(store, waiting, with_note, plain, carried):
    """_body_retry_rows_update for one run: `waiting` rows of this run wait for their text, `with_note` and
    `plain` rows to check by hand (the first 15 of them listed), `carried` rows of earlier runs keep their
    count. Returns the kept file's ids by kind, in the file's order."""
    old = {f"o{i}": _plain(f"o{i}") for i in range(carried)}
    raw = json.dumps(old)
    store.clear()
    store["body_retry_jobs.json"] = raw
    rows = [_plain(f"w{i}") for i in range(waiting)]
    hand = ([_plain(f"t{i}", _by_hand=True, _text_note=main._TEXT_BY_HAND_NOTE) for i in range(with_note)]
            + [_plain(f"p{i}", _page_not_ad=ad_page.WHY_LIST, _hand_note=LIST_NOTE, _page_text="Page text.")
               for i in range(plain)])
    state = {"text_retry": {"waiting": [j["id"] for j in rows]}, "seen": {}, "all_jobs": rows + hand,
             "held_over": [j["id"] for j in hand[notifier._BY_HAND_MAX:]], "by_hand": hand,
             "retry_reads": {"body_retry_jobs.json": raw}}
    main._body_retry_rows_update(state, {j["id"] for j in rows} | set(old))
    return [i[0] for i in json.loads(store["body_retry_jobs.json"])]


class TestTheCapOfTheKeptRows:
    def test_rows_that_wait_for_a_place_in_the_list_push_no_older_row_out(self, store, capsys):
        kinds = _cap(store, waiting=200, with_note=0, plain=100, carried=50)
        assert (kinds.count("w"), kinds.count("o"), kinds.count("p")) == (200, 50, 50)
        assert ("35 rows without text past the 300 kept: they keep their count only (35 of them wait for a place "
                "in the list to check by hand: they stay unseen and come back when their source lists them again)"
                in capsys.readouterr().out)

    def test_they_come_after_the_older_rows_in_the_file(self, store):
        kinds = _cap(store, waiting=2, with_note=16, plain=2, carried=2)
        assert "".join(kinds) == "ww" + "t" + "oo" + "pp"          # 18 by hand: the last 1 + 2 of them wait
        kept = json.loads(store["body_retry_jobs.json"])
        assert kept["p1"]["_page_not_ad"] == ad_page.WHY_LIST and kept["p1"]["_page_text"] == "Page text."

    def test_with_the_memory_off_as_on_10_december(self, store, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BY_HAND_MEMORY", "off")
        kinds = _cap(store, waiting=200, with_note=0, plain=100, carried=50)
        assert (kinds.count("w"), kinds.count("o"), kinds.count("p")) == (200, 50, 0)
