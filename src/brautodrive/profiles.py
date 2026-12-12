"""Loader and writer for JSON train profiles and screen-region profiles."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
import math
import os
import re
import shutil
import site
import sys
import tempfile
import threading
from typing import Optional

_log = logging.getLogger(__name__)
_PROFILES_IO_LOCK = threading.RLock()


def _parse_bool_field(raw: object, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _parse_int_field(raw: object, default: int, min_val: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        if isinstance(raw, float) and not math.isfinite(raw):
            return default
        val = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return max(min_val, val)


def _parse_opt_pos_float(raw: object) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return val


def _atomic_write_json(path: str, payload: object) -> str:
    """Atomically serialize JSON to ``path`` via temporary file + ``os.replace``."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with _PROFILES_IO_LOCK:
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent or None)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    return path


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
    power_modes: Optional[list[str]] = None

    @classmethod
    def from_dict(cls, data: object) -> "TrainProfile":
        if not isinstance(data, dict):
            raise ValueError("TrainProfile entry must be a JSON object")
        raw_id = data.get("id")
        raw_name = data.get("name")
        pid = str(raw_id).strip() if raw_id is not None else ""
        pname = str(raw_name).strip() if raw_name is not None else ""
        if not pid and not pname:
            raise ValueError("TrainProfile requires 'id' or 'name'")
        if not pid:
            pid = slugify_train_id(pname)
        if not pname:
            pname = pid

        cm = str(data.get("control_mode", "combined") or "combined").strip().lower()
        if cm not in ("combined", "two_handle"):
            cm = "combined"

        def _key_or(field_name: str, default_key: str) -> str:
            val = data.get(field_name)
            if val is None:
                return default_key
            s = str(val).strip()
            return s if s else default_key

        raw_bc = data.get("brake_curve")
        raw_tc = data.get("tract_curve")
        raw_pm = data.get("power_modes")
        power_modes: Optional[list[str]] = None
        if isinstance(raw_pm, (list, tuple)):
            cleaned = [str(m).strip() for m in raw_pm if m is not None and str(m).strip()]
            power_modes = cleaned or None

        return cls(
            id=pid,
            name=pname,
            control_mode=cm,
            power_notches=_parse_int_field(data.get("power_notches"), 4, 1),
            brake_notches=_parse_int_field(data.get("brake_notches"), 8, 1),
            notched_power=_parse_bool_field(data.get("notched_power"), True),
            notched_brakes=_parse_bool_field(data.get("notched_brakes"), False),
            power_full_range_ms=_parse_int_field(data.get("power_full_range_ms"), 980, 1),
            brake_full_range_ms=_parse_int_field(data.get("brake_full_range_ms"), 755, 1),
            power_delay_ms=_parse_int_field(data.get("power_delay_ms"), 50, 0),
            brake_delay_ms=_parse_int_field(data.get("brake_delay_ms"), 50, 0),
            power_up_key=_key_or("power_up_key", "w"),
            power_down_key=_key_or("power_down_key", "s"),
            brake_apply_key=_key_or("brake_apply_key", "a"),
            brake_release_key=_key_or("brake_release_key", "d"),
            eb_key=_key_or("eb_key", "e"),
            a_max_tract=_parse_opt_pos_float(data.get("a_max_tract")),
            a_max_brake=_parse_opt_pos_float(data.get("a_max_brake")),
            brake_curve=dict(raw_bc) if isinstance(raw_bc, dict) else None,
            tract_curve=dict(raw_tc) if isinstance(raw_tc, dict) else None,
            power_modes=power_modes,
        )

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
        if not d.get("power_modes"):
            d.pop("power_modes", None)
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
            return {k: dict(v) for k, v in self.regions.items()}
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
                out[k] = dict(box)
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
    bundled_candidates: list[str] = []
    if hasattr(sys, "_MEIPASS"):
        bundled_candidates.append(os.path.join(sys._MEIPASS, "profiles"))
    bundled_candidates.append(os.path.join(sys.prefix, "share", "brautodrive", "profiles"))
    user_base = getattr(site, "USER_BASE", None)
    if user_base:
        bundled_candidates.append(os.path.join(user_base, "share", "brautodrive", "profiles"))
    for bundled in bundled_candidates:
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
        with _PROFILES_IO_LOCK:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        if isinstance(data, dict):
            raw_trains = data.get("trains", [])
            trains: list[TrainProfile] = []
            if isinstance(raw_trains, list):
                for item in raw_trains:
                    try:
                        trains.append(TrainProfile.from_dict(item))
                    except (ValueError, TypeError, KeyError, AttributeError) as exc:
                        _log.warning("Skipping malformed train profile entry in %s: %s", p, exc)
            if trains:
                raw_default = data.get("default_train")
                default_id = str(raw_default).strip() if isinstance(raw_default, str) and raw_default.strip() else trains[0].id
                if not any(t.id == default_id for t in trains):
                    default_id = trains[0].id
                return trains, default_id
    except (OSError, ValueError, TypeError, KeyError) as exc:
        _log.debug("Failed to load train profiles from %s: %s", p, exc)
    fallback = TrainProfile(id="class_800", name="Class 180/80X")
    return [fallback], fallback.id


