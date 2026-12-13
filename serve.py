# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A working harness: one model, a guide, and a loop that keeps a package on disk.

The model gets the task and seven tools that act in the task container (bash,
read a file, write a file, audit the archive, index the document corpus, read a
deliverable contract off the task, and extract a binary file in one call). Each
tool call runs there and its result goes back to the model, until the model
answers without calling a tool.

v2 keeps the loop out of the model's way. Run 4, the best measured run (0.110),
was the sample loop with nothing injected; every later run that spent turns on a
milestone, a staged register or an audit did worse, because the model answered
the harness instead of doing the engineering. So the interventions - the turn
milestones, the staged register, the audit messages and the first-draft deadline
- are OFF by default (`HARNESS_PROTOCOL=1` restores the v1 cadence), and what is
left is on demand:

  * `package_contract` reads the deliverable schema off the statement, the
    templates and the specification in one call and writes output/checklist.json;
  * `submission_check` grades the archive against that contract and audits the
    register against the corpus, whenever the model asks;
  * `corpus_index` and `doc_extract` answer a whole document in one result.

The one thing the harness still does unasked is write a skeleton archive if the
run is about to end with nothing on disk, because a run that ends with no file
scores zero and the skeleton costs the model no turn: it is written after the
last model call, never between two of them.
"""

import asyncio
import json
import os
import re
import shlex

import openai
import taskbridge

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.environ["MODEL_NAME"]
# The model's highest reasoning level: max for Claude, GLM, GPT-6 and
# DeepSeek-V4, high for the others (Gemini refuses max). REASONING_EFFORT
# overrides it.
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS) else "high"
)
WRAP_UP_SEC = 240  # ask for the summary this long before the time limit
# Optional budget of model turns per task before the same wrap-up starts, for
# smoke runs and cost-controlled experiments (0 or unset: no budget).
MAX_STEPS = int(os.environ.get("MAX_STEPS") or "0")
WRAP_UP = {
    "role": "user",
    "content": "Time is almost up. Stop and reply with your summary.",
}
# A longer tool result loses its middle. A task dump is mostly read twice for
# two different lines, so keep the head and the tail and let the model narrow
# the next call.
# Run 4, which still holds the best score, ran with the sample's 20,000: a task
# document is read for many numbers at once, and a clipped result sends the model
# back for the same file. Measure before cutting this.
RESULT_CHARS = int(os.environ.get("RESULT_CHARS") or "20000")
# Seconds between retries once the SDK's own quick retries are exhausted.
RETRY_WAITS = (5, 15, 30, 60, 120)
# How endpoints word a 400 saying the conversation no longer fits the context
# window: Claude, OpenAI and vLLM, Gemini, xAI.
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
CUT_KEEP = 400  # characters an old tool result keeps once the context is cut
# times in a row an empty or cut-off reply gets a "continue" before the run
# stops
MAX_NUDGES = 3
# lower it for a small context window
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
# Claude caches a prompt prefix only when marked with cache_control. Each call
# marks the system prompt and the latest message (using 2 of Claude's 4 cache
# breakpoints) so each turn reads the prior conversation from cache. Other
# providers cache automatically without markers.
CACHE_MARK = "claude" in MODEL.lower()

# The evaluator sets OPENAI_BASE_URL and OPENAI_API_KEY for every model.
# The SDK handles quick retries; recover() handles longer backoffs. Because
# calls are non-streaming, a max-effort response can take over 15 minutes
# before any bytes arrive, so the timeout matches the egress proxy's 30-minute
# idle limit.
client = openai.AsyncOpenAI(max_retries=5, timeout=1800)


# ------------------------------------------------------------------ protocol
# Turn numbers at which the harness says something on its own. They are turn
# counts, not seconds: a turn is one model call and one round of tools.
MILESTONES = (
    (5, "Milestone (turn 5): map the corpus with `corpus_index` (mode 'list'), "
        "then read the documents that set the numbers you need in full - the index "
        "is a map, not the text, and a design built from headings alone comes out "
        "thin. Keep `notes.md`: each parameter, and the document and clause that "
        "sets it."),
    (8, "Milestone (turn 8): a template file in `templates/` fixes the schema: its "
        "sheet names, column headers and JSON keys are required, not suggestions."),
    (40, "Milestone (turn 40): the analysis is what earns the score, and the "
         "archive is due now. Build a COMPLETE `output/submission.zip` from the "
         "analysis you have, with one build script you can re-run. From here the "
         "archive must always exist and always be the newest you can make it."),
    (60, "Milestone (turn 60): work the audit: rebuild, check, fix the largest "
         "gap, repeat. A satisfied requirement that is not registered earns "
         "nothing."),
)
# The turn-numbered protocol: a milestone message at a fixed turn, a staged
# register, an injected audit, a first-draft deadline. It is OFF by default.
# Measured on the two checks tasks with the free gemini-3.5-flash-lite: run 4,
# with nothing injected, scored 0.110; runs 5-10, each with some form of the
# protocol, scored 0.000-0.068. The messages cost model turns the engineering
# needed more. `HARNESS_PROTOCOL=1` restores the v1 cadence for reference; the
# tools and the guide prompt are identical either way.
PROTOCOL = os.environ.get("HARNESS_PROTOCOL", "0") != "0"
DRAFT_TURN = 46        # a complete archive must exist by this turn
DRAFT_GRACE = 6        # turns of reminders before the harness writes a skeleton
REGISTER_TURN = 30     # the harness stages a draft clause register for the model
AUDIT_EVERY = 12       # turns between harness-run audits of the archive
AUDIT_START = 56       # first audit turn
COMPACT_EVERY = 0      # turns between context cuts (0: never; run 4 never cut)
KEEP_FULL = 8          # most recent tool results left intact by a context cut
SKELETON = os.path.join(HERE, "tools", "skeleton_zip.py")
HARNESS_SCRIPTS = {
    "check": os.path.join(HERE, "tools", "submission_check.py"),
    "index": os.path.join(HERE, "tools", "corpus_index.py"),
    "contract": os.path.join(HERE, "tools", "package_contract.py"),
    "extract": os.path.join(HERE, "tools", "doc_extract.py"),
}
TOOLS_DIR = "/tmp/ple-harness"

SYSTEM = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. Read the task and the files it points to before you start. Compute with \
code, not by hand. Write each deliverable exactly where and in the format the task asks, then open it again to check \
it. When you are done, reply without calling a tool: a short summary of each deliverable, where it is, and the key \
results.

This task is graded on the files on disk when the run ends, so work like this:
1. `package_contract` once, before anything else: it reads the statement, `templates/` and the submittal \
specification and returns the contract - every deliverable file, every worksheet and column, every drawing layer, \
the calculation package's subjects, the register's columns - and writes `output/checklist.json`.
2. `corpus_index` to map the documents and the numbers they set: mode 'list', then 'clauses' with `doc`, and \
'values' for the numbers you use. Keep `notes.md`: each parameter with the document and clause that sets it.
3. `doc_extract` for every binary document instead of writing a parser: `--ifc` gives panels, openings and \
elevations with the millimetre values already beside the feet, `--pdf` the text (or only the lines matching \
`--grep`), `--xlsx` every sheet with its rows, `--dxf` layers, polylines and text. One call answers what several \
attempts would.
4. Build every deliverable from one re-runnable script that writes `output/submission.zip`. Every number in a \
schedule is computed for its own row: a column with the same value in every row is a placeholder, and a reported \
quantity that does not follow from your own model will not survive the re-analysis.
5. After every build call the `submission_check` tool (it reads `output/checklist.json` and audits the register \
against the corpus), then fix the first issue it reports before adding anything new. It shows what the archive actually contains - \
missing files, worksheets, columns or layers, blank cells, constant columns, case coverage, page count, totals that \
do not add up - and audits each register row's document, clause and numbers against the corpus.
6. Register every requirement you satisfied: one row each, with the document and clause that imposes it, the value \
it sets and the items it binds. A satisfied requirement that is not registered earns nothing; a row citing a \
superseded revision or another building's study is a wrong row, and a register below 0.60 precision is void.

Available Python: numpy, scipy, openpyxl, ezdxf, reportlab, pdfplumber, pymupdf, python-docx, ifcopenshell. pandas \
is not installed. A missing deliverable scores zero; an imperfect complete package earns partial credit."""


