#!/usr/bin/env bash
# Copyright 2026 Lucy Lee
#
# Smoke run of this harness on public dev tasks, with the free Google AI Studio
# key (no Cloud billing) and the PLE kit's own evaluator (Harbor + Docker).
#
# Called by .github/workflows/ple-smoke.yml on a GitHub-hosted runner, and
# runnable on any Linux machine that has Docker and uv:
#
#   HF_TOKEN=... GEMINI_API_KEY=... TASKS=wind-diaphragm-shear \
#     MODEL_API=gemini/gemini-3.5-flash-lite MAX_STEPS=30 bash scripts/smoke_run.sh
#
# Environment:
#   HF_TOKEN        read token with access to google/physical-engineerings-last-exam
#   GEMINI_API_KEY  free AI Studio key (only for gemini/<model> runs)
#   TASKS           comma-separated dev task ids (checks-graded ones)
#   MODEL_API       model_api for this run, e.g. gemini/gemini-3.5-flash-lite
#   MAX_STEPS       model turns per task before the harness asks for its summary
#   RUN_SECONDS     wall-clock cap; on expiry Harbor is asked to cancel
#   KIT_COMMIT      google-research/ple commit the evaluator is taken from
#   ENTRY           harness checkout to evaluate (default: the script's parent repo)
#
# The dev tasks are downloaded from the gated Hugging Face dataset at run time;
# nothing from the dataset is committed to this repository.

set -euo pipefail

TASKS="${TASKS:-wind-diaphragm-shear,seismic-diaphragm-shear}"
# The free AI Studio tier gives a flash model only 20 requests a day (money
# measured 2026-09/2026-12: flash-lite 500, flash 20), which one task spends in
# minutes; flash-lite is the model a free key can actually run a dev task on.
MODEL_API="${MODEL_API:-gemini/gemini-3.5-flash-lite}"
MAX_STEPS="${MAX_STEPS:-30}"
# 1 restores the v1 turn cadence; v2 (the default) injects nothing between
# model calls, so an A/B leaves this unset for v2 and sets 1 for v1.
HARNESS_PROTOCOL="${HARNESS_PROTOCOL:-1}"
export HARNESS_PROTOCOL
RUN_SECONDS="${RUN_SECONDS:-9000}"
KIT_COMMIT="${KIT_COMMIT:-5cf736f8b6e6f28eea71cae52de0c3bedaa88fa2}"
WORK="${RUNNER_TEMP:-$(mktemp -d)}"
OUT="$WORK/out"
ENTRY="${ENTRY:-$(cd "$(dirname "$0")/.." && pwd)}"
LOG="$OUT/eval.log"
export TASKS MODEL_API MAX_STEPS RUN_SECONDS KIT_COMMIT WORK

mkdir -p "$OUT"
echo "entry: $ENTRY"
echo "tasks: $TASKS | model_api: $MODEL_API | max_steps: $MAX_STEPS | protocol: $HARNESS_PROTOCOL | kit: $KIT_COMMIT"

missing=""
[ -n "${HF_TOKEN:-}" ] || missing="$missing HF_TOKEN"
case "$MODEL_API" in
  gemini/*) [ -n "${GEMINI_API_KEY:-}" ] || missing="$missing GEMINI_API_KEY" ;;
esac
if [ -n "$missing" ]; then
  echo "missing environment:$missing" >&2
  echo "Add them as repository secrets (Settings > Secrets and variables > Actions)." >&2
  exit 1
fi
echo "keys present (values not printed)"

# A hosted runner has plenty of disk (the current ubuntu-latest image shows
# ~90 GB free), so nothing is deleted here: an earlier version pruned the tool
# cache and took `uv` with it. Only dangling Docker images go.
if command -v docker >/dev/null; then
  df -h / | tail -1
  sudo docker image prune -af >/dev/null 2>&1 || true
  df -h / | tail -1
fi

# uv comes from astral-sh/setup-uv in Actions, but the step's own record is what
# matters here: find it wherever it landed, and install it if it is missing.
if ! command -v uv >/dev/null; then
  for d in "$HOME/.local/bin" /opt/hostedtoolcache/*/*/x64/bin /usr/local/bin; do
    if [ -x "$d/uv" ]; then export PATH="$d:$PATH"; break; fi
  done
