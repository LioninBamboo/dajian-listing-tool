"""Fact-sheet extraction and comparison for general semantic hallucination detection.

Design: the LLM is used ONLY as an extractor — it turns free-form listing copy
into a structured fact sheet (materials / features / counts / capacity /
certifications / dimensions). The hallucination judgment itself is a
deterministic diff between the source fact sheet and the live fact sheet, so
results are reproducible, auditable, and cheap to cache.

This closes the long tail that per-pattern rule tables cannot enumerate
(e.g. source "600D Oxford" published as "Canvas" — no rule chain existed).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Any, Mapping

from src.utils.dimension_helpers import (
    extract_explicit_source_depth,
    normalize_dimension_orientation,
    validate_item_depth,
)

FACT_SHEET_VERSION = 4
FACT_SHEET_RULESET_VERSION = "fact-sheet-rules-v2"
FACT_SHEET_CACHE_SCHEMA_VERSION = 1

# Deterministic material lexicon — backstop for LLM extraction misses.
# qwen-plus reliably extracts materials from spec fields but can read a
# title material as a product-type word ("Canvas Bell Tent" → no canvas
# claim). Multi-word terms must come before their single-word suffixes.
_MATERIAL_LEXICON: tuple[str, ...] = (
    "stainless steel", "tempered glass", "solid wood", "memory foam",
    "genuine leather", "real leather", "top grain leather", "full grain leather",
    "synthetic leather", "pu leather", "faux leather", "bonded leather",
    "leatherette", "particle board",
    "engineered wood", "canvas", "oxford", "polyester", "nylon", "cotton",
    "linen", "velvet", "boucle", "suede", "oak", "pine", "teak", "walnut",
    "acacia", "bamboo", "eucalyptus", "rubberwood", "mdf", "plywood",
    "rattan", "wicker", "aluminum", "aluminium", "iron", "brass", "copper",
    "marble", "granite", "ceramic", "abs", "pvc", "acrylic", "resin",
    "concrete", "cement", "steel", "glass", "foam", "leather",
)

_STOPWORDS = {
    "a", "an", "and", "de", "for", "in", "of", "or", "the", "to", "with",
    "high", "quality", "premium", "durable", "new", "style", "design",
}

_DIMENSION_TOLERANCE = {"length": 1.0, "width": 1.0, "height": 1.0, "depth": 1.0, "weight": 2.0}

# Claims that mean the same thing but share no tokens. When a live claim
# matches a group, it is supported if the source sheet matches the same group.
_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"4 season", "four season", "all season", "year round", "year-round", "all year"}),
    frozenset({"foldable", "folding", "collapsible", "drop leaf", "drop-leaf"}),
    frozenset({"water resistant", "water-resistant", "withstand rain", "rain resistant"}),
    frozenset({"assembly required", "setup required", "needs assembly"}),
    # Supplier titles and marketing copy use "modular" for sectional / sofa-set
    # families; the live rewrite often shortens that to "modular design".
    frozenset({"modular", "modular design", "modular sectional", "modular living room furniture"}),
    frozenset({"adjustable height", "height adjustable", "hydraulic adjustment", "hydraulic lift"}),
    # MGO is the abbreviation for magnesium oxide (a concrete-like planter/board
    # material); source often spells it out while the title uses "MGO" — same thing.
    frozenset({"mgo", "magnesium oxide", "magnesium oxide (mgo)", "mgo cement", "magnesia"}),
    # Surface treatment wording (trellis W1586*: source says "powder coating",
    # live/extractor often says "powder coated" — not a material upgrade).
    frozenset({
        "powder coated",
        "powder coating",
        "powder-coat",
        "powder-coated",
        "powder-coating",
        "powder coat",
    }),
    # PU is the ubiquitous shorthand for polyurethane (air hoses, coatings, foam,
    # PU leather). Source often writes "PU" while the generated copy expands it to
    # "polyurethane" — same material, not a hallucinated upgrade.
    frozenset({"pu", "polyurethane", "pu (polyurethane)", "polyurethane (pu)"}),
    # PP casters / polypropylene parts. Source specs often say "PP" while the
    # listing expands it; this is the same polymer, not a material upgrade.
    frozenset({"pp", "polypropylene", "pp (polypropylene)", "polypropylene (pp)"}),
    # PC is the ubiquitous shorthand for polycarbonate (fan cages, lamp shades,
    # clear panels). Source often writes "PC" / "Crystal,PC" while generated
    # copy expands to "polycarbonate" - same polymer, not a material upgrade.
    frozenset({"pc", "polycarbonate", "pc (polycarbonate)", "polycarbonate (pc)"}),
    # PVC is the ubiquitous shorthand for polyvinyl chloride (hoses, mats, panels).
    frozenset({"pvc", "polyvinyl chloride", "pvc (polyvinyl chloride)", "polyvinyl chloride (pvc)"}),
    # GIGA writes "Rubber Wood"; copy normalises to "Rubberwood" (N710 vanities).
    frozenset({"rubberwood", "rubber wood", "rubber-wood"}),
    # eBay upholstery aspect canonicalizes microsuede → Microfiber.
    frozenset({
        "microfiber",
        "microfibre",
        "microsuede",
        "micro suede",
        "micro-suede",
        "microfiber fabric",
        "microsuede fabric",
    }),
    # Soft-fill / cushion wording: suppliers often say sponge while the live
    # rewrite expands to foam / memory foam — same fill, not an upgrade.
    frozenset({
        "foam",
        "memory foam",
        "high density foam",
        "high-density foam",
        "sponge",
        "spongy foam",
        "foam cushion",
        "sponge cushion",
    }),
    # Linen family spellings (flax fibre vs linen fabric).
    frozenset({
        "linen",
        "flax",
        "linen fabric",
        "flax linen",
        "linen blend",
    }),
    # MDF expansions: sheet extractors sometimes expand the acronym.
    frozenset({
        "mdf",
        "medium density fiberboard",
        "medium-density fiberboard",
        "medium density fibreboard",
        "medium-density fibreboard",
    }),
    # UK/US metal spelling (W1675*): source aluminium vs live aluminum -- same metal.
    # Mirror microfibre/microfiber and fibreboard/fiberboard pairs already above.
    frozenset({
        "aluminum",
        "aluminium",
        "aluminum alloy",
        "aluminium alloy",
    }),
    # Non-genuine leather family. Bare "leather" is deliberately absent.
    frozenset({
        "pu leather",
        "faux leather",
        "leatherette",
        "synthetic leather",
        "vegan leather",
        "bonded leather",
        "artificial leather",
        "imitation leather",
    }),
)

# Generalization is safe, specialization is the hallucination direction:
# live "fabric" backed by source "corduroy" is fine; live "polyester" backed
# by source "corduroy" is a violation. Leather is deliberately absent — the
# PU-leather→leather upgrade family belongs to the rule engine's chains.
_GENERIC_MATERIAL_MEMBERS: dict[str, frozenset[str]] = {
    "fabric": frozenset({
        "chenille", "corduroy", "velvet", "polyester", "cotton", "linen",
        "oxford", "canvas", "boucle", "suede", "mesh", "nylon", "upholstery",
    }),
    "wood": frozenset({
        "oak", "pine", "teak", "walnut", "acacia", "bamboo", "eucalyptus",
        "rubberwood", "mdf", "plywood", "hardwood", "solid wood",
    }),
    "metal": frozenset({
        "steel", "iron", "aluminum", "aluminium", "alloy", "brass", "copper", "chrome",
    }),
    "plastic": frozenset({
        "abs", "pvc", "acrylic", "polypropylene", "hdpe", "resin",
    }),
    # 2026-07-26: "engineered wood" is the US retail umbrella term for exactly
    # these panel products — a source listing "MDF / particle board / melamine"
    # genuinely IS engineered wood, so flagging it wasted 12 CRITICAL slots.
    # Membership is still required: a chenille-and-foam sofa whose copy claims
    # an "engineered wood frame" has no member here and keeps flagging, which
    # is correct — the source never states a frame material at all.
    "engineered wood": frozenset({
        "mdf", "particle board", "particleboard", "melamine", "plywood",
        "chipboard", "fiberboard", "osb", "veneer", "composite wood",
    }),
    "engineered wood frame": frozenset({
        "mdf", "particle board", "particleboard", "melamine", "plywood",
        "chipboard", "fiberboard", "osb", "veneer", "composite wood",
    }),
    # Owner rule 2026-11-03: rubberwood / eucalyptus / acacia count as solid
    # wood. MDF / particleboard / veneer / engineered wood do not.
    "solid wood": frozenset({
        "rubberwood", "rubber wood", "eucalyptus", "acacia", "hardwood",
    }),
    # HDPE/polyethylene is what "PE rattan" is made of. Requiring a PE member
    # keeps a polyester+PU tent claiming HDPE flagged (W2505P427760).
    "hdpe": frozenset({
        "pe rattan", "polyethylene", "pe wicker", "hdpe",
    }),
    "polyethylene": frozenset({
        "pe rattan", "polyethylene", "pe wicker", "hdpe",
    }),
}

_CAPACITY_UNIT_WORDS = ("person", "people", "seat", "seater", "occupant")

# Unsupported feature claims in these families are refund/safety-grade (HIGH);
# everything else (use-case phrasing, comfort words) reports as MEDIUM.
_HIGH_RISK_FEATURE_PATTERN = re.compile(
    r"usb|charg|power|electric|outlet|heat|warm|cool|massage|vibrat|"
    r"waterproof|water[\s-]*resist|weather|fireproof|fire[\s-]*resist|"
    # any "-proof" / "-resistant" property claim (rust/corrosion/uv/frost/scratch…)
    r"[a-z]{3,}[\s-]*proof|[a-z]{3,}[\s-]*resist\w*|corros\w*|rust\b|uv[\s-]|frost|"
    r"food[\s-]*grade|oe[\s-]*grade|heavy[\s-]*duty|"
    r"lock|safety|anti[\s-]*tip|certified|certification|tsa|ul\b|astm|"
    r"reclin|swivel|fold|convert|adjust",
    re.IGNORECASE,
)

# Subjective/aesthetic claims that are not falsifiable against a source spec.
# 2026-07-26: these produced ~2.9k MEDIUM rows per audit ("comfortable",
# "modern", "sturdy", "ergonomic"), burying the ~200 real CRITICAL findings
# and making every report read as "still thousands of problems". A buyer
# cannot be refunded for a sofa that is insufficiently "modern"; a claim only
# belongs in the fact sheet if the source could contradict it.
#
# Deliberately NOT listed here (they stay checked because they are verifiable
# and refund-relevant): waterproof, foldable, adjustable, reclining, locking,
# portable, expandable, reversible, and anything _HIGH_RISK_FEATURE_PATTERN
# matches — that pattern is applied first and always wins.
_SUBJECTIVE_FEATURE_PATTERN = re.compile(
    r"^(?:"
    r"comfort\w*|cozy|cosy|relax\w*|soft|plush|luxur\w*|elegant|stylish|"
    r"modern|contemporary|classic|traditional|rustic|minimalist|chic|sleek|"
    r"beautiful|attractive|premium|high[\s-]*quality|quality|durable|sturdy|"
    r"robust|strong|reliable|versatile|multi[\s-]*functional|practical|"
    r"convenient|ergonomic|spacious|roomy|generous|compact|space[\s-]*saving|"
    r"lightweight|easy[\s-]*(?:to[\s-]*)?(?:clean|assemble|use|move|maintain)|"
    r"easy[\s-]*assembly|hassle[\s-]*free\s*\w*|simple\s*\w*|"
    r"perfect\s*\w*|ideal\s*\w*|great\s*\w*|excellent\s*\w*|"
    # descriptive / aesthetic framing (HIGH_RISK is checked first, so real
    # property claims like "corrosion-resistant finish" still get blocked):
    r"decorative|decor|ornamental|natural(?:[\s-]*look\w*)?|inviting|charming|"
    r"aesthetic|timeless|refined|tasteful|understated|vibrant|bold|airy|fresh|"
    r"effortless|eye[\s-]*catching|statement|accent|"
    r"freestanding|free[\s-]*standing|floor[\s-]*standing|standalone|tabletop|"
    r"ready[\s-]*to[\s-]*use|use[\s-]*ready|no[\s-]*assembly|pre[\s-]*assembled|"
    r"assembly[\s-]*free|no[\s-]*tools|"
    r"[a-z]+[\s-]*(?:design|shape|style|finish|look|tone|profile|silhouette|feel|accent)|"
    r"indoor|outdoor|indoor\s*/?\s*outdoor|home|office|living\s*room|bedroom"
    r")$",
    re.IGNORECASE,
)


def is_subjective_feature(feature: str) -> bool:
    """Aesthetic/comfort wording a source spec can never contradict.

    High-risk (safety/function) wording always wins, so "easy to clean
    waterproof cover" is still checked.
    """
    text = re.sub(r"[\s-]+", " ", str(feature or "").strip().lower())
    if not text:
        return True
    if _HIGH_RISK_FEATURE_PATTERN.search(text):
        return False
    return bool(_SUBJECTIVE_FEATURE_PATTERN.match(text))

_EXTRACTION_PROMPT = """You are a strict information extractor. Read the product listing content below and output ONLY a JSON object with the factual claims it makes. Do not infer, do not normalize beyond lowercasing, do not add claims that are not explicitly stated.

