"""
extract_persons.py
─────────────────────────
Person + metadata extraction for the Outremer pipeline.

Primary path  : GPUStack Qwen3 (tei.dh.unibe.ch) — requires .env.gpustack.
Fallback path : regex / heuristic NER — runs without any API key.

Public API
──────────
    extract_persons_and_metadata(text, *, use_llm_metadata=True) -> Dict[str, Any]  # noqa: E501

Returns
───────
{
  "persons": [
    {
      "name":          str,
      "raw_mention":   str,        # exact text span
      "title":         str | None, # "Count", "Bishop", …
      "epithet":       str | None, # "the Lion"
      "toponym":       str | None, # "Flanders"
      "role":          str | None, # "pilgrim", "knight", …
      "gender":        str | None, # "m" / "f" / "unknown"
      "group":         bool,       # True if collective
      "context":       str,        # ~100-char surrounding snippet
      "confidence":    float,      # 0.0–1.0
      "source_offset": int | None
    }
  ],
  "metadata": {
    "title":    str | None,
    "author":   str | None,
    "year":     str | None,
    "language": str | None,
    "doc_type": str | None  # "chronicle"/"charter"/"narrative"/"other"
  },
  "bibtex": str
}
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# GPUStack LLM client
from llm_client import generate as _llm_generate

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────

# GPUStack model — see scripts/config.py / .env.gpustack
_CHUNK_SIZE = 5_500   # chunk size for GPUStack extraction
_CHUNK_OVERLAP = 800

_LANGUAGE_HINTS: dict[str, str] = {
    "la": """\
LANGUAGE NOTE: This is a Latin medieval text. Key patterns to recognise:
- Titles/offices: rex, regina, comes, episcopus, archiepiscopus, patriarcha, dux, princeps, imperator, papa, miles, dominus, frater, magister, abbas, prior, constabularius, senescallus
- Naming: Latin genitive constructions (e.g. "Godefridus de Bullonio"), toponymic epithets (de + place), filial (filius/filia + parent)
- Collectives: milites, peregrini, Franci, Saraceni, Graeci, Armeni, pagani, fideles, crucesignati
- Uncertainty: treat "quidam", "nescio quis" as unnamed/uncertain individuals
""",
    "fro": """\
LANGUAGE NOTE: This is an Old French (Anglo-Norman or continental) medieval text. Key patterns:
- Titles: rei, conte, duc, prince, evesque, arcevesque, mestre, seigneur, dame, chevalier, connestable
- Naming: de + toponym for family/origin, le/la + epithet (e.g. "le Lion", "la Blanche")
- Collectives: pelerins, croisez, Francs, Sarrazins, Grecs, Armeniens
""",
    "ar": """\
LANGUAGE NOTE: This is an Arabic medieval text. Key patterns:
- Name chains: ism (given name), nasab (ibn/bint + father), nisba (al- + place/tribe), laqab (honorific title)
- Titles: sultan, malik (king), amir (emir/prince), khalifa (caliph), qadi (judge), shaykh, wazir, atabeg
- Collectives: Franj (Franks/Crusaders), Muslimun, Rum (Byzantine Greeks), Arman (Armenians)
- Note: transliterated Arabic names may appear in multiple variant spellings
""",
    "el": """\
LANGUAGE NOTE: This is a Byzantine Greek medieval text. Key patterns:
- Titles: basileus/basilissa (emperor/empress), megas doux, sebastokrator, kaisar, despotes, strategos, doux, protokuropalates
- Names often Hellenised versions of Latin or Frankish originals
- Collectives: Latinoi (Latins/Crusaders), Persai (Turks), Armenioi
""",
    "de": """\
LANGUAGE NOTE: This is a Middle High German medieval text. Key patterns:
- Titles: König, Königin, Graf, Bischof, Erzbischof, Fürst, Herzog, Ritter, Herr, Meister
- Naming: von + place name; Beiname (epithet) often follows given name
- Collectives: Pilger, Kreuzfahrer, Franken, Sarazenen, Griechen
""",
}

_JSON_PROMPT_BASE = """\
You are a historical NLP assistant specialising in the medieval Levant (Crusades era, 11th–14th centuries).
{language_hint}
{feedback_hint}
Extract ALL person mentions from the text below — individuals, collectives (armies, ethnic groups, unnamed crowds), and ambiguous references.

═══════════════════════════════════════════════════════════
[EXCLUDE] ABSOLUTE EXCLUSION RULES — NEVER EXTRACT THESE [EXCLUDE]
═══════════════════════════════════════════════════════════

DO NOT EXTRACT — these are NEVER persons (confidence = 0.0):

[NO] BIBLIOGRAPHIC / PUBLISHER INFO:
   "Vol", "Volume", "No", "Number", "pp", "Pages", "p.", "pp."
   "Published", "Publication", "Copyright", "All rights reserved"
   "ISBN", "DOI", "ISSN", "JSTOR", "Stable URL", "Accessed"
   "University Press", "Oxford", "Cambridge", "Press", "Publisher"
   "Journal", "Review", "Proceedings", "Transactions", "Bulletin"
   "Series", "Volume", "Issue", "Edition", "Reprint"

[NO] DOCUMENT STRUCTURE MARKERS:
   "Author", "Editor", "Translator", "Introduction", "Chapter"
   "Section", "Part", "Book", "Article", "Abstract", "Keywords"
   "Bibliography", "References", "Notes", "Appendix", "Index"
   "Source", "Title", "Language", "Date", "Type"

[NO] CITATION MARKERS:
   "see", "cf", "ibid", "op. cit.", "loc. cit.", "passim"
   "ed.", "eds.", "trans.", "tr.", "rev.", "repr."
   "n.", "nn.", "fn", "footnote"

[NO] MODERN SCHOLARS (confidence ≤ 0.10, role = "modern scholar"):
   Academic names appearing in citations, footnotes, or bibliography
   Examples: "Riley-Smith", "Mayer", "Tyerman", "Asbridge", "France"
   "Cahen", "Runciman", "Grousset", "Kedar", "Prawer", "Hamilton"
   If followed by "argues", "writes", "notes", "cf", "see" → modern scholar

[NO] SINGLE COMMON NOUNS (confidence = 0.0):
   "Source", "Title", "Language", "Type", "Date", "Author"
   "Editor", "Review", "Press", "Vol", "Published", "Copyright"

═══════════════════════════════════════════════════════════
[INCLUDE] WHAT TO EXTRACT — MEDIEVAL PERSONS ONLY [INCLUDE]
═══════════════════════════════════════════════════════════

EXTRACT with HIGH confidence (0.7–1.0):

