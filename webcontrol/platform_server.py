"""All-in-one local platform: motor, spectrometer, status and analysis (8770)."""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
from pathlib import Path
import threading
import webbrowser

from .errors import APIError
from .http_common import LocalHandler, LocalHTTPServer, STATIC
from .platform_service import DEFAULT_DATA, Platform, json_safe

PAGES = {
    "/": "platform-shell.html",
    "/app": "platform-shell.html",
    "/setup": "platform-setup.html",
    "/status": "platform-status.html",
    "/analysis": "platform-analysis.html",
}


class PlatformServer(LocalHTTPServer):
    service = "platform"
    api_version = 1
    page = "platform-setup.html"
    max_body = 2 * 1024 * 1024
    frame_ancestors = "'self'"

    def __init__(self, platform, port=8770, token=None):
        self.platform = platform
        self.demo = platform.demo
        super().__init__(Handler, port, token)

    def server_close(self):
        try:
            super().server_close()
        finally:
            self.platform.close()


class Handler(LocalHandler):
    def _respond(self, status, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json_safe(body)
        return super()._respond(status, body, content_type)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in PAGES:
            if not self._host_allowed() or not self._origin_allowed():
                self._respond(403, {"ok": False, "error": "仅允许本机页面访问。"})
                return
            file = STATIC / PAGES[path]
            if not file.is_file():
                self._respond(503, "平台页面尚未安装。", "text/plain; charset=utf-8")
                return
            page = file.read_text(encoding="utf-8").replace(
                "__ENZYFLOW_TOKEN__", self.server.token)
            if "embed=1" in self.path:
                page = page.replace("<body>", '<body class="embedded">', 1)
            self._respond(200, page, "text/html; charset=utf-8")
            return
        super().do_GET()

    def get_api(self, path):
        platform = self.server.platform
        if path == "/api/platform-state":
            try:
                self._respond(200, platform.snapshot())
            except Exception as exc:
                self._respond(500, {"ok": False, "error": str(exc)})
            return True
        if path == "/api/platform-devices":
            try:
                self._respond(200, {"devices": platform.spectrometer.devices()})
            except Exception as exc:
                self._respond(503, {"ok": False, "error": str(exc)})
            return True
        if path == "/api/platform-files":
            self._respond(200, {"files": platform.list_files()})
            return True
        if path == "/api/platform-preview":
            with platform.spectrometer.lock:
                preview = platform.spectrometer.preview
            self._respond(200 if preview else 404, preview or b"", "image/jpeg")
            return True
        if path.startswith("/api/platform-file/"):
            from urllib.parse import unquote
            relative = unquote(path[len("/api/platform-file/"):])
            try:
                file = platform._resolve_file(relative)
            except ValueError as exc:
                self._respond(404, {"ok": False, "error": str(exc)})
                return True
            allowed = file.is_relative_to((platform.data_dir / "spectrometer/captures").resolve()) \
                or file.is_relative_to((platform.data_dir / "runs").resolve())
            if not allowed:
                self._respond(404, {"ok": False, "error": "文件不存在。"})
                return True
            with file.open("rb") as handle:
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(str(file))[0] or "application/octet-stream")
                self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" +
                                 __import__("urllib.parse", fromlist=["quote"]).quote(file.name))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                remaining = os.fstat(handle.fileno()).st_size
                while remaining:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    remaining -= len(chunk)
            return True
        return False

    def post_api(self, path, body):
        if path != "/api/platform":
            raise APIError("未知平台接口。", 404)
        platform = self.server.platform
        op = body.get("op")
        try:
            if op == "settings_update":
                return platform.update_settings(body.get("settings") or {})
            if op == "speed_select":
                return platform.set_speed(body.get("index"))
            if op == "background_add":
                return platform.add_background(body.get("position_mm"), body.get("history_id"))
            if op == "background_remove":
                return platform.remove_background(body.get("index"), body.get("history_id"),
                                                  body.get("position_mm"))
            if op == "background_rename":
                return platform.rename_background(body.get("index"), body.get("name"))
            if op == "history_rename":
                return platform.rename_history(body.get("history_id"), body.get("name"))
            if op == "background_select":
                return platform.select_background(body.get("history_id"))
            if op == "normalization_select":
                return platform.select_background(body.get("history_id"), normalization=True)
            if op == "baseline_capture":
                return platform.capture_baseline(body.get("name"), body.get("confirmed"))
            if op == "auto_baseline_start":
                return platform.start_auto_baseline(body.get("water_confirmed"), body.get("path_confirmed"))
            if op == "auto_baseline_cancel":
                return platform.cancel_auto_baseline()
            if op in ("position_start", "position_pause", "position_resume", "position_cancel"):
                return platform.position_command(op, body)
            if op == "motor_command":
                return platform.motor_command(body.get("action"), body.get("body") or {})
            if op == "spectrometer_command":
                return platform.spectrometer_command(body.get("command") or {})
            if op == "run_start":
                return platform.start_run(body.get("plan_id"), body.get("confirmed"), body.get("scan_long", False),
                                          mode=body.get("mode"))
            if op == "run_stop":
                return platform.stop_run()
            if op == "run_pause":
                return platform.pause_run()
            if op == "run_resume":
                return platform.resume_run(body.get("confirmed"))
            if op == "run_record":
                return {"ok": True, "point": platform.record_point(body.get("source") or "manual")}
            if op == "calibration_fit":
                return {"ok": True, "fit": platform.fit_calibration(
                    body.get("rows"), body.get("method") or "fixed", body.get("save") is True)}
            if op == "analysis_curve":
                return {"ok": True, "points": platform.analysis_curve()}
            if op == "process_text":
                return {"ok": True, **platform.process_text(body.get("text"), body.get("column"))}
            if op == "process_file":
                return {"ok": True, **platform.process_file(body.get("relative"), body.get("column"))}
            raise APIError("未知平台操作。", 404)
        except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
            raise APIError(str(exc)) from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description="Enzyflow 实验一体化平台")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--demo", action="store_true", help="模拟电机与光谱仪，绝不访问硬件")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA))
    options = parser.parse_args(argv)
    if not 1024 <= options.port <= 65535:
        parser.error("端口必须在 1024–65535。")
    platform = Platform(demo=options.demo, data_dir=options.data_dir)
    server = None
    try:
        server = PlatformServer(platform, options.port)
        url = "http://127.0.0.1:%d/" % options.port
        print("ENZYFLOW_PLATFORM_READY " + url + (" (模拟模式)" if options.demo else ""), flush=True)
        if not options.no_browser:
            threading.Timer(0.3, lambda: webbrowser.open(url)).start()
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        if server:
            server.server_close()
        else:
            platform.close()


if __name__ == "__main__":
    main()
