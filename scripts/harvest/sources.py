"""One class per database: ``fetch`` fills raw/, ``records`` reads only raw/."""
from __future__ import annotations

import csv
import html
import io
import json
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from pathlib import Path
from urllib.error import HTTPError

from scripts.harvest.core import (
    HarvestError,
    Snapshot,
    crawl_version,
    download,
    lifetime,
    name,
    record,
    write_atomic,
    year,
    years,
)
from scripts.integrations.syriaca_tei import verify_checkout

ROOT = Path(__file__).resolve().parents[2]
XML = "{http://www.w3.org/XML/1998/namespace}"
NS = {"t": "http://www.tei-c.org/ns/1.0", "x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
csv.field_size_limit(1 << 28)


class Source:
    """Pinned downloads by default; crawled sources override version and fetch."""

    id = ""

    def version(self, config: dict, *, refresh: bool = False) -> str:
        return config["version"]

    def fetch(self, snap: Snapshot) -> None:
        for spec in snap.config["files"]:
            download(snap.fetcher, spec, snap.raw)

    def records(self, snap: Snapshot) -> Iterator[dict]:
        raise NotImplementedError


# ── Fordham: Independent Crusaders ───────────────────────────────────────────

def read_xlsx(path: Path) -> list[dict[str, str]]:
    """First sheet as dicts. Enough of the format for a plain table, no dependency."""
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("x:si", NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{NS['x']}}}t")))
        sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    rows = []
    for row in sheet.iter(f"{{{NS['x']}}}row"):
        cells = {}
        for c in row.findall("x:c", NS):
            value = c.find("x:v", NS)
            if c.get("t") == "inlineStr":
                text = "".join(t.text or "" for t in c.iter(f"{{{NS['x']}}}t"))
            elif value is None:
                continue
            else:
                text = shared[int(value.text)] if c.get("t") == "s" else value.text or ""
            cells[re.match(r"[A-Z]+", c.get("r")).group()] = text.strip()
        rows.append(cells)
    header = {column: title for column, title in rows[0].items() if title}
    return [{title: row.get(column, "") for column, title in header.items()} for row in rows[1:] if any(row.values())]


class Fordham(Source):
    id = "fordham"

    def records(self, snap):
        used: dict[str, int] = {}
        for row in read_xlsx(snap.raw / snap.config["files"][0]["name"]):
            # "1100x1129" is the dataset's notation for a range.
            found = [int(y) for y in re.findall(r"(?<!\d)1[01]\d\d(?!\d)", row["date"])]
            used[row["Item"]] = used.get(row["Item"], 0) + 1
            repeat = used[row["Item"]]  # item 180 is given to two different persons
            place = {"lat": row["lat"], "lon": row["lon"]} if row["lat"] and row["lon"] else None
            yield record(
                self.id, row["Item"] + (f"-{repeat}" if repeat > 1 else ""), "person", None, row["Name"], names=[name(row["Name"], "en")],
                dates=years(min(found), max(found), "journey") if found else None,
                date_text=row["date"], role=row["status name"], description=row["info"],
                home_coordinates=place, bibliography=row["Bibliography"], primary_source=row["Primary Source"],
            )


# ── Srophe TEI, shared by Syriaca.org and HIMME ──────────────────────────────

def _text(element: ET.Element | None) -> str:
    return " ".join("".join(element.itertext()).split()) if element is not None else ""


def _span(element: ET.Element) -> list[int]:
    """Years on the element (HIMME) or on a <date> inside it (Syriaca.org)."""
    keys = ("when", "notBefore", "notAfter", "from", "to")
    return [y for e in (element, *element.iterfind(".//t:date", NS))
            for k in keys if (y := year(e.get(k))) is not None]


def tei_names(entity: ET.Element, tag: str) -> list[dict | None]:
    out = []
    for element in entity.findall(f"t:{tag}", NS):
        segments = element.findall("t:choice/t:seg", NS)
        for part in segments or [element]:
            out.append(name(_text(part), part.get(f"{XML}lang") or element.get(f"{XML}lang")))
    return out


