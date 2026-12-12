# Harvesting the licensed databases

`python -m scripts.harvest run` fetches seven databases in this order and turns
each into one file of records:

| # | Source | What is fetched | How | Licence | May be published |
|---|---|---|---|---|---|
| 1 | `fordham` | Independent Crusaders, 1101–1187 | Zenodo, pinned by md5 | CC BY 4.0 | yes |
| 2 | `syriaca` | persons and SPEAR factoids | Git, the commit in `config/syriaca_snapshot.json` | CC BY 3.0, per record | yes, with the per-record statement |
| 3 | `princeton-geniza` | documents, people, places | Zenodo, pinned by md5 | CC BY-NC 4.0 | no |
| 4 | `releven` | people and places | REST API, list endpoints | CC BY 4.0 | yes |
| 5 | `openiti` | authors and works (metadata only) | Zenodo, pinned by md5 | CC BY-NC-SA 4.0 | no |
| 6 | `himme` | persons and places | browse pages, then one TEI file per record | CC BY 3.0 | yes |
| 7 | `althurayya` | places | Git file, pinned by sha256 | CC BY 4.0 | yes |

The registry (`data/sources/registry.json`) decides, not this table: a source
that is not registered, or not cleared for `snapshot` and `transform`, is
refused before the first request. "No" means that the licence excludes
commercial use, which a public, freely reusable dataset cannot pass on.

## What comes out

Under `$OUTREMER_HARVEST_DIR` (default `data/harvest`, git-ignored):

    <source>/<version>/raw/           what the source served, unchanged
    <source>/<version>/records.jsonl  one record per line, sorted by id
    <source>/<version>/raw.sha256     checksum of every raw file
    <source>/<version>/manifest.json  licence, attribution, counts, complete or not

Every record is an **unreviewed candidate** with the source's own identifier.
Nothing is written to the authority file or to `site/`, and no identity with an
existing person is claimed.

`in_period` says whether the record's years overlap 1095–1291. It is `null`
when the source gives no date, which is not the same as `false`. Where only a
death is known, the life is assumed to have begun 80 years earlier, and
`dates.basis` says so.

## Commands

    python -m scripts.harvest run                       everything
    python -m scripts.harvest run --source himme        one source
    python -m scripts.harvest run --limit 2             smoke run: crawled sources stay PARTIAL
    python -m scripts.harvest normalise --source himme  records from what is already there
    python -m scripts.harvest status
    python -m scripts.harvest check-updates             is there a newer release upstream?

A run can be interrupted at any time and continues where it stopped. A source
that fails does not stop the ones after it; the exit code is then 1. New
releases are never picked up silently: `check-updates` names them, and a person
changes the pin in `config/harvest_sources.json`.

On tei: `deploy/tei/harvest.sh` starts it as a background user unit that
retries after failures.

## Crawling politely

Only RELEVEN and HIMME are crawled; everything else is a single download.

- One request at a time, a pause after each (RELEVEN 3 s, HIMME 2 s), longer
  after errors, and `Retry-After` is obeyed.
- `robots.txt` of the host is read first. A missing file permits, an unreadable
  one forbids.
- HIMME has no bulk export. Its 387 browse pages already give every name with
  gender and a short description; the TEI files follow, about 38,700 requests,
  roughly a day. A dump from the editor would be better and is worth asking for.
- RELEVEN answers slowly (about 15 s per 100 entries). Only the list endpoints
  are read, so its records carry names and PBW identifiers but **no dates**.
  `www.r11.eu` forbids crawling and is not accessed; the API is another host.
- The default user agent is neutral (`research-harvester/1.0`). Set
  `HARVEST_USER_AGENT` to give the hosts a contact address.

## What the sources do not contain

- The SPEAR factoids come from Severus of Antioch, John of Ephesus and the
  Chronicle of Edessa, that is from late antiquity. None of the dated ones falls
  into 1095–1291. The Syriaca *persons* do reach the period (Michael the Great,
  Bar Hebraeus).
- al-Ṯurayyā describes the 9th–10th century; it is useful for place names, not
  for dating.
- RELEVEN ends around 1095.
