"""Read-only meal parsing shared by the editable preview and coach."""
from __future__ import annotations

import json
import re
from datetime import datetime
from time import monotonic

from flask import current_app
from sqlalchemy import select

from . import foods
from .coach import providers
from .coach.actions import _clamp_int
from .coach.rules import _parse_meal
from .extensions import db
from .models import MealEntry
from .timeutil import user_now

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
    assume_katori = bool(re.fullmatch(
        r"(?:(?:i )?(?:ate|had|log|add) )?(?:some )?chole(?: for (?:breakfast|lunch|dinner|snack))?",
        text, flags=re.I))
    description = text if explicit else "1 " + text
    fast = foods.try_fast_meal("150 g chole" if assume_katori else description)
    if fast:
        qty, unit = fast["quantity"], fast["unit"]
        if qty > 1:
            unit = {"serving": "servings", "glass": "glasses", "ball": "balls"}.get(unit, unit)
        portion = f"{qty:g} {unit}"
        if fast["unit"] == "ball":
            portion += f" (~{qty * 25:g} g)"
        if assume_katori:
            portion = "~1 katori (150 g)"
        elif not explicit:
            portion = "~" + portion
        return {"name": fast["name"][:60], "portion": portion,
                **{field: fast[field] for field in NUTRIENTS}}
    if preview and not explicit:
        matches = foods.food_db_matches(text, limit=1)
        if matches and matches[0]["score"] >= 1000:
            return _catalogue_item(matches[0])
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
                if not name or not 0 < quantity <= 5000:
                    return []
                totals = foods.compute_meal_from_catalogue(foods.resolve_food(name), quantity, unit)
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
    estimates = _ai_items(user, ", ".join(items[i]["name"] for i in missing), deadline)
    if len(estimates) != len(missing):
        estimates = []
        for i in missing:
            found = _ai_items(user, items[i]["name"], deadline) if len(missing) > 1 else []
            estimates.append(found[0] if len(found) == 1 else None)
    for i, estimate in zip(missing, estimates):
        if estimate:
            # Keep the meal slot the user named.
            slot = {"meal_type": items[i]["meal_type"]} if "meal_type" in items[i] else {}
            items[i] = {**estimate, **slot}
    return items


def _food_parts(text):
    text = foods.normalize_quantities(text)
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


def coach_food_list(text, now):
    """Only take over clear lists of foods. Never log a subset of a list."""
    if "?" in text or re.search(
        r"\b(?:can i|can you|could|should|would|will|how|what|why|if|not|never|don['’]?t|didn['’]?t|"
        r"did|do|plan|tomorrow|schedule|water|weight|weigh|workout|exercise|run|ran|km|minutes?|"
        r"kcal|calories|protein|carbs|fats)\b", text, re.I
    ):
        return None
    parts = _food_parts(text)
    if not re.search(r"\d|\b(?:ate|had|log|add|track|drank|some)\b", " ".join(parts), re.I):
        return None
    slots = {s.lower().rstrip("s") for s in _SLOT.findall(text)}
    if len(parts) < 2 and len(slots) < 2:
        return None
    if len(parts) > MAX_ITEMS:
        raise ValueError("Describe between 1 and 12 foods at a time.")
    if len(slots) > 1:
        grouped = list(_meal_groups(parts))
        if any(not slot for _, slot in grouped) or {slot for _, slot in grouped} != slots:
            raise ValueError("Name each meal before its foods, for example breakfast: 2 eggs, lunch: 2 rotis.")
        items = [dict(_local_item(part, now, preview=False), meal_type=slot)
                 for part, slot in grouped]
    else:
        items = [_local_item(part, now, preview=False) for part in parts]
    if not any(item["calories"] for item in items):
        return None
    return items


def preview_items(user, text):
    if len({s.lower().rstrip("s") for s in _SLOT.findall(text)}) > 1:
        raise ValueError("Log one meal at a time here, or send the whole list to Coach.")
    parts = _food_parts(text)
    if not 1 <= len(parts) <= MAX_ITEMS:
        raise ValueError("Describe between 1 and 12 foods at a time.")
    now = user_now(user)
    return fill_missing(user, [_local_item(part, now) for part in parts])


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
