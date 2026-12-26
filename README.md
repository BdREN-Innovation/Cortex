# Cortex

Give it a university's web address. Cortex crawls the site, builds a searchable
knowledge base from its pages and files, keeps that up to date in the background,
and answers questions about it with links to the sources.

| Site | Status |
|---|---|
| cuet.ac.bd, bdren.net.bd | on |
| brur.ac.bd, cmu.edu.bd, rmstu.ac.bd | set up, off until each university agrees |

Questions are asked with a command. There is no web page or API yet.

## Deploy

You need a server with Docker and its Compose plugin, about 8 GB of memory, 5 GB of disk for the
images, and more for the data. No model runs on it: embeddings and answers come from outside
services, through API keys.

**1. Get the code**

```bash
GIT_LFS_SKIP_SMUDGE=1 git clone https://github.com/BdREN-Innovation/Cortex.git
cd Cortex/engine
cp .env.example .env && chmod 600 .env
```

**2. Fill in `.env`**

| Key | For |
|---|---|
| `COHERE_API_KEY` | embeddings |
| `LLM_URL`, `LLM_API_KEY` | the model that writes the answers: a vLLM-style server, its address usually ending in `/v1` |
| `GEMINI_API_KEY` | answers about BdREN only |
| `QDRANT_API_KEY` | the vector database that comes with this. Make one up: `openssl rand -hex 32` |

The model's name is `rag.model` in `configs/eval.<site>.yaml`.

**3. Choose the sites** in `configs/sites.api.yaml`. Those with `enabled: false` are off. The others are
crawled **as soon as the service starts**.

**4. Start**

```bash
docker compose up -d --build
docker compose exec worker engine status
```

The first crawl of CUET takes a few hours. A site can be asked about once `status` shows a
success for its `index`.

> [!NOTE]
> The indexed text and the questions go to Cohere, and each question with the
> passages that match it goes to the model (Google for BdREN). For BRUR, CMU and RMSTU that includes
> published clearance letters with passport and national ID numbers and birth dates. For CUET and BdREN such letters are withheld.

## Use

Run these in `engine/`:

| To | Command |
|---|---|
| Ask | `docker compose exec worker engine ask "When was CUET established?" --index data/index/cuet/live --config configs/eval.cuet.yaml` |
| See what ran and what failed | `docker compose exec worker engine status` |
| Update one site now | `docker compose exec worker engine refresh cuet` |
| See every version of a page | `docker compose exec worker engine history <url>` |
| Update the code | `GIT_LFS_SKIP_SMUDGE=1 git pull --rebase --autostash && docker compose up -d --build` |
| Stop, keeping the data | `docker compose down` |

`docker compose down -v` deletes all data. [Backups](DEVELOPMENT.md#backups) are worth setting up.

## Stored data

Each site has its own folder, `data/sites/<site>/`, with one dated folder for each crawl.

| Data | Kept |
|---|---|
| Every version of a page or file that a crawl saw | for good. Nothing deletes them |
| Search index | the current one and the one before it |

Unchanged pages take no extra space. A first full crawl took 139 MB for BRUR and 94 MB for RMSTU.
Notices, news and events older than 31 days are not downloaded until a question needs them.
More in [Storage details](DEVELOPMENT.md#storage-details).

## Crawling responsibly

Switch a university on only once it has agreed to regular crawls. Keep `obey_robots: true` and
at least one second between requests. Never crawl anything behind a login.

## More

- [DEVELOPMENT.md](DEVELOPMENT.md): setup, commands, code structure, adding a university, running without Docker
- [DATA_GUIDE.md](DATA_GUIDE.md): the scraped data
- [RESPONSIBILITIES.md](RESPONSIBILITIES.md): who owns what

## License

See [LICENSE](LICENSE).
