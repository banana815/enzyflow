import math
import struct
import unittest
from enzyflow.motor_web import MotorRPC, _read_line
from enzyflow.syringe_pump import AREA_MM2, MM_MIN
from enzyflow.motor_bus import MotorBus
from test_motor_safety import FakeClock
from test_motor_bus import UART, Clock

class FlowBus:
    def __init__(self,clock):
        self.clock=clock; self.counts={1:0,2:0,3:0}; self.rates={}; self.at=clock.now
        self.starts=[]; self.stops=[]; self.clears=[]; self.fail_start=None; self.fail_stop=None
        self.driver_flags={}
        self.braked_at={}
        self.brake_drift={}
        self.finite={}; self.moves=[]
    def update(self):
        dt=self.clock.now-self.at
        for i,rpm in self.rates.items(): self.counts[i]+=rpm*51200*dt/60000
        for i,(destination,rpm) in list(self.finite.items()):
            distance=destination-self.counts[i]
            travel=min(abs(distance),rpm*51200*dt/60000)
            self.counts[i]+=math.copysign(travel,distance)
            if travel >= abs(distance): del self.finite[i]
        self.at=self.clock.now
    def read_pulses(self,i):
        self.update()
        drift = self.brake_drift[i](self.clock.now-self.braked_at[i]) if i in self.brake_drift and i in self.braked_at else 0
        return round(self.counts[i])+drift
    def read_driver_flag(self,i,op): return self.driver_flags.get((i,op),0)
    def _velocity(self,i,rpm):
        self.update();self.starts.append((i,rpm));self.rates[i]=rpm
        if i==self.fail_start: raise OSError('ambiguous start')
    def _move_reset_pulses(self,i,pulses,rpm):
        self.update(); self.moves.append((i,pulses,rpm))
        self.finite[i]=(self.counts[i]+pulses,rpm)
        if i==self.fail_start: raise OSError('ambiguous finite start')
    def _brake(self,i):
        self.update();self.stops.append(i)
        if i==self.fail_stop: raise OSError('failed brake')
        self.braked_at.setdefault(i,self.clock.now)
        self.rates.pop(i,None)
        self.finite.pop(i,None)
    def _clear_brake(self,i): self.clears.append(i)

    def _brake_all(self):
        for i in (1,2,3):
            try:self._brake(i)
            except OSError:pass
    def _disable_all(self):
        self.update();self.rates.clear();self.finite.clear()
    def _disable(self,i):
        if i==self.fail_stop:raise OSError('disable ACK missing')
        self.update();self.rates.pop(i,None)
    def _enable(self,i):
        self.driver_flags[(i,0x2F)]=0

