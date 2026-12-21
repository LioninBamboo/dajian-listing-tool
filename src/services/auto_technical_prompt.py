"""Auto-parts / tools listing prompt + deterministic finalizer.

The ``auto_technical`` template style (AquaRides instance — auto parts + tools)
produces a technical, fitment-aware description instead of the furniture
template. It has two MODES, auto-detected from the source text:

  - ``fitment`` — a vehicle part (hitch, roof rack, running board, brake kit…).
    Copy leans on direct-replacement / OE-style spec, placement on vehicle, and
    a "verify fitment" nudge. The exact Year-Make-Model list is NOT written into
    the description — it lives in eBay's structured ItemCompatibilityList, added
    at publish time by the Trading channel — so the copy never fabricates a
    fitment table.
  - ``tool`` — a garage / workshop tool (floor jack, impact wrench, socket set…).
    Copy leans on specs (drive size, torque range, power source), use cases,
    durability and what's in the box. No vehicle fitment section.

Mirrors ``arttoy_prompt``: LLM prompt (system + user) + a deterministic
``finalize_auto_technical_listing`` that injects the instance footer, forces the
house brand for generic goods, and normalizes aspects. Output shape matches the
furniture optimizer so downstream publish is unchanged:
``{title, description(HTML str), aspects(dict[list]), features, categoryId?}``.
"""

from __future__ import annotations

import dataclasses
import html
import json
import re
from typing import Any, Dict, Mapping, Optional

AUTO_MODE_FITMENT = "fitment"
AUTO_MODE_TOOL = "tool"

TOOL_TAGLINE = "WORKSHOP · GARAGE · TOOLS & EQUIPMENT"
TOOL_THEME_PALETTE: Dict[str, str] = {
    "brand_tagline": TOOL_TAGLINE,
    "template_style": "auto_technical",
    "theme_banner_from": "#14161a",
    "theme_banner_to": "#2b2f33",
    "theme_accent": "#ff5722",
    "theme_ink": "#14161a",
    "theme_section_bg": "#f4f5f6",
    "theme_perfectfor_bg": "#fff3ef",
}

# Garage / workshop TOOL signals. Specific multi-word tool nouns come first so
# items like "router table" or "mechanic stool" beat generic furniture exclusions.
_TOOL_SIGNALS = (
    "floor jack", "transmission jack", "hydraulic jack", "bottle jack", "scissor jack", "farm jack", "jack stand",
    "impact wrench", "impact driver", "torque wrench", "socket set", "socket wrench",
    "ratchet", "breaker bar", "wrench set", "spanner", "pliers", "screwdriver set",
    "drill", "grinder", "belt sander", "disc sander", "polisher", "pressure washer", "air compressor",
    "creeper", "mechanic stool", "car ramp", "service ramp", "engine hoist", "engine stand",
    "oil filter wrench", "oil extractor", "fluid extractor", "obd", "code reader",
    "scan tool", "multimeter", "tire inflator", "lug wrench", "torque multiplier",
    "tool kit", "tool set", "tool chest", "tool box", "toolbox", "tool cabinet",
    "tool cart", "router table", "router lift", "table saw", "miter saw",
    "shop press", "bolt cutter", "wire cutter", "hedge trimmer", "chainsaw",
    "leaf blower", "log splitter", "drum lifter", "hand truck", "movers dolly",
    "furniture dolly", "workbench", "work bench", "work stand", "sawhorse",
    "saw horse", "support pole", "3rd hand",
    "pipe bender", "tube bender", "compact bender", "metal bender", "rebar bender",
    "draw knife", "drawknife", "debarking tool",
    "tire rack", "garage storage rack", "overhead garage storage", "wire shelving",
    "pegboard", "welder", "welding", "jerry can", "jerry fuel can", "backwash hose", "lay flat hose",
)

# Furniture / decor / outdoor living items that must stay on the classic furniture
# template unless an explicit workshop-tool phrase above was matched first.
_NON_TOOL_HOME_SIGNALS = (
    "dining table", "coffee table", "console table", "end table", "side table",
    "nightstand", "sofa", "couch", "loveseat", "sectional", "recliner",
    "armchair", "dining chair", "accent chair", "rocking chair", "porch rocker",
    "bookshelf", "bookcase", "mirror", "ottoman", "bar stool", "vanity",
    "bed frame", "bunk bed", "loft bed", "daybed", "tv stand", "sideboard",
    "dresser", "wardrobe", "kitchen island", "greenhouse", "party tent",
    "gazebo", "charcoal grill", "griddle", "dutch oven", "pitching machine",
    "ceiling fan", "chandelier", "pendant lamp", "luggage", "suitcase",
)

# Vehicle-PART signals — presence routes to fitment mode even without structured
# compatibility data (a universal-fit part still uses fitment copy, just with no
# vehicle section). Order matters only for readability, not logic.
_PART_SIGNALS = (
    "hitch", "tow bar", "roof rack", "cargo box", "cargo carrier", "running board",
    "nerf bar", "side step", "bull bar", "bumper", "fender", "grille", "spoiler",
    "mud flap", "mud guard", "splash guard", "floor mat", "cargo liner", "seat cover",
    "mirror", "headlight", "tail light", "fog light", "brake", "rotor", "brake pad",
    "caliper", "suspension", "strut", "shock", "coilover", "control arm", "tie rod",
    "ball joint", "wheel bearing", "exhaust", "muffler", "catalytic", "radiator",
    "intercooler", "turbo", "intake", "alternator", "starter", "fuel pump",
    "lift support", "tailgate", "window regulator", "door handle", "wiper",
    "cv axle", "differential", "transmission mount", "engine mount",
)


def _haystack_from_source(
    title: Any,
    description: Any = "",
    aspects: Optional[Mapping[str, Any]] = None,
    specs: Optional[Mapping[str, Any]] = None,
) -> str:
    hay = f"{title or ''} {description or ''}".lower()
    for mapping in (aspects or {}, specs or {}):
        for key, vals in mapping.items():
            hay += " " + str(key).lower() + " "
            if isinstance(vals, (list, tuple)):
                hay += " ".join(str(v).lower() for v in vals)
            else:
                hay += str(vals).lower()
    return hay


def _phrase_match(haystack: str, phrases: tuple[str, ...]) -> Optional[str]:
    for term in phrases:
        pattern = r"(?<!\w)" + r"\s+".join(re.escape(w) for w in term.split()) + r"(?!\w)"
        if re.search(pattern, haystack):
            return term
    return None


