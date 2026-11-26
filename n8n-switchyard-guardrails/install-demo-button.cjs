const fs = require('node:fs');
const path = require('node:path');

// Resolve the UI in the installed n8n package, rather than guessing a pnpm path.
const n8nRoot = '/usr/local/lib/node_modules/n8n';
const editorRoot = path.dirname(require.resolve('n8n-editor-ui', { paths: [n8nRoot] }));
const dist = path.join(editorRoot, 'dist');
if (!fs.existsSync(path.join(dist, 'index.html'))) {
  throw new Error(`Could not find editor HTML in ${dist}`);
}

const scriptPath = path.join(dist, 'static', 'demo-switchyard-button.js');
fs.mkdirSync(path.dirname(scriptPath), { recursive: true });
fs.copyFileSync('/tmp/demo-switchyard-button.js', scriptPath);
console.log(`Installed demo script at ${scriptPath}`);
const guardrailsPath = path.join(dist, 'static', 'demo-guardrails-button.js');
fs.copyFileSync('/tmp/demo-guardrails-button.js', guardrailsPath);
console.log(`Installed Guardrails script at ${guardrailsPath}`);
