# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware Hub — JSON config in ~/.config/hardware-hub/config.json."""
import json, os
from copy import deepcopy
from pathlib import Path

DIR = Path.home() / ".config" / "hardware-hub"
FILE = DIR / "config.json"

DEFAULT = {
    "fan_presets": {
        "quiet":   {"kraken_pump": 80,  "kraken_fan": 60,  "gpu": 40, "motherboard": 70},
        "balanced":{"kraken_pump": 120, "kraken_fan": 100, "gpu": 55, "motherboard": 80},
        "game":    {"kraken_pump": 180, "kraken_fan": 160, "gpu": 75, "motherboard": 90},
        "silent":  {"kraken_pump": 50,  "kraken_fan": 30,  "gpu": 30, "motherboard": 60},
        "full":    {"kraken_pump": 255, "kraken_fan": 255, "gpu": 100, "motherboard": 100},
    },
    "last_preset": "balanced",
    "fan_manual": {},
    "nzxt_display": {"mode": "base", "brightness": 80, "orientation": 0, "last_image": "",
                     "carousel": {"items": ["base", "cam_dual", "cam_triple"], "duration_ms": 5000},
                     "gradient": "thermal", "custom_gradient": ["#6B00DE", "#D600BF"],
                     "clock_12h": False, "metrics": {"base": ["liquid"],
                         "cam_dual": ["cpu_temp", "gpu_temp"],
                         "cam_triple": ["gpu_temp", "cpu_temp", "liquid"],
                         "info_triple": ["cpu_temp", "gpu_temp", "liquid"]},
                     "thickness": 76,
                     "lcd_sensor_interval_ms": 2000,
                     # LCD stream frame interval for the Kraken 2023 Elite. 1000 is NZXT CAM's own and
                     # the proven value; 100..1000 is accepted, anything else falls back to 1000.
                     "lcd_stream_interval_ms": 1000},
    "rgb_last_color": "#9B30E0",
    "rgb_last_effect": "static",
    "rgb_devices": {},
    "lighting_profiles": {},
    # The look of the window: graphite, paper, terminal or ocean. Never part of a profile.
    "theme": "graphite",
    # How a temperature is shown, in the window and on the pump glass: "c" (Celsius) or "f"
    # (Fahrenheit). Display only: readings, thresholds and everything saved stay in Celsius.
    # Like the theme it is never part of a profile.
    "temp_unit": "c",
}
# Two keys are not among the defaults, because load() works them out:
#   "apply_on_start"  the switch "Apply my settings when the app starts" (main_window)
#   "applied_parts"   which parts of the settings the user has ever applied. Only those are the
#                     user's own; the rest are this file's defaults, which are shown in the window
#                     and never written to a device by anything but the Apply that sets them.
# A machine without settings has the switch off and no applied part.
# part -> how the keys of its edits begin (PendingChanges). The lights part is the colour and
# effect for all lights, which is what a start applies; one device's own colour is not part of it.
PARTS = {"fans": "fans.", "lights": "rgb.all.", "display": "display."}


def _fresh() -> dict:
    """A machine without settings of its own: the defaults, and none of them is the user's."""
    return {**deepcopy(DEFAULT), "apply_on_start": False, "applied_parts": []}


