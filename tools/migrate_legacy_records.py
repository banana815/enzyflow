"""Copy old standalone motor/spectrometer records into the isolated platform.

The source tree is never modified.  Existing platform files are preserved:
identical files are skipped and conflicting files are placed under a
``migrated-legacy`` directory instead of overwriting current state.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEGACY = Path(os.environ.get("ENZYFLOW_LEGACY_ROOT", str(ROOT.parent / "enzyflow")))
DEFAULT_DEST = ROOT / "webcontrol/runtime/platform"
SKIP_NAMES = {".DS_Store", "Thumbs.db"}


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def same_file(source, destination):
    try:
        return (source.stat().st_size == destination.stat().st_size
                and digest(source) == digest(destination))
    except OSError:
        return False


def copy_file(source, destination, report, kind):
    if not source.is_file() or source.is_symlink() or source.name in SKIP_NAMES:
        return "skipped"
    status = "copied"
    if destination.exists():
        if same_file(source, destination):
            status = "identical"
        else:
            status = "conflict"
            destination = destination.with_name(
                destination.stem + ".legacy-" + datetime.now().strftime("%Y%m%d-%H%M%S") + destination.suffix)
            if destination.exists():
                destination = destination.with_name(destination.stem + "-2" + destination.suffix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if status != "identical":
        shutil.copy2(source, destination)
    report["files"].append({
        "kind": kind, "source": str(source), "destination": str(destination),
        "status": status, "bytes": source.stat().st_size,
    })
    report["counts"][kind] = report["counts"].get(kind, 0) + 1
    if status == "conflict":
        report["counts"]["conflicts"] = report["counts"].get("conflicts", 0) + 1
    return status


def copy_tree(source_dir, destination_dir, report, kind, conflict_dir):
    if not source_dir.is_dir():
        return
    for source in sorted(source_dir.rglob("*")):
        if not source.is_file() or source.is_symlink() or source.name in SKIP_NAMES:
            continue
        relative = source.relative_to(source_dir)
        destination = destination_dir / relative
        if destination.exists() and not same_file(source, destination):
            destination = conflict_dir / relative
        copy_file(source, destination, report, kind)


def platform_running(port=8770):
    try:
        result = subprocess.run(["lsof", "-nP", "-t", "-iTCP:%d" % port, "-sTCP:LISTEN"],
                                capture_output=True, text=True, timeout=3)
        return bool(result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="迁移旧电机/光谱仪记录到一体化平台")
    parser.add_argument("--legacy-root", default=str(DEFAULT_LEGACY),
                        help="旧主仓库目录，包含 webcontrol/runtime 和 spectrometer/runtime")
    parser.add_argument("--dest", default=str(DEFAULT_DEST),
                        help="一体化平台数据目录，默认 webcontrol/runtime/platform")
    parser.add_argument("--no-captures", action="store_true", help="不复制旧 captures")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true", help="平台正在运行时仍允许复制")
    args = parser.parse_args(argv)

    legacy = Path(args.legacy_root).expanduser().resolve()
    destination = Path(args.dest).expanduser().resolve()
    if not (legacy / "webcontrol/runtime").is_dir() and not (legacy / "spectrometer/runtime/web").is_dir():
        parser.error("找不到旧记录目录：" + str(legacy))
    if platform_running() and not args.force:
        parser.error("8770 平台正在运行。请先停止平台，或使用 --force。")
    if args.dry_run:
        print("将迁移：", legacy)
        print("到：", destination)
        return 0

    timestamp = datetime.now().astimezone().isoformat()
    report = {
        "schema": 1, "migrated_at": timestamp, "legacy_root": str(legacy),
        "destination": str(destination), "counts": {}, "files": [], "warnings": [],
    }

    motor_dest = destination / "motor"
    legacy_motor = legacy / "webcontrol/runtime"

    # Positions are read by Controller on startup; a conflicting current file
    # is never overwritten.
    positions = legacy_motor / "positions.json"
    if positions.is_file():
        copy_file(positions, motor_dest / "positions.json", report, "positions")
    else:
        report["warnings"].append("旧电机 positions.json 不存在")

    for name, kind in (("events.jsonl", "motor_events"), ("bench-events.jsonl", "motor_bench_events")):
        source = legacy_motor / name
        if source.is_file():
            copy_file(source, motor_dest / ("legacy-" + name), report, kind)

    legacy_spectrum = legacy / "spectrometer/runtime/web"
    spectrum_dest = destination / "spectrometer"
    calibrations = legacy_spectrum / "calibrations"
    if calibrations.is_dir():
        copy_tree(calibrations, spectrum_dest / "calibrations", report, "calibrations",
                  spectrum_dest / "calibrations/saved/migrated-legacy")
    else:
        report["warnings"].append("旧光谱仪 calibrations 目录不存在")

    for name in ("instrument-profile.json", "instrument-profile.previous.json",
                 "calibration.json", "halogen-reference.json", "halogen-reference.previous.json",
                 "saturation.json"):
        source = legacy_spectrum / name
        if source.is_file():
            copy_file(source, spectrum_dest / name, report, "spectrometer_settings")

    if not args.no_captures:
        captures = legacy_spectrum / "captures"
        if captures.is_dir():
            copy_tree(captures, spectrum_dest / "captures", report, "captures",
                      spectrum_dest / "captures/migrated-legacy")
        else:
            report["warnings"].append("旧光谱仪 captures 目录不存在")

    destination.mkdir(parents=True, exist_ok=True)
    report_path = destination / "migration.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
                           encoding="utf-8")
    (destination / ("migration-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".json")).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    print("迁移完成：", destination)
    for key, value in sorted(report["counts"].items()):
        print(f"  {key}: {value}")
    for warning in report["warnings"]:
        print("  警告：", warning)
    print("报告：", report_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
