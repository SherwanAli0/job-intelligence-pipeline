"""One row per job, and two tags in the email row (1 December 2026).

From 25 November to 1 December 2026 the same job reached the inbox two or
three times: in German and in English, under two names of one employer, from
the employer's own board and from a job board, and at two sites. The pairs
below are those ads, with title, company and place as the sources gave them.

The pairs that must stay apart are real ads too. Two different jobs of one
employer must never become one row: the merged one is never seen, while a
repeated row costs a second look.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import application_kit
import config
import evidence
import main
import notifier


EN = ("You will build data pipelines and machine learning models with Python and SQL in an "
      "international team. We offer flexible hours, mentoring and the chance to work on real "
      "products with experienced colleagues who support you from the first day on.")
DE = ("Du entwickelst Datenpipelines und Modelle mit Python und SQL in einem internationalen Team. "
      "Wir bieten flexible Arbeitszeiten, eine Betreuung durch erfahrene Kolleginnen und Kollegen "
      "und die Mitarbeit an echten Produkten von Anfang an. Bei uns lernst du jeden Tag dazu.")

DLR_EN = "Student assistant (f/m/x) - Virtual laboratory for AI in automated driving"
DLR_DE = "Werkstudent (w/m/d) - Virtuelles Labor für KI im autonomen Fahren"
DLR_LI = "German Aerospace Center (DLR)"
SANKT_AUGUSTIN_LI = "Sankt Augustin, North Rhine-Westphalia, Germany"


def _job(title, company, location, source, id, description=EN, **kw):
    j = {"id": id, "title": title, "company": company, "location": location, "source": source,
         "url": f"https://example.org/job/{id}", "description": description, "posted_at": ""}
    j.update(kw)
    return j


def _scored(j, score, **kw):
    return dict(j, score=score, reason="r", _track=kw.pop("_track", "AI"), **kw)


@pytest.fixture
def no_kits(monkeypatch):
    monkeypatch.setattr(application_kit, "enrich_with_kits", lambda top, persist=True: None)


# -- the merge of copies before the filters ------------------------------------------------
class TestCopiesOfOneJobBecomeOneRow:
    def test_endress_hauser_in_german_on_linkedin_and_in_english_on_indeed(self):
        de = _job("Werkstudent (AI & Software Engineering) (w/m/d)", "Endress+Hauser Group",
                  "Freiburg, Baden-Württemberg, Germany", "linkedin", "li", DE)
        en = _job("Working Student (AI & Software Engineering) (f/m/d)", "Endress+Hauser InfoServe GmbH+Co. KG",
                  "Freiburg, BW, Germany", "indeed", "in", EN)
        for order in ([de, en], [en, de]):
            (kept,) = main._dedup_cross_source([dict(j) for j in order])
            assert kept["id"] == "in"                      # the English ad is the one shown
            assert kept["_merged_ids"] == ["li"]
            assert kept["_seen_on"] == ["indeed", "linkedin"]

    def test_orbis_working_student_and_werkstudent(self):
        en = _job("Working Student - Data Engineering (m/f/x)", "ORBIS SE", "Saarbrücken, Saarland, Germany",
                  "linkedin", "li", EN)
        de = _job("Werkstudent Data Engineering (m/w/d)", "ORBIS SE", "Saarbrücken, SL, Germany", "indeed", "in", DE)
        (kept,) = main._dedup_cross_source([de, en])
        assert kept["id"] == "li" and kept["_merged_ids"] == ["in"]

    def test_hannover_re_under_two_names_with_a_requisition_number(self):
        de = _job("Werkstudent:in Data Engineering, 3381", "Hannover Re", "Hannover, Lower Saxony, Germany",
                  "linkedin", "li", DE)
        en = _job("Working Student Data Engineering", "Hannover Rück SE", "Germany", "indeed", "in", EN)
        (kept,) = main._dedup_cross_source([de, en])
        assert kept["id"] == "in" and kept["_merged_ids"] == ["li"]

    def test_airbus_on_the_arbeitsagentur_and_on_its_workday_board_named_ag(self):
        ba = _job("Working Student (d/f/m) – Data Analytics in Master Data Governance",
                  "Airbus Operations GmbH Werk Bremen", "Hamburg, Hamburg, Germany", "Arbeitsagentur", "ba")
        wd = _job("Working Student (d/f/m) – Data Analytics in Master Data Governance", "ag",
                  "Hamburg - Fuhlsbüttel", "Workday-CXS", "wd")
        (kept,) = main._dedup_cross_source([ba, wd])
        assert kept["id"] == "wd"                          # the employer's own board
        assert [e["source"] for e in kept["_also"]] == ["Arbeitsagentur"]

    def test_the_board_name_ag_means_airbus_on_workday_only(self):
        a = _job("Working Student Data", "ag", "Hamburg", "linkedin", "a")
        b = _job("Working Student Data", "Airbus", "Hamburg", "indeed", "b")
        assert len(main._dedup_cross_source([a, b])) == 2

    def test_provinzial_one_role_at_two_sites_shows_the_full_ad_and_both_places(self):
        dus = _job("Werkstudent KI & Datenanalyse Firmenkundengeschäft (all genders) - Düsseldorf",
                   "Provinzial Konzern", "Düsseldorf, North Rhine-Westphalia, Germany", "linkedin", "dus", DE * 10)
        ms = _job("Werkstudent KI & Datenanalyse Firmenkundengeschäft (all genders) - Münster",
                  "Provinzial Konzern", "Nordrhein-Westfalen, Münster", "Adzuna", "ms", (DE * 2)[:480])
        (kept,) = main._dedup_cross_source([ms, dus])
        assert kept["id"] == "dus"                         # not the 500-character snippet
        assert kept["_also_places"] == ["Münster"]

    def test_dlr_language_versions_on_its_own_board(self):
        en = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "en", EN)
        de = _job(DLR_DE, "DLR", "Sankt Augustin, Germany", "DLR", "de", DE)
        (kept,) = main._dedup_cross_source([de, en])
        assert kept["id"] == "en" and kept["_merged_ids"] == ["de"]

    def test_dlr_four_copies_on_two_boards_in_two_languages(self):
        rows = [_job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "a", EN),
                _job(DLR_DE, "DLR", "Sankt Augustin, Germany", "DLR", "b", DE),
                _job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "c", EN),
                _job(DLR_DE, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "d", DE)]
        (kept,) = main._dedup_cross_source(rows)
        assert kept["id"] == "a"                           # English, and the employer's own board
        assert kept["_merged_ids"] == ["b", "c", "d"]

    def test_a_copy_still_without_text_waits_for_the_last_merge(self, no_kits):
        """Kept, the stub is lost when its page cannot be fetched; dropped, the
        German ad can fail the language rule the English ad would pass. Both
        are read and scored, and become one row in node_rank."""
        de = _job("Werkstudent Data Engineering (m/w/d)", "ORBIS SE", "Saarbrücken, Germany", "indeed", "de", DE)
        stub = _job("Working Student - Data Engineering", "ORBIS SE", "Saarbrücken, Germany", "linkedin", "en",
                    "Data engineering role.")
        assert len(main._dedup_cross_source([dict(stub), dict(de)])) == 2
        assert len(main._dedup_cross_source([dict(stub, _stub=True, description=EN), dict(de)])) == 2
        read = dict(stub, description=EN)
        (row,) = main.node_rank({"scored": [_scored(de, 50, _german_ad=True), _scored(read, 72)]})["top"]
        assert row["id"] == "en" and row["_merged_ids"] == ["de"]

    def test_a_row_known_by_title_only_joins_a_copy_with_text(self):
        """DLR's site refuses its pages; its copy on LinkedIn can be read."""
        by_hand = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "own", "", _by_hand=True)
        li = _job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "li", EN)
        (kept,) = main._dedup_cross_source([by_hand, li])
        assert kept["id"] == "li" and kept["_merged_ids"] == ["own"]

    def test_the_loose_key_joins_a_stub_as_before(self):
        a = _job("Working Student Data (f/m/d)", "X", "Köln", "linkedin", "a", "Data role.")
        b = _job("Working Student Data (m/w/d)", "X GmbH", "Köln", "Greenhouse", "b", DE)
        assert len(main._dedup_cross_source([a, b])) == 1

    @pytest.mark.parametrize("a,b", [
        ("Werkstudent:in Data Engineering", "Working Student Data Engineering"),
        ("Werkstudentin Data Engineering", "Werkstudent*in Data Engineering"),
        ("Praktikant:in Data Analytics", "Intern Data Analytics"),
        ("Praktikum Data Analytics", "Internship Data Analytics"),
        ("Studentische Hilfskraft Machine Learning", "Student Assistant Machine Learning"),
        ("SHK Machine Learning", "HiWi Machine Learning"),
        ("Data Engineer Intern", "Intern - Data Engineer"),
        ("Werkstudent Data (m/v/x)", "Werkstudent Data (w/m/div.)"),
        ("Werkstudent Data Engineering - Köln", "Werkstudent Data Engineering (Remote)"),
        ("Werkstudent Data Engineering in Bonn oder Köln", "Werkstudent Data Engineering"),
    ])
    def test_spellings_of_one_title(self, a, b):
        rows = [_job(a, "Acme GmbH", "Köln, Germany", "linkedin", "a"),
                _job(b, "Acme AG", "Köln, Germany", "indeed", "b")]
        assert len(main._dedup_cross_source(rows)) == 1, (a, b)


