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

"""Deterministic audit of a deliverable archive.

The harness runs this inside the task container on `output/submission.zip`.
It reports what the package actually contains -- files, worksheets, header
rows, row and scenario coverage, blank cells, columns that never change value,
page counts and page size of a PDF, layers of a drawing that carry no entity,
totals that do not add up -- so the model can see the gap between what it
believes it wrote and what is on disk.

It knows nothing about the engineering of any task. Every judgement it makes
is a mechanical one (a file is missing, a column is blank, a sum disagrees).

    python3 submission_check.py --zip output/submission.zip
    python3 submission_check.py --zip output/submission.zip --checklist chk.json

The optional checklist (`--checklist`) is a JSON file the model writes, in the
form documented in the harness system prompt; it turns the mechanical facts
into pass/fail assertions about the required deliverables.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import sys
import zipfile

MAX_LINES_PER_SHEET = 6
SUSPECT_CONST = 5  # rows from which a single-value numeric column is reported

# Columns whose values a package usually repeats once per load case / scenario.
CASE_COLUMNS = ("scenario", "case", "load_case", "loadcase", "lc", "combination",
                "demand_case", "wind_case", "seismic_case", "level")


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(s or "").strip().lower()).strip("_")


def short(path: str) -> str:
    parts = path.replace("\\", "/").split("/")
    return "/".join(parts[-2:]) if len(parts) > 1 else path


# ---------------------------------------------------------------- archives
def read_zip(path):
    files, notes = {}, []
    if not zipfile.is_zipfile(path):
        return files, [f"{path} is not a readable zip archive"]
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            name = info.filename.lstrip("./")
            if "/" in name:  # keep the base name: the grader reads by base name
                notes.append(f"member {name} sits in a folder; a flat archive is safer")
                name = name.split("/")[-1]
            if name in files:
                notes.append(f"two members named {name}; only one can be graded")
            files[name] = z.read(info)
    if not files:
        notes.append("the archive is empty")
    return files, notes


def read_xlsx(data):
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    out = []
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows(values_only=True):
            if row is None or all(c is None or str(c).strip() == "" for c in row):
                continue
            rows.append(row)
        headers = [str(c).strip() if c is not None else "" for c in rows[0]] if rows else []
        data_rows = rows[1:]
        out.append({"sheet": ws.title, "headers": headers, "rows": data_rows})
    wb.close()
    return out


def column_stats(headers, rows, idx):
    vals = [r[idx] if idx < len(r) else None for r in rows]
    blanks = sum(1 for v in vals if v is None or str(v).strip() == "")
    nums, odd = [], []
    for v in vals:
        n = float(v) if isinstance(v, (int, float)) else _num(v)
        if n is None:
            continue
        if not math.isfinite(n) or abs(n) > 1e12:
            odd.append(n)
        nums.append(n)
    distinct = len({round(n, 9) for n in nums if math.isfinite(n)})
    return {"blanks": blanks, "numeric": len(nums), "distinct": distinct, "n": len(vals),
            "numbers": nums, "odd": odd}


def _num(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def sheet_lines(rep, out, cases=None):
    h, rows = rep["headers"], rep["rows"]
    out.append(f"  [{rep['sheet']}] {len(rows)} data row(s), {len(h)} column(s)")
    if h:
        out.append("    cols: " + ", ".join(x for x in h if x)[:400])
    if not rows:
        out.append("    ! no data rows")
        return
    # blank cells and constant numeric columns
    blank_total, consts, odds = 0, [], []
    for i, name in enumerate(h):
        st = column_stats(h, rows, i)
        blank_total += st["blanks"]
        if st["odd"]:
            odds.append(f"{name}: {st['odd'][0]:g}")
        if st["numeric"] >= max(SUSPECT_CONST, st["n"] - 1) and st["distinct"] == 1 \
                and st["n"] >= SUSPECT_CONST:
            consts.append(f"{name} = {st['numbers'][0]:g} in all {st['n']} rows")
    if blank_total:
        out.append(f"    ! {blank_total} blank cell(s) inside the data area")
    for o in odds[:3]:
        out.append(f"    ! non-finite or absurd number in {o} - a total built from it is "
                   "meaningless")
    for c in consts[:4]:
        out.append(f"    ! constant column: {c} (a placeholder, or not derived per row?)")
    # per-case coverage
    for i, name in enumerate(h):
        if norm(name) in CASE_COLUMNS:
            st = column_stats(h, rows, i)
            if not st["n"]:
                continue
            vals = [str(r[i]).strip() for r in rows if i < len(r) and r[i] is not None]
            uniq = sorted(set(vals))
            per = {v: vals.count(v) for v in uniq}
            counts = sorted(set(per.values()))
            out.append(f"    cases in '{name}': {len(uniq)} unique"
                       + (f", rows per case {counts[0]}..{counts[-1]}" if len(counts) > 1
                          else f", {counts[0]} row(s) each"))
            if cases is not None:
                cases.setdefault(norm(name), {}).setdefault(rep["sheet"], set()).update(uniq)
            if len(counts) > 1:
                low = [v for v, c in per.items() if c == counts[0]][:4]
                out.append(f"    ! uneven coverage; thinnest: {', '.join(low)}")
            break
    # duplicate keys in the first column
    if rows:
        vals = [str(r[0]).strip() for r in rows if r and r[0] is not None]
        dup = sorted({v for v in vals if vals.count(v) > 1})
        if dup and norm(h[0]).endswith(("_id", "id", "no", "mark")):
            out.append(f"    ! repeated key in {h[0]}: {', '.join(dup[:4])}")


def xlsx_totals(rep):
    """Sums a quantity x unit_cost column when a sheet has that trio."""
    h = [norm(x) for x in rep["headers"]]
    q = next((i for i, x in enumerate(h) if x in ("quantity", "qty")), None)
    u = next((i for i, x in enumerate(h) if x.startswith("unit_cost") or x.endswith("unit_price")), None)
    t = next((i for i, x in enumerate(h) if x in ("total_usd", "total", "amount_usd", "amount")), None)
    if t is None:
        return None
    tot = sum(_num(r[t]) or 0.0 for r in rep["rows"] if t < len(r))
    calc = None
    if q is not None and u is not None:
        calc = sum((_num(r[q]) or 0.0) * (_num(r[u]) or 0.0) for r in rep["rows"]
                   if max(q, u) < len(r))
    return {"sheet": rep["sheet"], "total": tot, "calc": calc}


def pdf_lines(data, out):
    try:
        import pymupdf
    except ImportError:  # pragma: no cover
        out.append("  (pymupdf unavailable: pdf not inspected)")
        return
    doc = pymupdf.open(stream=data, filetype="pdf")
    pages = doc.page_count
    r = doc[0].rect
    letter = abs(r.width - 612) <= 3 and abs(r.height - 792) <= 3
    out.append(f"  pages: {pages}, first page {r.width:.0f}x{r.height:.0f} pt"
               + (", letter portrait" if letter else " (not US letter portrait)"))
    if pages <= 1:
        out.append("  ! one page: a calculation package the submittal reads as complete has "
                   "several, each subject on its own")
    empties = [i + 1 for i in range(pages) if len(doc[i].get_text().strip()) < 40]
    if pages and len(empties) == pages:
        out.append("  ! every page is nearly empty")
    elif empties:
        out.append(f"  ! pages with almost no text: {empties[:8]}")
    text = " ".join(doc[i].get_text() for i in range(min(pages, 40))).lower()
    heads = re.findall(r"(?m)^\s*(\d+(?:\.\d+){0,2}\.?)\s+[A-Z][^\n]{3,60}$",
                       "\n".join(doc[i].get_text() for i in range(min(pages, 40))))
    if heads:
        out.append("  numbered headings: " + " | ".join(dict.fromkeys(heads))[:400])
    for k in ("asd",):
        if k not in text:
            out.append(f"  ! the text never says '{k.upper()}'")
    doc.close()


def dxf_lines(data, out):
    try:
        import ezdxf
    except ImportError:  # pragma: no cover
        out.append("  (ezdxf unavailable: drawing not inspected)")
        return
    try:
        doc = ezdxf.read(io.StringIO(data.decode("utf-8", "replace")))
    except Exception as exc:  # noqa: BLE001
        out.append(f"  ! the drawing does not parse: {exc}")
        return
    per = {}
    texts, all_text = [], []
    for e in doc.modelspace():
        lay = str(getattr(e.dxf, "layer", "")).upper()
        per[lay] = per.get(lay, 0) + 1
        if e.dxftype() in ("TEXT", "MTEXT"):
            body = str(getattr(e.dxf, "text", "") or e.plain_text()).strip()
            all_text.append(body[:200])
            if len(texts) < 8:
                texts.append(body[:60])
    layers = sorted(per)
    out.append(f"  layers: {len(layers)}; entities: {sum(per.values())}")
    empty = [l for l in layers if per[l] == 0]
    if empty:
        out.append(f"  ! layers with no entity: {', '.join(empty[:8])}")
    used = [l for l in layers if per[l] > 0]
    out.append("  entities per layer: " + ", ".join(f"{l}={per[l]}" for l in used[:10]))
    if texts:
        out.append("  text: " + " | ".join(texts)[:300])
    # Some tasks ask the drawing to declare both directions and the load basis on
    # its face and some do not (the seismic tasks design to LRFD), so this is
    # reported as a reading, not as a failure.
    flat = " ".join(all_text).upper()
    absent = [w for w in ("TRANSVERSE", "LONGITUDINAL", "ASD", "LRFD") if w not in flat]
    if absent:
        out.append("  the drawing's face does not state: " + ", ".join(absent))


def md_lines(data, out):
    text = data.decode("utf-8", "replace")
    heads = re.findall(r"(?m)^#{1,4}\s+(.+)$", text)
    out.append(f"  {len(text)} characters, {len(heads)} headings")
    if heads:
        out.append("  headings: " + " | ".join(heads)[:400])
    tables = text.count("\n|")
    out.append(f"  table lines: {tables}")


# ---------------------------------------------------------------- corpus check
CORPUS_TEXT = (".pdf", ".txt", ".md", ".csv", ".json", ".dxf", ".xlsx", ".xls",
               ".docx", ".xml")
SUSPECT_DOC = re.compile(r"supersed|obsolete|void|prelim|90_archive|2024|rev[ _]?0\b",
                         re.I)


def corpus_docs(root, cache="/tmp/ple-harness/corpus_docs.json"):
  """Text of each project document, keyed by its name, cached per container.

  The register is scored on document and clause, so a row can only be audited
  against each document separately: one big string of the corpus would make any
  clause look like it appears in the document the row cites.
  """
  entries = []
  for dirpath, dirnames, names in os.walk(root):
    # the standards library is part of the corpus a register may cite
    dirnames[:] = [d for d in dirnames
                   if d not in ("output", "templates", "__pycache__")
                   and not d.startswith(".")]
    for n in sorted(names):
      p = os.path.join(dirpath, n)
      low = n.lower()
      if not low.endswith(CORPUS_TEXT):
        continue
      try:
        st = os.stat(p)
      except OSError:
        continue
      entries.append((os.path.relpath(p, root), st.st_size, int(st.st_mtime), p))
  signature = abs(hash(tuple((e[0], e[1], e[2]) for e in entries)))
  try:
    with open(cache, encoding="utf-8") as f:
      blob = json.load(f)
    if blob.get("signature") == signature:
      return blob["docs"]
  except (OSError, ValueError):
    pass
  docs = {}
  for rel, _size, _mtime, p in entries:
    text = document_text(p)
    if text:
      docs[rel] = text
  try:
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    with open(cache, "w", encoding="utf-8") as f:
      json.dump({"signature": signature, "docs": docs}, f)
  except OSError:
    pass
  return docs


def document_text(path):
  low = path.lower()
  try:
    if low.endswith(".pdf"):
      import pymupdf
      doc = pymupdf.open(path)
      text = "\n".join(page.get_text() for page in doc)
      doc.close()
      return text
    if low.endswith((".xlsx", ".xls")):
      import openpyxl
      wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
      parts = []
      for ws in wb.worksheets:
        parts.append(ws.title)
        for row in ws.iter_rows(values_only=True):
          parts.append(" | ".join("" if c is None else str(c) for c in row))
      wb.close()
      return "\n".join(parts)
    if low.endswith(".docx"):
      import docx
      d = docx.Document(path)
      parts = [p.text for p in d.paragraphs]
      for table in d.tables:
        parts.extend(" | ".join(c.text.strip() for c in row.cells) for row in table.rows)
      return "\n".join(parts)
    with open(path, encoding="utf-8", errors="replace") as f:
      return f.read()
  except Exception:  # noqa: BLE001
    return ""


DOC_ALIAS_STOP = {"the", "of", "and", "for", "rev", "revision", "sheet", "plan",
                  "report", "schedule", "study", "data", "manual", "letter", "extract"}


def doc_keys(name):
  stem = re.sub(r"\.[a-z0-9]+$", "", os.path.basename(name), flags=re.I)
  keys = {t for t in re.split(r"[^A-Za-z0-9]+", stem.lower()) if len(t) > 1}
  return keys - DOC_ALIAS_STOP


def resolve_doc(cited, docs):
  """The corpus document a register row's document field names, or None."""
  want = doc_keys(cited)
  if not want:
    return None
  best, score = None, 0.0
  for rel in docs:
    have = doc_keys(rel)
    if not have:
      continue
    # a short code (EOR-NDDC-A2-S01) is the strongest signal, so weight by
    # how much of the citation the document's own name covers
    hit = len(want & have) / max(len(want), 1)
    if hit > score:
      best, score = rel, hit
  return best if score >= 0.5 else None