class PumpTests(unittest.TestCase):
    def setUp(self):
        self.clock=FakeClock();self.bus=FlowBus(self.clock);self.rpc=MotorRPC(self.bus,self.clock,session='test');self.seq=0
        self.call('configure',{'ids':[1,2,3],'long_id':1,'confirmed':True})
        for i in (2,3): self.call('anchor',{'axis':i,'mm':100,'sign':-1,'lead':4,'confirmed':True})
    def call(self,op,args):
        self.seq+=1
        r=self.rpc.handle({'id':str(self.seq),'seq':self.seq,'session':'test','op':op,'args':args})
        self.assertTrue(r['ok'],r)
        return r
    def items(self,remaining=10):
        return [{'axis':i,'direction':1,'remaining_mm':remaining} for i in (2,3)]
    def start(self,remaining=10): return self.call('pump_start',{'items':self.items(remaining),'confirmed':True})
    def test_one_ml_minute_each_without_restarting(self):
        self.start()
        for _ in range(200):
            self.clock.sleep_ms(300);self.call('pump_heartbeat',{})
        self.assertEqual(len(self.bus.starts),2)
        self.assertAlmostEqual(self.rpc.pump.members[0]['volume_ml'],1,places=4)
        self.assertAlmostEqual(self.rpc.pump.members[1]['volume_ml'],1,places=4)
        self.assertAlmostEqual(abs(self.bus.starts[0][1]),0.8616747377,places=8)
        self.assertTrue(self.rpc.pump.active)
    def test_independent_half_and_double_rate_one_minute(self):
        items=self.items()
        for item,flow in zip(items,(0.5,2.0)):item['flow_ml_min']=flow
        self.call('pump_start',{'items':items,'confirmed':True})
        for _ in range(200):
            self.clock.sleep_ms(300);self.call('pump_heartbeat',{})
        self.assertTrue(self.rpc.pump.active)
        self.assertEqual(len(self.bus.starts),2)
        for m,flow in zip(self.rpc.pump.members,(0.5,2.0)):
            self.assertAlmostEqual(m['volume_ml'],flow,places=4)
            self.assertAlmostEqual(m['rpm'],MM_MIN*flow/4)
        self.assertEqual(self.rpc.pump.state()['total_flow_ml_min'],2.5)
    def test_invalid_second_flow_never_starts_either_axis(self):
        for flow in (0,-1,0.01,3.251,float('nan'),float('inf'),True,'1',None):
            items=self.items();items[1]['flow_ml_min']=flow
            with self.assertRaises(ValueError):self.rpc.pump.start(items,1,True)
        self.assertEqual(self.bus.starts,[])
    def test_fast_axis_end_stops_both_at_independent_rates(self):
        items=self.items(1.5)
        for item,flow in zip(items,(0.5,2.0)):item['flow_ml_min']=flow
        self.call('pump_start',{'items':items,'confirmed':True})
        for _ in range(40):
            self.clock.sleep_ms(300);self.call('pump_heartbeat',{})
            if not self.rpc.pump.active:break
        self.assertFalse(self.rpc.pump.active)
        self.assertEqual(self.bus.stops,[2,3])
        a,b=self.rpc.pump.members
        self.assertAlmostEqual(b['volume_ml']/a['volume_ml'],4,places=2)
        self.assertIn('到达设定行程',self.rpc.pump.result)
    def test_segmented_axes_change_speed_and_finish_independently(self):
        items = self.items()
        plans = [((0.5, 1), (0.5, 2)), ((1.5, 0.5),)]
        for item, plan in zip(items, plans):
            item.update(flow_ml_min=plan[0][1],
                        target_volume_ml=sum(d for d, _ in plan)*AREA_MM2/1000,
                        segments=[dict(distance_mm=d, flow_ml_min=f) for d, f in plan])
        self.call('pump_start', {'items': items, 'confirmed':True})
        for _ in range(500):
            self.clock.sleep_ms(250)
            self.call('pump_heartbeat', {})
            if not self.rpc.pump.active:
                break
            if self.rpc.pump.members[0]['done'] and 3 not in self.rpc.pump.settling:
                self.assertNotIn(2, self.bus.rates)
                self.assertIn(3, self.bus.rates)
        self.assertIn('均已到达设定行程', self.rpc.pump.result)
        self.assertFalse(self.bus.rates)
        self.assertEqual([i for i, _ in self.bus.starts], [2, 3, 2])
        for member, item in zip(self.rpc.pump.members, items):
            self.assertAlmostEqual(member['volume_ml'], item['target_volume_ml'], delta=0.02)

    def start_scan(self, position=99):
        self.call('anchor', {'axis':1,'mm':position,'sign':-1,'lead':4,'confirmed':True})
        items = self.items(30)
        for item in items:
            item.update(flow_ml_min=0.5, target_volume_ml=15*AREA_MM2/1000,
                        segments=[dict(distance_mm=5, flow_ml_min=rate) for rate in (0.5, 0.75, 1.0)])
        self.call('pump_start', {'items':items,'confirmed':True,'scan_long':True,'scan_sync':True,'scan_zigzag':True})

    def reach_first_scan_point(self):
        order = {'phase':0,'target_mm':100,'token':1}
        self.call('pump_heartbeat', {'scan':order})
        for _ in range(8):
            self.clock.sleep_ms(150)
            self.call('pump_heartbeat', {})
        self.assertEqual(self.rpc.pump.scan, {'phase':0,'target_mm':100,'token':1,'state':'held',
                                             'held_count':self.rpc.pump.baseline[1],'hold_epoch':0})
        self.assertTrue(self.rpc.pump.active)

    def test_long_axis_moves_during_feed_only_until_hold_then_can_release(self):
        self.start_scan()
        self.reach_first_scan_point()
        self.assertEqual(self.bus.moves, [(1,-12800,40)])
        self.assertEqual([i for i, _ in self.bus.starts], [2,3])
        self.assertGreater(self.rpc.pump.members[0]['volume_ml'], 0)
        self.call('pump_heartbeat', {'scan':{'release':1}})
        self.call('pump_heartbeat', {'scan':{'phase':0,'target_mm':140,'token':2}})
        self.assertEqual(len(self.bus.moves), 2)
        self.assertEqual(self.rpc.pump.scan['state'], 'moving')
        self.call('stop_motion', {})
        self.assertEqual(set(self.bus.stops), {1,2,3})
        self.assertFalse(self.bus.finite)

    def test_scan_accepts_stationary_encoder_offset_after_previous_move(self):
        # A small static offset from the previous position receipt is not
        # evidence that the long axis is still moving.
        read = self.bus.read_pulses
        original_call = self.call
        def call(op, args):
            if op == 'pump_start':
                self.bus.counts[1] += 40
            return original_call(op, args)
        self.call = call
        self.start_scan()
        self.assertEqual(self.rpc.pump.baseline[1], read(1))
        self.assertTrue(self.rpc.pump.active)
        self.reach_first_scan_point()

    def test_scan_refused_before_motion_reports_verified_standstill(self):
        self.bus.driver_flags[(1, 0x2F)] = 1
        self.bus.driver_flags[(1, 0x2C)] = 8
        self.start_scan()
        receipt = self.rpc.cache[str(self.seq)][1]['result']
        self.assertTrue(receipt['pump_start_refused']['stop_confirmed'])
        self.assertIn('未发送推进指令', receipt['pump_start_refused']['reason'])
        self.assertTrue(all(a['anchored'] for a in receipt['axes']))
        self.assertFalse(self.bus.starts)

    def test_scan_rejects_real_encoder_motion_before_start(self):
        self.call('anchor', {'axis':1,'mm':99,'sign':-1,'lead':4,'confirmed':True})
        items = self.items(30)
        for item in items:
            item.update(flow_ml_min=0.5, target_volume_ml=15*AREA_MM2/1000,
                        segments=[dict(distance_mm=5, flow_ml_min=rate) for rate in (0.5, 0.75, 1.0)])
        self.bus.rates[1] = 0.3
        result = self.rpc.handle({'id':'drift','seq':self.seq+1,'session':'test','op':'pump_start',
                                  'args':{'items':items,'confirmed':True,'scan_long':True,'scan_sync':True,'scan_zigzag':True}})
        self.assertFalse(result['ok'])
        self.assertFalse(self.bus.starts)

    def test_all_nine_scan_locks_share_one_three_phase_run(self):
        self.call('anchor', {'axis':1,'mm':100,'sign':-1,'lead':4,'confirmed':True})
        segments = [dict(distance_mm=12, flow_ml_min=rate) for rate in (0.5, 0.75, 1.0)]
        items = [dict(axis=i, direction=1, remaining_mm=45, flow_ml_min=0.5, segments=segments,
                      target_volume_ml=36*AREA_MM2/1000) for i in (2,3)]
        self.call('pump_start', {'items':items,'confirmed':True,'scan_long':True,'scan_sync':True,'scan_zigzag':True})
        for index, targets in enumerate(((100,140,180),(180,140,100),(100,140,180))):
            if index:
                call = self.call('pump_heartbeat', {'scan':{'next_phase':index}})
                self.assertEqual(call['result']['pump']['scan']['target_mm'],targets[0])
            for point, target in enumerate(targets):
                token = index*3+point+1
                if not index or point:
                    self.call('pump_heartbeat', {'scan':{'phase':index,'target_mm':target,'token':token}})
                for _ in range(300):
                    self.clock.sleep_ms(300)
                    state = self.call('pump_heartbeat', {})['result']
                    if (state['pump']['scan'] or {}).get('state') == 'held':
                        break
                self.assertEqual({k: state['pump']['scan'][k] for k in ('state','phase','token','target_mm')},
                                 dict(state='held', phase=index, token=token, target_mm=target))
                self.assertEqual([m['phase'] for m in state['pump']['members']], [index,index])
                self.call('pump_heartbeat', {'scan':{'release':token}})
        self.call('pump_heartbeat', {'scan':{'finish_scan':True}})
        self.assertEqual(self.rpc.pump.result, '三档扫描采样完成，已停止注射')
        self.assertTrue(self.rpc.pump.stop_confirmed)
        self.assertEqual(len(self.bus.moves), 6)
        self.assertEqual([i for i, _ in self.bus.starts], [2,3,2,3,2,3])
        self.assertEqual(sorted(self.bus.stops), [2,3])
        self.assertEqual(sorted(self.bus.clears), [2,3])
        self.call('pump_start', {'items': self.items(), 'confirmed': True})
        self.assertTrue(self.rpc.pump.active)

    def test_single_syringe_capacity_applies_before_actuators(self):
        items = self.items(100)
        for item in items:
            item.update(flow_ml_min=1, target_volume_ml=16.01,
                        segments=[dict(distance_mm=16.01*1000/AREA_MM2,flow_ml_min=1)])
        with self.assertRaisesRegex(ValueError,'16mL'):
            self.rpc.pump.start(items,1,True)
        self.assertFalse(self.bus.starts)
        self.start(100)
        self.assertTrue(all(m['distance_mm']*AREA_MM2/1000 <= 16.000001 for m in self.rpc.pump.members))

    def test_scan_reaching_phase_budget_without_three_completed_points_never_switches(self):
        self.start_scan()
        for _ in range(700):
            self.clock.sleep_ms(250)
            self.call('pump_heartbeat', {})
            if not self.rpc.pump.active:
                break
        self.assertFalse(self.rpc.pump.active)
        self.assertIn('未自动换档', self.rpc.pump.result)
        self.assertEqual([i for i, _ in self.bus.starts], [2,3])

    def test_locked_scan_refuses_another_move_and_leaves_stationary_long_axis_alone(self):
        self.start_scan()
        self.reach_first_scan_point()
        response = self.rpc.handle({'id':'locked','seq':self.seq+1,'session':'test',
            'op':'pump_heartbeat','args':{'scan':{'phase':0,'target_mm':140,'token':2}}})
        self.assertFalse(response['ok'])
        self.assertEqual(len(self.bus.moves), 1)
        self.assertFalse(self.rpc.pump.active)
        self.assertEqual(set(self.bus.stops), {2,3})

    def test_locked_scan_encoder_drift_interrupts_both_pumps(self):
        self.start_scan()
        self.reach_first_scan_point()
        self.bus.counts[1] += 400
        self.call('pump_heartbeat', {})
        self.assertFalse(self.rpc.pump.active)
        self.assertTrue(self.rpc.pump.stop_fault)
        self.assertIn('异常位移', self.rpc.pump.stop_details[1])
        self.assertEqual(set(self.bus.stops), {1,2,3})

    def test_small_scan_rebound_relocks_only_after_new_stationary_samples(self):
        self.start_scan()
        self.reach_first_scan_point()
        self.bus.counts[1] += 96
        self.call('pump_heartbeat', {})
        self.assertEqual(self.rpc.pump.scan['state'], 'resettling')
        self.assertEqual(self.rpc.pump.scan['hold_epoch'], 1)
        self.assertTrue(self.rpc.pump.active)
        for _ in range(2):
            self.clock.sleep_ms(110)
            self.call('pump_heartbeat', {})
        self.assertEqual(self.rpc.pump.scan['state'], 'held')
        self.assertEqual(self.rpc.pump.scan['hold_epoch'], 1)
        self.assertEqual(self.bus.stops, [])
        # Repeated minor shifts cannot move the reference window.
        self.bus.counts[1] += 180
        self.call('pump_heartbeat', {})
        self.assertTrue(self.rpc.pump.stop_fault)
        self.assertIn('276 脉冲', self.rpc.pump.stop_details[1])

    def test_unstable_scan_hold_times_out_within_the_relaxation_band(self):
        self.start_scan()
        self.reach_first_scan_point()
        for delta in (96,-80,80,-80,80,-80,80,-80):
            self.bus.counts[1] += delta
            self.clock.sleep_ms(110)
            self.call('pump_heartbeat', {})
        self.assertFalse(self.rpc.pump.active)
        self.assertIn('未重新停稳', self.rpc.pump.result)

    def test_stop_accepts_small_release_shift_but_still_verifies_standstill(self):
        self.start_scan()
        self.reach_first_scan_point()
        clear = self.bus._clear_brake
        def release_with_rebound(ident):
            clear(ident)
            if ident in (2, 3):
                self.bus.counts[ident] += 96
        self.bus._clear_brake = release_with_rebound
        self.call('stop_motion', {})
        self.assertTrue(self.rpc.pump.stop_confirmed)
        self.assertFalse(self.rpc.pump.stop_details)
        self.assertEqual(sorted(self.bus.stops), [2,3])

    def test_long_motion_is_braked_on_watchdog_or_ambiguous_start(self):
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous):
                self.setUp()
                self.start_scan(70)
                if ambiguous:
                    self.bus.fail_start = 1
                result = self.rpc.handle({'id':'moving','seq':self.seq+1,'session':'test',
                    'op':'pump_heartbeat','args':{'scan':{'phase':0,'target_mm':100,'token':1}}})
                if not ambiguous:
                    self.assertTrue(result['ok'])
                    self.clock.sleep_ms(self.rpc.pump.LEASE_MS)
                    self.rpc.tick()
                self.assertFalse(self.rpc.pump.active)
                self.assertEqual(set(self.bus.stops), {1,2,3})
                self.assertFalse(self.bus.finite)

    def test_four_ml_run_tolerates_initial_brake_transient(self):
        self.bus.brake_drift[2] = lambda elapsed: -min(18, elapsed//10)
        items = self.items()
        distance = 2000/AREA_MM2
        for item in items:
            item.update(flow_ml_min=0.75, target_volume_ml=2,
                        segments=[dict(distance_mm=distance, flow_ml_min=0.75)])
        self.call('pump_start', {'items':items, 'confirmed':True})
        saw_braking = False
        for _ in range(650):
            self.clock.sleep_ms(250)
            self.call('pump_heartbeat', {})
            if 2 in self.rpc.pump.settling and not self.rpc.pump.settling[2]['released']:
                self.assertNotIn(2, self.bus.clears)
                saw_braking = True
            if not self.rpc.pump.active:
                break
        self.assertTrue(saw_braking)
        self.assertEqual(self.rpc.pump.result, '两支注射器均已到达设定行程')
        self.assertTrue(self.rpc.pump.stop_confirmed)
        self.assertAlmostEqual(sum(m['volume_ml'] for m in self.rpc.pump.members), 4, delta=0.02)
        self.assertEqual(len(self.bus.starts),2)
        self.assertEqual(sorted(self.bus.stops), [2,3])
        self.assertEqual(sorted(self.bus.clears), [2,3])
        self.call('pump_start', {'items': self.items(), 'confirmed': True})
        self.assertTrue(self.rpc.pump.active)

    def test_sustained_drift_times_out_and_never_clears_brake(self):
        self.bus.brake_drift[2] = lambda elapsed: -int(elapsed*0.4)
        items = self.items()
        for item in items:
            item.update(flow_ml_min=2, target_volume_ml=0.5*AREA_MM2/1000,
                        segments=[dict(distance_mm=0.5, flow_ml_min=2)])
        self.call('pump_start', {'items':items, 'confirmed':True})
        for _ in range(60):
            self.clock.sleep_ms(150)
            self.call('pump_heartbeat', {})
            if not self.rpc.pump.active:
                break
        self.assertFalse(self.rpc.pump.active)
        self.assertTrue(self.rpc.pump.stop_fault)
        self.assertFalse(self.rpc.pump.stop_confirmed)
        self.assertNotIn(2,self.bus.clears)
        self.assertFalse(self.bus.rates)
        self.assertEqual(len(self.bus.starts),2)

    def test_estop_returns_new_encoder_position_before_lock(self):
        self.start()
        self.clock.sleep_ms(1000)
        result = self.rpc.emergency_stop()
        self.assertTrue(result['confirmed'])
        self.assertEqual([a['id'] for a in result['stopped_axes']], [2, 3])
        for axis in result['stopped_axes']:
            self.assertAlmostEqual(axis['position_mm'], 100 + MM_MIN/60, places=3)
        self.assertTrue(all(a.reference is None for a in self.rpc.controller.axes.values()))

    def test_segmented_invalid_second_axis_prevents_all_motion(self):
        items = self.items()
        for item in items:
            item.update(flow_ml_min=1, target_volume_ml=AREA_MM2/1000,
                        segments=[dict(distance_mm=1, flow_ml_min=1)])
        for distance in (0.3, 2, 20):
            items[1]['segments'][0]['distance_mm'] = distance
            with self.assertRaises(ValueError):
                self.rpc.pump.start(items, 1, True)
            self.assertFalse(self.bus.starts)

    def test_speed_range_uses_each_axes_lead(self):
        self.call('anchor',{'axis':3,'mm':100,'sign':-1,'lead':2,'confirmed':True})
        items=self.items();items[1]['flow_ml_min']=2
        with self.assertRaises(ValueError):self.rpc.pump.start(items,1,True)
        self.assertEqual(self.bus.starts,[])
        items[1]['flow_ml_min']=1
        self.call('pump_start',{'items':items,'confirmed':True})
        self.assertAlmostEqual(abs(self.bus.starts[1][1]),MM_MIN/2)
    def test_brake_failure_never_clears_and_disables_instead(self):
        self.start()
        # Model a driver that ignored brake: old code released it unconditionally.
        self.bus._brake=lambda i:self.bus.stops.append(i)
        self.call('lock',{})
        self.assertTrue(self.rpc.pump.stop_fault)
        self.assertFalse(self.bus.clears)
        self.assertFalse(self.bus.rates)
    def test_clear_resuming_feed_is_detected_and_disabled(self):
        self.start()
        def resume(i):
            self.bus.clears.append(i);self.bus.rates[i]=-MM_MIN/4
        self.bus._clear_brake=resume
        self.call('lock',{})
        self.assertTrue(self.rpc.pump.stop_fault)
        self.assertFalse(self.bus.rates)
    def test_watchdog_stops_without_host_request(self):
        self.start();self.clock.sleep_ms(1501);self.rpc.pump.tick()
        self.assertEqual(self.bus.stops,[2,3]);self.assertFalse(self.rpc.pump.active)
        self.assertFalse(self.bus.rates)
        self.assertTrue(all(a.reference is None for a in self.rpc.controller.axes.values()))
    def test_late_heartbeat_does_not_revive(self):
        self.start();self.clock.sleep_ms(1600);r=self.call('pump_heartbeat',{})
        self.assertFalse(r['result']['pump']['active']);self.assertEqual(len(self.bus.starts),2)
    def test_manual_stop_brakes_both_and_locks(self):
        self.start();self.call('lock',{})
        self.assertEqual(self.bus.stops,[2,3]);self.assertEqual(self.bus.clears,[2,3]);self.assertFalse(self.bus.rates)

    def test_scan_stop_waits_for_transient_to_end_before_clearing_brakes(self):
        self.start_scan()
        self.reach_first_scan_point()
        self.bus.brake_drift[2] = lambda elapsed: -min(54, int(elapsed*0.24))
        self.call('stop_motion', {})
        self.assertTrue(self.rpc.pump.stop_confirmed)
        self.assertEqual(set(self.bus.clears), {2,3})
        self.assertFalse(self.rpc.pump.stop_details)

    def test_scan_stop_reports_axis_if_encoder_keeps_creeping(self):
        self.start_scan()
        self.reach_first_scan_point()
        self.bus.brake_drift[2] = lambda elapsed: -int(elapsed*0.4)
        result = self.rpc.handle({'id':'stop-creep','seq':self.seq+1,'session':'test','op':'stop_motion','args':{}})
        self.assertFalse(result['ok'])
        self.assertIn('ID2', result['error']['message'])
        self.assertFalse(self.rpc.pump.stop_confirmed)
        self.assertNotIn(2,self.bus.clears)
        self.assertFalse(self.bus.rates)

    def test_volume_rounding_tolerance_does_not_expand_distance_limit(self):
        for distance, remaining, accepted in ((17.23, 40, True), (17.23, 18.229999, False)):
            with self.subTest(remaining=remaining):
                self.setUp()
                items = self.items(remaining)
                for item in items:
                    item.update(flow_ml_min=0.75, target_volume_ml=(distance+0.000004)*AREA_MM2/1000,
                                segments=[dict(distance_mm=distance, flow_ml_min=0.75)])
                if accepted:
                    self.call('pump_start', {'items':items,'confirmed':True})
                    self.assertTrue(self.rpc.pump.active)
                else:
                    with self.assertRaisesRegex(ValueError,'分段总距离'):
                        self.rpc.pump.start(items, 1, True)
                    self.assertFalse(self.bus.starts)
    def test_invalid_second_axis_does_not_start_first(self):
        items=self.items();items[1]['remaining_mm']=0
        with self.assertRaises(ValueError):self.rpc.pump.start(items,1,True)
        self.assertEqual(self.bus.starts,[])
    def test_unknown_direction_or_missing_confirmation_never_starts(self):
        for direction in (0,True,None):
            items=self.items();items[0]['direction']=direction
            with self.assertRaises(ValueError):self.rpc.pump.start(items,1,True)
        with self.assertRaises(ValueError):self.rpc.pump.start(self.items(),1,False)
        self.assertEqual(self.bus.starts,[])
    def test_ambiguous_second_start_brakes_every_axis(self):
        self.bus.fail_start=3
        with self.assertRaises(OSError):self.rpc.pump.start(self.items(),1,True)
        self.assertEqual(self.bus.stops,[2,3]);self.assertFalse(self.bus.rates)
    def test_stop_failure_does_not_skip_other_motor_or_clear_failed_brake(self):
        self.start();self.bus.fail_stop=2;self.rpc.pump.stop()
        self.assertIn(3,self.bus.stops);self.assertNotIn(2,self.bus.clears)
        self.assertTrue(self.rpc.pump.stop_fault)
        self.assertEqual(self.bus.rates.get(3),None)
    def test_either_syringe_end_stops_both(self):
        self.start(1.5)
        for _ in range(40):
            self.clock.sleep_ms(300);self.call('pump_heartbeat',{})
            if not self.rpc.pump.active:break
        self.assertFalse(self.rpc.pump.active);self.assertFalse(self.bus.rates)
        self.assertIn('到达设定行程',self.rpc.pump.result)
    def test_reverse_and_stall_stop_feed(self):
        for rate, reason in ((0, '未检测到推进'), (1, '编码器检测到反向位移')):
            self.setUp();self.start();self.bus.rates[2]=rate
            for _ in range(30):
                self.clock.sleep_ms(300);result=self.call('pump_heartbeat',{})
                if not self.rpc.pump.active:break
            self.assertFalse(self.rpc.pump.active);self.assertFalse(self.bus.rates)
            pump = result['result']['pump']
            self.assertTrue(pump['stop_confirmed'])
            self.assertEqual(pump['feedback_fault']['axis'], 2)
            self.assertEqual(pump['feedback_fault']['reason'], reason)
            self.assertGreater(pump['feedback_fault']['expected_mm'], 0)
            self.assertLessEqual(pump['feedback_fault']['actual_mm'], 0)

    def test_disabled_second_driver_prevents_either_velocity_command(self):
        self.bus.driver_flags[(3, 0x2F)] = 1
        with self.assertRaisesRegex(ValueError, 'ID3 驱动未就绪'):
            self.rpc.pump.start(self.items(), 1, True)
        self.assertFalse(self.bus.starts)
        self.assertFalse(self.rpc.pump.active)

    def test_terminal_poll_after_brake_failure_reports_cause_without_starting(self):
        self.start()
        self.bus.rates[2] = 0
        self.bus.fail_stop = 2
        for _ in range(30):
            self.clock.sleep_ms(300)
            self.call('pump_heartbeat', {})
            if not self.rpc.pump.active:
                break
        last_heartbeat = self.rpc.pump.last_heartbeat
        pump = self.call('pump_heartbeat', {})['result']['pump']
        self.assertTrue(pump['stop_fault'])
        self.assertFalse(pump['stop_confirmed'])
        self.assertEqual(pump['feedback_fault']['axis'], 2)
        self.assertEqual(self.rpc.pump.last_heartbeat, last_heartbeat)
        self.assertEqual(len(self.bus.starts), 2)
    def test_duplicate_start_does_not_start_again(self):
        self.seq+=1
        request={'id':str(self.seq),'seq':self.seq,'session':'test','op':'pump_start','args':{'items':self.items(),'confirmed':True}}
        self.assertTrue(self.rpc.handle(request)['ok']);self.assertTrue(self.rpc.handle(request)['ok'])
        self.assertEqual(len(self.bus.starts),2)
    def test_partial_input_still_runs_watchdog(self):
        self.start()
        class Poller:
            calls=0
            def poll(inner,ms):
                self.clock.sleep_ms(ms);inner.calls+=1
                return [] if inner.calls<100 else [(1,1)]
        class Input:
            def read(inner,n): return b''
        self.assertIsNone(_read_line(Input(),self.rpc.pump,Poller()))
        self.assertFalse(self.rpc.pump.active)

class SpeedPacketTests(unittest.TestCase):
    def test_fractional_speed_and_stop_encoding(self):
        clock=Clock()
        def reply(data):
            p=bytes([0xC5,data[1],data[2],1]);return [(1,p+bytes([sum(p)&255,0x5C]))]
        uart=UART(clock,reply=reply);bus=MotorBus(uart,clock=clock)
        bus._velocity(2,-MM_MIN/4)
        packet=uart.writes[0]
        self.assertEqual(packet[:5],bytes([0xC5,2,0xF1,1,100]))
        self.assertAlmostEqual(struct.unpack('>f',packet[5:9])[0],MM_MIN/4,places=7)
        self.assertEqual(packet[-2],sum(packet[:-2])&255)
        bus._brake(2);self.assertEqual(uart.writes[-1],bytes([0xC5,2,0xFC,0xC3,0x5C]))
        bus._clear_brake(2);self.assertEqual(uart.writes[-1][2],0xFB)
    def test_invalid_velocity_never_writes(self):
        for rpm in (0,.01,3,float('nan'),True,'1'):
            clock=Clock();uart=UART(clock);bus=MotorBus(uart,clock=clock)
            with self.assertRaises(ValueError):bus._velocity(2,rpm)
            self.assertEqual(uart.writes,[])