✓ Named individuals with medieval titles:
  "King Baldwin", "Count Raymond of Tripoli", "Sultan Saladin"
  "Pope Urban II", "Patriarch William", "Bishop Odo"
  "Duke Godfrey", "Prince Bohemond", "Emperor Alexios"

✓ Named individuals without titles (if context is medieval narrative):
  "Tancred", "Fulcher of Chartres", "Ibn al-Qalanisi"

✓ Collective groups (group = true):
  "the Franks", "the Crusaders", "the Saracens", "pilgrims"
  "the garrison", "the army", "knights", "Templars"
  "Muslims", "Christians", "Greeks", "Armenians"

✓ Unnamed but specific individuals:
  "a certain knight", "one of the princes", "a Turkish emir"
  (set name = descriptive phrase, confidence = 0.4–0.6)

═══════════════════════════════════════════════════════════
[FORMAT] OUTPUT FORMAT — STRICT JSON ONLY [FORMAT]
═══════════════════════════════════════════════════════════

Output valid JSON only. No markdown fences, no commentary.

Respond with this exact structure:

{{
  "persons": [
    {{
      "name": "Full name WITH title (e.g., 'Count Raymond')",
      "raw_mention": "Exact text span from source",
      "title": "Title only (e.g., 'Count') or null",
      "epithet": "Epithet if present (e.g., 'the Lion') or null",
      "toponym": "Place name if present (e.g., 'Tripoli') or null",
      "role": "Role (e.g., 'crusader', 'knight') or null",
      "gender": "m | f | unknown",
      "group": true/false,
      "context": "~100 chars of surrounding text",
      "confidence": 0.0–1.0
    }}
  ],
  "metadata": {{
    "title": "Document title or null",
    "author": "Author name or null",
    "year": "Year (4 digits) or null",
    "language": "ISO 639 code (e.g., 'la', 'en', 'fro')",
    "doc_type": "chronicle | charter | narrative | letter | list | modern_study | other"
  }}
}}

CONFIDENCE GUIDELINES:
  0.8–1.0 : Clear medieval person with title/name in narrative context
  0.5–0.7 : Likely medieval person, some uncertainty
  0.3–0.4 : Uncertain — possibly medieval, possibly noise
  0.1–0.2 : Modern scholar/author mentioned in citation
  0.0     : Bibliographic metadata, document structure, common nouns

BEFORE YOU OUTPUT, ASK:
  "Would this person appear in a medieval chronicle or charter?"
  If NO → confidence = 0.0, do not extract.

═══════════════════════════════════════════════════════════
TEXT TO ANALYZE:
═══════════════════════════════════════════════════════════

"""


def _sanitise_feedback_term(term: str) -> str:
    t = str(term or "").strip()
    t = re.sub(r"[\x00-\x1f\x7f]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = t.replace('"', "'")
    return t[:120]


def _build_feedback_hint(terms: list[str]) -> str:
    if not terms:
        return ""
    clean_terms: list[str] = []
    for term in terms:
        cleaned = _sanitise_feedback_term(term)
        if cleaned and cleaned not in clean_terms:
            clean_terms.append(cleaned)
    if not clean_terms:
        return ""
    lines = "\n".join(f'   - "{t}"' for t in clean_terms[:40])
    return (
        "PROJECT-SPECIFIC BAD ENTITY MEMORY (from previous extractions):\n"
        "Treat these as known false positives. Do not return them as persons.\n"
        f"{lines}\n"
    )


def _build_prompt(language_code: str | None = None, blocked_terms: list[str] | None = None) -> str:
    hint = _LANGUAGE_HINTS.get(language_code or "", "")
    feedback_hint = _build_feedback_hint(blocked_terms or [])
    return _JSON_PROMPT_BASE.format(
        language_hint=f"\n{hint}" if hint else "",
        feedback_hint=f"\n{feedback_hint}" if feedback_hint else "",
    )

# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def _normalise(s: str) -> str:
    """Lowercase + strip accents + collapse whitespace."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).lower().strip()


def _citekey(title: str, year: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]", "", _normalise(title))[:20]
    yr = year or "0000"
    h = hashlib.md5(title.encode()).hexdigest()[:4]
    return f"{slug}{yr}{h}"


def _build_bibtex(metadata: dict[str, Any]) -> str:
    """Build a BibTeX entry from metadata dict. Returns '' if too sparse."""
    t = metadata.get("title") or ""
    a = metadata.get("author") or ""
    y = metadata.get("year") or ""
    if not t:
        return ""
    dtype = metadata.get("doc_type") or "other"
    btype = "book" if dtype in ("book",) else "article"
    key = _citekey(t, y)
    lines = [f"@{btype}{{{key},"]
    if a:
        lines.append(f"  author = {{{a}}},")
    lines.append(f"  title  = {{{t}}},")
    if y:
        lines.append(f"  year   = {{{y}}},")
    lang = metadata.get("language")
    if lang:
        lines.append(f"  note   = {{Language: {lang}}},")
    lines.append("}")
    return "\n".join(lines)


def _sanitise_text(text: str) -> str:
    """Strip control characters and repair PDF line-break hyphenation."""
    # Keep: tab (\x09), newline (\x0a), carriage return (\x0d), and all printable
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    # Rejoin words split across a line break ("Constanti-\nnople"), which the
    # PDF text layer emits verbatim and which otherwise surface as truncated
    # mentions ("Constanti", "Chris"). A hyphen NOT followed by a line break is
    # left alone so genuine compounds ("Lion-Hearted") survive.
    return re.sub(r"(\w)-[ \t]*\r?\n[ \t]*(\w)", r"\1\2", text)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_feedback_store() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "blocked_terms": [],
        "allow_terms": [],
        "auto_flagged": {},
    }


def _load_entity_feedback(path: str | None) -> dict[str, Any]:
    if not path:
        return _default_feedback_store()
    p = Path(path)
    if not p.exists():
        return _default_feedback_store()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("Invalid feedback store at %s; resetting.", p)
        return _default_feedback_store()
    if not isinstance(raw, dict):
        return _default_feedback_store()
    out = _default_feedback_store()
    out["blocked_terms"] = [str(x).strip() for x in (raw.get("blocked_terms") or []) if str(x).strip()]
    out["allow_terms"] = [str(x).strip() for x in (raw.get("allow_terms") or []) if str(x).strip()]
    auto = raw.get("auto_flagged") or {}
    out["auto_flagged"] = auto if isinstance(auto, dict) else {}
    return out


