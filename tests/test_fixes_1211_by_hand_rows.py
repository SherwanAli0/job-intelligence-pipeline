"""Roles to check by hand, and the place rule of the emailed memory (11 December 2026).

1. A row that waits for the next email is kept whole, whatever kind of row to check by hand it is
   (run B of 10 December listed 15 of 16 roles and stored the 16th nowhere), comes first in the next
   email, and the log names it.
2. One role is listed once: in one email by its hand key and its link, across emails through
   by_hand_listed.jsonl. A later row of the role with its ad text is judged as usual. A failed email or
   a dry run records nothing. Follow-up of the same day: the key holds the employer's whole name and
   the words of a bracket with a slash, the file keeps the towns of each row and the same title of
   one employer in another town is another role, an old line without towns is still read, and the
   memory counts UTC days when it reads as when it writes.
3. A town named after "bei" is a place of the ad for the emailed memory: an internship emailed for
   München is not emailed again for "Unterföhring (bei München), Germany", while a real second site
   (Köln) still goes on.
4. The run log names the recipient of the email by its first letter and its domain.
5. With the switches off everything is as before.

No test asks the model or a job site: the real graph runs over storage in memory (the world of
test_fixes_1209_text_fetch), the model is a fake and every page answers from a script. Employers,
titles and addresses are invented.
"""
import datetime as datetime_module
import json
import os
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest

import main
import notifier
from test_fixes_1209_text_fetch import AD, OTHER, _board, _offline, _row, _seed, world  # noqa: F401

SWITCHES = ("JOBHUNTER_BY_HAND_MEMORY", "JOBHUNTER_PLACE_NEAR", "JOBHUNTER_LOG_RECIPIENT",
            "JOBHUNTER_MASTERS_NOT_YET", "JOBHUNTER_PLACE_REMARK")
WEB_NOTE = "Its page is a list of jobs, not the ad, so it has no score."
TEXT_NOTE = "Its ad text could not be fetched, so it has no score."
LISTED = "by_hand_listed.jsonl"

# One role under three spellings, in the shapes a web search wrote one on 10 and 11 December, and another
# role of the same employer (employer, units and titles are invented).
SPELLINGS = (
    ("On-site Internship Assignment, Adaptation Division, Adaptation Data Service Unit", "EXCC"),
    ("On-site Internship Assignment – Adaptation Division, Adaptation Data Service Unit (26/Inte",
     "EXCC secretariat"),
    ("On-site Internship Assignment Adaptation Division, Adaptation Data Service Unit (26/Intern",
     "EXCC secretariat (Example Climate Change)"),
)
OTHER_ROLE = ("Internship Assignment - Article 9 Data Systems Unit (Adaptation Division)",
              "EXCC secretariat (Example Climate Change)")


@pytest.fixture(autouse=True)
def _defaults(monkeypatch, tmp_path):
    """Every switch of this change at its default; the retry files in a temporary folder."""
    for name in SWITCHES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(main, "_BODY_RETRY_FILE", tmp_path / "body_retry.json")
    monkeypatch.setattr(main, "_SCORE_RETRY_FILE", tmp_path / "score_retry.json")


def _hand(i, title, company, url=None, location="Bonn, Germany (on-site)", source="ClaudeWebSearch",
          note=WEB_NOTE):
    """A row to check by hand as a source gives it: a web-search row whose page was not the ad."""
    row = _row(i, url or f"https://{OTHER}/vacancies/{i}", source, title=title, company=company,
               description="Short teaser of the search result for this role in Bonn.")
    row.update(location=location, _by_hand=True)
    if note:
        row["_hand_note"] = note
    return row


def _spelling(i, n, url=None):
    title, company = SPELLINGS[n]
    return _hand(i, title, company, url)


def _add_kept(world, rows, count):
    """Rows kept from earlier runs without their text, added to what the files already hold."""
    for name, value in (("body_retry.json", lambda r: count),
                        ("body_retry_from.json", lambda r: {"source": r["source"], "host": urlsplit(r["url"]).netloc,
                                                            "since": date.today().isoformat()}),
                        ("body_retry_jobs.json", main._body_row)):
        data = world.file(name)
        data.update({r["id"]: value(r) for r in rows})
        world.store[name] = json.dumps(data)


def _held(world, row, note=WEB_NOTE):
    """A row that waited for a place in the list, as _body_retry_rows_update keeps it."""
    data = world.file("body_retry_jobs.json")
    data[row["id"]] = dict(main._body_row(row), _text_by_hand=True, _hand_held=True,
                           **({"_hand_note": note} if note else {}))
    world.store["body_retry_jobs.json"] = json.dumps(data)


def _listed(world) -> list:
    return [json.loads(line) for line in (world.store.get(LISTED) or "").splitlines() if line.strip()]


def _utc_today() -> str:
    """The day the memory of roles listed by hand counts in: the UTC day, for its stamps and for its
    window (2026-12-11, follow-up). date.today() is the local day, a day ahead on a machine in Germany
    between midnight and 01:00."""
    return datetime.now(timezone.utc).date().isoformat()


