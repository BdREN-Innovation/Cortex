"""Drive a page in the browser until its content is really there.

Waits for data, scrolls lazy lists, presses "load more", and reads tabs and
client-side pages that replace each other in the DOM. Every step is bounded, and
a step that fails is noted rather than raised: a page without its last tab is
still worth keeping.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

MODES = ("auto", "always", "never")


@dataclass
class RenderPolicy:
    """How to handle JavaScript. Only `mode` matters for most sites."""

    # auto: plain HTTP, and the browser where a page needs it.
    # always: the browser for every page. never: plain HTTP only.
    mode: str = "auto"
    # Upper bound on waiting for a page to stop changing.
    settle_seconds: float = 8.0
    # Less visible text than this, with no links, is a failed render.
    min_text_chars: int = 40
    # In auto mode, also render this many plain-looking pages per host (then one
    # in every 20) to check that plain HTTP is not missing content.
    probe_pages: int = 3
    # CSS selector that appears once the content has loaded.
    wait_for: str = ""
    max_scrolls: int = 10
    # Extra buttons that add more items to the page. Common "load more" labels
    # are recognised without this.
    load_more: list[str] = field(default_factory=list)
    # A "next" button that replaces the list in place, and the list it replaces.
    next_page: str = ""
    next_page_container: str = ""
    max_clicks: int = 10
    # Extra phrases that mean "this page does not exist" on this site.
    not_found_markers: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"render.mode must be one of {MODES}, not {self.mode!r}")
        if bool(self.next_page) != bool(self.next_page_container):
            raise ValueError("render.next_page and next_page_container go together")
        if self.mode == "never" and (self.wait_for or self.load_more or self.next_page):
            raise ValueError("render.wait_for, load_more and next_page need a browser")


# Nothing downstream uses these, and skipping them spares the host.
BLOCKED_RESOURCES = {"image", "media", "font"}

_SIZE = """() => {
  const b = document.body;
  return b ? [b.innerText.length, b.getElementsByTagName('*').length].join('/') : '0/0';
}"""

# Presses one visible "load more" button. Only real buttons outside forms are
# matched by label: a link would navigate and a form would submit something.
_LOAD_MORE = r"""(selectors) => {
  const usable = (e) => e && !e.disabled && e.getAttribute('aria-disabled') !== 'true'
    && e.getClientRects().length > 0;
  for (const s of selectors) {
    const e = [...document.querySelectorAll(s)].find(usable);
    if (e) { e.click(); return true; }
  }
  const label = /^(?:(?:load|show|view|see) more(?: [\p{L}]+)?|আরও (?:দেখুন|লোড করুন))$/iu;
  const e = [...document.querySelectorAll('button, [role=button]:not(a[href])')]
    .find((x) => usable(x) && !x.closest('form') && label.test((x.innerText || '').trim()));
  if (e) { e.click(); return true; }
  return false;
}"""

_CLICK_NEXT = """(selector) => {
  const e = document.querySelector(selector);
  if (!e || e.disabled || e.getAttribute('aria-disabled') === 'true'
      || e.classList.contains('disabled') || !e.getClientRects().length) return false;
  e.click();
  return true;
}"""

_OUTER_HTML = "(s) => { const e = document.querySelector(s); return e ? e.outerHTML : ''; }"

_TABS = """() => [...document.querySelectorAll('[role=tab]')].map((t, i) => ({
  i, label: (t.innerText || '').trim(), selected: t.getAttribute('aria-selected') === 'true',
  link: t.tagName === 'A' && !/^(#|javascript:|$)/.test(t.getAttribute('href') || ''),
}))"""

_CLICK_TAB = """(i) => {
  const t = document.querySelectorAll('[role=tab]')[i];
  if (t) t.click();
}"""

_TAB_PANEL = """(i) => {
  const t = document.querySelectorAll('[role=tab]')[i];
  const id = t && t.getAttribute('aria-controls');
  const p = (id && document.getElementById(id))
    || [...document.querySelectorAll('[role=tabpanel]')].find((e) => e.getClientRects().length);
  return p ? p.outerHTML : '';
}"""

# Puts content the page showed and then replaced back into the document, marked
# with where it came from. Content that is still in the DOM is left alone.
_APPEND = """(states) => {
  const squash = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const home = document.querySelector('main, [role=main]') || document.body;
  // Without scripts, which often carry the page's data as text.
  const shown = () => {
    const copy = document.body.cloneNode(true);
    copy.querySelectorAll('script, style, noscript, template').forEach((e) => e.remove());
    return squash(copy.textContent);
  };
  let added = 0;
  for (const { label, html } of states) {
    const box = document.createElement('section');
    box.innerHTML = html;
    const text = squash(box.textContent);
    if (!text || shown().includes(text)) continue;
    box.setAttribute('data-cortex-state', label);
    home.appendChild(box);
    added += 1;
  }
  return added;
}"""


# Waits for animated counters to reach their final number. What is still ticking
# at the limit is a clock: it is marked, so that it does not count as a change of
# content (see versions.fingerprint). A clock's hours tick too rarely to be seen
# here, so the mark goes on the largest small block around the part that moved.
_LET_NUMBERS_FINISH = """async (limit) => {
  const small = (e) => e && e !== document.body && (e.textContent || '').trim().length <= 80;
  const moved = new Map();
  let last = performance.now();
  const observer = new MutationObserver((changes) => {
    for (const { target } of changes) {
      const e = target.nodeType === Node.TEXT_NODE ? target.parentElement : target;
      if (!small(e) || !/[0-9]/.test(e.textContent || '')) continue;
      last = performance.now();
      moved.set(e, last);
    }
  });
  observer.observe(document.body, { subtree: true, childList: true, characterData: true });
  const start = last;
  // Longer than a second, or the gap between two ticks would look like the end.
  while (performance.now() - last < 1200 && performance.now() - start < limit)
    await new Promise((done) => setTimeout(done, 100));
  observer.disconnect();
  if (performance.now() - last >= 1200) return 0;
  let marked = 0;
  for (let [e, at] of moved) {
    if (performance.now() - at > 1500 || !e.isConnected) continue;
    while (small(e.parentElement)) e = e.parentElement;
    e.setAttribute('data-cortex-volatile', '');
    marked += 1;
  }
  return marked;
}"""


class Requests:
    """The data and script requests a page is waiting for.

    Used instead of Playwright's "networkidle", which never comes on a page that
    polls: there, every wait would run to its limit.
    """

    _TYPES = {"document", "script", "xhr", "fetch"}
    # A request open longer than this is a stream or a long poll, not content.
    _LONGEST = 5.0

    def __init__(self) -> None:
        self._started: dict[int, float] = {}

    def watch(self, page) -> None:
        page.on("request", self._start)
        page.on("requestfinished", self._end)
        page.on("requestfailed", self._end)

    def _start(self, request) -> None:
        if request.resource_type in self._TYPES:
            self._started[id(request)] = time.monotonic()

    def _end(self, request) -> None:
        self._started.pop(id(request), None)

    def pending(self) -> bool:
        now = time.monotonic()
        return any(now - started < self._LONGEST for started in self._started.values())


async def block_heavy_resources(page) -> None:
    """Stop the page downloading images, video and fonts. The tags remain."""

    async def handle(route) -> None:
        if route.request.resource_type in BLOCKED_RESOURCES:
            await route.abort()
        else:
            await route.fallback()

    await page.route("**/*", handle)


async def _settle(page, requests: Requests, budget: float, quiet: float = 0.6) -> None:
    """Wait until nothing has loaded or changed for `quiet` seconds."""

    deadline = time.monotonic() + budget
    last, since = None, time.monotonic()

    while time.monotonic() < deadline:
        size = await page.evaluate(_SIZE)
        if size != last or requests.pending():
            last, since = size, time.monotonic()
        elif time.monotonic() - since >= quiet:
            return
        await asyncio.sleep(0.1)


async def _scroll(page, requests: Requests, policy: RenderPolicy) -> None:
    for _ in range(policy.max_scrolls):
        before = await page.evaluate("() => document.documentElement.scrollHeight")
        await page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
        await _settle(page, requests, 3.0)
        if await page.evaluate("() => document.documentElement.scrollHeight") <= before:
            return


async def _load_more(page, requests: Requests, policy: RenderPolicy) -> None:
    for _ in range(policy.max_clicks):
        before = await page.evaluate(_SIZE)
        if not await page.evaluate(_LOAD_MORE, policy.load_more):
            return
        await _settle(page, requests, 4.0)
        if await page.evaluate(_SIZE) == before:
            return


async def _read_tabs(page, requests: Requests, policy: RenderPolicy) -> list[dict]:
    """Open each tab in turn and keep its panel."""

    tabs = await page.evaluate(_TABS)
    others = [tab for tab in tabs if not tab["selected"] and not tab["link"]]
    if not others:
        return []

    # Opening a tab may remove the panel that was showing, so keep that too.
    states = [
        {"label": f"tab: {tab['label']}", "html": await page.evaluate(_TAB_PANEL, tab["i"])}
        for tab in tabs
        if tab["selected"]
    ]
    for tab in others[: policy.max_clicks]:
        await page.evaluate(_CLICK_TAB, tab["i"])
        await _settle(page, requests, 4.0)
        html = await page.evaluate(_TAB_PANEL, tab["i"])
        states.append({"label": f"tab: {tab['label']}", "html": html})

    return states


async def _read_next_pages(page, requests: Requests, policy: RenderPolicy) -> list[dict]:
    """Follow an in-place "next" button and keep each version of the list."""

    if not policy.next_page:
        return []

    current = await page.evaluate(_OUTER_HTML, policy.next_page_container)
    states = [{"label": "page: 1", "html": current}]

    for number in range(2, policy.max_clicks + 2):
        if not await page.evaluate(_CLICK_NEXT, policy.next_page):
            break
        await _settle(page, requests, 4.0)
        following = await page.evaluate(_OUTER_HTML, policy.next_page_container)
        if following == current:
            break
        states.append({"label": f"page: {number}", "html": following})
        current = following

    return states


async def interact(
    page, requests: Requests, policy: RenderPolicy, patience: float = 1.0
) -> list[str]:
    """Bring the page to its fullest state. Returns notes on anything that failed."""

    notes: list[str] = []
    budget = policy.settle_seconds * patience
    address = page.url

    await _settle(page, requests, budget, quiet=1.0 * patience)

    if policy.wait_for:
        try:
            await page.wait_for_selector(policy.wait_for, state="attached", timeout=budget * 1000)
        except Exception:
            notes.append(f"wait_for not found: {policy.wait_for}")

    async def still_here(step: str) -> bool:
        """Undo a click that left the page, so another page is never saved as this one."""
        if page.url.split("#")[0] == address.split("#")[0]:
            return True
        notes.append(f"{step} left the page")
        await page.goto(address, wait_until="domcontentloaded")
        await _settle(page, requests, budget, quiet=1.0 * patience)
        return False

    states: list[dict] = []

    for step in (_scroll, _load_more, _read_next_pages, _read_tabs):
        name = step.__name__.strip("_")
        try:
            found = await step(page, requests, policy)
        except Exception as exc:
            found = None
            notes.append(f"{name} failed: {type(exc).__name__}")
            log.debug("%s failed on %s", name, address, exc_info=True)
        if not await still_here(name):
            # The page was reloaded, so later clicks would start over.
            break
        states.extend(found or [])

    if states:
        await page.evaluate(_APPEND, states)

    await page.evaluate(_LET_NUMBERS_FINISH, 5000)

    return notes