JSON schema:
{
  "materials": ["lowercase material claims, e.g. \\"600d oxford fabric\\", \\"solid wood\\", \\"pvc\\""],
  "features": ["lowercase functional feature claims, e.g. \\"stove jack\\", \\"foldable\\", \\"usb charging port\\", \\"mesh windows\\""],
  "counts": {"lowercase noun": integer, "e.g. doors": 2, "poles": 8},
  "capacity": "person/seat capacity claim like \\"8 person\\" or null",
  "certifications": ["lowercase certification claims, e.g. \\"tsa approved\\", \\"ul listed\\""],
  "dimensions": {"length": number or null, "width": number or null, "height": number or null, "depth": number or null, "weight": number or null}
}

Rules:
1. materials: every material named for the product or its parts, INCLUDING material words inside the TITLE (a "Canvas Bell Tent" title claims "canvas"; a "Solid Wood Desk" title claims "solid wood"). Fabric names (canvas, oxford, polyester, velvet), wood species, metals, leather types, and plastics are all materials.
2. features: functional capabilities and key exclusion/cutout/assembly constraints only (not colors, not style words). INCLUDE usage-capability claims such as "4 season", "year-round use", "waterproof", "foldable", as well as explicit structural/inclusion constraints such as "no faucet cutouts", "faucet not included", or "requires assembly".
3. counts: only explicit quantity claims like "2 doors", "8 poles", "3 tiers", "12 stakes". NEVER treat size/diameter as a count — "8-inch wheels" / "8\" casters" means diameter, not 8 wheels.
4. capacity: only explicit occupancy/seating claims.
5. dimensions: overall product dimensions in inches/lbs if stated (use "depth" only for overall front-to-back depth, never seat/drawer/package depth).
6. Output raw JSON only, no markdown fences.

LISTING CONTENT:
"""


def fact_sheet_content_hash(title: str, description: str, structured: Mapping[str, Any] | None) -> str:
    """Stable hash of the exact inputs an extraction would see."""
    normalized = json.dumps(
        {
            "v": FACT_SHEET_VERSION,
            "title": title or "",
            "description": re.sub(r"\s+", " ", str(description or "")).strip(),
            "structured": {str(k): str(v) for k, v in sorted((structured or {}).items())},
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def ensure_fact_sheet_cache(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_sheet_cache (
            content_hash TEXT PRIMARY KEY,
            sheet_json TEXT NOT NULL,
            fact_sheet_version INTEGER NOT NULL DEFAULT 0,
            ruleset_version TEXT NOT NULL DEFAULT '',
            source_kind TEXT NOT NULL DEFAULT 'listing_content',
            model_status TEXT NOT NULL DEFAULT 'unknown',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    existing_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(fact_sheet_cache)").fetchall()
    }
    migrations = {
        "fact_sheet_version": "INTEGER NOT NULL DEFAULT 0",
        "ruleset_version": "TEXT NOT NULL DEFAULT ''",
        "source_kind": "TEXT NOT NULL DEFAULT 'listing_content'",
        "model_status": "TEXT NOT NULL DEFAULT 'unknown'",
    }
    for column, definition in migrations.items():
        if column not in existing_columns:
            conn.execute(f"ALTER TABLE fact_sheet_cache ADD COLUMN {column} {definition}")
    conn.commit()


def get_fact_sheet_cache_record(conn, content_hash: str) -> dict | None:
    """Return a current-version cache record, including provenance."""
    ensure_fact_sheet_cache(conn)
    row = conn.execute(
        """
        SELECT content_hash, sheet_json, created_at, fact_sheet_version,
               ruleset_version, source_kind, model_status
        FROM fact_sheet_cache
        WHERE content_hash = ?
          AND fact_sheet_version = ?
          AND ruleset_version = ?
        """,
        (content_hash, FACT_SHEET_VERSION, FACT_SHEET_RULESET_VERSION),
    ).fetchone()
    if not row:
        return None
    try:
        return {
            "content_hash": row[0],
            "sheet": json.loads(row[1]),
            "created_at": row[2],
            "fact_sheet_version": row[3],
            "ruleset_version": row[4],
            "source_kind": row[5],
            "model_status": row[6],
        }
    except (TypeError, ValueError):
        return None


def get_cached_fact_sheet(conn, content_hash: str) -> dict | None:
    record = get_fact_sheet_cache_record(conn, content_hash)
    return record["sheet"] if record else None


def store_fact_sheet(
    conn,
    content_hash: str,
    sheet: Mapping[str, Any],
    *,
    source_kind: str = "listing_content",
    model_status: str = "extracted",
) -> None:
    ensure_fact_sheet_cache(conn)
    conn.execute(
        """
        INSERT OR REPLACE INTO fact_sheet_cache (
            content_hash, sheet_json, fact_sheet_version, ruleset_version,
            source_kind, model_status
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            content_hash,
            json.dumps(sheet, ensure_ascii=False),
            FACT_SHEET_VERSION,
            FACT_SHEET_RULESET_VERSION,
            str(source_kind or "listing_content"),
            str(model_status or "unknown"),
        ),
    )
    conn.commit()


def _strip_html(value: str) -> str:
    import html as _html

    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", _html.unescape(text)).strip()


