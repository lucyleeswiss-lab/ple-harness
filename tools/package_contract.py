#!/usr/bin/env python3
# Copyright 2026 Lucy Lee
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

"""The deliverable contract, read off the task in one call.

A task statement names five files; the worksheets, the columns, the drawing
layers and the register columns live in `templates/` and in the submittal
specification. Reading them one by one is cheap but easy to do half-way, and a
package that renames a heading or drops a layer loses a whole family.

This tool reads the statement, every template and the specification clauses that
define the deliverables, and prints the contract as a list the model can build
against. It also writes `output/checklist.json`, which `submission_check
--checklist` grades the archive against, so the same contract is checked
mechanically after every build.

It asserts only what it can read:

  * the files the statement asks for;
  * each workbook's sheet names and column headings, from `templates/` (the
    template README in the corpus says the headings are the ones the
    specification requires);
  * the drawing's layer names, from the template drawing and from the
    specification clause that lists them;
  * the register's worksheet name and columns;
  * the calculation package's sheet size and its page count, from the number of
    subjects the criteria clause lists after "covering:".

    python3 package_contract.py --root /filesystem/<task>
    python3 package_contract.py --root /filesystem/<task> --out output/checklist.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

FILE_TOKEN = re.compile(
    r"`([A-Za-z0-9][A-Za-z0-9_.\-]*\.(?:xlsx|dxf|pdf|md|json|csv|txt))`")
SHEET_BULLET = re.compile(r"^\s*[*\-]\s*`([A-Za-z0-9_ ]+)`\s*:", re.M)
IDENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_\-]*$")
LAYER = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+){1,4}$")
SKIP_DIRS = {".git", "__pycache__", "output", "library", ".cache"}


def read_text(path):
  try:
    if path.lower().endswith(".pdf"):
      import pymupdf
      doc = pymupdf.open(path)
      text = "\n".join(page.get_text() for page in doc)
      doc.close()
      return text
    if path.lower().endswith(".docx"):
      import docx
      return "\n".join(p.text for p in docx.Document(path).paragraphs)
    if path.lower().endswith(".xlsx"):
      return ""
    with open(path, encoding="utf-8", errors="replace") as f:
      return f.read()
  except Exception:  # noqa: BLE001
    return ""


def find_statement(root):
  for name in ("task.md", "instruction.md", "README_TASK.md"):
    p = os.path.join(root, name)
    if os.path.isfile(p):
      return p
  for dirpath, dirnames, names in os.walk(root):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
    if dirpath.count(os.sep) - root.count(os.sep) > 1:
      dirnames[:] = []
      continue
    for n in names:
      if n.lower() in ("task.md", "instruction.md"):
        return os.path.join(dirpath, n)
  return None


def template_files(root):
  """The files in `templates/`: a task's own schema, whatever they are called."""
  out = []
  tdir = os.path.join(root, "templates")
  if os.path.isdir(tdir):
    for n in sorted(os.listdir(tdir)):
      p = os.path.join(tdir, n)
      if os.path.isfile(p) and n.lower().endswith((".xlsx", ".dxf", ".md", ".json",
                                                    ".txt")):
        out.append(p)
    return out
  for dirpath, dirnames, names in os.walk(root):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
    for n in sorted(names):
      if "template" in n.lower() and n.lower().endswith((".xlsx", ".dxf", ".md",
                                                         ".json", ".txt")):
        out.append(os.path.join(dirpath, n))
  return out


def tokens(stem):
  return {t for t in re.split(r"[^a-z0-9]+", stem.lower()) if t and t != "template"}


def match_template(name, templates):
  """The template that describes this deliverable, or None."""
  stem = os.path.splitext(os.path.basename(name))[0]
  want, want_tok = stem.lower(), tokens(stem)
  best, best_score = None, 0.0
  for t in templates:
    tstem = os.path.splitext(os.path.basename(t))[0].lower()
    ttok = tokens(tstem)
    if not ttok:
      continue
    if want == tstem or want in tstem or tstem.replace("template", "").strip("_- ") == want:
      return t
    score = len(want_tok & ttok) / max(len(want_tok | ttok), 1)
    if score > best_score:
      best, best_score = t, score
  return best if best_score >= 0.5 else None


def template_workbook(path):
  import openpyxl
  wb = openpyxl.load_workbook(path, data_only=True)
  sheets = {}
  for ws in wb.worksheets:
    first = next(ws.iter_rows(values_only=True), ())
    headers = [str(c).strip() for c in first if c is not None and str(c).strip()]
    if not headers:
      continue
    sheets[ws.title] = {"columns": headers, "min_rows": 1}
  wb.close()
  return sheets


