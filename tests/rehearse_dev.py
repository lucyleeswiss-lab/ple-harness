#!/usr/bin/env python3
"""Rehearsal: run the harness against a real model on a local copy of a dev task.

No Docker and no Harbor here, so the task container is a local folder and the
session translates the container path in the task statement to it. Everything
else is the shipped code: the same serve.solve, the same tools, the same model.

    GEMINI_API_KEY=... OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/ \
      python3 tests/rehearse_dev.py --task <folder> --steps 6 --out /tmp/rehearsal

`--task` is a task's `environment/filesystem/<task folder>` copy. The run leaves
its transcript in `<out>/transcript.md` and the deliverable where the model put
it, so the dev grader can score it.
"""

import argparse
import asyncio
import os
import re
import shutil
import subprocess
import sys

import openai

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)


class LocalSession:
    """Serves one task from a local folder, addressed by its container path."""

    workdir = "/filesystem"

    def __init__(self, task_dir, instruction):
        self.local = task_dir
        self.instruction = instruction
        m = re.search(r"`?(/[^\s'\"`]+?)`? (?:there|first)|(/[^\s'\"`]+?/output/[^\s'\"`]+)", instruction)
        self.zip = None
        for cand in re.findall(r"/[^\s'\"`]+\.zip", instruction):
            self.zip = cand
            break
        self.root = os.path.dirname(os.path.dirname(self.zip)) if self.zip else None
        self.prefix = os.path.dirname(self.root) if self.root else "/filesystem"
        self.logs = []
        self.final_message = ""
        self.requests = 0

    def path(self, p):
        return p.replace(self.prefix, os.path.dirname(self.local))

    async def exec(self, command, timeout_sec=120):
        r = subprocess.run(["bash", "-c", self.path(command)], capture_output=True,
                           text=True, timeout=max(5, min(timeout_sec, 300)))
        return {"exit_code": r.returncode, "output": r.stdout + r.stderr, "truncated": False}

    async def read_file(self, path):
        with open(self.path(path), "rb") as f:
            return f.read()

    async def write_file(self, path, data, append=False):
        dest = self.path(path)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "ab" if append else "wb") as f:
            f.write(data.encode() if isinstance(data, str) else data)
        return os.path.getsize(dest)

    async def log(self, text):
        self.logs.append(text)

    async def usage(self, *a):
        self.requests += 1

    def time_left(self):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True, help="environment/filesystem/<task folder> to copy")
    ap.add_argument("--steps", type=int, default=6)
    ap.add_argument("--out", default="/tmp/rehearsal")
    ap.add_argument("--instruction", default=None)
    args = ap.parse_args()

    model = os.environ.get("REHEARSAL_MODEL", "gemini-3.5-flash-lite")
    os.environ["MODEL_NAME"] = model
    os.environ.setdefault("OPENAI_API_KEY", os.environ.get("GEMINI_API_KEY", ""))
    os.environ.setdefault("MAX_STEPS", str(args.steps))
    os.environ.setdefault("RESULT_CHARS", "8000")
    import serve  # imported after the environment is set

    serve.client = openai.AsyncOpenAI(
        base_url=os.environ.get("OPENAI_BASE_URL", "").rstrip("/") or None,
        api_key=os.environ.get("OPENAI_API_KEY"), max_retries=2, timeout=600)
    serve.MODEL = model
    serve.MAX_STEPS = args.steps

    work = os.path.join(args.out, "task")
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(args.task, work)
    instruction = args.instruction or (
        "You are working in `{root}`. The project documents are under `{root}/` (read `task.md` "
        "there first); write your deliverable to `{root}/output/submission.zip`.\n\n"
        .format(root="/filesystem/" + os.path.basename(work)))
    session = LocalSession(work, instruction)
    # a transcript of the conversation, for reading afterwards
    os.makedirs(args.out, exist_ok=True)

    print(f"task: {work}\nmodel: {model}\nsteps: {args.steps}", flush=True)
    final = asyncio.run(serve.solve(session))
    print(f"\n== final message ==\n{final}\n")
    print(f"== {len(session.logs)} log line(s), {session.requests} model call(s) ==")
    with open(os.path.join(args.out, "log.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(session.logs))
    zip_path = session.path(session.zip) if session.zip else None
    if zip_path and os.path.exists(zip_path):
        print(f"deliverable: {zip_path} ({os.path.getsize(zip_path)} b)")
    else:
        print("deliverable: none")
    return 0


if __name__ == "__main__":
    sys.exit(main())
