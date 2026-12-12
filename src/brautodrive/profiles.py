"""Loader and writer for JSON train profiles and screen-region profiles."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
import re
import shutil
import sys
from typing import Optional


@dataclass
class TrainProfile:
    id: str
    name: str
    control_mode: str = "combined"  # "combined" (W/S) or "two_handle" (W/S + A/D)
    power_notches: int = 4
    brake_notches: int = 8
    notched_power: bool = True
    notched_brakes: bool = False
    power_full_range_ms: int = 980
    brake_full_range_ms: int = 755
    power_delay_ms: int = 50
    brake_delay_ms: int = 50
    power_up_key: str = "w"
    power_down_key: str = "s"
    brake_apply_key: str = "a"
    brake_release_key: str = "d"
    eb_key: str = "e"
    a_max_tract: Optional[float] = None
    a_max_brake: Optional[float] = None
    brake_curve: Optional[dict] = None
    tract_curve: Optional[dict] = None

    @classmethod
    def from_dict(cls, data: dict) -> "TrainProfile":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)

    def to_dict(self) -> dict:
        d = asdict(self)
        # Keep JSON concise by omitting default key overrides unless customized
        defaults = {
            "power_up_key": "w",
            "power_down_key": "s",
            "brake_apply_key": "a",
            "brake_release_key": "d",
            "eb_key": "e",
        }
        for k, v in defaults.items():
            if d.get(k) == v:
                d.pop(k, None)
        if not d.get("brake_curve"):
            d.pop("brake_curve", None)
        if not d.get("tract_curve"):
            d.pop("tract_curve", None)
        if d.get("a_max_tract") is None:
            d.pop("a_max_tract", None)
        if d.get("a_max_brake") is None:
            d.pop("a_max_brake", None)
        return d


CENTER_HUD_REGION_KEYS: tuple[str, ...] = (
    "now_speed",
    "speed_limit",
    "signal",
    "distance",
    "throttle_gauge",
)

GOA4_REGION_KEYS: tuple[str, ...] = (
    "goa4_summary",
    "goa4_start_btn",
    "goa4_sidebar_header",
    "goa4_origin",
    "goa4_route_cards",
    "consist_stats",
)


@dataclass
class RegionProfile:
    name: str
    description: str
    reference_size: tuple[int, int]
    regions: dict[str, dict[str, int]]
    min_dot_area: int = 16
    ocr_scale: int = 3
    ocr_border: int = 0
    ocr_median_filter: bool = True
    two_handle_hud_shift_x: int = 0

    def regions_for_control_mode(self, control_mode: str) -> dict[str, dict[str, int]]:
        """Return effective capture regions for `combined` or `two_handle` trains.

        In British Railway's centered bottom HUD, two-handle trains add a second handle
        card to the right of the first, shifting the bottom-center HUD left by half a
        handle-card pitch (`two_handle_hud_shift_x`).
        """
        if control_mode != "two_handle" or self.two_handle_hud_shift_x == 0:
            return self.regions
        dx = int(self.two_handle_hud_shift_x)
        out: dict[str, dict[str, int]] = {}
        for k, box in self.regions.items():
            if k in CENTER_HUD_REGION_KEYS:
                out[k] = {
                    "left": max(0, int(box["left"]) + dx),
                    "top": int(box["top"]),
                    "width": int(box["width"]),
                    "height": int(box["height"]),
                }
            else:
                out[k] = box
        if "throttle_gauge" in out:
            brake_box = out["throttle_gauge"]
            out.setdefault("brake_gauge", dict(brake_box))
            if "power_gauge" not in out:
                pitch = abs(dx) * 2
                out["power_gauge"] = {
                    "left": int(brake_box["left"]) + pitch,
                    "top": int(brake_box["top"]),
                    "width": int(brake_box["width"]),
                    "height": int(brake_box["height"]),
                }
        return out

    def to_dict(self) -> dict:
        d = {
            "description": self.description,
            "reference_size": [int(self.reference_size[0]), int(self.reference_size[1])],
            "min_dot_area": int(self.min_dot_area),
            "ocr_scale": int(self.ocr_scale),
            "ocr_border": int(self.ocr_border),
            "ocr_median_filter": bool(self.ocr_median_filter),
            "regions": {k: _xyxy_from_box(v) for k, v in self.regions.items()},
        }
        if self.two_handle_hud_shift_x:
            d["two_handle_hud_shift_x"] = int(self.two_handle_hud_shift_x)
        return d


def _profiles_dir() -> str:
    """Locate the project `profiles/` directory (or user config dir if frozen)."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    candidate = os.path.join(base, "profiles")
    if os.path.isdir(candidate):
        return candidate
    cwd_candidate = os.path.join(os.getcwd(), "profiles")
    if os.path.isdir(cwd_candidate):
        return cwd_candidate
    user_dir = os.path.expanduser("~/.config/brautodrive/profiles")
    os.makedirs(user_dir, exist_ok=True)
    if hasattr(sys, "_MEIPASS"):
        bundled = os.path.join(sys._MEIPASS, "profiles")
        if os.path.isdir(bundled):
            for fname in os.listdir(bundled):
                src = os.path.join(bundled, fname)
                dst = os.path.join(user_dir, fname)
                if os.path.isfile(src) and not os.path.exists(dst):
                    try:
                        shutil.copy2(src, dst)
                    except OSError:
                        pass
    return user_dir


def trains_json_path() -> str:
    return os.path.join(_profiles_dir(), "trains.json")


def regions_json_path() -> str:
    return os.path.join(_profiles_dir(), "regions.json")


def slugify_train_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug or "custom_train"


def slugify_profile_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", name.lower()).strip("_-")
    return slug or "custom_region"


