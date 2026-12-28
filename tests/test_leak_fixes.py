"""Leaks found by the 2026-10-04 audit: jobs the pipeline scraped (or should
have scraped) and then lost before any filter the owner chose could see them.
Each class pins one fix. All offline."""

import inspect
import json
import re

import pytest

import config
import main
import scrapers


def _j(title="Working Student Data", desc="", **kw):
    base = {"id": kw.pop("id", "t"), "title": title, "company": "X", "location": "Köln",
            "url": "https://example.org/job/1", "source": "linkedin",
            "description": desc, "posted_at": ""}
    base.update(kw)
    return base


ENGLISH = ("We are looking for a working student to join our data team. You will build "
           "pipelines in Python and SQL, analyse product data and present the results "
           "to the team. You are enrolled at a university and you enjoy working with "
           "data. Our working language is English and the team is international.")


# -- Step 1a: every query runs on the single daily run ------------------------

class TestAllQueriesRunEveryMorning:
    def test_no_query_is_left_out_at_any_hour(self, monkeypatch):
        got = scrapers._jobspy_active_queries()
        assert sorted(got) == sorted(config.SEARCH_QUERIES)
        assert len(got) == len(set(got)) == len(config.SEARCH_QUERIES)

    def test_internship_and_part_time_are_in_the_first_slots(self):
        """JobSpy is time-boxed. A cut must cost depth on every form, never a
        whole form: the old slice put all 18 internship and part-time queries
        in the half that never ran."""
        first = [q.lower() for q in scrapers._jobspy_active_queries()[:12]]
        assert sum("praktik" in q or "intern" in q or "praxissemester" in q for q in first) == 3
        assert sum("teilzeit" in q or "part-time" in q for q in first) == 3
        # ...and since 2026-10-14 the fourth lane: regular full-time queries
        assert sum(not re.search(r"werkstudent|working student|student|praktik|intern|teilzeit|part-time", q)
                   for q in first) == 3

    def test_the_utc_hour_no_longer_selects_a_slice(self):
        src = inspect.getsource(scrapers._jobspy_active_queries)
        assert ".hour" not in src and "SEARCH_QUERIES[:" not in src

    def test_repeated_postings_across_queries_are_not_fetched_twice(self):
        class _DF:
            def __init__(self, rows): self._rows = rows
            def iterrows(self): return iter(enumerate(self._rows))
        rows = [{"job_url": "https://x/1", "title": "A", "company": "C", "location": "Bonn", "site": "indeed"},
                {"job_url": "https://x/2", "title": "B", "company": "C", "location": "Bonn", "site": "indeed"}]
        out, seen = [], set()
        scrapers._jobspy_rows_to_jobs(_DF(rows), out, seen)
        scrapers._jobspy_rows_to_jobs(_DF(rows + [{"job_url": "https://x/3", "title": "D", "company": "C",
                                                   "location": "Bonn", "site": "indeed"}]), out, seen)
        assert [j["url"] for j in out] == ["https://x/1", "https://x/2", "https://x/3"]

    def test_background_grace_covers_the_longer_query_list(self):
        assert scrapers.BACKGROUND_JOIN_SECONDS >= 900


# -- Step 2: a failed description fetch is retried, not buried ----------------

