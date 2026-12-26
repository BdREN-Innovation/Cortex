"""Scheduled crawls: what is due when, what a quick crawl visits, and the worker."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from engine import scheduler
from engine.cli.main import build_parser, main
from engine.scheduler import Busy, Job, Store, due_at, load_sites, next_kind, run, watch

HOUR = 3600
DAY = 24 * HOUR
TEXT = "Enough words for this to count as a real page of a university site. " * 8


class University:
    """A real local site whose pages a test can change."""

    def __init__(self):
        self.pages: dict[str, str] = {}
        self.asked: list[str] = []
        self.down = False
        self.slow = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/robots.txt":
                    outer.asked.append(self.path)
                    time.sleep(outer.slow)
                body = outer.pages.get(self.path)
                self.send_response(503 if outer.down else 200 if body else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write((body or "none").encode())

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def put(self, path: str, text: str, *links: str) -> None:
        anchors = "".join(f'<a href="{link}">{link}</a>' for link in links)
        self.pages[path] = (
            f"<html><head><title>{path}</title></head>"
            f"<body><p>{text} {TEXT}</p>{anchors}</body></html>"
        )


@pytest.fixture
def uni():
    site = University()
    site.put("/", "Home", "/notice", "/about")
    site.put("/about", "About")
    site.put("/notice", "Notices", "/notice/1")
    site.put("/notice/1", "First notice")
    yield site
    site.server.shutdown()


@pytest.fixture
def sites_file(tmp_path, uni):
    (tmp_path / "crawl.uni.yaml").write_text(
        f"""
site: uni
seeds: ["{uni.url}/"]
sitemap: {{enabled: false}}
render: {{mode: never}}
fetch: {{delay_seconds: 1, max_retries: 0}}
"""
    )
    path = tmp_path / "sites.yaml"
    path.write_text(
        f"""
sites:
  - config: crawl.uni.yaml
    quick_pages: ["{uni.url}/notice"]
    quick_every: 1h
    full_every: 7d