def clause_present(clause, text):
  """Does this clause number or heading appear in the document's text?"""
  c = str(clause or "").strip()
  if not c:
    return True
  for part in re.split(r"[;,/|]|\band\b", c):
    part = part.strip()
    if not part:
      continue
    pid = re.escape(part)
    if re.search(rf"(?m)^\s*{pid}[.)\s:]?\s", text):
      return True
    if re.search(rf"(?<![0-9A-Za-z]){pid}(?![0-9A-Za-z])", text):
      return True
    head = re.split(r"\s+", part)[0]
    if head and re.search(rf"(?m)^\s*{re.escape(head)}[.)\s:]?\s", text):
      return True
  return False


def numbers_absent(value, text):
  """Numbers in the row's value that this document never prints."""
  flat = re.sub(r"\s+", " ", text)
  out = []
  for m in re.finditer(r"[-+]?\d*\.?\d+", str(value or "")):
    try:
      v = float(m.group(0))
    except ValueError:
      continue
    if abs(v) >= 1900 and abs(v) <= 2100:  # a year, not a value
      continue
    shown = [f"{v:g}", f"{v:,.0f}", f"{v:.1f}", f"{v:.2f}", f"{v:.3f}"]
    if any(re.search(rf"(?<![0-9.]){re.escape(s)}(?![0-9])", flat) for s in shown):
      continue
    out.append(f"{v:g}")
  return out


