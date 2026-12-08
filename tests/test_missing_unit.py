import unittest

from pricing import Catalog, D, Lookup, Offer, Profile, Unit, correct, plan


SKU = "SKU-1"
PROFILE = Profile(D(0), D("0.01"), D(0), D("1.10"))


def catalog(*, unit=None, reference=1000, promo=None):
    units = Lookup("Юнитка")
    refs = Lookup("РРЦ")
    promotions = Lookup("Акционный")
    if unit is not None:
        units.add(SKU, unit)
    if reference is not None:
        refs.add(SKU, D(reference))
    if promo is not None:
        promotions.add(SKU, D(promo))
    return Catalog(units, [refs], promotions, PROFILE, PROFILE)


def decide(cat, base, display, *, enabled=True, policy="promo"):
    offer = Offer(SKU, D(base), D(display))
    options = {"allow_missing_unit": True} if enabled else {}
    return plan([offer], cat, D("0.01"), policy, **options)[0]


class MissingUnitTests(unittest.TestCase):
    def test_missing_unit_is_opt_in_and_disables_downward_tolerance(self):
        cat = catalog()
        self.assertEqual(decide(cat, 1800, 995, enabled=False).status, "ПРОПУСК")

        decision = decide(cat, 1800, 995)

        self.assertEqual(decision.status, "К ОТПРАВКЕ")
        self.assertEqual(decision.target, D(1000))
        self.assertEqual(decision.lower, decision.target)
        self.assertEqual(decision.floor, 1000)
        self.assertGreater(decision.new, 1800)
        self.assertGreaterEqual(decision.forecast, decision.target)

    def test_incomplete_unit_never_lowers_existing_base_price(self):
        for unit in (None, Unit(None, D(1000), None), Unit(None, None, D(1000))):
            with self.subTest(unit=unit):
                cat = catalog(unit=unit)
                self.assertEqual(decide(cat, 1800, 1150, enabled=False).status, "ПРОПУСК")
                decision = decide(cat, 1800, 1150)
                self.assertEqual(decision.status, "БЕЗ ИЗМЕНЕНИЯ")
                self.assertIsNone(decision.new)
                correct(decision, PROFILE, D("0.9"))
                self.assertEqual(decision.status, "БЕЗ ИЗМЕНЕНИЯ")
                self.assertIsNone(decision.new)

    def test_strict_boundary_uses_unrounded_pay_estimate(self):
        cat = catalog()
        cat.regular_profile = Profile(D("0.02"), D("0.01"), D(0), D("1.10"))

        decision = decide(cat, 1800, "1020.40")

        self.assertEqual(decision.observed, D("999.992"))
        self.assertEqual(decision.status, "К ОТПРАВКЕ")

    def test_incomplete_unit_still_enforces_either_known_minimum(self):
        for unit in (Unit(None, D(2200), None), Unit(None, None, D(2200))):
            with self.subTest(unit=unit):
                decision = decide(catalog(unit=unit), 1800, 1150)
                self.assertEqual(decision.status, "К ОТПРАВКЕ")
                self.assertEqual(decision.new, 2200)

    def test_reference_rrp_with_complete_minima_preserves_floor_and_can_decrease(self):
        cat = catalog(unit=Unit(None, D(1200), D(1400)))
        legacy = decide(cat, 1500, 1150, enabled=False)
        strict = decide(cat, 1500, 1150)

        for decision in (legacy, strict):
            self.assertEqual(decision.status, "К ОТПРАВКЕ")
            self.assertEqual(decision.new, 1400)
        self.assertEqual(legacy.lower, D(990))
        self.assertEqual(strict.lower, D(1000))

    def test_requires_unambiguous_target(self):
        no_reference = catalog(reference=None)
        conflicting_ref = catalog()
        conflicting_ref.refs[0].add(SKU, D(1100))
        conflicting_unit = catalog(unit=Unit(None, D(1200), None))
        conflicting_unit.units.add(SKU, Unit(None, D(1300), None))
        for cat in (no_reference, conflicting_ref, conflicting_unit):
            with self.subTest(cat=cat):
                decision = decide(cat, 1800, 995)
                self.assertEqual(decision.status, "ПРОПУСК")
                self.assertIsNone(decision.new)

    def test_promo_policy_applies_to_missing_unit(self):
        promo_only = catalog(reference=None, promo=1000)
        with_regular = catalog(reference=1100, promo=1000)

        promo = decide(promo_only, 1800, 995)
        self.assertEqual(promo.status, "К ОТПРАВКЕ")
        self.assertEqual(promo.lower, D(1000))
        self.assertEqual(decide(promo_only, 1800, 995, policy="higher").status, "ПРОПУСК")

        higher = decide(with_regular, 1800, 995, policy="higher")
        self.assertEqual(higher.status, "К ОТПРАВКЕ")
        self.assertEqual(higher.lower, D(1100))
