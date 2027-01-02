"""Phase B protections: AI meal-action sanity limits (per-unit ceilings,
calorie cap, catalogue-derived calories), daily idempotency-key cleanup,
and the chain-wide AI deadline."""
import unittest
from datetime import datetime, timedelta

from tests.base import AppContextTestCase, make_user

from app.extensions import db
from app.models import Food, IdempotencyKey, MealEntry
from sqlalchemy import select, func

NOW = datetime(2026, 11, 7, 12, 0, 0)


class FoodLimitsTestCase(AppContextTestCase):
    def setUp(self):
        super().setUp()
        db.session.add(Food(name="Egg", serving="1 egg (50 g)",
                            calories=78, protein=6, carbs=1, fats=5))
        db.session.add(Food(name="Roti", serving="1 medium (40 g)",
                            calories=100, protein=3, carbs=20, fats=1))
        db.session.add(Food(name="Dal, cooked", serving="100 g",
                            calories=116, protein=9, carbs=20, fats=1))
        db.session.commit()
        self.joe_id = make_user(self.app, name="joe", email="joe@test.dev")

    def _user(self):
        from app.models import User

        return db.session.scalars(select(User).where(User.id == self.joe_id)).one()

    def _apply(self, actions):
        from app.coach.actions import apply_actions as _apply_ai_actions

        return _apply_ai_actions(self._user(), [dict(meal_type="lunch", **a) for a in actions], NOW)

    # --- the regression the whole phase exists for -----------------------

    def test_two_eggs_became_20_is_not_logged(self):
        """The model misreads "2 eggs" as 20: nothing is persisted and the
        applied record asks for confirmation instead of clamping."""
        applied, _ = self._apply([
            {"type": "log_meal", "name": "eggs", "quantity": 20, "unit": "pieces",
             "calories": 1560, "protein": 120, "carbs": 20, "fats": 100},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)
        self.assertEqual(len(applied), 1)
        self.assertTrue(applied[0].startswith("needs confirmation: "), applied)
        self.assertIn("20", applied[0])
        self.assertIn("eggs", applied[0])

    # --- per-unit ceilings only guard counted items -----------------------

    def _seed_foods(self, *rows):
        for kwargs in rows:
            db.session.add(Food(**kwargs))
        db.session.commit()

    def test_volume_quantity_of_drink_is_logged_without_confirm(self):
        """350 ml orange juice is a volume, not 350 pieces — no ceiling, and
        the catalogue computes ~158 kcal (45 kcal/100 g x 3.5)."""
        self._seed_foods({"name": "Orange juice", "serving": "100 g",
                          "calories": 45, "protein": 1, "carbs": 10, "fats": 0,
                          "unit_grams": '{"glass": 240}'})
        applied, _ = self._apply([
            {"type": "log_meal", "name": "Orange juice", "quantity": 350, "unit": "ml",
             "calories": 400},
        ])
        db.session.flush()
        self.assertEqual(applied, ["Orange juice (158 kcal)"])
        entry = db.session.scalars(select(MealEntry)).one()
        self.assertGreaterEqual(entry.calories, 119)
        self.assertLessEqual(entry.calories, 160)

    def test_mass_quantity_of_fruit_is_logged_without_confirm(self):
        """150 g apple / 200 g banana are weights, not counts of 8-10 pieces."""
        self._seed_foods(
            {"name": "Apple", "serving": "1 medium", "calories": 95},
            {"name": "Banana", "serving": "1 medium", "calories": 105},
        )
        applied_apple, _ = self._apply([
            {"type": "log_meal", "name": "apple", "quantity": 150, "unit": "g",
             "calories": 78},
        ])
        applied_banana, _ = self._apply([
            {"type": "log_meal", "name": "banana", "quantity": 200, "unit": "g",
             "calories": 105},
        ])
        db.session.flush()
        self.assertEqual(applied_apple, ["apple (78 kcal)"])
        self.assertEqual(applied_banana, ["banana (105 kcal)"])

    def test_count_quantity_over_ceiling_still_needs_confirmation(self):
        self._seed_foods({"name": "Orange", "serving": "100 g", "calories": 47,
                          "unit_grams": '{"orange": 131}'})
        applied, _ = self._apply([
            {"type": "log_meal", "name": "Orange", "quantity": 20, "unit": "serving"},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)
        self.assertTrue(applied[0].startswith("needs confirmation: "), applied)
        self.assertNotIn("Logged", applied[0])

    def test_food_named_unit_over_ceiling_still_needs_confirmation(self):
        """unit "roti" names the food itself — that is a count ("30 rotis")."""
        applied, _ = self._apply([
            {"type": "log_meal", "name": "roti", "quantity": 30, "unit": "roti"},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)
        self.assertTrue(applied[0].startswith("needs confirmation: "), applied)
        self.assertNotIn("Logged", applied[0])

    def test_container_units_skip_the_ceiling(self):
        """5 glasses of juice is a volume — logged unless the kcal cap trips."""
        self._seed_foods({"name": "Orange juice", "serving": "100 g",
                          "calories": 45, "protein": 1, "carbs": 10, "fats": 0,
                          "unit_grams": '{"glass": 240}'})
        applied, _ = self._apply([
            {"type": "log_meal", "name": "Orange juice", "quantity": 5, "unit": "glass"},
        ])
        db.session.flush()
        self.assertEqual(applied, ["Orange juice (540 kcal)"])

    def test_confirmation_via_reply_flow(self):
        """process_coach_message_ai moves the guard question into the reply."""
        from app.coach import providers as providers_mod
        from app.dashboard import process_coach_message_ai

        def fake_provider(user, message, now, deadline=None):
            return {"reply": "Okay!", "actions": [
                {"type": "log_meal", "name": "eggs", "quantity": 20, "unit": "pieces",
                 "calories": 1560, "protein": 0, "carbs": 0, "fats": 0},
            ], "usage": {}}

        self.addCleanup(setattr, providers_mod, "gemini_generate", providers_mod.gemini_generate)
        providers_mod.gemini_generate = fake_provider
        self.app.config["GEMINI_API_KEY"] = "fake"
        outcome = process_coach_message_ai(self._user(), "had 20 eggs for breakfast", NOW)
        db.session.flush()
        self.assertIn("did not log 20 × eggs", outcome.reply)
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)

    def test_confirmed_quantity_within_hard_limit_is_logged(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "eggs", "quantity": 20, "unit": "pieces",
             "calories": 1560, "confirmed": True},
        ])
        db.session.flush()
        self.assertEqual(applied, ["eggs (1560 kcal)"])
        self.assertEqual(db.session.scalar(select(MealEntry.calories)), 1560)

    def test_confirmed_quantity_beyond_triple_ceiling_is_rejected(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "eggs", "quantity": 100, "unit": "pieces",
             "calories": 7800, "confirmed": True},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)

    # --- catalogue-derived numbers ---------------------------------------

    def test_calories_computed_from_catalogue_override_model(self):
        """2 rotis: the DB per-serving value doubles; the model's own number
        (123) must not win."""
        applied, _ = self._apply([
            {"type": "log_meal", "name": "roti", "quantity": 2, "unit": "pieces",
             "calories": 123, "protein": 10, "carbs": 10, "fats": 10},
        ])
        db.session.flush()
        self.assertEqual(applied, ["roti (200 kcal)"])
        entry = db.session.scalars(select(MealEntry)).one()
        self.assertEqual(entry.calories, 200)
        self.assertEqual(entry.protein, 6)

    def test_mass_unit_scales_by_serving_grams(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "dal", "quantity": 200, "unit": "grams",
             "calories": 999},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(MealEntry.calories)), 232)

    def test_kg_unit_converted(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "dal", "quantity": 0.2, "unit": "kg",
             "calories": 999},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(MealEntry.calories)), 232)

    def test_unmatched_food_falls_back_to_model_calories(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "chicken momos", "quantity": 7,
             "unit": "pieces", "calories": 380, "protein": 21, "carbs": 42, "fats": 14},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(MealEntry.calories)), 380)

    # --- per-entry calorie cap -------------------------------------------

    def test_resolve_food_rejects_match_on_one_word_of_a_long_name(self):
        """"whole wheat steam momos" was logged as 5 x Milk, whole (775 kcal)
        because the single word "whole" matched. A match that explains less
        than half of a 3+ word name is rejected so the model's numbers win."""
        from app import foods as foods_module

        self._seed_foods(dict(name="Milk, whole", serving="1 glass (240 ml)",
                              calories=155, protein=8, carbs=12, fats=8))
        self.assertIsNone(foods_module.resolve_food("whole wheat steam momos"))
        self.assertEqual(foods_module.resolve_food("whole milk")["name"], "Milk, whole")

    def test_bare_count_uses_the_foods_own_piece_weight(self):
        """"3 egg white" came out as 3 x the per-100 g row (156 kcal, 33 g
        protein). A bare count now scales by the food's own piece weight."""
        from app.foods import compute_meal_from_catalogue

        egg_white = {"name": "Egg white", "serving": "100 g", "calories": 52,
                     "protein_g": 10.9, "carbs_g": 0.7, "fats_g": 0.2,
                     "unit_grams": {"egg white": 33, "safeda": 33}}
        for unit in ("pieces", "count", "piece"):
            got = compute_meal_from_catalogue(egg_white, 3, unit)
            self.assertEqual((got["calories"], got["protein"]), (51, 11), unit)
        # a measure key is never "one piece"
        dal = {"name": "Dal", "serving": "100 g", "calories": 120, "protein_g": 7,
               "carbs_g": 15, "fats_g": 3, "unit_grams": {"katori": 150}}
        self.assertIsNone(compute_meal_from_catalogue(dal, 2, "pieces"))

    def test_implausible_catalogue_rows_are_kept_out_of_the_matcher(self):
        """Rows like Chilli paneer at 778 kcal / 100 g log 2-3x the real
        calories with full confidence; dense foods stay."""
        from app.foods import is_implausible_food

        self.assertTrue(is_implausible_food("Chilli paneer", "100 g", 778))
        self.assertTrue(is_implausible_food("Paneer pulao", "100 g", 582))
        self.assertFalse(is_implausible_food("Chilli paneer", "100 g", 235))
        self.assertFalse(is_implausible_food("Besan ladoo", "100 g", 477))
        self.assertFalse(is_implausible_food("Almonds", "100 g", 579))
        self.assertFalse(is_implausible_food("Large thing", "1 piece (80 g)", 600))

    def test_unmatched_meat_gets_protein_floor(self):
        """A model estimate that copied a snack's numbers for plain chicken
        keema (80 g, 7 g protein) is raised to the 12 g / 100 g floor."""
        self._apply([
            {"type": "log_meal", "name": "Zzz chicken mince", "quantity": 80, "unit": "grams",
             "calories": 141, "protein": 7, "carbs": 8, "fats": 9},
        ])
        db.session.flush()
        entry = db.session.scalars(select(MealEntry)).one()
        self.assertEqual(entry.protein, 10)
        self.assertGreaterEqual(entry.calories, 10 * 4 + 8 * 4 + 9 * 9)

    def test_protein_floor_skips_mixed_dishes_and_non_gram_units(self):
        from app.coach.actions import protein_floor_adjust

        self.assertEqual(protein_floor_adjust("chicken biryani", 300, "grams", 500, 10, 60, 15), (500, 10))
        self.assertEqual(protein_floor_adjust("chicken tikka", 3, "pieces", 200, 5, 2, 8), (200, 5))
        self.assertEqual(protein_floor_adjust("paratha", 80, "grams", 250, 5, 30, 10), (250, 5))

    def test_calorie_cap_asks_for_confirmation(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "birthday cake slice", "quantity": 5,
             "unit": "slices", "calories": 2000},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)
        self.assertTrue(applied[0].startswith("needs confirmation: "), applied)

    def test_confirmed_over_cap_but_under_hard_cap_is_logged(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "birthday cake slice", "quantity": 5,
             "unit": "slices", "calories": 2000, "confirmed": True},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(MealEntry.calories)), 2000)

    def test_hard_cap_rejects_even_confirmed(self):
        applied, _ = self._apply([
            {"type": "log_meal", "name": "birthday cake slice", "quantity": 50,
             "unit": "slices", "calories": 9000, "confirmed": True},
        ])
        db.session.flush()
        self.assertEqual(db.session.scalar(select(func.count(MealEntry.id))), 0)