# Real ads that are different jobs of one employer.
DIFFERENT_JOBS = [
    [("AI Security and Compliance Intern (M/F/X)", "DHL Supply Chain", "Bonn, Germany"),
     ("Data Analytics and HSE Engagement Intern (M/F/X)", "DHL Supply Chain", "Bonn, Germany")],
    [("Praktikant:in Stammdatenmanagement", "DHL", "Bonn, Germany"),
     ("PRAKTIKANT (M/W/D): AI & DATA AGENTS IM GLOBAL PROCUREMENT VON DHL", "DHL", "Bonn, Germany")],
    [("Praktikant Künstliche Intelligenz und Datenmanagement (w/m/x)", "BMW Group", "München, Germany"),
     ("Intern Automatic Research Agents in Vehicle Development (f/m/x)", "BMW Group", "München, Germany"),
     ("Intern Quantum Computing, AI Agents and Circuit Design (f/m/x)", "BMW Group", "München, Germany")],
    [("Praktikum - Softwareentwicklung und KI-Anwendungen in der Maschinensicherheit", "AUDI AG",
      "Ingolstadt, Germany"),
     ("Praktikum – FE-Simulation, künstliche Intelligenz und virtuelle Absicherung", "AUDI AG",
      "Ingolstadt, Germany")],
    # Found by checking the identity against the ads of that week: one German
    # word in an English title is no language version, and "E/E" tells two apart.
    [("Data and AI Expert Aftersales - Automotive (m/w/d)", "MSX International", "Munich, Bavaria, Germany"),
     ("Data and AI Expert Vertrieb – Automotive (m/w/d)", "MSX International", "Munich, Bavaria, Germany")],
    [("Praktikum Komponenten- und Funktionsentwicklung E/E Motorrad (w/m/x)", "BMW AG", "München, Germany"),
     ("Praktikant Komponenten- und Funktionsentwicklung Motorrad (w/m/x)", "BMW Group", "München, BY, Germany")],
    # Two kinds of role with the same words.
    [("Werkstudent Data Scientist (m/w/d)", "Acme GmbH", "Köln, Germany"),
     ("Data Scientist (m/w/d)", "Acme GmbH", "Köln, Germany")],
    [("Praktikum Data Analytics (m/w/d)", "Acme GmbH", "Köln, Germany"),
     ("Working Student Data Analytics (m/f/d)", "Acme GmbH", "Köln, Germany")],
    # A German and an English title on different topics.
    [("Werkstudent Datenanalyse Vertrieb (m/w/d)", "Acme GmbH", "Köln, Germany"),
     ("Working Student Data Engineering Sales (m/f/d)", "Acme GmbH", "Köln, Germany")],
]