def tool(name, description, required=(), **params):
  """Builds an OpenAI function-tool definition dictionary.

  Args:
    name: Tool function name.
    description: Human-readable tool description.
    required: Names of parameters the model must send.
    **params: Parameter names mapped to their JSON Schema type strings, or to a
      (type, description) pair.

  Returns:
    An OpenAI function-tool specification dictionary.
  """
  properties = {}
  for key, spec in params.items():
    properties[key] = {"type": spec} if isinstance(spec, str) else {
        "type": spec[0], "description": spec[1]}
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": [k for k in required],
          },
      },
  }


TOOLS = [
    tool(
        "bash",
        "Run a bash command (120 s limit) and return its exit code and output.",
        required=("command",),
        command="string",
    ),
    tool("read_file", "Read a text file.", required=("path",), path="string"),
    tool(
        "write_file",
        "Create or overwrite a file; parent folders are created.",
        required=("path", "content"),
        path="string",
        content="string",
    ),
    tool(
        "submission_check",
        "Audit the deliverable archive and report what it actually contains: files, worksheets, header columns, "
        "row and case coverage, blank cells, columns that repeat one value, PDF pages and page size, drawing layers "
        "that carry no entity, totals that do not add up. Run it after every build. With `checklist` it also grades "
        "your own output/checklist.json assertions - missing worksheets, columns, layers and pages - and with "
        "`register` it audits each constraint-register row's document, clause and numbers against the corpus.",
        zip=("string", "archive to audit; default: the deliverable named in the task"),
        checklist=("string", "path to a checklist JSON; default output/checklist.json when it exists"),
        register=("boolean", "audit the constraint register rows against the corpus (default true)"),
        max_chars=("integer", "output budget, default 4000"),
    ),
    tool(
        "corpus_index",
        "Index the task's document corpus: documents, numbered clauses, and the numbers each clause states. "
        "mode 'list' = documents only; 'clauses' = numbered clauses (filter with `doc` or `grep`); "
        "'register' = draft a clause register TSV in the columns a register asks for; "
        "'values' = name the clauses that state the numbers you pass.",
        mode=("string", "list | clauses | register | values"),
        doc=("string", "only documents whose path or title contains this text"),
        grep=("string", "only clauses matching this regular expression"),
        values=("string", "comma-separated numbers, for mode 'values'"),
        root=("string", "task folder; default: the folder holding the deliverable"),
        max_chars=("integer", "output budget, default 5000"),
    ),
    tool(
        "package_contract",
        "Read the deliverable contract off the task in one call and write output/checklist.json: every deliverable "
        "file, each workbook's sheet names and column headings (from templates/), the drawing's required layers, "
        "the register's columns, and the calculation package's sheet size and page count. Run it once, first; then "
        "`submission_check --checklist` grades the archive against the same contract.",
        root=("string", "task folder; default: the folder holding the deliverable"),
        max_chars=("integer", "output budget, default 6000"),
    ),
    tool(
        "doc_extract",
        "Read one project document in one call. --ifc: entities with their property sets, each opening with the wall "
        "it voids (millimetre values shown in feet beside them). --pdf: text by page, or only the lines matching "
        "--grep. --xlsx: every worksheet with its rows. --dxf: layers, entities per layer, polylines with vertices, "
        "text. --csv and --docx likewise.",
        required=("file",),
        file=("string", "path of the document inside the container"),
        mode=("string", "ifc | pdf | xlsx | dxf | csv | docx; default: from the extension"),
        grep=("string", "pdf: only lines matching this regular expression"),
        pages=("string", "pdf: comma-separated page numbers (1-based)"),
        sheet=("string", "xlsx: only worksheets whose name contains this text"),
        max_chars=("integer", "output budget, default 7000"),
    ),
]


