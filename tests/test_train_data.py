import unittest

from brautodrive.train_data import (
    BR_STOCK_CATALOG,
    FormationPreset,
    TrainData,
    StockUnit,
    clamp_coaches,
    clamp_train_length,
    compute_formation,
    quick_presets_for_profile,
)


class ClampTests(unittest.TestCase):
    def test_length_clamps_to_documented_range(self):
        self.assertEqual(clamp_train_length("15"), 15)
        self.assertEqual(clamp_train_length(601), 600)
        self.assertEqual(clamp_train_length(14), 15)
        for value in (None, "", "nope", 1.2):
            self.assertIsNone(clamp_train_length(value))

    def test_coaches_clamps_to_documented_range(self):
        self.assertEqual(clamp_coaches("1"), 1)
        self.assertEqual(clamp_coaches(25), 24)
        self.assertEqual(clamp_coaches(0), 1)
        for value in (None, "", "nope", 1.2):
            self.assertIsNone(clamp_coaches(value))

    def test_train_data_is_frozen_and_has_documented_defaults(self):
        data = TrainData()
        self.assertEqual((data.length_m, data.coaches, data.source), (None, None, "none"))
        self.assertEqual((data.preset_label, data.validated, data.locked), ("", False, False))
        with self.assertRaises((AttributeError, TypeError)):
            data.length_m = 20


class CatalogTests(unittest.TestCase):
    def test_catalog_contains_every_documented_stock_unit(self):
        expected = {
            "80x_5": ("Class 80X (5-car)", "emu", 5, 130.0, ("class_800",)),
            "80x_9": ("Class 80X (9-car)", "emu", 9, 234.0, ("class_800",)),
            "180_5": ("Class 180 (5-car)", "dmu", 5, 116.5, ("class_800",)),
            "142_2": ("Class 142 (2-car)", "dmu", 2, 30.2, ("class_153",)),
            "150_2": ("Class 150 (2-car)", "dmu", 2, 39.8, ("class_153",)),
            "153_1": ("Class 153 (1-car)", "dmu", 1, 23.2, ("class_153",)),
            "158_2": ("Class 158 (2-car)", "dmu", 2, 45.1, ("class_153", "class_170")),
            "158_3": ("Class 158 (3-car)", "dmu", 3, 67.7, ("class_153", "class_170")),
            "170_2": ("Class 170/171 (2-car)", "dmu", 2, 47.2, ("class_170",)),
            "170_3": ("Class 170/171 (3-car)", "dmu", 3, 70.8, ("class_170",)),
            "220_4": ("Class 220 (4-car)", "dmu", 4, 93.3, ("class_221",)),
            "221_5": ("Class 221 (5-car)", "dmu", 5, 118.7, ("class_221",)),
            "230_2": ("Class 230 (2-car)", "emu", 2, 37.3, ("class_230",)),
            "230_3": ("Class 230 (3-car)", "emu", 3, 55.7, ("class_230",)),
            "231_4": ("Class 231/755/756 (4-car)", "emu", 4, 80.7, ("class_231",)),
            "755_3": ("Class 755/756 (3-car)", "emu", 3, 65.0, ("class_231",)),
            "745_12": ("Class 745 (12-car)", "emu", 12, 236.6, ("class_231",)),
            "321_4": ("Class 321 (4-car)", "emu", 4, 80.1, ("class_321",)),
            "350_4": ("Class 350 (4-car)", "emu", 4, 81.4, ("class_350",)),
            "387_4": ("Class 377/387 (4-car)", "emu", 4, 81.6, ("class_387_377",)),
            "377_3": ("Class 377 (3-car)", "emu", 3, 61.2, ("class_387_377",)),
            "43_loco": ("Class 43 Power Car", "loco", 1, 17.8, ("class_43",)),
            "90_loco": ("Class 90 Loco", "loco", 1, 18.8, ("class_90",)),
            "mk3": ("Mk3 Coach", "coach", 1, 23.0, ("class_43", "class_90")),
            "mk4": ("Mk4 Coach", "coach", 1, 23.0, ("class_90",)),
            "dvt": ("Mk3/Mk4 DVT", "coach", 1, 19.0, ("class_90",)),
        }
        self.assertEqual(set(BR_STOCK_CATALOG), set(expected))
        for unit_id, (label, category, coaches, length, profiles) in expected.items():
            with self.subTest(unit_id=unit_id):
                unit = BR_STOCK_CATALOG[unit_id]
                self.assertIsInstance(unit, StockUnit)
                self.assertEqual((unit.id, unit.label, unit.category, unit.coaches, unit.length_m, unit.profile_ids),
                                 (unit_id, label, category, coaches, length, profiles))


class FormationTests(unittest.TestCase):
    def test_calculates_composed_formation_and_rounded_length(self):
        self.assertEqual(compute_formation([("43_loco", 2), ("mk3", 8)]),
                         (220, 10, "Class 43 Power Car ×2 + Mk3 Coach ×8"))

    def test_ignores_nonpositive_counts_and_empty_items(self):
        self.assertEqual(compute_formation([("350_4", 0), ("158_2", -1)]), (0, 0, ""))

    def test_unknown_unit_is_rejected(self):
        with self.assertRaises(KeyError):
            compute_formation([("missing", 1)])


class PresetTests(unittest.TestCase):
    def test_profile_presets_are_typed_and_filter_catalog_units(self):
        for profile in ("class_800", "class_350", "class_43", "class_153", "class_170", "class_90", "class_221", "class_230", "class_231", "class_321", "class_387_377"):
            with self.subTest(profile=profile):
                presets = quick_presets_for_profile(profile)
                self.assertIsInstance(presets, tuple)
                self.assertTrue(2 <= len(presets) <= 4)
                for preset in presets:
                    self.assertIsInstance(preset, FormationPreset)
                    self.assertTrue(preset.label)
                    self.assertTrue(preset.items)
                    self.assertTrue(all(unit_id in BR_STOCK_CATALOG for unit_id, count in preset.items))
                    self.assertTrue(all(count > 0 for _, count in preset.items))
                    self.assertTrue(all(profile in BR_STOCK_CATALOG[unit_id].profile_ids
                                        for unit_id, _ in preset.items))

    def test_documented_profile_quick_presets_exist(self):
        presets = quick_presets_for_profile("class_800")
        self.assertEqual({preset.label for preset in presets}, {"80X 5c", "80X 9c", "80X 5+5", "180 5c"})
        self.assertEqual(quick_presets_for_profile("class_350")[0].label, "350 4c")
        self.assertEqual(quick_presets_for_profile("class_43")[0].label, "43 ×2 + 5 Mk3")


if __name__ == "__main__":
    unittest.main()