def lexical_materials(text: str) -> set[str]:
    """Deterministic material-term scan (longest match wins per position)."""
    found: set[str] = set()
    haystack = " " + re.sub(r"\s+", " ", str(text or "").lower()) + " "
    consumed = haystack
    for term in _MATERIAL_LEXICON:
        pattern = rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
        if re.search(pattern, consumed):
            found.add(term)
            consumed = re.sub(pattern, " ", consumed)
    return found


def _normalize_sheet(raw: Mapping[str, Any]) -> dict:
    def _str_list(value) -> list[str]:
        if not isinstance(value, list):
            return []
        return sorted({re.sub(r"\s+", " ", str(v)).strip().lower() for v in value if str(v).strip()})

    counts: dict[str, int] = {}
    for key, value in (raw.get("counts") or {}).items() if isinstance(raw.get("counts"), Mapping) else []:
        try:
            counts[str(key).strip().lower()] = int(value)
        except (TypeError, ValueError):
            continue

    dimensions: dict[str, float | None] = {}
    raw_dims = raw.get("dimensions") if isinstance(raw.get("dimensions"), Mapping) else {}
    for axis in ("length", "width", "height", "depth", "weight"):
        try:
            dimensions[axis] = float(raw_dims.get(axis)) if raw_dims.get(axis) is not None else None
        except (TypeError, ValueError):
            dimensions[axis] = None

    capacity = raw.get("capacity")
    capacity = re.sub(r"\s+", " ", str(capacity)).strip().lower() if capacity else None

    return {
        "materials": _str_list(raw.get("materials")),
        "features": _str_list(raw.get("features")),
        "counts": counts,
        "capacity": capacity or None,
        "certifications": _str_list(raw.get("certifications")),
        "dimensions": dimensions,
    }


_DIAMETER_WHEEL_CLAIM = re.compile(
    r"\b(?P<n>\d+(?:\.\d+)?)\s*(?:-|–)?\s*(?:inch(?:es)?|in\.?|\"|”)\s+"
    r"(?:[a-z0-9/-]+\s+){0,3}?(?P<noun>wheels?|casters?|tires?)\b",
    re.IGNORECASE,
)


def _strip_diameter_misread_counts(counts: Mapping[str, int], text: str) -> dict[str, int]:
    """Drop wheel/caster/tire counts that are really diameter claims (8-inch wheels)."""
    if not counts:
        return {}
    hay = str(text or "")
    diameter_hits: set[tuple[int, str]] = set()
    for match in _DIAMETER_WHEEL_CLAIM.finditer(hay):
        try:
            n = int(float(match.group("n")))
        except (TypeError, ValueError):
            continue
        noun = match.group("noun").lower()
        stem = noun[:-1] if noun.endswith("s") else noun
        diameter_hits.add((n, stem))
        diameter_hits.add((n, stem + "s"))
    if not diameter_hits:
        return dict(counts)

    cleaned: dict[str, int] = {}
    for noun, count in counts.items():
        key = str(noun).strip().lower()
        stem = key[:-1] if key.endswith("s") else key
        if (count, key) in diameter_hits or (count, stem) in diameter_hits or (count, stem + "s") in diameter_hits:
            continue
        cleaned[key] = count
    return cleaned


def extract_fact_sheet(
    title: str,
    description: str,
    structured: Mapping[str, Any] | None = None,
    *,
    timeout: float = 20.0,
) -> dict | None:
    """LLM extraction of a fact sheet. Returns None on any failure so callers
    can fall back to rules-only checking (never block the audit on the LLM)."""
    api_key = os.getenv("QWEN_API_KEY")
    if not api_key:
        return None

    parts = [f"TITLE: {title or ''}"]
    for key, value in (structured or {}).items():
        rendered = ", ".join(str(v) for v in value) if isinstance(value, list) else str(value)
        parts.append(f"{key}: {rendered}")
    parts.append(f"DESCRIPTION: {_strip_html(description)[:6000]}")
    content = "\n".join(parts)
    backstop_materials = lexical_materials(content)

    try:
        from openai import OpenAI

        client = OpenAI(
            api_key=api_key,
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            timeout=timeout,
            max_retries=1,
        )
        response = client.chat.completions.create(
            model=os.getenv("FACT_SHEET_MODEL", "qwen-plus"),
            messages=[
                {"role": "system", "content": "You output only raw JSON."},
                {"role": "user", "content": _EXTRACTION_PROMPT + content},
            ],
            temperature=0.0,
            max_tokens=900,
        )
        text = (response.choices[0].message.content or "").strip()
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        raw = json.loads(text)
        if not isinstance(raw, Mapping):
            return None
        sheet = _normalize_sheet(raw)
        # Deterministic backstop: material words the LLM read as product-type
        # nouns ("Canvas Bell Tent") are still material claims.
        sheet["materials"] = sorted(set(sheet["materials"]) | backstop_materials)
        return sheet
    except Exception as exc:
        logging.warning("[FactSheet] extraction failed: %s", exc)
        return None


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return {w.rstrip("s") if len(w) > 3 else w for w in words if w not in _STOPWORDS}


# Spelled-out counts: "two-seater" carries the same claim as "2 person" but has
# no digit, so it used to fall through to token equality and report a conflict.
_WORD_NUMBERS: dict[str, int] = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12,
}

_COUNT_WORD_NUMBERS: dict[str, int] = {
    **_WORD_NUMBERS,
    "single": 1,
}

_COUNT_DIMENSION_UNIT = (
    r"(?:inch(?:es)?|in\.?|\"|”|cm|mm|ft|feet|lbs?|pounds?|kg|kilograms?|"
    # Engine / electrical / volume units: "52cc ... Chain", "8500 RPM Guide Bar".
    r"cc|rpm|volts?|watts?|kw|hp|mah|gal(?:lons?)?|oz|qt|ml|lit(?:er|re)s?|°|deg(?:rees?)?)"
)

# Standard US mattress occupancy. Only sizes with an unambiguous count are
# listed: "king" is deliberately mapped to 2 sleepers, so a live "king size"
# against a source "4 person" still reports — sofa-bed occupancy is a judgment
# call that belongs to a human, not to this table.
_BED_SIZE_OCCUPANCY: dict[str, int] = {
    "twin": 1, "single": 1, "twin xl": 1,
    "full": 2, "double": 2, "queen": 2, "king": 2, "california king": 2,
}

# Noise words that carry no capacity information ("queen size" == "queen").
_CAPACITY_NOISE = re.compile(r"\b(?:size|sized|bed|mattress)\b")


def _capacity_numbers(text: str) -> tuple[int, int] | None:
    """Parse a capacity claim into an inclusive (low, high) range.

    "8 person" → (8, 8); "4-8 person" → (4, 8); "seats 6" → (6, 6);
    "two-seater" → (2, 2); "queen size" → (2, 2).
    Unit words (person/seat/seater/occupant) are treated as equivalent.
    Returns None when no count can be derived.
    """
    normalized = str(text or "").lower()
    if not normalized:
        return None
    normalized = _CAPACITY_NOISE.sub(" ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not normalized:
        return None
    range_match = re.search(r"(\d+)\s*(?:-|to|~)\s*(\d+)", normalized)
    if range_match:
        low, high = int(range_match.group(1)), int(range_match.group(2))
        return (min(low, high), max(low, high))
    single = re.search(r"(\d+)", normalized)
    if single:
        value = int(single.group(1))
        return (value, value)
    # Spelled-out count, e.g. "two-seater".
    for word, value in _WORD_NUMBERS.items():
        if re.search(rf"\b{word}\b", normalized):
            return (value, value)
    # Mattress size implies occupancy; longest name first so "california king"
    # and "twin xl" win over the bare "king"/"twin" they contain.
    for name in sorted(_BED_SIZE_OCCUPANCY, key=len, reverse=True):
        if re.search(rf"\b{re.escape(name)}\b", normalized):
            return (_BED_SIZE_OCCUPANCY[name],) * 2
    return None


def _capacity_supported(live_capacity: str, source_capacity: str) -> bool:
    live_range = _capacity_numbers(live_capacity)
    source_range = _capacity_numbers(source_capacity)
    if live_range is None or source_range is None:
        return _tokens(live_capacity) == _tokens(source_capacity)
    return source_range[0] <= live_range[0] and live_range[1] <= source_range[1]


def _explicit_structured_capacity(structured: Mapping[str, Any] | None) -> tuple[int, int] | None:
    """Read a trustworthy seat/capacity count from structured source fields.

    Supplier descriptions can disagree with structured fields. Only fields
    that explicitly describe seats/capacity participate; weight/load capacity
    and dimensional seat fields are excluded.
    """
    for key, raw in _structured_entries(structured):
        key_text = str(key or "").strip().lower()
        rendered = ", ".join(str(value) for value in raw) if isinstance(raw, (list, tuple)) else str(raw or "")
        if any(marker in key_text for marker in ("weight", "load", "depth", "height", "width")):
            continue
        if key_text == "variant":
            if not re.search(r"\b\d+\s*seat(?:s|er)?\b", rendered, re.IGNORECASE):
                continue
        elif not any(
            marker in key_text
            for marker in ("seat", "seating capacity", "occupancy", "capacity")
        ):
            continue
        parsed = _capacity_numbers(rendered)
        if parsed is not None:
            return parsed
    return None


def _word_bounded_phrase_in(phrase: str, text: str) -> bool:
    """True when `phrase` appears in `text` as a whole phrase (not a part-word).

    Short material tokens like ``mdf`` / ``foam`` / ``linen`` must not match
    inside unrelated words (e.g. ``pipeline``, ``sofa``). Bare ``leather``
    is not the ``leather`` inside ``PU Leather`` / ``Leatherette``.
    """
    from src.utils.claim_diff_engine import leather_claim_kind, source_supports_leather_claim

    phrase = re.sub(r"\s+", " ", str(phrase or "").lower()).strip()
    text = re.sub(r"\s+", " ", str(text or "").lower())
    if not phrase or not text:
        return False
    if leather_claim_kind(phrase):
        return source_supports_leather_claim(phrase, text)
    pattern = rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])"
    return re.search(pattern, text) is not None


