"""Keep every university's captured data fresh without anyone starting a crawl.

`configs/sites.yaml` lists the sites. Each gets these kinds of job:

    quick   crawl the pages that change often, and new links on them. Every few hours.
    full    crawl the whole site. Every week or so.
    index   bring the search index in line. After every crawl that worked.

`engine watch` is the worker that starts them when due. Each job runs as its
own process, so one that hangs or crashes takes nothing else down.
"""

from __future__ import annotations

import json
import logging
import re
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from engine.crawler import skips
from engine.crawler.frontier import ScopeRules, canonicalize
from engine.crawler.pipeline import CrawlConfig, SitemapPolicy, crawl, load_config

log = logging.getLogger(__name__)

KINDS = ("quick", "full", "index")
_UNITS = {"m": 60, "h": 3600, "d": 86400}
# Politeness: nobody's notice board needs checking more often than this.
MIN_INTERVAL = 15 * 60
QUICK_MAX_PAGES = 50
# A crawl still running after this long is stuck.
TIME_LIMIT = {"quick": 3600, "full": 24 * 3600, "index": 12 * 3600}
# Longest wait before a failed index update is tried again.
INDEX_RETRY = 6 * 3600
# After a failure: 15 minutes, then 30, 60... up to the normal interval.
FIRST_RETRY = 15 * 60


class Busy(Exception):
    """Another process is already crawling this site."""


# ── the site list ──────────────────────────────────────────────────────────
def seconds(text: str) -> int:
    """Parse "30m", "6h" or "7d"."""

    match = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", str(text))
    if not match:
        raise ValueError(f"{text!r} is not a duration such as 30m, 6h or 7d")
    return int(match[1]) * _UNITS[match[2]]


@dataclass
class Site:
    config: CrawlConfig
    quick_pages: list[str] = field(default_factory=list)
    quick_every: int = 6 * 3600
    full_every: int = 7 * 86400
    enabled: bool = True
    # Content of configs/index.<site>.yaml and extract.<site>.yaml. Without the
    # first, the site is crawled but not indexed.
    index: dict = field(default_factory=dict)
    extract: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.config.site

    def every(self, kind: str) -> int:
        return {"quick": self.quick_every, "full": self.full_every, "index": INDEX_RETRY}[kind]

    def crawl_config(self, kind: str) -> CrawlConfig:
        if kind == "full":
            return self.config
        return replace(
            self.config,
            seeds=self.quick_pages,
            max_depth=1,
            max_pages=min(self.config.max_pages, QUICK_MAX_PAGES),
            sitemap=SitemapPolicy(enabled=False),
        )


_SITE_KEYS = {
    "url", "config", "max_pages", "quick_pages", "quick_every", "full_every", "enabled", "index",
    "extract",
}


def _load_settings(folder: Path, name: str | None) -> dict:
    return yaml.safe_load((folder / name).read_text(encoding="utf-8")) or {} if name else {}