def is_tool_product(
    title: Any,
    description: Any = "",
    attributes: Optional[Mapping[str, Any]] = None,
    specs: Optional[Mapping[str, Any]] = None,
    category_name: Any = "",
) -> bool:
    """True when a catalog item is a workshop/garage tool (not a vehicle part or furniture).

    Routes by product semantics rather than SKU prefix so W465 furniture/patio
    items (grills, greenhouses, porch rockers) stay on the furniture template
    while genuine tools on Main use the Aqua industrial tool theme.
    """
    title_low = str(title or "").lower()
    hay = _haystack_from_source(title_low, description, attributes, specs)
    if category_name:
        hay = f"{hay} {str(category_name).lower()}"

    if _phrase_match(title_low, _TOOL_SIGNALS):
        return not bool(_phrase_match(title_low, _PART_SIGNALS))

    if _phrase_match(title_low, _NON_TOOL_HOME_SIGNALS):
        return False

    has_tool = bool(_phrase_match(hay, _TOOL_SIGNALS))
    has_part = bool(_phrase_match(hay, _PART_SIGNALS))
    return has_tool and not has_part


def resolve_effective_listing_profile(
    profile: Any,
    *,
    title: Any = "",
    description: Any = "",
    attributes: Optional[Mapping[str, Any]] = None,
    specs: Optional[Mapping[str, Any]] = None,
    category_name: Any = "",
) -> Any:
    """Apply the Aqua industrial tool theme when Main lists a tool product."""
    if profile is None:
        return profile
    style = str(getattr(profile, "template_style", "furniture_classic") or "furniture_classic")
    if style != "furniture_classic":
        return profile
    if not is_tool_product(
        title,
        description,
        attributes=attributes,
        specs=specs,
        category_name=category_name,
    ):
        return profile
    if dataclasses.is_dataclass(profile):
        return dataclasses.replace(profile, **TOOL_THEME_PALETTE)
    return profile


def detect_auto_mode(
    title: Any,
    description: Any = "",
    aspects: Optional[Mapping[str, Any]] = None,
    compatibility: Any = None,
) -> str:
    """Classify a source item as a vehicle part (fitment) or a tool.

    Precedence:
      1. Structured vehicle compatibility present -> fitment (it's a part).
      2. A tool signal AND no part signal -> tool.
      3. Otherwise -> fitment (the auto store's default; universal-fit parts and
         ambiguous items get part copy with no vehicle section, never tool copy).
    """
    if compatibility:
        # A non-empty CompatibilityAnalysis-like object or list => it's a part.
        entries = getattr(compatibility, "compatible_products", compatibility)
        mode = getattr(compatibility, "mode", None)
        if entries and mode != "not_applicable":
            return AUTO_MODE_FITMENT
        if isinstance(compatibility, (list, tuple)) and entries:
            return AUTO_MODE_FITMENT

    if is_tool_product(title, description, attributes=aspects):
        return AUTO_MODE_TOOL
    return AUTO_MODE_FITMENT


def build_auto_technical_system_prompt(profile: Any, mode: str) -> str:
    brand = getattr(profile, "brand_name", "") or "the store"
    tagline = getattr(profile, "brand_tagline", "") or ""
    box_label = "WHAT'S IN THE BOX" if mode == AUTO_MODE_TOOL else "PACKAGE INCLUDES"
    if mode == AUTO_MODE_TOOL:
        role = "automotive TOOLS & garage-equipment"
        focus = (
            "- Lead with the concrete SPECS the buyer filters on: drive size, "
            "torque/pressure range, capacity (tons/PSI), power source "
            "(cordless/pneumatic/manual/electric), material, number of pieces.\n"
            "- Describe real use cases (what jobs it does), build quality and "
            "durability, and exactly WHAT'S IN THE BOX.\n"
            "- Do NOT add any vehicle Year/Make/Model fitment — tools are universal."
        )
        aspects_hint = (
            '{ "Type": ["Impact Wrench"], "Power Source": ["Corded Electric"], '
            '"Drive Size": ["1/2 in"], "Material": ["Chrome Vanadium Steel"], '
            '"Number of Pieces": ["1"], "Features": ["Variable Speed"] }'
        )
    else:
        role = "automotive PARTS & accessories"
        focus = (
            "- Lead with placement on the vehicle and the fit/finish/function value, "
            "using ONLY the source's own wording for the fitment type.\n"
            "- Do NOT add any Fitment / Compatibility / 'compatible models' section, "
            "and do NOT list or allude to Year/Make/Model, part numbers, or "
            "OE/interchange numbers. eBay renders the full vehicle compatibility "
            "table natively below the description — a fitment section here is "
            "redundant and leaves a dangling, empty 'models include:' line.\n"
            "- Cover material/finish and any hardware/instructions the source LISTS. "
            "Do NOT characterize install method or difficulty (bolt-on, no-drill, easy) "
            "unless the source states it."
        )
        aspects_hint = (
            '{ "Type": ["Receiver Hitch"], "Placement on Vehicle": ["Rear"], '
            '"Fitment Type": ["Vehicle Specific Fit"], "Material": ["Steel"], '
            '"Finish": ["Black Powder Coat"], "Features": ["Class 3"] }'
        )
    return f"""You are an expert eBay copywriter for a US-warehouse {role} store ({brand}).

**CONTENT & DESIGN RULES (CRITICAL):**
1. HTML Description ('description'): a self-contained, MOBILE-FIRST inline-CSS block (most eBay
   traffic is phones — one column, generous tap spacing, no fixed widths). Use INLINE CSS
   (style="...") for ALL styling; NEVER use CSS classes (eBay strips them). No <html>/<head>/<body>.
   The system deterministically renders the brand banner, the hero stat-card band (key decision
   numbers), the SPECIFICATIONS table, and the footer from 'aspects'. YOUR description must contain
   ONLY the middle prose, in this order, and NOTHING else:
   - A one-sentence intro (14px #14161a) — what the part is and its headline benefit.
   - KEY FEATURES: a title 15px bold UPPERCASE #ff5722 with a 1px #e5e7eb bottom rule, then a
     <ul style="margin:0;padding-left:20px"> containing 4–6 <li style="margin-bottom:8px;font-size:15px;
     color:#14161a;line-height:1.75"> items — each MUST be an <li> (real bullet list, required by QC),
     each starting with a <strong> lead-in then the detail.
   - {box_label}: one short line of exactly what ships in the box.
   Palette to match: ink #14161a · orange accent #ff5722 · hairline #e5e7eb. High contrast always.
   - Do NOT render a brand/header banner, a stat band, a SPECIFICATIONS table, any <table>/<th>/<td>,
     or a Shipping/Returns/footer — the system adds all of those. Put every spec value into 'aspects'.
2. FOCUS FOR THIS ITEM:
{focus}

**VOICE — sell the benefit, stay technically credible:** Frame the TRUE specs as buyer benefits
(e.g. "steel build for a solid, confident tow", "clean black finish that looks at home under any bumper").
Descriptive/benefit adjectives (sturdy, solid, smooth) are welcome — this is what earns the click. But keep
every benefit tied to a spec the source actually states; do NOT reach for an install method or a durability
rating the source is silent on (see FACT SAFETY).

**FACT SAFETY — HARD (an automated semantic guard rejects violations — these are the exact reaches it catches):**
- Use the source's LITERAL VALUE for every spec — never upgrade or substitute: write "Class 3" not "Class III";
  use the source's exact Fitment Type ("Vehicle Specific Fit"), never swap in "Direct Replacement". Do NOT invent
  numbers, part/OE/interchange numbers, torque figures, or capacities.
- Do NOT assert a NEW verifiable property the source doesn't state — no "-proof" / "-resistant" / "heavy-duty" /
  "OE-grade" / "universal" unless that exact word is in the source.
- Do NOT claim a DURABILITY / WEATHER property the source doesn't state — no "corrosion resistance", "rust-resistant",
  "weatherproof", "UV-resistant", "all-weather". A finish like "powder coated" is a FACT you may name, but you may NOT
  extrapolate it into a resistance claim.
- Do NOT claim an INSTALL METHOD the source doesn't state — no "bolt-on", "no-drill", "no-cut", "weld-on",
  "direct bolt-on", "easy install" unless the source explicitly says so. "Vehicle Specific Fit" is NOT permission to
  infer bolt-on.
- Do NOT invent a POWER / CONNECTIVITY feature — no "USB", "charging", "rechargeable", "Bluetooth", "app-controlled",
  "wireless" unless the source names it. "12V" or "Electric" means it runs on vehicle power, NOT that it charges phones.
- Aesthetic/benefit framing of real facts is fine; altering a spec value or inventing a testable claim is not.
- Fill Item Specifics ('aspects') with accurate values from the source; values MUST be lists of strings.
  Fill AS MANY relevant aspects as the source supports (Type, Placement on Vehicle, Fitment Type, Material,
  Finish, Features, capacity/size …) — eBay ranks and filters on these, so more accurate specifics = more visibility.
- The 'Brand' aspect is set deterministically by the system afterward — you may omit it.

**TITLE (eBay Cassini search — THIS is where keywords rank, not the description):**
- Use 75–80 of the 80 characters — never waste the space. Title Case, no brand name, no fluff (New/Best/Sale).
- FRONT-LOAD the highest-search terms buyers actually type. Weave in as many of the provided trending keywords
  as read naturally; include the part noun + key descriptors (type, placement, size/class, material, finish).
  Prefer words buyers search over codes/jargon nobody searches. Every word must still be source-accurate.

**OUTPUT FORMAT:** return a SINGLE VALID JSON object, no markdown fences, no prose:
{{
  "title": "75-80 char keyword-front-loaded SEO title, no brand name",
  "description": "<div style='...'>full inline-CSS HTML</div>",
  "aspects": {aspects_hint},
  "features": ["selling point 1", "selling point 2"],
  "categoryId": "eBay numeric category id or null"
}}

Tagline for the header (optional): {tagline}"""


