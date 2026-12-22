"""通用幻觉检测引擎。

用静态规则表替代 audit_fix_active_listings.py 中的 8 条手工正则。
所有检测逻辑基于 source vs generated 文本比对。
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class ClaimViolation:
    """一条幻觉违规记录。"""
    claim_type: str          # "material_upgrade" | "unsupported_feature" | "unsupported_quantity" | ...
    claim_text: str          # 具体的幻觉文本，如 "genuine leather"
    location: str            # "title" | "description" | "aspects.Material" | "aspects.Features"
    source_evidence: str     # source 中最接近的原文，如 "PU Leather"；或 "NOT_FOUND"
    severity: str            # "CRITICAL" | "HIGH"
    auto_fixable: bool       # 是否能自动修复


# ──────────────── 规则表 ────────────────

MATERIAL_UPGRADE_CHAINS: dict[str, set[str]] = {
    # source 材料 (lowercase) → 禁止升级到的材料集合
    "glass":           {"tempered glass", "borosilicate glass"},
    "pu leather":      {"genuine leather", "real leather", "top grain leather", "full grain leather", "leather"},
    "faux leather":    {"genuine leather", "real leather", "top grain leather", "leather"},
    "leatherette":     {"genuine leather", "real leather", "top grain leather", "leather"},
    "synthetic leather": {"genuine leather", "real leather", "top grain leather", "leather"},
    "leather":         {"genuine leather", "real leather"},
    "mdf":             {"solid wood", "hardwood"},
    "particle board":  {"solid wood", "hardwood"},
    "engineered wood": {"solid wood", "hardwood"},
    "density board":   {"solid wood", "hardwood"},
    "wood":            set(),  # generic wood 不限制，但 species 检测会拦截
    "metal":           {"stainless steel", "titanium"},
    "steel":           {"stainless steel"},
    "iron":            {"aluminum", "aluminium", "stainless steel"},
    "fabric":          {"velvet", "silk", "cashmere"},
    "polyester":       {"velvet", "silk"},
    "foam":            {"memory foam", "latex foam"},
    "plastic":         {"abs plastic", "polycarbonate"},
}

WOOD_SPECIES_PATTERNS: dict[str, tuple[str, ...]] = {
    # 与 audit_fix_active_listings.py L116-L125 的 WOOD_SPECIES_PATTERNS 保持一致
    "Acacia Wood": (r"\bacacia\b",),
    "Teak Wood": (r"\bteak\b",),
    "Oak Wood": (r"\boak\b",),
    "Pine Wood": (r"\bpine\b",),
    "Rubberwood": (r"\brubber\s*wood\b", r"\brubberwood\b"),
    "Walnut Wood": (r"\bwalnut\b",),
    "Bamboo": (r"\bbamboo\b",),
    "Eucalyptus Wood": (r"\beucalyptus\b",),
}

FEATURE_CLAIM_PATTERNS: dict[str, tuple[str, ...]] = {
    # feature_name → 检测正则列表
    # source 中如果没有对应的 feature_name 关键词支持，则为违规
    "foldable":        (r"\bfoldable\b", r"\bfolding\b", r"\bcollapsible\b", r"\bcollapse\b", r"\bfold\b"),
    "reclining":       (r"\breclining\b", r"\brecline\b", r"\breclinable\b"),
    "swivel":          (r"\bswivel\b", r"\b360.?degree\b", r"\brotating\b"),
    "charging":        (r"\busb\b", r"\bcharging\s+(?:port|station)\b", r"\bpower\s+outlet\b", r"\bbuilt-in\s+outlet\b", r"\bcharger\b"),
    "bluetooth":       (r"\bbluetooth\b", r"\bspeaker\b", r"\baudio\s+system\b", r"\bsound\s+system\b"),
    "waterproof":      (r"\bwaterproof\b",),
    "water_resistant": (r"\bwater[\s-]*resistant\b",),
    "uv_resistant":    (r"\buv[\s-]*resistant\b",),
    "weather_resistant": (r"\bweather[\s-]*resistant\b", r"\ball[\s-]*weather\b"),
    "fade_resistant":  (r"\bfade[\s-]*resistant\b",),
    "heated":          (r"\bheated\b", r"\bheating\b", r"\bwarmer\b"),
    # Do NOT match bare "vibration/vibrating": soft-close cabinet copy often
    # says "reducing impact and vibration" (N728 false CRITICAL, 2026-08-06).
    # Only treat vibration as massage when tied to seat/function/massage language.
    "massage": (
        r"\bmassage(?:s|d|ing)?\b",
        r"\bvibrating\s+(?:seat|massage|function|mode|motor)s?\b",
        r"\bvibration\s+massage\b",
    ),
    "led_lighting":    (r"\bled\s+light\b", r"\bled\s+strip\b", r"\bbacklit\b"),
    "soft_close":      (r"\bsoft[\s-]*close\b",),
    "self_closing":    (r"\bself[\s-]*closing\b",),
    "anti_tip":        (r"\banti[\s-]*tip\b", r"\btip[\s-]*over\s+restraint\b"),
    "lockable":        (r"\blockable\b", r"\bwith\s+lock\b"),
    "convertible":     (r"\bconvertible\b", r"\b(?:2|3|two|three)[\s-]*in[\s-]*(?:1|one)\b"),
    "removable_cover": (r"\bremovable\s+cover\b", r"\bwashable\s+cover\b"),
    "removable_floor": (
        r"\bremovable\s+(?:floor|bottom\s+cloth|groundsheet)\b",
        r"\bdetachable\s+(?:floor|bottom\s+cloth|groundsheet)\b",
    ),
    "zippered_floor": (
        r"\bzipped\b",
        r"\bzippered\b",
        r"\bzipper\b",
        r"\bfull[-\s]*length\s+dual\s+zipper\b",
        r"拉链",
    ),
    "tsa_approved":    (r"\btsa\b", r"\btransportation\s+security\b"),
    "cushion":         (r"\bcushions?\b", r"\bcushioned\b", r"\bupholstered\b"),
    "no_electricity": (
        r"\bno\s+electricity(?:\s+or\s+batteries?)?\s+required\b",
        r"\bno\s+batteries?\s+required\b",
        r"\bno\s+electricity\s+needed\b",
        r"\bno\s+electricity\s+or\s+batteries\s+required\b",
    ),
}

# 对应 source 的检测正则——用于判断 source 是否支持某 feature
# 这与 FEATURE_CLAIM_PATTERNS 中的正则不同：source 可能含中文
FEATURE_SOURCE_PATTERNS: dict[str, tuple[str, ...]] = {
    "foldable":        (r"\bfold", r"\bcollapse", r"折叠"),
    "charging":        (r"\busb\b", r"\boutlet\b", r"\bcharging\b", r"\bpower\s+strip\b", r"插座", r"充电", r"\bcharger\b"),
    "bluetooth":       (r"\bbluetooth\b", r"\bspeaker\b", r"\baudio\b", r"\bsound\b", r"蓝牙", r"音响", r"喇叭"),
    "cushion":         (r"\bcushions?\b", r"\bcushioned\b", r"\bpillow", r"\bupholster", r"\bfoam\b", r"\bsponge\b", r"\bsofa\b", r"\bsectional\b", r"垫"),
    "water_resistant": (r"\bwater[\s-]*resistant\b", r"防水"),
    "uv_resistant":    (r"\buv[\s-]*resistant\b", r"防紫外线"),
    "weather_resistant": (
        r"\bweather[\s-]*resistant\b", r"\ball[\s-]*weather\b", r"耐候",
        r"\bbuilt\s+for\s+(?:the\s+)?weather\b",
    ),
    "fade_resistant":  (r"\bfade[\s-]*resistant\b", r"防褪色"),
    "waterproof":      (r"\bwaterproof\b", r"\bwater\s*proof\b", r"防水"),
    # 2026-07-15: 补上误报的功能——源里有对应写法就不该判幻觉
    "led_lighting":    (r"\bled\b", r"\blight(?:ing|s|ed)?\b", r"\brgb\b", r"灯", r"led灯"),
    "convertible":     (r"\bconvertible\b", r"\bsleeper\b", r"\bpull[\s-]*out\b", r"\bsofa\s*bed\b", r"\bfold[\s-]*out\b", r"\b(?:2|3|two|three)[\s-]*in[\s-]*(?:1|one)\b", r"\brecline", r"变形", r"两用"),
    "massage":         (r"\bmassage\b", r"\bmassaging\b", r"按摩"),
    "heated":          (r"\bheated\b", r"\bheating\b", r"\bwarm(?:er|ing)?\b", r"加热", r"发热"),
    "no_electricity":  (r"\bno\s+electricity\b", r"无需电", r"不用电"),
    "removable_floor": (
        r"\bremovable\s+(?:floor|bottom\s+cloth|groundsheet)\b",
        r"\bdetachable\s+(?:floor|bottom\s+cloth|groundsheet)\b",
        r"可拆(?:卸)?(?:底布|地布|地垫)",
    ),
    "zippered_floor": (
        r"\bzipper(?:ed)?\b",
        r"\bzipped\b",
        r"拉链",
    ),
    "lockable": (
        r"\blockable\b",
        r"\bwith\s+(?:a\s+)?lock\b",
        r"\bw/\s*lock\b",
        r"\block\s*(?:&|and)\s*key\b",
        r"\bcombination\s+lock\b",
        r"\bdrawer\s+locks?\b",
        r"\blockable\s+wheels?\b",
        r"带锁",
    ),
    # 其余 feature 默认用 FEATURE_CLAIM_PATTERNS 同名正则检测 source
}

COUNTABLE_CLAIMS: dict[str, tuple[str, ...]] = {
    "position": (r"\b(\d+)[\s-]*position\b", r"\b(\d+)[\s-]*level\b"),
    "tier":     (r"\b(\d+)[\s-]*tier\b",),
    "shelf":    (r"\b(\d+)\s*(?:shelf|shelves)\b",),
    "drawer":   (r"\b(\d+)\s*drawer\b",),
    "door":     (r"\b(\d+)\s*door\b",),
    "seat":     (r"\b(\d+)[\s-]*seats?\b", r"\b(\d+)[\s-]*seaters?\b"),
}

CERTIFICATION_PATTERNS: tuple[str, ...] = (
    r"\btsa\b",
    r"\bul\s+listed\b",
    r"\bastm\b",
    r"\biso\s+\d+\b",
    r"\bcarb\s+(?:2|ii)\b",
    r"\bfda\b",
    r"\bcpsc\b",
)

# 自然就是 foldable 的产品（不需要 source 证据）
NATURALLY_FOLDABLE_KEYWORDS: tuple[str, ...] = (
    "umbrella", "camping chair", "canopy", "shade sail", "tent", "hammock",
)

# Whole-phrase leather families. "PU Leather" is not "Leather"; "Leatherette"
# is not "Leather". Prefix match is left-side only — no substring.
SYNTHETIC_LEATHER_PHRASES: frozenset[str] = frozenset({
    "pu leather",
    "p.u. leather",
    "p u leather",
    "faux leather",
    "vegan leather",
    "bonded leather",
    "synthetic leather",
    "artificial leather",
    "imitation leather",
    "polyurethane leather",
    "pvc leather",
    "leatherette",
    "pu",
})
GENUINE_LEATHER_PHRASES: frozenset[str] = frozenset({
    "genuine leather",
    "real leather",
    "top grain leather",
    "full grain leather",
})
_LEATHER_UPGRADE_CLAIMS: frozenset[str] = GENUINE_LEATHER_PHRASES | {"leather"}
_LEATHER_WORD_RE = re.compile(r"(?<![a-z0-9])leather(?![a-z0-9])", re.I)
_LEATHER_SYNTHETIC_PREFIX_RE = re.compile(
    r"(?:pu|p\.u\.|p\s+u|faux|vegan|bonded|synthetic|artificial|imitation)[\s-]*$",
    re.I,
)
_LEATHER_GENUINE_PREFIX_RE = re.compile(
    r"(?:genuine|real|top[\s-]+grain|full[\s-]+grain)[\s-]*$",
    re.I,
)
_SYNTHETIC_LEATHER_PHRASE_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"pu[\s-]+leather|p\.u\.[\s-]+leather|p\s+u[\s-]+leather|"
    r"faux[\s-]+leather|vegan[\s-]+leather|bonded[\s-]+leather|"
    r"synthetic[\s-]+leather|artificial[\s-]+leather|imitation[\s-]+leather|"
    r"polyurethane[\s-]+leather|pvc[\s-]+leather|"
    r"leatherette"
    r")(?![a-z0-9])",
    re.I,
)
_MATERIAL_FIELD_LABEL_RE = re.compile(
    r"^(?:(?:frame|main|upholstery|seat|back|cushion)\s+)?material\s*:?\s*",
    re.I,
)
_MATERIAL_LIST_SPLIT_RE = re.compile(r"\s*(?:,|/|\+|&|\band\b)\s*", re.I)
_GENUINE_LEATHER_PHRASE_RE = re.compile(
    r"(?<![a-z0-9])(?:genuine|real|top[\s-]+grain|full[\s-]+grain)[\s-]+leather(?![a-z0-9])",
    re.I,
)


def _strip_html_text(value: str) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", value)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_leather_phrase(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"[\s-]+", " ", text.strip().lower())


def leather_match_kind(text: str, start: int, end: int | None = None) -> str | None:
    """Classify one ``leather`` span: synthetic, genuine, or bare.

    ``Leatherette`` never yields a hit because the word-boundary regex
    requires a non-letter after ``leather``. A PU/faux prefix is whole-label
    on the left side only.
    """
    blob = text or ""
    if end is None:
        end = start + 7
    token = blob[start:end]
    if _normalize_leather_phrase(token) != "leather":
        return None
    prefix = blob[max(0, start - 24):start]
    if _LEATHER_SYNTHETIC_PREFIX_RE.search(prefix):
        return "synthetic"
    if _LEATHER_GENUINE_PREFIX_RE.search(prefix):
        return "genuine"
    return "bare"


def iter_leather_word_matches(text: str):
    """Yield ``(kind, start, end)`` for each whole-word ``leather``."""
    blob = unicodedata.normalize("NFKC", text or "")
    for match in _LEATHER_WORD_RE.finditer(blob):
        kind = leather_match_kind(blob, match.start(), match.end())
        if kind:
            yield kind, match.start(), match.end()


def leather_claim_kind(claim: str) -> str | None:
    """Whole-phrase leather family for a material token."""
    normalized = _normalize_leather_phrase(claim)
    if not normalized:
        return None
    if normalized in SYNTHETIC_LEATHER_PHRASES or normalized == "leatherette":
        return "synthetic"
    if normalized in GENUINE_LEATHER_PHRASES:
        return "genuine"
    if normalized == "leather":
        return "bare"
    return None


def _exact_pu_material_value(blob: object) -> bool:
    """Whole Material value (or list item) is exactly PU. ``PU foam`` is not."""
    raw = unicodedata.normalize("NFKC", _strip_html_text(str(blob or "")))
    text = _normalize_leather_phrase(raw)
    if not text:
        return False
    stripped = _MATERIAL_FIELD_LABEL_RE.sub("", text).strip()
    if stripped == "pu":
        return True
    if not _MATERIAL_LIST_SPLIT_RE.search(stripped):
        return False
    items = [_normalize_leather_phrase(part) for part in _MATERIAL_LIST_SPLIT_RE.split(stripped) if part.strip()]
    return "pu" in items


def source_has_synthetic_leather(*blobs: object) -> bool:
    """Explicit synthetic-leather phrase, or a Material field that is exactly PU."""
    parts = [
        unicodedata.normalize("NFKC", _strip_html_text(str(part or "")))
        for part in blobs
        if part
    ]
    if not parts:
        return False
    if any(_SYNTHETIC_LEATHER_PHRASE_RE.search(part) for part in parts):
        return True
    hay = " ".join(parts)
    if _SYNTHETIC_LEATHER_PHRASE_RE.search(hay):
        return True
    return any(_exact_pu_material_value(part) for part in parts)


def source_supports_leather_claim(claim: str, *blobs: object) -> bool:
    """Whether source copy/materials support a leather-family claim.

    Bare ``Leather`` is supported by source ``Leather`` or ``Genuine Leather``.
    It is not supported by ``PU Leather`` / ``Faux Leather`` / ``PU`` /
    ``Leatherette`` / ``Synthetic Leather``. Synthetic draft phrases are
    supported by an explicit synthetic-leather phrase or a Material field
    whose whole value (or list item) is exactly ``PU``. ``PU foam`` /
    ``PU wheels`` / ``PU coating`` never count.
    """
    kind = leather_claim_kind(claim)
    if kind is None:
        return False
    parts = [
        unicodedata.normalize("NFKC", _strip_html_text(str(part or "")))
        for part in blobs
        if part
    ]
    if not parts:
        return False
    if kind == "synthetic":
        return source_has_synthetic_leather(*parts)
    hay = " ".join(parts)
    kinds = {item for item, _start, _end in iter_leather_word_matches(hay)}
    if kind == "bare":
        return "bare" in kinds or "genuine" in kinds
    if kind == "genuine":
        return "genuine" in kinds or bool(_GENUINE_LEATHER_PHRASE_RE.search(hay))
    return False


def generated_has_bare_leather_claim(text: str) -> bool:
    return any(kind == "bare" for kind, _start, _end in iter_leather_word_matches(text or ""))


def generated_has_genuine_leather_claim(text: str) -> bool:
    blob = unicodedata.normalize("NFKC", text or "")
    return any(kind == "genuine" for kind, _start, _end in iter_leather_word_matches(blob)) or bool(
        _GENUINE_LEATHER_PHRASE_RE.search(blob)
    )


def _extract_source_material_hint(attrs: Mapping[str, Any] | None, description: str) -> list[str]:
    attrs = attrs or {}
    materials = []
    
    # Check common material fields in attributes
    for key in ("Material", "Frame Material", "Main Material", "材质"):
        value = attrs.get(key)
        if isinstance(value, str) and value.strip():
            materials.append(re.sub(r"\s+", " ", value).strip())

    if materials:
        return materials

    # Fallback to description
    text = _strip_html_text(description)
    patterns = (
        r"(?:材质|Material)\s*[:：]\s*([A-Za-z0-9+/\-& ,]+)",
        r"(?:Made of|Constructed of)\s+([A-Za-z0-9+/\-& ,]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            material = re.sub(r"\s+", " ", match.group(1)).strip(" -,:;.")
            if material:
                materials.append(material)
                
    return materials


def build_source_constraints(
    attrs: Mapping[str, Any] | None,
    specs: Mapping[str, Any] | None,
    source_description: str,
    source_title: str = "",
) -> dict[str, Any]:
    """从 source 数据提取约束边界。"""
    attrs = attrs or {}
    specs = specs or {}
    
    materials = _extract_source_material_hint(attrs, source_description)
    
    # Include source_title: features like LED/convertible often live only in
    # the product name ("...Desk with LED", "Convertible Sleeper Sofa"), so
    # scanning description-only produced false unsupported_feature CRITICALs
    # (2026-07-15). Title-based evidence must count.
    source_text_parts = [source_description, source_title or ""]
    for m in (attrs, specs):
        for k, v in m.items():
            source_text_parts.append(f"{k}: {v}")
    source_text = " ".join(source_text_parts)
    
    supported_features = set()
    for feature_name, fallback_patterns in FEATURE_CLAIM_PATTERNS.items():
        if feature_name == "foldable":
            # Foldable is arbitrated solely by source_supports_foldable (includes title).
            continue
        patterns = FEATURE_SOURCE_PATTERNS.get(feature_name, fallback_patterns)
        if any(re.search(p, source_text, re.IGNORECASE) for p in patterns):
            supported_features.add(feature_name)

    # Unique foldable arbiter — same inputs as listing_quality_gate / audit missing_foldable.
    # Critical: includes source_title (previous bug: title-only "Folding …" was invisible).
    from src.utils.listing_quality_gate import infer_assembly_decision, source_supports_foldable

    if source_supports_foldable(
        source_title=source_title,
        source_description=source_description,
        attributes=attrs,
        specs=specs,
    ):
        supported_features.add("foldable")

    assembly_decision = infer_assembly_decision(
        source_title=source_title,
        source_description=source_description,
        attributes=attrs,
        specs=specs,
    )
    expected_assembly = assembly_decision.get("required")

    # For quantities, we simply extract numbers associated with keywords if possible,
    # but for this basic engine, we can leave counts mostly empty, relying on the source text
    # when detecting generated claims.
    counts: dict[str, int] = {}
    for claim_name, patterns in COUNTABLE_CLAIMS.items():
        for pattern in patterns:
            match = re.search(pattern, source_text, re.IGNORECASE)
            if match:
                counts[claim_name] = int(match.group(1))
                break

    return {
        "materials": materials,
        "supported_features": supported_features,
        "source_text": source_text,
        "counts": counts,
        "naturally_foldable": any(w in source_title.lower() for w in NATURALLY_FOLDABLE_KEYWORDS),
        "expected_assembly": expected_assembly,
    }


def detect_claim_violations(
    source_constraints: dict[str, Any],
    generated_title: str,
    generated_description: str,
    generated_aspects: dict[str, Any],
) -> list[ClaimViolation]:
    """主入口：检测 generated 中所有不被 source 支持的声明。"""
    violations = []

    violations.extend(_check_material_claims(source_constraints, generated_aspects, generated_title, generated_description))
    violations.extend(_check_wood_species_claims(source_constraints, generated_aspects, generated_title, generated_description))
    violations.extend(_check_feature_claims(source_constraints, generated_aspects, generated_title, generated_description))
    violations.extend(_check_quantity_claims(source_constraints, generated_aspects, generated_title, generated_description))
    violations.extend(_check_certification_claims(source_constraints, generated_title, generated_description))
    violations.extend(find_faucet_cutout_contradictions(source_constraints, generated_title, generated_description, generated_aspects))
    violations.extend(_check_assembly_contradictions(source_constraints, generated_title, generated_description, generated_aspects))

    return violations


def _get_generated_text(title: str, description: str, aspects: dict[str, Any]) -> str:
    parts = [title, _strip_html_text(description)]
    for k, v in aspects.items():
        if isinstance(v, list):
            parts.append(f"{k}: {' '.join(str(i) for i in v)}")
        else:
            parts.append(f"{k}: {v}")
    # Keep a non-whitespace delimiter between fields so regexes do not
    # accidentally stitch the end of one aspect value to the next aspect key
    # (for example "Seating Capacity: Up to 2" + "Seat Depth").
    return " || ".join(part for part in parts if part).lower()


def _check_material_claims(
    source_constraints: dict[str, Any],
    generated_aspects: dict[str, Any],
    generated_title: str,
    generated_description: str,
) -> list[ClaimViolation]:
    violations = []
    source_materials = source_constraints.get("materials", [])
    generated_text = _get_generated_text(generated_title, generated_description, generated_aspects)
    
    # To check material upgrades, we look at each source material, find its base types, 
    # and then ensure NO forbidden upgrades are present in the generated text.
    for source_mat in source_materials:
        source_lower = source_mat.lower()
        # Find which rule applies to this source material
        forbidden_upgrades = set()
        for base_mat, upgrades in MATERIAL_UPGRADE_CHAINS.items():
            if base_mat in source_lower:
                forbidden_upgrades.update(upgrades)
                
        # Also, if a material is completely absent in source, and is an upgrade of something...
        # We need a robust way: check if ANY upgrade is in generated, but NOT in source.
        
    source_text_lower = source_constraints.get("source_text", "").lower()
    
    checked_upgrades = set()
    
    # Add a synonym map to handle cases where the source uses a shorthand (like ABS)
    # but the AI generates the full term (like ABS plastic)
    upgrade_source_synonyms = {
        # US/UK spelling: a source spelled "aluminium" must ground generated
        # "aluminum" (and vice versa), not read as an iron->aluminum upgrade.
        "aluminum": r"\b(?:aluminum|aluminium)\b",
        "aluminium": r"\b(?:aluminum|aluminium)\b",
        "abs": r"\b(?:abs|abs plastic|abs material)\b",
        "genuine leather": r"\b(?:genuine leather|real leather|top grain leather)\b",
        "real leather": r"\b(?:genuine leather|real leather|top grain leather)\b",
        "solid wood": r"\b(?:solid wood|hardwood)\b",
        "hardwood": r"\b(?:solid wood|hardwood)\b",
        "rubberwood": r"\b(?:rubberwood|rubber wood)\b",
        "walnut": r"\b(?:walnut|walnut wood)\b",
    }
    
    for base_mat, upgrades in MATERIAL_UPGRADE_CHAINS.items():
        for upgrade in upgrades:
            if upgrade in checked_upgrades:
                continue
            checked_upgrades.add(upgrade)
            if upgrade in _LEATHER_UPGRADE_CLAIMS:
                continue
            
            if upgrade in generated_text:
                # Check if the upgrade string actually matches as a full word
                if re.search(rf"\b{re.escape(upgrade)}\b", generated_text):
                    # Determine the regex pattern to check against the source text
                    source_pattern = upgrade_source_synonyms.get(upgrade, rf"\b{re.escape(upgrade)}\b")
                    if not re.search(source_pattern, source_text_lower):
                        violations.append(ClaimViolation(
                            claim_type="material_upgrade",
                            claim_text=upgrade,
                            location="generated content",
                            source_evidence=source_materials[0] if source_materials else "NOT_FOUND",
                            severity="CRITICAL",
                            auto_fixable=True,
                        ))

    source_blob_parts = [source_text_lower, *[str(item).lower() for item in source_materials]]
    evidence = source_materials[0] if source_materials else "NOT_FOUND"
    if generated_has_genuine_leather_claim(generated_text):
        if not source_supports_leather_claim("genuine leather", *source_blob_parts):
            violations.append(ClaimViolation(
                claim_type="material_upgrade",
                claim_text="genuine leather",
                location="generated content",
                source_evidence=evidence,
                severity="CRITICAL",
                auto_fixable=True,
            ))
    if generated_has_bare_leather_claim(generated_text):
        if not source_supports_leather_claim("leather", *source_blob_parts):
            violations.append(ClaimViolation(
                claim_type="material_upgrade",
                claim_text="leather",
                location="generated content",
                source_evidence=evidence,
                severity="CRITICAL",
                auto_fixable=True,
            ))
                        
    return violations


def _check_wood_species_claims(
    source_constraints: dict[str, Any],
    generated_aspects: dict[str, Any],
    generated_title: str,
    generated_description: str,
) -> list[ClaimViolation]:
    violations = []
    generated_text = _get_generated_text(generated_title, generated_description, generated_aspects)
    source_text_lower = source_constraints.get("source_text", "").lower()
    
    for species, patterns in WOOD_SPECIES_PATTERNS.items():
        # Any spelling grounds any other: source "Rubber Wood" supports
        # generated "Rubberwood" (2026-12-20: 11 N710 vanities flagged).
        if not any(re.search(pattern, generated_text) for pattern in patterns):
            continue
        if any(re.search(pattern, source_text_lower) for pattern in patterns):
            continue
        violations.append(ClaimViolation(
            claim_type="unsupported_wood_species",
            claim_text=species,
            location="generated content",
            source_evidence="NOT_FOUND",
            severity="CRITICAL",
            auto_fixable=True,
        ))
    return violations


def _check_feature_claims(
    source_constraints: dict[str, Any],
    generated_aspects: dict[str, Any],
    generated_title: str,
    generated_description: str,
) -> list[ClaimViolation]:
    violations = []
    generated_text = _get_generated_text(generated_title, generated_description, generated_aspects)
    supported_features = source_constraints.get("supported_features", set())
    from src.utils.listing_quality_gate import strip_non_foldable_collapse_copy
    foldable_generated_text = strip_non_foldable_collapse_copy(generated_text)
    
    for feature_name, patterns in FEATURE_CLAIM_PATTERNS.items():
        if feature_name == "foldable" and source_constraints.get("naturally_foldable"):
            continue

        match_text = foldable_generated_text if feature_name == "foldable" else generated_text
        generated_has = any(re.search(p, match_text) for p in patterns)
        source_has = feature_name in supported_features
        
        if generated_has and not source_has:
            violations.append(ClaimViolation(
                claim_type="unsupported_feature",
                claim_text=feature_name,
                location="generated content",
                source_evidence="NOT_FOUND",
                severity="CRITICAL",
                auto_fixable=True,
            ))
            
    return violations


def _check_quantity_claims(
    source_constraints: dict[str, Any],
    generated_aspects: dict[str, Any],
    generated_title: str,
    generated_description: str,
) -> list[ClaimViolation]:
    violations = []
    generated_text = _get_generated_text(generated_title, generated_description, generated_aspects)
    counts = source_constraints.get("counts", {})
    
    for claim_name, patterns in COUNTABLE_CLAIMS.items():
        for pattern in patterns:
            match = re.search(pattern, generated_text)
            if match:
                claimed_count = int(match.group(1))
                source_count = counts.get(claim_name)
                
                if source_count is None:
                    # Sometimes, words like "3-tier" are used but it's not extracted.
                    # As a safe measure, we can flag this as HIGH for unsupported quantity.
                    violations.append(ClaimViolation(
                        claim_type="unsupported_quantity",
                        claim_text=f"{claimed_count}-{claim_name}",
                        location="generated content",
                        source_evidence="NOT_FOUND",
                        severity="HIGH",
                        auto_fixable=True,
                    ))
                elif claimed_count != source_count:
                    violations.append(ClaimViolation(
                        claim_type="unsupported_quantity",
                        claim_text=f"claimed {claimed_count}-{claim_name}, source has {source_count}",
                        location="generated content",
                        source_evidence=str(source_count),
                        severity="CRITICAL",
                        auto_fixable=True,
                    ))
                break # Only check the first match for a specific countable claim type
                
    return violations


def _check_certification_claims(
    source_constraints: dict[str, Any],
    generated_title: str,
    generated_description: str,
) -> list[ClaimViolation]:
    violations = []
    generated_text = f"{generated_title} {generated_description}".lower()
    source_text_lower = source_constraints.get("source_text", "").lower()
    
    for pattern in CERTIFICATION_PATTERNS:
        match = re.search(pattern, generated_text)
        if match:
            cert_text = match.group(0)
            if not re.search(pattern, source_text_lower):
                violations.append(ClaimViolation(
                    claim_type="unsupported_feature",
                    claim_text="tsa_approved" if "tsa" in cert_text else cert_text,
                    location="title/description",
                    source_evidence="NOT_FOUND",
                    severity="CRITICAL",
                    auto_fixable=True,
                ))
                
    return violations


_FAUCET_EXCLUDED_RE = re.compile(
    r"\bfaucet\s*(?:\([^)]*\)\s*)?(?:is\s+|are\s+)?not\s+includ(?:ed|e)\b|"
    r"\bnot\s+includ(?:ed|e)\s*(?:[:：]|\s).*?\bfaucet\b|"
    r"\bwithout\s+(?:a\s+)?faucet\b|"
    r"\bfaucet\s+(?:excluded|sold\s+separately)\b|"
    r"\b(?:does\s+not|doesn['’]t)\s+include\s+(?:a\s+)?faucet\b",
    re.IGNORECASE,
)
_FAUCET_MOUNT_OR_HOLES_RE = re.compile(
    r"\bfaucet\s+(?:mount|hole|holes|cutout|cutouts|opening|openings|center|spacing)\b|"
    r"\b(?:centerset|center-?set|widespread|single[\s-]+hole|3[\s-]+hole)\s+(?:faucet|pre-?drilled)\b|"
    r"\bpre-?drilled\b.{0,45}\b(?:faucet|holes?)\b|"
    r"\bfaucet\s+will\s+fit\b|"
    r"\bfit\s+(?:a\s+)?(?:single[\s-]+hole|\d+[\s\"'\-]*inch|\d+\s*\"|centerset|widespread)\s*faucet\b",
    re.IGNORECASE,
)
_EXPLICIT_NO_CUTOUT_SOURCE_RE = re.compile(
    r"\bno\s+(?:separate\s+)?(?:faucet\s+)?cutouts?(?:\s+(?:needed|required|necessary))?\b|"
    r"\bwithout\s+(?:a\s+)?(?:faucet\s+)?cutouts?\b|"
    r"\bno\s+cutouts?\b",
    re.IGNORECASE,
)
_FAUCET_INCLUDED_SOURCE_RE = re.compile(
    r"\bfaucet\s+(?:is\s+)?included\b|\bincludes?\s+(?:a\s+|the\s+)?(?:\w+\s+){0,2}faucet\b|\bwith\s+faucet\b",
    re.IGNORECASE,
)
_FAUCET_ACCESSORY_RE = re.compile(
    r"\bfaucet\s+(?:holes?\s+)?(?:covers?|caps?|plugs?|deck\s+plates?|escutcheons?)\b",
    re.IGNORECASE,
)
_PLUMBING_CONTEXT_RE = re.compile(
    r"\b(?:vanity|bathroom\s+sink|ceramic\s+sink|basin|drain\s+hole|overflow)\b",
    re.IGNORECASE,
)


def _find_field_regex_match(
    pattern: str,
    title_text: str,
    desc_text: str,
    aspects_text: str,
) -> tuple[str, str] | None:
    for location, text in (
        ("title", title_text),
        ("description", desc_text),
        ("aspects", aspects_text),
    ):
        if not text:
            continue
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return location, match.group(0)
    return None


def find_faucet_cutout_contradictions(
    source_constraints: Mapping[str, Any] | None,
    generated_title: str,
    generated_description: str,
    generated_aspects: Mapping[str, Any] | None = None,
) -> list[ClaimViolation]:
    """Detect negative faucet/cutout claims or false faucet inclusion against plumbing source specs."""
    constraints = source_constraints or {}
    source_text = str(constraints.get("source_text") or "")
    source_lower = source_text.lower()
    title_text = str(generated_title or "")
    desc_text = _strip_html_text(generated_description or "")
    aspects = dict(generated_aspects or {})
    aspects_text = _get_generated_text("", "", aspects)

    source_faucet_excluded = bool(_FAUCET_EXCLUDED_RE.search(source_lower))
    source_faucet_mount_or_holes = bool(_FAUCET_MOUNT_OR_HOLES_RE.search(source_lower))
    source_explicit_no_cutout = bool(_EXPLICIT_NO_CUTOUT_SOURCE_RE.search(source_lower))
    source_faucet_included = bool(_FAUCET_INCLUDED_SOURCE_RE.search(source_lower)) and not source_faucet_excluded
    plumbing_context = (
        source_faucet_mount_or_holes
        or source_faucet_excluded
        or bool(_PLUMBING_CONTEXT_RE.search(f"{source_lower} {title_text.lower()} {desc_text.lower()}"))
    )

    violations: list[ClaimViolation] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(claim_type: str, claim_text: str, location: str, evidence: str, severity: str = "CRITICAL") -> None:
        key = (claim_type, claim_text.lower(), location)
        if key in seen:
            return
        seen.add(key)
        violations.append(
            ClaimViolation(
                claim_type=claim_type,
                claim_text=claim_text,
                location=location,
                source_evidence=evidence,
                severity=severity,
                auto_fixable=True,
            )
        )

    cutout_rules: list[tuple[str, bool, str, str]] = [
        (
            r"\bno\s+(?:separate\s+)?(?:faucet|sink|plumbing|tap|drain)\s+cutouts?(?:\s+(?:needed|required|necessary))?\b",
            not source_explicit_no_cutout,
            "faucet cutout/holes required" if source_faucet_mount_or_holes else "plumbing cutout spec",
            "CRITICAL",
        ),
        (
            r"\bno\s+(?:separate\s+)?cutouts?\s+(?:needed|required|necessary)\b",
            plumbing_context and not source_explicit_no_cutout,
            "faucet cutout/holes required" if source_faucet_mount_or_holes else "vanity/sink cutout spec",
            "CRITICAL",
        ),
        (
            r"\bno\s+(?:separate\s+)?faucet(?:\s+(?:or|and)\s+(?:drain|mounting|hardware|cutouts?))?\s+(?:needed|required|necessary)\b|"
            r"\bno\s+faucet\s+(?:holes?|openings?|mounts?)\s+(?:needed|required|necessary)\b",
            (source_faucet_mount_or_holes or source_faucet_excluded or plumbing_context) and not source_faucet_included,
            "faucet not included / faucet mount specified" if (source_faucet_excluded or source_faucet_mount_or_holes) else "vanity/sink faucet spec",
            "CRITICAL",
        ),
        (
            r"\bno\s+separate\s+installation\s+(?:needed|required|necessary)\b",
            (source_faucet_mount_or_holes or source_faucet_excluded)
            and not re.search(r"\bno\s+(?:separate\s+)?installation\s+(?:needed|required)\b", source_lower),
            "faucet mount / faucet installation required",
            "HIGH",
        ),
    ]

    for pattern, active, evidence, severity in cutout_rules:
        if not active:
            continue
        hit = _find_field_regex_match(pattern, title_text, desc_text, aspects_text)
        if hit:
            loc, phrase = hit
            _add("faucet_cutout_contradiction", phrase, loc, evidence, severity=severity)

    if source_faucet_excluded:
        stripped_title = _FAUCET_EXCLUDED_RE.sub(" ", title_text)
        stripped_desc = _FAUCET_EXCLUDED_RE.sub(" ", desc_text)
        inc_hit = _find_field_regex_match(
            r"\b(?:includes?|comes?\s+with|equipped\s+with|supplied\s+with|comes\s+complete\s+with)\s+"
            r"(?:a\s+|the\s+)?(?:\w+\s+){0,2}faucet\b",
            stripped_title,
            stripped_desc,
            "",
        )
        if inc_hit:
            loc, phrase = inc_hit
            _add("faucet_inclusion_contradiction", phrase, loc, "faucet not included", severity="CRITICAL")
        items_included = aspects.get("Items Included")
        if isinstance(items_included, list):
            items_text = " ".join(str(x) for x in items_included)
        else:
            items_text = str(items_included or "")
        items_stripped = _FAUCET_EXCLUDED_RE.sub(" ", items_text)
        # Faucet accessories (hole covers, deck plates) are not a faucet.
        items_stripped = _FAUCET_ACCESSORY_RE.sub(" ", items_stripped)
        if items_stripped and re.search(r"\bfaucet\b", items_stripped, re.IGNORECASE) and not re.search(r"\bno\s+faucet\b", items_stripped, re.IGNORECASE):
            _add("faucet_inclusion_contradiction", items_text.strip(), "aspects.Items Included", "faucet not included", severity="CRITICAL")

    return violations


_SOURCE_NO_ASSEMBLY_RE = re.compile(
    r"\bno\s+assembly\s+(?:is\s+)?(?:required|needed|necessary)\b|"
    r"\brequires?\s+no\s+assembly\b|"
    r"\bzero\s+assembly\b|"
    r"\bassembly[-\s]free\b|"
    r"\bno\s+need\s+(?:for|to)\s+assembl\w*\b|"
    r"\b(?:does\s+not|doesn['’]t|do\s+not|don['’]t)\s+(?:require|need)\s+(?:any\s+)?assembly\b|"
    r"\bwithout\s+(?:any\s+)?assembly(?!\s+(?:headaches?|frustrations?|hassles?|tools?|instructions?|manuals?|guides?|experience|skills?))\b",
    re.IGNORECASE,
)


def _check_assembly_contradictions(
    source_constraints: Mapping[str, Any],
    generated_title: str,
    generated_description: str,
    generated_aspects: Mapping[str, Any],
) -> list[ClaimViolation]:
    from src.utils.listing_quality_gate import (
        find_assembly_contradiction_phrases,
        infer_source_assembly_required,
    )

    source_text = str(source_constraints.get("source_text") or "")
    # If the source copy itself explicitly says no assembly, the listing copy is
    # source-backed (or the source contradicts itself): that is a manual call for
    # the gate's assembly conflict path, not an auto-fixable claim violation.
    # Split glued HTML text such as "Versatile UseNo assembly required".
    source_plain = re.sub(r"([a-z])([A-Z])", r"\1 \2", _strip_html_text(source_text)) if source_text else ""
    if source_plain and _SOURCE_NO_ASSEMBLY_RE.search(source_plain):
        return []

    source_expected = source_constraints.get("expected_assembly")
    if not source_expected:
        if source_text:
            source_expected = infer_source_assembly_required(source_description=source_text)

    aspect_raw = (generated_aspects or {}).get("Assembly Required")
    if isinstance(aspect_raw, list):
        aspect_val = str(aspect_raw[0] if aspect_raw else "").strip()
    else:
        aspect_val = str(aspect_raw or "").strip()

    aspect_norm = aspect_val.lower()
    if source_expected == "Yes":
        effective_expected = "Yes"
    elif not source_expected and aspect_norm == "yes":
        effective_expected = "Yes"
    else:
        return []

    violations: list[ClaimViolation] = []
    if source_expected == "Yes" and aspect_norm == "no":
        violations.append(
            ClaimViolation(
                claim_type="assembly_contradiction",
                claim_text="Assembly Required: No",
                location="aspects.Assembly Required",
                source_evidence="Assembly Required: Yes",
                severity="HIGH",
                auto_fixable=True,
            )
        )

    seen_phrases: set[tuple[str, str]] = set()
    for location, text in (("title", generated_title or ""), ("description", generated_description or "")):
        if not text:
            continue
        for phrase in find_assembly_contradiction_phrases(text, effective_expected):
            key = (location, phrase.lower())
            if key in seen_phrases:
                continue
            seen_phrases.add(key)
            violations.append(
                ClaimViolation(
                    claim_type="assembly_contradiction",
                    claim_text=phrase,
                    location=location,
                    source_evidence="Assembly Required: Yes",
                    severity="HIGH",
                    auto_fixable=True,
                )
            )
    return violations
