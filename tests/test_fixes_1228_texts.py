"""What an ad's own text says about it, and an email also when there is nothing (28 December 2026).

1. ad_texts.same_ad: two copies of one ad share its text, whatever employer the board names above it. One employer
   uses a text for several jobs, so a word that only one title has must stand in the other ad's text, and for one
   employer and for 500-character previews the titles must agree more closely.
2. main._text_checks: a copy of an emailed ad goes, another town stays, copies in one run become one row.
3. ad_texts.invented_series: the ads of employers that do not seem to exist share a pattern of text.
4. A run that finds nothing sends one line. When that email fails, the run still counts as delivered.
5. A row of the web search that is listed by hand must name a job in Germany.

Employers and texts are invented.
"""
import json
import random
from datetime import date, datetime, timedelta, timezone

import pytest

import ad_texts
import main
import notifier
import open_index
import storage
from test_fixes_1209_text_fetch import _offline  # noqa: F401  (autouse: no connection out, a fresh run)
from test_fixes_1209_text_fetch import world  # noqa: F401  (the whole run over storage in memory)

WORDS = ("team data model python report build customer process market analysis weekly software plan support quality "
         "design test cloud tool learn office project product service student semester mentor dashboard").split()


def _text(seed, n=300):
    pick = random.Random(seed)
    return " ".join(pick.choice(WORDS) for _ in range(n))


def _ad(title="Werkstudent Data Analytics (m/w/d)", company="Beispielwerk GmbH", place="Köln, Germany", text=None, n=0, **more):
    return {"id": f"{title}{company}{place}{n}", "title": title, "company": company, "location": place, "source": "linkedin",
            "url": f"https://example.org/{n}", "description": _text("a") if text is None else text, "posted_at": "", **more}


def _same(a, b):
    return ad_texts.same_ad(ad_texts.ad_text(a), ad_texts.ad_text(b), main._same_employer(main._ident(a), main._ident(b)))


# -- two copies of one ad --------------------------------------------------------------------------------------------
class TestSameAd:
    def test_the_same_text_under_another_employer(self):
        assert _same(_ad(), _ad(company="Musterfabrik Gruppe"))
        assert _same(_ad(), _ad(company="Baugewerbe/-industrie", title="Werkstudent Data Analytics (m/w/d) - Sofort einstellen"))
        assert _same(_ad(), _ad(company="Studierendenportal", text="Portal intro here. " + _text("a") + " Apply on our portal now."))

    def test_another_text_or_another_job_is_another_ad(self):
        assert not _same(_ad(), _ad(company="Musterfabrik", text=_text("b")))
        assert not _same(_ad(), _ad(company="Musterfabrik", title="Werkstudent Vertrieb (m/w/d)"))

    def test_one_employers_text_for_several_jobs(self):
        kafka, search = _ad("Software Engineer - Kafka", text=_text("a") + _text("k", 45)), _ad(
            "Software Engineer - OpenSearch", text=_text("a") + _text("o", 45))
        assert not _same(kafka, search)
        assert not _same(_ad("Praktikant Risikomanagement"), _ad("Werkstudent Risikomanagement"))
        assert _same(_ad("Intern Materials Engineering New"), _ad("Intern Materials Engineering", text=_text("a")[:-60]))

    @pytest.mark.parametrize("first,second", [
        ("Software Engineer", "Software Engineer - Kafka"), ("Werkstudent (m/w/d)", "Werkstudent Data Engineering (m/w/d)"),
        ("C++ Developer", "C# Developer"), ("Developer", "R Developer"), ("Werkstudent Cloud", "Werkstudent Cloud Sales")])
    def test_a_word_that_only_one_ad_knows_makes_another_job(self, first, second):
        for company in ("Beispiel Cloud GmbH", "Musterfabrik AG"):
            assert not _same(_ad(first, "Beispiel Cloud GmbH"), _ad(second, company))

    def test_two_jobs_of_one_template_with_the_field_beside_the_gender_mark(self):
        assert not _same(_ad("Werkstudent (Marketing, m/w/d)"), _ad("Werkstudent (Data Engineering, m/w/d)"))

    def test_a_longer_title_whose_words_the_text_knows_is_the_same_job(self):
        text = _text("a") + " Your focus is Kafka."
        assert _same(_ad("Software Engineer", text=text), _ad("Software Engineer - Kafka", text=text))

    def test_a_preview_needs_titles_that_agree(self):
        intro = _text("intro", 70)
        assert not _same(_ad("Junior Data Analyst", text=intro), _ad("Junior Data Analyst Kafka Platform", text=intro, company="X GmbH"))
        assert _same(_ad("Werkstudent KI-Datenannotation", text=intro), _ad("Werkstudent:in KI-Datenannotation (m/w/d)", text=intro, company="X GmbH"))

    def test_too_little_text_says_nothing(self):
        assert not _same(_ad(text="Python and SQL"), _ad(text="Python and SQL", company="Musterfabrik"))
        assert not _same(_ad(title="(m/w/d)"), _ad(title="(m/w/d)", company="Musterfabrik"))

    @pytest.mark.parametrize("title,company,words", [
        ("Werkstudent (m/w/d) Data Analytics", "", {"werkstudent", "data", "analytics"}),
        ("Beispielwerk: Praktikum Data Science in Köln ab März 2027", "Beispielwerk GmbH", {"praktikum", "science", "data"}),
        ("Junior Data Analyst (all genders) New", "", {"junior", "data", "analyst"}),
        ("Werkstudent (Marketing, m/w/d)", "", {"werkstudent", "marketing"}),
        ("Werkstudent (m/w/d - Data Engineering)", "", {"werkstudent", "data", "engineering"}),
        ("Founders Associate (Internship, m/f/d)", "", {"founders", "associate", "internship"}),
        ("Data Analyst (w|m|d) (all genders)", "", {"data", "analyst"}), ("Praktikant (m/w/div.) IT", "", {"praktikant", "it"}),
        ("R Developer (f/m/x)", "", {"r", "developer"}), ("C#/.NET Entwickler:in m/w/d", "", {"csharp", "dotnet", "entwickler"}),
        ("Studentische*r Mitarbeiter*in Datenanalyse", "", {"studentische", "mitarbeiter", "datenanalyse"})])
    def test_the_words_that_name_a_job(self, title, company, words):
        assert ad_texts.title_words(title, company, "Köln, Germany") == words


