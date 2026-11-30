"""Stage f: discovery prefilter (title-match strictness table, DESIGN 4.9), boards/seen store, and `discover poll` with a faked API."""
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from jobagent import cli, fetch, store
from jobagent.discover import ats_api, boards, sites
from jobagent.discover.prefilter import drop_reason, title_matches

# (title, wanted, exact, close, broad): each level accepts everything the stricter one does.
TABLE = [
    ("Detection Engineer", "Detection Engineer", True, True, True),
    ("detection  ENGINEER", "Detection Engineer", True, True, True),
    ("Senior Detection Engineer", "Detection Engineer", False, True, True),
    ("Detection & Response Engineer", "Detection Engineer", False, True, True),
    ("Cybersecurity Engineer", "Cyber Security Engineer", False, True, True),  # synonym table
    ("Information Security Engineer", "Cyber Security Engineer", False, True, True),  # synonym table
    ("Software Engineer", "Detection Engineer", False, False, True),  # ratio between 60 and 80
    ("QA Engineer", "Detection Engineer", False, False, True),  # scores 84 on "engineer" alone: close needs a shared field word
    ("Senior Security Analyst", "Security Analyst", False, True, True),
    ("Marketing Manager", "Detection Engineer", False, False, False),
]


@pytest.mark.parametrize("title,wanted,exact,close,broad", TABLE)
def test_title_match_strictness(title, wanted, exact, close, broad):
    assert [title_matches(title, [wanted], m) for m in ("exact", "close", "broad")] == [exact, close, broad]


F = {"titles": ["Detection Engineer"], "title_match": "close", "locations": ["San Diego", "Remote"], "remote": "remote_or_hybrid",
     "min_salary": 200_000, "allow_unknown_salary": True, "exclude_keywords": ["intern"], "company_blocklist": ["Cubic"], "posted_within_hours": 336}
NOW = datetime(2026, 11, 22, tzinfo=timezone.utc)


def cand(**kw):
    return {"title": "Detection Engineer", "company": "Acme", "location": "Remote - US", "posted": NOW.isoformat(), "salary_max": None, **kw}


@pytest.mark.parametrize("kw,filters,why", [
    ({}, {}, None),
    ({"title": "Marketing Manager"}, {}, "title"),
    ({"location": "Berlin"}, {}, "location"),
    ({"location": "San Diego, CA"}, {}, None),
    ({"location": "Hybrid - Austin"}, {}, None),
    ({"location": "San Diego, CA"}, {"remote": "remote_only"}, "location"),
    ({"location": "Remote"}, {"remote": "onsite_only"}, "location"),
    ({"location": "Berlin"}, {"remote": "any"}, None),
    ({"location": ""}, {}, None),  # unknown location passes
    ({"location": ""}, {"remote": "remote_only"}, None),
    ({"title": "Detection Engineer Intern"}, {}, "exclude_keyword"),
    ({"company": "Cubic Corporation"}, {}, "company_blocklist"),
    ({"company": "Cubicle Co"}, {}, None),
    ({"posted": (NOW - timedelta(days=30)).isoformat()}, {}, "too_old"),
    ({"posted": ""}, {}, None),
    ({"posted": (NOW - timedelta(hours=7)).isoformat()}, {"posted_within_hours": 6}, "too_old"),
    ({"posted": (NOW - timedelta(hours=5)).isoformat()}, {"posted_within_hours": 6}, None),
    ({"posted": (NOW - timedelta(days=3)).isoformat()}, {"posted_within_hours": None, "posted_within_days": 2}, "too_old"),  # older settings files
    ({"salary_max": 150_000}, {}, "salary"),
    ({"salary_max": 250_000}, {}, None),
    ({"salary_max": None}, {"allow_unknown_salary": False}, "salary"),
    ({}, {"min_salary": None, "allow_unknown_salary": False}, None),
    ({"title": "Detection Sales Engineer"}, {}, "title"),  # "close" by words, but another line of work
    ({"title": "Manager, Detection Engineer"}, {}, "title"),  # a manager role for someone aiming below it
    ({"title": "Manager, Detection Engineer"}, {"experience_level": "manager"}, None),
    ({"title": "Threat Hunter"}, {"related_titles": ["Threat Hunter"]}, None),
])
def test_prefilter(kw, filters, why):
    assert drop_reason(cand(**kw), {**F, **filters}, NOW) == why