def _save_entity_feedback(path: str | None, data: dict[str, Any]) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def _feedback_terms_for_prompt(data: dict[str, Any]) -> list[str]:
    """Names a human blocked: told to the model and filtered from its output.

    ``auto_flagged`` is diagnostics and never blocks. The heuristics behind it
    judge one mention in its context (a footnote, a citation); blocking the
    *name* from then on removed the same person from running text in every
    document. Until 12.12.2026 two flags were enough, and 62 names were
    blocked that way, among them Albert of Aachen, Fulcher of Chartres and
    William of Tyre. Noise is still filtered, per mention, by _problem_reason.
    """
    terms: list[str] = []
    allow_norms = {_normalise(str(x)) for x in (data.get("allow_terms") or []) if str(x).strip()}
    for x in data.get("blocked_terms") or []:
        label = str(x).strip()
        if label and _normalise(label) not in allow_norms:
            terms.append(label)
    return terms[:120]


def _record_problem_entities(
    feedback_store: dict[str, Any],
    flagged: list[dict[str, str]],
) -> None:
    """Record flagged entities idempotently.

    One call covers one source document, so the document's tally *replaces*
    the stored per-source tally instead of incrementing it — re-processing
    the same corpus nightly no longer inflates ``count`` by one per run.
    ``count``/``reasons`` are recomputed as sums over ``per_source``, and
    ``last_seen`` only moves when the entry's data actually changed, so an
    unchanged run leaves the store byte-identical (no git churn).

    Legacy entries without ``per_source`` carry run-inflated counts that
    cannot be un-summed; they are rebuilt from the current run's tally the
    first time the entity is flagged again.
    """
    auto = feedback_store.setdefault("auto_flagged", {})
    if not isinstance(auto, dict):
        return
    ts = _utc_now_iso()

    # Tally this document's flags per entity
    run_tally: dict[str, dict[str, Any]] = {}
    for item in flagged:
        norm = item.get("norm")
        # A hit on the block list is the block list's own echo, not evidence:
        # recording it overwrote the reason the name was first flagged for.
        if not norm or item.get("reason") == "known_bad_entity":
            continue
        t = run_tally.setdefault(
            norm,
            {"name": item.get("name") or norm, "sources": {}, "context": ""},
        )
        src = item.get("source_id") or "_unknown"
        s = t["sources"].setdefault(src, {"count": 0, "reasons": {}})
        s["count"] += 1
        reason = item.get("reason") or "unknown"
        s["reasons"][reason] = int(s["reasons"].get(reason) or 0) + 1
        if item.get("context"):
            t["context"] = item["context"][:300]

    for norm, t in run_tally.items():
        entry = auto.get(norm)
        if not isinstance(entry, dict):
            entry = {
                "name": t["name"],
                "count": 0,
                "reasons": {},
                "sources": [],
                "per_source": {},
                "last_seen": ts,
                "last_context": "",
            }
            auto[norm] = entry

        per_source = entry.get("per_source")
        if not isinstance(per_source, dict):
            per_source = {}  # legacy entry: drop inflated history, rebuild

        changed = "per_source" not in entry
        for src, s in t["sources"].items():
            if per_source.get(src) != s:
                per_source[src] = s
                changed = True

        entry["name"] = t["name"] or entry.get("name") or norm
        entry["per_source"] = per_source
        entry["count"] = sum(int(s.get("count") or 0) for s in per_source.values())
        reasons: dict[str, int] = {}
        for s in per_source.values():
            for r, n in (s.get("reasons") or {}).items():
                reasons[r] = reasons.get(r, 0) + int(n or 0)
        entry["reasons"] = reasons
        entry["sources"] = sorted(src for src in per_source if src != "_unknown")[-20:]
        if changed:
            entry["last_seen"] = ts
            if t["context"]:
                entry["last_context"] = t["context"]



def _nfc(s: str) -> str:
    """NFC-normalise a string to ensure consistent Unicode representation."""
    return unicodedata.normalize("NFC", s) if s else s


def _repair_json(raw: str) -> str:
    """
    Best-effort repair of common LLM JSON issues before parsing.

    1. Strip markdown fences
    2. Strip control characters
    3. Extract the first '{' → last '}' window (handles extra text around JSON)
    """
    # Strip markdown fences
    raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    raw = re.sub(r"\s*```$", "", raw.strip())
    # Strip control characters
    raw = re.sub(r"[--]", " ", raw)

    # First { to last } window
    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        raw = raw[first_brace:last_brace + 1]

    return raw


def _recover_truncated_json(raw: str) -> dict[str, Any]:
    """
    Attempt to salvage persons from a truncated LLM JSON response.
    Finds the last complete person object (ending in '}') inside the persons array
    and reconstructs a valid minimal JSON document from it.
    """
    # Try to extract whatever complete person objects we can
    persons: list[dict[str, Any]] = []
    metadata: dict[str, Any] = {}

    # Find the persons array start
    persons_start = raw.find('"persons"')
    if persons_start == -1:
        return {"persons": persons, "metadata": metadata}

    bracket_start = raw.find("[", persons_start)
    if bracket_start == -1:
        return {"persons": persons, "metadata": metadata}

    # Walk through looking for complete {...} objects
    # Use a simple bracket counter to find each complete object
    i = bracket_start + 1
    depth = 0
    obj_start = -1

    while i < len(raw):
        c = raw[i]
        if c == "{":
            if depth == 0:
                obj_start = i
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0 and obj_start != -1:
                obj_str = raw[obj_start:i + 1]
                try:
                    obj = json.loads(obj_str)
                    coerced = _coerce_person(obj)
                    if coerced:
                        persons.append(coerced)
                except (json.JSONDecodeError, Exception):
                    pass
                obj_start = -1
        elif c == "]" and depth == 0:
            break  # end of persons array (possibly truncated)
        i += 1

    # Try to extract metadata if it appears after "metadata"
    meta_start = raw.find('"metadata"')
    if meta_start != -1:
        brace_start = raw.find("{", meta_start)
        if brace_start != -1:
            depth = 0
            for j in range(brace_start, len(raw)):
                if raw[j] == "{":
                    depth += 1
                elif raw[j] == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            metadata = json.loads(raw[brace_start:j + 1])
                        except Exception:
                            pass
                        break

    return {"persons": persons, "metadata": metadata}