def build_auto_technical_user_prompt(
    *,
    title: str,
    description: str,
    mode: str,
    attributes: Optional[Mapping[str, Any]] = None,
    specs: Optional[Mapping[str, Any]] = None,
    market_intel: Optional[Mapping[str, Any]] = None,
) -> str:
    attrs = dict(attributes or {})
    sp = dict(specs or {})
    kind = "tool / garage-equipment" if mode == AUTO_MODE_TOOL else "vehicle part / accessory"
    parts = [
        f"Create an optimized eBay {kind} listing from this source data.",
        f"- Source title: {title}",
        f"- Source item specifics: {json.dumps(attrs, ensure_ascii=False) if attrs else 'N/A'}",
        f"- Source specs: {json.dumps(sp, ensure_ascii=False) if sp else 'N/A'}",
        f"- Source description: {(description or '')[:1500] or 'N/A'}",
    ]
    if market_intel:
        kw = market_intel.get("top_keywords") or []
        common = market_intel.get("common_aspects") or {}
        stats = market_intel.get("price_stats") or {}
        if kw:
            parts.append(f"- Trending keywords (weave into title): {', '.join(kw[:15])}")
        if common:
            joined = "; ".join(f"{k}: {', '.join(v[:3])}" for k, v in list(common.items())[:15])
            parts.append(f"- Item Specifics used by top sellers (include when supported by source): {joined}")
        if stats:
            parts.append(f"- Market price band: ${stats.get('min',0)}-${stats.get('max',0)}, avg ${stats.get('avg',0)}")
    return "\n".join(parts)


def _banner_block(profile: Any) -> str:
    """Deterministic auto-styled brand banner (dark steel + safety-orange rule).

    Prepended by finalize so every auto listing opens with a consistent, branded
    header in the auto theme — not the furniture navy/gold shell — and carries the
    store banner marker for the QC template check.
    """
    brand = html.escape(str(getattr(profile, "brand_name", "") or "").upper())
    tagline = html.escape(str(getattr(profile, "brand_tagline", "") or ""))
    return (
        '<div style="text-align:center;padding:26px 15px;background:#1a1a1a;'
        'border-bottom:4px solid #ff5722;font-family:Arial,sans-serif;">'
        f'<h1 style="margin:0;font-size:26px;font-weight:800;letter-spacing:3px;color:#fff;">{brand}</h1>'
        f'<p style="margin:8px 0 0;font-size:12px;color:#ff5722;letter-spacing:2px;">{tagline}</p></div>'
    )


_SPEC_HIDDEN = {
    "brand", "features", "california prop 65 warning", "item sku",
    "unit of measurement", "number of packages", "qty", "extra info",
    # Vehicle fitment lives in eBay's native compatibility table below the
    # description — keep it out of the spec table (a 25-year "Compatible Year"
    # list is unreadable there).
    "compatible make", "compatible model", "compatible year", "application",
    "other part number", "interchange part number",
}

# Priority order of "headline" specs surfaced as big hero stat cards (the buyer's
# key decision numbers). First matches present, short-valued, win — max 4.
_HERO_KEYS = (
    "Hitch Class", "Class", "Load Capacity", "Maximum Weight Capacity",
    "Max Gross Trailer Weight", "Weight Carrying Capacity", "Maximum Load Capacity",
    "Receiver Size", "Drive Size", "Power Source", "Tongue Weight",
    "Number of Pieces", "Type",
)


def _hero_band(aspects: Mapping[str, Any]) -> str:
    """Deterministic stat-card band for the buyer's key decision numbers."""
    norm = {}
    for k, v in (aspects or {}).items():
        val = ", ".join(str(x).strip() for x in v if str(x).strip()) if isinstance(v, (list, tuple)) else str(v).strip()
        if val:
            norm[str(k).strip().lower()] = (str(k).strip(), val)
    cards = []
    seen = set()
    for key in _HERO_KEYS:
        hit = norm.get(key.lower())
        if not hit or hit[0] in seen or len(hit[1]) > 24:
            continue
        seen.add(hit[0])
        label, value = hit
        cards.append(
            '<div style="flex:1 1 120px;min-width:120px;background:#fff;border:1px solid #e5e7eb;'
            'border-radius:8px;padding:14px;text-align:center;">'
            f'<div style="font-size:26px;font-weight:800;color:#14161a;line-height:1.1;">{html.escape(value)}</div>'
            f'<div style="margin-top:6px;font-size:11px;letter-spacing:1px;text-transform:uppercase;color:#6b7280;">{html.escape(label)}</div>'
            "</div>"
        )
        if len(cards) == 4:
            break
    if len(cards) < 2:
        return ""
    return ('<div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:18px;">'
            + "".join(cards) + "</div>")


