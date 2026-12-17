"""Two follow-ups of 11 December 2026 where the parts of the day's fixes meet.

1. A copy whose page is not the ad (_page_not_ad) keeps only a snippet. It is known by title
   only, like a copy whose site refuses the page: it never wins against a copy with its ad
   text, so the job is judged on that text instead of being listed by hand.
2. A remark in a place ("on-site", "flexible: partly on-site", "site not stated in result") is
   no town for the emailed memory: a role emailed for "Bonn, Germany (on-site)" no longer
   blocks the same role at "Köln, Germany (on-site)", while the repeat in Bonn is still blocked.

With JOBHUNTER_WEB_AD_CHECK=off and JOBHUNTER_PLACE_REMARK=off everything is as before. No test
asks the model or a job site; employers, titles and addresses are invented.
"""
import pytest

import main
from test_fixes_1209_text_fetch import _offline, world  # noqa: F401  (fixtures)
from test_fixes_1211_by_hand_rows import INSURER, INTERN_DE, _audit, _emailed, _new_ad


@pytest.fixture(autouse=True)
def _switches(monkeypatch):
    for name in ("JOBHUNTER_WEB_AD_CHECK", "JOBHUNTER_PLACE_REMARK", "JOBHUNTER_PLACE_NEAR",
                 "JOBHUNTER_SAME_JOB", "JOBHUNTER_BY_HAND_MEMORY"):
        monkeypatch.delenv(name, raising=False)


SNIPPET = ("Join our analytics team in Cologne as a working student and help us build dashboards, "
           "clean data and automate reports with Python and SQL while you study; flexible hours, "
           "a friendly team and real projects from day one")
GERMAN_AD = ("Wir suchen eine Werkstudentin oder einen Werkstudenten für unser Team Datenanalyse in Köln. "
             "Deine Aufgaben: Du baust Berichte mit Python und SQL, pflegst Dashboards und unterstützt "
             "das Team bei der Auswertung von Kundendaten. Dein Profil: Studium der Informatik, "
             "Statistik oder Wirtschaftsinformatik, erste Erfahrung mit Python, Freude an Zahlen. "
             "Wir bieten flexible Arbeitszeiten, ein freundliches Team und echte Projekte.")


def _page_row(**kw):
    row = {"id": "ws1", "title": "Working Student Data Analytics (m/f/d)", "company": "Beispiel Daten AG",
           "location": "Köln, Germany", "source": "ClaudeWebSearch", "description": SNIPPET,
           "url": "https://careers.example.org/search?q=data", "_page_not_ad": "a list of jobs",
           "_hand_note": "Its page is a list of jobs, not the ad, so it has no score."}
    row.update(kw)
    return row


def _german_copy(**kw):
    row = {"id": "wd1", "title": "Werkstudent Data Analytics (m/w/d)", "company": "Beispiel Daten AG",
           "location": "Köln, Germany", "source": "Workday-CXS", "description": GERMAN_AD,
           "url": "https://beispiel.wd3.myworkdayjobs.com/Karriere/job/Koeln/Werkstudent_R1"}
    row.update(kw)
    return row


# -- 1. a copy whose page is not the ad --------------------------------------------------------------
class TestACopyWhosePageIsNotTheAd:
    def test_it_is_known_by_title_only(self):
        assert main._title_only(_page_row())
        assert main._title_only({"_by_hand": True})
        assert not main._title_only(_german_copy())

    def test_the_copy_with_the_ad_text_stays(self):
        page, german = _page_row(), _german_copy()
        assert main._ad_language(page) == "en" and main._ad_language(german) == "de"
        assert main._better_copy(german, page) is True       # the readable copy wins...
        assert main._better_copy(page, german) is False      # ...whichever comes first

    def test_a_short_snippet_can_still_be_joined_by_more_than_the_loose_key(self):
        assert main._text_judged(_page_row(description="Working student, data team, Cologne."))

    def test_with_the_page_check_off_the_snippet_competes_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WEB_AD_CHECK", "off")
        page, german = _page_row(), _german_copy()
        assert not main._title_only(page)
        assert main._better_copy(page, german) is True       # the English text beat the German one