def _chunk_text(text: str, size: int = _CHUNK_SIZE, overlap: int = _CHUNK_OVERLAP) -> list[tuple[int, str]]:
    """
    Split text into overlapping chunks at paragraph boundaries.

    Strategy:
      1. Split on \n\n (paragraph breaks)
      2. If a paragraph exceeds chunk size, split mid-paragraph on sentence boundaries
      3. Never split mid-sentence — a sentence that would exceed chunk size is included whole
    """
    if len(text) <= size:
        return [(0, text)]

    # Split into paragraphs
    paragraphs = re.split(r"\n\n+", text)
    chunks: list[tuple[int, str]] = []
    start = 0
    current: list[str] = []
    current_len = 0

    for para in paragraphs:
        para_len = len(para)
        # Does this paragraph fit in the current chunk?
        if current_len + para_len + 2 <= size:
            current.append(para)
            current_len += para_len + 2
        else:
            # Flush current chunk (may be multiple paragraphs)
            if current:
                chunk_text = "\n\n".join(current)
                chunks.append((start, chunk_text))
                # Advance with overlap
                _overlap_text = "\n\n".join(current)[-overlap:] if current else ""
                start += len(chunk_text) - overlap
                start = max(start, 0)

            if para_len <= size:
                # Fits as-is — start new chunk with this paragraph
                current = [para]
                current_len = para_len + 2
            else:
                # Too large — split on sentence boundaries
                sentences = re.split(r"(?<=[.!?])\s+", para)
                current = []
                current_len = 0
                for sent in sentences:
                    sent_len = len(sent)
                    if current_len + sent_len + 1 <= size:
                        current.append(sent)
                        current_len += sent_len + 1
                    else:
                        if current:
                            chunk_text = " ".join(current)
                            chunks.append((start, chunk_text))
                            start += len(chunk_text) - overlap
                            start = max(start, 0)
                        # A sentence longer than the chunk size stays whole: one
                        # chunk may exceed size, but no chunk ends mid-sentence.
                        # The old truncation dropped everything after `size`
                        # characters, so the tail of a long charter phrase never
                        # reached the model at all.
                        current = [sent]
                        current_len = sent_len + 1

    # Flush remainder
    if current:
        chunk_text = "\n\n".join(current) if len(current) > 1 else current[0]
        chunks.append((start, chunk_text))

    return chunks


# Bibliographic noise patterns — catch false positives that slip through
_BIB_NOISE_PATTERNS = re.compile(
    r"\b(vol(ume)?|no\.?|number|pp\.?|pages?|published|publication|copyright|"
    r"isbn|doi|issn|jstor|url|accessed|retrieved|available|press|publisher|"
    r"journal|review|proceedings|transactions|bulletin|series|edition|"
    r"author|editor|translator|introduction|chapter|section|part|book|"
    r"article|abstract|keywords|bibliography|references|notes|appendix|"
    r"index|source|title|language|date|type|all rights reserved)\b",
    re.I
)

# Citation apparatus that genuinely marks a MODERN scholarly reference.
#
# The previous version also matched bare prose verbs — argues, writes, notes,
# observes, suggests, claims, states, "according to", see — which are exactly
# the words a historian uses when citing a MEDIEVAL chronicler. "According to
# Fulk of Chartres…" and "…Bernard of Clairvaux's sermons … states that" both
# tripped it, so the filter deleted the very people this project exists to
# find. Only unambiguous apparatus survives here.
_MODERN_SCHOLAR_PATTERNS = re.compile(
    r"(\bcf\.|\bibid\b|op\. cit\.|loc\. cit\.|\bpassim\b|\beds?\.|"
    r"\btrans\.|\brepr\.|\bpp\.|\bvol\.|\b(?:1[89]|20)\d{2}\b)",
    re.I
)

# Unambiguous bibliographic markers, for CONTEXT matching only.
#
# _BIB_NOISE_PATTERNS below stays broad because it is matched against the NAME
# itself (a mention literally called "Index" or "Source" is noise). It must not
# be used on surrounding prose: it matches "part", "no", "see", "source",
# "date", "book" and "review", which occur constantly in historical narrative —
# that is what removed "Cardinal Pelagius" ("no one played a prominent part")
# and "Godfrey".
_BIB_CONTEXT_PATTERNS = re.compile(
    r"(\bvol\.|\bpp\.|\bisbn\b|\bdoi\b|\bissn\b|\bjstor\b|copyright|"
    r"all rights reserved|university press|\baccessed\b|\bretrieved\b|"
    r"\beds?\.|\btrans\.)",
    re.I
)


def _is_bibliographic_noise(name: str, context: str = "") -> bool:
    """Check if a name is likely bibliographic metadata."""
    name_lower = name.lower().strip()
    
    # Single-word common nouns that are never persons
    if name_lower in {"source", "title", "language", "type", "date", "author",
                      "editor", "review", "press", "vol", "published", "copyright",
                      "volume", "number", "pages", "pp", "no", "isbn", "doi"}:
        return True
    
    # Publisher/journal patterns
    if any(x in name_lower for x in ["university press", "oxford university",
                                      "cambridge university", "journal of",
                                      "proceedings of", "review of"]):
        return True
    
    if _BIB_NOISE_PATTERNS.search(name):
        return True

    # Context-only rule: apply narrowly to short, untitled spans.
    # This avoids dropping real names that appear near bibliographic words.
    if context and len(name.split()) <= 2:
        title_like = re.search(
            r"\b(king|queen|count|duke|prince|emperor|pope|bishop|archbishop|"
            r"patriarch|cardinal|legate|abbot|abbess|sultan|emir|caliph|"
            r"lord|lady|sir|saint|st)\b",
            name,
            re.I,
        )
        # Narrow context pattern only — the broad one matches ordinary prose.
        if not title_like and _BIB_CONTEXT_PATTERNS.search(context):
            return True

    return False


def _is_modern_scholar(name: str, context: str = "") -> bool:
    """Check if a name is likely a modern scholar (not medieval person)."""
    # Common crusades scholar names
    scholar_surnames = {"riley", "smith", "mayer", "tyerman", "asbridge", "france",
                        "cahen", "runciman", "grousset", "kedar", "prawer", "hamilton",
                        "edgington", "jotischky", "barber", "boas", "folda", "rodenberg"}

    # Match whole tokens, not substrings: `"france" in name_lower` also fired on
    # a medieval "Robert of France", and `"boas"` inside any longer word.
    # A toponym attached by a particle ("of France") is part of a medieval
    # style, not a modern surname, so it does not count.
    tokens = [t.strip(".,'s").lower() for t in name.split()]
    for i, tok in enumerate(tokens):
        if tok in scholar_surnames:
            prev = tokens[i - 1] if i else ""
            if prev in {"de", "of", "von", "van", "der", "den", "le", "la", "du"}:
                continue
            return True
    
    # Check context for citation markers
    if _MODERN_SCHOLAR_PATTERNS.search(context):
        return True
    
    return False