def tei_life(person: ET.Element) -> dict | None:
    born, died = (
        [y for e in person.findall(f"t:{tag}", NS) for y in _span(e)] for tag in ("birth", "death"))
    if born or died:
        return lifetime(min(born) if born else None, max(died) if died else None)
    active = [y for tag in ("floruit", "state") for e in person.findall(f"t:{tag}", NS) for y in _span(e)]
    return years(min(active), max(active), "floruit or office") if active else None


def tei_links(entity: ET.Element) -> list[str]:
    """Identifiers in other authorities, wherever the record states them."""
    known = ("wikidata.org", "wikipedia.org", "viaf.org", "pleiades.stoa.org", "syriaca.org", "d-nb.info")
    found = set()
    for element in entity.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "idno":
            found.add((element.text or "").strip())
        elif tag == "ptr":
            found.add(element.get("target") or "")
    return sorted(u for u in found if u.startswith("http") and any(k in u for k in known))


# ── Syriaca.org: persons and SPEAR factoids ──────────────────────────────────

class Syriaca(Source):
    id = "syriaca"

    @staticmethod
    def pin() -> dict:
        return json.loads((ROOT / "config" / "syriaca_snapshot.json").read_text(encoding="utf-8"))

    def version(self, config, *, refresh=False):
        return self.pin()["commit"]

    def fetch(self, snap):
        pin, checkout = self.pin(), snap.raw / "checkout"
        if not (checkout / ".git").exists():
            checkout.mkdir(parents=True, exist_ok=True)
            self._git(checkout, "init", "-q")
            self._git(checkout, "remote", "add", "origin", pin["repository"])
        self._git(checkout, "sparse-checkout", "set", "--no-cone", *(f"/{p}/" for p in pin["paths"]))
        self._git(checkout, "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", pin["commit"])
        self._git(checkout, "checkout", "-q", "--detach", pin["commit"])

    @staticmethod
    def _git(checkout: Path, *args: str) -> None:
        result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True)
        if result.returncode:
            raise HarvestError(f"git {args[0]}: {result.stderr.strip()[-300:]}")

    def records(self, snap):
        checkout = snap.raw / "checkout"
        verify_checkout(checkout, self.pin()["commit"])
        labels: dict[str, str] = {}
        for path in sorted((checkout / "data/persons/tei").glob("*.xml")):
            root = ET.parse(path).getroot()
            person, kind = root.find(".//t:text//t:person", NS), "person"
            if person is None:
                person, kind = root.find(".//t:text//t:personGrp", NS), "group"
            if person is None:
                raise HarvestError(f"syriaca: neither person nor personGrp in {path.name}")
            uri = f"http://syriaca.org/person/{path.stem}"
            names = tei_names(person, "persName")
            licence = root.find(".//t:availability/t:licence", NS)
            item = record(
                self.id, f"person/{path.stem}", kind, uri,
                next((n["text"] for n in names if n and (n["lang"] or "").startswith("en")), None), names=names, dates=tei_life(person),
                same_as=[u for u in tei_links(person) if u != uri],
                licence=licence.get("target") if licence is not None else None,
                third_party_material="copyrighted material" in _text(licence).casefold() or None,
            )
            labels[uri] = item["label"]
            yield item
        for path in sorted((checkout / "data/spear/tei").glob("*.xml")):
            yield from self._factoids(path, labels)

    def _factoids(self, path: Path, labels: dict[str, str]) -> Iterator[dict]:
        root = ET.parse(path).getroot()
        licence = root.find(".//t:availability/t:licence", NS)
        seen: dict[str, int] = {}
        for ab in root.findall(".//t:ab[@type='factoid']", NS):
            uri = _text(ab.find("t:idno[@type='URI']", NS))
            local = uri.removeprefix("http://syriaca.org/") or f"spear/{path.stem}/{ab.get(f'{XML}id')}"
            seen[local] = seen.get(local, 0) + 1
            if seen[local] > 1:  # the source reuses some URIs; both statements are kept
                local += f"#{seen[local]}"
            people, spans, statement, forms = {}, [], "", []
            for element in ab.iter():
                tag = element.tag.rsplit("}", 1)[-1]
                if tag == "persName" and element.get("ref"):
                    ref = element.get("ref")
                    people[ref] = labels.get(ref) or people.get(ref) or _text(element)
                    forms.append(name(_text(element), element.get(f"{XML}lang")))
                elif tag == "relation":
                    for ref in " ".join(element.get(k) or "" for k in ("active", "passive", "mutual")).split():
                        people.setdefault(ref, labels.get(ref, ""))
                if tag == "desc" or (tag == "note" and element.get("type") == "desc"):
                    statement = statement or _text(element)
                if tag in ("event", "birth", "death", "date", "floruit", "state", "residence", "relation"):
                    spans += _span(element)
            who = ", ".join(label or ref for ref, label in sorted(people.items()))
            yield record(
                self.id, local, "factoid", uri or None, statement or f"{ab.get('subtype')}: {who}",
                names=forms, dates=years(min(spans), max(spans), "stated in the factoid") if spans else None,
                factoid_type=ab.get("subtype"),
                persons=[{"uri": ref, "label": label or None} for ref, label in sorted(people.items())],
                sources=[{"uri": p.get("target"), "locator": _text(b.find("t:citedRange", NS)) or None}
                         for b in ab.findall("t:bibl", NS) for p in b.findall("t:ptr", NS)],
                licence=licence.get("target") if licence is not None else None,
            )