def _generic_material_supported(material: str, source_materials: list[str]) -> bool:
    """live generic term (fabric/wood/metal/plastic) backed by a specific
    source member of that category is not a hallucination.

    Also accepts the reverse direction for engineered-wood family claims:
    live ``mdf`` / ``particle board`` is supported when the source umbrella
    already says ``engineered wood`` (same retail family, not an upgrade).
    """
    normalized = re.sub(r"\s+", " ", str(material or "").lower()).strip()
    source_text = " ".join(source_materials).lower()
    members = _GENERIC_MATERIAL_MEMBERS.get(normalized)
    if members:
        if any(_word_bounded_phrase_in(member, source_text) for member in members):
            return True
        if _word_bounded_phrase_in(normalized, source_text):
            return True
    # Reverse: live member backed by source umbrella (engineered wood family).
    for umbrella, umbrella_members in _GENERIC_MATERIAL_MEMBERS.items():
        if "engineered wood" not in umbrella:
            continue
        if normalized in umbrella_members or any(
            _word_bounded_phrase_in(normalized, member) for member in umbrella_members
        ):
            if _word_bounded_phrase_in(umbrella, source_text):
                return True
            # Also accept sibling members already present in source.
            if any(_word_bounded_phrase_in(member, source_text) for member in umbrella_members):
                return True
    return False


def _matches_synonym_group(text: str) -> frozenset[str] | None:
    normalized = re.sub(r"[\s-]+", " ", str(text or "").lower())
    for group in _SYNONYM_GROUPS:
        if any(phrase in normalized for phrase in group):
            return group
    return None


def _claim_in_text(claim: str, text: str) -> bool:
    """Is a material/certification claim textually present in `text`?

    True when the claim appears as a substring, when all its significant
    tokens appear, or when it matches via the material lexicon. Used to
    decide whether a fact-sheet violation is *grounded* — a listing cannot
    be "claiming" a material its copy never mentions (the LLM extractor
    sometimes infers foam/veneer from soft-furnishing wording).
    """
    if not text:
        return False
    claim_norm = re.sub(r"\s+", " ", str(claim or "").lower()).strip()
    if not claim_norm:
        return False
    from src.utils.claim_diff_engine import leather_claim_kind, source_supports_leather_claim

    if leather_claim_kind(claim_norm):
        return source_supports_leather_claim(claim_norm, text)
    text_norm = re.sub(r"\s+", " ", str(text).lower())
    if claim_norm in text_norm:
        return True
    claim_tokens = _tokens(claim_norm)
    if claim_tokens and claim_tokens <= _tokens(text_norm):
        return True
    # Lexicon catches variant spellings (rubber wood/rubberwood)
    if claim_norm in lexical_materials(text_norm):
        return True
    # Synonym groups: powder coated ↔ powder coating, foldable ↔ folding, etc.
    group = _matches_synonym_group(claim_norm)
    if group is not None:
        normalized = re.sub(r"[\s-]+", " ", text_norm)
        if any(phrase in normalized for phrase in group):
            return True
    return False


def _supported_by_any(claim: str, source_items: list[str], source_blob_tokens: set[str], source_blob_text: str = "") -> bool:
    """A live claim is supported when any source item shares a token, when the
    claim's tokens all appear in the source sheet, or when claim and source
    express the same thing through a known synonym group (4 season ≈ year-round)."""
    from src.utils.claim_diff_engine import leather_claim_kind, source_supports_leather_claim

    if leather_claim_kind(claim):
        return source_supports_leather_claim(claim, *source_items, source_blob_text)
    claim_tokens = _tokens(claim)
    if not claim_tokens:
        return True
    for item in source_items:
        if claim_tokens & _tokens(item):
            return True
    if claim_tokens <= source_blob_tokens:
        return True
    group = _matches_synonym_group(claim)
    if group is not None:
        normalized_blob = re.sub(r"[\s-]+", " ", source_blob_text.lower())
        return any(phrase in normalized_blob for phrase in group)
    return False


def _noun_count_terms(noun: str) -> tuple[str, ...]:
    raw_noun = str(noun or "").lower().strip()
    if not raw_noun:
        return ()
    noun_key = {
        "shelves": "shelf",
        "tiers": "tier",
        "levels": "level",
    }.get(raw_noun, raw_noun[:-1] if raw_noun.endswith("s") else raw_noun)
    return {
        "shelf": ("shelf", "shelves", "tier", "tiers", "level", "levels"),
        "tier": ("tier", "tiers", "shelf", "shelves", "level", "levels"),
        "drawer": ("drawer", "drawers"),
        "door": ("door", "doors"),
        "pillow": ("pillow", "pillows"),
        "chair": ("chair", "chairs"),
        "pole": ("pole", "poles"),
        "window": ("window", "windows"),
        "net": ("net", "nets"),
        "wheel": ("wheel", "wheels"),
        "caster": ("caster", "casters"),
        "tire": ("tire", "tires"),
        "table": ("table", "tables"),
    }.get(noun_key, (noun_key, noun_key + "s"))


def _is_code_number(hay: str, start: int, end: int) -> bool:
    """True when the digits at ``hay[start:end]`` are part of a SKU / MPN code.

    2026-12-08: "MPN: N842P491825N  Chair ..." parsed as 842 chairs,
    "(Grey+PU)W115181773  Product Features  Chair" as 115181773 chairs and
    "MPN: CPS007-32-S  Chair" as 32 chairs. A count is never glued to a letter
    in front ("N842"), never a dash segment of a code ("007-32"), and never
    followed by a letter and more digits ("842P49").
    """
    before = hay[start - 1] if start > 0 else ""
    if before.isalpha():
        return True
    if before == "-" and start > 1 and hay[start - 2].isalnum():
        return True
    if re.match(r"[A-Za-z]+\d", hay[end:end + 12]):
        return True
    return False