fi
if ! command -v uv >/dev/null; then
  echo "uv not on PATH; installing it into ~/.local/bin"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
  if [ -n "${GITHUB_PATH:-}" ]; then echo "$HOME/.local/bin" >> "$GITHUB_PATH"; fi
fi
if ! command -v uv >/dev/null; then
  echo "uv is not installed and could not be installed" >&2
  exit 1
fi
echo "uv: $(uv --version)"

if ! command -v harbor >/dev/null && [ ! -x "$HOME/.local/bin/harbor" ]; then
  uv tool install "harbor==0.20.0" --with websockets
  export PATH="$HOME/.local/bin:$PATH"
  if [ -n "${GITHUB_PATH:-}" ]; then echo "$HOME/.local/bin" >> "$GITHUB_PATH"; fi
fi
echo "harbor: $(command -v harbor)"

KIT="$WORK/ple"
rm -rf "$KIT"
git clone --quiet --filter=blob:none https://github.com/google-research/ple.git "$KIT"
git -C "$KIT" checkout --quiet "$KIT_COMMIT"
echo "kit: $(git -C "$KIT" log --oneline -1)"
(cd "$KIT" && uv sync --quiet)

# The committed entry declares a google-cloud model for submission. A local run
# on the free AI Studio key names gemini/<model> instead, and gets the step
# budget; both edits stay on this machine.
python3 - "$ENTRY/submission.yaml" <<'PY'
import os, pathlib, sys
p = pathlib.Path(sys.argv[1])
lines = [f"model_api: {os.environ['MODEL_API'].strip()}"
         if l.startswith("model_api:") else l
         for l in p.read_text().splitlines()]
s = "\n".join(l for l in lines if not l.startswith("  MAX_STEPS:")) + "\n"
steps = os.environ.get("MAX_STEPS", "").strip()
extra = ""
if steps:
    extra += f'\n  MAX_STEPS: "{steps}"'
protocol = os.environ.get("HARNESS_PROTOCOL", "").strip()
if protocol:
    extra += f'\n  HARNESS_PROTOCOL: "{protocol}"'
if extra:
    s = s.replace('env:\n  LOG_LEVEL: "info"',
                  'env:\n  LOG_LEVEL: "info"' + extra)
p.write_text(s)
print(s, end="")
PY

set +e
timeout --signal=TERM --kill-after=300 "$RUN_SECONDS" \
  "$KIT/.venv/bin/python" "$KIT/eval/run.py" "$ENTRY" \
    --tasks "$TASKS" --trials 1 --attempts 1 --out "$OUT/run" 2>&1 | tee "$LOG"
code=${PIPESTATUS[0]}
set -e
echo "eval/run.py exited $code"
if [ -n "${GITHUB_OUTPUT:-}" ]; then echo "exit_code=$code" >> "$GITHUB_OUTPUT"; fi

# A summary for the Actions run page, and the same table on stdout.
python3 - "$OUT" "$code" <<'PY' | tee "${GITHUB_STEP_SUMMARY:-/dev/null}"
import json, os, pathlib, sys
out, code = pathlib.Path(sys.argv[1]), sys.argv[2]
print("## PLE smoke run")
for k in ("TASKS", "MODEL_API", "MAX_STEPS", "HARNESS_PROTOCOL", "KIT_COMMIT"):
    print(f"- {k}: `{os.environ.get(k, '')}`")
print(f"- eval/run.py exit code: {code}")
print()
p = out / "run/results.json"
if not p.exists():
    print("no results.json yet; tail of eval.log:")
    print("```")
    log = out / "eval.log"
    if log.exists():
        print("\n".join(log.read_text(errors="replace").splitlines()[-60:]))
    print("```")
    raise SystemExit(0)
d = json.loads(p.read_text())
rows = d.get("tasks") or d.get("results") or []
if isinstance(rows, dict):
    rows = [{"task": k, **(v if isinstance(v, dict) else {"status": v})}
            for k, v in rows.items()]
print("| task | status | score |")
print("|---|---|---|")
for t in rows:
    if isinstance(t, dict):
        print(f"| {t.get('task') or t.get('id')} | {t.get('status')} | "
              f"{t.get('score', t.get('reward'))} |")
for k in ("mean", "tasks_revision", "model", "harness"):
    if k in d:
        print(f"\n- {k}: {d[k]}")
PY

exit 0
