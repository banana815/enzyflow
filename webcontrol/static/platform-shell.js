(() => {
  const buttons = [...document.querySelectorAll('.shell-nav-button')];
  const frames = [...document.querySelectorAll('.shell-frame')];
  const status = document.getElementById('frame-status');
  const analysis = document.getElementById('frame-analysis');
  let requestedRun = null;
  function show(view) {
    if (!frames.some(frame => frame.dataset.view === view)) view = 'setup';
    for (const button of buttons) {
      const active = button.dataset.view === view;
      button.classList.toggle('active', active);
      if (active) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    for (const frame of frames) frame.classList.toggle('active', frame.dataset.view === view);
    history.replaceState(null, '', '#' + view);
  }
  for (const button of buttons) button.addEventListener('click', () => show(button.dataset.view));
  function sendRun() {
    if (requestedRun) analysis.contentWindow.postMessage(
      {type: 'platform-load-run', runId: requestedRun}, location.origin);
  }
  analysis.addEventListener('load', sendRun);
  window.addEventListener('message', event => {
    if (event.origin !== location.origin || event.source !== status.contentWindow
        || event.data?.type !== 'platform-open-run' || typeof event.data.runId !== 'string'
        || !/^\d{8}-\d{6}-[0-9a-f]{8}$/.test(event.data.runId)) return;
    requestedRun = event.data.runId;
    show('analysis');
    sendRun();
  });
  window.addEventListener('hashchange', () => show(location.hash.slice(1)));
  show(location.hash.slice(1));
})();