class FoodsHelperTestCase(AppContextTestCase):
    def test_unit_ceiling_lookup(self):
        from app.foods import unit_ceiling_for

        self.assertEqual(unit_ceiling_for("eggs"), 10)
        self.assertEqual(unit_ceiling_for("3 boiled eggs"), 10)
        self.assertEqual(unit_ceiling_for("chapatis"), 12)
        self.assertIsNone(unit_ceiling_for("eggplant"))
        self.assertIsNone(unit_ceiling_for("chicken curry"))

    def test_compute_meal_from_catalogue_variants(self):
        from app.foods import compute_meal_from_catalogue

        food = {"name": "Rice", "serving": "100 g cooked", "calories": 130,
                "protein_g": 3, "carbs_g": 28, "fats_g": 0}
        self.assertEqual(compute_meal_from_catalogue(food, 200, "grams")["calories"], 260)
        self.assertEqual(compute_meal_from_catalogue(food, 0.2, "kg")["calories"], 260)
        self.assertEqual(compute_meal_from_catalogue(food, 300, "grams")["calories"], 390)
        # Per-100 g rows without a matching unit weight cannot derive a count
        # portion (the old "1 bowl = one catalogue serving" treated every cup
        # of rice as 100 g) — None so the caller falls back to the LLM.
        self.assertIsNone(compute_meal_from_catalogue(food, 2, "bowls"))
        self.assertIsNone(compute_meal_from_catalogue(food, 1, "pieces"))
        # With a unit weight the count portion is derivable again.
        rice_units = {**food, "unit_grams": {"bowl": 150}}
        self.assertEqual(compute_meal_from_catalogue(rice_units, 2, "bowls")["calories"], 390)
        # A portion beyond ~50 servings is not derivable as a real meal.
        self.assertIsNone(compute_meal_from_catalogue(food, 6000, "grams"))
        self.assertIsNone(compute_meal_from_catalogue(None, 2, "pieces"))
        self.assertIsNone(compute_meal_from_catalogue(food, 0, "pieces"))


