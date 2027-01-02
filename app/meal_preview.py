"""Read-only meal parsing shared by the editable preview and coach."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from time import monotonic

from flask import current_app
from sqlalchemy import select

from . import foods, portions
from .portions import NeedDetail
from .coach import providers
from .coach.actions import _clamp_int, default_meal_type
from .coach.rules import _parse_meal
from .extensions import db
from .models import CoachMessage, MealEntry
from .timeutil import day_bounds, user_now

MAX_ITEMS = 12
NUTRIENTS = ("calories", "protein", "carbs", "fats")
PORTION_SEPARATOR = " · "


def _catalogue_item(food):
    return {
        "name": food["name"][:60], "portion": food["serving"][:40],
        "calories": food["calories"], "protein": round(food["protein_g"]),
        "carbs": round(food["carbs_g"]), "fats": round(food["fats_g"]),
    }


def saved_item(entry):
    name, sep, portion = entry.name.rpartition(PORTION_SEPARATOR)
    if not sep:
        name, portion = entry.name, "1 serving"
    return {
        "name": name[:60], "portion": portion[:40],
        **{field: getattr(entry, field) for field in NUTRIENTS},
    }


def search_items(user, query):
    if query:
        return [_catalogue_item(food) for food in foods.food_search(query)]

    rows = db.session.scalars(
        select(MealEntry).where(MealEntry.user_id == user.id)
        .order_by(MealEntry.logged_at.desc(), MealEntry.id.desc()).limit(50)
    )
    recent = {}
    for entry in rows:
        recent.setdefault(entry.name.casefold(), saved_item(entry))
        if len(recent) == 8:
            break
    return list(recent.values())


def _local_item(text, now, *, preview=True):
    parsed = _parse_meal(text, now)
    if parsed:
        return {"name": parsed["name"], "portion": "1 serving",
                **{field: parsed[field] for field in NUTRIENTS}}

    explicit = bool(re.search(r"\d", text))
    if preview and not explicit and foods.exact_food(re.sub(r"^some ", "", text, flags=re.I)):
        raise NeedDetail(f"How much of “{text}” did you have? Give a count, weight or volume.")
    fast = foods.try_fast_meal(text)
    if fast:
        qty, unit = fast["quantity"], fast["unit"]
        if qty > 1:
            unit = {"piece": "pieces", "serving": "servings", "glass": "glasses", "ball": "balls"}.get(unit, unit)
        portion = f"{qty:g} {unit}"
        if fast["unit"] == "ball":
            portion += f" (~{qty * 25:g} g)"
        return {"name": fast["name"][:60], "portion": portion,
                **{field: fast[field] for field in NUTRIENTS}}
    if preview and not explicit:
        matches = foods.food_db_matches(text, limit=1)
        if matches and matches[0]["score"] >= 1000:
            raise NeedDetail(f"How much of “{text}” did you have? Give a count, weight or volume.")
    # Keep unrecognized items visible and require an explicit edit.
    return {"name": text[:60], "portion": "1 serving", **dict.fromkeys(NUTRIENTS, 0)}


def _ai_items(user, text, deadline):
    for key, generate in (("GEMINI_API_KEY", providers.gemini_generate), ("GROQ_API_KEY", providers.groq_generate)):
        if not current_app.config.get(key):
            continue
        try:
            result = generate(user, "I ate " + text, datetime.utcnow(), deadline=deadline)
            items = []
            for action in result["actions"]:
                if action.get("type") != "log_meal":
                    continue
                name = " ".join(action["name"].split())[:60]
                quantity = float(action.get("quantity", 1))
                unit = " ".join((action.get("unit") or "serving").split())[:24]
                if not name or not 0 < quantity <= 5000 or foods.PACK_RE.search(unit):
                    return []
                if portions.category(name) in {"packaged", "supplement"}:
                    return []
                # Generic matches lose the restaurant, preparation or extras.
                totals = None
                if portions.category(text) not in {"takeaway", "restaurant", "processed", "beverage"}:
                    totals = foods.compute_meal_from_catalogue(foods.exact_food(name), quantity, unit)
                if totals is None:
                    totals = {field: _clamp_int(action.get(field), 0, 10000 if field == "calories" else 1000)
                              for field in NUTRIENTS}
                if not 0 < totals["calories"] <= foods.MEAL_ENTRY_CALORIE_CAP:
                    return []
                items.append({"name": name, "portion": f"{quantity:g} {unit}",
                              **{field: totals[field] for field in NUTRIENTS}})
            if 0 < len(items) <= MAX_ITEMS:
                return items
        except Exception:
            # Provider or output errors must never prevent offline edits.
            continue
    return []


def fill_missing(user, items):
    """Ask Gemini, then Groq, for every food the catalogue could not price.

    One batched lookup first; if its answer does not line up item for item,
    retry each food on its own. Foods nobody can price keep zero calories.
    """
    missing = [i for i, item in enumerate(items) if not item["calories"]]
    if not missing:
        return items
    deadline = monotonic() + providers.TOTAL_AI_DEADLINE_SECONDS
    items = list(items)

    def lookup_text(item):
        # The provider also requires a slot. Preserve restaurant names, sizes
        # and customisations even when the display name has a length limit.
        if "source" in item:
            return f"{item['source']} for {item['meal_type']}"
        return item["name"]

    estimates = _ai_items(user, ", ".join(lookup_text(items[i]) for i in missing), deadline)
    if len(estimates) != len(missing):
        estimates = []
        for i in missing:
            found = _ai_items(user, lookup_text(items[i]), deadline) if len(missing) > 1 else []
            estimates.append(found[0] if len(found) == 1 else None)
    for i, estimate in zip(missing, estimates):
        if estimate and "source" in items[i]:
            measure = portions.MEASURE.search(items[i]["source"])
            if not measure or not portions.same_measure(measure[0], estimate["portion"]):
                continue
        if estimate:
            # Keep the meal slot the user named.
            slot = {"meal_type": items[i]["meal_type"]} if "meal_type" in items[i] else {}
            items[i] = {**estimate, **slot}
    return items


ESTIMATE_FAILED = "I couldn't work that out just now. Please say it again in a minute."


# Negative and zero amounts are mistakes, not vague portions.
_BAD_AMOUNT = re.compile(r"(?<![\w.])[-−]\s*\d|(?<![\d.])0(?![\d.])")


def can_estimate():
    return any(current_app.config.get(key) for key in ("GEMINI_API_KEY", "GROQ_API_KEY"))


def _estimate(text):
    """Ask Gemini, then Groq, to itemise a meal, assuming typical portions."""
    deadline = monotonic() + providers.TOTAL_AI_DEADLINE_SECONDS
    for key, generate in (("GEMINI_API_KEY", providers.gemini_generate), ("GROQ_API_KEY", providers.groq_generate)):
        if not current_app.config.get(key):
            continue
        try:
            items = []
            for action in generate(providers.ESTIMATE, text, datetime.utcnow(), deadline=deadline)["actions"]:
                if action.get("type") != "log_meal":
                    continue
                name = " ".join(action["name"].split())[:60]
                quantity = float(action.get("quantity", 1))
                unit = " ".join((action.get("unit") or "serving").split())[:24]
                totals = {field: _clamp_int(action.get(field), 0, 10000 if field == "calories" else 1000)
                          for field in NUTRIENTS}
                if not name or not 0 < quantity <= 5000 or not 0 < totals["calories"] <= foods.MEAL_ENTRY_CALORIE_CAP:
                    raise ValueError("Unusable estimate.")
                items.append({"name": name, "portion": f"~{quantity:g} {unit}"[:40], **totals})
            if 0 < len(items) <= MAX_ITEMS:
                return items
        except Exception:
            current_app.logger.warning("Meal estimate failed.", exc_info=True)
    return []


def estimate_draft(draft):
    """Estimate a whole draft, one lookup per meal so each keeps its slot."""
    meals = {}
    if any(_BAD_AMOUNT.search(part["text"]) for part in draft):
        raise ValueError("That amount doesn't look right. Please say the meal again.")
    for part in draft:
        meals.setdefault(part["meal_type"], []).append(part["text"])
    items = []
    for slot, texts in meals.items():
        found = _estimate(", ".join(texts))
        if not found:
            raise ValueError(ESTIMATE_FAILED)
        items.extend(dict(item, meal_type=slot) for item in found)
    return items


def _food_parts(text):
    text = foods.normalize_quantities(text)
    text = re.sub(r"\brs\.\s*(?=\d)", "₹", text, flags=re.I)
    text = re.sub(r"^log meals?\s*:\s*", "", text, flags=re.I)
    text = re.sub(r"\bwith\s+(?=\d)", ", ", text, flags=re.I)
    # "2 packets, 20 g each" is one item. Leave ordinary food separators intact.
    text = re.sub(r"[,;]\s*(?=\d+(?:\.\d+)?\s*(?:g|grams?|kg)\s+(?:each|total)\b)", " ", text, flags=re.I)
    parts = re.split(r"[,;+\n&]|\.(?=\s)|\b(?:and|aur|plus|then)\b", text, flags=re.I)
    return [part.strip().rstrip(".!") for part in parts if part.strip().rstrip(".!")]


_SLOT = re.compile(r"\b(breakfast|lunch|dinner|snacks?)\b", re.I)


def _meal_groups(parts):
    """A leading label applies forward, a trailing label ends the preceding list."""
    active = None
    pending = []
    for part in parts:
        markers = list(_SLOT.finditer(part))
        if not markers:
            pending.append(part)
            continue
        if len(markers) > 1:
            raise ValueError("Separate each meal with a comma, for example breakfast: 2 eggs, lunch: 2 rotis.")
        marker = markers[0]
        slot = marker[1].lower().rstrip("s")
        before = re.sub(r"\b(?:(?:for|at|as)(?: my)?|my)$", "", part[:marker.start()].strip(), flags=re.I).strip()
        after = part[marker.end():].strip(" :-")
        if after or not before:
            if before and not re.fullmatch(r"(?:i )?(?:had|ate|log|add|track)", before, re.I):
                raise ValueError("Separate each meal with a comma so I can match its foods.")
            for food in pending:
                yield food, active
            active = slot
            pending = []
            if after:
                yield after, slot
        else:
            for food in pending:
                yield food, slot
            yield before, slot
            active = None
            pending = []
    for food in pending:
        yield food, active


def _draft(text):
    parts = _food_parts(text)
    if not 1 <= len(parts) <= MAX_ITEMS:
        raise ValueError("Describe between 1 and 12 foods at a time.")
    slots = {s.lower().rstrip("s") for s in _SLOT.findall(text)}
    grouped = list(_meal_groups(parts))
    if len(slots) > 1 and (any(not slot for _, slot in grouped) or {slot for _, slot in grouped} != slots):
        raise NeedDetail("Name each meal before its foods, for example breakfast: 2 eggs, lunch: 2 rotis.")
    return [dict(text=portions.clean_description(part), meal_type=slot or next(iter(slots), None))
            for part, slot in grouped]


def _resolve(part, now, *, preview=False):
    text = part["text"]
    kind = portions.category(text)
    if kind in {"packaged", "supplement"}:
        details = {key: part[key] for key in ("weight", "total", "label", "estimate") if key in part}
        return portions.product_item(text, **details)

    measured = portions.MEASURE.search(text)
    if kind in {"takeaway", "restaurant"} and not measured:
        raise NeedDetail(f"Which restaurant, menu item, size and extras for “{text}”? "
                         "Include the portion, e.g. 1 medium pizza.", "replace")
    if kind == "processed" and re.search(r"\b(?:nuggets?|sausages?)\b", text, re.I) and not re.search(
            r"\b(?:fried|airfried|grilled|baked|boiled|steamed|raw)\b", text, re.I):
        raise NeedDetail(f"What product, portion and preparation for “{text}” (e.g. 100 g baked nuggets)?",
                         "replace")
    if kind == "beverage" and re.search(r"\b(?:coffee|shakes?|smoothie)\b", text, re.I) and not re.search(
            r"\b(?:black|plain|unsweetened|sugar|sweetened|milk|syrup)\b", text, re.I):
        raise NeedDetail(f"What size and ingredients for “{text}”, including milk and sweeteners?", "replace")
    if kind == "beverage" and not measured:
        raise NeedDetail(f"How much of “{text}” did you drink? Give the volume in ml, cups or glasses.")
    if not preview and (not re.search(r"\d", foods._DISH_65_RE.sub("", text))
                        or re.search(r"[-−]\s*\d|(?<![\d.])0(?![\d.])|\d\s*/\s*\d", text)):
        raise NeedDetail(f"How much of “{text}” did you have? Give a count, weight or volume.")
    item = _local_item(text, now, preview=preview)
    if not preview and not item["calories"] and (not measured or portions.COUNT.search(text)):
        raise NeedDetail(f"What was the portion of “{text}”? Give grams, ml or a measured serving.")
    return item


def _resume(user, text, now):
    """Only a short answer to this user's latest question can complete a meal."""
    last = db.session.scalar(select(CoachMessage).where(
        CoachMessage.user_id == user.id, CoachMessage.role == "assistant",
        CoachMessage.created_at >= max(day_bounds(now)[0], now - timedelta(minutes=15)),
        CoachMessage.created_at <= now,
    ).order_by(CoachMessage.id.desc()).limit(1))
    if not last or last.provider != "meal_question":
        return None
    state = json.loads(last.raw_model_json)
    draft, field = state["draft"], state["field"]
    answer = foods.normalize_quantities(text.strip(" .!")).lower()
    if answer in {"cancel", "discard", "never mind", "nevermind", "skip"}:
        raise NeedDetail("Meal cancelled. Nothing logged.", "cancel")
    slot = _SLOT.search(answer)
    if slot and not draft[0]["meal_type"]:
        for item in draft:
            item["meal_type"] = slot[1].rstrip("s")
        answer = re.sub(r"\b(?:for|at|and|it was)\b", "", _SLOT.sub("", answer)).strip(" ,:-")
        if not answer:
            return draft
    if answer in {"yes", "ok", "yes log it", "yes, log it", "its right", "it's right",
                  "don't know", "i don't know", "unknown", "not sure"}:
        return draft
    if field == "slot":
        estimated = [i for i, item in enumerate(draft) if "estimate" in item]
        if len(estimated) != 1 or not portions.MASS.search(answer):
            return None
        state["index"] = estimated[0]
        field = "weight"
    part = draft[state["index"]]
    amount = portions.MASS.search(answer)
    if field == "flavour" and re.fullmatch(r"(?:magic masala|masala|classic salted|salted|blue|yellow)", answer):
        part["text"] = re.sub(r"lay['’]?s(?: (?:potato )?chips)?", "Lays " + answer, part["text"], flags=re.I)
    elif (field == "replace" and not NON_LOG.search(answer) and portions.MEASURE.search(answer)
            and not portions.MEASURE.fullmatch(answer)
            and not _SLOT.search(answer) and len(_food_parts(answer)) == 1):
        part["text"] = answer
    elif amount and re.fullmatch(r"(?:each|total|it was|they were)?\s*" + portions.MASS.pattern +
                               r"(?:\s*(?:each|total|in total|per (?:packet|pack|piece|serving)|altogether))?", answer):
        if field == "replace":
            return draft
        if field == "portion" and portions.category(part["text"]) not in {"packaged", "supplement"}:
            part["text"] = f"{portions.grams(amount):g} g " + _without_amount(part["text"])
        else:
            part.pop("estimate", None)
            part.update(weight=portions.grams(amount), total=field != "weight" or "total" in answer
                        or "altogether" in answer)
    elif field == "label" and (label := portions.LABEL.fullmatch(answer)):
        part["label"] = list(map(float, label.groups()))
    elif field == "unit" and (portions.COUNT.fullmatch(answer) or foods.PACK_RE.fullmatch(answer)):
        part["text"] += " " + answer
    elif field in {"count", "portion", "unit"} and re.fullmatch(
            rf"{portions.NUMBER}(?:\s*(?:katoris?|cups?|bowls?|plates?|glasses|glass|ml|l|pieces?|servings?|"
            r"scoops?|packets?|packs?|slices?))?", answer):
        name = part["text"] if field == "count" else _without_amount(part["text"])
        if field == "count" and re.search(r"[a-z]", answer):
            name = portions.COUNT.sub("", foods.PACK_RE.sub("", name))
        part["text"] = answer + " " + name
    else:
        return None  # A fresh request supersedes the draft.
    return draft


