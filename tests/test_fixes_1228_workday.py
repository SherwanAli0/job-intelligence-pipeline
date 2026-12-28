"""Workday: each employer's own filter for Germany, and no page for known ads (28 December 2026).

The country filter was asked under one name. 13 of the 43 employers use another and
12 list only single places, so they were searched worldwide and a search read its first
100 hits: of the 7,040 Workday rows that reached the filters in December, 656 named a
place in Germany. The answers below have the shape the real ones had on 28 December 2026.
"""
import pytest

import de_towns
import main
import scrapers

DE = scrapers._WD_COUNTRY_DE
TIME = {"facetParameter": "timeType", "values": [{"descriptor": "Full time", "id": "t1", "count": 9}]}


def _country(param, vid="de-1"):
    return [TIME, {"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": param, "descriptor": "Country", "values": [
            {"descriptor": "United States of America", "id": "us-1", "count": 1200},
            {"descriptor": "Germany", "id": vid, "count": 31}]},
        {"facetParameter": "locations", "values": [{"descriptor": "Germany, Munich", "id": "muc", "count": 9}]}]}]


def _places(*names):
    return [TIME, {"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": "locations", "descriptor": "Locations", "values": [
            {"descriptor": n, "id": f"id-{i}", "count": 2} for i, n in enumerate(names)]}]}]


class TestTheLookUp:
    @pytest.mark.parametrize("param", ["locationHierarchy1", "Country", "Location_Country", "locationCountry"])
    def test_a_country_filter_under_any_name(self, param):
        assert scrapers._wd_germany_facet({"facets": _country(param)}) == {param: ["de-1"]}

    def test_single_places(self):
        data = {"facets": _places("Berlin, Germany", "DEU-BERLIN", "San Jose, California, US", "Bonn, Germany",
                                  "Warsaw, Poland", "Germany, Munich")}
        assert scrapers._wd_germany_facet(data) == {"locations": ["id-0", "id-1", "id-3", "id-5"]}

    def test_bare_towns(self):
        """Roche names its sites without a country, GEA with an address or a building."""
        names = ("Penzberg", "Grenzach", "Buechen - TUC", "Elsdorf : Siemensstraße 9", "Kitzingen", "Mannheim",
                 "Hudson", "Baden", "Kirchberg", "Kaiseraugst", "Rotkreuz", "Springfield", "ERROR:#N/A", "FT Home Based",
                 "Hanover, NH", "Wallau, Switzerland")
        assert scrapers._wd_germany_facet({"facets": _places(*names)}) == {
            "locations": [f"id-{i}" for i in range(6)]}

    def test_the_town_list_names_no_place_the_filters_call_foreign(self):
        assert len(de_towns.TOWNS) > 700 and not [t for t in de_towns.TOWNS if scrapers._foreign_place(t)]
        assert not [t for t in de_towns.TOWNS if t != de_towns.fold(t) or "_" in t or "- " in t]

    def test_only_a_filter_of_places_counts(self):
        """"Germany" as the value of another filter (the hiring company) is no country filter."""
        company = {"facetParameter": "hiringCompany", "values": [{"descriptor": "Germany", "id": "c-1", "count": 3}]}
        assert scrapers._wd_germany_facet({"facets": [company]}) == {}
        assert scrapers._wd_germany_facet({"facets": [company, *_places("Berlin, Germany")]}) == {"locations": ["id-0"]}
        assert scrapers._wd_germany_facet({"facets": [company, *_country("Country")]}) == {"Country": ["de-1"]}

    @pytest.mark.parametrize("data", [
        {}, None, {"facets": []}, {"facets": None}, {"facets": _places("Warsaw, Poland")}, {"facets": [TIME]},
        {"facets": [{"facetParameter": "locations", "values": [{"descriptor": "Berlin, Germany"}]}]},     # no id
    ])
    def test_none(self, data):
        assert scrapers._wd_germany_facet(data) == {}


class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}

    def json(self):
        return self._body


def _jp(title, place, n):
    return {"title": title, "locationsText": place, "externalPath": f"/job/{n}", "postedOn": "Posted Today"}


@pytest.fixture
def tenant(monkeypatch):
    """Run one employer against answer(facets, search, offset) and return (rows, requests, pages)."""
    scrapers._wd_run_reset()                    # what an earlier test's employer refused
    scrapers._wd_answers_reset()
    scrapers._WD_FACET_IGNORED.clear()
    monkeypatch.setitem(scrapers._WD_STATS, "details_refused", 0)

    def run(answer, entry=("nvidia", "wd5", "Site"), mode="base", deadlines=None):
        calls, details = [], []

        def post(url, json=None, headers=None, timeout=0):
            calls.append((json["appliedFacets"], json["searchText"], json["offset"]))
            return answer(*calls[-1])
        monkeypatch.setattr(scrapers, "_guarded_post", post)
        monkeypatch.setattr(scrapers, "_wd_fetch_description",
                            lambda host, t, s, path: details.append(path) or "An English ad about data. " * 20)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        return scrapers._workday_cxs_tenant(entry, deadlines, mode), calls, details
    return run