def load_train_profiles(path: Optional[str] = None) -> tuple[list[TrainProfile], str]:
    """Return (list_of_profiles, default_train_id)."""
    p = path or trains_json_path()
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        trains = [TrainProfile.from_dict(item) for item in data.get("trains", [])]
        default_id = data.get("default_train") or (trains[0].id if trains else "class_800")
        if trains:
            return trains, default_id
    except (OSError, ValueError, KeyError):
        pass
    fallback = TrainProfile(id="class_800", name="Class 180/80X")
    return [fallback], fallback.id


def save_train_profiles(
    trains: list[TrainProfile],
    default_train: Optional[str] = None,
    path: Optional[str] = None,
) -> str:
    """Persist train profiles back to `profiles/trains.json`."""
    p = path or trains_json_path()
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = {
        "default_train": default_train or (trains[0].id if trains else "class_800"),
        "trains": [t.to_dict() for t in trains],
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return p


def upsert_train_profile(profile: TrainProfile, path: Optional[str] = None) -> list[TrainProfile]:
    """Add or update a train profile in `profiles/trains.json` and return updated list."""
    trains, default_id = load_train_profiles(path)
    replaced = False
    for i, t in enumerate(trains):
        if t.id == profile.id:
            trains[i] = profile
            replaced = True
            break
    if not replaced:
        trains.append(profile)
    save_train_profiles(trains, default_train=default_id, path=path)
    return trains


def _box_from_xyxy(coords: list[int]) -> dict[str, int]:
    x1, y1, x2, y2 = [int(v) for v in coords]
    return {"left": x1, "top": y1, "width": x2 - x1, "height": y2 - y1}


def _xyxy_from_box(box: dict[str, int]) -> list[int]:
    x1 = int(box["left"])
    y1 = int(box["top"])
    x2 = x1 + int(box["width"])
    y2 = y1 + int(box["height"])
    return [x1, y1, x2, y2]


def load_region_profiles(path: Optional[str] = None) -> tuple[dict[str, RegionProfile], str]:
    """Return (profiles_by_name, platform_default_name)."""
    p = path or regions_json_path()
    profiles: dict[str, RegionProfile] = {}
    default_name = "sober_1080p_windowed" if sys.platform == "linux" else "win_4k"
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        default_name = data.get(
            "default_linux" if sys.platform == "linux" else "default_win32",
            default_name,
        )
        for name, cfg in data.get("profiles", {}).items():
            ref = cfg.get("reference_size", [1920, 1080])
            regs = {k: _box_from_xyxy(v) for k, v in cfg.get("regions", {}).items()}
            profiles[name] = RegionProfile(
                name=name,
                description=cfg.get("description", name),
                reference_size=(int(ref[0]), int(ref[1])),
                regions=regs,
                min_dot_area=int(cfg.get("min_dot_area", 16)),
                ocr_scale=int(cfg.get("ocr_scale", 3)),
                ocr_border=int(cfg.get("ocr_border", 0)),
                ocr_median_filter=bool(cfg.get("ocr_median_filter", True)),
                two_handle_hud_shift_x=int(cfg.get("two_handle_hud_shift_x", 0)),
            )
    except (OSError, ValueError, KeyError):
        pass

    if not profiles:
        profiles["default"] = RegionProfile(
            name="default",
            description="Empty fallback (configure in Region Editor)",
            reference_size=(1920, 1080),
            regions={},
        )
        default_name = "default"

    if default_name not in profiles:
        default_name = next(iter(profiles))
    return profiles, default_name


def _read_region_defaults(path: str) -> tuple[Optional[str], Optional[str]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("default_linux"), data.get("default_win32")
    except (OSError, ValueError):
        return None, None


def save_region_profiles(
    profiles: dict[str, RegionProfile],
    default_linux: Optional[str] = None,
    default_win32: Optional[str] = None,
    path: Optional[str] = None,
) -> str:
    """Persist region profiles back to `profiles/regions.json`."""
    p = path or regions_json_path()
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    prev_linux, prev_win32 = _read_region_defaults(p)
    fallback = next(iter(profiles)) if profiles else "sober_1080p_windowed"

    eff_linux = default_linux or prev_linux or fallback
    eff_win32 = default_win32 or prev_win32 or fallback
    if profiles:
        if eff_linux not in profiles:
            eff_linux = fallback
        if eff_win32 not in profiles:
            eff_win32 = fallback

    payload = {
        "default_linux": eff_linux,
        "default_win32": eff_win32,
        "profiles": {name: prof.to_dict() for name, prof in profiles.items()},
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return p


def upsert_region_profile(
    profile: RegionProfile,
    set_as_default: bool = False,
    path: Optional[str] = None,
) -> tuple[dict[str, RegionProfile], str]:
    """Add or update a region profile in `profiles/regions.json`."""
    p = path or regions_json_path()
    profiles, default_name = load_region_profiles(p)
    profiles[profile.name] = profile
    def_linux = profile.name if (set_as_default and sys.platform == "linux") else None
    def_win32 = profile.name if (set_as_default and sys.platform != "linux") else None
    save_region_profiles(profiles, default_linux=def_linux, default_win32=def_win32, path=p)
    if set_as_default:
        default_name = profile.name
    return profiles, default_name


def delete_region_profile(
    name: str,
    path: Optional[str] = None,
) -> tuple[dict[str, RegionProfile], str]:
    """Delete a region profile from `profiles/regions.json` (refuses deleting the last one)."""
    p = path or regions_json_path()
    profiles, _ = load_region_profiles(p)
    if name not in profiles:
        raise KeyError(f"Unknown region profile: {name}")
    if len(profiles) <= 1:
        raise ValueError("Cannot delete the last remaining region profile")
    del profiles[name]
    save_region_profiles(profiles, path=p)
    return load_region_profiles(p)
