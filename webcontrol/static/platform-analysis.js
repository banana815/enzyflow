(() => {
  'use strict';
  const P = Platform, $ = P.$;
  let state = null, files = [], calibrationRows = [], fitted = null, lastResult = null, loadingRun = null;

  const BTB_ROWS = [
    {ph: 5.85, a450: 0.333377, a607: 0.017112},
    {ph: 6.07, a450: 0.260396, a607: 0.020598},
    {ph: 6.28, a450: 0.333151, a607: 0.038992},
    {ph: 6.47, a450: 0.274644, a607: 0.053147},
    {ph: 6.83, a450: 0.248632, a607: 0.098383},
    {ph: 7.40, a450: 0.196179, a607: 0.325693},
  ];

  function message(text = '', bad = false) {
    const node = $('analysis-message');
    node.textContent = text;
    node.hidden = !text;
    node.style.background = bad ? '#fff0e7' : '#edf7f1';
    node.style.borderColor = bad ? '#eccbb8' : '#c6e4d5';
    node.style.color = bad ? '#974f24' : '#276b56';
  }

  function setRows(rows) {
    calibrationRows = rows.map(row => ({ph: String(row.ph ?? ''), a450: String(row.a450 ?? ''), a607: String(row.a607 ?? '')}));
    fitted = null;
    renderRows();
    $('cal-status').textContent = '未拟合';
    $('cal-status').className = 'badge';
    $('cal-save').disabled = true;
  }

  function renderRows() {
    const parent = $('cal-rows');
    parent.replaceChildren();
    calibrationRows.forEach((row, index) => {
      const tr = document.createElement('tr');
      const ratio = Number(row.a607) / Number(row.a450);
      tr.innerHTML = `<td>${index + 1}</td>
        <td><input data-index="${index}" data-key="ph" type="number" step="0.01" min="0" max="14" value="${P.escape(row.ph)}"></td>
        <td><input data-index="${index}" data-key="a450" type="number" step="0.000001" value="${P.escape(row.a450)}"></td>
        <td><input data-index="${index}" data-key="a607" type="number" step="0.000001" value="${P.escape(row.a607)}"></td>
        <td>${Number.isFinite(ratio) && ratio > 0 ? ratio.toFixed(5) : '—'}</td>
        <td><button class="button small" data-remove="${index}">移除</button></td>`;
      parent.appendChild(tr);
    });
    parent.querySelectorAll('input').forEach(input => {
      input.addEventListener('input', () => {
        calibrationRows[Number(input.dataset.index)][input.dataset.key] = input.value;
        fitted = null;
        $('cal-status').textContent = '未拟合';
        $('cal-status').className = 'badge';
        $('cal-save').disabled = true;
      });
    });
    parent.querySelectorAll('[data-remove]').forEach(button => {
      button.onclick = () => {
        calibrationRows.splice(Number(button.dataset.remove), 1);
        fitted = null;
        renderRows();
      };
    });
  }

  function calibrationPayload() {
    return calibrationRows.map(row => ({
      ph: Number(row.ph), a450: Number(row.a450), a607: Number(row.a607),
    })).filter(row => Number.isFinite(row.ph) && Number.isFinite(row.a450) && Number.isFinite(row.a607));
  }

  async function fitCalibration(save = false) {
    const rows = calibrationPayload();
    if (rows.length < 2) return message('至少需要两组有效标定数据。', true);
    try {
      const result = await P.command('calibration_fit', {rows, method: $('cal-method').value, save});
      fitted = result.fit;
      $('cal-status').textContent = `${fitted.method} 已拟合`;
      $('cal-status').className = 'badge ok';
      $('cal-n').textContent = fitted.n;
      $('cal-r2').textContent = P.fmt(fitted.r2, 4);
      $('cal-loocv').textContent = P.fmt(fitted.loocv_mae_ph, 4);
      $('cal-equation').textContent = fitted.equation;
      $('cal-note').textContent = `pH 范围 ${P.fmt(fitted.ph_min, 2)}–${P.fmt(fitted.ph_max, 2)}；` +
        `RMSE(y) = ${P.fmt(fitted.rmse_y, 4)}；斜率 a = ${P.fmt(fitted.slope, 6)}，截距 b = ${P.fmt(fitted.intercept, 6)}。`;
      $('cal-save').disabled = false;
      drawCalibration();
      message(save ? '标定已保存，状态台将立即使用。' : '标定已建立但尚未保存；状态台仍使用已保存的标定。');
    } catch (exc) { message(exc.message, true); }
  }

  function drawCalibration() {
    const rows = calibrationPayload();
    if (!rows.length) return P.drawChart($('cal-chart'), {empty: '输入标定数据'});
    const points = rows.map(row => ({x: row.ph, y: Math.log10(row.a607 / row.a450)}));
    const series = [{x: points.map(p => p.x), y: points.map(p => p.y), color: '#72d6bd', line: false, points: true, pointRadius: 4}];
    if (fitted) {
      const low = fitted.ph_min - 0.1, high = fitted.ph_max + 0.1;
      const xs = Array.from({length: 80}, (_, index) => low + (high - low) * index / 79);
      series.push({x: xs, y: xs.map(ph => fitted.slope * ph + fitted.intercept), color: '#e8b86d', width: 2});
    }
    P.drawChart($('cal-chart'), {series, xLabel: '实测 pH', yLabel: 'log10(A607/A450)', left: 66});
  }

  async function loadFiles(preferred) {
    try {
      const data = await P.request('/api/platform-files');
      files = data.files || [];
      const select = $('analysis-file');
      const previous = typeof preferred === 'string' ? preferred : select.value;
      select.replaceChildren();
      for (const file of files) {
        const label = file.kind === 'run' ? `运行 · ${file.relative.split('/').at(-2)}` : `光谱 · ${file.name}`;
        const option = new Option(label, file.relative);
        option.dataset.kind = file.kind;
        select.appendChild(option);
      }
      if (!files.length) select.add(new Option('平台尚无采集文件', ''));
      if (files.some(file => file.relative === previous)) select.value = previous;
      $('analysis-file-count').textContent = files.length;
      $('analysis-file-detail').textContent = files.length ? `${files.length} 个文件 · ${files[0].relative}` : '尚未产生文件';
      $('analysis-download').disabled = !select.value;
      $('analysis-download').dataset.relative = select.value;
    } catch (exc) { message(exc.message, true); }
  }

  function renderPoints(points) {
    const parent = $('analysis-points');
    parent.replaceChildren();
    if (!points.length) {
      parent.innerHTML = '<tr><td colspan="8" class="empty">没有可显示的点。</td></tr>';
      $('analysis-export').disabled = true;
      return;
    }
    for (const point of points) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${P.escape(point.iso || point.t_wall || P.time(point.at || point.t_wall))}</td>
        <td>${P.fmt(point.speed_ml_min, 3)}</td><td>${P.fmt(point.volume_pushed_ml, 3)}</td>
        <td>${P.fmt(point.a450, 4)}</td><td>${P.fmt(point.a607, 4)}</td>
        <td>${P.fmt(point.ph, 3)}</td><td>${P.pct(point.alpha)}</td>
        <td>${point.source === 'auto' ? '自动' : P.escape(point.source || '文件')}</td>`;
      parent.appendChild(tr);
    }
    $('analysis-export').disabled = false;
  }

  async function processSelected() {
    const relative = $('analysis-file').value;
    if (!relative) return;
    try {
      const result = await P.command('process_file', {relative, column: $('analysis-column').value.trim()});
      lastResult = result;
      lastResult.relative = relative;
      if (result.kind === 'run') {
        renderPoints(result.points || []);
        message(`已载入运行 ${relative.split('/').at(-2)}：${(result.points || []).length} 个点。`);
        $('analysis-download').disabled = false;
        $('analysis-download').dataset.relative = relative;
      } else if (result.kind === 'calibration_rows') {
        setRows(result.rows);
        message(`已导入 ${result.rows.length} 行标定数据。`);
      } else if (result.kind === 'spectrum' || result.metrics) {
        const metrics = result.metrics || {};
        result.points = [{...metrics, source: '文件', iso: result.name || relative}];
        lastResult = result;
        renderPoints(result.points);
        message(metrics.valid ? `已处理光谱：A450=${P.fmt(metrics.a450, 4)}，A607=${P.fmt(metrics.a607, 4)}，pH=${P.fmt(metrics.ph, 3)}。`
          : (metrics.message || '光谱无法反演 pH。'));
      } else {
        message('文件已读取，但没有可显示的数据。');
      }
    } catch (exc) { message(exc.message, true); }
  }

  async function openRun(runId) {
    if (typeof runId !== 'string' || !/^\d{8}-\d{6}-[0-9a-f]{8}$/.test(runId) || loadingRun === runId) return;
    loadingRun = runId;
    const relative = `runs/${runId}/run.jsonl`;
    try {
      lastResult = null;
      renderPoints([]);
      message(`正在载入运行 ${runId}…`);
      await loadFiles(relative);
      if (!files.some(file => file.relative === relative)) return message('找不到本次注射的运行记录。', true);
      $('analysis-file').value = relative;
      $('analysis-file').dispatchEvent(new Event('change'));
      await processSelected();
      $('analysis-message').scrollIntoView({block: 'center'});
    } finally {
      if (loadingRun === runId) loadingRun = null;
    }
  }

  async function processPaste() {
    const text = $('analysis-paste').value;
    if (!text.trim()) return message('请先粘贴数据。', true);
    try {
      const result = await P.command('process_text', {text, column: $('paste-column').value.trim()});
      if (result.kind === 'calibration_rows') {
        setRows(result.rows);
        message(`已导入 ${result.rows.length} 行标定数据，可建立曲线。`);
        return;
      }
      const metrics = result.metrics || {};
      $('paste-a450').textContent = P.fmt(metrics.a450, 4);
      $('paste-a607').textContent = P.fmt(metrics.a607, 4);
      $('paste-result').textContent = metrics.ph != null ? `${P.fmt(metrics.ph, 3)} / ${P.pct(metrics.alpha)}` : '—';
      $('paste-note').textContent = metrics.valid
        ? `R = ${P.fmt(metrics.ratio, 5)}；窗口 ${metrics.short_n}/${metrics.long_n} 像素。`
        : (metrics.message || '无法反演 pH。');
    } catch (exc) { message(exc.message, true); }
  }

  async function loadCurve() {
    try {
      const result = await P.command('analysis_curve');
      const points = result.points || [];
      const usable = points.filter(point => point.alpha != null);
      P.drawChart($('analysis-curve'), {
        series: [{x: usable.map(point => point.ph), y: usable.map(point => point.alpha), color: '#72d6bd'}],
        xLabel: 'pH', yLabel: '转化率 α %', left: 62,
      });
      const parent = $('curve-rows');
      parent.replaceChildren();
      const step = Math.max(1, Math.round(usable.length / 40));
      for (let index = 0; index < usable.length; index += step) {
        const point = usable[index];
        const tr = document.createElement('tr');
        tr.innerHTML = `<td>${P.fmt(point.ph, 3)}</td><td>${P.pct(point.alpha)}</td><td>${P.fmt(point.residual, 3)}</td>`;
        parent.appendChild(tr);
      }
      $('curve-note').textContent = `模型曲线 ${usable.length} 点；初始 pH ${P.fmt(state?.settings?.reaction?.p0, 2)}，C₀ ${P.fmt(state?.settings?.reaction?.c0, 3)} mM。`;
    } catch (exc) { message(exc.message, true); }
  }

  function download(name, text, type = 'text/csv;charset=utf-8') {
    const blob = new Blob(['\ufeff' + text], {type});
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url; link.download = name; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function exportCalibration() {
    if (!fitted) return message('请先建立标定曲线。', true);
    const header = ['ph', 'a450', 'a607', 'ratio', 'log10_ratio', 'predicted_ph', 'residual_ph'];
    const lines = [header.join(',')].concat((fitted.points || []).map(point =>
      [point.ph, point.a450, point.a607, point.a607 / point.a450, point.y, point.predicted_ph, point.residual_ph].join(',')));
    download('btb-ph-calibration.csv', lines.join('\n'));
  }

  function exportPoints() {
    if (!lastResult) return;
    const points = lastResult.points || [];
    if (!points.length) return;
    const columns = ['time', 'speed_ml_min', 'volume_pushed_ml', 'a450', 'a607', 'ratio', 'ph', 'alpha', 'source',
      'elapsed_s', 'detection_volume_ul', 'residence_min', 'reaction_time_s', 'target_position_mm', 'sample_index',
      'frames_averaged', 'long_position_mm', 'capillary_length_mm', 'residual', 'background_id', 'expected_background_id', 'ph_valid', 'ph_error', 'spectrum_file', 'at'];
    const csvCell = value => {
      if (value == null) return '';
      if (typeof value === 'number') return String(value);
      const text = String(value);
      return `"${(/^[\s]*[=+\-@]/.test(text) ? "'" + text : text).replaceAll('"', '""')}"`;
    };
    const lines = [columns.join(',')].concat(points.map(point => columns.map(key =>
      csvCell(key === 'time' ? point.iso ?? point.t_wall ?? point.at : point[key])).join(',')));
    const runId = lastResult.relative?.match(/^runs\/([^/]+)\/run\.jsonl$/)?.[1];
    download(runId ? `platform-${runId}.csv` : 'platform-analysis.csv', lines.join('\n'));
  }

  function renderState(s) {
    state = s;
    $('demo-flag').hidden = !s.demo;
    $('platform-mode').textContent = s.demo ? '模拟模式 · 本机' : '独立平台 · 本机';
    const calibration = s.settings.ph_calibration;
    $('analysis-calibration').textContent = calibration.method === 'fixed' ? '固定斜率' : calibration.method === 'single' ? '单峰' : '自由斜率';
    $('analysis-calibration-detail').textContent = `a=${P.fmt(calibration.slope, 4)} · b=${P.fmt(calibration.intercept, 4)} · ${calibration.source || ''}`;
    $('analysis-volume').textContent = P.fmt(s.detection_volume_ul, 1);
    $('analysis-ph').textContent = s.metrics?.ph != null ? P.fmt(s.metrics.ph, 3) : '—';
    $('analysis-ready').textContent = s.spectrometer.connected ? '光谱仪在线' : '平台在线';
  }

  function bind() {
    $('cal-add').onclick = () => { calibrationRows.push({ph: '', a450: '', a607: ''}); fitted = null; renderRows(); };
    $('cal-history').onclick = () => { setRows(BTB_ROWS); fitCalibration(false); };
    $('cal-clear').onclick = () => setRows([]);
    $('cal-fit').onclick = () => fitCalibration(false);
    $('cal-save').onclick = () => fitCalibration(true);
    $('cal-export').onclick = exportCalibration;
    $('cal-file').onchange = async event => {
      const file = event.target.files[0];
      event.target.value = '';
      if (!file) return;
      try {
        const result = await P.command('process_text', {text: await file.text()});
        if (result.kind === 'calibration_rows') { setRows(result.rows); message(`已导入 ${result.rows.length} 行。`); }
        else message('文件不是 ph,a450,a607 标定格式。', true);
      } catch (exc) { message(exc.message, true); }
    };
    $('analysis-refresh').onclick = () => loadFiles();
    $('analysis-process').onclick = processSelected;
    $('analysis-file').onchange = () => {
      const selected = files.find(file => file.relative === $('analysis-file').value);
      $('analysis-file-detail').textContent = selected ? `${selected.relative} · ${selected.bytes} bytes` : '';
      $('analysis-download').disabled = !selected;
      if (selected) $('analysis-download').dataset.relative = selected.relative;
    };
    $('analysis-download').onclick = () => {
      const relative = $('analysis-download').dataset.relative;
      if (relative) window.open('/api/platform-file/' + encodeURIComponent(relative), '_blank');
    };
    $('analysis-export').onclick = exportPoints;
    $('analysis-paste-run').onclick = processPaste;
    $('analysis-paste-clear').onclick = () => { $('analysis-paste').value = ''; };
    $('curve-refresh').onclick = loadCurve;
  }

  document.addEventListener('platform-state', event => renderState(event.detail));
  window.addEventListener('message', event => {
    if (event.origin === location.origin && event.source === window.parent && event.data?.type === 'platform-load-run') {
      openRun(event.data.runId);
    }
  });
  bind();
  setRows(BTB_ROWS);
  fitCalibration(false);
  const runId = new URLSearchParams(location.search).get('run');
  if (runId) openRun(runId);
  else loadFiles();
  loadCurve();
  P.poll();
})();