# -- the checks of a run ------------------------------------------------------------------------------------------------
class TestTheChecksOfARun:
    @pytest.fixture(autouse=True)
    def _store(self, monkeypatch):
        self.files = {}
        monkeypatch.setattr(storage, "read_text", lambda name: self.files.get(str(name)))
        for name in ("JOBHUNTER_TEXT_REPEATS", "JOBHUNTER_INVENTED", "JOBHUNTER_OTHER_SITE"):
            monkeypatch.delenv(name, raising=False)
        main._RUN_AUDIT.clear()
        self.dropped = {}

    def _emailed(self, *ads, days=3):
        day = datetime.now(timezone.utc).date() - timedelta(days=days)
        self.files[f"postings_{day}.jsonl"] = "".join(json.dumps({**a, "archived_at": f"{day}T09:00:00+00:00"}) + "\n" for a in ads)

    def _check(self, *jobs):
        def apply_filter(rows, fn, label):
            kept = []
            for j in rows:
                if fn(j):
                    kept.append(j)
                else:
                    self.dropped[j["title"], j["company"]] = (label.split(" (")[0], j.get("_drop_note"))
            return kept
        return main._text_checks(list(jobs), apply_filter)

    def test_a_copy_of_an_emailed_ad_goes_and_the_email_says_so(self):
        self._emailed(_ad())
        kept, lines = self._check(_ad(company="Musterfabrik", n=1), _ad("Data Engineer", text=_text("c"), n=2))
        assert [j["title"] for j in kept] == ["Data Engineer"]
        label, note = self.dropped["Werkstudent Data Analytics (m/w/d)", "Musterfabrik"]
        assert label == "Repeat filter" and "Beispielwerk GmbH" in note
        assert lines == ["Left out 1 copy of jobs you already got, under another name: Werkstudent Data Analytics (m/w/d) at Musterfabrik."]

    def test_another_town_is_another_job(self):
        self._emailed(_ad(place="Berlin, Germany"))
        kept, lines = self._check(_ad(place="Leipzig, Germany", n=1))
        assert len(kept) == 1 and lines == []

    def test_another_town_counts_though_the_text_names_the_head_office_alone(self):
        text = _text("a") + " Our head office is in Hamburg."
        self._emailed(_ad(place="Hamburg, Germany", text=text))
        assert len(self._check(_ad(place="Berlin, Germany", text=text, n=1))[0]) == 1
        assert self._check(_ad(place="Hamburg, Germany", company="Musterfabrik", text=text, n=2))[0] == []

    def test_a_part_of_a_town_is_in_the_town(self):
        self._emailed(_ad(place="Hannover-Stöcken, Germany"))
        assert self._check(_ad(place="Hannover, Germany", company="Musterfabrik", n=1))[0] == []

    def test_only_the_last_weeks_are_read(self):
        self._emailed(_ad(), days=main._EMAILED_TEXT_DAYS + 1)
        assert len(self._check(_ad(company="Musterfabrik", n=1))[0]) == 1

    def test_two_copies_in_one_run_become_one_row(self):
        kept, lines = self._check(_ad(n=1), _ad("Data Engineer", text=_text("c"), n=2), _ad(company="Musterfabrik", n=3))
        assert [j["title"] for j in kept] == ["Werkstudent Data Analytics (m/w/d)", "Data Engineer"] and lines == []
        assert len(kept[0]["_merged_ids"]) == 1 and kept[0]["_also"][0]["url"].startswith("https://example.org/")
        assert [r["why"] for r in main._RUN_AUDIT] == ["the same ad text in one run"]

    def test_storage_that_cannot_be_read_ends_the_comparison_and_not_the_run(self, monkeypatch, capsys):
        def broken(name):
            raise storage.StorageUnavailable("down")
        monkeypatch.setattr(storage, "read_text", broken)
        assert len(self._check(_ad(n=1))[0]) == 1
        assert "could not be read" in capsys.readouterr().out

    def test_a_broken_line_is_passed_over(self):
        self._emailed(_ad())
        name, = self.files
        self.files[name] = "not json\n[1]\n" + self.files[name]
        assert self._check(_ad(company="Musterfabrik", n=1))[0] == []

    def test_the_switches(self, monkeypatch):
        self._emailed(_ad())
        jobs = [_ad(company="Musterfabrik", n=1), _ad("Junior Data Analyst", text=SERIES, n=2)]
        assert self._check(*jobs)[0] == []
        monkeypatch.setenv("JOBHUNTER_TEXT_REPEATS", "off")
        monkeypatch.setenv("JOBHUNTER_INVENTED", "off")
        assert len(self._check(*jobs)[0]) == 2


