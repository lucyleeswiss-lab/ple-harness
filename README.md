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
| `artifacts/` | Dev-set outputs exported by `eval/run.py` |

## Local checks

```bash
uv run python -m kit validate  .
uv run python -m kit artifacts .
```

## License

Apache License 2.0. See [LICENSE](LICENSE).