def _audit(world) -> list:
    return [json.loads(line) for name, text in world.store.items() if name.startswith("audit_")
            for line in text.splitlines() if line.strip()]


def _fifteen_without_text(world, start=0):
    """Fifteen rows whose last attempt to fetch their ad text fails in the next run."""
    rows = [_row(f"b{i:02d}", _board(i), "Personio") for i in range(start, start + 15)]
    _seed(world, rows, 2)
    world.sites.scripts = {_board(i): [404] for i in range(start, start + 15)}
    return rows


# -- 1. a row that waits for the next email is kept whole ---------------------------------------------
WEB16 = ("Working Student Data Engineering (m/f/d)", "Beispiel Events GmbH")


class TestARowThatWaitsIsKeptWhole:
    def _first_run(self, world, capsys):
        rows = _fifteen_without_text(world)
        web = _hand("web16", *WEB16, url=f"https://{OTHER}/karriere/web16")
        capsys.readouterr()
        mail = world([web])
        return rows, web, mail, capsys.readouterr().out

    def test_sixteen_rows_the_sixteenth_a_web_row_without_text_waits_whole_and_is_named(self, world, capsys):
        rows, web, mail, out = self._first_run(world, capsys)
        assert mail["by_hand"] == [r["id"] for r in rows] + ["web16"]       # the email lists the first 15
        assert mail["html"].count("Working Student Data Science b") == 15 and WEB16[0] not in mail["html"]
        kept = world.file("body_retry_jobs.json")
        assert list(kept) == ["web16"]                                       # kept whole, not left to its source
        assert kept["web16"]["_text_by_hand"] and kept["web16"]["_hand_held"]
        assert kept["web16"]["_hand_note"] == WEB_NOTE
        assert kept["web16"]["url"] == web["url"] and kept["web16"]["title"] == WEB16[0]
        assert kept["web16"]["description"] == web["description"]
        assert "web16" not in world.seen() and {r["id"] for r in rows} <= set(world.seen())
        assert ("[By hand] 16 roles to check by hand, 1 of them wait for the next email "
                "(15 are listed in one email):") in out
        assert f"  - {WEB16[0]} @ {WEB16[1]} ({OTHER})" in out
        assert "(no ad text):" in out and "(the site refuses the page)" not in out
        assert world.sites.count(web["url"]) == 0                            # nothing is asked of its site

    def test_it_comes_back_first_in_the_next_email_with_its_note_and_leaves_the_file(self, world, capsys):
        self._first_run(world, capsys)
        more = [_row(f"c{i}", _board(20 + i), "Personio") for i in range(2)]
        _add_kept(world, more, 2)
        world.sites.scripts = {_board(20): [404], _board(21): [404]}
        other = _hand("hand1", "Studentische Hilfskraft (w/m/d) KI Datenauswertung", "Beispiel Forschung",
                      source="Personio", note="")
        mail = world([other])
        assert mail["by_hand"] == ["web16", "c0", "c1", "hand1"]           # the row that waited comes first
        assert WEB_NOTE in mail["html"] and mail["html"].index(WEB16[0]) < mail["html"].index("Hilfskraft")
        assert "web16" in world.seen() and world.file("body_retry_jobs.json") == {}   # listed: it leaves the file
        assert world.model.calls == []                                       # never scored without its text
        assert [r["title"] for r in _listed(world)[-4:]] == [WEB16[0], more[0]["title"], more[1]["title"],
                                                              other["title"]]
        assert _listed(world)[-4]["note"] == WEB_NOTE and _listed(world)[-3]["note"] == TEXT_NOTE

    def test_a_held_row_that_fails_title_and_place_is_dropped_with_an_audit_row(self, world):
        far = _hand("far1", *WEB16, location="Berlin, Germany")              # on-site outside NRW
        _held(world, far)
        assert world([]) is None                                            # nothing to list
        rows = [r for r in _audit(world) if r["id"] == "far1"]
        assert rows and rows[0]["filter"] == "Focus-area filter" and rows[0]["why"] == "known by title only"
        assert "far1" in world.seen() and world.file("body_retry_jobs.json") == {}
        assert LISTED not in world.store

    def test_a_row_whose_ad_text_could_not_be_fetched_that_waited_comes_first_too(self, world):
        waited = dict(_row("t1", _board(60), "Personio"), _text_by_hand=True, _text_note=TEXT_NOTE)
        world.store["body_retry_jobs.json"] = json.dumps({"t1": dict(main._body_row(waited), _text_by_hand=True,
                                                                      _text_note=TEXT_NOTE)})
        _add_kept(world, [_row("n1", _board(61), "Personio")], 2)
        world.sites.scripts = {_board(61): [404]}
        mail = world([])
        assert mail["by_hand"] == ["t1", "n1"]                              # before the row that ended now