class TestUnresolvedBodiesAreRetried:
    def _fake_enrich(self, texts):
        def enrich(jobs, quiet=False, screen_titles=True):
            assert screen_titles is False, "the refill must not be title-screened"
            for j in jobs:
                body = texts.get(j["id"])
                if body:
                    j["description"] = body
        return enrich

    def test_failed_fetch_is_reported_as_unresolved(self, monkeypatch):
        jobs = [_j(id="ok"), _j(id="fail"), _j(id="has-body", desc=ENGLISH)]
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions",
                            self._fake_enrich({"ok": ENGLISH}))
        unresolved = main._fill_missing_bodies(jobs)
        assert unresolved == ["fail"]
        assert jobs[1]["_body_unresolved"] is True
        assert "_body_unresolved" not in jobs[0]

    def test_ads_over_the_cap_are_unresolved_too(self, monkeypatch):
        monkeypatch.setattr(main, "_BODY_FETCH_CAP", 2)
        jobs = [_j(id=f"j{i}") for i in range(4)]
        monkeypatch.setattr(scrapers, "_enrich_jobspy_descriptions",
                            self._fake_enrich({"j0": ENGLISH, "j1": ENGLISH}))
        assert main._fill_missing_bodies(jobs) == ["j2", "j3"]

    def test_seniority_word_in_a_student_title_is_still_fetched(self, monkeypatch):
        """'Intern - Office of the Chief Data Officer' passed the form filter;
        the title screen then skipped the fetch, so it could only fail."""
        calls = []
        monkeypatch.setattr(scrapers, "_fetch_full_description",
                            lambda url: calls.append(url) or ENGLISH)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        j = _j("Intern - Office of the Chief Data Officer", id="chief",
               url="https://example.org/job/chief")
        assert main._fill_missing_bodies([j]) == []
        assert calls == ["https://example.org/job/chief"]
        assert main._is_english_friendly(j)

    def test_retry_state_gives_up_after_three_attempts(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        assert main._body_retry_update(["a", "b"]) == {"a", "b"}      # attempt 1
        assert main._body_retry_update(["a"]) == {"a"}                # attempt 2; b resolved
        assert json.loads((tmp_path / "body_retry.json").read_text()) == {"a": 2}
        assert main._body_retry_update(["a"]) == set()                # attempt 3: give up
        assert json.loads((tmp_path / "body_retry.json").read_text()) == {}

    def test_persist_leaves_unresolved_ids_unseen(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        saved = {}
        monkeypatch.setattr(main, "save_seen", lambda s: saved.update(s))
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "save_digested", lambda d: None)
        monkeypatch.setattr(main, "_record_shown", lambda top, near: None)
        monkeypatch.setattr(main, "_update_source_registry", lambda c: None)
        monkeypatch.setattr(main, "_record_run_stats", lambda s: None)
        import metrics
        monkeypatch.setattr(metrics, "publish", lambda **kw: None)
        state = {"dry_run": False, "seen": {}, "email_ok": True,
                 "all_jobs": [_j(id="fine"), _j(id="stub")], "body_unresolved": ["stub"]}
        main.node_persist(state)
        assert "fine" in saved and "stub" not in saved

    def test_a_metadata_stub_never_passes_the_language_test(self):
        """SmartRecruiters rows carry 'Industry: ... Function: ...' built from
        the listing. That is English for a German ad too."""
        stub = ("Industry: Automotive and mobility solutions for the world of tomorrow "
                "Function: Information Technology and software engineering services "
                "Department: Corporate research and advance engineering unit "
                "Experience level: Internship Employment type: Part-time position")
        j = _j("Werkstudent IT", desc=stub)
        assert main._reads_as_english(stub.lower()), "the stub alone reads as English"
        j["_stub"] = True
        assert not main._is_english_friendly(j)

    def test_a_flagged_stub_is_fetched_even_when_it_is_long(self, monkeypatch):
        long_stub = "Industry: Automotive. " * 30                    # > 400 chars, > 25 words
        j = _j("Working Student IT", desc=long_stub, id="sr")
        j["_stub"] = True
        monkeypatch.setattr(scrapers, "_fetch_full_description", lambda url: ENGLISH * 3)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        assert main._fill_missing_bodies([j]) == []
        assert "_stub" not in j and j["description"].startswith("We are looking")

    def test_a_retried_ad_is_not_dropped_for_its_age(self, tmp_path, monkeypatch):
        """Fresh when first found; a day older on the retry. The age check
        would otherwise make every retry of a dated aggregator ad pointless."""
        from datetime import datetime, timedelta, timezone
        monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
        (tmp_path / "body_retry.json").write_text(json.dumps({"retry-me": 1}))
        old = (datetime.now(timezone.utc) - timedelta(hours=40)).isoformat()
        jobs = [_j(id="retry-me", posted_at=old), _j(id="stale", posted_at=old)]
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "_fill_missing_bodies", lambda js: [])
        monkeypatch.setattr(main, "_skill_radar", lambda js: None)
        monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
        monkeypatch.setattr(config, "max_filter_age_hours", lambda today=None: 24)
        out = main.node_filter({"seen": {}, "all_jobs": jobs})
        fresh_drops = out["drop_by_filter_track"]
        label = [k for k in fresh_drops if k.startswith("Freshness")][0]
        assert sum(fresh_drops[label].values()) == 1      # only "stale"

    def test_filter_hands_unresolved_ids_to_persist(self):
        src = inspect.getsource(main.node_filter)
        assert "body_unresolved = _fill_missing_bodies(new_jobs)" in src
        assert '"body_unresolved": body_unresolved' in src
        from graph import RunState
        assert "body_unresolved" in RunState.__annotations__


# -- Step 3: German cities survive the Greenhouse / Lever scrapers ------------

class _Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p


def _gh(monkeypatch, jobs):
    monkeypatch.setattr(scrapers.requests, "get", lambda *a, **kw: _Resp({"jobs": jobs}))
    return scrapers._greenhouse_board("trivago")


def _lv(monkeypatch, postings):
    monkeypatch.setattr(scrapers.requests, "get", lambda *a, **kw: _Resp(postings))
    return scrapers._lever_board("acme")