def parse_noun_count(text: str, noun: str, *, singular_fallback: bool = True) -> int | None:
    """Extract an explicit count for ``noun``, or None when unknown/ambiguous.

    Plural with no number is unknown, never 1. Dimensions next to a noun are
    not counts (``47 Inch Chairs``). Hyphenated compounds like ``glass-door``
    do not count as doors.
    """
    hay = str(text or "")
    # "3-in-1" / "5 in 1" is a combo label, not a count of 3 or of 1.
    n_in_1 = bool(re.search(r"\b\d+\s*-?\s*in\s*-?\s*1\b", hay, re.IGNORECASE))
    hay = re.sub(r"\b\d+\s*-?\s*in\s*-?\s*1\b", " ", hay, flags=re.IGNORECASE)
    terms = _noun_count_terms(noun)
    if not hay or not terms:
        return None
    term_alt = "|".join(re.escape(term) for term in sorted(set(terms), key=len, reverse=True))
    values: list[int] = []

    digit_pat = re.compile(
        rf"(?<![\d.])(?P<n>\d+)(?:[-\s]*|(?=[A-Za-z]))"
        rf"(?:[A-Za-z][A-Za-z0-9-]*[-\s]+){{0,2}}"
        rf"(?P<noun>{term_alt})(?![A-Za-z-])",
        re.IGNORECASE,
    )
    for match in digit_pat.finditer(hay):
        if match.end("n") < len(hay) and hay[match.end("n")] == ".":
            continue
        if _is_code_number(hay, match.start("n"), match.end("n")):
            continue
        between = hay[match.end("n"):match.start("noun")]
        if re.match(rf"[\s\-–]*{_COUNT_DIMENSION_UNIT}\b", between, re.IGNORECASE):
            continue
        if re.search(rf"\bof\b", between, re.IGNORECASE):
            continue
        if re.search(r"\bsided\b", between, re.IGNORECASE):
            continue
        # "3-seat convertible sofa bed" counts seats, not sofas.
        if re.search(r"\b(?:seat(?:er|s)?|person|persons|people|passengers?)\b", between, re.IGNORECASE) and not re.match(
            r"seat", match.group("noun"), re.IGNORECASE
        ):
            continue
        # "Each shelf offers 3 adjustable levels" are height positions, not shelves.
        if re.match(r"levels?$", match.group("noun"), re.IGNORECASE) and re.search(
            r"\b(?:adjustable|height|positions?)\b", between, re.IGNORECASE
        ):
            continue
        if re.match(r"[\s\-–]*in[\s\-–]*1\b", between, re.IGNORECASE):
            continue
        spanned = hay[match.start():match.end()]
        if re.search(
            rf"\b{re.escape(match.group('n'))}\s*-?\s*(?:tier|level)s?\b",
            spanned,
            re.IGNORECASE,
        ):
            continue
        values.append(int(match.group("n")))

    word_alt = "|".join(re.escape(word) for word in _COUNT_WORD_NUMBERS)
    word_pat = re.compile(
        rf"\b(?P<w>{word_alt})\b(?:[-\s]+[A-Za-z][A-Za-z0-9-]*){{0,2}}"
        rf"[-\s]+(?P<noun>{term_alt})(?![A-Za-z-])",
        re.IGNORECASE,
    )
    for match in word_pat.finditer(hay):
        if match.start("noun") > 0 and hay[match.start("noun") - 1] == "-":
            continue
        between = hay[match.end("w"):match.start("noun")]
        if re.search(r"\bof\b", between, re.IGNORECASE):
            continue
        if re.search(r"\bsided\b", between, re.IGNORECASE):
            continue
        values.append(_COUNT_WORD_NUMBERS[match.group("w").lower()])

    double_pat = re.compile(
        rf"\b(?:double|pair of)\b(?:[-\s]+[A-Za-z][A-Za-z0-9-]*){{0,2}}"
        rf"[-\s]+(?P<noun>{term_alt})(?![A-Za-z-])",
        re.IGNORECASE,
    )
    for match in double_pat.finditer(hay):
        if match.start("noun") > 0 and hay[match.start("noun") - 1] == "-":
            continue
        noun = str(match.group("noun") or "").lower()
        between = hay[match.start():match.start("noun")]
        # Mattress size "Double Bed" is not a count of two beds.
        if noun in {"bed", "beds"}:
            continue
        if re.search(r"\bsided\b", between, re.IGNORECASE):
            continue
        # "Double Bed with Drawers" / "double door cabinet" — double modifies
        # another noun, not the target.
        after_double = re.search(
            r"\b(?:double|pair of)\b\s*-?\s*([A-Za-z][A-Za-z0-9-]*)",
            hay[match.start():match.end()],
            re.IGNORECASE,
        )
        if after_double:
            first = after_double.group(1).lower()
            noun_roots = {n.rstrip("s") for n in terms}
            # "False Double Deep Drawer" is one deep drawer, not two drawers.
            other_nouns = {"bed", "door", "sided", "deep", "layer", "layered", "wide", "size", "decker", "walled"}
            if first.rstrip("s") in other_nouns and first.rstrip("s") not in noun_roots:
                continue
        values.append(2)

    # "2 Pack Metal Garden Trellis" / "4 Pack Adjustable Support Pole": a pack
    # count names how many of the noun ship, with up to four words between
    # ("4PCS 8IN CASTER": a size token may sit in between).
    pack_pat = re.compile(
        rf"(?<![\d.A-Za-z])(?P<n>\d+)\s*-?\s*(?:pack|pk|pcs?|pieces?)\b"
        rf"(?:[-\s]+[A-Za-z0-9][A-Za-z0-9-]*){{0,4}}?[-\s]+(?P<noun>{term_alt})(?![A-Za-z-])",
        re.IGNORECASE,
    )
    for match in pack_pat.finditer(hay):
        if re.search(r"[,;:|]", hay[match.end("n"):match.start("noun")]):
            continue
        values.append(int(match.group("n")))

    set_pat = re.compile(
        rf"\bset\s+of\s+(?P<n>\d+)\s+(?:{term_alt})\b",
        re.IGNORECASE,
    )
    for match in set_pat.finditer(hay):
        values.append(int(match.group("n")))

    unique = set(values)
    if len(unique) == 1:
        return next(iter(unique))
    if len(unique) > 1:
        return None

    singulars = [term for term in terms if not term.endswith("s")]
    plurals = [term for term in terms if term.endswith("s")]
    if singulars:
        singular_pat = re.compile(
            rf"(?<![A-Za-z0-9-])(?:{'|'.join(re.escape(term) for term in singulars)})(?![A-Za-z0-9-])",
            re.IGNORECASE,
        )
    else:
        singular_pat = None
    if plurals:
        plural_pat = re.compile(
            rf"(?<![A-Za-z0-9-])(?:{'|'.join(re.escape(term) for term in plurals)})(?![A-Za-z0-9-])",
            re.IGNORECASE,
        )
    else:
        plural_pat = None
    if not singular_fallback:
        return None
    if singular_pat and singular_pat.search(hay) and not (plural_pat and plural_pat.search(hay)):
        # "Double Bed" is a mattress size, not a count of one bed.
        if re.search(r"\bdouble\s+beds?\b", hay, re.IGNORECASE) and any(
            term in {"bed", "beds"} for term in terms
        ):
            return None
        # "2-sided panel" names a panel that is two-sided, not a count of 1.
        singular_alt = "|".join(re.escape(term) for term in singulars)
        if re.search(rf"\bsided\s+(?:{singular_alt})\b", hay, re.IGNORECASE):
            return None
        # Descriptive compound labels like "Seat Height", "Seat Depth", "Seat Cushion",
        # or "Button Tufted" describe a feature/dimension, not a quantity of 1.
        hay_no_attr_compound = re.sub(
            r"\bseat\s+(?:height|depth|width|cushion|cushions|cover|covers|material|back|fill|style)\b|"
            r"\bbutton[-\s]+tufted\b",
            " ",
            hay,
            flags=re.IGNORECASE,
        )
        if not singular_pat.search(hay_no_attr_compound):
            return None
        if n_in_1:
            return None
        return 1
    return None


def _count_claim_in_text(count: int, noun: str, text: str, *, singular_fallback: bool = True) -> bool:
    """Recognize an explicit source count, including tier/shelf wording."""
    try:
        wanted = int(count)
    except (TypeError, ValueError):
        return False
    parsed = parse_noun_count(text, noun, singular_fallback=singular_fallback)
    if parsed == wanted:
        return True
    raw_noun = str(noun or "").lower()
    noun_key = {
        "shelves": "shelf",
        "tiers": "tier",
        "levels": "level",
    }.get(raw_noun, raw_noun.rstrip("s"))
    synonyms = {
        "shelf": ("shelf", "shelves", "tier", "tiers", "level", "levels"),
        "tier": ("tier", "tiers", "shelf", "shelves", "level", "levels"),
    }.get(noun_key, (noun_key, noun_key + "s") if noun_key else ())
    if not synonyms:
        return False
    terms = "|".join(re.escape(term) for term in synonyms)
    hay = str(text or "")
    hay = re.sub(r"\b\d+\s*-?\s*in\s*-?\s*1\b", " ", hay, flags=re.IGNORECASE)

    def _non_count_gap(gap: str) -> bool:
        if re.search(rf"{_COUNT_DIMENSION_UNIT}\b", gap, re.IGNORECASE):
            return True
        if re.search(r"\bsided\b", gap, re.IGNORECASE):
            return True
        if re.search(r"\bof\s+the\b", gap, re.IGNORECASE):
            return True
        if re.search(r"\bdouble\b", gap, re.IGNORECASE) and re.search(r"\bbeds?\b", gap + " ", re.IGNORECASE):
            return True
        return False

    compact = re.compile(
        rf"(?<![\d.])(?P<n>{wanted})(?P<gap>\s*[-\s]*)(?:{terms})(?![a-z])",
        re.IGNORECASE,
    )
    for match in compact.finditer(hay):
        after_number = hay[match.end("n"):]
        if re.match(rf"[\s\-–]*{_COUNT_DIMENSION_UNIT}\b", after_number, re.IGNORECASE):
            continue
        if re.match(r"[\s\-–]*sided\b", after_number, re.IGNORECASE):
            continue
        if _non_count_gap(match.group("gap")):
            continue
        return True
    # Source copy often qualifies a component count (``1 main net`` or
    # ``2 side triangular nets``). Keep this bounded to two words so a
    # broader aggregate such as ``1 of 2 nets`` is not treated as the same
    # claim. Dimension units (``8-inch``, ``47 Inch``) and ``one of the``
    # / ``-sided`` are not counts.
    qualified = re.compile(
        rf"(?<![\d.])(?P<n>{wanted})(?P<gap>\s+(?:[a-z]+\s+){{1,2}})(?:{terms})(?![a-z])",
        re.IGNORECASE,
    )
    for match in qualified.finditer(hay):
        if _non_count_gap(match.group("gap")):
            continue
        return True
    return False


def _count_is_explicit(noun: str, count: int, text: str | None) -> bool:
    """True when ``text`` states ``count`` with a number, not only a singular mention."""
    if text is None:
        return True
    if parse_noun_count(text, noun, singular_fallback=False) == count:
        return True
    return _count_claim_in_text(count, noun, text, singular_fallback=False)


def _resolved_count(noun: str, sheet_count, text: str | None) -> int | None:
    """Use a sheet count only when the matching text corroborates it.

    When ``text`` is omitted (legacy callers / cached sheets without copy),
    keep the historical sheet comparison except that a bare 0 stays untrusted.
    """
    if text is not None:
        parsed = parse_noun_count(text, noun)
        if parsed is not None:
            return parsed
        if sheet_count is None:
            return None
        try:
            n = int(sheet_count)
        except (TypeError, ValueError):
            return None
        if _count_claim_in_text(n, noun, text):
            return n
        return None
    if sheet_count is None:
        return None
    try:
        n = int(sheet_count)
    except (TypeError, ValueError):
        return None
    if n == 0:
        return None
    return n


