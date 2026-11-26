"""End-to-end benchmark of the ticket triage workflow.

Sends the labelled tickets through the n8n webhook (so the whole path is measured: n8n, the OpenAI
node, Switchyard, the decision model and the answering model) and reports:

  - routing accuracy against the labels (efficient -> lightning, capable -> ultra)
  - latency per tier
  - token use and estimated cost, compared with sending every ticket to the capable model

The baseline reuses the measured token counts and prices them at the reference model, the same
estimate the decisions viewer uses for "Routing saved". Prices come from the manager's /pricing API.

Run from the repository root on the host (Switchyard must be started and the workflow active):

    python3 demo/benchmark.py                      # clear-cut set, 24 tickets
    python3 demo/benchmark.py --limit 6            # quick smoke test
    python3 demo/benchmark.py demo/tickets*.jsonl  # every set
    python3 demo/benchmark.py --workers 4 --json results.json
    python3 demo/benchmark.py --experiment "cutoff 0.35"   # record this run in a new experiment

With --experiment the run starts a new experiment first, so its decisions are stored apart from
earlier runs and can be opened, compared and deleted in the decisions viewer. The new experiment
stays the active one afterwards; switch back in the viewer or the n8n panel.

Standard library only.
"""
import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETS = [ROOT / 'demo' / 'tickets.jsonl']


def load_tickets(paths):
    items = []
    for path in paths:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            if line.strip():
                item = json.loads(line)
                item['set'] = Path(path).name
                items.append(item)
    return items


def get_json(url, timeout=30):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.load(response)


def post_json(url, body, origin):
    """POST to the manager's control API, which only accepts its own origin. Returns the JSON answer or exits."""
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method='POST',
                                     headers={'Content-Type': 'application/json', 'Origin': origin})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            detail = json.load(error).get('details') or error.reason
        except ValueError:
            detail = error.reason
        sys.exit(f'The manager refused the request ({error.code}): {detail}')
    except (urllib.error.URLError, ValueError) as error:
        sys.exit(f'Cannot reach the manager: {error}')


def ask(webhook, text, timeout):
    """One ticket through the workflow. Returns a result dict; never raises."""
    request = urllib.request.Request(webhook, data=json.dumps({'ticket': text}).encode(), method='POST',
                                     headers={'Content-Type': 'application/json'})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.load(response)
        return {'ok': True, 'seconds': time.monotonic() - started, 'model': body.get('answered_by'),
                'usage': body.get('tokens') or {}, 'answer': body.get('answer') or ''}
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        return {'ok': False, 'seconds': time.monotonic() - started, 'error': str(error)}


def price_of(prices, model):
    entry = prices.get(model) or {}
    return entry.get('input'), entry.get('output')


def cost(usage, price_in, price_out, per_tokens):
    if price_in is None or price_out is None:
        return None
    return (usage.get('prompt_tokens', 0) * price_in + usage.get('completion_tokens', 0) * price_out) / per_tokens


