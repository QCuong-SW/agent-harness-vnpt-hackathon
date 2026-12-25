"""General-purpose deterministic enterprise helpers installed into `/tmp/_cr_helpers.py`.

Zero task-specific hardcoding: provides clean, reusable parsing, 1-turn internal
Web/HTML discovery (`SessionHTTP`, `extract_html_overview`), and atomic UTF-8 output
utilities (VND currency, Vietnamese dates, session cookie headers, JSON/CSV writers)
to maximize Pass^3 determinism across all domains.
"""

from __future__ import annotations

import base64
import csv
import email
import email.policy
import html.parser
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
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


class _StdHTMLTableParser(html.parser.HTMLParser):
    """Pure-stdlib HTML table parser handling <select><option selected> cleanly."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_table = 0
        self._cur_rows: list[list[str]] | None = None
        self._cur_row: list[str] | None = None
        self._cur_cell: list[str] | None = None
        self._in_select = False
        self._opt_selected = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        ad = dict(attrs)
        if t == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._cur_rows = []
        elif t == "tr" and self._in_table == 1 and self._cur_rows is not None:
            self._cur_row = []
        elif t in ("td", "th") and self._in_table == 1 and self._cur_row is not None:
            self._cur_cell = []
        elif t == "select" and self._cur_cell is not None:
            self._in_select = True
        elif t == "option" and self._in_select:
            self._opt_selected = "selected" in ad

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_table == 1 and self._cur_cell is not None and self._cur_row is not None:
            self._cur_row.append(" ".join("".join(self._cur_cell).split()))
            self._cur_cell = None
        elif t == "tr" and self._in_table == 1 and self._cur_row is not None and self._cur_rows is not None:
            if any(c for c in self._cur_row):
                self._cur_rows.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table > 0:
            if self._in_table == 1 and self._cur_rows is not None:
                if self._cur_rows:
                    self.tables.append(self._cur_rows)
                self._cur_rows = None
            self._in_table -= 1
        elif t == "select":
            self._in_select = False
            self._opt_selected = False
        elif t == "option":
            self._opt_selected = False

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None and (not self._in_select or self._opt_selected):
            self._cur_cell.append(data)


def parse_html_tables(html_text: str) -> list[dict[str, Any]]:
    """Parse all HTML <table> elements into [{'headers': [...], 'rows': [{col: val}], 'raw_rows': [[...]]}]."""
    parser = _StdHTMLTableParser()
    parser.feed(html_text or "")
    out: list[dict[str, Any]] = []
    for raw in parser.tables:
        headers = raw[0]
        body = raw[1:] if len(raw) > 1 else []
        dict_rows = [
            {headers[i]: row[i] for i in range(min(len(headers), len(row)))}
            for row in body
            if len(row) == len(headers)
        ]
        out.append({"headers": headers, "rows": dict_rows, "raw_rows": raw})
    return out


def extract_html_overview(html: str) -> dict[str, Any]:
    """Extract links, forms (with input/select names), tables summary, script URLs, and API routes in 1 call."""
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
    parsed_tables = parse_html_tables(html or "")
    return {
        "links": links[:80],
        "forms": forms[:25],
        "tables": [{"headers": t["headers"], "row_count": len(t["rows"])} for t in parsed_tables[:10]],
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

    def get_tables(self, path_or_url: str) -> list[dict[str, Any]]:
        _, text = self.request("GET", path_or_url)
        return parse_html_tables(text)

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


_TCVN3_MAP: dict[str, str] = {
    "\u00b8": "á", "\u00b5": "à", "\u00b6": "ả", "\u00b7": "ã", "\u00b9": "ạ",
    "\u00a8": "ă", "\u00be": "ắ", "\u00bb": "ằ", "\u00bc": "ẳ", "\u00bd": "ẵ", "\u00c6": "ặ",
    "\u00a9": "â", "\u00ca": "ấ", "\u00c7": "ầ", "\u00c8": "ẩ", "\u00c9": "ẫ", "\u00cb": "ậ",
    "\u00ae": "đ", "\u00a7": "Đ",
    "\u00d0": "é", "\u00cc": "è", "\u00ce": "ẻ", "\u00cf": "ẽ", "\u00d1": "ẹ",
    "\u00aa": "ê", "\u00d5": "ế", "\u00d2": "ề", "\u00d3": "ể", "\u00d4": "ễ", "\u00d6": "ệ",
    "\u00dd": "í", "\u00d7": "ì", "\u00d8": "ỉ", "\u00dc": "ĩ", "\u00de": "ị",
    "\u00e3": "ó", "\u00df": "ò", "\u00e1": "ỏ", "\u00e2": "õ", "\u00e4": "ọ",
    "\u00ab": "ô", "\u00e8": "ố", "\u00e5": "ồ", "\u00e6": "ổ", "\u00e7": "ỗ", "\u00e9": "ộ",
    "\u00ac": "ơ", "\u00ed": "ớ", "\u00ea": "ờ", "\u00eb": "ở", "\u00ec": "ỡ", "\u00ee": "ợ",
    "\u00f3": "ú", "\u00ef": "ù", "\u00f1": "ủ", "\u00f2": "ũ", "\u00f4": "ụ",
    "\u00ad": "ư", "\u00f8": "ứ", "\u00f5": "ừ", "\u00f6": "ử", "\u00f7": "ữ", "\u00f9": "ự",
    "\u00fd": "ý", "\u00fa": "ỳ", "\u00fb": "ỷ", "\u00fc": "ỹ", "\u00fe": "ỵ",
    "\u00a1": "Ă", "\u00a2": "Â", "\u00a3": "Ê", "\u00a4": "Ô", "\u00a5": "Ơ", "\u00a6": "Ư",
}


def decode_legacy_vn(data: str | bytes, *, encoding: str | None = None) -> str:
    """Decode legacy Vietnamese text (TCVN3/ABC, CP1258, UTF-8) into clean Unicode NFC."""
    if isinstance(data, bytes):
        if encoding:
            text = data.decode(encoding, errors="replace")
        else:
            try:
                text = data.decode("utf-8")
                return unicodedata.normalize("NFC", text)
            except UnicodeDecodeError:
                text = data.decode("cp1252", errors="replace")
    else:
        text = data

    if encoding and encoding.lower() in ("tcvn3", "abc"):
        converted = "".join(_TCVN3_MAP.get(ch, ch) for ch in text)
        return unicodedata.normalize("NFC", converted)

    # Auto-detect TCVN3 signature characters when not valid Vietnamese Unicode
    tcvn_hits = sum(1 for ch in text if ch in _TCVN3_MAP)
    if tcvn_hits >= 2 and not any("\u0102" <= ch <= "\u1ef9" for ch in text):
        text = "".join(_TCVN3_MAP.get(ch, ch) for ch in text)
    return unicodedata.normalize("NFC", text)


def read_docx_full(path: str | Path) -> dict[str, Any]:
    """Pure-stdlib Word `.docx` extractor returning paragraphs and all table rows."""
    p = Path(path)
    paragraphs: list[str] = []
    tables: list[list[list[str]]] = []
    with zipfile.ZipFile(p, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return {"paragraphs": [], "tables": []}
        root = ET.fromstring(zf.read("word/document.xml"))
        body = next((el for el in root if el.tag.endswith("}body")), root)
        for child in body:
            if child.tag.endswith("}p"):
                line = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t")).strip()
                if line:
                    paragraphs.append(line)
            elif child.tag.endswith("}tbl"):
                tbl_rows: list[list[str]] = []
                for tr in child:
                    if not tr.tag.endswith("}tr"):
                        continue
                    row_cells: list[str] = []
                    for tc in tr:
                        if not tc.tag.endswith("}tc"):
                            continue
                        cell_txt = " ".join(
                            "".join(t.text or "" for t in p_el.iter() if t.tag.endswith("}t")).strip()
                            for p_el in tc.iter()
                            if p_el.tag.endswith("}p")
                        ).strip()
                        row_cells.append(cell_txt)
                    if row_cells:
                        tbl_rows.append(row_cells)
                tables.append(tbl_rows)
    return {"paragraphs": paragraphs, "tables": tables}


def read_pptx_full(path: str | Path) -> list[dict[str, Any]]:
    """Pure-stdlib PowerPoint `.pptx` extractor returning slide texts in order."""
    p = Path(path)
    slides_out: list[dict[str, Any]] = []
    with zipfile.ZipFile(p, "r") as zf:
        slide_names = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda s: int(re.search(r"(\d+)\.xml$", s).group(1)),  # type: ignore[union-attr]
        )
        for idx, sname in enumerate(slide_names, start=1):
            root = ET.fromstring(zf.read(sname))
            lines = [t.text.strip() for t in root.iter() if t.tag.endswith("}t") and t.text and t.text.strip()]
            slides_out.append({"slide": idx, "lines": lines, "text": "\n".join(lines)})
    return slides_out


def read_eml_full(path: str | Path) -> dict[str, Any]:
    """Pure-stdlib RFC-822 `.eml` parser extracting headers, plain/html body, and attachment names."""
    raw = Path(path).read_bytes()
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    bodies: list[str] = []
    attachments: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            fname = part.get_filename()
            if fname:
                attachments.append(str(fname))
            elif part.get_content_type() == "text/plain":
                bodies.append(str(part.get_content()))
    else:
        bodies.append(str(msg.get_content()))
    return {
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "cc": str(msg.get("Cc") or ""),
        "date": str(msg.get("Date") or ""),
        "subject": str(msg.get("Subject") or ""),
        "body": "\n".join(bodies).strip(),
        "attachments": attachments,
    }


_CONTAINER_HELPER_SOURCE = r'''"""Auto-installed deterministic helpers for run_python scripts (/tmp/_cr_helpers.py)."""
import csv, email, email.policy, html.parser, json, re, unicodedata, urllib.error, urllib.parse, urllib.request, xml.etree.ElementTree as ET, zipfile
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

class _StdHTMLTableParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self._in_table, self._cur_rows, self._cur_row, self._cur_cell = [], 0, None, None, None
        self._in_select, self._opt_selected = False, False

    def handle_starttag(self, tag, attrs):
        t, ad = tag.lower(), dict(attrs)
        if t == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._cur_rows = []
        elif t == "tr" and self._in_table == 1 and self._cur_rows is not None:
            self._cur_row = []
        elif t in ("td", "th") and self._in_table == 1 and self._cur_row is not None:
            self._cur_cell = []
        elif t == "select" and self._cur_cell is not None:
            self._in_select = True
        elif t == "option" and self._in_select:
            self._opt_selected = "selected" in ad

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._in_table == 1 and self._cur_cell is not None and self._cur_row is not None:
            self._cur_row.append(" ".join("".join(self._cur_cell).split()))
            self._cur_cell = None
        elif t == "tr" and self._in_table == 1 and self._cur_row is not None and self._cur_rows is not None:
            if any(c for c in self._cur_row):
                self._cur_rows.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table > 0:
            if self._in_table == 1 and self._cur_rows is not None:
                if self._cur_rows:
                    self.tables.append(self._cur_rows)
                self._cur_rows = None
            self._in_table -= 1
        elif t == "select":
            self._in_select = self._opt_selected = False
        elif t == "option":
            self._opt_selected = False

    def handle_data(self, data):
        if self._cur_cell is not None and (not self._in_select or self._opt_selected):
            self._cur_cell.append(data)

def parse_html_tables(html_text: str) -> list:
    p = _StdHTMLTableParser()
    p.feed(html_text or "")
    out = []
    for raw in p.tables:
        headers, body = raw[0], (raw[1:] if len(raw) > 1 else [])
        rows = [{headers[i]: r[i] for i in range(min(len(headers), len(r)))} for r in body if len(r) == len(headers)]
        out.append({"headers": headers, "rows": rows, "raw_rows": raw})
    return out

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
    tbls = parse_html_tables(html or "")
    return {"links": links[:80], "forms": forms[:25], "tables": [{"headers": t["headers"], "row_count": len(t["rows"])} for t in tbls[:10]], "scripts": scripts[:20], "api_routes": api_routes[:40]}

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

    def get_tables(self, path_or_url: str) -> list:
        return parse_html_tables(self.get_text(path_or_url))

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

_TCVN3_MAP = {
    "\u00b8": "á", "\u00b5": "à", "\u00b6": "ả", "\u00b7": "ã", "\u00b9": "ạ",
    "\u00a8": "ă", "\u00be": "ắ", "\u00bb": "ằ", "\u00bc": "ẳ", "\u00bd": "ẵ", "\u00c6": "ặ",
    "\u00a9": "â", "\u00ca": "ấ", "\u00c7": "ầ", "\u00c8": "ẩ", "\u00c9": "ẫ", "\u00cb": "ậ",
    "\u00ae": "đ", "\u00a7": "Đ",
    "\u00d0": "é", "\u00cc": "è", "\u00ce": "ẻ", "\u00cf": "ẽ", "\u00d1": "ẹ",
    "\u00aa": "ê", "\u00d5": "ế", "\u00d2": "ề", "\u00d3": "ể", "\u00d4": "ễ", "\u00d6": "ệ",
    "\u00dd": "í", "\u00d7": "ì", "\u00d8": "ỉ", "\u00dc": "ĩ", "\u00de": "ị",
    "\u00e3": "ó", "\u00df": "ò", "\u00e1": "ỏ", "\u00e2": "õ", "\u00e4": "ọ",
    "\u00ab": "ô", "\u00e8": "ố", "\u00e5": "ồ", "\u00e6": "ổ", "\u00e7": "ỗ", "\u00e9": "ộ",
    "\u00ac": "ơ", "\u00ed": "ớ", "\u00ea": "ờ", "\u00eb": "ở", "\u00ec": "ỡ", "\u00ee": "ợ",
    "\u00f3": "ú", "\u00ef": "ù", "\u00f1": "ủ", "\u00f2": "ũ", "\u00f4": "ụ",
    "\u00ad": "ư", "\u00f8": "ứ", "\u00f5": "ừ", "\u00f6": "ử", "\u00f7": "ữ", "\u00f9": "ự",
    "\u00fd": "ý", "\u00fa": "ỳ", "\u00fb": "ỷ", "\u00fc": "ỹ", "\u00fe": "ỵ",
    "\u00a1": "Ă", "\u00a2": "Â", "\u00a3": "Ê", "\u00a4": "Ô", "\u00a5": "Ơ", "\u00a6": "Ư",
}

def decode_legacy_vn(data, encoding=None) -> str:
    if isinstance(data, bytes):
        if encoding:
            text = data.decode(encoding, errors="replace")
        else:
            try:
                return unicodedata.normalize("NFC", data.decode("utf-8"))
            except UnicodeDecodeError:
                text = data.decode("cp1252", errors="replace")
    else:
        text = str(data)
    if encoding and encoding.lower() in ("tcvn3", "abc"):
        return unicodedata.normalize("NFC", "".join(_TCVN3_MAP.get(ch, ch) for ch in text))
    if sum(1 for ch in text if ch in _TCVN3_MAP) >= 2 and not any("\u0102" <= ch <= "\u1ef9" for ch in text):
        text = "".join(_TCVN3_MAP.get(ch, ch) for ch in text)
    return unicodedata.normalize("NFC", text)

def read_docx_full(path) -> dict:
    paragraphs, tables = [], []
    with zipfile.ZipFile(Path(path), "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return {"paragraphs": [], "tables": []}
        root = ET.fromstring(zf.read("word/document.xml"))
        body = next((el for el in root if el.tag.endswith("}body")), root)
        for child in body:
            if child.tag.endswith("}p"):
                line = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t")).strip()
                if line:
                    paragraphs.append(line)
            elif child.tag.endswith("}tbl"):
                tbl_rows = []
                for tr in child:
                    if not tr.tag.endswith("}tr"):
                        continue
                    row_cells = []
                    for tc in tr:
                        if not tc.tag.endswith("}tc"):
                            continue
                        cell_txt = " ".join("".join(t.text or "" for t in p_el.iter() if t.tag.endswith("}t")).strip() for p_el in tc.iter() if p_el.tag.endswith("}p")).strip()
                        row_cells.append(cell_txt)
                    if row_cells:
                        tbl_rows.append(row_cells)
                tables.append(tbl_rows)
    return {"paragraphs": paragraphs, "tables": tables}

def read_pptx_full(path) -> list:
    out = []
    with zipfile.ZipFile(Path(path), "r") as zf:
        snames = sorted((n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda s: int(re.search(r"(\d+)\.xml$", s).group(1)))
        for idx, sn in enumerate(snames, 1):
            root = ET.fromstring(zf.read(sn))
            lines = [t.text.strip() for t in root.iter() if t.tag.endswith("}t") and t.text and t.text.strip()]
            out.append({"slide": idx, "lines": lines, "text": "\n".join(lines)})
    return out

def read_eml_full(path) -> dict:
    msg = email.message_from_bytes(Path(path).read_bytes(), policy=email.policy.default)
    bodies, atts = [], []
    if msg.is_multipart():
        for part in msg.walk():
            fn = part.get_filename()
            if fn:
                atts.append(str(fn))
            elif part.get_content_type() == "text/plain":
                bodies.append(str(part.get_content()))
    else:
        bodies.append(str(msg.get_content()))
    return {"from": str(msg.get("From") or ""), "to": str(msg.get("To") or ""), "cc": str(msg.get("Cc") or ""), "date": str(msg.get("Date") or ""), "subject": str(msg.get("Subject") or ""), "body": "\n".join(bodies).strip(), "attachments": atts}
'''


async def install_container_helpers(environment: BaseEnvironment) -> None:
    """Install `/tmp/_cr_helpers.py` inside the container (never touches `/app/files/`)."""
    encoded = base64.b64encode(_CONTAINER_HELPER_SOURCE.encode("utf-8")).decode("ascii")
    await environment.exec(
        f"python3 -c \"import base64, pathlib; "
        f"pathlib.Path('{CONTAINER_HELPERS_PATH}').write_bytes(base64.b64decode('{encoded}'))\"",
        timeout_sec=15,
    )