# -- 2. one role is listed once --------------------------------------------------------------------------
class TestTheHandKey:
    def test_the_three_spellings_give_one_hand_key(self):
        keys = {main._hand_key({"title": t, "company": c}) for t, c in SPELLINGS}
        assert len(keys) == 1 and keys != {""}
        (key,) = keys
        assert key.startswith("excc::") and "@intern" in key and "26" not in key.split("::")[1].split()

    def test_another_role_of_the_employer_has_another_key(self):
        one = main._hand_key({"title": SPELLINGS[0][0], "company": SPELLINGS[0][1]})
        assert main._hand_key({"title": OTHER_ROLE[0], "company": OTHER_ROLE[1]}) not in ("", one)

    @pytest.mark.parametrize("a,b", [
        ("Werkstudent Data Engineering (m/w/d)", "Working Student (f/m/x) - Data Engineering"),
        ("Praktikant*in Datenanalyse", "Praktikum: Datenanalyse (w/m/div)"),
        ("Intern AI Use Case Rollout, AI Factory (m/f/d)", "Praktikum AI Use Case Rollout - AI Factory"),
        ("Data Analyst (R-2026-17)", "Data Analyst"),
        ("Studentische:r Mitarbeiter:in KI-Tools", "Studentische Mitarbeiterin KI Tools"),
    ])
    def test_spelling_order_role_words_gender_marks_and_codes_do_not_count(self, a, b):
        ka = main._hand_key({"title": a, "company": "Beispiel Events GmbH"})
        assert ka and ka == main._hand_key({"title": b, "company": "Beispiel Events"})

    @pytest.mark.parametrize("a,b", [
        ("Werkstudent Data Engineering", "Praktikum Data Engineering"),       # another kind of role
        ("Werkstudent Data Engineering", "Werkstudent Data Engineering Köln"),  # another site
        ("Werkstudent Data Science 1", "Werkstudent Data Science 2"),
    ])
    def test_two_roles_must_share_every_word(self, a, b):
        key = main._hand_key
        assert key({"title": a, "company": "Beispiel"}) != key({"title": b, "company": "Beispiel"})

    def test_another_employer_is_another_role(self):
        assert (main._hand_key({"title": "Werkstudent Data", "company": "Beispiel Events"})
                != main._hand_key({"title": "Werkstudent Data", "company": "Muster Logistik"}))

    @pytest.mark.parametrize("job", [{"title": "Werkstudent (m/w/d)", "company": "Beispiel"},
                                     {"title": "Werkstudent Data", "company": ""}, {}])
    def test_no_work_named_or_no_employer_gives_no_key(self, job):
        assert main._hand_key(job) == ""