def compare_fact_sheets(
    source: Mapping[str, Any],
    live: Mapping[str, Any],
    *,
    live_text: str | None = None,
    source_text: str | None = None,
) -> list[dict]:
    """Deterministic diff: every live claim must be supported by the source sheet.

    Optional grounding (both default None → unchanged legacy behavior):
    - ``source_text``: raw source copy. A material literally present in the
      source text is supported even if the source *sheet* extraction missed
      it (kills "melamine/sponge is in source" false positives).
    - ``live_text``: raw live/after copy. A material NOT textually present in
      the live copy is an extractor inference, not a claim the listing makes,
      so it is suppressed (kills foam-from-"cushioned" false positives). A
      material that IS present but unsupported by source still flags (canvas
      on a rubberwood item stays a real hallucination).
    """
    violations: list[dict] = []
    source = _normalize_sheet(source)
    live = _normalize_sheet(live)

    source_blob_tokens: set[str] = set()
    source_blob_parts: list[str] = []
    for bucket in ("materials", "features", "certifications"):
        for item in source[bucket]:
            source_blob_tokens |= _tokens(item)
            source_blob_parts.append(item)
    if source["capacity"]:
        source_blob_tokens |= _tokens(source["capacity"])
        source_blob_parts.append(source["capacity"])
    source_blob_text = " | ".join(source_blob_parts)

    from src.utils.claim_diff_engine import (
        _check_assembly_contradictions,
        find_faucet_cutout_contradictions,
    )
    from src.utils.claim_source_coverage import source_supports_claim_phrase
    from src.utils.listing_quality_gate import infer_source_assembly_required

    generic_terms = set(_GENERIC_MATERIAL_MEMBERS)
    for material in live["materials"]:
        if _generic_material_supported(material, source["materials"]):
            continue
        # A bare generic term (wood/metal/fabric/plastic/foam) with NO source
        # material info at all is unverifiable, not a hallucination — flagging
        # it buries the real material upgrades in noise.
        normalized_material = re.sub(r"\s+", " ", material).strip()
        if not source["materials"] and normalized_material in (generic_terms | {"foam"}):
            continue
        # Grounding A: material literally in source copy → supported even if
        # the source sheet extraction missed it.
        if source_text is not None and _claim_in_text(material, source_text):
            continue
        # Grounding C: material not textually present in live copy → the
        # extractor inferred it; the listing does not claim it.
        if live_text is not None and not _claim_in_text(material, live_text):
            continue
        # Grounding D: synonym-group equivalence (MGO == magnesium oxide) — a live
        # material and a source material in the SAME group are the same material.
        _live_grp = _matches_synonym_group(material)
        if _live_grp and any(_matches_synonym_group(sm) == _live_grp for sm in source["materials"]):
            continue
        if not _supported_by_any(material, source["materials"], source_blob_tokens, source_blob_text):
            violations.append(
                {
                    "claim_type": "semantic_material",
                    "claim_text": material,
                    "severity": "CRITICAL",
                    "source_evidence": ", ".join(source["materials"]) or "NOT_FOUND",
                }
            )

    for feature in live["features"]:
        faucet_hits = find_faucet_cutout_contradictions(
            {"source_text": source_text if source_text is not None else " ".join(source["features"])},
            "",
            feature,
            {},
        )
        # The extraction prompt quotes "no faucet cutouts" as an example, and the
        # model echoes it for dollies and shade sails. Real wording in the copy
        # is still caught by the raw live-text pass below.
        if faucet_hits and live_text is not None and not _claim_in_text(feature, live_text):
            continue
        if faucet_hits:
            for hit in faucet_hits:
                violations.append(
                    {
                        "claim_type": hit.claim_type,
                        "claim_text": feature,
                        "severity": hit.severity,
                        "source_evidence": hit.source_evidence,
                    }
                )
            continue
        if is_subjective_feature(feature):
            continue
        # Owner 2026-11-02: a GIGA paraphrase is supported. Feature support
        # goes through claim_source_coverage (segment / negation / exact
        # counts). Bag-of-words source_text grounding is not used here.
        if source_supports_claim_phrase(feature, source_text, *source["features"]):
            continue
        # Grounding C: the extractor inferred a feature from the product
        # context, but the live copy/aspects do not actually claim it.
        if live_text is not None and not _claim_in_text(feature, live_text):
            continue
        # Align with listing_quality_gate.source_supports_foldable: tents /
        # umbrellas / camping chairs legitimately receive Features=Foldable from
        # normalize_generated_listing. The LLM source sheet often omits that
        # word even when the arbiter says supported — don't HIGH-block it.
        if (
            source_text is not None
            and re.search(r"\bfold(?:able|ing)?\b|\bcollaps(?:ible|e)\b", feature, re.I)
        ):
            from src.utils.listing_quality_gate import source_supports_foldable

            # source_text is title+description+attrs blob; feed both slots so
            # NATURALLY_FOLDABLE_TITLE_KEYWORDS (tent/umbrella/…) still match.
            if source_supports_foldable(
                source_title=source_text,
                source_description=source_text,
            ):
                continue
        if not _supported_by_any(feature, source["features"], source_blob_tokens, source_blob_text):
            violations.append(
                {
                    "claim_type": "semantic_feature",
                    "claim_text": feature,
                    "severity": "HIGH" if _HIGH_RISK_FEATURE_PATTERN.search(feature) else "MEDIUM",
                    "source_evidence": ", ".join(source["features"]) or "NOT_FOUND",
                }
            )

    count_nouns = set(live["counts"]) | set(source["counts"])
    no_text = source_text is None and live_text is None
    for noun in sorted(count_nouns):
        if no_text:
            live_sheet = live["counts"].get(noun)
            source_sheet = source["counts"].get(noun)
            if live_sheet is None or source_sheet is None:
                continue
            try:
                if int(live_sheet) != int(source_sheet):
                    violations.append(
                        {
                            "claim_type": "count_unverifiable",
                            "claim_text": f"{live_sheet} {noun} (source: {source_sheet})",
                            "severity": "INFO",
                            "source_evidence": str(source_sheet),
                        }
                    )
            except (TypeError, ValueError):
                continue
            continue
        live_count = _resolved_count(noun, live["counts"].get(noun), live_text)
        source_count = _resolved_count(noun, source["counts"].get(noun), source_text)
        if live_count is None or source_count is None:
            continue
        if source_count != live_count:
            # If the source copy itself explicitly makes the live count claim,
            # the discrepancy is an internal source-attribute conflict (for
            # example, ``3-tier`` alongside a structured six-shelf field), not
            # a hallucination introduced by the listing rewrite.
            if source_text is not None and _count_claim_in_text(live_count, noun, source_text):
                continue
            # A side whose count only comes from "the noun appears in the
            # singular" ("Deep Seat", "Wine Rack", "PACKAGE INCLUDES") is not a
            # stated quantity. 2026-12-08: most of 49 CRITICAL count flags were
            # this, and semantic_rewrite republished those listings with no change.
            if not (_count_is_explicit(noun, live_count, live_text)
                    and _count_is_explicit(noun, source_count, source_text)):
                violations.append(
                    {
                        "claim_type": "count_unverifiable",
                        "claim_text": f"{live_count} {noun} (source: {source_count})",
                        "severity": "INFO",
                        "source_evidence": str(source_count),
                    }
                )
                continue
            violations.append(
                {
                    "claim_type": "semantic_count",
                    "claim_text": f"{live_count} {noun} (source: {source_count})",
                    "severity": "CRITICAL",
                    "source_evidence": str(source_count),
                }
            )

    if live["capacity"] and not source["capacity"]:
        # A WEIGHT / LOAD rating ("880 lbs", "3 ton", "560 lb") is NOT occupancy
        # capacity — the structured source capacity field is seats/persons only, so
        # a load rating always looks "unsourced" here even though it sits in the
        # source title/description. Don't flag it when its number is in the source
        # text (grounded) — the car-jack "3Ton" and garden-cart "880lb" false positives.
        # Volume claims ("5 gallon") belong in the same bucket: if the source title
        # already states the number+unit, the live sheet did not invent occupancy.
        _is_weight = bool(re.search(r"(lb|lbs|pound|ton|tonne|kg|oz)\b", live["capacity"], re.I))
        _is_labelled_load = bool(re.search(
            r"\b(?:max(?:imum)?|limit|load(?:ing)?|capacit(?:y|ies)|"
            r"bears?|holds?|holding|supports?|rated)\b|"
            r"\bup\s+to\b",
            live["capacity"],
            re.I,
        ))
        _num = re.search(r"\d+(?:\.\d+)?", live["capacity"])
        _num_in_source = bool(_num and source_text and _num.group(0) in source_text)
        live_range = _capacity_numbers(live["capacity"])
        if source_text is not None and _claim_in_text(live["capacity"], source_text):
            pass  # grounded in source copy (title/description)
        elif (
            _is_weight
            and not _is_labelled_load
            and (_num_in_source or source_text is None)
        ):
            pass  # grounded item/package weight (or source text unavailable)
        elif live_range is None or live_range[1] >= 3:
            violations.append(
                {
                    "claim_type": "semantic_capacity",
                    "claim_text": live["capacity"],
                    "severity": "HIGH",
                    "source_evidence": "NOT_FOUND",
                }
            )
    elif (
        live["capacity"]
        and source["capacity"]
        and not _capacity_supported(live["capacity"], source["capacity"])
    ):
        # Bed-size wording (for example, ``twin size``) is often stored in
        # the source copy while the structured source field stores occupancy
        # (for example, ``2 person``).  Treat that as a source-internal
        # representation conflict, not a fabricated live claim.
        if not (source_text is not None and _claim_in_text(live["capacity"], source_text)):
            violations.append(
                {
                    "claim_type": "semantic_capacity",
                    "claim_text": f"{live['capacity']} (source: {source['capacity']})",
                    "severity": "CRITICAL",
                    "source_evidence": source["capacity"],
                }
            )

    for cert in live["certifications"]:
        # A certification the live copy does not textually state is an
        # extractor inference (never suppress a cert that IS in the copy —
        # a fake UL/TSA claim in the description must still flag).
        if live_text is not None and not _claim_in_text(cert, live_text):
            continue
        if not _supported_by_any(cert, source["certifications"], source_blob_tokens, source_blob_text):
            violations.append(
                {
                    "claim_type": "semantic_certification",
                    "claim_text": cert,
                    "severity": "CRITICAL",
                    "source_evidence": ", ".join(source["certifications"]) or "NOT_FOUND",
                }
            )

    for axis in ("length", "width", "height", "weight"):
        tolerance = _DIMENSION_TOLERANCE[axis]
        live_value = live["dimensions"].get(axis)
        source_value = source["dimensions"].get(axis)
        if live_value is not None and source_value is not None and abs(live_value - source_value) > tolerance:
            violations.append(
                {
                    "claim_type": "semantic_dimension",
                    "claim_text": f"{axis}: live={live_value} vs source={source_value}",
                    "severity": "CRITICAL",
                    "source_evidence": str(source_value),
                }
            )

    depth_error = validate_item_depth(
        live["dimensions"].get("depth"),
        source_length=source["dimensions"].get("length"),
        source_width=source["dimensions"].get("width"),
        source_height=source["dimensions"].get("height"),
        live_length=live["dimensions"].get("length"),
        live_width=live["dimensions"].get("width"),
        live_height=live["dimensions"].get("height"),
        explicit_source_depth=source["dimensions"].get("depth"),
        tolerance=_DIMENSION_TOLERANCE["depth"],
    )
    if depth_error:
        violations.append(
            {
                "claim_type": "semantic_dimension",
                "claim_text": f"depth: {depth_error}",
                "severity": "CRITICAL",
                "source_evidence": str(
                    source["dimensions"].get("depth")
                    or source["dimensions"].get("width")
                    or "NOT_FOUND"
                ),
            }
        )

    if live_text is not None or source_text is not None:
        raw_source_text = source_text or ""
        raw_live_text = live_text or ""
        for hit in find_faucet_cutout_contradictions({"source_text": raw_source_text}, "", raw_live_text, {}):
            violations.append(
                {
                    "claim_type": hit.claim_type,
                    "claim_text": hit.claim_text,
                    "severity": hit.severity,
                    "source_evidence": hit.source_evidence,
                }
            )
        if raw_source_text and infer_source_assembly_required(source_description=raw_source_text) == "Yes":
            for hit in _check_assembly_contradictions(
                {"source_text": raw_source_text, "expected_assembly": "Yes"},
                "",
                raw_live_text,
                {},
            ):
                violations.append(
                    {
                        "claim_type": hit.claim_type,
                        "claim_text": hit.claim_text,
                        "severity": hit.severity,
                        "source_evidence": hit.source_evidence,
                    }
                )

    # One claim can land in two buckets (e.g. "ul certified" as feature AND
    # certification) — keep the most severe report per claim text.
    severity_rank = {"CRITICAL": 0, "HIGH": 1}
    deduped: dict[str, dict] = {}
    for violation in sorted(violations, key=lambda v: severity_rank.get(v["severity"], 9)):
        deduped.setdefault(violation["claim_text"].split(" (source:")[0], violation)
    return list(deduped.values())