REGISTER_COLUMNS = {
    "document": ("document", "doc", "reference", "source", "spec"),
    "clause": ("clause", "section", "para", "paragraph", "reference_clause"),
    "requirement": ("requirement", "requirement_text", "description"),
    "value": ("value", "values", "number"),
    "units": ("units", "unit"),
    "items": ("items", "items_bound", "item", "elements"),
}


def register_audit(files, root):
  """Checks every register row against the corpus, as the task's rules say.

  A row is charged when its document is not in the corpus, when its clause does
  not appear in the document it cites, or when a number it states is nowhere in
  that document. Rows citing a superseded revision or another project's study
  are flagged separately: only the task's own rules can settle those.
  """
  docs = corpus_docs(root)
  if not docs:
    return ["! register: the corpus could not be read, so no row was audited"], 0, 0
  rows, source = [], ""
  for name, data in sorted(files.items()):
    if not name.lower().endswith((".xlsx", ".xls")):
      continue
    try:
      sheets = read_xlsx(data)
    except Exception:  # noqa: BLE001
      continue
    for rep in sheets:
      if "register" not in rep["sheet"].lower() and "register" not in name.lower():
        continue
      idx = {}
      for i, h in enumerate(rep["headers"]):
        hn = norm(h)
        for key, names in REGISTER_COLUMNS.items():
          if hn in names and key not in idx:
            idx[key] = i
      if "document" not in idx:
        continue
      source = f"{name}[{rep['sheet']}]"
      for r in rep["rows"]:
        def cell(k):
          i = idx.get(k)
          return "" if i is None or i >= len(r) else "" if r[i] is None else str(r[i]).strip()
        if not any(cell(k) for k in ("document", "clause", "requirement", "value")):
          continue
        rows.append({"document": cell("document"), "clause": cell("clause"),
                     "requirement": cell("requirement"), "value": cell("value")})
  if not rows:
    return (["! no constraint register found in the archive: the sheet is named Register "
             "and every requirement you satisfied must be filed there"], 0, 0)
  out = []
  unresolved, bad_clause, bad_number, suspect = [], [], [], []
  for n, row in enumerate(rows, 1):
    rel = resolve_doc(row["document"], docs)
    if rel is None:
      unresolved.append(f"row {n}: '{row['document'][:60]}' is not a document of this "
                        f"corpus")
      continue
    if SUSPECT_DOC.search(os.path.basename(rel)):
      suspect.append(f"row {n}: cites {os.path.basename(rel)}, a superseded or other-scope "
                     f"document")
    text = docs[rel]
    if not clause_present(row["clause"], text):
      bad_clause.append(f"row {n}: clause '{row['clause'][:40]}' does not appear in "
                        f"{os.path.basename(rel)}")
    missing = numbers_absent(row["value"], text)
    if missing:
      bad_number.append(f"row {n}: value {', '.join(missing[:4])} is nowhere in "
                        f"{os.path.basename(rel)}")
  flawed = len({ln.split(":")[0] for ln in unresolved + bad_clause + bad_number})
  out.append(f"register: {source}, {len(rows)} row(s); {len(rows) - flawed} look "
             f"consistent, {flawed} carry a flag (a wrong row costs precision; below 0.60 "
             f"the register is void)")
  out.extend(f"! {ln}" for ln in unresolved[:6])
  out.extend(f"! {ln}" for ln in bad_clause[:6])
  out.extend(f"! {ln}" for ln in bad_number[:6])
  out.extend(f"! {ln}" for ln in suspect[:4])
  if len(unresolved) > 6 or len(bad_clause) > 6 or len(bad_number) > 6:
    out.append(f"! ... {len(unresolved) + len(bad_clause) + len(bad_number)} flagged in all")
  return out, len(rows), flawed


