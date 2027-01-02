"""Vague portions are estimated, never bounced back to the user."""
from unittest.mock import patch

from app.dashboard import process_coach_message
from app.extensions import db
from app.meal_preview import preview_items, voice_food_rows
from app.models import MealEntry, User
from app.timeutil import user_now
from tests.base import AppContextTestCase, make_user

SPOKEN = ("had two rotis, with chicken curry, and it had two wings, pieces, "
          "and half portion or half katori of palak paneer")
ESTIMATE = {"reply": "", "actions": [
    {"type": "log_meal", "name": name, "quantity": qty, "unit": unit,
     "calories": kcal, "protein": 8, "carbs": 10, "fats": 5}
    for name, qty, unit, kcal in (("Roti", 2, "pieces", 210), ("Chicken wing curry", 2, "pieces", 260),
                                  ("Palak paneer", 0.5, "katori", 110))]}


class EstimateTest(AppContextTestCase):
    def setUp(self):
        super().setUp()
        self.app.config.update(GEMINI_API_KEY="dummy", GROQ_API_KEY="")
        self.user = db.session.get(User, make_user(self.app))
        patcher = patch("app.meal_preview.providers.gemini_generate", return_value=ESTIMATE)
        self.lookup = patcher.start()
        self.addCleanup(patcher.stop)

    def test_voice_estimates_vague_meal(self):
        rows = voice_food_rows(SPOKEN, user_now(self.user))
        self.assertEqual(sum(row["calories"] for row in rows), 580)
        self.assertIn("~0.5 katori", rows[2]["name"])

    def test_coach_and_preview_estimate_too(self):
        with self.app.test_request_context():
            outcome = process_coach_message(self.user, SPOKEN + " for lunch")
        self.assertEqual(outcome.action, "meal_logged", outcome.reply)
        self.assertEqual(MealEntry.query.count(), 3)
        self.assertEqual(len(preview_items(self.user, SPOKEN)), 3)

    def test_outage_logs_nothing_and_never_asks_for_grams(self):
        self.lookup.side_effect = RuntimeError("down")
        with self.assertRaises(ValueError) as raised:
            voice_food_rows(SPOKEN, user_now(self.user))
        self.assertNotIn("gram", str(raised.exception))
        self.assertEqual(MealEntry.query.count(), 0)

    def test_negative_amounts_are_not_estimated(self):
        with self.app.test_request_context():
            process_coach_message(self.user, "Dinner: 2 packets of chips -3g each")
        self.assertEqual(MealEntry.query.count(), 0)
        self.lookup.assert_not_called()
