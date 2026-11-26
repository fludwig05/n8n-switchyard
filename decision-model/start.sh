#!/bin/bash
# Download the pinned d3-mini revision once (kept in the /models volume), then serve it.
set -euo pipefail

REPO="${DECISION_MODEL_REPO:-vllm-sr/d3-mini}"
REVISION="${DECISION_MODEL_REVISION:?DECISION_MODEL_REVISION must be set}"
DIR="/models/${REPO//\//__}-${REVISION}"

if [ ! -f "$DIR/.complete" ]; then
  echo "Downloading ${REPO}@${REVISION} (about 9 GB, first start only)..."
  python3 - "$REPO" "$REVISION" "$DIR" <<'PY'
import sys
from huggingface_hub import snapshot_download

repo, revision, target = sys.argv[1:4]
snapshot_download(repo, revision=revision, local_dir=target)
PY
  touch "$DIR/.complete"
fi

cd "$DIR"
# DECISION_API_KEY (set in compose) makes the server require "Authorization: Bearer <key>".
exec python3 d3_server.py --model "$DIR" --name "${DECISION_MODEL_NAME:-vllm-sr/d3-mini}" \
  --host 0.0.0.0 --port 8000 ${DECISION_SERVER_ARGS:-}
