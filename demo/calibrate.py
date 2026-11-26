"""Calibrate the classifier cutoff on labelled tickets.

Sends each ticket to the decision model with the same instructions and criteria the live
classifier uses (read from configs/switchyard.toml), then sweeps the cutoff. A ticket is
routed to `capable` when P(capable) exceeds the cutoff, as Switchyard's documentation describes.

Run from the repository root, inside the Compose network so that `decision-model` resolves:

    docker run --rm --network n8n-switchyard_default -v "$PWD:/work" -w /work \
      -e LOCAL_DECISION_API_KEY="${LOCAL_DECISION_API_KEY:-local}" python:3.12-slim python demo/calibrate.py [ticket files...]

With no arguments it uses every demo/tickets*.jsonl file. The cutoff is chosen on the pooled set,
and each set's accuracy is reported separately, so no single set decides the cutoff.

Standard library only.
"""
import json
import os
import sys
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / 'configs' / 'switchyard.toml'

# The option descriptions Switchyard generates for the classifier question (copied from a live call).
CRITERIA = {
    'capable': 'Capable first: select the router configuration that starts with the more capable model '
               'and follows its configured routing policy for the rest of the task.',
    'efficient': 'Efficient first: select the router configuration that starts with the efficient model '
                 'and follows its configured routing policy for the rest of the task.',
}


def decision_endpoint(config):
    client = config['decision_clients']['local']
    return client['endpoint'], os.environ.get('LOCAL_DECISION_API_KEY') or 'local'  # 'local' is the compose default key


def p_capable(endpoint, key, instructions, text):
    body = {
        'model': 'local-classifier',
        'state': [{'role': 'user', 'content': [{'type': 'text', 'text': text}]}],
        'questions': {'route': {'type': 'choice', 'instructions': instructions, 'criteria': CRITERIA}},
    }
    request = urllib.request.Request(endpoint, data=json.dumps(body).encode(), method='POST', headers={
        'Content-Type': 'application/json', 'Authorization': f'Bearer {key}'})
    with urllib.request.urlopen(request, timeout=120) as response:
        answer = json.load(response)['answers']['route']
    return answer['probabilities']['capable']


def load_tickets(paths):
    items = []
    for path in paths:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            if line.strip():
                item = json.loads(line)
                item['set'] = Path(path).name
                items.append(item)
    return items


def main(argv):
    paths = argv or sorted(str(p) for p in (ROOT / 'demo').glob('tickets*.jsonl'))
    config = tomllib.loads(CONFIG.read_text(encoding='utf-8'))
    route = next(r for r in config['routes'].values() if r.get('type') == 'llm_classifier')
    instructions = route['decision']['instructions']
    configured = route['decision']['cutoff']
    endpoint, key = decision_endpoint(config)
    tickets = load_tickets(paths)

    scores = []
    for item in tickets:
        p = p_capable(endpoint, key, instructions, item['ticket'])
        scores.append((item, p))
        print(f"{item['set']:<22} {item['id']:>3}  {item['tier']:<9} P(capable)={p:.3f}  {item['ticket'][:60]}", flush=True)

    print(f"\nConfigured cutoff: {configured}")
    print(f"{'cutoff':>6}  {'accuracy':>8}  {'false capable':>13}  {'missed capable':>14}  {'routed capable':>14}")
    best = None
    for step in range(10, 96, 5):
        cutoff = step / 100
        wrong_up = sum(1 for item, p in scores if item['tier'] == 'efficient' and p > cutoff)
        missed = sum(1 for item, p in scores if item['tier'] == 'capable' and p <= cutoff)
        routed = sum(1 for _, p in scores if p > cutoff)
        accuracy = 1 - (wrong_up + missed) / len(scores)
        marker = '  <- configured' if abs(cutoff - configured) < 1e-9 else ''
        print(f"{cutoff:>6.2f}  {accuracy:>8.1%}  {wrong_up:>13}  {missed:>14}  {routed:>14}{marker}")
        if best is None or accuracy > best[1] + 1e-9:
            best = (cutoff, accuracy)
    print(f"\nBest pooled accuracy on {len(scores)} tickets: {best[1]:.1%} at cutoff {best[0]:.2f}"
          " (ties: the lowest cutoff wins; a small labelled set cannot separate cutoffs closely)")
    for name in sorted({item['set'] for item, _ in scores}):
        part = [(item, p) for item, p in scores if item['set'] == name]
        for cutoff in sorted({configured, round(best[0], 2)}):
            right = sum(1 for item, p in part if (item['tier'] == 'capable') == (p > cutoff))
            print(f"  {name:<22} at cutoff {cutoff:.2f}: {right}/{len(part)} correct ({right / len(part):.1%})")
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