def _without_amount(text):
    return re.sub(r"^(?:some\s+|\d+(?:\.\d+)?\s*)", "", text, flags=re.I)


SLOT_QUESTION = "Was this breakfast, lunch, dinner or a snack?"
NON_LOG = re.compile(
    r"\?|\b(?:can i|can you|could|should|would|will|how|what|why|if|not|never|don['’]?t|didn['’]?t|"
    r"did|do|plan|tomorrow|schedule|water|weigh|workout|exercise|run|ran|km|minutes?|challenge|progress|calories in)\b", re.I)


def voice_food_rows(text, now):
    """Resolve a standalone meal without reading or resuming a Coach draft."""
    if NON_LOG.search(text) or re.search(
        r"\b(?:delete|remove|edit|update|undo|replace|cancel|weighed|workouts?|burned|steps?|slept|(?<!net )weight)\b",
        text, re.I,
    ):
        raise ValueError("Only new food entries are supported.")
    draft = _draft(text)
    for part in draft:
        if not any(ch.isalpha() for ch in part["text"]):
            raise ValueError("Include the food name and portion.")
        if _parse_meal(part["text"], now) and portions.category(part["text"]) not in {"packaged", "supplement"}:
            raise ValueError("Give a food and portion instead of nutrition totals.")
        part["meal_type"] = part["meal_type"] or default_meal_type(now)
    try:
        resolved = _exact_items(draft, now)
    except ValueError:
        if not can_estimate():
            raise
        resolved = estimate_draft(draft)
    rows = validate_items(resolved)
    for row, item in zip(rows, resolved):
        row["meal_type"] = item["meal_type"]
    return rows