def load_sites(path: str | Path) -> dict[str, Site]:
    """Read the site list, refusing anything that would silently not work."""

    path = Path(path)
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    sites: dict[str, Site] = {}

    for entry in payload.get("sites") or []:
        label = entry.get("url") or entry.get("config") or "an entry"

        if unknown := set(entry) - _SITE_KEYS:
            raise ValueError(f"{label}: unknown setting {', '.join(sorted(unknown))}")
        if bool(entry.get("url")) == bool(entry.get("config")):
            raise ValueError(f"{label}: give either url or config")

        config = (
            CrawlConfig.from_url(entry["url"])
            if entry.get("url")
            else load_config(path.parent / entry["config"])
        )
        if "max_pages" in entry:
            if not isinstance(entry["max_pages"], int) or entry["max_pages"] < 1:
                raise ValueError(f"{label}: max_pages must be a whole number above 0")
            config = replace(config, max_pages=entry["max_pages"])
        site = Site(
            config=config,
            quick_pages=list(entry.get("quick_pages") or []),
            quick_every=seconds(entry.get("quick_every", "6h")),
            full_every=seconds(entry.get("full_every", "7d")),
            enabled=bool(entry.get("enabled", True)),
            index=_load_settings(path.parent, entry.get("index")),
            extract=_load_settings(path.parent, entry.get("extract")),
        )

        if not config.seeds:
            raise ValueError(f"{label}: its config has no seeds")
        if min(site.quick_every, site.full_every) < MIN_INTERVAL:
            raise ValueError(f"{label}: checking more often than every 15m is not allowed")
        if entry.get("index") and site.index.get("site") != site.name:
            raise ValueError(
                f"{label}: {entry['index']} is for site {site.index.get('site')!r}, "
                f"not {site.name!r}"
            )
        if site.name in sites:
            raise ValueError(f"{label}: there is already a site called {site.name}")

        rules = ScopeRules(
            config.allowed_domains, config.include_patterns, config.exclude_patterns
        )
        for page in site.quick_pages:
            if not rules.in_scope(page, 0):
                raise ValueError(f"{label}: quick page {page} is outside the site's crawl rules")

        sites[site.name] = site

    return sites


# ── what has run ───────────────────────────────────────────────────────────
@dataclass
class Job:
    """The latest state of one kind of crawl of one site. Times are Unix seconds."""

    started: float = 0.0
    # When the last crawl that worked was started.
    succeeded: float = 0.0
    # Crawls in a row that did not work.
    failures: int = 0
    error: str = ""
    # It worked, but someone should look.
    warning: str = ""
    # It cannot put itself right, so `engine status` fails until someone acts.
    needs_a_person: bool = False
    run_id: str = ""
    pages: int = 0
    summary: str = ""


class Store:
    """Job state in one SQLite file, shared by the worker and the commands."""

    def __init__(self, data_root: str | Path):
        self.folder = Path(data_root) / "schedule"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / "jobs.db"
        with self._open() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS jobs "
                "(site TEXT, kind TEXT, state TEXT, PRIMARY KEY (site, kind))"
            )

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            yield db

    def get(self, site: str, kind: str) -> Job:
        with self._open() as db:
            row = db.execute(
                "SELECT state FROM jobs WHERE site = ? AND kind = ?", (site, kind)
            ).fetchone()
        return Job(**json.loads(row[0])) if row else Job()

    def put(self, site: str, kind: str, job: Job) -> None:
        with self._open() as db:
            db.execute(
                "INSERT OR REPLACE INTO jobs VALUES (?, ?, ?)",
                (site, kind, json.dumps(vars(job))),
            )

    @contextmanager
    def lock(self, name: str, wait: float = 2.0) -> Iterator[None]:
        """Hold a named lock, or raise Busy.

        Waits a moment, because `busy` takes the lock for an instant to look.

        An open SQLite transaction, because the operating system releases it
        when the process dies, on Windows as well as Linux and macOS.
        """

        with closing(sqlite3.connect(self.folder / f"{name}.lock", timeout=wait)) as db:
            db.isolation_level = None
            try:
                db.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                raise Busy(name) from exc
            yield

    def busy(self, name: str) -> bool:
        try:
            with self.lock(name, wait=0):
                return False
        except Busy:
            return True


# ── when to run ────────────────────────────────────────────────────────────
def due_at(site: Site, kind: str, store: Store) -> float | None:
    """When this kind of job should next start, or None if there is nothing to do."""

    full = store.get(site.name, "full")

    if kind == "index":
        crawled = max(full.succeeded, store.get(site.name, "quick").succeeded)
        job = store.get(site.name, "index")
        if not site.index or not crawled:
            return None
        if job.failures:
            return job.started + min(INDEX_RETRY, FIRST_RETRY * 2 ** (job.failures - 1))
        return crawled if crawled > job.succeeded else None

    if kind == "quick":
        # Without a full crawl to compare with, every link would look new.
        if not site.quick_pages or not full.succeeded:
            return None

    job = store.get(site.name, kind)

    if job.failures:
        return job.started + min(site.every(kind), FIRST_RETRY * 2 ** (job.failures - 1))

    # A full crawl covers the quick pages too.
    last = max(job.succeeded, full.succeeded)
    return last + site.every(kind) if last else 0.0


