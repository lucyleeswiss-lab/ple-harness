#!/usr/bin/env python3
"""Local tests for serve.py's protocol, tools and context handling.

There is no Docker and no Harbor here, so the task container is simulated by a
fake session that runs commands against a local copy of a task folder, with the
container paths rewritten to local ones. That exercises exactly the code the
real session runs: the archive audit, the corpus index, the milestone and audit
messages, the first-draft deadline and the context compaction.

    python3 tests/test_serve.py
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
os.environ.setdefault("MODEL_NAME", "test/local")
os.environ.setdefault("OPENAI_API_KEY", "test-key")  # the client is built at import

import serve  # noqa: E402

TASK = "/filesystem/task"
FAILED = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


class FakeSession:
    """A session whose 'container' is a temp folder, addressed as /filesystem/task."""

    instruction = (
        "You are working in `/filesystem/task`. The project documents are under "
        "`/filesystem/task/` (read `task.md` there first); write your deliverable to "
        "`/filesystem/task/output/submission.zip`.\n"
    )
    workdir = "/filesystem"

    def __init__(self, local):
        self.local = local
        self.logs = []
        self.final_message = ""

    def path(self, p):
        return p.replace(TASK, self.local)

    async def exec(self, command, timeout_sec=120):
        local = self.path(command)
        r = subprocess.run(["bash", "-c", local], capture_output=True, text=True, timeout=timeout_sec)
        return {"exit_code": r.returncode, "output": r.stdout + r.stderr, "truncated": False}

    async def read_file(self, path):
        with open(self.path(path), "rb") as f:
            return f.read()

    async def write_file(self, path, data, append=False):
        dest = self.path(path)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        mode = "ab" if append else "wb"
        with open(dest, mode) as f:
            f.write(data.encode() if isinstance(data, str) else data)
        return os.path.getsize(dest)

    async def log(self, text):
        self.logs.append(text)

    async def usage(self, *a):
        pass

    def time_left(self):
        return None


def build_task(tmp):
    """A miniature task folder: templates, one document, one deliverable."""
    os.makedirs(os.path.join(tmp, "templates"))
    os.makedirs(os.path.join(tmp, "project", "30_structural"))
    os.makedirs(os.path.join(tmp, "output"))
    # a template workbook with the two sheets a package needs
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DeckZones"
    ws.append(["zone_id", "deck_code", "area_sf"])
    wb.create_sheet("Cost").append(["item", "quantity", "unit_cost_usd", "total_usd"])
    wb.save(os.path.join(tmp, "templates", "lateral_schedule_template.xlsx"))
    with open(os.path.join(tmp, "project", "30_structural", "criteria.pdf"), "wb") as f:
        f.write(b"%PDF-1.4\n")  # content is never parsed by the tests that matter
    with open(os.path.join(tmp, "project", "30_structural", "criteria.md"), "w") as f:
        f.write("# Criteria\n\n2.1 The deck safety factor is omega 2.35 in all zones.\n\n"
                "3.1 The drift limit is 0.55 in at the roof line.\n")
    # a deliverable with the defects the audit must see
    with open(os.path.join(tmp, "output", "submission.zip"), "wb") as f:
        pass
    return tmp


async def test_task_and_state(session, tmp):
    task = serve.Task(session)
    check("task parses the deliverable path", task.zip == TASK + "/output/submission.zip", task.zip)
    check("task parses the task folder", task.root == TASK, task.root)
    exists, size, _ = await task.state()
    check("empty archive counts as present", exists and size == 0)


async def test_archive_audit(session):
    import zipfile
    tmpzip = os.path.join(session.local, "output", "submission.zip")
    with zipfile.ZipFile(tmpzip, "w") as z:
        z.writestr("lateral_schedule.xlsx", _sample_xlsx())
        z.writestr("calculations.pdf", _four_page_pdf())
        z.writestr("notes.txt", "a note\n")
    report = await serve.check(session, serve.Task(session), max_chars=6000)
    check("audit sees the workbook", "[DeckZones]" in report, report[:300])
    check("audit sees the page count", "pages: 4" in report, report[:400])
    check("audit flags the constant column", "constant column" in report, report[:600])
    check("audit flags a missing deliverable", "design_basis.md" not in report)


async def test_corpus_index(session):
    out = await serve.run_tool(session, serve.Task(session), {
        "name": "corpus_index",
        "arguments": '{"mode": "clauses", "doc": "criteria.md", "max_chars": 2000}',
    })
    check("index lists the clause", "2.1" in out and "2.35" in out, out[:400])
    out = await serve.run_tool(session, serve.Task(session), {
        "name": "corpus_index", "arguments": '{"mode": "list"}',
    })
    check("index lists documents", "criteria.md" in out, out[:300])
    out = await serve.run_tool(session, serve.Task(session), {
        "name": "corpus_index", "arguments": '{"mode": "values", "values": "2.35,9999"}',
    })
    check("values mode finds the clause", "2.1" in out and "9999" in out, out[:400])


async def test_shell_quoting(session):
    marker = os.path.join(session.local, "pwned")
    await serve.run_tool(session, serve.Task(session), {
        "name": "corpus_index",
        "arguments": '{"mode": "clauses", "doc": "x; touch ' + marker + '"}',
    })
    check("a document filter cannot run a command", not os.path.exists(marker))


async def test_milestones(session):
    task = serve.Task(session)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    await serve.after_turn(session, task, msgs, 5)
    check("milestone fires at turn 5", len(msgs) == 3 and "Milestone (turn 5)" in msgs[-1]["content"])
    msgs2 = list(msgs)
    await serve.after_turn(session, task, msgs2, 6)
    check("a milestone does not repeat", len(msgs2) == 3)


async def test_draft_deadline(session):
    task = serve.Task(session)
    os.remove(os.path.join(session.local, "output", "submission.zip"))
    msgs = []
    await serve.after_turn(session, task, msgs, serve.DRAFT_TURN + 1)
    check("a missing archive gets a reminder",
          msgs and "no deliverable archive" in msgs[-1]["content"], str(msgs)[:300])
    msgs = []
    await serve.after_turn(session, task, msgs, serve.DRAFT_TURN + serve.DRAFT_GRACE)
    exists = os.path.exists(os.path.join(session.local, "output", "submission.zip"))
    check("the harness writes a skeleton after the grace turns", exists, str(msgs)[:300])
    check("the skeleton has the template deliverable",
          exists and "lateral_schedule.xlsx" in _zip_names(os.path.join(
              session.local, "output", "submission.zip")))


async def test_compaction():
    msgs = [{"role": "tool", "content": "x" * 3000, "tool_call_id": str(i)} for i in range(14)]
    msgs = [{"role": "user", "content": "task"}] + msgs
    serve.compact(msgs)
    intact = sum(1 for m in msgs[1:] if len(m["content"]) == 3000)
    short = sum(1 for m in msgs[1:] if "older result shortened" in m["content"])
    check("compaction keeps the newest results whole", intact == serve.KEEP_FULL, intact)
    check("compaction shortens the older ones", short == 14 - serve.KEEP_FULL, short)
    check("compaction leaves the instruction alone", msgs[0]["content"] == "task")


async def test_clip():
    out = serve.clip("a" * (serve.RESULT_CHARS + 500))
    check("clip shortens a long result", len(out) < serve.RESULT_CHARS + 500 and "cut" in out)
    check("clip leaves a short result", serve.clip("short") == "short")


def _sample_xlsx():
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DeckZones"
    ws.append(["zone_id", "deck_code", "capacity_asd_plf"])
    for i in range(6):
        ws.append([f"Z{i}", "D20", 528.0])  # a constant column: the audit must flag it
    ws2 = wb.create_sheet("ShearWalls")
    ws2.append(["scenario", "line", "reaction_kips"])
    for sc in ("W01", "W02"):
        for line in ("S", "E", "N1"):
            ws2.append([sc, line, 12.5])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _four_page_pdf():
    return __import__("skeleton_zip").placeholder_pdf(["Design basis", "Wind", "Analysis"])


def _zip_names(path):
    import zipfile
    with zipfile.ZipFile(path) as z:
        return z.namelist()


def main():
    sys.path.insert(0, os.path.join(REPO, "tools"))
    tmp = tempfile.mkdtemp()
    try:
        build_task(tmp)
        session = FakeSession(tmp)
        asyncio.run(test_task_and_state(session, tmp))
        asyncio.run(test_archive_audit(session))
        asyncio.run(test_corpus_index(session))
        asyncio.run(test_shell_quoting(session))
        asyncio.run(test_milestones(session))
        asyncio.run(test_draft_deadline(session))
        asyncio.run(test_compaction())
        asyncio.run(test_clip())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    if FAILED:
        print(f"{len(FAILED)} test(s) failed: {', '.join(FAILED)}")
        return 1
    print("all tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
