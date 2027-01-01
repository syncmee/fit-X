"""Food catalogue matching used by the coach prompt and meal logging.

The catalogue is held in a startup-built inverted index (rebuilt only when
the Food table changes) instead of a substring scan: message tokens are
matched with word boundaries, scored BM25-style over IDF weights, plural
forms are stripped, and typos are caught with rapidfuzz. The old 300 s TTL
reload and the bidirectional substring matching in resolve_food are gone —
"eggplant" can no longer match "egg" and "roti" no longer hits inside
"roti filler". Matching stays isolated here so the future PostgreSQL/RAG
implementation is a replacement of this module, not another dashboard
concern.
"""
from __future__ import annotations

import json
import math
import re

from rapidfuzz import fuzz, process
from flask import current_app
from sqlalchemy import func, select

from .extensions import db
from .models import Food

# ============================================================
# Tokenization: word boundaries + plural stripping
# ============================================================

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# Filler words that must never anchor a food match ("dosa with sambar").
_STOPWORDS = {
    "a", "an", "the", "of", "with", "and", "for", "had", "have", "has", "ate",
    "eat", "eaten", "some", "my", "in", "on", "at", "to", "today", "now",
    "just", "was", "were", "is", "are", "i", "we", "you", "it", "this", "that",
    "cup", "cups", "glass", "glasses", "bowl", "bowls", "plate", "plates",
    "kcal", "calories", "grams", "gram", "two", "three", "four", "five",
    "one", "half", "small", "large", "medium", "big", "little", "piece",
    "pieces", "scoop", "scoops", "tbsp", "tsp", "bottle", "can", "pack",
    "packs", "tin", "packet", "packets",
    # unit words/letters from quantities ("100 g paneer", "1 katori dal")
    "g", "kg", "kgs", "ml", "l", "katori", "katoris", "glass", "glasses",
    "litre", "litres", "liter", "liters", "tablespoon", "teaspoon",
}


# "chicken 65" / "paneer 65" are dish names; without this the 65 reads as a
# quantity and gets stripped, leaving a bare "chicken".
_DISH_65_RE = re.compile(r"\b(chicken|paneer|gobi|gobhi|mushroom|fish|prawn|baby corn)\s*65\b")


# "fried" is filler for matching ("fried egg" is just egg), but "fried chicken"
# is a different food from plain chicken, so it is rewritten to "chicken fry".
_FRIED_MEAT_RE = re.compile(r"\bfried\s+(chicken|fish|mutton|prawn)\b")


def _raw_tokens(text: str) -> list[str]:
    lowered = _DISH_65_RE.sub(lambda m: m.group(1) + " sixtyfive", text.lower())
    lowered = _FRIED_MEAT_RE.sub(lambda m: m.group(1) + " fry", lowered)
    return _TOKEN_RE.findall(lowered)