def next_kind(site: Site, store: Store, now: float) -> str | None:
    """The job to start now. What was crawled is indexed before more is crawled."""

    for kind in ("index", "full", "quick"):
        due = due_at(site, kind, store)
        if due is not None and due <= now:
            return kind
    return None


# ── one crawl ──────────────────────────────────────────────────────────────
def _judge(run_dir: Path, site: Site, kind: str, previous_pages: int) -> tuple[str, str, dict]:
    """Return (error, warning, manifest) for a finished run.

    The crawler reports problems rather than raising them, so a run that got
    nothing at all still ends normally.
    """

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    pages = manifest["pages_written"]

    for problem in manifest["errors"]:
        if problem.get("stage") == "crawl":
            return f"crawl stopped: {problem['error'][:300]}", "", manifest

    if not pages:
        reasons = manifest["pages_skipped_by_reason"]
        return f"no page could be captured: {reasons}", "", manifest

    if kind == "full":
        skipped = manifest["pages_skipped_by_reason"]
        notes = []
        if previous_pages and pages < previous_pages / 2:
            notes.append(f"only {pages} pages, last time {previous_pages}")
        failed = skipped.get(skips.FETCH_FAILED, 0)
        if failed > max(5, 0.1 * (pages + failed)):
            notes.append(f"{failed} pages did not load")
        if left := skipped.get(skips.MAX_PAGES, 0):
            notes.append(
                f"{left} addresses were left out by the limit of {site.config.max_pages} pages; "
                "raise max_pages for this site"
            )
        return "", "; ".join(notes), manifest

    wanted = {canonicalize(page) for page in site.quick_pages}
    missing = []
    for line in (run_dir / "skipped_pages.jsonl").read_text(encoding="utf-8").split("\n"):
        if not line:
            continue
        skip = json.loads(line)
        if skip["url"] in wanted and skip["reason"] != skips.DUPLICATE:
            missing.append(f"{skip['url']} ({skip['reason']})")
    return "", f"not captured: {', '.join(missing)}" if missing else "", manifest


def _crawl(site: Site, kind: str, data_root: str | Path, job: Job) -> None:
    run_dir = crawl(site.crawl_config(kind), out_root=data_root, quick=kind == "quick")
    job.error, job.warning, manifest = _judge(run_dir, site, kind, job.pages)
    job.run_id = manifest["run_id"]
    changes = manifest["changes"]
    job.summary = ", ".join(
        f"{changes[what][status]} {status} {what}"
        for what in ("pages", "files")
        for status in ("new", "changed")
    )
    if not job.error:
        job.pages = manifest["pages_written"]


def _index(
    site: Site, data_root: str | Path, job: Job, rebuild: bool, allow_removals: bool
) -> None:
    # Imported here: a machine that only crawls needs none of it.
    from engine.knowledge.documents import ExtractConfig
    from engine.knowledge.updater import update_index

    if not site.index:
        raise ValueError(f"{site.name} has no `index:` in the site list")

    config = site.config
    rules = ScopeRules(config.allowed_domains, config.include_patterns, config.exclude_patterns)
    update = update_index(
        site.index,
        ExtractConfig.from_dict(site.extract),
        data_root,
        # A section excluded from the crawl leaves the index too.
        in_scope=lambda url: rules.in_scope(url, 0),
        rebuild=rebuild,
        allow_removals=allow_removals,
    )
    job.error, job.warning = "", update.warning
    job.needs_a_person = bool(update.held or update.unchecked)
    job.run_id, job.pages, job.summary = update.generation, update.documents, update.summary


