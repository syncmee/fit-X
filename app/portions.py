"""Portion checks shared by Coach and the meal editor.

A price identifies a package, never a weight. Keep the count and unit until
we have the net weight or the user explicitly gives the total eaten.
"""
from __future__ import annotations

import re

from . import foods, packet_lookup

NUMBER = r"\d+(?:\.\d+)?"
MASS = re.compile(rf"(?<![\d.])({NUMBER})\s*(kg|gms?|grams?|g)\b", re.I)
COUNT = re.compile(r"\b(pieces?|pcs?|servings?|scoops?)\b", re.I)
PRODUCT = re.compile(r"\b(?:chocos?\s*fills?|lay['’]?s|maggi|biscuits?|cookies?|chips|"
                     r"parle[ -]?g|oreos?|kurkure|namkeen|packaged)\b", re.I)
SUPPLEMENT = re.compile(r"\b(?:whey|mass gainer|protein powder|creatine|supplement)\b", re.I)
MEASURE = re.compile(rf"\b{NUMBER}\s*(?:g|grams?|gms?|kg|ml|l|litres?|liters?|cups?|glasses|glass|"
                     r"katoris?|bowls?|plates?|tbsp|tsp|slices?|pieces?|pcs?|scoops?|small|medium|large)\b", re.I)
LABEL = re.compile(rf"(?:per\s*100\s*g\s*[:,]?\s*)?({NUMBER})\s*kcal\s+({NUMBER})\s*p\s+"
                   rf"({NUMBER})\s*c\s+({NUMBER})\s*f(?:\s*(?:/|per)\s*100\s*g)?", re.I)


def same_measure(given, proposed):
    """Reject provider substitutions, e.g. one slice for one cup."""
    def canonical(value):
        match = re.fullmatch(rf"({NUMBER})\s*([a-z]+)", value.lower())
        if not match:
            return None
        unit = match[2]
        unit = {"grams": "g", "gram": "g", "gm": "g", "gms": "g",
                "glasses": "glass", "pcs": "piece", "pc": "piece"}.get(unit, unit)
        return float(match[1]), foods._singular(unit)

    return canonical(given) == canonical(proposed)


class NeedDetail(ValueError):
    def __init__(self, question, field="portion"):
        super().__init__(question)
        self.field = field


def category(text):
    """Use the most specific calculation method, even for delivered packets."""
    if foods.PACK_RE.search(text) or foods.PRICE_RE.search(text):
        return "packaged"
    if SUPPLEMENT.search(text):
        return "supplement"
    if PRODUCT.search(text) and not re.search(r"\bcooked maggi\b", text, re.I):
        return "packaged"
    if re.search(r"\b(?:swiggy|zomato|delivery|takeaway|take[ -]?out|delivered|ordered)\b", text, re.I):
        return "takeaway"
    if re.search(r"\b(?:restaurant|dine[ -]?in|mcdonald['’]?s|domino['’]?s|kfc)\b", text, re.I):
        return "restaurant"
    if re.search(r"\b(?:sausages?|nuggets?|frozen|cheese slices?)\b", text, re.I):
        return "processed"
    if re.search(r"\b(?:milk|coffee|tea|chai|juice|shakes?|latte|beer|wine|whisky|smoothie)\b", text, re.I):
        return "beverage"
    if re.search(r"\b(?:raw|apples?|bananas?|eggs?|almonds?|fruit|cashews?)\b", text, re.I):
        return "whole"
    return "home"


def grams(match):
    return float(match[1]) * (1000 if match[2].lower() == "kg" else 1)


def clean_description(text):
    text = re.sub(r"^(?:please\s+)?(?:i\s+)?(?:just\s+)?"
                  r"(?:(?:log|add|track|record|had|ate|drank|consumed|took)\b\s*)?(?:my\s+)?"
                  r"(?:meals?\s*:\s*)?", "", text, flags=re.I)
    return re.sub(r"^(?:a|an)\s+", "1 ", text, flags=re.I).strip()


def _label(food, name, label):
    if label:
        kcal, p, c, f = label
        if not 0 < kcal <= 1000 or p + c + f > 105:
            raise NeedDetail("Please check the per 100 g label values (kcal, P, C, F).", "label")
        return dict(name=name, serving="100 g", calories=kcal, protein_g=p, carbs_g=c, fats_g=f)
    # The Maggi catalogue row describes cooked noodles. Some brand aliases
    # point to generic foods, which are not the product's nutrition label.
    if (not food or not re.search(r"\d\s*(kg|g)\b", food["serving"], re.I)
            or re.search(r"\bcooked\b", food["name"], re.I)
            or (re.search(r"\b(?:lay['’]?s|parle[ -]?g|cadbury)\b", name, re.I)
                and food["name"] in {"Potato chips", "Biscuit, marie", "Milk chocolate"})):
        raise NeedDetail(f"What does the {name} label say per 100 g? "
                         "Reply with kcal, protein, carbs and fat like “420 kcal 8p 65c 14f”.", "label")
    return food


