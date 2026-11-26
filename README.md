# n8n + Switchyard

A local, single-user stack that puts [NVIDIA NeMo Switchyard](https://github.com/NVIDIA-NeMo/Switchyard) (model routing) behind [n8n](https://n8n.io). An n8n workflow talks to Switchyard through an ordinary OpenAI-compatible endpoint, and Switchyard decides for each request which model answers it: a cheap, fast one for routine requests or a strong, expensive one for hard requests. You control Switchyard from a panel inside the n8n editor and inspect every routing decision, with its cost, in a dedicated viewer.

## Contents

- [Overview](#overview)
- [Setup guide](#setup-guide)
- [Using the stack](#using-the-stack)
- [Day-to-day operation](#day-to-day-operation)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Overview

### What it does

- **Runs n8n with a Switchyard control panel.** The workflow editor shows a **Switchyard** button at the lower right. It picks a Switchyard TOML configuration (from a folder or from any file on your computer), starts and stops Switchyard, chooses the active experiment, and opens the decisions viewer.
- **Serves Switchyard to workflows as an OpenAI endpoint.** Inside the Compose network, `http://switchyard-manager:4000/v1/chat/completions` accepts OpenAI chat requests. The `model` field names a Switchyard route (for example `classifier`), not a real model. n8n's HTTP Request node and its OpenAI node (node version 1.x) can use it.
- **Routes requests with a local decision model (optional).** The route type `llm_classifier` asks a small decision model (`vllm-sr/d3-mini`, served on your GPU) whether a request needs the capable or the efficient model, and the answer comes from the chosen one.
- **Shows every decision.** The viewer lists each request with its route, chosen model, latency, tokens and estimated cost, and shows the complete input and output of the decision model. It can filter, sort, export (JSON and CSV) and delete decisions.
- **Keeps experiments apart.** Decisions are stored per experiment, so runs with different settings do not mix.
- **Estimates costs.** Prices come from your own price file, from "local models are free", or from OpenRouter's public catalog. The viewer compares the actual cost with running everything on the expensive or on the cheap model.
- **Includes a demo and a benchmark.** A support-ticket triage workflow, 40 labelled tickets, a calibration script for the classifier cutoff and an end-to-end benchmark (see [`demo/README.md`](demo/README.md)).

### How it fits together

```
Browser ──► proxy (nginx, published only on 127.0.0.1:5687)
               ├── /                  ──► n8n                      (port 5678, internal)
               └── /switchyard-api/   ──► switchyard-manager       (control API, port 8080, internal)
                                              panel · viewer · decisions · experiments · prices

n8n workflow ──► switchyard-manager model API (port 4000, internal) POST /v1/chat/completions
                    ├── noop and passthrough routes: answered by the manager itself
                    └── every other route: native Switchyard server (nemo-switchyard 0.4.0)
                           ├── decision calls (via a logging relay) ──► decision-model (d3-mini, GPU, optional)
                           └── answering calls ──► NVIDIA API / OpenAI / any OpenAI-compatible endpoint

Every completed request is appended to the log of the active experiment (Docker volume switchyard_logs).
```

For a detailed account of how the Switchyard server (the manager) is implemented, how n8n uses it and what Switchyard can do, see [`docs/switchyard-server.md`](docs/switchyard-server.md).

Only the proxy is reachable from outside the containers, and only from the machine itself. The manager API does not use n8n's login, so this stack is meant for one user on one machine; do not expose it publicly.

### Repository layout

| Path | What it is |
|---|---|
| `compose.yaml`, `.env.example` | The four services (`proxy`, `n8n`, `switchyard-manager`, optional `decision-model`) and the settings you can change |
| `Dockerfile`, `demo-switchyard-button.js`, `install-demo-button.cjs` | The n8n image: stock n8n plus the Switchyard panel script |
| `nginx.conf` | Proxy routes: `/` to n8n and `/switchyard-api/` to the manager |
| `switchyard-manager/` | The manager (`manager.py`), the decisions viewer (`viewer.html`), the pinned Python requirements and the unit tests |
| `decision-model/` | The optional local decision model service (Dockerfile and start script) |
| `configs/` | Switchyard TOML configurations: `demo.toml` (no provider), `nemotron-routes.toml` (two passthrough routes), `switchyard.toml` (classifier route with the local decision model) |
| `pricing/prices.json` | Price table, reference model and cheap model for the cost estimates |
| `docs/switchyard-server.md` | Documentation of the Switchyard server: implementation, use in n8n, capabilities |
| `demo/` | Ticket triage demo: workflow, credential, labelled tickets, calibration script, benchmark |
| `n8n-switchyard-guardrails/` | An earlier, separate experiment that adds NeMo Guardrails. It has its own README and is not needed for anything here |

## Setup guide

This guide takes you from an empty machine to a working routing demo. Steps 1 to 5 need no API key and no GPU. Steps 6 and 7 add real models and the local decision model.

### What you need

| Needed for | Requirement |
|---|---|
| Everything | Linux, macOS or Windows with WSL2; Docker Engine with Docker Compose v2 (tested with Docker 29.2.1 and Compose v5.0.2); `git`; `curl` |
| Everything | Free port `5687` on `127.0.0.1`, internet access to pull images (Docker Hub), and about 2 GB of free disk space |
| Real models (step 6) | An NVIDIA API key from [build.nvidia.com](https://build.nvidia.com) for the Nemotron models; an OpenAI key only if you use the `openai-mini` route |
| Local decision model (step 7) | An NVIDIA GPU with about 22 GiB of GPU memory, a current NVIDIA driver, the NVIDIA Container Toolkit, and about 35 GB of additional free disk space (the 22 GB service image plus the 9 GB model). It was built and tested on an NVIDIA DGX Spark (GB10); other GPUs are untested |
| Running the unit tests | Python 3.12 (tested with 3.12.3) |
| Benchmark and calibration | Python 3 on the host (standard library only), and Docker for the calibration script |

Check the tools first:

```sh
docker --version
docker compose version
git --version
curl --version | head -1
```

If the commands run without errors, you are ready. If you already run n8n in Docker, see [Using an existing n8n](#using-an-existing-n8n) before you start.

### 1. Get the code

```sh
git clone <your repository URL> n8n-switchyard
cd n8n-switchyard
```

Or copy the folder to your machine and change into it. Run every command in this guide from this folder. The Compose project name is fixed to `n8n-switchyard` in `compose.yaml`, so the container, network and volume names below are the same whatever the folder is called.

### 2. Configure the settings

```sh
cp .env.example .env
```

`.env` is read by Docker Compose and is excluded from git. For steps 1 to 5 you can leave it as it is. The settings you may want later:

| Setting | Default | Purpose |
|---|---|---|
| `NVIDIA_API_KEY` | empty | Key for the NVIDIA-hosted Nemotron models (`switchyard.toml`, `nemotron-routes.toml`) |
| `OPENAI_API_KEY` | empty | Key for the `switchyard/openai-mini` route in `nemotron-routes.toml` |
| `OPENROUTER_API_KEY` | empty | Passed to the manager for configs that use OpenRouter |
| `LOCAL_DECISION_API_KEY` | `local` | Shared secret between the manager and the decision model service |
| `HF_TOKEN` | empty | Hugging Face token, only if the model download is rate limited |
| `DECISION_MODEL_REVISION` | pinned commit | Exact `vllm-sr/d3-mini` revision that is downloaded |
| `N8N_BASE_IMAGE` | `n8nio/n8n:2.40.0` | n8n image the custom image is built on |
| `N8N_WEBHOOK_URL` | `http://localhost:5687/` | Address n8n shows for webhooks |
| `SWITCHYARD_CONFIGS_DIR` | `./configs` | Host folder searched for `.toml` files (read-only inside the manager) |
| `SWITCHYARD_PRICING_DIR` | `./pricing` | Host folder that holds `prices.json` |
| `SWITCHYARD_PRICE_LOOKUP` | `on` | Set to `off` to stop downloading prices from openrouter.ai |

Never commit API keys. After you change `.env`, recreate the manager so that it receives the new values: `docker compose up -d --force-recreate switchyard-manager`.

### 3. Build and start the stack

```sh
docker compose up --build -d
```

The first build pulls the n8n and nginx images and builds the manager, which takes a few minutes. The optional decision model is not started by this command.

### 4. Check that it is running

```sh
docker compose ps
curl -fsS http://localhost:5687/healthz
curl -fsS http://localhost:5687/switchyard-api/status
curl -fsS http://localhost:5687/switchyard-api/configs
```

Expected:

- `docker compose ps` lists `proxy`, `n8n` and `switchyard-manager` as running.
- The second command prints `{"status":"ok"}`.
- The third prints `{"running": false, "config": null}`.
- The fourth lists the configurations, for example `{"configs": ["demo.toml", "nemotron-routes.toml", "switchyard.toml"]}`.

### 5. Open n8n and run Switchyard without a key

1. Open <http://localhost:5687>. On the first visit n8n asks you to create the owner account; fill it in. This account is local to your n8n data.
2. Create a new workflow (or open one). The **Switchyard** button appears at the lower right of workflow pages only. If you do not see it, reload the page with `Ctrl+Shift+R`.
3. Click **Switchyard**, choose `demo.toml` and click **Start Switchyard**. The panel reports `Running: demo.toml`. This configuration is a *noop* route: it needs no provider and answers every request with `OK`.
4. Send a request from inside the Compose network. Port 4000 is not published on the host, so run the call in the manager container:

   ```sh
   docker compose exec -T switchyard-manager python -c "import json, urllib.request as u; r = u.Request('http://127.0.0.1:4000/v1/chat/completions', data=json.dumps({'model': 'switchyard/demo', 'messages': [{'role': 'user', 'content': 'Hello'}]}).encode(), headers={'Content-Type': 'application/json'}); print(u.urlopen(r).read().decode())"
   ```

   The answer contains `"content": "OK"`.
5. To call it from n8n, add an **HTTP Request** node: method `POST`, URL `http://switchyard-manager:4000/v1/chat/completions`, body type JSON with `{"model":"switchyard/demo","messages":[{"role":"user","content":"Hello"}]}`. Execute it and you get the same answer.
6. In the panel click **Open decisions viewer ↗** (or open <http://localhost:5687/switchyard-api/viewer>). Your requests are listed there.

Stopping works the same way: click **Stop** in the panel, or `curl -fsS -X POST http://localhost:5687/switchyard-api/stop -H 'Origin: http://localhost:5687' -H 'Content-Type: application/json' -d '{}'`.

### 6. Route to real models

`configs/nemotron-routes.toml` has two passthrough routes: `switchyard/nemotron` (NVIDIA's Nemotron) and `switchyard/openai-mini` (OpenAI `gpt-4o-mini`).

1. Put your keys into `.env`:

   ```sh
   NVIDIA_API_KEY=nvapi-...
   OPENAI_API_KEY=sk-...       # only needed for switchyard/openai-mini
   ```

2. Recreate the manager so it receives the keys:

   ```sh
   docker compose up -d --force-recreate switchyard-manager
   ```

3. In the panel choose `nemotron-routes.toml` and click **Start Switchyard**. (Recreating the manager unloads the running configuration, so always start one again afterwards.)
4. Call a route as in step 5, with the model name `switchyard/nemotron` and `"max_tokens": 1024`. The Nemotron models reason before they answer, and a small token budget can leave the answer empty.

To use your own configuration, put a `.toml` file into `configs/` (subfolders up to four levels deep are listed as `folder/file.toml`), or click **Choose file from this computer…** in the panel. An uploaded file is not stored and is gone after the manager restarts. Only load configurations you trust, because a configuration chooses which URL receives the API key it names. To search a different host folder, set `SWITCHYARD_CONFIGS_DIR` in `.env` and run `docker compose up -d --build switchyard-manager`.

### 7. Add the local decision model (optional, needs a GPU)

`configs/switchyard.toml` defines a route called `classifier`. A small decision model on your GPU judges each request, and the capable model (`nvidia/nemotron-3-ultra-550b-a55b`) or the efficient model (`nvidia/nemotron-3.5-lightning-30b-a3b`) answers. It needs `NVIDIA_API_KEY` for the answering models (step 6).

1. Check that Docker can see your GPU:

   ```sh
   docker run --rm --gpus all ubuntu nvidia-smi
   ```

   This must print your GPU. If it fails, install the NVIDIA driver and the NVIDIA Container Toolkit first.
2. Build and start the decision model service:

   ```sh
   docker compose --profile decision up -d --build decision-model
   ```

   The first start downloads the vLLM base image and about 9 GB of model files into the `decision_models` volume, which takes roughly 20 minutes. Later starts take about a minute. If the download is interrupted, start the service again; it continues with the files already downloaded.
3. Wait until the service is healthy:

   ```sh
   docker compose ps decision-model
   docker compose logs -f decision-model
   ```

   The status column shows `healthy` when it is ready (stop following the logs with `Ctrl+C`).
4. In the panel choose `switchyard.toml` and click **Start Switchyard**, or use the API:

   ```sh
   curl -fsS -X POST http://localhost:5687/switchyard-api/start \
     -H 'Origin: http://localhost:5687' -H 'Content-Type: application/json' \
     -d '{"config":"switchyard.toml"}'
   ```

   It answers `{"running": true, "config": "switchyard.toml"}`.
5. Send a routine and a hard request to the model `classifier`, in the same way as in step 5 (the HTTP Request node or the Python call, with `"model": "classifier"` and `"max_tokens": 1024`):

   - "How do I cancel my subscription at the end of the billing period?" should be answered by the efficient model.
   - "Our p99 latency doubled after we enabled the new cache. Explain why and what to change." should be answered by the capable model. It takes noticeably longer.

   The response field `model` names the model that answered. In the viewer the **Decision** column shows what the decision model said, and the detail pane shows its complete input and output.

If the decision model is not running, the classifier route does not fail: it answers with the capable model (`fail_open = true`). If every answer comes from the capable model, check `docker compose ps`.

### 8. Run the ticket triage demo (optional)

This step needs step 7. The demo is a support-ticket workflow: a webhook receives a ticket, an OpenAI node pointed at Switchyard answers it, and the viewer shows which model handled it and what that cost.

```sh
docker compose cp demo/switchyard.credential.json n8n:/tmp/cred.json
docker compose cp demo/ticket-triage.workflow.json n8n:/tmp/wf.json
docker compose exec -T n8n n8n import:credentials --input=/tmp/cred.json
docker compose exec -T n8n n8n import:workflow --input=/tmp/wf.json
docker compose exec -T n8n n8n update:workflow --id=SwitchyardTriage1 --active=true
docker compose restart n8n
```

Wait a few seconds for n8n to come back, then send a ticket:

```sh
curl -s -X POST http://localhost:5687/webhook/ticket -H 'Content-Type: application/json' \
  -d '{"ticket": "How do I cancel my subscription at the end of the billing period?"}'
```

The reply contains the answer, `answered_by` (the model that answered) and the token counts. Then run the benchmark:

```sh
python3 demo/benchmark.py --limit 6                                  # quick check, about 1 minute
python3 demo/benchmark.py --experiment "first run"                   # all 24 clear-cut tickets, in its own experiment
```

Importing a workflow always leaves it unpublished, so repeat the `update:workflow` command and the restart after every import (or click **Publish** in the editor). The benchmark, the calibration script and the demo's design notes are described in [`demo/README.md`](demo/README.md).

### Check that everything works

| Check | Command or place | Expected |
|---|---|---|
| Stack is up | `docker compose ps` | `proxy`, `n8n`, `switchyard-manager` running; `decision-model` healthy if you started it |
| n8n answers | `curl -fsS http://localhost:5687/healthz` | `{"status":"ok"}` |
| Manager answers | `curl -fsS http://localhost:5687/switchyard-api/status` | `{"running": true, "config": "..."}` once a configuration is started |
| Routing works | Two requests to `classifier` | Routine request answered by the lightning model, hard request by the ultra model |
| Decisions are recorded | Viewer at `/switchyard-api/viewer` | One row per request, with a **Decision** column for classifier requests |
| Tests pass | `cd switchyard-manager && python -m unittest test_manager` (see [Development](#development)) | `OK` |

### Using an existing n8n

The stack builds its own n8n image from `n8nio/n8n:2.40.0` with its own data volume (`n8n-switchyard_n8n_data`), so it does not touch another n8n installation. If you want to reuse the n8n version you already run, find it and set `N8N_BASE_IMAGE` in `.env`:

```sh
docker image ls --filter 'reference=n8nio/n8n*'
docker image ls --filter 'reference=docker.n8n.io/n8nio/n8n*'
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
```

Back up the n8n data before you change the base image (see [Day-to-day operation](#day-to-day-operation)). The Switchyard panel is installed into the n8n editor of the built image; the script locates the editor files itself, so other n8n versions normally work, but only 2.40.0 has been tested.

## Using the stack

### The control panel

The **Switchyard** panel in the workflow editor selects a configuration (from `configs/` or a file on your computer), starts and stops Switchyard, selects the experiment that records requests (see below), and opens the viewer. Starting a configuration always reloads the file and resets the request totals. **Stop** unloads the configuration and leaves n8n and the manager running. Press `Esc` to close the panel.

How a configuration runs depends on its routes. Configurations that have only `passthrough` and `noop` routes run in the manager itself. Configurations with other route types (for example `llm_classifier`, or any `decision_clients`) run on Switchyard's native server (nemo-switchyard 0.4.0), which the manager starts and forwards `/v1/chat/completions` to. A configuration the native server rejects reports why. The manager forwards only `/v1/chat/completions` and `/v1/models`.

The model name in a request is the route's `id`, for example `classifier`, `passthrough`, `switchyard/nemotron`. From n8n, point an HTTP Request node at `http://switchyard-manager:4000/v1/chat/completions`, or point an OpenAI credential at `http://switchyard-manager:4000/v1` (the API key is ignored) and use the OpenAI node with node version 1.x. Node version 2 and later use the Responses API, which Switchyard does not serve.

### The decisions viewer

Open it from the panel, or directly at <http://localhost:5687/switchyard-api/viewer> so that it can stay on a second screen. It shows each decision's time, route, selected model, decision, status, latency, tokens, estimated cost and a preview of the prompt and reply, and refreshes every two seconds while **Live** is on. After an update, reload it with `Ctrl+Shift+R`.

- **Filter** by free text (prompt, reply, model, route, id), time range, status (all, OK, errors), and by clicking route or model chips. The cards and the "where requests went" bar always describe what is currently shown.
- **Sort** by clicking a column header. Click a row (or use `↑`/`↓` or `j`/`k`) to open its full prompt, reply, error and raw JSON on the right.
- **Select** rows with the checkboxes, `Ctrl`/`Cmd`-click, `Shift`-click for a range, or `a` for all shown. Then copy or download them as JSON or CSV; without a selection the buttons export what is shown. **Delete** removes the selected decisions (or, without a selection, all shown ones) after a confirmation; it cannot be undone. Press `/` to search and `Esc` to close the detail pane or clear the selection.
- **Summary cards:** *Requests*, *Errors* (status 0 or 400 and above), *Median latency* and *p95 latency* (the time that 95% of requests beat; with fewer than about 20 requests it is the slowest one), *Tokens*, *Est. cost*, *Routing saved*, *All on expensive* and *All on cheap*. Latency runs from the request arriving to the end of the answer, including the decision model call.

#### Experiments

Decisions are stored per experiment, so separate runs (another cutoff, another configuration, a benchmark) stay apart. The **Experiment** picker at the top of the viewer lists them with their number of decisions; a dot marks the **active** one, which records new requests. **New** starts an experiment and makes it active, **Make active** switches recording to the experiment you are looking at, and **Rename** and **Delete experiment** do what they say (deleting removes its decisions for good). The viewer follows the active experiment until you pick another, and a notice says when you are looking at one that is not recording. The n8n panel has the same picker and a **New…** button. Filters, exports, **Delete** and costs work on the experiment shown, and exports carry its id. The built-in **Default** experiment is the original log; it cannot be renamed or deleted. A request is recorded in the experiment that was active when it arrived, even if you switch while it runs.

#### Decision model transparency

For routes that ask a decision model (such as `llm_classifier`), the **Decision** column shows its answer and confidence. The detail pane shows the probability of every choice and, for each call, the complete input sent to the decision model (the conversation, the question, the instructions and the criteria text Switchyard adds) and its complete output (answers, confidence, token usage), each with a Copy button. JSON exports include these calls in full; CSV exports add the verdict columns.

To capture these calls, the manager starts a small relay on `127.0.0.1` inside its container and, when it launches the native server, points each `decision_clients.*.endpoint` at that relay in a temporary copy of your configuration (only the endpoint value changes, and the line numbers stay the same). The relay forwards the call unchanged to your real endpoint, including the `Authorization` header, and records both sides. Credentials and URL query strings are never logged, and bodies larger than 200,000 characters are cut. If a decision client is written in a form the manager cannot rewrite (for example an inline table), the configuration still runs, but its calls are not shown.

#### Cost estimates

The viewer shows an **Est. cost** column and these cards:

- **Est. cost:** what the shown requests cost, including the decision model.
- **Routing saved:** what the same requests would have cost on the reference model (`reference_model` in `pricing/prices.json`), minus what they cost. The line under the amount is the saving as a share of the reference cost: "57%" means 57% cheaper than running everything on the reference model.
- **All on expensive** and **All on cheap:** the same requests run only on the reference model, or only on the cheap model (`cheap_model` in `pricing/prices.json`). Neither includes a decision model, since a single model needs none.

Costs are calculated in the browser from each request's token usage (the `usage` the provider returns), so changing a price re-prices the whole history; nothing is stored in the log. Notices under the summary say how the numbers were made. Where a price comes from, in this order:

1. **Your price file**, `pricing/prices.json` (mounted read-only; change the folder with `SWITCHYARD_PRICING_DIR`). List a model under `models` as `{"input": 0.15, "output": 0.60}`, in currency per `per_tokens` tokens (default 1,000,000). This always wins, so use it for your real contract rates.
2. **Local models cost $0.** A model counts as local when the server it ran on is this machine or a private network: `localhost`, loopback and private IP addresses, `host.docker.internal`, `.local`/`.internal`/`.lan` names, and bare service names such as a Docker container (`decision-model`). Such requests get a green **local** tag. Hardware and electricity are not included; give a local model a price in your price file if you want those counted.
3. **The OpenRouter catalog.** The manager downloads OpenRouter's public model list (about 460 models with live prices, covering OpenAI, Anthropic, Google, NVIDIA, Meta, Mistral, DeepSeek, xAI, Qwen and others), refreshes it daily, and keeps a copy in the `switchyard_logs` volume so it also works offline after the first download. Names are matched in this order: the exact catalog id (`openai/gpt-4o-mini`); the same name without its provider or with a different spelling or date (`gpt-4o-mini`, `claude-3-5-sonnet-20241022` ~ `anthropic/claude-3.5-sonnet`); and, as a last resort, a catalog name that your model id starts with (`nemotron-3.5-lightning-30b-a3b` ~ `nemotron-3.5-lightning`), which is shown with a **≈** and a warning. A name that is ambiguous between providers is not guessed. Set `SWITCHYARD_PRICE_LOOKUP=off` to disable the download.

Limits: the catalog lists current models, so retired or very new ones, fine-tunes and custom deployments may have no price (the notices name them; add them to your file). Catalog prices are what a paid provider lists, not necessarily what you pay, and they ignore batch, caching and volume discounts. Reasoning tokens count, because providers bill them. A streamed answer has no cost unless the provider reports usage in the stream.

### Where the data is stored

The manager appends one JSON line per completed request to the log of the active experiment. The default experiment's log is `/data/routing.jsonl`, every other experiment has `/data/experiments/<id>.jsonl`, and `/data/experiments.json` lists the experiments and names the active one. All of it lives in the `switchyard_logs` Docker volume and survives manager restarts. A streaming call is recorded once its response finishes. Entries hold the latency, a prompt preview (the last user message, up to 600 characters), a reply preview, the token usage and, for classifier routes, the full decision model calls. Prompts and replies are stored, so treat the volume as sensitive.

### The manager API

Everything is reachable through the proxy under `http://localhost:5687/switchyard-api/`:

| Call | Purpose |
|---|---|
| `GET /configs`, `GET /status`, `GET /stats` | Available configurations, what is running, request totals since start |
| `POST /start` with `{"config": "name.toml"}` | Load a configuration (or `{"filename", "content"}` to load uploaded text) |
| `POST /stop` with `{}` | Unload the configuration |
| `GET /decisions?limit=N&experiment=ID` | The newest N entries (default 20, at most 2000), with a short summary of each decision model call; add `&full=1` for the complete calls |
| `GET /decision-calls?id=OUTCOME_ID&experiment=ID` | The full decision model calls of one entry |
| `POST /decisions/delete` with `{"ids": [...], "experiment": "ID"}` | Delete entries |
| `GET /experiments` | List experiments (`id`, `name`, `description`, `count`, `active`) |
| `POST /experiments` with `{"name", "description"}` | Create an experiment and make it active |
| `POST /experiments/activate`, `/experiments/rename`, `/experiments/delete` | Take an `id` (rename also a `name`) |
| `GET /pricing?models=a,b`, `GET /viewer` | Price table for the viewer, the viewer page |

Without an `experiment` parameter, the read calls and the delete call use the active experiment. The POST calls need an allowed `Origin` header and a JSON content type, which protects them from other web pages. For example:

```sh
curl -fsS -X POST http://localhost:5687/switchyard-api/experiments \
  -H 'Origin: http://localhost:5687' -H 'Content-Type: application/json' \
  -d '{"name": "cutoff 0.35", "description": "llm_classifier, cutoff 0.35"}'
```

### The local decision model and its cutoff

The classifier picks the capable model when the decision model's probability for "capable" exceeds `cutoff` in `configs/switchyard.toml`. The shipped value, 0.35, was calibrated with `demo/calibrate.py` on 40 labelled demo tickets (90% correct, 75% on the harder borderline tickets). Those tickets are generic and hand-labelled, so run the script on tickets from your own domain before you rely on the value. The decision model service is reachable inside the Compose network as `decision-model:8000` and requires the key `LOCAL_DECISION_API_KEY`.

## Day-to-day operation

| Task | Command |
|---|---|
| Start everything | `docker compose up -d` (add `--profile decision` for the decision model) |
| Stop, keep all data | `docker compose down` |
| Restart the manager (unloads the running configuration) | `docker compose restart switchyard-manager` |
| Show logs | `docker compose logs -f switchyard-manager` (also `n8n`, `decision-model`) |
| Apply changes to `.env` or `compose.yaml` | `docker compose up -d --force-recreate switchyard-manager` |
| Apply changes to `manager.py` or `viewer.html` | `docker compose up -d --build switchyard-manager` |
| Apply changes to `demo-switchyard-button.js` | `docker compose build n8n && docker compose up -d --force-recreate --no-deps n8n proxy`, then `Ctrl+Shift+R` in the browser |

The manager forgets which configuration is running when it restarts, so start one again in the panel afterwards. Decisions and experiments are not lost.

**Back up the n8n data** (workflows, credentials, executions), for example before you change the n8n version. The archive is owned by root:

```sh
docker run --rm -v n8n-switchyard_n8n_data:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/n8n-data.tgz -C /data .
```

**Update** the stack with `git pull` and `docker compose up -d --build`. The Switchyard package is pinned (`nemo-switchyard==0.4.0` in `switchyard-manager/requirements.txt`) and so is the decision model revision.

**Remove everything.** `docker compose down` keeps your data in the three named volumes (`n8n-switchyard_n8n_data`, `n8n-switchyard_switchyard_logs`, `n8n-switchyard_decision_models`). Add `-v` only if you want to delete all of it, including your n8n workflows, all recorded decisions and the downloaded model: `docker compose --profile decision down -v`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `docker compose up` fails with "port is already allocated" | Port 5687 is in use. Stop what uses it. The port is also written into `ALLOWED_ORIGINS` and `N8N_WEBHOOK_URL` in `compose.yaml`, so change all three if you move it |
| No **Switchyard** button | It only appears on workflow pages. Reload with `Ctrl+Shift+R`. If you built the n8n image yourself, check `curl -s http://localhost:5687/static/demo-switchyard-button.js \| head -1` |
| **Start Switchyard** reports an error | The message names the problem in your TOML file or a missing environment variable. After you add a key to `.env`, recreate the manager (`docker compose up -d --force-recreate switchyard-manager`) |
| 401 or 403 from the provider | The key is missing, wrong or was added without recreating the manager |
| A control call (`/start`, `/stop`, ...) answers 403 | The call needs `-H 'Origin: http://localhost:5687'` and `-H 'Content-Type: application/json'`. If you reach n8n at another address, add that origin to `ALLOWED_ORIGINS` in `compose.yaml` |
| The answer is empty | The model used its whole token budget for reasoning. Send `max_tokens` of at least 1024 (in the OpenAI node: **Maximum Number of Tokens**) |
| Every classifier request goes to the capable model | The decision model is not reachable and the route fails open. Check `docker compose ps decision-model` and `docker compose logs decision-model` |
| `decision-model` does not become healthy | The first start downloads about 9 GB (wait for the logs to finish). Check the GPU with `docker run --rm --gpus all ubuntu nvidia-smi`. The model needs about 22 GiB of GPU memory |
| `/webhook/ticket` answers 404 | The workflow is not published. Repeat `update:workflow` and the n8n restart from step 8, or click **Publish**. The test URL `/webhook-test/...` works only while the editor listens |
| The viewer shows old data or an old layout | Reload with `Ctrl+Shift+R`. Check which experiment is selected in the picker |
| A cost is missing or marked **≈** | The model has no catalog price or only an approximate match. Add its price to `pricing/prices.json` |

## Development

The manager's tests start the manager, a stub upstream and a stub decision model on local ports. They need the pinned `nemo-switchyard` package, which provides the native server:

```sh
python3 -m venv .venv
.venv/bin/pip install -r switchyard-manager/requirements.txt
cd switchyard-manager
../.venv/bin/python -m unittest test_manager
```

The run ends with `OK`. After you change `manager.py` or `viewer.html`, rebuild the manager image as described in [Day-to-day operation](#day-to-day-operation).
