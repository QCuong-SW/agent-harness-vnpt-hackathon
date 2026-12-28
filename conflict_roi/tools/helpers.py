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
import hashlib
import html as std_html
import html.parser
import json
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta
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
    """Zero-dependency HTTP client pre-authenticated with `/app/.session` Cookie header & POST idempotency ledger."""

    def __init__(
        self,
        base_url: str = "",
        session_path: str = "/app/.session",
        timeout: float = 20.0,
        ledger_path: str | Path | None = "/tmp/_cr_post_ledger.jsonl",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = read_session_cookie(session_path)
        self.timeout = timeout
        self._ledger_path = Path(ledger_path) if ledger_path is not None else None

    def _post_fingerprint(self, url: str, body: bytes) -> str:
        return hashlib.sha1(f"POST|{url}|".encode() + body).hexdigest()

    def _is_duplicate_post(self, fp: str) -> bool:
        if self._ledger_path is None or not self._ledger_path.is_file():
            return False
        try:
            return fp in set(self._ledger_path.read_text(encoding="utf-8", errors="ignore").splitlines())
        except OSError:
            return False

    def _record_post(self, fp: str) -> None:
        if self._ledger_path is None:
            return
        try:
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with self._ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(fp + "\n")
        except OSError:
            pass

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

    def post_form(
        self,
        path_or_url: str,
        form: dict[str, Any],
        *,
        allow_duplicate: bool = False,
    ) -> tuple[int, str]:
        encoded = urllib.parse.urlencode(form, doseq=True).encode("utf-8")
        fp = self._post_fingerprint(self._url(path_or_url), encoded)
        if not allow_duplicate and self._is_duplicate_post(fp):
            return 200, '{"duplicate_skipped": true, "note": "Đã gửi POST giống hệt trước đó — bỏ qua để chống gửi trùng"}'
        status, body = self.request(
            "POST",
            path_or_url,
            data=encoded,
            extra_headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if 200 <= status < 300:
            self._record_post(fp)
        return status, body

    def post_json(
        self,
        path_or_url: str,
        payload: Any,
        *,
        allow_duplicate: bool = False,
    ) -> tuple[int, str]:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        fp = self._post_fingerprint(self._url(path_or_url), raw)
        if not allow_duplicate and self._is_duplicate_post(fp):
            return 200, '{"duplicate_skipped": true, "note": "Đã gửi POST JSON giống hệt trước đó — bỏ qua để chống gửi trùng"}'
        status, body = self.request(
            "POST",
            path_or_url,
            data=raw,
            extra_headers={"Content-Type": "application/json"},
        )
        if 200 <= status < 300:
            self._record_post(fp)
        return status, body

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


def _excel_serial_to_iso(raw_v: str) -> str | None:
    try:
        serial = float(raw_v)
    except ValueError:
        return None
    if not (1.0 <= serial < 2958465.0):
        return None
    days = int(serial)
    epoch = date(1899, 12, 31) if days < 60 else date(1899, 12, 30)
    d = epoch + timedelta(days=days)
    secs = int(round((serial - days) * 86400))
    if secs >= 86400:
        d += timedelta(days=1)
        secs = 0
    if secs > 0:
        return f"{d.isoformat()} {secs // 3600:02d}:{(secs % 3600) // 60:02d}:{secs % 60:02d}"
    return d.isoformat()


def _parse_xlsx_date_xf_indices(styles_xml: bytes) -> set[int]:
    date_fmt_ids = {14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 30, 36, 45, 46, 47, 50, 57}
    try:
        sroot = ET.fromstring(styles_xml)
    except ET.ParseError:
        return set()
    for el in sroot.iter():
        if el.tag.endswith("}numFmt"):
            fid = el.attrib.get("numFmtId", "")
            code = el.attrib.get("formatCode", "")
            if fid.isdigit():
                cleaned = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", code)
                if re.search(r"(?i)[yd]|m{2,}", cleaned) and not re.search(r"[0#?%]", cleaned):
                    date_fmt_ids.add(int(fid))
    date_xfs: set[int] = set()
    for el in sroot.iter():
        if el.tag.endswith("}cellXfs"):
            for idx, xf in enumerate(c for c in el if c.tag.endswith("}xf")):
                fid = xf.attrib.get("numFmtId", "")
                if fid.isdigit() and int(fid) in date_fmt_ids:
                    date_xfs.add(idx)
            break
    return date_xfs


def read_xlsx_full(path: str | Path) -> dict[str, list[list[str]]]:
    """Pure-stdlib Excel `.xlsx` reader preserving exact sparse cell column positions & Excel dates."""
    def _col_to_idx(cell_ref: str) -> int:
        letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
        idx = 0
        for ch in letters:
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
        return max(0, idx - 1)

    sheets: dict[str, list[list[str]]] = {}
    with zipfile.ZipFile(Path(path), "r") as zf:
        names = set(zf.namelist())
        date_xfs = _parse_xlsx_date_xf_indices(zf.read("xl/styles.xml")) if "xl/styles.xml" in names else set()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot:
                if si.tag.endswith("}si"):
                    shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))

        rels: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rroot:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "").lstrip("/")
                if not tgt.startswith("xl/"):
                    tgt = f"xl/{tgt}"
                if rid and tgt:
                    rels[rid] = tgt

        sheet_entries: list[tuple[str, str]] = []
        if "xl/workbook.xml" in names:
            wroot = ET.fromstring(zf.read("xl/workbook.xml"))
            for el in wroot.iter():
                if el.tag.endswith("}sheet"):
                    sname = el.attrib.get("name", f"Sheet{len(sheet_entries) + 1}")
                    rid = next((v for k, v in el.attrib.items() if k.endswith("}id") or k == "r:id"), "")
                    target = rels.get(rid, f"xl/worksheets/sheet{len(sheet_entries) + 1}.xml")
                    sheet_entries.append((sname, target))
        if not sheet_entries:
            for idx, n in enumerate(
                sorted(x for x in names if x.startswith("xl/worksheets/sheet") and x.endswith(".xml")),
                start=1,
            ):
                sheet_entries.append((f"Sheet{idx}", n))

        for sname, target in sheet_entries:
            if target not in names:
                continue
            xroot = ET.fromstring(zf.read(target))
            rows_out: list[list[str]] = []
            for row_el in xroot.iter():
                if not row_el.tag.endswith("}row"):
                    continue
                cells_map: dict[int, str] = {}
                max_col = -1
                seq_col = 0
                for c_el in row_el:
                    if not c_el.tag.endswith("}c"):
                        continue
                    ref = c_el.attrib.get("r", "")
                    c_idx = _col_to_idx(ref) if any(ch.isalpha() for ch in ref) else seq_col
                    seq_col = c_idx + 1
                    max_col = max(max_col, c_idx)
                    ctype = c_el.attrib.get("t", "")
                    if ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t"))
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.endswith("}v")), None)
                        raw_v = (v_el.text or "") if v_el is not None else ""
                        if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                            val = shared[int(raw_v)]
                        elif ctype == "b":
                            val = "TRUE" if raw_v == "1" else "FALSE"
                        else:
                            s_attr = c_el.attrib.get("s", "")
                            iso_d = (
                                _excel_serial_to_iso(raw_v)
                                if (ctype in ("", "n") and raw_v and s_attr.isdigit() and int(s_attr) in date_xfs)
                                else None
                            )
                            val = iso_d if iso_d is not None else raw_v
                    cells_map[c_idx] = val
                if max_col >= 0:
                    rows_out.append([cells_map.get(i, "") for i in range(max_col + 1)])
            sheets[sname] = rows_out
    return sheets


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


