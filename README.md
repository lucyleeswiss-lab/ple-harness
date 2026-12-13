# ple-harness

An agent harness for [Google - Agent Harness on Physical-Engineering's Last Exam](https://www.kaggle.com/competitions/physical-engineerings-last-exam).

The harness is a WebSocket server that receives a task, drives a language model
through tool calls (shell, file read/write, the deliverable contract, the corpus
index, the one-call document extractor, the archive audit, and the task's local
MCP servers), and returns a final message. `artifacts/` in
this repository holds what the harness produced on the public dev set and is
graded separately.

## How a run is steered

A task is graded on the files on disk when the run ends, so v2 gives the model
the shape of the hand-over up front and then stays out of its way:

* the system prompt is a short guide - read the statement, run
  `package_contract` once, map the corpus, extract binary files in one call,
  build from one script, check the archive after every build, register every
  requirement it satisfied;
* the tools below answer on demand, in one result, and the model decides when
  to ask;
* nothing is injected between model calls. The one unasked act is the floor
  archive written from `templates/` if the run is about to end with nothing on
  disk, which costs no model turn because it happens after the last call.

The v1 cadence - milestone messages at turns 5, 8, 40 and 60, a register staged
at turn 30, a first-draft deadline at 46 and an injected audit from 56 - is kept
behind `HARNESS_PROTOCOL=1`, because it is worth measuring and it should not be
the default. It measured badly:

| run | harness | wind | seismic | mean |
|---|---|---|---|---|
| 3 | sample loop, 30 turns | 0.000 | 0.000 | 0.000 |
| 4 | sample loop, 120 turns | 0.067 | 0.153 | **0.110** |
| 5 | v1: early build, audits every 6 from 24 | 0.000 | 0.000 | 0.000 |
| 6 | v1.1: + staged register | 0.000 | 0.136 | 0.068 |
| 7 | v1.2: analysis first | 0.000 | 0.059 | 0.029 |
| 8 | v1.3 | 0.000 | 0.059 | 0.029 (daily quota ran out mid-run) |

On `gemini-3.1-flash-lite` the v1.3 harness scored 0.041 (run 9) and 0.029
(run 10). No configuration beat run 4, which injected nothing: on 51 turns the
model satisfied 16 of the 36 families, where run 5 in 102 turns satisfied 4,
because every audit message sent it back to re-run the same build script.

What every run after 4 exposed is not the cadence but the last five turns:
schedules built there carried invented catalogue codes (the deck then cannot be
priced and the objective credit is zero), one-page calculation packages, a
drawing with two of its seven layers, a register of five rows against sixteen
satisfied families, and columns that repeat one value in every row. That is what
v2 attacks, and it attacks it on demand:

| Loss in run 4 | v2's answer |
|---|---|
| a package built blind in the last five turns | `package_contract` returns every file, worksheet, column and layer in one call, first |
| a 1-page PDF and a 2-layer DXF against a 4-page, 7-layer submittal | the contract carries the template's layers and the criteria' subjects; `submission_check --checklist` grades against it after each build |
| 11 satisfied families unregistered | `submission_check --register` audits each row's document, clause and numbers against the corpus and names the flagged rows |
| six turns retried on the IFC model alone | `doc_extract --ifc` returns every panel, opening and elevation with the millimetre value in feet beside it |
| constant columns that cannot pass the re-analysis | the audit names the column and the row count it is constant over |

## Tools

| Tool | What it gives the model |
|---|---|
| `bash` | a command in the task container (120 s) |
| `read_file` / `write_file` | one file, in or out |
| `package_contract` | the deliverable contract, read off the statement, `templates/` and the submittal specification in one call: files, worksheet names and columns, drawing layers, register columns, the calculation package's sheet size and page count; writes `output/checklist.json` |
| `submission_check` | mechanical audit of the archive: files, worksheets, header columns, row and case coverage, blank cells, columns that repeat one value, PDF pages and page size, drawing layers that carry no entity, totals that do not add up, codes no document names; `--checklist` grades the archive against the contract, `--register` audits every register row's document, clause and numbers against the corpus. Issues are repeated at the top of the report |
| `corpus_index` | the document corpus: `list` documents, `clauses` (numbered clauses and the numbers each states), `register` (a draft clause register TSV in document/clause/requirement/value/units/items), `values` (which clauses state the numbers you used) |
| `doc_extract` | one document in one call: `--ifc` entities with their property sets and each opening with the wall it voids (millimetres shown in feet and inches), `--pdf` text by page or only the lines matching `--grep`, `--xlsx` every sheet with its rows, `--dxf` layers, entities per layer, polylines and text |

None of them knows any task's engineering. They report what is in the files, and
the model does the judgement. The IFC reader is a plain STEP parser, so it gives
the same answer with or without `ifcopenshell`.

## Layout

| Path | Purpose |
|---|---|
| `submission.yaml` | Leaderboard name, model, build and serve commands |
| `serve.py` | Agent loop, protocol, tool definitions, context management |
| `taskbridge.py` | Serve protocol implementation (from the official kit, Apache-2.0) |
| `tools/submission_check.py` | The archive audit (run inside the task container) |
| `tools/corpus_index.py` | Corpus index and register draft (run inside the task container) |
| `tools/package_contract.py` | The deliverable contract and `output/checklist.json` |
| `tools/doc_extract.py` | One-call reader for IFC, PDF, XLSX, DXF, CSV, DOCX, text |
| `tools/skeleton_zip.py` | The floor archive written from `templates/` |
| `tests/test_serve.py` | Local tests: fake container, real audit, index, contract and extractor, the v2 lean loop, the v1 cadence, compaction |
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
| `RESULT_CHARS` | characters a tool result keeps before its middle is cut (default 20000, the value run 4 scored with) |
| `MAX_OUTPUT_TOKENS` | output cap per model call (default 32000) |
| `REASONING_EFFORT` | overrides the effort taken from the model name |
| `HARNESS_PROTOCOL` | `1` turns the v1 cadence back on (milestones, register staging, injected audits, first-draft deadline). Default `0`: the loop injects nothing and the tools answer on demand |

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