def _post_medieval_signal_profile(name: str, context: str = "") -> dict[str, Any]:
    """
    Return post-medieval signal strengths.
    Strong signals are used for hard filtering only when multiple are present.
    Weak signals contribute to confidence penalties.
    """
    name_lower = name.lower()
    context_lower = context.lower()
    haystack = f"{name_lower} {context_lower}"
    reasons: list[str] = []
    strong = 0
    weak = 0

    modern_titles = {
        "professor", "prof.", "dr.", "mr.", "mrs.", "ms.", "ph.d.", "m.d.",
        "ceo", "president", "minister", "ambassador", "senator", "governor",
    }
    if any(t in name_lower for t in modern_titles):
        strong += 1
        reasons.append("modern_title")

    modern_inst = {
        "university", "institute", "foundation", "museum", "archive",
        "library", "department", "faculty", "research center",
    }
    if any(i in haystack for i in modern_inst):
        strong += 1
        reasons.append("modern_institution")

    modern_dates = [int(d) for d in re.findall(r"\b(1[5-9]\d{2}|20\d{2})\b", context)]
    if modern_dates:
        if any(d >= 1800 for d in modern_dates):
            strong += 1
            reasons.append("modern_date_1800_plus")
        elif all(d > 1500 for d in modern_dates):
            weak += 1
            reasons.append("post_1500_date_context")

    return {"strong": strong, "weak": weak, "reasons": reasons}


def _problem_reason(
    person: dict[str, Any],
    blocked_norms: set,
) -> str | None:
    name = str(person.get("name") or "").strip()
    context = str(person.get("context") or "")
    group = bool(person.get("group"))
    if not name:
        return "empty_name"

    name_norm = _normalise(name)
    if name_norm in blocked_norms:
        return "known_bad_entity"
    if _is_bibliographic_noise(name, context):
        return "bibliographic_noise"
    if not group:
        pm = _post_medieval_signal_profile(name, context)
        if pm["strong"] >= 2:
            return "post_medieval"
    if len(name.split()) > 8:
        return "name_too_long"
    if re.search(r"\d", name):
        return "contains_digits"
    if not group and len(name.split()) == 1 and len(name) <= 2:
        return "token_too_short"
    if not group and re.fullmatch(r"[a-z][a-z\s'\-]+", name):
        return "lowercase_non_name"
    # Scholars frequently appear in citation context and pollute medieval set.
    if _is_modern_scholar(name, context) and not person.get("title") and not group:
        return "modern_scholar"
    return None