OWN = {"locationHierarchy1": ["de-1"]}


def _nvidia(facets, search, offset):
    """Refuses the usual name; its own filter gives 23 internships, the plain search 100 abroad."""
    if "locationCountry" in facets:
        return _Resp(400)
    if facets == OWN:
        hits = {"intern": 23, "": 31, "working student": 3}.get(search, 0)
        rows = [_jp(f"Software Intern {i}", "Germany, Munich" if i % 2 else "2 Locations", i) for i in range(hits)]
        return _Resp(200, {"facets": _country("locationHierarchy1"), "jobPostings": rows[offset:offset + 20]})
    rows = [_jp(f"Hardware Intern {i}", "US, CA, Santa Clara", 1000 + i) for i in range(20)]
    return _Resp(200, {"facets": _country("locationHierarchy1"), "jobPostings": rows})


class TestTheSearches:
    def test_they_ask_for_germany_under_the_employers_own_name(self, tenant):
        rows, calls, _ = tenant(_nvidia)
        assert calls[0][0] == {"locationCountry": [DE]} and calls[1] == ({}, "", 0)
        assert all(c[0] == OWN for c in calls[2:])
        assert len(rows) == scrapers._WD_KEEP_PER_TENANT - scrapers._WD_KEEP_FULLTIME      # all 30 from Germany
        assert all(r["location"].endswith("Germany") or r["location"].startswith("Germany") for r in rows)
        # 400, look-up, working student, intern (2 pages), werkstudent (empty: not repeated), whole list (2 pages)
        assert len(calls) == 8

    def test_the_second_pass_of_the_run_knows_it(self, tenant):
        tenant(_nvidia)
        _, calls, _ = tenant(_nvidia, mode="fulltime")
        assert calls and all(c[0] == OWN for c in calls)

    def test_a_filter_accepted_and_ignored_is_replaced_too(self, tenant):
        places = _places("Warsaw, Poland", "Frankfurt, Germany", "Berlin, Germany")

        def roche(facets, search, offset):
            if facets == {"locations": ["id-1", "id-2"]}:
                rows = [_jp("Data Science Intern", "Berlin, Germany", 1)] if search == "intern" else []
            else:
                rows = [_jp("Finance Intern", "Warsaw, Poland", 50), _jp("Legal Intern", "Basel, Switzerland", 51)]
            return _Resp(200, {"facets": places, "jobPostings": rows})
        rows, calls, _ = tenant(roche)
        assert [r["title"] for r in rows] == ["Data Science Intern"]
        assert calls[1] == ({}, "", 0) and "nvidia" in scrapers._WD_FACET_IGNORED

    def test_an_employer_without_one_is_read_as_before(self, tenant):
        def pwc(facets, search, offset):
            if facets:
                return _Resp(400)
            return _Resp(200, {"facets": _places("Warsaw, Poland"), "jobPostings":
                               [_jp("Audit Intern", "Warsaw, Poland", 7)] if search == "intern" else []})
        rows, calls, _ = tenant(pwc)
        assert [r["title"] for r in rows] == ["Audit Intern"]
        assert sum(1 for c in calls if c[0]) == 1                       # the usual name once
        _, again, _ = tenant(pwc, mode="fulltime")
        assert not any(c[0] for c in again)

    def test_the_usual_name_that_works_needs_no_look_up(self, tenant):
        def sanofi(facets, search, offset):
            rows = [_jp("Data Intern", "Frankfurt am Main", 1)] if facets and search == "working student" else []
            return _Resp(200, {"facets": _country("locationCountry", DE), "jobPostings": rows})
        rows, calls, _ = tenant(sanofi)
        assert [c[1] for c in calls] == ["working student", "intern", "werkstudent", ""]     # no search twice
        assert rows[0]["location"].startswith("Frankfurt")

    def test_a_refusal_during_the_look_up_ends_the_employer(self, tenant):
        def busy(facets, search, offset):
            return _Resp(400) if facets else _Resp(403)
        rows, calls, _ = tenant(busy)
        assert rows == [] and len(calls) == 2

    def test_a_429_during_the_look_up_is_waited_out_once(self, tenant):
        seen = []

        def once(facets, search, offset):
            if not facets and not seen:
                seen.append(1)
                return _Resp(429, headers={"Retry-After": "5"})
            return _nvidia(facets, search, offset)
        rows, calls, _ = tenant(once)
        assert calls[1] == calls[2] == ({}, "", 0) and len(rows) == 30

    def test_an_error_of_the_look_up_goes_on_without_a_filter(self, tenant):
        def broken(facets, search, offset):
            if facets:
                return _Resp(400)
            if search == "" and offset == 0 and not broken.asked:
                broken.asked = True
                return _Resp(500)
            return _Resp(200, {"facets": [], "jobPostings": [_jp("Data Intern", "Munich, Germany", 3)]})
        broken.asked = False
        rows, calls, _ = tenant(broken)
        assert [r["title"] for r in rows] == ["Data Intern"]

    def test_the_switch(self, tenant, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_WORKDAY_OWN_FACET", "off")
        rows, calls, _ = tenant(_nvidia)
        assert calls[1] == ({}, "working student", 0) and not any(c[0] for c in calls[1:])
        assert all(r["location"] == "US, CA, Santa Clara" for r in rows)


class TestKnownAdsTakeNoPage:
    def _known(self, monkeypatch, numbers):
        ids = {scrapers.make_id(scrapers._wd_job_link("nvidia.wd5.myworkdayjobs.com", "Site", f"/job/{i}"),
                                f"Software Intern {i}", "nvidia") for i in numbers}
        monkeypatch.setattr(scrapers, "KNOWN_JOB_IDS", ids)
        return ids

    def test_the_pages_go_to_the_new_ads(self, tenant, monkeypatch):
        known = self._known(monkeypatch, range(0, 28))                       # three of the 31 are new
        rows, _, pages = tenant(_nvidia)
        assert sorted(pages) == ["/job/28", "/job/29", "/job/30"]
        assert len(rows) == 31 and sum(r["id"] in known for r in rows) == 28
        assert all(bool(r.get("_known_ad")) is bool(r.get("_stub")) is (r["id"] in known) for r in rows)
        assert scrapers._WD_STATS["details_refused"] == 0

    def test_they_take_no_slot_from_the_new_ones(self, tenant, monkeypatch):
        self._known(monkeypatch, range(0, 10))
        monkeypatch.setattr(scrapers, "_WD_KEEP_PER_TENANT", scrapers._WD_KEEP_FULLTIME + 4)
        rows, _, pages = tenant(_nvidia)
        assert len(pages) == 4 and len(rows) == 10 + 4          # still listed: every known one comes back

    def test_the_time_limit_costs_none_of_them(self, tenant, monkeypatch):
        """No time left for pages: the known ads need none, the new ones are counted as skipped."""
        known = self._known(monkeypatch, range(0, 28))
        monkeypatch.setitem(scrapers._WD_STATS, "details_skipped", 0)
        rows, _, pages = tenant(_nvidia, deadlines=(float("inf"), 0))
        assert {r["id"] for r in rows} == known and not pages and scrapers._WD_STATS["details_skipped"] == 3

    def test_the_switch(self, tenant, monkeypatch):
        self._known(monkeypatch, range(0, 28))
        monkeypatch.setenv("JOBHUNTER_WORKDAY_KNOWN_ADS", "ask")
        _, _, pages = tenant(_nvidia)
        assert len(pages) == 30


class TestACopyFromAnotherSource:
    """A known ad comes back without its text. A new copy of the job must not go down with it."""
    ENGLISH = "We are looking for a working student who builds data pipelines with our team every week. " * 5

    def _row(self, number, source, text, **more):
        j = scrapers.job(title="Data Intern", company="gea", location="Bonn, Germany", url=f"https://x.example/{number}",
                         source=source, description=text, posted_at="")
        return {**j, **more}

    def _kept(self, *rows):
        return [r["url"][-1] for r in main._dedup_cross_source([dict(r) for r in rows])]

    def test_the_new_copy_is_kept_whichever_comes_first(self):
        old = self._row(1, "Workday-CXS", "View full job on Workday: https://x.example/1", _stub=True, _known_ad=True)
        new = self._row(2, "linkedin", self.ENGLISH)
        assert self._kept(old, new) == self._kept(new, old) == ["2"]
        kept = main._dedup_cross_source([dict(old), dict(new)])[0]
        assert kept["_merged_ids"] == [old["id"]] and kept["_also"][0]["url"] == old["url"]    # the emailed memory sees it

    def test_between_new_ads_the_employers_own_still_wins(self):
        assert self._kept(self._row(1, "Workday-CXS", self.ENGLISH), self._row(2, "linkedin", self.ENGLISH)) == ["1"]


def test_the_log_names_them(monkeypatch, capsys):
    monkeypatch.setattr(scrapers, "WORKDAY_CXS_TENANTS", [("nvidia", "wd5", "Site"), ("pwx", "wd3", "Global")])
    monkeypatch.setattr(scrapers, "_guarded_post", lambda url, json=None, headers=None, timeout=0: (
        _nvidia(json["appliedFacets"], json["searchText"], json["offset"]) if "nvidia" in url else
        _Resp(400) if json["appliedFacets"] else _Resp(200, {"facets": _places("Warsaw, Poland"), "jobPostings": []})))
    monkeypatch.setattr(scrapers, "_wd_fetch_description", lambda *a: "text " * 50)
    monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
    scrapers.scrape_workday_cxs()
    out = capsys.readouterr().out
    assert "1 employers asked with their own filter for Germany: nvidia" in out
    assert "1 tenants have no filter for Germany" in out and "pwx" in out
