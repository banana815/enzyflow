import copy
from http.client import HTTPConnection
import json
import math
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from webcontrol import equilibrium, ph_calibration
from webcontrol.platform_server import PlatformServer
from webcontrol.platform_service import Platform, detection_volume_ul, json_safe, normalize_settings, three_speed_plan
from webcontrol.transport import ResponseTimeout

ROOT = Path(__file__).resolve().parents[2]
BTB_ROWS = [
    {"ph": 5.85, "a450": 0.333377, "a607": 0.017112},
    {"ph": 6.07, "a450": 0.260396, "a607": 0.020598},
    {"ph": 6.28, "a450": 0.333151, "a607": 0.038992},
    {"ph": 6.47, "a450": 0.274644, "a607": 0.053147},
    {"ph": 6.83, "a450": 0.248632, "a607": 0.098383},
    {"ph": 7.40, "a450": 0.196179, "a607": 0.325693},
]


def wait(platform, predicate, label, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        state = platform.snapshot()
        if predicate(state):
            return state
        time.sleep(0.05)
    raise AssertionError(label + " timeout: " + json.dumps(
        {"error": platform.snapshot().get("error"),
         "last_error": platform.snapshot()["motor"].get("last_error"),
         "operation": platform.snapshot()["motor"].get("operation")}, ensure_ascii=False))


def request(server, method, path, body=None, headers=None):
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    data = None if body is None else json.dumps(body)
    actual = {"Content-Type": "application/json", "X-Enzyflow-Token": server.token}
    actual.update(headers or {})
    try:
        connection.request(method, path, data, actual)
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


class EquilibriumTests(unittest.TestCase):
    def test_default_model_matches_reference_calculator(self):
        result = equilibrium.calc(7.0, equilibrium.DEFAULTS)
        self.assertTrue(result["valid"])
        self.assertAlmostEqual(result["alpha"], 17.0872695659, places=6)
        self.assertAlmostEqual(result["nh4"], 3.3983436226, places=6)
        self.assertAlmostEqual(equilibrium.ph_at(50, equilibrium.DEFAULTS), 7.5740960973, places=6)

    def test_model_rejects_invalid_composition(self):
        params = dict(equilibrium.DEFAULTS, c0=0)
        self.assertTrue(equilibrium.validate_params(params))
        self.assertFalse(equilibrium.calc(7.0, dict(equilibrium.DEFAULTS, p0=0.0, blo=8.0))["valid"])


class CalibrationTests(unittest.TestCase):
    def test_fixed_slope_matches_reported_btb_model(self):
        fit = ph_calibration.fit(BTB_ROWS, "fixed")
        self.assertAlmostEqual(fit["slope"], 1.0)
        self.assertAlmostEqual(fit["intercept"], -7.1864803569, places=6)
        self.assertAlmostEqual(fit["r2"], 0.9965096006, places=6)
        self.assertAlmostEqual(fit["loocv_mae_ph"], 0.0285367430, places=6)
        self.assertAlmostEqual(ph_calibration.ph_from_ratio(0.267605, fit), 6.6139769599, places=5)

    def test_free_slope_and_single_peak_are_available(self):
        free = ph_calibration.fit(BTB_ROWS, "free")
        self.assertAlmostEqual(free["slope"], 0.97423, places=4)
        single = ph_calibration.fit(BTB_ROWS, "single")
        self.assertAlmostEqual(single["slope"], 0.84098, places=4)

    def test_nonfinite_absorbance_does_not_emit_nan(self):
        record = {"wavelength_nm": [450, 607], "photometry": {"absorbance": [float("nan"), float("nan")]}}
        metrics = ph_calibration.absorbance_metrics(record)
        self.assertFalse(metrics["valid"])
        self.assertIsNone(metrics["a450"])
        self.assertIsNone(metrics["a607"])
        json.dumps(metrics, allow_nan=False)

    def test_absorbance_windows_and_reference_guard(self):
        wavelengths = [400 + index for index in range(301)]
        absorbance = [0.0] * len(wavelengths)
        for index, wavelength in enumerate(wavelengths):
            if 445 <= wavelength <= 455:
                absorbance[index] = 0.30
            if 604 <= wavelength <= 610:
                absorbance[index] = 0.10
        record = {"wavelength_nm": wavelengths, "photometry": {"absorbance": absorbance}}
        metrics = ph_calibration.absorbance_metrics(record)
        self.assertAlmostEqual(metrics["a450"], 0.30)
        self.assertAlmostEqual(metrics["a607"], 0.10)
        self.assertAlmostEqual(metrics["ratio"], 1 / 3)
        self.assertAlmostEqual(metrics["ph"], 7.18648338 + math.log10(1 / 3), places=6)
        with self.assertRaises(ValueError):
            ph_calibration.absorbance_metrics({"wavelength_nm": wavelengths})


class JsonSafetyTests(unittest.TestCase):
    def test_nonfinite_values_become_null(self):
        self.assertEqual(json_safe({"a": float("nan"), "b": [float("inf"), 1]}),
                         {"a": None, "b": [None, 1]})


class PlatformServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.platform = Platform(demo=True, data_dir=self.temp.name, start_threads=False)
        self.addCleanup(self.platform.close)

    def test_settings_are_validated_and_persisted(self):
        with self.assertRaises(ValueError):
            self.platform.update_settings({"speeds": [1, 2]})
        state = self.platform.update_settings({"tubing": {
            "pre_capillary_volume_ul": 20, "capillary_id_mm": 1.0,
            "capillary_length_mm": 100, "spectrometer_position_mm": 50}})
        self.assertAlmostEqual(state["detection_volume_ul"], 20 + math.pi * 0.5 ** 2 * 50)
        self.assertTrue((Path(self.temp.name) / "platform.json").is_file())
        self.assertAlmostEqual(detection_volume_ul(state["settings"]), state["detection_volume_ul"])

    def test_connect_sanitizes_device_metadata_before_identity_match(self):
        device = {
            "path": "/dev/video9", "name": "USB-ZH", "vid_pid": "0c68:6464",
            "driver": "uvcvideo", "capture": True, "by_id": "stable-id", "index": 0,
        }
        with patch.object(self.platform.spectrometer, "command", return_value={"ok": True}) as command:
            self.platform.spectrometer_command({"op": "connect", "device": device})
            command.assert_called_once_with({
                "op": "connect",
                "device": {"vid_pid": "0c68:6464", "by_id": "stable-id", "name": "USB-ZH"},
            })

    def test_background_mapping_requires_history_and_auto_selects_nearest(self):
        history = [{"id": "saved:run/background.json", "name": "run/background.json", "dark": True}]
        fake_spectrum = {"connected": True, "history": history, "active_history": None}
        with patch.object(self.platform.spectrometer, "snapshot", return_value=fake_spectrum):
            self.platform.add_background(100, "saved:run/background.json")
        with self.assertRaises(ValueError):
            self.platform.add_background(100, "missing")
        self.platform.settings["backgrounds"]["tolerance_mm"] = 2
        motor = {"long_id": 1, "axes": [{"id": 1, "anchored": True, "position_mm": 101}]}
        with patch.object(self.platform.motor, "snapshot", return_value=motor), \
                patch.object(self.platform.spectrometer, "snapshot", return_value=fake_spectrum), \
                patch.object(self.platform.spectrometer, "command") as command:
            self.platform._maybe_auto_background()
            command.assert_called_once_with({"op": "history_load", "id": "saved:run/background.json"})

    def test_history_display_name_can_be_renamed(self):
        history = [{"id": "saved:run/background.json", "name": "run/background.json", "dark": True}]
        fake_spectrum = {"connected": True, "history": history, "active_history": None}
        with patch.object(self.platform.spectrometer, "snapshot", return_value=fake_spectrum):
            self.platform.rename_history("saved:run/background.json", "BTB 100 mm")
            self.assertEqual(self.platform.settings["history_names"]["saved:run/background.json"], "BTB 100 mm")
            with self.assertRaises(ValueError):
                self.platform.rename_history("missing", "x")
        with patch.object(self.platform.spectrometer, "snapshot", return_value=fake_spectrum):
            self.platform.add_background(100, "saved:run/background.json")
        self.assertEqual(self.platform.settings["backgrounds"]["items"][0]["name"], "BTB 100 mm")

    def test_background_mapping_can_be_renamed(self):
        history = [{"id": "saved:run/background.json", "name": "run/background.json", "dark": True}]
        fake_spectrum = {"connected": True, "history": history, "active_history": None}
        with patch.object(self.platform.spectrometer, "snapshot", return_value=fake_spectrum):
            self.platform.add_background(100, "saved:run/background.json")
        self.platform.rename_background(0, "BTB 100 mm 背景")
        self.assertEqual(self.platform.settings["backgrounds"]["items"][0]["name"], "BTB 100 mm 背景")
        with self.assertRaises(ValueError):
            self.platform.rename_background(0, "  ")
        with self.assertRaises(ValueError):
            self.platform.rename_background(9, "x")

    def test_fit_and_save_calibration_changes_status_metric(self):
        fit = self.platform.fit_calibration(BTB_ROWS, "fixed", save=True)
        self.assertAlmostEqual(fit["intercept"], -7.1864803569, places=6)
        self.assertEqual(self.platform.settings["ph_calibration"]["method"], "fixed")
        self.assertAlmostEqual(self.platform.settings["ph_calibration"]["intercept"], fit["intercept"])
        text = "wavelength_nm,absorbance\n" + "\n".join(
            f"{wavelength},{0.3 if 445 <= wavelength <= 455 else 0.1 if 604 <= wavelength <= 610 else 0}"
            for wavelength in range(400, 701))
        result = self.platform.process_text(text)
        self.assertEqual(result["kind"], "spectrum")
        self.assertAlmostEqual(result["metrics"]["ph"], 7.18648338 + math.log10(1 / 3), places=5)

    def test_historical_multi_column_csv_requires_an_explicit_absorbance_column(self):
        text = ("pixel,wavelength_nm,100-5.85_corrected_A,100-6.47_corrected_A\n"
                "400,400,0,0\n450,450,0.3,0.2\n607,607,0.1,0.2\n")
        with self.assertRaisesRegex(ValueError, "多个 corrected_A"):
            self.platform.process_text(text)
        result = self.platform.process_text(text, "100-6.47_corrected_A")
        self.assertTrue(result["metrics"]["valid"])
        self.assertAlmostEqual(result["metrics"]["ratio"], 1.0)

    def test_calibration_rows_paste_and_run_files_are_listed(self):
        result = self.platform.process_text("ph,a450,a607\n" + "\n".join(
            f"{row['ph']},{row['a450']},{row['a607']}" for row in BTB_ROWS))
        self.assertEqual(result["kind"], "calibration_rows")
        self.assertEqual(len(result["rows"]), 6)
        runs = self.platform.runs_dir / "test-run"
        runs.mkdir(parents=True)
        (runs / "run.jsonl").write_text(json.dumps({"event": "point", "ph": 6.8, "alpha": 20}) + "\n")
        files = self.platform.list_files()
        self.assertTrue(any(item["relative"].endswith("run.jsonl") for item in files))
        with self.assertRaises(ValueError):
            self.platform.process_file("../platform.json")

    def test_demo_motor_and_spectrometer_can_start_a_run(self):
        self.ready_motor()
        device = self.platform.spectrometer.devices()[0]
        self.platform.spectrometer_command({"op": "connect", "device": device})
        wait(self.platform, lambda s: s["spectrometer"]["connected"], "spectrum connect")
        state = self.platform.start_run()
        self.assertEqual(state["run"]["speed_ml_min"], 0.5)
        self.assertAlmostEqual(state["run"]["detection_volume_ul"], math.pi * 0.5 ** 2 * 100)
        wait(self.platform, lambda s: s["run"]["state"] == "running" and s["run"]["volume_pushed_ml"] > 0, "pump ack and movement")
        self.platform.stop_run()
        end = wait(self.platform, lambda s: not s["run"]["active"], "stop ack")["run"]
        self.assertTrue(end["stop_confirmed"])

    def test_single_mode_uses_only_selected_speed_even_with_saved_scan_settings(self):
        self.ready_motor()
        self.platform.update_settings({"selected_speed": 1, "run": {
            "three_speeds": False, "scan_long": True, "push_volume_ml": 2}})
        with self.assertRaisesRegex(ValueError, "模式已变化"):
            self.platform.start_run(mode="sequence")
        self.platform.start_run(mode="single")
        wait(self.platform, lambda s: s["run"]["state"] == "running", "single start")
        self.assertEqual(self.platform.snapshot()["run"]["speed_index"], 1)
        args = [args for op, args in self.platform.motor.transport.calls if op == "pump_start"][-1]
        self.assertNotIn("scan_long", args)
        self.assertTrue(all(len(item["segments"]) == 1 for item in args["items"]))
        self.assertEqual([item["segments"][0]["flow_ml_min"] for item in args["items"]], [0.5, 0.5])
        self.platform.stop_run()

    def test_sequence_plan_accounts_for_pre_capillary_and_detector_flush(self):
        settings = normalize_settings({"speeds": [0.6, 1.2, 2.4],
                                      "tubing": {"pre_capillary_volume_ul": 60, "capillary_id_mm": 2,
                                                 "spectrometer_position_mm": 90},
                                      "run": {"stabilize_s": 4, "sample_s": 8}})
        plan = three_speed_plan(settings)
        first, second, third = plan["stages"]
        self.assertAlmostEqual(first["pre_flush_s"], 6)
        self.assertAlmostEqual(first["capillary_flush_s"], 9 * math.pi)
        self.assertAlmostEqual(first["sample_start_s"], 10 + 9 * math.pi)
        self.assertAlmostEqual(second["start_s"], first["end_s"])
        self.assertAlmostEqual(third["reaction_time_s"], first["reaction_time_s"] / 4)
        settings["run"]["push_volume_ml"] = 0.02
        with self.assertRaisesRegex(ValueError, "体积上限"):
            three_speed_plan(settings)

    def test_sequence_review_identity_does_not_change_with_encoder_jitter(self):
        self.ready_motor()
        motor = self.platform.motor.snapshot()
        settings = normalize_settings({"run": {"three_speeds": True}})
        axis = motor["axes"][0]
        axis["position_mm"] = 99.994
        first = self.platform._sequence_plan(settings, motor)
        axis["position_mm"] = 100.006
        jitter = self.platform._sequence_plan(settings, motor)
        self.assertEqual(first, jitter)
        axis["position_mm"] = 100.10
        moved = self.platform._sequence_plan(settings, motor)
        self.assertNotEqual(first["id"], moved["id"])
        settings["speeds"][0] = 0.6
        self.assertNotEqual(moved["id"], self.platform._sequence_plan(settings, motor)["id"])
        motor["session"] = "new-session"
        self.assertNotEqual(moved["id"], self.platform._sequence_plan(normalize_settings(
            {"run": {"three_speeds": True}}), motor)["id"])

    def test_sequence_preview_explains_motor_flow_limit_and_never_queues_invalid_plan(self):
        self.ready_motor()
        transport = self.platform.motor.transport
        optics = {"connected": True, "age_ms": 5}
        with patch.object(self.platform.spectrometer, "snapshot", return_value=optics):
            reply = self.platform.update_settings({"speeds": [4, 5, 6], "syringe": {"ratio_a": 2}, "run": {
                "three_speeds": True, "push_volume_ml": 24}})
            self.assertIsNotNone(reply["sequence_plan"])
            self.assertIn("第 2 档总流量 5 mL/min", reply["sequence_error"])
            self.assertIn("ID2", reply["sequence_error"])
            with self.assertRaisesRegex(ValueError, "第 2 档总流量 5 mL/min"):
                self.platform.start_run(reply["sequence_plan"]["id"], True, mode="sequence")
            self.assertIsNone(self.platform.run)
            self.assertFalse(any(op == "pump_start" for op, _ in transport.calls))
            with self.assertRaisesRegex(ValueError, "6.5"):
                self.platform.update_settings({"speeds": [2, 3, 6.501]})
            corrected = self.platform.update_settings({"speeds": [2, 3, 6.5], "syringe": {"ratio_a": 1}})
            self.assertIsNone(corrected["sequence_error"])
            self.platform.start_run(corrected["sequence_plan"]["id"], True, mode="sequence")
            wait(self.platform, lambda s: s["run"]["state"] == "running", "sequence with 6.5 mL/min")
            args = next(args for op, args in transport.calls if op == "pump_start")
            self.assertEqual([item["segments"][-1]["flow_ml_min"] for item in args["items"]], [3.25, 3.25])

    def test_sequence_runs_as_one_board_job_and_requires_current_confirmation(self):
        self.ready_motor()
        transport = self.platform.motor.transport
        self.platform.update_settings({"run": {"three_speeds": True}})
        plan = self.platform.snapshot()["sequence_plan"]
        with patch.object(self.platform.spectrometer, "snapshot",
                          return_value={"connected": True, "age_ms": 1}):
            with self.assertRaisesRegex(ValueError, "核对瀑布图"):
                self.platform.start_run(plan["id"], False)
            with self.assertRaisesRegex(ValueError, "联锁"):
                self.platform.start_run(plan["id"], True, scan_long=True)
            self.platform.update_settings({"run": {"stabilize_s": 7}})
            with self.assertRaisesRegex(ValueError, "核对瀑布图"):
                self.platform.start_run(plan["id"], True)
            plan = self.platform.snapshot()["sequence_plan"]
            self.platform.start_run(plan["id"], True)
            wait(self.platform, lambda s: s["run"]["state"] == "running", "sequence start")
            with self.assertRaisesRegex(ValueError, "不可暂停续推"):
                self.platform.pause_run()
            self.platform.stop_run()
            wait(self.platform, lambda s: not s["run"]["active"], "sequence stop")
        pumps = [args for op, args in transport.calls if op == "pump_start"]
        self.assertEqual(len(pumps), 1)
        for item in pumps[0]["items"]:
            self.assertEqual([s["flow_ml_min"] for s in item["segments"]], [0.25, 0.5, 1])
        self.assertFalse(any(op == "move_continuous" for op, _ in transport.calls))

    def test_sequence_sampling_waits_for_both_axes_for_stabilization_and_real_flush(self):
        self.ready_motor()
        settings = normalize_settings({"run": {"three_speeds": True, "stabilize_s": 2},
                                       "tubing": {"pre_capillary_volume_ul": 20}})
        motor = self.platform.motor.snapshot()
        plan = three_speed_plan(settings, motor)
        items = [{"axis": i, "segments": [{"flow_ml_min": stage["speed_ml_min"] / 2, "distance_mm": 10}
                                         for stage in plan["stages"]]} for i in (2, 3)]
        run = dict(sequence=plan, sequence_feedback=None, id="test-sequence", motor_job_id="pump",
                   state="running", session=motor["session"], original_items=items, area_mm2=290,
                   resume_count=0, detection_volume_ul=plan["detection_volume_ul"], points=[])
        self.platform.run = run
        members = [dict(axis=i, phase=1, flow_ml_min=0.5, volume_ml=3.0) for i in (2, 3)]
        motor["job"] = dict(id="pump", state="running", members=members)
        stage = plan["stages"][1]
        flush_ml_per_axis = plan["detection_volume_ul"] / 2000
        t = time.monotonic()
        def feed(stamp):
            motor["job"]["feedback_monotonic_s"] = stamp
            self.platform._update_sequence_feedback(run, motor, stamp)
        members[0].update(phase=0, flow_ml_min=0.25)
        feed(t - 12)
        self.assertIsNone(run["sequence_feedback"])
        members[0].update(phase=1, flow_ml_min=0.5)
        for seconds_before in range(10, 1, -1):
            feed(t - seconds_before)
        self.assertNotIn("ready_at", run["sequence_feedback"])
        for member in members:
            member["volume_ml"] += flush_ml_per_axis + 0.001
        feed(t - 0.5)
        spectrum = {"connected": True, "frame_monotonic_s": t - 0.6, "record": {"intensity": [10, 20]}}
        state = {"run": {"id": run["id"], "state": "running"}, "motor": motor,
                 "spectrometer": spectrum, "metrics": {"valid": False, "message": "无法计算 pH"},
                 "long_axis": {"position_mm": 100}}
        with patch.object(self.platform, "snapshot", return_value=state), \
                patch.object(self.platform.motor, "snapshot", return_value=motor):
            with self.assertRaisesRegex(ValueError, "新光谱"):
                self.platform.record_point(source="sequence")
            spectrum["frame_monotonic_s"] = t
            point = self.platform.record_point(source="sequence")
            self.assertEqual((point["speed_index"], point["long_position_mm"]), (1, 100))
            self.assertAlmostEqual(point["reaction_time_s"], stage["reaction_time_s"])
            self.assertIsNone(point["ph"])
            self.assertTrue((self.platform.runs_dir / run["id"] / point["spectrum_file"]).is_file())
            with self.assertRaisesRegex(ValueError, "每档一点"):
                self.platform.record_point(source="sequence")
        self.platform.run = None

    def test_platform_long_axis_uses_210mm_mechanical_and_200mm_target_limit(self):
        self.ready_motor()
        axis = self.platform.snapshot()["long_axis"]
        self.assertEqual((axis["physical_max_mm"], axis["max_mm"]), (210, 200))
        with self.assertRaisesRegex(ValueError, "安全行程"):
            self.platform.position_command("position_start", {"kind": "long", "target_mm": 205, "confirmed": True})
        with self.assertRaises(ValueError):
            self.platform.motor_command("anchor", {"axis": 1, "mm": 211, "sign": -1, "lead": 4, "confirmed": True})
        self.assertFalse(any(op == "move_continuous" for op, _ in self.platform.motor.transport.calls))

    def test_syringe_capacity_and_flow_limits_follow_the_ratio(self):
        self.ready_motor((100, 100, 100))
        state = self.platform.update_settings({"syringe": {"remaining_a_mm": 100, "remaining_b_mm": 100},
                                               "run": {"push_volume_ml": 32}})
        self.assertAlmostEqual(state["pump_limits"]["available_ml"], 32)
        self.assertEqual(state["pump_limits"]["flow_max_ml_min"], 6.5)
        with self.assertRaisesRegex(ValueError, "32"):
            self.platform.update_settings({"run": {"push_volume_ml": 32.1}})
        state = self.platform.update_settings({"syringe": {"ratio_a": 2, "ratio_b": 1},
                                               "run": {"push_volume_ml": 25}})
        self.assertEqual(state["pump_limits"]["ratio_max_ml"], 24)
        self.assertEqual(state["pump_limits"]["flow_max_ml_min"], 4.875)
        with self.assertRaisesRegex(ValueError, "单支注射器 16 mL"):
            self.platform.start_run(mode="single")
        self.assertFalse(any(op == "pump_start" for op, _ in self.platform.motor.transport.calls))

    def test_after_fluid_change_preload_requires_confirmation_and_positions_only_shorts(self):
        self.ready_motor((100, 46, 47))
        transport = self.platform.motor.transport
        with self.assertRaisesRegex(ValueError, "确认已经换液"):
            self.platform.position_command("position_start", {"kind": "preload", "confirmed": True})
        self.platform.position_command("position_start", {
            "kind": "preload", "confirmed": True, "fluid_path_confirmed": True, "target_mm": 190, "rpm": 40})
        wait(self.platform, lambda s: (s["motor"]["job"] or {}).get("state") == "running", "preload command")
        args = [args for op, args in transport.calls if op == "move_continuous"][-1]
        self.assertEqual(args["moves"], [{"axis": i, "target_mm": 48, "rpm": 30} for i in (2,3)])
        self.assertFalse(any(op == "pump_start" for op, _ in transport.calls))
        with self.assertRaisesRegex(ValueError, "预加载不支持"):
            self.platform.position_command("position_pause", {})
        transport.reset_started -= 60
        state = wait(self.platform, lambda s: s["position_motion"]["state"] == "done", "preload done")
        self.assertEqual([a["position_mm"] for a in state["motor"]["axes"]], [100,48,48])

    def test_scan_records_three_averages_per_point_then_authorizes_next_flow(self):
        refs = {p: f"saved:{p}.json" for p in (100, 140, 180)}
        settings = normalize_settings({
            "run": {"three_speeds": True, "scan_long": True, "scan_lengths_mm": [30, 70, 120],
                    "push_volume_ml": 32},
            "tubing": {"pre_capillary_volume_ul": 20},
            "backgrounds": {"items": [{"position_mm": p, "history_id": ref, "name": ref}
                                      for p, ref in refs.items()]},
        })
        motor = {"axes": [{"id": 1, "anchored": True, "lead_mm": 4, "min_mm": 30, "max_mm": 200,
                           "position_mm": 100}],
                 "long_id": 1, "connected": True, "estop_latched": False, "session": "scan",
                 "capabilities": ["pump_long_scan", "pump_scan_sync", "pump_scan_zigzag"], "pump": {"scan": None},
                 "job": {"id": "pump", "state": "running"}}
        plan = three_speed_plan(settings, motor)
        self.assertEqual([[p["target_mm"] for p in stage["scan_steps"]] for stage in plan["stages"]],
                         [[100, 140, 180], [180, 140, 100], [100, 140, 180]])
        run = dict(id="scan-test", motor_job_id="pump", state="running", session="scan", sequence=plan,
                   scan_work={"state": "ready", "step": 0}, points=[], area_mm2=290, resume_count=0,
                   detection_volume_ul=plan["detection_volume_ul"], original_items=[
                       {"axis": axis, "segments": [{"distance_mm": 50, "flow_ml_min": s["speed_ml_min"] / 2}
                                                   for s in plan["stages"]]} for axis in (2, 3)])
        self.platform.run = run
        optics = {"connected": True}
        capture = {"token": None, "samples": []}
        metrics = {"valid": True, "ph": 7}
        def state(*, scan_capture=None):
            return copy.deepcopy({"motor": motor, "run": {"id": run["id"], "state": "running"},
                                  "metrics": metrics, "spectrometer": {**optics, **(scan_capture or {})},
                                  "long_axis": motor["axes"][0], "background": {"active_id": optics.get("active_history")}})
        with patch.object(self.platform, "snapshot", side_effect=state), \
                patch.object(self.platform.motor, "snapshot", return_value=motor), \
                patch.object(self.platform, "_motor_command") as motor_command, \
                patch.object(self.platform.spectrometer, "scan_snapshot", return_value=(True, capture)), \
                patch.object(self.platform.spectrometer, "command") as optical_command:
            for index, stage in enumerate(plan["stages"]):
                run["sequence_feedback"] = {"index": index, "ready_at": time.monotonic()}
                motor["job"]["members"] = [{"axis": axis, "phase": index, "volume_ml": index*14.5,
                                            "flow_ml_min": stage["speed_ml_min"]/2} for axis in (2, 3)]
                for station, point in enumerate(stage["scan_steps"]):
                    token = index*3 + station + 1
                    previous_count = (token - 1) * point["sample_count"]
                    target = point["target_mm"]
                    motor["job"]["feedback_monotonic_s"] = time.monotonic()
                    self.platform._update_run_scan(run, motor)
                    expected_command = {"next_phase": index} if index and not station else {
                        "phase": index, "token": token, "target_mm": target}
                    motor_command.assert_called_with("pump_scan", {"job_id": "pump", "scan": expected_command})
                    motor["pump"]["scan"] = {"state": "moving", "phase": index, "token": token}
                    optical_command.reset_mock()
                    self.platform._update_run_scan(run, motor)
                    optical_command.assert_not_called()
                    motor["axes"][0]["position_mm"] = target
                    motor["pump"]["scan"]["state"] = "held"
                    self.platform._update_run_scan(run, motor)
                    command = optical_command.call_args.args[0]
                    self.assertEqual((command["id"], command["strict_reference"], command["scan_samples"]),
                                     (refs[target], True, 3))
                    self.assertEqual(point['frames_averaged'], 16)
                    record = {"scan_expected_history_id": refs[target], "scan_history_id": refs[target],
                              "stats": {"buffer_len": 16},
                              "photometry": {"active": True, "absorbance": [-0.04, -0.02]}}
                    optics["active_history"] = refs[target]
                    capture.update(token="previous", samples=[{"record": record, "frame_monotonic_s": time.monotonic()}])
                    self.platform._update_run_scan(run, motor)
                    self.assertEqual(len(run["points"]), previous_count)
                    capture.update(token=command["scan_token"], samples=[])
                    if token == 1:
                        metrics.update(valid=False, ph=None, a450=-0.04, a607=-0.02, message="无法计算 pH")
                    if token == 2:
                        record.update(scan_history_id=None, scan_load_error="基线文件读取失败",
                                      photometry={"active": False}, intensity=[10, 20])
                    for sample_index in (1, 2, 3):
                        stamp = time.monotonic()
                        capture['samples'].append({"record": record, "frame_monotonic_s": stamp})
                        motor["job"]["feedback_monotonic_s"] = stamp - 0.05
                        self.platform._update_run_scan(run, motor)
                        self.assertEqual(len(run["points"]), previous_count+sample_index-1,
                                         "needs a board heartbeat after the full average")
                        late_confirmation = token == 1 and sample_index == 3
                        if late_confirmation:
                            run["scan_work"]["deadline"] = stamp - 0.05
                            motor["job"]["feedback_monotonic_s"] = time.monotonic()
                            self.platform._update_run_scan(run, motor)
                            self.assertEqual(len(run["points"]), previous_count+2)
                            run["scan_work"]["deadline"] = stamp + 0.05
                            motor["job"]["feedback_monotonic_s"] = stamp + 0.15
                            with patch("webcontrol.platform_service.time.monotonic", return_value=stamp + 0.20):
                                self.platform._update_run_scan(run, motor)
                        else:
                            motor["job"]["feedback_monotonic_s"] = time.monotonic()
                            self.platform._update_run_scan(run, motor)
                        self.assertEqual(len(run["points"]), previous_count+sample_index)
                        saved = run["points"][-1]
                        self.assertEqual(saved["sample_index"], sample_index)
                        self.assertEqual(saved["frames_averaged"], 16)
                        self.assertEqual(saved["target_position_mm"], target)
                        self.assertEqual(saved["background_id"], None if token == 2 else refs[target])
                        self.assertAlmostEqual(saved["reaction_time_s"], point["reaction_time_s"])
                        if token in (1, 2):
                            self.assertIsNone(saved["ph"])
                            path = self.platform.runs_dir / run["id"] / saved["spectrum_file"]
                            self.assertEqual(json.loads(path.read_text())["record"], record)
                        if token == 1 and sample_index == 1:
                            self.assertEqual(saved["a450"], -0.04)
                            motor["pump"]["scan"].update(state="resettling", hold_epoch=1)
                            self.platform._update_run_scan(run, motor)
                            motor["pump"]["scan"]["state"] = "held"
                            self.platform._update_run_scan(run, motor)
                            fresh = optical_command.call_args.args[0]
                            self.assertNotEqual(fresh["scan_token"], capture["token"])
                            self.assertEqual(fresh["scan_samples"], 2)
                            self.platform._update_run_scan(run, motor)
                            self.assertEqual(len(run["points"]), 1)
                            capture.update(token=fresh["scan_token"], samples=[])
                        if token == 2:
                            self.assertEqual(saved["ph_error"], "基线文件读取失败")
                    if token == 1:
                        metrics.update(valid=True, ph=7, message=None)
                    motor_command.assert_called_with("pump_scan", {"job_id": "pump", "scan": {"release": token}})
                    motor["pump"]["scan"] = None
                    motor["job"]["scan_receipt"] = {"release": token}
                    self.platform._update_run_scan(run, motor)
        self.assertEqual(run["scan_work"]["state"], "done")
        self.assertEqual(len(run["points"]), 27)
        motor_command.assert_called_with("pump_scan", {"job_id": "pump", "scan": {"finish_scan": True}})
        self.platform.run = None

    def test_pump_pause_and_resume_keep_run_and_reduce_each_axis_target(self):
        self.ready_motor((100, 80, 80))
        self.platform.update_settings({"syringe": {"ratio_a": 1, "ratio_b": 2}})
        state = self.platform.start_run()
        run_id = state["run"]["id"]
        running = wait(self.platform, lambda s: s["run"]["state"] == "running", "pump running")["run"]
        transport = self.platform.motor.transport
        first = [args["items"] for op, args in transport.calls if op == "pump_start"][0]
        transport.pump_started -= 12
        self.platform.pause_run()
        paused = wait(self.platform, lambda s: s["run"]["state"] == "paused", "verified pump pause")["run"]
        self.assertTrue(paused["can_resume"])
        self.assertGreater(paused["volume_pushed_ml"], 0)
        self.assertFalse(paused["fixed_point_ready"])
        with self.assertRaisesRegex(ValueError, "管路"):
            self.platform.resume_run(False)
        with self.assertRaises(ValueError):
            self.platform.motor_command("move", {"axis": 1, "target_mm": 120})
        with self.assertRaisesRegex(ValueError, "运行参数"):
            self.platform.update_settings({"run": {"push_volume_ml": 2}})
        self.platform.resume_run(True)
        resumed = wait(self.platform, lambda s: s["run"]["state"] == "running", "resume")["run"]
        self.assertEqual(resumed["id"], run_id)
        self.assertNotEqual(resumed["motor_job_id"], running["motor_job_id"])
        self.assertGreaterEqual(resumed["volume_pushed_ml"], paused["volume_pushed_ml"])
        self.assertFalse(resumed["fixed_point_ready"])
        resumed_items = [args["items"] for op, args in transport.calls if op == "pump_start"][1]
        for old, new in zip(first, resumed_items):
            old_distance, new_distance = old["segments"][0]["distance_mm"], new["segments"][0]["distance_mm"]
            self.assertLess(new_distance, old_distance)
            self.assertEqual(new["segments"][0]["flow_ml_min"], old["segments"][0]["flow_ml_min"])
            used = (paused["paused_positions"][old["axis"]] - paused["origin_mm"][old["axis"]]) * old["direction"]
            self.assertAlmostEqual(old_distance - new_distance, used, places=5)
        self.platform.pause_run()
        wait(self.platform, lambda s: s["run"]["state"] == "paused", "second pause")
        self.platform.stop_run()
        end = self.platform.snapshot()["run"]
        self.assertEqual(end["state"], "cancelled")
        self.assertTrue(end["stop_confirmed"])

    def test_pump_pause_rejects_remaining_segment_below_firmware_minimum(self):
        self.ready_motor((100, 80, 80))
        self.platform.update_settings({"run": {"push_volume_ml": 0.5}})
        self.platform.start_run()
        wait(self.platform, lambda s: s["run"]["state"] == "running", "pump running")
        transport = self.platform.motor.transport
        transport.pump_started -= 40
        self.platform.pause_run()
        paused = wait(self.platform, lambda s: s["run"]["state"] == "paused", "near target")["run"]
        self.assertFalse(paused["can_resume"])
        with self.assertRaisesRegex(ValueError, "0.5 mm"):
            self.platform.resume_run(True)
        self.assertEqual(sum(op == "pump_start" for op, _ in transport.calls), 1)

    def test_pump_pause_does_not_resume_after_incomplete_stop_feedback(self):
        self.ready_motor((100, 80, 80))
        self.platform.start_run()
        wait(self.platform, lambda s: s["run"]["state"] == "running", "pump running")
        transport = self.platform.motor.transport
        request = transport.request
        def incomplete(op, args):
            result = request(op, args)
            if op == "stop_motion":
                result["stopped_axes"] = result["stopped_axes"][:2]
            return result
        with patch.object(transport, "request", side_effect=incomplete):
            self.platform.pause_run()
            failed = wait(self.platform, lambda s: s["run"]["state"] == "failed", "missing stop feedback")["run"]
        self.assertFalse(failed["stop_confirmed"])
        with self.assertRaises(ValueError):
            self.platform.resume_run(True)
        self.assertEqual(sum(op == "pump_start" for op, _ in transport.calls), 1)

    def ready_motor(self, positions=(100, 30, 30)):
        self.platform.motor_command("connect")
        wait(self.platform, lambda s: s["motor"]["connected"], "motor connect")
        time.sleep(0.2)
        self.platform.motor_command("configure", {"ids": [1, 2, 3], "long_id": 1, "confirmed": True})
        wait(self.platform, lambda s: not s["motor"]["busy"], "configure")
        for axis, position in enumerate(positions, 1):
            self.platform.motor_command("anchor", {"axis": axis, "mm": position,
                                                   "sign": -1, "lead": 4, "confirmed": True})
            wait(self.platform, lambda s: not s["motor"]["busy"], "anchor %d" % axis)

    def test_short_return_pauses_and_resumes_from_new_feedback(self):
        self.ready_motor((100, 34, 30))
        self.platform.position_command("position_start", {"kind": "shorts", "confirmed": True})
        running = wait(self.platform, lambda s: (s["motor"]["job"] or {}).get("state") == "running", "position start")
        old_job = running["position_motion"]["job_id"]
        self.platform.position_command("position_pause", {})
        paused = wait(self.platform, lambda s: s["position_motion"]["state"] == "paused", "pause")
        pos = paused["motor"]["axes"][1]["position_mm"]
        self.assertGreater(pos, 30)
        self.assertEqual(paused["motor"]["job"]["id"], old_job)
        with self.assertRaisesRegex(ValueError, "确认"):
            self.platform.position_command("position_resume", {})
        new = self.platform.position_command("position_resume", {"confirmed": True})
        self.assertNotEqual(new["position_motion"]["job_id"], old_job)
        self.assertEqual(new["position_motion"]["active_axes"], [2])
        self.platform.motor_command("stop")

    def test_emergency_invalidates_original_position_plan(self):
        self.ready_motor()
        self.platform.position_command("position_start", {"kind": "long", "target_mm": 120, "confirmed": True})
        self.platform.position_command("position_pause", {})
        wait(self.platform, lambda s: s["position_motion"]["state"] == "paused", "pause before emergency")
        self.platform.motor_command("emergency_stop")
        self.assertEqual(self.platform.snapshot()["position_motion"]["state"], "cancelled")
        with self.assertRaises(ValueError):
            self.platform.position_command("position_resume", {"confirmed": True})

    def test_named_baseline_binds_only_the_matching_capture_at_current_position(self):
        self.ready_motor()
        history_id = "saved:基线100.json"
        with patch.object(self.platform.spectrometer, "command", return_value={"ok": True}) as command:
            self.platform.capture_baseline("基线100", True)
            expected = self.platform.baseline_capture["id"]
            self.assertEqual(command.call_args.args[0]["capture_id"], expected)
            with self.assertRaisesRegex(ValueError, "正在采集"):
                self.platform.motor_command("move", {"axis": 1, "target_mm": 120})
            motor = self.platform.motor.snapshot()
            self.platform._update_baseline_capture(motor, {"connected": True, "halogen_capture":
                {"capture_id": "stale", "status": "ready", "history_id": "wrong"}})
            self.assertTrue(self.platform._baseline_pending())
            self.platform._update_baseline_capture(motor, {"connected": True, "halogen_capture":
                {"capture_id": expected, "status": "ready", "history_id": history_id}})
        self.assertEqual(self.platform.settings["backgrounds"]["items"],
                         [{"position_mm": 100, "history_id": history_id, "name": "基线100"}])
        self.assertEqual(self.platform.baseline_capture["state"], "done")

    @staticmethod
    def water_spectrum():
        return {"connected": True, "device": {"by_id": "water-test"}, "age_ms": 10,
                "roi_selection": {"ready": True}, "dark": {
                    "status": "ready", "metadata": {"id": "reference-dark", "controls": {"auto_exposure": 1}}},
                "record": {"stats": {"dark_corrected": True}}}

    def test_auto_water_baseline_samples_three_points_and_returns_before_binding(self):
        self.ready_motor()
        spectrum = self.water_spectrum()
        transport = self.platform.motor.transport
        with patch.object(self.platform.spectrometer, "snapshot", side_effect=lambda: copy.deepcopy(spectrum)), \
                patch.object(self.platform.spectrometer, "command") as command, \
                patch("webcontrol.platform_service.BASELINE_SETTLE_S", 0):
            with self.assertRaisesRegex(ValueError, "清水"):
                self.platform.start_auto_baseline(False, True)
            with self.assertRaisesRegex(ValueError, "路径"):
                self.platform.start_auto_baseline(True, False)
            self.assertFalse(any(op == "move_continuous" for op, _ in transport.calls))
            self.platform.start_auto_baseline(True, True)
            with self.assertRaisesRegex(ValueError, "自动标定"):
                self.platform.position_command("position_start", {"kind": "long", "target_mm": 110, "confirmed": True})
            history = spectrum["history"] = []
            for index, target in enumerate((100, 140, 180)):
                if index > 0:
                    wait(self.platform, lambda s: s["motor"]["job"]["state"] == "running", "long axis moving")
                    transport.reset_started -= 600
                    wait(self.platform, lambda s: s["position_motion"]["state"] == "done", "arrive at target")
                self.platform.tick()
                plan = self.platform.auto_baseline
                self.assertEqual((plan["state"], plan["target_mm"]), ("settling", target))
                previous = plan["feedback_ms"]
                with self.platform.motor.mutex:
                    self.platform.motor.next_status = 0
                wait(self.platform, lambda s: s["motor"].get("last_feedback_ms") != previous, "fresh idle feedback")
                self.platform.tick()
                self.assertEqual(plan["state"], "capturing")
                args = command.call_args.args[0]
                self.assertEqual(args["op"], "halogen_capture")
                self.assertIs(args["confirmed"], True)
                self.assertTrue(re.fullmatch(rf"\d{{8}}-\d{{6}}-\d{{3}}_{target}mm", args["new_baseline_name"]))
                if index == 0:
                    spectrum["record"]["seq"] = 32
                    spectrum["age_ms"] = 4200
                    spectrum["halogen_capture"] = {"status": "saving", "capture_id": args["capture_id"]}
                    self.platform.tick()
                    self.assertEqual(plan["state"], "capturing")
                    self.assertTrue(self.platform._baseline_pending())
                    self.assertFalse(any(op == "move_continuous" for op, _ in transport.calls))
                history_id = f"saved:{args['new_baseline_name']}.json"
                spectrum["active_history"] = history_id
                history.append({"id": history_id, "reference": True})
                spectrum["halogen_capture"] = {
                    "status": "ready", "capture_id": args["capture_id"],
                    "history_id": history_id,
                }
                if index == 0:
                    spectrum["halogen_capture"]["frame_seq"] = 32
                    self.platform.tick()
                    self.assertEqual(plan["state"], "capturing")
                    self.assertEqual(self.platform.baseline_capture["state"], "done")
                    spectrum["age_ms"] = 10
                    self.platform.tick()
                    self.assertEqual(plan["state"], "capturing")
                    self.assertFalse(plan["points"])
                    spectrum["record"]["seq"] = 33
                self.assertEqual(self.platform.settings["backgrounds"]["items"], [])
                self.platform.tick()
            self.assertTrue(plan["active"])
            self.assertEqual((plan["state"], plan["target_mm"]), ("returning", 100))
            self.assertFalse(self.platform.settings["backgrounds"]["items"])
            wait(self.platform, lambda s: s["motor"]["job"]["state"] == "running", "returning to 100 mm")
            transport.reset_started -= 600
            wait(self.platform, lambda s: s["position_motion"]["state"] == "done", "returned to 100 mm")
            self.platform.tick()
            self.assertEqual(plan["state"], "return_settling")
            self.assertFalse(self.platform.settings["backgrounds"]["items"])
            previous = plan["feedback_ms"]
            with self.platform.motor.mutex:
                self.platform.motor.next_status = 0
            wait(self.platform, lambda s: s["motor"].get("last_feedback_ms") != previous, "fresh return feedback")
            self.platform.tick()
            self.assertEqual([call.args[0]["op"] for call in command.call_args_list],
                             ["halogen_capture"] * 3 + ["history_load"])
            self.assertEqual(command.call_args.args[0],
                             {"op": "history_load", "id": history[0]["id"], "strict_reference": True})
        state = self.platform.snapshot()
        self.assertEqual(state["auto_baseline"]["state"], "done")
        self.assertAlmostEqual(state["long_axis"]["position_mm"], 100, delta=0.1)
        self.assertEqual([p["position_mm"] for p in state["settings"]["backgrounds"]["items"]], [100, 140, 180])
        self.assertEqual([p["actual_mm"] for p in state["auto_baseline"]["points"]], [100, 140, 180])
        moves = [args["moves"] for op, args in transport.calls if op == "move_continuous"]
        self.assertEqual(moves, [[{"axis": 1, "target_mm": p, "rpm": 25}] for p in (140, 180, 100)])
        self.assertFalse(any(op == "pump_start" for op, _ in transport.calls))

    def test_auto_water_baseline_cancel_during_return_preserves_bindings(self):
        self.ready_motor((180, 30, 30))
        spectrum = self.water_spectrum()
        old_bindings = [{"position_mm": 100, "history_id": "saved:old.json", "name": "旧基线"}]
        self.platform.settings["backgrounds"]["items"] = old_bindings
        motor = self.platform.motor.snapshot()
        self.platform.auto_baseline = {
            "active": True, "state": "capturing", "index": 2, "target_mm": 180,
            "axis": 1, "session": motor["session"], "optics": self.platform._baseline_optics(spectrum),
            "attempted_history_ids": [f"saved:{p}.json" for p in (100, 140, 180)],
            "points": [{"position_mm": p, "history_id": f"saved:{p}.json", "name": str(p)} for p in (100, 140)],
        }
        self.platform.baseline_capture = {"id": "third-point", "state": "done", "position_mm": 180,
                                          "history_id": "saved:180.json", "name": "180"}
        self.platform._auto_baseline_deadline = time.monotonic() + 5
        with patch.object(self.platform.spectrometer, "snapshot", return_value=spectrum):
            self.platform.tick()
            self.assertEqual(self.platform.auto_baseline["state"], "returning")
            wait(self.platform, lambda s: s["motor"]["job"]["state"] == "running", "return moving")
            self.platform.cancel_auto_baseline()
            wait(self.platform, lambda s: s["motor"]["job"]["state"] == "cancelled", "return stopped")
            self.platform.tick()
            self.assertEqual(self.platform.auto_baseline["state"], "cancelled")
            self.assertEqual(self.platform.settings["backgrounds"]["items"], old_bindings)

    def test_auto_water_baseline_aborts_move_when_camera_disconnects(self):
        self.ready_motor((120, 30, 30))
        spectrum = self.water_spectrum()
        with patch.object(self.platform.spectrometer, "snapshot", side_effect=lambda: copy.deepcopy(spectrum)), \
                patch.object(self.platform.spectrometer, "command") as command:
            self.platform.start_auto_baseline(True, True)
            wait(self.platform, lambda s: s["motor"]["job"]["state"] == "running", "long axis moving")
            spectrum["connected"] = False
            self.platform.tick()
            self.assertEqual(self.platform.auto_baseline["state"], "failed")
            wait(self.platform, lambda s: s["motor"]["job"]["state"] == "cancelled", "long axis stopped")
            self.platform.tick()
            self.assertFalse(command.called)
            self.assertFalse(self.platform.settings["backgrounds"]["items"])

    def test_auto_water_baseline_cancel_discards_pending_capture_without_rebinding(self):
        self.ready_motor()
        spectrum = self.water_spectrum()
        self.platform.settings["backgrounds"]["items"] = [
            {"position_mm": 100, "history_id": "saved:old.json", "name": "旧基线"}]
        with patch.object(self.platform.spectrometer, "snapshot", return_value=spectrum), \
                patch.object(self.platform.spectrometer, "command") as command, \
                patch("webcontrol.platform_service.BASELINE_SETTLE_S", 0):
            self.platform.start_auto_baseline(True, True)
            self.platform.tick()
            previous = self.platform.auto_baseline["feedback_ms"]
            with self.platform.motor.mutex:
                self.platform.motor.next_status = 0
            wait(self.platform, lambda s: s["motor"].get("last_feedback_ms") != previous, "fresh idle feedback")
            self.platform.tick()
            args = command.call_args.args[0]
            token = args["capture_id"]
            saved_id = f"saved:{args['new_baseline_name']}.json"
            spectrum["halogen_capture"] = {"capture_id": token, "status": "saving"}
            spectrum["age_ms"] = 4200
            self.platform.tick()
            self.assertTrue(self.platform.auto_baseline["active"])
            self.platform.cancel_auto_baseline()
            command.assert_called_with({"op": "halogen_cancel", "capture_id": token})
            spectrum["halogen_capture"] = {"capture_id": token, "status": "ready", "history_id": saved_id}
            spectrum["active_history"] = saved_id
            self.platform.tick()
            self.assertEqual(self.platform.auto_baseline["state"], "cancelled")
            self.assertEqual(self.platform.settings["backgrounds"]["items"][0]["history_id"], "saved:old.json")
            self.assertIn("尚未绑定", self.platform.snapshot()["background"]["position_warning"])

    def test_normalization_requires_reference_and_holds_manual_selection(self):
        self.ready_motor()
        spectrum = {"connected": True, "history": [{"id": "a", "reference": False}, {"id": "b", "reference": True}]}
        with patch.object(self.platform.spectrometer, "snapshot", return_value=spectrum), \
                patch.object(self.platform.spectrometer, "command") as command:
            self.platform.add_background(100, "a")
            with self.assertRaisesRegex(ValueError, "空白"):
                self.platform.select_background("a", normalization=True)
            self.platform.select_background("b", normalization=True)
            self.platform._maybe_auto_background()
            command.assert_called_once_with({"op": "history_load", "id": "b", "strict_reference": True})

    def test_start_ack_timeout_after_dispatch_does_not_report_running(self):
        self.check_pump_timeout("pump_start")

    def test_heartbeat_ack_timeout_retains_confirmed_start(self):
        self.check_pump_timeout("pump_heartbeat")

    def check_pump_timeout(self, stage):
        self.ready_motor()
        transport = self.platform.motor.transport
        request_real = transport.request
        entered = threading.Event()
        release = threading.Event()

        def request(op, args):
            response = request_real(op, args)
            if op == stage:
                entered.set()
                release.wait(3)
                raise ResponseTimeout("ESP32 响应超时；未确认设备停稳，不会自动重试。")
            return response

        with patch.object(transport, "request", side_effect=request):
            try:
                self.platform.start_run()
                self.assertTrue(entered.wait(2))
                before = self.platform.snapshot()["run"]
                self.assertEqual(before["state"], "starting" if stage == "pump_start" else "running")
                self.assertEqual(before["started_at"] is None, stage == "pump_start")
                with self.assertRaisesRegex(ValueError, "已有实验"):
                    self.platform.start_run()
            finally:
                release.set()
            state = wait(self.platform, lambda s: s["run"]["state"] == "timed_out", "timeout")
        run = state["run"]
        self.assertEqual(run["failure_stage"], stage)
        self.assertFalse(run["stop_confirmed"])
        self.assertFalse(state["motor"]["saved_positions"]["reliable"])
        self.assertTrue(all(not a["anchored"] for a in state["motor"]["axes"]))
        self.assertEqual([op for op, _ in transport.calls].count("pump_start"), 1)
        self.assertEqual(run["elapsed_s"] is None, stage == "pump_start")
        entries = (self.platform.runs_dir / run["id"] / "run.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["event"] for line in entries],
                         ["run_requested", *(["run_start"] if stage == "pump_heartbeat" else []), "run_end"])


class PlatformHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.platform = Platform(demo=True, data_dir=self.temp.name, start_threads=False)
        self.server = PlatformServer(self.platform, 0, token="platform-token")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_pages_and_state_are_local_and_tokenized(self):
        status, shell, _ = request(self.server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"frame-setup", shell)
        self.assertIn(b"/setup?embed=1", shell)
        self.assertIn(b'<script src="/static/platform-shell.js"></script>', shell)
        self.assertNotIn(b"<script>", shell)
        self.assertEqual(request(self.server, "GET", "/static/platform-shell.js")[0], 200)
        for path, script in (("/setup", "platform-setup.js"), ("/status", "platform-status.js"),
                             ("/analysis", "platform-analysis.js")):
            status, body, _ = request(self.server, "GET", path)
            self.assertEqual(status, 200)
            self.assertIn(script.encode(), body)
            self.assertIn(b"platform-token", body)
            self.assertNotIn(b"__ENZYFLOW_TOKEN__", body)
        status, embedded, headers = request(self.server, "GET", "/setup?embed=1")
        self.assertEqual(status, 200)
        self.assertIn(b'<body class="embedded">', embedded)
        self.assertIn("frame-ancestors 'self'", headers["Content-Security-Policy"])
        status, body, _ = request(self.server, "GET", "/api/platform-state")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertEqual(state["app"], "enzyflow-platform")
        self.assertEqual(state["settings"]["speeds"], [0.5, 1.0, 2.0])

    def test_post_requires_token_and_routes_analysis(self):
        status, body, _ = request(self.server, "POST", "/api/platform",
                                  {"op": "calibration_fit", "rows": BTB_ROWS, "method": "fixed"},
                                  {"X-Enzyflow-Token": ""})
        self.assertEqual(status, 403)
        status, body, _ = request(self.server, "POST", "/api/platform",
                                  {"op": "calibration_fit", "rows": BTB_ROWS, "method": "fixed"})
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertTrue(result["ok"])
        self.assertAlmostEqual(result["fit"]["intercept"], -7.1864803569, places=6)
        status, body, _ = request(self.server, "POST", "/api/platform",
                                  {"op": "process_text", "text": "ph,a450,a607\n6.8,0.25,0.1"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["kind"], "calibration_rows")

    def test_latched_motor_requires_explicit_recovery_before_anchoring(self):
        def motor(action, **body):
            return request(self.server, "POST", "/api/platform",
                           {"op": "motor_command", "action": action, "body": body})

        self.platform.motor.state.update(estop_latched=True, estop_confirmed=False)
        self.assertEqual(motor("connect")[0], 202)
        wait(self.platform, lambda s: s["motor"]["connected"], "latched reconnect")
        config = {"ids": [1, 2, 3], "long_id": 1, "confirmed": True}
        self.assertEqual(motor("configure", **config)[0], 400)
        self.assertEqual(motor("restore_drives", confirmed=True)[0], 400)
        self.assertEqual(motor("clear_estop", confirmed=False)[0], 400)
        self.assertEqual(motor("clear_estop", confirmed=True)[0], 202)
        restored = wait(self.platform, lambda s: not s["motor"]["estop_latched"], "drive recovery")["motor"]
        self.assertTrue(all(not a["anchored"] for a in restored["axes"]))
        self.assertEqual(motor("configure", **config)[0], 202)
        wait(self.platform, lambda s: s["motor"]["configured"] and not s["motor"]["busy"], "configure")
        positions = [{"axis": i, "mm": mm} for i, mm in enumerate((100, 30, 30), 1)]
        self.assertEqual(motor("anchor", confirmed=True, positions=positions)[0], 202)
        state = wait(self.platform, lambda s: all(a["anchored"] for a in s["motor"]["axes"]), "measure")
        self.assertEqual([a["position_mm"] for a in state["motor"]["axes"]], [100, 30, 30])
        self.assertFalse({"move_continuous", "pump_start"} & {op for op, _ in self.platform.motor.transport.calls})


if __name__ == "__main__":
    unittest.main()