def _exact_items(draft, now):
    items = []
    for part in draft:
        item = _resolve(part, now)
        item["meal_type"] = part["meal_type"]
        if not item["calories"]:
            item["source"] = part["text"]
        items.append(item)
    resolved = fill_missing(None, items)
    for original, item in zip(items, resolved):
        if not item["calories"]:
            raise ValueError(f"Could not verify {item['name']}. Check the food and portion.")
        if "source" in original:
            item["portion"] = "~" + item["portion"]
    return resolved


def coach_food_list(user, text, now):
    """Return (items, question, draft). Resolve the entire request before writing."""
    try:
        draft = _resume(user, text, now)
    except NeedDetail as exc:
        return None, str(exc), None
    if draft is None:
        if NON_LOG.search(text) or re.search(r"(?<!net )\bweight\b", text, re.I):
            return None, None, None
        product = portions.category(text) in {"packaged", "supplement"}
        if not product and _parse_meal(text, now):
            # The user supplied nutrition totals for the meal explicitly.
            if not _SLOT.search(text):
                return None, SLOT_QUESTION, {"draft": [{"text": text, "meal_type": None}], "field": "slot"}
            return None, None, None
        if not (product or _SLOT.search(text) or portions.COUNT.search(text) or re.search(r"\b(?:ate|had|drank|consumed|eating)\b", text, re.I)
                or (re.search(r"\d|\b(?:log|add|track|some|a|an)\b", foods.normalize_quantities(text), re.I)
                    and foods.food_db_matches(text, limit=1))
                or foods.exact_food(text)):
            return None, None, None
        try:
            draft = _draft(text)
        except ValueError as exc:
            return None, str(exc), None
        if not draft:
            return None, "What did you eat and how much?", None

    items = []
    missing_slot = not draft[0]["meal_type"]
    for i, part in enumerate(draft):
        try:
            item = _resolve(part, now)
        except NeedDetail as exc:
            if can_estimate():
                if missing_slot:
                    return None, SLOT_QUESTION, {"draft": draft, "field": "slot"}
                try:
                    return estimate_draft(draft), None, None
                except ValueError as failed:
                    return None, f"Nothing logged. {failed}", None
            question = str(exc) + (" " + SLOT_QUESTION if missing_slot else "")
            return None, question, {"draft": draft, "index": i, "field": exc.field}
        if estimate := item.pop("packet_estimate", None):
            part["estimate"] = estimate["grams"]
            item["mrp"] = estimate["mrp"]
        if not item["calories"]:
            item["source"] = part["text"]
        items.append(dict(item, meal_type=part["meal_type"]))
    if missing_slot:
        question = SLOT_QUESTION
        if any("mrp" in item for item in items):
            lines = []
            for item in items:
                price = f" (₹{item['mrp']})" if "mrp" in item else ""
                lines.append(f"{item['name']}{price} · {item['portion']}" if item["calories"] else item["name"])
            if all(item["calories"] for item in items):
                lines.append(f"About {sum(item['calories'] for item in items)} kcal.")
            question = "\n".join([*lines, SLOT_QUESTION])
        return None, question, {"draft": draft, "field": "slot"}
    return items, None, None


