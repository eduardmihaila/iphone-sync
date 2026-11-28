"""Settings shared by the CLI and the GUI (destination folder, parallel transfers, .AAE files)."""

from __future__ import annotations

import json
from pathlib import Path

from .utils import config_dir, default_destination

DEFAULTS = {"dest": None, "parallel": 3, "include_aae": False, "wifi": True, "devices": {}}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads((config_dir() / "config.json").read_text(encoding="utf-8")))
    except Exception:
        pass
    if not cfg.get("dest"):
        cfg["dest"] = str(default_destination())
    return cfg


def save(cfg: dict) -> None:
    """Merge the given keys into the saved settings (other keys - e.g. known phones - are kept)."""
    try:
        d = config_dir()
        d.mkdir(parents=True, exist_ok=True)
        f = d / "config.json"
        try:
            current = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            current = {}
        current.update({k: v for k, v in cfg.items() if k in DEFAULTS})
        f.write_text(json.dumps(current, indent=2), encoding="utf-8")
    except Exception:
        pass


def as_path(cfg: dict) -> Path:
    return Path(cfg["dest"])