def test_salary_max():
    assert ats_api.salary_max("Pay range: $180,000 - $240,000 USD") == 240_000
    assert ats_api.salary_max("$150k – $210k plus equity") == 210_000
    assert ats_api.salary_max("raised $50M, founded 2015, 10-20 people") is None


def gh(*jobs, content="&lt;p&gt;$220,000 - $260,000&lt;/p&gt;"):
    return {"jobs": [{"id": i, "title": t, "company_name": c, "location": {"name": loc}, "first_published": datetime.now(timezone.utc).isoformat(),
                      "content": content} for i, t, c, loc in jobs]}


def fake_board_api(api: dict):
    """Greenhouse's light board listing (no `content`) and single postings (with it), from {board: gh(...)}. `.details`: postings read."""
    def get(url):
        board, *rest = url.split("/boards/")[1].split("?")[0].split("/")
        jobs = api.get(board, {}).get("jobs", [])
        if rest[1:]:  # /jobs/<id>: one posting
            get.details.append(f"{board}/{rest[1]}")
            body = next((j for j in jobs if str(j["id"]) == rest[1]), None)
        else:
            body = {"jobs": [{k: v for k, v in j.items() if k != "content"} for j in jobs]} if board in api else None
        return httpx.Response(200 if body is not None else 404, json=body or {}, request=httpx.Request("GET", url))
    get.details = []
    return get


@pytest.fixture
def data(tmp_path, monkeypatch):
    (tmp_path / "settings.json").write_text(json.dumps({"filters": F, "discovery": {"sources": ["companies"]}}), "utf-8")
    boards.add(tmp_path, "greenhouse", ["acme", "beta", "gone"])
    api = {"acme": gh((1, "Detection Engineer", "Acme", "Remote"), (2, "Chef", "Acme", "Remote"), (3, "Detection Engineer", "Cubic", "Remote")),
           "beta": gh((7, "Senior Detection Engineer", "Beta", "San Diego"))}
    monkeypatch.setattr(ats_api, "_get", fake_board_api(api))
    return tmp_path


def test_poll_keeps_new_matches_and_never_repeats(data):
    r = ats_api.poll(data)
    assert [c["job_id"] for c in r["candidates"]] == ["greenhouse-acme-1", "greenhouse-beta-7"]
    assert (r["found"], r["new"], r["kept"], r["dropped"]) == (4, 4, 2, {"title": 1, "company_blocklist": 1})
    assert r["errors"][0]["board"] == "gone"
    assert r["candidates"][0]["salary_max"] == 260_000 and r["candidates"][0]["url"] == "https://job-boards.greenhouse.io/acme/jobs/1"
    assert ats_api._get.details == ["acme/1", "beta/7"]  # one posting read per job that passed the cheap checks, none for the others
    assert {c["tier"] for c in r["candidates"]} == {"exact"} and "blurb" not in r["candidates"][0]
    # Dropped jobs are remembered at once; kept ones come back until a job exists for them (nothing lost if intake never ran).
    assert sorted(k for k in boards.seen(data) if not k.startswith("dup-")) == ["greenhouse-acme-3"]
    assert json.loads((data / "title_drops.json").read_text("utf-8"))["ids"] == ["greenhouse-acme-2"]  # title drops: kept apart
    assert len(ats_api.poll(data)["candidates"]) == 2
    for c in r["candidates"]:
        store.new_job(data, c["url"], "discovery")
    r2 = ats_api.poll(data)
    assert (r2["new"], r2["kept"], r2["candidates"]) == (0, 0, [])


def test_poll_out_of_time_leaves_one_by_one_reads_for_the_next_poll(data, monkeypatch):
    monkeypatch.setattr(ats_api, "READ_BUDGET", -1)  # already late: a slow site used the poll's time
    r = ats_api.poll(data)
    assert (ats_api._get.details, r["candidates"]) == ([], [])
    assert sorted(k for k in boards.seen(data) if not k.startswith("dup-")) == ["greenhouse-acme-3"]  # not marked: offered next time
    monkeypatch.setattr(ats_api, "READ_BUDGET", 300)
    assert [c["job_id"] for c in ats_api.poll(data)["candidates"]] == ["greenhouse-acme-1", "greenhouse-beta-7"]


