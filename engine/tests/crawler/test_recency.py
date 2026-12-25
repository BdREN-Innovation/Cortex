"""Notices, news and events have an age limit. Everything else does not."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from bs4 import BeautifulSoup

from engine.contracts.documents import RawAsset, RawPage
from engine.crawler import pipeline, sitemap, skips, versions
from engine.crawler.fetcher import FetchPolicy
from engine.crawler.pipeline import AssetPolicy, CrawlConfig, SitemapPolicy, crawl_async
from engine.crawler.recency import (
    AgeLimit, RecentPolicy, Sections, address_date, dates_in, link_dates, page_date,
)
from engine.crawler.skips import Skip

TODAY = date(2026, 12, 25)
HOST = "https://site.test"


# ── dates ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "text",
    [
        "2026-12-05", "05/12/2026", "5.12.2026", "5 December 2026", "December 5, 2026",
        "05 Dec, 26", "5-Dec-26", "5th Dec 2026", "Dec 05, 2026",
        "০৫ ডিসেম্বর, ২০২৬", "০৫-১২-২০২৬",
    ],
)
def test_dates_as_these_sites_write_them(text):
    found = dates_in(f"Posted {text} by admin")
    assert found == [date(2026, 12, 5)]


def test_an_american_date_is_read_and_a_doubtful_one_is_the_later():
    assert dates_in("12/17/2026") == [date(2026, 12, 17)]
    assert dates_in("03/11/2026") == [date(2026, 11, 3)]


@pytest.mark.parametrize(
    "text", ["Fall 2026", "2026-2027", "+880-31-714946", "99/99/2026", "May 12"]
)
def test_what_is_not_a_full_date(text):
    assert dates_in(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "24 Dec, 10:30 AM", "24 December, 10 AM", "২৪ ডিসেম্বর, ১০:৩০", "24 Dec 18-20",
        "24 Dec, 18.30",
    ],
)
def test_a_time_is_not_a_year(text):
    assert dates_in(text) == []


def test_a_range_of_days_ends_with_its_last():
    for text in ("10 Jan - 12 Jan 2027", "Jan 10 - Jan 12, 2027", "10-12 January 2027"):
        assert dates_in(text) == [date(2027, 1, 12)], text


def test_lists_of_notices_by_their_name():
    names = "notices noticeboard academic-notices exam-notice office-orders latest-news"
    for name in [*names.split(), "student/notices"]:
        assert Sections().covers(f"{HOST}/{name}"), name


def test_dates_in_an_address():
    assert address_date(f"{HOST}/uploads/2026/11/a.pdf", TODAY) == date(2026, 11, 30)
    assert address_date(f"{HOST}/2026/11/03/slug/", TODAY) == date(2026, 11, 3)
    assert address_date(f"{HOST}/notice/1788451260.pdf", TODAY) == date(2026, 9, 3)
    assert address_date(f"{HOST}/Notices/68903043ae3c7.pdf", TODAY) == date(2025, 8, 4)
    for name in ("8801712345678.pdf", "92f52b0a8f332166f43f85e417dd749e.pdf", "1234567890.pdf"):
        found = address_date(f"{HOST}/notice/{name}", TODAY)
        assert found is None or found.year == 2009  # 1234567890 is a real moment


def _dates(html):
    found = link_dates(BeautifulSoup(html, "html.parser"), HOST + "/notices")
    return {url.removeprefix(HOST): day.isoformat() for url, day in found.items()}


def test_the_date_beside_a_link_wherever_the_layout_puts_it():
    table = "<table><tr><td>1</td><td>Leave order</td><td>2026-12-21</td>"
    table += "<td><a href='/a.pdf'>View</a> <a href='/a.pdf'>Get</a></td></tr></table>"
    cards = "<div><div><span>November 11, 2026</span><div><a href='/n/1'>Postponed</a></div></div>"
    cards += "<div><span>December 23, 2026</span><div><a href='/n/2'>Holiday</a></div></div></div>"
    flat = "".join(
        f"<a href='/g/{n}'>Title {n}</a><small>GUB</small><small>Date: {n}-Dec-26</small>"
        for n in (23, 22, 4)
    )
    assert _dates(table) == {"/a.pdf": "2026-12-21"}
    assert _dates(cards) == {"/n/1": "2026-11-11", "/n/2": "2026-12-23"}
    assert _dates(f"<div>{flat}</div>") == {
        "/g/23": "2026-12-23", "/g/22": "2026-12-22", "/g/4": "2026-12-04"
    }


@pytest.mark.parametrize(
    "box",
    [
        "<div><span>15</span><span>Mar</span><span>2023</span></div>",
        "<div><b>15</b><i>Mar 2023</i></div>", "<p>15<sup>th</sup> March 2023</p>",
    ],
)
def test_a_date_in_a_box_of_pieces(box):
    cards = [f"<li>{box}<a href='/n/{n}'>Seminar on 3 rivers</a></li>" for n in (1, 2)]
    assert _dates(f"<ul>{''.join(cards)}</ul>") == {"/n/1": "2023-03-15", "/n/2": "2023-03-15"}


def test_a_date_in_a_title_does_not_say_when_it_was_posted():
    assert _dates("<li><a href='/n/1'>Result of the exam of 15 March 2026</a></li>") == {}
    # But an event is news until it is over.
    row = "<li>2026-10-01 <a href='/n/1'>Convocation on 23 January 2027</a></li>"
    assert _dates(row) == {"/n/1": "2027-01-23"}


def test_the_date_a_page_gives_itself():
    def read(html):
        return page_date(BeautifulSoup(html, "html.parser"))

    day = date(2026, 12, 5)
    for kind, expected in (("NewsArticle", day), ("WebPage", None)):
        ld = f'{{"@graph":[{{"@type":"{kind}","datePublished":"2026-12-05T10:00"}}]}}'
        assert read(f'<script type="application/ld+json">{ld}</script>') == expected
    assert read("<p>Publish Date : <b>December 5, 2026</b></p>") == day
    assert read('<meta property="article:published_time" content="2026-12-05">') == day
    assert read("<p>Published: 5 Dec 2026</p><p>Published: 4 Dec 2026</p>") is None  # a list
    assert read("<p>Admission test on 23 January 2027</p>") is None
    assert read('<meta property="article:modified_time" content="2026-12-05">') is None


# ── what has an age ────────────────────────────────────────────────────────
def test_which_addresses_are_dated_items():
    sections = Sections()
    items = (
        "/news/225", "/event-details/138", "/notice/final-exam-schedule/", "/2024/05/some-post/",
        "/notice/details/notice-regarding-christmas-day", "/notice-details?id=12",
        "/noticeboard/12", "/news_details.php?nid=5", "/notice_view.php?notice=5",
    )
    others = (
        "/", "/notices", "/notices/all-notice", "/news-events", "/notice/page/3", "/notices?page=2",
        "/notice/category/exam", "/admission/fees", "/eventually/this", "/about/history",
        "/how-to-read-a-notice", "/notices?type=exam", "/notices?cat_id=3", "/notices/academic",
        "/post-graduate/admission", "/post-graduate-studies/forms", "/post-doc/x", "/news/2026",
        "/university-press/about", "/event-management-club/about",
    )
    assert [url for url in items if not sections.is_item(HOST + url)] == []
    assert [url for url in others if sections.is_item(HOST + url)] == []
    assert Sections(["jobs"]).is_item(f"{HOST}/jobs/12") and not sections.is_item(f"{HOST}/jobs/12")


def test_only_items_with_an_old_date_are_too_old():
    limit = AgeLimit(RecentPolicy(days=31), TODAY)
    old, new = date(2026, 11, 23), date(2026, 11, 24)
    for key, day in (("/news/1", old), ("/news/2", new), ("/fees", old), ("/files/a.pdf", old)):
        limit.saw(HOST + key, day)
    at = f"{HOST}/notices"

    def too_old(path, **kwargs):
        return limit.too_old(HOST + path, HOST + path, **kwargs)

    assert too_old("/news/1") == old
    assert not too_old("/news/2") and not too_old("/news/3") and not too_old("/fees")
    assert too_old("/files/a.pdf", is_file=True, listed_on=at) == old
    assert not too_old("/files/a.pdf", is_file=True, listed_on=f"{HOST}/downloads")
    post = f"{HOST}/2001/01/x/"
    assert limit.too_old(post, post)
    assert not AgeLimit(RecentPolicy(days=0), TODAY).too_old(post, post)


def test_a_wrong_setting_is_an_error():
    for wrong in ({"days": -1}, {"days": "31"}, {"dayz": 3}):
        with pytest.raises((ValueError, TypeError)):
            CrawlConfig.from_dict({"site": "s", "seeds": [HOST], "recent": wrong})
    assert CrawlConfig.from_url(HOST).recent.days == 31


def test_sitemap_dates():
    xml = b"<urlset><url><loc>https://a/1</loc><lastmod>2026-01-02T01:00</lastmod></url>"
    xml += b"<url><loc>https://a/2</loc></url></urlset>"
    assert sitemap.last_changes(xml) == {"https://a/1": "2026-01-02"}
    assert sitemap.parse(xml) == (False, ["https://a/1", "https://a/2"])


# ── a crawl ────────────────────────────────────────────────────────────────
def _ago(days: int) -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=days)).isoformat()


class Site:
    def __init__(self):
        self.pages, self.asked = {}, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def fetch_many(self, urls):
        self.asked += [url.removeprefix(HOST) for url in urls]
        return [
            RawPage(url=url, status=200, html=f"<html><body>{self.pages[path]}</body></html>")
            if (path := url.removeprefix(HOST)) in self.pages
            else Skip(url=url, reason=skips.HTTP_4XX, status=404)
            for url in urls
        ]

    async def fetch_asset(self, url):
        self.asked.append(url.removeprefix(HOST))
        return RawAsset(
            url=url, status=200, content=b"%PDF " + url.encode(), content_type="application/pdf"
        )


def _row(href: str, days: int) -> str:
    return f"<tr><td>{_ago(days)}</td><td><a href='{href}'>{href}</a></td></tr>"


@pytest.fixture
def site(monkeypatch):
    fake = Site()
    monkeypatch.setattr(pipeline, "Fetcher", lambda policy: fake)
    rows = [_row("/files/new.pdf", 2), _row("/news/1", 5), _row("/files/old.pdf", 60)]
    rows.append(_row("/news/2", 90))
    pager = "<a href='/notices?page=2'>2</a><a href='/notices?page=3'>3</a>"
    old = [_row(f"/news/{n}", n * 20) for n in (10, 11, 12)]
    fake.pages = {
        "/": "<a href='/notices'>Notices</a><a href='/fees'>Fees</a>",
        "/notices": f"<table>{''.join(rows)}</table>{pager}",
        "/notices?page=2": f"<table>{''.join(old)}</table>{pager}",
        "/notices?page=3": "<a href='/news/99'>Undated</a>",
        "/news/1": "<a href='/files/of-news.pdf'>File</a>",
        "/news/2": "Old news",
        "/fees": f"<table>{_row('/files/fees.pdf', 900)}</table>",
    }
    return fake


def _crawl(tmp_path, run_id, quick=False, seeds=("/",), **recent):
    config = CrawlConfig(
        site="site", seeds=[HOST + seed for seed in seeds], max_depth=5, max_pages=50,
        fetch=FetchPolicy(delay_seconds=1.0, concurrency=1),
        assets=AssetPolicy(max_documents=50), sitemap=SitemapPolicy(enabled=False),
        recent=RecentPolicy(**recent),
    )
    return asyncio.run(crawl_async(config, tmp_path, run_id, quick=quick))


def _rows(run_dir, name):
    return [json.loads(line) for line in (run_dir / name).read_text().splitlines()]


def test_old_items_are_neither_visited_nor_downloaded(site, tmp_path):
    run_dir = _crawl(tmp_path, "site-1")
    assert sorted(site.asked) == [
        "/", "/fees", "/files/fees.pdf", "/files/new.pdf", "/files/of-news.pdf", "/news/1",
        "/notices", "/notices?page=2",
    ]
    left = {
        skip["url"].removeprefix(HOST): (skip["reason"], skip["published"])
        for name in ("skipped_pages.jsonl", "failed_documents.jsonl")
        for skip in _rows(run_dir, name)
    }
    assert left["/files/old.pdf"] == (skips.TOO_OLD, _ago(60))
    assert left["/news/2"] == (skips.TOO_OLD, _ago(90))
    assert left["/notices?page=3"] == (skips.TOO_OLD, "")
    rows = _rows(run_dir, "pages.jsonl")
    dated = {row["url"].removeprefix(HOST): row["meta"]["published"] for row in rows}
    assert dated["/files/new.pdf"] == _ago(2) and dated["/news/1"] == _ago(5)
    assert dated["/fees"] == dated["/files/fees.pdf"] == ""


def test_without_a_limit_everything_is_taken(site, tmp_path):
    _crawl(tmp_path, "site-1", days=0)
    assert {"/files/old.pdf", "/news/2", "/news/99", "/notices?page=3"} <= set(site.asked)


def test_an_item_that_only_dates_itself_is_looked_at_once(site, tmp_path):
    site.pages["/"] += "<a href='/news/7'>Seven</a>"
    site.pages["/news/7"] = f"<p>Published: {_ago(80)}</p><a href='/files/seven.pdf'>File</a>"
    first = _crawl(tmp_path, "site-1")
    assert "/news/7" in site.asked and "/files/seven.pdf" not in site.asked
    assert HOST + "/news/7" not in [row["url"] for row in _rows(first, "pages.jsonl")]
    site.asked.clear()
    _crawl(tmp_path, "site-2")
    assert "/news/7" not in site.asked


def test_what_was_captured_and_has_aged_stays_without_being_fetched_again(site, tmp_path):
    _crawl(tmp_path, "site-1", days=100)
    assert {"/files/old.pdf", "/news/2"} <= set(site.asked)
    site.asked.clear()
    _crawl(tmp_path, "site-2")
    assert not {"/files/old.pdf", "/news/2"} & set(site.asked)
    site_dir = tmp_path / "sites" / "site"
    assert versions.removals(site_dir) == (set(), set())
    assert HOST + "/files/old.pdf" in versions.latest(site_dir)


def test_an_aged_item_the_site_no_longer_lists_is_checked(site, tmp_path):
    _crawl(tmp_path, "site-1", days=100)
    site.pages["/notices"] = "Nothing now"
    del site.pages["/news/2"]
    site.asked.clear()
    _crawl(tmp_path, "site-2")
    assert "/news/2" in site.asked
    suspected, _removed = versions.removals(tmp_path / "sites" / "site")
    assert HOST + "/news/2" in suspected


def test_an_undated_file_ages_from_when_it_was_first_seen(site, tmp_path, monkeypatch):
    site.pages["/notices"] = "<a href='/files/x.pdf'>Undated</a>"
    _crawl(tmp_path, "site-1")
    assert "/files/x.pdf" in site.asked
    site.asked.clear()
    later = datetime.now(timezone.utc) + timedelta(days=40)
    monkeypatch.setattr(pipeline, "_utcnow", lambda: later)
    _crawl(tmp_path, "site-2")
    assert "/files/x.pdf" not in site.asked and "/files/fees.pdf" in site.asked


def test_a_quick_check_keeps_to_the_limit(site, tmp_path):
    _crawl(tmp_path, "site-1")
    site.pages["/"] += f"<table>{_row('/news/20', 1)}{_row('/news/21', 70)}</table>"
    site.pages["/news/20"] = site.pages["/news/21"] = "x"
    site.asked.clear()
    _crawl(tmp_path, "site-2", quick=True)
    assert site.asked == ["/", "/news/20"]


def test_a_file_that_a_standing_page_links_too_is_taken(site, tmp_path):
    site.pages["/fees"] += "<a href='/files/old.pdf'>Fee table</a>"
    run_dir = _crawl(tmp_path, "site-1")
    assert site.asked.count("/files/old.pdf") == 1
    left = [row["url"] for row in _rows(run_dir, "failed_documents.jsonl")]
    assert HOST + "/files/old.pdf" not in left


def test_removed_items_get_their_turn_among_many_old_ones(site, tmp_path):
    files = [_row(f"/files/{n}.pdf", 100) for n in range(30)]
    news = [_row(f"/news/{n}", 100) for n in range(100, 130)]
    site.pages |= {f"/news/{n}": "x" for n in range(100, 130)}
    site.pages["/notices"] = f"<table>{''.join(files + news)}</table>"
    _crawl(tmp_path, "site-1", days=0)
    site.pages["/notices"] = f"<table>{''.join(files[:15] + news[:15])}</table>"
    for n in range(115, 130):
        del site.pages[f"/news/{n}"]
    site.asked.clear()
    for n in range(2, 5):
        _crawl(tmp_path, f"site-{n}")
    assert {f"/news/{n}" for n in range(115, 130)} <= set(site.asked)
    assert {f"/files/{n}.pdf" for n in range(15, 30)} <= set(site.asked)
    assert not {f"/files/{n}.pdf" for n in range(15)} & set(site.asked)


def test_an_old_item_that_comes_back_is_taken_back(site, tmp_path, monkeypatch):
    _crawl(tmp_path, "site-1", days=100)
    kept = {path: site.pages.pop(path) for path in ("/news/2",)}
    notices, site.pages["/notices"] = site.pages["/notices"], "Moving"
    start = datetime.now(timezone.utc)
    for n in (1, 2):
        monkeypatch.setattr(pipeline, "_utcnow", lambda n=n: start + timedelta(days=n))
        _crawl(tmp_path, f"site-{n + 1}")
    site_dir = tmp_path / "sites" / "site"
    assert HOST + "/news/2" in versions.removals(site_dir)[1]
    site.pages |= {**kept, "/notices": notices}
    monkeypatch.setattr(pipeline, "_utcnow", lambda: start + timedelta(days=3))
    _crawl(tmp_path, "site-4")
    assert versions.removals(site_dir) == (set(), set())


def test_an_item_with_two_addresses_is_looked_at_once(site, tmp_path):
    site.pages["/"] += "<a href='/news/7'>Seven</a>"
    site.pages["/news/7"] = (
        f"<link rel='canonical' href='{HOST}/news/seven'><p>Published: {_ago(80)}</p>"
    )
    _crawl(tmp_path, "site-1")
    site.asked.clear()
    _crawl(tmp_path, "site-2")
    assert not {"/news/7", "/news/seven"} & set(site.asked)


def test_the_sitemap_dates_single_items_only_and_never_for_good(site, tmp_path, monkeypatch):
    changed = {HOST + "/news/7": _ago(200), HOST + "/notices/noc": _ago(200)}

    async def collect(*args, changed, **kwargs):
        changed |= dates
        return list(dates)

    dates = changed
    monkeypatch.setattr(sitemap, "collect", collect)
    site.pages |= {"/news/7": "x", "/notices/noc": f"<table>{_row('/files/noc.pdf', 1)}</table>"}

    def crawl(run_id):
        config = CrawlConfig(
            site="site", seeds=[HOST + "/"], fetch=FetchPolicy(delay_seconds=1.0, concurrency=3)
        )
        asyncio.run(crawl_async(config, tmp_path, run_id))

    crawl("site-1")
    assert "/news/7" not in site.asked and "/files/noc.pdf" in site.asked
    dates[HOST + "/news/7"] = _ago(1)
    crawl("site-2")
    assert "/news/7" in site.asked


def test_www_makes_no_difference_to_where_a_list_ends():
    limit = AgeLimit(RecentPolicy(), TODAY)
    limit.read_list("https://www.site.test/notices", [date(2026, 9, day) for day in (24, 8, 2)])
    assert limit.past_the_end("https://site.test/notices?page=2")
    assert not limit.past_the_end("https://site.test/news?page=2")


def test_what_the_config_names_is_visited_but_not_every_page_of_an_old_list(site, tmp_path):
    _crawl(tmp_path, "site-1", seeds=("/news/2", "/notices", "/notices?page=2", "/notices?page=3"))
    assert "/news/2" in site.asked and "/notices?page=2" in site.asked
    assert "/notices?page=3" not in site.asked
