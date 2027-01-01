"""Product-specific Indian MRP lookups. No chat text leaves the app."""
from __future__ import annotations

import json
import re
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

from flask import current_app
import requests


_PRODUCTS = json.loads((Path(__file__).parent / "data" / "indian_packets.json").read_text(encoding="utf-8"))
_INDEX = {alias: product for product in _PRODUCTS for alias in product["aliases"]}
_LOCK = Lock()
_CACHE = {}  # Bounded by the configured retailer pages, per worker.


def _parse_listing(html, title):
    """Read the selected pack only, excluding sale prices and related products."""
    heading = re.search(r"<h1>\s*([^<>]{1,150})\s*</h1>", html, re.I)
    if not heading:
        return None
    pack = re.fullmatch(re.escape(title) + r"\s+(\d{1,3})\s*g", heading[1].strip(), re.I)
    mrp = re.search(r"<h4>\s*MRP\*?\s*<span>₹</span>\s*(\d+)(?:\.00)?\s*<",
                    html[heading.end():heading.end() + 16000], re.I)
    if not pack or not mrp or not 0 < int(pack[1]) <= 500:
        return None
    return mrp[1], int(pack[1])


def _refresh(product):
    url = product["source"]
    listing = None
    try:
        # Only fixed catalogue URLs are requested. Never follow redirects or
        # interpolate a food description into a URL.
        with requests.get(url, timeout=(4, 5), stream=True, allow_redirects=False) as response:
            if response.status_code == 200:
                body = bytearray()
                for block in response.iter_content(16384):
                    body.extend(block)
                    if len(body) >= 256 * 1024:
                        break
                listing = _parse_listing(body.decode("utf-8", errors="replace"), product["listing"])
    except requests.RequestException:
        return
    if listing:
        with _LOCK:
            _CACHE[url] = (monotonic() + 86400, listing)


def _cached_listing(product):
    # Serve the checked-in estimate right away. One revalidation per URL per
    # worker per day, with a 15-minute cooldown when the retailer is offline.
    url = product["source"]
    with _LOCK:
        expiry, value = _CACHE.get(url, (0, None))
        if monotonic() >= expiry:
            _CACHE[url] = (monotonic() + 900, value)
            try:
                Thread(target=_refresh, args=(product,), daemon=True).start()
            except RuntimeError:
                # Workers can stop accepting new threads during shutdown.
                return value
        return value


def lookup(name, mrp, *, refresh=True):
    """Match a complete product alias and price, never a similar flavour or a different MRP."""
    key = re.sub(r"[\s'’.-]", "", name.casefold())
    product = _INDEX.get(key)
    if key.startswith("kellogg"):
        product = _INDEX.get(re.sub(r"^kelloggs?", "", key))
        if product and not product["name"].startswith("Kellogg"):
            return None
    if not product or mrp not in product["grams_by_mrp"]:
        return None
    weight = product["grams_by_mrp"][mrp]
    if refresh and product.get("listing") and not current_app.testing:
        live = _cached_listing(product)
        if live:
            price, weight = live
            if price != mrp:
                return None
    return weight, dict(name=product["name"], serving="100 g", **product["per_100g"])