# Curated core order — the ~10 specs a parts buyer actually scans. Rows are
# emitted in this order first, then any remaining specs, capped at _SPEC_MAX.
_SPEC_CORE_ORDER = (
    "Type", "Dimensions (L × W × H)", "Item Weight", "Material", "Main Material",
    "Finish", "Color", "Main Color",
    "Power Source", "Engine Displacement", "Cutting Capacity", "Blade Length",
    "Capacity", "Tank Capacity", "Load Capacity", "Weight Capacity", "Maximum Weight Capacity",
    "Maximum Load Capacity", "Number of Tiers", "Compatibility", "Compatible Model",
    "Hitch Class", "Class", "Fitment Type", "Placement on Vehicle",
    "Max Gross Trailer Weight", "Weight Carrying Capacity",
    "Receiver Size", "Drive Size",
    "Tongue Weight", "Number of Pieces", "Mounting", "Foldable",
    "Wheels Included", "Wheel Size (in.)", "Adjustable Height",
    "Indoor/Outdoor Use", "Indoor/Outdoor", "Primary Use", "Application",
    "Assembly Required", "Manufacturer Warranty", "Warranty", "MPN",
)
_SPEC_MAX = 10
_DIM_UNIT_RE = re.compile(r"[0-9.]+")
# Any of these prefixes + length/width/height is the SAME physical dimension the
# source may repeat under several aspect names (Item Length, Assembled Length
# (in.), Overall Width…). All fold into one row; all component rows are removed.
_DIM_COMPONENT_RE = re.compile(
    r"^(?:item|assembled|overall|product|package)?\s*(length|width|height|depth)\b", re.I
)


def _combine_dimensions(norm: Dict[str, str]) -> None:
    """Collapse every Length/Width/Height aspect variant into one L × W × H row."""
    axes: Dict[str, str] = {}
    to_remove = []
    for k in list(norm.keys()):
        m = _DIM_COMPONENT_RE.match(k.strip())
        if m:
            axis = m.group(1).lower()
            # Prefer the "Item Length/Width/Height" values — those are the ones the
            # required-measurement QC checks the description for — over Assembled /
            # Overall variants that can differ (14.0 vs 13.97).
            if axis not in axes or k.strip().lower().startswith("item"):
                axes[axis] = norm[k]
            to_remove.append(k)
    if not all(a in axes for a in ("length", "width", "height")):
        return
    nums = []
    unit = "in"
    for axis in ("length", "width", "height"):
        m = _DIM_UNIT_RE.search(axes[axis])
        if not m:
            return
        nums.append(m.group(0))
        tail = axes[axis][m.end():].strip()
        if tail:
            unit = tail
    for k in to_remove:
        norm.pop(k, None)
    norm["Dimensions (L × W × H)"] = f"{' × '.join(nums)} {unit}".strip()


def _spec_block(aspects: Mapping[str, Any], max_rows: int = _SPEC_MAX, *, compact: bool = False) -> str:
    """Deterministic HIGH-CONTRAST specifications table built from item specifics.

    The LLM cannot be trusted to keep dark text off dark fills, so the spec table
    — the part buyers actually scan — is rendered in code: dark header + white
    text, alternating white / #f6f7f9 rows, grey labels, bold dark values. Curated
    to the core specs (``max_rows``, default 10), with dimension rows folded into
    one. ``compact=True`` omits redundant per-cell font declarations so 8–10 rows
    plus full KEY FEATURES fit comfortably under eBay's 4000-char Inventory cap.
    """
    norm: Dict[str, str] = {}
    for key, value in (aspects or {}).items():
        k = str(key).strip()
        if not k or k.lower() in _SPEC_HIDDEN:
            continue
        if isinstance(value, (list, tuple)):
            val = ", ".join(str(v).strip() for v in value if str(v).strip())
        else:
            val = str(value).strip()
        if val:
            norm[k] = val

    if compact:
        for alias, canonical in (("Main Material", "Material"), ("Main Color", "Color")):
            if alias in norm:
                val = norm.pop(alias)
                norm.setdefault(canonical, val)
        for noisy in ("Package Weight (lbs.)", "Custom Bundle", "Department", "Age Group", "Product Line"):
            norm.pop(noisy, None)
        if "Item Weight" in norm:
            norm.pop("Product Weight (lbs.)", None)

    _combine_dimensions(norm)

    order = {name: i for i, name in enumerate(_SPEC_CORE_ORDER)}
    ordered_keys = sorted(norm, key=lambda k: (order.get(k, len(order)), k))
    rows = [(html.escape(k), html.escape(norm[k])) for k in ordered_keys[:max_rows]]
    if not rows:
        return ""
    body = ""
    if compact:
        for i, (k, v) in enumerate(rows):
            tr_attr = ' style="background:#f6f7f9"' if i % 2 else ""
            body += (
                f"<tr{tr_attr}>"
                f'<td style="border-bottom:1px solid #e5e7eb;color:#6b7280;width:42%">{k}</td>'
                f'<td style="border-bottom:1px solid #e5e7eb;color:#14161a"><b>{v}</b></td>'
                "</tr>"
            )
        return (
            '<div style="margin-top:20px">'
            '<h3 style="margin:0 0 10px;font-size:15px;font-weight:800;letter-spacing:1px;'
            'text-transform:uppercase;color:#ff5722;border-bottom:1px solid #e5e7eb;padding-bottom:6px">Specifications</h3>'
            '<table cellpadding="10" cellspacing="0" style="width:100%;border-collapse:collapse;font:14px Arial,sans-serif">'
            '<tr style="background:#1f2329">'
            '<th align="left" style="padding:10px;color:#fff;font-size:13px;letter-spacing:.5px">ATTRIBUTE</th>'
            '<th align="left" style="padding:10px;color:#fff;font-size:13px;letter-spacing:.5px">VALUE</th>'
            f"</tr>{body}</table></div>"
        )
    for i, (k, v) in enumerate(rows):
        bg = "#ffffff" if i % 2 == 0 else "#f6f7f9"
        body += (
            f'<tr style="background:{bg};">'
            f'<td style="padding:11px 14px;border-bottom:1px solid #e5e7eb;color:#6b7280;font-size:14px;width:42%;">{k}</td>'
            f'<td style="padding:11px 14px;border-bottom:1px solid #e5e7eb;color:#14161a;font-size:14px;font-weight:700;">{v}</td>'
            f"</tr>"
        )
    return (
        '<div style="margin-top:22px;">'
        '<h3 style="margin:0 0 12px;font-size:15px;font-weight:800;letter-spacing:1px;'
        'text-transform:uppercase;color:#ff5722;border-bottom:1px solid #e5e7eb;padding-bottom:6px;">Specifications</h3>'
        '<table style="width:100%;border-collapse:collapse;font-family:Arial,sans-serif;">'
        '<tr style="background:#1f2329;">'
        '<th style="text-align:left;padding:11px 14px;color:#ffffff;font-size:13px;text-transform:uppercase;letter-spacing:.5px;">Attribute</th>'
        '<th style="text-align:left;padding:11px 14px;color:#ffffff;font-size:13px;text-transform:uppercase;letter-spacing:.5px;">Value</th>'
        f"</tr>{body}</table></div>"
    )


