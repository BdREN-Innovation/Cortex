"""Scheduled crawls: what is due when, what a quick crawl visits, and the worker."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from engine import scheduler
from engine.cli.main import main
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


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ("url: https://a.test/\n    quick_evry: 1h", "unknown setting quick_evry"),
        ("url: https://a.test/\n    quick_every: 1m", "more often than"),
        ("url: https://a.test/\n    quick_every: daily", "not a duration"),
        ("url: https://a.test/\n    quick_pages: [https://b.test/]", "outside the site's"),
        ("quick_every: 1h", "either url or config"),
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
    assert "full crawl done" in engine("refresh", "uni")[1]
    assert "quick crawl done" in engine("refresh", "uni")[1]
    assert engine("status")[0] == 0

    uni.down = True
    assert engine("refresh", "uni")[0] == 1
    code, report = engine("status")
    assert code == 1 and "FAILED 1 time(s)" in report
