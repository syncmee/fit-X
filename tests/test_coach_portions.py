"""Regression tests for portion questions, multi-turn resolution and local nutrition."""
from datetime import datetime, timedelta
from unittest.mock import patch

from app import foods, portions
from app.admin import apply_default_unit_grams, seed_starter_foods
from app.coach.actions import apply_actions
from app.dashboard import process_coach_message
from app.extensions import db
from app.meal_preview import preview_items
from app.models import Food, MealEntry, User
from tests.base import AppContextTestCase, make_user


class CoachPortionsTest(AppContextTestCase):
    def setUp(self):
        super().setUp()
        seed_starter_foods()
        apply_default_unit_grams()
        db.session.add(Food(name="Test biscuits", serving="100 g", calories=400,
                            protein=8, carbs=65, fats=12,
                            unit_grams='{"piece":5,"serving":25,"packet":150,"packet ₹5":12}'))
        db.session.commit()
        self.user = db.session.get(User, make_user(self.app))
        self.now = datetime(2027, 1, 1, 12)
        self.app.config.update(GEMINI_API_KEY="mock", GROQ_API_KEY=None)
        provider = patch("app.coach.providers.gemini_generate", return_value={
            "reply": "Logged", "actions": [dict(type="log_meal", name="Chocofills",
                quantity=2, unit="pieces", meal_type="snack", calories=240)]})
        self.ai = provider.start()
        self.addCleanup(provider.stop)

    def send(self, text):
        return process_coach_message(self.user, text, self.now)

    def ask(self, text, keyword):
        before = MealEntry.query.count()
        outcome = self.send(text)
        self.assertEqual(outcome.action, "clarification", outcome.reply)
        self.assertIn(keyword, outcome.reply)
        self.assertEqual(MealEntry.query.count(), before)

    def test_actual_mix_keeps_milk_and_waits_for_both_answers(self):
        question = "2 10rs packet of chocofills and 100ml milk"
        self.ask(question, "₹10 packet")
        self.ask("yes", "grams")
        self.ask("20g each", "breakfast")
        outcome = self.send("breakfast")
        self.assertEqual(outcome.action, "meal_logged")
        self.assertIn("40 g (2 packets × 20 g)", outcome.reply)
        cereal, milk = MealEntry.query.order_by(MealEntry.id).all()
        self.assertEqual((cereal.calories, cereal.protein, cereal.carbs, cereal.fats), (173, 3, 29, 6))
        self.assertIn("100 ml", milk.name)
        self.assertEqual((milk.meal_type, cereal.meal_type), ("breakfast", "breakfast"))
        self.ai.assert_not_called()

    def test_price_formats_and_combined_reply(self):
        for price in ("₹5", "₹ 10", "10rs", "Rs. 20", "20 rupees", "INR 10"):
            with self.subTest(price=price):
                self.ask(f"two {price} packets of chocos fills", "grams")
                self.assertIn("35 g (2 packets)", self.send("snack, 35g total").reply)
        self.ai.assert_not_called()

    def test_distinct_units_label_weights_and_no_generic_pack_default(self):
        for unit, grams in (("pieces", 10), ("servings", 50), ("₹5 packets", 24),
                            ("packets of 30 g each", 60)):
            with self.subTest(unit=unit):
                result = self.send(f"lunch: 2 {unit} test biscuits")
                self.assertIn(f"{grams} g", result.reply)
                self.assertIn(f"{grams * 4} kcal", result.reply)
        self.ask("snack: 2 packets of test biscuits", "each")
        self.ask("snack: 2 ₹10 packets of test biscuits", "₹10")
        self.ai.assert_not_called()

    def test_unknown_unit_or_ambiguous_weight(self):
        self.ask("snack: 2 chocofills", "pieces")
        self.ask("servings", "each")
        self.assertIn("50 g (2 servings", self.send("25g each").reply)
        self.ask("lunch: 2 packets of chocofills 40g", "total")
        self.assertIn("40 g (2 packets)", self.send("40 g total").reply)
        self.assertIn("40 g (2 packets", self.send("snack: 2 20g packets of chocofills").reply)
        self.ai.assert_not_called()

    def test_missing_portion_and_slot(self):
        self.ask("I had 2 eggs", "breakfast")
        self.assertEqual(self.send("lunch").action, "meal_logged")
        self.ask("dinner: 2 eggs and some chole", "chole")
        self.assertEqual(self.send("150g").action, "meal_logged")
        self.assertEqual(MealEntry.query.count(), 3)
        self.ai.assert_not_called()

    def test_dry_maggi_never_uses_cooked_or_ai_calories(self):
        self.assertIsNone(foods.try_fast_meal("1 pack maggi"))
        self.ask("dinner: 1 pack maggi", "grams")
        self.ask("70g", "per 100 g")
        self.assertIn("280 kcal", self.send("400 kcal 8p 65c 12f").reply)
        self.ai.assert_not_called()

    def test_preview_no_guess_and_known_product_scales(self):
        with self.assertRaisesRegex(ValueError, "grams"):
            preview_items(self.user, "1 packet choco fills")
        item, = preview_items(self.user, "2 packs of Choco Fills 20g each")
        self.assertEqual(item["calories"], 173)
        self.assertEqual(MealEntry.query.count(), 0)
        self.ai.assert_not_called()

    def test_expiry_cancel_and_other_users(self):
        self.ask("lunch: 2 packets of chocofills", "grams")
        other = db.session.get(User, make_user(self.app, name="other"))
        process_coach_message(other, "20g each", self.now)
        self.assertEqual(MealEntry.query.count(), 0)
        self.ask("cancel", "cancelled")
        self.send("20g each")
        self.ask("dinner: 1 packet of chocofills", "grams")
        self.now += timedelta(minutes=16)
        self.send("20g each")
        self.assertEqual(MealEntry.query.count(), 0)

    def test_bad_or_incomplete_ai_batch_cannot_write(self):
        first = dict(type="log_meal", name="Egg", quantity=1, unit="piece", meal_type="lunch")
        for change in ({"unit": "packets"}, {"meal_type": ""}, {"quantity": None},
                       {"name": "Chocofills", "unit": "pieces"}):
            applied, _ = apply_actions(self.user, [first, {**first, **change}], self.now)
            self.assertIn("needs confirmation", applied[0])
        self.assertEqual(MealEntry.query.count(), 0)

    def test_categories_and_missing_details(self):
        for text, kind in (("dal", "home"), ("₹10 chips", "packaged"), ("sausage", "processed"),
                           ("restaurant naan", "restaurant"), ("Swiggy burger", "takeaway"),
                           ("banana", "whole"), ("coffee", "beverage"), ("whey", "supplement")):
            self.assertEqual(portions.category(text), kind)
        self.ask("lunch: 1 Swiggy burger", "size")
        self.ask("lunch: 2 nuggets", "preparation")
        self.ask("breakfast: 1 coffee", "sweeteners")
        self.ask("snack: 2 servings whey", "grams")
        self.assertIn("30 g", self.send("snack: 1 scoop whey").reply)
        self.ai.assert_not_called()

    def test_drink_volume_and_partial_meal_with_provider_unit_swap(self):
        self.ask("lunch: 2 milk", "volume")
        self.assertIn("200 ml", self.send("200ml").reply)
        self.ask("dinner: 2 eggs and 1 cup xyzabc latte", "verify")
        self.assertEqual(MealEntry.query.count(), 1)

    def test_no_guesses_for_negations_or_questions(self):
        for text in ("Did I log 2 packets of chips for lunch?", "I didn't eat 2 eggs for breakfast",
                     "How many calories in a ₹20 pack of chips?", "Dinner: 2 packets of chips -3g each"):
            self.send(text)
        self.assertEqual(MealEntry.query.count(), 0)