def _footer_block(profile: Any) -> str:
    footer = str(getattr(profile, "footer_html", "") or "").strip()
    if footer:
        return footer
    l1 = str(getattr(profile, "description_footer_line1", "") or "")
    l2 = str(getattr(profile, "description_footer_line2", "") or "")
    return (
        '<div style="text-align:center;padding:20px;background:#1a1a1a;color:#ff5722;'
        'margin-top:20px;font-family:Arial,sans-serif;">'
        f'<p style="margin:0;font-size:13px;">{l1}</p>'
        f'<p style="margin:6px 0 0;font-size:11px;color:#ddd;">{l2}</p></div>'
    )


def _normalize_aspects(aspects: Any) -> Dict[str, list]:
    out: Dict[str, list] = {}
    for key, value in (aspects or {}).items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            vals = [str(v).strip() for v in value if str(v).strip()]
        else:
            vals = [str(value).strip()] if str(value).strip() else []
        if vals:
            out[str(key)] = vals
    return out


def finalize_auto_technical_listing(
    data: Mapping[str, Any],
    profile: Any,
    mode: str = AUTO_MODE_FITMENT,
    *,
    include_hero: bool = True,
    max_spec_rows: int = _SPEC_MAX,
) -> Dict[str, Any]:
    """Deterministic post-processing for an auto-parts / tool LLM result.

    - normalize aspect values to lists;
    - force the house brand for generic goods when the instance opts in
      (``force_house_brand``) — otherwise keep the source brand or "Unbranded";
    - append the instance footer once (idempotent via the footer marker);
    - clamp the title to eBay's 80-char limit.
    """
    result: Dict[str, Any] = dict(data or {})

    title = str(result.get("title") or "").strip()[:80]
    description = str(result.get("description") or "").strip()
    aspects = _normalize_aspects(result.get("aspects"))

    # Generic auto goods carry the STORE brand (AquaRides), so buyers search and
    # trust one house brand. force_house_brand=false (a future real-brand tool
    # sub-store) keeps whatever the source gave, or "Unbranded".
    if getattr(profile, "force_house_brand", False):
        aspects["Brand"] = [getattr(profile, "brand_name", "") or "Unbranded"]
    elif not aspects.get("Brand"):
        aspects["Brand"] = [getattr(profile, "default_brand", "Unbranded")]

    # Prepend the branded auto banner once (idempotent via the store banner
    # marker — brand_name.upper() contains it). Gives the auto template its own
    # complete chrome so nothing downstream wraps it in the furniture shell.
    banner = _banner_block(profile)
    # Idempotency keys on the brand name — that is what the banner actually
    # contains (quality_banner_marker can differ from brand_name). The hero stat
    # band goes in with the banner (both deterministic chrome).
    brand_l = str(getattr(profile, "brand_name", "") or "").lower()
    has_banner = bool(brand_l) and brand_l in html.unescape(description).lower()
    if description and banner and not has_banner:
        hero = _hero_band(aspects) if include_hero else ""
        head = f"{banner}\n{hero}" if hero else banner
        description = f"{head}\n{description}"

    # Inject the deterministic high-contrast spec table (once) before the footer,
    # so the buyer-critical specs are always legible regardless of the LLM.
    spec = _spec_block(aspects, max_rows=max_spec_rows)
    if description and spec and "<th" not in description:
        description = f"{description}\n{spec}"

    footer = _footer_block(profile)
    footer_marker = str(getattr(profile, "quality_footer_marker", "") or "").lower()
    desc_unescaped = html.unescape(description).lower()
    already = bool(footer_marker) and footer_marker in desc_unescaped
    if description and footer and not already:
        description = f"{description}\n{footer}"

    result["title"] = title
    result["description"] = description
    result["aspects"] = aspects
    result["mode"] = mode
    if not isinstance(result.get("features"), list):
        result["features"] = []
    return result


_FURNITURE_DECOR_MARKERS = (
    "overwhelming the room",
    "styling the space",
    "pairs easily with modern or classic",
    "clear visual impact",
    "modern or classic décor",
    "modern or classic decor",
)
_ASSEMBLY_RE = re.compile(r"assembly\s+(?:required|instructions)", re.IGNORECASE)


def looks_like_furniture_shell(description: str) -> bool:
    """True when HTML is the main-store furniture layout, even if recolored."""
    value = str(description or "")
    lowered = html.unescape(value).lower()
    if any(marker in lowered for marker in _FURNITURE_DECOR_MARKERS):
        return True
    return "border-left:4px solid" in value and "specifications" in lowered and "#1f2329" not in value


def looks_like_gold_template(description: str) -> bool:
    """True when HTML matches the W3611/AquaRides chrome, not the furniture shell."""
    value = str(description or "")
    lowered = html.unescape(value).lower()
    return (
        "aquarides" in lowered
        and "key features" in lowered
        and "specifications" in lowered
        and "#1f2329" in value
        and "attribute" in lowered
        and "ships from us warehouse" in lowered
        and not any(marker in lowered for marker in _FURNITURE_DECOR_MARKERS)
        and not _ASSEMBLY_RE.search(value)
    )


def looks_like_tool_gold_template(description: str, profile: Any = None) -> bool:
    """True when HTML matches Main's Aqua industrial tool gold template (not furniture shell)."""
    value = str(description or "")
    lowered = html.unescape(value).lower()
    brand = str(getattr(profile, "brand_name", "AquaVerve") or "AquaVerve").strip().lower()
    return (
        not looks_like_furniture_shell(value)
        and brand in lowered
        and "workshop" in lowered
        and "key features" in lowered
        and "package includes" in lowered
        and "specifications" in lowered
        and "#1f2329" in value
        and "#ff5722" in lowered
        and "attribute" in lowered
        and "ships from us warehouse" in lowered
        and "#d4af37" not in lowered
        and "#0d1b2a" not in lowered
        and "border-radius:8px;padding:14px" not in value
        and not _ASSEMBLY_RE.search(value)
    )


def _first_aspect_value(aspects: Mapping[str, Any], *names: str) -> str:
    lowered = {str(key).strip().lower(): key for key in (aspects or {})}
    for name in names:
        key = lowered.get(name.lower())
        if not key:
            continue
        value = aspects.get(key)
        if isinstance(value, (list, tuple)):
            text = ", ".join(str(item).strip() for item in value if str(item).strip())
        else:
            text = str(value or "").strip()
        if text:
            return text
    return ""


_BOM_LINE_RE = re.compile(r"(?m)^\s*(\d+)\s*pcs?\s+(.+?)\s*$", re.IGNORECASE)


