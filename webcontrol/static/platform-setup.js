(() => {
  'use strict';
  const P = Platform, $ = P.$;
  let state = null, devices = [], settingsFilled = false, dirty = new Set(), shortRowsBuilt = '';
  let backgroundSignature = '', anchorSignature = '', historySignature = '', historyNameSource = '';
  let recoveringDrives = false;
  let renderPosition = () => {};
  const rpmLimit = (s = state) => s?.motor.rpm_max ?? 30;
  const ordinaryRpm = (fallback, s = state) => rpmLimit(s) >= 40 ? rpmLimit(s) : fallback;

  function refreshRpmInput(input, limit, defaultRpm) {
    if (input.max !== String(limit)) {
      input.max = limit;
      input.value = defaultRpm;
    }
  }

  function markDirty(id) {
    const node = $(id);
    if (!node) return;
    node.addEventListener('input', () => dirty.add(id));
    node.addEventListener('change', () => dirty.add(id));
  }

  async function motor(action, body = {}) {
    try {
      const reply = await P.command('motor_command', {action, body});
      P.error('');
      P.toast('已提交电机操作');
      await P.refresh();
      return reply;
    } catch (exc) { P.error(exc.message); return null; }
  }

  async function spectrum(command) {
    try {
      await P.command('spectrometer_command', {command});
      setTimeout(P.refresh, 250);
    } catch (exc) { P.error(exc.message); }
  }

  function axisRows(motor) {
    const parent = $('anchor-rows');
    const signature = JSON.stringify((motor.axes || []).map(a => a.id));
    if (signature !== anchorSignature) {
      anchorSignature = signature;
      parent.replaceChildren();
      for (const axis of motor.axes || []) {
        const tr = document.createElement('tr');
        tr.innerHTML = `<td id="anchor-axis-${axis.id}"></td><td id="anchor-position-${axis.id}"></td>
          <td><input id="anchor-mm-${axis.id}" type="number" step="0.01" placeholder="本次实测"></td>
          <td><select id="anchor-sign-${axis.id}"><option value="">沿用</option><option value="-1">反转 −1</option><option value="1">正转 +1</option></select></td>
          <td><select id="anchor-lead-${axis.id}"><option value="">沿用</option><option value="4">4 mm/圈</option><option value="2">2 mm/圈</option></select></td>`;
        parent.appendChild(tr);
      }
    }
    for (const axis of motor.axes || []) {
      $(`anchor-axis-${axis.id}`).textContent = `ID ${axis.id} · ${axis.id === motor.long_id ? '长轴' : '短轴'}`;
      const saved = motor.saved_positions;
      const reference = saved?.long_id === motor.long_id
        ? saved.axes?.find(a => a.id === axis.id)?.position_mm ?? saved.reference_positions?.[axis.id] : null;
      $(`anchor-position-${axis.id}`).textContent = axis.anchored ? `${P.fmt(axis.position_mm, 3)} mm`
        : Number.isFinite(reference) ? `未建立 · 上次 ${P.fmt(reference, 3)} mm（仅参考）` : '未建立';
      const input = $(`anchor-mm-${axis.id}`);
      input.min = axis.physical_min_mm;
      input.max = axis.physical_max_mm;
      for (const key of ['mm', 'sign', 'lead']) {
        $(`anchor-${key}-${axis.id}`).disabled = !motor.connected || !motor.configured || motor.estop_latched || motor.busy;
      }
    }
  }

  function renderAxes(motor) {
    const parent = $('axis-rows');
    parent.replaceChildren();
    for (const axis of motor.axes || []) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>ID ${axis.id}${axis.id === (motor.long_id || 1) ? ' · 长轴' : ''}</td>
        <td>${axis.anchored ? P.fmt(axis.position_mm, 3) + ' mm' : '未标定'}</td>
        <td>${axis.anchored ? '<span class="badge ok">已就绪</span>' : '<span class="badge warn">未就绪</span>'}</td>
        <td>${axis.lead_mm ? axis.lead_mm + ' mm/圈' : '—'}</td>`;
      parent.appendChild(tr);
    }
  }

  function shortAxes(stateValue) {
    return (stateValue?.motor?.axes || []).filter(axis => axis.id !== (stateValue.motor.long_id || 1));
  }

  function shortAxis(id) {
    return (state?.motor?.axes || []).find(axis => axis.id === id);
  }

  function moveShortAxis(id, override) {
    if (!$('short-service-confirm').checked) return P.error('请先核对短轴路径并确认注射器已卸压/解除');
    const axis = shortAxis(id);
    if (!axis || !axis.anchored) return P.error('该短轴尚未建立位置基准');
    const target = override == null ? Number($(`short-target-${id}`).value) : Number(override);
    const rpm = Number($(`short-rpm-${id}`).value);
    if (!Number.isFinite(target) || target < axis.min_mm || target > axis.max_mm) {
      return P.error(`短轴目标须在 ${axis.min_mm}–${axis.max_mm} mm 内`);
    }
    if (!Number.isInteger(rpm) || rpm < 3 || rpm > rpmLimit()) return P.error(`短轴速度须为 3–${rpmLimit()} rpm 整数`);
    if (Math.abs(target - axis.position_mm) < 0.1) return P.toast('该短轴已在目标位置');
    $(`short-target-${id}`).value = target.toFixed(2);
    if (Object.hasOwn(state, 'position_motion')) {
      P.submitAction('position_start', {kind: 'short', axis: id, target_mm: target, rpm, confirmed: true});
    } else {
      motor('move', {axis: id, target_mm: target, rpm});
    }
  }

  function renderShortManual(stateValue) {
    const shorts = shortAxes(stateValue);
    const signature = JSON.stringify(shorts.map(axis => axis.id));
    if (signature !== shortRowsBuilt) {
      shortRowsBuilt = signature;
      const parent = $('short-manual-rows');
      parent.replaceChildren();
      for (const axis of shorts) {
        const tr = document.createElement('tr');
        tr.innerHTML = `<td>ID ${axis.id} · 短轴 ${axis.id === 2 ? 'A' : 'B'}</td>
          <td id="short-current-${axis.id}">—</td>
          <td><input id="short-target-${axis.id}" type="number" min="${axis.min_mm || 30}" max="${axis.max_mm || 210}" step="0.01" placeholder="目标位置"></td>
          <td><input id="short-rpm-${axis.id}" type="number" min="3" max="30" step="1" value="6"></td>
          <td><button class="button small" id="short-move-${axis.id}">移动</button> <button class="button small quiet" id="short-release-${axis.id}">解除到 30</button></td>`;
        parent.appendChild(tr);
        $(`short-move-${axis.id}`).onclick = () => moveShortAxis(axis.id);
        $(`short-release-${axis.id}`).onclick = () => moveShortAxis(axis.id, axis.min_mm || 30);
      }
    }
    const ready = stateValue.motor.connected && stateValue.motor.configured
      && !stateValue.motor.busy && !stateValue.run?.active && !positionBlocked(stateValue)
      && $('short-service-confirm').checked;
    for (const axis of shorts) {
      refreshRpmInput($(`short-rpm-${axis.id}`), rpmLimit(stateValue), ordinaryRpm(6, stateValue));
      const current = $(`short-current-${axis.id}`);
      if (current) current.textContent = axis.anchored ? `${P.fmt(axis.position_mm, 3)} mm` : '未建立';
      for (const id of [`short-move-${axis.id}`, `short-release-${axis.id}`]) {
        const button = $(id);
        if (button) button.disabled = !ready || !axis.anchored;
      }
    }
    return shorts;
  }

  function fillSettings(settings) {
    if (settingsFilled) return;
    settingsFilled = true;
    for (const id of ['syringe-axis-a', 'syringe-axis-b']) {
      const select = $(id);
      if (!select.options.length) {
        for (const axis of [1, 2, 3]) select.add(new Option(`ID ${axis}`, String(axis)));
      }
    }
    const s = settings.syringe;
    $('syringe-axis-a').value = String(s.axis_a);
    $('syringe-axis-b').value = String(s.axis_b);
    $('syringe-diameter').value = s.diameter_mm;
    $('syringe-direction-a').value = String(s.direction_a);
    $('syringe-direction-b').value = String(s.direction_b);
    $('syringe-remaining-a').value = s.remaining_a_mm;
    $('syringe-remaining-b').value = s.remaining_b_mm;
    $('syringe-ratio-a').value = s.ratio_a;
    $('syringe-ratio-b').value = s.ratio_b;
    $('background-auto').checked = settings.backgrounds.auto;
    $('background-tolerance').value = settings.backgrounds.tolerance_mm;
    $('long-axis-id').value = String(state.motor.long_id || 1);
  }

  function renderBackground(settings, background, history) {
    const signature = JSON.stringify(history);
    if (signature !== historySignature) {
      historySignature = signature;
      for (const id of ['background-history', 'spectrum-history']) {
        const select = $(id);
        const current = select.value;
        select.replaceChildren();
        for (const entry of history || []) {
          const detail = [entry.dark ? '暗场' : '', entry.roi ? '范围' : '', entry.peaks ? '峰位' : '', entry.reference ? 'I₀' : '']
            .filter(Boolean).join(' / ');
          select.add(new Option(entry.name + (detail ? ' · ' + detail : ''), entry.id));
        }
        if (!select.options.length) select.add(new Option('连接光谱仪后显示历史记录', ''));
        if (history?.some(entry => entry.id === current)) select.value = current;
      }
    }
    $('background-position').value = Number.isFinite(background.position_mm) ? background.position_mm.toFixed(3) : '';
    $('background-auto-badge').textContent = background.auto ? '自动匹配开启' : '手动模式';
    $('background-auto-badge').className = 'badge ' + (background.auto ? 'ok' : '');
    $('background-match').textContent = background.nearest
      ? `当前位置匹配：${background.nearest.name}（绑定 ${background.nearest.position_mm.toFixed(2)} mm）`
      : background.position_mm == null ? '长轴尚未建立位置基准。' : '当前位置没有容差内的背景映射。';
    const rowsSignature = JSON.stringify(settings.backgrounds.items);
    if (rowsSignature === backgroundSignature) return;
    backgroundSignature = rowsSignature;
    const parent = $('background-rows');
    parent.replaceChildren();
    if (!settings.backgrounds.items.length) {
      parent.innerHTML = '<tr><td colspan="4" class="empty">尚无位置背景绑定。</td></tr>';
    } else {
      settings.backgrounds.items.forEach((item, index) => {
        const tr = document.createElement('tr');
        tr.innerHTML = `<td>${item.position_mm.toFixed(2)}</td>
          <td class="mono">${P.escape(item.history_id)}</td>
          <td><input data-name="${index}" value="${P.escape(item.name)}"></td>
          <td><button class="button small" data-rename="${index}">保存名称</button> <button class="button small" data-remove="${index}">移除</button></td>`;
        parent.appendChild(tr);
      });
      parent.querySelectorAll('[data-rename]').forEach(button => {
        button.onclick = async () => {
          const index = Number(button.dataset.rename);
          const input = parent.querySelector(`[data-name="${index}"]`);
          try {
            await P.command('background_rename', {index, name: input.value.trim()});
            P.toast('背景名称已更新');
            P.refresh();
          } catch (exc) { P.error(exc.message); }
        };
      });
      parent.querySelectorAll('[data-remove]').forEach(button => {
        button.onclick = async () => {
          try { await P.command('background_remove', {index: Number(button.dataset.remove)}); P.refresh(); }
          catch (exc) { P.error(exc.message); }
        };
      });
    }
  }

  function drawSpectrum(spectrum) {
    const record = spectrum.record;
    if (!record) return P.drawChart($('setup-spectrum-chart'), {empty: '连接并等待第一帧'});
    const x = record.wavelength_nm || record.pixel;
    P.drawChart($('setup-spectrum-chart'), {
      series: [{x, y: record.intensity, color: '#71d5bb', width: 1.6}],
      xLabel: record.wavelength_nm ? '波长 nm' : '像素', yLabel: '强度 counts',
    });
  }

  function drawBackground(spectrum, positionWarning) {
    const dark = spectrum.dark || {};
    const reference = spectrum.halogen || {};
    const darkCurve = dark.background_curve;
    const referenceCurve = reference.intensity;
    const series = [];
    if (Array.isArray(darkCurve) && darkCurve.length) {
      series.push({
        x: Array.from({length: darkCurve.length}, (_, index) => index),
        y: darkCurve, color: '#7aa7d8', width: 1.5,
      });
    }
    if (Array.isArray(referenceCurve) && referenceCurve.length) {
      series.push({
        x: Array.from({length: referenceCurve.length}, (_, index) => index),
        y: referenceCurve, color: '#e8b86d', width: 1.8,
      });
    }
    P.drawChart($('setup-background-chart'), {
      series, xLabel: 'ROI 像素序号', yLabel: 'counts',
      left: 64, empty: '尚无暗场/空白 I₀',
    });
    const record = spectrum.record;
    const transmittance = record?.photometry?.transmittance;
    if (!positionWarning && Array.isArray(transmittance)) {
      P.drawChart($('setup-normalized-chart'), {
        series: [{x: record.wavelength_nm || record.pixel, y: transmittance, color: '#72d6bd', width: 1.8}],
        xLabel: '波长 nm', yLabel: 'I / I₀', left: 64,
      });
    } else {
      P.drawChart($('setup-normalized-chart'), {empty: positionWarning || '需要匹配的暗场与空白 I₀', xLabel: '波长 nm', yLabel: 'I / I₀'});
    }
    const darkText = Array.isArray(darkCurve) && darkCurve.length ? `暗场 ${darkCurve.length} 点` : '无暗场';
    const referenceText = Array.isArray(referenceCurve) && referenceCurve.length ? `空白 I₀ ${referenceCurve.length} 点` : '无空白 I₀';
    const activeText = positionWarning || (record?.photometry?.active
      ? `归一化有效 · ${record.photometry.valid_pixels ?? '—'} 像素`
      : (record?.photometry?.message || '尚未归一化'));
    $('setup-background-note').textContent = `${darkText} · ${referenceText} · ${activeText}`;
  }

  function render(s) {
    state = s;
    renderPosition(s);
    $('demo-flag').hidden = !s.demo;
    $('platform-mode').textContent = s.demo ? '模拟模式 · 本机' : '独立平台 · 本机';
    P.setStat('setup-motor-badge', s.motor.connected ? '已连接' : s.motor.connecting ? '连接中' : '未连接', s.motor.connected ? 'ok' : 'warn');
    $('setup-motor-detail').textContent = s.motor.connected ? (s.motor.device || s.motor.port || 'ESP32') : (s.motor.last_error || '点击连接电机');
    P.setBadge('motor-state', s.motor.connected ? '已连接' : '未连接', s.motor.connected ? 'ok' : '');
    $('motor-port').textContent = s.motor.connected ? `${s.motor.device || 'ESP32'} · ${s.motor.port || ''}` : (s.motor.last_error || '串口待连接');
    $('motor-connect').disabled = s.motor.connected || s.motor.connecting;
    $('motor-disconnect').disabled = !s.motor.connected;
    $('motor-stop').disabled = !s.motor.connected;
    $('motor-estop').disabled = !s.motor.connected && !s.motor.estop_latched;
    const m = s.motor;
    const latched = m.estop_latched;
    const stopFault = m.pump?.stop_fault === true || m.reset?.stop_fault === true;
    const canConfigure = m.connected && !m.busy && !latched && !stopFault;
    const allAnchored = m.configured && m.axes.every(axis => axis.anchored);
    const supportsRestore = m.capabilities?.includes('drive_restore');
    const recovering = m.pending === 'restore_drives' || m.operation === 'restore_drives';
    const recoveryReady = m.connected && !m.busy && !recoveringDrives && supportsRestore
      && (!latched || m.estop_confirmed !== null);
    $('drive-recovery').hidden = !latched && !supportsRestore;
    $('drive-restore-confirm').disabled = !recoveryReady;
    if (recovering || !m.connected) $('drive-restore-confirm').checked = false;
    $('drive-restore').disabled = !recoveryReady || !$('drive-restore-confirm').checked;
    $('drive-restore').textContent = latched ? '解除急停并验证驱动' : '恢复驱动状态';
    $('motor-setup-step').textContent = recovering ? '正在验证三轴驱动，未发送位移。急停仍可使用。' : P.driveRecoveryError(m) || (latched
      ? m.estop_confirmed === null ? '急停处理中：等待设备反馈。'
        : !m.connected ? '急停锁定：请先连接电机；重新连接不会解除急停。'
        : !supportsRestore ? '急停锁定：当前板端不支持受控恢复，不能建立基准。'
        : m.estop_confirmed === true ? '急停已确认。排除故障后，请勾选确认并解除急停，再确认机号与尺量位置。'
        : '急停仍锁定，本次连接没有停稳回执。若无法现场确认停稳，请切断电机电源，勿解除急停。'
      : !m.connected ? '请先连接电机。'
      : stopFault ? '板端未确认停稳，已禁止运动。无法确认静止时请切断电机电源；排除故障并确认停稳后，可在此恢复驱动，无需重启控制台。'
      : !m.configured ? '下一步：核对机号与长轴，点击「确认对应关系」。'
      : !allAnchored ? '下一步：输入三轴当前实测位置，点击「建立三轴基准」。'
      : '三轴位置基准已建立。');
    if (latched) P.setBadge('motor-state', '急停锁定', 'warn');
    else if (stopFault) P.setBadge('motor-state', '停机故障锁定', 'warn');
    $('motor-configure').disabled = !canConfigure || !$('mapping-confirmed').checked;
    $('anchor-all').disabled = !canConfigure || !m.configured || !$('anchor-confirm').checked;
    $('setup-long-position').textContent = s.long_axis?.anchored ? `${P.fmt(s.long_axis.position_mm, 3)} mm` : '—';
    $('long-position').textContent = s.long_axis?.anchored
      ? `长轴当前位置 ${P.fmt(s.long_axis.position_mm, 3)} mm · 安全范围 ${s.long_axis.min_mm}–${s.long_axis.max_mm} mm`
      : '长轴尚未建立位置基准；请先完成尺量标定。';
    if (document.activeElement !== $('long-target') && !$('long-target').value && s.long_axis?.anchored) {
      $('long-target').value = s.long_axis.position_mm.toFixed(2);
    }
    const saved = s.motor.saved_positions;
    const eligible = s.motor.position_reconnect_eligible ?? saved?.reliable;
    $('restore-positions').disabled = !canConfigure || eligible !== true;
    if (saved && saved.saved_at) {
      const when = new Date(saved.saved_at).toLocaleString('zh-CN', {hour12: false});
      const current = m.connected && m.configured && m.axes.every(axis => axis.anchored) && !m.estop_latched;
      const label = current ? (m.busy ? '当前保留位置基准，确认停稳后更新记录' : '当前位置基准有效') : eligible
        ? '近期编码器记录可核对' : '旧位置仅供参考（记录过期或无匹配反馈）';
      $('position-save-state').textContent = `${label} · 最后确认 ${when} · ${saved.reason || ''}`;
    } else {
      $('position-save-state').textContent = '尚无自动保存位置；连接、标定并保持静止后，平台每 2 秒检查一次。';
    }
    $('save-positions').disabled = !s.motor.connected || !s.motor.configured || s.motor.busy
      || s.motor.estop_latched || saved?.reliable === false || !(s.motor.axes || []).every(axis => axis.anchored);
    const longReady = s.motor.connected && s.motor.configured && s.long_axis?.anchored && !s.motor.busy
      && !s.motor.estop_latched && !s.run?.active && !positionBlocked(s);
    $('long-move').disabled = !longReady || !$('long-confirm').checked;
    refreshRpmInput($('long-rpm'), rpmLimit(s), ordinaryRpm(12, s));
    $('long-rpm-label').textContent = `速度 rpm（3–${rpmLimit(s)}）`;
    $('long-jog-minus').disabled = !longReady;
    $('long-jog-plus').disabled = !longReady;
    const shorts = renderShortManual(s);
    const shortReady = s.motor.connected && s.motor.configured && !s.motor.busy && !s.run?.active && !positionBlocked(s)
      && shorts.length === 2 && shorts.every(axis => axis.anchored && Number.isFinite(axis.min_mm));
    $('short-service').disabled = !shortReady || !$('short-service-confirm').checked;
    $('short-preload').disabled = !shortReady || !!stopFault || latched || !$('short-preload-confirm').checked;
    P.setStat('setup-spectrum-badge', s.spectrometer.connected ? '采集中' : s.spectrometer.status === 'connecting' ? '连接中' : '未连接', s.spectrometer.connected ? 'ok' : 'warn');
    $('setup-spectrum-detail').textContent = s.spectrometer.connected ? (s.spectrometer.device?.name || 'USB 光谱仪') : (s.spectrometer.error || '点击扫描并连接');
    P.setBadge('spectrum-state', s.spectrometer.connected ? '已连接' : '未连接', s.spectrometer.connected ? 'ok' : '');
    $('spectrum-detail').textContent = s.spectrometer.connected
      ? `${s.spectrometer.device?.name || '光谱仪'} · ${s.spectrometer.device?.width || '?'} × ${s.spectrometer.device?.height || '?'} · 帧 ${s.spectrometer.record?.seq ?? '—'}`
      : (s.spectrometer.error || s.spectrometer.message || '尚未连接');
    $('spectrum-connect').disabled = s.spectrometer.connected;
    $('spectrum-disconnect').disabled = !s.spectrometer.connected;
    if (s.spectrometer.connected) {
      $('spectrum-preview').hidden = false;
      $('spectrum-preview').src = '/api/platform-preview?t=' + Date.now();
    } else {
      $('spectrum-preview').hidden = true;
    }
    const calibration = s.spectrometer.wavelength_calibration;
    $('spectrum-calibration-state').textContent = calibration?.saved
      ? `波长标定：${calibration.id || '已保存'} · 暗场：${s.spectrometer.dark?.status || '未应用'} · 空白 I₀：${s.spectrometer.halogen?.saved ? '已保存' : '未保存'}`
      : `波长标定未载入 · 暗场：${s.spectrometer.dark?.status || '未应用'} · 空白 I₀：${s.spectrometer.halogen?.saved ? '已保存' : '未保存'}`;
    $('setup-background-badge').textContent = s.background.active_name || '未载入';
    $('setup-background-detail').textContent = s.background.mapped_position_mm != null ? `绑定位置 ${P.fmt(s.background.mapped_position_mm, 2)} mm` : '未绑定位置';
    P.setStat('setup-background-badge', s.background.active_name || '未载入', s.background.active_id ? 'ok' : 'warn');
    $('setup-ready').textContent = s.motor.connected && s.spectrometer.connected && s.spectrometer.dark?.status === 'ready'
      ? '设备已连接 · 等待背景匹配' : '按顺序连接设备';
    fillSettings(s.settings);
    axisRows(s.motor);
    renderAxes(s.motor);
    renderBackground(s.settings, s.background, s.spectrometer.history || []);
    $('background-add').disabled = !!s.auto_baseline?.active;
    $('background-save').disabled = !!s.auto_baseline?.active;
    const historyEntries = s.spectrometer.history || [];
    const selectedHistory = historyEntries.find(entry => entry.id === $('spectrum-history').value);
    const source = JSON.stringify([selectedHistory?.id, selectedHistory?.name]);
    if (source !== historyNameSource) {
      historyNameSource = source;
      $('spectrum-history-name').value = selectedHistory?.name || '';
    }
    if (s.migration) {
      const counts = s.migration.counts || {};
      P.setBadge('migration-badge', '已迁移', 'ok');
      $('migration-summary').textContent = `迁移时间：${s.migration.migrated_at || '—'} · 位置记录 ${counts.positions || 0} · 光谱标定 ${counts.calibrations || 0} · 采集文件 ${counts.captures || 0} · 电机日志 ${(counts.motor_events || 0) + (counts.motor_bench_events || 0)}`;
      $('migration-detail').textContent = `旧目录：${s.migration.legacy_root || '—'}。重新连接电机后，Controller 会在身份匹配时恢复迁移的电机位置；光谱历史下拉框会列出迁移的标定记录。`;
    } else {
      P.setBadge('migration-badge', '未迁移', 'warn');
      $('migration-summary').textContent = '尚未发现 migration.json；可按 docs/platform.md 运行迁移工具。';
      $('migration-detail').textContent = '';
    }
    drawSpectrum(s.spectrometer);
    drawBackground(s.spectrometer, s.background.position_warning);
    if (document.activeElement === $('background-tolerance') || document.activeElement === $('background-auto')) {
      // Keep the user's in-progress edit from being overwritten.
    } else {
      $('background-tolerance').value = s.settings.backgrounds.tolerance_mm;
      $('background-auto').checked = s.settings.backgrounds.auto;
    }
    if (!document.activeElement.closest?.('.panel')) {
      $('long-axis-id').value = String(s.motor.long_id || 1);
    }
    const exposure = s.spectrometer.record?.exposure?.value;
    if (document.activeElement !== $('spectrum-exposure') && Number.isFinite(exposure)) $('spectrum-exposure').value = exposure;
    const processing = s.spectrometer.processing;
    if (document.activeElement !== $('spectrum-average') && processing?.buffer_size) $('spectrum-average').value = processing.buffer_size;
    if (document.activeElement !== $('spectrum-hold') && typeof processing?.hold_peaks === 'boolean') $('spectrum-hold').checked = processing.hold_peaks;
    $('spectrum-dark-start').disabled = !s.spectrometer.connected || !$('spectrum-dark-confirm').checked;
    $('spectrum-dark-save').disabled = s.spectrometer.dark?.savable !== true;
    $('spectrum-dark-reset').disabled = !s.spectrometer.connected;
    $('spectrum-blank-capture').disabled = !s.spectrometer.connected || !$('spectrum-blank-confirm').checked;
    $('spectrum-history-load').disabled = !s.spectrometer.connected || !$('spectrum-history').value;
    const opticalReady = s.spectrometer.connected && !s.auto_baseline?.active && s.spectrometer.roi_selection?.ready
      && !s.spectrometer.roi_selection?.scanning && !s.run?.active && s.baseline_capture?.state !== 'collecting';
    $('spectrum-wave-save').disabled = !opticalReady;
    $('spectrum-lamp-capture').disabled = !opticalReady || !$('spectrum-lamp-confirm').checked
      || (s.spectrometer.record?.stats?.buffer_len ?? 0) < 32;
    const lamp = s.spectrometer.lamp;
    P.drawChart($('setup-lamp-chart'), lamp
      ? {series: [{x: lamp.pixels, y: lamp.intensity, color: '#e8b86d'}], xLabel: '绝对像素', yLabel: 'counts'}
      : {empty: '冻结灯谱后显示绝对像素'});
    $('spectrum-lamp-peaks').textContent = lamp?.peaks?.length
      ? `候选峰像素：${lamp.peaks.map(peak => peak.pixel).join('、')}。请按实际谱线填写对应波长。` : '';
    $('spectrum-archive-save').disabled = !opticalReady
      || !(s.spectrometer.wavelength_calibration?.saved || s.spectrometer.dark?.status === 'ready');
    $('spectrum-operation-message').textContent = s.spectrometer.error || s.spectrometer.history_message
      || (s.spectrometer.connected ? s.spectrometer.message || '' : '');
  }

  async function saveSyringe() {
    try {
      await P.command('settings_update', {settings: {syringe: {
        axis_a: Number($('syringe-axis-a').value),
        axis_b: Number($('syringe-axis-b').value),
        diameter_mm: Number($('syringe-diameter').value),
        direction_a: Number($('syringe-direction-a').value),
        direction_b: Number($('syringe-direction-b').value),
        remaining_a_mm: Number($('syringe-remaining-a').value),
        remaining_b_mm: Number($('syringe-remaining-b').value),
        ratio_a: Number($('syringe-ratio-a').value),
        ratio_b: Number($('syringe-ratio-b').value),
      }}});
      P.toast('注射器参数已保存');
      P.refresh();
    } catch (exc) { P.error(exc.message); }
  }

  async function saveBackgroundSettings() {
    try {
      await P.command('settings_update', {settings: {backgrounds: {
        auto: $('background-auto').checked,
        tolerance_mm: Number($('background-tolerance').value),
      }}});
      P.toast('背景自动匹配设置已保存');
      P.refresh();
    } catch (exc) { P.error(exc.message); }
  }

  async function scanDevices() {
    try {
      const data = await P.request('/api/platform-devices');
      devices = data.devices || [];
      const select = $('spectrum-device');
      select.replaceChildren();
      devices.forEach((device, index) => {
        const option = document.createElement('option');
        option.value = String(index);
        option.textContent = `${device.name} · ${device.vid_pid}${device.eligible ? '' : '（排除）'}`;
        option.disabled = !device.eligible;
        select.appendChild(option);
      });
      const first = devices.findIndex(device => device.eligible);
      select.value = first >= 0 ? String(first) : '';
      if (first < 0) P.error('未发现 Enzyflow 光谱仪；不会使用内置摄像头。');
      else P.error('');
    } catch (exc) { P.error(exc.message); }
  }

  function positionBlocked(s) {
    return ['moving', 'pausing', 'paused'].includes(s.position_motion?.state) || s.baseline_capture?.state === 'collecting'
      || !!s.auto_baseline?.active;
  }

  function bind() {
    renderPosition = P.bindPositionAndBaseline();
    for (const id of ['syringe-axis-a','syringe-axis-b','syringe-diameter','syringe-direction-a','syringe-direction-b',
      'syringe-remaining-a','syringe-remaining-b','syringe-ratio-a','syringe-ratio-b','background-auto',
      'background-tolerance','long-axis-id','spectrum-exposure','spectrum-average','spectrum-smooth','spectrum-hold']) markDirty(id);
    $('motor-connect').onclick = () => motor('connect');
    $('motor-disconnect').onclick = () => motor('disconnect');
    $('motor-stop').onclick = () => motor('stop');
    $('motor-estop').onclick = () => motor('emergency_stop');
    for (const id of ['mapping-confirmed', 'anchor-confirm', 'drive-restore-confirm']) {
      $(id).onchange = () => state && render(state);
    }
    $('motor-configure').onclick = () => {
      if (!$('mapping-confirmed').checked) return P.error('请先核对机号与实物');
      const longID = Number($('long-axis-id').value);
      if (state?.motor.configured && state.motor.long_id === longID) {
        return P.toast('对应关系未变，保留现有位置基准');
      }
      motor('configure', {ids: [1, 2, 3], long_id: longID, confirmed: true});
    };
    $('anchor-all').onclick = () => {
      if (!$('anchor-confirm').checked) return P.error('请确认三个数字均为本次尺量');
      const positions = [];
      for (const axis of state.motor.axes) {
        const input = $(`anchor-mm-${axis.id}`);
        if (!input.value || !input.validity.valid) return P.error(`请输入 ID${axis.id} 本次实测位置（${input.min}–${input.max} mm）`);
        const sign = $(`anchor-sign-${axis.id}`).value, lead = $(`anchor-lead-${axis.id}`).value;
        positions.push({axis: axis.id, mm: input.valueAsNumber,
          ...(sign ? {sign: Number(sign)} : {}), ...(lead ? {lead: Number(lead)} : {})});
      }
      if (positions.length === 3) motor('anchor', {positions, confirmed: true});
    };
    $('save-positions').onclick = () => motor('save_positions');
    $('restore-positions').onclick = () => motor('restore_positions');
    const moveLong = () => {
      if (!$('long-confirm').checked) return P.error('请先核对长轴路径与目标');
      const target = Number($('long-target').value);
      const rpm = Number($('long-rpm').value);
      const axis = state?.long_axis;
      if (!axis || !Number.isFinite(target) || target < axis.min_mm || target > axis.max_mm) {
        return P.error('长轴目标须在安全范围内（30–200 mm）');
      }
      if (!Number.isInteger(rpm) || rpm < 3 || rpm > rpmLimit()) return P.error(`长轴速度须为 3–${rpmLimit()} rpm 整数`);
      if (Math.abs(target - (state?.long_axis?.position_mm ?? target)) < 0.1) return P.toast('长轴已在目标位置');
      if (Object.hasOwn(state, 'position_motion')) {
        P.submitAction('position_start', {kind: 'long', target_mm: target, rpm, confirmed: true});
      } else {
        motor('move', {axis: state.long_axis.id, target_mm: target, rpm});
      }
    };
    $('long-move').onclick = moveLong;
    $('long-jog-minus').onclick = () => {
      if (!state?.long_axis?.anchored) return P.error('长轴尚未建立位置基准');
      motor('jog', {axis: state.motor.long_id || 1, delta_mm: -1, rpm: ordinaryRpm(6)});
    };
    $('long-jog-plus').onclick = () => {
      if (!state?.long_axis?.anchored) return P.error('长轴尚未建立位置基准');
      motor('jog', {axis: state.motor.long_id || 1, delta_mm: 1, rpm: ordinaryRpm(6)});
    };
    $('long-confirm').onchange = () => state && render(state);
    $('short-service-confirm').onchange = () => state && render(state);
    $('short-preload-confirm').onchange = () => state && render(state);
    $('short-preload').onclick = async () => {
      if (!$('short-preload-confirm').checked) return P.error('请确认换液已完成，管路畅通并可接收排液');
      if (await P.submitAction('position_start', {kind: 'preload', confirmed: true, fluid_path_confirmed: true})) {
        $('short-preload-confirm').checked = false;
        if (state) render(state);
      }
    };
    $('short-service').onclick = () => {
      if (!$('short-service-confirm').checked) return P.error('请先确认注射器已卸压');
      if (Object.hasOwn(state, 'position_motion')) {
        P.submitAction('position_start', {kind: 'shorts', confirmed: true});
      } else {
        const moves = shortAxes(state).map(axis => ({axis: axis.id, target_mm: 30, rpm: ordinaryRpm(6)}));
        motor('move_group', {moves});
      }
    };
    $('drive-restore').onclick = async () => {
      if (recoveringDrives || !state?.motor.connected) return;
      if (!$('drive-restore-confirm').checked) return P.error('请确认电机已停止并允许恢复驱动');
      recoveringDrives = true;
      render(state);
      try {
        const action = state.motor.estop_latched ? 'clear_estop' : 'restore_drives';
        if (await motor(action, {confirmed: true})) {
          for (const id of ['drive-restore-confirm', 'mapping-confirmed', 'anchor-confirm']) $(id).checked = false;
        }
      } finally {
        recoveringDrives = false;
        if (state) render(state);
      }
    };
    $('syringe-save').onclick = saveSyringe;
    $('spectrum-scan').onclick = scanDevices;
    $('spectrum-connect').onclick = () => {
      const device = devices[Number($('spectrum-device').value)];
      if (!device || !device.eligible) return P.error('请先扫描并选择可用光谱仪');
      spectrum({op: 'connect', device: {
        vid_pid: device.vid_pid, by_id: device.by_id, name: device.name,
      }});
    };
    $('spectrum-disconnect').onclick = () => spectrum({op: 'disconnect'});
    $('spectrum-exposure-auto').onclick = () => spectrum({op: 'exposure_auto'});
    $('spectrum-exposure-apply').onclick = () => spectrum({op: 'exposure', value: Number($('spectrum-exposure').value), auto: false, draft: false});
    $('spectrum-processing-apply').onclick = () => spectrum({
      op: 'processing', average: Number($('spectrum-average').value),
      smooth: Number($('spectrum-smooth').value) > 0, hold: $('spectrum-hold').checked,
    });
    $('spectrum-roi-auto').onclick = () => spectrum({op: 'auto_roi'});
    $('spectrum-dark-start').onclick = () => spectrum({op: 'dark_start', frames: 32, full_frame: true, confirmed: true});
    $('spectrum-dark-save').onclick = () => spectrum({op: 'dark_save'});
    $('spectrum-dark-reset').onclick = () => spectrum({op: 'dark_reset'});
    $('spectrum-blank-capture').onclick = () => spectrum({op: 'halogen_capture', confirmed: $('spectrum-blank-confirm').checked});
    $('spectrum-dark-confirm').onchange = () => state && render(state);
    $('spectrum-blank-confirm').onchange = () => state && render(state);
    $('spectrum-history-load').onclick = () => P.submitAction('background_select', {history_id: $('spectrum-history').value});
    $('spectrum-lamp-confirm').onchange = () => state && render(state);
    $('spectrum-lamp-capture').onclick = () => P.submitAction('spectrometer_command', {command: {
      op: 'lamp_capture', confirmed: $('spectrum-lamp-confirm').checked,
    }});
    $('spectrum-wave-form').onsubmit = event => {
      event.preventDefault();
      const points = $('spectrum-wave-points').value.trim().split(/\r?\n/).filter(line => line.trim())
        .map(line => line.trim().split(/[\s,，;；]+/).map(Number));
      if (points.length < 3 || points.length > 20 || points.some(p => p.length !== 2 || p.some(n => !Number.isFinite(n)))) {
        return P.error('请填写 3–20 行有效标定点，每行「绝对像素, 波长 nm」');
      }
      const lamp = state?.spectrometer.lamp;
      P.submitAction('spectrometer_command', {command: lamp
        ? {op: 'lamp_calibrate', snapshot_id: lamp.id, points, check_points: [], degree: 2}
        : {op: 'calibrate', points}});
    };
    $('spectrum-archive-form').onsubmit = event => {
      event.preventDefault();
      const name = $('spectrum-archive-name').value.trim();
      if (!name) return P.error('请输入新标定文件名');
      P.submitAction('spectrometer_command', {command: {op: 'history_save_as', name, location: '.'}});
    };
    $('spectrum-history').onchange = () => state && render(state);
    $('spectrum-history-rename').onclick = async () => {
      const historyId = $('spectrum-history').value;
      const name = $('spectrum-history-name').value.trim();
      if (!historyId) return P.error('请先选择或载入一条历史记录');
      if (!name) return P.error('请输入显示名称');
      try {
        await P.command('history_rename', {history_id: historyId, name});
        P.toast('历史显示名称已更新');
        P.refresh();
      } catch (exc) { P.error(exc.message); }
    };
    $('background-add').onclick = async () => {
      if (state?.background.position_mm == null) return P.error('长轴尚未建立位置基准');
      if (!$('background-history').value) return P.error('请选择历史背景记录');
      try {
        await P.command('background_add', {position_mm: state.background.position_mm, history_id: $('background-history').value});
        P.toast('已绑定当前位置背景');
        P.refresh();
      } catch (exc) { P.error(exc.message); }
    };
    $('background-save').onclick = saveBackgroundSettings;
  }

  document.addEventListener('platform-state', event => render(event.detail));
  window.addEventListener('beforeunload', () => {});
  bind();
  P.poll();
})();