def save_train_profiles(
    trains: list[TrainProfile],
    default_train: Optional[str] = None,
    path: Optional[str] = None,
) -> str:
    """Persist train profiles back to `profiles/trains.json`."""
    p = path or trains_json_path()
    payload = {
        "default_train": default_train or (trains[0].id if trains else "class_800"),
        "trains": [t.to_dict() for t in trains],
    }
    return _atomic_write_json(p, payload)


def upsert_train_profile(profile: TrainProfile, path: Optional[str] = None) -> list[TrainProfile]:
    """Add or update a train profile in `profiles/trains.json` and return updated list."""
    with _PROFILES_IO_LOCK:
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


def _box_from_xyxy(coords: object) -> dict[str, int]:
    if not isinstance(coords, (list, tuple)) or len(coords) != 4:
        raise ValueError(f"Region box requires 4 coordinates, got {coords!r}")
    x1, y1, x2, y2 = [int(v) for v in coords]
    return {"left": x1, "top": y1, "width": max(1, x2 - x1), "height": max(1, y2 - y1)}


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
    default_name = "sober_1080p_windowed" if sys.platform == "linux" else "win_1080p_f"
    try:
        with _PROFILES_IO_LOCK:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        if isinstance(data, dict):
            raw_default = data.get("default_linux" if sys.platform == "linux" else "default_win32")
            if isinstance(raw_default, str) and raw_default.strip():
                default_name = raw_default.strip()
            raw_profiles = data.get("profiles", {})
            if isinstance(raw_profiles, dict):
                for name, cfg in raw_profiles.items():
                    if not isinstance(name, str) or not name.strip() or not isinstance(cfg, dict):
                        continue
                    try:
                        ref = cfg.get("reference_size", [1920, 1080])
                        if not isinstance(ref, (list, tuple)) or len(ref) < 2:
                            ref = [1920, 1080]
                        raw_regs = cfg.get("regions", {})
                        regs: dict[str, dict[str, int]] = {}
                        if isinstance(raw_regs, dict):
                            for rk, rv in raw_regs.items():
                                try:
                                    regs[str(rk)] = _box_from_xyxy(rv)
                                except (ValueError, TypeError):
                                    continue
                        profiles[name] = RegionProfile(
                            name=name,
                            description=str(cfg.get("description") or name),
                            reference_size=(max(1, int(ref[0])), max(1, int(ref[1]))),
                            regions=regs,
                            min_dot_area=_parse_int_field(cfg.get("min_dot_area"), 16, 1),
                            ocr_scale=_parse_int_field(cfg.get("ocr_scale"), 3, 1),
                            ocr_border=_parse_int_field(cfg.get("ocr_border"), 0, 0),
                            ocr_median_filter=_parse_bool_field(cfg.get("ocr_median_filter"), True),
                            two_handle_hud_shift_x=_parse_int_field(cfg.get("two_handle_hud_shift_x"), 0, -2000),
                        )
                    except (ValueError, TypeError, KeyError, IndexError) as exc:
                        _log.warning("Skipping malformed region profile %r in %s: %s", name, p, exc)
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        _log.debug("Failed to load region profiles from %s: %s", p, exc)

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
        with _PROFILES_IO_LOCK:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        if not isinstance(data, dict):
            return None, None
        dl = data.get("default_linux")
        dw = data.get("default_win32")
        return (dl if isinstance(dl, str) else None), (dw if isinstance(dw, str) else None)
    except (OSError, ValueError, TypeError):
        return None, None


def save_region_profiles(
    profiles: dict[str, RegionProfile],
    default_linux: Optional[str] = None,
    default_win32: Optional[str] = None,
    path: Optional[str] = None,
) -> str:
    """Persist region profiles back to `profiles/regions.json`."""
    p = path or regions_json_path()
    with _PROFILES_IO_LOCK:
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
        return _atomic_write_json(p, payload)


def upsert_region_profile(
    profile: RegionProfile,
    set_as_default: bool = False,
    path: Optional[str] = None,
) -> tuple[dict[str, RegionProfile], str]:
    """Add or update a region profile in `profiles/regions.json`."""
    p = path or regions_json_path()
    with _PROFILES_IO_LOCK:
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
    with _PROFILES_IO_LOCK:
        profiles, _ = load_region_profiles(p)
        if name not in profiles:
            raise KeyError(f"Unknown region profile: {name}")
        if len(profiles) <= 1:
            raise ValueError("Cannot delete the last remaining region profile")
        del profiles[name]
        save_region_profiles(profiles, path=p)
        return load_region_profiles(p)