def extract_source_bom_lines(source_description: str) -> list[str]:
    """Pull supplier BOM lines like ``1pc utility knife`` from GIGA HTML/text.

    Used for Source Spec + PACKAGE INCLUDES so multi-item kits are not truncated
    by the old ``source_plain[:220]`` snip or collapsed to ``1 x <Type>``.
    """
    raw = str(source_description or "")
    raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    raw = re.sub(r"</li>", "\n", raw, flags=re.IGNORECASE)
    raw = re.sub(r"<[^>]+>", " ", raw)
    raw = html.unescape(raw)
    lines: list[str] = []
    seen: set[str] = set()
    for match in _BOM_LINE_RE.finditer(raw):
        qty = match.group(1).strip()
        rest = match.group(2).strip().rstrip(" ,.;")
        if not rest:
            continue
        # A GIGA title like "4pcs Running Boards For 2024 2025 Toyota …" is
        # not a BOM line (S3). Keep only short component rows.
        if re.search(r"\b(?:for|fits?|compatible with)\b", rest, re.I) and re.search(
            r"\b(?:19|20)\d{2}\b", rest
        ):
            continue
        if len(rest) > 80:
            continue
        # Keep supplier wording; normalize only the qty token spacing.
        unit = "pc" if qty == "1" else "pcs"
        line = f"{qty}{unit} {rest}"
        key = line.casefold()
        if key in seen:
            continue
        seen.add(key)
        lines.append(line)
    return lines


def extract_source_mpn(source_description: str) -> str:
    """Return supplier MPN from GIGA copy when present (e.g. ``MPN: 49901095-23``)."""
    raw = html.unescape(re.sub(r"<[^>]+>", " ", str(source_description or "")))
    match = re.search(r"\bMPN\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9\-_/]{1,40})", raw, re.IGNORECASE)
    return (match.group(1).strip() if match else "")


_SNIPPET_MAX = 300
_SET_WORD_TAIL_RE = re.compile(r"\s*\b(?:set|kit)\b\s*$", re.IGNORECASE)
# Piece-count numbers followed by a unit are dimensions, not kit sizes.
_TITLE_COUNT_UNIT_AFTER_RE = re.compile(
    r"""\s*[-–—]?\s*(?:in(?:ch(?:es)?)?\b|cm\b|mm\b|lbs?\b|pounds?\b|kg\b|ft\b|feet\b|foot\b|v\b|volts?\b|"|'')""",
    re.IGNORECASE,
)
_TITLE_PIECE_COUNT_RE = re.compile(
    r"\b(\d{1,3})\s*-?\s*(?:piece|pcs?|packs?|pk)\b|\bset\s+of\s+(\d{1,3})\b",
    re.IGNORECASE,
)


def _count_is_dimension_bound(text: str, match: re.Match[str], group: int) -> bool:
    """True when the captured number is a size/voltage, not a piece count."""
    from src.utils.publish_aspect_completion import number_is_dimension_bound

    if number_is_dimension_bound(text, match, group):
        return True
    return bool(_TITLE_COUNT_UNIT_AFTER_RE.match(text[match.end(group):]))


def whole_sentence_snippet(source_plain: str, max_chars: int = _SNIPPET_MAX) -> str:
    """First whole sentence(s) of supplier prose, never cut mid-word.

    Replaces the old ``source_plain[:220]`` snip. Returns "" (omit Source Spec)
    when even the first sentence exceeds ``max_chars``.
    """
    text = re.sub(r"\s+", " ", str(source_plain or "")).strip()
    text = re.sub(r"^(?:key\s+features|features|description|product\s+description)\s*[:\-]?\s*", "", text, flags=re.I)
    sentences = re.findall(r"[^.!?]+[.!?]+(?=\s|$)", text)
    out = ""
    for sentence in sentences:
        candidate = (out + " " + sentence.strip()).strip()
        if len(candidate) > max_chars:
            break
        out = candidate
    return out


def _title_piece_count(title: str, aspects: Mapping[str, Any]) -> int | None:
    for key in ("Number of Pieces", "Number of Items in Set"):
        m = re.search(r"\d+", _first_aspect_value(aspects, key) or "")
        if m and int(m.group()) >= 2:
            return int(m.group())
    text = str(title or "")
    for match in _TITLE_PIECE_COUNT_RE.finditer(text):
        group = 1 if match.group(1) is not None else 2
        if _count_is_dimension_bound(text, match, group):
            continue
        value = int(match.group(group))
        if value >= 2:
            return value
    return None


def build_package_lines_without_bom(
    *, title: str, item_type: str, aspects: Mapping[str, Any], source_description: str = ""
) -> list[str] | None:
    """Box lines when GIGA has no ``Npc`` BOM. Never invents.

    - multi-piece (title / Number of Pieces): ``N x {Type minus Set/Kit}`` plus
      extra Included Components that the GIGA source also mentions.
    - plain single item: ``1 x {Type}``.
    - Set/Kit wording with no count anywhere: ``None`` (cannot expand honestly;
      QC will block instead of shipping a generic ``1 x ... Set``).
    """
    base_type = (item_type or "").split(",")[0].strip()
    base_type = re.sub(r"\s*,?\s*mixed set\s*$", "", base_type, flags=re.I).strip()
    count = _title_piece_count(title, aspects)
    source_low = html.unescape(re.sub(r"<[^>]+>", " ", source_description or "")).lower()
    has_set_word = bool(re.search(r"\b(set|kit)\b", f"{title} {base_type}", re.I))
    if count:
        unit = _SET_WORD_TAIL_RE.sub("", base_type).strip() or "Piece"
        lines = [f"{count} x {unit}"]
        comps = _first_aspect_value(aspects, "Included Components") or ""
        for comp in (c.strip() for c in comps.split(",")):
            if not comp or comp.lower() == base_type.lower() or _SET_WORD_TAIL_RE.search(comp):
                continue
            stem_u, stem_c = unit.lower().rstrip("s"), comp.lower().rstrip("s")
            if stem_u in stem_c or stem_c in stem_u:
                continue
            if comp.lower() in source_low:
                lines.append(f"1 x {comp}")
        return lines
    if has_set_word:
        return None
    return [f"1 x {base_type or 'Item'}"]


_VEHICLE_COPY_RE = re.compile(
    r"\b(?:vehicle\s+fit|verify\s+the\s+ebay\s+compatibility|compatibility\s+table|"
    r"placement\s+on\s+vehicle|fitment\s+type|factory-style\s+trims)\b",
    re.IGNORECASE,
)


_FEATURE_LABEL_RULES = (
    (re.compile(r"\b(?:capacit\w*|lbs?|pounds?|load|gallon|liter|ton)\b", re.I), "Capacity"),
    (re.compile(r"\b(?:inch|width|height|length|depth|dimension|stroke|mm)\b", re.I), "Dimensions"),
    (re.compile(r"\b(?:steel|aluminum|aluminium|alloy|forged|metal|frame|heavy[- ]duty)\b", re.I), "Construction"),
    (re.compile(r"\b(?:finish|powder|anodized|rust|corrosion|coated|coating)\b", re.I), "Finish"),
    (re.compile(r"\b(?:wall[- ]mount|ceiling|mount\w*|wheel|wheels|portable|handle|foldable|rolling)\b", re.I), "Mobility & Mount"),
    (re.compile(r"\b(?:safety|valve|closed[- ]loop|protection|lock\w*|grip|non[- ]slip|quiet|vibration)\b", re.I), "Operation & Safety"),
)


