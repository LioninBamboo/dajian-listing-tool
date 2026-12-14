"""Listing-vs-source *consistency* rules (2026-12-13, Item 366682630928).

The claim engine and the FactSheet only ask "is every word the listing says
present somewhere in the source?".  That lets four kinds of wrong-but-sourced
values through:

1. ``bed_size_mismatch`` (BLOCKER): the source says "California King" and the
   listing says "King".  "king" is a substring of the source, so a word-level
   check passes; a whole-size check does not.
2. ``frame_material_soft`` (BLOCKER): ``Frame Material`` holds only a soft
   material (Foam, Fabric, ...).  Foam is a real source material, just in the
   wrong field.
3. ``source_material_conflict`` (WARNING): the supplier's structured
   ``Material`` attribute disagrees with the spec table in the same source
   description, and the listing copied the narrower attribute.
4. ``raw_attribute_row_in_bullets`` (WARNING): a raw attribute row such as
   ``Assembled Length (in.): 93.70`` leaked into the KEY FEATURES bullets.

Every rule is deterministic and reads only source fields plus the candidate.
"""
from __future__ import annotations

import html
import re
from typing import Any, Iterable, Mapping

from src.utils.listing_quality_gate import ListingQualityIssue

# ── source spec table ────────────────────────────────────────────────────────

_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def _plain(value: Any) -> str:
    text = _TAG_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_source_spec_table(source_description: str) -> dict[str, str]:
    """Two-cell ``<tr><td>Key</td><td>Value</td></tr>`` rows of the source HTML.

    The first occurrence of a key wins.  Rows with any other cell count are
    ignored (headers, image grids).
    """
    table: dict[str, str] = {}
    for row in _TR_RE.findall(source_description or ""):
        cells = [_plain(cell) for cell in _TD_RE.findall(row)]
        if len(cells) != 2 or not cells[0] or not cells[1]:
            continue
        table.setdefault(cells[0].lower(), cells[1])
    return table


def _aspect_values(aspects: Mapping[str, Any] | None, key: str) -> list[str]:
    value = (aspects or {}).get(key)
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v or "").strip()]
    text = str(value or "").strip()
    return [text] if text else []


# ── rule 1: bed size ─────────────────────────────────────────────────────────

# Longest first: a matched span is consumed so "king" inside "california king"
# is not read again as plain King.
_BED_SIZE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"california\s+king|cal(?:i(?:fornia)?)?\.?\s+king|\bck\b", "California King"),
    (r"twin\s*(?:xl|extra[\s-]*long)", "Twin XL"),
    (r"full\s*(?:xl|extra[\s-]*long)", "Full XL"),
    (r"eastern\s+king|\bking\b", "King"),
    (r"\bqueen\b", "Queen"),
    (r"\bfull\b|\bdouble\b", "Full"),
    (r"\btwin\b|\bsingle\b", "Twin"),
)


def bed_sizes_in(text: str) -> set[str]:
    remaining = " " + (text or "").lower() + " "
    found: set[str] = set()
    for pattern, size in _BED_SIZE_PATTERNS:
        regex = re.compile(pattern)
        if regex.search(remaining):
            found.add(size)
            remaining = regex.sub(" ", remaining)
    return found


def source_bed_sizes(
    *,
    source_title: str,
    spec_table: Mapping[str, str],
    attributes: Mapping[str, Any] | None,
) -> set[str]:
    parts = [source_title or ""]
    parts += [v for k, v in spec_table.items() if "size" in k and "package" not in k]
    parts += [
        str(v)
        for k, v in (attributes or {}).items()
        if "size" in str(k).lower() and "package" not in str(k).lower()
    ]
    sizes: set[str] = set()
    for part in parts:
        sizes |= bed_sizes_in(part)
    return sizes


def find_bed_size_mismatch(
    aspects: Mapping[str, Any] | None,
    *,
    source_title: str,
    spec_table: Mapping[str, str],
    attributes: Mapping[str, Any] | None,
) -> ListingQualityIssue | None:
    listed = _aspect_values(aspects, "Compatible Mattress Size")
    if not listed:
        return None
    source_sizes = source_bed_sizes(source_title=source_title, spec_table=spec_table, attributes=attributes)
    if not source_sizes:
        return None
    bad = [v for v in listed if (sizes := bed_sizes_in(v)) and not sizes & source_sizes]
    if not bad:
        return None
    return ListingQualityIssue(
        "bed_size_mismatch",
        f"Compatible Mattress Size {bad} does not match source size {sorted(source_sizes)}",
        field="Compatible Mattress Size",
    )


# ── rule 2: Frame Material holds a soft material ─────────────────────────────

def source_rigid_frame_materials(
    *, spec_table: Mapping[str, str], attributes: Mapping[str, Any] | None
) -> list[str]:
    """Rigid frame materials (steel, wood, ...) the source names in any material field."""
    from src.utils.publish_source_aspect_guard import _RIGID_FRAME_MATERIAL_RE

    fields = [str(v) for k, v in (attributes or {}).items() if "material" in str(k).lower()]
    fields += [v for k, v in spec_table.items() if "material" in k]
    found: list[str] = []
    for text in fields:
        for match in _RIGID_FRAME_MATERIAL_RE.finditer(text):
            word = match.group(0).strip().title()
            if word not in found:
                found.append(word)
    return found


