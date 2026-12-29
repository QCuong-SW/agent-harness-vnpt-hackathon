"""Phase 0: Zero-Token container reconnaissance and read-only baseline snapshotting."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import FileSummary, ReconReport, TaskMode

logger = logging.getLogger(__name__)

# Self-contained recon script executed once inside the container (0 LLM tokens).
_RECON_SCRIPT = r"""
import hashlib, json, os, re, shutil, sqlite3, subprocess, tarfile, zipfile
from pathlib import Path

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def preview_file(p: Path) -> tuple[str, str]:
    ext = p.suffix.lower()
    try:
        if ext in (".txt", ".md", ".json", ".xml", ".env", ".yaml", ".yml", ".ini", ".cfg", ".conf"):
            text = p.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()
            head = " | ".join(line.strip() for line in lines[:3] if line.strip())[:180]
            return ext.lstrip(".") or "text", f"{len(lines)} dòng; đầu: {head}"
        if ext == ".csv":
            raw = p.read_bytes()
            text = raw.decode("utf-8-sig", errors="replace")
            lines = [ln for ln in text.splitlines() if ln.strip()]
            header = lines[0][:140] if lines else ""
            sample = lines[1][:120] if len(lines) > 1 else ""
            extra = f"; mẫu1: {sample}" if sample else ""
            return "csv", f"{len(lines)} dòng; header: {header}{extra}"
        if ext in (".xlsx", ".xls"):
            try:
                import openpyxl
                wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
                parts = []
                for name in wb.sheetnames[:4]:
                    ws = wb[name]
                    rows = []
                    for i, row in enumerate(ws.iter_rows(values_only=True)):
                        if i >= 2:
                            break
                        rows.append([str(c)[:25] if c is not None else "" for c in row[:8]])
                    parts.append(f"{name}:{rows}")
                wb.close()
                return "xlsx", "; ".join(parts)[:220]
            except Exception as e:
                try:
                    import xml.etree.ElementTree as ET
                    with zipfile.ZipFile(p, "r") as zf:
                        snames = []
                        if "xl/workbook.xml" in zf.namelist():
                            for el in ET.fromstring(zf.read("xl/workbook.xml")).iter():
                                if el.tag.endswith("}sheet"):
                                    snames.append(el.attrib.get("name", ""))
                        return "xlsx", f"sheets: {snames[:6]} (dùng H.read_xlsx_full)"
                except Exception:
                    return "xlsx", f"workbook ({type(e).__name__})"
        if ext == ".pdf":
            n_pages = 0
            first = ""
            has_img = False
            try:
                import pdfplumber
                with pdfplumber.open(str(p)) as pdf:
                    n_pages = len(pdf.pages)
                    if n_pages:
                        first = (pdf.pages[0].extract_text() or "").strip().replace("\n", " ")
                        has_img = bool(getattr(pdf.pages[0], "images", None))
            except Exception:
                try:
                    import pypdf
                    reader = pypdf.PdfReader(str(p))
                    n_pages = len(reader.pages)
                    if n_pages:
                        first = (reader.pages[0].extract_text() or "").strip().replace("\n", " ")
                except Exception:
                    if shutil.which("pdfinfo"):
                        pi = subprocess.run(["pdfinfo", str(p)], capture_output=True, text=True, timeout=5)
                        m = re.search(r"^Pages:\s+(\d+)", pi.stdout or "", flags=re.M)
                        if m:
                            n_pages = int(m.group(1))
                    if shutil.which("pdftotext"):
                        pt = subprocess.run(["pdftotext", "-f", "1", "-l", "1", str(p), "-"], capture_output=True, text=True, timeout=5)
                        first = (pt.stdout or "").strip().replace("\n", " ")
            if n_pages:
                is_scan = len(first) < 55 or (has_img and len(first) < 220)
                if is_scan:
                    snip = f"; trích: {first[:140]}" if first else ""
                    return "pdf", f"{n_pages} trang (PDF scan — dùng read_pdf){snip}"
                return "pdf", f"{n_pages} trang; trích: {first[:160]}"
            return "pdf", "PDF (dùng read_pdf)"
        if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
            try:
                from PIL import Image
                with Image.open(p) as im:
                    return "image", f"{im.width}x{im.height} ({im.mode})"
            except Exception:
                return "image", "ảnh (dùng inspect_image / inspect_images_batch)"
        if ext in (".db", ".sqlite", ".sqlite3"):
            try:
                con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                cur = con.cursor()
                tbls = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
                con.close()
                return "sqlite", f"tables: {tbls[:8]}"
            except Exception:
                return "sqlite", "cơ sở dữ liệu SQLite"
        if ext == ".zip":
            try:
                with zipfile.ZipFile(p, "r") as zf:
                    names = zf.namelist()
                    return "zip", f"{len(names)} mục; mẫu: {names[:6]}"
            except Exception:
                return "zip", "tệp nén .zip"
        if ext in (".tar", ".tgz") or p.name.lower().endswith(".tar.gz"):
            try:
                with tarfile.open(p, "r:*") as tf:
                    names = tf.getnames()
                    return "tar", f"{len(names)} mục; mẫu: {names[:6]}"
            except Exception:
                return "tar", "tệp nén tar"
        if ext == ".sql":
            text = p.read_text(encoding="utf-8", errors="replace")
            tbls = sorted(set(re.findall(r"(?i)CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?([A-Za-z0-9_]+)", text)))
            return "sql", f"{len(text.splitlines())} dòng; tables: {tbls[:8]}"
        if ext == ".gz":
            return "gz", "tệp nén .gz"
        if ext == ".docx":
            try:
                import xml.etree.ElementTree as ET
                with zipfile.ZipFile(p, "r") as zf:
                    if "word/document.xml" in zf.namelist():
                        root_xml = ET.fromstring(zf.read("word/document.xml"))
                        paras = [
                            "".join(t.text or "" for t in el.iter() if t.tag.endswith("}t")).strip()
                            for el in root_xml.iter()
                            if el.tag.endswith("}p")
                        ]
                        paras = [x for x in paras if x]
                        tbls = sum(1 for el in root_xml.iter() if el.tag.endswith("}tbl"))
                        head = " | ".join(paras[:3])[:160]
                        return "docx", f"{len(paras)} đoạn, {tbls} bảng; đầu: {head}"
            except Exception:
                pass
            return "docx", "tài liệu Word .docx"
        if ext == ".pptx":
            try:
                import xml.etree.ElementTree as ET
                with zipfile.ZipFile(p, "r") as zf:
                    slides = sorted(n for n in zf.namelist() if n.startswith("ppt/slides/slide") and n.endswith(".xml"))
                    first_txt = ""
                    if slides:
                        r0 = ET.fromstring(zf.read(slides[0]))
                        first_txt = " | ".join(t.text.strip() for t in r0.iter() if t.tag.endswith("}t") and t.text and t.text.strip())[:140]
                    return "pptx", f"{len(slides)} slide; slide 1: {first_txt}"
            except Exception:
                return "pptx", "bài trình chiếu .pptx"
        if ext == ".eml":
            try:
                import email, email.policy
                m = email.message_from_bytes(p.read_bytes(), policy=email.policy.default)
                return "eml", f"From={m.get('From','')}; Subject={m.get('Subject','')}; Date={m.get('Date','')}"[:180]
            except Exception:
                return "eml", "thư điện tử .eml"
        return ext.lstrip(".") or "file", ""
    except Exception as e:
        return ext.lstrip(".") or "file", f"err:{type(e).__name__}"