class TestOneRoleIsListedOnce:
    def test_a_role_is_listed_once_within_one_email(self, world):
        rows = [_spelling(f"s{n}", n) for n in range(3)] + [_hand("art6", *OTHER_ROLE)]
        mail = world(rows)
        assert mail["by_hand"] == ["s0", "art6"]
        why = {r["id"]: r for r in _audit(world) if r.get("filter") == "By-hand memory"}
        assert set(why) == {"s1", "s2"}
        assert why["s1"]["why"] == f"the same role is listed in this email: {SPELLINGS[0][0]}"
        assert {"s0", "s1", "s2", "art6"} <= set(world.seen())             # the role was listed
        assert [r["title"] for r in _listed(world)] == [SPELLINGS[0][0], OTHER_ROLE[0]]

    def test_two_rows_with_one_link_are_one_role(self, world):
        url = f"https://{OTHER}/vacancies/77"
        mail = world([_hand("a1", "Werkstudent Data Engineering", "Beispiel Events", url=url),
                      _hand("a2", "Werkstudent Data Reporting", "Muster Logistik", url=url + "?ref=x")])
        assert len(mail["by_hand"]) == 2                                   # another link: two rows
        mail = world([_hand("a3", "Werkstudent Cloud Platform", "Beispiel Events", url=f"https://{OTHER}/v/88"),
                      _hand("a4", "Praktikum Data Reporting", "Muster Logistik", url=f"https://{OTHER}/V/88")])
        assert mail["by_hand"] == ["a3"]                                    # the link in any case is one link
        assert [r["why"] for r in _audit(world) if r["id"] == "a4"] == [
            "the same role is listed in this email: Werkstudent Cloud Platform"]

    def test_a_row_that_waited_wins_over_a_new_row_of_the_role(self, world):
        _held(world, _spelling("old2", 2))
        mail = world([_spelling("new0", 0)])
        assert mail["by_hand"] == ["old2"]
        assert [r["why"] for r in _audit(world) if r["id"] == "new0"] == [
            f"the same role is listed in this email: {SPELLINGS[2][0][:80]}"]

    def test_a_role_listed_earlier_is_not_listed_again_under_another_spelling_or_link(self, world):
        first = world([_spelling("s0", 0)])
        assert first["by_hand"] == ["s0"]
        (rec,) = _listed(world)
        assert rec["hand_key"] == main._hand_key({"title": SPELLINGS[0][0], "company": SPELLINGS[0][1]})
        assert rec["url_hash"] == main._url_hash({"url": f"https://{OTHER}/vacancies/s0"})
        assert rec["host"] == OTHER and rec["note"] == WEB_NOTE and rec["company"] == "EXCC"
        # The stamp is the UTC day (it was compared with date.today(), the local day, which fails on a
        # machine in Germany between midnight and 01:00: 2026-12-11, follow-up). So below.
        assert rec["listed_at"][:10] == _utc_today()
        same_link = _hand("s9", "Internship Climate Data Reporting", "Muster Klima",
                          url=f"https://{OTHER}/vacancies/s0")
        assert world([_spelling("s1", 1), same_link]) is None               # nothing new to list: no email
        why = {r["id"]: r["why"] for r in _audit(world) if r.get("filter") == "By-hand memory"}
        assert why == {"s1": f"listed by hand on {_utc_today()}",
                       "s9": f"listed by hand on {_utc_today()}"}
        assert {"s1", "s9"} <= set(world.seen()) and len(_listed(world)) == 1

    def test_a_listing_older_than_sixty_days_no_longer_counts_and_leaves_the_file(self, world):
        # UTC days, as the memory counts them (was date.today(): 2026-12-11, follow-up).
        old = (date.fromisoformat(_utc_today()) - timedelta(days=main._BY_HAND_LISTED_DAYS + 1)).isoformat()
        key = main._hand_key({"title": SPELLINGS[0][0], "company": SPELLINGS[0][1]})
        world.store[LISTED] = json.dumps({"hand_key": key, "url_hash": "x",
                                          "listed_at": old + "T08:00:00+00:00"}) + "\n"
        mail = world([_spelling("s1", 1)])
        assert mail["by_hand"] == ["s1"]
        assert [r["listed_at"][:10] for r in _listed(world)] == [_utc_today()]

    def test_a_later_row_of_the_role_with_its_ad_text_is_still_judged(self, world):
        world([_spelling("s0", 0)])
        title, company = SPELLINGS[1]
        copy_ = dict(_row("ad1", _board(40), "Personio", title=title, company=company, description=AD * 3),
                     location="Bonn, Germany")
        mail = world([copy_])
        assert mail["jobs"] == ["ad1"] and mail["by_hand"] == []
        assert world.model.asked_for(title) == 1
        assert not [r for r in _audit(world) if r.get("filter") == "By-hand memory"]

    def test_a_failed_email_records_nothing(self, world, monkeypatch):
        monkeypatch.setattr(main, "send_email", lambda *a, **k: False)
        assert world([_spelling("s0", 0)]) is None
        assert LISTED not in world.store and "s0" not in world.seen()

    def test_a_dry_run_records_nothing(self, world):
        row = _spelling("s0", 0)
        main.node_persist({"dry_run": True, "seen": {}, "email_ok": True, "all_jobs": [row], "by_hand": [row],
                           "held_over": [], "scored": []})
        assert LISTED not in world.store

    def test_a_file_that_cannot_be_read_is_not_written_over(self, world, monkeypatch, capsys):
        world.store[LISTED] = json.dumps({"hand_key": "k", "url_hash": "u",
                                          "listed_at": _utc_today()}) + "\n"
        before = world.store[LISTED]
        real = main.storage.read_text

        def read(name):
            if str(name).endswith(LISTED):
                raise main.storage.StorageUnavailable("could not read it")
            return real(name)
        monkeypatch.setattr(main.storage, "read_text", read)
        mail = world([_spelling("s0", 0)])
        assert mail["by_hand"] == ["s0"]                                    # the run goes on
        assert world.store[LISTED] == before
        out = capsys.readouterr().out
        assert "a role listed by hand before may be listed again in this run" in out
        assert "the 1 roles of this email are not remembered" in out


# -- 2b. the follow-up: the employer's whole name, brackets with a slash, the towns, one clock -----------
# Two employers whose names start alike: the key of their first words joined each pair (invented names
# in the shapes of public employers near Bonn), the title both rows of a pair had and their places.
SAME_START = (
    ("Bundesamt für Beispielsicherheit", "Bundesamt für Musterschutz",
     "Studentische Hilfskraft (m/w/d) IT-Sicherheit", "Bonn, Germany (on-site)"),
    ("Max-Planck-Institut für Beispielastronomie", "Max-Planck-Institut für Mustermathematik",
     "Werkstudent Data Science", "Bonn, Germany (on-site)"),
    ("Deutsches Zentrum für Beispielfahrt e.V. (DZB)", "Deutsches Zentrum für Musterkrankheiten e.V. (DZM)",
     "Werkstudent IT", "Köln, Germany"),                                    # against Bonn
)
TWO_SITES = ("Werkstudent (m/w/d) Data Engineering", "Beispiel Fernmelde AG")


@pytest.fixture
def memory(monkeypatch):
    """by_hand_listed.jsonl in a dictionary and an empty audit, for direct calls."""
    store = {}
    monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
    monkeypatch.setattr(main.storage, "write_text",
                        lambda name, text: store.__setitem__(os.path.basename(str(name)), text))
    monkeypatch.setattr(main, "_RUN_AUDIT", [])
    return store


