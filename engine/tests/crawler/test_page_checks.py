"""The rules that need no browser: page checks, link discovery, sitemaps, defaults."""

from __future__ import annotations

import asyncio
import gzip

import pytest

from engine.contracts.documents import RawPage
from engine.crawler import pipeline, sitemap, skips
from engine.crawler.discover import discover
from engine.crawler.frontier import ScopeRules, canonicalize
from engine.crawler.page_checks import browser_reason, gained_content, page_problem
from engine.crawler.pipeline import CrawlConfig, _page_address, crawl_async, site_name
from engine.crawler.render import RenderPolicy

PROSE = "<p>The department offers four undergraduate programs and two others.</p>"


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (PROSE, ""),
        (f'<div id="__next">{PROSE}</div>', "client_framework"),
        (f"<app-root></app-root>{PROSE}", "client_framework"),
        ("<body><script>var a = 'a long script is not text at all'</script></body>", "thin_html"),
        (f"{PROSE}<table><tbody></tbody></table>", "empty_table"),
    ],
)
def test_which_pages_need_a_browser(html, reason):
    assert browser_reason(html, 40) == reason


def test_site_selectors_send_only_matching_pages_to_the_browser():
    assert browser_reason(PROSE, 40, buttons=["#more", ""]) == ""
    assert browser_reason(f'{PROSE}<a id="more">x</a>', 40, buttons=["#more"]) == "has_button"
    assert browser_reason(PROSE, 40, wait_for=".rows") == "wait_for_missing"


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (PROSE, ""),
        (f"<title>404 - Page not found</title>{PROSE}", skips.SOFT_404),
        (f"<h1>Page could not be found</h1>{PROSE}", skips.SOFT_404),
        # Next.js ships its error text inside a script on every good page.
        (f"{PROSE}<script>'This page could not be found'</script>", ""),
        # A long article that mentions 404 in a heading is an article.
        (f"<h2>404 errors explained</h2>{PROSE * 60}", ""),
        (f"<title>Room 404</title>{PROSE}", ""),
        ("<title>Just a moment...</title><p>Checking</p>", skips.BLOCKED),
        ("<div id='root'></div>", skips.EMPTY_RENDER),
        # A splash page is thin but leads somewhere.
        ("<a href='/home'>Enter</a>", ""),
        (f"<nav>{PROSE}<a href='/'>Home</a></nav><main></main>", skips.EMPTY_RENDER),
        (f"<nav>{PROSE}</nav><main><img src='campus.jpg'></main>", ""),
    ],
)
def test_which_pages_are_not_kept(html, reason):
    assert page_problem(html, 40)[0] == reason


def test_a_site_can_name_its_own_not_found_text():
    assert page_problem(PROSE, 40, ["FOUR UNDERGRADUATE"])[0] == skips.SOFT_404


def test_small_differences_are_not_missing_content():
    assert not gained_content(PROSE * 10, PROSE * 11)
    assert gained_content(PROSE, PROSE * 6)


def test_links_written_as_scripts_and_base_href_are_followed():
    html = """<base href="/app/"><a href="people">P</a><tr data-href="/dept/cse"></tr>
      <b onclick="window.location.href = '/fees'">F</b>
      <a href="javascript:window.open('/map')">M</a>
      <a href="javascript:void(0)">x</a>"""
    assert discover(html, "https://x.test/a/b").links == [
        "https://x.test/app/people",
        "https://x.test/dept/cse",
        "https://x.test/fees",
        "https://x.test/map",
    ]


def test_only_route_fragments_are_kept():
    assert canonicalize("https://x.test/#/people") == "https://x.test/#/people"
    assert canonicalize("https://x.test/#!/people") == "https://x.test/#!/people"
    assert canonicalize("https://x.test/a#section") == "https://x.test/a"
    assert canonicalize("https://x.test/#/") == "https://x.test/"