def test_title_sig_reset(data):
    assert "greenhouse-acme-2" not in [c["job_id"] for c in ats_api.poll(data)["candidates"]]
    assert ats_api.poll(data)["dropped"] == {}  # the Chef stays dropped while the titles stay the same
    (data / "settings.json").write_text(json.dumps({"filters": {**F, "titles": ["Detection Engineer", "Chef"]}, "discovery": {"sources": ["companies"]}}), "utf-8")
    assert "greenhouse-acme-2" in [c["job_id"] for c in ats_api.poll(data)["candidates"]]  # new titles: looked at again


SKILLS = "# Profile\n## Contact\n- full_name: A\n## Skills\n- languages: Python, Go, SQL\n- tools: Splunk, Terraform, Kubernetes, Sigma\n"
SEC_F = {**F, "titles": ["Cyber Security Engineer", "Detection Engineer"], "min_salary": None}


def other_titles(tmp_path, monkeypatch, jobs, related_jobs="few"):
    (tmp_path / "profile.md").write_text(SKILLS, "utf-8")
    (tmp_path / "settings.json").write_text(json.dumps({"filters": SEC_F, "discovery": {"sources": ["companies"], "related_jobs": related_jobs}}), "utf-8")
    boards.add(tmp_path, "greenhouse", ["acme"])
    monkeypatch.setattr(ats_api, "_get", fake_board_api({"acme": {"jobs": [
        {"id": i, "title": t, "company_name": "Acme", "location": {"name": "Remote"}, "first_published": NOW.isoformat(), "content": text} for i, t, text in jobs]}}))
    return tmp_path


FOUR = "&lt;p&gt;Python, Go, Splunk and Terraform every day.&lt;/p&gt;"


def test_maybe_tier_comes_after_your_titles(tmp_path, monkeypatch):
    d = other_titles(tmp_path, monkeypatch, [(2, "Security Software Engineer", FOUR), (1, "Detection Engineer", ""), (3, "Security Sales Engineer", FOUR),
                                             (4, "Security Analyst", "&lt;p&gt;Splunk.&lt;/p&gt;")])
    r = ats_api.poll(d, NOW)
    assert [(c["job_id"], c["tier"]) for c in r["candidates"]] == [("greenhouse-acme-1", "exact"), ("greenhouse-acme-2", "maybe")]
    assert r["candidates"][1]["hits"] == 4 and r["candidates"][1]["why"] == "Different title, 4 of your skills match"
    assert r["dropped"] == {"title": 2}  # the sales title, and the analyst job that names one of your skills
    seen = json.loads((d / "seen_titles.json").read_text("utf-8"))
    assert {e["t"] for e in seen.values()} == {"Security Software Engineer", "Security Analyst"}  # offered as related titles once seen twice


def test_other_titles_off_drops_them(tmp_path, monkeypatch):
    d = other_titles(tmp_path, monkeypatch, [(2, "Security Software Engineer", FOUR), (1, "Detection Engineer", "")], "off")
    r = ats_api.poll(d, NOW)
    assert [c["job_id"] for c in r["candidates"]] == ["greenhouse-acme-1"] and r["dropped"] == {"title": 1}


def test_other_titles_daily_cap(tmp_path, monkeypatch):
    titles = ["Security Software Engineer", "Security Analyst", "SecOps Engineer", "AppSec Engineer", "Security Architect"]
    d = other_titles(tmp_path, monkeypatch, [(i, t, FOUR) for i, t in enumerate(titles, 1)])
    noon = NOW + timedelta(hours=12)  # the cap counts per local day: stay clear of midnight in any time zone
    first = [c["job_id"] for c in ats_api.poll(d, noon)["candidates"]]
    assert first == [f"greenhouse-acme-{i}" for i in (1, 2, 3, 4)]  # 4 a day
    assert [c["job_id"] for c in ats_api.poll(d, noon + timedelta(minutes=1))["candidates"]] == first  # the same 4, the 5th still waits
    for j in first:
        store.new_job(d, f"https://job-boards.greenhouse.io/acme/jobs/{j.rsplit('-', 1)[1]}", "discovery")
    assert [c["job_id"] for c in ats_api.poll(d, noon + timedelta(days=1))["candidates"]] == ["greenhouse-acme-5"]  # next day