def template_layers(path):
  import ezdxf
  doc = ezdxf.readfile(path)
  return [layer.dxf.name for layer in doc.layers
          if layer.dxf.name.strip() and layer.dxf.name.upper() not in ("0", "DEFPOINTS")]


def spec_contract(root):
  """Layer names and the calculation-package subjects, from the specification."""
  layers, subjects, source = [], [], ""
  for dirpath, dirnames, names in os.walk(root):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS | {"templates"}
                   and not d.startswith(".")]
    for n in sorted(names):
      low = n.lower()
      if not low.endswith((".pdf", ".docx", ".md", ".txt")):
        continue
      text = read_text(os.path.join(dirpath, n))
      if not text:
        continue
      flat = re.sub(r"\s+", " ", text)
      # "The drawing carries the layers" followed by bare layer names
      lines = [ln.strip() for ln in text.splitlines()]
      for i, ln in enumerate(lines):
        if re.search(r"carries the layers|required layers|the layers\b", ln, re.I):
          got = []
          for nxt in lines[i + 1: i + 16]:
            if not nxt:
              continue
            if LAYER.match(nxt):
              got.append(nxt)
            elif got:
              break
          if len(got) >= 3 and not layers:
            layers, source = got, os.path.basename(n)
      # a clause that enumerates the calculation package's subjects runs over
      # several lines in a PDF dump, so the list is read from joined text
      m = re.search(r"covering\s*:(.{0,600})", flat, re.I)
      if m and not subjects:
        body = m.group(1)
        body = re.split(r"(?<=[.;])\s*(?:[0-9]+\.[0-9])", body)[0]
        items = [re.sub(r"^(?:the|and)\s+", "", s.strip(" .;"))
                 for s in re.split(r";|\band\b(?=\s+the\b)", body) if s.strip(" .;")]
        items = [x for x in items if 2 <= len(x.split()) <= 9]
        if 3 <= len(items) <= 10:
          subjects = items
  return layers, subjects, source


def spec_sheet(root, sheet_name):
  """Columns a specification clause names for a worksheet, if it names them."""
  for dirpath, dirnames, names in os.walk(root):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS | {"templates"}
                   and not d.startswith(".")]
    for n in sorted(names):
      if not n.lower().endswith((".pdf", ".docx", ".md", ".txt")):
        continue
      text = read_text(os.path.join(dirpath, n))
      m = re.search(rf"worksheet named {re.escape(sheet_name)}[^.]*?columns ([^.]{{3,200}})",
                    text, re.I | re.S)
      if m:
        cols = [c.strip().strip("`") for c in re.split(r",|\band\b", m.group(1))
                if c.strip()]
        cols = [c for c in cols if IDENT.match(c)]
        if len(cols) >= 2:
          return cols
  return []


def statement_columns(text):
  """Worksheet columns as the statement lists them under a sheet bullet."""
  out = {}
  for m in SHEET_BULLET.finditer(text):
    sheet = m.group(1).strip()
    block = text[m.end(): m.end() + 700]
    block = re.split(r"\n\s*\n|\n\s*[*\-]\s*`", block)[0]
    spans = re.findall(r"`([^`]+)`", block)
    cols = []
    for span in spans:
      for c in re.split(r"[,\s]+", span):
        c = c.strip(" ,.;")
        if IDENT.match(c) and len(c) > 1 and not c[0].isdigit():
          cols.append(c)
    if len(cols) >= 2:
      out[sheet] = cols
  return out


