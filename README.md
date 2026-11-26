# n8n + Switchyard local test

The workflow editor shows a compact **Switchyard** button at the bottom right. Click it to open the configuration picker, server controls, status, and a link to the decisions viewer. The controls call a small manager through the same-origin proxy. The manager validates a selected TOML file and serves OpenAI Chat Completions itself on port 4000. A passthrough route asks libsy for that route's configured target, then the manager calls the model. The bundled `configs/demo.toml` is a noop route with no provider: it starts without an API key and answers with libsy's noop reply. Use a provider config to route model requests.

The proxy listens only on `127.0.0.1:5687` on the Docker host. The manager API is reachable through that local proxy and is intended for a single-user, local test. It does not use n8n's login as authorization; do not expose this stack publicly.

## Before running

On your Docker host, check which n8n image you have:

```sh
docker image ls --filter 'reference=n8nio/n8n*'
docker image ls --filter 'reference=docker.n8n.io/n8nio/n8n*'
docker ps -a --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
```

`compose.yaml` defaults to `n8nio/n8n:2.40.0`; set `N8N_BASE_IMAGE` to your existing exact n8n image/tag if different. Keep a backup of your n8n data before upgrading its base image.

Put your `.toml` file in `configs/`, for example `configs/my-routes.toml`. Config files must be regular `.toml` files in this folder or in its subfolders (up to four levels deep). Subfolder files appear in the picker as `folder/file.toml`. To pick configs from somewhere else, set `SWITCHYARD_CONFIGS_DIR` in `.env` to a parent folder on the Docker host (for example `/home/flo/projects`) and recreate the manager with `docker compose up -d --build switchyard-manager`. The manager can only see that folder (mounted read-only). Symlinks, hidden folders, and names with spaces or other unusual characters are not listed. The included `configs/nemotron-routes.toml` offers `switchyard/nemotron` and `switchyard/openai-mini` (OpenAI `gpt-4o-mini`). To use it, set `NVIDIA_API_KEY` and `OPENAI_API_KEY` in a local `.env` file alongside `compose.yaml`; Compose passes both keys to the manager. Do not commit credentials. Other provider environment variables can be added to the `switchyard-manager` service in `compose.yaml`.

After adding an API key to `.env` or changing `compose.yaml`, recreate the manager so it receives the updated environment:

```sh
docker compose up -d --force-recreate switchyard-manager
```

Then choose `nemotron-routes.toml` in the editor and click **Start Switchyard**. To call the OpenAI route from an n8n HTTP Request node, POST JSON to `http://switchyard-manager:4000/v1/chat/completions`:

```json
{"model":"switchyard/openai-mini","messages":[{"role":"user","content":"Reply with one short greeting."}],"max_tokens":64}
```

## Start

From this directory:

```sh
docker compose up --build -d
```

Open `http://localhost:5687`, create or open a workflow, and click the **Switchyard** button in the lower-right. Choose a TOML file from the list, or click **Choose file from this computer…** to pick a `.toml` from any folder in your browser's file dialog (the browser sends the file's text to the manager, so nothing needs to be mounted; it is shown as `uploaded:name.toml`), then click **Start Switchyard**. An uploaded file is not stored: it is replaced each time you start one and is gone after the manager restarts. Only upload configurations you trust, because a config chooses which URL receives the API key it names. The manager reports `Running: filename.toml` after the file loads. Configs with only `passthrough` and `noop` routes run in the manager itself. Configs with other route types (for example `llm_classifier`, or any `decision_clients`) run on Switchyard's native server (nemo-switchyard 0.4.0), which the manager starts and forwards `/v1/chat/completions` to; a config the native server rejects reports why. Starting a config always reloads the file and resets the totals. Choosing another file replaces the loaded configuration. **Stop** unloads it while leaving n8n and the manager running. Press Escape to close the controls.

Click **Open decisions viewer** to see every routed request in its own window (also available directly at `http://localhost:5687/switchyard-api/viewer`, so it can sit on a second screen). It shows each decision's time, route, selected model, status, latency, token usage, and a preview of the prompt and reply, and it refreshes every two seconds while **Live** is on.

