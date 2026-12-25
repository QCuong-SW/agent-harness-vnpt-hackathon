"""Official Round 2 (Private Test) Builder, Sandbox Verifier & Byte-Exact Packager.

Produces in `dist/`:
  - `code.zip`       (<= 1 GB, with submission.json, bao_cao_ky_thuat.pdf, Dockerfile, requirements.txt, conflict_roi/)
  - `image.tar.gz`   (<= 2 GB, single linux/amd64 image `conflict-roi:v3`, WORKDIR /harness, harbor==0.27.0)
  - `SHA256SUMS.txt` (exact lowercase sha256 hashes for Portal submission)

Usage:
  python scripts/pack_round2.py            # full Docker build + BTC sandbox check + code.zip + image.tar.gz
  python scripts/pack_round2.py --zip-only # only audit & rebuild code.zip
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

from scripts.audit_release import run_audit

IMAGE_TAG = "conflict-roi:v3"

ROOT_REQUIRED_IN_ZIP = (
    "submission.json",
    "Dockerfile",
    "requirements.txt",
    "pyproject.toml",
    "README.md",
    "THIRD_PARTY_LICENSES.md",
    "bao_cao_ky_thuat.pdf",
)

SKIP_PARTS = frozenset(
    {"__pycache__", ".git", ".venv", ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "jobs"}
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def build_and_verify_docker_image(
    repo_dir: Path,
    agent_import_path: str,
    image_tag: str = IMAGE_TAG,
) -> dict[str, str]:
    """Build linux/amd64 image, run BTC Section 7 sandbox check, and return in-image file SHA-256 map."""
    subprocess.run(
        ["docker", "build", "--platform", "linux/amd64", "-t", image_tag, "."],
        cwd=str(repo_dir),
        check=True,
    )

    check_code = (
        "import importlib, importlib.metadata, platform\n"
        "from harbor.agents.base import BaseAgent\n"
        f"m, c = {agent_import_path!r}.split(':')\n"
        "cls = getattr(importlib.import_module(m), c)\n"
        "assert issubclass(cls, BaseAgent), 'lớp agent phải là lớp con BaseAgent'\n"
        "print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))\n"
    )
    proc = subprocess.run(
        [
            "docker", "run", "--rm",
            "--network", "none",
            "--read-only",
            "--user", "65534:65534",
            "--tmpfs", "/tmp:size=1g",
            "--tmpfs", "/work:size=1g",
            "-e", "HOME=/work",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--memory", "4g",
            "--cpus", "2",
            "-e", "LITELLM_LOCAL_MODEL_COST_MAP=True",
            "--entrypoint", "python",
            image_tag,
            "-c", check_code,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out_line = proc.stdout.strip()
    if not out_line.startswith("OK 3.12.") or "harbor 0.27.0" not in out_line:
        raise RuntimeError(f"Unexpected sandbox self-check output: {out_line!r}")
    print(f"[Docker Self-Check] {out_line}")

    insp = subprocess.run(
        ["docker", "image", "inspect", image_tag],
        capture_output=True,
        text=True,
        check=True,
    )
    meta = json.loads(insp.stdout)[0]
    arch = meta.get("Architecture")
    workdir = (meta.get("Config") or {}).get("WorkingDir")
    volumes = (meta.get("Config") or {}).get("Volumes")
    if arch != "amd64" or workdir != "/harness":
        raise RuntimeError(f"Invalid image arch/workdir: arch={arch!r}, workdir={workdir!r}")
    if volumes:
        raise RuntimeError(f"Dockerfile must NOT declare VOLUME, found: {volumes!r}")
    print(f"[Docker Inspect] arch={arch} workdir={workdir} volumes=None")

    hash_script = (
        "import hashlib, json, pathlib\n"
        "base = pathlib.Path('/harness')\n"
        "pkg = base / 'conflict_roi'\n"
        "manifest = {}\n"
        "for p in sorted(pkg.rglob('*')):\n"
        "    if p.is_file():\n"
        "        rel = p.relative_to(base).as_posix()\n"
        "        manifest[rel] = hashlib.sha256(p.read_bytes()).hexdigest()\n"
        "print(json.dumps(manifest))\n"
    )
    hproc = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--read-only",
            "--user", "65534:65534", "--entrypoint", "python",
            image_tag, "-c", hash_script,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return dict(json.loads(hproc.stdout.strip().splitlines()[-1]))


def build_round2_zip(
    repo_dir: Path,
    out_path: Path | None = None,
    image_manifest: dict[str, str] | None = None,
) -> Path:
    """Audit and package the clean Round 2 Harness `code.zip`."""
    rows = run_audit(repo_dir)
    failures = [f"{name}: {detail}" for name, status, detail in rows if status == "FAIL"]
    if failures:
        raise RuntimeError("Round 2 audit failed:\n  - " + "\n  - ".join(failures))

    for req in ROOT_REQUIRED_IN_ZIP:
        if not (repo_dir / req).is_file():
            raise FileNotFoundError(f"Missing mandatory Round 2 root file: {req}")

    sub_data = json.loads((repo_dir / "submission.json").read_text(encoding="utf-8"))
    if sub_data != {"agent_import_path": "conflict_roi.agent:ConflictRoiAgent"}:
        raise ValueError(f"Invalid submission.json content: {sub_data}")

    target = out_path or (repo_dir / "dist" / "code.zip")
    target.parent.mkdir(parents=True, exist_ok=True)
    zip_pkg_manifest: dict[str, str] = {}

    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for req in ROOT_REQUIRED_IN_ZIP:
            zf.write(repo_dir / req, req)

        for folder in ("conflict_roi", "docs", "scripts"):
            fdir = repo_dir / folder
            if not fdir.is_dir():
                continue
            for item in sorted(fdir.rglob("*")):
                if not item.is_file():
                    continue
                if any(part in SKIP_PARTS for part in item.parts):
                    continue
                if item.suffix in (".pyc", ".pyo", ".zip", ".tar", ".gz"):
                    continue
                rel = item.relative_to(repo_dir).as_posix()
                zf.write(item, rel)
                if folder == "conflict_roi":
                    zip_pkg_manifest[rel] = hashlib.sha256(item.read_bytes()).hexdigest()

    if image_manifest is not None and zip_pkg_manifest != image_manifest:
        only_zip = sorted(set(zip_pkg_manifest) - set(image_manifest))
        only_img = sorted(set(image_manifest) - set(zip_pkg_manifest))
        diff_sha = sorted(
            k for k in (set(zip_pkg_manifest) & set(image_manifest)) if zip_pkg_manifest[k] != image_manifest[k]
        )
        raise RuntimeError(
            f"BYTE MISMATCH between code.zip and /harness/conflict_roi in image! "
            f"only_zip={only_zip}, only_img={only_img}, diff_sha={diff_sha}"
        )
    if image_manifest is not None:
        print(f"[Byte-Exact Match] Verified {len(zip_pkg_manifest)} files in conflict_roi/ match /harness/conflict_roi/ SHA-256 100%!")

    return target


def export_image_tar_gz(out_tar_gz: Path, image_tag: str = IMAGE_TAG) -> Path:
    """Save Docker image via binary `docker save -o` and compress to .tar.gz with single-image verification."""
    out_tar_gz.parent.mkdir(parents=True, exist_ok=True)
    raw_tar = out_tar_gz.with_suffix("")
    try:
        subprocess.run(["docker", "save", "-o", str(raw_tar), image_tag], check=True)
        with raw_tar.open("rb") as fin, gzip.open(out_tar_gz, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
    finally:
        raw_tar.unlink(missing_ok=True)

    with tarfile.open(out_tar_gz, "r:gz") as tf:
        mf = tf.extractfile("manifest.json")
        if mf is None:
            raise RuntimeError("image.tar.gz is missing manifest.json")
        manifest_list = json.loads(mf.read().decode("utf-8"))
        if len(manifest_list) != 1:
            raise RuntimeError(f"image.tar.gz must contain exactly 1 image, found {len(manifest_list)}")
    print(f"[Image Archive] Validated single-image archive {out_tar_gz.name} ({out_tar_gz.stat().st_size / (1024*1024):.1f} MB)")
    return out_tar_gz


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build, verify & package official Round 2 deliverables.")
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--zip-only", action="store_true")
    ap.add_argument("--image-tag", default=IMAGE_TAG)
    args = ap.parse_args(argv)

    repo_dir = args.repo.resolve()
    dist_dir = repo_dir / "dist"
    sub_data = json.loads((repo_dir / "submission.json").read_text(encoding="utf-8"))
    agent_import_path = str(sub_data["agent_import_path"])

    image_manifest: dict[str, str] | None = None
    if not args.zip_only:
        image_manifest = build_and_verify_docker_image(repo_dir, agent_import_path, args.image_tag)

    zip_path = build_round2_zip(repo_dir, dist_dir / "code.zip", image_manifest=image_manifest)
    zip_sha = sha256_file(zip_path)
    print(f"[code.zip]     {zip_path} ({zip_path.stat().st_size / 1024:.1f} KB) sha256={zip_sha}")

    if not args.zip_only:
        tar_path = export_image_tar_gz(dist_dir / "image.tar.gz", args.image_tag)
        tar_sha = sha256_file(tar_path)
        print(f"[image.tar.gz] {tar_path} ({tar_path.stat().st_size / (1024*1024):.1f} MB) sha256={tar_sha}")
        sums_path = dist_dir / "SHA256SUMS.txt"
        sums_path.write_text(f"{zip_sha}  code.zip\n{tar_sha}  image.tar.gz\n", encoding="utf-8")
        print(f"[SHA256SUMS]  Written to {sums_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
