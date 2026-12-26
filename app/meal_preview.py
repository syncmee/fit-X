"""Read-only meal suggestions. Never run coach actions or save a conversation."""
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


def _local_item(text, now):
    parsed = _parse_meal(text, now)
    if parsed:
        return {"name": parsed["name"], "portion": "1 serving",
                **{field: parsed[field] for field in NUTRIENTS}}

    # Use the same portion scaling as chat, including for spoken counts.
    counts = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "half": "0.5"}
    text = re.sub(r"\b(one|two|three|four|five|half)\b", lambda m: counts[m[0].lower()], text, flags=re.I)
    explicit = bool(re.search(r"\d", text))
    fast = foods.try_fast_meal(text if explicit else "1 " + text)
    if fast:
        portion = f"{fast['quantity']:g} {fast['unit']}"
        if fast["quantity"] > 1 and fast["unit"] == "serving":
            portion += "s"
        return {"name": fast["name"][:60], "portion": portion,
                **{field: fast[field] for field in NUTRIENTS}}
    if not explicit:
        matches = foods.food_db_matches(text, limit=1)
        if matches and matches[0]["score"] >= 1000:
            return _catalogue_item(matches[0])
    # Keep unrecognized items visible and require an explicit edit.
    return {"name": text[:60], "portion": "1 serving", **dict.fromkeys(NUTRIENTS, 0)}


def _ai_items(user, text):
    deadline = monotonic() + providers.TOTAL_AI_DEADLINE_SECONDS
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


def preview_items(user, text):
    parts = [part.strip() for part in re.split(r"[,;+\n&]|\band\b", text, flags=re.I) if part.strip()]
    if not 1 <= len(parts) <= MAX_ITEMS:
        raise ValueError("Describe between 1 and 12 foods at a time.")
    now = user_now(user)
    items = [_local_item(part, now) for part in parts]
    if any(not item["calories"] for item in items):
        estimates = _ai_items(user, text)
        if len(estimates) >= len(items):
            return estimates
    return items


def confirmed_items(raw):
    """Validate the entire batch before reserving its key or writing any row."""
    try:
        items = json.loads(raw) if len(raw) <= 16000 else None
    except (ValueError, RecursionError):
        items = None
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