class TestGermanCitiesSurviveTheAtsGate:
    @pytest.mark.parametrize("loc", [
        "Düsseldorf", "Köln", "Cologne", "Bonn", "Bielefeld", "Berlin", "Munich",
        "Aachen", "Cologne, Germany", "Germany", "Remote - Germany", "Remote", "",
    ])
    def test_greenhouse_keeps_german_and_remote_locations(self, monkeypatch, loc):
        out = _gh(monkeypatch, [{"title": "Working Student - Data & Insights",
                                 "location": {"name": loc}, "absolute_url": "u", "content": "x"}])
        assert len(out) == 1, loc

    @pytest.mark.parametrize("loc", ["New York", "Copenhagen", "Nashville, Tennessee",
                                     "London, England", "Amsterdam"])
    def test_greenhouse_still_drops_foreign_cities(self, monkeypatch, loc):
        assert _gh(monkeypatch, [{"title": "T", "location": {"name": loc},
                                  "absolute_url": "u", "content": "x"}]) == []

    def test_greenhouse_secondary_german_office_rescues_a_foreign_primary(self, monkeypatch):
        out = _gh(monkeypatch, [{"title": "T", "location": {"name": "Amsterdam"},
                                 "offices": [{"name": "Cologne",
                                              "location": "Cologne, North Rhine-Westphalia, Germany"}],
                                 "absolute_url": "u", "content": "x"}])
        assert len(out) == 1
        assert out[0]["location"].startswith("Cologne, North Rhine-Westphalia, Germany")
        assert "Amsterdam" in out[0]["location"]

    def test_one_null_location_does_not_abort_the_board(self, monkeypatch):
        out = _gh(monkeypatch, [
            {"title": "A", "location": {"name": "Cologne, Germany"}, "absolute_url": "a", "content": ""},
            {"title": "B", "location": None, "absolute_url": "b", "content": ""},
            {"title": "C", "location": {"name": None}, "absolute_url": "c", "content": None},
            {"title": "D", "location": {"name": "Düsseldorf, Germany"}, "absolute_url": "d", "content": ""},
        ])
        assert [j["title"] for j in out] == ["A", "B", "C", "D"]

    @pytest.mark.parametrize("loc", ["Düsseldorf", "Munich", "Berlin", "Köln", "Remote", ""])
    def test_lever_keeps_german_and_remote_locations(self, monkeypatch, loc):
        out = _lv(monkeypatch, [{"text": "Working Student", "categories": {"location": loc},
                                 "hostedUrl": "u", "descriptionPlain": "x"}])
        assert len(out) == 1, loc

    def test_lever_country_field_and_secondary_locations(self, monkeypatch):
        out = _lv(monkeypatch, [
            {"text": "A", "categories": {"location": "Gaimersheim"}, "country": "DE", "hostedUrl": "a"},
            {"text": "B", "categories": {"location": "Paris", "allLocations": ["Paris", "Cologne, Germany"]},
             "hostedUrl": "b"},
            {"text": "C", "categories": {"location": "Copenhagen Office"}, "country": "DK", "hostedUrl": "c"},
        ])
        assert [j["title"] for j in out] == ["A", "B"]
        assert out[0]["location"] == "Gaimersheim, Germany"
        assert out[1]["location"].startswith("Cologne, Germany")

    def test_lever_workplace_type_reaches_the_remote_hybrid_tagging(self, monkeypatch):
        out = _lv(monkeypatch, [{"text": "Working Student", "categories": {"location": "Munich"},
                                 "workplaceType": "hybrid", "hostedUrl": "u",
                                 "descriptionPlain": ENGLISH}])
        j = main._tag_where(dict(out[0], id="x"))
        assert j["_where"] == "HYBRID" and main._is_in_focus_area(j)

    def test_a_dusseldorf_working_student_now_reaches_the_scorer_stage(self, monkeypatch):
        """The exact posting that was invisible on 2026-10-04."""
        out = _gh(monkeypatch, [{"title": "Working Student - Data & Insights",
                                 "location": {"name": "Düsseldorf"},
                                 "absolute_url": "https://x/1", "content": ENGLISH}])
        j = dict(out[0], id="x")
        assert main._is_eligible_form(j) and main._is_tech_relevant(j)
        assert main._is_attendable_from_germany(j)
        assert main._is_in_focus_area(main._tag_where(j))
        assert main._is_english_friendly(j)