def clip(text):
  """Truncates `text` in the middle if it exceeds `RESULT_CHARS` characters.

  Args:
    text: Tool output string to clip.

  Returns:
    The original string if within `RESULT_CHARS`, or a middle-truncated string.
  """
  if len(text) <= RESULT_CHARS:
    return text
  half = RESULT_CHARS // 2
  return (
      f"{text[:half]}\n[... {len(text) - RESULT_CHARS} characters cut; narrow the"
      f" next call (head, grep, sed -n) ...]\n{text[-half:]}"
  )


def marked(messages):
  """Returns the messages a model call sends.

  For Claude, this is a copy whose system prompt and newest message carry
  `cache_control`. The stored conversation stays as it is, so each turn marks
  its own newest message.

  Args:
    messages: The conversation so far, in OpenAI chat format.

  Returns:
    `messages` itself for other models, or the marked copy for Claude.
  """
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


# ------------------------------------------------------------------ the archive
DELIVERABLE = re.compile(r"(/[^\s'\"`]*?/output/[A-Za-z0-9_.\-]+\.zip)")


class Task:
  """What the harness knows about the task on disk: folder and deliverable."""

  def __init__(self, session):
    self.session = session
    m = DELIVERABLE.search(session.instruction or "")
    self.zip = m.group(1) if m else None
    self.root = os.path.dirname(os.path.dirname(self.zip)) if self.zip else None
    if not self.root:
      m = re.search(r"`?(/[^\s'\"`]+?)`? (?:there|is where)", session.instruction or "")
      self.root = m.group(1) if m else None

  async def resolve(self):
    """Finds the deliverable and its task folder if the instruction was vague."""
    if self.zip and self.root:
      return self
    out = await self.session.exec(
        f"ls -1d {self.session.workdir}/*/output/{os.path.basename(self.zip or 'submission.zip')}"
        " 2>/dev/null | head -3")
    if out["exit_code"] == 0 and out["output"].strip():
      self.zip = out["output"].strip().splitlines()[0]
      self.root = os.path.dirname(os.path.dirname(self.zip))
    return self

  async def state(self):
    """Returns (exists, bytes, mtime) of the deliverable archive."""
    if not self.zip:
      await self.resolve()
    if not self.zip:
      return False, 0, 0
    out = await self.session.exec(
        f"stat -c '%s %Y' {shlex.quote(self.zip)} 2>/dev/null || echo missing")
    text = out["output"].strip()
    if text.startswith("missing") or not text:
      return False, 0, 0
    try:
      size, mtime = text.split()[:2]
      return True, int(size), int(mtime)
    except ValueError:
      return False, 0, 0