# -- 2. a remark in a place is no town for the emailed memory ----------------------------------------
class TestARemarkIsNoTown:
    @pytest.mark.parametrize("location,towns", [
        ("Bonn, Germany (on-site)", {"bonn"}),
        ("Köln, Germany (flexible: partly on-site, partly at home)", {"koln"}),
        ("Germany (site not stated in result)", set()),
        ("Bonn office", {"bonn"}),
        ("Düsseldorf, North Rhine-Westphalia, Germany", {"dusseldorf"}),
    ])
    def test_only_towns_count(self, location, towns):
        assert main._site_towns(main._place_keys(location)) == frozenset(towns)

    def test_a_record_written_with_a_remark_names_its_town_only(self):
        assert main._record_places({"location": "Bonn, Germany (on-site)", "title": INTERN_DE}) == {"bonn"}
        assert main._record_places({"location": "Germany (site not stated in result)", "title": INTERN_DE}) is None

    def test_two_towns_with_the_same_remark_are_two_sites(self):
        record = {"location": "Bonn, Germany (on-site)", "title": INTERN_DE}
        site = main._record_site(record)
        here = main._site_towns(main._named_places(INTERN_DE, "Köln, Germany (on-site)"))
        assert main._site_verdict([(main._record_places(record), site)], here) == [site]
        same = main._site_towns(main._named_places(INTERN_DE, "Bonn, Germany (on-site)"))
        assert main._site_verdict([(main._record_places(record), site)], same) is None

    def test_through_the_graph_the_second_town_goes_on_and_the_repeat_is_blocked(self, world):
        _emailed(world, "Bonn, Germany (on-site)")
        mail = world([_new_ad("koln1", "Köln, Germany (on-site)")])
        assert mail["jobs"] == ["koln1"]
        assert "Same role emailed before for another site: Bonn" in mail["html"]
        assert world([_new_ad("bonn1", "Bonn, Germany (on-site)")]) is None
        (row,) = [r for r in _audit(world) if r["id"] == "bonn1"]
        assert row["filter"] == "Already-digested filter"

    def test_with_the_switch_off_the_remark_joins_the_towns_as_before(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_PLACE_REMARK", "off")
        assert main._site_towns({"koln", "on-site"}) == {"koln", "on-site"}
        _emailed(world, "Bonn, Germany (on-site)")
        assert world([_new_ad("koln1", "Köln, Germany (on-site)")]) is None
        (row,) = [r for r in _audit(world) if r["id"] == "koln1"]
        assert row["filter"] == "Already-digested filter" and INSURER in row["why"]


# -- 3. the link of a role listed by hand (2026-12-17) -------------------------------------------------
class TestTheLinkOfARoleListedByHand:
    @pytest.mark.parametrize("one,two", [
        ("https://careers.example.org/#/jobs/123", "https://careers.example.org/#/jobs/456"),
        ("https://careers.example.org/app#!/job/AB", "https://careers.example.org/app#!/job/CD"),
        ("https://careers.example.org/open#job-7", "https://careers.example.org/open#job-8"),
        ("https://careers.example.org/job?id=1", "https://careers.example.org/job?id=2"),
    ])
    def test_two_ads_are_two_links(self, one, two):
        assert not set(main._hand_links({"url": one})) & set(main._hand_links({"url": two}))

    def test_an_anchor_and_tracking_parameters_do_not_make_another_ad(self):
        plain = main._hand_links({"url": "https://careers.example.org/job/7"})
        for same in ("https://www.careers.example.org/job/7/?utm_source=x", "https://careers.example.org/job/7#apply"):
            assert set(main._hand_links({"url": same})) & set(plain)
