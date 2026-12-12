# ple-harness

An agent harness for [Google - Agent Harness on Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam).

The harness is a WebSocket server that receives a task, drives a language model
through tool calls (shell, file read/write, and the task's local MCP servers),
and returns a final message. `artifacts/` in this repository holds what the
harness produced on the public dev set and is graded separately.

## Layout

| Path | Purpose |
|---|---|
| `submission.yaml` | Leaderboard name, model, build and serve commands |
| `serve.py` | Agent loop and tool definitions |
| `taskbridge.py` | Serve protocol implementation (from the official kit, Apache-2.0) |
| `requirements.txt` | Pinned `openai` and `websockets` dependencies |
| `scripts/smoke_run.sh` | Smoke run on two checks-graded dev tasks (Harbor + Docker, free AI Studio key) |
| `artifacts/` | Dev-set outputs exported by `eval/run.py` |

## Local checks

```bash
uv run python -m kit validate  .
uv run python -m kit artifacts .
```

## Smoke run

`scripts/smoke_run.sh` runs two checks-graded dev tasks (`wind-diaphragm-shear`,
`seismic-diaphragm-shear`) through the kit's own evaluator — Harbor + Docker, the
same graders as the leaderboard — on a free Google AI Studio key, and prints a
per-task score table. The dev tasks come from the gated Hugging Face dataset at
run time; nothing from the dataset is committed here.

```bash
HF_TOKEN=... GEMINI_API_KEY=... bash scripts/smoke_run.sh
```

It needs Docker and `uv`, and the variables listed at the top of the script
(`TASKS`, `MODEL_API`, `MAX_STEPS`, `RUN_SECONDS`, `KIT_COMMIT`). GitHub Actions
calls it from `.github/workflows/ple-smoke.yml`, which supplies `HF_TOKEN` and
`GEMINI_API_KEY` from repository secrets and keeps the run output as an
artifact.

## License

Apache License 2.0. See [LICENSE](LICENSE).