async def install(session, name):
  """Writes one of this repository's helper scripts into the container once."""
  dest = f"{TOOLS_DIR}/{name}.py"
  if getattr(session, "_installed", None) is None:
    session._installed = set()
    await session.exec(f"mkdir -p {TOOLS_DIR}")
  if dest not in session._installed:
    with open(HARNESS_SCRIPTS[name], encoding="utf-8") as f:
      await session.write_file(dest, f.read())
    session._installed.add(dest)
  return dest


async def run_helper(session, name, args):
  """Runs a helper script in the container with already-formed arguments."""
  dest = await install(session, name)
  cmd = " ".join(["python3", shlex.quote(dest)] + [shlex.quote(a) for a in args])
  result = await session.exec(cmd)
  return f"exit code {result['exit_code']}\n{result['output']}"


async def check(session, task, zip_path=None, checklist=None, register=True, max_chars=4000):
  """Audits the archive and returns the report."""
  await task.resolve()
  target = zip_path or task.zip
  if not target:
    return "error: no deliverable archive is named in the task"
  args = ["--zip", target, "--max-chars", str(max_chars)]
  if checklist:
    args += ["--checklist", checklist]
  elif task.root:
    # the contract package_contract wrote; submission_check skips it if absent
    args += ["--checklist", f"{task.root}/output/checklist.json"]
  if register:
    args.append("--register")
  if task.root:
    # a code the corpus never names cannot be priced: the deck cost comes out as
    # infinity and the objective credit is zero (runs 5, 6 and 9 all lost wind
    # this way)
    args += ["--corpus", task.root]
  return await run_helper(session, "check", args)


async def stage_register(session, task):
  """Drafts a clause register from the corpus and leaves it in the task folder.

  Returns the row count, or 0 when there is nothing to stage. The draft quotes
  the clauses it cites, so it is safe to file as far as it goes; the model adds
  the rows for the values its own design used.
  """
  await task.resolve()
  if not task.root:
    return 0
  out = f"{task.root}/register_draft.tsv"
  report = await run_helper(session, "index", [
      "--register", "--root", task.root, "--out", out, "--max-chars", "600"])
  m = re.search(r"draft register: (\d+) row", report)
  rows = int(m.group(1)) if m else 0
  session.register_rows = rows
  return rows


async def ensure_skeleton(session, task):
  """Writes a skeleton archive from the task's own templates, once.

  Returns a one-line note for the model, or "" when nothing was written.
  """
  await task.resolve()
  if not task.zip or not task.root:
    return ""
  await session.exec(f"mkdir -p {TOOLS_DIR}")
  exists, _, _ = await task.state()
  if exists:
    return ""
  await session.write_file(SKELETON_DEST, open(SKELETON, encoding="utf-8").read())
  result = await session.exec(
      f"python3 {shlex.quote(SKELETON_DEST)} --root {shlex.quote(task.root)}"
      f" --zip {shlex.quote(task.zip)}")
  note = (result["output"] or "").strip()[:600]
  await session.log(f"skeleton archive: {note}")
  return note