def _rows(group, prefix="x"):
    return [_job(t, c, loc, "linkedin", f"{prefix}{n}", DE if n % 2 else EN) for n, (t, c, loc) in enumerate(group)]


class TestDifferentJobsStayApart:
    @pytest.mark.parametrize("group", DIFFERENT_JOBS)
    def test_in_the_merge_before_the_filters(self, group):
        assert len(main._dedup_cross_source(_rows(group))) == len(group)

    @pytest.mark.parametrize("group", DIFFERENT_JOBS)
    def test_in_the_last_merge(self, group, no_kits):
        out = main.node_rank({"scored": [_scored(j, 80 - n) for n, j in enumerate(_rows(group))]})
        assert len(out["top"]) == len(group)

    def test_language_versions_at_two_places_stay_two_rows(self):
        a = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "a", EN)
        b = _job(DLR_DE, "DLR", "Braunschweig, Germany", "DLR", "b", DE)
        assert len(main._dedup_cross_source([a, b])) == 2

    def test_language_versions_of_two_employers_stay_two_rows(self):
        a = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "a", EN)
        b = _job(DLR_DE, "Fraunhofer IAIS", "Sankt Augustin, Germany", "Fraunhofer", "b", DE)
        assert len(main._dedup_cross_source([a, b])) == 2

    @pytest.mark.parametrize("a,b", [("Acme (Germany)", "Other (Germany)"), ("Acme (IT)", "Other (IT)")])
    def test_a_country_or_department_in_brackets_is_no_employer(self, a, b):
        rows = [_job("Working Student Data", a, "Köln", "linkedin", "a"),
                _job("Working Student Data", b, "Köln", "indeed", "b")]
        assert len(main._dedup_cross_source(rows)) == 2


# Found by running the identity over the 7,250 ads judged or dropped from 24
# November to 1 December 2026: wordings that can be two jobs keep two rows.
CAUTIOUS = [
    # A compulsory and a voluntary internship are advertised apart (Bosch, Abstatt).
    [("Pflichtpraktikum Softwareentwicklung - Computer Vision und AI", "BoschGroup", "Abstatt, BW, Germany"),
     ("Praktikum Softwareentwicklung - Computer Vision und AI", "BoschGroup", "Abstatt, BW, Germany")],
    # One language, other word order.
    [("Intern Service Sales", "kone", "Singapore"), ("Intern Sales- Service", "kone", "Singapore")],
    [("Werkstudent AI Engineering for Data Platforms", "Acme GmbH", "Köln, Germany"),
     ("Werkstudent Data Engineering for AI Platforms", "Acme GmbH", "Köln, Germany")],
    # One language, two role words of one kind.
    [("Werkstudent Data Science (m/w/d)", "Fraunhofer IAIS", "Sankt Augustin, Germany"),
     ("Studentische Hilfskraft Data Science (m/w/d)", "Fraunhofer IAIS", "Sankt Augustin, Germany")],
    # Nothing but the role word.
    [("Werkstudent (m/w/d)", "Acme GmbH", "Köln, Germany"), ("Working Student (m/f/d)", "Acme GmbH", "Köln, Germany")],
    # "Mobile" at the end of a title is the apps, not the way of working.
    [("Software Engineer - Mobile", "Acme GmbH", "Köln, Germany"), ("Software Engineer", "Acme GmbH", "Köln, Germany")],
    # A staffing agency advertises many clients' jobs under its own name.
    [("Werkstudent Data Analytics (m/w/d) - Köln", "Randstad Deutschland", "Köln, Germany"),
     ("Working Student Data Analytics (m/f/d) - München", "Randstad Deutschland", "München, Germany")],
    [("IT Onsite Support (m/w/d) - Bonn", "Herrmann Personal", "Bonn, Germany"),
     ("IT Onsite Support (m/w/d) - Köln", "Herrmann Personal", "Köln, Germany")],
]


