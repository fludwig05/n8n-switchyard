(() => {
  const widgetId = 'guardrails-demo-widget';
  const workflowPage = () => /\/workflow\/(?:new|[^/?#]+)(?:\/|$)/.test(location.pathname);

  function update() {
    const existing = document.getElementById(widgetId);
    if (!workflowPage()) {
      existing?.remove();
      return;
    }
    if (existing || !document.getElementById('app')) return;

    const widget = document.createElement('div');
    widget.id = widgetId;
    Object.assign(widget.style, {
      position: 'fixed', right: '18px', bottom: '70px', zIndex: '10001',
      display: 'flex', flexDirection: 'column', alignItems: 'flex-end',
      color: '#272334', font: '13px system-ui, sans-serif',
    });
    const launcher = document.createElement('button');
    launcher.type = 'button';
    launcher.setAttribute('aria-label', 'Toggle NeMo Guardrails controls');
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
      maxHeight: 'min(520px, calc(100vh - 140px))', overflowY: 'auto',
      boxSizing: 'border-box', marginBottom: '10px', padding: '16px',
      border: '1px solid #e3e1e8', borderRadius: '12px', background: '#fff',
      boxShadow: '0 10px 38px rgba(25, 20, 40, .20)',
    });
    const title = document.createElement('strong');
    title.textContent = 'NeMo Guardrails';
    Object.assign(title.style, { display: 'block', fontSize: '15px', marginBottom: '2px' });
    const subtitle = document.createElement('div');
    subtitle.textContent = 'Guardrailed model server';
    Object.assign(subtitle.style, { fontSize: '12px', color: '#777382', marginBottom: '14px' });
    const label = document.createElement('label');
    label.textContent = 'Configuration folder';
    Object.assign(label.style, { display: 'block', fontSize: '12px', fontWeight: '600', marginBottom: '6px' });
    const selector = document.createElement('select');
    selector.id = 'guardrails-config-select';
    label.htmlFor = selector.id;
    selector.innerHTML = '<option value="">Loading configs…</option>';
    Object.assign(selector.style, {
      width: '100%', boxSizing: 'border-box', padding: '9px 10px',
      border: '1px solid #e3e1e8', borderRadius: '8px',
      background: '#fff', color: '#272334', font: '13px system-ui, sans-serif',
    });
    const flowLabel = document.createElement('label');
    flowLabel.textContent = 'Colang flow file';
    Object.assign(flowLabel.style, { display: 'block', fontSize: '12px', fontWeight: '600', margin: '12px 0 6px' });
    const flowSelector = document.createElement('select');
    flowSelector.id = 'guardrails-flow-select';
    flowLabel.htmlFor = flowSelector.id;
    flowSelector.innerHTML = '<option value="">Choose a configuration first…</option>';
    flowSelector.disabled = true;
    Object.assign(flowSelector.style, {
      width: '100%', boxSizing: 'border-box', padding: '9px 10px',
      border: '1px solid #e3e1e8', borderRadius: '8px',
      background: '#fff', color: '#272334', font: '13px system-ui, sans-serif',
    });
    const message = document.createElement('span');
    message.setAttribute('role', 'status');
    Object.assign(message.style, {
      display: 'block', minHeight: '18px', marginBottom: '14px', padding: '10px',
      borderRadius: '8px', background: '#f8f7fa', fontSize: '12px', overflowWrap: 'anywhere',
    });
    function setMessage(value, state = 'idle') {
      message.textContent = value;
      launcher.textContent = state === 'running'
        ? `●  Guardrails · running  ${panel.hidden ? '⌃' : '⌄'}`
        : `●  Guardrails  ${panel.hidden ? '⌃' : '⌄'}`;
      launcher.style.color = state === 'running' ? '#198966' : state === 'error' ? '#bf4b4b' : '#585464';
    }
    const startButton = document.createElement('button');
    startButton.type = 'button';
    startButton.textContent = 'Start Guardrails';
    startButton.disabled = true;
    Object.assign(startButton.style, {
      border: '0', borderRadius: '8px', padding: '9px 12px',
      background: '#ff6d5a', color: '#fff', cursor: 'pointer',
      font: '600 12px system-ui, sans-serif', flex: '1',
    });
    const stopButton = document.createElement('button');
    stopButton.type = 'button';
    stopButton.textContent = 'Stop';
    stopButton.disabled = true;
    Object.assign(stopButton.style, {
      border: '1px solid #e3e1e8', borderRadius: '8px', padding: '9px 12px',
      background: '#fff', color: '#272334', cursor: 'pointer',
      font: '600 12px system-ui, sans-serif',
    });

    async function call(action, payload) {
      const response = await fetch(`/guardrails-api/${action}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const result = await response.json();
      if (!response.ok) throw new Error([result.error, result.details?.trim()].filter(Boolean).join(': '));
      return result;
    }
    startButton.addEventListener('click', async () => {
      startButton.disabled = true;
      stopButton.disabled = true;
      setMessage('Starting Guardrails…');
      try {
        const result = await call('start', { config: selector.value, flow: flowSelector.value || null });
        activeConfig = result.config;
        activeFlow = result.flow;
        stopButton.disabled = !result.running;
        setMessage(result.running ? `Running: ${result.config}${result.flow ? ` / ${result.flow}` : ''}` : 'Server not healthy', result.running ? 'running' : 'error');
      } catch (error) {
        setMessage(error.message, 'error');
      } finally {
        startButton.disabled = !selector.value || flowSelector.disabled;
      }
    });
    stopButton.addEventListener('click', async () => {
      stopButton.disabled = true;
      setMessage('Stopping Guardrails…');
      try {
        await call('stop', {});
        setMessage('Guardrails stopped');
      } catch (error) {
        setMessage(error.message, 'error');
        stopButton.disabled = false;
      }
    });
    const actions = document.createElement('div');
    Object.assign(actions.style, { display: 'flex', gap: '8px', marginTop: '12px' });
    actions.append(startButton, stopButton);
    panel.append(title, subtitle, message, label, selector, flowLabel, flowSelector, actions);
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

    let activeConfig;
    let activeFlow;
    async function refreshFlows() {
      const config = selector.value;
      startButton.disabled = true;
      flowSelector.disabled = true;
      flowSelector.replaceChildren();
      if (!config) return;
      try {
        const response = await fetch(`/guardrails-api/flows?config=${encodeURIComponent(config)}`);
        if (!response.ok) throw new Error('Could not list flow files');
        const { flows } = await response.json();
        if (selector.value !== config) return;
        if (!flows.length) {
          const option = document.createElement('option');
          option.value = '';
          option.textContent = 'No .co files (use config as is)';
          flowSelector.append(option);
        } else {
          for (const name of flows) {
            const option = document.createElement('option');
            option.value = option.textContent = name;
            flowSelector.append(option);
          }
          if (activeConfig === config && activeFlow && flows.includes(activeFlow)) {
            flowSelector.value = activeFlow;
          }
        }
        flowSelector.disabled = false;
        startButton.disabled = false;
      } catch (error) {
        setMessage(error.message, 'error');
      }
    }
    selector.addEventListener('change', refreshFlows);
    fetch('/guardrails-api/status').then((response) => {
      if (!response.ok) throw new Error('Manager unavailable');
      return response.json();
    }).then((state) => {
      activeConfig = state.config;
      activeFlow = state.flow;
      setMessage(state.running ? `Running: ${state.config}${state.flow ? ` / ${state.flow}` : ''}` : 'Guardrails stopped', state.running ? 'running' : 'idle');
      stopButton.disabled = !state.running;
      if (activeConfig && [...selector.options].some((option) => option.value === activeConfig)) {
        selector.value = activeConfig;
        refreshFlows();
      }
    }).catch(() => setMessage('Manager unavailable', 'error'));
    fetch('/guardrails-api/configs').then((response) => {
      if (!response.ok) throw new Error('Manager unavailable');
      return response.json();
    }).then(({ configs }) => {
      selector.replaceChildren();
      for (const name of configs) {
        const option = document.createElement('option');
        option.value = option.textContent = name;
        selector.append(option);
      }
      if (activeConfig && configs.includes(activeConfig)) selector.value = activeConfig;
      refreshFlows();
      if (!configs.length) setMessage('Add a folder with config.yml in guardrails-configs/', 'error');
    }).catch((error) => setMessage(error.message, 'error'));
  }

  function init() {
    const observer = new MutationObserver(update);
    observer.observe(document.body, { childList: true, subtree: true });
    window.addEventListener('popstate', update);
    update();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else init();
})();