def load() -> dict:
    try:
        with open(FILE) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return _fresh()
        # A file that names no applied parts is from before the switch and the parts existed. If
        # an Apply saved it (an Apply saves the whole config, "last_preset" too; the theme, the
        # unit or the switch saved on their own save only themselves), the app has applied all of
        # it at every start and goes on doing so. If not, nothing in it is the user's and nothing
        # is applied. Anything but true or false for the switch means off.
        before = "last_preset" in d and "applied_parts" not in d
        chosen = d.get("apply_on_start", before)
        d["apply_on_start"] = chosen if isinstance(chosen, bool) else False
        parts = d.get("applied_parts", list(PARTS) if before else [])
        d["applied_parts"] = [part for part in PARTS if isinstance(parts, list) and part in parts]
        # merge defaults for any missing keys (forward-compat)
        for k, v in DEFAULT.items():
            d.setdefault(k, deepcopy(v))
        if d["temp_unit"] not in ("c", "f"):
            d["temp_unit"] = "c"
        for key in ("fan_presets", "fan_manual", "rgb_devices", "lighting_profiles"):
            if not isinstance(d[key], dict):
                d[key] = deepcopy(DEFAULT[key])
        for name, preset in DEFAULT["fan_presets"].items():
            if not isinstance(d["fan_presets"].get(name), dict):
                d["fan_presets"][name] = deepcopy(preset)
            d["fan_presets"][name].setdefault("motherboard", preset["motherboard"])
        for key, value in list(d["rgb_devices"].items()):
            if not isinstance(value, dict):
                d["rgb_devices"].pop(key)
        if not isinstance(d.get("nzxt_display"), dict):
            d["nzxt_display"] = {}
        # Legacy six-slot overrides become one gradient; only nearby endpoint
        # pairs migrate so arbitrary hand-picked colors fall back to Thermal.
        nzxt = d["nzxt_display"]
        from .lcd_render import GRADIENTS, METRICS, valid_hex
        if "gradient" not in nzxt:
            palettes = nzxt.get("palettes", {})
            old = palettes.get(nzxt.get("mode")) if isinstance(palettes, dict) else None
            if old is None and isinstance(palettes, dict):
                old = next((v for v in palettes.values() if isinstance(v, list)), None)
            nzxt["gradient"] = "thermal"
            if isinstance(old, list) and len(old) == 6 and valid_hex(old[0]) and valid_hex(old[1]):
                pair = (old[0].upper(), (old[2] if nzxt.get("mode") in ("base", "base_gif")
                                         and valid_hex(old[2]) else old[1]).upper())
                legacy = bytes.fromhex(pair[0][1:] + pair[1][1:])
                pairs = {name: bytes.fromhex(stops[0][1:] + stops[-1][1:])
                         for name, (_, stops) in GRADIENTS.items()}
                nearest = min(pairs, key=lambda name: sum((a - b) ** 2 for a, b in zip(legacy, pairs[name])))
                if max(abs(a - b) for a, b in zip(legacy, pairs[nearest])) <= 16:
                    nzxt["gradient"] = nearest
        nzxt.pop("palettes", None)
        for name, value in DEFAULT["nzxt_display"].items():
            nzxt.setdefault(name, deepcopy(value))
        # Older Legacy mode IDs retain their former cell count in the new template.
        legacy = {"info_single": ["cpu_temp"], "info_dual": ["cpu_temp", "gpu_temp"],
                  "info_quad": ["cpu_temp", "gpu_temp", "liquid", "gpu_load"]}
        if nzxt.get("mode") in legacy:
            old = nzxt["mode"]
            if not isinstance(nzxt["metrics"], dict):
                nzxt["metrics"] = {}
            nzxt["metrics"]["info_triple"] = legacy[old]
            nzxt["mode"] = "info_triple"
        limits = {"base": (1, 1), "cam_dual": (2, 2), "cam_triple": (3, 3), "info_triple": (1, 4)}
        selections = nzxt["metrics"] if isinstance(nzxt["metrics"], dict) else {}
        nzxt["metrics"] = {key: (value if isinstance(value, list) and
                            limits[key][0] <= len(value) <= limits[key][1] and
                            all(isinstance(k, str) and k in METRICS for k in value) and
                            len(set(value)) == len(value) else default.copy())
                           for key, default in DEFAULT["nzxt_display"]["metrics"].items()
                           for value in (selections.get(key),)}
        if type(nzxt["thickness"]) is not int or not 20 <= nzxt["thickness"] <= 120:
            nzxt["thickness"] = 76
        # Config JSON is persisted input; invalid IDs/stops must not crash Qt startup.
        name = nzxt["gradient"]
        if not isinstance(name, str) or (name not in GRADIENTS and name != "custom"):
            nzxt["gradient"] = "thermal"
        stops = nzxt["custom_gradient"]
        if not isinstance(stops, list) or len(stops) != 2 or not all(map(valid_hex, stops)):
            nzxt["custom_gradient"] = DEFAULT["nzxt_display"]["custom_gradient"].copy()
        return d
    except FileNotFoundError:
        return _fresh()
    except Exception:
        return _fresh()


def save(config: dict):
    """Replace the whole applied snapshot, never leave a half-written JSON file."""
    FILE.parent.mkdir(parents=True, exist_ok=True)
    import tempfile
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=FILE.parent, prefix=".config-", delete=False) as f:
            name = f.name
            json.dump(config, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, FILE)
        # The rename is atomic; syncing its directory makes the Apply durable.
        directory = os.open(FILE.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def save_setting(key: str, value):
    """Write one top-level key into the config file; every other key stays as it is on disk.

    For the choices that are not edits (the theme, the temperature unit, the start-up switch):
    saved at once, outside Apply, and also while an Apply runs. A config file that is not a JSON
    object is left alone (ValueError).
    """
    try:
        with open(FILE) as f:
            raw = json.load(f)
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("config file is not a JSON object")
    raw[key] = value
    save(raw)


class PendingChanges:
    """One per window: widget baselines and staged values, never hardware or disk."""
    def __init__(self):
        self.applied = load()
        self.baseline = {}
        self.pending = {}
        self.changed = lambda: None

    def register(self, key, value):
        self.baseline[key] = deepcopy(value)

    def stage(self, key, value):
        if key not in self.baseline:
            raise KeyError(f"Unregistered setting: {key}")
        if value == self.baseline[key]:
            self.pending.pop(key, None)
        else:
            self.pending[key] = deepcopy(value)
        self.changed()

    def discard(self):
        self.pending.clear()
        self.changed()

    def commit(self, keys, config):
        self.applied = deepcopy(config)
        for key in keys:
            self.baseline[key] = deepcopy(self.pending.pop(key))
        self.changed()
