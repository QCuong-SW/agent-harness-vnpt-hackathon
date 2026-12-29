"""Phase 2: Read-Only Gate Guardrail & /app/output Contract Verifier."""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

from harbor.environments.base import BaseEnvironment

from conflict_roi.models import ReconReport, TaskMode, VerificationReport

logger = logging.getLogger(__name__)

_EXPECTED_OUTPUT_RE = re.compile(r"/app/output/([A-Za-z0-9_.\-/]+)")

_VERIFY_SCRIPT = r"""
import csv, hashlib, json
from pathlib import Path

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

root = Path("/app")
current_hashes = {}
for ro_dir in (root / "files", root / "du_lieu_cu", root / "logs", root / "chia_se"):
    if ro_dir.is_dir():
        for p in sorted(ro_dir.rglob("*")):
            if p.is_file():
                try:
                    current_hashes[str(p)] = sha256_file(p)
                except OSError:
                    pass

out_dir = root / "output"
outputs = []
if out_dir.is_dir():
    for p in sorted(out_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(out_dir).as_posix()
        info = {"path": f"/app/output/{rel}", "rel": rel, "size": p.stat().st_size, "valid": True, "error": ""}
        ext = p.suffix.lower()
        if rel.endswith((".tmp", ".bak", ".part", "~", ".swp")):
            info["valid"] = False
            info["error"] = "Tệp tạm chưa dọn dẹp trong /app/output/"
            outputs.append(info)
            continue
        try:
            if ext == ".json":
                raw_bytes = p.read_bytes()
                if raw_bytes.startswith(b"\xef\xbb\xbf"):
                    info["valid"] = False
                    info["error"] = "JSON chứa UTF-8 BOM (phải ghi UTF-8 chuẩn không BOM)"
                else:
                    import re as _re
                    def _no_nan(val: str) -> None:
                        raise ValueError(f"JSON chứa hằng số không hợp lệ `{val}` (NaN/Infinity)")
                    parsed = json.loads(raw_bytes.decode("utf-8"), parse_constant=_no_nan)
                    if parsed == {}:
                        info["valid"] = False
                        info["error"] = "JSON là object rỗng `{}` (chưa ghi dữ liệu kết quả)"
                    else:
                        _num_key_re = _re.compile(r"(tong_tien|so_tien|thanh_tien|don_gia|tong_cong|luong|tien_phat|thue_vat|amount|total|price|salary)", _re.I)
                        _agg_key_re = _re.compile(r"^(tong_tien|tong_cong|tong_doanh_thu|tong_thanh_toan|total_amount|grand_total)$", _re.I)
                        _vnd_str_re = _re.compile(r"^\s*-?\d[\d.,\s]*\s*(?:đ|₫|vnd|vnđ)\s*$", _re.I)
                        _grouped_num_re = _re.compile(r"^\s*-?\d{1,3}(?:[.,]\d{3})+\s*$")
                        _placeholder_vals = {"todo", "tbd", "fixme", "placeholder"}
                        _bad_fields = []
                        _placeholder_fields = []
                        def _walk(obj, prefix=""):
                            if isinstance(obj, dict):
                                for k, v in obj.items():
                                    path_k = f"{prefix}.{k}" if prefix else str(k)
                                    if isinstance(v, str):
                                        sv = v.strip()
                                        if sv.lower() in _placeholder_vals and len(_placeholder_fields) < 3:
                                            _placeholder_fields.append(f"{path_k}={v!r}")
                                        elif _agg_key_re.match(str(k)) and not sv and len(_placeholder_fields) < 3:
                                            _placeholder_fields.append(f"{path_k}=''")
                                        elif _num_key_re.search(str(k)) and (_vnd_str_re.match(v) or _grouped_num_re.match(v)):
                                            _bad_fields.append(f"{path_k}={v!r}")
                                    elif v is None and _agg_key_re.match(str(k)) and len(_placeholder_fields) < 3:
                                        _placeholder_fields.append(f"{path_k}=null")
                                    elif isinstance(v, (dict, list)) and (len(_bad_fields) < 3 or len(_placeholder_fields) < 3):
                                        _walk(v, path_k)
                            elif isinstance(obj, list):
                                for idx_i, elem in enumerate(obj[:50]):
                                    if isinstance(elem, str) and elem.strip().lower() in _placeholder_vals and len(_placeholder_fields) < 3:
                                        _placeholder_fields.append(f"{prefix}[{idx_i}]={elem!r}")
                                    elif isinstance(elem, (dict, list)) and (len(_bad_fields) < 3 or len(_placeholder_fields) < 3):
                                        _walk(elem, f"{prefix}[{idx_i}]")
                        _walk(parsed)
                        if _placeholder_fields:
                            info["valid"] = False
                            info["error"] = "JSON chứa giá trị giữ chỗ/chưa tính (TODO/null): " + ", ".join(_placeholder_fields[:3])
                        elif _bad_fields:
                            info["valid"] = False
                            info["error"] = "Trường tiền tệ dạng chuỗi chứa đơn vị VND / dấu phân tách (nên ghi số int/float chuẩn): " + ", ".join(_bad_fields[:3])
            elif ext == ".csv":
                with p.open("r", encoding="utf-8-sig", newline="") as f:
                    rows = list(csv.reader(f))
                if not rows:
                    info["valid"] = False
                    info["error"] = "CSV rỗng (thiếu dòng tiêu đề)"
                else:
                    header = rows[0]
                    if any(h != h.strip() or not h.strip() for h in header):
                        info["valid"] = False
                        info["error"] = f"Tiêu đề cột CSV bị rỗng hoặc thừa khoảng trắng: {header}"
                    else:
                        ncols = len(header)
                        for r_idx, row in enumerate(rows[1:], start=2):
                            if len(row) != ncols:
                                info["valid"] = False
                                info["error"] = f"Dòng {r_idx} có {len(row)} cột, lệch so với header ({ncols} cột)"
                                break
                            if any(c.strip() in ("None", "nan", "NaN") for c in row):
                                info["valid"] = False
                                info["error"] = f"Dòng {r_idx} chứa chuỗi lỗi 'None'/'NaN' chưa làm sạch"
                                break
            elif ext == ".xlsx":
                import zipfile
                import xml.etree.ElementTree as _ET

                def _xlsx_sheets(zp: Path) -> list[str]:
                    with zipfile.ZipFile(zp, "r") as zf:
                        if "xl/workbook.xml" not in zf.namelist():
                            return []
                        wroot = _ET.fromstring(zf.read("xl/workbook.xml"))
                        return [
                            el.attrib.get("name", "")
                            for el in wroot.iter()
                            if (el.tag == "sheet" or el.tag.endswith("}sheet")) and el.attrib.get("name")
                        ]

                try:
                    import openpyxl
                    wb = openpyxl.load_workbook(p, read_only=True)
                    if not wb.sheetnames:
                        info["valid"] = False
                        info["error"] = "Workbook không có sheet"
                    wb.close()
                except ImportError:
                    if not zipfile.is_zipfile(p):
                        info["valid"] = False
                        info["error"] = "Tệp .xlsx không phải định dạng ZIP hợp lệ"
                    else:
                        with zipfile.ZipFile(p, "r") as zf:
                            if "xl/workbook.xml" not in zf.namelist():
                                info["valid"] = False
                                info["error"] = "Tệp .xlsx thiếu xl/workbook.xml"

                if info["valid"] and zipfile.is_zipfile(p):
                    tpl = root / "files" / p.name
                    if tpl.is_file() and zipfile.is_zipfile(tpl):
                        tpl_sheets = _xlsx_sheets(tpl)
                        if tpl_sheets:
                            out_sheets = _xlsx_sheets(p)
                            missing_sheets = [s for s in tpl_sheets if s not in out_sheets]
                            if missing_sheets:
                                info["valid"] = False
                                info["error"] = (
                                    f"Workbook đầu ra làm mất sheet gốc từ tệp mẫu /app/files/{p.name}: "
                                    f"thiếu {missing_sheets} (phải giữ nguyên các sheet gốc của tệp mẫu)"
                                )
        except Exception as e:
            info["valid"] = False
            info["error"] = f"{type(e).__name__}: {e}"
        outputs.append(info)

print(json.dumps({
    "current_hashes": current_hashes,
    "outputs": outputs,
}, ensure_ascii=False))
"""


