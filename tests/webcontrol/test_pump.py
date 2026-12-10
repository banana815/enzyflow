"""Host scheduling against real firmware RPC on a timed fake motor bus."""
import sys
from pathlib import Path
import unittest
ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'firmware/lib'),str(ROOT/'tests/firmware')]
from enzyflow.motor_web import MotorRPC
from test_syringe_pump import FlowBus
from test_motor_safety import FakeClock
from webcontrol.controller import Controller, APIError
from webcontrol.transport import DeviceError

class RPCTransport:
    port='fake-wire'
    device='fake-board'
    def __init__(self,clock):self.bus=FlowBus(clock);self.rpc=MotorRPC(self.bus,clock,session='pump-test');self.seq=0;self.session=None;self.calls=[]
    def connect(self):self.session=self.rpc.session;return self.rpc.state()
    def request(self,op,args=None):
        self.calls.append(op)
        self.seq+=1
        r=self.rpc.handle(dict(id=str(self.seq),seq=self.seq,session=self.session,op=op,args=args or {}))
        if not r['ok']:raise DeviceError(r['error']['message'])
        return r['result']
    def close(self,graceful=False):self.rpc.lock();self.session=None

class HostPumpTests(unittest.TestCase):
    def setUp(self):
        self.clock=FakeClock();self.t=RPCTransport(self.clock)
        self.c=Controller(lambda:self.t,clock=lambda:self.clock.now/1000,autostart=False,motion_rpm_cap=40);self.n=0
        self.post('claim');self.c.step()
        self.post('configure',ids=[1,2,3],long_id=1,confirmed=True);self.c.step()
        for i in (2,3):self.post('anchor',axis=i,mm=100,sign=-1,lead=4,confirmed=True);self.c.step()
        self.post('heartbeat')
    def tearDown(self):self.c.close()
    def post(self,op,**args):
        self.n+=1;return self.c.submit(op,dict(client_id='page',request_id=str(self.n),**args))
    def start(self):
        return self.post('pump_start',items=[dict(axis=i,direction=1,remaining_mm=10) for i in (2,3)],confirmed=True)
    def test_continuous_worker_heartbeats_and_user_stop(self):
        self.start();self.c.step()
        self.assertEqual(self.c.snapshot()['job']['kind'],'pump')
        for _ in range(200):
            self.clock.sleep_ms(300);self.post('heartbeat');self.c.step()
        self.assertEqual(len(self.t.bus.starts),2)
        self.assertAlmostEqual(self.c.snapshot()['job']['members'][0]['volume_ml'],1,places=4)
        self.post('stop');self.c.step()
        self.assertFalse(self.t.bus.rates);self.assertEqual(self.c.snapshot()['job']['state'],'cancelled')

    def test_40rpm_formal_positioning_preserves_stop_and_recovery_limits(self):
        self.post("anchor", axis=1, mm=100, sign=-1, lead=4, confirmed=True)
        self.c.step()
        with self.assertRaises(APIError):
            self.post("move", axis=1, target_mm=101, rpm=41)
        with self.assertRaises(APIError):
            self.post("recover", axis=1, delta_mm=0.2, rpm=40, confirmed=True)
        self.assertFalse(self.t.bus.moves)
        self.post("move_group", moves=[dict(axis=i, target_mm=100.5, rpm=40) for i in (1,2,3)])
        self.c.step()
        for _ in range(15):
            self.clock.sleep_ms(100)
            self.post("heartbeat")
            self.c.step()
        self.assertEqual(self.t.bus.moves, [(i, -6400, 40) for i in (1,2,3)])
        state = self.c.snapshot()
        self.assertEqual(state["rpm_max"], 40)
        self.assertEqual(state["job"]["state"], "done")
        self.assertAlmostEqual(state["axes"][0]["position_mm"], 100.5)
    def test_stop_while_queued_never_sends_start(self):
        reply = self.start()
        self.assertEqual(reply["state"]["job"]["state"], "queued")
        self.post("stop")
        self.c.step()
        job = self.c.snapshot()["job"]
        self.assertEqual(job["state"], "cancelled")
        self.assertNotIn("acknowledged_at", job)
        self.assertFalse(self.t.bus.starts)

    def test_stop_fault_blocks_motion_but_does_not_prevent_explicit_recovery(self):
        self.start()
        self.c.step()
        self.t.bus.brake_drift[2] = lambda elapsed: -int(elapsed*0.4)
        self.post("stop")
        self.c.step()
        state = self.c.snapshot()
        self.assertTrue(state["pump"]["stop_fault"])
        self.assertFalse(state["busy"])
        self.assertFalse(state["estop_latched"])
        self.assertEqual(state["job"]["state"], "failed")
        self.assertIn("ID2", state["job"]["error"])
        calls = len(self.t.calls)
        self.c.step()
        self.assertTrue(all(op == "status" for op in self.t.calls[calls:]))
        with self.assertRaisesRegex(APIError, "恢复驱动"):
            self.start()
        self.t.bus.brake_drift.clear()
        self.post("heartbeat")
        self.post("restore_drives", confirmed=True)
        self.c.step()
        self.assertFalse(self.c.snapshot()["pump"]["stop_fault"])
        self.assertFalse(self.c.snapshot()["axes"][1]["anchored"])
        self.assertEqual(len(self.t.bus.starts), 2)  # recovery never restarts an old dose
        for i in (2, 3):
            self.post("anchor", axis=i, mm=101, sign=-1, lead=4, confirmed=True)
            self.c.step()
        self.start()
        self.c.step()
        self.assertEqual(self.c.snapshot()["job"]["state"], "running")

    def test_scan_command_uses_same_pump_job_and_is_not_replayed(self):
        self.post("anchor", axis=1, mm=99, sign=-1, lead=4, confirmed=True)
        self.c.step()
        segments = [dict(distance_mm=5, flow_ml_min=rate) for rate in (0.5, 0.75, 1.0)]
        self.post("pump_start", items=[dict(axis=i, direction=1, remaining_mm=30, segments=segments)
                                       for i in (2, 3)], confirmed=True, scan_long=True)
        self.c.step()
        job = self.c.snapshot()["job"]["id"]
        command = {"client_id": "page", "request_id": "scan-once", "job_id": job,
                   "scan": {"phase": 0, "target_mm": 100, "token": 1}}
        self.c.submit("pump_scan", command)
        self.c.step()
        for _ in range(5):
            self.clock.sleep_ms(300)
            self.post("heartbeat")
            self.c.step()
        self.assertEqual(self.c.snapshot()["pump"]["scan"]["state"], "held")
        self.assertEqual(len(self.t.bus.moves), 1)
        self.assertTrue(self.c.submit("pump_scan", command)["duplicate"])
        self.assertEqual(len(self.t.bus.moves), 1)
        with self.assertRaises(APIError):
            self.post("move", axis=1, target_mm=140)
        self.post("pump_scan", job_id=job, scan={"release": 1})
        self.post("stop")
        self.c.step()
        self.assertFalse(self.t.bus.rates)
        self.assertFalse(self.t.bus.finite)
        self.assertEqual(set(self.t.bus.stops), {2, 3})

    def test_confirmed_scan_start_refusal_retains_anchors_without_replaying(self):
        self.post("anchor", axis=1, mm=100, sign=-1, lead=4, confirmed=True)
        self.c.step()
        self.t.bus.driver_flags.update({(1, 0x2C): 8, (1, 0x2F): 1})
        segments = [dict(distance_mm=5, flow_ml_min=rate) for rate in (0.5, 0.75, 1.0)]
        self.post("pump_start", items=[dict(axis=i, direction=1, remaining_mm=30, segments=segments)
                                       for i in (2, 3)], confirmed=True, scan_long=True)
        self.c.step()
        self.c.step()
        state = self.c.snapshot()
        self.assertTrue(state["job"]["start_refused"])
        self.assertTrue(state["job"]["stop_confirmed"])
        self.assertNotIn("acknowledged_at", state["job"])
        self.assertTrue(all(a["anchored"] for a in state["axes"]))
        self.assertFalse(self.t.bus.starts)

    def test_firmware_reports_stall_separately_from_confirmed_stop(self):
        self.start()
        self.c.step()
        self.t.bus.rates[2] = 0
        for _ in range(30):
            self.clock.sleep_ms(300)
            self.post("heartbeat")
            self.c.step()
            state = self.c.snapshot()
            if state["job"]["state"] == "failed":
                break
        self.assertEqual(state["job"]["feedback_fault"]["axis"], 2)
        self.assertIn("未检测到推进", state["job"]["error"])
        self.assertTrue(state["job"]["stop_confirmed"])
        self.assertFalse(state["saved_positions"]["reliable"])
        self.assertTrue(all(not a["anchored"] for a in state["axes"]))
        self.assertEqual(len(self.t.bus.starts), 2)

    def test_legacy_final_stop_is_distinct_from_per_axis_completion_fault(self):
        reason = "单轴注射完成后仍在移动"
        cases = [
            ({}, reason, True),
            ({"stop_fault": True}, reason, False),
            ({"stop_fault": None}, reason, False),
            ({"stop_confirmed": False}, reason, False),
            ({}, "注射方向、速度或编码器反馈异常", False),
        ]
        for overrides, reported_reason, expected in cases:
            with self.subTest(overrides=overrides, reason=reported_reason):
                self.c.close()
                self.setUp()
                self.start()
                self.c.step()
                self.t.rpc.pump.stop(reported_reason)
                original = self.t.request

                def legacy_request(op, args):
                    result = original(op, args)
                    if op == "pump_heartbeat":
                        result["pump"].pop("stop_confirmed")
                        result["pump"].update(overrides)
                    return result

                self.t.request = legacy_request
                try:
                    self.c.step()
                finally:
                    self.t.request = original
                state = self.c.snapshot()
                self.assertEqual(state["job"]["state"], "failed")
                self.assertEqual(state["job"]["stop_confirmed"], expected)
                self.assertFalse(state["saved_positions"]["reliable"])
                self.assertTrue(all(not a["anchored"] for a in state["axes"]))
    def test_independent_rates_reach_firmware_and_job(self):
        self.post('pump_start',items=[dict(axis=i,direction=1,remaining_mm=10,flow_ml_min=f) for i,f in ((2,.5),(3,2))],confirmed=True)
        self.c.step()
        for _ in range(200):
            self.clock.sleep_ms(300);self.post('heartbeat');self.c.step()
        members=self.c.snapshot()['job']['members']
        for m,f in zip(members,(.5,2)):
            self.assertEqual(m['flow_ml_min'],f)
            self.assertAlmostEqual(m['volume_ml'],f,places=4)
        self.assertEqual(len(self.t.bus.starts),2)
    def test_volume_plan_runs_on_firmware_and_checkpoints_final_positions(self):
        from enzyflow.syringe_pump import AREA_MM2
        items = [dict(axis=i, direction=1, remaining_mm=2,
                      target_volume_ml=AREA_MM2/1000,
                      segments=[dict(distance_mm=0.5, flow_ml_min=rate)
                                for rate in (0.5, 1.0)])
                 for i in (2, 3)]
        self.post('pump_start', items=items, confirmed=True)
        self.c.step()
        for _ in range(200):
            self.clock.sleep_ms(300)
            self.post('heartbeat')
            self.c.step()
            if self.c.snapshot()['job']['state'] != 'running':
                break
        state = self.c.snapshot()
        self.assertEqual(state['job']['state'], 'done', state['job'])
        self.assertTrue(state['saved_positions']['reliable'])
        self.assertEqual(len(self.t.bus.starts), 4)
        for a in state['saved_positions']['axes']:
            self.assertAlmostEqual(a['position_mm'], 101, delta=0.05)

    def test_invalid_rate_or_old_firmware_rejected_before_start(self):
        for flow in (0,-1,3.251,True):
            with self.assertRaises(APIError):
                self.post('pump_start',items=[dict(axis=i,direction=1,remaining_mm=10,flow_ml_min=f) for i,f in ((2,.5),(3,flow))],confirmed=True)
        self.c.state.pop('pump_max_flow_4mm_ml_min')
        with self.assertRaises(APIError):
            self.post('pump_start', items=[dict(axis=i,direction=1,remaining_mm=10,flow_ml_min=3.25)
                                          for i in (2,3)], confirmed=True)
        self.c.state['capabilities'].remove('pump_rates')
        with self.assertRaises(APIError):self.start()
        self.assertEqual(self.t.bus.starts,[])

    def test_6p5_ml_min_reaches_firmware_and_both_axes(self):
        self.post('pump_start', items=[dict(axis=i,direction=1,remaining_mm=10,flow_ml_min=3.25)
                                      for i in (2,3)], confirmed=True)
        self.c.step()
        state = self.c.snapshot()
        self.assertEqual(state['job']['state'], 'running')
        self.assertEqual(state['pump']['total_flow_ml_min'], 6.5)
        self.assertEqual(len(self.t.bus.starts), 2)

    def test_distance_plan_and_constant_rate_can_run_together(self):
        self.post('pump_start', confirmed=True, items=[
            dict(axis=2, direction=1, remaining_mm=3, segments=[
                dict(distance_mm=0.5, flow_ml_min=1), dict(distance_mm=0.5, flow_ml_min=2)]),
            dict(axis=3, direction=1, remaining_mm=3, flow_ml_min=1),
        ])
        self.c.step()
        for _ in range(300):
            self.clock.sleep_ms(300)
            self.post('heartbeat')
            self.c.step()
            if self.c.snapshot()['job']['state'] != 'running':
                break
        job = self.c.snapshot()['job']
        self.assertEqual(job['state'], 'done', job)
        self.assertEqual([member['distance_mm'] for member in job['members']], [1, 2])
        self.assertEqual(len(self.t.bus.starts), 3)
    def test_page_lease_loss_brakes_both_axes(self):
        self.start();self.c.step();self.clock.sleep_ms(6000);self.c.step()
        self.assertFalse(self.t.bus.rates);self.assertEqual(self.t.bus.stops,[2,3])
    def test_different_motion_rejected_during_pump(self):
        self.start();self.c.step()
        with self.assertRaises(APIError):self.post('jog',axis=2,delta_mm=.5,rpm=6)
    def test_missing_remaining_or_long_axis_rejected_before_uart(self):
        for items in ([dict(axis=1,direction=1,remaining_mm=10),dict(axis=3,direction=1,remaining_mm=10)],
                      [dict(axis=2,direction=1,remaining_mm=0),dict(axis=3,direction=1,remaining_mm=10)]):
            with self.assertRaises(APIError):self.post('pump_start',items=items,confirmed=True)
        self.assertEqual(self.t.bus.starts,[])
    def test_disconnect_brakes_before_serial_close(self):
        self.start();self.c.step();self.post('disconnect');self.c.step()
        self.assertEqual(self.t.bus.stops,[2,3]);self.assertFalse(self.c.snapshot()['connected'])
    def test_duplicate_start_response_does_not_queue_another_feed(self):
        body=dict(client_id='page',request_id='unique-pump',items=[dict(axis=i,direction=1,remaining_mm=10) for i in (2,3)],confirmed=True)
        self.c.submit('pump_start',body);self.c.step()
        self.assertTrue(self.c.submit('pump_start',body)['duplicate']);self.c.step()
        self.assertEqual(len(self.t.bus.starts),2)
