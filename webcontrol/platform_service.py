"""All-in-one laboratory service: motor, spectrometer, pH and reaction progress.

The service intentionally keeps its runtime state under
``webcontrol/runtime/platform`` so it can be started next to the existing
standalone workbench without touching its settings, positions or captures.
"""
from __future__ import annotations

import copy
import csv
from datetime import datetime
import hashlib
import io
import json
import math
from pathlib import Path
import threading
import time
import uuid

from . import equilibrium, ph_calibration
from .controller import (MAX_MOTION_RPM, MAX_PUMP_FLOW_4MM_ML_MIN, SYRINGE_AREA_MM2,
                         Controller, default_position_rpm, pump_axis_flow_limit)
from .demo import DemoTransport
from .spectrometer import SCAN_AVERAGE_FRAMES, SCAN_POINT_SAMPLES, Spectrometer

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA = ROOT / "webcontrol/runtime/platform"
HISTORY_ARCHIVE = ROOT / "spectrometer/calibration-history"
CLIENT_ID = "platform-" + uuid.uuid4().hex
MAX_TOTAL_FLOW_ML_MIN = 2 * MAX_PUMP_FLOW_4MM_ML_MIN
SEQUENCE_REVIEW_DRIFT_MM = 0.02
BASELINE_POSITIONS = (100, 140, 180)
SCAN_PATHS = (BASELINE_POSITIONS, tuple(reversed(BASELINE_POSITIONS)), BASELINE_POSITIONS)
MAX_SYRINGE_ML = 16.0
MAX_PUSH_ML = 2 * MAX_SYRINGE_ML
PRELOAD_MM = 48
PRELOAD_RPM = 30
PLATFORM_AVERAGE_FRAMES = 16
SCAN_SAMPLE_POLL_S = 0.25
SCAN_CONFIRM_GRACE_S = 1.0
BASELINE_LEGACY_RPM = 25
BASELINE_TARGET_TOLERANCE_MM = 0.1
BASELINE_SETTLE_S = 1.0
BASELINE_MAX_FRAME_AGE_MS = 3000

DEFAULT_SETTINGS = {
    "schema": 1,
    "syringe": {
        "axis_a": 2, "axis_b": 3, "diameter_mm": 19.22,
        "direction_a": 1, "direction_b": 1,
        "remaining_a_mm": 40.0, "remaining_b_mm": 40.0,
        "ratio_a": 1.0, "ratio_b": 1.0,
    },
    "tubing": {
        "pre_capillary_volume_ul": 0.0,
        "capillary_id_mm": 1.0,
        "capillary_length_mm": 300.0,
        "spectrometer_position_mm": 100.0,
    },
    "reaction": dict(equilibrium.DEFAULTS),
    "ph_calibration": dict(ph_calibration.DEFAULT_COEFFICIENTS),
    "ph_windows": copy.deepcopy(ph_calibration.DEFAULT_WINDOWS),
    "speeds": [0.5, 1.0, 2.0],
    "selected_speed": 0,
    "run": {"push_volume_ml": 5.0, "auto_record_s": 0.0, "three_speeds": False,
            "stabilize_s": 5.0, "sample_s": 15.0, "scan_long": False,
            "scan_lengths_mm": [None, None, None]},
    "backgrounds": {"auto": True, "tolerance_mm": 2.0, "items": []},
    "history_names": {},
}


