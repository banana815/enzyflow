/* Shared helpers for the isolated all-in-one lab platform. */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const token = document.querySelector('meta[name="enzyflow-token"]').content;
  if (new URLSearchParams(location.search).get('embed') === '1') {
    document.body.classList.add('embedded');
  }
  const state = {value: null, error: '', pending: false};

  async function request(path, body) {
    const response = await fetch(path, {
      cache: 'no-store',
      signal: AbortSignal.timeout(15000),
      ...(body ? {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Enzyflow-Token': token},
        body: JSON.stringify(body),
      } : {}),
    });
    const data = await response.json();
    if (!response.ok || data.ok === false) throw new Error(data.error || '平台请求失败');
    return data;
  }

  async function command(op, extra = {}) {
    return request('/api/platform', {op, ...extra});
  }

  function error(message = '') {
    state.error = message || '';
    const node = $('platform-error');
    if (node) {
      node.textContent = state.error;
      node.hidden = !state.error;
      node.classList.toggle('hidden', !state.error);
    }
  }

  function toast(message, bad = false) {
    const node = $('platform-toast');
    if (!node) return;
    node.textContent = message;
    node.classList.toggle('bad', bad);
    node.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { node.hidden = true; }, 3200);
  }

  async function refresh() {
    try {
      const value = await request('/api/platform-state');
      state.value = value;
      if (state.error.startsWith('平台服务不可用：')) error('');
      document.dispatchEvent(new CustomEvent('platform-state', {detail: value}));
      return value;
    } catch (exc) {
      error('平台服务不可用：' + exc.message);
      return null;
    }
  }

  function poll() {
    refresh();
    setInterval(refresh, 1200);
  }

  const fmt = (value, digits = 2) => Number.isFinite(value) ? Number(value).toFixed(digits) : '—';
  const pct = value => Number.isFinite(value) ? `${Number(value).toFixed(2)}%` : '—';
  const num = value => Number.isFinite(value) ? Number(value).toFixed(3) : '—';
  const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const time = value => value ? new Date(value * 1000).toLocaleTimeString('zh-CN', {hour12: false}) : '—';

  function badge(text, tone = '') {
    const span = document.createElement('span');
    span.className = 'badge ' + tone;
    span.textContent = text;
    return span;
  }

  function setBadge(id, text, tone = '') {
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    node.className = 'badge ' + tone;
  }

  function setStat(id, text, tone = '') {
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    node.className = 'stat-value ' + tone;
  }

  function axisById(motor, id) {
    return (motor?.axes || []).find(axis => axis.id === id);
  }

  function longAxis(motor) {
    return axisById(motor, motor?.long_id || 1);
  }

  function drawChart(canvas, config) {
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const width = canvas.clientWidth || canvas.width;
    const height = canvas.clientHeight || canvas.height;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = '#0b1918';
    ctx.fillRect(0, 0, width, height);
    const series = (config?.series || []).filter(item => item.x?.length && item.y?.length);
    if (!series.length) {
      ctx.fillStyle = '#6b8984';
      ctx.font = '13px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText(config?.empty || '暂无数据', width / 2, height / 2);
      return;
    }
    const left = config.left ?? 56, right = config.right ?? 16, top = 18, bottom = 44;
    let xmin = Infinity, xmax = -Infinity, ymin = Infinity, ymax = -Infinity;
    for (const item of series) {
      for (const x of item.x) if (Number.isFinite(x)) { xmin = Math.min(xmin, x); xmax = Math.max(xmax, x); }
      for (const y of item.y) if (Number.isFinite(y)) { ymin = Math.min(ymin, y); ymax = Math.max(ymax, y); }
    }
    if (!Number.isFinite(xmin) || !Number.isFinite(ymin)) return;
    if (xmax === xmin) xmax = xmin + 1;
    if (ymax === ymin) { ymax = ymin + 1; ymin -= 1; }
    const pad = (ymax - ymin) * 0.08;
    ymin -= pad; ymax += pad;
    const X = x => left + (x - xmin) / (xmax - xmin) * (width - left - right);
    const Y = y => height - bottom - (y - ymin) / (ymax - ymin) * (height - top - bottom);
    ctx.strokeStyle = '#1d3431';
    ctx.lineWidth = 1;
    ctx.font = '11px ui-monospace, monospace';
    ctx.fillStyle = '#82a39c';
    for (let i = 0; i <= 4; i++) {
      const y = ymin + (ymax - ymin) * i / 4;
      const py = Y(y);
      ctx.beginPath(); ctx.moveTo(left, py); ctx.lineTo(width - right, py); ctx.stroke();
      ctx.textAlign = 'right'; ctx.fillText(y.toFixed(2), left - 7, py + 4);
    }
    for (let i = 0; i <= 5; i++) {
      const x = xmin + (xmax - xmin) * i / 5;
      const px = X(x);
      ctx.beginPath(); ctx.moveTo(px, top); ctx.lineTo(px, height - bottom); ctx.stroke();
      ctx.textAlign = 'center'; ctx.fillText(x.toFixed(1), px, height - 26);
    }
    ctx.textAlign = 'center';
    ctx.fillStyle = '#a9c4be';
    ctx.fillText(config.xLabel || '', (left + width - right) / 2, height - 6);
    ctx.save();
    ctx.translate(11, (top + height - bottom) / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.fillText(config.yLabel || '', 0, 0);
    ctx.restore();
    for (const item of series) {
      if (item.line !== false) {
        ctx.strokeStyle = item.color || '#72d6bd';
        ctx.lineWidth = item.width || 1.7;
        ctx.beginPath();
        let open = false;
        for (let i = 0; i < Math.min(item.x.length, item.y.length); i++) {
          const x = item.x[i], y = item.y[i];
          if (!Number.isFinite(x) || !Number.isFinite(y)) { open = false; continue; }
          if (open) ctx.lineTo(X(x), Y(y)); else { ctx.moveTo(X(x), Y(y)); open = true; }
        }
        ctx.stroke();
      }
      if (item.points) {
        ctx.fillStyle = item.color || '#72d6bd';
        for (let i = 0; i < Math.min(item.x.length, item.y.length); i++) {
          const x = item.x[i], y = item.y[i];
          if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
          ctx.beginPath();
          ctx.arc(X(x), Y(y), item.pointRadius || 3.5, 0, Math.PI * 2);
          ctx.fill();
        }
      }
    }
  }

  function fillSelect(select, items, label, value = 'id') {
    if (!select) return;
    const previous = select.value;
    select.replaceChildren();
    for (const item of items || []) {
      const option = document.createElement('option');
      option.value = item[value];
      option.textContent = typeof label === 'function' ? label(item) : (item[label] ?? item[value]);
      select.appendChild(option);
    }
    if (!select.options.length) select.add(new Option('暂无记录', ''));
    if (items?.some(item => String(item[value]) === previous)) select.value = previous;
  }

  async function submitAction(op, body = {}, message = '已提交，请等待设备反馈') {
    try {
      await command(op, body);
      error('');
      toast(message);
      await refresh();
      return true;
    } catch (exc) {
      error(exc.message);
      return false;
    }
  }

  function driveRecoveryError(motor) {
    const reason = motor.last_error || '';
    return motor.estop_latched && reason.includes('状态(8)')
      ? `${reason}；当前板端不含状态 8 的受控恢复修复，需更新板端。` : reason;
  }

  function bindPositionAndBaseline() {
    let latest = null, busy = false, pausedJob = null;
    const run = async (op, args, confirmation) => {
      if (busy) return;
      busy = true;
      if (latest) render(latest);
      try {
        if (await submitAction(op, args) && confirmation) {
          for (const check of [confirmation].flat()) check.checked = false;
        }
      } finally {
        busy = false;
        if (latest) render(latest);
      }
    };
    const resumeConfirm = $('position-resume-confirm');
    const blankConfirm = $('position-blank-confirm');
    const water = $('auto-baseline-water'), path = $('auto-baseline-path');
    $('position-pause').onclick = () => run('position_pause');
    $('position-resume').onclick = () => run('position_resume', {confirmed: resumeConfirm.checked}, resumeConfirm);
    $('position-cancel').onclick = () => run('position_cancel');
    $('position-baseline-capture').onclick = () => run('baseline_capture', {
      name: $('position-baseline-name').value.trim(), confirmed: blankConfirm.checked,
    }, blankConfirm);
    $('auto-baseline-start').onclick = () => run('auto_baseline_start', {
      water_confirmed: water.checked, path_confirmed: path.checked,
    }, [water, path]);
    $('auto-baseline-cancel').onclick = () => run('auto_baseline_cancel');
    resumeConfirm.onchange = blankConfirm.onchange = water.onchange = path.onchange =
      $('position-baseline-name').oninput = () => latest && render(latest);
    function render(s) {
      latest = s;
      const plan = s.position_motion, capture = s.baseline_capture, motor = s.motor;
      const automated = s.auto_baseline?.active;
      const paused = plan?.state === 'paused';
      const nextPausedJob = paused ? plan.job_id : null;
      if (pausedJob !== nextPausedJob) {
        pausedJob = nextPausedJob;
        resumeConfirm.checked = false;
      }
      $('position-resume-label').textContent = paused && plan.kind !== 'long'
        ? '已核对路径，且注射器已卸压/解除' : '已核对路径，可继续原目标';
      const supported = Object.hasOwn(s, 'position_motion');
      const baselinePending = capture?.state === 'collecting';
      const idle = motor.connected && motor.configured && !motor.busy && !motor.estop_latched && !s.run?.active;
      $('position-pause').disabled = busy || automated || plan?.state !== 'moving' || plan?.kind === 'preload'
        || !motor.capabilities?.includes('stop_preserve');
      resumeConfirm.disabled = !paused || busy;
      $('position-resume').disabled = busy || !idle || !paused || baselinePending || !resumeConfirm.checked;
      $('position-cancel').disabled = busy || !paused;
      $('position-plan-message').textContent = !supported ? '新版定位功能需重启 8770 服务后启用。'
        : plan?.message || '暂停/继续适用于定位，不会重启注射。';
      $('position-baseline-capture').disabled = !supported || busy || automated || !idle || baselinePending || !s.long_axis?.anchored
        || !s.spectrometer.connected || !blankConfirm.checked || !$('position-baseline-name').value.trim();
      const progress = s.spectrometer.halogen_capture;
      const savingBaseline = progress?.capture_id === capture?.id && progress?.status === 'saving';
      $('position-baseline-message').textContent = !supported ? '位置基线测量需重启 8770 服务后启用。' : baselinePending
        ? `${savingBaseline ? '正在保存' : '正在采集'} ${fmt(capture.position_mm)} mm 处的空白 I₀${progress?.capture_id === capture.id && progress.total ? ` · ${progress.count} / ${progress.total} 帧` : ''}`
        : capture?.message || '仅在当前光路无样品、已应用匹配暗场时采集；新文件不会覆盖旧记录。';
      const batch = s.auto_baseline;
      const batchSupported = Object.hasOwn(s, 'auto_baseline');
      if (automated || !motor.connected || !s.long_axis?.anchored || !s.spectrometer.connected) {
        water.checked = path.checked = false;
      }
      water.disabled = path.disabled = busy || !!automated;
      $('auto-baseline-start').disabled = !batchSupported || busy || automated || !idle || baselinePending
        || plan?.state === 'paused' || !s.long_axis?.anchored || !s.spectrometer.connected
        || s.spectrometer.dark?.status !== 'ready' || !water.checked || !path.checked;
      $('auto-baseline-cancel').disabled = busy || !automated;
      const returning = ['returning', 'return_settling'].includes(batch?.state);
      $('auto-baseline-message').textContent = !batchSupported ? '三点自动标定需重启 8770 服务后启用。'
        : automated && !returning ? `${batch.index + 1} / 3 · ${batch.message}`
        : batch?.message || '准备好匹配暗场，再确认清水已置换样品。';
      $('auto-baseline-files').replaceChildren(...(batch?.points || []).map(point => {
        const line = document.createElement('li');
        line.textContent = `${point.position_mm} mm（实测 ${fmt(point.actual_mm, 3)} mm） · ${point.name}.json${batch.state === 'done' ? ' · 已绑定' : ''}`;
        return line;
      }));
    }
    return render;
  }

  window.Platform = {
    $, token, request, command, error, toast, refresh, poll, state,
    fmt, pct, num, escape, time, badge, setBadge, setStat, axisById, longAxis,
    drawChart, fillSelect, submitAction, driveRecoveryError, bindPositionAndBaseline,
  };
})();