class TestDedupKeepsTheReachableCopy:
    def _pair(self, munich_src="Greenhouse", koeln_src="Greenhouse", munich_desc="x", koeln_desc="x"):
        a = _j("Working Student Data (m/f/d)", desc=munich_desc, id="muc", company="X GmbH",
               location="Munich, Bavaria, Germany", source=munich_src)
        b = _j("Working Student Data (m/f/d)", desc=koeln_desc, id="cgn", company="X GmbH",
               location="Köln, Germany", source=koeln_src)
        return a, b

    def test_koeln_beats_munich_whatever_the_order(self):
        a, b = self._pair()
        assert [j["id"] for j in main._dedup_cross_source([a, b])] == ["cgn"]
        assert [j["id"] for j in main._dedup_cross_source([b, a])] == ["cgn"]

    def test_focus_beats_source_priority_and_description_length(self):
        a, b = self._pair(munich_src="Greenhouse", koeln_src="WebSearch", munich_desc="long " * 200)
        assert main._SOURCE_PRIORITY.get("Greenhouse", 0) > main._SOURCE_PRIORITY.get("WebSearch", 0)
        assert [j["id"] for j in main._dedup_cross_source([a, b])] == ["cgn"]

    def test_two_reachable_copies_still_resolve_by_priority(self):
        a = _j("Working Student Data", id="lo", company="X", location="Köln", source="WebSearch")
        b = _j("Working Student Data", id="hi", company="X", location="Bonn", source="Greenhouse")
        assert [j["id"] for j in main._dedup_cross_source([a, b])] == ["hi"]

    def test_the_survivor_then_passes_the_filter_chain_geography(self):
        a, b = self._pair()
        kept = main._dedup_cross_source([a, b])[0]
        assert main._is_in_focus_area(main._tag_where(kept))

    def test_probing_does_not_tag_the_job(self):
        a, b = self._pair()
        main._dedup_cross_source([a, b])
        assert "_where" not in a and "_where" not in b


# -- Step 4: caps and keyword gates that hid student roles --------------------

class TestSmartRecruitersAsksForStudentForms:
    def _run(self, monkeypatch, pages):
        """pages: {(slug, q, offset): [postings]}"""
        calls = []

        def fake_get(url, params=None, timeout=None, **kw):
            slug = url.rstrip("/").split("/")[-2]
            calls.append((slug, params["q"], params["offset"], params["country"]))
            return _Resp({"content": pages.get((slug, params["q"], params["offset"]), [])})
        monkeypatch.setattr(scrapers.requests, "get", fake_get)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        monkeypatch.setattr(scrapers, "SMARTRECRUITERS_SLUGS", ["BoschGroup"])
        return scrapers.scrape_smartrecruiters(), calls

    def _p(self, pid, name, **kw):
        return {"id": pid, "name": name, "location": {"fullLocation": "Stuttgart, Germany"},
                "releasedDate": "2026-10-04T07:00:00.000Z", **kw}

    def test_titles_without_an_ai_keyword_are_no_longer_dropped(self, monkeypatch):
        """The exact examples config.py gives for adding these companies."""
        titles = ["Werkstudent IT", "Working Student Cloud Infrastructure",
                  "Werkstudent CRM-Datenanalyse", "Werkstudent (m/w/d) KI-Automatisierung"]
        out, _ = self._run(monkeypatch, {("BoschGroup", "werkstudent", 0):
                                         [self._p(str(i), t) for i, t in enumerate(titles)]})
        assert [j["title"] for j in out] == titles

    def test_every_student_and_part_time_form_is_queried_for_germany(self, monkeypatch):
        _, calls = self._run(monkeypatch, {})
        assert {c[1] for c in calls} == set(scrapers._SR_QUERIES)
        assert {"working student", "werkstudent", "intern", "praktikum", "teilzeit"} <= {c[1] for c in calls}
        assert {c[3] for c in calls} == {"de"}

    def test_a_query_is_paged_to_its_end_not_capped_at_500(self, monkeypatch):
        pages = {("BoschGroup", "praktikum", off): [self._p(f"{off}-{i}", f"Praktikum {off}-{i}")
                                                    for i in range(100)]
                 for off in range(0, 700, 100)}
        pages[("BoschGroup", "praktikum", 700)] = [self._p("last", "Praktikum last")]
        out, _ = self._run(monkeypatch, pages)
        assert len(out) == 701

    def test_the_same_posting_from_two_queries_is_emitted_once(self, monkeypatch):
        p = self._p("42", "Working Student / Werkstudent Data")
        out, _ = self._run(monkeypatch, {("BoschGroup", "working student", 0): [p],
                                         ("BoschGroup", "werkstudent", 0): [p]})
        assert len(out) == 1 and out[0]["url"] == "https://jobs.smartrecruiters.com/BoschGroup/42"

    def test_rows_are_flagged_as_stubs_so_the_real_ad_is_fetched(self, monkeypatch):
        out, _ = self._run(monkeypatch, {("BoschGroup", "intern", 0): [self._p(
            "7", "Intern Data Science", typeOfEmployment={"label": "Part-time"})]})
        assert out[0]["_stub"] is True
        assert "Employment type: Part-time" in out[0]["description"]
        assert not main._is_english_friendly(out[0])

    def test_the_body_fetcher_uses_the_posting_detail_api(self, monkeypatch):
        seen = []

        def fake_get(url, **kw):
            seen.append(url)
            return _Resp({"jobAd": {"sections": {
                "companyDescription": {"text": "<p>About us</p>"},
                "jobDescription": {"text": "<p>You build data pipelines in Python.</p>"},
                "qualifications": {"text": "<ul><li>Enrolled student</li></ul>"}}}})
        monkeypatch.setattr(scrapers.requests, "get", fake_get)
        text = scrapers._fetch_full_description("https://jobs.smartrecruiters.com/BoschGroup/744000152913528")
        assert seen == ["https://api.smartrecruiters.com/v1/companies/BoschGroup/postings/744000152913528"]
        assert text.startswith("You build data pipelines in Python.")
        assert "Enrolled student" in text and text.rstrip().endswith("About us")


