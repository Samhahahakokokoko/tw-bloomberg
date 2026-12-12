"""Where per-user files live (journals, favorites, price zones, push switches, local SQLite...).

On Railway the container disk is wiped by every deploy, so there the files must be on a volume: Railway sets
RAILWAY_VOLUME_MOUNT_PATH when one is attached. Without it the app refuses to start - the deploy fails its health
check and the previous version keeps running - instead of quietly writing to a disk that will disappear.
Elsewhere: DATA_DIR, or ./data in the project.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from loguru import logger

ROOT = Path(__file__).resolve().parents[2]


def resolve_data_dir(env: Mapping[str, str]) -> Path:
    mount = env.get("RAILWAY_VOLUME_MOUNT_PATH")
    if mount:
        return Path(mount)
    if env.get("RAILWAY_ENVIRONMENT_NAME") or env.get("RAILWAY_ENVIRONMENT"):
        raise RuntimeError("No Railway volume is attached: user files would be lost on the next deploy. "
                           "Attach a volume to this service (see docs/M0-ROLLOUT.md).")
    return Path(env.get("DATA_DIR") or ROOT / "data")


DATA_DIR = resolve_data_dir(os.environ)
DATA_DIR.mkdir(parents=True, exist_ok=True)


def data_file(name: str, *, seed: Path | None = None) -> Path:
    """Path of a file or folder in the data directory; `seed` is copied in once if the file does not exist yet."""
    path = DATA_DIR / name
    if seed is not None and not path.exists() and seed.is_file():
        shutil.copyfile(seed, path)
    return path


def read_json(path: str | Path, default: Any) -> Any:
    """A missing file gives `default`. An unreadable one is set aside, never overwritten by the next save."""
    path = Path(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError:
        kept = path.with_name(f"{path.name}.corrupt-{datetime.now():%Y%m%d%H%M%S%f}")
        path.replace(kept)
        logger.error(f"[data] damaged file set aside: {kept.name}")
        return default


def write_json(path: str | Path, data: Any) -> None:
    """Write to a temporary file, then swap: a crash midway leaves the previous version intact."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
