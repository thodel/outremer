"""Harvesting of the licensed databases: no network, small copies of real shapes."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import date
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest

from scripts.harvest import core, sources
from scripts.harvest.__main__ import harvest, main
from scripts.harvest.core import Fetcher, HarvestError, Snapshot, in_period, lifetime, load_config
from scripts.source_registry import SourcePolicyError, load_registry, require_operation

PERIOD = {"not_before": 1095, "not_after": 1291}
TEI = 'xmlns="http://www.tei-c.org/ns/1.0"'


class Web:
    """A server as a dict of url → body, HTTP status, or a list of those in turn."""

    def __init__(self, pages: dict):
        self.pages, self.asked, self.slept = pages, [], []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.asked.append(url)
        answer = self.pages.get(url, 404)
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, tuple):
            code, headers = answer
            message = Message()
            for key, value in headers.items():
                message[key] = value
            raise HTTPError(url, code, "x", message, None)
        if isinstance(answer, int):
            raise HTTPError(url, answer, "x", Message(), None)
        return io.BytesIO(answer.encode() if isinstance(answer, str) else answer)

    def fetcher(self, delay=0.0):
        return Fetcher(delay, opener=self, sleeper=self.slept.append)


@pytest.fixture(autouse=True)
def harvest_home(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTREMER_HARVEST_DIR", str(tmp_path / "harvest"))
    return tmp_path / "harvest"


def rows(manifest) -> dict[str, dict]:
    path = core.harvest_dir() / manifest["source"] / manifest["version"] / "records.jsonl"
    return {r["id"]: r for r in map(json.loads, path.read_text().splitlines())}


def config_for(source_id: str, **changes) -> dict:
    config = load_config()
    config["sources"][source_id] = {**config["sources"][source_id], **changes}
    return config


# ── Rights ───────────────────────────────────────────────────────────────────

def test_every_configured_source_is_registered_for_harvesting():
    for source_id in load_config()["order"]:
        assert source_id in sources.SOURCES
        require_operation(source_id, "snapshot")
        require_operation(source_id, "transform")


@pytest.mark.parametrize("source_id", ["princeton-geniza", "openiti"])
def test_non_commercial_sources_cannot_be_published(source_id):
    assert "NC" in load_registry()[source_id]["licensing"]["data_content"]
    with pytest.raises(SourcePolicyError):
        require_operation(source_id, "public-export")


def test_a_source_without_permission_is_not_fetched():
    web = Web({})
    config = load_config()
    config["sources"]["dhi-crusaders"] = {}
    with pytest.raises(SourcePolicyError):
        harvest("dhi-crusaders", config, fetcher=web.fetcher())
    assert web.asked == []


# ── Politeness ───────────────────────────────────────────────────────────────

def test_robots_txt_stops_a_crawl_before_the_first_page():
    web = Web({"https://a.org/robots.txt": "User-agent: *\nDisallow: /"})
    with pytest.raises(HarvestError, match="robots.txt forbids"):
        web.fetcher().get("https://a.org/x", crawl=True)
    assert web.asked == ["https://a.org/robots.txt"]


def test_an_unreadable_robots_txt_counts_as_a_no():
    web = Web({"https://a.org/robots.txt": 403, "https://a.org/x": "x"})
    with pytest.raises(HarvestError, match="robots.txt forbids"):
        web.fetcher().get("https://a.org/x", crawl=True)


def test_pause_between_requests_and_retry_after():
    web = Web({"https://a.org/x": [(429, {"Retry-After": "60"}), "ok"], "https://a.org/y": "ok"})
    fetcher = web.fetcher(delay=2)
    assert fetcher.get("https://a.org/x") == b"ok"
    assert web.slept == [60, 2]
    fetcher.get("https://a.org/y")
    assert web.slept == [60, 2, 2]


def test_a_server_that_stays_down_stops_the_source():
    web = Web({"https://a.org/x": 503})
    with pytest.raises(HarvestError, match="HTTP 503 after 4 attempts"):
        web.fetcher().get("https://a.org/x")


def test_a_download_with_the_wrong_checksum_is_not_kept(tmp_path):
    web = Web({"https://a.org/f": "changed"})
    spec = {"name": "f", "url": "https://a.org/f", "md5": hashlib.md5(b"pinned").hexdigest()}
    with pytest.raises(HarvestError, match="expected"):
        core.download(web.fetcher(), spec, tmp_path)
    assert not (tmp_path / "f").exists()


# ── Dates ────────────────────────────────────────────────────────────────────

def test_period_is_unknown_not_false_without_dates():
    assert in_period(None, PERIOD) is None
    assert in_period(lifetime(None, 1100), PERIOD) is True
    assert in_period(lifetime(None, 1094), PERIOD) is False
    assert in_period(lifetime(1280, None), PERIOD) is True


def test_hijri_years():
    assert sources.OpenITI.ce(505) == 1111  # al-Ghazali
    assert sources.OpenITI.ce(630) == 1232  # Ibn al-Athir, 630 AH = 1232/33


# ── Sources ──────────────────────────────────────────────────────────────────

def xlsx(table: list[list[str]]) -> bytes:
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    flat = [c for row in table for c in row]
    shared = "".join(f"<si><t>{c}</t></si>" for c in flat)
    body, i = "", 0
    for r, row in enumerate(table, 1):
        cells = ""
        for col, value in zip("ABCDEFGHIJ", row, strict=True):
            if value:
                cells += f'<c r="{col}{r}" t="s"><v>{i}</v></c>'
            i += 1
        body += f'<row r="{r}">{cells}</row>'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>{shared}</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData>{body}</sheetData></worksheet>")
    return out.getvalue()


def test_fordham_keeps_both_persons_with_the_same_item_number():
    header = ["Item", "Name", "lat", "lon", "date", "social rank", "status name", "info", "Bibliography", "Primary Source"]
    data = xlsx([header,
                 ["180", "Rognvald of Orkney", "", "", "1153", "3", "earl", "i", "b", ""],
                 ["180", "William of Tortosa", "40.8", "0.5", "1100x1129", "3", "lord", "i", "b", "p"]])
    spec = {"name": "d.xlsx", "url": "https://a.org/d", "md5": hashlib.md5(data).hexdigest()}
    web = Web({"https://a.org/d": data})
    r = rows(harvest("fordham", config_for("fordham", files=[spec]), fetcher=web.fetcher()))
    assert {k: v["label"] for k, v in r.items()} == {
        "fordham:180": "Rognvald of Orkney", "fordham:180-2": "William of Tortosa"}
    assert r["fordham:180-2"]["dates"] == {"not_before": 1100, "not_after": 1129, "basis": "journey"}
    assert r["fordham:180-2"]["home_coordinates"] == {"lat": "40.8", "lon": "0.5"}
    assert "home_coordinates" not in r["fordham:180"]


@pytest.fixture
def syriaca_checkout(monkeypatch, harvest_home):
    """The real sparse layout; the Git fetch itself is not exercised here."""
    monkeypatch.setattr(sources.Syriaca, "fetch", lambda self, snap: None)
    monkeypatch.setattr(sources, "verify_checkout", lambda path, commit: None)
    base = harvest_home / "syriaca" / sources.Syriaca.pin()["commit"] / "raw" / "checkout" / "data"
    (base / "persons/tei").mkdir(parents=True)
    (base / "spear/tei").mkdir(parents=True)
    (base / "persons/tei/239.xml").write_text(f"""<TEI {TEI}><text><body><listPerson><person>
      <persName xml:lang="syr">ܒܪ ܥܒܪܝܐ</persName><persName xml:lang="en">Bar Hebraeus</persName>
      <birth><date notBefore="1225" notAfter="1226">1225/6</date></birth>
      <death><date when="1286">1286</date></death></person></listPerson></body></text></TEI>""")
    (base / "persons/tei/900.xml").write_text(f"""<TEI {TEI}><text><body><listPerson><personGrp>
      <persName xml:lang="en">Forty Martyrs</persName></personGrp></listPerson></body></text></TEI>""")
    factoid = """<ab type="factoid" subtype="{s}" xml:id="f{n}"><idno type="URI">http://syriaca.org/spear/1-1</idno>
      {body}<bibl type="primary"><ptr target="http://syriaca.org/bibl/633"/><citedRange unit="p">5</citedRange></bibl></ab>"""
    (base / "spear/tei/1.xml").write_text(f"<TEI {TEI}><text><body>" + factoid.format(
        s="event", n=1, body="""<listEvent><event when="1146"><desc><persName ref="http://syriaca.org/person/239">Gregory</persName>
        left Edessa</desc></event></listEvent>""") + factoid.format(
        s="nameVariant", n=2, body="""<listPerson><person><persName ref="http://syriaca.org/person/239">Abu l-Faraj</persName>
        </person></listPerson>""") + "</body></text></TEI>")


def test_syriaca_dates_inside_birth_and_death_are_read(syriaca_checkout):
    r = rows(harvest("syriaca", load_config()))
    person = r["syriaca:person/239"]
    assert person["dates"] == {"not_before": 1225, "not_after": 1286, "basis": "birth-death"}
    assert person["in_period"] is True
    assert person["label"] == "Bar Hebraeus"  # the English form, not merely the first
    assert r["syriaca:person/900"]["type"] == "group"


def test_spear_factoids_keep_person_locator_and_a_reused_uri(syriaca_checkout):
    r = rows(harvest("syriaca", load_config()))
    event, variant = r["syriaca:spear/1-1"], r["syriaca:spear/1-1#2"]
    assert event["label"] == "Gregory left Edessa" and event["in_period"] is True
    assert event["persons"] == [{"uri": "http://syriaca.org/person/239", "label": "Bar Hebraeus"}]
    assert event["sources"] == [{"uri": "http://syriaca.org/bibl/633", "locator": "5"}]
    assert variant["names"] == [{"text": "Abu l-Faraj", "lang": None}]
    assert variant["label"] == "nameVariant: Bar Hebraeus"


API = "https://releven-backend.acdh-dev.oeaw.ac.at"


def releven_page(kind, ids, page, pages, total):
    key = {"people": "person", "places": "place"}[kind]
    return json.dumps({"page": page, "pages": pages, "total": total, "size": 2, "items": [
        {"id": f"https://r11.eu/rdf/resource/{i}", f"{key}_display_name": i, f"{key}_id_assignment": [
            {f"{key}_id_assignment_identifier": {f"{key}_id_assignment_identifier_is": f"https://pbw/{i}"}}]}
        for i in ids]})


def releven_web(**changes):
    return Web({
        f"{API}/people?page=1&size=100": releven_page("people", ["a", "b"], 1, 2, 3),
        f"{API}/people?page=2&size=100": releven_page("people", ["c"], 2, 2, 3),
        f"{API}/places?page=1&size=100": releven_page("places", ["p"], 1, 1, 1), **changes})


def test_releven_resumes_after_an_outage_without_asking_twice():
    second = f"{API}/people?page=2&size=100"
    down = releven_web(**{second: 503})
    with pytest.raises(HarvestError):
        harvest("releven", load_config(), fetcher=down.fetcher())
    web = releven_web()
    m = harvest("releven", load_config(), fetcher=web.fetcher())
    assert m["complete"] and m["records"] == {"person": 3, "place": 1}
    assert f"{API}/people?page=1&size=100" not in web.asked
    assert rows(m)["releven:a"]["same_as"] == ["https://pbw/a"]


def test_releven_with_a_record_missing_is_an_error_not_a_snapshot():
    web = releven_web(**{f"{API}/people?page=2&size=100": releven_page("people", ["b"], 2, 2, 3)})
    with pytest.raises(HarvestError, match="2 distinct records, the API announced 3"):
        harvest("releven", load_config(), fetcher=web.fetcher())


HIMME = "https://medievalmideast.org"


def himme_index(kind, entries, last):
    pages = "".join(f'<a href="{kind}_names_en{n}.html">{n}</a>' for n in range(1, last + 1))
    return pages + "".join(
        f'<div class="entry"><span class="name"><a href="{HIMME}/{kind}/{i}.html">{n}</a></span>'
        f'<span class="gender"> (Male)</span><span class="abstract">: Sultan &amp; patron</span></div>'
        for i, n in entries)


def himme_web(**changes):
    return Web({
        f"{HIMME}/browse/person_names_en1.html": himme_index("person", [(1, "Saladin")], 2),
        f"{HIMME}/browse/person_names_en2.html": himme_index("person", [(2, "Zangi")], 2),
        f"{HIMME}/browse/place_names_en1.html": himme_index("place", [(7, "Aleppo")], 1),
        f"{HIMME}/person/1.xml": f"""<TEI {TEI}><text><body><listPerson><person><persName xml:lang="ar"><choice>
            <seg xml:lang="ar">صلاح الدين</seg><seg xml:lang="ar-Latn">Ṣalāḥ al-Dīn</seg></choice></persName>
            <death when="1193"/><event><label><date notBefore="0600" to="1228"/></label></event>
            </person></listPerson></body></text></TEI>""",
        f"{HIMME}/place/7.xml": f"<TEI {TEI}><text><body><listPlace><place><placeName xml:lang='ar'>حلب</placeName>"
                                "</place></listPlace></body></text></TEI>", **changes})


def test_himme_index_first_then_records_and_a_listed_but_absent_record():
    web = himme_web()  # person/2.xml is listed but 404
    m = harvest("himme", load_config(), fetcher=web.fetcher())
    r = rows(m)
    assert m["complete"] and m["records"] == {"person": 2, "place": 1}
    assert {"text": "Ṣalāḥ al-Dīn", "lang": "ar-Latn"} in r["himme:person/1"]["names"]
    # The life, not the span of the sources that mention him.
    assert r["himme:person/1"]["dates"]["not_after"] == 1193
    assert r["himme:person/2"]["detail"] == "index only"
    assert r["himme:person/2"]["description"] == "Sultan & patron"
    again = himme_web()
    harvest("himme", load_config(), fetcher=again.fetcher())
    assert again.asked == []  # a finished crawl asks nothing, not even for the missing one


def test_himme_interrupted_is_partial_and_keeps_what_it_has():
    web = himme_web(**{f"{HIMME}/place/7.xml": 503})
    with pytest.raises(HarvestError):
        harvest("himme", load_config(), fetcher=web.fetcher())
    m = harvest("himme", load_config(), fetch=False)
    assert not m["complete"]
    assert m["records"] == {"person": 2, "place": 1}


def test_limit_marks_the_snapshot_partial():
    m = harvest("himme", load_config(), limit=1, fetcher=himme_web().fetcher())
    assert not m["complete"]


def test_a_finished_crawl_is_kept_until_refresh(harvest_home):
    old = harvest_home / "himme" / "2026-12-12"
    old.mkdir(parents=True)
    (old / "manifest.json").write_text('{"complete": true}')
    assert core.crawl_version("himme") == "2026-12-12"
    assert core.crawl_version("himme", refresh=True, today=date(2027, 3, 1)) == "2027-03-01"
    (old / "manifest.json").write_text('{"complete": false}')
    assert core.crawl_version("himme", refresh=True) == "2026-12-12"


def test_records_are_reproducible_and_never_empty(tmp_path):
    source = load_registry()["fordham"]
    snap = Snapshot("fordham", "v", {}, Fetcher())
    items = [core.record("fordham", i, "person", None, i) for i in ("b", "a")]
    first = core.write_records(snap, items, source, PERIOD)["records_sha256"]
    assert core.write_records(snap, reversed(items), source, PERIOD)["records_sha256"] == first
    with pytest.raises(HarvestError, match="no records"):
        core.write_records(snap, [], source, PERIOD)


def test_one_dead_source_does_not_stop_the_others(monkeypatch):
    ran = []

    def fake(source_id, config, **kwargs):
        ran.append(source_id)
        if source_id == "fordham":
            raise HarvestError("down")
        return {"complete": True, "records": {}, "in_period": {}}

    monkeypatch.setattr("scripts.harvest.__main__.harvest", fake)
    assert main(["run"]) == 1
    assert ran == load_config()["order"]
    assert ran[:3] == ["fordham", "syriaca", "princeton-geniza"]


def test_harvested_data_is_git_ignored():
    assert "data/harvest/" in (Path(__file__).resolve().parents[1] / ".gitignore").read_text().splitlines()