# -- the series of invented employers ------------------------------------------------------------------------------------
def test_checks_that_fail_never_cost_the_run(world, monkeypatch, capsys):
    def broken(*a):
        raise KeyError("odd record")
    monkeypatch.setattr(main, "_text_checks", broken)
    fine = {**_ad("Working Student Data Science", place="Bonn, Germany", n=5), "posted_at": datetime.now(timezone.utc).isoformat(),
            "description": "You are a working student in our data team in Bonn and work with Python and SQL. " * 12}
    assert world([fine])["jobs"] == [fine["id"]]
    assert "the jobs go on without them" in capsys.readouterr().out


SERIES = ("Tidewell Metrics is building its first team in Germany. The rest of us work in Denver, eight hours behind, so your "
          "day starts before ours. Full-time, remote from anywhere in Germany. What you do: write SQL and check the weekly report. "
          "What comes with it: 30 holiday days a year, a company pension (bAV) and a laptop. " + _text("s", 120))


class TestTheInventedSeries:
    def test_its_three_marks_together(self):
        assert ad_texts.invented_series(SERIES)
        for part in ("remote from anywhere in Germany", "eight hours behind"):
            assert not ad_texts.invented_series(SERIES.replace(part, "x"))
        assert not ad_texts.invented_series(SERIES.replace("30 holiday days", "x").replace("pension (bAV)", "x"))
        assert not ad_texts.invented_series("") and not ad_texts.invented_series(None)

    @pytest.mark.parametrize("text", [
        "Remote within Germany. 30 days of vacation and a company pension. Our team sits in Berlin.",
        "You work from our Munich office with colleagues in New York, six hours behind. 30 vacation days.",
        "Remote in Germany or on site in Köln. Flexible hours. bAV and job ticket.",
        "You can work remotely from anywhere in Germany. We ask for some overlap with the team between 10 and 15. 30 days of vacation.",
        "Work from anywhere in the country. 4 hours difference are fine. Company pension scheme (bAV)."])
    def test_an_ordinary_ad_has_not_all_of_them(self, text):
        assert not ad_texts.invented_series(text)

    def test_a_run_leaves_it_out_and_names_it_with_its_link(self, world):
        fine = {**_ad("Working Student Data Science", place="Bonn, Germany", n=5), "posted_at": datetime.now(timezone.utc).isoformat(),
                "description": "You are a working student in our data team in Bonn and work with Python and SQL. " * 12}
        fake = {**_ad("Junior Data Analyst", "Tidewell Metrics", "Köln, Germany", SERIES * 2, 6),
                "posted_at": datetime.now(timezone.utc).isoformat()}
        mail = world([fine, fake])
        assert mail is not None and mail["jobs"] == [fine["id"]]
        assert "do not seem to exist: Junior Data Analyst at Tidewell Metrics https://example.org/6" in mail["html"]