def json_safe(value):
    """Replace non-finite floats so local HTTP responses stay valid JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number(value, label, *, low=None, high=None):
    if not _finite(value):
        raise ValueError(f"{label} 必须是有限数值")
    if low is not None and value < low:
        raise ValueError(f"{label} 不能小于 {low:g}")
    if high is not None and value > high:
        raise ValueError(f"{label} 不能大于 {high:g}")
    return float(value)


def _deep_merge(base, update):
    result = copy.deepcopy(base)
    for key, value in (update or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def normalize_settings(value):
    settings = _deep_merge(DEFAULT_SETTINGS, value if isinstance(value, dict) else {})
    syringe = settings["syringe"]
    for key in ("axis_a", "axis_b"):
        if syringe.get(key) not in (1, 2, 3) or isinstance(syringe.get(key), bool):
            raise ValueError("注射器轴号必须是 1、2 或 3")
    if syringe["axis_a"] == syringe["axis_b"]:
        raise ValueError("两根注射器不能选择同一轴")
    syringe["diameter_mm"] = _number(syringe["diameter_mm"], "注射器内径", low=0.1, high=100)
    if abs(syringe["diameter_mm"] - 19.22) > 1e-6:
        raise ValueError("当前注射泵固件按内径 19.22 mm 标定；更换内径前需同步修改固件")
    for key in ("direction_a", "direction_b"):
        if syringe.get(key) not in (-1, 1) or isinstance(syringe.get(key), bool):
            raise ValueError("推注方向必须是前进或后退")
    for key in ("remaining_a_mm", "remaining_b_mm"):
        syringe[key] = _number(syringe[key], "注射器剩余行程", low=1.5, high=200)
    for key in ("ratio_a", "ratio_b"):
        syringe[key] = _number(syringe[key], "注射比例", low=0.01, high=100)

    tubing = settings["tubing"]
    tubing["pre_capillary_volume_ul"] = _number(tubing["pre_capillary_volume_ul"], "毛细管前体积", low=0, high=100000)
    tubing["capillary_id_mm"] = _number(tubing["capillary_id_mm"], "毛细管内径", low=0.01, high=50)
    tubing["capillary_length_mm"] = _number(tubing["capillary_length_mm"], "毛细管长度", low=0, high=10000)
    tubing["spectrometer_position_mm"] = _number(tubing["spectrometer_position_mm"], "光谱仪位置", low=0, high=10000)

    reaction = _deep_merge(equilibrium.DEFAULTS, settings.get("reaction") or {})
    for key in equilibrium.PARAMETER_KEYS:
        reaction[key] = _number(reaction.get(key), f"反应参数 {key}")
    errors = equilibrium.validate_params(reaction)
    if errors:
        raise ValueError("；".join(errors))
    settings["reaction"] = reaction

    calibration = _deep_merge(ph_calibration.DEFAULT_COEFFICIENTS, settings.get("ph_calibration") or {})
    calibration["slope"] = _number(calibration.get("slope"), "pH 标定斜率")
    calibration["intercept"] = _number(calibration.get("intercept"), "pH 标定截距")
    if abs(calibration["slope"]) < 1e-12:
        raise ValueError("pH 标定斜率不能为零")
    calibration["method"] = calibration.get("method") if calibration.get("method") in ("fixed", "free", "single") else "fixed"
    settings["ph_calibration"] = calibration

    windows = _deep_merge(ph_calibration.DEFAULT_WINDOWS, settings.get("ph_windows") or {})
    for key in ("short_nm", "long_nm"):
        values = windows.get(key)
        if not isinstance(values, list) or len(values) != 2:
            raise ValueError("pH 吸收窗口必须是两个波长")
        windows[key] = [_number(v, "波长窗口", low=200, high=1200) for v in values]
        if windows[key][0] > windows[key][1]:
            raise ValueError("波长窗口下限不能大于上限")
    settings["ph_windows"] = windows

    speeds = settings.get("speeds")
    if not isinstance(speeds, list) or len(speeds) != 3:
        raise ValueError("必须提供三个推进速度")
    settings["speeds"] = [_number(value, "推进速度", low=0.001, high=50) for value in speeds]
    selected = settings.get("selected_speed")
    if selected not in (0, 1, 2) or isinstance(selected, bool):
        raise ValueError("推进速度选择无效")
    settings["selected_speed"] = int(selected)

    run = settings["run"]
    run["push_volume_ml"] = _number(run["push_volume_ml"], "本次合计推进体积", low=0.001, high=MAX_PUSH_ML)
    run["auto_record_s"] = _number(run["auto_record_s"], "自动记录间隔", low=0, high=3600)
    if type(run["three_speeds"]) is not bool or type(run["scan_long"]) is not bool:
        raise ValueError("三档连续模式设置无效")
    lengths = run["scan_lengths_mm"]
    if not isinstance(lengths, list) or len(lengths) != 3:
        raise ValueError("请分别填写三个检测点的实际管长")
    run["scan_lengths_mm"] = [None if value is None else _number(value, "测点实际管长", low=0, high=10000)
                              for value in lengths]
    run["stabilize_s"] = _number(run["stabilize_s"], "流动稳定等待", low=2, high=300)
    run["sample_s"] = _number(run["sample_s"], "每档采样窗口", low=5, high=600)

    backgrounds = settings["backgrounds"]
    backgrounds["auto"] = bool(backgrounds.get("auto"))
    backgrounds["tolerance_mm"] = _number(backgrounds["tolerance_mm"], "位置容差", low=0, high=50)
    items = backgrounds.get("items")
    if not isinstance(items, list):
        raise ValueError("位置背景映射必须是列表")
    clean_items = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("位置背景映射项无效")
        position = _number(item.get("position_mm"), "背景位置", low=0, high=100000)
        history_id = item.get("history_id")
        if not isinstance(history_id, str) or not history_id:
            raise ValueError("背景记录名称无效")
        clean_items.append({
            "position_mm": position,
            "history_id": history_id,
            "name": str(item.get("name") or history_id),
        })
    backgrounds["items"] = clean_items
    settings["backgrounds"] = backgrounds
    names = settings.get("history_names")
    if not isinstance(names, dict):
        raise ValueError("历史显示名称必须是对象")
    clean_names = {}
    for key, value in names.items():
        if not isinstance(key, str) or not key or not isinstance(value, str) or not value.strip() or len(value.strip()) > 80:
            raise ValueError("历史显示名称无效")
        clean_names[key] = value.strip()
    settings["history_names"] = clean_names
    return settings


def detection_volume_ul(settings):
    tubing = settings["tubing"]
    area = math.pi * (tubing["capillary_id_mm"] / 2) ** 2
    return tubing["pre_capillary_volume_ul"] + area * tubing["spectrometer_position_mm"]


def _pump_limits(settings, motor):
    syringe = settings["syringe"]
    axes = {axis["id"]: axis for axis in motor["axes"] if axis["id"] != motor["long_id"]}
    ratio_sum = syringe["ratio_a"] + syringe["ratio_b"]
    ratios, min_rates, max_rates, travel = [], [], [], []
    for suffix in ("a", "b"):
        share = syringe[f"ratio_{suffix}"] / ratio_sum
        ratios.append(MAX_SYRINGE_ML / share)
        axis = axes.get(syringe[f"axis_{suffix}"], {})
        position, lead = axis.get("position_mm"), axis.get("lead_mm")
        if axis.get("anchored") and lead in (2, 4):
            min_rates.append(0.1 * SYRINGE_AREA_MM2 * lead / (1000 * share))
            max_rates.append(pump_axis_flow_limit(motor, lead) / share)
        if axis.get("anchored") and _finite(position):
            room = axis["max_mm"] - position if syringe[f"direction_{suffix}"] > 0 else position - axis["min_mm"]
            available = min(syringe[f"remaining_{suffix}_mm"] - 1, room - 0.5)
            travel.append(min(MAX_SYRINGE_ML, max(0, available) * SYRINGE_AREA_MM2 / 1000) / share)
    return dict(syringe_ml=MAX_SYRINGE_ML, total_ml=MAX_PUSH_ML, ratio_max_ml=min(ratios),
                available_ml=min(travel) if len(travel) == 2 else None,
                flow_min_ml_min=max(min_rates) if len(min_rates) == 2 else None,
                flow_max_ml_min=min(max_rates) if len(max_rates) == 2 else None)


def _pump_items(settings, motor, sequence=None):
    """Build and check dose segments, also used to validate the preview."""
    shorts = {axis["id"]: axis for axis in motor["axes"] if axis["id"] != motor["long_id"]}
    syringe = settings["syringe"]
    if {syringe["axis_a"], syringe["axis_b"]} != set(shorts):
        raise ValueError("Setup 中的注射器轴号与当前长短轴配置不一致")
    area = SYRINGE_AREA_MM2
    ratio_sum = syringe["ratio_a"] + syringe["ratio_b"]
    stages = (sequence["stages"] if sequence else [{"index": settings["selected_speed"],
              "speed_ml_min": settings["speeds"][settings["selected_speed"]],
              "volume_ml": settings["run"]["push_volume_ml"]}])
    items = []
    for suffix in ("a", "b"):
        ident = syringe[f"axis_{suffix}"]
        axis = shorts[ident]
        position, lead = axis.get("position_mm"), axis.get("lead_mm")
        if (not axis.get("anchored") or not _finite(position) or lead not in (2, 4)
                or not axis["min_mm"] <= position <= axis["max_mm"]):
            raise ValueError(f"请先建立 ID{ident} 的位置基准并进入安全行程")
        share = syringe[f"ratio_{suffix}"] / ratio_sum
        direction = syringe[f"direction_{suffix}"]
        remaining = syringe[f"remaining_{suffix}_mm"]
        room = axis["max_mm"] - position if direction > 0 else position - axis["min_mm"]
        travel_limit = min(remaining - 1, room - 0.5)
        min_flow = 0.1 * area * lead / 1000
        max_flow = pump_axis_flow_limit(motor, lead)
        segments = []
        for stage in stages:
            rate = stage["speed_ml_min"]
            flow = rate * share
            rpm = flow * 1000 / area / lead
            label = f"第 {stage['index'] + 1} 档" if sequence else "当前档"
            if not min_flow <= flow <= max_flow:
                raise ValueError(f"{label}总流量 {rate:g} mL/min 使 ID{ident} 达到 {rpm:.3f} rpm，"
                                 f"按当前导程和配比，该档总流量须在 "
                                 f"{math.ceil(1000 * min_flow / share) / 1000:.3f}–"
                                 f"{math.floor(1000 * max_flow / share) / 1000:.3f} mL/min 内。")
            distance = stage["volume_ml"] * share * 1000 / area
            if distance < 0.5:
                raise ValueError(f"{label} ID{ident} 推进行程不足 0.5 mm")
            segments.append({"distance_mm": distance, "flow_ml_min": flow})
        planned = sum(segment["distance_mm"] for segment in segments)
        planned_ml = planned * area / 1000
        if planned_ml > MAX_SYRINGE_ML + 1e-9:
            raise ValueError(f"ID{ident} 按当前配比需要 {planned_ml:.2f} mL，超过单支注射器 16 mL 上限")
        if planned > travel_limit:
            raise ValueError(f"ID{ident} 计划推进 {planned:.2f} mm，可用安全行程仅 "
                             f"{max(0, travel_limit):.2f} mm，请减少推进体积或调整计划。")
        items.append({"axis": ident, "direction": direction, "remaining_mm": remaining, "segments": segments})
    return items


def three_speed_plan(settings, motor=None, *, review_position=None):
    """Nominal plug-flow estimate; live sampling is gated separately by feedback."""
    run, tube, syringe = (settings[key] for key in ("run", "tubing", "syringe"))
    if len(set(settings["speeds"])) != 3:
        raise ValueError("三档连续注射需要三个不同的流量")
    axis = next((a for a in motor["axes"] if a["id"] == motor["long_id"]), {}) if motor else {}
    position = axis.get("position_mm")
    scan = run["scan_long"]
    scan_points = {}
    scan_rpm = motor.get("pump_scan_rpm", 25) if motor else 25
    if scan:
        if not motor or "pump_scan_zigzag" not in motor["capabilities"]:
            raise ValueError("需要更新板端固件以支持之字形采样和同步换档")
        if (not axis.get("anchored") or axis.get("lead_mm") not in (2, 4) or not _finite(position)
                or not axis["min_mm"] <= position <= axis["max_mm"]):
            raise ValueError("请先建立长轴位置基准并进入安全范围")
        for target, length in zip(BASELINE_POSITIONS, run["scan_lengths_mm"]):
            if not _finite(length) or not 0 <= length <= tube["capillary_length_mm"]:
                raise ValueError(f"请填写 {target} mm 测点的实测管长，不能超过毛细管总长")
            matches = [row for row in settings["backgrounds"]["items"] if abs(row["position_mm"] - target) <= 0.100000001]
            if len(matches) != 1:
                raise ValueError(f"请为 {target} mm 绑定唯一的清水基线")
            volume = tube["pre_capillary_volume_ul"] + math.pi * (tube["capillary_id_mm"] / 2) ** 2 * length
            scan_points[target] = dict(target_mm=target, length_mm=length, detection_volume_ul=volume,
                                       history_id=matches[0]["history_id"])
        if len({p["history_id"] for p in scan_points.values()}) != 3:
            raise ValueError("三个位置须使用各自的清水基线")
        detection = max(p["detection_volume_ul"] for p in scan_points.values())
    else:
        if not 0 <= tube["spectrometer_position_mm"] <= tube["capillary_length_mm"]:
            raise ValueError("请填写毛细管入口到检测点的实测长度，不能超过毛细管总长")
        detection = detection_volume_ul(settings)
    if detection <= 0:
        raise ValueError("请先填写实测管路体积和检测点长度")
    minimum_ml = 0.501 * SYRINGE_AREA_MM2 / 1000 * (
        (syringe["ratio_a"] + syringe["ratio_b"]) / min(syringe["ratio_a"], syringe["ratio_b"]))
    offset = total = 0.0
    stages = []
    previous = position if review_position is None else review_position
    for index, rate in enumerate(settings["speeds"]):
        pre_s = 0.06 * tube["pre_capillary_volume_ul"] / rate
        capillary_s = 0.06 * (detection - tube["pre_capillary_volume_ul"]) / rate
        scan_steps = []
        for target in SCAN_PATHS[index] if scan else ():
            # Use the firmware's maximum travel allowance plus host scheduling and baseline/frame time.
            allowance = SEQUENCE_REVIEW_DRIFT_MM if index == 0 and not scan_steps else 0
            move_s = (abs(previous - target) + allowance) * 90 / (scan_rpm * axis["lead_mm"]) + 4
            scan_steps.append({**scan_points[target], "move_s": move_s, "sample_s": run["sample_s"],
                               "sample_count": SCAN_POINT_SAMPLES, "frames_averaged": SCAN_AVERAGE_FRAMES,
                               "reaction_time_s": 0.06 * scan_points[target]["detection_volume_ul"] / rate})
            previous = target
        work_s = (sum(p["move_s"] + p["sample_s"] + SCAN_CONFIRM_GRACE_S + 2 for p in scan_steps) + 5
                  if scan else run["sample_s"])
        flush_wait = run["stabilize_s"] + pre_s + capillary_s
        overlap = min(scan_steps[0]["move_s"], flush_wait) if scan else 0
        remaining_initial_move_s = scan_steps[0]["move_s"] - overlap if scan else 0
        duration = max(flush_wait + work_s - overlap, minimum_ml / rate * 60)
        volume = rate * duration / 60
        stages.append(dict(index=index, speed_ml_min=rate, start_s=offset, stabilize_s=run["stabilize_s"],
                           pre_flush_s=pre_s, capillary_flush_s=capillary_s, duration_s=duration,
                           sample_start_s=offset + flush_wait + remaining_initial_move_s,
                           remaining_initial_move_s=remaining_initial_move_s,
                           end_s=offset + duration, volume_ml=volume,
                           reaction_time_s=pre_s + capillary_s, scan_steps=scan_steps))
        total += volume
        offset += duration
    if total > run["push_volume_ml"] + 1e-9:
        raise ValueError(f"计划需要 {total:.3f} mL，超过设置的推进体积上限")
    ratio_cap = MAX_SYRINGE_ML * (syringe["ratio_a"] + syringe["ratio_b"]) / max(syringe["ratio_a"], syringe["ratio_b"])
    if total > ratio_cap + 1e-9:
        raise ValueError(f"计划需要 {total:.3f} mL；当前配比下受单支 16 mL 限制，合计最多 {ratio_cap:.3f} mL")
    plan = dict(stages=stages, duration_s=offset, volume_ml=total, detection_volume_ul=detection, scan_long=scan)
    payload = {key: settings[key] for key in ("run", "tubing", "syringe", "speeds", "reaction", "ph_calibration", "ph_windows")}
    if motor:
        if axis.get("anchored") and _finite(position):
            reviewed = position if review_position is None else review_position
            plan["long_position_mm"] = reviewed
            payload["fixed_position"] = (motor["session"], axis["id"], reviewed)
    if scan:
        payload["scan_points"] = scan_points
        payload["scan_lead"] = axis["lead_mm"]
        payload["scan_rpm"] = scan_rpm
        payload["scan_frames_averaged"] = SCAN_AVERAGE_FRAMES
        plan["scan_rpm"] = scan_rpm
    plan["id"] = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return plan


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False),
                         encoding="utf-8")
    temporary.replace(path)


def _csv_rows(text):
    if not isinstance(text, str):
        raise ValueError("没有可读取的表格文本")
    text = text.lstrip("\ufeff")
    lines = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        raise ValueError("表格为空")
    delimiter = "\t" if "\t" in lines[0] else ";" if ";" in lines[0] and "," not in lines[0] else ","
    return list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter))


class Platform:
    """Single in-process owner of both devices and experiment calculations."""

    def __init__(self, demo=False, data_dir=DEFAULT_DATA, archive_root=HISTORY_ARCHIVE,
                 *, start_threads=True):
        self.demo = bool(demo)
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data_dir / "platform.json"
        self.migration_path = self.data_dir / "migration.json"
        self.runs_dir = self.data_dir / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.message = ""
        self.error = None
        self.settings = self._load_settings()
        self.motor = Controller(DemoTransport if demo else None, demo=demo, auto_connect=False,
                                log_path=self.data_dir / "motor/events.jsonl", long_max=210.0,
                                motion_rpm_cap=MAX_MOTION_RPM)
        self.spectrometer = Spectrometer(demo=demo, data_dir=self.data_dir / "spectrometer",
                                         archive_root=archive_root, default_average=PLATFORM_AVERAGE_FRAMES)
        self.run = None
        self._sequence_review = None
        self.position_motion = None
        self.baseline_capture = None
        self._baseline_deadline = 0.0
        self.auto_baseline = None
        self._auto_baseline_deadline = 0.0
        self._auto_baseline_settle_after = 0.0
        self._manual_background = None
        self._last_auto_at = 0.0
        self._last_auto_id = None
        self._last_auto_position = None
        self._last_auto_record_at = 0.0
        self._shutdown = threading.Event()
        self._thread = None
        if start_threads:
            self._thread = threading.Thread(target=self._tick_loop, name="platform-tick", daemon=True)
            self._thread.start()

    def _load_settings(self):
        if not self.settings_path.exists():
            return normalize_settings(DEFAULT_SETTINGS)
        try:
            value = json.loads(self.settings_path.read_text(encoding="utf-8"),
                               parse_constant=lambda _: (_ for _ in ()).throw(ValueError("非有限数值")))
            run = value.get("run") if isinstance(value, dict) else None
            if isinstance(run, dict) and _finite(run.get("push_volume_ml")) and run["push_volume_ml"] > MAX_PUSH_ML:
                run["push_volume_ml"] = MAX_PUSH_ML
            return normalize_settings(value)
        except (OSError, ValueError, TypeError) as exc:
            self.error = f"平台设置无法读取，已使用默认值：{exc}"
            return normalize_settings(DEFAULT_SETTINGS)

    def _save_settings(self):
        _atomic_json(self.settings_path, self.settings)

    def _tick_loop(self):
        interval = 1.0
        while not self._shutdown.wait(interval):
            try:
                self.tick()
            except Exception as exc:
                with self.lock:
                    self.error = f"后台检查失败：{exc}"
            with self.lock:
                run = self.run or {}
                step = (run.get("scan_work") or {}).get("state")
                interval = SCAN_SAMPLE_POLL_S if run.get("active") and step in ("sampling", "releasing") else 1.0

    def tick(self):
        self._heartbeat()
        with self.lock:
            motor = self.motor.snapshot()
            self._finish_finished_run(motor)
            self._update_position_motion(motor)
            if self._baseline_pending() or self._auto_baseline_active():
                try:
                    spectrum = self.spectrometer.snapshot()
                    if self._baseline_pending():
                        self._update_baseline_capture(motor, spectrum)
                    if self._auto_baseline_active():
                        self._update_auto_baseline(motor, spectrum)
                except Exception as exc:
                    if self._auto_baseline_active():
                        self._end_auto_baseline(motor, "failed", f"自动标定检查失败：{exc}")
                    else:
                        raise
            self._maybe_auto_background()
            if (self.run or {}).get("sequence") and self.run["state"] == "running":
                self._update_sequence_feedback(self.run, motor, time.monotonic())
                if self.run["sequence"].get("scan_long"):
                    try:
                        self._update_run_scan(self.run, motor)
                    except Exception as exc:
                        self.run["scan_error"] = str(exc)
                        self._motor_command("stop", {})
        self._maybe_auto_record()

    def _heartbeat(self):
        motor = self.motor.snapshot()
        if motor.get("connected") or motor.get("owner") == CLIENT_ID:
            try:
                if motor.get("owner") != CLIENT_ID:
                    self.motor.submit("claim", {"client_id": CLIENT_ID})
                self.motor.submit("heartbeat", {"client_id": CLIENT_ID})
            except Exception:
                pass

    def _finish_finished_run(self, motor=None):
        with self.lock:
            run = self.run
            if not run or not run["active"]:
                return
            if motor is None:
                motor = self.motor.snapshot()
            job = motor.get("job") or {}
            if run["state"] == "paused" and run.get("pause_requested"):
                if self._pump_pause_valid(run, motor, job):
                    return
                job = {"id": run["motor_job_id"], "state": "failed", "error": "暂停后的电机连接或位置基准已改变，不能续推。"}
            if job.get("id") != run["motor_job_id"]:
                job = {"state": "failed", "error": "注射任务反馈丢失；未确认设备停稳，不会自动重试。"}
            state = job["state"]
            members = job.get("members") or []
            if members and run["state"] != "paused":
                run["last_segment_volume_ml"] = sum(m.get("volume_ml", 0) or 0 for m in members)
                run["last_volume_ml"] = run["volume_before_ml"] + run["last_segment_volume_ml"]
            if job.get("acknowledged_at") and not run.get("segment_started_at") and run["state"] != "paused":
                run["segment_started_at"] = job["acknowledged_at"]
                run["segment_ack_at"] = job["acknowledged_at"]
                if run["started_at"] is None:
                    run["started_at"] = job["acknowledged_at"]
                    run["origin_mm"] = {m["axis"]: m["start_mm"] for m in members}
                    self._append_run_event({"event": "run_start", **{key: run[key] for key in
                        ("id", "started_at", "speed_index", "speed_ml_min", "push_volume_ml", "detection_volume_ul")}})
                else:
                    self._append_run_event({"event": "run_resume", "at": job["acknowledged_at"],
                                            "from_volume_ml": run["volume_before_ml"]})
            if state in ("queued", "starting", "running", "stopping"):
                run["state"] = "pausing" if run.get("pause_requested") and state == "stopping" else state
                self.message = {"queued": "已提交，等待启动确认", "starting": "正在等待 ESP32 启动回执",
                                "running": "已收到双轴启动回执", "stopping": "已请求停止，等待停稳反馈"}[state]
                return
            ended = job.get("finished_at") or time.time()
            confirmed = job.get("stop_confirmed") is True
            elapsed = run["elapsed_before_s"]
            if run.get("segment_started_at"):
                elapsed += max(0.0, ended - run["segment_started_at"])
            if run.get("pause_requested") and state == "cancelled" and self._pump_pause_valid(run, motor, job):
                axes = {a["id"]: a for a in motor["axes"]}
                run.update(state="paused", stop_confirmed=True,
                           paused_positions={ident: axes[ident]["position_mm"] for ident in run["geometry"]},
                           elapsed_before_s=elapsed, segment_started_at=None)
                try:
                    remaining_items, delivered = self._remaining_pump_items(run, motor)
                    run.update(last_volume_ml=delivered, remaining_volume_ml=sum(
                        item["segments"][0]["distance_mm"] * run["area_mm2"] / 1000 for item in remaining_items),
                        resume_block_reason=None)
                except ValueError as exc:
                    run["resume_block_reason"] = str(exc)
                self.message = run["resume_block_reason"] or "两轴已停稳，等待手动确认续推剩余行程"
                self._append_run_event({"event": "run_paused", "at": ended, "stop_confirmed": True,
                                        "volume_ml": run.get("last_volume_ml"), "elapsed_s": elapsed})
                return
            if run.get("pause_requested") and state == "cancelled":
                state, confirmed = "failed", False
                reason = "未收到完整的暂停停稳反馈，本次注射不能续推"
            else:
                reason = run.get("scan_error") or job.get("error") or ("已确认停止" if confirmed else "任务已结束，未确认设备停稳")
            if state == "done" and run.get("sequence"):
                if run["sequence"].get("scan_long"):
                    missing = [(i+1, p) for i in range(3) for p in BASELINE_POSITIONS
                               if sum(row["speed_index"] == i and row.get("target_position_mm") == p
                                      for row in run["points"]) < SCAN_POINT_SAMPLES]
                    if missing:
                        reason += "；未取得有效采样：" + "、".join(f"第{i}档/{p}mm" for i, p in missing)
                else:
                    missing = sorted({1, 2, 3} - {p["speed_index"] + 1 for p in run["points"]})
                    if missing:
                        reason += "；未取得有效采样的档位：" + "、".join(map(str, missing))
            run.update(active=False, state="timed_out" if job.get("timed_out") else state,
                       ended_at=ended, end_reason=reason, stop_confirmed=confirmed,
                       stop_error=job.get("error") if run.get("scan_error") and not confirmed else None,
                       start_refused=job.get("start_refused") is True,
                       failure_stage=job.get("failure_stage"), feedback_fault=job.get("feedback_fault"),
                       duration_s=elapsed if run["started_at"] else None)
            self.message = reason
            self._append_run_event({"event": "run_end", "reason": reason, "at": ended,
                                    "state": run["state"], "stop_confirmed": confirmed,
                                    "stop_error": run["stop_error"],
                                    "feedback_fault": run["feedback_fault"], "last_volume_ml": run.get("last_volume_ml")})

    def _maybe_auto_background(self):
        with self.lock:
            settings = copy.deepcopy(self.settings)
            run = copy.deepcopy(self.run)
        if (not settings["backgrounds"]["auto"] or (run and run.get("active"))
                or self._baseline_pending() or self._auto_baseline_active()):
            return
        motor = self.motor.snapshot()
        if (motor.get("busy") or motor.get("estop_latched")
                or (self.position_motion or {}).get("state") in ("moving", "pausing", "paused")):
            return
        long_id = motor.get("long_id") or 1
        axis = next((item for item in motor.get("axes", []) if item.get("id") == long_id), None)
        if not axis or not axis.get("anchored") or not _finite(axis.get("position_mm")):
            return
        position = float(axis["position_mm"])
        if self._manual_background and self._manual_background[:2] == (motor.get("session"), round(position, 2)):
            return
        self._manual_background = None
        candidates = [item for item in settings["backgrounds"]["items"]
                      if abs(item["position_mm"] - position) <= settings["backgrounds"]["tolerance_mm"]]
        if not candidates:
            return
        nearest = min(candidates, key=lambda item: abs(item["position_mm"] - position))
        history_id = nearest["history_id"]
        spectrometer = self.spectrometer.snapshot()
        if not spectrometer.get("connected"):
            return
        if spectrometer.get("active_history") == history_id:
            self._last_auto_id = history_id
            return
        if time.monotonic() - self._last_auto_at < 5.0:
            return
        available = {entry["id"]: entry for entry in spectrometer.get("history", [])}
        if history_id not in available:
            return
        try:
            command = {"op": "history_load", "id": history_id}
            if available[history_id].get("reference"):
                command["strict_reference"] = True
            self.spectrometer.command(command)
        except (ValueError, RuntimeError):
            return
        self._last_auto_at = time.monotonic()
        self._last_auto_id = history_id
        self._last_auto_position = position
        with self.lock:
            self.message = f"已按长轴位置 {position:.2f} mm 自动载入背景：{nearest['name']}"

    def _maybe_auto_record(self):
        with self.lock:
            run = self.run
            settings = copy.deepcopy(self.settings)
            if run and run.get("sequence"):
                if run["state"] == "running" and not run["sequence"].get("scan_long"):
                    try:
                        self.record_point(source="sequence")
                    except ValueError:
                        pass  # A missing/outdated frame is never replaced with an earlier sample.
                return
        if not run or run.get("state") != "running" or settings["run"]["auto_record_s"] <= 0:
            return
        if time.monotonic() - self._last_auto_record_at < settings["run"]["auto_record_s"]:
            return
        state = self.snapshot()
        if not (state.get("run") or {}).get("fixed_point_ready"):
            return
        try:
            self.record_point(source="auto")
            self._last_auto_record_at = time.monotonic()
        except (ValueError, OSError):
            pass

    def snapshot(self, *, scan_capture=None):
        with self.lock:
            motor = self.motor.snapshot()
            self._finish_finished_run(motor)
            self._update_position_motion(motor)
            settings = copy.deepcopy(self.settings)
            run = copy.deepcopy(self.run)
            sequence_plan = sequence_error = None
            if run and run["active"] and run.get("sequence"):
                sequence_plan = run["sequence"]
            elif settings["run"]["three_speeds"]:
                try:
                    sequence_plan = self._sequence_plan(settings, motor)
                    if motor.get("connected") and motor.get("configured"):
                        _pump_items(settings, motor, sequence_plan)
                except ValueError as exc:
                    sequence_error = str(exc)
            position_motion = copy.deepcopy(self.position_motion)
            baseline_capture = copy.deepcopy(self.baseline_capture)
            auto_baseline = copy.deepcopy(self.auto_baseline)
            manual_background = self._manual_background
            message = self.message
            error = self.error
        spectrometer = self.spectrometer.snapshot()
        if scan_capture is not None:
            spectrometer.update(scan_capture)
        aliases = settings.get("history_names", {})
        for entry in spectrometer.get("history", []):
            if entry.get("id") in aliases:
                entry["name"] = aliases[entry["id"]]
        metrics = None
        metric_error = None
        background = self._background_state(motor, spectrometer, settings)
        position = background["position_mm"]
        explicitly_selected = position is not None and manual_background == (
            motor.get("session"), round(position, 2), background["active_id"])
        reference_positions = [item["position_mm"] for item in settings["backgrounds"]["items"]
                               if item["history_id"] == background["active_id"]]
        if (auto_baseline or {}).get("active"):
            background["position_warning"] = "正在标定清水基线，暂停样品反演"
        elif (run or {}).get("active") and (run.get("sequence") or {}).get("scan_long"):
            scan = run["scan_work"]
            board = (motor.get("pump") or {}).get("scan") or {}
            if (scan["state"] != "sampling" or board.get("state") != "held"
                    or board.get("token") != scan.get("token") or background["active_id"] != scan.get("history_id")):
                background["position_warning"] = "长轴定位或切换基线中，暂停位置相关反演"
        elif ((auto_baseline or {}).get("state") in ("failed", "cancelled") and not explicitly_selected
              and background["active_id"] in auto_baseline["attempted_history_ids"]):
            background["position_warning"] = "当前基线来自未完成的自动标定，尚未绑定；请为当前位置重新选择基线"
        elif position_motion and position_motion["kind"] == "long" and position_motion["state"] in ("moving", "pausing"):
            background["position_warning"] = "长轴定位中，暂停位置相关的归一化与反演"
        elif reference_positions and not explicitly_selected:
            if position is None:
                background["position_warning"] = "基线仍已载入；长轴位置未确认，暂不能按位置校验基线"
            elif not any(abs(p - position) <= background["tolerance_mm"] for p in reference_positions):
                background["position_warning"] = "当前长轴位置与已载入基线不同，请载入该位置已保存的基线"
        try:
            if background.get("position_warning"):
                raise ValueError(background["position_warning"])
            metrics = ph_calibration.absorbance_metrics(
                spectrometer.get("record"), settings["ph_calibration"], settings["ph_windows"])
            if metrics.get("ph") is not None:
                reaction = equilibrium.calc(metrics["ph"], settings["reaction"])
                metrics.update({
                    "alpha": reaction.get("alpha") if _finite(reaction.get("alpha")) else None,
                    "residual": reaction.get("residual") if _finite(reaction.get("residual")) else None,
                    "reaction_valid": reaction.get("valid"), "reaction_error": reaction.get("error"),
                    "nh4": reaction.get("nh4") if _finite(reaction.get("nh4")) else None,
                    "hco3": reaction.get("hco3") if _finite(reaction.get("hco3")) else None,
                })
        except (ValueError, TypeError, KeyError) as exc:
            metric_error = str(exc)
        long_id = motor.get("long_id") or 1
        long_axis = next((item for item in motor.get("axes", []) if item.get("id") == long_id), None)
        run_state = self._run_state(motor, settings, run, metrics)
        tubing = settings["tubing"]
        capillary_volume = math.pi * (tubing["capillary_id_mm"] / 2) ** 2 * tubing["capillary_length_mm"]
        tube_warning = None
        if tubing["capillary_length_mm"] and tubing["spectrometer_position_mm"] > tubing["capillary_length_mm"]:
            tube_warning = "光谱仪位置超过毛细管长度；请确认位置/前长度参数。"
        result = {
            "app": "enzyflow-platform",
            "demo": self.demo,
            "now": time.time(),
            "message": message,
            "error": error,
            "settings": settings,
            "motor": motor,
            "spectrometer": spectrometer,
            "long_axis": long_axis,
            "metrics": metrics,
            "metrics_error": metric_error,
            "background": background,
            "run": run_state,
            "sequence_plan": sequence_plan,
            "sequence_error": sequence_error,
            "pump_limits": _pump_limits(settings, motor),
            "position_motion": position_motion,
            "baseline_capture": baseline_capture,
            "auto_baseline": auto_baseline,
            "detection_volume_ul": detection_volume_ul(settings),
            "capillary_volume_ul": capillary_volume,
            "tube_warning": tube_warning,
            "migration": self._migration_summary(),
            "fixed_points": self._fixed_points(settings),
        }
        return json_safe(result)

    def _migration_summary(self):
        try:
            value = json.loads(self.migration_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(value, dict):
            return None
        counts = value.get("counts") if isinstance(value.get("counts"), dict) else {}
        return {
            "migrated_at": value.get("migrated_at"),
            "legacy_root": value.get("legacy_root"),
            "counts": counts,
        }

    def _background_state(self, motor, spectrometer, settings):
        long_id = motor.get("long_id") or 1
        axis = next((item for item in motor.get("axes", []) if item.get("id") == long_id), None)
        position = axis.get("position_mm") if axis and axis.get("anchored") else None
        items = settings["backgrounds"]["items"]
        nearest = None
        if _finite(position):
            candidates = [item for item in items
                          if abs(item["position_mm"] - position) <= settings["backgrounds"]["tolerance_mm"]]
            if candidates:
                nearest = min(candidates, key=lambda item: abs(item["position_mm"] - position))
        active = spectrometer.get("active_history")
        active_entry = next((entry for entry in spectrometer.get("history", []) if entry.get("id") == active), None)
        mapped = next((item for item in items if item.get("history_id") == active), None)
        return {
            "auto": settings["backgrounds"]["auto"],
            "tolerance_mm": settings["backgrounds"]["tolerance_mm"],
            "position_mm": position if _finite(position) else None,
            "nearest": nearest,
            "active_id": active,
            "active_name": (active_entry or {}).get("name") or (mapped or {}).get("name") or active,
            "mapped_position_mm": (mapped or {}).get("position_mm"),
        }

    def _fixed_points(self, settings):
        detection = detection_volume_ul(settings)
        points = []
        for index, speed in enumerate(settings["speeds"]):
            residence_min = detection / (speed * 1000.0)
            points.append({
                "index": index, "speed_ml_min": speed,
                "residence_min": residence_min, "residence_s": residence_min * 60,
                "detection_volume_ul": detection,
                "selected": index == settings["selected_speed"],
            })
        return points

    def _run_state(self, motor, settings, run, metrics):
        if not run:
            return None
        job = motor.get("job") or {}
        members = job.get("members") if job.get("id") == run["motor_job_id"] else None
        segment_volume = sum(member.get("volume_ml", 0) or 0 for member in members) if members else run.get("last_segment_volume_ml", 0.0)
        volume = run.get("last_volume_ml")
        if members and run["state"] in ("running", "pausing", "stopping"):
            volume = run["volume_before_ml"] + segment_volume
        if run["state"] == "running":
            flow = sum(member.get("flow_ml_min", 0) or 0 for member in (members or []))
        else:
            flow = 0 if run.get("stop_confirmed") else None
        detection = run["detection_volume_ul"]
        residence_min = detection / (run["speed_ml_min"] * 1000.0)
        elapsed = run.get("duration_s")
        if run["active"] and run["started_at"]:
            elapsed = run["elapsed_before_s"]
            if run.get("segment_started_at"):
                elapsed += max(0.0, time.time() - run["segment_started_at"])
        fixed_ready = segment_volume * 1000.0 >= detection and run["state"] in ("running", "done")
        fixed_message = ("固定检测点已到达" if fixed_ready else
                         "续推后尚未重新推出检测点体积" if run["resume_count"] else "尚未推出检测点体积")
        if run.get("sequence"):
            feedback = run.get("sequence_feedback")
            phase = self._sequence_phase(run, motor, time.monotonic())
            fixed_ready = bool(phase and feedback and phase[0] == feedback["index"]
                               and feedback.get("ready_at") is not None)
            fixed_message = (f"第 {phase[0]+1} 档 · " + ("等待有效光谱 / 采样中" if fixed_ready else "等待稳定和冲洗")
                             if phase else "等待两轴同档反馈")
            residence_min = run["sequence"]["stages"][phase[0]]["reaction_time_s"] / 60 if phase else None
        work = run.get("scan_work")
        scan_message = None
        if work:
            step = work["step"]
            scan_message = (f"已记录 {len(run['points'])}/{9*SCAN_POINT_SAMPLES} 条数据，等待注射完成" if work["state"] == "done" else
                            f"第 {step//3+1} 档，第 {step%3+1} 点 · " + {
                                "ready": "等待同档稳定和冲洗", "moving": f"长轴定位至 {work.get('target_mm')} mm",
                                "waiting_flush": "长轴已锁定，等待稳定和冲洗",
                                "sampling": f"长轴锁定，已记录 {work.get('samples', 0)}/{SCAN_POINT_SAMPLES} 条（每条 {SCAN_AVERAGE_FRAMES} 帧平均）",
                                "releasing": "采样已记录，等待解除位置锁定",
                            }[work["state"]])
        return {
            **copy.deepcopy(run),
            "elapsed_s": elapsed,
            "startup_wait_s": max(0.0, (run.get("segment_ack_at") or run.get("ended_at") or time.time())
                                  - run["segment_requested_at"]),
            "can_pause": not run.get("sequence") and run["state"] == "running" and "stop_preserve" in motor.get("capabilities", []),
            "can_resume": run["state"] == "paused" and not run.get("resume_block_reason"),
            "volume_pushed_ml": volume,
            "flow_ml_min": flow,
            "detection_volume_ul": detection,
            "residence_min": residence_min if _finite(residence_min) else None,
            "residence_s": residence_min * 60 if _finite(residence_min) else None,
            "fixed_point_ready": bool(fixed_ready),
            "fixed_point_message": fixed_message,
            "scan_message": scan_message,
            "current_alpha": (metrics or {}).get("alpha"),
            "current_ph": (metrics or {}).get("ph"),
            "points": copy.deepcopy(run.get("points", [])),
        }

    @staticmethod
    def _sequence_phase(run, motor, now):
        job = motor.get("job") or {}
        stamp = job.get("feedback_monotonic_s")
        axis = next((a for a in motor["axes"] if a["id"] == motor["long_id"]), {})
        position = axis.get("position_mm")
        if (job.get("id") != run["motor_job_id"] or job.get("state") != "running"
                or not motor["connected"] or motor["estop_latched"] or motor["session"] != run["session"]
                or not axis.get("anchored") or not _finite(position)
                or (not run["sequence"].get("scan_long") and abs(position - run["sequence"]["long_position_mm"]) > 0.01)
                or not _finite(stamp) or not 0 <= now - stamp <= 2):
            return None
        members = {m["axis"]: m for m in job.get("members", [])}
        result = []
        for item in run["original_items"]:
            member = members.get(item["axis"], {})
            index, volume, rate = (member.get(key) for key in ("phase", "volume_ml", "flow_ml_min"))
            if (type(index) is not int or not 0 <= index < 3 or not _finite(volume) or volume < 0
                    or not _finite(rate) or not math.isclose(rate, item["segments"][index]["flow_ml_min"], rel_tol=1e-6)):
                return None
            result.append((index, volume, rate))
        if len(result) == 2 and result[0][0] == result[1][0]:
            return result[0][0], result, stamp
        return None

    def _update_sequence_feedback(self, run, motor, now):
        phase = self._sequence_phase(run, motor, now)
        if phase is None:
            run["sequence_feedback"] = None
            return
        index, members, stamp = phase
        progress = run["sequence_feedback"]
        if not progress or progress["index"] != index or stamp - progress["last_seen"] > 2.5:
            run["sequence_feedback"] = {"index": index, "started": stamp, "last_seen": stamp}
            return
        progress["last_seen"] = stamp
        stage = run["sequence"]["stages"][index]
        if stamp - progress["started"] < stage["stabilize_s"]:
            return
        if "flush_start_ml" not in progress:
            progress.update(flush_start_ml=[m[1] for m in members], flush_start_at=stamp)
        flush_s = stage["pre_flush_s"] + stage["capillary_flush_s"]
        if (stamp - progress["flush_start_at"] >= flush_s and all(
                m[1] - start >= m[2] * flush_s / 60 for m, start in zip(members, progress["flush_start_ml"]))):
            progress.setdefault("ready_at", stamp)

    def _sequence_plan(self, settings, motor):
        """Reuse the reviewed nominal position for encoder jitter, not a new move."""
        axis = self._long_axis(motor) or {}
        position = axis.get("position_mm")
        if not motor.get("connected") or not axis.get("anchored") or not _finite(position):
            self._sequence_review = None
            return three_speed_plan(settings, motor)
        binding = (motor.get("session"), axis["id"], axis.get("lead_mm"), axis.get("forward_sign"),
                   (motor.get("job") or {}).get("id"))
        prior = self._sequence_review
        if prior is None or prior[0] != binding or abs(position-prior[1]) > SEQUENCE_REVIEW_DRIFT_MM:
            self._sequence_review = (binding, position)
        return three_speed_plan(settings, motor, review_position=self._sequence_review[1])

    def _update_run_scan(self, run, motor):
        work = run["scan_work"]
        if work["state"] == "done":
            return
        now = time.monotonic()
        board = (motor.get("pump") or {}).get("scan") or {}
        phase = self._sequence_phase(run, motor, now)
        index, point_index = divmod(work["step"], 3)
        stage = run["sequence"]["stages"][index]
        point = stage["scan_steps"][point_index]
        token = work["step"] + 1
        epoch = board.get("hold_epoch", 0)
        same_point = board.get("token") == token and board.get("phase") == index
        reseated = work["state"] == "sampling" and same_point and epoch != work.get("hold_epoch", 0)
        if reseated:
            work["deadline"] = work["settle_retry_deadline"]
            work["last_blocker"] = "长轴发生轻微回弹，等待重新停稳后的新光谱"
        connected, capture = self.spectrometer.scan_snapshot()
        if not connected:
            raise ValueError("三点扫描期间光谱仪断开")
        frame_cutoff = work.get("deadline")
        step_timeout = frame_cutoff
        if frame_cutoff is not None and work["state"] == "sampling":
            # The frame must be acquired inside the window, but the board
            # heartbeat that brackets it can arrive just after the window.
            step_timeout += SCAN_CONFIRM_GRACE_S
        if step_timeout is not None and now >= step_timeout:
            detail = {
                "moving": "未收到长轴到位且停稳的回执",
                "waiting_flush": "长轴已停稳，但未确认短轴稳定和冲洗完成",
                "sampling": work.get("last_blocker") or "未取得新光谱或采样后停稳回执",
                "releasing": "采样已保存，但未收到长轴采样解锁回执",
            }[work["state"]]
            raise ValueError(f"第 {index+1} 档 {point['target_mm']} mm：{detail}")
        if work["state"] == "releasing":
            if not board and (motor["job"].get("scan_receipt") or {}).get("release") == token:
                advance = token % 3 == 0
                if advance:
                    command = {"finish_scan": True} if token == 9 else {"next_phase": index + 1}
                    self._motor_command("pump_scan", {"job_id": run["motor_job_id"], "scan": command})
                work.clear()
                if token == 9:
                    work.update(step=token, state="done")
                elif advance:
                    next_point = run["sequence"]["stages"][index+1]["scan_steps"][0]
                    work.update(step=token, state="moving", token=token+1, target_mm=next_point["target_mm"],
                                deadline=now + next_point["move_s"])
                else:
                    work.update(step=token, state="ready")
            return
        if phase and phase[0] > index:
            raise ValueError(f"第 {index+1} 档在 {point['target_mm']} mm 采样完成前已切换")
        feedback = run.get("sequence_feedback") or {}
        ready_to_sample = feedback.get("index") == index and feedback.get("ready_at") is not None
        if work["state"] == "ready":
            if not phase or phase[0] != index or board or (point_index and not ready_to_sample):
                return
            board_members = {member["axis"]: member for member in motor["job"]["members"]}
            for item, (_, volume, flow) in zip(run["original_items"], phase[1]):
                phases = board_members[item["axis"]].get("phases")
                end = phases[index][0] if phases else sum(seg["distance_mm"] for seg in item["segments"][:index+1])
                if ((end * run["area_mm2"] / 1000 - volume) * 60 / flow
                        < point["move_s"] + point["sample_s"] + SCAN_CONFIRM_GRACE_S + 1):
                    raise ValueError("当前流量档剩余行程不足以完成长轴定位及采样")
            self._motor_command("pump_scan", {"job_id": run["motor_job_id"], "scan": {
                "target_mm": point["target_mm"], "phase": index, "token": token}})
            work.update(state="moving", token=token, target_mm=point["target_mm"], deadline=now + point["move_s"])
            return
        if not phase or phase[0] != index or not same_point:
            if work["state"] == "sampling":
                work["last_blocker"] = "未收到同一档位和测点的停稳反馈，不能确认采样"
            return
        if board.get("state") != "held":
            return
        axis = self._long_axis(motor)
        if abs(axis["position_mm"] - point["target_mm"]) > 0.10:
            raise ValueError("长轴停稳回执未处在指定测点")
        if not ready_to_sample:
            if work["state"] == "moving":
                limit = stage["stabilize_s"] + stage["pre_flush_s"] + stage["capillary_flush_s"] + 5
                work.update(state="waiting_flush", deadline=now+limit)
            return
        if work["state"] in ("moving", "waiting_flush") or reseated:
            capture_token = uuid.uuid4().hex
            if not reseated:
                work.update(samples=0, deadline=now + point["sample_s"],
                            settle_retry_deadline=now + point["sample_s"] + 2)
            self.spectrometer.command({"op": "history_load", "id": point["history_id"],
                                       "strict_reference": True, "scan_token": capture_token,
                                       "scan_samples": point["sample_count"] - work["samples"]})
            work.update(state="sampling", history_id=point["history_id"], capture_token=capture_token,
                        locked_at=now, hold_epoch=epoch, capture_start=work["samples"])
            return
        work["last_blocker"] = f"采样窗口内未取得足够的 {SCAN_AVERAGE_FRAMES} 帧平均光谱"
        if not capture or capture["token"] != work["capture_token"]:
            return
        # Confirm the full average with a same-phase heartbeat after its last frame.
        pending = capture["samples"][work["samples"] - work["capture_start"]:]
        for sample in pending:
            record = sample["record"]
            stamp = sample["frame_monotonic_s"]
            if (record.get("scan_expected_history_id") != point["history_id"]
                    or record.get("stats", {}).get("buffer_len") != SCAN_AVERAGE_FRAMES
                    or not _finite(stamp) or not max(work["locked_at"], work.get("last_frame_s", 0)) < stamp <= frame_cutoff):
                return
            if phase[2] < stamp:
                work["last_blocker"] = "已取得平均光谱，但未收到采样后的停稳回执"
                return
            state = self.snapshot(scan_capture=sample)
            self.record_point(source="sequence_scan", scan_sample=(state, phase, point))
            work.update(samples=work["samples"]+1, last_frame_s=stamp)
            if work["samples"] == point["sample_count"]:
                self._motor_command("pump_scan", {"job_id": run["motor_job_id"], "scan": {"release": token}})
                work.update(state="releasing", deadline=now + 3)
                return

    def update_settings(self, update):
        with self.lock:
            update = update if isinstance(update, dict) else {}
            self._finish_finished_run()
            if self._auto_baseline_active() and "backgrounds" in update:
                raise ValueError("三点自动标定进行中，不能改动背景映射")
            if self.run and self.run.get("active") and any(
                    key in update for key in ("speeds", "selected_speed", "syringe", "run", "tubing", "reaction", "ph_calibration")):
                raise ValueError("请先结束本次注射，再更改运行参数")
            if (self.run or {}).get("active") and (self.run.get("sequence") or {}).get("scan_long") and any(
                    key in update for key in ("backgrounds", "ph_windows")):
                raise ValueError("扫描时不能更改测点基线或计算窗口")
            settings = normalize_settings(_deep_merge(self.settings, update))
            if "speeds" in update and max(settings["speeds"]) > MAX_TOTAL_FLOW_ML_MIN:
                raise ValueError(f"总流量最高为 {MAX_TOTAL_FLOW_ML_MIN:g} mL/min")
            self.settings = settings
            if isinstance(update.get("backgrounds"), dict) and update["backgrounds"].get("auto") is True:
                self._manual_background = None
            self._save_settings()
        return self.snapshot()

    def set_speed(self, index):
        if index not in (0, 1, 2) or isinstance(index, bool):
            raise ValueError("推进速度选择无效")
        run = self.run
        if run and run.get("active"):
            raise ValueError("运行中不能切换速度；请先停止注射")
        with self.lock:
            self.settings["selected_speed"] = int(index)
            self._save_settings()
        return self.snapshot()

    def add_background(self, position_mm, history_id):
        position = _number(position_mm, "背景位置", low=0, high=100000)
        if not isinstance(history_id, str) or not history_id:
            raise ValueError("请选择历史背景记录")
        spectrometer = self.spectrometer.snapshot()
        entry = next((item for item in spectrometer.get("history", []) if item.get("id") == history_id), None)
        if entry is None:
            raise ValueError("所选记录不在当前光谱仪历史列表中")
        display_name = self.settings.get("history_names", {}).get(history_id) or entry.get("name") or history_id
        with self.lock:
            if self._auto_baseline_active():
                raise ValueError("三点自动标定进行中，不能改动背景映射")
            items = [item for item in self.settings["backgrounds"]["items"]
                     if not (abs(item["position_mm"] - position) < 1e-9 and item["history_id"] == history_id)]
            items.append({"position_mm": position, "history_id": history_id,
                          "name": display_name})
            items.sort(key=lambda item: (item["position_mm"], item["name"]))
            self.settings["backgrounds"]["items"] = items
            self._save_settings()
        return self.snapshot()

    def remove_background(self, index=None, history_id=None, position_mm=None):
        with self.lock:
            if self._auto_baseline_active():
                raise ValueError("三点自动标定进行中，不能改动背景映射")
            items = self.settings["backgrounds"]["items"]
            if index is not None:
                if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(items):
                    raise ValueError("背景映射序号无效")
                items.pop(index)
            else:
                before = len(items)
                items[:] = [item for item in items
                            if not ((history_id is None or item["history_id"] == history_id)
                                    and (position_mm is None or abs(item["position_mm"] - position_mm) < 1e-9))]
                if len(items) == before:
                    raise ValueError("没有找到对应的背景映射")
            self._save_settings()
        return self.snapshot()

    def rename_history(self, history_id, name):
        if not isinstance(history_id, str) or not history_id:
            raise ValueError("请选择历史记录")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise ValueError("显示名称须为 1–80 个字符")
        spectrometer = self.spectrometer.snapshot()
        if not any(entry.get("id") == history_id for entry in spectrometer.get("history", [])):
            raise ValueError("所选历史记录不在当前列表中")
        with self.lock:
            self.settings.setdefault("history_names", {})[history_id] = name.strip()
            for item in self.settings["backgrounds"]["items"]:
                if item.get("history_id") == history_id:
                    item["name"] = name.strip()
            self._save_settings()
        return self.snapshot()

    def rename_background(self, index, name):
        if not isinstance(index, int) or isinstance(index, bool):
            raise ValueError("背景映射序号无效")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            raise ValueError("背景名称须为 1–80 个字符")
        with self.lock:
            items = self.settings["backgrounds"]["items"]
            if self._auto_baseline_active():
                raise ValueError("三点自动标定进行中，不能改动背景映射")
            if not 0 <= index < len(items):
                raise ValueError("背景映射序号无效")
            items[index]["name"] = name.strip()
            self._save_settings()
        return self.snapshot()

    def select_background(self, history_id, normalization=False):
        if not isinstance(history_id, str):
            raise ValueError("请选择历史背景记录")
        with self.lock:
            motor = self.motor.snapshot()
            if motor.get("busy"):
                raise ValueError("电机任务进行中，不能切换背景")
            if normalization and not any(entry.get("id") == history_id and entry.get("reference")
                                         for entry in self.spectrometer.snapshot().get("history", [])):
                raise ValueError("请选择包含空白 I₀ 的历史归一化文件")
            self.spectrometer_command({"op": "history_load", "id": history_id, "strict_reference": normalization})
            axis = self._long_axis(motor)
            if axis and axis.get("anchored") and _finite(axis.get("position_mm")):
                self._manual_background = (motor.get("session"), round(axis["position_mm"], 2), history_id)
        return {"ok": True, "accepted": True}

    @staticmethod
    def _long_axis(motor):
        return next((axis for axis in motor["axes"] if axis["id"] == motor.get("long_id")), None)

    def _baseline_pending(self):
        return (self.baseline_capture or {}).get("state") == "collecting"

    def _auto_baseline_active(self):
        return bool((self.auto_baseline or {}).get("active"))

    def capture_baseline(self, name, confirmed):
        if confirmed is not True or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ValueError("请填写新基线名称，并确认当前为空白光路、无样品")
        with self.lock:
            motor = self.motor.snapshot()
            axis = self._long_axis(motor)
            if (not motor.get("connected") or not motor.get("configured") or motor.get("busy")
                    or motor.get("estop_latched") or not axis or not axis.get("anchored")):
                raise ValueError("请先将长轴定位并确认停稳、位置基准有效")
            self._begin_baseline_capture(name.strip(), motor, axis)
        return {"ok": True, "accepted": True}

    def _begin_baseline_capture(self, name, motor, axis, *, series=False):
        token = uuid.uuid4().hex
        self.spectrometer_command({"op": "halogen_capture", "confirmed": True,
                                   "new_baseline_name": name, "capture_id": token}, managed=series)
        self.baseline_capture = {"id": token, "name": name, "state": "collecting", "series": series,
                                 "session": motor["session"], "axis": axis["id"],
                                 "position_mm": axis["position_mm"]}
        self._baseline_deadline = time.monotonic() + 60

    def _update_baseline_capture(self, motor, spectrum):
        capture = self.baseline_capture
        feedback = spectrum.get("halogen_capture") or {}
        axis = self._long_axis(motor)
        if (not motor.get("connected") or motor.get("session") != capture["session"]
                or motor.get("busy") or motor.get("estop_latched") or not axis or not axis.get("anchored")
                or axis["id"] != capture["axis"] or abs(axis["position_mm"] - capture["position_mm"]) > 0.01):
            self._cancel_baseline("长轴位置或连接发生变化；不会绑定本次基线")
        elif not spectrum.get("connected"):
            capture.update(state="failed", message="光谱仪已断开，未绑定本次基线")
        elif feedback.get("capture_id") == capture["id"] and feedback.get("status") == "error":
            capture.update(state="failed", message=feedback.get("message") or "未能采集空白 I₀")
        elif feedback.get("capture_id") == capture["id"] and feedback.get("status") == "ready":
            history_id = feedback.get("history_id")
            if not history_id:
                capture.update(state="failed", message="没有收到新归一化文件标识")
                return
            if capture["series"]:
                capture.update(state="done", history_id=history_id, message="已保存，等待三点完成后绑定")
            else:
                self._bind_baseline_points([{**capture, "history_id": history_id}], tolerance=0.01)
                capture.update(state="done", history_id=history_id, message="已保存新归一化文件并绑定当前位置")
                self._manual_background = (motor["session"], round(axis["position_mm"], 2), history_id)
        elif time.monotonic() >= self._baseline_deadline:
            self._cancel_baseline("未在 60 秒内收到基线结果；本次不绑定")

    def _cancel_baseline(self, message):
        self.baseline_capture.update(state="failed", message=message)
        try:
            self.spectrometer.command({"op": "halogen_cancel", "capture_id": self.baseline_capture["id"]})
        except (ValueError, RuntimeError):
            pass  # A disconnected camera cannot finish the pending capture.

    def _bind_baseline_points(self, points, *, tolerance):
        previous = self.settings
        candidate = copy.deepcopy(previous)
        items = [item for item in candidate["backgrounds"]["items"] if all(
            abs(item["position_mm"] - point["position_mm"]) > tolerance + 1e-9 for point in points)]
        for point in points:
            items.append({key: point[key] for key in ("position_mm", "history_id", "name")})
            candidate["history_names"][point["history_id"]] = point["name"]
        candidate["backgrounds"]["items"] = sorted(items, key=lambda item: item["position_mm"])
        self.settings = candidate
        try:
            self._save_settings()
        except OSError:
            self.settings = previous
            raise

    @staticmethod
    def _baseline_optics(spectrum, *, require_fresh_frame=True):
        if not spectrum.get("connected"):
            raise ValueError("光谱仪已断开")
        if require_fresh_frame and (spectrum.get("age_ms") or 0) > BASELINE_MAX_FRAME_AGE_MS:
            raise ValueError("光谱仪没有新光谱")
        roi = spectrum.get("roi_selection") or {}
        dark = spectrum.get("dark") or {}
        stats = (spectrum.get("record") or {}).get("stats") or {}
        metadata = dark.get("metadata") or {}
        if not roi.get("ready") or roi.get("scanning") or dark.get("status") != "ready" or not stats.get("dark_corrected"):
            raise ValueError("请先确定采样范围并应用匹配的暗场")
        if (metadata.get("controls") or {}).get("auto_exposure") != 1 or stats.get("zero_reference"):
            raise ValueError("自动标定需要手动曝光且未启用样品零参考")
        if not metadata.get("id") or spectrum.get("recording"):
            raise ValueError("请先结束连续记录并确认暗场")
        return ((spectrum.get("device") or {}).get("by_id"), metadata["id"],
                (spectrum.get("wavelength_calibration") or {}).get("id"))

    def start_auto_baseline(self, water_confirmed, path_confirmed):
        if water_confirmed is not True or path_confirmed is not True:
            raise ValueError("请确认清水已通入并置换样品，同时确认长轴三点移动及返回路径安全")
        with self.lock:
            motor = self.motor.snapshot()
            self._finish_finished_run(motor)
            self._update_position_motion(motor)
            if (self._auto_baseline_active() or self._baseline_pending() or (self.run or {}).get("active")
                    or (self.position_motion or {}).get("state") in ("moving", "pausing", "paused")
                    or not motor.get("connected") or motor.get("busy") or not motor.get("configured")
                    or motor.get("estop_latched")):
                raise ValueError("请先结束当前操作并确认电机已连接、空闲且未锁定")
            axis = self._long_axis(motor)
            if (not axis or not axis.get("anchored") or axis.get("lead_mm") not in (2, 4)
                    or not _finite(axis.get("position_mm"))
                    or not all(axis["min_mm"] <= p <= axis["max_mm"] for p in (*BASELINE_POSITIONS, axis["position_mm"]))):
                raise ValueError("请先建立长轴位置基准并确认三个目标在安全行程内")
            spectrum = self.spectrometer.snapshot()
            if (spectrum.get("halogen_capture") or {}).get("status") in ("collecting", "saving"):
                raise ValueError("空白 I₀ 正在采集或保存，请等待完成")
            self.auto_baseline = {"active": True, "state": "moving", "index": 0, "points": [], "attempted_history_ids": [],
                                  "targets_mm": list(BASELINE_POSITIONS), "axis": axis["id"],
                                  "session": motor["session"], "optics": self._baseline_optics(spectrum)}
            try:
                self._move_auto_baseline(motor, axis)
            except (ValueError, OSError) as exc:
                self._end_auto_baseline(motor, "failed", str(exc))
                raise
        return self.snapshot()

    def _move_auto_baseline(self, motor, axis, *, returning=False):
        plan = self.auto_baseline
        target = BASELINE_POSITIONS[0 if returning else plan["index"]]
        rpm = default_position_rpm(motor["rpm_max"], BASELINE_LEGACY_RPM)
        self._queue_position(motor, "long", [{"axis": axis["id"], "target_mm": target, "rpm": rpm}])
        self._auto_baseline_deadline = time.monotonic() + 15 + (
            abs(axis["position_mm"] - target) * 90 / (rpm * axis["lead_mm"]))
        plan.update(state="returning" if returning else "moving", target_mm=target,
                    job_id=self.position_motion.get("job_id"),
                    message=f"三份基线已保存，长轴正在返回 {target} mm" if returning else f"正在定位长轴至 {target} mm")

    def _update_auto_baseline(self, motor, spectrum):
        plan = self.auto_baseline
        axis = self._long_axis(motor)
        target = plan["target_mm"]
        state = plan["state"]
        now = time.monotonic()
        try:
            if (not motor.get("connected") or motor.get("session") != plan["session"] or motor.get("estop_latched")
                    or not axis or axis["id"] != plan["axis"] or not axis.get("anchored")
                    or not _finite(axis.get("position_mm"))):
                raise ValueError("长轴连接或位置基准已改变")
            if now >= self._auto_baseline_deadline:
                raise ValueError(f"{target} mm 处的标定步骤超时")
            capture = self.baseline_capture or {}
            feedback = spectrum.get("halogen_capture") or {}
            saving = waiting_for_frame = False
            if state == "capturing" and capture.get("id") == feedback.get("capture_id"):
                saving = feedback.get("status") == "saving"
                saved_frame = feedback.get("frame_seq")
                current_frame = (spectrum.get("record") or {}).get("seq")
                waiting_for_frame = feedback.get("status") == "ready" and (
                    (spectrum.get("age_ms") or 0) > BASELINE_MAX_FRAME_AGE_MS
                    or (type(saved_frame) is int
                        and (type(current_frame) is not int or current_frame <= saved_frame)))
            if self._baseline_optics(spectrum, require_fresh_frame=not (saving or waiting_for_frame)) != plan["optics"]:
                raise ValueError("采样设备、暗场或波长标定已改变")
            position = axis["position_mm"]
            if state in ("moving", "returning"):
                motion = self.position_motion
                if not motion or motion.get("job_id") != plan["job_id"] or motion["state"] in ("failed", "cancelled"):
                    raise ValueError((motion or {}).get("message") or "未收到定位结果")
                if motion["state"] != "done" or motor.get("busy"):
                    return
                if abs(position - target) > BASELINE_TARGET_TOLERANCE_MM + 1e-9:
                    raise ValueError(f"长轴未到达 {target} mm")
                self._auto_baseline_settle_after = now + BASELINE_SETTLE_S
                self._auto_baseline_deadline = now + 10
                plan.update(state="return_settling" if state == "returning" else "settling",
                            actual_mm=position, feedback_ms=motor.get("last_feedback_ms"),
                            message=f"已到达 {target} mm，等待稳定及新的编码器读数")
            elif state in ("settling", "return_settling"):
                if motor.get("busy") or abs(position - plan["actual_mm"]) > 0.01:
                    raise ValueError("确认稳定期间长轴位置发生变化")
                feedback_ms = motor.get("last_feedback_ms")
                if now < self._auto_baseline_settle_after or type(feedback_ms) is not int or feedback_ms == plan["feedback_ms"]:
                    return
                if state == "return_settling":
                    self._bind_baseline_points(plan["points"], tolerance=BASELINE_TARGET_TOLERANCE_MM)
                    plan.update(active=False, state="done", actual_mm=position,
                                message=f"三点清水基线已全部保存并绑定，长轴已返回 {target} mm 并停稳")
                    return
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
                name = f"{stamp}_{target}mm"
                self._begin_baseline_capture(name, motor, axis, series=True)
                plan["attempted_history_ids"].append(f"saved:{name}.json")
                self._auto_baseline_deadline = self._baseline_deadline + 2
                plan.update(state="capturing", message=f"正在采集 {target} mm 的清水基线 I₀")
            elif state == "capturing":
                if motor.get("busy") or abs(position - target) > BASELINE_TARGET_TOLERANCE_MM + 1e-9:
                    raise ValueError("采集期间长轴偏离目标位置")
                if not capture or capture["state"] == "failed":
                    raise ValueError((capture or {}).get("message") or "没有采集结果")
                if saving or waiting_for_frame:
                    plan["message"] = (f"正在保存 {target} mm 的清水基线 I₀" if saving else
                                       f"{target} mm 基线已保存，等待光谱仪恢复出帧")
                    return
                if capture["state"] != "done":
                    return
                plan["points"].append({"position_mm": target, "actual_mm": capture["position_mm"],
                                       "history_id": capture["history_id"], "name": capture["name"]})
                if len(plan["points"]) == len(BASELINE_POSITIONS):
                    self._move_auto_baseline(motor, axis, returning=True)
                else:
                    plan["index"] += 1
                    self._move_auto_baseline(motor, axis)
        except (ValueError, OSError) as exc:
            self._end_auto_baseline(motor, "failed", str(exc))

    def _end_auto_baseline(self, motor, state, reason, *, stop_move=True):
        plan = self.auto_baseline
        if not plan or not plan["active"]:
            return
        plan.update(active=False, state=state, message=reason + "；不会绑定这批基线或继续移动")
        if self._baseline_pending() and self.baseline_capture["series"]:
            self._cancel_baseline(reason)
        job = motor.get("job") or {}
        if (stop_move and plan.get("job_id") and plan["job_id"] == job.get("id")
                and job.get("state") in ("queued", "starting", "running")):
            try:
                self.motor_command("stop", {"job_id": plan["job_id"]}, managed=True)
                plan["message"] += "；已请求停止长轴，等待反馈"
            except ValueError:
                plan["message"] += "；长轴停止未确认，请核查设备状态"

    def cancel_auto_baseline(self):
        with self.lock:
            if not self._auto_baseline_active():
                raise ValueError("没有可取消的自动标定")
            self._end_auto_baseline(self.motor.snapshot(), "cancelled", "已取消三点自动标定")
        return self.snapshot()

    def _update_position_motion(self, motor):
        plan = self.position_motion
        if not plan or plan["state"] not in ("moving", "pausing", "paused"):
            return
        job = motor.get("job") or {}
        anchors_valid = all(any(a["id"] == item["axis"] and a.get("anchored") for a in motor["axes"])
                            for item in plan["moves"])
        if (not motor.get("connected") or motor.get("session") != plan["session"]
                or motor.get("estop_latched") or job.get("id") != plan["job_id"]):
            plan.update(state="failed", message="定位任务或连接已变化，禁止继续")
        elif job["state"] == "done":
            plan.update(state="done", message="两短轴预加载已完成（48 mm）" if plan["kind"] == "preload" else "定位已完成")
        elif (plan["state"] in ("pausing", "paused") and job["state"] == "cancelled"
              and job.get("stop_confirmed") is True and anchors_valid
              and set(plan["active_axes"]).issubset(job.get("stopped_axis_ids", []))):
            plan.update(state="paused", message="停稳已确认；核对路径后可继续原目标")
        elif job["state"] in ("failed", "cancelled"):
            plan.update(state="failed", message=job.get("error") or "定位已终止，不能继续原任务")

    def position_command(self, op, body):
        with self.lock:
            if self._auto_baseline_active():
                raise ValueError("正在进行三点自动标定；请用「取消自动标定」停止")
            motor = self.motor.snapshot()
            self._finish_finished_run(motor)
            self._update_position_motion(motor)
            plan = self.position_motion
            if op == "position_pause":
                if not plan or plan["state"] != "moving":
                    raise ValueError("没有可暂停的定位任务")
                if plan["kind"] == "preload":
                    raise ValueError("预加载不支持暂停续跑；如需中断请用停止")
                self.motor_command("stop", {"job_id": plan["job_id"]}, managed=True)
                plan.update(state="pausing", message="正在等待板端确认停稳")
            elif op == "position_cancel":
                if not plan or plan["state"] != "paused":
                    raise ValueError("没有已暂停的定位任务")
                plan.update(state="cancelled", message="已取消剩余定位，不会继续移动")
            else:
                if (op not in ("position_start", "position_resume") or body.get("confirmed") is not True
                        or not motor.get("connected") or not motor.get("configured")
                        or motor.get("busy") or motor.get("estop_latched")
                        or self._baseline_pending() or (self.run and self.run["active"])):
                    raise ValueError("请确认运动路径、位置已标定且设备空闲")
                if op == "position_resume":
                    if not plan or plan["state"] != "paused":
                        raise ValueError("只有确认停稳的定位任务才能继续")
                    kind, moves = plan["kind"], plan["moves"]
                    if kind == "preload":
                        raise ValueError("预加载不支持续跑；请重新核对换液与管路后提交新任务")
                else:
                    if plan and plan["state"] in ("pausing", "paused"):
                        raise ValueError("请先继续或取消已暂停的定位任务")
                    kind = body.get("kind")
                    axes = [a for a in motor["axes"] if (a["id"] == motor["long_id"]) == (kind == "long")]
                    if kind == "short":
                        axes = [a for a in axes if type(body.get("axis")) is int and a["id"] == body["axis"]]
                    if kind not in ("long", "short", "shorts", "preload") or len(axes) != (2 if kind in ("shorts", "preload") else 1):
                        raise ValueError("定位轴选择无效")
                    if kind == "preload" and body.get("fluid_path_confirmed") is not True:
                        raise ValueError("请确认已经换液、两根注射器固定且管路畅通并能接收排液")
                    target = (PRELOAD_MM if kind == "preload" else 30 if kind == "shorts"
                              else _number(body.get("target_mm"), "目标位置"))
                    limit = motor["rpm_max"]
                    default_rpm = default_position_rpm(limit, 6)
                    rpm = PRELOAD_RPM if kind == "preload" else default_rpm if kind == "shorts" else body.get("rpm", default_rpm)
                    if type(rpm) is not int or not 3 <= rpm <= limit:
                        raise ValueError(f"定位速度须为 3–{limit} rpm 的整数")
                    moves = [{"axis": a["id"], "target_mm": target, "rpm": rpm} for a in axes]
                self._queue_position(motor, kind, moves)
        return self.snapshot()

    def _queue_position(self, motor, kind, moves):
        axes = {axis["id"]: axis for axis in motor["axes"]}
        remaining = []
        for item in moves:
            axis = axes[item["axis"]]
            target = item["target_mm"]
            lo, hi = axis["min_mm"], axis["max_mm"]
            pos = axis.get("position_mm")
            if not axis.get("anchored") or not _finite(pos) or not lo <= pos <= hi or not lo <= target <= hi:
                raise ValueError("目标与当前标定位置须在该轴安全行程内")
            approach = min(hi - 0.1, max(lo + 0.1, target))
            if min(abs(pos - target), abs(pos - approach)) >= 0.099999:
                remaining.append(item)
        plan = {"kind": kind, "moves": moves, "session": motor["session"]}
        if remaining:
            job_id = uuid.uuid4().hex
            action, args = ("move", remaining[0]) if len(remaining) == 1 else ("move_group", {"moves": remaining})
            self.motor_command(action, {**args, "request_id": job_id}, managed=True)
            self.position_motion = dict(plan, state="moving", job_id=job_id,
                                        active_axes=[item["axis"] for item in remaining], message="定位任务已提交")
            if kind == "long":
                self._manual_background = None
        else:
            self.position_motion = dict(plan, state="done", message="已在目标允许范围内，未发送运动")

    def motor_command(self, action, body=None, *, managed=False):
        with self.lock:
            if not managed and (action == "pump_scan" or
                                (action == "pump_start" and isinstance(body, dict) and body.get("scan_long"))):
                raise ValueError("长轴扫描只能从已确认的三档计划启动")
            automated = self._auto_baseline_active()
            if automated and not managed and action not in ("stop", "emergency_stop", "disconnect"):
                raise ValueError("正在进行三点自动标定；请先等待完成或取消")
            if self._baseline_pending() and action not in ("stop", "emergency_stop", "disconnect"):
                raise ValueError("正在采集位置基线，等待采集结束后再操作电机")
            paused = self.run and self.run["state"] in ("pausing", "paused")
            if paused and not managed and action not in ("stop", "emergency_stop", "disconnect"):
                raise ValueError("请先续推或结束已暂停的注射")
            result = self._motor_command(action, body)
            if not managed:
                if automated:
                    self._end_auto_baseline(self.motor.snapshot(), "cancelled", "外部停止操作中断了自动标定",
                                            stop_move=False)
                if paused:
                    self.run["pause_requested"] = False
                    if action in ("emergency_stop", "disconnect") and self.run["state"] == "paused":
                        self.run.update(active=False, state="cancelled", ended_at=time.time(),
                                        duration_s=self.run["elapsed_before_s"], stop_confirmed=False,
                                        end_reason="急停或断开连接，已取消续推")
                        self._append_run_event({"event": "run_end", "reason": self.run["end_reason"],
                                                "at": self.run["ended_at"], "state": "cancelled",
                                                "stop_confirmed": False})
                plan = self.position_motion
                if plan and plan["state"] in ("moving", "pausing", "paused") and action not in ("save_positions",):
                    plan.update(state="cancelled", message="已退出定位任务，不能继续")
                if self._baseline_pending():
                    self._cancel_baseline("电机操作打断采集；不会绑定基线")
            return result

    def _motor_command(self, action, body):
        if not isinstance(action, str):
            raise ValueError("电机操作无效")
        allowed = {"connect", "disconnect", "configure", "anchor", "restore_positions", "move", "jog",
                   "move_group", "pump_start", "pump_scan", "stop", "emergency_stop", "clear_estop",
                   "restore_drives", "save_positions", "lock"}
        if action not in allowed:
            raise ValueError("未知电机操作")
        payload = copy.deepcopy(body) if isinstance(body, dict) else {}
        payload["client_id"] = CLIENT_ID
        payload.setdefault("request_id", uuid.uuid4().hex)
        try:
            if action not in ("emergency_stop", "stop"):
                motor = self.motor.snapshot()
                if motor.get("owner") != CLIENT_ID:
                    self.motor.submit("claim", {"client_id": CLIENT_ID})
            reply = self.motor.submit(action, payload)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        return reply

    def spectrometer_command(self, body, *, managed=False):
        if not isinstance(body, dict) or not isinstance(body.get("op"), str):
            raise ValueError("光谱仪操作无效")
        command = copy.deepcopy(body)
        if command.get("op") == "connect" and isinstance(command.get("device"), dict):
            device = command["device"]
            command["device"] = {key: device.get(key) for key in ("vid_pid", "by_id", "name")}
        with self.lock:
            self._finish_finished_run()
            if self._auto_baseline_active() and not managed:
                raise ValueError("正在进行三点自动标定，不能更改光谱仪条件")
            if self._baseline_pending():
                raise ValueError("正在测量新基线，请等待完成")
            if self.run and self.run["active"] and command["op"] not in ("save", "absorbance_save", "record_stop"):
                raise ValueError("运行中不能修改光谱仪校准；请先停止注射")
            try:
                return self.spectrometer.command(command)
            except (ValueError, RuntimeError) as exc:
                raise ValueError(str(exc)) from exc

    def start_run(self, plan_id=None, confirmed=False, scan_long=False, *, mode=None):
        with self.lock:
            self._start_run(plan_id, confirmed, scan_long, mode=mode)
        return self.snapshot()

    def _start_run(self, plan_id=None, confirmed=False, scan_long=False, *, mode=None):
        motor = self.motor.snapshot()
        self._finish_finished_run(motor)
        self._update_position_motion(motor)
        if self.run and self.run.get("active"):
            raise ValueError("已有实验运行中")
        if self._auto_baseline_active():
            raise ValueError("请等待三点自动标定完成或取消后再注射")
        if (self.position_motion or {}).get("state") in ("moving", "pausing", "paused"):
            raise ValueError("请先完成或取消定位，再开始注射")
        if self._baseline_pending():
            raise ValueError("请等待当前位置的基线测量完成")
        settings = copy.deepcopy(self.settings)
        sequence_enabled = settings["run"]["three_speeds"]
        if ((mode is not None and mode != ("sequence" if sequence_enabled else "single"))
                or (plan_id is not None and not sequence_enabled)):
            raise ValueError("注射模式已变化，请重新选择和确认")
        if type(scan_long) is not bool or (scan_long and not settings["run"]["scan_long"]):
            raise ValueError("请在计划中启用长轴扫描并确认板端联锁")
        sequence = self._sequence_plan(settings, motor) if sequence_enabled else None
        if sequence and (confirmed is not True or plan_id != sequence["id"]):
            raise ValueError("计划已变化或未确认，请重新核对瀑布图")
        if sequence:
            optics = self.spectrometer.snapshot()
            if not optics.get("connected") or not _finite(optics.get("age_ms")) or optics["age_ms"] > 3000:
                raise ValueError("请先连接光谱仪并确认有实时光谱")
        if not motor.get("connected") or not motor.get("configured"):
            raise ValueError("请先在 Setup 连接并配置电机")
        if motor.get("job") and motor["job"].get("state") in ("running", "stopping"):
            raise ValueError("电机正在执行其他任务")
        axes = {axis["id"]: axis for axis in motor.get("axes", [])}
        long_id = motor.get("long_id") or 1
        if motor.get("long_id") not in axes or len(axes) != 3:
            raise ValueError("当前配置不是一根长轴加两根短轴")
        if any(not axis.get("anchored") or not _finite(axis.get("position_mm")) for axis in axes.values()):
            raise ValueError("请先在 Setup 重新实测并建立三轴位置基准")
        speed = settings["speeds"][settings["selected_speed"]]
        if sequence:
            speed = sequence["stages"][0]["speed_ml_min"]
            axis = axes[long_id]
            sequence["long_position_mm"] = axis["position_mm"]
            if not axis["min_mm"] <= axis["position_mm"] <= axis["max_mm"]:
                raise ValueError("请先将长轴置于安全范围内的固定检测位置")
        push_volume = sequence["volume_ml"] if sequence else settings["run"]["push_volume_ml"]
        area = SYRINGE_AREA_MM2
        items = _pump_items(settings, motor, sequence)
        detection = detection_volume_ul(settings)
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        requested_at = time.time()
        scan = bool(sequence and sequence["scan_long"])
        self.motor_command("pump_start", {"items": items, "confirmed": True, "request_id": run_id, "scan_long": scan},
                           managed=True)
        run = {
            "id": run_id, "motor_job_id": run_id, "active": True, "state": "queued",
            "requested_at": requested_at, "started_at": None,
            "segment_requested_at": requested_at, "segment_started_at": None,
            "session": motor["session"], "geometry": {i: (a["forward_sign"], a["lead_mm"]) for i, a in axes.items()},
            "original_items": items, "area_mm2": area, "elapsed_before_s": 0.0, "volume_before_ml": 0.0,
            "pause_requested": False, "resume_count": 0,
            "speed_index": settings["selected_speed"], "speed_ml_min": speed,
            "push_volume_ml": push_volume, "detection_volume_ul": detection,
            "points": [],
        }
        if sequence:
            run.update(sequence=sequence, sequence_feedback=None)
        if scan:
            run["scan_work"] = {"step": 0, "state": "ready"}
        self.run = run
        self.error = None
        self.message = "已提交，等待启动确认"
        self._append_run_event({"event": "run_requested", "at": requested_at,
                                "speed_ml_min": speed, "push_volume_ml": push_volume, "sequence": sequence})

    @staticmethod
    def _pump_pause_valid(run, motor, job):
        axes = {a["id"]: a for a in motor.get("axes", [])}
        stopped = set(job.get("stopped_axis_ids", []))
        return (motor.get("connected") and motor.get("session") == run["session"]
                and not motor.get("estop_latched") and not motor.get("busy")
                and job.get("id") == run["motor_job_id"] and job.get("kind") == "pump" and job.get("state") == "cancelled"
                and job.get("stop_confirmed") is True and set(run["geometry"]).issubset(stopped)
                and all(i in axes and axes[i].get("anchored") and _finite(axes[i].get("position_mm"))
                        and (axes[i]["forward_sign"], axes[i]["lead_mm"]) == geometry
                        and (not run.get("paused_positions")
                             or abs(axes[i]["position_mm"] - run["paused_positions"][i]) <= 0.005)
                        for i, geometry in run["geometry"].items()))

    @staticmethod
    def _remaining_pump_items(run, motor):
        axes = {a["id"]: a for a in motor["axes"]}
        delivered = 0.0
        items = []
        for original in run["original_items"]:
            ident = original["axis"]
            axis = axes[ident]
            start = run.get("origin_mm", {}).get(ident)
            if not _finite(start):
                raise ValueError(f"ID{ident} 缺少启动编码器位置，不能续推")
            direction = original["direction"]
            advanced = (axis["position_mm"] - start) * direction
            if advanced < -0.005:
                raise ValueError(f"ID{ident} 的停稳位置与推进方向不符，不能续推")
            advanced = max(0.0, advanced)
            segment = original["segments"][0]
            distance = segment["distance_mm"] - advanced
            remaining = original["remaining_mm"] - advanced
            room = (axis["max_mm"] - axis["position_mm"]) if direction > 0 else (axis["position_mm"] - axis["min_mm"])
            if distance < 0.5:
                raise ValueError(f"ID{ident} 剩余推进行程不足板端最小值 0.5 mm，请结束本次注射")
            if distance > min(remaining - 1, room - 0.5) + 1e-9:
                raise ValueError(f"ID{ident} 的剩余目标超出安全行程，不能续推")
            delivered += advanced * run["area_mm2"] / 1000
            items.append({"axis": ident, "direction": direction, "remaining_mm": remaining,
                          "segments": [{"distance_mm": distance, "flow_ml_min": segment["flow_ml_min"]}]})
        return items, delivered

    def pause_run(self):
        with self.lock:
            self._finish_finished_run()
            run = self.run
            if not run or run["state"] != "running":
                raise ValueError("只有收到启动确认的注射才能暂停")
            if run.get("sequence"):
                raise ValueError("三档连续注射不可暂停续推；如需中断，请结束注射")
            self.motor_command("stop", {"job_id": run["motor_job_id"], "job_kind": "pump"}, managed=True)
            run.update(state="pausing", pause_requested=True)
            self._append_run_event({"event": "run_pause_requested", "at": time.time()})
        return self.snapshot()

    def resume_run(self, confirmed):
        if confirmed is not True:
            raise ValueError("请确认管路未改动且两根注射器可以继续推进")
        with self.lock:
            motor = self.motor.snapshot()
            self._finish_finished_run(motor)
            run = self.run
            if not run or run["state"] != "paused" or not self._pump_pause_valid(run, motor, motor.get("job") or {}):
                raise ValueError("没有已确认停稳、可继续的注射")
            items, delivered = self._remaining_pump_items(run, motor)
            job_id = uuid.uuid4().hex
            requested_at = time.time()
            self.motor_command("pump_start", {"items": items, "confirmed": True, "request_id": job_id}, managed=True)
            run.update(state="queued", pause_requested=False, stop_confirmed=None, motor_job_id=job_id,
                       segment_requested_at=requested_at, segment_started_at=None, segment_ack_at=None,
                       paused_positions=None, volume_before_ml=delivered, last_segment_volume_ml=0.0,
                       last_volume_ml=delivered, resume_count=run["resume_count"]+1, remaining_volume_ml=None)
            self._append_run_event({"event": "run_resume_requested", "at": requested_at, "from_volume_ml": delivered})
        return self.snapshot()

    def stop_run(self):
        with self.lock:
            self._finish_finished_run()
            run = self.run
            if not run or not run["active"]:
                raise ValueError("当前没有实验运行")
            if run["state"] not in ("paused", "pausing", "stopping"):
                self.motor_command("stop", {}, managed=True)
            run["pause_requested"] = False
            self._append_run_event({"event": "run_stop_requested", "at": time.time()})
        return self.snapshot()

    def record_point(self, source="manual", *, scan_sample=None):
        with self.lock:
            run = self.run
            settings = copy.deepcopy(self.settings)
        if not run or run.get("state") not in ("running", "done"):
            raise ValueError("当前没有已确认推进且可记录的实验")
        state = scan_sample[0] if scan_sample is not None else self.snapshot()
        current = state.get("run") or {}
        if current.get("id") != run["id"] or current.get("state") not in ("running", "done"):
            raise ValueError("注射状态已变化，当前不能记录")
        stage = None
        scan_point = None
        if (run.get("sequence") or {}).get("scan_long"):
            if scan_sample is None or source != "sequence_scan":
                raise ValueError("扫描模式只能记录板端锁定期间的新光谱")
            _, phase, scan_point = scan_sample
            if time.monotonic() - state["spectrometer"]["frame_monotonic_s"] > 2.5:
                raise ValueError("未能及时确认采样期间的停稳状态")
            stage = run["sequence"]["stages"][phase[0]]
        elif run.get("sequence"):
            with self.lock:
                progress = run["sequence_feedback"]
                phase = self._sequence_phase(run, state["motor"], time.monotonic())
                frame = state["spectrometer"].get("frame_monotonic_s")
                if (source != "sequence" or not phase or not progress or phase[0] != progress["index"]
                        or progress.get("ready_at") is None or not _finite(frame)
                        or not state["spectrometer"].get("connected")
                        or not state["spectrometer"].get("record")
                        or not progress["ready_at"] < frame <= time.monotonic()
                        or time.monotonic() - frame > 2
                        or any(p["speed_index"] == phase[0] for p in run["points"])):
                    raise ValueError("三档模式仅自动记录冲洗完成后的新光谱，每档一点")
                stage = run["sequence"]["stages"][phase[0]]
                for item, (_, volume, rate) in zip(run["original_items"], phase[1]):
                    phase_end = sum(seg["distance_mm"] for seg in item["segments"][:phase[0] + 1])
                    remaining_ml = phase_end * run["area_mm2"] / 1000 - volume
                    # A heartbeat is not instantaneous: don't label a frame as
                    # this phase close to its encoder-driven transition.
                    if remaining_ml <= 0.025 * run["area_mm2"] / 1000 + rate * (time.monotonic() - phase[2] + 0.5) / 60:
                        raise ValueError("当前档位即将切换，不记录边界光谱")
        if run["resume_count"] and not current["fixed_point_ready"]:
            raise ValueError("请等续推后重新推出检测点体积，再记录固定点")
        metrics = state.get("metrics") or {}
        record = (state["spectrometer"].get("record") or {}) if stage else {}
        background_id = state.get("background", {}).get("active_id")
        quality_error = None
        if scan_point:
            background_id = record.get("scan_history_id")
            if background_id != scan_point["history_id"]:
                quality_error = record.get("scan_load_error") or "未应用该测点的清水基线"
            elif not (record.get("photometry") or {}).get("active"):
                quality_error = (record.get("photometry") or {}).get("message") or "光谱未完成归一化"
            if quality_error:
                metrics = {}
        ph_valid = bool(metrics.get("valid") and _finite(metrics.get("ph")))
        if not ph_valid and not stage:
            raise ValueError(metrics.get("message") or state.get("metrics_error") or "当前没有有效 pH 数据")
        ph_error = None if ph_valid else (quality_error or metrics.get("message") or state.get("metrics_error") or "当前光谱无法反演 pH")
        if not ph_valid:
            reaction = {"valid": False, "error": ph_error}
        elif stage:
            # Acquisition keeps the frame even when interpretation failed.
            reaction = {"alpha": metrics.get("alpha"), "residual": metrics.get("residual"),
                        "valid": metrics.get("reaction_valid"), "error": metrics.get("reaction_error")}
        else:
            reaction = equilibrium.calc(metrics["ph"], settings["reaction"])
        point = {
            "id": uuid.uuid4().hex[:12],
            "at": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "source": source,
            "speed_index": stage["index"] if stage else run["speed_index"],
            "speed_ml_min": stage["speed_ml_min"] if stage else run["speed_ml_min"],
            "volume_pushed_ml": (state.get("run") or {}).get("volume_pushed_ml"),
            "elapsed_s": (state.get("run") or {}).get("elapsed_s"),
            "detection_volume_ul": scan_point["detection_volume_ul"] if scan_point else run["detection_volume_ul"],
            "residence_min": scan_point["reaction_time_s"] / 60 if scan_point else current.get("residence_min"),
            "reaction_time_s": (scan_point or stage)["reaction_time_s"] if (scan_point or stage) else
                run["detection_volume_ul"] * 0.06 / run["speed_ml_min"],
            "a450": metrics.get("a450"), "a607": metrics.get("a607"),
            "ratio": metrics.get("ratio"), "ph": metrics.get("ph") if ph_valid else None,
            "ph_valid": ph_valid, "ph_error": ph_error,
            "alpha": reaction.get("alpha"), "residual": reaction.get("residual"),
            "reaction_valid": reaction.get("valid"), "reaction_error": reaction.get("error"),
            "background_id": background_id,
            "long_position_mm": (state.get("long_axis") or {}).get("position_mm"),
            "axes": {str(axis["id"]): axis.get("position_mm") for axis in state["motor"].get("axes", [])},
        }
        if scan_point:
            point.update(target_position_mm=scan_point["target_mm"], capillary_length_mm=scan_point["length_mm"],
                         expected_background_id=scan_point["history_id"], sample_index=run["scan_work"]["samples"]+1,
                         frames_averaged=record["stats"]["buffer_len"])
        if stage:
            point["spectrum_file"] = f"point-{point['id']}.json"
        point = json_safe(point)
        with self.lock:
            if self.run is not run or run["state"] not in ("running", "done"):
                raise ValueError("注射状态已变化，当前不能记录")
            if stage:
                motor = self.motor.snapshot()
                phase = self._sequence_phase(run, motor, time.monotonic())
                board = (motor.get("pump") or {}).get("scan") or {}
                if (not phase or phase[0] != stage["index"] or (scan_point and (
                        board.get("state") != "held" or board.get("phase") != stage["index"]
                        or board.get("token") != run["scan_work"]["token"]
                        or board.get("hold_epoch", 0) != run["scan_work"].get("hold_epoch", 0)
                        or phase[2] < state["spectrometer"]["frame_monotonic_s"]))
                        or any(p["speed_index"] == stage["index"] and
                               (not scan_point or (p.get("target_position_mm") == scan_point["target_mm"]
                                                   and p.get("sample_index") == point["sample_index"]))
                               for p in run["points"])):
                    raise ValueError("采样时档位已经改变")
            if stage:
                _atomic_json(self.runs_dir / run["id"] / point["spectrum_file"], json_safe({
                    "point": point, "record": record,
                }))
            self._append_run_event({"event": "point", **point})
            run["points"].append(point)
        return point

    def _append_run_event(self, event):
        with self.lock:
            run = self.run
        if not run:
            return
        directory = self.runs_dir / run["id"]
        directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with (directory / "run.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def list_files(self):
        captures = self.data_dir / "spectrometer/captures"
        result = []
        for directory, kind in ((captures, "capture"), (self.runs_dir, "run")):
            if not directory.exists():
                continue
            for path in sorted(directory.rglob("*"), key=lambda item: item.stat().st_mtime, reverse=True):
                if not path.is_file() or path.is_symlink() or path.suffix not in (".json", ".jsonl", ".csv"):
                    continue
                result.append({
                    "kind": kind, "name": path.name,
                    "relative": path.relative_to(self.data_dir).as_posix(),
                    "bytes": path.stat().st_size,
                    "modified": path.stat().st_mtime,
                })
        return result

    def _resolve_file(self, relative):
        if not isinstance(relative, str) or not relative:
            raise ValueError("文件名称无效")
        path = (self.data_dir / relative).resolve()
        if not path.is_relative_to(self.data_dir.resolve()) or not path.is_file() or path.is_symlink():
            raise ValueError("文件不存在或不在平台数据目录内")
        return path

    def process_text(self, text, column=None):
        rows = _csv_rows(text)
        if not rows:
            raise ValueError("没有可处理的数据行")
        names = {key.lower().strip(): key for key in rows[0]}
        if {"ph", "a450", "a607"} <= set(names):
            calibration_rows = [
                {"ph": float(row[names["ph"]]), "a450": float(row[names["a450"]]),
                 "a607": float(row[names["a607"]]),
                 "label": row.get(names.get("label", ""), "")}
                for row in rows if row.get(names["ph"], "").strip()
            ]
            return {"kind": "calibration_rows", "rows": calibration_rows}
        wavelength_key = next((names[key] for key in names if "wavelength" in key or key == "nm"), None)
        if wavelength_key is None:
            raise ValueError("CSV 需要 ph/a450/a607 列，或 wavelength_nm 与 absorbance 列")
        if column:
            requested = str(column).strip().lower()
            absorbance_key = names.get(requested)
            if absorbance_key is None:
                raise ValueError("找不到指定的吸光度列：" + str(column))
        else:
            exact = names.get("absorbance") or names.get("a") or names.get("abs")
            candidates = [names[key] for key in names if "corrected_a" in key or "corrected_absorb" in key]
            if exact:
                absorbance_key = exact
            elif len(candidates) == 1:
                absorbance_key = candidates[0]
            elif len(candidates) > 1:
                raise ValueError("CSV 包含多个 corrected_A 列，请填写要使用的列名")
            else:
                absorbance_key = None
        if absorbance_key is None:
            raise ValueError("CSV 需要 wavelength_nm 与 absorbance（或 corrected_A）列")
        record = {"wavelength_nm": [], "photometry": {"absorbance": []}}
        for row in rows:
            try:
                wavelength = float(row[wavelength_key])
                value = row[absorbance_key].strip()
                if not value:
                    continue
                absorbance = float(value)
            except (TypeError, ValueError):
                continue
            record["wavelength_nm"].append(wavelength)
            record["photometry"]["absorbance"].append(absorbance)
        with self.lock:
            settings = copy.deepcopy(self.settings)
        metrics = ph_calibration.absorbance_metrics(record, settings["ph_calibration"], settings["ph_windows"])
        if metrics.get("ph") is not None:
            metrics.update(equilibrium=equilibrium.calc(metrics["ph"], settings["reaction"]))
        return {"kind": "spectrum", "metrics": metrics, "rows": len(record["wavelength_nm"])}

    def process_file(self, relative, column=None):
        path = self._resolve_file(relative)
        if path.suffix == ".jsonl":
            points = []
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict) and item.get("event") == "point":
                        points.append(item)
            return {"kind": "run", "points": points, "name": path.name}
        if path.suffix == ".csv":
            return {"kind": "text", **self.process_text(path.read_text(encoding="utf-8-sig"), column)}
        value = json.loads(path.read_text(encoding="utf-8"))
        record = value.get("record") if isinstance(value.get("record"), dict) else value
        if not isinstance(record, dict):
            raise ValueError("JSON 不包含可处理的光谱记录")
        with self.lock:
            settings = copy.deepcopy(self.settings)
        metrics = ph_calibration.absorbance_metrics(record, settings["ph_calibration"], settings["ph_windows"])
        if metrics.get("ph") is not None:
            reaction = equilibrium.calc(metrics["ph"], settings["reaction"])
            metrics.update({"alpha": reaction.get("alpha"), "residual": reaction.get("residual"),
                            "reaction_valid": reaction.get("valid")})
        return {"kind": "spectrum", "name": path.name, "metrics": metrics}

    def fit_calibration(self, rows, method="fixed", save=False):
        coefficients = ph_calibration.fit(rows, method)
        if save:
            stored = {key: coefficients.get(key) for key in (
                "method", "slope", "intercept", "source", "n", "r2", "rmse_y",
                "mae_ph", "max_error_ph", "loocv_mae_ph", "ph_min", "ph_max", "equation")}
            stored["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            with self.lock:
                self.settings["ph_calibration"] = normalize_settings(
                    _deep_merge(self.settings, {"ph_calibration": stored}))["ph_calibration"]
                self._save_settings()
        return coefficients

    def analysis_curve(self):
        with self.lock:
            settings = copy.deepcopy(self.settings)
        return equilibrium.curve(settings["reaction"])

    def close(self):
        self._shutdown.set()
        if self._thread:
            self._thread.join(timeout=2)
        try:
            self.motor.close()
        finally:
            self.spectrometer.close()
