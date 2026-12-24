"""A small JavaScript university site, with the problems real ones have.

Run it by hand to look at it, or to crawl it:

    uv run python tests/crawler/dynamic_site.py 8766
    uv run engine crawl --url http://127.0.0.1:8766/
"""

from __future__ import annotations

import json
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Served, with status 200, for every address that is not listed in _response().
# The canonical tag names the home page on every route, a common template mistake.
SHELL = """<!doctype html><html lang="en"><head><title>Test University</title>
<link rel="canonical" href="/"></head><body>
<noscript>You need to enable JavaScript to run this app.</noscript>
<div id="root"></div><script>
const nav = `<nav><a href="/">Home</a> <a href="/faculty">Faculty</a>
  <a href="/notices">Notices</a> <a href="/programs">Programs</a>
  <a href="/results">Results</a> <a href="/about.html">About</a>
  <a href="/ajax.html">Fees</a> <a href="/missing">Old link</a>
  <a href="/stuck">Stuck</a> <a href="/#/clubs">Clubs</a></nav>`;
const root = document.getElementById('root');
const show = (h) => { root.innerHTML = nav + '<main>' + h + '</main>'; };
const get = (p) => fetch('/api/' + p).then((r) => r.json());
const routes = {
  '/': () => {
    show(`<h1>Welcome</h1><p>Test University was founded in 1968.</p>
      <p><b id="count">0</b> students</p>
      <p>Admission closes in <b>7</b> minutes <b id="clock"></b> seconds</p>`);
    let n = 0;
    const counter = setInterval(() => {
      document.getElementById('count').textContent = (n += 100);
      if (n === 2500) clearInterval(counter);
    }, 80);
    setInterval(() => {
      document.getElementById('clock').textContent = Math.floor(Date.now() / 1000) % 1000;
    }, 1000);
  },
  '/faculty': async () => {
    show('');
    const people = await get('faculty');
    show('<h1>Faculty</h1>' + people.map((p) => `<p>${p}</p>`).join(''));
  },
  '/notices': async () => {
    show('<h1>Notices</h1><div id="list"></div><button id="more">Load more</button>');
    let n = 0;
    const more = async () => {
      const items = await get('notices?page=' + (++n));
      document.getElementById('list').insertAdjacentHTML('beforeend',
        items.map((i) => `<p><a href="/files/notice-${i}.pdf">
          Notice number ${i}</a></p>`).join(''));
      if (n === 3) document.getElementById('more').remove();
    };
    document.getElementById('more').onclick = more;
    more();
  },
  '/programs': () => {
    const text = { BSc: 'BSc takes four years.', MSc: 'MSc takes eighteen months.' };
    const draw = (on) => {
      show('<h1>Programs</h1><div role="tablist">' + Object.keys(text).map((t) =>
        `<button role="tab" aria-selected="${t === on}">${t}</button>`).join('') +
        `</div><div role="tabpanel">${text[on]}</div>`);
      document.querySelectorAll('[role=tab]').forEach((b) => {
        b.onclick = () => setTimeout(() => draw(b.innerText), 100); });
    };
    draw('BSc');
  },
  '/results': () => {
    let n = 1;
    const draw = () => {
      show(`<h1>Results</h1><div id="rows">Result sheet number ${n}</div>
        <button class="next" ${n === 3 ? 'disabled' : ''}>Next</button>`);
      document.querySelector('.next').onclick = () => { n += 1; draw(); };
    };
    draw();
  },
  '/stuck': () => show(''),
};
if (location.hash === '#/clubs') show('<h1>Clubs</h1><p>The robotics club meets on Sundays.</p>');
else (routes[location.pathname] || (() => show('<h1>404</h1><p>Page not found</p>')))();
</script></body></html>"""

ABOUT = """<html><head><title>About</title></head><body><h1>About</h1>
<p>A plain page that needs no JavaScript at all, and says so at some length.</p>
<p onclick="location.href='/onclick.html'">Campus</p></body></html>"""

PLAIN = """<html><head><title>{0}</title></head><body><h1>{0}</h1>
<p>{0} is an ordinary page with enough text on it to be worth keeping.</p></body></html>"""

# Looks complete to a plain request: nothing in the HTML says a script fills it.
AJAX = """<html><head><title>Fees</title></head><body><h1>Fees</h1>
<p>The tuition fees for every program are listed on this page.</p><div id="fees"></div>
<script>fetch('/api/fees').then((r) => r.json()).then((rows) => {
  document.getElementById('fees').innerHTML = rows.map((r) => `<p>${r}</p>`).join('');
});</script></body></html>"""


def _response(path: str, origin: str) -> tuple[int, str, str]:
    if path == "/robots.txt":
        text = f"User-agent: *\nDisallow: /private\nSitemap: {origin}/sitemap.xml\n"
        return 200, "text/plain", text
    if path == "/sitemap.xml":
        urls = ("/", "/unlinked.html", "/private/page")
        body = "".join(f"<url><loc>{origin}{url}</loc></url>" for url in urls)
        return 200, "application/xml", f"<urlset>{body}</urlset>"
    if path == "/api/faculty":
        return 200, "application/json", json.dumps(["Dr. Rahman heads CSE", "Dr. Akter, EEE"])
    if path.startswith("/api/notices?page="):
        first = int(path.rsplit("=", 1)[1]) * 2 - 1
        return 200, "application/json", json.dumps([first, first + 1])
    if path == "/api/fees":
        rows = [f"Program {n} costs {n}000 taka in every semester of study" for n in range(1, 9)]
        return 200, "application/json", json.dumps(rows)
    if path.endswith(".pdf"):
        return 200, "application/pdf", "%PDF-1.4 placeholder"
    pages = {
        "/about.html": ABOUT,
        "/ajax.html": AJAX,
        "/onclick.html": PLAIN.format("Campus"),
        "/unlinked.html": PLAIN.format("Unlinked"),
    }
    return 200, "text/html; charset=utf-8", pages.get(path, SHELL)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.requested.append(self.path)
        origin = f"http://127.0.0.1:{self.server.server_port}"
        status, content_type, body = _response(self.path, origin)
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args) -> None:
        pass


def _server(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    server.requested = []
    return server


@contextmanager
def running():
    """Serve the site on a free port. Yields (origin, list of requested paths)."""

    server = _server(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", server.requested
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    _server(int(sys.argv[1]) if len(sys.argv) > 1 else 8766).serve_forever()
