"""Night Mode: a compressor and a limiter on the sound, so quiet speech comes up and
loud bangs come down.

The admin page sets it per source, per category (on, off, or "as its source") and per
channel (on, off, or "as its category"). The server only says which channels have it and with what values: the TVs
run the compressor and limiter themselves (Android's DynamicsProcessing). The web player
doesn't use it.

The values and the steps offered for each are Silora's night mode, which this copies:
one full-range compressor with makeup gain, then a limiter.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy.orm import Session

from .db import get_setting, set_setting
from .models import SourceCategory, SourceChannel

SETTING = "night_mode_params"


def _steps(start: float, stop: float, step: float) -> list[float]:
    out, v = [], start
    while v <= stop + step / 2:
        out.append(round(v, 2))
        v += step
    return out


@dataclass(frozen=True)
class Control:
    key: str
    section: str  # "Compressor" | "Limiter"
    label: str
    unit: str  # "dB" | "ratio" | "ms"
    default: float
    choices: list[float]

    def snap(self, value: float) -> float:
        return min(self.choices, key=lambda c: abs(c - value))

    def format(self, value: float) -> str:
        n = f"{value:g}"
        if self.unit == "dB":
            return n.replace("-", "−") + " dB"
        if self.unit == "ratio":
            return f"{n}:1"
        return f"{n} ms"


CONTROLS = [
    Control("compressor_threshold_db", "Compressor", "Threshold", "dB", -34, _steps(-60, 0, 2)),
    Control("compressor_ratio", "Compressor", "Ratio", "ratio", 4,
            [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20]),
    Control("compressor_knee_db", "Compressor", "Knee", "dB", 6, _steps(0, 12, 1)),
    Control("compressor_attack_ms", "Compressor", "Attack", "ms", 30,
            [1, 2, 5, 10, 15, 20, 30, 50, 75, 100, 150, 200]),
    Control("compressor_release_ms", "Compressor", "Release", "ms", 300,
            [50, 100, 150, 200, 300, 400, 500, 750, 1000, 1500, 2000]),
    Control("compressor_makeup_gain_db", "Compressor", "Makeup gain", "dB", 15, _steps(0, 24, 1)),
    Control("limiter_threshold_db", "Limiter", "Threshold", "dB", -3, _steps(-12, 0, 0.5)),
    Control("limiter_ratio", "Limiter", "Ratio", "ratio", 10, [2, 4, 6, 8, 10, 15, 20, 30, 50]),
    Control("limiter_attack_ms", "Limiter", "Attack", "ms", 1, [0.5, 1, 2, 3, 5, 10]),
    Control("limiter_release_ms", "Limiter", "Release", "ms", 60,
            [10, 20, 30, 40, 60, 80, 100, 150, 200, 300, 500]),
]
BY_KEY = {c.key: c for c in CONTROLS}
DEFAULTS = {c.key: c.default for c in CONTROLS}


def params(s: Session) -> dict[str, float]:
    """The values in use: the defaults, with whatever was changed on the admin page."""
    try:
        stored = json.loads(get_setting(s, SETTING) or "{}")
    except ValueError:
        stored = {}
    out = dict(DEFAULTS)
    for key, value in stored.items() if isinstance(stored, dict) else ():
        if key in BY_KEY and isinstance(value, (int, float)):
            out[key] = BY_KEY[key].snap(float(value))
    return out


def save_params(s: Session, values: dict[str, float]) -> dict[str, float]:
    """Store [values], each snapped to its nearest step; only changes from the defaults are kept."""
    snapped = {k: BY_KEY[k].snap(float(v)) for k, v in values.items() if k in BY_KEY}
    changed = {k: v for k, v in snapped.items() if v != DEFAULTS[k]}
    set_setting(s, SETTING, json.dumps(changed, sort_keys=True))
    return {**DEFAULTS, **snapped}


def category_on(cat: SourceCategory) -> bool:
    """Whether [cat]'s channels have Night Mode, unless they say otherwise."""
    return cat.night_mode if cat.night_mode is not None else bool(cat.source.night_mode)


def is_on(ch: SourceChannel) -> bool:
    """Whether [ch] has Night Mode: its own setting, else its category's, else its source's."""
    if ch.night_mode is not None:
        return ch.night_mode
    if ch.category is not None:
        return category_on(ch.category)
    return bool(ch.source.night_mode)

