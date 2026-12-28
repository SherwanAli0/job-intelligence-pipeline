"""Where the fixes of 1 and 2 December 2026 meet (2 December 2026).

Each fix was built and tested on its own. These tests run them together, at
the places where one fix changes what another one reads:

- a job left without a score is retried, and the merge of copies keeps another
  copy of it in the next run;
- a job left without a score whose copy was emailed comes back;
- the audit note of the English filter and the reading of the German check;
- the line about a missed run and the email that goes out because jobs got no
  score;
- one row per job, the scored archive and the reason shown in the email;
- warnings from several checks in one email;
- the switch that stops caps from lowering a score and the one that refuses
  caps;
- a web-search row with too little text, kept as the English copy of a job;
- the saved rows, which several fixes give new fields;
- the order of the checks in node_filter.

No test asks the model or a job site: storage is held in memory, the model is
never called, the body fetch is switched off.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import application_kit
import config
import main
import notifier
import scorer


ENGLISH = ("You will build data pipelines and machine learning models with Python and SQL in an "
           "international team. We offer flexible hours, mentoring and the chance to work on real "
           "products with experienced colleagues who support you from the first day on. ")
GERMAN = ("Du entwickelst Datenpipelines und Modelle mit Python und SQL in einem internationalen Team. "
          "Wir bieten flexible Arbeitszeiten, eine Betreuung durch erfahrene Kolleginnen und Kollegen "
          "und die Mitarbeit an echten Produkten von Anfang an. Bei uns lernst du jeden Tag dazu. ")
GERMAN_AD = ("Wir sind ein mittelständisches Unternehmen aus Köln und suchen für unser Team eine "
             "Verstärkung im Bereich Datenanalyse. Du unterstützt die Kolleginnen und Kollegen bei der "
             "Auswertung von Daten, der Erstellung von Berichten und der Weiterentwicklung unserer "
             "Dashboards mit Power BI und Python. Du bist an einer Hochschule eingeschrieben und hast "
             "Freude an der Arbeit mit Zahlen. ")

DLR_EN = "Student assistant (f/m/x) - Virtual laboratory for AI in automated driving"
DLR_DE = "Werkstudent (w/m/d) - Virtuelles Labor für KI im autonomen Fahren"
DLR_LI = "German Aerospace Center (DLR)"
SANKT_AUGUSTIN = "Sankt Augustin, North Rhine-Westphalia, Germany"


def _ago(days: float = 0, hours: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def _job(id_, title="Working Student Data Science (m/f/d)", company="Acme GmbH",
         location="Bonn, North Rhine-Westphalia, Germany", source="linkedin", description=ENGLISH * 2, **kw):
    j = {"id": id_, "title": title, "company": company, "location": location, "source": source,
         "url": f"https://example.org/job/{id_}", "description": description, "posted_at": _ago(hours=5)}
    j.update(kw)
    return j


def _scored(j, score, reason="Tier 1 match", **kw):
    return dict(j, score=score, reason=reason, _model_score=score, _track=kw.pop("_track", "AI"),
                disqualified_category="", **kw)


@pytest.fixture
def files(monkeypatch):
    """Every state file in memory: nothing is read from or written to disk."""
    store: dict = {}

    def append(name, line):
        store[str(name)] = store.get(str(name), "") + line + "\n"

    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(str(name)))
    monkeypatch.setattr(main.storage, "write_text", lambda name, text: store.__setitem__(str(name), text))
    monkeypatch.setattr(main.storage, "append_line", append)
    return store


@pytest.fixture
def run_filter(monkeypatch, files):
    """node_filter on the given rows, offline. Returns (out, audit by id)."""
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
    for name in ("JOBHUNTER_SCORE_RETRY_EXEMPT", "JOBHUNTER_SAME_JOB", "JOBHUNTER_WEB_PAGE_FILTER",
                 "JOBHUNTER_WEB_MIN_CHARS", "JOBHUNTER_GERMAN_ADS", "JOBHUNTER_EXP_CONTEXT"):
        monkeypatch.delenv(name, raising=False)

    def run(rows, score_retry=None, body_retry=None, shown=()):
        if score_retry is not None:
            files["score_retry.json"] = json.dumps(score_retry)
        if body_retry is not None:
            files["body_retry.json"] = json.dumps(body_retry)
        if shown:
            files["shown_jobs.jsonl"] = "".join(json.dumps(r) + "\n" for r in shown)
        out = main.node_filter({"seen": {}, "all_jobs": rows})
        return out, {r["id"]: r for r in main._RUN_AUDIT}

    return run


@pytest.fixture
def no_kits(monkeypatch):
    monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)


# -- a job left without a score, and the merge of copies -----------------------------------------
class TestAJobLeftWithoutAScoreAndItsCopies:
    """The retry files hold the id of the copy kept in the run that failed. The
    merge before the filters can keep another copy in the next run, for example
    when the employer's own board lists the job by then."""

    @staticmethod
    def _copies():
        linkedin = _job("li-k", posted_at=_ago(days=10))
        own_board = _job("gh-x", title="Working Student Data Science", company="Acme",
                         location="Bonn, Germany", source="Greenhouse", posted_at=_ago(days=10))
        (kept,) = main._dedup_cross_source([linkedin, own_board])
        assert kept["id"] == "gh-x" and kept["_merged_ids"] == ["li-k"]   # the employer's own board
        return [kept]

    def test_the_kept_copy_passes_the_age_rule_when_its_merged_copy_is_retried(self, run_filter):
        out, audit = run_filter(self._copies(), score_retry={"li-k": 1})
        assert [j["id"] for j in out["new_jobs"]] == ["gh-x"]
        assert "gh-x" not in audit

    def test_also_for_a_body_retry(self, run_filter):
        out, audit = run_filter(self._copies(), score_retry={}, body_retry={"li-k": 1})
        assert [j["id"] for j in out["new_jobs"]] == ["gh-x"]

    def test_without_a_retry_the_printed_date_decides_as_before(self, run_filter):
        out, audit = run_filter(self._copies(), score_retry={})
        assert out["new_jobs"] == [] and audit["gh-x"]["filter"] == "Freshness filter"

    def test_the_switch_for_score_retries_covers_the_merged_copy_too(self, run_filter, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_RETRY_EXEMPT", "off")
        out, audit = run_filter(self._copies(), score_retry={"li-k": 1})
        assert audit["gh-x"]["filter"] == "Freshness filter"

    def test_a_kept_copy_left_without_a_score_leaves_both_ids_unseen(self, monkeypatch, files):
        linkedin = _job("li-k")
        indeed = _job("in-x", source="indeed", description=ENGLISH)
        (kept,) = main._dedup_cross_source([linkedin, indeed])
        failed = dict(kept, score=0, reason=f"{scorer.SCORER_FAILED_PREFIX} no score returned")
        saved = {}
        monkeypatch.setattr(main, "save_seen", saved.update)
        import metrics
        import sweep
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        monkeypatch.setattr(sweep, "save", lambda: None)
        main.node_persist({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [failed],
                           "scored": [failed], "top": [], "near": []})
        assert saved == {}                                  # neither copy is marked seen
        assert json.loads(files["score_retry.json"]) == {failed["id"]: 1}


class TestARetriedJobWhoseCopyWasEmailed:
    """DLR's English and German ads of one job: the English one was scored and
    emailed, the German one got no score and is retried. The retry must not
    bring the job back: the emailed memory knows it under its other name."""

    def test_the_retried_copy_is_blocked_as_the_same_job(self, run_filter):
        emailed = _scored(_job("en", DLR_EN, DLR_LI, SANKT_AUGUSTIN, description=ENGLISH * 2,
                               posted_at=_ago(hours=9)), 80)
        record = main._shown_record(emailed, "top", _ago(hours=7))
        retried = _job("de", DLR_DE, DLR_LI, SANKT_AUGUSTIN, description=GERMAN * 2, posted_at=_ago(days=3))
        out, audit = run_filter([retried], score_retry={"de": 1}, shown=[record])
        assert out["new_jobs"] == []
        assert audit["de"]["filter"] == "Already-digested filter"
        assert audit["de"]["why"].startswith("same job as Student assistant")


# -- the English filter's note and the German check --------------------------------------------
class TestTheEnglishFilterNoteNamesTheWordsThatDecided:
    """The note is written for a German-language ad the German check drops. The
    check now sets aside a phrase that only names a level when the line gives
    that level to English; the note used to quote that phrase as "German C1"."""

    def test_the_level_of_english_is_not_quoted_as_german(self):
        j = {"title": "Werkstudent Datenanalyse (m/w/d)", "_form": "student",
             "description": GERMAN_AD + "Sehr gute Englischkenntnisse (mindestens C1 Level). "
                                        "Deutsch- und Englischkenntnisse sind erforderlich."}
        assert main._is_english_friendly(j) is False
        note = j["_drop_note"]
        assert note.startswith("German demanded, no level stated: ")
        assert "deutsch- und englischkenntnisse sind erforderlich" in note

    def test_the_note_and_the_check_use_the_same_hit(self):
        body = (GERMAN_AD + "Englisch auf C1 Level.\nDeutsch- und Englischkenntnisse sind erforderlich.").lower()
        at, end, phrase = scorer._german_demand_hit(body)
        assert phrase == "deutsch- und englischkenntnisse"
        assert scorer._requires_fluent_german(body)
        assert phrase in main._german_demand_words(body)

    def test_with_the_old_reading_switched_back_the_first_phrase_decides_and_is_quoted(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_GERMAN_PHRASES", "old")
        body = (GERMAN_AD + "Englisch auf C1 Level.\nDeutsch- und Englischkenntnisse sind erforderlich.").lower()
        assert scorer._german_demand_hit(body)[2] == "c1 level"
        assert main._german_demand_words(body).startswith('German C1 demanded: "')


# -- the missed-run line and the email for jobs without a score ---------------------------------
class TestTheMissedRunLineAfterAnEmailWithoutRows:
    """When jobs get no score, the email goes out without rows to carry that
    warning. Its record says digest 0, and the missed-run line it carried was
    repeated in the next email as if no email had gone out."""

    @staticmethod
    def _record(**kw):
        rec = {"ts": _ago(hours=7), "email_ok": True, "digest": 0, "near": 0, "by_hand": 0,
               "warnings": ["Missed run? The last run record was written on Mon 30 Nov 10:45 Berlin time, "
                            "and this run started on Tue 1 Dec 10:01 Berlin time, 23 hours later."]}
        rec.update(kw)
        return rec

    def test_an_email_sent_for_jobs_without_a_score_counts_as_sent(self, monkeypatch):
        monkeypatch.delenv("JOBHUNTER_MISSED_RUN_HOURS", raising=False)
        history = [self._record(scoring={"unscored": 2, "left_out": 2})]
        assert main._missed_run_warnings(history, datetime.now(timezone.utc)) == []

    def test_a_run_that_sent_nothing_still_passes_its_line_on(self, monkeypatch):
        monkeypatch.delenv("JOBHUNTER_MISSED_RUN_HOURS", raising=False)
        history = [self._record(scoring={"unscored": 0})]
        (line,) = main._missed_run_warnings(history, datetime.now(timezone.utc))
        assert line.startswith("Missed run? ")

    def test_an_unreadable_scoring_entry_changes_nothing(self, monkeypatch):
        monkeypatch.delenv("JOBHUNTER_MISSED_RUN_HOURS", raising=False)
        for scoring in (None, "2", ["unscored"], {"unscored": "2"}):
            history = [self._record(scoring=scoring)]
            assert len(main._missed_run_warnings(history, datetime.now(timezone.utc))) == 1


# -- one row per job, the scored archive and the email row --------------------------------------
class TestOneRowPerJobAndWhatIsSaved:
    """The last merge shows the English copy with the highest score of its
    copies. The scored archive is the verdict on each text; the email and the
    emailed logs show what was sent."""

    @staticmethod
    def _rank():
        de = _scored(_job("de", DLR_DE, DLR_LI, SANKT_AUGUSTIN, description=GERMAN * 2), 82, _german_ad=True)
        en = _scored(_job("en", DLR_EN, DLR_LI, SANKT_AUGUSTIN, description=ENGLISH * 2), 50,
                     reason="Capped at 50: on-site only, the model read the place as too far")
        (row,) = main.node_rank({"scored": [de, en]})["top"]
        return de, en, row

    def test_the_scored_archive_keeps_each_copys_own_score(self, files, no_kits):
        de, en, row = self._rank()
        assert row["id"] == "en" and row["score"] == 82 and row["_own_score"] == 50
        main._archive_scored([de, row])
        (name,) = [n for n in files if n.startswith("scored_")]
        lines = {r["id"]: r for r in map(json.loads, files[name].splitlines())}
        assert (lines["en"]["score"], lines["en"]["model_score"]) == (50, 50)
        assert (lines["de"]["score"], lines["de"]["model_score"]) == (82, 82)

    def test_the_postings_archive_and_the_shown_log_keep_the_score_that_was_sent(self, files, no_kits):
        de, en, row = self._rank()
        main._archive_postings([row], [])
        main._record_shown([row], [])
        (name,) = [n for n in files if n.startswith("postings_")]
        assert json.loads(files[name])["score"] == 82
        assert json.loads(files["shown_jobs.jsonl"])["score"] == 82

    def test_the_email_row_says_whose_score_it_shows(self, no_kits):
        de, en, row = self._rank()
        html = notifier._build_html([row])
        assert "Capped at 50" in html
        assert "Score 82 is that of its copy on linkedin; this copy got 50 for the reason below." in html

    def test_a_row_with_its_own_score_says_nothing_of_the_kind(self, no_kits):
        de = _scored(_job("de", DLR_DE, DLR_LI, SANKT_AUGUSTIN, description=GERMAN * 2), 60, _german_ad=True)
        en = _scored(_job("en", DLR_EN, DLR_LI, SANKT_AUGUSTIN, description=ENGLISH * 2), 75)
        (row,) = main.node_rank({"scored": [de, en]})["top"]
        assert row["score"] == 75 and "_score_from" not in row
        assert "is that of its copy" not in notifier._build_html([row])


# -- warnings from several checks in one email --------------------------------------------------
class TestWarningsFromSeveralChecksInOneEmail:
    """Jobs without a score go first, the missed-run line was first in the
    scrape; the banner shows five."""

    def test_the_order_the_count_and_the_escaping(self, monkeypatch, files):
        monkeypatch.setattr(main, "score_jobs", lambda jobs: jobs)
        monkeypatch.setattr(main, "_RUN_AUDIT", [])
        failed = [_job(f"f{i}", title=f"Data <b>Intern</b> {i}", score=0, disqualified_category="",
                       reason=f"{scorer.SCORER_FAILED_PREFIX} no score returned") for i in range(2)]
        files["score_retry.json"] = json.dumps({"f1": main._SCORE_RETRY_MAX - 1})
        from_the_scrape = ["Missed run? The last run record was written 23 hours before this run.",
                           "LinkedIn: full lists that could not be read to their end in this run.",
                           "Source 'XING' has returned 0 jobs for 3 straight runs.",
                           "Internship watchlist: Acme could not be read today.",
                           "Workday: one board answered 429."]
        warnings = main.node_score({"new_jobs": failed, "health_warnings": from_the_scrape})["health_warnings"]
        assert warnings[0].startswith("1 job got no score from the model in this run")
        assert warnings[1].startswith("1 job got no score from the model in 3 runs")
        assert warnings[2].startswith("Missed run? ")
        html = notifier._build_html([], warnings=warnings)
        assert html.count("⚠️") == 5
        assert "... and 2 more warnings: they are in the run log and in this run's line of run_stats.jsonl." in html
        assert "<b>Intern</b>" not in html and "Data &lt;b&gt;Intern&lt;/b&gt; 1" in html
        assert "Missed run?" in html and "Source 'XING'" in html
        assert "Internship watchlist" not in html and "Workday" not in html   # counted, not shown

    def test_five_warnings_or_fewer_need_no_count(self):
        html = notifier._build_html([], warnings=["one", "two", "three", "four", "five"])
        assert html.count("⚠️") == 5 and "more warning" not in html

    def test_a_warning_keeps_its_quotes(self):
        html = notifier._build_html([], warnings=["Source 'XING' has returned 0 jobs."])
        assert "Source 'XING' has returned 0 jobs." in html


# -- the two cap switches -------------------------------------------------------------------------
class TestTheTwoCapSwitchesAreIndependent:
    """JOBHUNTER_SCORE_CAP=off stops a cap from lowering a score;
    JOBHUNTER_SCORE_CAP_REFUSE=off stops a refused cap from raising one."""

    @pytest.fixture(autouse=True)
    def _defaults(self, monkeypatch):
        for name in ("JOBHUNTER_SCORE_CAP", "JOBHUNTER_SCORE_CAP_REFUSE"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("JOBHUNTER_STUDENT_CAPS", "off")       # see tests/test_fixes_1228_boards.py
        monkeypatch.setattr(scorer, "SCORE_CHECKS", dict.fromkeys(scorer.SCORE_CHECKS, 0))

    def _check(self, score, cap, kind, uncapped):
        j = {"title": "Working Student Data", "description": "Python and SQL."}
        return scorer._check_cap(j, score, f"Capped at {cap}", cap, kind, uncapped), j

    def test_with_both_on_a_place_cap_is_refused_and_an_experience_cap_held(self):
        assert self._check(15, 15, "place", 78)[0] == 78
        assert self._check(60, 35, "experience", 70)[0] == 35

    def test_with_caps_not_held_a_refused_cap_still_gives_the_score_without_it(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", "off")
        assert self._check(15, 15, "place", 78)[0] == 78
        score, j = self._check(60, 35, "experience", 70)
        assert score == 60 and j["cap"] == 35                 # recorded, not applied

    def test_with_both_off_the_models_own_score_stays(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP", "off")
        monkeypatch.setenv("JOBHUNTER_SCORE_CAP_REFUSE", "off")
        assert self._check(15, 15, "place", 78)[0] == 15
        assert self._check(60, 35, "experience", 70)[0] == 60


# -- a web-search row with too little text, kept as the English copy -----------------------------
class TestAShortWebRowKeptAsTheEnglishCopy:
    """The merge keeps the English copy of a job before the German one. When
    that copy is a web-search row with too little text, it is listed by hand
    unscored. The German copy with its full text is merged into it and marked
    seen, so its link must reach the list too, and nothing is dropped."""

    @staticmethod
    def _rows():
        web = _job("web", "Working Student Data Analytics (m/w/d)", "Acme GmbH", "Köln, Germany", "BraveSearch",
                   ENGLISH.strip())
        web["url"] = "https://careers.acme.example/jobs/4711"
        german = _job("li", "Werkstudent Data Analytics (m/w/d)", "Acme GmbH", "Köln, Germany", "linkedin",
                      GERMAN * 4)
        return web, german

    def test_the_row_goes_to_the_list_with_the_link_of_the_readable_copy(self, run_filter):
        web, german = self._rows()
        assert len(web["description"]) < main._WEB_MIN_CHARS
        (kept,) = main._dedup_cross_source([web, german])
        assert kept["id"] == "web" and kept["_merged_ids"] == ["li"]
        out, audit = run_filter([kept])
        assert out["new_jobs"] == [] and not [r for r in audit.values() if r["stage"] != "merged"]
        # nothing dropped; the merged copy's row names the row it went with (2026-12-04)
        assert (audit["li"]["stage"], audit["li"]["into_id"]) == ("merged", "web")
        assert [j["id"] for j in out["by_hand"]] == ["web"]
        box = notifier._by_hand_html(out["by_hand"])
        assert "To check by hand" in box and "Same job also on" in box
        assert 'href="https://example.org/job/li"' in box

    def test_a_row_without_copies_is_listed_as_before(self, run_filter):
        web, _ = self._rows()
        out, _ = run_filter([web])
        box = notifier._by_hand_html(out["by_hand"])
        assert "Working Student Data Analytics" in box and "Same job also on" not in box


# -- the saved rows -------------------------------------------------------------------------------
class TestTheSavedRowsKeepTheirOldFields:
    """Several fixes add fields to the saved rows. The fields that existed
    before keep their names and types, for whatever reads the saved files
    (track.py, and any loader of the archives, the shown log and run_stats)."""

    def test_one_run_saves_every_file_with_old_and_new_fields(self, monkeypatch, files, no_kits):
        import metrics
        import sweep
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        monkeypatch.setattr(sweep, "save", lambda: None)
        monkeypatch.setitem(scorer.SCORE_CHECKS, "unscored", 1)
        de = _scored(_job("de", DLR_DE, DLR_LI, SANKT_AUGUSTIN, description=GERMAN * 2), 82, _german_ad=True,
                     _form="student")
        en = _scored(_job("en", DLR_EN, DLR_LI, SANKT_AUGUSTIN, description=ENGLISH * 2), 60, _form="student",
                     cap=35, cap_kind="place", uncapped_score=60, cap_refused=True, _score_before_cap=35)
        failed = _job("f", score=0, reason=f"{scorer.SCORER_FAILED_PREFIX} no score returned",
                      disqualified_category="")
        state = {"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [de, en, failed],
                 "scored": [de, en, failed], "new_jobs": [de, en, failed], "health_warnings": ["A warning."]}
        state.update(main.node_rank(state))
        main.node_persist(state)

        (scored_name,) = [n for n in files if n.startswith("scored_")]
        scored_rows = [json.loads(line) for line in files[scored_name].splitlines()]
        assert {r["id"] for r in scored_rows} == {"de", "en"}             # the failed job waits
        for r in scored_rows:
            for key, kind in (("id", str), ("title", str), ("score", int), ("model_score", int),
                              ("reason", str), ("description", str), ("german_ad", bool), ("form", str)):
                assert isinstance(r[key], kind), key
            assert 0 <= r["score"] <= 100 and 0 <= r["model_score"] <= 100
            assert {"cap", "cap_kind", "uncapped_score", "cap_refused", "shown_chars"} <= set(r)
        (posting,) = [json.loads(files[n]) for n in files if n.startswith("postings_")]
        assert isinstance(posting["score"], int) and posting["id"] == "en"
        (shown,) = [json.loads(line) for line in files["shown_jobs.jsonl"].splitlines()]
        for key, kind in (("id", str), ("shown_at", str), ("title", str), ("source", str), ("band", str),
                          ("score", int)):
            assert isinstance(shown[key], kind), key
        assert shown["band"] == "top" and shown["also_keys"] == [main._digest_key(de)]
        (stats,) = [json.loads(line) for name, text in files.items() if name.endswith("run_stats.jsonl")
                    for line in text.splitlines()]
        for key, kind in (("ts", str), ("digest", int), ("near", int), ("email_ok", bool), ("warnings", list),
                          ("scoring", dict)):
            assert isinstance(stats[key], kind), key
        assert stats["digest"] == 1 and stats["scoring"]["unscored"] == 1
        assert {"cap_refused", "cap_refused_kept", "cap_no_kind"} <= set(stats["scoring"])


# -- the order of the checks in node_filter ------------------------------------------------------
class TestTheOrderOfTheChecks:
    """One run with a row for each new rule: every row ends where its rule
    sends it, with the reason in the audit."""

    def test_each_row_ends_where_its_rule_sends_it(self, run_filter, monkeypatch):
        monkeypatch.setitem(scorer.CANDIDATE_FACTS, "german_level", "B1 (B2 in progress)")
        emailed = _job("old", "Working Student Data Engineering", "Beta AG", "Köln, Germany")
        record = main._shown_record(_scored(emailed, 80), "top", _ago(days=3))
        rows = [
            _job("again", "Werkstudent Data Engineering (m/w/d)", "Beta AG", "Köln, Germany",
                 description=GERMAN * 2),
            _job("list", "Jobs in Teilzeit in Herten, Westfalen | Jobsuche der BA", "", "Herten", "BraveSearch",
                 ENGLISH * 3),
            _job("retried", posted_at=_ago(days=6), company="Gamma GmbH"),
            _job("stale", posted_at=_ago(days=6), company="Delta GmbH"),
            _job("german", "Werkstudent Datenanalyse (m/w/d)", "Epsilon GmbH", "Köln, Germany",
                 description=GERMAN_AD + "Sehr gute Deutschkenntnisse in Wort und Schrift setzen wir voraus."),
            _job("colleagues", "Werkstudent Datenanalyse (m/w/d)", "Zeta GmbH", "Köln, Germany",
                 description=GERMAN_AD + "Viele langjährige Kolleg:innen sind schon im Studium bei uns gewesen."),
        ]
        out, audit = run_filter(rows, score_retry={"retried": 1}, shown=[record])
        assert audit["again"]["filter"] == "Already-digested filter"
        assert audit["again"]["why"].lower().startswith("same job as working student data engineering")
        assert audit["list"]["filter"] == "Web-search page filter"
        assert audit["stale"]["filter"] == "Freshness filter"
        assert audit["german"]["filter"] == "English filter"
        assert audit["german"]["why"].startswith("German C1 demanded")
        kept = {j["id"] for j in out["new_jobs"]}
        assert kept == {"retried", "colleagues"}
        assert next(j for j in out["new_jobs"] if j["id"] == "colleagues")["_german_ad"] is True