def fetch_past(site: Site, wanted: dict[str, str], data_root: str | Path) -> bool:
    """Capture older items that crawls left out, and index them. True if any came.

    `wanted` maps each address to the page that links to it. They go through the
    same reading and the same checks for private text as everything else.
    """

    try:
        with Store(data_root).lock(site.name):
            run_dir = crawl(site.config, out_root=data_root, only=wanted)
        # Even if nothing came, so that the list says when to ask again.
        job = run(site, "index", data_root)
    except Busy:
        log.warning("%s has a job running, so nothing older was fetched", site.name)
        return False
    except Exception as exc:
        log.warning("%s: could not fetch %s: %s", site.name, ", ".join(wanted), exc)
        return False
    return not job.error and (run_dir / "pages.jsonl").stat().st_size > 0


def run(
    site: Site,
    kind: str,
    data_root: str | Path,
    rebuild: bool = False,
    allow_removals: bool = False,
) -> Job:
    """Do one job now and record how it went. Raises Busy if the site has one running."""

    store = Store(data_root)

    with store.lock(site.name):
        job = store.get(site.name, kind)
        # Counted as failed until it is known to have worked, so that a job that
        # takes the whole process down is not simply started again.
        job.started = time.time()
        job.failures += 1
        job.error, job.warning, job.needs_a_person = "did not finish", "", False
        store.put(site.name, kind, job)

        try:
            if kind == "index":
                _index(site, data_root, job, rebuild, allow_removals)
            else:
                _crawl(site, kind, data_root, job)
        except Exception as exc:
            log.exception("%s: %s failed", site.name, kind)
            job.error = repr(exc)[:300]

        if not job.error:
            job.failures = 0
            job.succeeded = job.started

        store.put(site.name, kind, job)
        return job


# ── the worker ─────────────────────────────────────────────────────────────
@dataclass
class _Running:
    process: subprocess.Popen
    kind: str
    started: float


def _start(site: str, kind: str, sites_file: Path, data_root: Path, folder: Path) -> _Running:
    command = [
        sys.executable, "-m", "engine.cli.main", "--data-root", str(data_root),
        "refresh", site, "--sites", str(sites_file), "--kind", kind,
    ]
    log_path = folder / f"{site}-{kind}.log"  # The latest crawl's only.
    with log_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT)
    log.info("%s: %s started, log in %s", site, kind, log_path)
    return _Running(process, kind, time.time())


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _interrupted(store: Store, site: str, kind: str) -> None:
    """Undo the failure recorded for a crawl we stopped ourselves, so it resumes soon."""

    job = store.get(site, kind)
    if job.error == "did not finish":
        job.failures -= 1
        job.error = ""
        store.put(site, kind, job)


