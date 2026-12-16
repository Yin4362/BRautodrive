from dataclasses import dataclass
from typing import Literal, Optional, Sequence


TrainDataSource = Literal["none", "consist_ocr", "preset", "manual"]


@dataclass(frozen=True)
class TrainData:
    length_m: Optional[int] = None
    coaches: Optional[int] = None
    source: TrainDataSource = "none"
    preset_label: str = ""
    validated: bool = False
    locked: bool = False


def _clamp_integer(value: object, minimum: int, maximum: int) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    if isinstance(value, str) and value.strip() != str(number):
        return None
    return max(minimum, min(maximum, number))


def clamp_train_length(val: object) -> Optional[int]:
    """Return an integer length constrained to 15–600 m, or None if invalid."""
    return _clamp_integer(val, 15, 600)


def clamp_coaches(val: object) -> Optional[int]:
    """Return an integer coach count constrained to 1–24, or None if invalid."""
    return _clamp_integer(val, 1, 24)


@dataclass(frozen=True)
class StockUnit:
    id: str
    label: str
    category: Literal["emu", "dmu", "loco", "coach"]
    coaches: int
    length_m: float
    profile_ids: tuple[str, ...] = ()


BR_STOCK_CATALOG: dict[str, StockUnit] = {
    unit.id: unit for unit in (
        StockUnit("80x_5", "Class 80X (5-car)", "emu", 5, 130.0, ("class_800",)),
        StockUnit("80x_9", "Class 80X (9-car)", "emu", 9, 234.0, ("class_800",)),
        StockUnit("180_5", "Class 180 (5-car)", "dmu", 5, 116.5, ("class_800",)),
        StockUnit("142_2", "Class 142 (2-car)", "dmu", 2, 30.2, ("class_153",)),
        StockUnit("150_2", "Class 150 (2-car)", "dmu", 2, 39.8, ("class_153",)),
        StockUnit("153_1", "Class 153 (1-car)", "dmu", 1, 23.2, ("class_153",)),
        StockUnit("158_2", "Class 158 (2-car)", "dmu", 2, 45.1, ("class_153", "class_170")),
        StockUnit("158_3", "Class 158 (3-car)", "dmu", 3, 67.7, ("class_153", "class_170")),
        StockUnit("170_2", "Class 170/171 (2-car)", "dmu", 2, 47.2, ("class_170",)),
        StockUnit("170_3", "Class 170/171 (3-car)", "dmu", 3, 70.8, ("class_170",)),
        StockUnit("220_4", "Class 220 (4-car)", "dmu", 4, 93.3, ("class_221",)),
        StockUnit("221_5", "Class 221 (5-car)", "dmu", 5, 118.7, ("class_221",)),
        StockUnit("230_2", "Class 230 (2-car)", "emu", 2, 37.3, ("class_230",)),
        StockUnit("230_3", "Class 230 (3-car)", "emu", 3, 55.7, ("class_230",)),
        StockUnit("231_4", "Class 231/755/756 (4-car)", "emu", 4, 80.7, ("class_231",)),
        StockUnit("755_3", "Class 755/756 (3-car)", "emu", 3, 65.0, ("class_231",)),
        StockUnit("745_12", "Class 745 (12-car)", "emu", 12, 236.6, ("class_231",)),
        StockUnit("321_4", "Class 321 (4-car)", "emu", 4, 80.1, ("class_321",)),
        StockUnit("350_4", "Class 350 (4-car)", "emu", 4, 81.4, ("class_350",)),
        StockUnit("387_4", "Class 377/387 (4-car)", "emu", 4, 81.6, ("class_387_377",)),
        StockUnit("377_3", "Class 377 (3-car)", "emu", 3, 61.2, ("class_387_377",)),
        StockUnit("43_loco", "Class 43 Power Car", "loco", 1, 17.8, ("class_43",)),
        StockUnit("90_loco", "Class 90 Loco", "loco", 1, 18.8, ("class_90",)),
        StockUnit("mk3", "Mk3 Coach", "coach", 1, 23.0, ("class_43", "class_90")),
        StockUnit("mk4", "Mk4 Coach", "coach", 1, 23.0, ("class_90",)),
        StockUnit("dvt", "Mk3/Mk4 DVT", "coach", 1, 19.0, ("class_90",)),
    )
}

CATALOG: tuple[StockUnit, ...] = tuple(BR_STOCK_CATALOG.values())


@dataclass(frozen=True)
class FormationPreset:
    label: str
    items: tuple[tuple[str, int], ...]


def compute_formation(items: Sequence[tuple[str, int]]) -> tuple[int, int, str]:
    length_m = 0.0
    coaches = 0
    labels = []
    for unit_id, count in items:
        if count <= 0:
            continue
        unit = BR_STOCK_CATALOG[unit_id]
        length_m += unit.length_m * count
        coaches += unit.coaches * count
        labels.append(f"{unit.label} ×{count}")
    return round(length_m), coaches, " + ".join(labels)


_PRESETS: dict[str, tuple[FormationPreset, ...]] = {
    "class_800": (
        FormationPreset("80X 5c", (("80x_5", 1),)),
        FormationPreset("80X 9c", (("80x_9", 1),)),
        FormationPreset("80X 5+5", (("80x_5", 2),)),
        FormationPreset("180 5c", (("180_5", 1),)),
    ),
    "class_350": (
        FormationPreset("350 4c", (("350_4", 1),)),
        FormationPreset("350 4+4", (("350_4", 2),)),
        FormationPreset("350 4+4+4", (("350_4", 3),)),
    ),
    "class_43": tuple(
        FormationPreset(f"43 ×2 + {n} Mk3", (("43_loco", 2), ("mk3", n)))
        for n in (5, 8, 9)
    ),
    "class_90": (
        FormationPreset("90 + 8 Mk4 + DVT", (("90_loco", 1), ("mk4", 8), ("dvt", 1))),
        FormationPreset("90 + 9 Mk4 + DVT", (("90_loco", 1), ("mk4", 9), ("dvt", 1))),
    ),
}

for _profile, _unit_ids in {
    "class_153": ("142_2", "150_2", "153_1"),
    "class_170": ("158_2", "158_3", "170_2", "170_3"),
    "class_221": ("220_4", "221_5"),
    "class_230": ("230_2", "230_3"),
    "class_231": ("755_3", "231_4", "745_12"),
    "class_321": ("321_4",),
    "class_387_377": ("377_3", "387_4"),
}.items():
    _PRESETS[_profile] = tuple(
        FormationPreset(BR_STOCK_CATALOG[unit_id].label.replace("Class ", ""), ((unit_id, 1),))
        for unit_id in _unit_ids[:4]
    )



_PRESETS["class_321"] = tuple(
    FormationPreset(label, (("321_4", count),))
    for label, count in (("321 4c", 1), ("321 4+4", 2), ("321 4+4+4", 3))
)


def quick_presets_for_profile(profile_id: str) -> tuple[FormationPreset, ...]:
    return _PRESETS.get(profile_id, ())