# ── Princeton Geniza Project ─────────────────────────────────────────────────

class Geniza(Source):
    id = "princeton-geniza"

    def records(self, snap):
        with zipfile.ZipFile(snap.raw / snap.config["files"][0]["name"]) as z:
            def rows(table: str) -> Iterator[dict]:
                member = [n for n in z.namelist() if n.endswith(f"/data/{table}.csv")]
                if len(member) != 1:
                    raise HarvestError(f"princeton-geniza: {len(member)} files named data/{table}.csv")
                with z.open(member[0]) as stream:
                    yield from csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig", newline=""))

            for row in rows("people"):
                text = row["active_date_range"] or row["manual_date_range"]
                found = [int(y) for y in re.findall(r"(?<!\d)\d{3,4}(?!\d)", text)]
                yield record(
                    self.id, "people/" + row["url"].rstrip("/").rsplit("/", 1)[-1], "person", row["url"], row["name"],
                    names=[name(n) for n in [row["name"], *re.split(r"[,;]", row["name_variants"])]],
                    dates=years(min(found), max(found), "active in documents") if found else None,
                    date_text=text, gender=row["gender"], role=row["social_roles"], description=row["description"],
                    home=row["home_base"], family_from=row["family_traces_roots_to"], travelled_to=row["traveled_to"],
                )
            for row in rows("places"):
                yield record(
                    self.id, "places/" + row["url"].rstrip("/").rsplit("/", 1)[-1], "place", row["url"], row["name"],
                    names=[name(n) for n in [row["name"], *re.split(r"[,;]", row["name_variants"])]],
                    coordinates_text=row["coordinates"], region=row["geographic_area"], description=row["notes"],
                )
            for row in rows("documents"):
                stated = row["doc_date_standard"] or row["inferred_date_standard"]
                found = [y for part in stated.split("/") if (y := year(part)) is not None]
                yield record(
                    self.id, "documents/" + row["pgpid"], "document", row["url"], row["shelfmark"],
                    dates=years(min(found), max(found),
                                "dated" if row["doc_date_standard"] else "inferred by the project") if found else None,
                    document_type=row["type"], description=row["description"], origin=row["origin"],
                    destination=row["destination"], places_mentioned=row["mentioned"],
                    languages=row["languages_primary"], has_transcription=row["has_transcription"],
                )


# ── RELEVEN ──────────────────────────────────────────────────────────────────

