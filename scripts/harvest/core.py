"""Polite fetching, snapshot layout and the record shape shared by all sources.

Layout, under $OUTREMER_HARVEST_DIR (default data/harvest, git-ignored: two
of the sources are non-commercial and this repository is public):

    <source>/<version>/raw/...        what the source served, unchanged
    <source>/<version>/records.jsonl  one normalised record per line, by id
    <source>/<version>/manifest.json  version, licence, checksums, counts
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.robotparser
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "config" / "harvest_sources.json"
STATUS = "unreviewed-candidate"


class HarvestError(RuntimeError):
    """The harvest of one source stopped; what was fetched so far is kept."""


def harvest_dir() -> Path:
    return Path(os.environ.get("OUTREMER_HARVEST_DIR") or ROOT / "data" / "harvest")


def load_config(path: Path = CONFIG) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def file_digest(path: Path, algorithm: str = "sha256") -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_atomic(path: Path, data: bytes) -> None:
    """A file under its final name is complete: resuming relies on that."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    temporary.write_bytes(data)
    temporary.replace(path)


class Fetcher:
    """One request at a time, with a pause, retries and robots.txt."""

    def __init__(self, delay: float = 0.0, *, attempts: int = 4, opener=urlopen, sleeper=time.sleep):
        self.delay, self.attempts = delay, attempts
        self.opener, self.sleeper = opener, sleeper
        self.user_agent = os.environ.get("HARVEST_USER_AGENT") or "research-harvester/1.0"
        self.requests = 0
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}

    def _open(self, url: str) -> bytes:
        for attempt in range(1, self.attempts + 1):
            if self.requests and self.delay:
                self.sleeper(self.delay)
            self.requests += 1
            wait = 5 * 3 ** (attempt - 1)
            try:
                with self.opener(Request(url, headers={"User-Agent": self.user_agent}), timeout=180) as r:
                    return r.read()
            except HTTPError as exc:
                if exc.code < 500 and exc.code not in (408, 429):
                    raise
                retry_after = (exc.headers or {}).get("Retry-After") or ""
                if retry_after.isdigit():
                    wait = max(wait, int(retry_after))
                error = f"HTTP {exc.code}"
            except (URLError, TimeoutError, ConnectionError) as exc:
                error = str(exc)
            if attempt < self.attempts:
                self.sleeper(wait)
        raise HarvestError(f"{url}: {error} after {self.attempts} attempts")

    def _allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        host = f"{parts.scheme}://{parts.netloc}"
        if host not in self._robots:
            parser = urllib.robotparser.RobotFileParser()
            try:
                parser.parse(self._open(host + "/robots.txt").decode("utf-8", "replace").splitlines())
            except HTTPError as exc:
                # No robots.txt means no restriction; "you may not read it" does not.
                parser.parse([] if exc.code in (404, 410) else ["User-agent: *", "Disallow: /"])
            self._robots[host] = parser
        return self._robots[host].can_fetch(self.user_agent, url)

    def get(self, url: str, *, crawl: bool = False) -> bytes:
        """``crawl``: page-by-page harvesting, which robots.txt governs."""
        if crawl and not self._allowed(url):
            raise HarvestError(f"robots.txt forbids {url}")
        try:
            return self._open(url)
        except HTTPError as exc:
            if crawl and exc.code in (404, 410):
                raise
            raise HarvestError(f"{url}: HTTP {exc.code}") from exc


def download(fetcher: Fetcher, spec: dict, raw: Path) -> Path:
    """Fetch one pinned file, or keep the copy that already matches its checksum."""
    target = raw / spec["name"]
    algorithm = "sha256" if "sha256" in spec else "md5"
    if target.exists() and file_digest(target, algorithm) == spec[algorithm]:
        return target
    data = fetcher.get(spec["url"])
    actual = hashlib.new(algorithm, data).hexdigest()
    if actual != spec[algorithm]:
        raise HarvestError(f"{spec['url']}: {algorithm} {actual}, expected {spec[algorithm]}")
    write_atomic(target, data)
    return target


@dataclass
class Snapshot:
    """Where one version of one source lives, and whether it is all there."""

    source_id: str
    version: str
    config: dict
    fetcher: Fetcher
    limit: int | None = None
    complete: bool = True
    notes: list[str] = field(default_factory=list)

    @property
    def path(self) -> Path:
        return harvest_dir() / self.source_id / self.version

    @property
    def raw(self) -> Path:
        return self.path / "raw"

    def cut(self, items: list) -> list:
        """Apply --limit, and remember that the snapshot is partial."""
        if self.limit is not None and len(items) > self.limit:
            self.complete = False
            return items[: self.limit]
        return items


def read_manifest(path: Path) -> dict | None:
    manifest = path / "manifest.json"
    return json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else None