def _trim_sentence_detail(detail: str, max_chars: int = 160) -> str:
    """Keep complete sentences within ``max_chars`` when compacting."""
    text = re.sub(r"\s+", " ", str(detail or "")).strip()
    if len(text) <= max_chars:
        return text if text.endswith((".", "!", "?")) else text + "."
    sentences = re.findall(r"[^.!?]+[.!?]+(?=\s|$)", text)
    out = ""
    for sent in sentences:
        cand = (out + " " + sent.strip()).strip()
        if len(cand) > max_chars:
            break
        out = cand
    if out:
        return out
    cut = text[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or text[:max_chars]) + "."


def _parse_feature_pair(raw: Any, fallback_index: int, *, compact: bool = False) -> Optional[tuple[str, str]]:
    text = re.sub(r"<[^>]+>", " ", str(raw or ""))
    text = re.sub(r"\s+", " ", html.unescape(text)).strip().rstrip(".")
    if not text or len(text) < 10:
        return None
    low = text.lower()
    if any(marker in low for marker in _FURNITURE_DECOR_MARKERS) or _VEHICLE_COPY_RE.search(text):
        return None
    if ":" in text[:48]:
        raw_label, detail = text.split(":", 1)
        label = raw_label.strip(" -–—*")
        detail = detail.strip()
        if label and detail and 2 <= len(label) <= 36:
            lbl = label.title() if label.isupper() else label
            body = _trim_sentence_detail(detail) if compact else (detail + ".")
            return lbl, body
    inferred = ""
    for pattern, rule_label in _FEATURE_LABEL_RULES:
        if pattern.search(text):
            inferred = rule_label
            break
    fallback_labels = ("Highlight", "Performance", "Design", "Operation", "Utility")
    label = inferred or fallback_labels[fallback_index % len(fallback_labels)]
    body = _trim_sentence_detail(text) if compact else (text + ".")
    return label, body


def _auto_middle_html(
    *,
    title: str,
    source_description: str,
    aspects: Mapping[str, Any],
    mode: str,
    features_input: Optional[list[str]] = None,
    box_label: Optional[str] = None,
    suppress_fitment: bool = False,
    fallback_single_package: bool = False,
    max_snippet_chars: int = _SNIPPET_MAX,
    max_features: int = 6,
    compact: bool = False,
) -> str:
    """Source-grounded middle prose. Banner/table/footer come from finalize."""
    safe_title = html.escape((title or "").strip().rstrip("."))
    intro = (
        f'<p style="margin:0 0 12px">{safe_title}.</p>'
        if compact
        else (
            f'<p style="margin:0 0 14px;font-size:14px;color:#14161a;line-height:1.7;">'
            f"{safe_title}.</p>"
        )
    )
    features: list[tuple[str, str]] = []
    seen_labels: set[str] = set()
    for idx, raw_feat in enumerate(features_input or ()):
        parsed = _parse_feature_pair(raw_feat, idx, compact=compact)
        if not parsed:
            continue
        lbl_key = parsed[0].strip().lower()
        if lbl_key in seen_labels:
            fallback_cycle = ("Highlight", "Performance", "Design", "Operation", "Utility")
            alt_lbl = next((lbl for lbl in fallback_cycle if lbl.lower() not in seen_labels), "")
            if not alt_lbl:
                continue
            parsed = (alt_lbl, parsed[1])
            lbl_key = alt_lbl.lower()
        seen_labels.add(lbl_key)
        features.append(parsed)
        if len(features) >= max_features:
            break

    material = _first_aspect_value(aspects, "Material", "Main Material", "Frame Material")
    finish = _first_aspect_value(aspects, "Finish")
    fitment = "" if suppress_fitment else _first_aspect_value(aspects, "Fitment Type")
    placement = "" if suppress_fitment else _first_aspect_value(aspects, "Placement on Vehicle")
    power_src = _first_aspect_value(aspects, "Power Source")
    capacity = _first_aspect_value(aspects, "Load Capacity", "Weight Capacity", "Maximum Weight Capacity", "Tank Capacity", "Capacity")
    item_type = _first_aspect_value(aspects, "Type")

    if fitment and "vehicle fit" not in seen_labels:
        features.append(("Vehicle Fit", fitment))
    if placement and "placement" not in seen_labels:
        features.append(("Placement", placement))
    if material and "material" not in seen_labels and "construction" not in seen_labels and len(features) < 5:
        features.append(("Material", material))
    if finish and "finish" not in seen_labels and len(features) < 5:
        features.append(("Finish", finish))
    if power_src and "power source" not in seen_labels and len(features) < 5 and not power_src.lower().startswith("none") and power_src.lower() != "does not apply":
        features.append(("Power Source", power_src))
    if capacity and "capacity" not in seen_labels and "load capacity" not in seen_labels and len(features) < 5:
        features.append(("Capacity", capacity))
    if item_type and "type" not in seen_labels and len(features) < 4:
        features.append(("Type", item_type))

    bom_lines = extract_source_bom_lines(source_description)
    source_plain = html.unescape(source_description or "")
    source_plain = re.sub(r"<[^>]+>", " ", source_plain)
    source_plain = re.sub(r"\s+", " ", source_plain).strip()
    if bom_lines and len(features) < 5:
        # Full supplier BOM — never mid-word truncate multi-item kits.
        features.append(("Source Spec", "; ".join(bom_lines)))
    elif source_plain and max_snippet_chars > 0 and len(features) < 5 and "source spec" not in seen_labels:
        snippet = whole_sentence_snippet(source_plain, max_chars=max_snippet_chars)
        if snippet and not any(marker in snippet.lower() for marker in _FURNITURE_DECOR_MARKERS):
            features.append(("Source Spec", snippet))

    items = []
    for label, detail in features[:max_features]:
        if compact:
            items.append(f'<p style="margin:0 0 10px"><b>{html.escape(label)}:</b> {html.escape(detail)}</p>')
        else:
            items.append(
                '<p style="margin:0 0 12px 0;font-size:14px;color:#14161a;line-height:1.7;">'
                f"<strong>{html.escape(label)}:</strong> {html.escape(detail)}</p>"
            )
    resolved_box = box_label or ("WHAT'S IN THE BOX" if mode == AUTO_MODE_TOOL else "PACKAGE INCLUDES")
    if bom_lines:
        package_html = "<br/>".join(html.escape(line) for line in bom_lines)
    else:
        pkg_lines = build_package_lines_without_bom(
            title=title, item_type=item_type, aspects=aspects, source_description=source_description
        )
        if pkg_lines is None:
            if fallback_single_package:
                pkg_lines = [f"1 x {(item_type or 'Tool Unit').split(',')[0].strip()}"]
            else:
                raise ValueError(
                    "package includes cannot be expanded honestly (set/kit with no source count)"
                )
        package_html = "<br/>".join(html.escape(line) for line in pkg_lines)
    pkg_style = ' style="margin:0"' if compact else ' style="margin:0;font-size:14px;color:#14161a;line-height:1.7;"'
    return (
        "<div>"
        f"{intro}"
        '<div style="font-size:15px;font-weight:bold;color:#ff5722;text-transform:uppercase;'
        'letter-spacing:.5px;border-bottom:1px solid #e5e7eb;padding-bottom:6px;margin:0 0 12px 0;">'
        "KEY FEATURES</div>"
        f"{''.join(items)}"
        f'<div style="font-size:15px;font-weight:bold;color:#14161a;margin:16px 0 8px 0;">{html.escape(resolved_box)}</div>'
        f"<p{pkg_style}>{package_html}</p>"
        "</div>"
    )