def preview_items(user, text):
    if len({s.lower().rstrip("s") for s in _SLOT.findall(text)}) > 1:
        raise ValueError("Log one meal at a time here, or send the whole list to Coach.")
    now = user_now(user)
    draft = _draft(text)
    items = None
    try:
        items = fill_missing(user, [_resolve(part, now, preview=True) for part in draft])
    except NeedDetail:
        if not can_estimate():
            raise
    if items and (all(item["calories"] for item in items) or not can_estimate()):
        return items
    try:
        items = estimate_draft(draft)
    except ValueError:
        if items:
            return items  # Keep unmatched foods editable.
        raise
    for item in items:
        if not item["meal_type"]:
            del item["meal_type"]
    return items


def confirmed_items(raw):
    """Validate the entire batch before reserving its key or writing any row."""
    try:
        items = json.loads(raw) if len(raw) <= 16000 else None
    except (ValueError, RecursionError):
        items = None
    return validate_items(items)


def validate_items(items):
    """Use identical portion labels and limits for coach and reviewed meals."""
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError("Confirm between 1 and 12 foods.")
    rows = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Check the food details.")
        name, portion = item.get("name"), item.get("portion")
        for value, limit in ((name, 60), (portion, 40)):
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit or "\x00" in value:
                raise ValueError("Check the food name and portion.")
        # MealEntry.name is 120 characters. Keep the portion with its food
        # for legacy dashboard, coach and export readers as well as recents.
        row = {"name": name.strip() + PORTION_SEPARATOR + portion.strip()}
        for field in NUTRIENTS:
            value = item.get(field, 0)
            low, high = (1, 10000) if field == "calories" else (0, 1000)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Enter whole numbers from {low} to {high} for {field}.")
            row[field] = value
        rows.append(row)
    return rows