SKELETON_DEST = f"{TOOLS_DIR}/skeleton_zip.py"


# ------------------------------------------------------------------ tool calls
async def run_tool(session, task, fn):
  """Executes a single tool call in the task container and returns its output.

  Rewrites `fn["arguments"]` as canonical JSON (or `"{}"` if invalid) so the
  conversation history remains valid for strict endpoints. Any tool failure is
  returned as an error string for the model.

  Args:
    session: Active `taskbridge.Session` connected to the task container.
    task: The `Task` this session is working on.
    fn: Function-call dictionary containing `name` and `arguments`.

  Returns:
    The clipped tool output or error string to send back to the model.
  """
  name = fn["name"]
  try:
    args = json.loads(fn["arguments"] or "{}")
    if not isinstance(args, dict):
      raise TypeError("not a JSON object")
    fn["arguments"] = json.dumps(args, allow_nan=False)
  except (TypeError, ValueError) as exc:
    fn["arguments"] = "{}"
    return (
        f"error: the arguments are not a JSON object ({exc}); send the call"
        " again"
    )
  try:
    if name == "bash":
      result = await session.exec(args["command"])
      return clip(f"exit code {result['exit_code']}\n{result['output']}")
    if name == "read_file":
      return clip(
          (await session.read_file(args["path"])).decode("utf-8", "replace")
      )
    if name == "write_file":
      return (
          f"wrote {await session.write_file(args['path'], args['content'])}"
          f" bytes to {args['path']}"
      )
    if name == "submission_check":
      return clip(await check(
          session, task,
          zip_path=args.get("zip"),
          checklist=args.get("checklist"),
          register=bool(args["register"]) if "register" in args else True,
          max_chars=int(args.get("max_chars") or 4000),
      ))
    if name == "corpus_index":
      await task.resolve()
      mode = (args.get("mode") or "clauses").lower()
      flag = {"list": "--list", "register": "--register",
              "clauses": "--clauses"}.get(mode)
      argv = [flag] if flag else []  # 'values' carries its own option below
      root = args.get("root") or task.root or session.workdir
      argv += ["--root", root, "--max-chars", str(int(args.get("max_chars") or 5000))]
      if args.get("doc"):
        argv += ["--doc", args["doc"]]
      if args.get("grep"):
        argv += ["--grep", args["grep"]]
      if args.get("values"):
        argv += ["--values", args["values"]]
      return clip(await run_helper(session, "index", argv))
    if name == "package_contract":
      await task.resolve()
      root = args.get("root") or task.root or session.workdir
      argv = ["--root", root,
              "--max-chars", str(int(args.get("max_chars") or 6000))]
      if task.root:
        argv += ["--out", f"{task.root}/output/checklist.json"]
      return clip(await run_helper(session, "contract", argv))
    if name == "doc_extract":
      argv = ["--file", args["file"],
              "--max-chars", str(int(args.get("max_chars") or 7000))]
      for key in ("mode", "grep", "pages", "sheet"):
        if args.get(key):
          argv += [f"--{key}", str(args[key])]
      return clip(await run_helper(session, "extract", argv))
    return f"error: there is no tool named {name}"
  # ValueError: content with an unpaired surrogate
  except (taskbridge.TaskError, KeyError, ValueError) as exc:
    return f"error: {type(exc).__name__}: {exc}"


# ------------------------------------------------------------------ the loop
def compact(messages):
  """Shortens old tool results so the conversation stops growing.

  The newest `KEEP_FULL` tool results stay whole; older ones keep their head and
  a note that the tool can be run again. Truncating a result never changes what
  the model may do, only what it can re-read for free.

  Args:
    messages: The conversation, modified in place.
  """
  idx = [i for i, m in enumerate(messages)
         if m.get("role") == "tool" and len(m.get("content") or "") > CUT_KEEP]
  for i in idx[:-KEEP_FULL] if len(idx) > KEEP_FULL else []:
    messages[i]["content"] = (
        messages[i]["content"][:CUT_KEEP]
        + "\n[... older result shortened; run the tool again for the rest]"
    )