class TestCautiousWordings:
    @pytest.mark.parametrize("group", CAUTIOUS)
    def test_in_the_merge_before_the_filters(self, group):
        assert len(main._dedup_cross_source(_rows(group))) == len(group)

    @pytest.mark.parametrize("group", CAUTIOUS)
    def test_in_the_last_merge(self, group, no_kits):
        out = main.node_rank({"scored": [_scored(j, 80 - n) for n, j in enumerate(_rows(group))]})
        assert len(out["top"]) == len(group)

    @pytest.mark.parametrize("group", CAUTIOUS)
    def test_in_the_emailed_memory(self, monkeypatch, group):
        first, *others = _rows(group)
        assert _blocked(monkeypatch, _emailed_log((first, _ago(hours=7))), others) == {}

    def test_an_acronym_counts_at_the_same_place_only(self):
        """Short names collide: the Federal Employment Agency is "BA", and so is
        many a company's first word."""
        ba = _job("Werkstudent IT-Support", "Bundesagentur für Arbeit (BA)", "Nürnberg, Germany", "indeed", "a")
        other = _job("Werkstudent IT-Support", "BA Systems GmbH", "Bonn, Germany", "linkedin", "b")
        assert len(main._dedup_cross_source([ba, other])) == 2

    def test_an_acronym_at_the_same_place_joins_two_names(self):
        a = _job("IT-Manager/in Executive (w/m/d) - Region Mitte", "DLR - Deutsches Zentrum für Luft- und Raumfahrt",
                 "Göttingen, NI, Germany", "indeed", "a")
        b = _job("IT-Manager/in Executive (w/m/d) - Region Mitte", DLR_LI, "Göttingen, Lower Saxony, Germany",
                 "linkedin", "b")
        assert len(main._dedup_cross_source([a, b])) == 1

    def test_no_chain_through_a_pair_the_loose_key_joins_across_employers(self):
        """The loose key keeps "german" as the employer of both research
        centres; DLR's own copy must not be pulled into that pair, where it
        could be hidden behind the other centre's ad."""
        title = "Werkstudent Machine Learning (m/w/d)"
        rows = [_job(title, DLR_LI, "Sankt Augustin, Germany", "linkedin", "dlr-li"),
                _job(title, "German Research Center for Artificial Intelligence (DFKI)", "Kaiserslautern, Germany",
                     "linkedin", "dfki"),
                _job(title, "DLR", "Sankt Augustin, Germany", "DLR", "dlr-own")]
        out = main._dedup_cross_source(rows)
        assert len(out) == 2 and "dlr-own" in {j["id"] for j in out}

    def test_the_loose_key_still_joins_what_it_joined(self):
        """2026-10-06: one Intel internship came twice as "intel" and "Intel Corporation"."""
        a = _job("Intern Deep Learning (m/f/d)", "intel", "Munich, Germany", "Workday-CXS", "a")
        b = _job("Intern Deep Learning (m/w/d)", "Intel Corporation", "München, Germany", "linkedin", "b")
        assert len(main._dedup_cross_source([a, b])) == 1


# -- the filter for jobs already emailed -----------------------------------------------------
def _emailed_log(*rows):
    """shown_jobs.jsonl lines, as node_persist writes them; rows: (job, shown_at)."""
    return "".join(json.dumps(main._shown_record(j, "top", at)) + "\n" for j, at in rows)


def _blocked(monkeypatch, log, jobs):
    """{id: note} of the jobs the already-emailed filter drops."""
    monkeypatch.setattr(main.storage, "read_text",
                        lambda name: log if str(name).endswith("shown_jobs.jsonl") else None)
    monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
    monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
    monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
    main.node_filter({"seen": {}, "all_jobs": jobs})
    return {r["id"]: r.get("why", "") for r in main._RUN_AUDIT if r.get("filter") == "Already-digested filter"}


def _ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat(timespec="seconds")