class TestWorkdayPutsStudentRolesFirst:
    def _tenant(self, monkeypatch, answer):
        """answer(search, facet, offset) -> (status, [postings])"""
        calls = []

        def fake_post(url, json=None, headers=None, timeout=None):
            facet = bool(json["appliedFacets"])
            calls.append((json["searchText"], facet, json["offset"]))
            status, postings = answer(json["searchText"], facet, json["offset"])
            r = _Resp({"jobPostings": postings}, status)
            return r
        monkeypatch.setattr(scrapers.requests, "post", fake_post)
        monkeypatch.setattr(scrapers, "_wd_fetch_description", lambda *a: ENGLISH)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        return calls

    def _jp(self, title, loc="Germany, Munich", i=0):
        return {"title": title, "locationsText": loc, "externalPath": f"/job/x/{title}-{i}",
                "postedOn": "Posted Today"}

    def test_a_tenant_without_a_search_string_gets_the_student_searches(self, monkeypatch):
        calls = self._tenant(monkeypatch, lambda s, f, o: (200, []))
        scrapers._workday_cxs_tenant(("nvidia", "wd5", "NVIDIAExternalCareerSite"))
        assert {c[0] for c in calls} == {*scrapers._WD_STUDENT_SEARCHES, *scrapers._WD_FULLTIME_SEARCHES, ""}

    def test_student_titles_take_the_detail_slots_before_senior_ones(self, monkeypatch):
        def answer(search, facet, offset):
            if facet:
                return 400, []                       # NVIDIA-style: facet rejected
            if search == "" and offset < 200:
                return 200, [self._jp(f"Senior Software Engineer {offset}-{i}", "US, CA, Santa Clara", i)
                             for i in range(20)]
            if search == "working student" and offset == 0:
                return 200, [self._jp("Working Student AI Research", "Germany, Munich")]
            return 200, []
        self._tenant(monkeypatch, answer)
        out = scrapers._workday_cxs_tenant(("nvidia", "wd5", "NVIDIAExternalCareerSite"))
        assert len(out) == scrapers._WD_KEEP_PER_TENANT
        assert out[0]["title"] == "Working Student AI Research"

    def test_facet_is_tried_everywhere_and_a_400_falls_back(self, monkeypatch):
        calls = self._tenant(monkeypatch, lambda s, f, o: (400, []) if f else (200, []))
        scrapers._workday_cxs_tenant(("intel", "wd1", "External"))
        first = scrapers._WD_STUDENT_SEARCHES[0]
        # Since 2026-12-28 its whole list is asked once for a filter of its own; it has none.
        assert calls[:3] == [(first, True, 0), ("", False, 0), (first, False, 0)]
        # Once the tenant has rejected the facet it is not offered again.
        assert not any(f for (s, f, o) in calls[3:])
        assert {s for (s, f, o) in calls} == {*scrapers._WD_STUDENT_SEARCHES, *scrapers._WD_FULLTIME_SEARCHES, ""}

    def test_german_postings_rank_above_foreign_ones_within_student_titles(self, monkeypatch):
        def answer(search, facet, offset):
            if facet:
                return 400, []
            if search == "intern" and offset == 0:
                return 200, ([self._jp(f"Intern Hardware {i}", "US, CA, Santa Clara", i) for i in range(19)]
                             + [self._jp("Intern Deep Learning", "Germany, Munich", 99)])
            return 200, []
        self._tenant(monkeypatch, answer)
        monkeypatch.setattr(scrapers, "_WD_KEEP_PER_TENANT", 5)
        out = scrapers._workday_cxs_tenant(("nvidia", "wd5", "NVIDIAExternalCareerSite"))
        assert out[0]["title"] == "Intern Deep Learning"

    def test_a_facet_hit_is_labelled_germany_for_the_geography_filters(self, monkeypatch):
        self._tenant(monkeypatch, lambda s, f, o: (200, [self._jp("Working Student Data", "2 Locations")])
                     if (f and s == "working student" and o == 0) else (200, []))
        out = scrapers._workday_cxs_tenant(("sanofi", "wd3", "SanofiCareers"))
        assert out and out[0]["location"] == "2 Locations, Germany"

    def test_an_explicit_search_string_is_still_the_only_pass(self, monkeypatch):
        calls = self._tenant(monkeypatch, lambda s, f, o: (200, []))
        scrapers._workday_cxs_tenant(("stryker", "wd1", "StrykerCareers", "working student"))
        assert {c[0] for c in calls} == {"working student"}

    def test_the_search_order_is_student_then_plain_then_full_time(self, monkeypatch):
        """Under a time limit the later searches are the ones that get cut."""
        calls = self._tenant(monkeypatch, lambda s, f, o: (400, []) if f else (200, []))
        scrapers._workday_cxs_tenant(("intel", "wd1", "External"))
        assert calls.pop(1) == ("", False, 0)       # the look-up of its own filter (2026-12-28)
        order = list(dict.fromkeys(s for (s, f, o) in calls))
        assert order == [*scrapers._WD_STUDENT_SEARCHES, "", *scrapers._WD_FULLTIME_SEARCHES]