def crawl_version(source_id: str, *, refresh: bool = False, today: date | None = None) -> str:
    """Crawled sources have no version of their own: the start date names one.

    An unfinished snapshot is continued under its own date; a finished one is
    kept until ``refresh`` asks for a new one.
    """
    base = harvest_dir() / source_id
    dates = sorted(p.name for p in base.glob("20??-??-??") if p.is_dir()) if base.exists() else []
    if dates:
        manifest = read_manifest(base / dates[-1])
        if not (manifest and manifest["complete"] and refresh):
            return dates[-1]
    return (today or date.today()).isoformat()


# ── Records ──────────────────────────────────────────────────────────────────

LIFESPAN = 80  # assumed when only a birth or only a death is known


def year(value: str | None) -> int | None:
    """The year of an ISO-like date ("1258-08-31", "0641"); None if there is none."""
    match = re.match(r"\s*(\d{3,4})(?!\d)", value or "")
    return int(match.group(1)) if match else None


def years(start: int | None, end: int | None, basis: str) -> dict | None:
    if start is None and end is None:
        return None
    start, end = (end if start is None else start), (start if end is None else end)
    return {"not_before": min(start, end), "not_after": max(start, end), "basis": basis}


def lifetime(birth: int | None, death: int | None) -> dict | None:
    """Years a person can have been alive; one missing end is estimated."""
    if birth is not None and death is not None:
        return years(birth, death, "birth-death")
    if death is not None:
        return years(max(death - LIFESPAN, 1), death, f"death, birth assumed {LIFESPAN} years earlier")
    if birth is not None:
        return years(birth, birth + LIFESPAN, f"birth, death assumed {LIFESPAN} years later")
    return None


def in_period(dates: dict | None, period: dict) -> bool | None:
    """Overlap with the project period; None when the source gives no date."""
    if not dates:
        return None
    return dates["not_before"] <= period["not_after"] and dates["not_after"] >= period["not_before"]


def name(text: str | None, lang: str | None = None) -> dict | None:
    text = " ".join((text or "").split())
    return {"text": text, "lang": lang} if text else None


def record(source_id: str, local_id: str, kind: str, uri: str | None, label: str | None, *,
           names: Iterable[dict | None] = (), dates: dict | None = None, **extra) -> dict:
    """A source-local candidate. It asserts nothing about the authority file."""
    unique = list({(n["text"], n["lang"]): n for n in names if n}.values())
    return {
        "id": f"{source_id}:{local_id}", "source": source_id, "type": kind, "source_uri": uri,
        "label": " ".join((label or "").split()) or (unique[0]["text"] if unique else None),
        "names": unique, "dates": dates,
        **{k: v for k, v in extra.items() if v not in (None, "", [], {})},
        "status": STATUS,
    }


def write_records(snapshot: Snapshot, records: Iterable[dict], source: dict, period: dict) -> dict:
    """Write records.jsonl (sorted, reproducible) and the manifest that vouches for it."""
    by_id: dict[str, dict] = {}
    for item in records:
        if item["id"] in by_id:
            raise HarvestError(f"duplicate record id {item['id']}")
        by_id[item["id"]] = {**item, "in_period": in_period(item["dates"], period)}
    if not by_id:
        raise HarvestError(f"{snapshot.source_id}: no records — refusing to write an empty snapshot")
    ordered = [by_id[key] for key in sorted(by_id)]
    body = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in ordered).encode()
    write_atomic(snapshot.path / "records.jsonl", body)

    raw_files = sorted(p for p in snapshot.raw.rglob("*") if p.is_file() and ".git" not in p.parts
                       and p.suffix != ".part")
    listing = "".join(f"{file_digest(p)}  {p.relative_to(snapshot.raw).as_posix()}\n" for p in raw_files).encode()
    write_atomic(snapshot.path / "raw.sha256", listing)
    in_scope = Counter({True: "yes", False: "no", None: "undated"}[r["in_period"]] for r in ordered)
    manifest = {
        "source": snapshot.source_id, "name": source["name"], "version": snapshot.version,
        "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "complete": snapshot.complete, "notes": snapshot.notes,
        "licence": source["licensing"]["data_content"], "attribution": source["licensing"]["attribution"],
        "permitted_operations": source["permitted_operations"],
        "records": dict(sorted(Counter(r["type"] for r in ordered).items())),
        "in_period": dict(sorted(in_scope.items())), "period": period,
        "raw_files": len(raw_files), "raw_listing_sha256": hashlib.sha256(listing).hexdigest(),
        "records_sha256": hashlib.sha256(body).hexdigest(),
    }
    write_atomic(snapshot.path / "manifest.json",
                 (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())
    return manifest
