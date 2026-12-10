import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest
from unittest.mock import patch
import test_controller as fixtures
from webcontrol.controller import Controller, APIError
from webcontrol.position_store import read
from webcontrol.transport import ResponseTimeout

class PositionTests(fixtures.ControllerTests):
    # Use the existing motion/session regressions with disk persistence as well.
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.c.position_path = Path(self.tmp.name)/'positions.json'
    def tearDown(self):
        super().tearDown()
        self.tmp.cleanup()
    def test_completed_position_survives_reconnect_without_motion(self):
        self.ready()
        self.post('move',axis=1,target_mm=55,rpm=12);self.run_job()
        saved=read(self.c.position_path)
        self.assertTrue(saved['reliable']);self.assertEqual(saved['axes'][0]['position_mm'],55)
        calls=len(self.jogs())
        self.post('disconnect');self.c.step();self.post('connect');self.c.step()
        self.assertEqual(self.c.snapshot()['axes'][0]['position_mm'],55)
        self.assertEqual(len(self.jogs()),calls)
    def test_disconnect_does_not_restore_if_counts_change(self):
        self.ready()
        self.post('disconnect');self.c.step()
        self.transport.state['counts']['1'] += 400
        self.post('connect');self.c.step()
        self.assertFalse(self.c.snapshot()['axes'][0]['anchored'])
        self.assertFalse(read(self.c.position_path)['reliable'])
        self.assertEqual(self.jogs(), [])
    def test_long_gap_even_with_same_counts_requires_remeasurement(self):
        self.ready()
        self.post('disconnect');self.c.step()
        self.c.saved_positions['saved_at'] = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat()
        self.post('connect');self.c.step()
        self.assertFalse(self.c.snapshot()['axes'][0]['anchored'])
        self.assertFalse(self.c.snapshot()['position_reconnect_eligible'])
        with self.assertRaisesRegex(APIError, '近期'):
            self.post('restore_positions')
    def test_resumed_idle_poll_with_repeated_firmware_timestamp_is_not_fresh(self):
        self.ready()
        self.post('anchor', positions=[dict(axis=i, mm=mm) for i, mm in enumerate((100, 30, 30), 1)],
                  confirmed=True)
        self.c.step()
        raw = self.transport.request
        def cached(op, args):
            state = raw(op, args)
            state['last_feedback_ms'] = 42
            return state
        with patch.object(self.transport, 'request', side_effect=cached):
            self.clock.now = 2
            self.c.step()
            stale = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat()
            self.c.saved_positions['saved_at'] = stale
            self.clock.now = 4.1
            self.c.step()
        self.assertEqual(self.c.saved_positions['saved_at'], stale)
        self.assertFalse(self.c.snapshot()['position_reconnect_eligible'])
    def test_idle_timeout_without_stop_receipt_still_cannot_restore(self):
        self.ready()
        with patch.object(self.transport, 'request', side_effect=ResponseTimeout('超时')):
            self.clock.now = 2
            self.c.step()
        self.assertFalse(read(self.c.position_path)['reliable'])
        self.assertFalse(self.c.snapshot()['position_reconnect_eligible'])
    def test_manual_save_positions_writes_current_checkpoint(self):
        self.ready()
        before = len(self.transport.calls)
        self.post('save_positions')
        self.c.step()
        self.assertEqual(self.transport.calls[before:], [('status', {})])
        saved = read(self.c.position_path)
        self.assertTrue(saved['reliable'])
        self.assertEqual(saved['axes'][0]['position_mm'], 51)

    def test_idle_poll_and_manual_save_cannot_revalidate_invalid_checkpoint(self):
        self.ready()
        self.post('anchor', positions=[dict(axis=i, mm=mm) for i, mm in enumerate((100, 30, 30), 1)],
                  confirmed=True)
        self.c.step()
        self.c._mark_positions_pending('回执丢失')
        self.clock.now += 2.1
        self.c.step()
        self.assertFalse(read(self.c.position_path)['reliable'])
        self.post('save_positions')
        self.c.step()
        self.assertFalse(read(self.c.position_path)['reliable'])

    def test_crash_marker_blocks_stale_position_restore(self):
        self.ready()
        self.post('move',axis=1,target_mm=60,rpm=12);self.c.step()
        self.assertFalse(read(self.c.position_path)['reliable'])
        with self.assertRaises(APIError):
            self.post('restore_positions')

    def test_one_confirmation_sets_and_saves_all_three_positions(self):
        self.ready()
        positions = [dict(axis=axis, mm=position) for axis, position in enumerate((130, 80, 90), 1)]
        with self.assertRaises(APIError):
            self.post('anchor', positions=positions[:2] + [dict(axis=3, mm=900)], confirmed=True)
        self.assertEqual(self.c.snapshot()['axes'][0]['position_mm'], 51)
        self.post('anchor', positions=positions, confirmed=True)
        self.c.step()
        saved = read(self.c.position_path)
        self.assertEqual([axis['position_mm'] for axis in saved['axes']], [130, 80, 90])
        self.assertEqual(self.jogs(), [])
        self.post('configure', ids=[1, 2, 3], long_id=1, confirmed=True)
        self.c.step()
        self.post('anchor', axis=1, mm=131, confirmed=True)
        self.c.step()
        saved = read(self.c.position_path)
        self.assertEqual([axis['id'] for axis in saved['axes']], [1])
        self.assertEqual(saved['reference_positions'], {'2': 80, '3': 90})
    def test_position_write_failure_prevents_motion(self):
        self.ready()
        self.post('move',axis=1,target_mm=60,rpm=12)
        with patch('webcontrol.position_store.write',side_effect=OSError('disk full')):
            self.c.step()
        self.assertEqual(self.jogs(),[])
    def test_completed_positions_loaded_after_server_restart(self):
        self.ready()
        restarted_transport = fixtures.ControlledDemo()
        c=Controller(lambda:restarted_transport,log_path=self.c.position_path.with_name('events.jsonl'),autostart=False)
        self.assertEqual(c.snapshot()['saved_positions']['axes'][0]['position_mm'],51)
        try:
            c.submit('claim', {'client_id': 'restart'})
            c.step()
            axis = c.snapshot()['axes'][0]
            self.assertTrue(axis['anchored'])
            self.assertEqual(axis['position_mm'], 51)
            self.assertNotIn('move_continuous', [op for op, _ in restarted_transport.calls])
        finally:
            c.close()

    def test_emergency_stop_saves_reference_and_never_restores_it(self):
        self.ready()
        axis = self.c.snapshot()['axes'][0]
        axis['position_mm'] += 0.5
        self.post('emergency_stop')
        with patch.object(self.transport, 'finish_emergency', return_value={
                'confirmed': False, 'stopped_axes': [axis]}):
            self.c.step()
        saved = read(self.c.position_path)
        self.assertFalse(saved['reliable'])
        self.assertIn('急停后编码器静止读数', saved['reason'])
        self.assertEqual(saved['axes'][0]['position_mm'], axis['position_mm'])
        self.assertTrue(self.c.snapshot()['estop_latched'])

    def test_anchor_defaults_reuse_mechanical_settings(self):
        self.ready()
        self.post('anchor', axis=1, mm=52, sign=1, lead=2, confirmed=True)
        self.c.step()
        self.post('anchor', axis=1, mm=53, confirmed=True)
        self.c.step()
        saved = read(self.c.position_path)['axes'][0]
        self.assertEqual((saved['position_mm'], saved['forward_sign'], saved['lead_mm']), (53, 1, 2))