class IdempotencyCleanupTestCase(AppContextTestCase):
    def test_cleanup_deletes_only_old_keys(self):
        from datetime import datetime as dt

        from app import cron as cron_mod

        # Reset the per-day gate so this test's run is not skipped.
        cron_mod._idempotency_cleanup_last_date = None
        self.addCleanup(setattr, cron_mod, "_idempotency_cleanup_last_date", None)

        self.joe_id = make_user(self.app, name="joe", email="joe@test.dev")
        now = dt.utcnow()
        db.session.add(IdempotencyKey(user_id=self.joe_id, key="old",
                                      created_at=now - timedelta(days=8)))
        db.session.add(IdempotencyKey(user_id=self.joe_id, key="recent",
                                      created_at=now - timedelta(days=1)))
        db.session.commit()

        deleted = cron_mod.cleanup_old_idempotency_keys()

        self.assertEqual(deleted, 1)
        remaining = {k.key for k in db.session.scalars(select(IdempotencyKey)).all()}
        self.assertEqual(remaining, {"recent"})


class ProviderDeadlineTestCase(AppContextTestCase):
    def test_remaining_timeout_variants(self):
        from time import monotonic

        from app.coach.providers import remaining_provider_timeout

        self.assertEqual(remaining_provider_timeout(None, 12), 12)
        self.assertEqual(remaining_provider_timeout(monotonic() + 100, 12), 12)
        # Not an exact equality: monotonic() resolution differs per platform
        # (ns on Linux, ~15 ms on Windows), so the remaining budget is a hair
        # under the requested 5 s.
        bounded = remaining_provider_timeout(monotonic() + 5, 45)
        self.assertGreater(bounded, 4.0)
        self.assertLessEqual(bounded, 5.0)
        self.assertEqual(remaining_provider_timeout(monotonic() + 0.5, 45), 0.0)
        self.assertEqual(remaining_provider_timeout(monotonic() - 10, 45), 0.0)

    def test_deadline_check_raises_coach_ai_error(self):
        from time import monotonic

        from app.coach.providers import _deadline_check

        with self.assertRaises(Exception):
            _deadline_check(monotonic() - 5, "Gemini")
        _deadline_check(None, "Gemini")  # no deadline: no-op
        _deadline_check(monotonic() + 100, "Gemini")  # plenty left: no-op


if __name__ == "__main__":
    unittest.main()
