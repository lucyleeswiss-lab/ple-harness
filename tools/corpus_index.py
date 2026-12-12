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

"""Index of a task's document corpus, and a draft of a clause register.

Reading twenty PDFs one at a time costs the model most of its turns and most of
its context. This tool walks the corpus once and prints what is in it: each
document, each numbered clause, the numbers the clause states, and (with
`--register`) a draft register in the columns a constraint register usually
asks for, which the model then corrects and completes.

It never invents a value: each draft row quotes its own clause's text and
numbers, so a row can be checked against the document it cites.

    python3 corpus_index.py --root /filesystem/<task> --list
    python3 corpus_index.py --root /filesystem/<task> --doc CRITERIA
    python3 corpus_index.py --root /filesystem/<task> --register --out output/register_draft.tsv

`--clauses` is the default: one block per document with its numbered clauses.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

UNITS = (r"(psf|plf|klf|mph|fpm|in|inch|inches|ft|feet|kip|kips|ksi|psi|pcf|psf|"
         r"sf|sq ?ft|%|deg|mm|cm|m|sec|min|hr|hours|each|ea|yd|cy|lf)")
NUM_UNIT = re.compile(r"([-+]?\d+(?:\.\d+)?)\s*" + UNITS + r"(?![a-z])", re.I)
# A numbered heading may run straight into its text in a PDF dump: allow a long
# line, and keep only its first stretch as the heading.
CLAUSE = re.compile(r"^\s*(\d{1,2}(?:[.\-]\d{1,2}){0,3})[.)]?\s+(\S.{2,170})$")
HEADING = re.compile(r"^\s*([A-Z][A-Z0-9 &/'\-.,()]{6,70})\s*$")
SUSPECT = re.compile(r"supersed|prelim|obsolete|void|draft|_old|rev[ _]?[ab]\b|2024|"
                     r"90_archive|for reference|not for", re.I)
TEXT_EXT = (".pdf", ".docx", ".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml")
SKIP_DIRS = {".git", "__pycache__", ".cache", "templates"}
# The public standards library is reference reading, not a project document: its
# page headers would swamp a register draft.
LIBRARY_DIRS = {"library"}


def text_of(path):
    low = path.lower()
    try:
        if low.endswith(".pdf"):
            import pymupdf
            doc = pymupdf.open(path)
            t = "\n".join(p.get_text() for p in doc)
            doc.close()
            return t
        if low.endswith(".docx"):
            import docx
            d = docx.Document(path)
            parts = [p.text for p in d.paragraphs]
            for table in d.tables:
                for row in table.rows:
                    parts.append(" | ".join(c.text.strip() for c in row.cells))
            return "\n".join(parts)
        if low.endswith((".xlsx", ".xls")):
            return ""
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception as exc:  # noqa: BLE001
        return f"[unreadable: {type(exc).__name__}: {exc}]"


NOISE = re.compile(r"(?i)^\s*(page\s*\d+|\d{1,3}\s*$|.{0,40}\bpage\s+\d+\b.{0,20}$)")


def clean_lines(text):
    """Drops running headers, footers and bare page numbers from a page dump."""
    out = []
    for line in text.splitlines():
        if NOISE.match(line) or len(line.strip()) < 3:
            continue
        out.append(line)
    return out


def clauses_of(text):
    """Yields (clause, heading, body) for numbered headings in `text`."""
    lines = clean_lines(text)
    marks = []
    for i, line in enumerate(lines):
        m = CLAUSE.match(line)
        if m and not NUM_UNIT.search(line[:len(m.group(1)) + 2]):
            marks.append((i, m.group(1), m.group(2).strip()[:110]))
    if not marks:  # unnumbered document: fall back to upper-case headings
        for i, line in enumerate(lines):
            m = HEADING.match(line)
            if m:
                marks.append((i, "", m.group(1).strip()))
    for n, (i, cid, heading) in enumerate(marks):
        end = marks[n + 1][0] if n + 1 < len(marks) else min(len(lines), i + 25)
        body = " ".join(x.strip() for x in lines[i + 1:end] if x.strip())
        yield cid, heading, body[:900]


def numbers_of(text):
    vals, units = [], []
    for m in NUM_UNIT.finditer(text):
        v, u = m.group(1), m.group(2).lower()
        if v not in vals:
            vals.append(v)
            units.append(u)
        if len(vals) >= 8:
            break
    return vals, units


def walk(root, library=False):
    for dirpath, dirnames, filenames in os.walk(root):
        skip = SKIP_DIRS | (set() if library else LIBRARY_DIRS)
        dirnames[:] = [d for d in dirnames if d not in skip and not d.startswith(".")]
        for f in sorted(filenames):
            p = os.path.join(dirpath, f)
            yield p, os.path.relpath(p, root)


def sheet_index(path):
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            first = next(ws.iter_rows(values_only=True), ())
            hdr = [str(c) for c in first if c is not None][:12]
            out.append(f"{ws.title}({ws.max_row or 0}x{ws.max_column or 0}: "
                       + ", ".join(hdr)[:160] + ")")
        wb.close()
        return "; ".join(out)
    except Exception as exc:  # noqa: BLE001
        return f"[unreadable: {exc}]"


def doc_title(rel):
    base = os.path.basename(rel)
    stem = re.sub(r"\.(pdf|docx|xlsx|dxf|csv|md|txt|json|ifc|xml)$", "", base, flags=re.I)
    return re.sub(r"[_\-]+", " ", stem).strip()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--list", action="store_true", help="documents only")
    ap.add_argument("--clauses", action="store_true", help="numbered clauses (default)")
    ap.add_argument("--register", action="store_true", help="draft register TSV")
    ap.add_argument("--doc", help="only documents whose path contains this text")
    ap.add_argument("--grep", help="only clauses whose text matches this regex")
    ap.add_argument("--values", help="comma-separated numbers: name the clauses that state "
                                     "them (what a register row should cite)")
    ap.add_argument("--out", default=None, help="where --register writes the TSV")
    ap.add_argument("--max-chars", type=int, default=6000)
    ap.add_argument("--include-library", action="store_true",
                    help="also index the public standards library")
    args = ap.parse_args(argv)

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f"error: {root} is not a directory")
        return 2
    docs = []
    for path, rel in walk(root, args.include_library):
        low = path.lower()
        if low.endswith(".ifc"):
            docs.append((path, rel, "ifc"))
        elif low.endswith((".xlsx", ".xls")):
            docs.append((path, rel, "xlsx"))
        elif low.endswith(".dxf"):
            docs.append((path, rel, "dxf"))
        elif low.endswith(TEXT_EXT):
            docs.append((path, rel, "text"))
        else:
            docs.append((path, rel, "other"))
    if args.doc:
        key = args.doc.lower()
        docs = [d for d in docs if key in d[1].lower() or key in doc_title(d[1]).lower()]

    out = []
    suspect_docs = [rel for _, rel, _ in docs if SUSPECT.search(rel)]
    if args.list:
        out.append(f"corpus: {len(docs)} document(s) under {root}")
        for path, rel, kind in docs:
            size = os.path.getsize(path) / 1024
            extra = ""
            if kind == "xlsx":
                extra = " | " + sheet_index(path)[:220]
            tag = "  SUSPECT(superseded/preliminary?)" if SUSPECT.search(rel) else ""
            out.append(f"- [{kind}] {rel} ({size:.0f} KiB){extra}{tag}")
        out.append("")
        out.append("Read a document's clauses with --doc <part of its name>.")
        print("\n".join(out)[: args.max_chars])
        return 0

    if args.values:
        wanted = [v for v in re.split(r"[,\s]+", args.values) if v]
        hits = {}
        for path, rel, kind in docs:
            if kind != "text" or SUSPECT.search(rel):
                continue
            for cid, heading, body in clauses_of(text_of(path)):
                joined = heading + " " + body
                for w in wanted:
                    try:
                        x = float(w)
                    except ValueError:
                        continue
                    for m in re.finditer(r"[-+]?\d+(?:\.\d+)?", joined):
                        try:
                            y = float(m.group(0))
                        except ValueError:
                            continue
                        if abs(y - x) <= max(1e-9, abs(x) * 0.005):
                            at = max(0, m.start() - 60)
                            hits.setdefault(w, []).append(
                                f"{doc_title(rel)} | {cid or heading[:30]} | "
                                f"...{joined[at:m.end() + 60].strip()}...")
                            break
        out.append(f"value -> clause (corpus {len(docs)} document(s), "
                   f"superseded/other-scope skipped)")
        for w in wanted:
            found = hits.get(w) or []
            out.append(f"\n{w}: {len(found)} clause(s)")
            for line in found[:4]:
                out.append("  " + re.sub(r"\s+", " ", line)[:260])
            if not found:
                out.append("  none: the value is derived, or is stated in a drawing, "
                           "workbook or model rather than in prose")
        print("\n".join(out)[: args.max_chars])
        return 0

    rows = []
    out.append(f"corpus: {len(docs)} document(s) under {root}"
               + (f", filtered to --doc {args.doc}" if args.doc else ""))
    for path, rel, kind in docs:
        if kind != "text":
            continue
        text = text_of(path)
        if text.startswith("[unreadable"):
            out.append(f"== {rel}\n  {text}")
            continue
        if args.register:
            if SUSPECT.search(rel):
                continue  # a superseded revision or another scope is a wrong row
            for cid, heading, body in clauses_of(text):
                if len(body) < 20:
                    continue
                vals, units = numbers_of(heading + " " + body)
                if not vals:
                    continue
                # Numbers belong in `value` only: a row is charged for every number it
                # carries, and a transcript of the clause is not a reading of it.
                requirement = re.sub(r"[-+]?\d+(?:\.\d+)?", "N",
                                     re.sub(r"\s+", " ", heading + " — " + body.split(". ")[0]))
                requirement = requirement[:280]
                rows.append([doc_title(rel), cid or heading[:40], requirement,
                             "; ".join(vals), "; ".join(dict.fromkeys(units)), ""])
            continue
        lines = []
        for cid, heading, body in clauses_of(text):
            joined = heading + (" " + body if body else "")
            if args.grep and not re.search(args.grep, joined, re.I):
                continue
            vals, units = numbers_of(joined)
            tag = f" [{', '.join(f'{v} {u}' for v, u in zip(vals, units))}]" if vals else ""
            lines.append(f"  {cid + ' ' if cid else ''}{heading[:110]}"
                         + (f"\n     {body[:220]}" if body else "") + tag)
        if lines:
            flag = "  SUSPECT(superseded/preliminary?)" if SUSPECT.search(rel) else ""
            out.append(f"== {rel}{flag}\n" + "\n".join(lines[:40]))
        if sum(len(x) for x in out) > args.max_chars:
            out.append("[... stop: pass --doc <name> to read one document]")
            break

    if args.register:
        out_dir = os.path.dirname(os.path.abspath(args.out)) if args.out else ""
        target = args.out or os.path.join(root, "register_draft.tsv")
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write("document\tclause\trequirement\tvalue\tunits\titems\n")
            for r in rows:
                f.write("\t".join(r) + "\n")
        out.append(f"draft register: {len(rows)} row(s) -> {target}")
        out.append("columns: document, clause, requirement, value, units, items")
        if suspect_docs:
            out.append("suspect documents (a superseded revision or another scope is a wrong "
                       "row): " + ", ".join(suspect_docs[:10]))
        out.append("")
        out.append("preview (check every value against the clause before filing):")
        for r in rows[:25]:
            out.append("  " + " | ".join(r[:4])[:200])
        out.append("Keep the rows whose clause really imposes a requirement on this package; "
                   "drop the rest. At most 3 clauses and 8 numbers per row.")

    print("\n".join(out)[: args.max_chars])
    return 0


if __name__ == "__main__":
    sys.exit(main())