class TestTheEmailedMemory:
    MORNING = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "dlr-en", EN)

    def test_the_evening_copy_under_the_other_name_is_blocked(self, monkeypatch):
        evening = _job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "li-en", EN)
        blocked = _blocked(monkeypatch, _emailed_log((self.MORNING, _ago(hours=7))), [evening])
        assert "li-en" in blocked and "same job as" in blocked["li-en"]

    def test_the_german_version_alone_is_blocked(self, monkeypatch):
        german = _job(DLR_DE, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "li-de", DE)
        assert "li-de" in _blocked(monkeypatch, _emailed_log((self.MORNING, _ago(hours=7))), [german])

    def test_a_week_later_the_same_title_is_still_blocked(self, monkeypatch):
        later = _job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "li-en", EN)
        assert "li-en" in _blocked(monkeypatch, _emailed_log((self.MORNING, _ago(days=8))), [later])

    def test_a_language_version_counts_only_within_a_few_days(self, monkeypatch):
        german = _job(DLR_DE, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "li-de", DE)
        log = _emailed_log((self.MORNING, _ago(days=main._LANG_COPY_DAYS + 3)))
        assert "li-de" not in _blocked(monkeypatch, log, [german])

    def test_the_second_site_of_one_role_goes_on_and_says_so(self, monkeypatch):
        """Since 2026-12-04: the emailed record and the new ad both name a place
        and the places differ, so the ad is not blocked; its row names the
        earlier town (it was blocked until then, for good and without a word)."""
        dus = _job("Werkstudent KI & Datenanalyse Firmenkundengeschäft (all genders) - Düsseldorf",
                   "Provinzial Konzern", "Düsseldorf, North Rhine-Westphalia, Germany", "linkedin", "dus", DE)
        ms = _job("Werkstudent KI & Datenanalyse Firmenkundengeschäft (all genders) - Münster",
                  "Provinzial Konzern", "Nordrhein-Westfalen, Münster", "Adzuna", "ms", DE)
        assert "ms" not in _blocked(monkeypatch, _emailed_log((dus, _ago(days=1))), [ms])
        assert ms["_other_site"][0]["towns"] == "Düsseldorf"

    def test_the_workday_copy_of_an_emailed_arbeitsagentur_ad_is_blocked(self, monkeypatch):
        ba = _job("Working Student (d/f/m) – Data Analytics in Master Data Governance",
                  "Airbus Operations GmbH Werk Bremen", "Hamburg, Hamburg, Germany", "Arbeitsagentur", "ba")
        wd = _job("Working Student (d/f/m) – Data Analytics in Master Data Governance", "ag",
                  "Hamburg - Fuhlsbüttel", "Workday-CXS", "wd")
        assert "wd" in _blocked(monkeypatch, _emailed_log((ba, _ago(days=2))), [wd])

    @pytest.mark.parametrize("group", DIFFERENT_JOBS)
    def test_emailing_one_job_does_not_block_another_of_the_employer(self, monkeypatch, group):
        first, *others = _rows(group)
        blocked = _blocked(monkeypatch, _emailed_log((first, _ago(hours=7))), others)
        assert blocked == {}

    def test_keys_saved_before_keep_blocking(self, monkeypatch):
        """A record of the old format: no place, no copies. Since 2026-12-04 it
        blocks what main blocks (the key, the loose key, the link): whether a
        new ad is at its place cannot be told, so another spelling ("c") is no
        longer blocked by it and can be emailed once more."""
        x = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "old")
        log = json.dumps({"key": main._digest_key(x), "shown_at": "2026-08-02T08:00:00+00:00",
                          "url_hash": "", "title": x["title"], "company": x["company"]}) + "\n"
        same = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "a")
        loose = _job("Working Student Data (m/w/d)", "X AG", "Bonn, Germany", "linkedin", "b")
        respelled = _job("Werkstudent Data", "X", "Bonn, Germany", "indeed", "c")
        other = _job("Working Student Data Platform", "X GmbH", "Köln, Germany", "indeed", "d")
        assert set(_blocked(monkeypatch, log, [same, loose, respelled, other])) == {"a", "b"}

    def test_the_copies_merged_into_an_emailed_job_are_read_back(self, monkeypatch):
        rec = {"key": "k1", "url_hash": "h1", "also_keys": ["k2", 3], "also_url_hashes": ["h2"]}
        monkeypatch.setattr(main.storage, "read_text", lambda name: json.dumps(rec) + "\n")
        assert main._ever_shown_keys() == {"k1", "k2"}
        assert main._ever_shown_url_hashes() == {"h1", "h2"}

    def test_an_acronym_elsewhere_is_not_the_emailed_job(self, monkeypatch):
        later = _job(DLR_EN, DLR_LI, "Braunschweig, Lower Saxony, Germany", "linkedin", "li-en", EN)
        assert _blocked(monkeypatch, _emailed_log((self.MORNING, _ago(hours=7))), [later]) == {}

    def test_the_saved_link_of_a_merged_copy_blocks_the_job(self, monkeypatch):
        """The copy kept today can be another one than the copy that was
        emailed: the emailed copy's link or key still blocks the job."""
        emailed = _job("Werkstudent:in Data Engineering, 3381", "Hannover Re", "Hannover, Germany", "linkedin",
                       "li", DE, url="https://example.org/li/3381")
        log = json.dumps({"key": "unrelated::key", "url_hash": main._url_hash(emailed),
                          "title": "Something else", "company": "Unrelated",
                          "shown_at": "2026-11-20T15:45:00+00:00"}) + "\n"
        kept = _job("Data Engineering Student Job", "Other GmbH", "Hannover, Germany", "indeed", "in", EN,
                    _also=[main._copy_note(emailed)])
        assert set(_blocked(monkeypatch, log, [kept])) == {"in"}

    def test_the_saved_key_of_a_merged_copy_blocks_the_job(self, monkeypatch):
        copy = _job("Werkstudent Data (m/w/d)", "Zeta GmbH", "Köln, Germany", "linkedin", "c", DE)
        kept = _job("Data Student Job", "Other GmbH", "Köln, Germany", "indeed", "k", EN,
                    _also=[main._copy_note(copy)])
        monkeypatch.setattr(main, "load_digested", lambda: {main._digest_key(copy): "2026-11-30"})
        assert set(_blocked(monkeypatch, "", [kept])) == {"k"}