def test_sitemaps_are_read_plain_compressed_and_as_an_index():
    body = b"""<urlset><url><loc> https://x.test/a?b=1&amp;c=2 </loc>
      <image:image><image:loc>https://x.test/a.jpg</image:loc></image:image></url></urlset>"""
    assert sitemap.parse(body) == (False, ["https://x.test/a?b=1&c=2"])
    assert sitemap.parse(gzip.compress(body)) == sitemap.parse(body)
    index = b"<sitemapindex><sitemap><loc>https://x.test/s.xml</loc></sitemap></sitemapindex>"
    assert sitemap.parse(index) == (True, ["https://x.test/s.xml"])


def test_a_template_canonical_tag_does_not_merge_every_page():
    rules = ScopeRules(allowed_domains=["x.test"])
    page = "https://x.test/faculty"
    assert _page_address("https://x.test/", page, rules) == page
    assert _page_address("http://localhost:3000/faculty", page, rules) == page
    assert _page_address("https://x.test/people", page, rules) == "https://x.test/people"
    assert _page_address("https://x.test/", "https://x.test/index.html", rules) == "https://x.test/"


def test_page_two_of_a_list_is_not_a_copy_of_page_one():
    rules = ScopeRules(allowed_domains=["x.test"])
    people = "https://x.test/people"
    assert _page_address(people, f"{people}?page=2", rules) == f"{people}?page=2"
    assert _page_address(people, f"{people}/page/2", rules) == f"{people}/page/2"
    assert _page_address(people, f"{people}?page=1", rules) == people
    assert _page_address(people, f"{people}?tab=staff", rules) == people


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://www.cuet.ac.bd/", "cuet"),
        ("https://daffodilvarsity.edu.bd", "daffodilvarsity"),
        ("https://library.stanford.edu/x", "stanford"),
        ("http://127.0.0.1:8765/", "127-0-0-1"),
    ],
)
def test_sites_are_named_after_their_domain(url, name):
    assert site_name(url) == name


def test_a_crawl_from_a_url_stays_on_that_site():
    config = CrawlConfig.from_url("www.cuet.ac.bd")
    rules = ScopeRules(config.allowed_domains, [], config.exclude_patterns, config.max_depth)

    assert config.seeds == ["https://www.cuet.ac.bd"]
    assert rules.in_scope("https://cuet.ac.bd/notices", 1)
    assert rules.in_scope("https://library.cuet.ac.bd/", 1)
    assert not rules.in_scope("https://facebook.com/cuet", 1)
    assert not rules.in_scope("https://payment.cuet.ac.bd/", 1)
    assert not rules.in_scope("https://cuet.ac.bd/login?next=/", 1)

    with pytest.raises(ValueError):
        CrawlConfig.from_url("ftp://cuet.ac.bd")


def test_no_allowed_domains_means_the_seeds_own_domain():
    assert CrawlConfig(site="x", seeds=["https://www.x.test/a"]).allowed_domains == ["x.test"]


def test_a_misspelt_render_setting_is_an_error():
    with pytest.raises(TypeError):
        CrawlConfig.from_dict({"site": "x", "render": {"wait_fro": ".rows"}})
    with pytest.raises(ValueError):
        RenderPolicy(mode="sometimes")


def test_a_redirect_off_the_site_is_not_captured(tmp_path, monkeypatch):
    class Redirecting:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def fetch_many(self, urls):
            return [RawPage(url="https://elsewhere.test/", status=200, html=PROSE) for _ in urls]

    monkeypatch.setattr(pipeline, "Fetcher", lambda policy: Redirecting())
    config = CrawlConfig.from_dict(
        {"site": "x", "seeds": ["https://x.test/"], "sitemap": {"enabled": False}}
    )
    run_dir = asyncio.run(crawl_async(config, out_root=tmp_path, run_id="r"))

    assert (run_dir / "pages.jsonl").read_text() == ""
    assert skips.OFF_SCOPE in (run_dir / "skipped_pages.jsonl").read_text()