class TestSlicesKeepTheHomeRegion:
    def test_belt_and_nrw_institutes_are_never_cut_by_the_cap(self, monkeypatch):
        far = [f"https://jobs.fraunhofer.de/job/Dresden-Studentische-Hilfskraft-{i}/" for i in range(300)]
        belt = ["https://jobs.fraunhofer.de/job/Sankt-Augustin-Studentische-Hilfskraft-KI/1/",
                "https://jobs.fraunhofer.de/job/Wachtberg-Student-Assistant-Radar/2/"]
        nrw = ["https://jobs.fraunhofer.de/job/Aachen-Werkstudent-Lasertechnik/3/"]
        sitemap = "".join(f"<loc>{u}</loc>" for u in far + belt + nrw)

        class _R:
            status_code = 200
            text = sitemap
        picked = []
        monkeypatch.setattr(scrapers.requests, "get", lambda *a, **kw: _R())
        monkeypatch.setattr(scrapers, "_RMK_SITES", (("https://jobs.fraunhofer.de", "Fraunhofer"),))
        monkeypatch.setattr(scrapers, "_parallel_collect",
                            lambda items, fn, label: picked.extend(items) or [])
        scrapers.scrape_research_institutes()
        assert picked[:2] == belt and picked[2] == nrw[0]
        assert len(picked) == scrapers._RMK_CAP

    def test_english_student_form_is_queried_first_on_csb_sites(self):
        assert scrapers._CSB_QUERIES[0] == "Student"
        assert scrapers._CSB_CAP_PER_SITE >= 60 and scrapers._BEESITE_CAP >= 60

    def test_adzuna_asks_for_the_newest_ads(self):
        src = inspect.getsource(scrapers.scrape_adzuna)
        assert '"sort_by":' in src and '"date"' in src
        assert '"max_days_old":     14' not in src


# -- Place names match whole words --------------------------------------------

class TestPlaceNamesMatchWholeWords:
    """Found by the recovery dry run of 2026-10-05: a Langenhagen job (Lower
    Saxony) was tagged NRW because the NRW list contains Hagen."""

    def _onsite(self, loc):
        return main._tag_where(_j("Working Student Data", ENGLISH, location=loc))

    @pytest.mark.parametrize("loc", [
        "Niedersachsen, Region Hannover (Kreis), Langenhagen",
        "Frankfurt am Main, Hessen",
        "Eschborn, Hessen, Germany",
    ])
    def test_onsite_outside_nrw_is_not_tagged_nrw_and_is_dropped(self, loc):
        j = self._onsite(loc)
        assert not j["_nrw"], loc
        assert not main._is_in_focus_area(j), loc

    @pytest.mark.parametrize("loc", ["Hagen, Germany", "Essen, NW, DE", "Hamm",
                                     "Cologne, North Rhine-Westphalia, Germany",
                                     "Köln/Bonn", "Sankt Augustin"])
    def test_real_nrw_places_still_match(self, loc):
        j = self._onsite(loc)
        assert j["_nrw"] and main._is_in_focus_area(j), loc

    def test_hessen_remote_is_remote_not_hybrid(self):
        j = main._tag_where(_j("W", ENGLISH, location="Hessen (Remote)"))
        assert j["_where"] == "REMOTE"
# -- Freshness for ONE run a day ----------------------------------------------