# -- the last merge, among the jobs of one email ---------------------------------------------
class TestTheLastMergeAmongTheJobsOfOneEmail:
    def test_the_english_copy_is_shown_with_the_highest_score(self, no_kits):
        de = _scored(_job(DLR_DE, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "de", DE), 82, _german_ad=True)
        en = _scored(_job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "en", EN), 70)
        (row,) = main.node_rank({"scored": [de, en]})["top"]
        assert row["id"] == "en" and row["score"] == 82
        assert row["_merged_ids"] == ["de"]
        assert [e["key"] for e in row["_also"]] == [main._digest_key(de)]

    def test_the_employers_own_board_before_a_job_board(self, no_kits):
        site = _scored(_job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "site", EN), 68)
        board = _scored(_job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "board", EN), 78)
        (row,) = main.node_rank({"scored": [board, site]})["top"]
        assert row["id"] == "site" and row["score"] == 78

    def test_a_repeat_does_not_take_a_slot_under_the_cap(self, monkeypatch, no_kits):
        monkeypatch.setattr(main, "MAX_RESULTS", 2)
        hdi_de = _scored(_job("Werkstudent:in AI Transformation in Finance", "HDI", "Hannover, Germany", "HDI",
                              "de", DE), 84, _german_ad=True)
        hdi_en = _scored(_job("Working Student AI Transformation in Finance", "HDI", "Hannover, Germany", "HDI",
                              "en", EN), 82)
        other = _scored(_job("Working Student Data Analytics", "Acme GmbH", "Köln, Germany", "Greenhouse",
                             "other"), 60)
        top = main.node_rank({"scored": [hdi_de, hdi_en, other]})["top"]
        assert sorted(j["id"] for j in top) == ["en", "other"]


class TestMergedCopiesAreMarkedSeenAndEmailed:
    def test_persist_records_the_copies(self, monkeypatch, tmp_path):
        de = _job("Werkstudent (AI & Software Engineering) (w/m/d)", "Endress+Hauser Group",
                  "Freiburg, Baden-Württemberg, Germany", "linkedin", "li", DE)
        en = _job("Working Student (AI & Software Engineering) (f/m/d)", "Endress+Hauser InfoServe GmbH+Co. KG",
                  "Freiburg, BW, Germany", "indeed", "in", EN)
        (kept,) = main._dedup_cross_source([de, en])
        kept.update(score=82, reason="r", _track="AI")
        seen, digested, lines = {}, {}, []
        monkeypatch.setattr(main.storage, "read_text", lambda name: None)
        monkeypatch.setattr(main.storage, "write_text", lambda name, text: None)
        monkeypatch.setattr(main.storage, "append_line", lambda name, line: lines.append((name, line)))
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")
        monkeypatch.setattr(main, "save_seen", seen.update)
        monkeypatch.setattr(main, "save_digested", digested.update)
        monkeypatch.setattr(main, "_update_source_registry", lambda c: None)
        monkeypatch.setattr(main, "_record_run_stats", lambda s: None)
        import metrics
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        main.node_persist({"dry_run": False, "seen": {}, "email_ok": True, "all_jobs": [kept],
                           "scored": [kept], "top": [kept], "near": []})
        assert sorted(seen) == ["in", "li"]
        assert main._digest_key(de) in digested and main._digest_key(en) in digested
        (rec,) = [json.loads(line) for name, line in lines if str(name).endswith("shown_jobs.jsonl")]
        assert rec["also_keys"] == [main._digest_key(de)]
        assert rec["also_url_hashes"] == [main._url_hash(de)]
        assert rec["location"] == "Freiburg, BW, Germany"


# -- the email row ------------------------------------------------------------------------------
class TestTheEmailRowSaysWhereElseTheJobStands:
    def test_other_boards_and_other_sites(self):
        dus = _job("Werkstudent KI & Datenanalyse Firmenkundengeschäft (all genders) - Düsseldorf",
                   "Provinzial Konzern", "Düsseldorf, North Rhine-Westphalia, Germany", "linkedin", "dus", DE * 10)
        ms = _job("Werkstudent KI & Datenanalyse Firmenkundengeschäft (all genders) - Münster",
                  "Provinzial Konzern", "Nordrhein-Westfalen, Münster", "Adzuna", "ms", (DE * 2)[:480])
        (kept,) = main._dedup_cross_source([dus, ms])
        html = notifier._build_html([_scored(kept, 82)])
        assert 'Same job also on <a href="https://example.org/job/ms"' in html
        assert ">Adzuna</a>" in html and "also in Münster" in html

    def test_what_comes_from_a_job_board_is_escaped(self):
        j = _scored(_job("Data Intern", "Acme", "Köln", "Greenhouse", "a"), 70,
                    _also=[{"source": "<b>x</b>", "url": "javascript:alert(1)"}], _also_places=["<i>y</i>"])
        html = notifier._build_html([j])
        assert "&lt;b&gt;x&lt;/b&gt;" in html and "&lt;i&gt;y&lt;/i&gt;" in html
        assert "javascript:" not in html

    def test_a_row_without_copies_or_tags_is_unchanged(self):
        j = _scored(_job("Data Intern", "Acme", "Köln", "Greenhouse", "a"), 70)
        html = notifier._build_html([j])
        assert "Same job" not in html and "short excerpt" not in html and "GERMAN NOT REQUIRED" not in html


# -- an error in the identity costs a repeated row, never a run ------------------------------------
def _broken(*a, **k):
    raise ValueError("broken")