def find_soft_frame_material(
    aspects: Mapping[str, Any] | None,
    *,
    spec_table: Mapping[str, str] | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> ListingQualityIssue | None:
    """BLOCKER when the source names a rigid material the listing should have
    used; WARNING when the source names none (no correct value to switch to)."""
    from src.utils.publish_source_aspect_guard import _RIGID_FRAME_MATERIAL_RE, _SOFT_MATERIAL_RE

    values = _aspect_values(aspects, "Frame Material")
    soft_only = [v for v in values if _SOFT_MATERIAL_RE.search(v) and not _RIGID_FRAME_MATERIAL_RE.search(v)]
    if not soft_only:
        return None
    rigid = source_rigid_frame_materials(spec_table=spec_table or {}, attributes=attributes)
    if rigid:
        return ListingQualityIssue(
            "frame_material_soft",
            f"Frame Material {soft_only} is a soft/upholstery material; source names frame material {rigid}",
            field="Frame Material",
        )
    return ListingQualityIssue(
        "frame_material_soft_unsourced",
        f"Frame Material {soft_only} is a soft/upholstery material and the source names no rigid frame material",
        severity="WARNING",
        field="Frame Material",
    )


# ── rule 3: structured Material attribute contradicts the spec table ─────────

_MATERIAL_FILLER = frozenset(
    {"high", "density", "quality", "premium", "grade", "with", "and", "the", "of", "main", "other", "material",
     # part / finish words, not materials
     "board", "painted", "cabinet", "handle", "sink", "frame", "top", "leg", "legs", "seat", "back", "base",
     "body", "door", "drawer", "panel", "cover", "cushion", "filling", "fill", "shell", "tabletop"}
)


def _material_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z]+", (text or "").lower())
    return {w for w in words if len(w) > 2 and w not in _MATERIAL_FILLER}


def find_source_material_conflict(
    aspects: Mapping[str, Any] | None,
    *,
    spec_table: Mapping[str, str],
    attributes: Mapping[str, Any] | None,
) -> ListingQualityIssue | None:
    table_material = spec_table.get("material") or spec_table.get("main material") or ""
    table_tokens = _material_tokens(table_material)
    if not table_tokens:
        return None
    attrs = attributes or {}
    attr_material = str(attrs.get("Material") or attrs.get("Main Material") or "")
    attr_tokens = _material_tokens(attr_material)
    if not attr_tokens or table_tokens <= attr_tokens:
        return None  # no internal conflict in the source
    listed = " ".join(_aspect_values(aspects, "Material"))
    missing = sorted(table_tokens - _material_tokens(listed))
    if not listed or not missing:
        return None
    return ListingQualityIssue(
        "source_material_conflict",
        (
            f"Material {listed!r} follows source attribute {attr_material!r} but the source spec table "
            f"says {table_material!r} (missing: {', '.join(missing)})"
        ),
        severity="WARNING",
        field="Material",
    )


# ── rule 4: raw attribute row leaked into bullets ────────────────────────────

_LI_RE = re.compile(r"<li\b[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
RAW_ATTRIBUTE_ROW_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9 .,/&'\-]{0,60}\((?:in|inch|inches|lbs?|cm|mm|kg|ft|g|oz)\.?\)\s*:\s*[\d.,]+\s*$",
    re.IGNORECASE,
)


def find_raw_attribute_bullets(description: str) -> list[str]:
    return [text for text in (_plain(li) for li in _LI_RE.findall(description or "")) if RAW_ATTRIBUTE_ROW_RE.match(text)]


def find_raw_attribute_rows_in_bullets(description: str) -> ListingQualityIssue | None:
    rows = find_raw_attribute_bullets(description)
    if not rows:
        return None
    return ListingQualityIssue(
        "raw_attribute_row_in_bullets",
        f"KEY FEATURES contains raw attribute row(s): {rows}",
        severity="WARNING",
        field="description",
    )


# ── entry point ──────────────────────────────────────────────────────────────

def find_source_spec_consistency_issues(
    *,
    description: str,
    aspects: Mapping[str, Any] | None,
    source_title: str = "",
    source_description: str = "",
    attributes: Mapping[str, Any] | None = None,
) -> list[ListingQualityIssue]:
    spec_table = parse_source_spec_table(source_description)
    checks: Iterable[ListingQualityIssue | None] = (
        find_bed_size_mismatch(aspects, source_title=source_title, spec_table=spec_table, attributes=attributes),
        find_soft_frame_material(aspects, spec_table=spec_table, attributes=attributes),
        find_source_material_conflict(aspects, spec_table=spec_table, attributes=attributes),
        find_raw_attribute_rows_in_bullets(description),
    )
    return [issue for issue in checks if issue is not None]
