"""General-purpose deterministic enterprise helpers installed into `/tmp/_cr_helpers.py`.

Zero task-specific hardcoding: provides clean, reusable parsing and atomic
UTF-8 output utilities (VND currency, Vietnamese dates, session cookie headers,
JSON/CSV writers) to maximize Pass^3 determinism across all domains.
"""

from __future__ import annotations

import base64
import csv
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from harbor.environments.base import BaseEnvironment

CONTAINER_HELPERS_PATH = "/tmp/_cr_helpers.py"


def parse_vnd(value: Any) -> int:
    """Parse Vietnamese currency representations ('1.250.000 đ', '1,250,000', 1250000) to int."""
    if isinstance(value, bool):
        raise ValueError(f"Boolean is not a VND amount: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    s = str(value or "").strip()
    if not s:
        raise ValueError("Empty VND string")
    neg = s.startswith("-")
    cleaned = re.sub(r"(?i)(vnđ|vnd|đồng|đ|\s)", "", s)
    cleaned = cleaned.lstrip("+-")
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", cleaned):
        digits = re.sub(r"[.,]", "", cleaned)
        return -int(digits) if neg else int(digits)
    if re.fullmatch(r"\d+", cleaned):
        return -int(cleaned) if neg else int(cleaned)
    # Handle decimal like "1250000.0"
    if re.fullmatch(r"\d+\.\d+", cleaned):
        val = int(round(float(cleaned)))
        return -val if neg else val
    raise ValueError(f"Cannot parse VND amount: {value!r}")


def parse_date_vn(value: Any) -> str:
    """Normalize common Vietnamese/ISO date strings to 'YYYY-MM-DD'."""
    s = str(value or "").strip()
    # Strip trailing time if present (e.g. '12/08/2026 14:30:00')
    date_part = s.split()[0] if s else ""
    for pattern, order in (
        (r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})", "dmy"),
        (r"(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})", "ymd"),
    ):
        m = re.fullmatch(pattern, date_part)
        if m:
            a, b, c = map(int, m.groups())
            d = date(c, b, a) if order == "dmy" else date(a, b, c)
            return d.isoformat()
    raise ValueError(f"Cannot parse date: {value!r}")


def read_session_cookie(path: str = "/app/.session") -> dict[str, str]:
    """Read Harbor task session cookie file into an HTTP Cookie header dict."""
    raw = Path(path).read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    return {"Cookie": raw}


def write_json_utf8(path: str | Path, data: Any) -> Path:
    """Atomically write UTF-8 JSON (ensure_ascii=False) creating parent directories."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def write_csv_utf8(path: str | Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> Path:
    """Atomically write UTF-8 CSV with exact header order."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    tmp.replace(target)
    return target


_CONTAINER_HELPER_SOURCE = r'''"""Auto-installed deterministic helpers for run_python scripts (/tmp/_cr_helpers.py)."""
import csv, json, re
from datetime import date
from pathlib import Path

def parse_vnd(value) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Invalid VND: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    s = str(value or "").strip()
    neg = s.startswith("-")
    cleaned = re.sub(r"(?i)(vnđ|vnd|đồng|đ|\s)", "", s).lstrip("+-")
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", cleaned):
        v = int(re.sub(r"[.,]", "", cleaned))
        return -v if neg else v
    if re.fullmatch(r"\d+", cleaned):
        v = int(cleaned)
        return -v if neg else v
    if re.fullmatch(r"\d+\.\d+", cleaned):
        v = int(round(float(cleaned)))
        return -v if neg else v
    raise ValueError(f"Cannot parse VND: {value!r}")

def parse_date_vn(value) -> str:
    s = str(value or "").strip()
    date_part = s.split()[0] if s else ""
    for pat, order in ((r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})", "dmy"), (r"(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})", "ymd")):
        m = re.fullmatch(pat, date_part)
        if m:
            a, b, c = map(int, m.groups())
            d = date(c, b, a) if order == "dmy" else date(a, b, c)
            return d.isoformat()
    raise ValueError(f"Cannot parse date: {value!r}")

def read_session_cookie(path="/app/.session") -> dict:
    raw = Path(path).read_text(encoding="utf-8").strip()
    return {"Cookie": raw} if raw else {}

def write_json_utf8(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)

def write_csv_utf8(path, fieldnames, rows):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    tmp.replace(target)
'''


async def install_container_helpers(environment: BaseEnvironment) -> None:
    """Install `/tmp/_cr_helpers.py` inside the container (never touches `/app/files/`)."""
    encoded = base64.b64encode(_CONTAINER_HELPER_SOURCE.encode("utf-8")).decode("ascii")
    await environment.exec(
        f"python3 -c \"import base64, pathlib; "
        f"pathlib.Path('{CONTAINER_HELPERS_PATH}').write_bytes(base64.b64decode('{encoded}'))\"",
        timeout_sec=15,
    )