def fact_sheet_for_content(
    conn,
    title: str,
    description: str,
    structured: Mapping[str, Any] | None = None,
) -> dict | None:
    """Cache-aware extraction: only calls the LLM when content actually changed."""
    content_hash = fact_sheet_content_hash(title, description, structured)
    cached = get_cached_fact_sheet(conn, content_hash)
    if cached is not None:
        sheet = cached
    else:
        sheet = extract_fact_sheet(title, description, structured)
        if sheet is not None:
            store_fact_sheet(conn, content_hash, sheet)

    if sheet is None:
        return None

    # Explicit eBay item aspects are more reliable than an LLM choosing an
    # axis from an unlabelled ``L x W x H`` sentence. Apply them to both cache
    # hits and fresh extractions so dimension orientation remains stable.
    sheet = dict(sheet)
    text_blob = f"{title or ''}\n{_strip_html(description or '')}"
    sheet["counts"] = _strip_diameter_misread_counts(sheet.get("counts") or {}, text_blob)
    explicit_dimensions = _explicit_fact_sheet_dimensions(structured, title)
    if explicit_dimensions:
        dimensions = dict(sheet.get("dimensions") or {})
        dimensions.update(explicit_dimensions)
        sheet["dimensions"] = dimensions
    return sheet


def _structured_entries(structured: Mapping[str, Any] | None):
    for key, raw in (structured or {}).items():
        if isinstance(raw, Mapping) and str(key).lower() in {"attributes", "specs", "aspects"}:
            yield from raw.items()
        else:
            yield key, raw


def _numeric_structured_value(raw: Any) -> float | None:
    candidates = raw if isinstance(raw, (list, tuple)) else [raw]
    for candidate in candidates:
        text = str(candidate or "").strip()
        if not text or re.search(
            r"\b(?:see\s+description|not\s+applicable|n/?a)\b",
            text,
            re.IGNORECASE,
        ):
            continue
        match = re.search(r"-?\d+(?:\.\d+)?", text)
        if not match:
            continue
        value = float(match.group(0))
        if value > 0:
            return value
    return None


def _title_uses_size_class_for_furniture_product(title: str) -> bool:
    """Return whether a numeric title size is likely a furniture class label.

    Sofa titles commonly use values such as ``100-inch sofa`` as a product
    size class, while the source's labeled assembled length is the actual
    item dimension. Keep the title value for other product types so a genuine
    title/spec conflict remains visible for review.
    """
    return bool(
        re.search(
            r"\b(?:sofa|sofas|sectional|sectionals|sleeper|sleepers|"
            r"couch|couches|loveseat|loveseats|futon|futons|daybed|daybeds)\b",
            str(title or ""),
            re.IGNORECASE,
        )
    )


def _explicit_fact_sheet_dimensions(
    structured: Mapping[str, Any] | None,
    title: str,
) -> dict[str, float]:
    """Read labeled item/source dimensions without trusting axis order in prose.

    ``Item *`` keys are live eBay aspects and take precedence. Source snapshots
    use ``Assembled *``/``Product Weight`` keys; a conflicting numeric title
    length remains visible for human review instead of being silently replaced.
    """
    axis_patterns = {
        "length": r"\bitem\s+length\b",
        "width": r"\bitem\s+width\b",
        "height": r"\bitem\s+height\b",
        "depth": r"\bitem\s+depth\b",
        "weight": r"\bitem\s+weight\b",
    }
    source_patterns = {
        "length": r"\b(?:assembled|overall|product)\s+length\b",
        "width": r"\b(?:assembled|overall|product)\s+width\b",
        "height": r"\b(?:assembled|overall|product)\s+height\b",
        "depth": r"\b(?:assembled|overall|product)\s+depth\b",
        "weight": r"\bproduct\s+weight\b",
    }
    item_values: dict[str, float] = {}
    source_values: dict[str, float] = {}
    for key, raw in _structured_entries(structured):
        key_text = str(key)
        if re.search(r"\b(package|shipping|carton|box)\b", key_text, re.IGNORECASE):
            continue
        if re.search(r"\bdepth\b", key_text, re.IGNORECASE) and re.search(
            r"\b(seat|inner|interior|inside|drawer|shelf|cushion|sink|basin|bowl)\b",
            key_text,
            re.IGNORECASE,
        ):
            continue
        axis = next(
            (
                name
                for name, pattern in axis_patterns.items()
                if re.search(pattern, key_text, re.IGNORECASE)
            ),
            None,
        )
        if axis is not None:
            value = _numeric_structured_value(raw)
            if value is not None:
                item_values[axis] = value
            continue
        if re.search(r"\boverall\s+product\s+weight\b", key_text, re.IGNORECASE):
            continue
        axis = next(
            (
                name
                for name, pattern in source_patterns.items()
                if re.search(pattern, key_text, re.IGNORECASE)
            ),
            None,
        )
        if axis is not None:
            value = _numeric_structured_value(raw)
            if value is not None:
                source_values[axis] = value

    # Supplier feeds for hall trees can label the vertical dimension as
    # ``Assembled Length`` and the depth as ``Assembled Height``. Reuse the
    # canonical orientation rule used when building eBay Item aspects, but
    # apply it only to source values: an explicit live ``Item *`` aspect must
    # remain authoritative and must not be swapped a second time.
    source_descriptor = {
        key: raw
        for key, raw in _structured_entries(structured)
        if str(key).lower() in {"product type", "type", "category", "product name", "title"}
    }
    source_values = normalize_dimension_orientation(source_descriptor, source_values)

    values = dict(source_values)
    values.update(item_values)
    title_match = re.search(
        r"(?<!\d)(\d+(?:\.\d+)?)\s*(?:-\s*)?(?:\"|in(?:ch(?:es)?)?\b)",
        str(title or ""),
        re.IGNORECASE,
    )
    if title_match and "length" in source_values and "length" not in item_values:
        if abs(float(title_match.group(1)) - source_values["length"]) > _DIMENSION_TOLERANCE["length"]:
            source_descriptor_text = " ".join(str(value) for value in source_descriptor.values())
            is_hall_tree = "hall tree" in f"{title} {source_descriptor_text}".lower()
            if not _title_uses_size_class_for_furniture_product(title) and not is_hall_tree:
                values.pop("length", None)
    return values