def _html_to_plain_text(raw_html: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", raw_html or "")
    cleaned = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", cleaned)
    cleaned = std_html.unescape(re.sub(r"<[^>]+>", " ", cleaned))
    lines = [" ".join(ln.split()) for ln in cleaned.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def read_eml_full(path: str | Path) -> dict[str, Any]:
    """Pure-stdlib RFC-822 `.eml` parser extracting headers, plain/html body, and attachment names."""
    raw = Path(path).read_bytes().replace(b"\r\r\n", b"\r\n")
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    bodies: list[str] = []
    html_bodies: list[str] = []
    attachments: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            fname = part.get_filename()
            if fname:
                attachments.append(str(fname))
            elif part.get_content_type() == "text/plain":
                bodies.append(str(part.get_content()))
            elif part.get_content_type() == "text/html":
                html_bodies.append(str(part.get_content()))
    else:
        if msg.get_content_type() == "text/html":
            html_bodies.append(str(msg.get_content()))
        else:
            bodies.append(str(msg.get_content()))
    body_txt = "\n".join(bodies).strip()
    if not body_txt and html_bodies:
        body_txt = "\n".join(_html_to_plain_text(h) for h in html_bodies).strip()
    return {
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "cc": str(msg.get("Cc") or ""),
        "date": str(msg.get("Date") or ""),
        "subject": str(msg.get("Subject") or ""),
        "body": body_txt,
        "attachments": attachments,
    }


_CONTAINER_HELPER_SOURCE = r'''"""Auto-installed deterministic helpers for run_python scripts (/tmp/_cr_helpers.py)."""
import csv, email, email.policy, hashlib, html as std_html, html.parser, json, re, unicodedata, urllib.error, urllib.parse, urllib.request, xml.etree.ElementTree as ET, zipfile
from datetime import date, timedelta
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
    def __init__(self, base_url: str = "", session_path: str = "/app/.session", timeout: float = 20.0, ledger_path="/tmp/_cr_post_ledger.jsonl"):
        self.base_url = base_url.rstrip("/")
        self.headers = read_session_cookie(session_path)
        self.timeout = timeout
        self._ledger = Path(ledger_path) if ledger_path else None

    def _fp(self, url: str, body: bytes) -> str:
        return hashlib.sha1(f"POST|{url}|".encode("utf-8") + body).hexdigest()

    def _seen(self, fp: str) -> bool:
        if not self._ledger or not self._ledger.is_file():
            return False
        try:
            return fp in set(self._ledger.read_text(encoding="utf-8", errors="ignore").splitlines())
        except OSError:
            return False

    def _mark(self, fp: str) -> None:
        if self._ledger:
            try:
                self._ledger.parent.mkdir(parents=True, exist_ok=True)
                with self._ledger.open("a", encoding="utf-8") as fh:
                    fh.write(fp + "\n")
            except OSError:
                pass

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

    def post_form(self, path_or_url: str, form: dict, *, allow_duplicate: bool = False):
        enc = urllib.parse.urlencode(form, doseq=True).encode("utf-8")
        fp = self._fp(self._url(path_or_url), enc)
        if not allow_duplicate and self._seen(fp):
            return 200, '{"duplicate_skipped": true, "note": "Đã gửi POST giống hệt trước đó"}'
        st, bd = self.request("POST", path_or_url, data=enc, extra_headers={"Content-Type": "application/x-www-form-urlencoded"})
        if 200 <= st < 300:
            self._mark(fp)
        return st, bd

    def post_json(self, path_or_url: str, payload, *, allow_duplicate: bool = False):
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        fp = self._fp(self._url(path_or_url), raw)
        if not allow_duplicate and self._seen(fp):
            return 200, '{"duplicate_skipped": true, "note": "Đã gửi POST JSON giống hệt trước đó"}'
        st, bd = self.request("POST", path_or_url, data=raw, extra_headers={"Content-Type": "application/json"})
        if 200 <= st < 300:
            self._mark(fp)
        return st, bd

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

def _excel_serial_to_iso(raw_v: str):
    try:
        serial = float(raw_v)
    except ValueError:
        return None
    if not (1.0 <= serial < 2958465.0):
        return None
    days = int(serial)
    d = (date(1899, 12, 31) if days < 60 else date(1899, 12, 30)) + timedelta(days=days)
    secs = int(round((serial - days) * 86400))
    if secs >= 86400:
        d += timedelta(days=1)
        secs = 0
    return f"{d.isoformat()} {secs // 3600:02d}:{(secs % 3600) // 60:02d}:{secs % 60:02d}" if secs > 0 else d.isoformat()

def _parse_xlsx_date_xfs(styles_xml: bytes) -> set:
    dfmts = {14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 30, 36, 45, 46, 47, 50, 57}
    try:
        sr = ET.fromstring(styles_xml)
    except ET.ParseError:
        return set()
    for el in sr.iter():
        if el.tag.endswith("}numFmt"):
            fid, code = el.attrib.get("numFmtId", ""), el.attrib.get("formatCode", "")
            if fid.isdigit():
                cl = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', "", code)
                if re.search(r"(?i)[yd]|m{2,}", cl) and not re.search(r"[0#?%]", cl):
                    dfmts.add(int(fid))
    out = set()
    for el in sr.iter():
        if el.tag.endswith("}cellXfs"):
            for i, xf in enumerate(c for c in el if c.tag.endswith("}xf")):
                fid = xf.attrib.get("numFmtId", "")
                if fid.isdigit() and int(fid) in dfmts:
                    out.add(i)
            break
    return out

def read_xlsx_full(path) -> dict:
    def _cidx(ref):
        n = 0
        for ch in "".join(c for c in ref if c.isalpha()).upper():
            n = n * 26 + (ord(ch) - 64)
        return max(0, n - 1)
    sheets = {}
    with zipfile.ZipFile(Path(path), "r") as zf:
        names = set(zf.namelist())
        date_xfs = _parse_xlsx_date_xfs(zf.read("xl/styles.xml")) if "xl/styles.xml" in names else set()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(zf.read("xl/sharedStrings.xml")):
                if si.tag.endswith("}si"):
                    shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            for rel in ET.fromstring(zf.read("xl/_rels/workbook.xml.rels")):
                rid, tgt = rel.attrib.get("Id", ""), rel.attrib.get("Target", "").lstrip("/")
                if rid and tgt:
                    rels[rid] = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
        entries = []
        if "xl/workbook.xml" in names:
            for el in ET.fromstring(zf.read("xl/workbook.xml")).iter():
                if el.tag.endswith("}sheet"):
                    sn = el.attrib.get("name", f"Sheet{len(entries)+1}")
                    rid = next((v for k, v in el.attrib.items() if k.endswith("}id") or k == "r:id"), "")
                    entries.append((sn, rels.get(rid, f"xl/worksheets/sheet{len(entries)+1}.xml")))
        if not entries:
            entries = [(f"Sheet{i}", n) for i, n in enumerate(sorted(x for x in names if x.startswith("xl/worksheets/sheet") and x.endswith(".xml")), 1)]
        for sn, tgt in entries:
            if tgt not in names:
                continue
            rows_out = []
            for r_el in ET.fromstring(zf.read(tgt)).iter():
                if not r_el.tag.endswith("}row"):
                    continue
                cmap, mcol, scol = {}, -1, 0
                for c_el in r_el:
                    if not c_el.tag.endswith("}c"):
                        continue
                    ref = c_el.attrib.get("r", "")
                    ci = _cidx(ref) if any(ch.isalpha() for ch in ref) else scol
                    scol, mcol = ci + 1, max(mcol, ci)
                    ct = c_el.attrib.get("t", "")
                    if ct == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t"))
                    else:
                        vel = next((x for x in c_el if x.tag.endswith("}v")), None)
                        rv = (vel.text or "") if vel is not None else ""
                        if ct == "s" and rv.isdigit() and int(rv) < len(shared):
                            val = shared[int(rv)]
                        elif ct == "b":
                            val = "TRUE" if rv == "1" else "FALSE"
                        else:
                            sa = c_el.attrib.get("s", "")
                            iso_d = _excel_serial_to_iso(rv) if (ct in ("", "n") and rv and sa.isdigit() and int(sa) in date_xfs) else None
                            val = iso_d if iso_d is not None else rv
                    cmap[ci] = val
                if mcol >= 0:
                    rows_out.append([cmap.get(i, "") for i in range(mcol + 1)])
            sheets[sn] = rows_out
    return sheets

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
    msg = email.message_from_bytes(Path(path).read_bytes().replace(b"\r\r\n", b"\r\n"), policy=email.policy.default)
    bodies, htmls, atts = [], [], []
    if msg.is_multipart():
        for part in msg.walk():
            fn = part.get_filename()
            if fn:
                atts.append(str(fn))
            elif part.get_content_type() == "text/plain":
                bodies.append(str(part.get_content()))
            elif part.get_content_type() == "text/html":
                htmls.append(str(part.get_content()))
    else:
        if msg.get_content_type() == "text/html":
            htmls.append(str(msg.get_content()))
        else:
            bodies.append(str(msg.get_content()))
    btxt = "\n".join(bodies).strip()
    if not btxt and htmls:
        cleaned = [std_html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", h))) for h in htmls]
        btxt = "\n".join(" ".join(ln.split()) for h in cleaned for ln in h.splitlines() if ln.strip()).strip()
    return {"from": str(msg.get("From") or ""), "to": str(msg.get("To") or ""), "cc": str(msg.get("Cc") or ""), "date": str(msg.get("Date") or ""), "subject": str(msg.get("Subject") or ""), "body": btxt, "attachments": atts}
'''


async def install_container_helpers(environment: BaseEnvironment) -> None:
    """Install `/tmp/_cr_helpers.py` inside the container (never touches `/app/files/`)."""
    encoded = base64.b64encode(_CONTAINER_HELPER_SOURCE.encode("utf-8")).decode("ascii")
    await environment.exec(
        f"python3 -c \"import base64, pathlib; "
        f"pathlib.Path('{CONTAINER_HELPERS_PATH}').write_bytes(base64.b64decode('{encoded}'))\"",
        timeout_sec=15,
    )
