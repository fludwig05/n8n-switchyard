(() => {
  const buttonId = 'switchyard-demo-button';
  const widgetId = 'switchyard-demo-widget';
  const workflowPage = () => /\/workflow\/(?:new|[^/?#]+)(?:\/|$)/.test(location.pathname);

  function updateButton() {
    const existing = document.getElementById(widgetId);
    if (!workflowPage()) {
      existing?.remove();
      return;
    }
    if (existing || !document.getElementById('app')) return;

    const widget = document.createElement('div');
    widget.id = widgetId;
    Object.assign(widget.style, {
      position: 'fixed', right: '18px', bottom: '18px', zIndex: '10000',
      display: 'flex', flexDirection: 'column', alignItems: 'flex-end',
      color: '#272334', font: '13px system-ui, sans-serif',
    });
    const launcher = document.createElement('button');
    launcher.type = 'button';
    launcher.textContent = '●  Switchyard  ⌃';
    launcher.setAttribute('aria-label', 'Toggle Switchyard controls');
    launcher.setAttribute('aria-expanded', 'false');
    Object.assign(launcher.style, {
      background: '#fff', color: '#585464', border: '1px solid #e3e1e8',
      borderRadius: '20px', padding: '10px 14px', cursor: 'pointer',
      boxShadow: '0 4px 16px rgba(25, 20, 40, .17)',
      font: '600 12px system-ui, sans-serif',
    });
    const panel = document.createElement('div');
    panel.hidden = true;
    Object.assign(panel.style, {
      width: 'min(334px, calc(100vw - 36px))',
      maxHeight: 'min(520px, calc(100vh - 82px))', overflowY: 'auto',
      boxSizing: 'border-box', marginBottom: '10px', padding: '16px',
      border: '1px solid #e3e1e8', borderRadius: '12px', background: '#fff',
      boxShadow: '0 10px 38px rgba(25, 20, 40, .20)',
    });
    const title = document.createElement('strong');
    title.textContent = 'Switchyard';
    Object.assign(title.style, { display: 'block', fontSize: '15px', marginBottom: '2px' });
    const subtitle = document.createElement('div');
    subtitle.textContent = 'Model routing';
    Object.assign(subtitle.style, { fontSize: '12px', color: '#777382', marginBottom: '14px' });
    const configLabel = document.createElement('label');
    configLabel.textContent = 'Configuration';
    Object.assign(configLabel.style, { display: 'block', fontSize: '12px', fontWeight: '600', marginBottom: '6px' });
    const selector = document.createElement('select');
    selector.setAttribute('aria-label', 'Switchyard configuration');
    selector.innerHTML = '<option value="">Loading configs…</option>';
    selector.id = 'switchyard-config-select';
    configLabel.htmlFor = selector.id;
    Object.assign(selector.style, {
      width: '100%', boxSizing: 'border-box', padding: '9px 10px',
      border: '1px solid #e3e1e8', borderRadius: '8px',
      background: '#fff', color: '#272334', font: '13px system-ui, sans-serif',
    });
    // Pick a .toml from any folder on this computer. The browser reads the file
    // and the manager loads its text, so no folder has to be mounted in Docker.
    const UPLOAD_VALUE = '__upload__';
    let upload = null;
    const fileInput = document.createElement('input');
    fileInput.type = 'file';
    fileInput.hidden = true;
    const browseButton = document.createElement('button');
    browseButton.type = 'button';
    browseButton.textContent = 'Choose file from this computer…';
    Object.assign(browseButton.style, {
      width: '100%', boxSizing: 'border-box', marginTop: '8px', padding: '8px 10px',
      border: '1px dashed #c9c6d1', borderRadius: '8px', background: '#fff',
      color: '#272334', cursor: 'pointer', font: '600 12px system-ui, sans-serif',
    });
    browseButton.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', async () => {
      const file = fileInput.files && fileInput.files[0];
      fileInput.value = '';
      if (!file) return;
      if (!/\.toml$/i.test(file.name)) { setMessage('Choose a .toml file', 'error'); return; }
      if (file.size > 200000) { setMessage('That file is too large for a Switchyard configuration', 'error'); return; }
      try {
        upload = { name: file.name, content: await file.text() };
      } catch (error) {
        setMessage('Could not read that file', 'error');
        return;
      }
      selector.querySelector(`option[value="${UPLOAD_VALUE}"]`)?.remove();
      const option = document.createElement('option');
      option.value = UPLOAD_VALUE;
      option.textContent = `${file.name} (from this computer)`;
      selector.prepend(option);
      selector.value = UPLOAD_VALUE;
      button.disabled = false;
      setMessage(`Loaded ${file.name}. Click Start Switchyard to run it.`);
    });
    const message = document.createElement('span');
    message.setAttribute('role', 'status');
    let activeConfig = null;
    Object.assign(message.style, {
      display: 'block', minHeight: '18px', marginBottom: '14px', padding: '10px',
      borderRadius: '8px', background: '#f8f7fa', fontSize: '12px',
      overflowWrap: 'anywhere',
    });
    function setMessage(value, state = 'idle') {
      message.textContent = value;
      launcher.textContent = state === 'running' ? '●  Switchyard · running  ' + (panel.hidden ? '⌃' : '⌄')
        : '●  Switchyard  ' + (panel.hidden ? '⌃' : '⌄');
      launcher.style.color = state === 'running' ? '#198966' : state === 'error' ? '#bf4b4b' : '#585464';
    }
    const button = document.createElement('button');
    button.id = buttonId;
    button.type = 'button';
    button.textContent = 'Start Switchyard';
    button.disabled = true;
    Object.assign(button.style, {
      border: '0',
      borderRadius: '8px',
      padding: '9px 12px',
      background: '#ff6d5a',
      color: '#fff',
      font: '600 12px system-ui, sans-serif',
      cursor: 'pointer',
      flex: '1',
    });
    button.addEventListener('click', async () => {
      button.disabled = true;
      setMessage('Starting…');
      try {
        const response = await fetch('/switchyard-api/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(selector.value === UPLOAD_VALUE && upload
            ? { filename: upload.name, content: upload.content }
            : { config: selector.value }),
        });
        const result = await response.json();
        if (!response.ok) {
          throw new Error([result.error || 'Start failed', result.details?.trim()].filter(Boolean).join(': '));
        }
        activeConfig = result.running ? result.config : null;
        stopButton.disabled = !result.running;
        setMessage(result.running ? `Running: ${result.config}` : 'Not healthy', result.running ? 'running' : 'error');
      } catch (error) {
        setMessage(error.message, 'error');
      } finally {
        button.disabled = false;
      }
    });
    const stopButton = document.createElement('button');
    stopButton.type = 'button';
    stopButton.textContent = 'Stop';
    Object.assign(stopButton.style, {
      border: '1px solid #e3e1e8', borderRadius: '8px', padding: '9px 12px',
      background: '#fff', color: '#272334', cursor: 'pointer', font: '600 12px system-ui, sans-serif',
    });
    stopButton.addEventListener('click', async () => {
      stopButton.disabled = true;
      setMessage('Stopping…');
      try {
        const response = await fetch('/switchyard-api/stop', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Stop failed');
        activeConfig = null;
        stopButton.disabled = true;
        setMessage('Switchyard stopped');
      } catch (error) {
        setMessage(error.message, 'error');
      } finally {
        stopButton.disabled = false;
      }
    });

    // The decisions viewer is its own page, served by the manager, so it can be filtered and kept on a second screen.
    const monitorButton = document.createElement('button');
    monitorButton.type = 'button';
    monitorButton.textContent = 'Open decisions viewer  ↗';
    Object.assign(monitorButton.style, {
      width: '100%', marginTop: '16px', padding: '12px 0 0', textAlign: 'left',
      border: '0', borderTop: '1px solid #e3e1e8', background: 'transparent',
      color: '#272334', cursor: 'pointer', font: '600 12px system-ui, sans-serif',
    });
    monitorButton.addEventListener('click', () => {
      window.open('/switchyard-api/viewer', 'switchyard-decisions', 'popup,width=1360,height=860');
    });
    const actions = document.createElement('div');
    Object.assign(actions.style, { display: 'flex', gap: '8px', marginTop: '12px' });
    actions.append(button, stopButton);

    // Experiments keep recorded decisions apart: the active one records new requests, and the viewer shows any of them.
    const experimentLabel = document.createElement('label');
    experimentLabel.textContent = 'Experiment';
    Object.assign(experimentLabel.style, {
      display: 'block', margin: '16px 0 6px', paddingTop: '12px', borderTop: '1px solid #e3e1e8',
      fontSize: '12px', fontWeight: '600',
    });
    const experimentSelect = document.createElement('select');
    experimentSelect.id = 'switchyard-experiment-select';
    experimentSelect.setAttribute('aria-label', 'Experiment that records new requests');
    experimentLabel.htmlFor = experimentSelect.id;
    Object.assign(experimentSelect.style, {
      flex: '1', minWidth: '0', boxSizing: 'border-box', padding: '9px 10px',
      border: '1px solid #e3e1e8', borderRadius: '8px', background: '#fff', color: '#272334', font: '13px system-ui, sans-serif',
    });
    const newExperimentButton = document.createElement('button');
    newExperimentButton.type = 'button';
    newExperimentButton.textContent = 'New…';
    Object.assign(newExperimentButton.style, {
      border: '1px solid #e3e1e8', borderRadius: '8px', padding: '9px 12px', background: '#fff',
      color: '#272334', cursor: 'pointer', font: '600 12px system-ui, sans-serif',
    });
    const experimentRow = document.createElement('div');
    Object.assign(experimentRow.style, { display: 'flex', gap: '8px' });
    experimentRow.append(experimentSelect, newExperimentButton);
    const experimentNote = document.createElement('div');
    experimentNote.setAttribute('role', 'status');
    Object.assign(experimentNote.style, { minHeight: '16px', marginTop: '6px', fontSize: '12px', color: '#777382', overflowWrap: 'anywhere' });
    async function experimentCall(path, body) {
      const response = await fetch('/switchyard-api/experiments' + path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.details || result.error || 'Request failed');
      return result;
    }
    function showExperiments(list) {
      experimentSelect.replaceChildren(...list.experiments.map((item) => {
        const option = document.createElement('option');
        option.value = item.id;
        option.textContent = `${item.name} (${item.count})`;
        return option;
      }));
      experimentSelect.value = list.active;
    }
    function loadExperiments() {
      return fetch('/switchyard-api/experiments').then((response) => {
        if (!response.ok) throw new Error('Experiments unavailable');
        return response.json();
      }).then(showExperiments);
    }
    experimentSelect.addEventListener('change', async () => {
      try {
        showExperiments(await experimentCall('/activate', { id: experimentSelect.value }));
        experimentNote.textContent = 'New requests are recorded in "' + experimentSelect.selectedOptions[0].textContent.replace(/ \(\d+\)$/, '') + '".';
      } catch (error) {
        experimentNote.textContent = error.message;
        loadExperiments().catch(() => {});
      }
    });
    newExperimentButton.addEventListener('click', async () => {
      const name = window.prompt('Name of the new experiment.\n\nNew requests are recorded in it until you switch to another one.');
      if (name === null) return;
      try {
        const result = await experimentCall('', { name });
        showExperiments(result);
        experimentNote.textContent = `Experiment "${name.trim()}" started. New requests are recorded in it.`;
      } catch (error) {
        experimentNote.textContent = error.message;
      }
    });
    panel.append(title, subtitle, message, configLabel, selector, browseButton, fileInput, actions,
      experimentLabel, experimentRow, experimentNote, monitorButton);
    widget.append(panel, launcher);
    launcher.addEventListener('click', () => {
      panel.hidden = !panel.hidden;
      launcher.setAttribute('aria-expanded', String(!panel.hidden));
      launcher.textContent = launcher.textContent.replace(/[⌃⌄]$/, panel.hidden ? '⌃' : '⌄');
    });
    widget.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !panel.hidden) {
        panel.hidden = true;
        launcher.setAttribute('aria-expanded', 'false');
        launcher.focus();
      }
    });
    document.body.append(widget);

    fetch('/switchyard-api/status').then((response) => response.json())
      .then((state) => {
        activeConfig = state.config || null;
        if (activeConfig && [...selector.options].some((option) => option.value === activeConfig)) {
          selector.value = activeConfig;
        }
        setMessage(state.running ? `Running: ${state.config}` : 'Switchyard stopped', state.running ? 'running' : 'idle');
        stopButton.disabled = !state.running;
      }).catch(() => { setMessage('Manager unavailable', 'error'); });

    loadExperiments().catch(() => { experimentLabel.hidden = experimentRow.hidden = experimentNote.hidden = true; });
    launcher.addEventListener('click', () => { if (!panel.hidden) loadExperiments().catch(() => {}); });

    fetch('/switchyard-api/configs')
      .then((response) => { if (!response.ok) throw new Error('Manager unavailable'); return response.json(); })
      .then(({ configs }) => {
        const uploaded = selector.querySelector(`option[value="${UPLOAD_VALUE}"]`);
        selector.replaceChildren();
        if (uploaded) selector.append(uploaded);
        for (const name of configs) {
          const option = document.createElement('option');
          option.value = option.textContent = name;
          selector.append(option);
        }
        if (activeConfig && configs.includes(activeConfig)) selector.value = activeConfig;
        button.disabled = configs.length === 0 && !upload;
        if (!configs.length && !upload) setMessage('Choose a .toml file from this computer to start', 'idle');
      })
      .catch((error) => { setMessage(error.message, 'error'); });
  }

  function start() {
    // The frontend hook script loads in <head>, before document.body exists.
    // n8n navigates within a single page, so watch view changes as well.
    const observer = new MutationObserver(updateButton);
    observer.observe(document.body, { childList: true, subtree: true });
    window.addEventListener('popstate', updateButton);
    updateButton();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();