class Releven(Source):
    """The documented list endpoints only.

    The server needs about 15 s per page of 100, so the 26,000 detail calls,
    which hold the dates, are left out: they would occupy it for days.
    """

    id = "releven"

    def version(self, config, *, refresh=False):
        return crawl_version(self.id, refresh=refresh)

    def fetch(self, snap):
        size = snap.config["page_size"]
        for endpoint in snap.config["endpoints"]:
            totals, page, pages = set(), 1, 1
            while page <= pages:
                target = snap.raw / endpoint / f"{page:04d}.json"
                if not target.exists():
                    url = f"{snap.config['base_url']}/{endpoint}?page={page}&size={size}"
                    data = snap.fetcher.get(url, crawl=True)
                    if "items" not in json.loads(data):
                        raise HarvestError(f"{url}: no items in the answer")
                    write_atomic(target, data)
                body = json.loads(target.read_text(encoding="utf-8"))
                totals.add(body["total"])
                pages = body["pages"]
                if snap.limit is not None and page >= snap.limit and page < pages:
                    snap.complete = False
                    break
                page += 1
            if len(totals) > 1:
                raise HarvestError(f"releven/{endpoint} changed during the harvest ({sorted(totals)}); use --refresh")

    def records(self, snap):
        for endpoint, kind, prefix in (("people", "person", "person"), ("places", "place", "place")):
            seen, total = set(), None
            for path in sorted((snap.raw / endpoint).glob("*.json")):
                body = json.loads(path.read_text(encoding="utf-8"))
                total = body["total"]
                for item in body["items"]:
                    if item["id"] in seen:
                        continue
                    seen.add(item["id"])
                    ids = []
                    for entry in item.get(f"{prefix}_id_assignment") or []:
                        value = entry.get(f"{prefix}_id_assignment_identifier") or {}
                        ids.append({
                            "authority": (entry.get(f"{prefix}_id_assignment_by") or {}).get("external_authority_display_name"),
                            "id": value.get(f"{prefix}_id_assignment_identifier_plain"),
                            "uri": value.get(f"{prefix}_id_assignment_identifier_is")})
                    label = item.get(f"{prefix}_display_name")
                    original = [name(n.get("person_name_of_person_is"))
                                for n in item.get("person_name_of_person_assertion") or []]
                    yield record(
                        self.id, item["id"].rsplit("/", 1)[-1], kind, item["id"], label,
                        names=[name(label, "en"), *original], identifiers=ids,
                        same_as=sorted({i["uri"] for i in ids if i["uri"]}), assertions=item.get("n_assertions"))
            if snap.complete and total is not None and len(seen) != total:
                raise HarvestError(f"releven/{endpoint}: {len(seen)} distinct records, the API announced {total}")


# ── OpenITI ──────────────────────────────────────────────────────────────────

class OpenITI(Source):
    """Authors from the release metadata. The 5.9 GB of texts are not fetched."""

    id = "openiti"

    @staticmethod
    def ce(ah: int) -> int:
        return int(ah * 0.970224 + 621.5774)

    def records(self, snap):
        authors: dict[str, dict] = {}
        with (snap.raw / snap.config["files"][0]["name"]).open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE):
                key = row["version_uri"].split(".", 1)[0]
                author = authors.setdefault(key, {"names": [], "works": {}, "label": None})
                for column, lang in (("author_lat_full_name", "ar-Latn"), ("author_lat_shuhra", "ar-Latn"),
                                     ("author_lat", "ar-Latn"), ("author_ar", "ar")):
                    author["names"] += [name(n, lang) for n in (row[column] or "").split(" :: ")]
                author["label"] = author["label"] or row["author_lat_shuhra"] or row["author_from_uri"] or key
                author["works"][row["book"]] = row["title_lat"] or row["title_ar"]
        for key, author in authors.items():
            ah = re.match(r"\d{4}", key)
            death = self.ce(int(ah.group())) if ah else None
            yield record(
                self.id, key, "person", None, author["label"], names=author["names"],
                dates=lifetime(None, death), death_ah=int(ah.group()) if ah else None,
                works=[{"id": book, "title": title} for book, title in sorted(author["works"].items())])


# ── HIMME ────────────────────────────────────────────────────────────────────

ENTRY = re.compile(r'<div class="entry">(.*?)</div>', re.S)
LINK = re.compile(r'href="[^"]*/(person|place)/(\d+)\.html"[^>]*>(.*?)</a>', re.S)


