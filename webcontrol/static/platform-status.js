(() => {
  'use strict';
  const P = Platform, $ = P.$;
  let state = null, settingsFilled = false, speedCardsBuilt = false, constantsBuilt = false;
  let shownSequence = null;
  let savingSettings = 0;
  let startError = '';
  let submittingStart = false, changingRun = false, pausedRunJob = null;
  let submittingRecovery = false, submittingPosition = false;
  let renderPosition = () => {}, normalizationSignature = '';
  const reactionKeys = [
    ['pn','NH₄⁺/NH₃'],['pc1','CO₂*/HCO₃⁻'],['pc2','HCO₃⁻/CO₃²⁻'],
    ['pp1','H₃PO₄/H₂PO₄⁻'],['pp2','H₂PO₄⁻/HPO₄²⁻'],['pp3','HPO₄²⁻/PO₄³⁻'],
    ['pb','BTB'],['phep','HEPES'],['pw','水 pKw'],
  ];

  function buildReactionConstants() {
    if (constantsBuilt) return;
    constantsBuilt = true;
    const parent = $('reaction-constants');
    parent.replaceChildren();
    for (const [key, label] of reactionKeys) {
      const field = document.createElement('div');
      field.className = 'field';
      field.innerHTML = `<label for="reaction-${key}">${label}</label><input id="reaction-${key}" type="number" step="0.01" min="-10" max="30">`;
      parent.appendChild(field);
    }
  }

  function fillSettings(settings) {
    if (settingsFilled) return;
    settingsFilled = true;
    const r = settings.reaction;
    for (const key of ['c0','p0','cp','ch','cb','mw','n0','d0']) $(`reaction-${key}`).value = r[key];
    for (const [key] of reactionKeys) $(`reaction-${key}`).value = r[key];
    const t = settings.tubing;
    $('tube-pre').value = t.pre_capillary_volume_ul;
    $('tube-id').value = t.capillary_id_mm;
    $('tube-length').value = t.capillary_length_mm;
    $('tube-position').value = t.spectrometer_position_mm;
    $('run-volume').value = settings.run.push_volume_ml;
    $('run-auto-record').value = settings.run.auto_record_s;
  }

  function buildSpeedCards(settings) {
    if (speedCardsBuilt) return;
    speedCardsBuilt = true;
    const parent = $('speed-cards');
    parent.replaceChildren();
    for (let index = 0; index < 3; index++) {
      const card = document.createElement('div');
      card.className = 'speed-card';
      card.id = `speed-card-${index}`;
      card.innerHTML = `<div class="flex-between"><strong>速度 ${index + 1}</strong><button class="button small" id="speed-select-${index}">选择</button></div>
        <div class="field mt"><label for="speed-input-${index}">总流量 mL/min</label><input id="speed-input-${index}" type="number" min="0.001" max="6.5" step="any" value="${settings.speeds[index]}"></div>
        <small id="speed-residence-${index}">—</small>`;
      parent.appendChild(card);
      $(`speed-select-${index}`).onclick = () => saveSpeed(index, true);
      $(`speed-input-${index}`).addEventListener('change', () => saveSpeed(index));
    }
  }

  async function saveSettings(update) {
    savingSettings++;
    startError = '';
    $('run-plan-confirm').checked = $('run-confirm').checked = false;
    $('run-start').disabled = true;
    try {
      await P.command('settings_update', {settings: update});
      P.toast('设置已保存');
      await P.refresh();
    } catch (exc) {
      P.error(exc.message);
    } finally {
      savingSettings--;
      if (state) render(state);
    }
  }

  function saveSpeed(index, select = false) {
    const input = $(`speed-input-${index}`);
    if (input.value === '' || !input.validity.valid) {
      $('run-confirm').checked = $('run-plan-confirm').checked = false;
      const lo = Math.ceil(Number(input.min)*1000)/1000;
      const hi = Math.floor(Number(input.max)*1000)/1000;
      startError = `速度 ${index + 1} 未保存：请输入当前允许范围 ${lo}–${hi} mL/min 内的总流量。`;
      P.error(startError);
      if (state) render(state);
      return;
    }
    const speeds = [...state.settings.speeds];
    speeds[index] = input.valueAsNumber;
    return saveSettings(select ? {speeds, selected_speed: index} : {speeds});
  }

  function saveReaction() {
    const reaction = {};
    for (const key of ['c0','p0','cp','ch','cb','mw','n0','d0']) reaction[key] = Number($(`reaction-${key}`).value);
    for (const [key] of reactionKeys) reaction[key] = Number($(`reaction-${key}`).value);
    saveSettings({reaction});
  }

  function saveTubing() {
    saveSettings({tubing: {
      pre_capillary_volume_ul: Number($('tube-pre').value),
      capillary_id_mm: Number($('tube-id').value),
      capillary_length_mm: Number($('tube-length').value),
      spectrometer_position_mm: Number($('tube-position').value),
    }});
  }

  function draw(s) {
    const record = s.spectrometer.record;
    if (!record) {
      P.drawChart($('status-raw-chart'), {empty: '等待光谱仪第一帧'});
      P.drawChart($('status-absorbance-chart'), {empty: '等待吸光度'});
      P.drawChart($('status-normalized-chart'), {empty: '等待归一化光谱'});
      return;
    }
    const x = record.wavelength_nm || record.pixel;
    const raw = record.raw_intensity || record.intensity;
    P.drawChart($('status-raw-chart'), {
      series: [{x, y: raw, color: '#74d6bd'}], xLabel: record.wavelength_nm ? '波长 nm' : '像素', yLabel: '强度 counts', left: 74,
    });
    const photo = record.photometry || {};
    if (!s.background.position_warning && photo.active && Array.isArray(photo.absorbance)) {
      P.drawChart($('status-absorbance-chart'), {
        series: [{x: record.wavelength_nm || record.pixel, y: photo.absorbance, color: '#e8b86d'}],
        xLabel: '波长 nm', yLabel: '吸光度', left: 64,
      });
    } else {
      P.drawChart($('status-absorbance-chart'), {empty: s.background.position_warning || '需要匹配的暗场与空白 I₀'});
    }
    P.drawChart($('status-normalized-chart'), !s.background.position_warning && photo.active && Array.isArray(photo.transmittance)
      ? {series: [{x, y: photo.transmittance, color: '#72d6bd'}],
        xLabel: record.wavelength_nm ? '波长 nm' : '像素', yLabel: 'I / I₀', left: 64}
      : {empty: s.background.position_warning || '需要匹配的归一化文件', yLabel: 'I / I₀'});
  }

  function renderAxes(motor) {
    const parent = $('status-axis-rows');
    parent.replaceChildren();
    const pumpMembers = Object.fromEntries((motor.job?.kind === 'pump' && motor.job.state === 'running'
      ? motor.job.members : []).map(member => [String(member.axis), member]));
    for (const axis of motor.axes || []) {
      const member = pumpMembers[String(axis.id)];
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>ID ${axis.id}${axis.id === (motor.long_id || 1) ? ' · 长轴' : ' · 短轴'}</td>
        <td>${axis.anchored ? P.fmt(axis.position_mm, 3) + ' mm' : '未标定'}</td>
        <td>${axis.anchored ? '<span class="badge ok">就绪</span>' : '<span class="badge warn">未就绪</span>'}</td>
        <td>${member ? `${P.fmt(member.flow_ml_min, 3)} mL/min` : '—'}</td>`;
      parent.appendChild(tr);
    }
  }

  function renderFixedPoints(s) {
    const parent = $('fixed-point-rows');
    parent.replaceChildren();
    for (const point of s.fixed_points || []) {
      const tr = document.createElement('tr');
      const selected = point.index === s.settings.selected_speed;
      tr.className = selected ? 'selected' : '';
      const alpha = selected && s.metrics?.alpha != null ? P.pct(s.metrics.alpha) : '—';
      tr.innerHTML = `<td><button class="button small ${selected ? 'primary' : ''}" data-speed="${point.index}">速度 ${point.index + 1}</button></td>
        <td>${P.fmt(point.speed_ml_min, 3)}</td><td>${P.fmt(point.residence_s, 1)}</td>
        <td>${selected ? '<span class="badge live">当前固定点</span>' : `检测体积 ${P.fmt(point.detection_volume_ul, 1)} µL`}</td>
        <td>${alpha}</td>`;
      parent.appendChild(tr);
      tr.querySelector('[data-speed]').onclick = () => saveSettings({selected_speed: point.index});
    }
    $('fixed-ready').textContent = s.run?.fixed_point_ready ? '检测点已到达' : '等待检测点';
    $('fixed-ready').className = 'badge ' + (s.run?.fixed_point_ready ? 'ok' : 'warn');
  }

  function renderPoints(run) {
    const parent = $('point-rows');
    parent.replaceChildren();
    const points = run?.points || [];
    if (!points.length) {
      parent.innerHTML = '<tr><td colspan="10" class="empty">尚无记录点。</td></tr>';
    } else {
      for (const point of points.slice().reverse()) {
        const tr = document.createElement('tr');
        tr.innerHTML = `<td>${P.time(point.at)}</td><td>${P.fmt(point.speed_ml_min, 3)}</td>
          <td>${P.fmt(point.volume_pushed_ml, 3)}</td><td>${P.fmt(point.long_position_mm, 2)}</td>
          <td>${P.fmt(point.reaction_time_s, 2)}</td><td>${P.fmt(point.a450, 4)}</td>
          <td>${P.fmt(point.a607, 4)}</td><td>${P.fmt(point.ph, 3)}</td>
          <td>${P.pct(point.alpha)}</td><td>${point.source === 'sequence_scan' ? '三点扫描'
            : point.source === 'sequence' ? '三档采样' : point.source === 'auto' ? '自动' : '手动'}</td>`;
        if (point.ph_valid === false) {
          tr.cells[7].textContent = '不可反演';
          tr.cells[7].title = point.ph_error || '已保存光谱，未生成 pH';
        }
        parent.appendChild(tr);
      }
    }
    $('point-count').textContent = `${points.length} 点`;
    $('run-to-analysis').disabled = !points.length || !run?.id;
  }

  function sequenceInputs() {
    const values = {
      push_volume_ml: Number($('run-volume').value),
      auto_record_s: Number($('run-auto-record').value),
    };
    if (state && Object.hasOwn(state, 'sequence_plan')) {
      values.three_speeds = $('run-mode').value === 'sequence';
      values.stabilize_s = Number($('run-stabilize').value);
      values.sample_s = Number($('run-sample').value);
      if (Object.hasOwn(state.settings.run, 'scan_long')) {
        values.scan_long = $('run-scan-long').checked;
        values.scan_lengths_mm = [0, 1, 2].map(i => {
          const input = $(`run-scan-length-${i}`);
          return input.value === '' ? null : Number(input.value);
        });
      }
    }
    return values;
  }

  function renderSequence(s) {
    const settings = s.settings.run, active = !!s.run?.active;
    const enabled = settings.three_speeds === true, plan = s.sequence_plan;
    const position = plan?.long_position_mm ?? (s.long_axis?.anchored ? s.long_axis.position_mm : null);
    const key = plan?.id ?? null;
    if (shownSequence !== key) $('run-plan-confirm').checked = false;
    const update = shownSequence !== key;
    shownSequence = key;
    $('run-mode').value = enabled ? 'sequence' : 'single';
    $('run-mode').disabled = active || savingSettings > 0 || !Object.hasOwn(s, 'sequence_plan');
    $('run-sequence').hidden = !enabled;
    for (const [id, value] of [['run-stabilize', settings.stabilize_s], ['run-sample', settings.sample_s]]) {
      const input = $(id);
      if (document.activeElement !== input) input.value = value ?? '';
      input.disabled = active;
    }
    $('run-plan-confirm').disabled = !plan || active || !Number.isFinite(position);
    const scanSupported = s.motor.capabilities?.includes('pump_scan_zigzag');
    $('run-scan-long').checked = !!settings.scan_long;
    $('run-scan-long').disabled = active || (!scanSupported && !settings.scan_long);
    $('run-scan-lengths').hidden = !settings.scan_long;
    $('run-sample-label').textContent = settings.scan_long ? '每测点采样时限 s' : '每档最短采样窗口 s';
    $('run-scan-note').textContent = scanSupported
      ? `短轴同档连续注射，长轴以 ${s.motor.pump_scan_rpm || 25} rpm 走 100 → 140 → 180 / 180 → 140 → 100 / 100 → 140 → 180 mm。每个位置采三次，每次平均 16 帧。`
      : '之字形三点扫描需要新版板端固件。';
    for (const i of [0, 1, 2]) {
      const input = $(`run-scan-length-${i}`);
      if (document.activeElement !== input) input.value = settings.scan_lengths_mm?.[i] ?? '';
      input.disabled = active;
    }
    $('run-sequence-note').textContent = s.sequence_error || (plan
      ? `名义计划 ${P.fmt(plan.duration_s, 1)} s · 用液 ${P.fmt(plan.volume_ml, 3)} mL · 长轴${plan.scan_long ? '起点' : '固定点'} ${P.fmt(position, 2)} mm。采样以实时反馈为准。`
      : '请确认管路、体积和流量设置。');
    if (update) $('run-waterfall').replaceChildren(...(plan?.stages || []).map(stage => {
      const row = document.createElement('div');
      const label = document.createElement('p');
      label.className = 'sub';
      label.textContent = `速度 ${stage.index + 1} · ${P.fmt(stage.speed_ml_min, 3)} mL/min · ${P.fmt(stage.start_s, 1)}–${P.fmt(stage.end_s, 1)} s · 稳定 ${P.fmt(stage.stabilize_s, 1)} s / 前管路 ${P.fmt(stage.pre_flush_s, 1)} s / 至测点 ${P.fmt(stage.capillary_flush_s, 1)} s / ${plan.scan_long ? '定位与采样' : '采样'} ${P.fmt(stage.end_s - stage.sample_start_s, 1)} s`;
      const bar = document.createElement('div');
      bar.className = 'sequence-bar';
      bar.setAttribute('aria-hidden', 'true');
      const offset = document.createElement('span');
      offset.style.width = `${100 * stage.start_s / plan.duration_s}%`;
      bar.appendChild(offset);
      for (const [kind, seconds] of [
        ['settle', stage.stabilize_s], ['pre', stage.pre_flush_s], ['capillary', stage.capillary_flush_s],
        ['capillary', stage.remaining_initial_move_s || 0],
        ['sample', stage.end_s - stage.sample_start_s],
      ]) {
        const span = document.createElement('span');
        span.className = `sequence-${kind}`;
        span.style.width = `${100 * seconds / plan.duration_s}%`;
        bar.appendChild(span);
      }
      row.append(label, bar);
      if (stage.scan_steps?.length) {
        const steps = document.createElement('p');
        steps.className = 'sub';
        steps.textContent = stage.scan_steps.map(point =>
          `${point.target_mm} mm × ${point.sample_count || 1} 帧（反应约 ${P.fmt(point.reaction_time_s, 1)} s）`).join(' → ');
        row.appendChild(steps);
      }
      return row;
    }));
  }

  function render(s) {
    state = s;
    renderPosition(s);
    $('demo-flag').hidden = !s.demo;
    $('platform-mode').textContent = s.demo ? '模拟模式 · 本机' : '独立平台 · 本机';
    P.setStat('status-motor', s.motor.connected ? '已连接' : '未连接', s.motor.connected ? 'ok' : 'warn');
    $('status-motor-detail').textContent = s.motor.connected ? (s.motor.device || s.motor.port || 'ESP32') : (s.motor.last_error || '未连接');
    P.setStat('status-spectrum', s.spectrometer.connected ? '采集中' : '未连接', s.spectrometer.connected ? 'ok' : 'warn');
    $('status-spectrum-detail').textContent = s.spectrometer.connected ? `帧 ${s.spectrometer.record?.seq ?? '—'} · ${s.spectrometer.message || ''}` : (s.spectrometer.error || '未连接');
    const metrics = s.metrics || {};
    P.setStat('status-ph', metrics.ph != null ? P.fmt(metrics.ph, 3) : '—', metrics.ph != null ? 'ok' : 'warn');
    $('status-ph-detail').textContent = metrics.ph != null ? `A607/A450 = ${P.fmt(metrics.ratio, 4)}` : (s.metrics_error || '等待有效光谱');
    P.setStat('status-alpha', metrics.alpha != null ? P.pct(metrics.alpha) : '—', metrics.alpha != null ? 'ok' : 'warn');
    $('status-alpha-detail').textContent = metrics.reaction_error || '由实测 pH 反演';
    const run = s.run;
    const runLabels = {queued:'等待启动', starting:'等待启动确认', running:'推进中', stopping:'等待停稳', pausing:'暂停中', paused:'已暂停',
      done:'已完成', cancelled:'已取消', failed:'注射失败', timed_out:'通信超时'};
    const needsReference = !s.motor.configured || s.motor.axes.some(axis => !axis.anchored);
    const planActive = ['moving', 'pausing', 'paused'].includes(s.position_motion?.state);
    const baselinePending = s.baseline_capture?.state === 'collecting' || s.auto_baseline?.active;
    const stopFault = s.motor.pump?.stop_fault || s.motor.reset?.stop_fault;
    const motorIdle = Object.hasOwn(s, 'position_motion') && s.motor.connected && s.motor.configured && !s.motor.estop_latched
      && !s.motor.busy && !stopFault && !run?.active && !planActive && !baselinePending && !submittingPosition;
    const shorts = s.motor.axes.filter(axis => axis.id !== s.motor.long_id);
    const shortReady = motorIdle && shorts.length === 2 && shorts.every(axis => axis.anchored);
    const longReady = motorIdle && s.long_axis?.anchored;
    $('status-short-home').disabled = !shortReady || !$('status-short-confirm').checked;
    $('status-short-preload').disabled = !shortReady || !$('status-preload-confirm').checked;
    $('status-long-home').disabled = !longReady || !$('status-long-home-confirm').checked;
    const target = $('status-long-target');
    target.min = s.long_axis?.min_mm ?? 30;
    target.max = s.long_axis?.max_mm ?? 200;
    $('status-long-move').disabled = !longReady || !target.value || !target.validity.valid
      || !$('status-long-confirm').checked;
    $('status-long-current').textContent = s.long_axis?.anchored
      ? `当前位置：${P.fmt(s.long_axis.position_mm, 3)} mm` : '当前位置：未建立基准';
    const entries = (s.spectrometer.history || []).filter(entry => entry.reference).map(entry => ({
      id: entry.id, name: entry.name, positions: s.settings.backgrounds.items
        .filter(item => item.history_id === entry.id).map(item => P.fmt(item.position_mm, 2)),
    }));
    const signature = JSON.stringify(entries);
    if (signature !== normalizationSignature) {
      normalizationSignature = signature;
      P.fillSelect($('status-normalization'), entries, entry =>
        entry.positions.length ? `${entry.name} · ${entry.positions.join(' / ')} mm` : entry.name);
      if (entries.some(entry => entry.id === s.background.active_id)) $('status-normalization').value = s.background.active_id;
    }
    $('status-normalization-load').disabled = !Object.hasOwn(s, 'position_motion')
      || !s.spectrometer.connected || !!run?.active || s.motor.busy
      || baselinePending || !$('status-normalization').value;
    $('status-ready').textContent = s.motor.estop_latched ? '急停锁定' : run?.active ? runLabels[run.state]
      : !s.motor.connected ? 'Setup 后开始' : needsReference ? '已连接 · 需重建位置基准' : '设备已连接';
    buildReactionConstants();
    fillSettings(s.settings);
    buildSpeedCards(s.settings);
    const limits = s.pump_limits;
    const flowMax = limits?.flow_max_ml_min;
    const flowMin = limits?.flow_min_ml_min;
    $('run-volume').max = (s.settings.run.three_speeds ? limits?.ratio_max_ml : limits?.available_ml)
      ?? limits?.ratio_max_ml ?? 32;
    $('run-pump-limits').textContent = `单支最多 16 mL，合计最多 32 mL。${limits
      ? `当前配比最多 ${P.fmt(limits.ratio_max_ml, 2)} mL；按剩余安全行程最多 ${P.fmt(limits.available_ml, 2)} mL。`
      : ''}${Number.isFinite(flowMax) ? ` 总流量上限 ${P.fmt(Math.floor(flowMax*1000)/1000, 3)} mL/min。` : ''}`;
    for (let index = 0; index < 3; index++) {
      const input = $(`speed-input-${index}`);
      input.min = flowMin ?? 0.001;
      input.max = flowMax ?? 6.5;
      if (document.activeElement !== input) input.value = s.settings.speeds[index];
      input.disabled = !!run?.active;
      const card = $(`speed-card-${index}`);
      card.classList.toggle('active', index === s.settings.selected_speed);
      $(`speed-select-${index}`).disabled = !!s.run?.active;
      const point = (s.fixed_points || []).find(item => item.index === index);
      $(`speed-residence-${index}`).textContent = point ? `固定点停留 ${P.fmt(point.residence_s, 1)} s` : '—';
    }
    $('tube-volume').textContent = P.fmt(s.detection_volume_ul, 1);
    $('tube-capillary-volume').textContent = `µL · 管内容积 ${P.fmt(s.capillary_volume_ul, 1)}`;
    $('tube-warning').hidden = !s.tube_warning;
    $('tube-warning').textContent = s.tube_warning || '';
    const currentFlow = run?.active ? run.flow_ml_min : s.settings.speeds[s.settings.selected_speed];
    $('tube-flow').textContent = P.fmt(currentFlow, 3);
    const currentPoint = (s.fixed_points || []).find(item => item.index === s.settings.selected_speed);
    $('tube-residence').textContent = currentPoint ? P.fmt(currentPoint.residence_s, 1) : '—';
    P.setBadge('run-state', runLabels[run?.state] || '未运行', run?.state === 'running' ? 'live'
      : run?.state === 'done' ? 'ok' : run ? 'warn' : '');
    renderSequence(s);
    $('run-start').textContent = s.settings.run.three_speeds ? '开始三段连续注射' : '开始单段采样';
    const sequence = s.settings.run.three_speeds;
    const startBlock = submittingStart ? '正在提交启动请求…'
      : savingSettings > 0 ? '正在保存设置，请稍候。'
      : run?.active ? ''
      : s.motor.estop_latched ? '当前急停锁定。'
      : !s.motor.connected ? '请先在 Setup 连接电机。'
      : needsReference ? '请先在 Setup 建立三轴位置基准。'
      : planActive || baselinePending || s.motor.busy ? '请等待当前定位、采集或电机操作结束。'
      : sequence && s.sequence_error ? s.sequence_error
      : sequence && !s.motor.capabilities?.includes('pump_segments') ? '当前板端不支持分段注射。'
      : sequence && !s.spectrometer.connected ? '请连接光谱仪。'
      : sequence && !s.sequence_plan ? '请先生成三档计划。'
      : sequence && !$('run-plan-confirm').checked ? '请先核对瀑布图并勾选计划确认。'
      : !$('run-confirm').checked ? '请先核对注射器、管路和废液接收，并勾选确认。'
      : '';
    $('run-start').disabled = !!run?.active || Boolean(startBlock);
    const startFeedback = $('run-start-feedback');
    const startMessage = startError || startBlock;
    if (startFeedback.textContent !== startMessage) startFeedback.textContent = startMessage;
    startFeedback.hidden = !startMessage;
    startFeedback.classList.toggle('warn-text', Boolean(startError || (sequence && s.sequence_error)));
    $('run-stop').disabled = !run?.active || run.state === 'stopping';
    const paused = run?.state === 'paused';
    const nextPausedJob = paused ? run.motor_job_id : null;
    if (pausedRunJob !== nextPausedJob) {
      pausedRunJob = nextPausedJob;
      $('run-resume-confirm').checked = false;
    }
    $('run-pause').hidden = paused;
    $('run-pause').disabled = changingRun || !run?.can_pause;
    $('run-resume').hidden = !paused;
    $('run-resume-check').hidden = !paused || !run.can_resume;
    $('run-resume').disabled = changingRun || !run?.can_resume || !$('run-resume-confirm').checked;
    $('run-stop').disabled ||= changingRun;
    $('run-record').disabled = !!run?.sequence || !['running','done'].includes(run?.state)
      || (run.resume_count > 0 && !run.fixed_point_ready) || !metrics.valid;
    $('run-volume').disabled = $('run-auto-record').disabled = !!run?.active;
    $('status-estop').disabled = !s.motor.connected;
    const latch = s.motor.estop_latched;
    const recoverConfirm = $('status-recovery-confirm');
    const waiting = s.motor.pending === 'restore_drives' || s.motor.operation === 'restore_drives';
    const recoverReady = latch && s.motor.connected && !s.motor.busy && s.motor.estop_confirmed !== null
      && s.motor.capabilities?.includes('drive_restore') && !submittingRecovery;
    $('status-recovery').hidden = !latch;
    $('status-recovery-connect').hidden = s.motor.connected;
    $('status-recovery-connect').disabled = submittingRecovery || s.motor.connecting || s.motor.busy
      || s.motor.estop_confirmed === null;
    recoverConfirm.disabled = !recoverReady;
    if (!latch || waiting || !s.motor.connected) recoverConfirm.checked = false;
    $('status-recovery-clear').disabled = !recoverReady || !recoverConfirm.checked;
    $('status-recovery-note').textContent = waiting ? '正在验证三轴驱动，未发送位移。急停仍可使用。'
      : P.driveRecoveryError(s.motor) || (!s.motor.connected ? '急停锁仍在。请先重新连接控制板，连接不会解除急停。'
        : s.motor.estop_confirmed === null ? '正在等待急停反馈。'
        : !s.motor.capabilities?.includes('drive_restore') ? '当前板端不支持网页恢复驱动。'
        : '请现场确认停稳并排除故障。若无法确认，请保持锁定并切断电机电源。');
    $('run-hint').textContent = run?.state === 'running'
      ? `启动已确认 ${P.fmt(run.elapsed_s, 1)} s · 编码器反馈 ${P.fmt(run.volume_pushed_ml, 3)} / ${P.fmt(run.push_volume_ml, 3)} mL · ${run.scan_message || run.fixed_point_message}`
      : run?.state === 'pausing' ? '正在暂停：等待板端确认两轴停稳。'
      : paused ? `两轴已停稳 · 已推 ${P.fmt(run.volume_pushed_ml, 3)} mL · ${run.resume_block_reason
        || `剩余 ${P.fmt(run.remaining_volume_ml, 3)} mL，核对后可续推`}`
      : run?.state === 'stopping' ? '已请求结束，等待设备确认停稳。'
      : run?.active ? `尚未确认推进 · 已等待 ${P.fmt(run.startup_wait_s, 1)} s`
      : run?.start_refused ? `上次注射未启动：${run.end_reason}。板端已确认三轴静止。`
      : run && run.stop_confirmed !== true ? `上次注射：${run.end_reason || '未收到完整回执'}。${run.stop_error ? `${run.stop_error}。` : ''}未确认停稳，请现场检查${needsReference ? '并在 Setup 实测重建位置基准' : ''}。`
      : run?.end_reason ? `上次注射：${run.end_reason}。已收到停稳回执${needsReference ? '；请在 Setup 实测重建位置基准' : ''}。`
      : s.motor.connected ? '开始前请确认两根短轴位置、注射器方向和剩余行程。' : '请先在 Setup 连接电机与光谱仪。';
    const jobLabels = {queued:'等待启动', starting:'等待启动确认', running:'注射/运动中', stopping:'停止中', done:'已完成', cancelled:'已取消', failed:'失败'};
    P.setBadge('motor-job', jobLabels[s.motor.job?.state] || s.motor.job?.state || '空闲', s.motor.job?.state === 'running' ? 'live' : '');
    $('motor-events').textContent = (s.motor.events || []).slice(-1)[0]?.message || '';
    P.setBadge('background-active', s.background.active_name ? `背景 ${s.background.active_name}` : '背景 —', s.background.active_id ? 'ok' : 'warn');
    $('metric-a450').textContent = P.fmt(metrics.a450, 4);
    $('metric-a607').textContent = P.fmt(metrics.a607, 4);
    $('metric-ratio').textContent = P.fmt(metrics.ratio, 4);
    $('metric-a450-n').textContent = metrics.short_n ? `${metrics.short_n} 个像素中位数` : '—';
    $('metric-a607-n').textContent = metrics.long_n ? `${metrics.long_n} 个像素中位数` : '—';
    $('metric-ph').textContent = P.fmt(metrics.ph, 3);
    $('metric-ph-note').textContent = metrics.ph != null ? `标定范围 ${P.fmt(s.settings.ph_calibration.ph_min, 2)}–${P.fmt(s.settings.ph_calibration.ph_max, 2)}` : '—';
    $('metric-alpha').textContent = P.pct(metrics.alpha);
    $('metric-alpha-note').textContent = metrics.reaction_valid === false ? (metrics.reaction_error || '超出物理区间') : '实测 pH 反演';
    $('metric-residual').textContent = P.fmt(metrics.residual, 3);
    $('metric-message').textContent = s.metrics_error || metrics.message || (s.spectrometer.connected ? '等待匹配的暗场与空白 I₀。' : '等待光谱仪连接。');
    $('metric-message').className = 'sub mt ' + (metrics.valid ? 'ok-text' : 'warn-text');
    draw(s);
    renderAxes(s.motor);
    renderFixedPoints(s);
    renderPoints(s.run);
    if (s.spectrometer.connected) {
      $('status-preview').hidden = false;
      $('status-preview').src = '/api/platform-preview?t=' + Date.now();
    } else $('status-preview').hidden = true;
    if (document.activeElement !== $('run-volume')) $('run-volume').value = s.settings.run.push_volume_ml;
    if (document.activeElement !== $('run-auto-record')) $('run-auto-record').value = s.settings.run.auto_record_s;
  }

  function bindPositionStart(buttonId, confirmationId, options) {
    const button = $(buttonId), confirmation = $(confirmationId);
    confirmation.oninput = () => state && render(state);
    button.onclick = async () => {
      if (button.disabled || !confirmation.checked || submittingPosition) return;
      submittingPosition = true;
      render(state);
      try {
        if (await P.submitAction('position_start', {...options(), confirmed: true})) confirmation.checked = false;
      } finally {
        submittingPosition = false;
        render(state);
      }
    };
  }

  function bind() {
    renderPosition = P.bindPositionAndBaseline();
    bindPositionStart('status-short-home', 'status-short-confirm', () => ({kind: 'shorts'}));
    bindPositionStart('status-long-home', 'status-long-home-confirm', () => ({kind: 'long', target_mm: 100}));
    bindPositionStart('status-short-preload', 'status-preload-confirm', () => ({kind: 'preload', fluid_path_confirmed: true}));
    bindPositionStart('status-long-move', 'status-long-confirm', () => ({
      kind: 'long', target_mm: $('status-long-target').valueAsNumber,
    }));
    $('status-long-target').oninput = () => state && render(state);
    $('status-normalization-load').onclick = () => P.submitAction('normalization_select', {
      history_id: $('status-normalization').value,
    });
    $('reaction-save').onclick = saveReaction;
    $('tube-save').onclick = saveTubing;
    for (const id of ['run-volume', 'run-auto-record', 'run-mode', 'run-stabilize', 'run-sample',
      'run-scan-long', 'run-scan-length-0', 'run-scan-length-1', 'run-scan-length-2']) {
      $(id).onchange = () => saveSettings({run: sequenceInputs()});
    }
    $('run-plan-confirm').onchange = () => state && render(state);
    $('run-confirm').onchange = () => state && render(state);
    $('run-resume-confirm').onchange = () => state && render(state);
    $('run-start').onclick = async () => {
      if (submittingStart || savingSettings) return;
      if (!$('run-confirm').checked) return P.error('请先核对注射器方向、剩余行程、管路和废液接收');
      submittingStart = true;
      startError = '';
      P.error('');
      render(state);
      const planId = state?.sequence_plan?.id;
      const confirmed = $('run-plan-confirm').checked;
      try {
        await P.command('run_start', {mode: $('run-mode').value, plan_id: planId, confirmed});
        $('run-confirm').checked = false;
        $('run-plan-confirm').checked = false;
        P.toast('启动请求已提交，等待设备确认');
        await P.refresh();
      } catch (exc) {
        startError = '未启动注射：' + exc.message;
        P.error(startError);
      }
      finally {
        submittingStart = false;
        if (state) render(state);
      }
    };
    const changeRun = async (op, body, message) => {
      if (changingRun) return;
      changingRun = true;
      render(state);
      try { await P.submitAction(op, body, message); }
      finally {
        changingRun = false;
        render(state);
      }
    };
    $('run-pause').onclick = () => changeRun('run_pause', {}, '已请求暂停，等待停稳确认');
    $('run-resume').onclick = () => changeRun('run_resume', {confirmed: $('run-resume-confirm').checked}, '已提交剩余行程，等待启动确认');
    $('run-stop').onclick = () => changeRun('run_stop', {}, '已请求结束注射');
    $('run-to-analysis').onclick = () => {
      const run = state?.run;
      if (!run?.points?.length) return;
      if (window.parent === window) location.assign(`/analysis?run=${encodeURIComponent(run.id)}`);
      else window.parent.postMessage({type: 'platform-open-run', runId: run.id}, location.origin);
    };
    $('run-record').onclick = async () => {
      try { const result = await P.command('run_record'); P.toast('已记录固定点'); P.refresh(); return result; }
      catch (exc) { P.error(exc.message); }
    };
    $('status-estop').onclick = async () => {
      try { await P.command('motor_command', {action: 'emergency_stop', body: {}}); P.toast('已提交急停', true); P.refresh(); }
      catch (exc) { P.error(exc.message); }
    };
    $('status-recovery-confirm').onchange = () => state && render(state);
    $('status-recovery-connect').onclick = () => P.submitAction('motor_command', {action: 'connect'});
    $('status-recovery-clear').onclick = async () => {
      if (submittingRecovery || !$('status-recovery-confirm').checked) return;
      submittingRecovery = true;
      $('status-recovery-confirm').checked = false;
      render(state);
      try {
        await P.submitAction('motor_command', {action: 'clear_estop', body: {confirmed: true}}, '已提交，等待驱动验证');
      } finally {
        submittingRecovery = false;
        render(state);
      }
    };
    for (const id of ['reaction-c0','reaction-p0','reaction-cp','reaction-ch','reaction-cb','reaction-mw','reaction-n0','reaction-d0',
      'reaction-pn','reaction-pc1','reaction-pc2','reaction-pp1','reaction-pp2','reaction-pp3','reaction-pb','reaction-phep','reaction-pw',
      'tube-pre','tube-id','tube-length','tube-position']) {
      const node = $(id);
      if (node) node.addEventListener('input', () => {});
    }
  }

  document.addEventListener('platform-state', event => render(event.detail));
  bind();
  P.poll();
})();