def pct(part, whole):
    return f'{100 * part / whole:.0f}%' if whole else 'n/a'


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('files', nargs='*', type=Path, help='ticket files (default: demo/tickets.jsonl)')
    parser.add_argument('--base', default='http://localhost:5687', help='n8n and manager base URL')
    parser.add_argument('--webhook', help='full webhook URL (default: <base>/webhook/ticket)')
    parser.add_argument('--workers', type=int, default=3, help='parallel requests (default 3)')
    parser.add_argument('--limit', type=int, help='only the first N tickets, alternating tiers')
    parser.add_argument('--timeout', type=int, default=240, help='seconds per request (default 240)')
    parser.add_argument('--experiment', help='start a new experiment with this name and record the run in it')
    parser.add_argument('--description', help='a note stored with the new experiment, such as the setting under test')
    parser.add_argument('--json', type=Path, help='also write the per-ticket results to this file')
    args = parser.parse_args()

    tickets = load_tickets(args.files or DEFAULT_SETS)
    if args.limit:
        by_tier = {}
        for ticket in tickets:
            by_tier.setdefault(ticket['tier'], []).append(ticket)
        mixed = [t for pair in zip(*by_tier.values()) for t in pair]
        tickets = mixed[:args.limit]
    webhook = args.webhook or f'{args.base}/webhook/ticket'

    try:
        status = get_json(f'{args.base}/switchyard-api/status')
    except (urllib.error.URLError, ValueError) as error:
        sys.exit(f'Cannot reach the manager at {args.base}: {error}')
    if not status.get('running'):
        sys.exit('Switchyard is not running. Start a configuration first (see demo/README.md).')

    if args.description and not args.experiment:
        sys.exit('--description needs --experiment')
    if args.experiment:
        created = post_json(f'{args.base}/switchyard-api/experiments',
                            {'name': args.experiment, 'description': args.description}, args.base)
        print(f'Experiment "{args.experiment}" started (id {created["created"]}); it is now the active experiment')

    print(f'{len(tickets)} tickets via {webhook}, config {status.get("config")}, {args.workers} workers')
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda t: ask(webhook, t['ticket'], args.timeout), tickets))
    wall = time.monotonic() - started

    reference = get_json(f'{args.base}/switchyard-api/pricing').get('reference_model')
    models = {r['model'] for r in results if r['ok'] and r.get('model')} | {reference}
    pricing = get_json(f'{args.base}/switchyard-api/pricing?models=' + ','.join(sorted(m for m in models if m)))
    prices, per_tokens = pricing['models'], pricing.get('per_tokens', 1_000_000)
    ref_in, ref_out = price_of(prices, reference)

    rows = []
    for ticket, result in zip(tickets, results):
        row = {'id': ticket['id'], 'set': ticket['set'], 'label': ticket['tier'], **result}
        if result['ok']:
            # The reference model is the capable tier; everything else counts as the efficient tier.
            row['routed'] = 'capable' if result.get('model') == reference else 'efficient'
            row['correct'] = row['routed'] == ticket['tier']
            row['cost'] = cost(result['usage'], *price_of(prices, result['model']), per_tokens)
            row['baseline'] = cost(result['usage'], ref_in, ref_out, per_tokens)
        rows.append(row)

    done = [r for r in rows if r['ok']]
    print(f'\nCompleted {len(done)} of {len(rows)} in {wall:.0f}s wall time')
    for r in rows:
        if not r['ok']:
            print(f'  ticket {r["id"]} ({r["set"]}) failed: {r["error"]}')
    if not done:
        sys.exit(1)

    print('\nRouting against the labels')
    print(f'  {"label":<10}{"tickets":>8}{"to capable":>12}{"to efficient":>14}{"correct":>9}')
    for label in ('efficient', 'capable'):
        group = [r for r in done if r['label'] == label]
        if group:
            to_capable = sum(r['routed'] == 'capable' for r in group)
            print(f'  {label:<10}{len(group):>8}{to_capable:>12}{len(group) - to_capable:>14}'
                  f'{pct(sum(r["correct"] for r in group), len(group)):>9}')
    print(f'  overall accuracy {pct(sum(r["correct"] for r in done), len(done))}')
    wrong = [r for r in done if not r['correct']]
    for r in wrong:
        print(f'  misrouted: ticket {r["id"]} ({r["set"]}) labelled {r["label"]}, went to {r["routed"]}')

    print('\nLatency (seconds, includes the decision model call)')
    for routed in ('efficient', 'capable'):
        times = [r['seconds'] for r in done if r['routed'] == routed]
        if times:
            print(f'  answered by {routed:<10} n={len(times):<3} median {statistics.median(times):5.1f}  '
                  f'max {max(times):5.1f}')

    tokens = sum(r['usage'].get('total_tokens', 0) for r in done)
    print(f'\nTokens: {tokens:,} in total, '
          f'{sum(r["usage"].get("completion_tokens", 0) for r in done):,} generated')

    priced = [r for r in done if r['cost'] is not None and r['baseline'] is not None]
    if priced and len(priced) == len(done):
        actual = sum(r['cost'] for r in priced)
        baseline = sum(r['baseline'] for r in priced)
        saved = baseline - actual
        print(f'\nEstimated cost ({pricing.get("currency", "USD")}, prices from {pricing["lookup"]["source"]} '
              'or overrides)')
        everything = f'everything on {reference.split("/")[-1]}'
        width = max(len(everything), 24) + 2
        print(f'  {"with Switchyard routing":<{width}}{actual:.5f}')
        print(f'  {everything:<{width}}{baseline:.5f}')
        print(f'  {"saved":<{width}}{saved:.5f} ({pct(saved, baseline)})')
        print('  The baseline reuses the measured token counts, so it is an estimate, not a second run.')
    else:
        print('\nCost estimate skipped: a price is missing for one of the models (see pricing/prices.json).')

    if args.json:
        args.json.write_text(json.dumps({'config': status.get('config'), 'wall_seconds': wall, 'results': rows},
                                        indent=2), encoding='utf-8')
        print(f'\nPer-ticket results written to {args.json}')


if __name__ == '__main__':
    main()
