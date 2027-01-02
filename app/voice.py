"""Personal key management, Siri requests and the shared food-only operations."""
import hashlib
import json
import re
import secrets

from flask import Blueprint, current_app, g, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import select

from .challenges import update_challenges
from .dashboard import (_claim_idempotency_key, _get_meal_entries_between, _sum_meal_entries,
                        dashboard_bp, nutrition_targets)
from .extensions import db, limiter
from .meal_preview import voice_food_rows
from .models import IdempotencyKey, MealEntry, User, VoiceKey
from .timeutil import day_bounds, user_now

voice_bp = Blueprint("voice", __name__)
MAX_TEXT = 500
REQUEST_ID = r"^[a-zA-Z0-9._:-]{1,58}$"


def _digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _bearer_digest():
    auth = request.headers.get("Authorization", "")
    match = re.fullmatch(r"Bearer (fitx_[A-Za-z0-9_-]{43})", auth, re.IGNORECASE | re.ASCII)
    return _digest(match[1]) if match else None


@dashboard_bp.post("/settings/voice-key")
@login_required
def settings_voice_key():
    action = request.form.get("action")
    record = db.session.get(VoiceKey, current_user.id)
    key = None
    if action == "generate":
        key = "fitx_" + secrets.token_urlsafe(32)
        if record is None:
            record = VoiceKey(user_id=current_user.id)
            db.session.add(record)
        record.digest = _digest(key)
    elif action == "revoke":
        if record:
            db.session.delete(record)
    else:
        return jsonify(error="Choose generate or revoke."), 400
    db.session.commit()
    return jsonify(key=key), 200, {"Cache-Control": "no-store"}


def _error(message, status):
    return {"error": message, "spoken_reply": message}, status


@voice_bp.before_request
def authorize():
    # The supported clients do not need cross-origin browser access.
    origin = request.headers.get("Origin")
    if origin is not None and origin != current_app.config["SITE_URL"]:
        return _error("Origin not allowed.", 403)
    if limiter is None:
        return _error("Rate limiting unavailable.", 503)
    digest = _bearer_digest()
    g.voice_user = digest and db.session.scalar(
        select(User).join(VoiceKey).where(
            VoiceKey.digest == digest, User.status == "active", User.onboarding.is_(True)
        )
    )
    if not g.voice_user:
        return _error("Check your Fit-X access key.", 401)
    if request.content_length and request.content_length > 16384:
        return _error("Request too large.", 413)


if limiter is not None:
    limiter.shared_limit("30 per minute", scope="voice",
                         key_func=lambda: _bearer_digest() or request.remote_addr)(voice_bp)


@voice_bp.errorhandler(429)
def limit_exceeded(_exc):
    return _error("Too many requests. Please wait a minute.", 429)


@voice_bp.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store"
    if response.status_code == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


def _totals(user, now):
    eaten = _sum_meal_entries(_get_meal_entries_between(user, *day_bounds(now)))
    calories, macros = nutrition_targets(user)
    targets = {"calories": calories["target"], **macros}
    left = {key: max(0, target - eaten[key]) for key, target in targets.items()}
    return {"eaten": eaten, "left": left}


@voice_bp.get("/api/v1/today")
def today():
    user = g.voice_user
    totals = _totals(user, user_now(user))
    return {**totals, "spoken_reply": (
        f"You've eaten {totals['eaten']['calories']} calories. {totals['left']['calories']} left."
    )}


def log_food(text, request_id):
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT or "\x00" in text:
        return _error(f"Describe your food and portion in up to {MAX_TEXT} characters.", 400)
    if not isinstance(request_id, str) or not re.fullmatch(REQUEST_ID, request_id):
        return _error("Supply an Idempotency-Key for this meal.", 400)
    user = g.voice_user
    token = "voice:" + request_id
    duplicate = _error("This request was already processed. Nothing added.", 409)
    # Skip external lookups on retries. The unique insert below handles concurrent requests.
    if db.session.scalar(select(IdempotencyKey.id).filter_by(user_id=user.id, key=token)):
        return duplicate
    now = user_now(user)
    try:
        rows = voice_food_rows(text.strip(), now)
    except OverflowError:
        return _error("Nothing logged. Check the portion size.", 422)
    except ValueError as exc:
        return _error(f"Nothing logged. {exc}", 422)

    if _claim_idempotency_key(user, token) != "claimed":
        return duplicate
    for row in rows:
        db.session.add(MealEntry(**row, user=user, logged_at=now))
    update_challenges(user, {"kind": "meal", "at": now})
    left = _totals(user, now)["left"]["calories"]
    db.session.commit()
    calories = sum(row["calories"] for row in rows)
    # Speak food names only; portions stay on the dashboard.
    foods = ", ".join(row["name"].split(" · ")[0] for row in rows)
    return {"items": rows, "calories": calories, "calories_left": left,
            "spoken_reply": f"Logged {foods}, about {calories} calories. {left} left."}, 200


@voice_bp.post("/api/v1/food")
def food():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"text"}:
        return _error("Send only a food description in the text field.", 400)
    return log_food(data["text"], request.headers.get("Idempotency-Key"))


# Stateless Streamable HTTP. Both clients use JSON responses, without an SSE stream.
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
TOOLS = [
    {
        "name": "get_today",
        "description": "Read today's Fit-X calories and macros eaten and remaining.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "log_food",
        "description": "Add food the user ate. Include portions. Use a new UUID for each meal "
                       "and reuse that same UUID when retrying.",
        "inputSchema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "text": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT},
                "idempotency_key": {"type": "string", "pattern": REQUEST_ID},
            },
            "required": ["text", "idempotency_key"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    },
]


@voice_bp.post("/mcp")
def mcp():
    if request.headers.get("MCP-Protocol-Version", "2025-03-26") not in VERSIONS:
        return _error("Unsupported MCP protocol version.", 400)
    body = request.get_json(silent=True)
    envelope = {"jsonrpc": "2.0", "id": None}

    def error(code, message):
        return {**envelope, "error": {"code": code, "message": message}}

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or "result" in body or "error" in body:
        return error(-32600, "Invalid request"), 400
    method = body.get("method")
    if not isinstance(method, str):
        return error(-32600, "Invalid method"), 400
    if "id" not in body:
        # A notification must never perform a write.
        return "", 202
    if type(body["id"]) not in (int, str):
        return error(-32600, "Invalid request ID"), 400
    envelope["id"] = body["id"]
    params = body.get("params", {})
    if not isinstance(params, dict):
        return error(-32602, "Invalid parameters")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                  "serverInfo": {"name": "fit-x", "version": "1.0.0"}, "capabilities": {"tools": {}}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(args, dict):
            return error(-32602, "Invalid tool arguments")
        if name == "get_today" and not args:
            data = today()
        elif name == "log_food" and set(args) == {"text", "idempotency_key"}:
            data, status = log_food(args["text"], args["idempotency_key"])
            if status != 200:
                result = {"isError": True, "content": [{"type": "text", "text": data["error"]}]}
                return {**envelope, "result": result}
        else:
            return error(-32602, "Unknown tool or invalid arguments")
        result = {"structuredContent": data, "content": [{"type": "text", "text": json.dumps(data)}]}
    else:
        return error(-32601, "Method not found")
    return {**envelope, "result": result}