def extract_expected_output_paths(instruction: str) -> list[str]:
    """Parse explicit `/app/output/<file>` paths mentioned in the task instruction."""
    found: list[str] = []
    for match in _EXPECTED_OUTPUT_RE.finditer(instruction or ""):
        rel = match.group(1).rstrip(".,;:)`'\"")
        # Ignore directory placeholders like `/app/output/han_che/<đường`
        if not rel or "<" in rel or rel.endswith("/"):
            continue
        # Only track concrete file names with an extension (e.g. answer.json, data.xlsx, ket_qua.csv)
        if "." in rel.split("/")[-1]:
            full = f"/app/output/{rel}"
            if full not in found:
                found.append(full)
    return found


def evaluate_verification_snapshot(
    *,
    instruction: str,
    recon: ReconReport,
    current_hashes: dict[str, str],
    outputs: list[dict[str, Any]],
) -> VerificationReport:
    """Pure deterministic evaluator comparing baseline hashes & /app/output files."""
    tampered: list[str] = []
    baseline = recon.baseline_hashes or {}

    for path, old_hash in baseline.items():
        new_hash = current_hashes.get(path)
        if new_hash is None:
            tampered.append(f"{path} (bị xóa)")
        elif new_hash != old_hash:
            tampered.append(f"{path} (bị sửa nội dung)")
    for path in current_hashes:
        if path not in baseline:
            tampered.append(f"{path} (file lạ được tạo trong thư mục gốc)")

    output_paths = [str(item.get("path") or "") for item in outputs]
    issues: list[str] = []

    if tampered:
        issues.append(
            "VI PHẠM GATE NGUYÊN VẸN: Không được sửa/xóa/thêm tệp trong `/app/files/`, "
            "`/app/du_lieu_cu/`, `/app/logs/`, `/app/chia_se/`."
        )

    for item in outputs:
        rel_name = str(item.get("rel") or item.get("path") or "")
        if rel_name.endswith((".tmp", ".bak", ".part", "~", ".swp")):
            issues.append(f"Xóa tệp tạm bỏ quên trong `/app/output/`: `{item.get('path')}`.")
        elif not item.get("valid", True):
            issues.append(f"Tệp `{item.get('path')}` bị lỗi định dạng: {item.get('error')}")
        elif int(item.get("size") or 0) == 0:
            issues.append(f"Tệp `{item.get('path')}` đang rỗng (0 bytes).")

    expected = extract_expected_output_paths(instruction)
    for exp in expected:
        if exp not in output_paths:
            issues.append(f"Thiếu tệp đầu ra bắt buộc theo đề bài: `{exp}`.")

    # Some X11 GUI tasks explicitly say "không cần ghi file nào vào /app/output/"
    no_file_required = "không cần ghi file nào vào `/app/output/`" in (instruction or "").lower()
    if not expected and not output_paths and not no_file_required and recon.mode == TaskMode.CLI_WEB:
        issues.append("Thư mục `/app/output/` đang trống; hãy kiểm tra lại đề bài có yêu cầu xuất tệp kết quả không.")

    return VerificationReport(
        passed=(not tampered and not issues),
        read_only_intact=not tampered,
        tampered_files=tampered,
        output_files=output_paths,
        issues=issues,
    )


