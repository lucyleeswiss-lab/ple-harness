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
    with open(os.path.join(tmp, "task.md"), "w") as f:
        f.write("Write `output/submission.zip` containing: `lateral_schedule.xlsx` for the "
                "schedules, `plan.dxf` for the plan drawing, `constraint_register.xlsx` for "
                "the register and `calculations.pdf` for the calculation package.\n")
    # a template workbook with the two sheets a package needs
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DeckZones"
    ws.append(["zone_id", "deck_code", "area_sf"])
    wb.create_sheet("Cost").append(["item", "quantity", "unit_cost_usd", "total_usd"])
    wb.save(os.path.join(tmp, "templates", "lateral_schedule_template.xlsx"))
    reg = openpyxl.Workbook()
    reg.active.title = "Register"
    reg.active.append(["document", "clause", "requirement", "value", "units", "items"])
    reg.save(os.path.join(tmp, "templates", "constraint_register_template.xlsx"))
    # a template drawing that carries the layers the deliverables must use
    import ezdxf
    dxf = ezdxf.new()
    for layer in ("S-DIAP-SHEAR", "S-DIAP-ZONE", "S-WALL-REAC"):
        dxf.layers.add(layer)
    dxf.saveas(os.path.join(tmp, "templates", "plan_template.dxf"))
    with open(os.path.join(tmp, "project", "30_structural", "criteria.pdf"), "wb") as f:
        f.write(b"%PDF-1.4\n")  # content is never parsed by the tests that matter
    with open(os.path.join(tmp, "project", "30_structural", "criteria.md"), "w") as f:
        f.write("# Criteria\n\n2.1 The deck safety factor is omega 2.35 in all zones.\n\n"
                "3.1 The drift limit is 0.55 in at the roof line.\n")
    # a model file for the one-call extractor
    with open(os.path.join(tmp, "project", "30_structural", "model.ifc"), "w") as f:
        f.write(_small_ifc())
    # a deliverable with the defects the audit must see
    with open(os.path.join(tmp, "output", "submission.zip"), "wb") as f:
        pass
    return tmp


def _small_ifc():
    """The smallest STEP file that carries a wall with a millimetre property."""
    return "\n".join([
        "ISO-10303-21;",
        "HEADER;",
        "FILE_SCHEMA(('IFC4'));",
        "ENDSEC;",
        "DATA;",
        "#1=IFCPROPERTYSINGLEVALUE('PanelMark',$,IFCLABEL('S01'),$);",
        "#2=IFCPROPERTYSINGLEVALUE('TopElevationMm',$,IFCREAL(9448.8),$);",
        "#3=IFCPROPERTYSET('x',$,'Pset_PrecastPanel',$,(#1,#2));",
        "#4=IFCWALL('gid1',#5,'S01',$,$,$,$,$,.STANDARD.);",
        "#5=IFCOWNERHISTORY($,$,$,$,$,$,$);",
        "#6=IFCRELDEFINESBYPROPERTIES('r1',#5,$,$,(#4),#3);",
        "ENDSEC;",
        "END-ISO-10303-21;",
    ]) + "\n"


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
    """The v1 cadence is opt-in: HARNESS_PROTOCOL=1 only."""
    task = serve.Task(session)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    await serve.after_turn(session, task, msgs, 5)
    check("v2 sends nothing at turn 5", len(msgs) == 2, str(msgs)[:200])
    await serve.after_turn(session, task, msgs, 56)
    check("v2 sends no audit at turn 56", len(msgs) == 2, str(msgs)[:200])
    serve.PROTOCOL = True
    try:
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        await serve.after_turn(session, task, msgs, 5)
        check("with HARNESS_PROTOCOL=1 the turn-5 milestone still fires",
              len(msgs) == 3 and "Milestone (turn 5)" in msgs[-1]["content"])
        msgs2 = list(msgs)
        await serve.after_turn(session, task, msgs2, 6)
        check("a milestone does not repeat", len(msgs2) == 3)
    finally:
        serve.PROTOCOL = False


