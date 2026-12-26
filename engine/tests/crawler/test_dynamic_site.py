"""A whole crawl of a JavaScript site, in a real browser, from nothing but its URL.

Skipped where Chromium is not installed (`uv run playwright install chromium`).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from playwright.sync_api import sync_playwright

from engine.crawler import skips
from engine.crawler.fetcher import Fetcher
from engine.crawler.page_checks import visible_text
from engine.crawler.pipeline import CrawlConfig, crawl
from engine.crawler.versions import fingerprint

from . import dynamic_site


def _chromium_missing() -> bool:
    try:
        with sync_playwright() as playwright:
            playwright.chromium.launch().close()
    except Exception:
        return True
    return False


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    if _chromium_missing():
        pytest.skip("Chromium is not installed")

    with dynamic_site.running() as (origin, requested):
        config = CrawlConfig.from_url(origin)
        config.fetch.delay_seconds = 1.0
        config.fetch.render.settle_seconds = 3.0
        config.fetch.render.next_page = "button.next"
        config.fetch.render.next_page_container = "#rows"
        run_dir = crawl(config, out_root=tmp_path_factory.mktemp("data"))

        async def home_twice() -> list[str]:
            async with Fetcher(config.fetch) as fetcher:
                return [(await fetcher.fetch(f"{origin}/")).html for _ in range(2)]

        home = asyncio.run(home_twice())

    def rows(name):
        return [json.loads(line) for line in (run_dir / name).read_text("utf-8").splitlines()]

    pages = {row["canonical_url"].removeprefix(origin): row for row in rows("pages.jsonl")}
    return {
        "home_twice": home,
        "pages": pages,
        "text": {
            path: visible_text((run_dir / row["content_path"]).read_text("utf-8"))
            for path, row in pages.items()
            if row["content_path"].startswith("raw/")
        },
        "skipped": {
            row["url"].removeprefix(origin): row["reason"] for row in rows("skipped_pages.jsonl")
        },
        "manifest": json.loads((run_dir / "manifest.json").read_text("utf-8")),
        "requested": requested,
    }


def test_content_loaded_by_scripts_is_captured(run):
    assert "founded in 1968" in run["text"]["/"]
    assert "Dr. Rahman heads CSE" in run["text"]["/faculty"]


def test_counters_are_read_at_their_final_number(run):
    assert "2500 students" in run["text"]["/"]


def test_a_ticking_clock_does_not_make_a_new_version(run):
    first, second = run["home_twice"]
    assert visible_text(first) != visible_text(second)
    assert fingerprint(first) == fingerprint(second)


def test_load_more_is_pressed_until_everything_is_there(run):
    assert all(f"Notice number {n}" in run["text"]["/notices"] for n in range(1, 7))
    # Files that only appear after pressing the button are downloaded too.
    assert "/files/notice-6.pdf" in run["pages"]


def test_every_tab_is_kept_once(run):
    text = run["text"]["/programs"]
    assert text.count("BSc takes four years.") == 1
    assert text.count("MSc takes eighteen months.") == 1


def test_pages_that_replace_each_other_are_all_kept(run):
    assert all(f"Result sheet number {n}" in run["text"]["/results"] for n in (1, 2, 3))


def test_a_hash_route_is_a_page_of_its_own(run):
    assert "robotics club" in run["text"]["/#/clubs"]


def test_failed_pages_are_skipped_with_the_reason(run):
    assert run["skipped"]["/missing"] == skips.SOFT_404
    assert run["skipped"]["/stuck"] == skips.EMPTY_RENDER
    assert "/missing" not in run["pages"] and "/stuck" not in run["pages"]


def test_script_links_and_sitemap_pages_are_found(run):
    assert "Campus is an ordinary page" in run["text"]["/onclick.html"]
    assert "Unlinked is an ordinary page" in run["text"]["/unlinked.html"]


def test_a_probe_catches_content_that_plain_http_misses(run):
    assert "Program 8 costs 8000 taka" in run["text"]["/ajax.html"]


def test_robots_txt_applies_to_sitemap_pages(run):
    assert run["skipped"]["/private/page"] == skips.ROBOTS
    assert "/private/page" not in run["requested"]


def test_nothing_went_wrong_unnoticed(run):
    assert run["manifest"]["errors"] == []
    assert run["manifest"]["sitemap_urls_found"] == 3