def check_fact_sheet_violations(
    conn,
    source_title: str,
    source_description: str,
    source_attributes: Mapping[str, Any],
    source_specs: Mapping[str, Any],
    candidate_title: str,
    candidate_description: str,
    candidate_aspects: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified FactSheet validation gate for READY, publish, and live audits.
    
    Returns:
        {"status": "pass" | "violations" | "unavailable",
         "violations": [...],
         "source_fingerprint": str,
         "candidate_fingerprint": str}
    """
    import os
    if os.getenv("AUDIT_SEMANTIC_FACT_SHEET", "1") == "0" or not os.getenv("QWEN_API_KEY"):
        return {"status": "unavailable", "violations": [], "source_fingerprint": "", "candidate_fingerprint": ""}

    candidate_aspects = candidate_aspects or {}

    def _is_package_measurement_key(key: object) -> bool:
        text = str(key or "")
        return bool(
            re.search(r"\b(package|shipping|carton|box)\b", text, re.IGNORECASE)
            and re.search(r"\b(length|width|height|weight|dimension|size)\b", text, re.IGNORECASE)
        )

    # Package/shipping measurements describe the carton, not the item. They
    # must not become source item dimensions in the semantic comparison.
    source_attributes_for_fact_sheet = {
        key: value
        for key, value in (source_attributes or {}).items()
        if not _is_package_measurement_key(key)
    }
    source_specs_for_fact_sheet = {
        key: value
        for key, value in (source_specs or {}).items()
        if not _is_package_measurement_key(key)
    }
    source_structured = {
        **source_attributes_for_fact_sheet,
        **source_specs_for_fact_sheet,
    }
    candidate_structured = {
        key: value
        for key, value in candidate_aspects.items()
        if not _is_package_measurement_key(key)
    }

    source_description_for_fact_sheet = re.sub(
        r"<li\b[^>]*>\s*(?:package|shipping|carton|box)\s+"
        r"(?:length|width|height|weight|dimensions?|size)\b.*?</li>",
        "",
        str(source_description or ""),
        flags=re.IGNORECASE | re.DOTALL,
    )
    source_description_for_fact_sheet = re.sub(
        r"(?:^|[;\n|])\s*(?:package|shipping|carton|box)\s+"
        r"(?:length|width|height|weight|dimensions?|size)\s*[:=][^;\n|<]+",
        "",
        source_description_for_fact_sheet,
        flags=re.IGNORECASE,
    )
    source_description_for_fact_sheet = re.sub(
        r"<li\b[^>]*>\s*(?:<[^>]+>\s*)*"
        r"(?:package|shipping|carton|box)\s+"
        r"(?:length|width|height|weight|dimensions?|size)\b.*?</li>",
        "",
        source_description_for_fact_sheet,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Supplier raw descriptions also carry carton measurements under Chinese
    # labels.  Those are shipping/package dimensions, not assembled item
    # dimensions; remove that section before FactSheet extraction so a box
    # value cannot be compared with live Item Length/Width/Height.
    source_description_for_fact_sheet = re.sub(
        r"(?:包装尺寸|包装规格|包装重量).*?(?=(?:产品特点|产品特征|图文描述|$))",
        "",
        source_description_for_fact_sheet,
        flags=re.IGNORECASE | re.DOTALL,
    )

    # Seat/counter/bar height is a labeled product attribute, not the
    # listing's overall item height. Remove the label and its value before
    # dimension extraction so a seat height cannot create a false mismatch
    # against an overall-height aspect.
    non_item_height_pattern = (
        r"(?:\b\d+(?:\.\d+)?\s*(?:(?:-\s*)?"
        r"(?:in(?:ch(?:es)?)?\.?|\"))?\s*)?"
        r"\b(?:seat|counter|bar)\s+height\b"
        r"(?:\s*[:=-]?\s*\d+(?:\.\d+)?\s*"
        r"(?:in(?:ch(?:es)?)?\.?|\"))?"
    )
    source_title_for_fact_sheet = re.sub(
        non_item_height_pattern,
        "",
        str(source_title or ""),
        flags=re.IGNORECASE,
    )
    source_description_for_fact_sheet = re.sub(
        non_item_height_pattern,
        "",
        source_description_for_fact_sheet,
        flags=re.IGNORECASE,
    )
    
    source_fingerprint = fact_sheet_content_hash(
        source_title_for_fact_sheet,
        source_description_for_fact_sheet,
        source_structured,
    )
    candidate_fingerprint = fact_sheet_content_hash(
        candidate_title,
        candidate_description,
        candidate_structured,
    )

    try:
        source_sheet = fact_sheet_for_content(
            conn,
            source_title_for_fact_sheet,
            source_description_for_fact_sheet,
            source_structured,
        )
        live_sheet = fact_sheet_for_content(
            conn,
            candidate_title,
            candidate_description,
            candidate_structured,
        )
    except Exception as e:
        print(f"FactSheet extraction failed: {e}")
        return {"status": "unavailable", "violations": [], "source_fingerprint": source_fingerprint, "candidate_fingerprint": candidate_fingerprint}

    if not source_sheet or not live_sheet:
        return {"status": "unavailable", "violations": [], "source_fingerprint": source_fingerprint, "candidate_fingerprint": candidate_fingerprint}

    if not (source_sheet.get("dimensions") or {}).get("depth"):
        explicit_src_depth = extract_explicit_source_depth(
            source_attributes_for_fact_sheet,
            source_specs_for_fact_sheet,
            source_title_for_fact_sheet,
            source_description_for_fact_sheet,
        )
        if explicit_src_depth is not None:
            source_sheet = dict(source_sheet)
            dims = dict(source_sheet.get("dimensions") or {})
            dims["depth"] = explicit_src_depth
            source_sheet["dimensions"] = dims

    _strip_fs = lambda h: re.sub(r"<[^>]+>", " ", str(h or ""))
    source_txt = " ".join([source_title_for_fact_sheet or "", _strip_fs(source_description_for_fact_sheet),
                            " ".join(f"{k}: {v}" for k, v in source_structured.items())])
    live_txt = " ".join([candidate_title or "", _strip_fs(candidate_description),
                          " ".join(f"{k}: {v}" for k, v in candidate_aspects.items())])

    violations = compare_fact_sheets(source_sheet, live_sheet, live_text=live_txt, source_text=source_txt)
    from src.services.listing_qc import merge_deterministic_fact_violations

    violations = merge_deterministic_fact_violations(
        violations,
        {
            "title": candidate_title,
            "description": candidate_description,
            "aspects": candidate_aspects,
        },
        source_title=source_title,
        source_description=source_description,
        source_attributes=source_attributes,
        source_specs=source_specs,
    )

    # Some supplier feeds expose a structured seat count (for example
    # Seats=4 Seat) while retaining stale copy that says 5 people. If the live
    # structured capacity agrees with the supplier's structured field, treat
    # the description discrepancy as source-internal rather than a live
    # listing hallucination. A live capacity that disagrees with the
    # structured field remains reportable.
    source_structured_capacity = _explicit_structured_capacity(source_structured)
    candidate_structured_capacity = _explicit_structured_capacity(candidate_structured)
    if (
        source_structured_capacity is not None
        and candidate_structured_capacity is not None
        and source_structured_capacity == candidate_structured_capacity
    ):
        filtered_capacity_violations = []
        for violation in violations:
            if violation["claim_type"] == "semantic_capacity":
                live_claim = str(violation.get("claim_text") or "").split("(source:", 1)[0]
                if _capacity_numbers(live_claim) == candidate_structured_capacity:
                    continue
            filtered_capacity_violations.append(violation)
        violations = filtered_capacity_violations

    from src.utils.claim_source_coverage import filter_supported_paraphrase_violations

    violations = filter_supported_paraphrase_violations(
        violations,
        source_title,
        source_description,
        source_attributes,
        source_specs,
    )
    
    filtered_violations = []
    for v in violations:
        if v["severity"] in ("CRITICAL", "HIGH", "MEDIUM"):
            filtered_violations.append(v)
            
    if filtered_violations:
        return {"status": "violations", "violations": filtered_violations, "source_fingerprint": source_fingerprint, "candidate_fingerprint": candidate_fingerprint}
        
    return {"status": "pass", "violations": [], "source_fingerprint": source_fingerprint, "candidate_fingerprint": candidate_fingerprint}