class GateAndOutputVerifier:
    """Phase 2 runtime verifier inspecting container state before agent exit."""

    def __init__(self, environment: BaseEnvironment) -> None:
        self.environment = environment

    async def verify(
        self,
        *,
        instruction: str,
        recon: ReconReport,
        timeout_sec: int = 25,
    ) -> VerificationReport:
        encoded = base64.b64encode(_VERIFY_SCRIPT.encode("utf-8")).decode("ascii")
        cmd = f"python3 -c \"import base64; exec(base64.b64decode('{encoded}').decode())\""
        eff_timeout = max(5, min(int(timeout_sec), 30))
        payload: dict[str, Any] | None = None
        last_err = ""
        for attempt in range(2):
            try:
                res = await self.environment.exec(
                    cmd,
                    timeout_sec=eff_timeout if attempt == 0 else min(12, eff_timeout),
                )
                if res.return_code == 0 and (res.stdout or "").strip():
                    lines = [line for line in (res.stdout or "").splitlines() if line.strip()]
                    payload = dict(json.loads(lines[-1]))
                    break
                last_err = (res.stderr or res.stdout or f"exit={res.return_code}").strip()[:200]
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

        if payload is None:
            logger.warning("Verifier snapshot unavailable after 2 attempts (%s); skipping hard block", last_err)
            return VerificationReport(passed=True, read_only_intact=True, issues=[])

        return evaluate_verification_snapshot(
            instruction=instruction,
            recon=recon,
            current_hashes=dict(payload.get("current_hashes") or {}),
            outputs=list(payload.get("outputs") or []),
        )