root = Path("/app")
has_session = (root / ".session").is_file()
has_gui_token = (root / ".gui_token").is_file()
has_x11 = Path("/tmp/.X11-unix/X99").exists()

if has_gui_token:
    mode = "http_gui"
elif has_x11:
    mode = "x11_gui"
else:
    mode = "cli_web"

files = []
skip_dir_names = {"output", ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache"}
priority_dirs = [
    root / "files",
    root / "du_lieu_cu",
    root / "logs",
    root / "chia_se",
    root / "data",
    root / "backup",
    root / "backups",
    root / "config",
]
dynamic_dirs = []
if root.is_dir():
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and not entry.name.startswith(".") and entry.name not in skip_dir_names and entry not in priority_dirs:
            dynamic_dirs.append(entry)

scan_dirs = [*priority_dirs, *dynamic_dirs]
seen = set()
for base in scan_dirs:
    if base.is_dir():
        for p in sorted(base.rglob("*")):
            if any(part in skip_dir_names for part in p.parts):
                continue
            if p.is_file():
                sp = str(p)
                if sp in seen:
                    continue
                seen.add(sp)
                kind, prev = preview_file(p)
                files.append({
                    "path": sp,
                    "size_bytes": p.stat().st_size,
                    "kind": kind,
                    "preview": prev,
                })

# Also include top-level non-hidden files in /app
if root.is_dir():
    for p in sorted(root.iterdir()):
        if p.is_file() and not p.name.startswith("."):
            sp = str(p)
            if sp not in seen:
                seen.add(sp)
                kind, prev = preview_file(p)
                files.append({
                    "path": sp,
                    "size_bytes": p.stat().st_size,
                    "kind": kind,
                    "preview": prev,
                })

baseline_hashes = {}
for ro_dir in (root / "files", root / "du_lieu_cu", root / "logs", root / "chia_se"):
    if ro_dir.is_dir():
        for p in sorted(ro_dir.rglob("*")):
            if p.is_file():
                try:
                    baseline_hashes[str(p)] = sha256_file(p)
                except OSError:
                    pass

installed = {}
for bin_name in ("python3", "curl", "pdftotext", "pdftoppm", "xdotool", "import", "libreoffice", "xclip"):
    installed[bin_name] = shutil.which(bin_name) is not None
for mod_name in ("openpyxl", "pypdf", "pdfplumber", "PIL", "requests", "bs4", "docx", "pandas", "lxml"):
    try:
        __import__(mod_name)
        installed[f"py:{mod_name}"] = True
    except Exception:
        installed[f"py:{mod_name}"] = False

internal_hosts = []
hosts_file = Path("/etc/hosts")
if hosts_file.is_file():
    std_hosts = {"localhost", "ip6-localhost", "ip6-loopback", "ip6-localnet", "ip6-mcastprefix", "ip6-allnodes", "ip6-allrouters"}
    own_host = os.uname().nodename if hasattr(os, "uname") else ""
    for line in hosts_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        for h in parts[1:]:
            if h not in std_hosts and h != own_host and h not in internal_hosts:
                internal_hosts.append(h)

web_overviews = {}
if mode == "cli_web" and internal_hosts:
    import urllib.request, html as _html
    cookie_hdr = ""
    if has_session:
        try:
            cookie_hdr = (root / ".session").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            cookie_hdr = ""
    for host in internal_hosts[:5]:
        if host.startswith("gui."):
            continue
        url = f"http://{host}:8080/"
        try:
            headers = {"User-Agent": "conflict-roi-recon/1.0"}
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                body = resp.read(32768).decode("utf-8", errors="replace")
            title_m = re.search(r"(?is)<title[^>]*>(.*?)</title>", body)
            title = _html.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip()[:80] if title_m else ""
            links = []
            seen_href = set()
            for href, lbl in re.findall(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', body):
                href = href.strip()
                if not href or href.startswith(("#", "javascript:")) or href in seen_href:
                    continue
                seen_href.add(href)
                txt = _html.unescape(re.sub(r"<[^>]+>", " ", lbl))
                txt = re.sub(r"\s+", " ", txt).strip()[:32]
                links.append(f"{href}({txt})" if txt else href)
                if len(links) >= 10:
                    break
            forms = []
            for f_tag in re.findall(r"(?is)<form\b([^>]*)>", body)[:4]:
                am = re.search(r'(?i)action=["\']([^"\']*)["\']', f_tag)
                mm = re.search(r'(?i)method=["\']([^"\']*)["\']', f_tag)
                forms.append(f"{(mm.group(1) if mm else 'GET').upper()}:{am.group(1) if am else '/'}")
            parts_w = []
            if title:
                parts_w.append(f"title='{title}'")
            if links:
                parts_w.append("links=[" + ", ".join(links) + "]")
            if forms:
                parts_w.append("forms=[" + ", ".join(forms) + "]")
            if parts_w:
                web_overviews[url] = "; ".join(parts_w)[:420]
        except Exception:
            pass

print(json.dumps({
    "mode": mode,
    "has_session_cookie": has_session,
    "has_gui_token": has_gui_token,
    "has_x11_display": has_x11,
    "workdir": os.getcwd(),
    "files": files[:150],
    "internal_hosts": internal_hosts[:20],
    "web_overviews": web_overviews,
    "installed_tools": installed,
    "baseline_hashes": baseline_hashes,
}, ensure_ascii=False))
"""


async def run_zero_token_recon(environment: BaseEnvironment) -> ReconReport:
    """Execute Phase 0 reconnaissance inside the task container using zero LLM tokens."""
    encoded = base64.b64encode(_RECON_SCRIPT.encode("utf-8")).decode("ascii")
    cmd = f"python3 -c \"import base64; exec(base64.b64decode('{encoded}').decode())\""
    try:
        res = await environment.exec(cmd, timeout_sec=30)
    except Exception as exc:
        logger.warning("Recon exec failed: %s", exc)
        return ReconReport(raw_error=f"Recon exec exception: {type(exc).__name__}: {exc}")

    if res.return_code != 0 or not (res.stdout or "").strip():
        err = (res.stderr or res.stdout or f"exit={res.return_code}").strip()[:400]
        return ReconReport(raw_error=f"Recon returned code {res.return_code}: {err}")

    try:
        # Take the last JSON line in case anything printed earlier
        raw_lines = [line for line in (res.stdout or "").splitlines() if line.strip()]
        data: dict[str, Any] = json.loads(raw_lines[-1])
    except (ValueError, IndexError) as exc:
        return ReconReport(raw_error=f"Recon JSON parse error: {exc}")

    mode_str = data.get("mode", "cli_web")
    try:
        mode = TaskMode(mode_str)
    except ValueError:
        mode = TaskMode.CLI_WEB

    files = [
        FileSummary(
            path=str(item.get("path", "")),
            size_bytes=int(item.get("size_bytes", 0)),
            kind=str(item.get("kind", "file")),
            preview=str(item.get("preview", "")),
        )
        for item in data.get("files", [])
        if isinstance(item, dict)
    ]

    return ReconReport(
        mode=mode,
        has_session_cookie=bool(data.get("has_session_cookie")),
        has_gui_token=bool(data.get("has_gui_token")),
        has_x11_display=bool(data.get("has_x11_display")),
        workdir=str(data.get("workdir") or "/app"),
        files=files,
        internal_hosts=[str(h) for h in (data.get("internal_hosts") or []) if str(h).strip()],
        web_overviews={str(k): str(v) for k, v in (data.get("web_overviews") or {}).items()},
        installed_tools=dict(data.get("installed_tools") or {}),
        baseline_hashes=dict(data.get("baseline_hashes") or {}),
    )