async def after_turn(session, task, messages, turns):
  """The harness's own turns: milestones, audits, the first-draft deadline."""
  if not PROTOCOL:
    return
  for at, text in MILESTONES:
    if turns == at:
      messages.append({"role": "user", "content": text})
  if turns == REGISTER_TURN:
    rows = await stage_register(session, task)
    if rows:
      messages.append({
          "role": "user",
          "content": (f"The harness wrote `register_draft.tsv` in your task folder: {rows} row(s), "
                      "each quoting a clause that exists in a document of this corpus, in the "
                      "columns document, clause, requirement, value, units, items. Your build "
                      "script must write those rows into the register workbook (only the ones "
                      "that bind this package), then add a row for every parameter your design "
                      "used: `corpus_index` mode 'values' names the clause that states it. A "
                      "requirement you satisfied but did not register earns nothing."),
      })
  if COMPACT_EVERY and turns % COMPACT_EVERY == 0:
    compact(messages)
  exists, size, mtime = await task.state()
  if not exists and turns >= DRAFT_TURN:
    if turns >= DRAFT_TURN + DRAFT_GRACE:
      note = await ensure_skeleton(session, task)
      if note:
        messages.append({
            "role": "user",
            "content": ("The harness wrote a skeleton archive from the task's templates because "
                        f"none existed at turn {turns}: {note}. Improve it in place - it is a "
                        "floor, not an answer."),
        })
        return
    messages.append({
        "role": "user",
        "content": (f"There is no deliverable archive at {task.zip} and turn {turns} is past the "
                    "draft deadline. Build it this turn from what you already know, then keep "
                    "improving it."),
    })
    return
  if not exists or turns < AUDIT_START:
    return
  if turns % AUDIT_EVERY == 0:
    report = await check(session, task, max_chars=2200)
    gaps = [l.strip() for l in report.splitlines() if l.strip().startswith(("!", "FAIL"))]
    previous = getattr(session, "last_gaps", set())
    repeated = sum(1 for g in gaps if g in previous)
    session.last_gaps = set(gaps)
    lead = ""
    reg = re.search(r"\[Register\] (\d+) data row", report)
    staged = getattr(session, "register_rows", 0)
    if reg is None:
      lead += ("The archive has no register sheet named 'Register'. "
               "Every requirement you satisfied counts only when it is registered.\n")
    elif staged and int(reg.group(1)) < staged:
      lead += (f"The register has {reg.group(1)} rows; the draft in your folder quotes {staged} "
               "clauses that bind this package. File them in the workbook.\n")
    if repeated:
      lead += (f"{repeated} of these {len(gaps)} gaps are the ones the last audit already named. "
              "Rebuilding unchanged is not a fix: the gap is in what your build script writes.\n")
    messages.append({
        "role": "user",
        "content": (f"Harness audit of {task.zip} at turn {turns} ({size // 1024} KiB):\n"
                    f"{lead}{report}\n\nFix the first failure, rebuild, and check again."),
    })


async def recover(session, messages, exc, waits, until):
  """Handles a failed model call and returns whether to retry.

  On a 400 context-overflow error, shortens the oldest tool results. On a rate
  limit, server error, or connection drop, sleeps for the next interval in
  `RETRY_WAITS` (capped at the wrap-up deadline). Errors are logged rather than
  added to the conversation.

  Args:
    session: Active `taskbridge.Session` for the task.
    messages: The conversation, shortened in place when the context is full.
    exc: The `openai.APIError` the call raised.
    waits: Iterator over the remaining intervals in `RETRY_WAITS`.
    until: Seconds before the time limit at which the wrap-up starts.

  Returns:
    `True` to retry the call, `False` to re-raise.
  """
  status = getattr(exc, "status_code", None)  # None: no HTTP answer
  if status == 400 and CONTEXT_FULL.search(str(exc)):
    return await shorten(session, messages)
  wait = next(waits, None)
  if wait is None or not (
      status is None or status in (408, 409, 429) or status >= 500
  ):
    return False
  left = session.time_left()
  if left is not None and left > until:
    wait = min(wait, left - until)
  await session.log(
      f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s"
  )
  await asyncio.sleep(wait)
  return True