def extract_description_feature_lines(
    description: str,
    fallback_features: Any = None,
    source_description: str = "",
) -> list[str]:
    """Recover clean English feature lines without furniture filler."""
    lines: list[str] = []
    seen: set[str] = set()

    def _add(line: str) -> None:
        cleaned_line = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(line or "")))).strip()
        if len(cleaned_line) < 10:
            return
        low = cleaned_line.lower()
        if any(mk in low for mk in _FURNITURE_DECOR_MARKERS) or _VEHICLE_COPY_RE.search(cleaned_line):
            return
        if low.startswith(("specifications", "dimensions", "assembly required", "package weight")):
            return
        key = re.sub(r"[^a-z0-9]+", "", low)[:48]
        if key and key not in seen:
            seen.add(key)
            lines.append(cleaned_line)

    if isinstance(fallback_features, list):
        for item in fallback_features:
            _add(str(item))
    if len(lines) >= 4:
        return lines[:5]

    for blob in (str(description or ""), str(source_description or "")):
        if not blob.strip():
            continue
        head_part = blob.split("PACKAGE INCLUDES", 1)[0] if "PACKAGE INCLUDES" in blob else blob
        for m in re.finditer(r"<p[^>]*>\s*<(?:strong|b)>([^<]+)</(?:strong|b)>\s*(.*?)</p>", head_part, re.I | re.S):
            lbl = html.unescape(m.group(1)).strip().rstrip(":")
            val = re.sub(r"<[^>]+>", " ", m.group(2))
            val = re.sub(r"\s+", " ", html.unescape(val)).strip()
            if lbl and val and lbl.lower() not in {"source spec", "package includes", "assembly required"}:
                _add(f"{lbl}: {val}")
        for m in re.finditer(r"<li[^>]*>(.*?)</li>", blob, re.I | re.S):
            _add(m.group(1))
        plain = html.unescape(re.sub(r"<[^>]+>", "\n", blob))
        for raw_line in plain.splitlines():
            line_s = re.sub(r"\s+", " ", raw_line).strip()
            if re.match(r"^[A-Z0-9][A-Z0-9 \-/&]{2,36}:\s+\S+", line_s):
                _add(line_s)
        if len(lines) >= 5:
            break
    return lines[:5]


def build_tool_gold_description(
    *,
    title: str,
    source_description: str = "",
    attributes: Optional[Mapping[str, Any]] = None,
    specs: Optional[Mapping[str, Any]] = None,
    aspects: Optional[Mapping[str, Any]] = None,
    profile: Any = None,
    features: Optional[list[str]] = None,
    max_html_chars: int = 3880,
) -> str:
    """Render Main-store tools in the AquaRides gold chrome cleanly under 4000 chars."""
    if profile is None:
        from src.utils.store_profile import get_store_profile

        profile = get_store_profile()
    eff_profile = resolve_effective_listing_profile(
        profile,
        title=title,
        description=source_description,
        attributes=attributes,
        specs=specs,
    )
    clean_aspects = _normalize_aspects(aspects)
    clean_aspects.pop("Assembly Required", None)
    clean_aspects.pop("Assembly Status", None)
    try:
        from src.utils.listing_quality_gate import _fill_measurement_aspects

        _fill_measurement_aspects(clean_aspects, {**(attributes or {}), **(specs or {})})
    except Exception:
        pass
    clean_aspects.pop("Assembly Required", None)
    clean_aspects.pop("Assembly Status", None)

    resolved_features = extract_description_feature_lines(
        source_description or "",
        fallback_features=features,
        source_description=source_description or "",
    )
    budget = max_html_chars
    banner = _banner_block(eff_profile)
    footer = _footer_block(eff_profile)
    rendered = ""
    for row_cap, snip_cap, feat_cap in (
        (10, 180, 5),
        (9, 140, 5),
        (8, 0, 5),
        (7, 0, 5),
        (7, 0, 4),
        (6, 0, 4),
        (5, 0, 3),
    ):
        middle = _auto_middle_html(
            title=title,
            source_description=source_description,
            aspects=clean_aspects,
            mode=AUTO_MODE_TOOL,
            features_input=resolved_features,
            box_label="PACKAGE INCLUDES",
            suppress_fitment=True,
            fallback_single_package=True,
            max_snippet_chars=snip_cap,
            max_features=feat_cap,
            compact=True,
        )
        spec_html = _spec_block(clean_aspects, max_rows=row_cap, compact=True)
        rendered = (
            '<div style="font:14px/1.65 Arial,sans-serif;color:#14161a">'
            f"{banner}"
            '<div style="padding:14px 0">'
            f"{middle}{spec_html}"
            "</div>"
            f"{footer}"
            "</div>"
        )
        if len(rendered) <= budget:
            break
    return rendered


def build_auto_gold_description(
    *,
    title: str,
    source_description: str = "",
    attributes: Optional[Mapping[str, Any]] = None,
    specs: Optional[Mapping[str, Any]] = None,
    aspects: Optional[Mapping[str, Any]] = None,
    profile: Any = None,
    mode: Optional[str] = None,
    compatibility: Any = None,
) -> str:
    """Deterministic W3611/AquaRides description. Shared by generate, QC, and align."""
    if profile is None:
        from src.utils.store_profile import get_store_profile

        profile = get_store_profile()
    resolved_mode = mode or detect_auto_mode(title, source_description, aspects, compatibility)
    clean_aspects = dict(aspects or {})
    clean_aspects.pop("Assembly Required", None)
    clean_aspects.pop("Assembly Status", None)
    try:
        from src.utils.listing_quality_gate import _fill_measurement_aspects

        _fill_measurement_aspects(clean_aspects, {**(attributes or {}), **(specs or {})})
    except Exception:
        pass
    middle = _auto_middle_html(
        title=title,
        source_description=source_description,
        aspects=clean_aspects,
        mode=resolved_mode,
    )
    finalized = finalize_auto_technical_listing(
        {"title": title, "description": middle, "aspects": clean_aspects},
        profile,
        resolved_mode,
    )
    return str(finalized.get("description") or "")
