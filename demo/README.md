# Support ticket triage demo

A generic support inbox. Each ticket goes to the `classifier` model in Switchyard, which sends routine questions to the efficient model and hard analysis to the capable one. The viewer shows where each ticket went and what it cost.

## Files

- `tickets.jsonl`: 24 labelled tickets, 12 routine (`efficient`) and 12 hard (`capable`).
- `calibrate.py`: scores every ticket with the decision model and sweeps the cutoff. Run it again when the ticket domain changes.
- `ticket-triage.workflow.json`: an importable n8n workflow. Webhook, then an OpenAI node that points at Switchyard, then the answer returned to the caller.
- `switchyard.credential.json`: the n8n OpenAI credential the workflow uses. Its Base URL is `http://switchyard-manager:4000/v1` instead of the OpenAI API. Switchyard ignores the API key.

## Setup

Run everything from the repository root. The main [README](../README.md) explains how to start the stack and the decision model; this demo needs both, an `NVIDIA_API_KEY` in `.env`, and the Switchyard configuration `switchyard.toml` loaded.

1. Start the stack and the decision model, and load the configuration:

   ```sh
   docker compose --profile decision up -d --build
   curl -fsS -X POST http://localhost:5687/switchyard-api/start \
     -H 'Origin: http://localhost:5687' -H 'Content-Type: application/json' \
     -d '{"config":"switchyard.toml"}'
   ```

   The first start downloads the decision model, which takes a while; wait until `docker compose ps` shows `decision-model` as `healthy`.

2. Import the credential first, then the workflow, and publish the workflow (the workflow id is `SwitchyardTriage1`):

   ```sh
   docker compose cp demo/switchyard.credential.json n8n:/tmp/cred.json
   docker compose cp demo/ticket-triage.workflow.json n8n:/tmp/wf.json
   docker compose exec -T n8n n8n import:credentials --input=/tmp/cred.json
   docker compose exec -T n8n n8n import:workflow --input=/tmp/wf.json
   docker compose exec -T n8n n8n update:workflow --id=SwitchyardTriage1 --active=true
   docker compose restart n8n
   ```

   Importing a workflow always leaves it unpublished, so repeat the last two commands after every import. Instead of them you can open the workflow in n8n and click **Publish**. The production URL is `http://localhost:5687/webhook/ticket`.

   The workflow uses the OpenAI node with node version 1.8 (Message a model), which calls `/v1/chat/completions`. Node version 2 and later use the Responses API, which Switchyard does not serve. To use the node in a new workflow, create an OpenAI credential with Base URL `http://switchyard-manager:4000/v1`, set the model to `classifier`, and turn **Simplify Output** off so the reply includes `model` and `usage`. Set **Maximum Number of Tokens** to at least 1024, because the reasoning models can return empty content with less.

3. Check the calibration (optional, about 15 seconds):

   ```sh
   docker run --rm --network n8n-switchyard_default -v "$PWD:/work" -w /work \
     -e LOCAL_DECISION_API_KEY="${LOCAL_DECISION_API_KEY:-local}" \
     python:3.12-slim python demo/calibrate.py
   ```

   The key is `local` unless you set `LOCAL_DECISION_API_KEY` in your shell; keep it equal to the value in `.env`.

## Benchmark

`benchmark.py` sends the labelled tickets through the n8n webhook, so it measures the whole path. It needs Switchyard started with `switchyard.toml` and the workflow active. It runs on the host and uses only the Python standard library.

```sh
python3 demo/benchmark.py --limit 6           # quick check, about 45 seconds
python3 demo/benchmark.py                     # the 24 clear-cut tickets, a few minutes
python3 demo/benchmark.py demo/tickets*.jsonl # all 40 tickets, including the borderline set
python3 demo/benchmark.py --workers 4 --json results.json
python3 demo/benchmark.py --experiment "cutoff 0.35" --description "llm_classifier, cutoff 0.35"
```

With `--experiment` the run starts a new experiment first (the name must be new), so its decisions are stored apart from earlier runs. Open the decisions viewer and pick it in the **Experiment** picker to look at it, compare it with another run, or delete it. The new experiment stays the active one afterwards, so later requests are recorded in it until you switch in the viewer or the n8n panel. Without the flag, a run is recorded in whichever experiment is active.

It reports routing accuracy against the labels, median and maximum latency per tier, token use, and the estimated cost with routing against sending everything to the capable model. The baseline reuses the measured token counts and prices them at the reference model, so it is an estimate and not a second run. Each request also appears in the decisions viewer.

## Demo script

Send one routine and one hard ticket, then open the decisions viewer.

```sh
curl -s -X POST http://localhost:5687/webhook/ticket -H 'Content-Type: application/json' \
  -d '{"ticket": "How do I cancel my subscription at the end of the billing period?"}'

curl -s -X POST http://localhost:5687/webhook/ticket -H 'Content-Type: application/json' \
  -d '{"ticket": "Our p99 latency doubled after we enabled the new cache. Explain why and what to change."}'
```

Each response shows `answered_by`, which is the model that actually answered. The routine ticket should answer in a few seconds with the lightning model. The hard one takes about 15 to 30 seconds with the 550B model. In the viewer, point out the **Decision** column, the probability bars in the detail pane, the **Routing saved** card, and the **local** tag on the decision model call.

## Notes

- `max_tokens` is 1024 on purpose. With the reasoning models, a small budget (300 tokens) returns empty answers because the reasoning uses the whole budget.
- The cutoff is 0.35 (`configs/switchyard.toml`), chosen by pooled accuracy over all 40 tickets. Results at that cutoff: 100% on the 24 clear-cut tickets and 75% on the 16 borderline ones, 90% pooled. The old value of 0.6 misrouted 5 of the 12 hard clear-cut tickets.
- Known weakness: vague requests that need analysis, such as "Why is the dashboard so slow?", score low and go to the efficient model. The borderline set shows this.
- All tickets were written for this demo and labelled by hand, and the borderline labels are a judgement call. Calibration shows the setup behaves sensibly, not how it will perform on your real tickets.