class TestFreshnessForOneRunADay:
    def _at(self, monkeypatch, now):
        import datetime as _dt

        class _Frozen(_dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz else now.replace(tzinfo=None)
        monkeypatch.setattr(_dt, "datetime", _Frozen)

    def test_yesterdays_date_only_posting_is_fresh_at_the_10am_run(self, monkeypatch):
        from datetime import datetime, timezone
        self._at(monkeypatch, datetime(2026, 10, 6, 8, 0, tzinfo=timezone.utc))
        monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
        j = _j(posted_at="2026-10-05")
        assert main._job_age_days(j) * 24 == pytest.approx(8.0, abs=0.01)
        assert main._is_fresh_enough(j)

    def test_a_date_only_posting_from_three_days_ago_is_not(self, monkeypatch):
        from datetime import datetime, timezone
        self._at(monkeypatch, datetime(2026, 10, 6, 8, 0, tzinfo=timezone.utc))
        monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
        assert not main._is_fresh_enough(_j(posted_at="2026-10-03"))

    def test_the_filter_cap_has_slack_for_one_missed_run(self):
        from datetime import date
        assert config.max_filter_age_hours(date(2026, 12, 20)) == 48
        assert config.max_posting_age_hours(date(2026, 12, 20)) == 24, \
            "the SOURCE window stays 24h so the scrape does not grow"

    def test_a_full_timestamp_keeps_its_exact_age(self, monkeypatch):
        from datetime import datetime, timedelta, timezone
        monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
        ts = (datetime.now(timezone.utc) - timedelta(hours=47)).isoformat()
        assert main._is_fresh_enough(_j(posted_at=ts))
        ts = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat()
        assert not main._is_fresh_enough(_j(posted_at=ts))


# -- Arbeitsagentur: a window the API accepts ---------------------------------

class TestArbeitsagenturWindow:
    """The API ignores any window other than 0/1/7/14/28 days. The pipeline
    sent 3, so it read an unfiltered, not-newest-first slice."""

    @pytest.mark.parametrize("hours,days", [(24, 1), (48, 7), (168, 7), (200, 14), (400, 28), (9999, 28)])
    def test_window_snaps_to_an_accepted_value(self, monkeypatch, hours, days):
        monkeypatch.setattr(scrapers, "_max_age_hours", lambda today=None: hours)
        assert scrapers._ba_window_days() == days
        assert scrapers._ba_window_days() in (0, 1, 7, 14, 28)

    def test_the_request_carries_the_snapped_window(self, monkeypatch):
        sent = []

        def fake_get(url, params=None, headers=None, timeout=None):
            sent.append(dict(params or {}))
            return _Resp({"ergebnisliste": []})
        monkeypatch.setattr(scrapers.requests, "get", fake_get)
        monkeypatch.setattr(scrapers.time, "sleep", lambda *_: None)
        monkeypatch.setattr(scrapers, "_max_age_hours", lambda today=None: 24)
        scrapers.scrape_arbeitsagentur()
        windows = {p.get("veroeffentlichtseit") for p in sent if "was" in p}
        assert windows == {1}


# -- 2026-10-06: part-time, internship, student work - nothing else ----------

class TestEmploymentFormLabels:
    """Owner, 2026-10-06: "student work, internship, part-time, that's it" - and
    on 2026-10-14: "we will add the full time jobs as well to our pool". The
    gate now accepts every regular form; what is left of the 2026-10-06 work is
    that the form is read from the TITLE (so an ad that merely mentions
    internships or working students in its requirements is not labelled a
    student job) and that it is shown in the digest."""

    @pytest.mark.parametrize("title,desc", [
        ("Junior Applied AI Engineer (all genders)",
         "Commercial software engineering experience in production environments (or equivalent "
         "demonstrated through academic projects, internships, or shipped personal projects)."),
        ("Platform Engineer (Renovate)",
         "This is a full-time role. We are open to part-time arrangements for the right person. "
         "You will run our dependency automation in Python."),
        ("Software Engineer (m/f/d) \u2013 AI Platform, all Level",
         "We hire at all levels, from working students to senior engineers. Full-time, on site."),
        ("Junior Data Engineer (w/m/d)", "Build data pipelines in Python and SQL."),
        ("Data Engineer", "You have completed internships in data engineering. Python, Spark."),
        ("Backend Engineer (Energy & AI)", "Werkstudenten unterstützen unser Team. Python, Go."),
    ])
    def test_full_time_ads_are_in_and_labelled_full_time(self, title, desc):
        j = _j(title, desc)
        assert main._is_eligible_form(j)
        assert main._job_form(j) == "full-time", "the body must not turn a full-time ad into a student job"

    @pytest.mark.parametrize("title", [
        "Working Student Data & Insights", "Werkstudent IT (m/w/d)", "Wersktudent Category Management",
        "Studentische Hilfskräfte - Software Engineer (m/w/d)", "Students - Cloud Backend & Infrastructure",
        "Student Helper - Operations & Social Media Technology", "Student Finance (m/f/x)",
        "Data Science Trainee (suitable for university students)", "Research student assistant (WHB)",
        "SHK Informatik", "Praktikum Data Science", "Pflichtpraktikum Informatik", "Intern AI Governance",
        "Internship: Machine Learning (m/f/x)", "Unsolicited application / Initiativbewerbung - Students",
    ])
    def test_student_and_internship_titles_keep_their_label(self, title):
        j = _j(title, "")
        assert main._is_eligible_form(j)
        assert main._job_form(j) in ("student", "internship"), title

    @pytest.mark.parametrize("title", ["Internal Auditor", "International Data Analyst",
                                       "Data Engineer - 100% Remote", "Senior Python Developer"])
    def test_lookalike_words_are_not_student_work(self, title):
        assert main._job_form(_j(title, "Python and SQL.")) == "full-time"

    @pytest.mark.parametrize("title", ["Project Coordinator \u2013 AI Competition (d/f/m), 50%",
                                       "Data Analyst (m/w/d) in Teilzeit", "Part-time Software Developer",
                                       "IT-Support 20 Std."])
    def test_part_time_titles_with_tech_are_labelled_part_time(self, title):
        j = _j(title, "Python, SQL and IT systems.")
        assert main._is_eligible_form(j) and main._job_form(j) == "part-time"

    def test_explicit_form_in_an_ad_with_a_silent_title_still_counts(self):
        assert main._job_form(_j("Data Analytics Support",
                                 "This is a Werkstudent position, 20 hours per week.")) == "student"
        assert main._job_form(_j("Softwareentwicklung",
                                 "Die Stelle ist in Teilzeit zu besetzen, 20 Stunden pro Woche.")) == "part-time"

    def test_a_full_time_word_vetoes_the_body_path(self):
        assert main._job_form(_j("Data Analytics Support",
                                 "This is a Werkstudent position. Full-time during breaks.")) == "full-time"

    def test_the_arbeitsagentur_teilzeit_pass_counts_as_part_time(self):
        j = _j("Systemadministrator (m/w/d)", "Betreuung unserer IT-Systeme, Linux und Netzwerke.")
        assert main._job_form(j) == "full-time"
        j["_part_time"] = True
        assert main._job_form(j) == "part-time"

    def test_the_teilzeit_pass_is_flagged_by_the_scraper(self):
        src = inspect.getsource(scrapers.scrape_arbeitsagentur)
        assert 'label == "teilzeit"' in src and 'row["_part_time"] = True' in src


class TestSameJobDifferentSpelling:
    def test_hannover_re_is_one_employer_and_the_req_number_is_ignored(self):
        a = _j("Working Student Test Automation and Software Development, 3329", company="Hannover Re")
        b = _j("Working Student Test Automation and Software Development", company="Hannover Rück SE")
        assert main._loose_key(a) == main._loose_key(b)

    def test_intel_and_intel_corporation_merge_in_one_run(self):
        t = "Undergraduate Intern Technical (OpenVINO, Neural Network Compression Tools) (f/m/d)"
        a = _j(t, company="intel", id="wd", source="Workday-CXS", location="Germany, Munich")
        b = _j(t, company="Intel Corporation", id="in", source="indeed", location="München, BY, DE")
        assert len(main._dedup_cross_source([a, b])) == 1

    def test_gender_marker_order_does_not_matter(self):
        a = _j("Working Student Data (f/m/d)", company="X")
        b = _j("Working Student Data (m/w/d)", company="X GmbH")
        c = _j("Working Student Data (gn)", company="X AG")
        assert main._loose_key(a) == main._loose_key(b) == main._loose_key(c)

    def test_different_employers_with_a_generic_first_word_stay_apart(self):
        a = _j("Working Student Data", company="Deutsche Bahn")
        b = _j("Working Student Data", company="Deutsche Börse")
        assert main._loose_key(a) != main._loose_key(b)

    def test_a_respelled_repeat_is_blocked_by_the_emailed_memory(self, monkeypatch):
        emailed = _j("Working Student Test Automation and Software Development, 3329", company="Hannover Re")
        again = _j("Working Student Test Automation and Software Development", id="new",
                   company="Hannover Rück SE", source="indeed")
        monkeypatch.setattr(main, "load_digested", lambda: {})
        monkeypatch.setattr(main, "_ever_shown_keys", lambda: {main._digest_key(emailed)})
        monkeypatch.setattr(main, "_fill_missing_bodies", lambda jobs: [])
        monkeypatch.setattr(main, "_skill_radar", lambda jobs: None)
        monkeypatch.setattr(config, "is_catchup", lambda today=None: False)
        assert main.node_filter({"seen": {}, "all_jobs": [again]})["new_jobs"] == []
