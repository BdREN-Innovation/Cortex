"""Versions across several crawls of a site that changes in between."""

from __future__ import annotations

import asyncio
import json

import pytest

from engine.cli.main import main
from engine.contracts.documents import RawAsset, RawPage
from engine.crawler import pipeline, skips, versions
from engine.crawler.pipeline import CrawlConfig, crawl_async
from engine.crawler.skips import Skip

HOME = "https://site.test/"
NOTICE = "https://site.test/notice"
FORM = "https://site.test/form.pdf"


def _page(text: str, token: str = "") -> str:
    return f"""<html><head><title>T</title><meta name="csrf" content="{token}"></head>
      <body class="c{token}"><p>{text}</p><a href="/notice">n</a><a href="/form.pdf">f</a>
      <script>var t = "{token}"</script></body></html>"""


class Site:
    """Stands in for the Fetcher. An address that is missing answers 404."""

    def __init__(self, pages: dict[str, str], form: bytes = b"form one"):
        self.pages, self.form = pages, form

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None

    async def fetch_many(self, urls):
        return [
            RawPage(url=url, status=200, html=self.pages[url])
            if url in self.pages
            else Skip(url=url, reason=skips.HTTP_4XX, status=404)
            for url in urls
        ]

    async def fetch_asset(self, url):
        return RawAsset(url=url, status=200, content=self.form, content_type="application/pdf")


@pytest.fixture
def crawl(tmp_path, monkeypatch):
    def run(run_id: str, site: Site) -> dict[str, dict]:
        monkeypatch.setattr(pipeline, "Fetcher", lambda policy: site)
        config = CrawlConfig.from_dict(
            {"site": "site", "seeds": [HOME], "sitemap": {"enabled": False}}
        )
        run_dir = asyncio.run(crawl_async(config, out_root=tmp_path, run_id=run_id))
        rows = [json.loads(x) for x in (run_dir / "pages.jsonl").read_text("utf-8").splitlines()]
        return {row["canonical_url"]: {**row["meta"], "at": row["fetched_at"]} for row in rows}

    return run


def test_a_version_goes_up_only_when_the_content_changes(crawl, tmp_path):
    first = crawl("run-1", Site({HOME: _page("Hello", "a"), NOTICE: _page("Exam on Monday", "a")}))
    same = crawl("run-2", Site({HOME: _page("Hello", "b"), NOTICE: _page("Exam on Monday", "b")}))
    moved = crawl(
        "run-3", Site({HOME: _page("Hello", "c"), NOTICE: _page("Exam on Friday", "c")}, b"form 2")
    )

    assert [first[NOTICE][k] for k in ("version", "change_status")] == [1, "new"]

    # New tokens and class names, same content.
    assert [same[NOTICE][k] for k in ("version", "change_status")] == [1, "unchanged"]
    assert same[NOTICE]["run_id"] == "run-2"
    assert same[NOTICE]["version_run_id"] == "run-1"
    assert same[NOTICE]["version_date"] == first[NOTICE]["at"]

    assert [moved[NOTICE][k] for k in ("version", "change_status")] == [2, "changed"]
    assert moved[NOTICE]["version_date"] == moved[NOTICE]["at"]
    assert moved[NOTICE]["previous_run_id"] == "run-2"
    assert moved[HOME]["version"] == 1

    # Files are versioned by their bytes.
    assert [run[FORM]["version"] for run in (first, same, moved)] == [1, 1, 2]

    changes = json.loads((tmp_path / "sites/site/run-3/manifest.json").read_text())["changes"]
    assert changes == {
        "pages": {"new": 0, "changed": 1, "unchanged": 1},
        "files": {"new": 0, "changed": 1, "unchanged": 0},
    }


def test_a_page_missing_from_one_run_is_not_new_when_it_returns(crawl):
    both = {HOME: _page("Hello"), NOTICE: _page("Exam on Monday")}
    crawl("run-1", Site(both))
    assert NOTICE not in crawl("run-2", Site({HOME: _page("Hello")}))
    assert crawl("run-3", Site(both))[NOTICE]["change_status"] == "unchanged"


def test_history_leads_back_to_the_saved_copy(crawl, tmp_path, capsys):
    for number, text in enumerate(["Exam on Monday", "Exam on Monday", "Exam on Friday"], 1):
        crawl(f"run-{number}", Site({HOME: _page("Hello"), NOTICE: _page(text)}))

    old, new = versions.history(tmp_path / "sites/site", NOTICE)

    assert (old.number, old.first_run_id, old.last_run_id) == (1, "run-1", "run-2")
    assert (new.number, new.first_run_id, new.last_run_id) == (2, "run-3", "run-3")
    saved = tmp_path / "sites/site" / old.last_run_id / old.content_path
    assert "Exam on Monday" in saved.read_text("utf-8")

    assert main(["--data-root", str(tmp_path), "history", NOTICE]) == 0
    assert str(saved) in capsys.readouterr().out
    assert main(["--data-root", str(tmp_path), "history", "https://site.test/none"]) == 1


def test_runs_from_before_versions_still_count(crawl, tmp_path):
    crawl("run-1", Site({HOME: _page("Hello"), NOTICE: _page("Exam on Monday")}))
    path = tmp_path / "sites/site/run-1/pages.jsonl"
    rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    for row in rows:
        row["meta"] = {"content_sha256": "of the raw html"}
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    second = crawl("run-2", Site({HOME: _page("Hello"), NOTICE: _page("Exam on Friday")}))

    assert second[HOME]["change_status"] == "unchanged"
    assert second[FORM]["change_status"] == "unchanged"
    assert [second[NOTICE][k] for k in ("version", "previous_run_id")] == [2, "run-1"]


def test_numbers_survive_deleting_old_runs(crawl, tmp_path):
    for number, text in enumerate(["one", "two", "three"], 1):
        crawl(f"run-{number}", Site({HOME: _page(text)}))
    for name in ("run-1", "run-2"):
        (tmp_path / "sites/site" / name / "pages.jsonl").unlink()

    assert crawl("run-4", Site({HOME: _page("four")}))[HOME]["version"] == 4


def test_a_run_cut_off_while_saving_is_ignored(crawl, tmp_path):
    crawl("run-1", Site({HOME: _page("Hello")}))
    crawl("run-2", Site({HOME: _page("Hello"), NOTICE: _page("Exam on Monday")}))
    site_dir = tmp_path / "sites/site"
    (site_dir / "run-2/manifest.json").unlink()

    assert NOTICE not in versions.latest(site_dir)
    assert crawl("run-3", Site({HOME: _page("Hello"), NOTICE: _page("Exam on Monday")}))[NOTICE][
        "change_status"
    ] == "new"