- **Filter** by free text (prompt, reply, model, route, id), time range, status (all / OK / errors), and by clicking route or model chips. The cards and the "where requests went" bar always describe what is currently shown.
- **Sort** by clicking a column header. Click a row (or use `↑`/`↓` or `j`/`k`) to open its full prompt, reply, error, and raw JSON on the right.
- **Select** rows with the checkboxes, `Ctrl`/`Cmd`-click, `Shift`-click for a range, or `a` for all shown; then copy or download them as JSON or CSV. Without a selection the buttons export what is shown. **Delete** removes the selected decisions from the log (or, without a selection, all shown ones) after a confirmation; it cannot be undone. It calls `POST /decisions/delete` with `{"ids": [...outcome ids]}` and is protected like Start and Stop. Press `/` to search and `Esc` to close the detail pane or clear the selection.

- **Experiments:** decisions are stored per experiment, so separate runs (another cutoff, another config, a benchmark) stay apart. The **Experiment** picker at the top of the viewer lists them with their number of decisions; a dot marks the **active** one, which records new requests. **New** starts an experiment and makes it active, **Make active** switches recording to the experiment you are looking at, and **Rename** and **Delete experiment** do what they say (deleting removes its decisions for good). The viewer follows the active experiment until you pick another, and a notice says when you are looking at one that is not recording. The n8n panel has the same picker and a **New…** button. Everything else in the viewer (filters, export, **Delete**, costs) works on the experiment shown, and exports carry its id. The built-in **Default** experiment is the original log, so records from before experiments existed are in it; it cannot be renamed or deleted. A request is recorded in the experiment that was active when it arrived, even if you switch while it runs.

- **Decision model transparency:** for routes that ask a decision model (such as the `llm_classifier`), the table has a **Decision** column with its answer and confidence. The detail pane shows the probability for every choice and, for each call, the complete input sent to the decision model (the conversation, the question, the instructions, and the criteria text Switchyard adds) and its complete output (answers, confidence, token usage), each with a Copy button. JSON exports include these calls in full; CSV exports add the verdict columns.

- **Cost estimates:** the viewer shows an **Est. cost** column, a total in the summary, and a **Routing saved** card: what the same requests would have cost if every one had gone to the reference model (`reference_model` in `pricing/prices.json`), minus what they cost, the decision model included. Two more cards show the same requests run only on the expensive model (**All on expensive**, the reference model) and only on the cheap one (**All on cheap**, `cheap_model` in `pricing/prices.json`). Those two leave out the decision model, since a single model needs none. Costs are calculated in the browser from each request's token usage, so changing a price re-prices the whole history; nothing is stored in the log. The token counts are the `usage` that the model provider returns. Notices under the summary say how the numbers were made.

  Where a price comes from, in this order:
  1. **Your price file**, `pricing/prices.json` (mounted read-only; change the folder with `SWITCHYARD_PRICING_DIR`). List a model under `models` as `{"input": 0.15, "output": 0.60}`, in currency per `per_tokens` tokens (default 1,000,000). This always wins, so use it for your real contract rates.
  2. **Local models cost $0.** A model counts as local when the server it ran on is this machine or a private network: `localhost`, loopback and private IP addresses, `host.docker.internal`, `.local`/`.internal`/`.lan` names, and bare service names such as a Docker container (`decision-model`). Such requests get a green **local** tag, and the notices list them. Hardware and electricity are not included; give a local model a price in your price file if you want those counted.
  3. **The OpenRouter catalog.** The manager downloads OpenRouter's public model list (about 460 models with live prices, covering OpenAI, Anthropic, Google, NVIDIA, Meta, Mistral, DeepSeek, xAI, Qwen, and others), refreshes it daily, and keeps a copy in the `switchyard_logs` volume so it also works offline after the first download. Names are matched in this order: the exact catalog id (`openai/gpt-4o-mini`); the same name without its provider or with a different spelling or date (`gpt-4o-mini`, `claude-3-5-sonnet-20241022` ~ `anthropic/claude-3.5-sonnet`); and, as a last resort, a catalog name that your model id starts with (`nemotron-3.5-lightning-30b-a3b` ~ `nemotron-3.5-lightning`), which is shown with a **≈** and a warning. A name that is ambiguous between providers is not guessed. Set `SWITCHYARD_PRICE_LOOKUP=off` to disable the download.

  Limits: the catalog lists current models, so retired or very new ones, fine-tunes, and custom deployments may have no price (the notices name them; add them to your file). Catalog prices are what a paid provider lists, not necessarily what you pay, and they ignore batch, caching, and volume discounts. Reasoning tokens count, because providers bill them. A streamed answer has no cost unless the provider reports usage in the stream.

