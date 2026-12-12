# ple-harness

An agent harness for [Google - Agent Harness on Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam).

The harness is a WebSocket server that receives a task, drives a language model
through tool calls (shell, file read/write, the corpus index, the archive audit,
and the task's local MCP servers), and returns a final message. `artifacts/` in
this repository holds what the harness produced on the public dev set and is
graded separately.

## How a run is steered

A task is graded on the file that is on disk when the run ends, so the loop does
not rely on the model to remember the hand-over. Every turn the harness counts
itself, and on the turns below it speaks, whether or not the model would have:

| Turn | What the harness does |
|---|---|
| 5 | `corpus_index` before reading: index the documents, note each parameter with the clause that sets it |
| 8 | a `templates/` file fixes the schema: its sheet names, columns and JSON keys are required |
| 30 | **register staged**: `corpus_index --register` writes `register_draft.tsv` quoting real clauses; the model files those rows in the workbook |
| 40 | **the archive is due**: a complete `output/submission.zip`, rough numbers included, from one re-runnable build script |
| 46 | if turn 46 arrives with no archive, reminders start; at 52 the harness writes a skeleton from `templates/` |
| 56, then every 12 | **harness audit** of the archive, as a message; a gap the last audit already named is called out as unfixed |
| 60 | work the audit loop: rebuild, check, fix the largest gap |

The cadence is deliberately late and sparse: runs 5-7 measured that an early
build with frequent audits turns a lite model into a polisher of a thin package
(0.000, 0.068, 0.029 against run 4's 0.110). Context compaction is off and tool
results clip at 20,000 characters for the same reason — run 4, the best score so
far, ran that way.

## Tools

| Tool | What it gives the model |
|---|---|
| `bash` | a command in the task container (120 s) |
| `read_file` / `write_file` | one file, in or out |
| `submission_check` | mechanical audit of the archive: files, worksheets, header columns, row and case coverage, blank cells, columns that repeat one value, PDF pages and page size, drawing layers that carry no entity, totals that do not add up; with `checklist` it grades the model's own assertions |
| `corpus_index` | the document corpus: `list` documents, `clauses` (numbered clauses and the numbers each states), `register` (a draft clause register TSV in document/clause/requirement/value/units/items), `values` (which clauses state the numbers you used) |

Neither of the last two knows any task's engineering. They report what is in the
files, and the model does the judgement.

## Layout

| Path | Purpose |
|---|---|
| `submission.yaml` | Leaderboard name, model, build and serve commands |
| `serve.py` | Agent loop, protocol, tool definitions, context management |
| `taskbridge.py` | Serve protocol implementation (from the official kit, Apache-2.0) |
| `tools/submission_check.py` | The archive audit (run inside the task container) |
| `tools/corpus_index.py` | Corpus index and register draft (run inside the task container) |
| `tools/skeleton_zip.py` | The floor archive written from `templates/` |
| `tests/test_serve.py` | Local tests: fake container, real audit and index, milestones, compaction |
| `tests/rehearse_dev.py` | Rehearsal of the whole loop against a real model on a local dev task |
| `scripts/smoke_run.sh` | Smoke run on checks-graded dev tasks (Harbor + Docker, free AI Studio key) |
| `requirements.txt` | Pinned `openai` and `websockets` dependencies |
| `artifacts/` | Dev-set outputs exported by `eval/run.py` |

## Local checks

```bash
uv run python -m kit validate  .
uv run python -m kit artifacts .
python3 -m py_compile serve.py tools/*.py tests/*.py
python3 tests/test_serve.py
```

`tests/test_serve.py` needs `openpyxl`, `pymupdf` and `ezdxf` (the audit's own
dependencies) but no Docker: the task container is a temporary folder.

## Environment

| Variable | Effect |
|---|---|
| `MODEL_NAME` | set by the evaluator |
| `MAX_STEPS` | model turns per task before the wrap-up starts (0: no budget) |
| `RESULT_CHARS` | characters a tool result keeps before its middle is cut (default 8000) |
| `MAX_OUTPUT_TOKENS` | output cap per model call (default 32000) |
| `REASONING_EFFORT` | overrides the effort taken from the model name |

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