# -- an email also when there is nothing ----------------------------------------------------------------------------------
class TestAnEmptyDay:
    @pytest.fixture(autouse=True)
    def _mail(self, monkeypatch):
        self.sent, self.fail = [], False
        monkeypatch.delenv("JOBHUNTER_QUIET_EMAIL", raising=False)

        def note(line, warnings=None, notes=None):
            if self.fail:
                raise OSError("no connection")
            self.sent.append((line, list(warnings or []), list(notes or [])))
            return True
        monkeypatch.setattr(notifier, "send_quiet_note", note)

    def test_a_run_without_new_ads_sends_one_line(self, world):
        assert world([]) is None
        (line, _, notes), = self.sent
        assert line.startswith("No new job for you in this run.") and "0 passed your rules" in line
        assert any("Sources that delivered today" in n for n in notes)

    def test_it_says_how_close_the_best_one_came(self):
        state = {"seen": {"old": "2026-12-27"}, "all_jobs": [{"id": "old"}, {"id": "a"}, {"id": "b"}], "src_counts": {"x": 2, "y": 1},
                 "scored": [{"score": 41}, {"score": 12}, {"score": 0, "disqualified_category": "location"}]}
        assert main._quiet_line(state) == ("No new job for you in this run. 2 sources delivered, 2 ads were new to the pipeline, "
                                           "2 passed your rules and were scored; the best got 41 points (45 are needed).")

    def test_a_failed_short_email_does_not_fail_the_run(self, world):
        self.fail = True
        assert world([]) is None                               # the graph ran to its end
        assert main.node_notify({"scored": [], "all_jobs": []}) == {"email_ok": True}

    def test_the_switch_sends_nothing(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_QUIET_EMAIL", "off")
        assert world([]) is None and self.sent == []

    def test_a_dry_run_sends_nothing(self):
        assert main.node_notify({"dry_run": True}) == {"email_ok": True} and self.sent == []


def test_the_short_email_itself(monkeypatch):
    sent = {}

    class Server:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def login(self, *a): pass
        def sendmail(self, sender, to, text): sent.update(to=to, text=text)
    for name, value in (("GMAIL_USER", "me@example.org"), ("GMAIL_APP_PASSWORD", "x"), ("GMAIL_TO", "me@example.org")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(notifier.smtplib, "SMTP_SSL", Server)
    assert notifier.send_quiet_note("Nothing <b>new</b>.", warnings=["A source is down"], notes=["64 sources"]) is True
    import email
    message = email.message_from_string(sent["text"])
    body = message.get_payload()[0].get_payload(decode=True).decode("utf-8")
    assert "&lt;b&gt;new&lt;/b&gt;" in body and "A source is down" in body and "64 sources" in body
    subject = str(email.header.make_header(email.header.decode_header(message["Subject"])))
    assert subject == f"No new job matches \u2014 {date.today().strftime('%d %b %Y')}"


def test_an_index_ad_without_a_text_through_two_whole_runs(world):
    now = datetime.now(timezone.utc)
    row = open_index.index_row({
        "public_slug": "working-student-data-science-1", "title": "Working Student Data Science", "company": "Beispielwerk",
        "location": "Bonn", "countries": ["de"], "source": "softgarden", "description": "Python.", "posted_at": now.isoformat(),
        "apply_url": "https://freehire.me/api/v1/go/working-student-data-science-1"}, now)
    mail = world([row])
    assert (mail["jobs"], mail["by_hand"]) == ([], [row["id"]])
    assert "The job index has no text for it" in mail["html"] and "/api/v1/go/" not in mail["html"]
    assert world([row]) is None                              # marked seen, not listed again


def test_an_ad_of_the_open_index_names_where_it_was_found():
    row = {**_ad(), "score": 70, "source": "FreeHire", "_origin": "softgarden"}
    assert ">FreeHire (softgarden)<" in notifier._build_html([row])
    assert ">linkedin<" in notifier._build_html([{**_ad(), "score": 70}])


# -- the list to check by hand ----------------------------------------------------------------------------------------------
class TestWorthALookByHand:
    @pytest.mark.parametrize("title,url", [
        ("Working student (m/f/d) Mechanical Engineer at Beispielwerk in Krefeld", "https://jobs.example.org/1"),
        ("(Junior) Data Scientist (all gender) at Beispielwerk GmbH · Hiring Signal", "https://www.example.io/2"),
        ("Computer Vision / ML Engineer (m/w/d) | Job in Windhagen", "https://www.example.com/3"),
        ("Data Analyst Köln", "https://example.com/4"), ("Junior Data Analyst", "https://www.example.de/5")])
    def test_a_job_in_germany_is_listed(self, title, url):
        assert main._not_worth_a_look({"title": title, "url": url, "description": ""}) == ""

    @pytest.mark.parametrize("row", [
        {"title": "Data Analyst", "location": "Bonn, Germany"}, {"title": "Data Analyst", "description": "Join our team in Köln."},
        {"title": "Werkstudent API Entwicklung"}, {"title": "IT Praktikum (m/w/d) Why join us?"},
        {"title": "Junior GitHub Actions / DevOps Engineer", "location": "Köln"}])
    def test_the_place_and_the_text_count_too(self, row):
        assert main._not_worth_a_look({"url": "https://boards.example.com/x/1", "description": "", **row}) == ""

    def test_a_remote_job_without_a_country_is_listed(self):
        row = {"title": "Junior Machine Learning Engineer", "url": "https://www.example.com/x", "description": "Fully remote."}
        assert main._not_worth_a_look(row) == ""
        assert main._not_worth_a_look(dict(row, description="Remote, United States only."))

    @pytest.mark.parametrize("title", [
        "EU trade deal: What it could mean for students who want to work in Europe after engineering",
        "'Send workers home': Why a manager is facing ire", "GitHub - someone/2027-AI-internships", "Career Site Jobs API",
        "Career Site Jobs API \u2013 every board",
        "Remote Artificial Intelligence Jobs Worldwide ($55K to $74K)", "Informatikstudium 2026: Lohnt es sich?",
        "Germany English Jobs — Internships, Working Student & Full-Time", "Business Intelligence Analyst Job Covina, CA",
        "Data Engineer · Remote Location, United States", "Mitarbeiter Data Office at Kanton Bern in Bern",
        "Machine Learning Engineer (2027 New Grad)"])
    def test_news_lists_and_jobs_abroad_are_not(self, title):
        assert main._not_worth_a_look({"title": title, "url": "https://www.example.com/x", "description": "Apply today."})

    def test_what_is_not_listed_is_in_the_audit(self, monkeypatch):
        main._RUN_AUDIT.clear()
        rows = [{"id": str(n), "title": t, "url": "https://www.example.com/x", "source": "BraveSearch", "description": "short"}
                for n, t in enumerate(("Werkstudent Data (m/w/d)", "Why students love data"))]
        jobs, by_hand = main._web_rows_by_hand(rows, [])
        assert (jobs, [j["id"] for j in by_hand]) == ([], ["0"])
        assert [(r["id"], r["filter"]) for r in main._RUN_AUDIT] == [("1", "By-hand check")]
        monkeypatch.setenv("JOBHUNTER_HAND_CHECK", "off")
        assert len(main._web_rows_by_hand(rows, [])[1]) == 2
