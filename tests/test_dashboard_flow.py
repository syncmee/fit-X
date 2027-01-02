"""Regression coverage for local dashboard windows and confirm-before-write meals."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from flask import template_rendered

from app.extensions import db
from app.models import CoachMessage, MealEntry, ScheduledWorkout, User, WaterLog, WeightLog
from app.security import generate_idempotency_key
from tests.base import AppContextTestCase, make_user


class DashboardFlowTest(AppContextTestCase):
    monday = datetime(2026, 12, 21, 4, 30)
    now = monday + timedelta(days=3, hours=4)

    def setUp(self):
        super().setUp()
        self.app.config.update(GEMINI_API_KEY="", GROQ_API_KEY="")
        self.uid = make_user(self.app, weight=76, macro_protein_override=120,
                             macro_carbs_override=240, macro_fats_override=70)
        self.user = db.session.get(User, self.uid)
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(self.uid)
            session["_csrf_token"] = "test-token"

    def submit(self, path, **data):
        return self.client.post(path, data=data, headers={
            "X-CSRFToken": "test-token", "X-Requested-With": "fetch",
        })

    def dashboard(self, now=None):
        rendered = {}

        def capture(sender, template, context, **kwargs):
            rendered.update(context)

        with template_rendered.connected_to(capture, self.app), patch(
            "app.dashboard.user_now", return_value=now or self.now
        ):
            response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        return rendered, response.get_data(as_text=True)

    def test_only_explicit_false_clears_macros(self):
        def macros():
            db.session.refresh(self.user)
            return (self.user.macro_protein_override, self.user.macro_carbs_override,
                    self.user.macro_fats_override)

        self.assertEqual(self.submit("/settings/profile", height="174").status_code, 200)
        self.assertEqual(macros(), (120, 240, 70))
        self.assertEqual(self.user.height, 174)
        self.submit("/settings/profile", macro_overrides_enabled="invalid")
        self.assertEqual(macros(), (120, 240, 70))
        self.assertEqual(self.submit("/settings/profile", macro_overrides_enabled="false").status_code, 200)
        self.assertEqual(macros(), (None, None, None))

    def test_one_completed_out_of_one_and_empty_week(self):
        context, _ = self.dashboard()
        self.assertEqual(context["weekly_workout_count"], 0)
        db.session.add(ScheduledWorkout(user_id=self.uid, title="Run", status="completed",
                                        scheduled_for=self.monday))
        db.session.commit()
        context, html = self.dashboard()
        self.assertEqual(context["week_activity"]["done_count"], 1)
        self.assertEqual(context["weekly_workout_count"], 1)
        self.assertRegex(html, r"1\s*/\s*1 done")

    def test_week_uses_half_open_monday_window(self):
        for when, status in [(self.monday - timedelta(minutes=1), "completed"),
                             (self.monday, "scheduled"),
                             (self.monday + timedelta(days=7, minutes=-1), "completed"),
                             (self.monday + timedelta(days=7), "completed")]:
            db.session.add(ScheduledWorkout(user_id=self.uid, title="Run", status=status,
                                            scheduled_for=when))
        db.session.commit()
        context, _ = self.dashboard()
        self.assertEqual(context["weekly_workout_count"], 2)
        self.assertEqual(context["week_activity"]["done_count"], 1)
        self.assertEqual(context["week_activity"]["minutes"][-1], 60)

        strip = context["week_strip"]
        self.assertEqual([day["date_label"] for day in strip], [str(d) for d in range(21, 28)])
        self.assertEqual(strip[0]["state"], "planned")
        self.assertEqual(strip[-1]["state"], "done")
        self.assertEqual(strip[-1]["title"], "Run")
        self.assertTrue(all(day["extra_count"] >= 0 for day in strip))

    def test_daily_means_and_sparse_average_at_rollover(self):
        today = self.now.replace(hour=4, minute=30)
        for when, weight in [(today - timedelta(days=6, minutes=1), 99),
                             (today - timedelta(days=6), 70),
                             (today, 80), (today + timedelta(hours=1), 84)]:
            db.session.add(WeightLog(user_id=self.uid, date=when, weight=weight))
        db.session.commit()
        context, _ = self.dashboard()
        self.assertEqual(context["trend_avg"], 76)
        self.assertEqual(context["weight_values"], [99, 70, 82])
        self.assertEqual(context["weight_dates"], ["2026-12-17", "2026-12-18", "2026-12-24"])
        self.assertEqual(context["fit_today"], "2026-12-24")
        context, _ = self.dashboard(today + timedelta(days=7))
        self.assertIsNone(context["trend_avg"])

    def test_net_skips_empty_days_and_follows_rollover(self):
        self.user.created_at = self.monday + timedelta(days=1)
        db.session.add(MealEntry(user_id=self.uid, name="Dinner", calories=550,
                                 logged_at=self.monday + timedelta(days=2, minutes=-1)))
        db.session.commit()
        from app.dashboard import _build_week_net
        _, values = _build_week_net(self.user, self.now, 2000)
        self.assertEqual(values, [None, -1450, None, None, None, None, None])

    def test_yesterday_includes_repeated_items_only_for_this_user_slot_and_fit_day(self):
        other = make_user(self.app, name="other")
        start = self.monday - timedelta(days=1)
        tick = timedelta(seconds=1)
        for uid, slot, when, calories in [
            (self.uid, "breakfast", start - tick, 10),
            (self.uid, "breakfast", start, 110),
            (self.uid, "breakfast", self.monday - tick, 110),
            (self.uid, "breakfast", self.monday, 20),
            (self.uid, "lunch", start, 30),
            (other, "breakfast", start, 40),
        ]:
            db.session.add(MealEntry(user_id=uid, meal_type=slot, logged_at=when,
                                     name="Oats · 30 g", calories=calories, protein=4))
        db.session.commit()
        with patch("app.dashboard.user_now", return_value=self.monday):
            response = self.client.get("/meals/search?yesterday=breakfast")
            self.assertTrue(response.cache_control.private)
            self.assertTrue(response.cache_control.no_store)
            item = dict(name="Oats", portion="30 g", calories=110, protein=4, carbs=0, fats=0)
            self.assertEqual(response.get_json()["items"], [item, item])
            self.assertEqual(self.client.get("/meals/search?yesterday=dinner").get_json()["items"], [])
        self.assertEqual(MealEntry.query.count(), 6)

    def test_yesterday_rejects_invalid_or_oversize_requests_without_partial_results(self):
        for query in ("", "invalid", "snack&q=apple"):
            response = self.client.get("/meals/search?yesterday=" + query)
            self.assertEqual(response.status_code, 400)
        for _ in range(13):
            db.session.add(MealEntry(user_id=self.uid, logged_at=self.now - timedelta(days=1),
                                     name="Apple", meal_type="snack", calories=80))
        db.session.commit()
        with patch("app.dashboard.user_now", return_value=self.now):
            response = self.client.get("/meals/search?yesterday=snack")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("items", response.get_json())

    def test_dashboard_primary_action_follows_local_day_and_logged_progress(self):
        tomorrow = self.monday + timedelta(days=1)
        session = ScheduledWorkout(user_id=self.uid, title="Cycle", status="scheduled",
                                   scheduled_for=tomorrow)
        db.session.add(session)
        db.session.commit()
        context, html = self.dashboard(self.monday)
        self.assertEqual(context["today_action"], "meal")
        self.assertEqual(html.count('id="todayAction"'), 1)
        self.assertIn('data-action="meal"', html)
        for control in ("voiceMeal", "voiceCoach", "yesterdayMeals", "chatLauncher"):
            self.assertEqual(html.count(f'id="{control}"'), 1)
        self.assertNotIn("No data in this period", html)
        session.scheduled_for = tomorrow - timedelta(seconds=1)
        db.session.commit()
        self.assertEqual(self.dashboard(self.monday)[0]["today_action"], "workout")
        session.status = "completed"
        db.session.add(MealEntry(user_id=self.uid, logged_at=self.monday, name="Egg", calories=80))
        db.session.commit()
        self.assertEqual(self.dashboard(self.monday)[0]["today_action"], "water")
        db.session.add(WaterLog(user_id=self.uid, logged_at=self.monday, amount_ml=3000))
        db.session.commit()
        self.assertEqual(self.dashboard(self.monday)[0]["today_action"], "review")

    def test_meal_preview_search_and_edited_confirm_are_separate(self):
        from app.admin import seed_starter_foods
        seed_starter_foods()
        preview = self.submit("/meals/preview", text="2 eggs")
        self.assertEqual(preview.status_code, 200)
        items = preview.get_json()["items"]
        self.assertTrue(items[0]["portion"])
        self.assertGreater(items[0]["calories"], 0)
        self.assertTrue(self.client.get("/meals/search?q=eg").get_json()["items"])
        self.assertEqual(MealEntry.query.count(), 0)
        self.assertEqual(CoachMessage.query.count(), 0)
        items[0]["calories"] = 177
        payload = dict(items=json.dumps(items), meal_type="breakfast",
                       idempotency_key=generate_idempotency_key())
        self.assertTrue(self.submit("/meals/confirm", **payload).get_json()["ok"])
        self.assertEqual(self.submit("/meals/confirm", **payload).status_code, 409)
        self.assertEqual(MealEntry.query.one().calories, 177)
        self.assertEqual(self.client.get("/meals/search").get_json()["items"][0]["calories"], 177)

    def test_spoken_meal_matches_preview_and_saves_once(self):
        from app.admin import (apply_default_unit_grams, seed_food_aliases_from_json,
                               seed_food_data_fixes, seed_indian_foods_from_csv,
                               seed_staple_foods_from_csv, seed_starter_foods)
        for seed in (seed_starter_foods, seed_staple_foods_from_csv, seed_indian_foods_from_csv,
                     seed_food_aliases_from_json, apply_default_unit_grams, seed_food_data_fixes):
            seed()

        text = ("Lunch: Two glass milk, fifty grams choco fills, two roti and four "
                "manchurian balls and one katori chhole.")
        numeric = ("I had 2 glasses of milk, 50g Kellogg’s Chocos Fills, 2 rotis, "
                   "4 manchurian balls & 1 katori chhole for lunch.")
        self.app.config.update(GEMINI_API_KEY="mock")
        with patch("app.coach.providers.gemini_generate") as provider:
            items = self.submit("/meals/preview", text=text).get_json()["items"]
            equivalent = self.submit("/meals/preview", text=numeric).get_json()["items"]
            self.assertEqual(MealEntry.query.count(), 0)
            self.assertEqual([i["portion"] for i in items],
                             ["2 glasses", "50 g", "2 pieces", "4 balls (~100 g)", "1 katori"])
            self.assertEqual([i["calories"] for i in items], [298, 216, 200, 190, 246])
            self.assertEqual([i["calories"] for i in equivalent], [i["calories"] for i in items])
            payload = dict(message=text, idempotency_key=generate_idempotency_key())
            result = self.submit("/coach/message", **payload).get_json()
            self.assertEqual(result["action"], "meal_logged")
            self.assertEqual(self.submit("/coach/message", **payload).status_code, 409)
            provider.assert_not_called()

        saved = MealEntry.query.filter_by(user_id=self.uid).order_by(MealEntry.id).all()
        self.assertEqual(len(saved), 5)
        self.assertEqual(len({(row.meal_type, row.logged_at) for row in saved}), 1)
        for row, item in zip(saved, items):
            self.assertIn(item["name"], row.name)
            self.assertIn(item["portion"], row.name)
            self.assertIn(row.name, result["reply"])
            for field in ("calories", "protein", "carbs", "fats"):
                self.assertEqual(getattr(row, field), item[field])
        self.assertEqual(CoachMessage.query.count(), 2)

        confirm = dict(items=json.dumps(items), meal_type="dinner",
                       idempotency_key=generate_idempotency_key())
        self.assertTrue(self.submit("/meals/confirm", **confirm).get_json()["ok"])
        self.assertEqual(self.submit("/meals/confirm", **confirm).status_code, 409)
        self.assertEqual(MealEntry.query.filter_by(user_id=self.uid).count(), 10)

    def test_price_packet_question_is_resumed_once_across_requests(self):
        from app.admin import seed_starter_foods
        seed_starter_foods()
        initial = self.submit("/coach/message", message="2 10rs packet of chocofills and 100ml milk",
                              idempotency_key=generate_idempotency_key()).get_json()
        self.assertEqual(initial["action"], "clarification")
        self.assertIn("₹10", initial["reply"])
        self.assertIn("~34 g", initial["reply"])
        self.assertIn("breakfast", initial["reply"])
        self.assertEqual(MealEntry.query.count(), 0)
        reply = dict(message="breakfast", idempotency_key=generate_idempotency_key())
        result = self.submit("/coach/message", **reply).get_json()
        self.assertEqual(result["action"], "meal_logged")
        self.assertIn("~34 g (2 packets × 17 g)", result["reply"])
        self.assertEqual(self.submit("/coach/message", **reply).status_code, 409)
        self.assertEqual(MealEntry.query.filter_by(meal_type="breakfast").count(), 2)

    def test_coach_respects_separate_meals_and_portions(self):
        from app.admin import apply_default_unit_grams, seed_starter_foods
        seed_starter_foods()
        apply_default_unit_grams()
        examples = (
            ("Breakfast: 2 eggs and a banana, lunch: 2 rotis and 150 g chhole",
             ["breakfast", "breakfast", "lunch", "lunch"]),
            ("Two eggs for breakfast, two rotis and 150 g chole for lunch",
             ["breakfast", "lunch", "lunch"]),
            ("For breakfast I had 2 eggs, for lunch 1 roti, for dinner 2 eggs",
             ["breakfast", "lunch", "dinner"]),
        )
        for text, slots in examples:
            with self.subTest(text=text):
                before = MealEntry.query.count()
                result = self.submit("/coach/message", message=text,
                                     idempotency_key=generate_idempotency_key()).get_json()
                self.assertEqual(result.get("action"), "meal_logged", result)
                rows = MealEntry.query.order_by(MealEntry.id).all()[before:]
                self.assertEqual([row.meal_type for row in rows], slots)
                self.assertIn("2 pieces", rows[0].name)
                for row in rows:
                    self.assertIn(f"{row.meal_type.title()} · {row.name}", result["reply"])
                self.assertEqual(self.submit("/meals/preview", text=text).status_code, 400)
                self.assertEqual(MealEntry.query.count(), before + len(slots))

    def test_coach_does_not_partially_log_or_guess_intent(self):
        from app.admin import seed_starter_foods
        seed_starter_foods()
        for message in ("two eggs and xyzabc", "two eggs and 0 eggs", "two eggs and -4 eggs",
                        "two eggs and 999 eggs", "How many calories in two eggs and one roti?",
                        "I did not eat two eggs and one roti", "Can I eat two eggs?"):
            with self.subTest(message=message):
                result = self.submit("/coach/message", message=message,
                                     idempotency_key=generate_idempotency_key())
                self.assertEqual(result.status_code, 200)
                self.assertNotEqual(result.get_json()["action"], "meal_logged")
                self.assertEqual(MealEntry.query.count(), 0)

    def test_rule_coach_only_logs_completed_runs(self):
        from app.dashboard import process_coach_message

        for message in ("Did I do a 45 min run?", "I did not do a 45 min run",
                        "I plan to do a 45 min run tomorrow"):
            with self.subTest(message=message):
                process_coach_message(self.user, message, self.now)
                self.assertEqual(ScheduledWorkout.query.filter_by(status="completed").count(), 0)
        process_coach_message(self.user, "I did a 45 min run", self.now)
        workout = ScheduledWorkout.query.filter_by(status="completed").one()
        self.assertEqual((workout.title, workout.duration_minutes, workout.status),
                         ("Run", 45, "completed"))

    def test_invalid_manual_meal_does_not_consume_key(self):
        key = generate_idempotency_key()

        def meal(calories):
            return self.submit("/meals/add", name="Apple", calories=calories, idempotency_key=key)

        self.assertEqual(meal("0").status_code, 400)
        self.assertEqual(meal("100").status_code, 200)
        self.assertEqual(meal("100").status_code, 409)
        self.assertEqual(MealEntry.query.one().calories, 100)

    def test_invalid_water_can_retry_with_same_key_exactly_once(self):
        key = generate_idempotency_key()

        def water(amount):
            return self.submit("/water/add", amount_ml=amount, idempotency_key=key)

        self.assertEqual(water("0").status_code, 400)
        self.assertEqual(water("250").status_code, 200)
        self.assertEqual(water("250").status_code, 409)
        self.assertEqual(WaterLog.query.one().amount_ml, 250)

    def test_meal_confirmation_rejects_malformed_or_partial_batches(self):
        item = dict(name="Apple", portion="1 small", calories=75, protein=0, carbs=17, fats=0)
        for bad in ["not json", "[]", "null", json.dumps([item, {**item, "calories": -1}]),
                    json.dumps([item] * 13), json.dumps([item, {**item, "carbs": 1001}])]:
            with self.subTest(items=bad):
                response = self.submit("/meals/confirm", items=bad, meal_type="snack",
                                       idempotency_key=generate_idempotency_key())
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.get_json()["ok"])
                self.assertEqual(MealEntry.query.count(), 0)

    def test_meal_confirmation_requires_csrf_and_key_and_scopes_recent(self):
        other_uid = make_user(self.app, name="other")
        db.session.add(MealEntry(user_id=other_uid, name="Other meal", calories=500))
        db.session.commit()
        self.assertEqual(self.client.get("/meals/search").get_json()["items"], [])
        item = dict(name="Apple", portion="1 small", calories=75, protein=0, carbs=17, fats=0)
        payload = dict(items=json.dumps([item]), meal_type="snack")
        self.assertEqual(self.submit("/meals/confirm", **payload).status_code, 409)
        response = self.client.post("/meals/confirm", data={
            **payload, "idempotency_key": generate_idempotency_key(),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(MealEntry.query.filter_by(user_id=self.uid).count(), 0)

    def test_unmatched_food_remains_editable_when_ai_fails(self):
        self.app.config.update(GEMINI_API_KEY="dummy", GROQ_API_KEY="dummy")
        with patch("app.meal_preview.providers.gemini_generate", side_effect=TimeoutError) as primary, \
                patch("app.meal_preview.providers.groq_generate", side_effect=TimeoutError) as secondary:
            response = self.submit("/meals/preview", text="xyzabc")
        items = response.get_json()["items"]
        self.assertEqual((items[0]["name"], items[0]["calories"]), ("xyzabc", 0))
        self.assertEqual(primary.call_count, 2)  # exact lookup, then portion estimate
        self.assertEqual(secondary.call_count, 2)
        self.assertEqual(MealEntry.query.count(), 0)

    def test_coach_looks_up_foods_missing_from_catalogue(self):
        from app.admin import apply_default_unit_grams, seed_starter_foods
        seed_starter_foods()
        apply_default_unit_grams()
        self.app.config.update(GEMINI_API_KEY="dummy")
        actions = [{"type": "log_meal", "name": "xyzabc latte", "quantity": 1, "unit": "cup",
                    "calories": 120, "protein": 4, "carbs": 18, "fats": 3}]
        with patch("app.meal_preview.providers.gemini_generate", return_value={"actions": actions}) as lookup:
            result = self.submit("/coach/message", message="breakfast: 1 cup xyzabc latte, 2 eggs",
                                 idempotency_key=generate_idempotency_key()).get_json()
        lookup.assert_called_once()
        self.assertEqual(result["action"], "meal_logged", result)
        rows = MealEntry.query.order_by(MealEntry.id).all()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].calories, 120)
        self.assertIn("~1 cup", rows[0].name)

    def test_serving_style_alone_does_not_match_a_food(self):
        from app.admin import seed_indian_foods_from_csv, seed_starter_foods
        from app.foods import resolve_food
        seed_starter_foods()
        seed_indian_foods_from_csv()
        match = resolve_food("iced cappuccino")
        self.assertNotEqual((match or {}).get("name"), "Iced tea")
        self.assertEqual(resolve_food("iced tea")["name"], "Iced tea")

    def test_preview_ignores_non_meal_ai_actions(self):
        self.app.config.update(GEMINI_API_KEY="dummy")
        actions = [{"type": "log_weight", "weight": 90},
                   {"type": "log_meal", "name": "xyzabc", "quantity": 1, "calories": 125}]
        with patch("app.meal_preview.providers.gemini_generate", return_value={"actions": actions}):
            response = self.submit("/meals/preview", text="xyzabc")
        self.assertEqual(response.get_json()["items"][0]["calories"], 125)
        self.assertEqual(WeightLog.query.count(), 0)
        self.assertEqual(MealEntry.query.count(), 0)


class SignupFlowTest(AppContextTestCase):
    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_csrf_token"] = "test-token"

    def signup(self, name, email):
        return self.client.post("/login", data=dict(
            action="signup", name=name, email=email, password="Test12345", csrf_token="test-token",
        ))

    def test_enhanced_entry_forms_return_next_page_without_redirect(self):
        headers = {"X-Requested-With": "fetch"}
        credentials = dict(email="alex@test.dev", password="Test12345", csrf_token="test-token")
        result = self.client.post("/login", headers=headers, data=dict(
            credentials, action="signup", name="Alex",
        ))
        self.assertEqual(result.get_json(), {"ok": True, "destination": "/onboarding"})
        result = self.client.post("/onboarding", headers=headers, data={
            "gender": "female", "age": 31, "height": 168, "weight": 65,
            "activity-level": "moderate", "goal": "maintain", "target_weight": 65,
            "pace": 2, "csrf_token": "test-token",
        })
        self.assertEqual(result.get_json(), {"ok": True, "destination": "/dashboard"})
        self.assertEqual(WeightLog.query.one().weight, 65)
        self.client.get("/logout")
        with self.client.session_transaction() as session:
            session["_csrf_token"] = "test-token"
        result = self.client.post("/login", headers=headers, data=credentials)
        self.assertEqual(result.get_json(), {"ok": True, "destination": "/dashboard"})

    def test_taken_name_and_email_on_different_accounts(self):
        make_user(self.app, name="first")
        make_user(self.app, name="second")
        self.assertEqual(self.signup("First", "second@test.dev").status_code, 409)
        self.assertEqual(User.query.count(), 2)

    def test_nonfinite_height_and_local_first_weight_on_restart(self):
        from app import _shift_stored_utc_rows_to_local

        self.assertEqual(self.signup("new", "new@test.dev").location, "/onboarding")
        data = {"gender": "male", "activity-level": "light", "age": 25, "weight": 72,
                "target_weight": 67, "goal": "lose", "tz_offset": -330, "csrf_token": "test-token"}
        result = self.client.post("/onboarding", data={**data, "height": "NaN"})
        self.assertEqual(result.location, "/onboarding")
        self.assertFalse(User.query.one().onboarding)
        self.assertEqual(WeightLog.query.count(), 0)
        result = self.client.post("/onboarding", data={**data, "height": 175})
        self.assertEqual(result.location, "/dashboard")
        self.assertEqual(User.query.one().tz_offset_minutes, -330)
        original = WeightLog.query.one().date
        _shift_stored_utc_rows_to_local()
        self.assertEqual(WeightLog.query.one().date, original)