def corpus_text(root, cache="/tmp/ple-harness/corpus.txt"):
    """Extracted text of the task's project documents, cached per container."""
    if os.path.exists(cache) and os.path.getsize(cache) > 0:
        with open(cache, encoding="utf-8", errors="replace") as f:
            return f.read()
    parts = []
    for dirpath, dirnames, names in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("library", "output", "templates")
                       and not d.startswith(".")]
        for n in names:
            path = os.path.join(dirpath, n)
            low = n.lower()
            if os.path.getsize(path) > 4_000_000:
                continue
            try:
                if low.endswith(".pdf"):
                    import pymupdf
                    doc = pymupdf.open(path)
                    parts.extend(pg.get_text() for pg in doc)
                    doc.close()
                elif low.endswith((".xlsx", ".xls")):
                    for rep in read_xlsx(open(path, "rb").read()):
                        for row in rep["rows"]:
                            parts.append(" ".join(str(c) for c in row if c is not None))
                        parts.append(" ".join(rep["headers"]))
                elif low.endswith((".md", ".txt", ".csv", ".json", ".dxf")):
                    with open(path, encoding="utf-8", errors="replace") as f:
                        parts.append(f.read()[:2_000_000])
            except Exception:  # noqa: BLE001
                continue
    text = "\n".join(parts).upper()
    text = re.sub(r"\s+", " ", text)
    try:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        with open(cache, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass
    return text


def code_check(files, root):
    """Reports codes a schedule uses that no project document ever names."""
    corpus = corpus_text(root)
    missing = []
    for name in sorted(files):
        if not name.lower().endswith(".xlsx"):
            continue
        try:
            sheets = read_xlsx(files[name])
        except Exception:  # noqa: BLE001
            continue
        for rep in sheets:
            for i, h in enumerate(rep["headers"]):
                hn = norm(h)
                if not any(k in hn for k in ("code", "section", "member", "panel", "type",
                                             "assembly")):
                    continue
                vals = {str(r[i]).strip() for r in rep["rows"]
                        if i < len(r) and r[i] is not None and str(r[i]).strip()}
                absent = [v for v in sorted(vals) if v.upper() not in corpus]
                if absent:
                    missing.append(f"[{rep['sheet']}].{h}: {', '.join(absent[:4])}")
    return missing


# ---------------------------------------------------------------- checklist
def check_against(files, chk):
    """Assertions from the model's own checklist. Returns (pass, fail) lines."""
    ok, bad = [], []
    for name, spec in (chk.get("files") or {}).items():
        if name not in files:
            bad.append(f"{name}: missing from the archive")
            continue
        data = files[name]
        low = name.lower()
        if low.endswith(".xlsx"):
            try:
                sheets = {s["sheet"]: s for s in read_xlsx(data)}
            except Exception as exc:  # noqa: BLE001
                bad.append(f"{name}: does not open as a workbook ({exc})")
                continue
            for sname, sspec in (spec.get("sheets") or {}).items():
                rep = sheets.get(sname)
                if rep is None:
                    bad.append(f"{name}: no sheet '{sname}'")
                    continue
                h = [norm(x) for x in rep["headers"]]
                want = [norm(c) for c in sspec.get("columns") or []]
                missing = [c for c in want if c not in h]
                if missing:
                    bad.append(f"{name}[{sname}]: missing columns {', '.join(missing)}")
                if len(rep["rows"]) < int(sspec.get("min_rows", 0)):
                    bad.append(f"{name}[{sname}]: {len(rep['rows'])} rows < "
                               f"{sspec['min_rows']} required")
                if not missing and len(rep["rows"]) >= int(sspec.get("min_rows", 0)):
                    ok.append(f"{name}[{sname}]: {len(rep['rows'])} rows, columns present")
        elif low.endswith(".pdf"):
            try:
                import pymupdf
                doc = pymupdf.open(stream=data, filetype="pdf")
                pages = doc.page_count
                r = doc[0].rect
                text = " ".join(doc[i].get_text() for i in range(pages)).lower()
                doc.close()
            except Exception as exc:  # noqa: BLE001
                bad.append(f"{name}: does not open as a PDF ({exc})")
                continue
            if pages < int(spec.get("min_pages", 1)):
                bad.append(f"{name}: {pages} page(s) < {spec['min_pages']} required")
            if spec.get("letter") and not (abs(r.width - 612) <= 3 and abs(r.height - 792) <= 3):
                bad.append(f"{name}: page size is not US letter portrait")
            miss = [t for t in spec.get("text") or [] if t.lower() not in text]
            if miss:
                bad.append(f"{name}: text never mentions {', '.join(repr(m) for m in miss[:6])}")
            if pages >= int(spec.get("min_pages", 1)) and not miss:
                ok.append(f"{name}: {pages} page(s), required wording present")
        elif low.endswith(".dxf"):
            want = [l for l in spec.get("layers") or []]
            head = data.decode("utf-8", "replace").upper()
            defined, used = set(), {}
            try:
                import ezdxf
                doc = ezdxf.read(io.StringIO(data.decode("utf-8", "replace")))
                defined = {str(l.dxf.name).upper() for l in doc.layers}
                for e in doc.modelspace():
                    lay = str(getattr(e.dxf, "layer", "")).upper()
                    used[lay] = used.get(lay, 0) + 1
            except Exception:  # noqa: BLE001
                defined = {w for w in want if w.upper() in head}
            missed = [l for l in want if l.upper() not in defined]
            if missed:
                bad.append(f"{name}: no layer {', '.join(missed[:7])} "
                           f"({len(want) - len(missed)} of {len(want)} required)")
            else:
                blank_layers = [l for l in want if used.get(l.upper(), 0) == 0]
                if blank_layers:
                    bad.append(f"{name}: layer {', '.join(blank_layers[:6])} carries no "
                               f"entity")
            missed_text = [t for t in spec.get("text") or [] if t.upper() not in head]
            if missed_text:
                bad.append(f"{name}: text never says "
                           f"{', '.join(repr(m) for m in missed_text[:6])}")
            if not missed and not missed_text and not [
                    l for l in want if used.get(l.upper(), 0) == 0]:
                ok.append(f"{name}: all {len(want)} layer(s) present and carrying entities")
        else:
            text = data.decode("utf-8", "replace").lower()
            miss = [t for t in spec.get("text") or [] if t.lower() not in text]
            if miss:
                bad.append(f"{name}: text never mentions {', '.join(repr(m) for m in miss[:6])}")
            elif spec.get("text"):
                ok.append(f"{name}: required wording present")
    return ok, bad


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", required=True)
    ap.add_argument("--checklist")
    ap.add_argument("--corpus", help="task folder: also check that codes the schedules use "
                                     "appear somewhere in its documents")
    ap.add_argument("--register", action="store_true",
                    help="audit the constraint register rows against the corpus (needs "
                         "--corpus): the document, the clause and the numbers each row "
                         "states")
    ap.add_argument("--max-chars", type=int, default=7000)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    files, notes = read_zip(args.zip)
    report = {"zip": args.zip, "files": [], "notes": notes, "totals": []}
    cases = {}
    out = []
    out.append(f"archive: {len(files)} file(s), "
               f"{sum(len(v) for v in files.values()) / 1024:.0f} KiB")
    for n in notes:
        out.append(f"! {n}")
    for name in sorted(files):
        data = files[name]
        low = name.lower()
        out.append(f"- {name} ({len(data) / 1024:.0f} KiB)")
        try:
            if low.endswith(".xlsx"):
                for rep in read_xlsx(data):
                    sheet_lines(rep, out, cases)
                    t = xlsx_totals(rep)
                    if t:
                        report["totals"].append(t)
                report["files"].append({"name": name, "kind": "xlsx"})
            elif low.endswith(".pdf"):
                pdf_lines(data, out)
                report["files"].append({"name": name, "kind": "pdf"})
            elif low.endswith(".dxf"):
                dxf_lines(data, out)
                report["files"].append({"name": name, "kind": "dxf"})
            elif low.endswith((".md", ".txt", ".csv")):
                md_lines(data, out)
                report["files"].append({"name": name, "kind": "text"})
            else:
                report["files"].append({"name": name, "kind": "other"})
        except Exception as exc:  # noqa: BLE001
            out.append(f"  ! could not inspect: {type(exc).__name__}: {exc}")

    # One schedule usually carries every load case and the others follow it. A
    # sheet that covers fewer cases than its sibling is missing rows, not shorter.
    for column, sheets in cases.items():
        if len(sheets) < 2:
            continue
        ref = max(sheets.items(), key=lambda kv: len(kv[1]))
        thin = [(n, c) for n, c in sheets.items() if len(c) < len(ref[1])]
        if not thin or len(ref[1]) < 2:
            continue
        out.append(f"case coverage in '{column}': "
                   + ", ".join(f"[{n}] {len(c)}" for n, c in sheets.items()))
        for n, c in thin[:4]:
            missing = sorted(ref[1] - c)[:6]
            out.append(f"! [{n}] covers {len(c)} of the {len(ref[1])} cases [{ref[0]}] has; "
                       f"missing e.g. {', '.join(missing)}")

    if args.corpus and os.path.isdir(args.corpus):
        absent = code_check(files, args.corpus)
        for line in absent[:6]:
            out.append(f"! code the project documents never name -> invented? {line}")
        if absent:
            out.append("! a schedule that uses a code no document lists cannot be priced or "
                       "checked; use a code from the catalogue table exactly as printed")

    for t in report["totals"]:
        line = f"total in [{t['sheet']}] = {t['total']:,.2f}"
        if t["calc"] is not None:
            line += f"; quantity x unit_cost = {t['calc']:,.2f}"
            if abs(t["total"] - t["calc"]) > max(500.0, 0.02 * max(abs(t["calc"]), 1.0)):
                out.append(f"! {line}  <- these must agree")
            else:
                out.append(f"- {line}")
        else:
            out.append(f"- {line}")

    if args.checklist:
        if not os.path.exists(args.checklist):
            out.append(f"- no checklist at {args.checklist}; inventory only (run "
                       f"package_contract to write one)")
            args.checklist = None
    if args.checklist:
        try:
            chk = json.loads(open(args.checklist, encoding="utf-8").read())
        except Exception as exc:  # noqa: BLE001
            out.append(f"! checklist unreadable ({exc}); inventory only")
        else:
            ok, bad = check_against(files, chk)
            out.append("")
            out.append(f"checklist: {len(ok)} pass, {len(bad)} fail")
            for line in bad:
                out.append(f"  FAIL {line}")
            for line in ok[:20]:
                out.append(f"  pass {line}")

    if args.register and args.corpus and os.path.isdir(args.corpus):
        lines, n_rows, n_flagged = register_audit(files, args.corpus)
        report["register"] = {"rows": n_rows, "flagged": n_flagged}
        out.append("")
        out.extend(lines)
    elif args.register:
        out.append("! --register needs --corpus <task folder>")

    # The model reads the top of a long report first, so what has to be fixed is
    # repeated there rather than left for it to find.
    blockers = [ln for ln in out if ln.lstrip().startswith("!")]
    if blockers:
        head = [f"{len(blockers)} issue(s) an auditor would return; fix these first:"]
        head.extend("  " + b.lstrip("! ").strip()[:200] for b in blockers[:8])
        if len(blockers) > 8:
            head.append(f"  ... {len(blockers) - 8} more below")
        out = head + [""] + out

    text = "\n".join(out)
    if len(text) > args.max_chars:
        text = text[: args.max_chars] + f"\n[... trimmed at {args.max_chars} characters]"
    print(json.dumps({"report": text}) if args.json else text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