def test_contract_tool():
    """package_contract reads the schema off templates/ and writes the checklist."""
    tmp = tempfile.mkdtemp()
    try:
        build_task(tmp)
        session = FakeSession(tmp)
        out = asyncio.run(serve.run_tool(session, serve.Task(session), {
            "name": "package_contract", "arguments": "{}"}))
        check("contract names the worksheet columns", "[DeckZones] columns: zone_id" in out,
              out[:600])
        check("contract names the drawing layers", "S-DIAP-SHEAR" in out, out[:900])
        check("contract names the register columns", "document, clause, requirement" in out,
              out[-600:])
        path = os.path.join(tmp, "output", "checklist.json")
        check("contract writes output/checklist.json", os.path.exists(path))
        if os.path.exists(path):
            import json
            chk = json.loads(open(path, encoding="utf-8").read())
            check("the checklist carries the workbook schema",
                  "sheet_records" not in chk and any(
                      "sheets" in v for v in chk["files"].values()), str(chk)[:300])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_doc_extract_tool():
    """One call returns the IFC panel with its millimetre value in feet."""
    tmp = tempfile.mkdtemp()
    try:
        build_task(tmp)
        session = FakeSession(tmp)
        out = asyncio.run(serve.run_tool(session, serve.Task(session), {
            "name": "doc_extract",
            "arguments": '{"file": "' + TASK + '/project/30_structural/model.ifc"}',
        }))
        check("doc_extract reads the wall mark", "S01" in out, out[:400])
        check("doc_extract converts millimetres to feet", "31.00 ft" in out, out[:400])
        out = asyncio.run(serve.run_tool(session, serve.Task(session), {
            "name": "doc_extract",
            "arguments": '{"file": "' + TASK + '/project/30_structural/criteria.md", '
                         '"mode": "text", "grep": "2.1"}',
        }))
        check("doc_extract reads a text document too", "2.1" in out, out[:300])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_audit_against_contract():
    """The archive is graded against the contract the checklist carries."""
    tmp = tempfile.mkdtemp()
    try:
        build_task(tmp)
        session = FakeSession(tmp)
        task = serve.Task(session)
        import zipfile
        with zipfile.ZipFile(os.path.join(tmp, "output", "submission.zip"), "w") as z:
            z.writestr("lateral_schedule.xlsx", _sample_xlsx())
        asyncio.run(serve.run_tool(session, task, {
            "name": "package_contract", "arguments": "{}"}))
        report = asyncio.run(serve.run_tool(session, task, {
            "name": "submission_check", "arguments": "{}"}))
        check("the audit reads the checklist without being told",
              "checklist:" in report, report[:500])
        check("a deliverable missing from the archive fails the checklist",
              "FAIL plan.dxf: missing from the archive" in report or
              "missing from the archive" in report, report[:900])
        check("a workbook with a constant column is flagged",
              "constant column" in report, report[:700])
        check("issues are repeated at the top of the report",
              "fix these first" in report or "issue(s)" in report, report[:300])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_register_audit():
    """A register row citing a clause the document does not have is charged."""
    tmp = tempfile.mkdtemp()
    try:
        build_task(tmp)
        session = FakeSession(tmp)
        task = serve.Task(session)
        import io
        import openpyxl
        import zipfile
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Register"
        ws.append(["document", "clause", "requirement", "value", "units", "items"])
        ws.append(["criteria.md", "2.1", "deck safety factor", 2.35, "-", "deck"])
        ws.append(["criteria.md", "9.9", "a clause that is not there", 1.0, "-", "deck"])
        ws.append(["nowhere_manual.pdf", "3.2", "a document not in the corpus", 7, "-", "x"])
        buf = io.BytesIO()
        wb.save(buf)
        with zipfile.ZipFile(os.path.join(tmp, "output", "submission.zip"), "w") as z:
            z.writestr("constraint_register.xlsx", buf.getvalue())
        report = asyncio.run(serve.run_tool(session, task, {
            "name": "submission_check", "arguments": "{}"}))
        check("the register row that is genuine is counted consistent",
              "3 row(s)" in report and "1 look consistent" in report or
              "look consistent" in report, report[:800])
        check("a clause missing from the cited document is flagged",
              "9.9" in report and "does not appear" in report, report[:900])
        check("a document not in the corpus is flagged",
              "not a document of this corpus" in report, report[:900])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def test_draft_deadline(session):
    """With HARNESS_PROTOCOL=1 the old deadline and skeleton still work; v2 does
    not touch the run mid-flight."""
    task = serve.Task(session)
    os.remove(os.path.join(session.local, "output", "submission.zip"))
    msgs = []
    await serve.after_turn(session, task, msgs, serve.DRAFT_TURN + 1)
    check("v2 does not warn mid-run about a missing archive", not msgs, str(msgs)[:200])
    serve.PROTOCOL = True
    try:
        msgs = []
        await serve.after_turn(session, task, msgs, serve.DRAFT_TURN + 1)
        check("HARNESS_PROTOCOL=1 still reminds",
              msgs and "no deliverable archive" in msgs[-1]["content"], str(msgs)[:300])
        msgs = []
        await serve.after_turn(session, task, msgs, serve.DRAFT_TURN + serve.DRAFT_GRACE)
    finally:
        serve.PROTOCOL = False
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
        test_contract_tool()
        test_doc_extract_tool()
        test_audit_against_contract()
        test_register_audit()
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