def product_item(text, *, weight=None, total=False, label=None, estimate=None):
    """Resolve one product. Explicit serving, piece and packet sizes never substitute for each other."""
    price = foods.PRICE_RE.search(text)
    desc = foods.PRICE_RE.sub(" ", text)
    desc = re.sub(r"(?<=\d)\s*[x×]\s*(?=\d|pack|pkt)", " × ", desc, flags=re.I)
    pack = foods.PACK_RE.search(desc)
    unit_match = COUNT.search(desc)
    masses = list(MASS.finditer(desc))
    if (len(foods.PRICE_RE.findall(text)) > 1 or len(masses) > 1 or (pack and unit_match)
            or re.search(r"[-−]\s*\d|\d\s*/\s*\d", desc)
            or re.search(r"\d\s*(?:ml|litres?|l)\b", desc, re.I)):
        raise NeedDetail(f"Please give the product name and total grams eaten for “{text}”.", "replace")
    bare = COUNT.sub(" ", foods.PACK_RE.sub(" ", MASS.sub(" ", desc)))
    numbers = re.findall(NUMBER, bare)
    if len(numbers) > 1 or (numbers and not 0 < float(numbers[0]) <= 50):
        raise NeedDetail(f"Please check the count and total grams for “{text}”.", "replace")
    count = float(numbers[0]) if numbers else None
    name = re.sub(rf"{NUMBER}|\b(?:of|each|per|total|in|net|weight|x|some|packaged|a|an)\b|[()×]", " ", bare,
                  flags=re.I)
    name = " ".join(name.split()).strip(" :-")
    if not name:
        raise NeedDetail("Which brand and product did you eat, and how many grams?", "replace")
    food = foods.product_food(name)
    unit = None
    if unit_match:
        word = unit_match[0].lower()
        unit = "serving" if word.startswith("serv") else "scoop" if word.startswith("scoop") else "piece"
    elif pack or price:
        unit = "packet"
    elif count and re.search(r"\b(?:biscuits?|cookies?)\b", name, re.I):
        unit = "piece"

    if masses and weight is None:
        weight = grams(masses[0])
        total = bool(re.search(r"\b(?:total|altogether|combined)\b", text, re.I))
        if count and count != 1 and not total and not re.search(
                rf"\b(?:each|per)\b|[x×]\s*{NUMBER}|{NUMBER}\s*(?:g|grams?)\s*(?:{foods.PACK_RE.pattern})",
                text, re.I):
            raise NeedDetail(f"Is {weight:g} g for {name} per {unit or 'item'} or total? "
                             f"Reply “{weight:g} g each” or “{weight:g} g total”.", "weight")
    if unit and not count and not total:
        # Singular "a packet" or "₹10 packet" is one. Plural without
        # a count is ambiguous, as is a price by itself.
        marker = pack or unit_match
        if not marker or marker[0].lower().endswith("s"):
            if weight is None or marker:
                raise NeedDetail(f"How many {unit}s of {name} did you eat, or how many grams total?", "count")
        count = 1
    if not unit and count and not total:
        raise NeedDetail(f"Did you mean {count:g} packets, pieces or servings of {name}? "
                         "You can also give the total grams.", "unit")
    inferred = None
    if unit == "packet" and price:
        rupees = re.search(NUMBER, price[0])[0].removesuffix(".00")
        if re.fullmatch(r"lay['’]?s(?: (?:potato )?chips)?", name, re.I) and rupees in {"5", "10", "20"}:
            raise NeedDetail("Which Lay’s flavour did you have? For example, Magic Masala or Classic Salted.",
                             "flavour")
        key = f"packet ₹{rupees}"
        # Freeze the quoted value across turns, even if the listing refreshes.
        # User-supplied grams (including corrections) always take precedence.
        configured = (food.get("unit_grams") or {}).get(key) if food else None
        if configured and estimate is None:
            if weight is None:
                weight = configured
        else:
            match = packet_lookup.lookup(name, rupees, refresh=weight is None and estimate is None)
            if match:
                listed_weight, food = match
                if weight is None:
                    weight = estimate or listed_weight
                    inferred = {"grams": weight, "mrp": rupees}
    if weight is None and unit and food:
        sizes = food.get("unit_grams") or {}
        if unit == "piece":
            weight = sizes.get("piece") or foods._own_piece_grams(food, sizes)
            if not weight and re.match(r"1\s+piece\b", food["serving"], re.I):
                weight = foods._serving_grams(food["serving"])
        elif unit in {"serving", "scoop"}:
            weight = sizes.get(unit)
            if not weight and re.match(rf"1\s+{unit}\b", food["serving"], re.I):
                weight = foods._serving_grams(food["serving"])
        # Generic packet defaults (e.g. 150 g for all biscuits) do not
        # establish which pack was eaten. Require a specific labelled size.
        elif not price and re.match(r"1\s+(?:pack|packet)\b", food["serving"], re.I):
            weight = foods._serving_grams(food["serving"])
    if not isinstance(weight, (int, float)):
        if not unit:
            raise NeedDetail(f"How much {name} did you have? Give the grams or a count with its unit.")
        tag = "₹" + re.search(NUMBER, price[0])[0] + " " if price else ""
        raise NeedDetail(f"How many grams were in each {tag}{unit} of {name}? "
                         "Give grams each or grams total.", "weight")
    amount = weight if total or not unit else weight * count
    if not 0 < amount <= 2000:
        raise NeedDetail(f"Please check the total grams of {name}.", "weight")
    food = _label(food, name, label)
    values = foods.compute_meal_from_catalogue(food, amount, "g")
    if not values or values["calories"] > foods.MEAL_ENTRY_CALORIE_CAP:
        raise NeedDetail(f"Please check the total grams of {name} before logging.", "weight")
    portion = f"{amount:g} g"
    if unit and count:
        detail = f"{count:g} {unit}{'s' if count != 1 else ''}"
        if not total:
            detail += f" × {weight:g} g"
        portion = f"{portion} ({detail})"
    if inferred:
        portion = "~" + portion
    return {"name": food["name"][:60], "portion": portion[:40],
            **({"packet_estimate": inferred} if inferred else {}),
            **{k: values[k] for k in ("calories", "protein", "carbs", "fats")}}
