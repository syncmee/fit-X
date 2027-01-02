"""Siri and MCP use the same key, transaction and nutrition rules."""
from datetime import datetime
from hashlib import sha256
from unittest.mock import patch

from flask import template_rendered

from app.admin import seed_staple_foods_from_csv
from app.dashboard import SIRI_ORIGIN
from app.extensions import db
from app.models import CoachMessage, IdempotencyKey, MealEntry, User, VoiceKey
from tests.base import AppContextTestCase, make_user


class VoiceTest(AppContextTestCase):
    def setUp(self):
        super().setUp()
        self.app.config.update(GEMINI_API_KEY="", GROQ_API_KEY="")
        self.uid = make_user(self.app, tz_offset_minutes=-330, macro_protein_override=120,
                             macro_carbs_override=230, macro_fats_override=70)
        seed_staple_foods_from_csv()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.uid)
            session["_csrf_token"] = "csrf"
        self.key = self.change_key("generate").json["key"]
        self.auth = {"Authorization": "Bearer " + self.key}

    def change_key(self, action):
        return self.client.post("/settings/voice-key", data={"action": action, "csrf_token": "csrf"})

    def log(self, text="5 chicken steamed momos", key="one"):
        return self.client.post("/api/v1/food", json={"text": text},
                                headers={**self.auth, "Idempotency-Key": key})

    def today(self):
        return self.client.get("/api/v1/today", headers=self.auth)

    def rpc(self, method, params=None, **extra):
        return self.client.post("/mcp", headers={**self.auth, **extra}, json={
            "jsonrpc": "2.0", "id": 5, "method": method, "params": params or {},
        })

    def test_only_bearer_and_key_lifecycle(self):
        self.assertEqual(self.client.get("/api/v1/today?key=" + self.key).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/food", json={}).status_code, 401)
        self.assertEqual(self.client.post("/mcp", headers={"Authorization": "Bearer bad"}).status_code, 401)
        self.assertEqual(self.client.post("/settings/voice-key", data={"action": "revoke"}).status_code, 302)
        self.assertEqual(self.today().status_code, 200)
        self.assertNotEqual(db.session.get(VoiceKey, self.uid).digest, self.key)
        self.assertNotIn(self.key, self.client.get("/dashboard").text)
        response = self.change_key("generate")
        self.assertTrue(response.cache_control.no_store)
        self.assertEqual(self.today().status_code, 401)
        self.auth = {"Authorization": "Bearer " + response.json["key"]}
        self.assertEqual(self.today().status_code, 200)
        self.change_key("revoke")
        self.assertEqual(self.log().status_code, 401)
        self.assertEqual(self.rpc("tools/list").status_code, 401)
        self.assertIsNone(db.session.get(VoiceKey, self.uid))

    def test_one_siri_setup_with_both_actions_before_and_after_key_changes(self):
        for action in ("revoke", "generate"):
            key = self.change_key(action).json["key"]
            html = self.client.get("/dashboard").text
            options = html.split('id="siriShortcut"', 1)[1].split("</div>", 1)[0]
            self.assertEqual(options.count('class="siri-option '), 2)
            self.assertEqual(options.count("<svg"), 2)
            self.assertEqual(options.count("Add to Siri"), 1)
            self.assertEqual(options.count("download="), 1)
            self.assertEqual(options.count('download="Fit-X.shortcut"'), 1)
            self.assertIn("Log Food", options)
            self.assertIn("Calories Left", options)
            self.assertNotIn("<input", options)
            self.assertNotIn("contenteditable", options)
            self.assertNotIn("<summary", options)
            if key:
                self.assertNotIn(key, html)
        response = self.client.post("/settings/voice-key", data={"action": "edit", "csrf_token": "csrf"})
        self.assertEqual(response.status_code, 400)

    def test_signed_siri_download_is_shared_and_warns_about_local_keys(self):
        self.assertIn("Local keys", self.client.get("/dashboard").text)
        self.app.config["SITE_URL"] = SIRI_ORIGIN
        with self.client.session_transaction(base_url=SIRI_ORIGIN) as session:
            session["_user_id"] = str(self.uid)
        html = self.client.get("/dashboard", base_url=SIRI_ORIGIN).text
        self.assertEqual(html.count("Add to Siri"), 1)
        self.assertIn("paste your key once", html)
        self.assertIn("Hey Siri, Fit-X", html)
        self.assertNotIn("Local keys", html)
        self.assertIn("/static/shortcuts/Fit-X.shortcut", html)
        with self.client.get("/static/shortcuts/Fit-X.shortcut") as response:
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(b"AEA1"))

    def test_cookie_cannot_select_user_and_suspension_blocks_access(self):
        other = make_user(self.app, "second")
        # Keep the signed-in browser, but use the second user's API key.
        token = "fitx_" + "X" * 43
        db.session.add(VoiceKey(user_id=other, digest=sha256(token.encode()).hexdigest()))
        db.session.commit()
        self.log()
        self.auth = {"Authorization": "Bearer " + token}
        self.assertEqual(self.today().json["eaten"]["calories"], 0)
        self.assertEqual(self.log().status_code, 200)
        self.assertEqual({m.user_id for m in MealEntry.query.all()}, {self.uid, other})
        db.session.get(User, other).status = "suspended"
        db.session.commit()
        self.assertEqual(self.today().status_code, 401)

    def test_local_time_and_dashboard_parity(self):
        now = datetime(2027, 1, 2, 14)
        with patch("app.voice.user_now", return_value=now), patch("app.dashboard.user_now", return_value=now):
            result = self.log().json
            self.assertEqual(result["calories"], 231)
            self.assertEqual(result["items"][0]["meal_type"], "lunch")
            self.assertIn("1769", result["spoken_reply"])
            self.log("5 chicken steamed momos for dinner", "two")
            self.assertEqual(MealEntry.query.order_by(MealEntry.id.desc()).first().meal_type, "dinner")
            totals = self.today().json
            self.assertEqual(totals["left"]["protein"], 96)
            rendered = {}

            def capture(sender, template, context, **kwargs):
                rendered.update(context)

            with template_rendered.connected_to(capture, self.app):
                self.client.get("/dashboard")
            self.assertEqual(totals["eaten"], rendered["today_totals"])
            self.assertEqual(totals["left"]["calories"], rendered["intake_remaining"])
            self.assertEqual(CoachMessage.query.count(), 0)

    def test_0430_local_rollover(self):
        with patch("app.timeutil.datetime", wraps=datetime) as clock:
            clock.utcnow.return_value = datetime(2027, 1, 1, 22, 59)
            self.assertEqual(self.log().json["items"][0]["meal_type"], "breakfast")
            self.assertEqual(self.today().json["eaten"]["calories"], 231)
            clock.utcnow.return_value = datetime(2027, 1, 1, 23)
            self.assertEqual(self.today().json["eaten"]["calories"], 0)

    def test_personalized_target_and_multi_item_logging(self):
        user = db.session.get(User, self.uid)
        user.age, user.height, user.weight = 30, 180, 80
        user.gender, user.activity_level, user.goal = "male", "sedentary", "maintain"
        db.session.commit()
        self.assertEqual(self.today().json["left"]["calories"], 2136)
        result = self.log("5 chicken momos and 5 veg momos for dinner").json
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual({row["meal_type"] for row in result["items"]}, {"dinner"})
        self.assertEqual(result["calories_left"], 2136 - result["calories"])
        self.assertEqual(self.today().json["left"]["calories"], result["calories_left"])

    def test_food_lookup_omits_chat_and_profile(self):
        self.app.config.update(GEMINI_API_KEY="test", GROQ_API_KEY="test")
        with patch("app.coach.providers._SESSION.post") as post, \
             patch("app.coach.prompt.recent_history") as history, \
             patch("app.coach.prompt.build_system_prompt") as profile:
            post.return_value.status_code = 500
            self.assertEqual(self.log("100 g zorbo").status_code, 422)
            # Exact lookup, then the portion estimate, on each provider.
            self.assertEqual(post.call_count, 4)
            history.assert_not_called()
            profile.assert_not_called()
            self.assertEqual(MealEntry.query.count(), 0)

    def test_invalid_or_unresolved_meals_leave_nothing(self):
        for text in ("5 chicken momos and 100 g xyzzy", "5 chicken momos and 1 workout",
                     "weight 85 kg", "delete 5 chicken momos", "momos", "2 glasses water",
                     "300 kcal", "xyzzy 500 kcal", "", None, 55, "A" * 501):
            with self.subTest(text=text):
                self.assertIn(self.log(text).status_code, (400, 422))
        self.assertEqual(self.client.post("/api/v1/food", json={"text": "2 eggs"},
                                          headers=self.auth).status_code, 400)
        self.assertEqual(MealEntry.query.count(), 0)
        self.assertEqual(IdempotencyKey.query.count(), 0)
        self.assertEqual(self.log().status_code, 200)

    def test_ai_fallback_sees_no_user_and_only_saves_food(self):
        self.app.config.update(GEMINI_API_KEY="test", GROQ_API_KEY="test")
        actions = [{"type": "log_meal", "name": "Zorbo", "quantity": 100, "unit": "g",
                    "calories": 155, "protein": 5, "carbs": 20, "fats": 6},
                   {"type": "log_weight", "weight": 99}]
        with patch("app.coach.providers.gemini_generate", side_effect=TimeoutError) as gemini, \
             patch("app.coach.providers.groq_generate", return_value={"actions": actions}) as groq:
            result = self.log("100 g zorbo").json
            self.assertEqual(result["calories"], 155)
            self.assertIsNone(gemini.call_args.args[0])
            self.assertIsNone(groq.call_args.args[0])
            self.assertIsNone(db.session.get(User, self.uid).weight)
            self.assertEqual(MealEntry.query.count(), 1)
            self.assertEqual(self.log("100 g zorbo").status_code, 409)
            groq.assert_called_once()

    def test_failed_save_rolls_back_request_id(self):
        with patch("app.voice.update_challenges", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.log()
        db.session.rollback()
        self.assertEqual(self.log().status_code, 200)
        self.assertEqual(MealEntry.query.count(), 1)

    def test_mcp_initialize_list_call_and_cross_transport_retry(self):
        self.assertEqual(self.client.get("/mcp", headers=self.auth).status_code, 405)
        response = self.rpc("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(response.json["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.rpc("ping", Origin="https://invalid.example").status_code, 403)
        self.assertEqual(self.rpc("ping", **{"MCP-Protocol-Version": "unknown"}).status_code, 400)
        tools = self.rpc("tools/list").json["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {"get_today", "log_food"})
        self.assertIn("error", self.rpc("tools/call", {"name": "delete_food"}).json)
        params = {"name": "log_food", "arguments": {"text": "5 chicken momos", "idempotency_key": "one"}}
        notif = self.client.post("/mcp", headers=self.auth,
                                 json={"jsonrpc": "2.0", "method": "tools/call", "params": params})
        self.assertEqual(notif.status_code, 202)
        self.assertEqual(MealEntry.query.count(), 0)
        result = self.rpc("tools/call", params).json["result"]["structuredContent"]
        self.assertEqual(result["calories"], 231)
        self.assertEqual(self.log().status_code, 409)
        self.assertTrue(self.rpc("tools/call", params).json["result"]["isError"])
        totals = self.rpc("tools/call", {"name": "get_today"}).json["result"]["structuredContent"]
        self.assertEqual(totals, self.today().json)
        self.assertEqual(MealEntry.query.count(), 1)

    def test_rate_limit_shared_across_transports_per_key(self):
        for _ in range(30):
            self.assertEqual(self.today().status_code, 200)
        self.assertEqual(self.rpc("tools/list").status_code, 429)
        self.assertEqual(self.log().status_code, 429)
        self.auth = {"Authorization": "Bearer " + self.change_key("generate").json["key"]}
        self.assertEqual(self.today().status_code, 200)
