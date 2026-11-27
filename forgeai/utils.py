"""Shared utility helpers for hashing, serialization, normalization, and git metadata."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    """Compute SHA-256 hex digest of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _json_default(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def hash_json(obj: Any) -> str:
    """Compute deterministic SHA-256 hash of a JSON-serializable object or Pydantic model."""
    payload = json.dumps(obj, sort_keys=True, default=_json_default, ensure_ascii=False)
    return sha256_text(payload)


def write_json(path: Path, data: Any) -> None:
    """Write JSON atomically with UTF-8 encoding and clean indentation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, default=_json_default, ensure_ascii=False)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(payload + "\n", encoding="utf-8")
    tmp_path.replace(path)


def read_json(path: Path) -> Any:
    """Read and parse a JSON file."""
    return json.loads(path.read_text(encoding="utf-8"))


def write_text(path: Path, content: str) -> None:
    """Write UTF-8 text atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(path)


def generate_run_id(prefix: str = "run") -> str:
    """Generate a collision-free run ID using UTC timestamp and random suffix."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    short_uid = uuid.uuid4().hex[:6]
    clean_prefix = re.sub(r"[^a-zA-Z0-9_-]+", "_", prefix).strip("_") or "run"
    return f"{clean_prefix}_{stamp}_{short_uid}"


def get_git_hash(cwd: Path | None = None) -> str:
    """Return the current git commit hash, or 'uncommitted' / 'unknown' if unavailable."""
    target = cwd or Path.cwd()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
        return "uncommitted"
    except Exception:
        return "unknown"


def normalize_text(text: str) -> str:
    """Lowercase, collapse whitespace, and strip trivial punctuation for matching."""
    text = text.lower()
    text = re.sub(r"[\u2018\u2019]", "'", text)
    text = re.sub(r"[\u201c\u201d]", '"', text)
    text = re.sub(r"[^a-z0-9.%$/\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text