def test_related_titles_are_their_own_tier(tmp_path, monkeypatch):
    d = other_titles(tmp_path, monkeypatch, [(1, "Senior Threat Hunter", ""), (2, "Detection Engineer", "")])
    s = json.loads((d / "settings.json").read_text("utf-8"))
    s["filters"]["related_titles"] = ["Threat Hunter"]
    (d / "settings.json").write_text(json.dumps(s), "utf-8")
    r = ats_api.poll(d, NOW)
    assert [(c["job_id"], c["tier"], c.get("why")) for c in r["candidates"]] == [("greenhouse-acme-2", "exact", None),
                                                                              ("greenhouse-acme-1", "related", "One of your related titles")]


def test_boards_learned_from_search_results(data, monkeypatch):
    (data / "settings.json").write_text(json.dumps({"filters": F, "discovery": {"sources": ["companies", "indeed"]}}), "utf-8")
    hits = [site("Detection Engineer", f"Co{i}", f"https://job-boards.greenhouse.io/co{i}/jobs/{i}", description="x") for i in range(7)]
    monkeypatch.setattr(sites, "search", lambda d, f, chosen, hours: (hits + [site("Chef", "Zed", "https://job-boards.greenhouse.io/zed/jobs/1")], [], []))
    r = ats_api.poll(data)
    assert r["learned"] == ["co0", "co1", "co2", "co3", "co4"]  # 5 a poll; the Chef's board is not one
    assert boards.load_boards(data)["greenhouse"] == ["acme", "beta", "co0", "co1", "co2", "co3", "co4", "gone"]
    boards.remove(data, "any", ["co0"])
    assert ats_api.poll(data)["learned"] == ["co5", "co6"]  # a removed board is never learned again
    learned = json.loads((data / "boards_learned.json").read_text("utf-8"))
    learned.update({f"x{i}": {"ats": "greenhouse"} for i in range(60)})
    (data / "boards_learned.json").write_text(json.dumps(learned), "utf-8")
    assert boards.learn(data, [("greenhouse", "new")]) == []  # 60 at most


def test_poll_needs_titles(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"filters": {"titles": []}}), "utf-8")
    assert ats_api.poll(tmp_path)["code"] == "no_titles"


