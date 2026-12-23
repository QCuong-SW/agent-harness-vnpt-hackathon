"""General-purpose deterministic enterprise helpers installed into `/tmp/_cr_helpers.py`.

Zero task-specific hardcoding: provides clean, reusable parsing, 1-turn internal
Web/HTML discovery (`SessionHTTP`, `extract_html_overview`), and atomic UTF-8 output
utilities (VND currency, Vietnamese dates, session cookie headers, JSON/CSV writers)
to maximize Pass^3 determinism across all domains.
"""

from __future__ import annotations

import base64
import csv
import json
import re
import urllib.error
import urllib.parse
import urllib.request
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
    if re.fullmatch(r"\d+\.\d+", cleaned):
        val = int(round(float(cleaned)))
        return -val if neg else val
    raise ValueError(f"Cannot parse VND amount: {value!r}")


def parse_date_vn(value: Any) -> str:
    """Normalize common Vietnamese/ISO date strings to 'YYYY-MM-DD'."""
    s = str(value or "").strip()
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
    p = Path(path)
    if not p.is_file():
        return {}
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    return {"Cookie": raw}


def extract_html_overview(html: str) -> dict[str, Any]:
    """Extract links, forms (with input/select names), script URLs, and API routes in 1 call."""
    links = sorted(set(re.findall(r"""href=["']([^"'#]+)["']""", html or "", flags=re.IGNORECASE)))
    scripts = sorted(set(re.findall(r"""<script[^>]+src=["']([^"']+)["']""", html or "", flags=re.IGNORECASE)))
    api_routes = sorted(set(re.findall(r"""["'](/api/[A-Za-z0-9_./\-${}?=&]+)["']""", html or "")))
    forms: list[dict[str, Any]] = []
    for fm in re.finditer(r"""<form\b([^>]*)>(.*?)</form>""", html or "", flags=re.IGNORECASE | re.DOTALL):
        attrs, body = fm.group(1), fm.group(2)
        act_m = re.search(r"""action=["']([^"']*)["']""", attrs, flags=re.IGNORECASE)
        met_m = re.search(r"""method=["']([^"']*)["']""", attrs, flags=re.IGNORECASE)
        fields = sorted(
            set(
                re.findall(
                    r"""<(?:input|select|textarea)\b[^>]*\bname=["']([^"']+)["']""",
                    body,
                    flags=re.IGNORECASE,
                )
            )
        )
        forms.append(
            {
                "action": act_m.group(1) if act_m else "",
                "method": (met_m.group(1) if met_m else "GET").upper(),
                "fields": fields,
            }
        )
    return {
        "links": links[:80],
        "forms": forms[:25],
        "scripts": scripts[:20],
        "api_routes": api_routes[:40],
    }


class SessionHTTP:
    """Zero-dependency HTTP client pre-authenticated with `/app/.session` Cookie header."""

    def __init__(self, base_url: str = "", session_path: str = "/app/.session", timeout: float = 20.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = read_session_cookie(session_path)
        self.timeout = timeout

    def _url(self, path_or_url: str) -> str:
        if path_or_url.startswith(("http://", "https://")):
            return path_or_url
        return f"{self.base_url}/{path_or_url.lstrip('/')}"

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        data: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        hdrs = {**self.headers, **(extra_headers or {})}
        req = urllib.request.Request(self._url(path_or_url), data=data, headers=hdrs, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace")

    def get_text(self, path_or_url: str) -> str:
        _, text = self.request("GET", path_or_url)
        return text

    def get_json(self, path_or_url: str) -> Any:
        _, text = self.request("GET", path_or_url)
        return json.loads(text)

    def post_form(self, path_or_url: str, form: dict[str, Any]) -> tuple[int, str]:
        encoded = urllib.parse.urlencode(form, doseq=True).encode("utf-8")
        return self.request(
            "POST",
            path_or_url,
            data=encoded,
            extra_headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    def post_json(self, path_or_url: str, payload: Any) -> tuple[int, str]:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.request(
            "POST",
            path_or_url,
            data=raw,
            extra_headers={"Content-Type": "application/json"},
        )

    def overview(self, path_or_url: str = "/") -> dict[str, Any]:
        code, html = self.request("GET", path_or_url)
        info = extract_html_overview(html)
        info["status"] = code
        return info


def write_json_utf8(path: str | Path, data: Any) -> Path:
    """Atomically write strict RFC-8259 UTF-8 JSON (no BOM, no NaN/Infinity)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    serialized = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    tmp.write_text(serialized, encoding="utf-8")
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
import csv, json, re, urllib.error, urllib.parse, urllib.request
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
    p = Path(path)
    if not p.is_file():
        return {}
    raw = p.read_text(encoding="utf-8").strip()
    return {"Cookie": raw} if raw else {}

def extract_html_overview(html: str) -> dict:
    links = sorted(set(re.findall(r"""href=["']([^"'#]+)["']""", html or "", flags=re.I)))
    scripts = sorted(set(re.findall(r"""<script[^>]+src=["']([^"']+)["']""", html or "", flags=re.I)))
    api_routes = sorted(set(re.findall(r"""["'](/api/[A-Za-z0-9_./\-${}?=&]+)["']""", html or "")))
    forms = []
    for fm in re.finditer(r"""<form\b([^>]*)>(.*?)</form>""", html or "", flags=re.I | re.S):
        attrs, body = fm.group(1), fm.group(2)
        act_m = re.search(r"""action=["']([^"']*)["']""", attrs, flags=re.I)
        met_m = re.search(r"""method=["']([^"']*)["']""", attrs, flags=re.I)
        fields = sorted(set(re.findall(r"""<(?:input|select|textarea)\b[^>]*\bname=["']([^"']+)["']""", body, flags=re.I)))
        forms.append({"action": act_m.group(1) if act_m else "", "method": (met_m.group(1) if met_m else "GET").upper(), "fields": fields})
    return {"links": links[:80], "forms": forms[:25], "scripts": scripts[:20], "api_routes": api_routes[:40]}

class SessionHTTP:
    def __init__(self, base_url: str = "", session_path: str = "/app/.session", timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self.headers = read_session_cookie(session_path)
        self.timeout = timeout

    def _url(self, path_or_url: str) -> str:
        return path_or_url if path_or_url.startswith(("http://", "https://")) else f"{self.base_url}/{path_or_url.lstrip('/')}"

    def request(self, method: str, path_or_url: str, *, data=None, extra_headers=None):
        hdrs = {**self.headers, **(extra_headers or {})}
        req = urllib.request.Request(self._url(path_or_url), data=data, headers=hdrs, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace")

    def get_text(self, path_or_url: str) -> str:
        return self.request("GET", path_or_url)[1]

    def get_json(self, path_or_url: str):
        return json.loads(self.get_text(path_or_url))

    def post_form(self, path_or_url: str, form: dict):
        return self.request("POST", path_or_url, data=urllib.parse.urlencode(form, doseq=True).encode("utf-8"), extra_headers={"Content-Type": "application/x-www-form-urlencoded"})

    def post_json(self, path_or_url: str, payload):
        return self.request("POST", path_or_url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), extra_headers={"Content-Type": "application/json"})

    def overview(self, path_or_url: str = "/") -> dict:
        code, html = self.request("GET", path_or_url)
        info = extract_html_overview(html)
        info["status"] = code
        return info

def write_json_utf8(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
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
