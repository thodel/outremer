#!/usr/bin/env python3
"""Harvest the licensed external databases, one after the other.

    python -m scripts.harvest run                     all sources, in config order
    python -m scripts.harvest run --source fordham    one source
    python -m scripts.harvest run --limit 3           a smoke run of the crawled ones
    python -m scripts.harvest normalise --source himme    records from what is there
    python -m scripts.harvest status                  what has been harvested
    python -m scripts.harvest check-updates           is there a newer release upstream?

Harvested records are unreviewed candidates. Nothing here writes to the
authority file or to site/.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from urllib.error import HTTPError

from scripts.harvest.core import (
    Fetcher,
    HarvestError,
    Snapshot,
    harvest_dir,
    load_config,
    write_records,
)
from scripts.harvest.sources import SOURCES, Syriaca
from scripts.source_registry import SourcePolicyError, require_operation

logger = logging.getLogger("harvest")


def harvest(source_id: str, config: dict, *, fetch: bool = True, limit: int | None = None,
            refresh: bool = False, fetcher: Fetcher | None = None) -> dict:
    """Fetch (unless told not to) and normalise one source; the registry decides if it may."""
    if fetch:
        require_operation(source_id, "snapshot")
    registered = require_operation(source_id, "transform")
    source, settings = SOURCES[source_id], config["sources"][source_id]
    snapshot = Snapshot(source_id, source.version(settings, refresh=refresh), settings,
                        fetcher or Fetcher(settings.get("delay_seconds", 0)), limit)
    if fetch:
        source.fetch(snapshot)
    return write_records(snapshot, source.records(snapshot), registered, config["period"])


def check_updates(config: dict, fetcher: Fetcher) -> list[str]:
    lines = []
    for source_id in config["order"]:
        settings = config["sources"][source_id]
        if "zenodo_concept" in settings:
            latest = json.loads(fetcher.get(f"https://zenodo.org/api/records/{settings['zenodo_concept']}"))["id"]
            pinned = settings["zenodo_record"]
        elif source_id == "syriaca" or "github" in settings:
            repository = settings.get("github") or Syriaca.pin()["repository"].split("github.com/")[1].removesuffix(".git")
            latest = json.loads(fetcher.get(f"https://api.github.com/repos/{repository}/commits?per_page=1"))[0]["sha"]
            pinned = settings.get("version") or Syriaca.pin()["commit"]
        else:
            lines.append(f"{source_id}: crawled, no version upstream; `run --refresh` takes a new snapshot")
            continue
        lines.append(f"{source_id}: " + ("current" if str(latest) == str(pinned) else f"newer upstream: {latest} (pinned {pinned})"))
    return lines


def status() -> list[str]:
    lines = []
    for path in sorted(harvest_dir().glob("*/*/manifest.json")):
        m = json.loads(path.read_text(encoding="utf-8"))
        lines.append(f"{m['source']} {m['version'][:12]} {'complete' if m['complete'] else 'PARTIAL'} "
                     f"{m['records']} in period {m['in_period']} {m['written_at']}")
        lines += [f"    {note}" for note in m["notes"]]
    return lines or [f"nothing harvested in {harvest_dir()}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "normalise", "status", "check-updates"))
    parser.add_argument("--source", action="append", choices=sorted(SOURCES), help="repeatable; default: all")
    parser.add_argument("--limit", type=int, help="pages and records per crawled source, for a smoke run")
    parser.add_argument("--refresh", action="store_true", help="start a new snapshot of a finished crawl")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = load_config()
    if args.command == "status":
        print("\n".join(status()))
        return 0
    if args.command == "check-updates":
        print("\n".join(check_updates(config, Fetcher(1))))
        return 0
    failed = []
    for source_id in [s for s in config["order"] if not args.source or s in args.source]:
        logger.info("%s: start", source_id)
        try:
            m = harvest(source_id, config, fetch=args.command == "run", limit=args.limit, refresh=args.refresh)
            logger.info("%s: %s %s, in period %s", source_id, "complete" if m["complete"] else "PARTIAL",
                        m["records"], m["in_period"])
        except (HarvestError, SourcePolicyError, HTTPError, OSError, ValueError, KeyError) as exc:
            # One dead server must not cost the sources after it.
            logger.error("%s: %s: %s", source_id, type(exc).__name__, exc)
            failed.append(source_id)
    if failed:
        logger.error("failed: %s (run again to continue)", ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
