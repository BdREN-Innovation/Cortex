"""engine crawl | extract | index | ask | eval

Given to you, and deliberately thin: each command parses arguments, loads a
YAML config, and hands both to one team's package. No business logic lives
here, so the CLI never becomes a fourth thing to own.

It is also deliberately incurious about your design. Command-line overrides are
merged into the config dict and passed to your `from_dict`, rather than being
poked into named dataclass fields — so renaming a config key is a change in one
place, yours, not a change here as well. Nothing in this file constrains what
you call your providers, your backends or your metrics.

What it does still touch, and the only places a change of yours could reach it:

  * the frozen contracts — Answer, Citation, RunReport
  * each config class's `from_dict`
  * a handful of config KEY names, when a command-line flag overrides one:
    `site`, `max_pages`, `min_text_chars`, `embedding_provider`, and the
    nested `rag` block. Rename one of those in your YAML and you will want to
    rename it here too.

If you do need to change it: it is shared, so all three teams review it.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import yaml

DEFAULT_DATA_ROOT = "data"


def _load_yaml(path: str | Path) -> dict:
    path = Path(path)
    if not path.exists():
        raise SystemExit(f"Config not found: {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _overrides(**kwargs) -> dict:
    """Only the flags the user actually passed, so an unset flag never
    overwrites a value from the config file with a default."""
    return {key: value for key, value in kwargs.items() if value is not None and value != ""}


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)-7s %(name)s: %(message)s",
    )


# ── crawl ──────────────────────────────────────────────────────────────────
def cmd_crawl(args: argparse.Namespace) -> int:
    from engine.crawler.pipeline import CrawlConfig, crawl

    if args.url:
        config = CrawlConfig.from_url(args.url)
    else:
        config = CrawlConfig.from_dict(_load_yaml(args.config))
    if args.site:
        config.site = args.site
    if args.max_pages:
        config.max_pages = args.max_pages

    out_dir = crawl(config, out_root=args.data_root)
    print(f"\npages    -> {out_dir / 'pages.jsonl'}")
    print(f"manifest -> {out_dir / 'manifest.json'}")
    print(f"\nnext: engine extract --run {out_dir}")
    return 0


# ── scheduled crawls ───────────────────────────────────────────────────────
def cmd_watch(args: argparse.Namespace) -> int:
    from engine.scheduler import Busy, watch

    if not args.verbose:
        logging.getLogger("engine").setLevel(logging.INFO)
    try:
        watch(args.sites, args.data_root, parallel=args.parallel, once=args.once)
    except Busy:
        print("engine watch is already running for this data folder", file=sys.stderr)
        return 1
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    from engine.scheduler import Busy, Store, load_sites, run

    sites = load_sites(args.sites)
    if args.site not in sites:
        print(f"no site {args.site!r} in {args.sites}; it has {', '.join(sites)}", file=sys.stderr)
        return 1

    site = sites[args.site]
    if args.kind:
        kinds = [args.kind]
    elif args.rebuild or args.allow_removals:
        kinds = ["index"]
    else:
        crawled = Store(args.data_root).get(site.name, "full").succeeded
        kinds = ["quick" if site.quick_pages and crawled else "full"]
        kinds += ["index"] if site.index else []

    for kind in kinds:
        try:
            job = run(site, kind, args.data_root, args.rebuild, args.allow_removals)
        except Busy:
            print(f"{site.name} has a job running right now", file=sys.stderr)
            return 1

        if job.error:
            print(f"\n{site.name}: {kind} failed: {job.error}", file=sys.stderr)
            return 1
        print(f"\n{site.name}: {kind} done: {job.summary}")
        if job.warning:
            print(f"WARNING {job.warning}")
        if kind == "index":
            print(f"index -> {Path(args.data_root) / 'index' / site.name / 'live'}")
        else:
            print(f"run -> {Path(args.data_root) / 'sites' / site.name / job.run_id}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from engine.scheduler import load_sites, status

    report, healthy = status(load_sites(args.sites), args.data_root)
    print(report)
    return 0 if healthy else 1


# ── history ────────────────────────────────────────────────────────────────
def cmd_history(args: argparse.Namespace) -> int:
    from engine.crawler import versions
    from engine.crawler.pipeline import site_name

    site_dir = Path(args.data_root) / "sites" / (args.site or site_name(args.url))
    found = versions.history(site_dir, args.url)

    if not found:
        print(f"no capture of {args.url} under {site_dir}")
        return 1

    for version in found:
        print(f"version {version.number}")
        print(f"  first captured  {version.first_seen}  in {version.first_run_id}")
        print(f"  last confirmed  {version.last_seen}  in {version.last_run_id}")
        print(f"  saved copy      {site_dir / version.last_run_id / version.content_path}")
    return 0


# ── extract ────────────────────────────────────────────────────────────────
def cmd_extract(args: argparse.Namespace) -> int:
    from engine.knowledge.documents import ExtractConfig, extract_documents

    payload = _load_yaml(args.config) if args.config else {}
    if args.min_text_chars is not None:
        payload["min_text_chars"] = args.min_text_chars

    out_path = extract_documents(args.run, ExtractConfig.from_dict(payload), args.out)
    print(f"\ndocuments -> {out_path}")
    print(f"\nnext: engine index --documents {out_path}")
    return 0


# ── index ──────────────────────────────────────────────────────────────────
def cmd_index(args: argparse.Namespace) -> int:
    from engine.knowledge.indexer import IndexConfig, build_index

    payload = _load_yaml(args.config) if args.config else {}
    if args.site:
        payload["site"] = args.site
    if args.provider:
        payload["embedding_provider"] = args.provider

    config = IndexConfig.from_dict(payload)
    index_dir = build_index(args.documents, out_root=args.data_root, config=config)
    print(f"\nindex -> {index_dir}")
    return 0


def _past_fetcher(args: argparse.Namespace, name: str, boosted):
    """How to fetch older items for a question, if this site may be crawled from here."""
    from engine.knowledge.recent_first import Listed
    from engine.knowledge.retriever import load_retriever
    from engine.scheduler import fetch_past, load_sites

    live = Path(args.data_root) / "index" / name / "live"
    if args.no_fetch or not Path(args.sites).is_file():
        return None
    if Path(args.index).resolve() != live.resolve():
        return None
    try:
        site = load_sites(args.sites).get(name)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, yaml.YAMLError) as exc:
        print(f"older items cannot be fetched, {args.sites}: {exc}", file=sys.stderr)
        return None
    if not site or not site.enabled or not site.index:
        return None

    def fetch(items):
        wanted = {item.meta["url"]: item.meta["parent_url"] for item in items}
        print(f"Fetching {len(wanted)} older item(s) from the site...", file=sys.stderr)
        came = fetch_past(site, wanted, args.data_root)
        # The list anew either way: an item may have turned out to be private.
        fresh = boosted(load_retriever(args.index)) if came else None
        return fresh, Listed.beside(args.index, name)

    return fetch


# ── ask ────────────────────────────────────────────────────────────────────
def cmd_ask(args: argparse.Namespace) -> int:
    from engine.knowledge.graph_answers import GraphAnswers
    from engine.knowledge.graph_boost import with_boost
    from engine.knowledge.rag import RagConfig
    from engine.knowledge.recent_first import Listed, answer_recent_first
    from engine.knowledge.retriever import SparseRetriever, load_retriever

    if not args.index and not args.graph:
        raise SystemExit("engine ask needs --index, --graph, or both")

    payload = _load_yaml(args.config) if args.config else {}
    # An eval config keeps these under `rag:`; a bare rag config is fine too.
    payload = dict(payload.get("rag") or payload)
    payload.update(_overrides(provider=args.provider, model=args.model, top_k=args.top_k))

    config = RagConfig.from_dict(payload)
    retriever = load_retriever(args.index) if args.index else None
    graph = GraphAnswers.open(args.graph) if args.graph else None
    if retriever and payload.get("provider", "") in ("", "extractive"):
        print(
            "No model is used: this is the passage that matches best, not a checked answer. "
            "For answers pass --config configs/eval.<site>.yaml",
            file=sys.stderr,
        )
        if isinstance(retriever, SparseRetriever):
            # Otherwise any passage with one word of the question would count.
            payload.setdefault("min_coverage", 0.5)
            config = RagConfig.from_dict(payload)

    def boosted(retriever):
        if retriever and graph and config.graph_boost:
            return with_boost(retriever, graph, config.graph_boost)
        return retriever

    listed = Listed.beside(args.index, retriever.university_id) if retriever else None
    result = answer_recent_first(
        args.question,
        boosted(retriever),
        config,
        graph=graph,
        listed=listed,
        fetch=_past_fetcher(args, retriever.university_id, boosted) if listed else None,
    )

    if args.pictures and args.index:
        from engine.knowledge.pictures import add_pictures

        add_pictures(result, args.index, args.data_root)

    print(f"\n{result.text}\n")
    if result.citations:
        print("Sources:")
        for position, citation in enumerate(result.citations, start=1):
            # Most files have the page that lists them in place of sections.
            sections = [part for part in citation.section_path if part != citation.listed_on]
            where = " > ".join(sections) or citation.title
            print(f"  [{position}] {where or citation.canonical_url}")
            posted = f"  (posted {citation.published})" if citation.published else ""
            first, last = citation.page_start, citation.page_end
            pages = f"  (page {first})" if first else ""
            if last > first > 0:
                pages = f"  (pages {first}-{last})"
            print(f"      {citation.link}{pages}{posted}")
            if citation.listed_on:
                print(f"      listed on: {citation.listed_on}")
            for picture in citation.pictures:
                print(f"      picture: {picture}")
    if result.from_past:
        print("\nThis comes from an older item, not from the latest ones.")
    if result.related:
        print("Older items that may help, not in the knowledge base:")
        for item in result.related:
            print(f"  {item.published or 'no date':<10}  {item.title}")
            print(f"      {item.canonical_url}")
    found = f"{len(result.retrieved_chunk_ids)} chunks retrieved"
    if result.provider == "graph":
        found = "from the graph"
    print(f"\n({result.latency_ms} ms, {found})")
    return 0


# ── eval ───────────────────────────────────────────────────────────────────
def cmd_eval(args: argparse.Namespace) -> int:
    from engine.evaluation.dataset import load_dataset
    from engine.evaluation.report import write_report
    from engine.evaluation.runner import EvalConfig, run_evaluation
    from engine.knowledge.graph_answers import GraphAnswers
    from engine.knowledge.graph_boost import with_boost
    from engine.knowledge.retriever import load_retriever

    payload = _load_yaml(args.config) if args.config else {}
    # Merged into the nested rag block rather than assigned to attributes, so
    # EvalConfig and RagConfig stay free to change shape.
    rag_overrides = _overrides(provider=args.provider, model=args.model)
    if rag_overrides:
        payload["rag"] = {**payload.get("rag", {}), **rag_overrides}

    config = EvalConfig.from_dict(payload)
    cases = load_dataset(args.dataset)
    retriever = load_retriever(args.index)
    if args.graph and config.rag and config.rag.graph_boost:
        retriever = with_boost(retriever, GraphAnswers.open(args.graph), config.rag.graph_boost)

    report = run_evaluation(
        cases,
        retriever,
        config,
        dataset_name=str(args.dataset),
        index_id=getattr(retriever, "index_id", ""),
    )
    out_dir = Path(args.data_root) / "runs" / report.run_id
    write_report(report, out_dir)

    # Whatever aggregates the evaluation team decided to produce. This does not
    # know or care what the metrics are called.
    print()
    for key, value in report.aggregate.items():
        shown = f"{value:.3f}" if isinstance(value, float) else value
        print(f"  {key:<28} {shown}")
    print(f"\nreport -> {out_dir}")

    if errors := [result for result in report.results if not result.metrics]:
        print(
            f"\nerror: {len(errors)} of {len(report.results)} questions were not answered at all, "
            f"so the numbers say little. The first: {errors[0].failure_reason}",
            file=sys.stderr,
        )
        return 2

    # Non-zero exit lets CI gate on a regression. Which metric gates the build
    # is named on the command line, so it is not fixed here either.
    if args.gate_metric and args.gate_min is not None:
        actual = report.aggregate.get(args.gate_metric)
        if actual is None:
            print(f"\nerror: no aggregate called {args.gate_metric!r}", file=sys.stderr)
            return 2
        if actual < args.gate_min:
            print(
                f"\nFAIL: {args.gate_metric} {actual} is below {args.gate_min}",
                file=sys.stderr,
            )
            return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="engine", description=__doc__.splitlines()[0])
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--data-root", default=DEFAULT_DATA_ROOT, help="where artifacts are written"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    crawl = sub.add_parser("crawl", help="capture a site: raw bytes + pages.jsonl")
    source = crawl.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", help="configs/crawl.<site>.yaml")
    source.add_argument("--url", help="crawl a site with default settings, no config needed")
    crawl.add_argument("--site", help="override the site name in the config")
    crawl.add_argument("--max-pages", type=int, help="override the page budget")
    crawl.set_defaults(func=cmd_crawl)

    watch = sub.add_parser("watch", help="keep every listed site up to date, until stopped")
    watch.add_argument("--parallel", type=int, default=2, help="sites to crawl at once")
    watch.add_argument("--once", action="store_true", help="run what is due now, then exit")
    watch.set_defaults(func=cmd_watch)

    refresh = sub.add_parser("refresh", help="update one listed site right now")
    refresh.add_argument("site")
    refresh.add_argument(
        "--kind",
        choices=["quick", "full", "index"],
        help="do only this; default: a quick crawl if possible, then the index",
    )
    refresh.add_argument(
        "--rebuild", action="store_true", help="index: read every saved page and file again"
    )
    refresh.add_argument(
        "--allow-removals",
        action="store_true",
        help="index: accept that a large part of the site is gone",
    )
    refresh.set_defaults(func=cmd_refresh)

    status = sub.add_parser("status", help="scheduled crawls: last, next and failing")
    status.set_defaults(func=cmd_status)

    for command in (watch, refresh, status):
        command.add_argument("--sites", default="configs/sites.yaml", help="the site list")

    history = sub.add_parser("history", help="every captured version of one page or file")
    history.add_argument("url")
    history.add_argument("--site", help="folder under data/sites, if not named after the domain")
    history.set_defaults(func=cmd_history)

    extract = sub.add_parser(
        "extract", help="turn a crawl run's captured bytes into documents.jsonl"
    )
    extract.add_argument("--run", required=True, help="a data/sites/<site>/<run> directory")
    extract.add_argument("--config", help="configs/extract.<site>.yaml")
    extract.add_argument("--out", help="defaults to documents.jsonl inside the run directory")
    extract.add_argument("--min-text-chars", type=int, help="override the thin-page threshold")
    extract.set_defaults(func=cmd_extract)

    index = sub.add_parser("index", help="build a vector index from documents.jsonl")
    index.add_argument("--documents", required=True, help="path to documents.jsonl")
    index.add_argument("--config", help="configs/index.yaml")
    index.add_argument("--site")
    index.add_argument("--provider", help="embedding provider, overrides the config")
    index.set_defaults(func=cmd_index)

    ask = sub.add_parser("ask", help="ask the knowledge base a question")
    ask.add_argument("question")
    ask.add_argument("--index", help="path to an index directory")
    ask.add_argument("--graph", help="a graph.sqlite, for people, departments and file labels")
    ask.add_argument("--sites", default="configs/sites.yaml", help="the site list")
    ask.add_argument(
        "--no-fetch", action="store_true", help="do not download older items a question needs"
    )
    ask.add_argument(
        "--pictures",
        action="store_true",
        help="save a picture of each PDF page the answer comes from, in <data root>/pictures",
    )
    ask.add_argument("--config", help="configs/eval.<site>.yaml, for the rag settings")
    ask.add_argument("--provider", help="generation provider, overrides the config")
    ask.add_argument("--model", help="overrides the config")
    ask.add_argument("--top-k", type=int, help="overrides the config")
    ask.set_defaults(func=cmd_ask)

    evaluate = sub.add_parser("eval", help="score the system against a golden dataset")
    evaluate.add_argument("--dataset", required=True, help="datasets/<site>/golden.v1.yaml")
    evaluate.add_argument("--index", required=True)
    evaluate.add_argument("--graph", help="a graph.sqlite, for rag.graph_boost")
    evaluate.add_argument("--config", help="configs/eval.yaml")
    evaluate.add_argument("--provider", help="generation provider, overrides the config")
    evaluate.add_argument("--model", help="overrides the config")
    evaluate.add_argument("--gate-metric", help="name of an aggregate to gate on, e.g. in CI")
    evaluate.add_argument("--gate-min", type=float, help="exit 1 when --gate-metric is below this")
    evaluate.set_defaults(func=cmd_eval)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _setup_logging(args.verbose)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
