# n8n + Switchyard + NeMo Guardrails local test

The workflow editor also shows a **Guardrails** button above **Switchyard**. Its first picker reads subfolders of `guardrails-configs/`, each with a `config.yml` (or `config.yaml`); its second picker lists `.co` flow files from the selected folder. Start/stop controls supervise a separate NeMo Guardrails server in `guardrails-manager`, so stopping Guardrails does not stop Switchyard or n8n. The included `guardrails-configs/switchyard-demo/config.yml` sets `colang_version: '2.x'` (NVIDIA's configuration value for Colang 2.0) and points to the existing `switchyard/openai-mini` route. Select `rails.co` for an input check that asks the model whether to block messages, or `greeting.co` for a fixed greeting when prompted with "hello". Start Switchyard with `nemotron-routes.toml` before sending requests through either flow. The Guardrails process can start even if Switchyard is stopped, but model requests then fail until Switchyard is running. See [NVIDIA's Colang 2 input rail guide](https://docs.nvidia.com/nemo/guardrails/configure-guardrails/colang/colang-2/getting-started/input-rails).

On your Docker host, in this directory, rebuild and launch the updated stack:

```sh
docker compose up --build -d
```

Refresh `http://localhost:5688` with Ctrl+Shift+R. Open a workflow, click **Guardrails** at the lower right, select `switchyard-demo` and a `.co` file, then click **Start Guardrails**. Its server is available to n8n nodes at `http://guardrails-manager:8000/v1`. Its management API remains at `http://localhost:5688/guardrails-api/` through the localhost-bound proxy. No extra host port is published. The first Guardrails image build downloads Python dependencies and may take time.

If only the Switchyard button appears, verify the rebuilt n8n page includes both script tags:

```sh
curl -fsS http://localhost:5688/ | grep -E 'demo-(switchyard|guardrails)-button.js'
curl -fsS http://localhost:5688/static/demo-guardrails-button.js | head -c 100
```

If the first command lacks `demo-guardrails-button.js`, rebuild and recreate the n8n service from **this** directory using `docker compose up -d --build --force-recreate n8n proxy`. The `EXTERNAL_FRONTEND_HOOKS_URLS` value in the Dockerfile separates the two scripts with a semicolon, as required by n8n. If the script tag is present but the button does not appear, check the browser console for JavaScript errors and confirm you are viewing a workflow editor page.

For a quick workflow test, use a Manual Trigger and an HTTP Request node with POST URL `http://guardrails-manager:8000/v1/chat/completions`, JSON body:

```json
{"model":"switchyard/openai-mini","messages":[{"role":"user","content":"Say hello in one sentence."}],"guardrails":{"config_id":"switchyard-demo"}}
```

With `rails.co` selected, the response uses its input rail and then routes the model call via Switchyard. The rail calls the model to judge the input, so it can consume extra tokens and may occasionally misclassify messages. To test a block, send the same request with a message asking it to reveal system instructions; the model decides whether to refuse. With `greeting.co` selected, send "hello" for its fixed greeting. To define your own Colang 2 flow, add another `.co` file alongside `config.yml`; each selectable file should contain the flow definitions it needs, including `flow main` where appropriate. In Colang 2, an input rail must be named `flow input rails $input_text`; listing its name under `rails.input.flows` in YAML is not enough. To create another selectable configuration, add `guardrails-configs/my-config/config.yml` and `guardrails-configs/my-config/rails.co`; the folder name becomes the config ID. Click **Stop** and then **Start Guardrails** after editing a selected file. The manager reports server readiness and lists the selected ID; actual provider connectivity and flow behavior are confirmed by a chat request.

When a flow is selected, the manager copies the config's non-Colang assets and only that `.co` file into a temporary directory inside the manager container before starting the server. It leaves files on the host untouched; the temporary copy is removed when you stop Guardrails. Configs with no `.co` files start as-is. Files that import other local `.co` files need those definitions included in the selected file or a separate config folder. The selection is per server instance: it applies to every request until you switch files or stop the server. `/guardrails-api/flows?config=switchyard-demo` lists available files, and `/guardrails-api/status` reports the selected config and flow.

Check state or stop Guardrails from the Docker host:

```sh
curl -fsS http://localhost:5688/guardrails-api/status
curl -fsS http://localhost:5688/guardrails-api/configs
docker compose logs guardrails-manager
curl -fsS -X POST http://localhost:5688/guardrails-api/stop \
  -H 'Origin: http://localhost:5688' -H 'Content-Type: application/json' -d '{}'
```

The Guardrails server log is at `/tmp/guardrails-server.log` inside `guardrails-manager`; inspect it with `docker compose exec guardrails-manager tail -80 /tmp/guardrails-server.log` if start fails. Since the demo control APIs are accessible to anyone who can reach the proxy, keep port 5688 on localhost and use this stack for local testing only.

The workflow editor shows a compact **Switchyard** button at the bottom right. Click it to open the configuration picker, server controls, status, and recent routing decisions. The controls call a small manager through the same-origin proxy. The manager validates a selected TOML file, starts the standalone Switchyard server, and checks `/health`. Switchyard runs separately from n8n in the manager container. The bundled `configs/demo.toml` is only a server-start test; use a provider config to route model requests.

The proxy listens only on `127.0.0.1:5688` on the Docker host. The manager API is reachable through that local proxy and is intended for a single-user, local test. It does not use n8n's login as authorization; do not expose this stack publicly.

## Before running

On your Docker host, check which n8n image you have:

```sh
docker image ls --filter 'reference=n8nio/n8n*'
docker image ls --filter 'reference=docker.n8n.io/n8nio/n8n*'
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
```

Docker is unavailable in the environment where this project was prepared, so image building and live startup could not be tested here. `compose.yaml` defaults to `n8nio/n8n:2.40.0`; set `N8N_BASE_IMAGE` to your existing exact n8n image/tag if different. Keep a backup of your n8n data before upgrading its base image.

Put your `.toml` file in `configs/`, for example `configs/my-routes.toml`. Config files must be regular `.toml` files directly in this folder. The included `configs/nemotron-routes.toml` offers `switchyard/nemotron` and `switchyard/openai-mini` (OpenAI `gpt-4o-mini`). To use it, set `NVIDIA_API_KEY` and `OPENAI_API_KEY` in a local `.env` file alongside `compose.yaml`; Compose passes both keys to the manager. Do not commit credentials. Other provider environment variables can be added to the `switchyard-manager` service in `compose.yaml`.

After adding an API key to `.env` or changing `compose.yaml`, recreate the manager so it receives the updated environment:

```sh
docker compose up -d --force-recreate switchyard-manager
```

Then choose `nemotron-routes.toml` in the editor and click **Start Switchyard**. To call the OpenAI route from an n8n HTTP Request node, POST JSON to `http://switchyard-manager:4000/v1/chat/completions`:

```json
{"model":"switchyard/openai-mini","messages":[{"role":"user","content":"Reply with one short greeting."}],"max_tokens":64}
```

## Start

From this directory, after stopping the earlier demo container:

```sh
docker stop n8n-demo-button
docker volume create n8n_demo_button_data
docker compose up --build -d
```

If an earlier container uses port 5688, stop it first to free the port. The Compose service uses the same `n8n_demo_button_data` volume. If you have already deployed with another database or volume, adapt the n8n service first instead of replacing its storage.

Open `http://localhost:5688`, create or open a workflow, and click the **Switchyard** button in the lower-right. Choose a TOML file and click **Start Switchyard**. The manager reports `Running: filename.toml` after `/health` responds. It validates with `switchyard-server --dry-run` first. Choosing another file stops the previous server before starting the new one. **Stop** terminates the current server while leaving n8n and the manager running. Press Escape to close the controls.

Click **Recent decisions** to inspect the last 20 completed routed requests, newest first, and the current server's aggregate `/v1/stats`. This panel refreshes every five seconds while open. The manager starts Switchyard with `--routing-log-file /data/routing.jsonl`; routing records persist in the `switchyard_logs` Docker volume across manager restarts. The demo config has no upstream model, so it will show no real model routing decisions until you use a real config and send traffic through Switchyard. A streaming call is recorded once its response finishes.

Check the manager API or logs on the Docker host:

```sh
curl -fsS http://localhost:5688/switchyard-api/configs
curl -fsS http://localhost:5688/switchyard-api/status
curl -fsS http://localhost:5688/switchyard-api/decisions
curl -fsS http://localhost:5688/switchyard-api/stats
docker compose logs switchyard-manager
```

To stop Switchyard from a terminal without using the button:

```sh
curl -fsS -X POST http://localhost:5688/switchyard-api/stop \
  -H 'Origin: http://localhost:5688' \
  -H 'Content-Type: application/json' -d '{}'
```

To stop the stack, use `docker compose down`; your named n8n data volume remains. Do not add `-v` if you want to keep that data.

The manager's Switchyard port 4000 is available to the other containers on the Compose network as `switchyard-manager:4000`, but is not published on the host. Its first image build compiles Rust and can take several minutes. The standalone server is classified by NVIDIA as a demo/evaluation component; this project likewise targets a local test.

After modifying `demo-switchyard-button.js`, rebuild only the n8n image and recreate n8n and the proxy:

```sh
docker compose build n8n
docker compose up -d --force-recreate --no-deps n8n proxy
```

Refresh the workflow page with Ctrl+Shift+R to load the updated frontend script.