def _strip(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


class Himme(Source):
    """The browse index first (387 pages, every name), then one TEI file per record.

    About 38,700 requests at one every two seconds: a day. Every file is kept
    as it arrives, so an interrupted harvest continues where it stopped.
    """

    id = "himme"

    def version(self, config, *, refresh=False):
        return crawl_version(self.id, refresh=refresh)

    def fetch(self, snap):
        base = snap.config["base_url"]
        for kind in snap.config["kinds"]:
            page = last = 1
            while page <= last:
                target = snap.raw / "browse" / f"{kind}-{page:04d}.html"
                if not target.exists():
                    write_atomic(target, snap.fetcher.get(f"{base}/browse/{kind}_names_en{page}.html", crawl=True))
                linked = re.findall(rf"{kind}_names_en(\d+)\.html", target.read_text(encoding="utf-8"))
                last = max([last, *map(int, linked)])
                if snap.limit is not None and page >= snap.limit and page < last:
                    snap.complete = False
                    break
                page += 1
        for kind in snap.config["kinds"]:
            missing = snap.raw / f"missing-{kind}.txt"
            gone = set(missing.read_text().split()) if missing.exists() else set()
            for local in snap.cut(sorted(self.index(snap, kind), key=int)):
                target = snap.raw / kind / f"{local}.xml"
                if target.exists() or local in gone:
                    continue
                try:
                    data = snap.fetcher.get(f"{base}/{kind}/{local}.xml", crawl=True)
                except HTTPError:  # listed, but the record is not there
                    with missing.open("a") as stream:
                        stream.write(local + "\n")
                    continue
                write_atomic(target, data)

    @staticmethod
    def index(snap: Snapshot, kind: str) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for path in sorted((snap.raw / "browse").glob(f"{kind}-*.html")):
            for entry in ENTRY.findall(path.read_text(encoding="utf-8")):
                link = LINK.search(entry)
                if not link or link.group(1) != kind:
                    continue
                part = {c: _strip(m.group(1)) for c in ("gender", "abstract")
                        if (m := re.search(rf'<span class="{c}"[^>]*>(.*?)</span>', entry, re.S))}
                found.setdefault(link.group(2), {
                    "label": _strip(link.group(3)), "gender": part.get("gender", "").strip("() "),
                    "abstract": part.get("abstract", "").lstrip(": ")})
        return found

    def records(self, snap):
        for kind in snap.config["kinds"]:
            index, without = self.index(snap, kind), 0
            for local, entry in index.items():
                names, dates, links, broken = [name(entry["label"], "en")], None, [], None
                path = snap.raw / kind / f"{local}.xml"
                if path.exists():
                    try:
                        entity = ET.parse(path).getroot().find(f".//t:text//t:{kind}", NS)
                    except ET.ParseError as exc:
                        entity, broken = None, str(exc)
                    if entity is not None:
                        names += tei_names(entity, "persName" if kind == "person" else "placeName")
                        dates = tei_life(entity) if kind == "person" else None
                        links = tei_links(entity)
                else:
                    without += 1
                yield record(
                    self.id, f"{kind}/{local}", kind, f"{snap.config['base_url']}/{kind}/{local}", entry["label"],
                    names=names, dates=dates, gender=entry["gender"], description=entry["abstract"],
                    same_as=links, detail="tei" if path.exists() and not broken else "index only", tei_error=broken)
            if without:
                snap.notes.append(f"{kind}: {without} of {len(index)} records from the index only, TEI not fetched")
                missing = snap.raw / f"missing-{kind}.txt"
                if without > (len(set(missing.read_text().split())) if missing.exists() else 0):
                    snap.complete = False


# ── al-Ṯurayyā ───────────────────────────────────────────────────────────────

class Althurayya(Source):
    id = "althurayya"

    def records(self, snap):
        path = snap.raw / snap.config["files"][0]["name"]
        for feature in json.loads(path.read_text(encoding="utf-8"))["features"]:
            data, (lon, lat) = feature["properties"]["cornuData"], feature["geometry"]["coordinates"][:2]
            yield record(
                self.id, data["cornu_URI"], "place", None, data["toponym_translit"],
                names=[name(n, lang) for key, lang in (
                    ("toponym_translit", "ar-Latn"), ("toponym_translit_other", "ar-Latn"),
                    ("toponym_arabic", "ar"), ("toponym_arabic_other", "ar"), ("toponym_search", "ar-Latn"))
                    for n in (data.get(key) or "").split(",")],
                coordinates={"lat": lat, "lon": lon}, region=data.get("region_spelled"),
                place_type=data.get("top_type_hom"))


SOURCES: dict[str, Source] = {s.id: s for s in (
    Fordham(), Syriaca(), Geniza(), Releven(), OpenITI(), Himme(), Althurayya())}