To capture these calls, the manager starts a small relay on `127.0.0.1` inside its container and, when it launches the native server, points each `decision_clients.*.endpoint` at that relay; the relay forwards the call unchanged to your real endpoint (including the `Authorization` header) and records both sides. Only the endpoint value in the temporary copy of your config changes, and the line numbers stay the same. Credentials and URL query strings are never logged. Bodies larger than 200,000 characters are cut. If a decision client is written in a form the manager can't rewrite (for example an inline table), the config still runs, but its calls are not shown.

The manager appends one JSON line per completed call to the log of the active experiment. The default experiment's log is `/data/routing.jsonl`, and every other experiment has `/data/experiments/<id>.jsonl`; `/data/experiments.json` lists the experiments and names the active one. All of it persists in the `switchyard_logs` Docker volume across manager restarts. A streaming call is recorded once its response finishes. Entries now also hold the latency, a prompt preview (the last user message, up to 600 characters), a reply preview, and token usage; entries written by older versions simply lack those columns. Prompts, replies, and the full decision model calls are stored in that log, so treat the volume as sensitive. `GET /decisions?limit=N` returns the newest N entries (default 20, at most 2000) with a short summary of each decision model call; add `&full=1` for the complete calls, or use `GET /decision-calls?id=<outcome id>` for one entry. Both take `&experiment=<id>` and read the active experiment without it.

The experiment API: `GET /experiments` lists them (`id`, `name`, `description`, `count`, `active`). `POST /experiments` with `{"name": "...", "description": "..."}` creates one and makes it active; `POST /experiments/activate`, `/experiments/rename` (`{"id", "name"}`) and `/experiments/delete` take an `id`. `POST /decisions/delete` accepts an `experiment` next to `ids`. Like Start and Stop, the POST calls need an allowed `Origin` and a JSON content type. For example:

```sh
curl -fsS -X POST http://localhost:5687/switchyard-api/experiments \
  -H 'Origin: http://localhost:5687' -H 'Content-Type: application/json' \
  -d '{"name": "cutoff 0.35", "description": "llm_classifier, cutoff 0.35"}'
```

Check the manager API or logs on the Docker host:

```sh
curl -fsS http://localhost:5687/switchyard-api/configs
curl -fsS http://localhost:5687/switchyard-api/status
curl -fsS http://localhost:5687/switchyard-api/decisions
curl -fsS http://localhost:5687/switchyard-api/experiments
curl -fsS http://localhost:5687/switchyard-api/stats
docker compose logs switchyard-manager
```

To stop Switchyard from a terminal without using the button:

```sh
curl -fsS -X POST http://localhost:5687/switchyard-api/stop \
  -H 'Origin: http://localhost:5687' \
  -H 'Content-Type: application/json' -d '{}'
```

To stop the stack, use `docker compose down`; your named n8n data volume remains. Do not add `-v` if you want to keep that data.

The manager's port 4000 is available to the other containers on the Compose network as `switchyard-manager:4000`, but is not published on the host. The image installs `nemo-switchyard` 0.4.0. This stack is a local test.

After modifying `demo-switchyard-button.js`, rebuild only the n8n image and recreate n8n and the proxy:

```sh
docker compose build n8n
docker compose up -d --force-recreate --no-deps n8n proxy
```

Refresh the workflow page with Ctrl+Shift+R to load the updated frontend script.

## Local decision model (d3-mini)

`configs/switchyard.toml` routes with an `llm_classifier`: a small local decision model (`vllm-sr/d3-mini`) decides per request whether the capable or the efficient Nemotron answers. The model runs as the optional `decision-model` service, which needs an NVIDIA GPU (about 22 GiB of GPU memory) and is not started by default:

```sh
docker compose --profile decision up -d --build decision-model
```

The first start downloads about 9 GB into the `decision_models` volume (around 20 minutes) and then loads the model; later starts take about a minute. The revision is pinned by `DECISION_MODEL_REVISION` in `compose.yaml`. The service is reachable inside the Compose network as `decision-model:8000` and requires the key `LOCAL_DECISION_API_KEY` (default `local`, set it in `.env` to change it). Without the service running, the classifier route fails open and answers with the strong target. The `cutoff` in the config is an uncalibrated example; adjust it using the decisions viewer.
# n8n-switchyard