def test_boards_cli(tmp_path, capsys):
    assert cli.main(["--data-dir", str(tmp_path), "boards", "add", "greenhouse", "Acme", "beta"]) == 0
    assert json.loads(capsys.readouterr().out)["boards"] == {"greenhouse": ["acme", "beta"], "lever": [], "ashby": []}
    assert cli.main(["--data-dir", str(tmp_path), "boards", "add", "greenhouse", "../etc"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "bad_slug"
    assert cli.main(["--data-dir", str(tmp_path), "boards", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["boards"]["greenhouse"] == ["acme", "beta"]


def test_boards_remove(tmp_path):
    boards.add(tmp_path, "greenhouse", ["acme", "beta"])
    assert boards.remove(tmp_path, "greenhouse", ["ACME"])["boards"]["greenhouse"] == ["beta"]


def site(title, company, url, **kw):
    return {"title": title, "company": company, "location": "Remote", "url": url, "site": "Indeed", "posted": "", "salary_max": None, "description": "", **kw}


def test_poll_job_sites_dedupe_and_save_listings(data, monkeypatch):
    (data / "settings.json").write_text(json.dumps({"filters": F, "discovery": {"sources": ["companies", "indeed", "linkedin"]}}), "utf-8")
    asked = []

    def fake_search(d, f, chosen, hours):
        asked.append((chosen, hours))
        return [site("Detection Engineer", "Zeta", "https://www.indeed.com/viewjob?jk=aaa&from=x", description="We need a detection engineer."),
                site("Detection Engineer", "Zeta Inc.", "https://www.linkedin.com/jobs/view/1"),  # same opening on another site
                site("Detection Engineer", "Omega", "https://www.indeed.com/viewjob?jk=bbb"),
                site("Chef", "Omega", "https://www.indeed.com/viewjob?jk=ccc"),
                site("Detection Engineer", "Acme", "https://job-boards.greenhouse.io/acme/jobs/1")], [{"site": "LinkedIn", "error": "429"}], []

    monkeypatch.setattr(sites, "search", fake_search)
    r = ats_api.poll(data)
    assert asked == [(["linkedin", "indeed"], 336)] and r["sites"] == ["LinkedIn", "Indeed"]
    urls = [c["url"] for c in r["candidates"]]
    assert urls == ["https://job-boards.greenhouse.io/acme/jobs/1", "https://job-boards.greenhouse.io/beta/jobs/7",
                    "https://www.indeed.com/viewjob?jk=aaa", "https://www.indeed.com/viewjob?jk=bbb"]  # Acme from Indeed = the board job: once
    assert r["errors"][-1] == {"site": "LinkedIn", "error": "429"} and r["dropped"] == {"title": 2, "company_blocklist": 1}
    zeta = r["candidates"][2]
    assert "description" not in zeta and zeta["site"] == "Indeed"
    # the saved listing stands in for the blocked page when intake fetches it
    assert store.new_job(data, zeta["url"], "discovery")["job_id"] == zeta["job_id"]
    monkeypatch.setattr(fetch, "_get", lambda u: pytest.fail("must not download"))
    assert fetch.fetch(data, zeta["job_id"])["ok"]
    assert "We need a detection engineer." in (store.jdir(data, zeta["job_id"]) / "posting.md").read_text("utf-8")
    # next run: the LinkedIn copy of Zeta stays out even though its URL is new
    assert "https://www.linkedin.com/jobs/view/1" not in [c["url"] for c in ats_api.poll(data)["candidates"]]


def test_site_queries_use_settings_only():
    f = {"titles": ["Data Analyst", "BI Analyst", "Analytics Engineer", "Fourth"], "locations": ["Austin, TX", "Remote US", "Denver"], "remote": "remote_or_hybrid", "currency": "USD"}
    c, q = sites.queries(f)
    assert c == "usa" and len(q) == 12 and q[-1] == ("Fourth remote", "United States", True)  # every title is searched
    assert q[:3] == [("Data Analyst", "Austin, TX", False), ("Data Analyst", "Denver", False), ("Data Analyst remote", "United States", True)]
    assert sites.queries({**f, "remote": "remote_only"})[1][0] == ("Data Analyst remote", "United States", True)
    assert all(not r for _, _, r in sites.queries({**f, "remote": "onsite_only"})[1])
    assert sites.queries({"titles": ["X"], "locations": ["Berlin, Germany"], "currency": "EUR", "remote": "onsite_only"}) == ("germany", [("X", "Berlin, Germany", False)])


def test_queries_cover_all_titles():
    six = {"titles": [f"T{i}" for i in range(6)], "locations": [], "remote": "remote_only", "currency": "USD"}
    assert [t for t, _, _ in sites.queries(six)[1]] == [f"T{i} remote" for i in range(6)]
    q = sites.queries({**six, "titles": ["A", "B"], "related_titles": ["C", "A "]})[1]
    assert [t for t, _, _ in q] == ["A remote", "B remote", "C remote"]  # your titles first, then related ones, each once
    assert len(sites.queries({**six, "titles": [f"T{i}" for i in range(12)], "locations": ["X", "Y"], "remote": "any"})[1]) == sites.MAX_QUERIES


def test_query_window_since_last_visit(tmp_path, monkeypatch):
    import jobspy
    import pandas as pd

    asked = []
    monkeypatch.setattr(jobspy, "scrape_jobs", lambda **kw: (asked.append(kw["hours_old"]), pd.DataFrame([]))[1])
    f = {"titles": ["A"], "locations": [], "remote": "remote_only", "currency": "USD"}
    t0 = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
    for when, window in [(t0, 336), (t0 + timedelta(hours=3), 336), (t0 + timedelta(hours=4, minutes=30), 336), (t0 + timedelta(days=30), 336), (t0 + timedelta(days=30, hours=5), 2)]:
        sites.search(tmp_path, f, ["indeed"], window, when)
    assert asked == [336, 4, 3, 336, 2]  # first visit: the whole window; then since the last visit plus an hour; never more than the window


def test_site_row_to_candidate():
    nan = float("nan")
    c = sites._cand({"site": "indeed", "title": "Analyst", "company": "Co", "location": "Austin, TX", "is_remote": True, "job_url": "https://www.indeed.com/viewjob?jk=1",
                     "job_url_direct": "https://boards.greenhouse.io/co/jobs/55", "max_amount": 120000.0, "min_amount": nan, "currency": "USD", "description": nan}, "USD")
    assert (c["url"], c["location"], c["salary_max"], c["description"], c["site"]) == ("https://boards.greenhouse.io/co/jobs/55", "Austin, TX (Remote)", 120000, "", "Indeed")
    assert sites._cand({"site": "linkedin", "job_url": "https://www.linkedin.com/jobs/view/2", "max_amount": 90000.0, "currency": "EUR"}, "USD")["salary_max"] is None


def test_posted_date_is_saved_only_if_it_is_a_date(tmp_path):
    for i, (given, kept) in enumerate([("2026-11-28", "2026-11-28"), ("2026-11-28T10:00:00Z", "2026-11-28T10:00:00Z"), ("--yesterday", None)]):
        jid = store.new_job(tmp_path, f"https://example.test/jobs/{i}", "discovery", given)["job_id"]
        assert store.meta(tmp_path, jid).get("posted") == kept


def test_site_budgets_rotation_and_backoff(tmp_path, monkeypatch):
    import logging

    import jobspy
    import pandas as pd

    calls, li_total = [], [0]

    def fake_scrape(site_name, search_term, location, **kw):
        calls.append((site_name[0], search_term, location, kw["results_wanted"]))
        li_total[0] += site_name[0] == "linkedin"
        if site_name[0] == "linkedin" and li_total[0] == 3:  # LinkedIn refuses its 3rd search ever
            logging.getLogger("jobspy.linkedin").error("response status code 429")
        return pd.DataFrame([])

    monkeypatch.setattr(jobspy, "scrape_jobs", fake_scrape)
    monkeypatch.setattr(sites.time, "sleep", lambda s: None)
    f = {"titles": ["A", "B", "C"], "locations": ["Austin, TX", "Denver"], "remote": "remote_or_hybrid", "currency": "USD"}  # 9 searches
    t0 = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
    _, errs, skipped = sites.search(tmp_path, f, ["linkedin", "indeed"], 6, t0)
    li = [c for c in calls if c[0] == "linkedin"]
    assert len(li) == 3 and all(c[3] == 10 for c in li)  # one 10-job page each; stopped at the refusal (budget was 4)
    assert len([c for c in calls if c[0] == "indeed"]) == 9 and errs == [{"site": "LinkedIn", "error": "response status code 429"}] and skipped == []
    st = json.loads((tmp_path / "sites.json").read_text("utf-8"))
    assert st["linkedin"]["cursor"] == 2 and "paused_until" in st["linkedin"] and "paused_until" not in st["indeed"]
    # an hour later LinkedIn is still paused (no request at all); Indeed runs again
    calls.clear()
    _, _, skipped = sites.search(tmp_path, f, ["linkedin", "indeed"], 6, t0 + timedelta(hours=1))
    assert [c[0] for c in calls] == ["indeed"] * 9 and "slow down" in skipped[0]["reason"]
    # after the pause it resumes where it stopped: the refused search goes first, 4 at most
    calls.clear()
    sites.search(tmp_path, f, ["linkedin"], 6, t0 + timedelta(hours=7))
    assert [c[1:3] for c in calls] == [sites.queries(f)[1][i][:2] for i in (2, 3, 4, 5)]
    # a second run within the minimum gap does not touch LinkedIn
    calls.clear()
    assert "less than 50 minutes" in sites.search(tmp_path, f, ["linkedin"], 6, t0 + timedelta(hours=7, minutes=10))[2][0]["reason"] and calls == []


def test_country_setting_beats_the_currency_guess():
    f = {"titles": ["X"], "locations": [], "currency": "EUR", "remote": "remote_only"}
    assert sites.queries(f)[0] == "usa"  # EUR names no single country: without the setting the old guess stands
    c, q = sites.queries({**f, "country": "Germany"})
    assert c == "germany" and q == [("X remote", "Germany", True)]
    assert sites.queries({**f, "country": "nowhere-land", "currency": "CHF"})[0] == "switzerland"  # unknown name: fall back


def test_catalog_polled_with_names_details_and_feeds(tmp_path, monkeypatch):
    """Source "top": the shipped catalog (minus watched and removed boards), more_ats systems with a detail read for text-less listings,
    Lever's slug replaced by the company name, feeds searched next to the boards; catalog boards are never "learned"."""
    from jobagent.discover import feeds, more_ats
    cat = tmp_path / "catalog.json"
    cat.write_text(json.dumps({"lever": {"acme": "Acme Corp", "mine": "Mine", "gone": "Gone"}, "workday": {"wd|wd5|Site": "WD Inc"}}), "utf-8")
    monkeypatch.setattr(boards, "CATALOG", cat)
    (tmp_path / "settings.json").write_text(json.dumps({"filters": F, "discovery": {"sources": ["companies", "top", "dice"]}}), "utf-8")
    boards.add(tmp_path, "lever", ["mine"])
    boards.remove(tmp_path, "lever", ["gone"])
    assert boards.catalog(tmp_path) == {"lever": {"acme": "Acme Corp"}, "workday": {"wd|wd5|Site": "WD Inc"}}
    listed = []
    monkeypatch.setattr(ats_api, "_lever", lambda slugs, cur, errors, content=True: listed.extend(slugs) or [
        {"title": "Detection Engineer", "company": slugs[0], "location": "Remote", "url": f"https://jobs.lever.co/{slugs[0]}/1", "board": slugs[0],
         "posted": "", "salary_max": None, "blurb": "Detection rules"}])
    monkeypatch.setitem(ats_api.LISTERS, "lever", ats_api._lever)
    wd = {"title": "Detection Engineer", "company": "WD Inc", "location": "", "url": "https://wd.wd5.myworkdayjobs.com/Site/job/x_R1",
          "board": "wd|wd5|Site", "posted": "", "salary_max": None, "dept": "", "blurb": "", "kind": None, "detail": "workday"}
    monkeypatch.setitem(more_ats.LISTERS, "workday", lambda b, cur, errors, terms: (listed.append((b, tuple(terms))), [dict(wd)])[1])
    monkeypatch.setitem(more_ats.DETAILS, "workday", lambda c, cur: {"description": "Write detections. $230,000 - $250,000", "salary_max": 250_000, "location": "Remote, US"})
    monkeypatch.setattr(feeds, "search", lambda d, f, chosen, hours: ([{"title": "Detection Engineer", "company": "Feedco", "location": "Remote",
                                                                        "url": "https://dice.com/job/1", "site": "Dice", "posted": "", "salary_max": None,
                                                                        "description": "Detection work"}], [], []) if chosen == ["dice"] else pytest.fail(chosen))
    r = ats_api.poll(tmp_path)
    assert sorted(map(str, listed)) == sorted(map(str, ["acme", "mine", ("wd|wd5|Site", tuple(F["titles"][:ats_api.SLOW_TERMS]))]))
    by = {c["company"]: c for c in r["candidates"]}
    assert set(by) == {"Acme Corp", "mine", "WD Inc", "Feedco"} and r["boards"] == 3 and "Dice" in r["sites"]
    assert by["WD Inc"]["location"] == "Remote, US" and by["WD Inc"]["salary_max"] == 250_000 and "detail" not in by["WD Inc"]
    assert "Write detections" in (tmp_path / "listings" / f"{by['WD Inc']['job_id']}.md").read_text("utf-8")  # `fetch` reads this copy
    assert "acme" not in boards.learn(tmp_path, [("lever", "acme")])