"""
    )
    return path


@pytest.fixture
def site(sites_file):
    return load_sites(sites_file)["uni"]


@pytest.fixture
def data(tmp_path):
    return tmp_path / "data"


# ── what is due ────────────────────────────────────────────────────────────
def test_full_first_then_quick_at_its_own_pace(site, data):
    store = Store(data)
    now = 1_000_000_000.0
    assert next_kind(site, store, now) == "full"
    assert due_at(site, "quick", store) is None

    store.put("uni", "full", Job(started=now, succeeded=now))
    assert next_kind(site, store, now + HOUR - 1) is None
    assert next_kind(site, store, now + HOUR) == "quick"

    store.put("uni", "quick", Job(started=now + HOUR, succeeded=now + HOUR))
    assert next_kind(site, store, now + 2 * HOUR - 1) is None
    assert next_kind(site, store, now + 7 * DAY) == "full"


def test_failures_are_retried_less_and_less_often(site, data):
    store = Store(data)
    waits = []
    for failures in (1, 2, 3, 30):
        store.put("uni", "full", Job(started=1000.0, failures=failures))
        waits.append(due_at(site, "full", store) - 1000)
    assert waits == [15 * 60, 30 * 60, HOUR, 7 * DAY]


# ── one crawl ──────────────────────────────────────────────────────────────
def test_a_quick_crawl_visits_the_listed_pages_and_new_links_only(site, uni, data):
    assert run(site, "full", data).pages == 4
    uni.asked.clear()
    uni.put("/notice", "Notices", "/notice/1", "/notice/2", "/about")
    uni.put("/notice/2", "Second notice", "/deeper")
    uni.put("/deeper", "Deeper")

    job = run(site, "quick", data)

    assert sorted(set(uni.asked)) == ["/notice", "/notice/2"]
    assert job.summary.startswith("1 new pages, 1 changed pages")

    uni.asked.clear()
    run(site, "quick", data)
    assert set(uni.asked) == {"/notice"}


def test_a_new_link_that_failed_is_tried_again(site, uni, data):
    run(site, "full", data)
    uni.put("/notice", "Notices", "/notice/1", "/notice/2")
    real = uni.pages["/notice"]
    # The page works, the notice behind it answers 503.
    handler = uni.server.RequestHandlerClass
    original = handler.do_GET

    def flaky(self):
        uni.down = self.path == "/notice/2"
        original(self)

    handler.do_GET = flaky
    run(site, "quick", data)
    handler.do_GET, uni.down = original, False
    assert uni.pages["/notice"] == real

    uni.put("/notice/2", "Second notice")
    uni.asked.clear()
    run(site, "quick", data)
    assert "/notice/2" in uni.asked


def test_unchanged_pages_take_no_extra_space(site, uni, data):
    first = data / "sites/uni" / run(site, "full", data).run_id
    uni.put("/about", "About, rewritten")
    second = data / "sites/uni" / run(site, "full", data).run_id
    assert first != second

    def files(run_dir):
        rows = map(json.loads, (run_dir / "pages.jsonl").read_text("utf-8").splitlines())
        return {r["url"].removeprefix(uni.url): run_dir / r["content_path"] for r in rows}

    old, new = files(first), files(second)
    assert os.path.samefile(old["/notice"], new["/notice"])
    assert not os.path.samefile(old["/about"], new["/about"])
    assert "rewritten" not in old["/about"].read_text("utf-8")

    # Deleting the older run must not take the newer one's pages along.
    old["/notice"].unlink()
    assert "Notices" in new["/notice"].read_text("utf-8")


def test_a_site_that_is_down_counts_as_a_failure_and_recovers(site, uni, data):
    good = run(site, "full", data)
    uni.down = True
    bad = run(site, "full", data)
    assert (bad.failures, bad.succeeded, bad.pages) == (1, good.succeeded, good.pages)
    assert "no page could be captured" in bad.error

    uni.down = False
    assert run(site, "full", data).failures == 0


def test_a_listed_page_that_disappears_is_reported(site, uni, data, sites_file):
    run(site, "full", data)
    text = sites_file.read_text().replace(
        f'["{uni.url}/notice"]', f'["{uni.url}/notice", "{uni.url}/gone"]'
    )
    sites_file.write_text(text)
    job = run(load_sites(sites_file)["uni"], "quick", data)
    assert not job.error and "/gone" in job.warning


def test_a_site_is_never_crawled_twice_at_once(site, data):
    with Store(data).lock("uni"), pytest.raises(Busy):
        run(site, "full", data)


# ── the worker ─────────────────────────────────────────────────────────────
def test_the_worker_runs_what_is_due_and_then_has_nothing_to_do(sites_file, uni, data):
    watch(sites_file, data, once=True, poll_seconds=0.1)
    store = Store(data)
    job = store.get("uni", "full")
    assert (job.pages, job.error) == (4, ""), (data / "schedule/uni-full.log").read_text()

    uni.asked.clear()
    watch(sites_file, data, once=True, poll_seconds=0.1)
    assert uni.asked == []

    # An hour later.
    job.started -= HOUR
    job.succeeded -= HOUR
    store.put("uni", "full", job)
    watch(sites_file, data, once=True, poll_seconds=0.1)
    assert store.get("uni", "quick").succeeded
    assert set(uni.asked) == {"/notice"}


def test_a_crawl_that_dies_at_once_is_not_restarted_in_a_loop(sites_file, data, monkeypatch):
    starts = []
    real = subprocess.Popen

    def broken(_command, **kwargs):
        starts.append(1)
        return real([sys.executable, "-c", "raise SystemExit(3)"], **kwargs)

    monkeypatch.setattr(scheduler.subprocess, "Popen", broken)
    watch(sites_file, data, once=True, poll_seconds=0.1)
    assert len(starts) == 1
    assert "could not start" in Store(data).get("uni", "full").error


def test_a_stuck_crawl_is_stopped(sites_file, uni, data, monkeypatch):
    uni.slow = 30
    monkeypatch.setitem(scheduler.TIME_LIMIT, "full", 4)
    watch(sites_file, data, once=True, poll_seconds=0.1)
    job = Store(data).get("uni", "full")
    assert "too long" in job.error and job.failures == 1


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX signals")
def test_stopping_the_worker_stops_its_crawl_and_a_restart_resumes(sites_file, uni, data):
    uni.slow = 30
    command = [sys.executable, "-m", "engine.cli.main", "--data-root", str(data)]
    worker = subprocess.Popen([*command, "watch", "--sites", str(sites_file)])
    try:
        deadline = time.time() + 30
        while not uni.asked and time.time() < deadline:
            time.sleep(0.1)
        assert uni.asked, "the crawl never started"
        store = Store(data)
        assert store.busy("_worker") and store.busy("uni")
        assert main(["--data-root", str(data), "watch", "--sites", str(sites_file)]) == 1

        worker.send_signal(signal.SIGTERM)
        assert worker.wait(timeout=25) == 0
    finally:
        worker.kill()

    assert not store.busy("uni")
    assert store.get("uni", "full").failures == 0

    uni.slow = 0
    watch(sites_file, data, once=True, poll_seconds=0.1)
    assert store.get("uni", "full").pages == 4


# ── the list and the commands ──────────────────────────────────────────────
def test_the_shipped_site_list_is_valid():
    sites = load_sites("configs/sites.yaml")
    assert {"bdren", "cuet"} <= {name for name, site in sites.items() if site.enabled}


def test_the_list_for_docker_differs_only_in_its_indexes():
    usual, api = load_sites("configs/sites.yaml"), load_sites("configs/sites.api.yaml")
    assert {name for name, site in usual.items() if site.index} == set(api)
    for name, site in api.items():
        # Which are on is each server's choice.
        assert replace(site, index={}, enabled=True) == replace(
            usual[name], index={}, enabled=True
        )
        assert site.index["embedding_provider"] == "cohere"
        for key in ("include_private", "chunk"):
            assert site.index.get(key) == usual[name].index.get(key)


def test_the_environment_names_the_site_list(monkeypatch):
    monkeypatch.setenv("CORTEX_SITES", "configs/sites.api.yaml")
    for command in (["watch"], ["status"], ["refresh", "cuet"], ["ask", "who?"]):
        assert build_parser().parse_args(command).sites == "configs/sites.api.yaml"
    monkeypatch.setenv("CORTEX_SITES", "")
    assert build_parser().parse_args(["watch"]).sites == "configs/sites.yaml"


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ("url: https://a.test/\n    quick_evry: 1h", "unknown setting quick_evry"),
        ("url: https://a.test/\n    quick_every: 1m", "more often than"),
        ("url: https://a.test/\n    quick_every: daily", "not a duration"),
        ("url: https://a.test/\n    quick_pages: [https://b.test/]", "outside the site's"),
        ("quick_every: 1h", "either url or config"),
        ("url: https://a.test/\n    max_pages: many", "whole number"),
    ],
)
def test_mistakes_in_the_list_are_refused(tmp_path, entry, problem):
    path = tmp_path / "sites.yaml"
    path.write_text(f"sites:\n  - {entry}\n")
    with pytest.raises(ValueError, match=problem):
        load_sites(path)


def test_refresh_and_status(sites_file, uni, data, capsys):
    def engine(*args):
        code = main(["--data-root", str(data), *args, "--sites", str(sites_file)])
        return code, "".join(capsys.readouterr())

    assert engine("refresh", "nowhere")[0] == 1
    assert "full done" in engine("refresh", "uni")[1]
    assert "quick done" in engine("refresh", "uni")[1]
    assert engine("status")[0] == 0

    uni.down = True
    assert engine("refresh", "uni")[0] == 1
    code, report = engine("status")
    assert code == 1 and "FAILED 1 time(s)" in report


def test_status_notices_that_nothing_runs_any_more(site, sites_file, data):
    store = Store(data)
    sites = {"uni": site}
    now = time.time()
    store.put("uni", "full", Job(started=now, succeeded=now))
    assert scheduler.status(sites, data)[1]

    # Two hours on, the hourly check is late, unless a worker is just behind.
    store.put("uni", "full", Job(started=now - 2 * HOUR, succeeded=now - 2 * HOUR))
    report, healthy = scheduler.status(sites, data)
    assert not healthy and "LATE" in report
    with store.lock("_worker"):
        assert scheduler.status(sites, data)[1]
        store.put("uni", "full", Job(started=now - DAY, succeeded=now - DAY))
        assert not scheduler.status(sites, data)[1]


def test_status_fails_while_a_job_needs_a_person(site, data):
    now = time.time()
    store = Store(data)
    store.put("uni", "full", Job(started=now, succeeded=now, warning="read this"))
    assert scheduler.status({"uni": site}, data)[1]
    store.put("uni", "full", Job(started=now, succeeded=now, needs_a_person=True))
    assert not scheduler.status({"uni": site}, data)[1]


def test_a_full_crawl_says_what_it_left_out(sites_file, uni, data):
    sites_file.write_text(sites_file.read_text() + "    max_pages: 2\n")
    job = run(load_sites(sites_file)["uni"], "full", data)
    assert job.pages == 2 and "raise max_pages" in job.warning


# ── from a change on the site to a new answer ──────────────────────────────
@pytest.fixture
def indexed(sites_file, tmp_path):
    (tmp_path / "index.uni.yaml").write_text("site: uni\nretrieval_mode: sparse\n")
    sites_file.write_text(sites_file.read_text() + "    index: index.uni.yaml\n")
    return sites_file


def test_the_worker_carries_a_change_through_to_the_answers(indexed, uni, data):
    from engine.knowledge.retriever import load_retriever

    def found(question):
        hits = load_retriever(data / "index/uni/live").retrieve(question, 3)
        return " ".join(hit.text for hit in hits)

    watch(indexed, data, once=True, poll_seconds=0.1)
    store = Store(data)
    assert store.get("uni", "index").error == "", (data / "schedule/uni-index.log").read_text()
    assert "First notice" in found("first notice")

    uni.put("/notice", "Notices", "/notice/1", "/notice/2")
    uni.put("/notice/2", "Convocation postponed")
    job = store.get("uni", "full")
    job.started, job.succeeded = job.started - HOUR, job.succeeded - HOUR
    store.put("uni", "full", job)
    index = store.get("uni", "index")
    index.succeeded = job.succeeded + 1
    store.put("uni", "index", index)

    watch(indexed, data, once=True, poll_seconds=0.1)
    assert "Convocation postponed" in found("convocation")
    assert "First notice" in found("first notice")


def test_a_failing_index_does_not_hold_up_crawling(indexed, data):
    site, store = load_sites(indexed)["uni"], Store(data)
    now = 1_000_000_000.0
    store.put("uni", "full", Job(started=now, succeeded=now))
    assert next_kind(site, store, now + 1) == "index"
    store.put("uni", "index", Job(started=now, failures=1, error="no key"))
    assert next_kind(site, store, now + 1) is None
    assert next_kind(site, store, now + 15 * 60) == "index"
    store.put("uni", "index", Job(started=now + HOUR, failures=9, error="no key"))
    assert next_kind(site, store, now + HOUR) == "quick"


def test_an_index_config_of_another_site_is_refused(indexed, tmp_path):
    (tmp_path / "index.uni.yaml").write_text("site: other\n")
    with pytest.raises(ValueError, match="is for site 'other'"):
        load_sites(indexed)


def test_a_removed_page_is_noticed_though_nothing_links_to_it(site, uni, data, monkeypatch):
    from datetime import timedelta

    from engine.crawler import versions

    monkeypatch.setattr(versions, "REMOVAL_GAP", timedelta(0))
    uni.put("/notice", "Notices", "/notice/1", "/old", "/still-here")
    uni.put("/old", "Old notice")
    uni.put("/still-here", "Not linked any more, but there")
    folder = data / "sites/uni"
    run(site, "full", data)

    uni.put("/notice", "Notices", "/notice/1")
    del uni.pages["/old"]
    run(site, "full", data)
    assert versions.removals(folder) == ({f"{uni.url}/old"}, set())

    # The next quick check settles it, without waiting for another full crawl.
    uni.asked.clear()
    run(site, "quick", data)
    assert set(uni.asked) == {"/notice", "/old"}
    assert versions.removals(folder) == (set(), {f"{uni.url}/old"})

    # It is still asked for in full crawls, in case it comes back.
    uni.asked.clear()
    uni.put("/old", "Old notice, restored")
    run(site, "full", data)
    assert {"/old", "/still-here"} <= set(uni.asked)
    assert versions.removals(folder) == (set(), set())


# ── what a crawl looks at again ────────────────────────────────────────────
def crawl_days(data, uni, count, **settings):
    """Full crawls with a day between them, as the manifests tell it."""
    from datetime import datetime, timedelta

    from engine.crawler.pipeline import CrawlConfig, crawl

    config = CrawlConfig.from_dict(
        {
            "site": "uni", "seeds": [f"{uni.url}/"], "sitemap": {"enabled": False},
            "render": {"mode": "never"}, "fetch": {"delay_seconds": 1, "max_retries": 0},
            **settings,
        }
    )
    folder = data / "sites/uni"
    for _ in range(count):
        number = len(list(folder.glob("day-*"))) if folder.exists() else 0
        run_dir = crawl(config, out_root=data, run_id=f"day-{number:02d}")
        path = run_dir / "manifest.json"
        manifest = json.loads(path.read_text())
        started = datetime.fromisoformat("2026-01-01T00:00:00+00:00") + timedelta(days=number)
        manifest["started_at"] = started.isoformat()
        path.write_text(json.dumps(manifest))
    return folder


def test_removed_pages_are_noticed_on_a_site_bigger_than_the_budget(uni, data):
    from engine.crawler import versions

    names = [f"/p{n}" for n in range(7)]
    uni.pages.clear()
    uni.put("/", "Home", *names)
    for name in names:
        uni.put(name, name)
    crawl_days(data, uni, 1, max_pages=5)

    # Still more links than budget, and /p0 is gone from the site and its menu.
    del uni.pages["/p0"]
    uni.put("/", "Home", *names[1:], "/p7", "/p8")
    uni.put("/p7", "/p7")
    uni.put("/p8", "/p8")
    folder = crawl_days(data, uni, 4, max_pages=5)
    assert versions.removals(folder)[1] == {f"{uni.url}/p0"}


def test_a_page_that_takes_a_new_name_leaves_the_old_one(uni, data):
    from engine.crawler import versions

    uni.pages.clear()
    uni.put("/", "Home", "/fees")
    uni.put("/fees", "Fees are 1000")
    crawl_days(data, uni, 1)
    uni.put("/fees", "Fees are 2000")
    uni.pages["/fees"] = uni.pages["/fees"].replace(
        "<head>", f'<head><link rel="canonical" href="{uni.url}/admission/fees">'
    )
    folder = crawl_days(data, uni, 2)
    assert versions.removals(folder)[1] == {f"{uni.url}/fees"}


def test_a_page_sent_to_a_not_found_page_is_gone(uni, data, monkeypatch):
    from engine.crawler import versions

    uni.pages.clear()
    uni.put("/", "Home", "/old")
    uni.put("/old", "Old")
    uni.pages["/missing"] = "<title>Page not found</title><h1>Page not found</h1>"
    crawl_days(data, uni, 1)

    handler = uni.server.RequestHandlerClass
    original = handler.do_GET

    def redirect(self):
        if self.path != "/old":
            return original(self)
        self.send_response(302)
        self.send_header("Location", "/missing")
        self.end_headers()

    monkeypatch.setattr(handler, "do_GET", redirect)
    folder = crawl_days(data, uni, 2)
    assert versions.removals(folder)[1] == {f"{uni.url}/old"}


def test_old_files_take_turns_and_a_challenge_proves_nothing(uni, data):
    from engine.crawler import versions

    names = [f"/f{n}.pdf" for n in range(6)]
    uni.pages.clear()
    for name in names:
        uni.pages[name] = f"%PDF {name}"
    uni.put("/", "Home", *names)
    folder = crawl_days(data, uni, 1, assets={"max_documents": 6})

    uni.put("/", "Home")
    del uni.pages["/f5.pdf"]
    uni.pages["/f0.pdf"] = "<html><title>Just a moment...</title><body>wait</body></html>"
    crawl_days(data, uni, 5, assets={"max_documents": 2})
    assert versions.removals(folder)[1] == {f"{uni.url}/f5.pdf"}


def test_new_files_get_the_room_that_old_ones_did_not_use(uni, data):
    names = [f"/f{n}.pdf" for n in range(9)]
    uni.pages.clear()
    for name in [*names, "/new.pdf"]:
        uni.pages[name] = f"%PDF {name}"
    uni.put("/", "Home", *names)
    crawl_days(data, uni, 1, assets={"max_documents": 10})
    uni.put("/", "Home", *names, "/new.pdf")
    uni.asked.clear()
    folder = crawl_days(data, uni, 1, assets={"max_documents": 10})
    assert "/new.pdf" in uni.asked
    assert (folder / "day-01/failed_documents.jsonl").read_text() == ""


def test_dropping_an_alias_does_not_remove_the_page(uni, data):
    from engine.crawler import versions

    uni.pages.clear()
    uni.put("/", "Home", "/index.php/about")
    uni.put("/index.php/about", "About")
    uni.pages["/index.php/about"] = uni.pages["/index.php/about"].replace(
        "<head>", f'<head><link rel="canonical" href="{uni.url}/about">'
    )
    folder = crawl_days(data, uni, 1)
    del uni.pages["/index.php/about"]
    uni.put("/about", "About")
    uni.put("/", "Home")
    uni.asked.clear()
    crawl_days(data, uni, 2)
    assert "/about" in uni.asked
    assert versions.removals(folder) == (set(), set())

    # Gone from both addresses, it is gone.
    del uni.pages["/about"]
    crawl_days(data, uni, 2)
    assert versions.removals(folder)[1] == {f"{uni.url}/about"}


def test_an_endless_calendar_does_not_grow_with_every_crawl(uni, data):
    uni.pages.clear()
    uni.put("/", "Home", "/m0")
    for month in range(12):
        uni.put(f"/m{month}", f"Month {month}", f"/m{month + 1}")
    folder = crawl_days(data, uni, 4, max_depth=3)
    sizes = [
        len((folder / f"day-{n:02d}/pages.jsonl").read_text().splitlines()) for n in range(4)
    ]
    assert sizes == [4, 4, 4, 4]


def test_a_quick_crawl_sees_a_page_that_came_back(uni, data):
    from engine.crawler import versions
    from engine.crawler.pipeline import CrawlConfig, crawl

    uni.pages.clear()
    uni.put("/", "Home", "/a")
    uni.put("/a", "Notice")
    crawl_days(data, uni, 1)
    notice = uni.pages.pop("/a")
    folder = crawl_days(data, uni, 2)
    assert versions.removals(folder)[1] == {f"{uni.url}/a"}

    uni.pages["/a"] = notice
    config = CrawlConfig.from_dict(
        {"site": "uni", "seeds": [f"{uni.url}/"], "sitemap": {"enabled": False},
         "render": {"mode": "never"}, "fetch": {"delay_seconds": 1}}
    )
    crawl(config, out_root=data, run_id="quick", quick=True)
    assert versions.removals(folder) == (set(), set())


def test_an_address_that_never_worked_does_not_keep_a_deleted_page(tmp_path):
    from engine.crawler import versions

    def run(day, rows, skipped):
        folder = tmp_path / f"day-{day}"
        folder.mkdir()
        at = f"2026-01-0{day}T00:00:00+00:00"
        (folder / "manifest.json").write_text(json.dumps({"started_at": at}))
        (folder / "pages.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (folder / "skipped_pages.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in skipped)
        )

    home = {"canonical_url": "http://u.test/", "url": "http://u.test/"}
    page = {"canonical_url": "http://www.u.test/a", "url": "http://u.test/a"}
    skipped = [
        {"url": "http://www.u.test/a", "reason": "fetch_failed", "status": 0},
        {"url": "http://u.test/a", "reason": "http_4xx", "status": 404},
    ]
    run(1, [home, page], [])
    run(2, [home], skipped)
    run(3, [home], skipped)
    assert versions.removals(tmp_path) == (set(), {"http://www.u.test/a"})

    # Once that address has worked, a failure there is only a failure.
    run(4, [home, {**page, "url": "http://www.u.test/a"}], [])
    run(5, [home], skipped)
    run(6, [home], skipped)
    assert versions.removals(tmp_path) == (set(), set())


def test_ask_fetches_an_old_notice_once_and_only_when_it_may(
    indexed, uni, data, monkeypatch, capsys
):
    from engine.knowledge import rag

    # The list names the notice; only the notice says where.
    monkeypatch.setattr(
        rag, "_generate",
        lambda *, context, **_: ("Room 12 [1]." if "room 12" in context else rag.REFUSAL_TEXT, {}),
    )
    uni.put("/notice/7", "Collect the convocation gown from room 12.")
    row = "<table><tr><td>Convocation gown</td><td>2020-03-01</td>"
    row += "<td><a href='/notice/7'>View</a></td></tr></table></body>"
    uni.pages["/notice"] = uni.pages["/notice"].replace("</body>", row)
    sites = ["--sites", str(indexed)]
    for kind in ("full", "index"):
        assert main(["--data-root", str(data), "refresh", "uni", "--kind", kind, *sites]) == 0
    assert "/notice/7" not in uni.asked

    def ask(*more):
        capsys.readouterr()
        command = ["ask", "Where is the convocation gown?", "--index", str(data / "index/uni/live")]
        command += ["--provider", "openai-compatible", "--model", "m", *sites, *more]
        assert main(["--data-root", str(data), *command]) == 0
        return capsys.readouterr().out

    out = ask("--no-fetch")
    assert "Older items that may help" in out and "2020-03-01  Convocation gown" in out
    with Store(data).lock("uni"):
        assert "Older items that may help" in ask()  # busy, so it is left for later
    assert "/notice/7" not in uni.asked

    good = indexed.read_text()
    indexed.write_text(good + "  - nonsense: 1\n")
    assert "Older items that may help" in ask()  # a broken site list stops no answer
    indexed.write_text(good)

    out = ask()
    assert "Room 12 [1]." in out and "(posted 2020-03-01)" in out and "an older item" in out
    assert uni.asked.count("/notice/7") == 1
    assert "Room 12 [1]." in ask() and uni.asked.count("/notice/7") == 1