async def shorten(session, messages):
  """Truncates the older half of long tool results to `CUT_KEEP` characters.

  Repeated calls truncate progressively newer results. Claude's thinking blocks
  are kept intact because each block's signature is self-contained and Claude
  rejects tool loops if the latest assistant turn loses its thinking block.

  Args:
    session: Active `taskbridge.Session` for the task.
    messages: The conversation, modified in place.

  Returns:
    Whether any tool result was truncated.
  """
  long = [
      n
      for n, m in enumerate(messages)
      if m["role"] == "tool" and len(m["content"]) > 2 * CUT_KEEP
  ]
  if not long:
    return False
  cut = long[: max(1, len(long) // 2)]
  for n in cut:
    messages[n]["content"] = (
        messages[n]["content"][:CUT_KEEP]
        + "\n[... cut to save context; run the tool again if needed]"
    )
  await session.log(f"context full: cut {len(cut)} old tool results")
  return True


async def solve(session):
  """Runs the tool-calling loop on `session` until completion.

  Args:
    session: Active `taskbridge.Session` for the task.

  Returns:
    The final summary message from the model.
  """
  task = Task(session)
  messages = [
      {"role": "system", "content": SYSTEM.format(workdir=session.workdir)},
      {"role": "user", "content": session.instruction},
  ]
  # head: the start of an answer cut off at the output limit
  nudges, head, waits, turns = 0, "", iter(RETRY_WAITS), 0
  while True:
    left = session.time_left()  # None when the task has no time limit
    wrap_up = (MAX_STEPS > 0 and turns >= MAX_STEPS) or (
        left is not None and left < WRAP_UP_SEC
    )
    if wrap_up and messages[-1:] != [WRAP_UP]:  # asked once, also on a retry
      messages.append(dict(WRAP_UP))
    try:  # a call still running when the wrap-up starts is stopped
      reply = await asyncio.wait_for(
          client.chat.completions.create(
              model=MODEL,
              messages=marked(messages),
              tools=TOOLS,
              tool_choice="none" if wrap_up else "auto",
              reasoning_effort=EFFORT,
              max_completion_tokens=MAX_OUTPUT_TOKENS,
          ),
          None if left is None or wrap_up else left - WRAP_UP_SEC,
      )
    except asyncio.TimeoutError:
      continue
    except openai.APIError as exc:
      if await recover(session, messages, exc, waits, WRAP_UP_SEC):
        continue
      if getattr(exc, "status_code", None) == 429:
        # The day's request quota is gone, so no retry inside this task can
        # succeed: end here and let the grader score what is already on disk
        # instead of failing the run with nothing.
        await session.log("rate limit reached; ending with the deliverables on disk")
        await ensure_skeleton(session, task)
        return session.final_message or (
            "Stopped early: the model's daily request quota ran out. The"
            " deliverables already written are the result of this run."
        )
      raise
    waits = iter(RETRY_WAITS)
    turns += 1
    if reply.usage:
      details = getattr(reply.usage, "prompt_tokens_details", None)
      await session.usage(
          MODEL,
          reply.usage.prompt_tokens,
          reply.usage.completion_tokens,
          getattr(details, "cached_tokens", 0) or 0,
      )
    message, cut = (
        reply.choices[0].message,
        reply.choices[0].finish_reason == "length",
    )
    text = head + (message.content or "")
    if text:
      # what taskbridge sends if the time runs out first
      session.final_message = text
    # Send the message back as the endpoint returned it: Gemini refuses a tool
    # call that comes back without its thought signature, which is one of the
    # endpoint's own fields.
    turn = message.model_dump(exclude_none=True)
    if wrap_up or not message.tool_calls:
      if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
        await ensure_skeleton(session, task)
        return session.final_message or (
            "The run ended without a closing summary. The deliverables on disk are the result.")
      nudges, head = nudges + 1, text
      if message.content:  # cut off at the output limit
        messages.append(turn)
      messages.append({
          "role": "user",
          "content": (
              "Your reply was cut off; continue where it stopped."
              if cut
              else "Continue the task, and finish with your summary."
          ),
      })
      continue
    nudges, head = 0, ""
    messages.append(turn)
    for call in turn["tool_calls"]:
      await session.log(
          f"{call['function']['name']} {call['function']['arguments'][:200]}"
      )
      content = await run_tool(session, task, call["function"])
      messages.append(
          {"role": "tool", "tool_call_id": call["id"], "content": content}
      )
    if left is not None:
      messages[-1][
          "content"
      ] += f"\n[{int(session.time_left() // 60)} minutes left]"
    await after_turn(session, task, messages, turns)


if __name__ == "__main__":
  taskbridge.run(solve)