class TestAnErrorFallsBackToTheKeys:
    def test_the_merge_before_the_filters_falls_back_to_the_loose_key(self, monkeypatch, capsys):
        monkeypatch.setattr(main, "_ident", _broken)
        a = _job("Working Student Data (f/m/d)", "X", "Köln", "linkedin", "a")
        b = _job("Working Student Data (m/w/d)", "X GmbH", "Köln", "Greenhouse", "b")
        c = _job("Werkstudent Data", "X", "Köln", "indeed", "c")
        out = main._dedup_cross_source([a, b, c])
        assert sorted(j["id"] for j in out) == ["b", "c"]
        assert "fell back to the loose key" in capsys.readouterr().out

    def test_the_last_merge_is_skipped(self, monkeypatch, no_kits):
        monkeypatch.setattr(main, "_ident", _broken)
        rows = [_scored(_job("Working Student Data", "X", "Köln", "linkedin", "a"), 80),
                _scored(_job("Werkstudent Data", "X", "Köln", "indeed", "b"), 70)]
        assert len(main.node_rank({"scored": rows})["top"]) == 2

    def test_the_emailed_filter_keeps_its_keys(self, monkeypatch):
        monkeypatch.setattr(main, "_emailed_identity", _broken)
        emailed = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "old")
        same = _job("Working Student Data", "X GmbH", "Köln, Germany", "Greenhouse", "a")
        other = _job("Working Student Data Platform", "X GmbH", "Köln, Germany", "indeed", "b")
        assert set(_blocked(monkeypatch, _emailed_log((emailed, _ago(days=3))), [same, other])) == {"a"}

    def test_a_storage_outage_still_stops_the_run(self, monkeypatch):
        """An empty memory would resend everything: the filter raises, as before."""
        def down(name):
            raise main.storage.StorageUnavailable("down")
        monkeypatch.setattr(main.storage, "read_text", down)
        monkeypatch.setattr(main, "load_digested", lambda: {})
        with pytest.raises(main.storage.StorageUnavailable):
            main.node_filter({"seen": {}, "all_jobs": [_job("Working Student Data", "X", "Köln", "linkedin", "a")]})