def _ids(rows) -> list:
    return [j["id"] for j in rows]


def _why(row_id) -> list:
    return [r["why"] for r in main._RUN_AUDIT if r["id"] == row_id]


class TestTheKeyAndTheTowns:
    @pytest.mark.parametrize("first,second,title,place", SAME_START)
    def test_two_employers_whose_names_start_alike_are_two_roles(self, memory, first, second, title, place):
        a = _hand("a", title, first, location=place)
        b = _hand("b", title, second)                                         # Bonn, Germany (on-site)
        assert "" not in (main._hand_key(a), main._hand_key(b))
        assert main._hand_key(a) != main._hand_key(b)
        assert _ids(main._by_hand_once([a, b], {})) == ["a", "b"]           # one email lists both
        main._by_hand_listed_save([a])
        assert _ids(main._by_hand_once([dict(b, id="b2")], main._by_hand_listed())) == ["b2"]   # and the next

    def test_the_two_names_start_alike_in_the_loose_key(self):
        # what joined them: the employer's first words
        assert {main._loose_company(first) == main._loose_company(second)
                for first, second, _, _ in SAME_START} == {True}

    def test_a_bracket_with_a_slash_is_part_of_the_role(self, memory):
        python = _hand("py", "Werkstudent (m/w/d) IT (Python/SQL)", "Beispiel Events GmbH")
        java = _hand("ja", "Werkstudent (m/w/d) IT (Java/Spring)", "Beispiel Events GmbH")
        assert main._hand_key(python) != main._hand_key(java)
        assert _ids(main._by_hand_once([python, java], {})) == ["py", "ja"]

    @pytest.mark.parametrize("title", [
        "Data Analyst (R-2026-17)", "Data Analyst (26/Inte", "Data Analyst (m/w/d/x)", "Data Analyst (h/f)",
        "Data Analyst (m|w|d)", "Data Analyst (m/w/d/-)", "Data Analyst (w/m/d/k.A.)", "Data Analyst (m/f/diverse)",
    ])
    def test_codes_and_gender_marks_still_go(self, title):
        key = main._hand_key({"title": "Data Analyst", "company": "Beispiel Events"})
        assert key and main._hand_key({"title": title, "company": "Beispiel Events"}) == key

    @pytest.mark.parametrize("company", [
        "Beispiel Werke GmbH", "Beispiel Werke Group", "Beispiel Werke GmbH & Co. KG",
        "Beispiel Werke Deutschland GmbH", "Beispiel Werke (BW)", "Beispiel Werke e.V.", "beispiel werke secretariat",
    ])
    def test_the_spellings_of_one_employer_stay_one(self, company):
        key = main._hand_key({"title": "Werkstudent Data", "company": "Beispiel Werke"})
        assert key.startswith("beispiel") and main._hand_key({"title": "Werkstudent Data", "company": company}) == key

    def test_the_key_names_the_employer_whole(self):
        assert main._hand_key({"title": "Werkstudent Data", "company": "Beispiel Werke Group"}) == (
            "beispiel werke::data @student")

    def test_a_name_that_says_nothing_without_its_bracket_keeps_it(self):
        one = main._hand_key({"title": "Werkstudent Data", "company": "Institut (BSP)"})
        other = main._hand_key({"title": "Werkstudent Data", "company": "Institut (MST)"})
        assert one != other and one.startswith("institut bsp::")

    @pytest.mark.parametrize("location,towns", [
        ("Bonn, Germany (on-site)", {"bonn"}),
        ("Bonn, Germany (flexible: partly on-site, partly at home)", {"bonn"}),
        ("Germany (site not stated in result)", set()),
        ("Köln and other German cities", {"koln"}),
        ("Munich office", {"munchen"}),
        ("Hürth bei Köln", {"hurth", "koln"}),
        ("Cologne, North Rhine-Westphalia, Germany", {"koln"}),
        ("Remote, Germany", set()),
        ("", set()),
    ])
    def test_the_towns_of_a_row(self, location, towns):
        assert main._hand_places({"title": "Werkstudent Data", "location": location}) == frozenset(towns)

    def test_one_employer_at_two_sites_is_listed_at_each_in_one_email(self, memory):
        koln = _hand("k1", *TWO_SITES, location="Köln, Germany (on-site)")
        bonn = _hand("b1", *TWO_SITES, location="Bonn, Germany (on-site)")
        assert main._hand_key(koln) == main._hand_key(bonn)
        assert _ids(main._by_hand_once([koln, bonn], {})) == ["k1", "b1"]

    def test_the_same_town_or_a_row_that_names_none_is_the_same_role(self, memory):
        koln = _hand("k1", *TWO_SITES, location="Köln, Germany (on-site)")
        rows = [koln, _hand("k2", *TWO_SITES, location="Cologne, North Rhine-Westphalia, Germany"),
                _hand("k3", *TWO_SITES, location="Hürth bei Köln"),
                _hand("k4", *TWO_SITES, location="Germany (site not stated in result)")]
        assert _ids(main._by_hand_once(rows, {})) == ["k1"]
        assert _why("k4") == [f"the same role is listed in this email: {TWO_SITES[0]}"]
        # ...and a row that names no town, listed first, stands for every site
        nowhere = _hand("n1", *TWO_SITES, location="Germany")
        assert _ids(main._by_hand_once([nowhere, dict(koln, id="k5")], {})) == ["n1"]

    def test_the_file_keeps_the_towns_and_another_town_is_listed_later(self, memory):
        main._by_hand_listed_save([_hand("k1", *TWO_SITES, location="Köln, Germany (on-site)")])
        (rec,) = [json.loads(line) for line in memory[LISTED].splitlines()]
        assert rec["places"] == ["koln"] and rec["hand_key"] == main._hand_key({"title": TWO_SITES[0],
                                                                                 "company": TWO_SITES[1]})
        listed = main._by_hand_listed()
        rows = [_hand("b1", *TWO_SITES), _hand("k2", *TWO_SITES, location="Köln, Germany"),
                _hand("n1", *TWO_SITES, location="Remote, Germany")]
        assert _ids(main._by_hand_once(rows, listed)) == ["b1"]
        assert _why("k2") == _why("n1") == [f"listed by hand on {_utc_today()}"]

    def test_the_same_link_is_the_same_role_in_any_town(self, memory):
        main._by_hand_listed_save([_hand("k1", *TWO_SITES, url=f"https://{OTHER}/v/5", location="Köln")])
        moved = _hand("b1", "Praktikum Cloud Reporting", "Muster Logistik", url=f"https://{OTHER}/v/5")
        assert main._by_hand_once([moved], main._by_hand_listed()) == []

    def test_an_old_line_without_towns_is_still_read(self, memory):
        # As the code before the follow-up wrote it: the key of the employer's first word, no towns.
        first, second, title, _ = SAME_START[0]
        old = {"hand_key": "bundesamt::it sicherheit @student", "url_hash": "u-old", "title": title,
               "company": first, "host": OTHER, "note": WEB_NOTE, "listed_at": f"{_utc_today()}T08:00:00+00:00"}
        bare = {"hand_key": main._hand_key({"title": SPELLINGS[0][0], "company": SPELLINGS[0][1]}),
                "url_hash": "u-bare", "listed_at": f"{_utc_today()}T08:00:00+00:00"}
        memory[LISTED] = json.dumps(old) + "\n" + json.dumps(bare) + "\n"
        listed = main._by_hand_listed()
        rows = [_hand("same", title, first, location="Köln, Germany"),      # its role, in any town
                _hand("other", title, second),                               # another employer
                _spelling("excc", 1)]                                        # read by its saved key
        assert _ids(main._by_hand_once(rows, listed)) == ["other"]
        assert _why("same") == _why("excc") == [f"listed by hand on {_utc_today()}"]

    def test_with_the_switch_off_nothing_of_it_is_read_or_written(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BY_HAND_MEMORY", "off")
        world.store[LISTED] = json.dumps({"hand_key": main._hand_key({"title": TWO_SITES[0], "company": TWO_SITES[1]}),
                                          "url_hash": "u", "places": [], "listed_at": _utc_today()}) + "\n"
        before = world.store[LISTED]
        mail = world([_hand("b1", *TWO_SITES)])
        assert mail["by_hand"] == ["b1"] and world.store[LISTED] == before


class TestTwoSitesThroughTheGraph:
    def test_a_role_listed_in_koln_is_listed_again_in_bonn_but_not_again_in_koln(self, world):
        first = world([_hand("k1", *TWO_SITES, location="Köln, Germany (on-site)")])
        assert first["by_hand"] == ["k1"]
        second = world([_hand("b1", *TWO_SITES)])                            # Bonn, Germany (on-site)
        assert second["by_hand"] == ["b1"]
        assert world([_hand("k2", *TWO_SITES, location="Cologne, North Rhine-Westphalia, Germany")]) is None
        assert [r["why"] for r in _audit(world) if r["id"] == "k2"] == [f"listed by hand on {_utc_today()}"]
        assert [r["places"] for r in _listed(world)] == [["koln"], ["bonn"]]


# A clock at 23:30 UTC on 11 December 2026: on a machine in Germany it is 00:30 on 12 December.
_LATE = datetime(2026, 12, 11, 23, 30, tzinfo=timezone.utc)


class _LateClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return _LATE.astimezone(tz) if tz else _LATE.astimezone(timezone(timedelta(hours=1))).replace(tzinfo=None)


class _LocalDay(date):
    @classmethod
    def today(cls):
        return date(2026, 12, 12)


class TestOneClock:
    def _at_half_past_midnight(self, monkeypatch, call):
        with monkeypatch.context() as m:
            m.setattr(datetime_module, "datetime", _LateClock)
            m.setattr(datetime_module, "date", _LocalDay)
            return call()

    def test_the_memory_counts_utc_days_when_it_reads_as_when_it_writes(self, memory, monkeypatch):
        key = main._hand_key({"title": TWO_SITES[0], "company": TWO_SITES[1]})
        # Listed 60 UTC days before 11 December: still inside the window on that UTC day.
        memory[LISTED] = json.dumps({"hand_key": key, "url_hash": "u0", "places": ["bonn"],
                                     "listed_at": "2026-10-12T21:00:00+00:00"}) + "\n"
        listed = self._at_half_past_midnight(monkeypatch, main._by_hand_listed)
        assert listed["keys"] == {key: [(frozenset({"bonn"}), "2026-10-12")]}
        assert _ids(main._by_hand_once([_hand("b1", *TWO_SITES)], listed)) == []
        assert _why("b1") == ["listed by hand on 2026-10-12"]
        # The writer keeps that line on the same clock, and stamps the UTC day.
        self._at_half_past_midnight(monkeypatch, lambda: main._by_hand_listed_save([_hand("k1", *TWO_SITES,
                                                                                           location="Köln")]))
        lines = [json.loads(line) for line in memory[LISTED].splitlines()]
        assert [r["listed_at"] for r in lines] == ["2026-10-12T21:00:00+00:00", "2026-12-11T23:30:00+00:00"]

    def test_a_line_older_than_the_window_goes_from_both(self, memory, monkeypatch):
        memory[LISTED] = json.dumps({"hand_key": "k::x", "url_hash": "u0", "places": [],
                                     "listed_at": "2026-10-11T23:59:59+00:00"}) + "\n"
        assert self._at_half_past_midnight(monkeypatch, main._by_hand_listed) == {"keys": {}, "urls": {}}
        self._at_half_past_midnight(monkeypatch, lambda: main._by_hand_listed_save([_hand("k1", *TWO_SITES)]))
        assert [json.loads(line)["hand_key"] for line in memory[LISTED].splitlines()] == [
            main._hand_key({"title": TWO_SITES[0], "company": TWO_SITES[1]})]


# -- 3. a town named after "bei" ----------------------------------------------------------------------
INTERN_DE = "Praktikum AI Use Case Rollout, AI Factory (m/w/d)"
INTERN_EN = "Intern AI Use Case Rollout, AI Factory (m/f/d)"
INSURER = "Beispiel Versicherung"
NEAR = "Unterföhring (bei München), Germany"


def _emailed(world, location, title=INTERN_DE, day="2026-12-07"):
    rec = main._shown_record({"id": f"e-{location[:4]}", "title": title, "company": INSURER, "location": location,
                              "url": f"https://jobs.example.org/emailed/{location[:4]}", "source": "indeed",
                              "score": 68, "_form": "internship", "posted_at": day}, "top", f"{day}T19:43:13+00:00")
    world.store["shown_jobs.jsonl"] = world.store.get("shown_jobs.jsonl", "") + json.dumps(rec) + "\n"


def _new_ad(i, location, title=INTERN_EN):
    return dict(_row(i, _board(70 + len(i)), "Personio", title=title, company=INSURER, description=AD * 3),
                location=location)


class TestATownNamedAfterBei:
    @pytest.mark.parametrize("location,towns", [
        (NEAR, {"munchen"}), ("near Munich, Bavaria", {"munchen"}), ("Raum Köln/Bonn", {"koln"}),
        ("Region Stuttgart", {"stuttgart"}), ("nahe Düsseldorf", {"dusseldorf"}), ("close to Cologne", {"koln"}),
        ("Hürth bei Köln", {"koln"}), ("Remote (bei Bedarf vor Ort)", set()), ("München, BY, Germany", set()),
        ("Metropolregion Rhein-Ruhr", set()), ("", set()),
    ])
    def test_the_known_town_after_the_word_counts(self, location, towns):
        assert main._near_towns(location) == frozenset(towns)

    def test_the_pair_is_one_site_and_a_real_second_site_is_another(self):
        record = {"location": "München, BY, Germany", "title": INTERN_DE}
        site = main._record_site(record)
        places = main._record_places(record)
        here = main._named_places(INTERN_EN, NEAR) | main._near_towns(NEAR)
        assert main._site_verdict([(places, site)], here) is None
        koln = main._named_places(INTERN_EN, "Köln, Germany") | main._near_towns("Köln, Germany")
        assert main._site_verdict([(places, site)], koln) == [site]

    def test_the_record_side_counts_too(self):
        record = {"location": NEAR, "title": INTERN_DE}
        assert main._record_places(record) == {"unterfohring", "munchen"}
        assert main._site_verdict([(main._record_places(record), {})], frozenset({"munchen"})) is None

    def test_through_the_graph_the_repeat_is_blocked(self, world):
        _emailed(world, "München, BY, Germany")
        assert world([_new_ad("near1", NEAR)]) is None
        (row,) = [r for r in _audit(world) if r["id"] == "near1"]
        assert row["filter"] == "Already-digested filter"
        assert row["why"] == f"same job as {INTERN_DE} @ {INSURER}, emailed 2026-12-07"

    def test_through_the_graph_a_real_second_site_still_goes_on(self, world):
        _emailed(world, "München, BY, Germany")
        mail = world([_new_ad("koln1", "Köln, Germany")])
        assert mail["jobs"] == ["koln1"]
        assert "Same role emailed before for another site: München (7 Dec 2026)" in mail["html"]

    def test_with_the_switch_off_the_pair_goes_on_as_before(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_PLACE_NEAR", "off")
        assert main._near_towns(NEAR) == frozenset()
        assert main._record_places({"location": NEAR, "title": INTERN_DE}) == {"unterfohring"}
        _emailed(world, "München, BY, Germany")
        mail = world([_new_ad("near1", NEAR)])
        assert mail["jobs"] == ["near1"]
        assert "Same role emailed before for another site: München" in mail["html"]


# -- 4. the recipient in the log ------------------------------------------------------------------------
class _Server:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, *a):
        pass

    def sendmail(self, sender, to, text):
        pass


class TestTheRecipientInTheLog:
    def _send(self, monkeypatch, capsys):
        import smtplib
        monkeypatch.setenv("GMAIL_USER", "sender@example.org")
        monkeypatch.setenv("GMAIL_APP_PASSWORD", "x")
        monkeypatch.setenv("GMAIL_TO", "someone@example.net")
        monkeypatch.setattr(smtplib, "SMTP_SSL", _Server)
        assert notifier.send_email([]) is True
        return capsys.readouterr().out

    def test_the_recipient_is_masked_in_the_log(self, monkeypatch, capsys):
        out = self._send(monkeypatch, capsys)
        assert "[Email] Sent digest with 0 jobs (0 fresh) to s***@example.net" in out
        assert "someone@example.net" not in out

    def test_full_prints_it_as_before(self, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_LOG_RECIPIENT", "full")
        assert "to someone@example.net" in self._send(monkeypatch, capsys)

    @pytest.mark.parametrize("to,shown", [("a@example.org, bee@example.net", "a***@example.org, b***@example.net"),
                                          ("nobody", "n***"), ("", "")])
    def test_each_address_is_masked(self, to, shown):
        assert notifier._recipient_for_log(to) == shown


# -- the email shows the row's own note --------------------------------------------------------------------
class TestTheNoteInTheEmail:
    def test_a_row_without_a_text_note_shows_its_own_note(self):
        row = _hand("w1", *WEB16)
        assert WEB_NOTE in notifier._build_html([], by_hand=[row])

    def test_the_text_note_comes_first(self):
        row = dict(_hand("w1", *WEB16), _text_note=TEXT_NOTE)
        html = notifier._build_html([], by_hand=[row])
        assert TEXT_NOTE in html and WEB_NOTE not in html

    def test_a_row_without_either_shows_none(self):
        row = _hand("w1", *WEB16, note="")
        assert '<br><span style="color:#6b7280;font-size:12px;">' not in notifier._by_hand_html([row])


# -- 5. the switch off ----------------------------------------------------------------------------------
class TestWithTheSwitchOff:
    def test_the_row_that_waits_is_left_to_its_source_and_nothing_is_remembered(self, world, monkeypatch, capsys):
        monkeypatch.setenv("JOBHUNTER_BY_HAND_MEMORY", "off")
        _fifteen_without_text(world)
        capsys.readouterr()
        mail = world([_hand("web16", *WEB16)])
        out = capsys.readouterr().out
        assert mail["by_hand"][-1] == "web16"
        assert world.file("body_retry_jobs.json") == {} and "web16" not in world.seen()
        assert LISTED not in world.store
        # As before, the row that waits is not named: the count was made before the rows whose text
        # could not be fetched were put first.
        assert "(the site refuses the page):" in out and "wait for the next email" not in out

    def test_a_role_is_listed_under_each_spelling_as_before(self, world, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BY_HAND_MEMORY", "off")
        mail = world([_spelling(f"s{n}", n) for n in range(3)])
        assert sorted(mail["by_hand"]) == ["s0", "s1", "s2"]
        assert not [r for r in _audit(world) if r.get("filter") == "By-hand memory"]
        mail = world([_spelling("s3", 1, url=f"https://{OTHER}/vacancies/again")])
        assert mail["by_hand"] == ["s3"]

    def test_a_kept_row_that_waited_comes_back_as_a_row_without_text_as_before(self, monkeypatch):
        monkeypatch.setenv("JOBHUNTER_BY_HAND_MEMORY", "off")
        store = {"body_retry_jobs.json": json.dumps(
            {"w1": dict(main._body_row(_hand("w1", *WEB16)), _text_by_hand=True, _hand_held=True,
                        _hand_note=WEB_NOTE)})}
        monkeypatch.setattr(main.storage, "read_text", lambda name: store.get(os.path.basename(str(name))))
        (row,) = main._body_retry_rows({}, [])
        assert row["_by_hand"] and row["_text_note"] == TEXT_NOTE and "_hand_held" not in row
