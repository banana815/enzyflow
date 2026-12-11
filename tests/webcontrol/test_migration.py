import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.migrate_legacy_records import main


class MigrationTests(unittest.TestCase):
    def test_copies_positions_calibrations_captures_and_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "legacy"
            dest = root / "platform"
            (legacy / "webcontrol/runtime").mkdir(parents=True)
            (legacy / "webcontrol/runtime/positions.json").write_text('{"legacy": true}\n')
            (legacy / "webcontrol/runtime/events.jsonl").write_text('{"event": "old"}\n')
            calibration = legacy / "spectrometer/runtime/web/calibrations/cal-20261201-000000-abcdef12.json"
            calibration.parent.mkdir(parents=True)
            calibration.write_text('{"schema": 1}\n')
            saved = calibration.parent / "saved" / "100" / "12011427.json"
            saved.parent.mkdir(parents=True)
            saved.write_text('{"saved": true}\n')
            captures = legacy / "spectrometer/runtime/web/captures"
            captures.mkdir(parents=True)
            (captures / "100mm.json").write_text('{"capture": true}\n')
            (captures / ".DS_Store").write_bytes(b"ignored")
            (legacy / "spectrometer/runtime/web/halogen-reference.json").write_text('{"reference": true}\n')
            with patch("tools.migrate_legacy_records.platform_running", return_value=False):
                self.assertEqual(main(["--legacy-root", str(legacy), "--dest", str(dest)]), 0)
            self.assertEqual(json.loads((dest / "motor/positions.json").read_text()), {"legacy": True})
            self.assertTrue((dest / "motor/legacy-events.jsonl").is_file())
            self.assertTrue((dest / "spectrometer/calibrations" / calibration.name).is_file())
            self.assertTrue((dest / "spectrometer/calibrations/saved/100/12011427.json").is_file())
            self.assertTrue((dest / "spectrometer/captures/100mm.json").is_file())
            self.assertFalse((dest / "spectrometer/captures/.DS_Store").exists())
            report = json.loads((dest / "migration.json").read_text())
            self.assertEqual(report["counts"]["calibrations"], 2)
            self.assertEqual(report["counts"]["captures"], 1)
            self.assertEqual(report["counts"]["positions"], 1)

    def test_conflicting_current_position_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy = root / "legacy"
            dest = root / "platform"
            (legacy / "webcontrol/runtime").mkdir(parents=True)
            (legacy / "webcontrol/runtime/positions.json").write_text('{"legacy": true}\n')
            (dest / "motor").mkdir(parents=True)
            (dest / "motor/positions.json").write_text('{"current": true}\n')
            with patch("tools.migrate_legacy_records.platform_running", return_value=False):
                self.assertEqual(main(["--legacy-root", str(legacy), "--dest", str(dest)]), 0)
            self.assertEqual(json.loads((dest / "motor/positions.json").read_text()), {"current": True})
            copies = list((dest / "motor").glob("positions.legacy-*.json"))
            self.assertEqual(len(copies), 1)
            self.assertEqual(json.loads(copies[0].read_text()), {"legacy": True})
            report = json.loads((dest / "migration.json").read_text())
            self.assertEqual(report["counts"]["conflicts"], 1)


if __name__ == "__main__":
    unittest.main()