# -- the switch -----------------------------------------------------------------------------------
class TestTheSwitchRestoresTheLooseKey:
    def test_off(self, monkeypatch, no_kits):
        monkeypatch.setenv("JOBHUNTER_SAME_JOB", "off")
        de = _job("Werkstudent (AI & Software Engineering) (w/m/d)", "Endress+Hauser Group",
                  "Freiburg, Germany", "linkedin", "li", DE)
        en = _job("Working Student (AI & Software Engineering) (f/m/d)", "Endress+Hauser InfoServe",
                  "Freiburg, Germany", "indeed", "in", EN)
        assert len(main._dedup_cross_source([dict(de), dict(en)])) == 2
        assert len(main.node_rank({"scored": [_scored(de, 80), _scored(en, 70)]})["top"]) == 2
        evening = _job(DLR_EN, DLR_LI, SANKT_AUGUSTIN_LI, "linkedin", "li-en", EN)
        morning = _job(DLR_EN, "DLR", "Sankt Augustin, Germany", "DLR", "dlr-en", EN)
        assert _blocked(monkeypatch, _emailed_log((morning, _ago(hours=7))), [evening]) == {}

    def test_off_keeps_the_merge_the_loose_key_always_made(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_SAME_JOB", "off")
        a = _job("Working Student Data (f/m/d)", "X", "Köln", "linkedin", "a")
        b = _job("Working Student Data (m/w/d)", "X GmbH", "Köln", "Greenhouse", "b")
        (kept,) = main._dedup_cross_source([a, b])
        assert kept["id"] == "b" and kept["_merged_ids"] == ["a"] and "_also" not in kept


# -- tag 1: a German ad that says German is not required -------------------------------------
DHL_PROFILE = ("Dein Profil: Studium der Informatik oder Wirtschaftsinformatik, erste Erfahrung mit Python "
               "und SQL; sehr gute Englischkenntnisse; Deutschkenntnisse sind von Vorteil, aber keine "
               "Voraussetzung. Wir bieten ein internationales Team und flexible Arbeitszeiten in Bonn.")


class TestGermanNotRequired:
    def test_the_dhl_wording(self):
        assert (evidence.german_not_required(DHL_PROFILE)
                == "deutschkenntnisse sind von vorteil, aber keine voraussetzung")

    @pytest.mark.parametrize("text", [
        "Sehr gute Englischkenntnisse, Deutschkenntnisse sind von Vorteil",
        "Gute Deutschkenntnisse sind wünschenswert, aber kein Muss",
        "Keine Deutschkenntnisse erforderlich",
        "Deutsch ist keine Voraussetzung",
        "Fluent English required. German is a plus.",
        "German language skills are a plus",
        "Sprachen: verhandlungssichere Deutsch- oder Englischkenntnisse",
        "Gute Englischkenntnisse (Deutsch von Vorteil)",
        "Verhandlungssichere Deutsch- und Englischkenntnisse sind von Vorteil",
    ])
    def test_wordings_that_say_so(self, text):
        assert evidence.german_not_required(text)

    @pytest.mark.parametrize("text", [
        "Du sprichst Deutsch und Englisch",
        "Sehr gute Deutsch- und Englischkenntnisse",
        "Deutschkenntnisse erforderlich. Englischkenntnisse von Vorteil.",
        "Grundkenntnisse in Deutsch",
        "Deutschkenntnisse von Vorteil. Sehr gute Deutschkenntnisse in Wort und Schrift.",
        "Wir sind ein Team im Herzen von Bonn. Python und SQL.",
        # Flattened to one line, the softener belongs to the item before or after.
        "Kenntnisse in SQL sind von Vorteil Sehr gute Deutschkenntnisse",
        "Sehr gute Deutschkenntnisse Erfahrung mit SQL von Vorteil",
        "Gute Excel-Kenntnisse wünschenswert Sprachen: Deutsch sehr gut, Englisch gut",
        # A line that reads as a heading because the page text broke a bold word.
        "idealerweise\nStudienschwerpunkte\nReisebereitschaft sowie Deutsch und Englisch\nsehr gut",
        # "ohne" and "nicht nur" in front of the language demand it.
        "Bewerbungen ohne Deutschkenntnisse können wir leider nicht berücksichtigen.",
        "Ohne gute Deutschkenntnisse geht es leider nicht.",
        "Du sprichst nicht nur Deutsch, sondern auch Englisch.",
        "You speak not only German but also English.",
    ])
    def test_wordings_that_do_not(self, text):
        assert evidence.german_not_required(text) == ""

    @pytest.mark.parametrize("text,quote", [
        # A flattened list: the item before must not open the quote.
        ("Führerschein ist erforderlich Sprachen: gute Englisch- oder Deutschkenntnisse",
         "gute englisch- oder deutschkenntnisse"),
        ("Keine Deutschkenntnisse erforderlich", "keine deutschkenntnisse erforderlich"),
        ("Python und SQL. Deutschkenntnisse (B1) sind von Vorteil. Englisch fließend.",
         "deutschkenntnisse (b1) sind von vorteil"),
        ("Sehr gute Englischkenntnisse, Deutschkenntnisse sind von Vorteil",
         "sehr gute englischkenntnisse, deutschkenntnisse sind von vorteil"),
        ("Gute Deutsch- und/oder Englischkenntnisse für die Zusammenarbeit in einem internationalen Team "
         "mit Kolleginnen und Kollegen an vielen Standorten in Europa und Asien",
         "gute deutsch- und/oder englischkenntnisse"),
    ])
    def test_the_quote_holds_the_words_that_say_so(self, text, quote):
        assert evidence.german_not_required(text) == quote

    def test_the_tag_in_the_row(self, no_kits):
        j = _scored(_job("PRAKTIKANT (M/W/D): AI & DATA AGENTS IM GLOBAL PROCUREMENT VON DHL", "DHL",
                         "Bonn, Germany", "linkedin", "dhl", DHL_PROFILE * 3), 88, _german_ad=True)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert row["_german_optional"] == "deutschkenntnisse sind von vorteil, aber keine voraussetzung"
        html = notifier._build_html([row])
        assert "GERMAN AD" in html and "GERMAN NOT REQUIRED" in html
        assert "deutschkenntnisse sind von vorteil, aber keine voraussetzung" in html

    def test_only_for_an_ad_flagged_as_german(self, no_kits):
        j = _scored(_job("Data Intern", "DHL", "Bonn, Germany", "linkedin", "dhl", EN + " German is a plus."), 70)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert "_german_optional" not in row
        assert "GERMAN NOT REQUIRED" not in notifier._build_html([row])

    def test_no_tag_when_the_ad_demands_german(self, no_kits):
        j = _scored(_job("Werkstudent Data (m/w/d)", "Acme GmbH", "Köln, Germany", "linkedin", "a",
                         DE + " Sehr gute Deutschkenntnisse. Englischkenntnisse sind von Vorteil."), 70,
                    _german_ad=True)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert "_german_optional" not in row


# -- tag 2: a score that rests on a short excerpt ----------------------------------------------
class TestShortExcerpt:
    def test_a_500_character_adzuna_row_says_so(self, no_kits):
        j = _scored(_job("Working Student Data Analytics (m/w/d)", "Acme GmbH", "Köln, Germany", "Adzuna", "az",
                         (EN * 3)[:500]), 60)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert row["_scored_chars"] == 500
        assert "short excerpt: 500 characters" in notifier._build_html([row])

    def test_a_full_ad_has_no_tag(self, no_kits):
        j = _scored(_job("Working Student Data Analytics (m/w/d)", "Acme GmbH", "Köln, Germany", "linkedin",
                         "li", EN * 12), 60)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert row["_scored_chars"] >= notifier.SHORT_TEXT_CHARS
        assert "short excerpt" not in notifier._build_html([row])

    def test_the_number_is_what_the_model_was_shown(self, monkeypatch, no_kits):
        import scorer
        monkeypatch.setattr(scorer, "SNIPPET_CHARS", 300)
        j = _scored(_job("Working Student Data Analytics", "Acme GmbH", "Köln", "linkedin", "li", EN * 12), 60)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert row["_scored_chars"] == 300

    def test_the_switch_leaves_both_tags_out(self, monkeypatch, no_kits):
        monkeypatch.setenv("JOBHUNTER_ROW_TAGS", "off")
        j = _scored(_job("Werkstudent Data (m/w/d)", "DHL", "Bonn, Germany", "Adzuna", "az", DHL_PROFILE), 70,
                    _german_ad=True)
        (row,) = main.node_rank({"scored": [j]})["top"]
        assert "_scored_chars" not in row and "_german_optional" not in row
        html = notifier._build_html([row])
        assert "short excerpt" not in html and "GERMAN NOT REQUIRED" not in html
