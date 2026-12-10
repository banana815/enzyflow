"""Bounded continuous syringe feed supervised on ESP32, without pressure control.

PD42S1 F1 velocity, FC brake, FB clear per manufacturer manual sections
4.4.2, 4.4.12, 4.4.13. Never replay a start. Host renews a 1500ms lease.
"""
import math
from enzyflow.motor_safety import number, TOLERANCE_PULSES

DIAMETER_MM = 19.22
FLOW_ML_MIN = 1.0  # Default and reference flow; each axis can override it.
AREA_MM2 = math.pi * (DIAMETER_MM / 2) ** 2
MAX_SYRINGE_ML = 16.0
MAX_FLOW_4MM_ML_MIN = 3.25
MM_MIN = FLOW_ML_MIN * 1000 / AREA_MM2


class ScanStartRejected(ValueError):
    """Raised only before the first motor write."""


class SyringePump:
    LEASE_MS = 1500
    SAMPLE_MS = 100
    END_MARGIN_MM = 1.0
    SETTLE_PULSES = 8
    SETTLE_MS = 200
    SETTLE_TIMEOUT_MS = 1400  # Per stage; the host lease remains independent.
    SCAN_PATHS = ((100, 140, 180), (180, 140, 100), (100, 140, 180))
    SCAN_RPM = 40
    SCAN_STILL_PULSES = 32
    RELEASE_SETTLE_MM = 0.02
    HOLD_SETTLE_TIMEOUT_MS = 700

    def __init__(self, controller):
        self.c = controller
        self.bus = controller.bus
        self.clock = controller.clock
        self.active = False
        self.members = []
        self.result = None
        self.last_heartbeat = 0
        self.last_sample = 0
        self.started = 0
        self.baseline = {}
        self.counts = {}
        self.stop_fault = False
        self.stop_confirmed = False
        self.stop_details = {}
        self.feedback_fault = None
        self.settling = {}
        self.scan_axis = None
        self.scan = None
        self.scan_token = 0

    def state(self):
        return {'active': self.active, 'state': self.result, 'members': self.members,
                'diameter_mm': DIAMETER_MM, 'reference_flow_ml_min': FLOW_ML_MIN,
                'total_flow_ml_min': sum(m['flow_ml_min'] for m in self.members),
                'stop_fault': self.stop_fault, 'stop_confirmed': self.stop_confirmed,
                'feedback_fault': self.feedback_fault, 'scan': self.scan, 'stop_details': self.stop_details}

    def start(self, items, long_id, confirmed, scan_long=False):
        if self.active or self.stop_fault or self.c.busy:
            raise ValueError('注射运行中或停止故障尚未处理')
        if confirmed is not True or type(items) is not list or len(items) != 2:
            raise ValueError('必须确认两个短轴及注射器剩余行程')
        self.stop_confirmed = False
        self.stop_details = {}
        self.feedback_fault = None
        self.settling = {}
        self.scan_axis = None
        self.scan = None
        self.scan_token = 0
        shorts = set(self.c.axes) - {long_id}
        plans = []
        segmented = all(type(i) is dict and 'segments' in i for i in items)
        for item in items:
            if type(item) is not dict or set(item) not in ({'axis', 'direction', 'remaining_mm'}, {'axis', 'direction', 'remaining_mm', 'flow_ml_min'},
                    {'axis', 'direction', 'remaining_mm', 'flow_ml_min', 'segments', 'target_volume_ml'}):
                raise ValueError('注射参数无效')
            axis = self.c._axis(item['axis'])
            if axis.ident not in shorts or any(m['axis'] == axis.ident for m in plans):
                raise ValueError('注射只能选择两个不同的短轴')
            direction = item['direction']
            if type(direction) is not int or direction not in (-1, 1):
                raise ValueError('请确认推动注射器的物理方向')
            remaining = number(item['remaining_mm'])
            if not 1.5 <= remaining <= 200:
                raise ValueError('请填写1.5..200mm内的实际剩余推杆行程')
            current = self.c.position(axis.ident)
            axis.check_target(current)
            flow = number(item.get('flow_ml_min', FLOW_ML_MIN))
            mm_min = flow * 1000 / AREA_MM2
            rpm = mm_min / axis.lead_mm
            flow_limit = MAX_FLOW_4MM_ML_MIN * axis.lead_mm / 4
            if rpm < 0.1 or flow > flow_limit:
                raise ValueError('注射速度超出已支持范围')
            mechanical_room = (axis.maximum - 10 - current) if direction > 0 else (current - 30)
            distance = min(remaining - self.END_MARGIN_MM, mechanical_room - 0.5, MAX_SYRINGE_ML*1000/AREA_MM2)
            if distance < 0.5:
                raise ValueError('剩余安全行程不足0.5mm')
            phases = []
            if 'segments' in item:
                segments = item['segments']
                if not segmented or type(segments) is not list or not 1 <= len(segments) <= 12:
                    raise ValueError('两个短轴各须设置1–12段')
                total = 0.0
                for segment in segments:
                    if type(segment) is not dict or set(segment) != {'distance_mm', 'flow_ml_min'}:
                        raise ValueError('注射分段格式无效')
                    length = number(segment['distance_mm'])
                    rate = number(segment['flow_ml_min'])
                    if length < 0.5 or rate*1000/AREA_MM2/axis.lead_mm < 0.1 or rate > flow_limit:
                        raise ValueError('每段至少0.5mm，注射速率须在当前导程的允许范围内')
                    total += length
                    phases.append((total, rate))
                # The host and ESP32 may round at different float precision.
                # This tolerance is for the redundant volume only; the
                # commanded distance still must not exceed the travel limit.
                derived = number(item['target_volume_ml'])*1000/AREA_MM2
                if total > MAX_SYRINGE_ML*1000/AREA_MM2:
                    raise ValueError('ID%d 单支注射器推进体积不得超过16mL' % axis.ident)
                if abs(total-derived) > max(0.000001, total*0.000001) or total > distance:
                    raise ValueError('分段总距离不符或超出安全行程')
                distance = total
                flow = phases[0][1]
                mm_min = flow*1000/AREA_MM2
                rpm = mm_min/axis.lead_mm
            end = current + direction * distance
            axis.check_target(end)
            expected = axis.last + int(direction * distance * axis.sign * axis.pulses_per_mm)
            if not -2147483648 <= expected <= 2147483647:
                raise ValueError('注射行程将导致编码器溢出')
            plans.append({'axis': axis.ident, 'direction': direction, 'start_mm': current,
                          'position_mm': current, 'end_mm': end, 'distance_mm': distance,
                          'rpm': rpm, 'flow_ml_min': flow, 'mm_min': mm_min, 'volume_ml': 0.0, 'progress': 0.0})
            if phases:
                plans[-1].update(phases=phases, phase=0, phase_origin=0.0, done=False)
        if type(scan_long) is not bool:
            raise ValueError('扫描选项无效')
        if scan_long:
            axis = self.c._axis(long_id)
            if (not all(len(m.get('phases', ())) == 3 for m in plans)
                    or axis.reference is None):
                raise ScanStartRejected('扫描需要已标定的长轴，且两短轴各有三档')
        # The F1 ACK only acknowledges the instruction. Check that both
        # drivers are enabled, idle and fault-free before sending either F1.
        for ident in [m['axis'] for m in plans] + ([long_id] if scan_long else []):
            status = self.bus.read_driver_flag(ident, 0x2C)
            stall = self.bus.read_driver_flag(ident, 0x2D)
            disabled = self.bus.read_driver_flag(ident, 0x2F)
            if status not in (0, 1) or stall != 0 or disabled != 0:
                error = ScanStartRejected if scan_long else ValueError
                raise error('ID%d 驱动未就绪（状态 %d，堵转 %d，失能 %d），未发送推进指令'
                            % (ident, status, stall, disabled))
        baseline = {i: self.c._stable(i) for i in shorts}
        for m in plans:
            axis = self.c.axes[m['axis']]
            if abs(baseline[axis.ident] - axis.last) > TOLERANCE_PULSES:
                raise ValueError('启动前检测到位置变化')
        if scan_long:
            axis = self.c.axes[long_id]
            readings = [self.bus.read_pulses(long_id)]
            for _ in range(2):
                self.clock.sleep_ms(100)
                readings.append(self.bus.read_pulses(long_id))
            # Do not confuse repeatability of fresh samples with an offset
            # from the end of the previous move. Keep the prior absolute
            # encoder drift bound separate from the standstill test.
            if max(readings)-min(readings) > self.SCAN_STILL_PULSES:
                raise ScanStartRejected('启动前长轴新读数仍在变化，未发送推进指令')
            if any(abs(value-axis.last) > TOLERANCE_PULSES for value in readings):
                raise ValueError('启动前长轴偏离位置基准，请重新实测')
            if not all(30 <= axis.position(value) <= 200 for value in readings):
                raise ScanStartRejected('启动前长轴不在30–200mm安全范围，未发送推进指令')
            baseline[long_id] = readings[-1]
            self.scan_axis = long_id
        else:
            baseline[long_id] = self.c._stable(long_id)
        self.members = plans
        self.baseline = baseline
        self.counts = dict(baseline)
        self.started = self.last_heartbeat = self.last_sample = self.clock.ticks_ms()
        self.active = True  # Set BEFORE first write: ambiguous start must brake all.
        self.c.busy = True
        self.result = 'running'
        try:
            for member in self.members:
                axis = self.c.axes[member['axis']]
                member['phase_at'] = self.clock.ticks_ms()
                member['phase_count'] = baseline[axis.ident]
                self.bus._velocity(axis.ident, member['rpm'] * member['direction'] * axis.sign)
        except Exception:
            self.stop('启动通信异常；已请求停止两轴')
            raise

    def heartbeat(self):
        # Never revive an expired feed even if a late packet arrives.
        self.tick(force=True)
        if self.active:
            self.last_heartbeat = self.clock.ticks_ms()

    def scan_command(self, command):
        """Only the pump supervisor can authorize a long-axis F3 while feeding."""
        if not self.active or self.scan_axis is None or type(command) is not dict:
            raise ValueError('当前注射不允许长轴扫描')
        if (set(command) == {'release'} and type(command['release']) is int and self.scan
                and self.scan['state'] in ('held', 'resettling') and command['release'] == self.scan['token']):
            if self.scan['state'] == 'resettling':
                self.scan['release_pending'] = True
                return  # Unlock only once the board can prove standstill again.
            self.scan = None
            return
        if self.scan is not None:
            raise ValueError('长轴正在定位或采样锁定，禁止移动')
        if set(command) == {'next_phase'}:
            self._next_scan_phase(command['next_phase'])
            return
        if set(command) == {'finish_scan'}:
            if command['finish_scan'] is not True or self.scan_token != 9 or any(m['phase'] != 2 for m in self.members):
                raise ValueError('三档扫描尚未完成')
            self.stop('三档扫描采样完成，已停止注射', preserve=True)
            return
        if set(command) != {'phase', 'target_mm', 'token'}:
            raise ValueError('长轴扫描参数无效')
        phase, token, target = command['phase'], command['token'], number(command['target_mm'])
        if type(token) is not int or not 1 <= token <= 9 or token != self.scan_token + 1:
            raise ValueError('扫描点顺序不符合已确认的三档计划')
        stage, station = divmod(token-1, 3)
        if type(phase) is not int or phase != stage or target != self.SCAN_PATHS[stage][station]:
            raise ValueError('扫描档位或位置不符合计划')
        if any(m['phase'] != phase or m['rpm'] <= 0 for m in self.members):
            # The first axis can cross the phase boundary before the second.
            # Reject without writing an F3. Do not queue it for a future phase.
            return
        axis = self.c.axes[self.scan_axis]
        before = self.counts[self.scan_axis]
        if abs(before - self.baseline[self.scan_axis]) > self._relaxation_pulses(self.scan_axis):
            raise ValueError('长轴未停稳，禁止扫描')
        current = axis.position(before)
        if not 30 <= current <= 200:
            raise ValueError('长轴超出30–200mm安全范围')
        signed = int((target-current) * axis.sign * axis.pulses_per_mm)
        expected = before + signed
        if not -2147483648 <= expected <= 2147483647:
            raise ValueError('长轴目标编码器溢出')
        now = self.clock.ticks_ms()
        self.scan_token = token
        self.scan = dict(state='moving', phase=phase, token=token, target_mm=target,
                         before=before, expected=expected, started=now, progress_at=now, progress=before,
                         low=None, high=None, still_since=None, still_samples=0, last_still_sample=None,
                         timeout_ms=int(abs(target-current) * 90000 / (self.SCAN_RPM * axis.lead_mm) + 3000))
        if abs(signed) > self.SCAN_STILL_PULSES:
            self.bus._move_reset_pulses(axis.ident, signed, rpm=self.SCAN_RPM)

    def _next_scan_phase(self, index):
        if (type(index) is not int or index not in (1, 2) or self.scan_token != index*3
                or any(m['phase'] != index-1 or m.get('done') or m['axis'] in self.settling for m in self.members)):
            raise ValueError('当前档三个测点尚未完成，禁止切换流速')
        resets = []
        for m in self.members:
            axis = self.c.axes[m['axis']]
            travelled = (axis.position(self.counts[axis.ident])-m['start_mm'])*m['direction']
            old_end, old_flow = m['phases'][index-1]
            if not 0 <= travelled < old_end:
                raise ValueError('当前档已到安全行程上限，禁止切换')
            resets.append((m, axis, travelled, old_end-travelled, old_flow))
        for m, axis, travelled, unused, old_flow in resets:
            # Carry forward only each later stage's own allowance. Cutting
            # over early never increases the original total travel budget.
            m['phases'][index-1] = (travelled, old_flow)
            for i in range(index, len(m['phases'])):
                end, flow = m['phases'][i]
                m['phases'][i] = (end-unused, flow)
            m['distance_mm'] -= unused
            m['end_mm'] = m['start_mm'] + m['direction'] * m['distance_mm']
            self._set_next_rate(m, axis, travelled)
        self.scan_command({'phase': index, 'target_mm': self.SCAN_PATHS[index][0], 'token': index*3+1})

    def _scan_feedback(self, ident, value):
        axis = self.c.axes[ident]
        scan = self.scan
        if not 30 <= axis.position(value) <= 200:
            raise ValueError('扫描长轴超出安全范围')
        if not scan or scan['state'] != 'moving':
            drift = abs(value-self.baseline[ident])
            limit = self._relaxation_pulses(ident)
            if drift > limit:
                raise ValueError('扫描长轴在未授权或采样锁定时发生移动：%d 脉冲，限值 %d' % (drift, limit))
            if scan:
                self._verify_scan_hold(scan, value)
            return
        now = self.clock.ticks_ms()
        elapsed = self.clock.ticks_diff(now, scan['started'])
        before, expected = scan['before'], scan['expected']
        if (not min(before, expected)-TOLERANCE_PULSES <= value <= max(before, expected)+TOLERANCE_PULSES
                or abs(value-before) > self.SCAN_RPM*51200*elapsed/40000 + TOLERANCE_PULSES):
            raise ValueError('长轴扫描方向或速度异常')
        if abs(value-scan['progress']) > 64:
            scan.update(progress=value, progress_at=now)
        near = abs(value-expected) <= TOLERANCE_PULSES
        if not near:
            scan.update(still_since=None, still_samples=0, last_still_sample=None)
        elif (scan['last_still_sample'] is None or
              self.clock.ticks_diff(now, scan['last_still_sample']) >= self.SAMPLE_MS):
            scan['last_still_sample'] = now
            if (scan['still_since'] is None or
                    max(scan['high'], value)-min(scan['low'], value) > self.SCAN_STILL_PULSES):
                scan.update(still_since=now, still_samples=1, low=value, high=value)
            else:
                scan.update(still_samples=scan['still_samples']+1, low=min(scan['low'], value),
                            high=max(scan['high'], value))
            if scan['still_samples'] >= 3 and self.clock.ticks_diff(now, scan['still_since']) >= self.SETTLE_MS:
                self.scan = {key: scan[key] for key in ('phase', 'token', 'target_mm')}
                self.scan.update(state='held', held_count=value, hold_epoch=0)
                axis.last = self.baseline[ident] = value
                return
        if elapsed > scan['timeout_ms'] or (not near and self.clock.ticks_diff(now, scan['progress_at']) > 1500):
            raise ValueError('长轴扫描未推进或未停稳')

    def _relaxation_pulses(self, ident):
        return int(self.c.axes[ident].pulses_per_mm * self.RELEASE_SETTLE_MM)

    def _verify_scan_hold(self, scan, value):
        now = self.clock.ticks_ms()
        if scan['state'] == 'held':
            if abs(value-scan['held_count']) <= self.SCAN_STILL_PULSES:
                return
            scan.update(state='resettling', hold_epoch=scan['hold_epoch']+1, started=now, first=now,
                        last=now, low=value, high=value, count=1)
            return
        if self.clock.ticks_diff(now, scan['started']) >= self.HOLD_SETTLE_TIMEOUT_MS:
            raise ValueError('扫描长轴在采样锁定期间未重新停稳')
        if self.clock.ticks_diff(now, scan['last']) < self.SAMPLE_MS:
            return
        low, high = min(scan['low'], value), max(scan['high'], value)
        if high-low > self.SCAN_STILL_PULSES:
            scan.update(first=now, low=value, high=value, count=1, last=now)
        else:
            scan.update(low=low, high=high, count=scan['count']+1, last=now)
        if scan['count'] >= 3 and self.clock.ticks_diff(now, scan['first']) >= self.SETTLE_MS:
            if scan.get('release_pending'):
                self.scan = None
            else:
                self.scan = {key: scan[key] for key in ('phase', 'token', 'target_mm', 'hold_epoch')}
                self.scan.update(state='held', held_count=value)

    def stop(self, reason='已停止注射', preserve=False):
        # Keep Ctrl+C enabled: emergency interrupt bypasses ordinary cleanup.
        return self._stop(reason, preserve)

    def _stop(self, reason, preserve=False):
        if not self.active:
            return
        self.active = False
        failures = self.stop_details = {}
        # Classify each axis once. A completed or already released axis is
        # checked against its verified position, never braked a second time.
        anchors, to_brake, already_braked = {}, [], []
        for member in self.members:
            ident = member['axis']
            settle = self.settling.get(ident)
            if member.get('done'):
                anchors[ident] = self.c.axes[ident].last
            elif settle and settle['released']:
                anchors[ident] = settle['released_count']
            elif settle:
                already_braked.append(ident)
            else:
                to_brake.append(ident)
        if self.scan_axis is not None:
            if self.scan and self.scan['state'] == 'moving':
                to_brake.append(self.scan_axis)
            else:
                anchors[self.scan_axis] = self.baseline[self.scan_axis]
        self.settling = {}
        self.scan = None
        for ident in list(anchors):
            drift = abs(self.counts.get(ident, anchors[ident]) - anchors[ident])
            limit = self._relaxation_pulses(ident)
            if drift > limit:
                # Idle/held axis already showed unexpected movement in the
                # last supervision cycle: brake before waiting on other axes.
                del anchors[ident]
                failures[ident] = '原已停稳的轴发生异常位移：%d 脉冲，限值 %d' % (drift, limit)
                try:
                    self.bus._brake(ident)
                except Exception as exc:
                    failures[ident] += '；刹车指令未确认：' + str(exc)
        for ident in to_brake:
            try:
                self.bus._brake(ident)
            except Exception as exc:
                failures[ident] = '刹车指令未确认：' + str(exc)
        held = self._verify_stop_window(to_brake + already_braked, failures, '刹车后', None)
        # Clearing brake follows the manufacturer's heating warning. Verify
        # standstill afterwards; do not clear a brake that wasn't proved.
        for ident, value in held.items():
            try:
                self.bus._clear_brake(ident)
                anchors[ident] = value
            except Exception as exc:
                failures[ident] = '解除刹车指令未确认：' + str(exc)
        stopped = self._verify_stop_window(list(anchors), failures, '停机核对', anchors)
        for ident in anchors:
            if ident in failures:
                # A previously still/cleared axis has now lost its proof.
                # Brake it only on this fault, without releasing it again.
                try:
                    self.bus._brake(ident)
                except Exception:
                    pass
        for ident, last in stopped.items():
            try:
                self.counts[ident] = last
                if ident == self.scan_axis:
                    continue
                m = next(m for m in self.members if m['axis'] == ident)
                axis = self.c.axes[ident]
                position = axis.check_target(axis.position(last))
                if m.get('done') and abs(position-m['end_mm']) > 0.1:
                    raise ValueError('已完成注射的轴超出目标距离误差')
                m['position_mm'] = position
                m['volume_ml'] = max(0, (m['position_mm']-m['start_mm'])*m['direction'])*AREA_MM2/1000
            except Exception as exc:
                failures[ident] = str(exc)
        self.c.busy = False
        if preserve and not failures:
            for i, value in self.counts.items():
                self.c.axes[i].last = value
        else:
            self.c.lock()
        self.stop_fault = bool(failures)
        self.stop_confirmed = not failures
        self.result = reason if not failures else '停止未确认，请切断电机电源并检查'
        if failures:
            try:
                self.bus._disable_all()
            except Exception:
                pass

    def _verify_stop_window(self, axes, failures, label, held):
        """All eligible axes share a bounded stationary observation window."""
        windows = {}
        starts = {} if held is None else dict(held)
        since = self.clock.ticks_ms()
        while True:
            ready = {}
            for ident in axes:
                if ident in failures:
                    continue
                try:
                    value = self.bus.read_pulses(ident)
                    now = self.clock.ticks_ms()
                    limit = TOLERANCE_PULSES if held is None else self._relaxation_pulses(ident)
                    drift = abs(value - starts.setdefault(ident, value))
                    if drift > limit:
                        raise ValueError('编码器位移超出停机核对范围：%d 脉冲，限值 %d' % (drift, limit))
                    low, high, first, count = windows.get(ident, (value, value, now, 0))
                    low, high = min(low, value), max(high, value)
                    if high-low > self.SETTLE_PULSES:
                        low, high, first, count = value, value, now, 0
                    windows[ident] = low, high, first, count+1
                    if count >= 2 and self.clock.ticks_diff(now, first) >= self.SETTLE_MS:
                        ready[ident] = value
                except Exception as exc:
                    failures[ident] = label + '：' + str(exc)
            if all(i in ready or i in failures for i in axes):
                return ready
            if self.clock.ticks_diff(self.clock.ticks_ms(), since) >= 700:
                for ident in axes:
                    if ident not in ready and ident not in failures:
                        failures[ident] = label + '未获得连续停稳读数'
                return ready
            self.clock.sleep_ms(self.SAMPLE_MS)

    def tick(self, force=False):
        if not self.active:
            return
        now = self.clock.ticks_ms()
        elapsed = self.clock.ticks_diff(now, self.started)
        if self.clock.ticks_diff(now, self.last_heartbeat) >= self.LEASE_MS:
            self.stop('主机心跳超时，已停止注射')
            return
        if not force and self.clock.ticks_diff(now, self.last_sample) < self.SAMPLE_MS:
            return
        self.last_sample = now
        try:
            moving = {m['axis']: m for m in self.members}
            for ident in self.c.axes:
                value = self.bus.read_pulses(ident)
                self.counts[ident] = value
                if ident not in moving:
                    if ident == self.scan_axis:
                        self._scan_feedback(ident, value)
                    elif abs(value-self.baseline[ident]) > TOLERANCE_PULSES:
                        raise ValueError('非注射轴发生变化')
                    continue
                m = moving[ident]
                axis = self.c.axes[ident]
                if m.get('done'):
                    if abs(value-axis.last) > 32:
                        raise ValueError('已完成注射的轴发生移动')
                    continue
                if ident in self.settling:
                    self._sample_settle(m, axis, value)
                    continue
                position = axis.check_target(axis.position(value))
                travelled = (position-m['start_mm'])*m['direction']
                phase_elapsed = self.clock.ticks_diff(self.clock.ticks_ms(), m['phase_at'])
                origin = m.get('phase_origin', 0)
                expected = m['mm_min'] * phase_elapsed/60000
                # Encoder supervision catches reverse, stall and unexpected
                # speed. These are feed checks, not pressure measurements.
                if travelled-origin < -0.025 or abs(travelled-origin-expected) > 0.10 + expected*0.25:
                    pulses = (value-m['phase_count'])*m['direction']*axis.sign
                    actual = pulses/axis.pulses_per_mm
                    reason = ('编码器检测到反向位移' if travelled-origin < -0.025 else
                              '未检测到推进' if pulses == 0 else
                              '推进不足' if travelled-origin < expected else '推进过快')
                    self.feedback_fault = {'axis': ident, 'reason': reason, 'actual_mm': actual,
                                           'expected_mm': expected, 'rpm': m['rpm']}
                    raise ValueError('ID%d %s（本段反馈 %.3f mm，预期 %.3f mm，指令 %.3f rpm）'
                                     % (ident, reason, actual, expected, m['rpm']))
                m['position_mm'] = position
                m['volume_ml'] = max(0, travelled)*AREA_MM2/1000
                m['progress'] = min(1.0, max(0, travelled/m['distance_mm']))
                axis.last = value
                if 'phases' in m:
                    self._advance_phase(m, axis, travelled, phase_elapsed)
                    continue
                if travelled >= m['distance_mm'] - 0.05 or elapsed >= m['distance_mm']/m['mm_min']*60000:
                    self.stop('已到达设定行程，停止两支注射器', preserve=True)
                    return
            if all(m.get('done') for m in self.members):
                self.stop('两支注射器均已到达设定行程', preserve=True)
        except Exception as exc:
            self.stop(str(exc))

    def _advance_phase(self, m, axis, travelled, elapsed):
        end, _ = m['phases'][m['phase']]
        if travelled > end + 0.1:
            raise ValueError('注射超出本段目标距离')
        if travelled < end - 0.01:
            if elapsed > (end-m['phase_origin']+0.1)/m['mm_min']*60000*1.5 + 1000:
                raise ValueError('注射未在允许时间内到达本段目标')
            return
        if self.scan_axis is not None:
            raise ValueError('本档已用完安全行程，采样未确认完成；未自动换档')
        if m['phase'] + 1 == len(m['phases']):
            self.bus._brake(axis.ident)
            now = self.clock.ticks_ms()
            self.settling[axis.ident] = {'started': now, 'last': None, 'since': None,
                                        'count': 0, 'low': 0, 'high': 0, 'released': False}
            m.update(flow_ml_min=0.0, rpm=0.0)
            return
        self._set_next_rate(m, axis, travelled)

    def _set_next_rate(self, m, axis, travelled):
        m['phase'] += 1
        flow = m['phases'][m['phase']][1]
        mm_min = flow*1000/AREA_MM2
        rpm = mm_min/axis.lead_mm
        m.update(phase_origin=travelled, phase_at=self.clock.ticks_ms(), phase_count=self.counts[axis.ident],
                 flow_ml_min=flow, mm_min=mm_min, rpm=rpm)
        self.bus._velocity(axis.ident, rpm*m['direction']*axis.sign)

    def _sample_settle(self, m, axis, value):
        """Like manual positioning, require consecutive stable samples.

        Use the full window's range (not adjacent deltas) to reject slow
        creep, and return between samples so the lease and other axis run.
        """
        s = self.settling[axis.ident]
        now = self.clock.ticks_ms()
        position = axis.check_target(axis.position(value))
        travel = (position-m['start_mm'])*m['direction']
        if abs(travel-m['distance_mm']) > 0.1:
            raise ValueError('ID%d 注射停稳期间超出目标距离误差' % axis.ident)
        m.update(position_mm=position, volume_ml=max(0, travel)*AREA_MM2/1000)
        if self.clock.ticks_diff(now, s['started']) >= self.SETTLE_TIMEOUT_MS:
            phase = '解除刹车后' if s['released'] else '刹车后'
            raise ValueError('ID%d 注射%s停稳超时' % (axis.ident, phase))
        if s['last'] is not None and self.clock.ticks_diff(now, s['last']) < self.SAMPLE_MS:
            return
        s['last'] = now
        low, high = min(s['low'], value), max(s['high'], value)
        if not s['count'] or high-low > self.SETTLE_PULSES:
            s.update(since=now, count=1, low=value, high=value)
            return
        s.update(count=s['count']+1, low=low, high=high)
        if s['count'] < 3 or self.clock.ticks_diff(now, s['since']) < self.SETTLE_MS:
            return
        if not s['released']:
            self.bus._clear_brake(axis.ident)
            s.update(released=True, released_count=value, started=self.clock.ticks_ms(), last=None, count=0)
            return
        axis.last = value
        del self.settling[axis.ident]
        m.update(done=True, progress=1.0)