def _singular(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        # "chapaties" -> "chapati" (Indian plurals beat English -y here)
        return token[:-3] + "i"
    if len(token) > 3 and token.endswith("es") and token[:-2].endswith(("s", "x", "z", "ch", "sh")):
        return token[:-2]
    if len(token) > 3 and token.endswith("s"):
        return token[:-1]
    return token


def _phrase(text: str) -> str:
    """Normalized phrase: lowercase words, plurals stripped."""
    return " ".join(_singular(t) for t in _raw_tokens(text))


def _content_tokens(text: str) -> list[str]:
    """Singularized tokens minus stopwords and bare numbers — the matchable
    part of a text (quantities belong to the meal parser, not the matcher)."""
    return [
        _singular(t)
        for t in _raw_tokens(text)
        if t not in _STOPWORDS and t not in _EXTRA_FILLER and not t.isdigit()
    ]


# Words that split a message into separate food mentions. Digits split too
# ("100 g rice 100 g chicken keema" is two foods).
_SEGMENT_WORDS = {"and", "with", "aur", "plus", "then", "n"}
_SEGMENT_SPLIT_RE = re.compile(r"[,;+&/\n|]")

# Main ingredient words. A main ingredient right before a matched food word
# ("chicken keema") must be part of the matched entry, otherwise the match is
# a different dish ("Keema pancake") and must not be used.
_MAIN_INGREDIENTS = {
    "chicken", "mutton", "lamb", "beef", "pork", "fish", "egg", "paneer",
    "prawn", "shrimp", "tofu", "turkey", "crab",
}
# Words that turn a food into a different product ("chicken nuggets" is not
# "Chicken Breast"). Checked on both sides of the matched span.
_DISH_FORMS = {
    "nugget", "sausage", "roll", "wrap", "lollipop", "shawarma", "kebab",
    "kabab", "tikka", "burger", "sandwich", "pizza", "momo", "soup",
    "biryani", "biriyani", "pulao", "cutlet", "patty", "pakora", "pakoda",
    "wing", "strip", "steak", "popcorn", "sixtyfive", "keema", "kheema",
    "manchurian", "chowmein", "noodle", "lasagne", "pie", "samosa", "kofta",
    "korma",
}
# Entry side: a catalogue key carrying one of these words must not answer a
# query that never said it ("fish" is not "Fish fry", "chicken" is not
# "Chicken curry"). Wider than _DISH_FORMS because it only ever removes
# candidates for bare-ingredient queries.
_FRYABLE_MEATS = {"chicken", "fish", "mutton", "prawn"}
_ENTRY_FORMS = _DISH_FORMS | {"fry", "curry", "salad"}


def _segmented_content_tokens(text: str) -> tuple[list[str], list[int]]:
    """Same tokens as _content_tokens plus a segment id per token.

    Segments separate different food mentions: commas, "and", "with", and
    quantities. The match guard only looks at neighbours inside one segment,
    so "2 eggs and chicken curry" never lets "chicken" disqualify "egg".
    """
    tokens: list[str] = []
    segs: list[int] = []
    seg = 0
    parts = _SEGMENT_SPLIT_RE.split(text.lower())
    for part_idx, part in enumerate(parts):
        if part_idx:
            seg += 1
        for raw in _raw_tokens(part):
            if raw in _SEGMENT_WORDS or raw[0].isdigit():
                seg += 1
            if raw in _STOPWORDS or raw in _EXTRA_FILLER or raw.isdigit():
                continue
            tokens.append(_singular(raw))
            segs.append(seg)
    return tokens, segs


def _span_conflicts(tokens: list[str], segs: list[int], start: int, end: int,
                    entry_tokens: set[str], key_tokens: list[str],
                    corrections: dict[str, str]) -> bool:
    """True when the words next to a matched span contradict the matched entry.

    "chicken keema" matched to Keema pancake: the preceding "chicken" is a
    main ingredient the entry lacks. "chicken nuggets" matched to Chicken
    Breast: the following "nuggets" is a dish form the entry lacks.
    """
    seg = segs[start]
    span_tokens = set(tokens[start:end])
    seg_tokens = {t for t, g in zip(tokens, segs) if g == seg}
    corrected_seg = seg_tokens | {corrections.get(t, t) for t in seg_tokens}
    # Entry side: the matched key names a product form the user never said.
    for key_token in key_tokens:
        if key_token in _ENTRY_FORMS and key_token not in corrected_seg:
            return True

    def present(token: str) -> bool:
        return token in entry_tokens or corrections.get(token) in entry_tokens

    def is_form(corrected: str) -> bool:
        # "chicken fry" / "fish fry" are products of their own; "bhindi fry"
        # is just a cooking style for a vegetable.
        return corrected in _DISH_FORMS or (
            corrected == "fry" and bool(seg_tokens & _FRYABLE_MEATS))

    # A window that names a main ingredient or dish form the entry lacks is a
    # partial match of a different food ("chicken keema" vs "Keema pancake").
    for token in span_tokens:
        corrected = corrections.get(token, token)
        if (corrected in _MAIN_INGREDIENTS or is_form(corrected)) and not present(token):
            return True

    # Only the word directly before the span: with no separator in "paneer
    # paratha chicken keema" a wider look-back would let the previous food's
    # ingredient disqualify the next food.
    for pos in range(max(start - 1, 0), start):
        token = tokens[pos]
        if segs[pos] != seg or token in span_tokens:
            continue
        corrected = corrections.get(token, token)
        if (corrected in _MAIN_INGREDIENTS or is_form(corrected)) and not present(token):
            return True
    if end < len(tokens) and segs[end] == seg:
        token = tokens[end]
        corrected = corrections.get(token, token)
        if token not in span_tokens and not present(token) and is_form(corrected):
            return True
    return False


# ============================================================
# Index: built once, rebuilt only when the Food table changes
# ============================================================

_INDEX: dict = {"app": None, "signature": None, "index": None}

# BM25-lite knobs
_FUZZY_MIN_RATIO = 82
_FUZZY_MIN_TOKEN_LEN = 4
_FUZZY_WEIGHT = 0.75
_MAX_WINDOW = 4
# Minimum score for a window/entry pair to count as a match.
_MATCH_THRESHOLD = 2.5


def invalidate_food_index() -> None:
    """Drop the cached index (call after any Food row create/update/delete)."""
    _INDEX["app"] = None
    _INDEX["signature"] = None
    _INDEX["index"] = None


# Keep both checks in one statement, but let SQLite use its fast COUNT(*)
# and primary-key MAX lookups instead of scanning every row on every match.
_FOOD_SIGNATURE = select(
    select(func.count()).select_from(Food).scalar_subquery(),
    select(func.max(Food.id)).scalar_subquery(),
)


def _table_signature() -> tuple:
    return db.session.execute(_FOOD_SIGNATURE).one()


def _entry_from_food(food: Food) -> dict:
    try:
        unit_grams = json.loads(food.unit_grams or "{}")
    except json.JSONDecodeError:
        unit_grams = {}
    return {
        "name": food.name,
        "serving": food.serving,
        "calories": food.calories,
        "protein_g": food.protein,
        "carbs_g": food.carbs,
        "fats_g": food.fats,
        "unit_grams": unit_grams,
    }


def _catalogue_keys(name: str, aliases: list[str]) -> set[str]:
    """Indexable keys for a catalogue entry: the name, its aliases, plus the
    derived alternates the old matcher relied on — comma heads ("Dal, cooked"
    -> "Dal"), slash splits ("Chapati/Roti") and bracket contents
    ("Hot tea (Garam Chai)" -> "Garam Chai")."""
    keys = {name}
    keys.update(a for a in aliases if isinstance(a, str) and a.strip())
    head = re.split(r"[,(]", name)[0].strip()
    if len(head) >= 3:
        keys.add(head)
    for side in re.split(r"[/()]", name):
        side = side.strip()
        if len(side) >= 3:
            keys.add(side)
    return keys


# Catalogue rows that import oil and raw-ingredient totals as if they were a
# cooked portion ("Chilli paneer" 778 kcal / 100 g, "Potato samosa" 577) are
# worse than no row: the match looks confident and logs 2-3x the real
# calories. Per-100 g rows above this are kept out of the matcher unless the
# food is genuinely dense (nuts, sweets, fats, biscuits); the coach LLM then
# estimates them instead.
_IMPLAUSIBLE_KCAL_PER_100G = 450
_DENSE_FOOD_RE = re.compile(
    r"ladoo|laddu|burfi|barfi|cookie|biscuit|chikki|pastry|icing|cake|brownie|"
    r"\bnuts?\b|almond|cashew|walnut|pista|peanut|hazelnut|seed|\boil\b|ghee|butter|"
    r"cream|cheese|mayonnaise|chocolate|chips|namkeen|mixture|chivda|murukku|"
    r"mathri|\bsev\b|bhujia|papad|khoya|halwa|granola|\bbar\b|powder|dry fruit|"
    r"coconut|\btil\b|sesame|jaggery|sugar|honey|pickle|aachar|khajur|date|"
    r"raisin|fig|dessicated|cutlet mix|shortbread|toffee|candy|fudge|jam|"
    r"patisa|papdi|malai|jalebi|rasgulla|mithai",
    re.I,
)


def is_implausible_food(name: str, serving: str | None, calories: float) -> bool:
    """True for a per-100 g catalogue row whose calories cannot be a cooked,
    ready-to-eat portion of that food."""
    if calories <= _IMPLAUSIBLE_KCAL_PER_100G:
        return False
    if _serving_grams(serving) != 100.0:
        return False
    return not _DENSE_FOOD_RE.search(name or "")


def _build_index() -> dict:
    rows = [
        food for food in db.session.scalars(select(Food).order_by(Food.id)).all()
        if not is_implausible_food(food.name, food.serving, food.calories)
    ]
    if not rows:
        # A new installation may not have run seed-content yet. Use the same
        # starter catalogue in memory, never write Food rows during a lookup.
        from .admin import STARTER_FOODS
        rows = [
            Food(name=name, serving=serving, calories=kcal, protein=p, carbs=c, fats=f,
                 unit_grams=json.dumps(default_unit_grams_for(name) or {}))
            for name, serving, kcal, p, c, f in STARTER_FOODS
        ]
    entries: list[dict] = []
    phrases: list[tuple[str, list[str]]] = []  # (phrase, tokens) per entry key
    phrase_entry: list[int] = []
    exact: dict[str, int] = {}  # normalized phrase -> phrase idx (first wins)
    postings: dict[str, set[int]] = {}  # token -> phrase idxs
    entry_tokens: list[set[str]] = []  # every token of every key of an entry

    for idx, food in enumerate(rows):
        entries.append(_entry_from_food(food))
        entry_tokens.append(set())
        try:
            aliases = json.loads(food.aliases or "[]")
        except json.JSONDecodeError:
            aliases = []
        for key in _catalogue_keys(food.name, aliases):
            phrase = _phrase(key)
            if not phrase:
                continue
            tokens = sorted(set(phrase.split()))
            phrase_idx = len(phrases)
            phrases.append((phrase, tokens))
            phrase_entry.append(idx)
            entry_tokens[idx].update(tokens)
            exact.setdefault(phrase, phrase_idx)
            for token in tokens:
                postings.setdefault(token, set()).add(phrase_idx)

    df: dict[str, int] = {}
    for _, tokens in phrases:
        for token in tokens:
            df[token] = df.get(token, 0) + 1
    n_phrases = max(len(phrases), 1)
    idf = {token: math.log(1 + n_phrases / df_count) for token, df_count in df.items()}
    avg_len = sum(len(tokens) for _, tokens in phrases) / n_phrases

    return {
        "entries": entries,
        "entry_tokens": entry_tokens,
        "phrases": phrases,
        "phrase_entry": phrase_entry,
        "exact": exact,
        "postings": postings,
        "idf": idf,
        "avg_len": avg_len,
        # Flat token list for rapidfuzz typo correction of unseeded tokens.
        "tokens": sorted(postings.keys()),
    }


def _index() -> dict:
    app_ref = current_app._get_current_object()
    signature = _table_signature()
    if (
        _INDEX["app"] is app_ref
        and _INDEX["signature"] == signature
        and _INDEX["index"] is not None
    ):
        return _INDEX["index"]
    index = _build_index()
    _INDEX.update(app=app_ref, signature=signature, index=index)
    return index


# ============================================================
# Scoring: BM25-lite over window/entry token overlap + rapidfuzz typos
# ============================================================

def _score_window(window: list[str], entry_tokens: list[str], idf: dict[str, float],
                  avg_len: float, allow_fuzzy: bool = True,
                  corrections: dict[str, str] | None = None) -> float:
    if not window:
        return 0.0
    corrections = corrections or {}
    score = 0.0
    hits = 0
    for token in window:
        # Typo corrections from the seeding pass count as exact matches.
        corrected = corrections.get(token)
        if token in entry_tokens or (corrected and corrected in entry_tokens):
            score += idf.get(corrected or token, 1.0)
            hits += 1
            continue
        if allow_fuzzy and len(token) >= _FUZZY_MIN_TOKEN_LEN:
            best_ratio = 0.0
            best_token = None
            for entry_token in entry_tokens:
                if abs(len(entry_token) - len(token)) > 3:
                    continue
                ratio = fuzz.ratio(token, entry_token)
                if ratio >= _FUZZY_MIN_RATIO and ratio > best_ratio:
                    best_ratio = ratio
                    best_token = entry_token
            if best_token:
                score += idf.get(best_token, 1.0) * _FUZZY_WEIGHT * (best_ratio / 100.0)
                hits += 1
    if hits == 0:
        return 0.0
    # BM25 length normalization: longer phrases must earn their score.
    norm = (len(window) + 1.5) / (len(window) + 1.5 + 0.75 * (len(entry_tokens) - len(window)) / max(avg_len, 1.0))
    return score * max(norm, 0.3)


def _corrections_for(tokens: list[str], index: dict, seen: dict) -> dict[str, str]:
    """Typo corrections for tokens that hit no postings: rapidfuzz against
    the catalogue token vocabulary (only for substantial tokens, cached per
    message). Returns {token: corrected_catalogue_token}."""
    out: dict[str, str] = {}
    catalogue = index["tokens"]
    for token in tokens:
        if token in index["postings"] or token in seen:
            continue
        seen[token] = None
        if len(token) < _FUZZY_MIN_TOKEN_LEN:
            continue
        matches = process.extract(token, catalogue, scorer=fuzz.ratio,
                                  score_cutoff=80, limit=5)
        if matches:
            # Longest candidate wins: canonical words ("omelette") beat
            # slash-abbreviation fragments ("omlet").
            corrected = max(matches, key=lambda m: len(m[0]))[0]
            out[token] = corrected
            seen[token] = corrected
    return out


def _coverage_weight(base: float, span_len: int, total_tokens: int) -> float:
    """Demote matches that only cover part of the message's content tokens.

    A bare "chicken" (comma-head of Chicken Breast) must not outrank
    "chicken soup" dishes when the user said "chicken soup": a partial
    exact hit loses its 1000+ bonus and scales down with coverage squared.
    """
    if span_len >= total_tokens:
        return base
    coverage = span_len / total_tokens
    if base >= 1000.0:
        # Partial exact: keep the rarity signal, drop the certainty bonus.
        return (base - 1000.0) * 3.0 * coverage
    return base * coverage


def _exact_score(span_len: int, total_tokens: int, idf_sum: float) -> float:
    """Full-coverage exact phrase: certain hit. Partial: rarity x coverage^2."""
    if span_len >= total_tokens:
        return 1000.0 + idf_sum
    return idf_sum * 3.0 * (span_len / total_tokens)


def _window_scores(message: str, index: dict) -> list[tuple[float, int, str]]:
    """All (score, phrase_idx, matched_span) pairs above threshold, best first."""
    idf = index["idf"]
    avg_len = index["avg_len"]
    postings = index["postings"]
    exact = index["exact"]
    phrases = index["phrases"]
    tokens, segs = _segmented_content_tokens(message)
    if not tokens:
        return []
    entry_tokens = index["entry_tokens"]
    phrase_entry = index["phrase_entry"]

    # Candidate phrase indices: anything sharing a token with the message,
    # plus rapidfuzz corrections for tokens that hit nothing.
    candidates: set[int] = set()
    corrections = _corrections_for(tokens, index, {})
    for token in tokens:
        candidates.update(postings.get(token, ()))
        corrected = corrections.get(token)
        if corrected:
            candidates.update(postings.get(corrected, ()))
    if not candidates:
        return []

    results: list[tuple[float, int, str]] = []
    seen_exact: set[int] = set()
    exact_spans: list[tuple[int, int]] = []
    n = len(tokens)
    for start in range(n):
        for end in range(start + 1, min(start + _MAX_WINDOW, n) + 1):
            # Skip windows fully contained in an already-exact span ("dosa"
            # inside a matched "masala dosa") — they only cost time.
            if any(s <= start and end <= e for s, e in exact_spans):
                continue
            window = tokens[start:end]
            span = " ".join(window)
            # Exact catalogue phrase mentioned verbatim — near-certain hit.
            hit = exact.get(span)
            if hit is not None and hit not in seen_exact and not _span_conflicts(
                    tokens, segs, start, end, entry_tokens[phrase_entry[hit]], phrases[hit][1], corrections):
                seen_exact.add(hit)
                exact_spans.append((start, end))
                results.append((_exact_score(len(window), n, sum(idf.get(t, 1.0) for t in phrases[hit][1])), hit, span))
            # Union, not intersection: a typo'd token has no postings, so the
            # fuzzy match must be allowed through by the remaining tokens.
            # Longer windows only serve the exact-phrase lookup above —
            # scoring them multiplies the cost for near-zero recall.
            if len(window) > 2:
                continue
            window_union: set[int] = set()
            for token in window:
                window_union.update(postings.get(token, ()))
                corrected = corrections.get(token)
                if corrected:
                    window_union.update(postings.get(corrected, ()))
            relevant = candidates & window_union
            if not relevant:
                continue
            allow_fuzzy = False if corrections else len(window) <= 2
            for phrase_idx in relevant:
                if phrase_idx in seen_exact:
                    continue
                _phrase_text, etokens = phrases[phrase_idx]
                score = _score_window(window, etokens, idf, avg_len, allow_fuzzy, corrections)
                score = _coverage_weight(score, len(window), n)
                if score >= _MATCH_THRESHOLD and not _span_conflicts(
                        tokens, segs, start, end, entry_tokens[phrase_entry[phrase_idx]], etokens, corrections):
                    results.append((score, phrase_idx, span))
    results.sort(key=lambda item: -item[0])
    return results


# ============================================================
# Public API (same shapes as before)
# ============================================================

def food_db_matches(message_text: str, limit: int = 8) -> list[dict]:
    """Catalogue entries named in the message text, best first."""
    if not message_text:
        return []
    index = _index()
    pairs = _window_scores(message_text, index)
    if not pairs:
        return []
    out: list[dict] = []
    seen: set[int] = set()
    for _score, phrase_idx, _span in pairs:
        entry_idx = index["phrase_entry"][phrase_idx]
        if entry_idx in seen:
            continue
        seen.add(entry_idx)
        entry = dict(index["entries"][entry_idx])
        entry["score"] = round(_score, 1)
        out.append(entry)
        if len(out) >= limit:
            break
    return out


def food_search(query: str, limit: int = 8) -> list[dict]:
    """Allow typing part of a name or alias only in the suggestion list."""
    needle = _phrase(query)
    if not needle:
        return []
    index = _index()
    matches = {}
    for i, (phrase, _) in enumerate(index["phrases"]):
        if phrase.startswith(needle) or " " + needle in phrase:
            food_id = index["phrase_entry"][i]
            rank = (phrase != needle, not phrase.startswith(needle), len(phrase))
            if food_id not in matches or rank < matches[food_id]:
                matches[food_id] = rank
    if not matches:
        return food_db_matches(query, limit)
    return [index["entries"][idx] for idx in sorted(matches, key=matches.get)[:limit]]


# Words describing how a food is served. Sharing only these does not make two
# foods the same ("iced cappuccino" is not "Iced tea").
_SERVING_STYLES = {"iced", "ice", "cold", "hot", "plain", "fresh", "homemade"}


def _shares_food_word(tokens: list[str], entry_tokens: set[str]) -> bool:
    words = [t for t in tokens if t not in _SERVING_STYLES]
    return not words or any(
        fuzz.ratio(word, other) >= 80 for word in words for other in entry_tokens)


def exact_food(name: str) -> dict | None:
    """Only a complete name or catalogue alias may identify a product."""
    index = _index()
    hit = index["exact"].get(_phrase(name))
    return index["entries"][index["phrase_entry"][hit]] if hit is not None else None


def resolve_food(name: str | None) -> dict | None:
    """Best catalogue match for a coach action's food name.

    Exact normalized-phrase match wins; otherwise the highest-scoring entry
    over token overlap + typo tolerance. No substring matching either way —
    "chicken momo" will not resolve to "Chicken consomme".
    """
    needle = (name or "").strip()
    if not needle:
        return None
    index = _index()
    phrase = _phrase(needle)
    if not phrase:
        return None
    hit = index["exact"].get(phrase)
    if hit is not None:
        return index["entries"][index["phrase_entry"][hit]]
    tokens = _content_tokens(phrase)
    pairs = [
        pair for pair in _window_scores(phrase, index)
        if _shares_food_word(tokens, index["entry_tokens"][index["phrase_entry"][pair[1]]])
    ]
    if not pairs:
        return None
    # The numbers of the matched entry get logged, so a match that explains
    # only a small part of a long name is not good enough: "whole wheat steam
    # momos" must not resolve to "Milk, whole" because of the word "whole".
    span_len = len(pairs[0][2].split())
    if len(tokens) >= 3 and span_len * 2 < len(tokens):
        return None
    return index["entries"][index["phrase_entry"][pairs[0][1]]]



# ============================================================
# Default per-unit gram weights by dish-name pattern
# ============================================================

# First matching pattern wins; exclusions keep snack mixes from inheriting
# the fried-piece weights of their pattern word.
#
# Nut piece weights (grams per piece) — "10 almonds" is ~12 g, not
# 10 catalogue servings.
_NUT_UNIT_PATTERNS: list[tuple[str, float]] = [
    (r"\balmond\b|\bbadam\b", 1.2),
    (r"\bcashew\b|\bkaju\b", 1.6),
    (r"\bwalnut\b|\bakhrot\b", 2.5),
    (r"\bpistachio\b|\bpista\b", 0.7),
    (r"\bpeanut\b|\bgroundnut\b|\bmungfali\b|\bmoongphali\b", 0.7),
]

_DEFAULT_UNIT_PATTERNS: list[tuple[str, dict[str, float] | None]] = [
    (r"\bbhel\b.*\b(puri|poori)\b|\bsev puri\b|\bpani puri\b", None),
    (r"\bpapad\b|\bpapadam\b", None),
    (r"\bparatha\b|\bparantha\b", {"paratha": 80, "piece": 80}),
    (r"\broti\b|\bchapati\b|\bphulka\b", {"roti": 40, "chapati": 40, "piece": 40}),
    (r"\bpoori\b|\bpuri\b", {"puri": 35, "poori": 35, "piece": 35}),
    (r"\bnaan\b|\bkulcha\b", {"naan": 90, "piece": 90}),
    (r"\bidli\b", {"idli": 45, "piece": 45}),
    (r"\bdosa\b|\bdose\b", {"dosa": 85, "piece": 85}),
    (r"\buttapam\b", {"uttapam": 110, "piece": 110}),
    (r"\bvada\b|\bwada\b", {"vada": 35, "piece": 35}),
    (r"\bsamosa\b", {"samosa": 80, "piece": 80}),
    (r"\bsambar\b|\bsambhar\b", {"katori": 150, "bowl": 200, "cup": 150}),
    (r"\bbiryani\b|\bbiriyani\b|\bpulao\b|\bpilaf\b|\bkhichdi\b|\bkhichri\b|\bkhitchdi\b", {"plate": 280, "bowl": 250, "katori": 150}),
    (r"\bchai\b|\btea\b", {"cup": 150, "glass": 150}),
    (r"\bcurd\b|\bdahi\b|\byogurt\b|\byoghurt\b|\blassi\b", {"katori": 150, "cup": 150, "bowl": 150}),
    (r"\bdal\b|\bdaal\b|\brajma\b|\bchole\b|\bchana\b|\bbeans\b|\bsprouts\b", {"katori": 150, "bowl": 150, "cup": 150}),
    (r"\bmilk\b", {"glass": 240, "cup": 240}),
    (r"\bpancakes?\b", {"pancake": 77, "piece": 77}),
    (r"\bbread\b|\bpizza\b|\bsandwich\b", {"slice": 28, "piece": 100}),
    (r"\brice\b", {"cup": 150, "katori": 150, "bowl": 150}),
]


def default_unit_grams_for(name: str) -> dict[str, float] | None:
    """Generic per-unit gram weights for a catalogue name, by pattern.

    Covers the common Indian + Western units the CSV rows lack (egg ~50 g,
    roti/chapati 40 g, idli 45 g, dosa 85 g, chai cup 150 g, rice cup/katori
    150 g, biryani plate ~280 g, ...). Only rows without their own
    unit_grams fall back to this; explicit data always wins.
    """
    # Plural names ("Almonds", "Cashews") must match singular patterns.
    lowered = _phrase(name or "")
    if not lowered:
        return None
    for nut_pattern, piece_grams in _NUT_UNIT_PATTERNS:
        if re.search(nut_pattern, lowered):
            return {"piece": piece_grams, "handful": 28}
    if re.search(r"\begg(s)?\b", lowered):
        return {"egg": 50, "eggs": 50, "piece": 50}
    for pattern, grams in _DEFAULT_UNIT_PATTERNS:
        if re.search(pattern, lowered):
            return grams
    return None

# ============================================================
# AI meal-action sanity limits
#
# The coach model estimates calories itself, and models occasionally
# misread a quantity ("2 eggs" -> 20). The app, not the model, decides
# what gets logged: quantities above a per-food ceiling and entries above
# the calorie cap are rejected and surfaced as a confirmation question
# instead of being clamped to a magic number. An explicit user
# confirmation relaxes the limit up to the hard caps, never past them.

# Per-food ceilings for one meal, keyed by a word in the (lowercased) food
# name. "egg" also matches "eggs" and "boiled eggs" but not "eggplant".
PER_UNIT_CEILINGS = {
    "egg": 10,
    "roti": 12,
    "chapati": 12,
    "phulka": 12,
    "paratha": 8,
    "dosa": 8,
    "idli": 12,
    "puri": 10,
    "banana": 10,
    "bread": 12,
    "momos": 15,
    "apple": 8,
    "orange": 8,
}

# One AI-logged meal entry may not exceed this without explicit user
# confirmation; nothing at all gets past the hard cap.
MEAL_ENTRY_CALORIE_CAP = 1500
MEAL_ENTRY_HARD_CAP = 3000

_MASS_UNIT_WORDS = {"g", "gram", "grams", "ml", "millilitre", "milliliter",
                    "kg", "kilogram", "kilograms", "l", "litre", "liter",
                    "litres", "liters"}
_KG_WORDS = {"kg", "kgs", "kilogram", "kilograms"}
_L_WORDS = {"l", "litre", "liter", "litres", "liters"}


# Drinks and scoopable/spreadable items are not counted one-by-one: per-item
# ceilings make no sense for them ("350 ml juice" is a volume, not 350 pieces).
_NOT_COUNTED_ITEMS_RE = re.compile(
    r"\bjuice\b|\bshake\b|\bmilkshake\b|\bsmoothie\b|\bjam\b|\bsauce\b|\bpowder\b"
    r"|\bchips\b|\bcake\b|\bpie\b|\bsyrup\b|\bsquash\b|\bsoda\b|\bcola\b"
    r"|\bice cream\b|\blassi\b"
)

# Container units express a volume the food fills — never an item count.
_CONTAINER_UNIT_WORDS = {
    "glass", "glasses", "cup", "cups", "bowl", "bowls", "plate", "plates",
    "katori", "katoris", "scoop", "scoops", "slice", "slices",
    "tbsp", "tablespoon", "tablespoons", "tsp", "teaspoon", "teaspoons",
}

# Units that mean "N of the item itself" — the only place per-item ceilings
# apply.
_COUNT_UNIT_WORDS = {
    "", "serving", "servings", "piece", "pieces", "pc", "pcs",
    "unit", "units", "count", "whole",
}


def is_count_unit(unit: str, food_name: str | None) -> bool:
    """True when the unit counts items of the food itself ("2 rotis",
    "20 servings") rather than a volume/mass or a container ("350 ml juice",
    "1 glass of milk"). Per-item ceilings only apply to the former. A unit
    that names the food counts too ("orange"/"oranges", "roti"/"rotis")."""
    lowered = " ".join((unit or "").lower().split())
    if lowered in _MASS_UNIT_WORDS or lowered in _CONTAINER_UNIT_WORDS:
        return False
    if lowered in _COUNT_UNIT_WORDS:
        return True
    if food_name:
        for word in re.findall(r"[a-z]+", food_name.lower()):
            if len(word) >= 3 and (lowered == word or lowered == word + "s"):
                return True
    return False


def unit_ceiling_for(name: str | None) -> int | None:
    """Ceiling for a food name, or None when the food has no ceiling.

    Drinks and scoopable items (juice, shakes, jam, ...) return None — they
    are consumed by volume, never counted one-by-one."""
    lowered = " ".join((name or "").lower().split())
    if not lowered:
        return None
    if _NOT_COUNTED_ITEMS_RE.search(lowered):
        return None
    for keyword, ceiling in PER_UNIT_CEILINGS.items():
        if re.search(rf"\b{re.escape(keyword)}s?\b", lowered):
            return ceiling
    return None


# Bare count words the coach uses when the user just says "3 egg whites".
_GENERIC_COUNT_UNITS = {
    "piece", "pieces", "pc", "pcs", "count", "unit", "units", "item", "items",
    "whole", "no", "nos", "number",
}
# Unit keys that are containers or measures, never "one of the food".
_MEASURE_UNIT_KEYS = {
    "katori", "bowl", "cup", "glass", "plate", "tbsp", "tsp", "spoon", "scoop",
    "box", "pack", "packet", "bottle", "can", "handful", "slice", "serving",
}


def _own_piece_grams(food: dict, unit_grams: dict) -> float | None:
    """Grams of one piece of this food, for a bare count ("3 egg whites").

    Uses the unit_grams key that names the food itself ("egg white" for Egg
    white, "roti" for Roti); a single distinct non-measure weight also counts.
    """
    name = " ".join(str(food.get("name") or "").lower().split())
    for key, grams in unit_grams.items():
        if key in _MEASURE_UNIT_KEYS or PACK_RE.search(key) or not isinstance(grams, (int, float)):
            continue
        if key and key in name:
            return float(grams)
    weights = {
        float(g) for k, g in unit_grams.items()
        if k not in _MEASURE_UNIT_KEYS and not PACK_RE.search(k) and isinstance(g, (int, float))
    }
    return weights.pop() if len(weights) == 1 else None


def compute_meal_from_catalogue(food: dict | None, quantity: float, unit: str) -> dict | None:
    """Scale a catalogue food to the portion the coach action describes.

    Priority: unit_grams ("2 rotis" with {"roti": 40} on a per-100 g entry
    scales by 2 x 40 g). Mass/volume units scale by the parsed serving
    weight; countable units ("3 idli") treat one unit as one catalogue
    serving, which matches how the curated catalogue is authored. Returns
    None when the portion cannot be derived, so the caller falls back to
    the model's own estimate under the calorie cap.
    """
    if not food or quantity is None or quantity <= 0:
        return None
    unit = " ".join((unit or "serving").lower().split()) or "serving"
    # A package must go through the portion parser with its net weight.
    if PACK_RE.search(unit):
        return None
    if unit in _KG_WORDS:
        quantity *= 1000
        unit = "grams"
    elif unit in _L_WORDS:
        quantity *= 1000
        unit = "ml"

    multiplier = None
    basis = None  # what the multiplier was derived from
    # unit_grams: quantity of a named unit x its gram weight, on top of a
    # per-100 g base ("2 rotis" x 40 g / 100 g).
    unit_grams = food.get("unit_grams") or {}
    if isinstance(unit_grams, str):
        try:
            unit_grams = json.loads(unit_grams)
        except json.JSONDecodeError:
            unit_grams = {}
    serving_base = _serving_grams(food.get("serving"))
    if unit_grams and serving_base:
        singular_unit = _singular(unit)
        for candidate in (unit, singular_unit, singular_unit.rstrip("s")):
            if candidate in unit_grams:
                multiplier = quantity * unit_grams[candidate] / serving_base
                basis = "unit_grams"
                break
        if multiplier is None and unit in _GENERIC_COUNT_UNITS:
            piece = _own_piece_grams(food, unit_grams)
            if piece:
                multiplier = quantity * piece / serving_base
                basis = "unit_grams"

    if multiplier is None:
        if unit in _MASS_UNIT_WORDS:
            per_serving = _serving_grams(food.get("serving"))
            if not per_serving:
                return None
            multiplier = quantity / per_serving
            basis = "mass"
        elif unit in _GENERIC_COUNT_UNITS and not re.match(
                r"^1\s+(?:small|medium|large|piece|egg|roti|slice|whole)\b",
                (food.get("serving") or "").lower()):
            return None
        elif _serving_grams(food.get("serving")) == 100.0:
            # Per-100 g rows are the bulk of the catalogue: treating a bare
            # count as "one catalogue serving" would log 100 g per egg/roti/
            # cup. No matching unit weight = no derivable portion; the caller
            # falls back to the LLM (or asks), per the docstring.
            return None
        else:
            multiplier = quantity
            basis = "serving"
    if multiplier <= 0 or multiplier > 50:
        return None
    return {
        "calories": max(1, round(food["calories"] * multiplier)),
        "protein": round(food["protein_g"] * multiplier),
        "carbs": round(food["carbs_g"] * multiplier),
        "fats": round(food["fats_g"] * multiplier),
        "basis": basis,
        "multiplier": round(multiplier, 4),
    }


# ============================================================
# Fast path: quantity + food -> meal entry without the LLM
# ============================================================

# Unit words stripped after the quantity number ("1 katori dal", "200 g rice").
# Anything unrecognized stays in the text and becomes part of the food name
# ("2 rotis" -> food "roti", unit None -> count).
_UNIT_WORDS = {
    "katori", "glass", "glasses", "cup", "cups", "bowl", "bowls", "plate",
    "plates", "piece", "pieces", "pc", "pcs", "scoop", "scoops", "tbsp", "tablespoon",
    "tablespoons", "tsp", "teaspoon", "teaspoons", "g", "gram", "grams", "kg",
    "kgs", "ml", "l", "litre", "litres", "liter", "liters", "serving",
    "servings", "slice", "slices", "medium", "small", "large", "handful",
    "can", "bottle", "bar", "packet", "peg", "shot", "tin", "mug", "wedge",
}

PACK_RE = re.compile(r"\b(?:packets?|packs?|pkts?|pouches|pouch|sachets?|bags?|wrappers?)\b", re.I)
PRICE_RE = re.compile(
    r"(?:₹|\b(?:rs\.?|inr))\s*\d+(?:\.\d+)?"
    r"|\b\d+(?:\.\d+)?(?:rs\.?|inr|\s+rupees?|\s+(?:rs\.?|inr)(?!\.?\s*\d))(?!\w)", re.I)
_QUANTITY_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([a-z]{1,12})?\b")

_NUMBERS = {word: n for n, word in enumerate(
    "one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split(), 1)}
_TENS = {word: n * 10 for n, word in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_ONES_RE = "|".join(word for word, n in _NUMBERS.items() if n < 10)
_SPOKEN = re.compile(
    rf"\b(?:({_ONES_RE})[ -]hundred(?:[ -](?:and[ -])?)?)?"
    rf"(?:({'|'.join(_TENS)})(?:[ -]({_ONES_RE}))?|({'|'.join(_NUMBERS)})|(half))\b"
    rf"|\b({_ONES_RE})[ -]hundred\b", re.I)


def normalize_quantities(text: str) -> str:
    """Convert spoken amounts before splitting lists ('one hundred and fifty')."""
    def replace(match):
        hundreds, tens, ones, small, half, whole = (s.lower() if s else "" for s in match.groups())
        if half:
            return "0.5"
        return str(100 * _NUMBERS.get(hundreds or whole, 0) + _TENS.get(tens, 0)
                   + _NUMBERS.get(ones or small, 0))

    text = _SPOKEN.sub(replace, text)
    text = re.sub(r"(?<!\w)\.(?=\d)", "0.", text)
    text = re.sub(r"\b(gms?|grammes?)\b", "grams", text, flags=re.I)
    text = re.sub(r"\bmillilit(?:er|re)s?\b", "ml", text, flags=re.I)
    return re.sub(r"\bchhole\b", "chole", text, flags=re.I)


# Exact aliases for installations predating these foods. Choco Fills uses
# Kellogg's Double Chocolaty per 100 g (swiggy.com/instamart/item/LBQY5AQP4G).
# Veg manchurian matches the cooked estimate in data/food_data_fixes.json.
# _content_tokens singularizes "Kelloggs" and splits "Kellogg's" into two tokens.
_FILLS_RE = re.compile(r"(?:kellogg(?: s)? )?chocos? ?fills?")
_BALL_RE = re.compile(r"(?:veg )?manchurian balls?")


def product_food(name):
    """Use a label even on installs predating the Choco Fills alias."""
    if _FILLS_RE.fullmatch(" ".join(_content_tokens(name))):
        return dict(name="Choco Fills (Kellogg's)", serving="100 g", calories=432,
                    protein_g=7, carbs_g=72, fats_g=14, unit_grams={})
    if name.lower() == "whey":
        return exact_food("Whey Protein")
    return exact_food(name)


def _special_portion(remainder, quantity, unit):
    name = " ".join(_content_tokens(remainder))
    if _FILLS_RE.fullmatch(name) and unit in {"g", "gram", "grams", "kg"}:
        food = product_food(name)
    elif _BALL_RE.fullmatch(name) and unit in (None, "piece", "pieces"):
        food = dict(name="Veg manchurian", serving="100 g", calories=190,
                    protein_g=3, carbs_g=22, fats_g=10, unit_grams={"ball": 25})
        unit = "ball"
    else:
        return None
    totals = compute_meal_from_catalogue(food, quantity, unit)
    if not totals or totals["calories"] > MEAL_ENTRY_CALORIE_CAP:
        return None
    return {"name": food["name"], "quantity": quantity, "unit": unit, "span": name,
            **{field: totals[field] for field in ("calories", "protein", "carbs", "fats")}}

# Words that may surround the food mention in a simple log ("had 2 rotis",
# "log 3 eggs", "add 2 rotis to lunch") without making the message complex.
_EXTRA_FILLER = {
    "breakfast", "lunch", "dinner", "snack", "meal", "food", "morning",
    "evening", "night", "took", "drank", "drunk", "eating", "quick", "today",
    "homemade", "steamed", "boiled", "fried", "raw", "roasted", "grilled",
    # logging verbs and the politeness / connective filler around them
    "log", "logged", "add", "added", "put", "track", "record", "enter",
    "save", "please", "pls", "plz", "my", "me", "to", "for", "in", "of",
    "the", "a", "an",
}


def try_fast_meal(message_text: str) -> dict | None:
    """Build a meal entry in code when the message is a simple 'quantity +
    food' and the catalogue match is confident — skipping the LLM entirely.

    Returns {name, quantity, unit, calories, protein, carbs, fats} or None
    when the message holds more than one food, the match is ambiguous, or
    the computed portion is out of sanity range.
    """
    text = message_text or ""
    if not text.strip() or "?" in text or PACK_RE.search(text) or PRICE_RE.search(text):
        return None
    lowered = normalize_quantities(text.lower())
    if re.search(r"[-−]\s*\d|\b(?:can i|can you|should|could|would|did|do|not|never)\b", lowered):
        return None

    # Our Maggi row is prepared weight, never dry packet weight.
    lowered = re.sub(r"\bcooked maggi\b", "maggi", lowered)
    quantity_match = _QUANTITY_RE.search(lowered)
    if not quantity_match:
        return None
    quantity = float(quantity_match.group(1).replace(",", "."))
    unit_word = quantity_match.group(2)
    if unit_word is not None and unit_word not in _UNIT_WORDS:
        unit_word = None  # part of the food name ("2 rotis")
    # Counts cap at 50 ("50 rotis" is a lot already); mass units run to 2 kg.
    limit = 2000 if unit_word in _MASS_UNIT_WORDS else 50
    if not 0.05 <= quantity <= limit:
        return None
    # Strip only the number (plus the unit word when it was one) — the word
    # after an unrecognized unit is food ("2 rotis" keeps "rotis").
    strip_end = quantity_match.end(2) if unit_word is not None else quantity_match.end(1)
    remainder = lowered[:quantity_match.start()] + " " + lowered[strip_end:]
    if re.search(r"\d", _DISH_65_RE.sub("", remainder)):
        return None
    special = _special_portion(remainder, quantity, unit_word)
    if special:
        return special
    index = _index()
    pairs = _window_scores(remainder, index)
    if not pairs:
        return None
    top_score, top_phrase_idx, top_span = pairs[0]
    top_entry_idx = index["phrase_entry"][top_phrase_idx]

    # Confidence: an exact catalogue phrase, or a 3x margin over the best
    # match of a DIFFERENT entry.
    if top_score < 1000:
        runner_up = 0.0
        for score, phrase_idx, _span in pairs[1:]:
            if index["phrase_entry"][phrase_idx] != top_entry_idx:
                runner_up = score
                break
        if runner_up <= 0 or top_score < runner_up * 3:
            return None

    food = index["entries"][top_entry_idx]
    span_tokens = top_span.split()

    # Simple message: the leftover content must be covered by the food span
    # ("plain dosa with sambar" is NOT simple — sambar stays over).
    leftover = [
        t for t in _content_tokens(remainder)
        if t not in span_tokens and t not in _EXTRA_FILLER
    ]
    if leftover:
        return None

    # Portion: unit word, else the span words against unit_grams, else a
    # plain count on per-serving foods. Per-100 g foods without unit_grams
    # and without a unit word are ambiguous ("2 rice") — leave to the LLM.
    computed = None
    if unit_word and unit_word in _MASS_UNIT_WORDS | _COUNT_UNIT_WORDS:
        computed = compute_meal_from_catalogue(food, quantity, unit_word)
    else:
        # Try every plausible unit candidate and prefer a grounded basis:
        # a unit_grams hit beats the bare count ("10 almonds" -> 10 pieces,
        # not 10 catalogue servings). The span phrase first so multi-word
        # units ("egg white") match before their individual words.
        candidates = ([unit_word] if unit_word else []) + [" ".join(span_tokens)] + list(reversed(span_tokens)) + ["piece"]
        fallback = None
        for candidate in candidates:
            result = compute_meal_from_catalogue(food, quantity, candidate)
            if not result:
                continue
            if result.get("basis") == "serving":
                fallback = fallback or result
                continue
            computed = result
            break
        computed = computed or fallback
    if not computed:
        return None
    # Gate: the portion must be grounded — derived from unit_grams, an
    # explicit g/ml quantity, or a real per-serving food. A bare count on a
    # per-100 g row has no derivable portion (compute returns None since the
    # portion fix), and the belt-and-braces guard below keeps that true even
    # if the portion logic changes.
    if computed.get("basis") == "serving" and _serving_grams(food["serving"]) == 100.0:
        return None
    if computed["calories"] > MEAL_ENTRY_CALORIE_CAP:
        return None

    return {
        "name": food["name"],
        "quantity": quantity,
        "unit": unit_word or ("piece" if computed["basis"] == "unit_grams"
                              or re.match(r"1 (?:large|medium|small|piece|egg)\b", food["serving"], re.I)
                              else "serving"),
        "calories": computed["calories"],
        "protein": computed["protein"],
        "carbs": computed["carbs"],
        "fats": computed["fats"],
        "span": top_span,
    }



def _serving_grams(serving: str | None) -> float | None:
    """Grams (or ml, treated as grams) in a serving string like '1 medium (40 g)'."""
    if not serving:
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*(kg|g|ml|l)\b", serving.lower())
    if not match:
        return None
    value = float(match.group(1))
    if match.group(2) == "kg":
        value *= 1000
    elif match.group(2) == "l":
        value *= 1000
    return value or None
