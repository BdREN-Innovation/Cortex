# Developing Cortex

For people who change the code, and for the details of running it. What Cortex does and how
to deploy it are in the [README](README.md). The scraped data is described in the
[data guide](DATA_GUIDE.md), and who owns what in [RESPONSIBILITIES.md](RESPONSIBILITIES.md).

> [!IMPORTANT]
> **Install Git LFS before you clone or pull.** All scraped data (CUET's PDFs,
> the API dump, every crawl run) is in `engine/crawl-archives/`, one zip per
> website, stored with [Git LFS](https://git-lfs.com). Without Git LFS, those
> zips arrive as tiny text files, about 130 bytes each, that will not open.
>
> ```bash
> git lfs install   # once per computer, before cloning or pulling
> git lfs pull      # if you already cloned or pulled without it
> ```
>
> To check it worked: `engine/crawl-archives/cuet.zip` should be about 1.3 GB,
> not 1 KB. Git for Windows includes Git LFS; on macOS, `brew install git-lfs`.
> What each zip holds is in [engine/crawl-archives/README.md](engine/crawl-archives/README.md),
> and the full data guide is [DATA_GUIDE.md](DATA_GUIDE.md).

## Contents

- [Setup](#setup)
- [What is built](#what-is-built)
- [How it fits together](#how-it-fits-together)
- [Commands](#commands)
- [Tests](#tests)
- [Repository structure](#repository-structure)
- [The three teams](#the-three-teams) and [the one rule](#the-one-rule)
- [Working with uv](#working-with-uv)
- [Providers and keys](#providers-and-keys)
- [Running a server](#running-a-server): Docker details, backups, storage, without Docker
- [Data](#data)

---

## Setup

### Install uv

Everything runs through [uv](https://docs.astral.sh/uv/). It manages the Python
interpreter, the virtualenv and the dependency lock — you never run `pip`,
`venv` or `python -m` directly.

```bash
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows (PowerShell)
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"

uv --version        # 0.12 or newer
```

### Set up the project

```bash
git clone <this-repo> Cortex
cd Cortex/engine
uv sync --extra dev
```

That single command:

- reads `.python-version` (**3.12**) and downloads that interpreter if needed —
  you do not have to install Python yourself
- creates `.venv/` inside `engine/`
- installs every dependency at the **exact version pinned in `uv.lock`**
- adds the `dev` extra (black, flake8)

### Check it worked

```bash
uv run engine --help
uv run playwright install chromium      # the crawler's browser, once
uv run pytest -q                        # a few minutes; no keys needed
```

To try the whole chain with no network and no keys, see [Commands](#commands).

---

## What is built

- **One crawler for every site.** It starts from just a URL, opens pages in a real
  browser when they need one, and needs a config only where a site is unusual.
- **Reads files too:** PDF and Word, including tables and, with Tesseract, scans.
  Old Word files (.doc) need LibreOffice; Excel and PowerPoint need Docling.
- **Stays up to date.** Pages that change often are checked every few hours, the whole
  site every week. Only what changed is read and indexed again.
- **Keeps every version** of a page, with its dates, so an answer can be traced back.
- **Answers from recent items first,** and looks in older ones when those have no answer.
- **Cites its sources,** and says so when it does not know.
- **For CUET also:** a knowledge graph of people, departments and files, and an optional
  search by meaning as well as by word, in English and Bangla.

### The sites

Without Docker. These have an index config, so `engine watch` can keep them searchable:

| Site | In `configs/sites.yaml` | Search index |
|---|---|---|
| cuet.ac.bd | on | by word, web pages. Optional: by word and meaning, with files (`index.cuet.hybrid.yaml`) |
| bdren.net.bd | on | by meaning: Cohere and Qdrant Cloud |
| brur.ac.bd | off until the university agrees | by word, pages and files |
| cmu.edu.bd | off until the university agrees | by word, pages and files |
| rmstu.ac.bd | off until the university agrees | by word, pages and files |

UIU, BUBT, Green and Daffodil are listed too, for crawling only, and are off.

### Where it stands

| | Status |
|---|---|
| Crawl, extract, index, ask, eval | Working |
| Scheduled crawls, page versions and live indexes | Working; not yet running permanently on a server |
| BRUR, CMU and RMSTU | Set up and tried; waiting for each university's agreement |
| CUET search by word and meaning | Working, opt-in |
| Knowledge graph | CUET only |
| A web page or API to ask questions through | Not built. Today it is the command line |
| Sign-in, several users, billing | Later. The `Answer` contract is the shape an API would return |

---

## How it fits together

```
 configs/sites.yaml                         engine watch: runs each step on schedule
     │
     ▼
 ┌────────┐  pages.jsonl   ┌─────────┐   clean text   ┌────────────┐
 │ crawl  │ ─────────────▶ │ extract │ ─────────────▶ │ live index │  data/index/<site>/live
 └────────┘  raw bytes,    └─────────┘                └────────────┘
   Team A    versions        Team B                     Team B │
                                                               ▼
                       CUET's knowledge graph ──────────▶ ┌─────────┐      ┌────────┐
                       (graph.sqlite, optional)           │   ask   │      │  eval  │
                                                          └─────────┘      └────────┘
                                                      answer + citations   scorecard
                                                            Team B           Team C
```

`crawl`, `extract` and `index` can also be run one at a time, for experiments.

---

## Commands

Run them from `engine/`, as `uv run engine ...`. `--help` after any of them lists its options.

**Keep sites up to date**

| Command | Does |
|---|---|
| `engine watch` | Crawl and index every enabled site on its schedule, until stopped |
| `engine refresh <site>` | Update one listed site now, even one that is off, so check first that it agreed. `--kind quick`, `full` or `index` does only that part |
| `engine status` | What ran, what is next, what is failing |
| `engine history <url>` | Every captured version of one page or file |

**Ask and score**

| Command | Does |
|---|---|
| `engine ask "<question>" --index <dir>` | Answer with citations. `--config configs/eval.<site>.yaml` has a model write it. `--graph <graph.sqlite>` answers people and department questions from the graph first; it also works without `--index` |
| `engine eval --dataset <path> --index <dir>` | Scorecard |

**One step at a time**

| Command | Does |
|---|---|
| `engine crawl --url <address>` | Capture any site with the default settings → `pages.jsonl` + bytes |
| `engine crawl --config configs/crawl.<site>.yaml` | The same, with that site's settings |
| `engine extract --run data/sites/<site>/<run>` | Bytes → `documents.jsonl` |
| `engine index --documents <path> --config configs/index.<site>.yaml` | Chunk, embed, store |

**To build CUET's knowledge graph**, from the committed files and with no network:

```bash
uv run python -m engine.crawler.cuet --stage combine
uv run python -m engine.crawler.cuet --stage graph     # writes corpus/cuet/graph.sqlite
```

**To add a university:**

1. Try `engine crawl --url <address> --max-pages 50`. It names the site's folder under `data/sites/`.
2. Copy `configs/index.rmstu.yaml`, which needs no keys, to `configs/index.<site>.yaml`, and set
   `site:` to that folder's name. Remove `include_private: true` unless everything the university
   publishes may be searchable, passport clearance letters with ID numbers included.
3. Add the site to `configs/sites.yaml` with that index config, and with `enabled: false` until the
   university agrees. Entries are on by default.
4. For Docker, copy `configs/index.rmstu.api.yaml` to `configs/index.<site>.api.yaml` in the same way,
   and add the site to `configs/sites.api.yaml` with that. A test checks that both lists have the same sites.

The whole chain against the bundled fixture site, which needs no network and no keys:

```bash
cd engine
python3 -m http.server 8765 --directory fixtures/site &

uv run engine crawl   --config configs/crawl.acme.yaml
uv run engine extract --run data/sites/acme/<run> --min-text-chars 50
uv run engine index   --documents data/sites/acme/<run>/documents.jsonl --config configs/index.rmstu.yaml --site acme
uv run engine ask     "how long does a refund take" --index data/index/acme/<id>
```

See [engine/configs/README.md](engine/configs/README.md) for the annotated
version with every knob explained.

---

## Tests

```bash
uv run pytest -q                     # everything
uv run pytest tests/knowledge -q     # one package
```

The tests need no keys and no outside network. Run them before every pull
request: nothing runs them on GitHub.

They do not show whether answers are good. For that, run `engine eval` on a
golden dataset, and read some answers yourself.

---

## Repository structure

```
Cortex/
└── engine/                   everything lives here
    ├── pyproject.toml        dependencies, extras, tool config
    ├── uv.lock               exact pinned versions — COMMITTED, never hand-edited
    ├── .python-version       3.12
    ├── .env.example          API keys template — copy to .env (gitignored)
    ├── CODEOWNERS            which team reviews which directory
    ├── Dockerfile            the worker's image
    ├── compose.yaml          the worker and Qdrant, for a server
    │
    ├── configs/              one YAML per pipeline stage per site (COMMITTED)
    │   ├── sites.yaml        the sites `engine watch` keeps up to date, and how often
    │   ├── sites.api.yaml    the same for Docker, with embeddings from an API
    │   └── README.md         how the four config types fit together + worked example
    │
    ├── datasets/             golden Q&A sets for acme, bdren and cuet (COMMITTED)
    │   └── acme/             worked example + documents.sample.jsonl to author against
    │
    ├── fixtures/site/        a 5-page fake site + 2 real PDFs. Serve it locally to
    │                         develop against with no network and nobody's permission
    │
    ├── corpus/               CAPTURED SITES, committed. Not runtime output —
    │   └── cuet/             this is a finished capture other teams build on.
    │       ├── _shards/          one JSON per portion. The source of truth.
    │       ├── <section dirs>    the .html/.md/.json triple per document
    │       ├── documents.jsonl   text of CUET's files. `--stage merge` overwrites it
    │       ├── pages.jsonl       GENERATED — the `extract --run` interface
    │       └── _files/           PDFs, zipped in crawl-archives/cuet.zip
    │
    ├── crawl-archives/       ONE ZIP PER WEBSITE, Git LFS: CUET's PDFs and every crawl run
    │
    ├── data/                 ALL runtime artifacts — GITIGNORED, never committed
    │   ├── sites/<site>/<run>/
    │   │   ├── pages.jsonl       Team A's deliverable: what was captured, no text
    │   │   ├── documents.jsonl   Team B's extract output: CleanDocument rows
    │   │   ├── manifest.json     counts, errors, asset tallies
    │   │   ├── raw/              HTML exactly as fetched
    │   │   ├── docs/             PDFs and other linked files
    │   │   └── tables/           markdown copies (also inlined into the text)
    │   ├── index/<site>/live/    the index that answers people, kept by `engine watch`
    │   ├── index/<site>/<id>/    one built by hand with `engine index`
    │   ├── schedule/             jobs.db, and each site's latest job output
    │   └── runs/<run_id>/        report.json + report.md
    │
    ├── scripts/
    │   ├── progress.py           how much of the scaffold is filled in
    │   ├── browse_documents.py   Team C's dataset authoring tool
    │   └── get_bge_m3.sh         downloads the BGE-M3 model (2.3 GB)
    │
    ├── tests/                pytest: crawler/, knowledge/ and test_scheduler.py
    │
    └── src/engine/
        ├── contracts/        Shared schemas — the only cross-team surface.
        │                     Frozen. Imports no team package.
        ├── scheduler.py      `watch`, `refresh` and `status`: what runs when
        ├── crawler/          TEAM A. fetcher, frontier, discover, pipeline
        │   └── cuet/         CUET scraper (API-first). Split into four portions,
        │       └── builders/ one module per person. See its README.
        ├── knowledge/        TEAM B. Reading files (extraction, parsers, pdf, docling),
        │                             chunking, embedding, store, retriever, rag,
        │                             updater (the live index), recent_first,
        │                             graph* (the knowledge graph)
        ├── evaluation/       TEAM C. dataset, metrics/, runner, report
        └── cli/              argparse wrappers. Calls the code above, little logic.
```

**The dependency arrow points one way.** Teams depend on `contracts/`, never on
each other. `crawler/` does not import `knowledge/`; `knowledge/` does not import
`evaluation/`. That is what lets three teams work at once without collisions.
There are two exceptions: the live index (`knowledge/updater.py`) uses the crawler's
versions, links and dates, and CUET's `combine` uses `knowledge/docling.py`.

---

## The three teams

Each package has its own README with how it works, the traps, and a definition
of done. **Read yours before writing anything.**

Who owns what, including the boundaries and the handoffs, is written up in
**[RESPONSIBILITIES.md](RESPONSIBILITIES.md)**. Read that first if you are
wondering whether something is your job.

| Team | Owns | Brief |
|---|---|---|
| **A — Crawler** | fetch a site, save the bytes, on schedule | [crawler/README.md](engine/src/engine/crawler/README.md) |
| **B — Knowledge** | clean → chunk → index → answer | [knowledge/README.md](engine/src/engine/knowledge/README.md) |
| **C — Evaluation** | golden dataset + scorecard | [evaluation/README.md](engine/src/engine/evaluation/README.md) |

CUET's own scraper and knowledge graph: [crawler/cuet/README.md](engine/src/engine/crawler/cuet/README.md).
Config reference: [engine/configs/README.md](engine/configs/README.md).

### How they stay in sync

They integrate through **files with frozen schemas**, never by importing each
other's modules.

```
Team A ──▶ data/sites/<site>/<run>/  ──▶ Team B ──▶ a Retriever object ──▶ Team C
           pages.jsonl + raw bytes                  (a 3-line Protocol)
```

**Citations are the one requirement that spans all three.** Team A captures the
provenance, Team B carries it into the vector store and out into the answer,
Team C finds out whether it worked. Something missed at capture means a
re-crawl.

---

## The one rule

**`engine/src/engine/contracts/` is frozen.**

`CrawledPage`, `CleanDocument`, `Chunk`, `Retriever`, `Answer`, `EvalCase` are
how the three teams integrate without reading each other's code. Changing a
field costs everyone a re-run, so a change there needs all three teams to agree.
`engine/CODEOWNERS` lists who reviews what.

---

## Working with uv

### Running things

`uv run` executes a command inside the project venv. **Never activate the venv
by hand and never call `pip`** — that installs into your environment without
recording it, so it works for you and breaks for everyone else.

```bash
uv run engine crawl --config configs/crawl.acme.yaml
uv run python scripts/progress.py
uv run python -c "import numpy; print(numpy.__version__)"
uv run black src scripts        # format
uv run flake8 src scripts       # lint
```

### Adding a package

Check that nothing already in `pyproject.toml` does the job, then:

```bash
uv add <package>                # adds to pyproject.toml, resolves, updates uv.lock, installs
uv add <package> <package>      # several at once
uv add --optional dev <package> # into the `dev` extra rather than core dependencies
uv remove <package>             # and back out again
```

`uv add` does four things in one step: edits `pyproject.toml`, re-resolves the
whole dependency graph, writes `uv.lock`, and installs into `.venv/`. You do not
run anything else afterwards.

### Keeping the team in sync

This is the part that goes wrong, and the rule is short:

> **`uv add` changes two files — `pyproject.toml` and `uv.lock`. Commit both, together.**

```bash
uv add <package>
git add pyproject.toml uv.lock
git commit -m "Add <package> for <the reason>"
```

Your teammates then get it with one command:

```bash
git pull
uv sync --extra dev    # makes your venv match the lock exactly
```

`uv sync` both installs what is missing **and removes what is no longer in the
lock**, so everyone converges on the same environment rather than accumulating
private extras.

Two failure modes worth recognising:

| Symptom | Cause | Fix |
|---|---|---|
| Teammate gets `ModuleNotFoundError` for a package that works for you | you committed `pyproject.toml` but not `uv.lock` — or they have not run `uv sync` | commit both files; they run `uv sync --extra dev` |
| It works for you, fails on a clean clone | you `pip install`ed something instead of `uv add` | `uv add` it properly |

**Merge conflicts in `uv.lock`**: never resolve them by hand — it is a generated
file and hand-merging produces a lock that resolves to nothing coherent. Take
either side, then regenerate:

```bash
git checkout --theirs uv.lock     # or --ours; it does not matter which
uv lock                           # regenerate from the merged pyproject.toml
git add uv.lock
```

If `pyproject.toml` itself conflicts, resolve that normally first — it is
hand-written and the conflict is real — then run `uv lock`.

### Optional extras

Extras group packages that only some people need, so a fresh clone stays small.
Add your own if a dependency is heavy or only relevant to one team:

| Extra | For |
|---|---|
| `dev` | tests, formatting, linting |
| `bge` | the BGE-M3 model behind CUET's search by meaning |
| `browser` | the CUET scraper's page capture |
| `ocr` | OCR helpers |

```bash
uv add --optional pdf <package>      # creates a `pdf` extra
uv sync --extra dev --extra pdf      # install it; extras you leave out are removed
uv sync --all-extras                 # everything
```

Worth doing for anything large — a 2 GB machine-learning dependency that only
one person needs should not be in everyone's install.

### Pinning versions

Two layers doing two different jobs:

| File | Holds | Purpose |
|---|---|---|
| `pyproject.toml` | ranges — `<package>>=2.1` | what the project is *compatible with* |
| `uv.lock` | exact versions — `<package>==2.1.4` | what everyone *actually installs* |

`uv.lock` is committed on purpose. It is why your machine, a teammate's machine
and a fresh clone all resolve to identical versions.

```bash
uv add "<package>"                  # default: >=current, allow anything newer
uv add "<package>>=2.1,<3"          # allow patches, block breaking changes
uv add "<package>==2.1.4"           # hard pin: exactly this version
```

Prefer a range in `pyproject.toml` and let `uv.lock` do the pinning. Reach for a
hard `==` only when a specific version is genuinely required — and leave a
comment saying why, or the next person will "helpfully" bump it.

### Updating

```bash
uv lock --upgrade-package <package>    # bump ONE package, leave the rest alone
uv lock --upgrade                      # bump everything — deliberately, not casually
uv sync --extra dev                    # apply the lock to your venv
```

Commit the new `uv.lock` and tell the team, because everyone will need
`uv sync --extra dev` after they pull it.

### Reproducible installs

```bash
uv sync --locked --extra dev    # install exactly the lock; fail if it is stale
```

`--locked` refuses to silently re-resolve. Use it on a shared machine or in CI so
"works on my machine" becomes an explicit failure instead of a mystery.

### Inspecting

```bash
uv tree --depth 1     # direct dependencies, and which extra each belongs to
uv tree               # the full graph, when something pulls in a surprise
uv pip list           # what is actually installed right now
```

### Python version

`.python-version` pins **3.12** and `pyproject.toml` enforces
`requires-python = ">=3.12,<3.13"`. uv downloads and manages that interpreter
itself — you do not need a system Python, pyenv or conda.

```bash
uv python list
uv python install 3.12
```

---

## Providers and keys

```bash
cd engine && cp .env.example .env      # then fill in
```

What each site needs is in the tables under [Deploy](README.md#deploy) and
[Run it on a server without Docker](#run-it-on-a-server-without-docker).
The choices behind it:

| Part | Used now |
|---|---|
| Search by word | our own code, no service or key. CUET, BRUR, CMU, RMSTU |
| Search by meaning | Cohere for BdREN, and for every site in Docker. BGE-M3 on our own server for CUET, optional: about 3.5 GB of memory, no GPU |
| Where indexes are kept | files in `data/index/`. BdREN's vectors are in Qdrant: in Docker its own, otherwise Qdrant Cloud |
| Writing answers | a server that speaks the OpenAI API (`LLM_URL`), or Gemini for BdREN |
| Reading files | built in, with Tesseract for scans and LibreOffice for `.doc`. Docling and an OCR service are optional |

`engine ask` defaults to the `extractive` provider, which needs no key and just
returns the best matching passage. That is enough to confirm retrieval works
before spending anything on generation.

`configs/` is committed; `.env` is not. **Keys never go in a config file.**

---

## Running a server

The short guide is [Deploy](README.md#deploy) in the README.

### Docker details

`LLM_URL` is the address before `/chat/completions`, usually ending in `/v1`. The model's name is
`rag.model` in `configs/eval.<site>.yaml`; change it there if your server has another one.
The server must accept vLLM's `chat_template_kwargs`; OpenAI's own service may refuse it.

Optional in `.env`: `QDRANT_URL`, only for Qdrant Cloud, with its own key in `QDRANT_API_KEY`; and
`DOCLING_URL`, `DOCLING_API_KEY`, `OCR_URL` and `OCR_API_KEY`, once an `extract` config asks for Docling.

For CUET, add `--graph corpus/cuet/graph.sqlite` to `engine ask` for better answers about people
and departments.

In Docker the site list is `configs/sites.api.yaml`, and `configs/sites.yaml` is not used
(`CORTEX_SITES` in the Dockerfile).

**Day to day**

| To | Run in `engine/` |
|---|---|
| See what ran, what is next, what failed | `docker compose exec worker engine status` |
| Watch the worker | `docker compose logs -f worker` |
| Read a site's latest crawl | `docker compose exec worker cat data/schedule/cuet-full.log` |
| Update one site now | `docker compose exec worker engine refresh cuet` |
| Apply a changed `.env` | `docker compose up -d` |
| Use a changed index config, or a corrected key, now and not after the next crawl | `docker compose exec worker engine refresh cuet --kind index` |
| Update the code, keeping your edits in `configs/` | `GIT_LFS_SKIP_SMUDGE=1 git pull --rebase --autostash && docker compose up -d --build` |
| Stop, keeping all data | `docker compose down` |

Look at `engine status` before anything that stops the worker: a crawl that is running is
lost and starts again from the beginning.

`docker ps` shows the worker as `unhealthy` when a job failed, is late or needs a person.

### Backups

**Back up** the `cortex_data` volume. Qdrant needs none, it is refilled from there:

```bash
docker compose stop worker
docker run --rm -v cortex_data:/data:ro -v "$PWD":/backup debian:bookworm-slim \
  tar czf /backup/cortex-data.tar.gz -C /data .
docker compose start worker
```

To restore it on a new server, before the first `docker compose up`:

```bash
docker volume create cortex_data
docker run --rm -v cortex_data:/data -v "$PWD":/backup debian:bookworm-slim \
  tar xzf /backup/cortex-data.tar.gz -C /data
```

Use one worker per volume, and never two workers with one Qdrant.

### Storage details

**Every version that a crawl saw is kept for good. Nothing deletes them.** Each site has
its own folder, and each crawl of it a dated folder inside:

```
data/sites/cuet/cuet-20261226T031500Z/     one crawl: pages.jsonl, raw/ (HTML), docs/ (files)
data/sites/cuet/cuet-20261226T091500Z/     the next one
data/index/cuet/live/                      what answers questions
```

| Data | Kept |
|---|---|
| Crawls: the HTML and files of each version | for good, also after the page is gone from the site |
| The live index | the one in use and the one before it. It answers from the newest version of each page. A page the site took down leaves it, once two crawls an hour or more apart did not find it |
| Vectors in Qdrant | those of the index in use |
| Indexes built by hand with `engine index` | until you delete them |
| Logs of the scheduled jobs | each site's latest of each kind |

- **An unchanged page takes no extra space**: it is a link to the copy already there. A site
  checked every 6 hours adds about four small folders a day.
- **A first full crawl** took 139 MB for BRUR, 94 MB for RMSTU and 3 MB for CMU, and
  their indexes 52, 20 and 1 MB. Those had no vectors; with them an index is larger.
- **Old notices are not downloaded at all.** Of notices, news and events only those of the last
  31 days are (`recent.days` in a crawl config), and an older one when a question needs it.
  Once downloaded, they stay. One without a date is downloaded whatever its age.
- **Each crawl has limits**: `max_pages` in the site list, and `assets.max_documents` files in the crawl
  config. CUET has no crawl config, so it gets 100 files a crawl, fewer than its site has.
  Pages outside `quick_pages` are looked at in the weekly full crawl.
- **A crawl that was cut off** leaves a folder without a `manifest.json`. Nothing uses it, and
  it may be deleted when no crawl is running.

`engine history <url>` lists the versions of a page, with their dates and files. There
is no setting that deletes old versions after some time. Do not delete finished crawls by
hand: one may hold the only copy of a page that the index still needs.

### Run it on a server without Docker

`engine watch` crawls the sites in `engine/configs/sites.yaml` on their schedule and
updates each site's search index after every crawl. On Ubuntu or Debian, as the user
the service will run as, after [setting up the project](#set-up-the-project):

```bash
cd Cortex/engine
uv sync --frozen
uv run playwright install --with-deps chromium    # the crawler's browser; asks for sudo
sudo apt install tesseract-ocr tesseract-ocr-ben libreoffice-writer libreoffice-calc libreoffice-impress
cp .env.example .env && chmod 600 .env            # then fill in the keys below
```

Without `tesseract-ocr-ben`, Bangla scans are left out.

| For | Needs in `.env` |
|---|---|
| CUET's index (keyword search over web pages) | nothing |
| The indexes of BRUR, CMU and RMSTU (keyword search, web pages and files) | nothing |
| CUET's index by word and by meaning, with its files (`configs/index.cuet.hybrid.yaml`) | `BGE_M3_DIR`; that file says how to set it up |
| BdREN's index | `COHERE_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY` |
| Answers about CUET, BRUR, CMU and RMSTU (`configs/eval.<site>.yaml`) | `LLM_URL`, and `LLM_API_KEY` if that server wants one |
| Answers about BdREN (`configs/eval.bdren.yaml`) | the keys of its index, and `GEMINI_API_KEY` |

BRUR, CMU and RMSTU are off in `configs/sites.yaml`: set `enabled: true` once each
university agrees. Set `enabled: false` in `configs/sites.yaml` for a site whose keys you do not have.
The machine must reach the sites, and huggingface.co the first time it indexes.

Try one site by hand first. A first full crawl of CUET takes a few hours:

```bash
uv run engine refresh cuet
uv run engine ask "When was CUET established?" --index data/index/cuet/live --config configs/eval.cuet.yaml
```

Then let systemd keep it running. Put this in `/etc/systemd/system/cortex.service`,
with your own user and folder:

```ini
[Unit]
Description=Cortex: scheduled crawls and indexing
Wants=network-online.target
After=network-online.target

[Service]
User=cortex
WorkingDirectory=/home/cortex/Cortex/engine
ExecStart=/home/cortex/Cortex/engine/.venv/bin/engine watch
Restart=always
RestartSec=30
KillMode=mixed
TimeoutStopSec=90
OOMPolicy=continue

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now cortex
uv run engine status
```

After every update of the code:

```bash
uv sync --frozen
uv run playwright install --with-deps chromium
sudo systemctl restart cortex
```

To switch CUET to search by word and meaning, set `index: index.cuet.hybrid.yaml` for it in
`configs/sites.yaml`. Then write `uv sync --frozen --extra bge` both here and
at the start: without `--extra bge`, `uv sync` removes what runs its model.

`engine status` exits with 1 when a job failed, is late, or needs a person, so any
monitoring that can run a command can raise the alarm. The output of each site's
latest job is in `data/schedule/`. Back up `data/`: older versions of pages exist
nowhere else. Use one machine per `data/` folder.

---

## Data

### Restore the heavy data

Scraped PDFs, the raw API dump and every crawl run are too large to commit as
loose files. Each website's are committed as **one zip** in
`engine/crawl-archives/`, stored with [Git LFS](https://git-lfs.com). Install
Git LFS before you clone, then:

```bash
git lfs install
git lfs pull

# macOS / Linux
unzip engine/crawl-archives/cuet.zip -d engine/corpus
unzip engine/crawl-archives/bubt.zip -d engine/data/sites     # likewise for each site
```

```powershell
# Windows
Expand-Archive engine/crawl-archives/cuet.zip -DestinationPath engine/corpus
Expand-Archive engine/crawl-archives/bubt.zip -DestinationPath engine/data/sites   # likewise for each site
```

What each zip holds, and how to add to one, is in
[engine/crawl-archives/README.md](engine/crawl-archives/README.md).

The CUET scraper specifications (`CUET_SCRAPER_SPEC.md`,
`CUET_SCRAPER_SPEC_PART2.md`) are not in the repository or the zips. They are
kept locally by the CUET scraper's owner and are gitignored.

### Rebuild the CUET corpus files

`pages.jsonl` and `manifest.json` in `engine/corpus/cuet/` are generated, not
committed. They are rebuilt from the per-portion shards in `_shards/`, which are:

```bash
cd engine
uv run python -m engine.crawler.cuet --stage merge
```

> [!WARNING]
> This also overwrites `documents.jsonl`, which **is** committed and holds the text read
> from CUET's PDFs and Word files. Put it back with `git restore corpus/cuet/documents.jsonl`
> before `--stage combine` or `--stage graph`, and do not commit the overwritten one.

No network, about a second. They are generated because four people each rewrite
them in full, and a committed file that four people rewrite conflicts on every
pull request. See
[the scraper README](engine/src/engine/crawler/cuet/README.md).