def main(argv=None):
  ap = argparse.ArgumentParser()
  ap.add_argument("--root", required=True)
  ap.add_argument("--out", default=None, help="default <root>/output/checklist.json")
  ap.add_argument("--max-chars", type=int, default=6000)
  args = ap.parse_args(argv)

  root = os.path.abspath(args.root)
  if not os.path.isdir(root):
    print(f"error: {root} is not a directory")
    return 2
  statement = find_statement(root)
  text = read_text(statement) if statement else ""
  if not text:
    print("error: no task statement found (task.md or instruction.md)")
    return 2

  templates = template_files(root)
  files = {}
  for m in FILE_TOKEN.finditer(text):
    name = m.group(1)
    stem = os.path.splitext(name)[0].lower()
    if name.lower().endswith(".zip") or stem in ("task", "instruction", "readme"):
      continue
    if name not in files:
      files[name] = {}
  # the statement's own column lists are the fallback where no template exists
  stated = statement_columns(text)
  spec_layers, subjects, spec_name = spec_contract(root)

  notes, contract = [], []
  contract.append(f"statement: {os.path.relpath(statement, root)}")
  contract.append(f"templates: {', '.join(os.path.basename(t) for t in templates) or 'none'}")

  for name in files:
    low = name.lower()
    tpl = match_template(name, templates)
    spec = files[name]
    if low.endswith(".xlsx"):
      if tpl and tpl.lower().endswith(".xlsx"):
        spec["sheets"] = template_workbook(tpl)
        notes.append(f"{name}: schema from {os.path.basename(tpl)}")
      elif stated:
        spec["sheets"] = {s: {"columns": c, "min_rows": 1} for s, c in stated.items()}
        notes.append(f"{name}: sheet columns read from the statement")
    elif low.endswith(".dxf"):
      layers = []
      if tpl and tpl.lower().endswith(".dxf"):
        layers = template_layers(tpl)
      if not layers and spec_layers:
        layers = spec_layers
      if layers:
        spec["layers"] = layers
        notes.append(f"{name}: {len(layers)} required layer(s) from "
                     f"{os.path.basename(tpl) if tpl else spec_name}")
    elif low.endswith(".pdf"):
      n = len(subjects) if subjects else 0
      spec["letter"] = True
      spec["min_pages"] = max(3, min(6, n)) if n else 3
      notes.append(f"{name}: US letter portrait" +
                   (f", at least {spec['min_pages']} pages for the {n} subjects the "
                    f"criteria lists" if n else ""))
    elif low.endswith(".json") and tpl and tpl.lower().endswith(".json"):
      try:
        keys = list(json.load(open(tpl, encoding="utf-8")).keys())
      except Exception:  # noqa: BLE001
        keys = []
      if keys:
        spec["json_keys"] = keys
        notes.append(f"{name}: top-level keys from {os.path.basename(tpl)}: "
                     f"{', '.join(keys[:8])}")
    elif low.endswith(".md") and tpl and tpl.lower().endswith(".md"):
      heads = [ln.lstrip("# ").strip() for ln in read_text(tpl).splitlines()
               if ln.startswith("#")]
      if heads:
        spec["headings"] = heads
        notes.append(f"{name}: headings from {os.path.basename(tpl)}")
  # the register is always a workbook with a fixed worksheet name
  reg_cols = spec_sheet(root, "Register")
  if reg_cols:
    notes.append("register columns from the specification: " + ", ".join(reg_cols))

  checklist = {"files": files, "notes": notes}
  out = args.out or os.path.join(root, "output", "checklist.json")
  try:
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
      json.dump(checklist, f, indent=1, ensure_ascii=False)
    wrote = f"wrote {out} ({sum(len(v) for v in files.values())} assertion block(s))"
  except OSError as exc:
    wrote = f"error: could not write {out}: {exc}"

  contract.append("")
  contract.append("deliverable files (each must be in the archive, by base name):")
  for name, spec in files.items():
    contract.append(f"- {name}")
    for sheet, sspec in (spec.get("sheets") or {}).items():
      contract.append(f"    [{sheet}] columns: " + ", ".join(sspec["columns"]))
    if spec.get("layers"):
      contract.append("    drawing layers: " + ", ".join(spec["layers"]))
    if spec.get("min_pages"):
      contract.append(f"    PDF: US letter portrait, at least {spec['min_pages']} pages")
  if subjects:
    contract.append("")
    contract.append("the criteria clause that defines the calculation package lists these "
                    "subjects; each gets its section:")
    contract.extend(f"  - {s}" for s in subjects)
  contract.append("")
  contract.append("register: one row per requirement you satisfied, columns document, "
                  "clause, requirement, value, units, items; at most 3 clauses and 8 numbers "
                  "per row; a superseded revision or another project's document is a wrong "
                  "row, and below 0.60 precision the whole register is void.")
  contract.append(wrote)
  contract.append("After every build call the submission_check tool: it reads " + out +
                  " and audits the register rows against the corpus.")
  body = "\n".join(contract)
  if len(body) > args.max_chars:
    body = body[: args.max_chars] + "\n[... trimmed]"
  print(body)
  return 0


if __name__ == "__main__":
  sys.exit(main())