def _filter_and_reweight_persons(
    persons: list[dict[str, Any]],
    *,
    blocked_terms: list[str] | None = None,
    source_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Filter noisy entities and emit machine-readable diagnostics."""
    filtered: list[dict[str, Any]] = []
    flagged: list[dict[str, str]] = []
    blocked_norms = {_normalise(x) for x in (blocked_terms or []) if x}

    for p in persons:
        name = p.get("name", "")
        context = p.get("context", "")
        reason = _problem_reason(p, blocked_norms)
        if reason:
            flagged.append(
                {
                    "name": str(name),
                    "norm": _normalise(str(name)),
                    "reason": reason,
                    "source_id": source_id or "",
                    "context": str(context)[:220],
                }
            )
            logger.debug("Filtered problematic entity '%s' (%s)", name, reason)
            continue

        confidence = p.get("confidence", 0.5)
        if len(str(name).split()) == 1 and not p.get("title") and confidence < 0.5:
            name_lower = str(name).lower()
            if name_lower in {"the", "and", "but", "for", "with", "from", "into"}:
                flagged.append(
                    {
                        "name": str(name),
                        "norm": _normalise(str(name)),
                        "reason": "common_word",
                        "source_id": source_id or "",
                        "context": str(context)[:220],
                    }
                )
                continue

        # Use post-medieval signals as a soft penalty unless multiple strong signals exist
        # (those are handled in _problem_reason as hard filters).
        if not p.get("group"):
            pm = _post_medieval_signal_profile(str(name), str(context))
            if pm["strong"] or pm["weak"]:
                base_conf = _safe_float(p.get("confidence"), 0.5)
                penalty = 0.0
                if pm["strong"] == 1:
                    penalty = 0.30
                elif pm["weak"] >= 1:
                    penalty = 0.15
                if penalty > 0:
                    p["confidence"] = max(0.0, round(base_conf - penalty, 4))
                    p["post_medieval_penalty"] = {
                        "applied": True,
                        "strong_signals": pm["strong"],
                        "weak_signals": pm["weak"],
                        "reasons": pm["reasons"][:4],
                    }
        filtered.append(p)

    return filtered, flagged


def _dedup_persons(all_persons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate persons across chunks by normalised name and keep best confidence."""
    seen: dict[str, dict[str, Any]] = {}
    for p in all_persons:
        key = _normalise(p.get("name") or p.get("raw_mention") or "")
        if not key:
            continue
        if key not in seen or p.get("confidence", 0) > seen[key].get("confidence", 0):
            seen[key] = p
    return list(seen.values())


def _safe_float(v: Any, default: float = 0.5) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _coerce_person(raw: Any) -> dict[str, Any] | None:
    """Coerce a raw dict from LLM output into the expected person schema."""
    if not isinstance(raw, dict):
        return None
    name = raw.get("name") or raw.get("raw_mention") or ""
    if not name:
        return None
    # Collapse internal whitespace: LLMs echo line breaks from the source
    # into names ("Pope \n Urban"), which breaks linking and adjudication
    name = " ".join(str(name).split())
    raw_mention = " ".join(str(raw.get("raw_mention") or name).split())
    if not name:
        return None
    return {
        "name": name,
        "raw_mention": raw_mention,
        "title": raw.get("title") or None,
        "epithet": raw.get("epithet") or None,
        "toponym": raw.get("toponym") or None,
        "role": raw.get("role") or None,
        "gender": raw.get("gender") or "unknown",
        "group": bool(raw.get("group", False)),
        "context": str(raw.get("context") or "")[:200],
        "confidence": _safe_float(raw.get("confidence"), 0.5),
        "source_offset": raw.get("source_offset") or None,
    }


def _coerce_metadata(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {
        "title": raw.get("title") or None,
        "author": raw.get("author") or None,
        "year": raw.get("year") or None,
        "language": raw.get("language") or None,
        "doc_type": raw.get("doc_type") or None,
    }


# ──────────────────────────────────────────────
# Fallback: heuristic NER (no API key needed)
# ──────────────────────────────────────────────

# Patterns for medieval person-like tokens
_TITLE_WORDS = re.compile(
    r"\b(King|Queen|Count|Countess|Duke|Duchess|Prince|Princess|Emperor|"
    r"Empress|Pope|Bishop|Archbishop|Patriarch|Sultan|Emir|Caliph|Amir|"
    r"Sir|Lord|Lady|Master|Brother|Fra|Don|Sire|Baron|Viscount|"
    r"Constable|Marshal|Seneschal|Castellan|Abbot|Abbess)\b",
    re.I,
)

# A single capitalised name token, allowing internal hyphens ("Lion-Hearted")
# and accented forms.
_NAME_TOKEN = r"[A-Z][a-zéèêëàâùûüîïôçœæÀ-ÿ]+(?:-[A-Z]?[a-zéèêëàâùûüîïôçœæÀ-ÿ]+)*"
# Nobiliary/patronymic particles that join name tokens.
_NAME_PARTICLE = r"(?:de|of|von|van|der|den|le|la|du|d'|al-|ibn|bin|bar|the)"
_TITLE_ALT = (
    r"King|Queen|Count|Countess|Duke|Duchess|Prince|Princess|Emperor|"
    r"Empress|Pope|Bishop|Archbishop|Patriarch|Cardinal|Sultan|Emir|Caliph|Amir|"
    r"Sir|Lord|Lady|Master|Brother|Fra|Don|Sire|Baron|Viscount|"
    r"Constable|Marshal|Seneschal|Castellan|Abbot|Abbess|St\.?|Saint"
)

# Person mention: optional title, then one or more name tokens joined either
# directly ("Thomas Fuller") or by a particle ("Walter von der Vogelweide"),
# optionally closed by a regnal numeral ("Gregory IX.", "Urban II").
#
# The previous pattern joined two tokens ONLY across a particle, so every
# ordinary two-word name was emitted as two separate fragments — costing a
# false positive *and* a false negative for the same person. It also never
# captured regnal numerals, so "Gregory IX." surfaced as bare "Gregory".
_PERSON_PATTERN = re.compile(
    rf"(?:(?:{_TITLE_ALT})\s+)?"
    rf"{_NAME_TOKEN}"
    rf"(?:\s+(?:{_NAME_PARTICLE}\s+)?{_NAME_TOKEN}){{0,3}}"
    rf"(?:\s+(?=[IVXL])[IVXL]{{1,6}}\.?(?![a-zA-Z]))?"
)

# Capitalised tokens that are never a personal name in this corpus. Used both
# to reject a whole span and to stop multi-token joining, so "Second Crusade
# Eugene" cannot be glued into one bogus mention.
_NON_NAME_TOKENS = frozenset(
    w.lower()
    for w in (
        # sentence-initial connectives and adverbs
        "the a an and but or nor yet so for if then than thus therefore however "
        "moreover meanwhile nevertheless furthermore consequently because since "
        "while when where why what who whom whose which that this these those "
        "there here now soon later after before during until unless although "
        "though despite whatever whenever wherever however possibly probably "
        "perhaps certainly indeed even also only just still already always "
        "never many much more most little less least few several some any all "
        "one two three first second third fourth fifth sixth other others "
        "such same own very such with without within from into onto upon "
        "about above below over under again once both each either neither "
        "they them their he she his her him it its we us our you your i my "
        # short function words: without these the joining rule glues a
        # following sentence-initial capital ("Louis In the year" → "Louis In")
        "in to at on by as of off up out is was were be been being are am "
        "had has have having do did does done will would shall should "
        "may might can could must let its it's "
        "read see cf ibid op cit vol no pp ed trans eds "
        # calendar
        "january february march april may june july august september october "
        "november december monday tuesday wednesday thursday friday saturday sunday "
        # abstractions, institutions, objects
        "church christendom cross crusade crusades council synod papacy empire "
        "kingdom county duchy city land lands temple hospital order orders rule "
        "tax taxes tithe heresy faith law laws war peace truce army fleet "
        "letter letters bull privilege charter chronicle history documents "
        "recueil historiens croisades sources source text texts note notes "
        "conditions use press university monastery abbey cathedral "
        # peoples / adjectival forms (collectives are handled separately)
        "greek greeks grecian grecians roman romans latin latins frank franks "
        "german germans french english turk turks moslem moslems muslim muslims "
        "mohammedan mohammedans christian christians jew jews saracen saracens "
        "armenian armenians syrian syrians venetian venetians sicilian sicilians "
        "oriental orientals eastern western northern southern catholic orthodox "
        "albigenses templars hospitallers "
        # deities / honorifics for the divine (excluded from person gold)
        "god christ jesus saviour saviors savior allah lord' "
        # additional sentence-openers and abstractions seen in the corpus
        "according defender holy sepulcher sepulchre islam christianity "
        "east west north south revue annales bulletin recueil"
    ).split()
)

# Bare honorifics: a span consisting only of these is a title, not a person.
_TITLE_ONLY_TOKENS = frozenset(
    "king queen count countess duke duchess prince princess emperor empress "
    "pope popes bishop bishops archbishop patriarch patriarchs cardinal legate "
    "abbot abbess sultan emir caliph amir sir lord lady master brother fra don "
    "sire baron viscount constable marshal seneschal castellan saint st".split()
)

# Particles may not open or close a personal-name span.
_EDGE_PARTICLES = frozenset(
    "de of von van der den le la du the d' al- ibn bin bar".split()
)

# Place names frequent in this corpus. A gazetteer is crude, but the corpus is
# domain-bounded and the alternative — treating every capitalised token as a
# person — is what produced 95% false positives.
_PLACE_TOKENS = frozenset(
    w.lower()
    for w in (
        "jerusalem constantinople antioch rome europe asia africa syria egypt "
        "palestine damascus aleppo edessa tripoli acre tyre sidon ascalon "
        "nicaea dorylaeum clermont damietta zara venice genoa pisa germany "
        "england france italy spain hungary poland bohemia flanders normandy "
        "anjou toulouse provence burgundy lorraine bavaria saxony swabia "
        "rhodes cyprus sicily calabria apulia orient occident levant "
        "byzantium anatolia armenia georgia persia arabia mecca medina "
        "nile jordan euphrates tigris bosphorus"
    ).split()
)

_GROUP_PATTERN = re.compile(
    r"\b(pilgrims?|crusaders?|knights?|Templars?|Hospitallers?|Franks?|"
    r"Saracens?|Muslims?|Christians?|Jews?|Greeks?|Armenians?|Syrians?|"
    r"refugees?|merchants?|artisans?|women|children|clergy|soldiers?|"
    r"captives?|settlers?|colonists?)\b",
    re.I,
)


def _trim_person_span(span: str) -> str:
    """Trim a matched span down to its plausible personal-name core.

    Drops leading/trailing tokens that are never part of a name (sentence
    connectives, abstractions, place names), so "Second Crusade Eugene III"
    reduces to "Eugene III" rather than being emitted whole or discarded.
    Returns "" when nothing name-like survives.
    """
    tokens = span.split()
    # Trim from the left while the first token cannot open a name. A leading
    # particle is also invalid ("of Clermont" is a prepositional phrase the
    # regex clipped out of "Council of Clermont", not a person).
    while tokens and (
        tokens[0].strip(".,").lower() in _NON_NAME_TOKENS
        or tokens[0].strip(".,").lower() in _EDGE_PARTICLES
    ):
        tokens.pop(0)
    # Trim from the right while the last token cannot close a name. A regnal
    # numeral is a legitimate closer, so keep it.
    while tokens:
        last = tokens[-1].strip(".,").lower()
        if last in _NON_NAME_TOKENS or last in _PLACE_TOKENS:
            # "Godfrey of Bouillon" keeps its toponym; only strip a trailing
            # place when it is not attached by a particle.
            if len(tokens) >= 2 and tokens[-2].strip(".,").lower() in {
                "de", "of", "von", "van", "der", "den", "le", "la", "du",
            }:
                break
            tokens.pop()
            continue
        break
    # A dangling particle left at either end is not a name.
    while tokens and tokens[-1].strip(".,").lower() in {
        "de", "of", "von", "van", "der", "den", "le", "la", "du", "the",
    }:
        tokens.pop()
    return " ".join(tokens).strip()


def _is_person_like(span: str) -> bool:
    """Reject spans that are places, abstractions, or bare common words."""
    if len(span) < 3:
        return False
    norm_tokens = [t.strip(".,").lower() for t in span.split()]
    if not norm_tokens:
        return False
    # A single token that is a known place or non-name is not a person.
    if len(norm_tokens) == 1:
        t = norm_tokens[0]
        if t in _NON_NAME_TOKENS or t in _PLACE_TOKENS:
            return False
    # Every token being a place ("Kingdom of Jerusalem" → place, not person).
    # Particles must count here too, or the joining "of" alone keeps the span
    # alive.
    if all(
        t in _PLACE_TOKENS or t in _NON_NAME_TOKENS or t in _EDGE_PARTICLES
        for t in norm_tokens
    ):
        return False
    # A bare honorific with no personal name attached ("Pope", "Patriarch",
    # "King") is a title, not a mention of a specific person.
    if all(t in _TITLE_ONLY_TOKENS or t in _EDGE_PARTICLES for t in norm_tokens):
        return False
    return True


def _extract_fallback(text: str) -> dict[str, Any]:
    """Heuristic extraction when no API key is available."""
    persons: list[dict[str, Any]] = []
    seen_names: set = set()

    # Individual persons
    for m in _PERSON_PATTERN.finditer(text):
        span = _trim_person_span(m.group(0).strip())
        if not span or len(span.split()) > 6:
            continue
        if not _is_person_like(span):
            continue
        # Collectives are handled by the group pass below, which records them
        # with group=True and role="collective". Persons are matched first, so
        # without this a capitalised "Crusaders" or "Templars" was claimed as
        # an individual and `seen_names` then blocked the group pass.
        if _GROUP_PATTERN.fullmatch(span):
            continue
        norm = _normalise(span)
        if norm in seen_names:
            continue
        seen_names.add(norm)
        start = max(0, m.start() - 50)
        end = min(len(text), m.end() + 50)
        title_m = _TITLE_WORDS.match(span)
        persons.append({
            "name": span,
            "raw_mention": span,
            "title": title_m.group(0) if title_m else None,
            "epithet": None,
            "toponym": None,
            "role": None,
            "gender": "unknown",
            "group": False,
            "context": text[start:end].replace("\n", " "),
            "confidence": 0.30,
            "source_offset": m.start(),
        })

    # Collectives
    for m in _GROUP_PATTERN.finditer(text):
        span = m.group(0).strip()
        norm = _normalise(span)
        if norm in seen_names:
            continue
        seen_names.add(norm)
        start = max(0, m.start() - 50)
        end = min(len(text), m.end() + 50)
        persons.append({
            "name": span,
            "raw_mention": span,
            "title": None,
            "epithet": None,
            "toponym": None,
            "role": "collective",
            "gender": "unknown",
            "group": True,
            "context": text[start:end].replace("\n", " "),
            "confidence": 0.25,
            "source_offset": m.start(),
        })

    # Metadata: try to guess from first 500 chars
    header = text[:500]
    year_m = re.search(r"\b(1[0-9]{3})\b", header)
    metadata: dict[str, Any] = {
        "title": None,
        "author": None,
        "year": year_m.group(1) if year_m else None,
        "language": "en",
        "doc_type": "other",
    }
    # Very rough doc_type guess
    if re.search(r"\bcharter\b|\bdonation\b|\bgrant\b", text[:300], re.I):
        metadata["doc_type"] = "charter"
    elif re.search(r"\bchronicle\b|\bannals?\b", text[:300], re.I):
        metadata["doc_type"] = "chronicle"

    return {"persons": persons, "metadata": metadata, "bibtex": ""}


# ──────────────────────────────────────────────
# GPUStack extraction
# ──────────────────────────────────────────────

def _extract_gpustack_chunk(
    chunk: str,
    language: str | None = None,
    blocked_terms: list[str] | None = None,
) -> dict[str, Any]:
    """Call GPUStack on a single chunk. Returns parsed JSON or raises."""
    clean_chunk = _sanitise_text(_nfc(chunk))
    prompt = _build_prompt(language, blocked_terms=blocked_terms) + clean_chunk
    # Resolve the model from config at CALL time. A module-level constant
    # here was hardcoded to qwen3-30b-a3b-instruct — a model that no longer
    # exists on the stack — while claiming to mirror config; every chunk
    # 404ed regardless of the environment and the pipeline silently
    # degraded to heuristic NER even inside the university network.
    # Extraction is the TEXT role (M18.2, #88).
    from config import (
        EXTRACTION_DISABLE_THINKING,
        EXTRACTION_MAX_TOKENS,
        GPUSTACK_MODEL_TEXT,
    )

    extra: dict[str, Any] = {}
    if EXTRACTION_DISABLE_THINKING:
        # Qwen3 hybrid models think silently until the budget is gone and
        # then return empty content; force plain-answer mode.
        extra["extra_body"] = {"chat_template_kwargs": {"enable_thinking": False}}
    raw_text = _llm_generate(
        prompt,
        model=GPUSTACK_MODEL_TEXT,
        max_tokens=EXTRACTION_MAX_TOKENS,
        temperature=0.1,
        **extra,
    )
    raw_text = _repair_json(raw_text)

    # First try clean parse
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        pass

    # Response was likely truncated — salvage whatever complete objects exist
    logger.debug("Attempting truncation recovery for chunk.")
    recovered = _recover_truncated_json(raw_text)
    if recovered.get("persons"):
        logger.info("Recovered %d person(s) from truncated response.", len(recovered["persons"]))
        return recovered

    # Nothing salvageable — let caller handle fallback
    raise ValueError(f"Unrecoverable JSON from GPUStack (length={len(raw_text)})")



def _chunk_with_parse_retry(
    chunk: str,
    *,
    language: str | None,
    blocked_terms: list[str] | None,
    attempts: int = 2,
) -> dict[str, Any]:
    """Retry a chunk whose RESPONSE was unparsable, before falling back.

    llm_client's with_retry only covers transport errors; a syntactically
    broken model answer raised ValueError straight through and the caller
    substituted heuristic NER for the chunk — which the provenance gate then
    rightly rejects for the whole run. One well-formed second attempt is
    cheaper than losing the night's publish.
    """
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return _extract_gpustack_chunk(
                chunk, language=language, blocked_terms=blocked_terms
            )
        except ValueError as exc:
            last = exc
            logger.warning(
                "Chunk answer unparsable (attempt %d/%d): %s",
                attempt + 1, attempts, exc,
            )
    assert last is not None
    raise last


def _extract_gpustack(
    text: str,
    use_llm_metadata: bool,
    language: str | None = None,
    blocked_terms: list[str] | None = None,
) -> dict[str, Any]:
    """Full GPUStack extraction with chunking."""
    from config import GPUSTACK_BASE_URL

    if not GPUSTACK_BASE_URL:
        logger.warning("GPUSTACK_BASE_URL not set; using fallback extraction.")
        result = _extract_fallback(text)
        result["degradation"] = {"chunks": 1, "fallback_chunks": 1, "reasons": ["not_configured"]}
        return result

    chunks = _chunk_text(text)
    all_persons: list[dict[str, Any]] = []
    merged_metadata: dict[str, Any] = {}
    fallback_chunks = 0
    failure_reasons: list[str] = []

    for offset, chunk in chunks:
        try:
            result = _chunk_with_parse_retry(
                chunk,
                language=language,
                blocked_terms=blocked_terms,
            )
        except Exception as exc:
            logger.warning("GPUStack chunk failed (offset=%d): %s", offset, exc)
            fallback_chunks += 1
            reason = type(exc).__name__
            if reason not in failure_reasons:
                failure_reasons.append(reason)
            result = _extract_fallback(chunk)

        for p in result.get("persons") or []:
            coerced = _coerce_person(p)
            if coerced is None:
                continue
            # Adjust source offset by chunk offset
            if coerced["source_offset"] is not None:
                coerced["source_offset"] += offset
            all_persons.append(coerced)

        # Merge metadata from first chunk that has content
        if not merged_metadata.get("title") and result.get("metadata"):
            merged_metadata = _coerce_metadata(result["metadata"])

    persons = all_persons
    metadata = merged_metadata or _coerce_metadata({})

    bibtex = ""
    if use_llm_metadata:
        bibtex = _build_bibtex(metadata)

    if fallback_chunks:
        # Loud, because the previous behaviour was to substitute the heuristic
        # extractor per failed chunk and still label the document "gpustack".
        # In CI every chunk 403s (Actions cannot reach the GPUStack host), so
        # the published corpus was regex output wearing the model's name.
        logger.error(
            "Extraction degraded: %d/%d chunk(s) fell back to heuristic NER (%s)",
            fallback_chunks, len(chunks), ", ".join(failure_reasons) or "unknown",
        )

    return {
        "persons": persons,
        "metadata": metadata,
        "bibtex": bibtex,
        "degradation": {
            "chunks": len(chunks),
            "fallback_chunks": fallback_chunks,
            "reasons": failure_reasons,
        },
    }


# ──────────────────────────────────────────────
# Public API
# ──────────────────────────────────────────────

def extract_persons_and_metadata(
    text: str,
    *,
    use_llm_metadata: bool = True,
    language: str | None = None,
    feedback_path: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    """
    Extract person mentions and document metadata from *text*.

    Uses GPUStack Qwen3 when GPUSTACK_BASE_URL is set in .env.gpustack;
    falls back to heuristic regex NER otherwise.

    Parameters
    ----------
    text : str
        Full text of the historical source document.
    use_llm_metadata : bool
        If True, also extract/generate document metadata and BibTeX.

    Returns
    -------
    dict with keys: "persons", "metadata", "bibtex"
    """
    if not text or not text.strip():
        return {"persons": [], "metadata": {}, "bibtex": ""}

    text = _sanitise_text(text)
    feedback_store = _load_entity_feedback(feedback_path)
    feedback_terms = _feedback_terms_for_prompt(feedback_store)

    from config import EXTRACTION_SEED, GPUSTACK_BASE_URL, GPUSTACK_MODEL_TEXT

    if GPUSTACK_BASE_URL:
        result = _extract_gpustack(
            text,
            use_llm_metadata,
            language=language,
            blocked_terms=feedback_terms,
        )
        # Report the engine that ACTUALLY produced these persons. When some or
        # all chunks fell back, "gpustack" alone is a false provenance claim.
        deg = result.get("degradation") or {}
        n_chunks = deg.get("chunks", 0) or 0
        n_fallback = deg.get("fallback_chunks", 0) or 0
        if n_fallback == 0:
            provider = "gpustack"
        elif n_fallback >= n_chunks:
            provider = "heuristic"  # nothing came from the model
        else:
            provider = "mixed"
        result["engine"] = {
            "provider": provider,
            "role": "text",
            "model": GPUSTACK_MODEL_TEXT if provider != "heuristic" else None,
            "seed": EXTRACTION_SEED,
            "configured_provider": "gpustack",
            "chunks": n_chunks,
            "fallback_chunks": n_fallback,
            "degraded_reasons": deg.get("reasons") or [],
        }
    else:
        result = _extract_fallback(text)
        if use_llm_metadata:
            result["bibtex"] = _build_bibtex(result["metadata"])
        result["engine"] = {"provider": "heuristic", "model": None}

    filtered_persons, flagged = _filter_and_reweight_persons(
        result.get("persons") or [],
        blocked_terms=feedback_terms,
        source_id=source_id,
    )
    result["persons"] = _dedup_persons(filtered_persons)

    if feedback_path:
        if flagged:
            _record_problem_entities(feedback_store, flagged)
        _save_entity_feedback(feedback_path, feedback_store)

    kept = result["persons"]
    extracted_total = len(kept) + len(flagged)
    reason_counts: dict[str, int] = {}
    for f in flagged:
        r = f.get("reason", "unknown")
        reason_counts[r] = reason_counts.get(r, 0) + 1
    result["quality"] = {
        "filtered_problem_entities": len(flagged),
        "feedback_store": feedback_path,
        # M9.3: per-document extraction-noise breakdown — a prompt change
        # that floods the output with fragments must be visible as a number
        "noise": {
            "extracted_total": extracted_total,
            "kept": len(kept),
            "filtered": len(flagged),
            "filtered_by_reason": reason_counts,
            "low_confidence_kept": sum(
                1 for p in kept if _safe_float(p.get("confidence"), 0.5) < 0.5
            ),
            "noise_share": round(len(flagged) / extracted_total, 4)
            if extracted_total
            else 0.0,
        },
    }
    return result
