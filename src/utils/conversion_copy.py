"""Conversion-oriented English listing copy helpers.

Builds persuasive KEY FEATURES bullets that are still product-grounded
(title / attributes / specs / source description), not keyword soup and not
unsupported safety claims.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from src.utils.publish_validation import first_aspect_text

_TOKEN_SPLIT = re.compile(r"[,;/|+]+|\s{2,}")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text or "")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip(" -•,;|")


def _is_keyword_soup(text: str) -> bool:
    """True for space-joined tags like 'armrest easy to assemble king size storage'."""
    t = _clean(text)
    if not t:
        return True
    words = _words(t)
    if len(words) < 4:
        return False
    # No sentence punctuation and many short tokens → soup
    if re.search(r"[.!?]", t):
        return False
    if len(words) >= 5 and " " in t and not re.search(r"\b(with|for|that|which|your|the|and)\b", t, re.I):
        # "easy to assemble" has "to" — still soup if all lowercase tags
        avg = sum(len(w) for w in words) / max(len(words), 1)
        if avg < 7 and not t[:1].isupper():
            return True
    # Single bullet that is just 4+ bare feature nouns
    if len(words) >= 6 and t.count(" ") >= 5 and not re.search(r"[,:;—–-]", t):
        return True
    return False


def _product_label(title: str, aspects: Mapping[str, Any] | None = None) -> str:
    type_val = first_aspect_text(dict(aspects or {}), "Type") or ""
    if type_val:
        return type_val
    t = title or "piece"
    # First noun-ish chunk
    m = re.search(
        r"\b("
        r"ottoman|bench|sofa|couch|chair|recliner|table|nightstand|cabinet|"
        r"vanity|mirror|vase|stroller|wagon|bookcase|shelf|dresser|bed|"
        r"sectional|loveseat|stool|desk|stand|rack|cart"
        r")s?\b",
        t,
        re.I,
    )
    if m:
        return m.group(1).lower()
    return "piece"


def _aspect_or_attr(aspects: Mapping, attrs: Mapping, specs: Mapping, *keys: str) -> str:
    for key in keys:
        for bag in (aspects, attrs, specs):
            if not bag:
                continue
            if key in bag:
                val = bag[key]
                if isinstance(val, list):
                    val = val[0] if val else ""
                val = _clean(str(val))
                if val:
                    return val
            # case-insensitive key match
            for k, v in bag.items():
                if str(k).lower() == key.lower():
                    if isinstance(v, list):
                        v = v[0] if v else ""
                    v = _clean(str(v))
                    if v:
                        return v
    return ""


_UPHOLSTERY_TOKEN_PATTERN = r"upholster|chenille|fabric|velvet|corduroy|microsuede|linen"

# Products whose fabric is genuinely upholstery (seating, beds, headboards).
_UPHOLSTERED_FURNITURE_RE = re.compile(
    r"\b(?:sofa|couch|loveseat|sectional|futon|chaise|recliner|armchair|chair|ottoman|pouf|"
    r"bench|stool|settee|daybed|bed|headboard|upholster\w*|seat(?:ing)?|cushion\w*)s?\b",
    re.IGNORECASE,
)


def _is_upholstered_furniture(title: str, label: str) -> bool:
    return bool(_UPHOLSTERED_FURNITURE_RE.search(f"{title or ''} {label or ''}"))


# Seating the "sit" / "seating" sentences may describe ("armchair" has no word
# boundary before "chair", so the chair alternative is unanchored).
_SEATING_RE = re.compile(
    r"\b(?:sofa|couch|loveseat|sectional|futon|chaise|recliner|ottoman|pouf|bench|stool|settee|"
    r"daybed|rocker|glider|swing)s?\b|chairs?\b",
    re.IGNORECASE,
)
_BED_FOOT_RE = re.compile(r"\b(?:bench|ottoman|trunk|blanket\s+(?:chest|box))(?:es|s)?\b", re.IGNORECASE)
_SLEEPER_RE = re.compile(r"\b(?:sofa|couch|futon|sleeper|daybed|loveseat)s?\b", re.IGNORECASE)


# Wood claims need the product's material (or, when the material is unknown,
# its title) to be wood. A "wood grain" / "wood-look" tag on a magnesium-oxide
# or fiberglass planter is a finish, not the construction (2026-12-08: N770
# planters got "Quality wood-based construction").
_WOOD_MATERIAL_RE = re.compile(
    r"\b(?:wood\w*|mdf|particle\s*board|plywood|oak|walnut|pine|acacia|teak|bamboo|birch|"
    r"maple|cedar|fir|eucalyptus|mango|rubber\s*wood|engineered\s*wood|solid\s*wood)\b",
    re.IGNORECASE,
)
_NOT_WOOD_FINISH_RE = re.compile(r"wood[\s-]*(?:grain|look|effect|like|pattern|texture|tone|color|finish)|faux\s*wood", re.IGNORECASE)
# Furniture that actually stores things. "save storage space" on a lawn tool is
# not storage (2026-12-08: W465P475534 3-in-1 trimmer).
_STORAGE_PRODUCT_RE = re.compile(
    r"\b(?:cabinet|dresser|nightstand|night\s*stand|chest|drawer|shel(?:f|ves|ving)|bookcase|bookshelf|"
    r"desk|table|console|sideboard|buffet|credenza|hutch|wardrobe|armoire|locker|organizer|rack|cart|"
    r"ottoman|bench|tv\s*stand|media\s*stand|vanity|pantry|island|trunk|cubby|cubbies|storage)s?\b",
    re.IGNORECASE,
)


def _is_wood_product(material: str, title: str, label: str) -> bool:
    if _clean(material):
        text = _NOT_WOOD_FINISH_RE.sub(" ", material)
        return bool(_WOOD_MATERIAL_RE.search(text))
    text = _NOT_WOOD_FINISH_RE.sub(" ", f"{title or ''} {label or ''}")
    return bool(_WOOD_MATERIAL_RE.search(text))


def _assembly_value(text: str) -> str:
    t = _clean(text).lower()
    if t.startswith("no"):
        return "no"
    if t.startswith("yes"):
        return "yes"
    return ""


def _expand_token(token: str, *, label: str, title: str, assembly: str = "", material: str = "") -> str | None:
    t = _clean(token).lower()
    if not t or len(t) < 3:
        return None
    # Skip pure numbers / colors alone
    if re.fullmatch(r"[\d.\s\"'inxcm]+", t):
        return None

    rules = [
        # No-assembly wording must be tested before the bare "assembly" rule,
        # otherwise "no assembly" produced the assembly-required sentence.
        (r"no\s*assembly|zero\s*assembly|without\s+(?:any\s+)?assembly|assembly[\s-]*free|"
         r"fully\s*assembled|ready\s*to\s*use",
         f"Arrives ready to enjoy with little to no assembly so you can place and use this {label} the same day."),
        (r"easy\s*to\s*assemble|easy\s*assembly|assembly",
         f"Assembly is straightforward, so most homes can set up this {label} quickly."),
        (r"storage|drawer|compartment|cubby",
         f"Thoughtful storage keeps everyday essentials organized so the top surface stays clean and usable."),
        (_UPHOLSTERY_TOKEN_PATTERN,
         f"Soft, inviting upholstery adds texture and comfort that elevates bedroom or living-room style."),
        # 2026-12-09: removed the "metal|steel|sturdy|durable|solid" rule. It
        # turned a bare material tag into "A sturdy build is designed for
        # everyday use so the X feels stable and long-lasting" - a durability
        # claim no source states, on 17 of 27 rebuilt descriptions.
        (r"wood|mdf|particle|oak|walnut|pine",
         f"Wood construction gives this {label} a clean, finished look."),
        (r"multi[\s-]*purpose|versatile|multi[\s-]*function",
         f"A versatile design works as seating, an accent piece, or extra surface space wherever you need it."),
        (r"king\s*size|end\s*of\s*bed|bedroom",
         f"Sized to sit beautifully at the foot of a bed or along a wall, adding polish to the bedroom layout."),
        (r"armrest",
         f"Supportive armrest styling improves comfort when you sit to put on shoes or take a quick break."),
        (r"gold\s*leg|metal\s*leg|wood\s*leg|tapered",
         f"Finished legs complete the silhouette and lift the {label} for a lighter, more refined profile."),
        (r"cushion|padded|plush|foam",
         f"Padded comfort makes this {label} a place you actually want to sit—not just a showpiece."),
        (r"fold|convert|sleeper",
         f"Flexible design adapts to daily lounging and overnight guests without needing a second piece of furniture."),
        (r"recline|rocker|swivel",
         f"Smooth motion features help you settle in and relax after a long day."),
        # "power" alone matched "Battery Powered", "Gasoline-powered" and
        # "Power Cord" on tools, which then claimed a USB/outlet feature.
        (r"usb|charging\s*(?:station|port|outlet)|built[\s-]*in\s*charg|power\s*outlet|\boutlets?\b",
         f"Built-in power access keeps phones and devices charged right where you sit or work."),
        (r"glass|tempered",
         f"Glass elements create a bright, open look while showcasing décor inside or reflecting light in the room."),
        (r"mirror",
         f"A clear, reflective surface helps the room feel larger and makes outfit checks effortless."),
        (r"adjust",
         f"Adjustable elements let you fine-tune the setup for your space and routine."),
        (r"anti[\s-]*tip|safety",
         f"Safety-minded design details help keep the piece secure in busy homes."),
        (r"soft[\s-]*close|damp",
         f"Soft-close motion reduces slamming noise and keeps drawers or doors feeling premium day after day."),
        (r"rattan|woven",
         f"Woven texture brings warm, natural character to this {label}."),
        (r"waterproof|water\s*resist|scratch|stain",
         f"Practical surface performance stands up better to daily life so the piece stays looking newer longer."),
    ]
    product = f"{title or ''} {label or ''}"
    is_seating = bool(_SEATING_RE.search(product))
    assembly = _assembly_value(assembly)
    for pat, sentence in rules:
        if re.search(pat, t, re.I):
            if pat == _UPHOLSTERY_TOKEN_PATTERN and not _is_upholstered_furniture(title, label):
                # "fabric" on an umbrella canopy or a flag is not upholstery.
                continue
            # Each sentence below describes a specific kind of product or an
            # assembly state; a supplier tag alone ("multi-purpose", "king size",
            # "assembly") is not enough. 2026-12-08: these landed on luggage,
            # grills, rakes and no-assembly planters.
            if sentence.startswith("Arrives ready to enjoy") and assembly == "yes":
                return None
            if sentence.startswith("Assembly is straightforward") and assembly == "no":
                return None
            if sentence.startswith(("A versatile design works as seating", "Supportive armrest",
                                    "Smooth motion features")) and not is_seating:
                return None
            if sentence.startswith("Wood construction gives") and not _is_wood_product(material, title, label):
                return None
            if sentence.startswith("Thoughtful storage keeps") and not _STORAGE_PRODUCT_RE.search(product):
                return None
            if sentence.startswith("Padded comfort makes") and not is_seating:
                return None
            if sentence.startswith("Sized to sit beautifully at the foot of a bed") and not _BED_FOOT_RE.search(product):
                return None
            if sentence.startswith("Flexible design adapts to daily lounging") and not _SLEEPER_RE.search(product):
                return None
            return sentence
    # Generic benefit from a readable phrase
    if len(_words(token)) >= 3 and not _is_keyword_soup(token):
        phrase = _clean(token)
        if phrase[0].islower():
            phrase = phrase[0].upper() + phrase[1:]
        if not phrase.endswith("."):
            phrase += "."
        return phrase
    # Short bare tags ("armrest", "red+black", "welding reel") used to become
    # "Designed with <tag> in mind to improve everyday comfort and usability." -
    # filler that says nothing and read badly on tools. Drop them instead.
    return None


def _plain_fact_bullets(aspects: Mapping, attrs: Mapping, specs: Mapping) -> list[str]:
    """Short factual lines (no marketing wrapper) from aspects / supplier data."""
    facts: list[str] = []

    def _real(value: str) -> str:
        v = _clean(value)
        return "" if re.fullmatch(r"(?i)n/?a|none|unknown|does not apply|not (?:specified|applicable).*", v) else v

    material = _real(_aspect_or_attr(aspects, attrs, specs, "Material", "Main Material", "Upholstery Fabric", "Fabric Type"))
    if material:
        facts.append(f"Material: {material}.")
    color = _real(_aspect_or_attr(aspects, attrs, specs, "Color", "Main Color", "Finish"))
    if color:
        facts.append(f"Color: {color}.")
    dims = []
    for key in ("Item Length", "Item Width", "Item Height"):
        m = re.search(r"\d+(?:\.\d+)?", _aspect_or_attr(aspects, attrs, specs, key))
        dims.append(m.group(0) if m else "")
    if all(dims):
        facts.append(f"Overall size: about {dims[0]} x {dims[1]} x {dims[2]} in (L x W x H).")
    return facts


def build_conversion_feature_bullets(
    *,
    title: str = "",
    source_description: str = "",
    attributes: Mapping[str, Any] | None = None,
    specs: Mapping[str, Any] | None = None,
    aspects: Mapping[str, Any] | None = None,
    characteristics: list[str] | None = None,
    limit: int = 6,
) -> list[str]:
    """Return up to ``limit`` product-grounded English feature bullets.

    May return fewer than four, or none, when the source has nothing to say;
    callers must not pad the list with generic copy.
    """
    from scripts.audit_fix_active_listings import extract_source_feature_bullets, strip_html_text

    attrs = dict(attributes or {})
    specs = dict(specs or {})
    aspects = dict(aspects or {})
    label = _product_label(title, aspects)
    assembly = _aspect_or_attr(aspects, attrs, specs, "Assembly Required")
    material = _aspect_or_attr(aspects, attrs, specs, "Material", "Main Material", "Frame Material")
    bullets: list[str] = []
    seen: set[str] = set()

    def _add(sentence: str | None) -> None:
        s = _clean(sentence or "")
        if not s or _is_keyword_soup(s):
            return
        words = _words(s)
        if len(words) < 6:
            return
        key = s.casefold()
        if key in seen:
            return
        # Near-duplicate guard
        if any(key in e or e in key for e in seen if len(e) > 20):
            return
        seen.add(key)
        if not s.endswith((".", "!", "?")):
            s += "."
        bullets.append(s)

    # 1) Real English sentences from source (best)
    for b in extract_source_feature_bullets(source_description or "", limit=limit):
        if not _is_keyword_soup(b):
            _add(b)

    # 2) Expand characteristics / feature tokens
    raw_tokens: list[str] = []
    for c in characteristics or []:
        c = _clean(str(c))
        if not c:
            continue
        if _is_keyword_soup(c) or (" " in c and len(_words(c)) >= 5 and not re.search(r"[.!?]", c)):
            raw_tokens.extend([p for p in re.split(r"[|,;/]+|\s{2,}", c) if p.strip()])
            # also split simple space soup into chunks of known phrases is hard; expand whole
            raw_tokens.append(c)
        else:
            raw_tokens.append(c)
    for tok in raw_tokens:
        if len(bullets) >= limit:
            break
        _add(_expand_token(tok, label=label, title=title or "", assembly=assembly, material=material))

    # 3) Grounded product facts. The old code wrapped material / length / color
    # / assembly in marketing sentences ("brings a polished look that pairs
    # easily with modern or classic décor", "sized to make a clear visual
    # impact without overwhelming the room", "minimal assembly keeps setup
    # stress-free", ...) and padded to four bullets with generic fallbacks
    # ("photograph well", "reduce daily friction", a hard-coded AquaVerve
    # line). Those read identically on every product, landed on outdoor
    # chairs and tools, and claimed things the source never said. Facts are
    # now stated plainly, and only to top up a list the source left short.
    weight_cap = _aspect_or_attr(
        aspects, attrs, specs, "Weight Capacity", "Maximum Weight Capacity", "Load Capacity"
    )
    if weight_cap and len(bullets) < limit:
        _add(f"Rated for a weight capacity of {_clean(weight_cap)}.")

    if len(bullets) < 3:
        for fact in _plain_fact_bullets(aspects, attrs, specs):
            if len(bullets) >= limit:
                break
            if fact.casefold() not in seen:
                seen.add(fact.casefold())
                bullets.append(fact)

    return bullets[:limit]


def is_thin_key_features_description(description: str) -> bool:
    """Detect store-template pages with keyword-soup KEY FEATURES."""
    desc = description or ""
    if "key features" not in desc.lower():
        return False
    items = re.findall(r"<li\b[^>]*>(.*?)</li>", desc, flags=re.I | re.S)
    if not items:
        return True
    plain_items = [_clean(re.sub(r"<[^>]+>", " ", it)) for it in items]
    plain_items = [p for p in plain_items if p]
    if not plain_items:
        return True
    # Only keyword-soup / tag piles count as thin — short real sentences are fine.
    if len(plain_items) == 1 and _is_keyword_soup(plain_items[0]):
        return True
    soup_count = sum(1 for p in plain_items if _is_keyword_soup(p))
    return soup_count >= max(1, (len(plain_items) + 1) // 2)