def watch(
    sites_file: str | Path,
    data_root: str | Path = "data",
    parallel: int = 2,
    once: bool = False,
    poll_seconds: float = 5.0,
) -> None:
    """Start crawls as they fall due, until stopped. With `once`, until none is due."""

    sites_file, data_root = Path(sites_file), Path(data_root)
    store = Store(data_root)
    sites = load_sites(sites_file)
    running: dict[str, _Running] = {}
    complaint = ""

    def on_terminate(*_args) -> None:
        raise KeyboardInterrupt

    previous_handler = signal.signal(signal.SIGTERM, on_terminate)

    with store.lock("_worker"):
        log.info("Watching %d site(s)", sum(site.enabled for site in sites.values()))
        try:
            while True:
                # Picked up while running, so adding a university needs no restart.
                try:
                    sites, complaint = load_sites(sites_file), ""
                except Exception as exc:
                    if str(exc) != complaint:
                        complaint = str(exc)
                        log.error("Keeping the previous site list: %s", exc)

                for name, crawl_ in list(running.items()):
                    if crawl_.process.poll() is None:
                        if time.time() - crawl_.started < TIME_LIMIT[crawl_.kind]:
                            continue
                        _stop(crawl_.process)
                        job = store.get(name, crawl_.kind)
                        job.error = "took too long and was stopped"
                        if job.started < crawl_.started:
                            # Stopped before it could record that it had begun.
                            job.started = crawl_.started
                            job.failures += 1
                        store.put(name, crawl_.kind, job)
                    del running[name]
                    job = store.get(name, crawl_.kind)
                    if job.started < crawl_.started and not store.busy(name):
                        # It died before it could record anything. Without this
                        # it would be started again at once, for ever.
                        job.started = crawl_.started
                        job.failures += 1
                        job.error = f"could not start, see {name}-{crawl_.kind}.log"
                        store.put(name, crawl_.kind, job)
                    if job.error:
                        log.error("%s: %s failed: %s", name, crawl_.kind, job.error)
                    else:
                        log.info("%s: %s done: %s", name, crawl_.kind, job.summary)
                    if job.warning:
                        log.warning("%s: %s", name, job.warning)

                waiting = [
                    (site, kind)
                    for site in sites.values()
                    if site.enabled
                    and site.name not in running
                    and (kind := next_kind(site, store, time.time()))
                    and not store.busy(site.name)
                ]
                # Whoever has waited longest first.
                waiting.sort(key=lambda item: due_at(*item, store) or 0.0)

                for site, kind in waiting[: max(0, max(1, parallel) - len(running))]:
                    running[site.name] = _start(
                        site.name, kind, sites_file, data_root, store.folder
                    )

                if once and not running:
                    return
                time.sleep(poll_seconds)

        except KeyboardInterrupt:
            log.info("Stopping")

        finally:
            for name, crawl_ in running.items():
                _stop(crawl_.process)
                _interrupted(store, name, crawl_.kind)
            signal.signal(signal.SIGTERM, previous_handler)


# ── status ─────────────────────────────────────────────────────────────────
def _when(moment: float) -> str:
    return time.strftime("%d %b %H:%M", time.localtime(moment)) if moment else "never"


def status(sites: dict[str, Site], data_root: str | Path) -> tuple[str, bool]:
    """Return a readable report and whether every enabled site is healthy.

    Not healthy: a job failed, one needs a person, or one is late. Without a
    worker a job is late as soon as it is due, because nothing will start it.
    """

    store = Store(data_root)
    working = store.busy("_worker")
    lines = ["worker is running" if working else "worker is NOT running"]
    healthy = True

    for site in sites.values():
        if not site.enabled:
            lines.append(f"\n{site.name}: off")
            continue

        lines.append(f"\n{site.name}{': busy now' if store.busy(site.name) else ''}")

        for kind in ("full", "quick", "index"):
            if (kind == "quick" and not site.quick_pages) or (kind == "index" and not site.index):
                continue
            job, due = store.get(site.name, kind), due_at(site, kind, store)
            if due is None:
                next_ = "after the next crawl" if kind == "index" else "after the first full crawl"
            else:
                next_ = "now" if due <= time.time() else _when(due)
            lines.append(f"  {kind:<6} last success {_when(job.succeeded)}, next {next_}")
            # A new site has never run (due since 0), which is not late for a worker.
            grace = site.every(kind) + TIME_LIMIT[kind] if working else 0
            if due is not None and (due or not working) and due + grace <= time.time():
                if not store.busy(site.name):
                    healthy = False
                    lines.append("         LATE")
            if job.needs_a_person:
                healthy = False
            if job.summary and not job.error:
                lines.append(f"         {job.summary}")
            if job.warning:
                lines.append(f"         WARNING {job.warning}")
            if job.error and not store.busy(site.name):
                healthy = False
                lines.append(f"         FAILED {job.failures} time(s): {job.error}")

    return "\n".join(lines), healthy
