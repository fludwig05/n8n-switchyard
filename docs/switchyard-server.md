# The Switchyard server in this repository

This document explains three things:

1. [What Switchyard is](#1-what-switchyard-is), and where it sits in this repository.
2. [How the Switchyard server was implemented](#2-how-the-switchyard-server-is-implemented) (the `switchyard-manager` service). This is the main part.
3. [How n8n uses it](#3-how-n8n-uses-switchyard) and [what Switchyard can do](#4-what-switchyard-can-do).

Throughout, the following labels say how well a statement is backed:

- **Verified here**: exercised in this repository, by the test suite or by running it.
- **Upstream**: taken from the Switchyard documentation (`docs/reference/toml_schema.md` and the README on the project's `main` branch). It may describe features that are newer than the pinned `nemo-switchyard==0.4.0`. Nothing marked this way has been run in this repository.

The code lives in `switchyard-manager/manager.py` (about 1,600 lines, standard library plus `nemo-switchyard`).

---

## 1. What Switchyard is

[NVIDIA-NeMo/Switchyard](https://github.com/NVIDIA-NeMo/Switchyard) is a **model router**. For each incoming LLM request it decides which model should answer. It does not call models itself in its core design. It returns a *decision*, and the application (the "gateway") makes the call.

It has two layers:

| Layer | What it is | Where it is used here |
|---|---|---|
| `libsy` (`switchyard.libsy`) | Rust core with Python bindings. A routing algorithm is a state machine: you start a run, and it yields steps such as `CallModel`, `CallDecision` or `Done`. The `Done` step contains the selected model. | The **built-in engine** of the manager (`noop`, `random`). |
| `switchyard_rust.server.Server` | A complete OpenAI-compatible HTTP server, written in Rust, started from a TOML file. It performs the model calls and the classifier calls itself. | The **native engine** of the manager (everything else). |

Upstream says the standalone server is intended for demos and local evaluation, not as a supported production path. That matches this repository: it is a local demo stack.

The pip package `nemo-switchyard` does **not** include a `switchyard-server` command line binary. It ships the Python module and the native `Server` class. That is why the manager starts `Server` from Python instead of running a binary. (The CLI mentioned in the comment of `configs/switchyard.toml` comes from the Rust crate, and is only needed if you want `--dry-run` validation outside this stack.)

### What "the Switchyard server" means in this repo

The service `switchyard-manager` is the Switchyard server of this stack. It is a gateway written for this demo. It adds what the upstream server does not provide:

- It lets you **load, switch and stop** configurations at runtime, from a GUI.
- It **records every routing decision**, with the prompt, the answer, token usage, timing and the classifier's own calls.
- It stores records **per experiment**.
- It provides the **prices** the viewer needs for cost estimates.

---

## 2. How the Switchyard server is implemented

### 2.1 Overview

```
 n8n (HTTP Request / OpenAI / AI Agent node)
        │  POST /v1/chat/completions   {"model": "<route id>", ...}
        ▼
┌───────────────────────── switchyard-manager (one Python process) ─────────────────────────┐
│  Model API :4000   ModelHandler  ── validates, starts a trace ──┐                          │
│                                                                 ▼                          │
│                      needs_native_server(config)?                                          │
│                      ┌───────────────no──────────────┐   ┌────────────yes───────────────┐  │
│                      │ BUILT-IN ENGINE                │   │ NATIVE ENGINE                │  │
│                      │ libsy algorithms.noop / random │   │ switchyard_rust.server.Server│  │
│                      │ manager calls the upstream     │   │ on a loopback port           │  │
│                      └───────────────┬────────────────┘   └────────────┬─────────────────┘  │
│                                      │                                 │ decision model     │
│                                      │                                 ▼ calls via "tap"    │
│  Control API :8080  ControlHandler   │                     TapHandler (loopback relay)      │
│  (configs, start/stop, decisions,    │                                 │                    │
│   experiments, pricing, viewer)      ▼                                 ▼                    │
│                              record() ── JSON Lines per experiment (/data)                 │
└─────────────────────────────────────┬───────────────────────────────────┬──────────────────┘
                                      ▼                                   ▼
                        answering model (e.g. NVIDIA API)     decision model (e.g. d3-mini)
```

Two HTTP servers run in the same process (`start_servers`). Both use `ThreadingHTTPServer`, so each request has its own thread:

| Port | Class | Purpose | Reachable from |
|---|---|---|---|
| 4000 | `ModelHandler` | OpenAI-compatible model API: `POST /v1/chat/completions`, `GET /v1/models`, `GET /health` | Other containers on the Compose network (n8n). Not published to the host. |
| 8080 | `ControlHandler` | Control API and viewer | nginx only, which exposes it as `/switchyard-api/` |

Other threads in the process:

- **`NativeHost` thread.** Owns the native Rust server (see 2.4).
- **asyncio loop thread** (`ensure_loop`). Runs the libsy built-in engine, because libsy is asynchronous.
- **Tap server thread** (`tap_port`). A loopback relay for decision model calls (see 2.5).
- **Price refresher** (`price_refresher`). Refreshes the OpenRouter price catalog once per day.

The process keeps one *current deployment* (module variable `deployment`, guarded by `LOCK`). Starting a configuration builds a new deployment, swaps it in and stops the old one (`set_deployment`). The request counters (`stats`) belong to the deployment and start from zero with each start. Records on disk are not reset.

### 2.2 Choosing the engine: `needs_native_server`

The manager reads the TOML file with `tomllib` and decides:

```
native engine  if the file has decision_clients or decision_targets,
               or any route type other than noop / passthrough,
               or any llm_client whose format is not openai_chat
built-in engine otherwise
```

Reason for having two engines: the built-in engine is small, fast to start, and does not need the native server at all for the two simplest route types. The native engine is the only one that can run classifiers and the other upstream route types. Both write the same kind of record, so the viewer treats them alike.

### 2.3 The built-in engine (`noop`, `passthrough`)

Handled by `parse_deployment`, `select`, `decide` and the `finish_*` methods.

1. **Parsing** (`parse_deployment`). The manager validates the configuration itself:
   - `schema_version` must be `1`.
   - Only clients with `format = "openai_chat"` are allowed.
   - `base_url` must be `http(s)` and contain no embedded credentials (`check_base_url`).
   - The environment variable named by `api_key_env` must exist, otherwise starting fails with a clear message.
   - Route ids must be unique, and each route must reference existing targets.
2. **Deciding** (`select` → `decide`). The messages are normalised into libsy content blocks (`libsy_request`, `content_blocks`). The manager then runs a libsy algorithm on the asyncio loop thread:
   - `noop` routes use `algorithms.noop()`. The outcome is a fixed text reply and no model call is made. It exists to test wiring without spending tokens.
   - `passthrough` routes use `algorithms.random(weights=[1])`. With one candidate, a random draw always selects that candidate. libsy 0.4.0 has no dedicated passthrough constructor, so this is the way to express "always this target" through libsy.
   - The result comes from the `Done` step: the selected model id and an `outcome_id`. If libsy asked for any other step (`CallModel`, `CallDecision`), the manager reports an error. The built-in engine does not run those.
3. **Calling the model** (`finish_upstream`, `call_upstream`). The manager replaces the `model` field of the caller's request with the selected target id, adds the API key as `Authorization: Bearer ...` (`upstream_headers`) and POSTs to `{base_url}/chat/completions`. Timeout: 300 s (`UPSTREAM_TIMEOUT`).
4. **Relaying** (`relay`). For ordinary responses the body is returned unchanged. For streaming requests (`"stream": true`) the SSE bytes are relayed chunk by chunk and a bounded copy (about 1 MB) is kept for the log. If the caller disconnects mid-stream, the record is stored with the error `client disconnected`.

### 2.4 The native engine and the `NativeHost` thread

Used for the classifier route and any other route type. **Verified here** for `llm_classifier`, `random` (see section 4) and `passthrough`.

**Why a dedicated thread.** `switchyard_rust.server.Server` is created, used and dropped on one thread only (its Rust type is "unsendable", so using it from another thread fails). `NativeHost` is a small thread with a task queue. Every operation on the server (create, close) is submitted to this thread and the caller waits for the result. Because the manager serves each HTTP request on a different thread, switching configurations without it would break.

**Start sequence** (`start_native`):

1. Write the configuration text to a temporary file (`tempfile.mkstemp`, mode 0600, suffix `.toml`). The text is the original file, except that the decision client endpoints may be rewritten for the tap (2.5).
2. Ask `NativeHost` to create `Server(path, 0)`. Port 0 means "pick any free port". The server binds to loopback only.
3. Remember `base_url` (the server's `http://127.0.0.1:<port>`), the temp file and the tap keys in a `NativeDeployment`.
4. Failures are shortened by `native_error` into a one-line message that includes the offending config name. The Rust errors can be long and contain paths.

**Serving a request** (`finish_native`):

1. Generate an `outcome_id` (`uuid4`) and register the request in `INFLIGHT`, together with a *needle* (the first 200 characters of the last user message). This is used to attribute classifier calls to the request (2.5).
2. Forward the **raw request body** unchanged to `{base_url}/v1/chat/completions`. Only `Content-Type` and `Accept` are forwarded. The caller's `Authorization` header is not passed on. The native server uses the API keys from the manager's environment.
3. Read the answering model from the response header **`x-model-router-selected-model`** (`SELECTED_MODEL_HEADER`). The native server reports its decision there.
4. Relay the response (`relay`, same code as for the built-in engine) and write the record.
5. If the native server cannot be reached, the manager records status `0` with the error `routing server request failed` and answers with 502.

On stop (`/stop`, a configuration switch, or `SIGTERM`), `NativeDeployment.close` shuts the server down on the `NativeHost` thread, removes the tap entries and deletes the temporary file.

### 2.5 Seeing the decision model: the "tap"

For a classifier route, the interesting question is *what did the decision model see and say?* The native server makes those calls itself, so the manager cannot observe them directly. The solution is a **loopback relay**:

```
native server ──► http://127.0.0.1:<tap port>/tap/<key> ──► real decision endpoint (e.g. decision-model:8000)
                          TapHandler records request and response
```

**Rewrite** (`tap_decision_clients`). Before the native server starts, each `endpoint = "..."` line inside a `[decision_clients.<name>]` table is replaced by the tap URL. This is done on the text of the file with two regular expressions (`DECISION_CLIENT_TABLE`, `ENDPOINT_LINE`), not by re-serialising TOML, so comments and layout survive. The result is checked: the number of lines must be unchanged, and the parsed result must equal the parsed original except for the endpoints. If any check fails, the configuration is used **untapped** with a warning, and the viewer then simply shows no decision calls. Routing is never affected by a failed rewrite.

**Relay** (`TapHandler`). It forwards the request to the real endpoint with the headers `Content-Type`, `Authorization` and `Accept`, with a 120 s timeout. It records:

- the endpoint without credentials or query string (`public_url`),
- the request and response bodies, truncated to 200,000 characters (`tap_body`),
- the HTTP status and the duration.

Headers, including the decision model's API key, are never stored.

**Attribution** (`attribute_call`). The relay sees a call but not which user request caused it. Several requests may be in flight at once. The rule:

1. The manager flattens the `state` of the decision request (the conversation the classifier is judging) into text and looks for the needle of each in-flight request.
2. If no needle matches but exactly one request is in flight, the call belongs to that request.
3. If several requests match (for example identical prompts), the one with the fewest attributed calls so far wins, and ties go to the older request.
4. A call that matches nothing and is not the only one in flight is not attached to any record, rather than guessed.

The calls are stored as `decision_calls` in the request's record. The viewer reads them through `GET /decision-calls?id=<outcome id>` to show what the classifier received and answered.

### 2.6 Records and experiments

`record()` is called once per request, whatever the outcome. Each record is one JSON line:

| Field | Meaning |
|---|---|
| `time` | UTC timestamp |
| `config` | Config name (file name, or `uploaded:<name>`) |
| `experiment` | Experiment id |
| `route_id`, `route_type` | The route the caller asked for, and its type |
| `selected_model` | Model chosen by Switchyard (`null` if routing failed) |
| `outcome_id` | Id of the decision (libsy's for the built-in engine, a UUID for the native engine) |
| `status`, `duration_ms`, `stream` | HTTP status (0 = no response), total time, streaming flag |
| `prompt`, `reply` | 600-character previews (`PREVIEW_CHARS`) |
| `usage` | Token usage as reported by the model |
| `error` | Error text, if any |
| `upstream_host`, `local` | Host that answered, and whether it is a local host (see pricing) |
| `decision_calls` | The classifier calls from the tap (2.5) |

**Experiments.** Records are stored per experiment: one JSONL file each under `/data/experiments/`, plus an index file with names, descriptions and the active experiment. The default experiment keeps using the original `routing.jsonl`, so older logs remain valid. Creating an experiment makes it active; every record written afterwards goes to the active experiment. Changes to the experiment index go through `EXPERIMENT_LOCK`. Deleting records (`delete_decisions`) rewrites the experiment's file through a temporary file and swaps it in atomically, under the same lock that appends use, so a record written during the deletion is not lost. Entry counts are cached by file size and mtime (`count_entries`) so the list stays fast.

`GET /decisions` returns a light version of entries (`light_entry`: call summaries instead of full bodies). `?full=1` returns the full records, and `?limit=N` returns the newest N (default 20, maximum 2,000).

### 2.7 Pricing

The manager supplies prices; the viewer calculates costs in the browser. Lookup order (`lookup_price`, `pricing_table`):

1. **`pricing/prices.json`**: your own prices, read on every request.
2. **Local models**: a host counts as local (`local_reason`) if it is a loopback or private address, or ends in a local suffix such as `.local`, `.internal` or `.lan`. Container service names with no dots (for example `decision-model`) are local too. Local models are priced at $0 and marked as local.
3. **OpenRouter catalog** (`https://openrouter.ai/api/v1/models`). Refreshed once a day, cached in `/data/openrouter-models.json`. Matching tries the exact id, then a normalised name, then an approximate match within the provider. Disabled with `SWITCHYARD_PRICE_LOOKUP=off`.

`pricing_table` always includes the `reference_model` and `cheap_model` named in `prices.json`, which the viewer uses for the "all on expensive" and "all on cheap" cards. See `README.md` for how those cards are calculated.

### 2.8 Configuration discovery and safety

The control API lets a browser pick a configuration. That needs care:

- **Path rules** (`config_path`, `listed_configs`): every path segment must match `[A-Za-z0-9][A-Za-z0-9_.-]*`, symlinks are rejected, depth is limited to 4, at most 500 files are listed, and `node_modules`, `__pycache__` and `site-packages` are skipped. Only `.toml` files inside the mounted `/configs` directory can be loaded.
- **Uploads** (`activate_upload`): the file content is sent in the request (limit 262,144 bytes) and is not written to the configs folder. It appears as `uploaded:<name>`.
- **Origin check** (`origin_allowed`): all POST endpoints of the control API require an `Origin` listed in `ALLOWED_ORIGINS` and the content type `application/json`. This blocks cross-site form posts from other web pages.
- **Secrets**: API keys are read from environment variables named in the TOML (`api_key_env`), never stored in the TOML. Records and the viewer never contain keys or full URLs with credentials.
- **Network exposure**: the model API on port 4000 has no authentication. It is not published to the host, so only containers on the Compose network can use it. Do not publish it without adding authentication.
- **Viewer page** (`send_viewer`): served with a strict Content-Security-Policy (`default-src 'none'`, inline script and style only, `connect-src 'self'`) and built with DOM calls instead of `innerHTML`.

### 2.9 Control API reference

All paths are under `/switchyard-api/` when going through nginx on port 5687.

| Method and path | Purpose |
|---|---|
| `GET /configs` | List the `.toml` files |
| `POST /start` | `{"config": "name.toml"}` or `{"filename": "x.toml", "content": "..."}`. Starts or switches the deployment |
| `POST /stop` | Stop routing |
| `GET /status` | Running state, config name, routes |
| `GET /stats` | Request and error counters per route since the last start |
| `GET /decisions` | Records of the selected experiment (`?experiment=`, `?limit=`, `?full=1`) |
| `GET /decision-calls?id=` | The classifier's calls for one decision |
| `POST /decisions/delete` | `{"ids": [...], "experiment": "..."}` |
| `GET /experiments`, `POST /experiments`, `/experiments/activate`, `/rename`, `/delete` | Manage experiments |
| `GET /pricing?models=a,b` | Prices for the viewer |
| `GET /viewer` | The decisions viewer page |

### 2.10 Tests

`switchyard-manager/test_manager.py` (51 tests) covers config validation and path safety, both engines, the tap rewrite and its fallback, call attribution, logging, experiments, price lookup and the pricing of the reference and cheap models. Run it with `python -m unittest test_manager` inside the `switchyard-manager` directory, using a virtual environment with `nemo-switchyard==0.4.0` (see `README.md`, section Development).

### 2.11 Design decisions and limits

- **Only `/v1/chat/completions`** (and `/v1/models`) is served. The OpenAI Responses API and the Anthropic API are not. Clients must speak Chat Completions (see 3.2).
- **Single-user demo.** One deployment at a time, no authentication on the model API, no persistence of the running configuration across a restart of the manager.
- **The native server is used as-is.** The manager does not interpret its routing logic. It only starts it, forwards to it and observes it from outside (header and tap). This keeps behaviour identical to upstream, at the cost that records of the native engine contain only what is visible from outside.
- **Records are previews.** Prompt and reply are cut at 600 characters, so logs stay small.

---

## 3. How n8n uses Switchyard

### 3.1 The idea

Switchyard speaks the OpenAI Chat Completions protocol, so **any n8n node that can call an OpenAI-compatible API can use it by changing the base URL**. The "model" you select is not a real model. It is the **route id** from the TOML. Switchyard then picks the real model.

```
n8n container ──► http://switchyard-manager:4000/v1/chat/completions   {"model": "classifier"}
                                   │
                                   └─► Switchyard picks nvidia/nemotron-3.5-lightning-30b-a3b or ...-ultra-550b-a55b
```

`switchyard-manager` is the Compose service name, so it resolves inside the Compose network. From your host, port 4000 is not reachable. Use `docker compose exec` to test (see 3.5).

The answer contains the real model in the `model` field and the token counts in `usage`, so a workflow can see which model answered.

### 3.2 Which n8n nodes work

| Node | How to point it at Switchyard | Status |
|---|---|---|
| **HTTP Request** | `POST http://switchyard-manager:4000/v1/chat/completions` with JSON body `{"model": "<route id>", "max_tokens": 1024, "messages": [...]}` | Verified here |
| **OpenAI** node, version **1.x** (the demo workflow uses 1.8), *Message a model* | Create an **OpenAI** credential: Base URL `http://switchyard-manager:4000/v1`, API key: any value (ignored). Select the model **By ID** = route id. Turn **Simplify Output** off to get `model` and `usage` | Verified here (this is the node in the demo workflow) |
| **AI Agent** with **OpenAI Chat Model** sub-node | Same credential, model by ID = route id. Tool definitions and tool calls are carried through unchanged by the passthrough and native engines | Verified here with the passthrough route; a request with a tool definition returned a proper `tool_calls` answer |
| OpenAI node, version **2.x** | Not supported: it uses the Responses API, which the manager does not serve | Do not use |

Practical notes:

- **Give reasoning models enough tokens.** The Nemotron models think before answering. With `max_tokens` below about 1024, the answer text can come back empty because the budget is used up by reasoning. The demo workflow sets 1024. The OpenAI v1 node sends `max_completion_tokens`, which works.
- **The API key field is ignored**, but n8n requires a non-empty value in the credential.
- **A route must be running.** If routing is stopped, the model API answers `503 Switchyard is stopped`. An unknown route id answers `404 Unknown model`.

### 3.3 The control panel inside the n8n editor

The Switchyard panel in the n8n editor is injected by this repository:

- `Dockerfile` builds an image from the official n8n image and runs `install-demo-button.cjs`. It copies `demo-switchyard-button.js` into the editor assets.
- The same `Dockerfile` sets `EXTERNAL_FRONTEND_HOOKS_URLS` so that n8n loads the script when the editor starts.
- The script calls `/switchyard-api/...` on the **same origin** (nginx on port 5687 forwards it to the manager's control port 8080). Same origin is also why the `Origin` check passes (`ALLOWED_ORIGINS` contains `localhost:5687` and `127.0.0.1:5687`).

The panel lets you: choose or upload a configuration, start and stop Switchyard, choose or create an experiment, and open the decisions viewer.

### 3.4 The demo workflow: ticket triage

`demo/ticket-triage.workflow.json`:

```
Webhook (POST /ticket)  ──►  Ask Switchyard (OpenAI node 1.8)  ──►  Respond to Webhook
```

- **Webhook** receives `{"ticket": "..."}`.
- **Ask Switchyard** is an OpenAI node with the Switchyard credential, model by ID `classifier`, a system prompt that asks for triage, and the ticket text as user message. Max tokens 1024, simplified output off.
- **Respond to Webhook** returns `{ "answer": ..., "answered_by": <real model>, "tokens": <usage> }`.

What happens for one ticket when the `classifier` route is running:

1. n8n sends the ticket to `switchyard-manager:4000` with `model = "classifier"`.
2. The manager forwards the request to the native Switchyard server.
3. Switchyard asks the local decision model (d3-mini) "capable or efficient?" through the tap, and compares the score with `cutoff = 0.35`.
4. The request goes to the lightning (cheap) or ultra (expensive) model.
5. The answer returns to n8n. The manager writes the record, including the classifier call, to the active experiment.

Setup and use of the workflow, including publishing it, are in `demo/README.md`.

### 3.5 Checking each layer yourself

```bash
# 1. Routes visible to n8n (run from inside the Compose network)
docker compose exec -T switchyard-manager python -c \
  "import urllib.request as u;print(u.urlopen('http://127.0.0.1:4000/v1/models').read().decode())"

# 2. Send a request exactly like n8n would
docker compose exec -T switchyard-manager python -c "
import json,urllib.request as u
r=u.Request('http://127.0.0.1:4000/v1/chat/completions',
 data=json.dumps({'model':'passthrough','max_tokens':64,'messages':[{'role':'user','content':'Say hi'}]}).encode(),
 headers={'Content-Type':'application/json'})
print(json.load(u.urlopen(r,timeout=100))['model'])"

# 3. See what was recorded
curl -s 'http://localhost:5687/switchyard-api/decisions?limit=3'
```

---

## 4. What Switchyard can do

Switchyard's job is **choosing a model per request**. The list below separates what was run in this repository from what the upstream documentation describes.

### 4.1 Route types

The 0.4.0 native server accepts these route types (taken from the error message of its parser):
`noop`, `random`, `passthrough`, `llm_classifier`, `stage_router`, `auto`, `composite`, `advisor`, `vgr`, `prefill_router`.

| Type | What it does | Status in this repo |
|---|---|---|
| `noop` | Answers with a fixed text without calling a model. For wiring tests | Verified here (config `configs/demo.toml`, built-in engine) |
| `passthrough` | Always uses one target | Verified here (built-in engine in `configs/nemotron-routes.toml`, native engine in `configs/switchyard.toml`) |
| `random` | Picks a target by weights (`weights`, optional `seed`). Useful for **A/B tests** and traffic splitting | Verified here: a route with two targets, weights `[1, 1]` and `seed = 7` picked ultra 6 times and lightning 2 times in 8 requests, and the records were stored in an experiment |
| `llm_classifier` | Asks a classifier (a decision model or an LLM) whether the request needs the strong or the weak target. Modes include `capability` (used here). `cutoff` sets the threshold, `fail_open` decides whether a failing classifier falls back to the strong target | Verified here with the local decision model `vllm-sr/d3-mini`. Calibrated with `demo/calibrate.py` |
| `auto` | Upstream: a ready-made routing policy with a `capable_target` and an `efficient_target` | Only checked that a configuration with an `auto` route loads and starts. No requests were sent through it |
| `stage_router` | Upstream: chooses the model by the stage of an agent session (for example planning versus tool execution) | Not tested here |
| `composite` | Upstream: combines several routes (for example one route per condition) | Not tested here |
| `advisor` | Upstream: a cheap model works and can ask a stronger model for advice | Not tested here |
| `vgr`, `prefill_router` | Upstream: further specialised routers (see the upstream schema) | Not tested here |

For the untested types the manager does start and forward to them in the same way as for `llm_classifier` (`needs_native_server` returns true), so they should work. Check against the upstream schema for the exact fields, because the documentation on `main` can differ from 0.4.0.

### 4.2 Targets and clients

Upstream describes (Upstream, not all verified here):

- **Client formats**: `openai_chat`, `openai_responses`, `anthropic_messages`. The server translates between the caller's Chat Completions request and the format of the chosen target, so one route can send some requests to an OpenAI-style endpoint and others to an Anthropic one. In this repository only `openai_chat` clients were used.
- **Target options**: for example a `system_prompt` added to the request, `extra_body` fields merged into the request (for example to switch a model's thinking mode), `reasoning_effort`, and removing body fields the target does not accept.
- **Reliability**: retries, fallback to another target on errors such as HTTP 429, and a cooldown for targets that keep failing.
- **Decision clients**: format `system_one` is what the d3-mini decision model speaks (Verified here). Other decision formats exist upstream.

### 4.3 What this means for an n8n user

| Goal | Route to use |
|---|---|
| Send easy tickets to a cheap model and hard ones to an expensive model | `llm_classifier` (the demo) |
| Compare two models on the same workflow | `random` with two targets, one experiment per run, compare costs and answers in the viewer |
| Test a workflow without spending tokens | `noop` |
| One stable endpoint in front of a model you may change later | `passthrough`, then change the target in the TOML |
| Run an agent with different models for different stages | `stage_router` (upstream, not tested here) |

Because the workflow only knows the route id, the models behind it can be changed by editing the TOML and restarting the route from the panel. **No workflow change is needed.**

### 4.4 Known gaps

- Routes that depend on **agent sessions** (`stage_router`, `advisor`) need information that a stateless call may not carry. Whether the n8n AI Agent node supplies it was not tested.
- **Streaming** is relayed correctly by the manager, but the n8n nodes used in the demo do not request it.
- **Responses and Anthropic client protocols** are not served by the manager, even though the native server could translate to such targets.
- The upstream documentation is the reference for field names. The `0.4.0` package is the version this repository runs on. Fields may differ.
