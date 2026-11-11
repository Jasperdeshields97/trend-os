"""Reads config/sources.toml and config/sounds.tsv. Fails with a clear message on a bad file."""
from __future__ import annotations

import csv
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .limiter import HostRule


class ConfigError(ValueError):
    """The config is missing or malformed."""


@dataclass(frozen=True)
class Config:
    rules: dict[str, HostRule]
    targets: dict[str, tuple[str, ...]]
    niche_terms: tuple[str, ...]
    wall_clock_s: int


def load(config_dir: Path) -> Config:
    try:
        raw = tomllib.loads((config_dir / "sources.toml").read_text(encoding="utf-8"))
        rules = {host: HostRule(float(r["gap_s"]), int(r["daily_cap"])) for host, r in raw["hosts"].items()}
        targets = {name: tuple(values) for name, values in raw["targets"].items()}
        niche = tuple(raw["niche_terms"])
        wall = int(raw["brakes"]["wall_clock_s"])
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"bad config in {config_dir}: {exc!r}") from exc
    return Config(rules, {**targets, "instagram_audio": _sounds(config_dir / "sounds.tsv")}, niche, wall)


def _sounds(path: Path) -> tuple[str, ...]:
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            return tuple(row["audio_id"].strip() for row in csv.DictReader(handle, delimiter="\t") if row.get("audio_id"))
    except (OSError, KeyError) as exc:
        raise ConfigError(f"bad sounds file {path}: {exc!r}") from exc
