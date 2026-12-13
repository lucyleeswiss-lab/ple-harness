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

"""One call that returns what a binary project file actually contains.

Run 4 lost five turns to the IFC model alone: each attempt opened the file,
walked one entity type, hit an attribute that did not exist on that type, and
tried again. Every one of those facts (panel marks with their property sets,
openings with their extents) is in the file, and this tool prints them in a
single, deterministic answer, in the units the task is graded in.

Modes, chosen by the file extension unless `--mode` says otherwise:

    --ifc    entities with their property sets and, for openings, the extents
             of their profile in feet
    --pdf    page-by-page text, or only the lines matching --grep
    --xlsx   every worksheet with its header row and typed rows
    --dxf    layers, entities per layer, polylines with their vertices, text
    --csv    the header and the first rows
    --docx   paragraphs and tables

    python3 doc_extract.py --file project/20_survey/model.ifc
    python3 doc_extract.py --file project/30_structural/criteria.pdf --grep "Kzt|Kz\\("
    python3 doc_extract.py --file project/70_procurement/CDS-B36.xlsx --sheet "Table 3"

The IFC reader is a plain STEP parser (ISO-10303-21), so it gives the same
answer whether or not `ifcopenshell` is installed.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sys

MM_TO_FT = 0.0032808398950131233


# ------------------------------------------------------------------ STEP / IFC
_ENTITY = re.compile(r"^#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*;\s*$", re.I)
_REF = re.compile(r"#(\d+)")
_STR = re.compile(r"'((?:[^']|'')*)'")


def step_entities(text):
  """Parses an IFC STEP file into {id: (TYPE, args_string)}.

  STEP arguments may contain quotes, escaped quotes and trailing comments, so
  the line is split on the first '=' and the type is read from the head.
  Continuation lines (a long argument list wrapped over lines) are joined.
  """
  out, pending = {}, ""
  for raw in text.splitlines():
    line = raw.strip()
    if not line:
      continue
    if pending:
      pending += " " + line
      if not pending.endswith(";"):
        continue
      line, pending = pending, ""
    if not line.startswith("#") or "=" not in line:
      continue
    if not line.endswith(";"):
      pending = line
      continue
    m = _ENTITY.match(line)
    if not m:
      continue
    out[int(m.group(1))] = (m.group(2).upper(), m.group(3))
  return out


def step_args(args):
  """Splits a STEP argument list on top-level commas, keeping quoted strings."""
  out, buf, depth, quote = [], "", 0, False
  for ch in args or "":
    if quote:
      buf += ch
      if ch == "'":
        quote = False
      continue
    if ch == "'":
      quote = True
      buf += ch
    elif ch == "(":
      depth += 1
      buf += ch
    elif ch == ")":
      depth -= 1
      buf += ch
    elif ch == "," and depth == 0:
      out.append(buf.strip())
      buf = ""
    else:
      buf += ch
  if buf.strip():
    out.append(buf.strip())
  return out


def arg_string(field):
  """The string value of one STEP argument, or ''."""
  s = step_strings(field or "")
  return s[0] if s else ""


def step_refs(args):
  return [int(x) for x in _REF.findall(args or "")]


def step_strings(args):
  return [s.replace("''", "'") for s in _STR.findall(args or "")]


def step_first_string(args):
  s = step_strings(args)
  return s[0] if s else ""


def property_values(ents, ids):
  """Reads IFCPROPERTYSINGLEVALUE referents into {name: value}."""
  props = {}
  for i in ids:
    ent = ents.get(i)
    if not ent or ent[0] != "IFCPROPERTYSINGLEVALUE":
      continue
    strings = step_strings(ent[1])
    name = strings[0] if strings else f"#{i}"
    value = None
    m = re.search(r"IFC[A-Z]+\(([-+0-9.eE]+)\)", ent[1])
    if m:
      try:
        value = float(m.group(1))
      except ValueError:
        value = m.group(1)
    else:
      tail = step_strings(ent[1])
      value = tail[-1] if len(tail) > 1 else (strings[-1] if strings else "")
      if value == name and len(strings) > 1:
        value = strings[-1]
      if match := re.search(r"\.([A-Z_]+)\.", ent[1]):
        value = match.group(1)
    props[name] = value
  return props


def ft(mm):
  return f"{mm * MM_TO_FT:,.2f} ft"


def convert_mm(name, value):
  """A millimetre property is reported with its value in feet beside it."""
  if isinstance(value, float) and ("mm" in name.lower() or name.lower().endswith("mm")):
    if any(k in name.lower() for k in ("thick", "width", "depth", "radius")):
      return f"{value:,.1f} mm ({value / 25.4:,.2f} in)"
    return f"{value:,.1f} mm ({ft(value)})"
  return f"{value:g}" if isinstance(value, float) else str(value)


def ifc_summary(path, max_rows=80):
  with open(path, encoding="utf-8", errors="replace") as f:
    text = f.read()
  ents = step_entities(text)
  heads = {}
  for i, (typ, _args) in ents.items():
    heads.setdefault(typ, []).append(i)

  # property set members: IfcRelDefinesByProperties -> object, pset
  obj_psets = {}
  pset_props = {}
  for i in heads.get("IFCPROPERTYSET", []):
    _t, args = ents[i]
    refs = step_refs(args)
    pset_props[i] = refs[-1:] and step_refs(args.split("(")[-1]) or []
    pset_props[i] = [r for r in refs if r in ents and ents[r][0] == "IFCPROPERTYSINGLEVALUE"]
  for i in heads.get("IFCRELDEFINESBYPROPERTIES", []):
    _t, args = ents[i]
    refs = step_refs(args)
    psets = [r for r in refs if ents.get(r, ("",))[0] == "IFCPROPERTYSET"]
    objects = [r for r in refs if r not in psets]
    for o in objects:
      for p in psets:
        obj_psets.setdefault(o, []).append(p)

  out = []
  names = {}
  m_schema = re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", text)
  schema = m_schema.group(1) if m_schema else "IFC"
  out.append(f"== IFC {os.path.basename(path)} ({schema}), "
             f"{sum(len(v) for v in heads.values())} entities, "
             f"{len(heads)} types")

  # products
  kinds = [("IFCWALL", "walls"), ("IFCWALLSTANDARDCASE", "walls"),
           ("IFCSLAB", "slabs"), ("IFCSPACE", "spaces"),
           ("IFCCOLUMN", "columns"), ("IFCBEAM", "beams"),
           ("IFCMEMBER", "members"), ("IFCPLATE", "plates")]
  # openings are listed below, with the wall each one voids
  opening_ids = heads.get("IFCOPENINGELEMENT", [])
  hosts = {}
  for i in heads.get("IFCRELVOIDSELEMENT", []):
    refs = step_refs(ents[i][1])
    holes = [r for r in refs if ents.get(r, ("",))[0] == "IFCOPENINGELEMENT"]
    walls = [r for r in refs if r not in holes]
    for o in holes:
      hosts[o] = walls
  seen = set()
  for typ, label in kinds:
    ids = heads.get(typ, [])
    if not ids:
      continue
    rows = []
    for i in ids:
      seen.add(i)
      _t, args = ents[i]
      fields = step_args(args)
      # IFC4 products lead with GlobalId, OwnerHistory, Name: the mark is the
      # third field, not the first string in the line.
      global_id = arg_string(fields[0]) if fields else ""
      name = arg_string(fields[2]) if len(fields) > 2 else ""
      props = {}
      for p in obj_psets.get(i, []):
        props.update(property_values(ents, pset_props.get(p, [])))
      parts = [f"{name or global_id or '#' + str(i)}"]
      if props:
        parts.append(" | ".join(f"{k}={convert_mm(k, v)}" for k, v in props.items()))
      rows.append(" | ".join(parts))
    out.append(f"-- {label} ({len(rows)})")
    out.extend("  " + r for r in rows[:max_rows])
    if len(rows) > max_rows:
      out.append(f"  ... {len(rows) - max_rows} more")

  # openings: the wall each voids, its property set, and the profile extent
  # when the file carries one
  if opening_ids:
    out.append(f"-- openings ({len(opening_ids)})")
  geo = []
  for i in opening_ids:
    _t, args = ents[i]
    fields = step_args(args)
    name = arg_string(fields[2]) if len(fields) > 2 else ""
    host = ""
    for h in hosts.get(i, []):
      hf = step_args(ents[h][1])
      host = arg_string(hf[2]) if len(hf) > 2 else ""
      host = host or f"#{h}"
    props = {}
    for p in obj_psets.get(i, []):
      props.update(property_values(ents, pset_props.get(p, [])))
    line = f"  {name or '#' + str(i)} | hosts {host or '?'}"
    if props:
      line += " | " + " | ".join(f"{k}={convert_mm(k, v)}" for k, v in props.items())
    out.append(line)
    pts = []
    for r in step_refs(args):
      ent = ents.get(r)
      if not ent:
        continue
      if ent[0] in ("IFCPOLYLINE", "IFCCARTESIANPOINTLIST3D",
                    "IFCCARTESIANPOINTLIST2D"):
        for q in step_refs(ent[1]):
          if ents.get(q, ("",))[0] == "IFCCARTESIANPOINT":
            nums = re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", ents[q][1])
            if len(nums) >= 2:
              pts.append((float(nums[0]), float(nums[1])))
    if pts:
      xs, ys = [p[0] for p in pts], [p[1] for p in pts]
      geo.append(f"  {name or '#' + str(i)} | hosts {host}"
                 f" | x {ft(min(xs))}..{ft(max(xs))} | y {ft(min(ys))}..{ft(max(ys))}"
                 f" | {len(pts)} profile point(s)")
  if geo:
    out.append(f"-- opening profile extents ({len(geo)})")
    out.extend(geo[:max_rows])

  other = {t: len(v) for t, v in heads.items()
           if not t.startswith("IFCPROPERTY") and t not in {
               typ for typ, _l in kinds} and t not in (
               "IFCRELDEFINESBYPROPERTIES", "IFCRELVOIDSELEMENT", "IFCCARTESIANPOINT",
               "IFCPOLYLINE", "IFCDIRECTION", "IFCAXIS2PLACEMENT3D", "IFCLOCALPLACEMENT",
               "IFCSIUNIT", "IFCUNITASSIGNMENT", "IFCORGANIZATION", "IFCPERSON",
               "IFCPERSONANDORGANIZATION", "IFCAPPLICATION", "IFCOWNERHISTORY",
               "IFCSHAPEREPRESENTATION", "IFCPRODUCTDEFINITIONSHAPE", "IFCEXTRUDEDAREASOLID",
               "IFCARBITRARYCLOSEDPROFILEDEF", "IFCRECTANGLEPROFILEDEF",
               "IFCAXIS2PLACEMENT2D", "IFCPRESENTATIONLAYERASSIGNMENT")}
  if other:
    out.append("-- other types: " + ", ".join(f"{k.lower()}={v}"
                                              for k, v in sorted(other.items())[:18]))
  return "\n".join(out)


# ------------------------------------------------------------------ other files
def pdf_text(path, grep=None, pages=None, max_rows=400):
  import pymupdf

  doc = pymupdf.open(path)
  out = [f"== PDF {os.path.basename(path)} ({doc.page_count} page(s))"]
  for i, page in enumerate(doc):
    if pages and (i + 1) not in pages:
      continue
    text = page.get_text()
    if grep:
      hits = [ln.strip() for ln in text.splitlines() if re.search(grep, ln, re.I)]
      if hits:
        out.append(f"-- page {i + 1}")
        out.extend("  " + h[:300] for h in hits[:40])
      continue
    out.append(f"-- page {i + 1} ({len(text)} chars)")
    out.extend("  " + ln.strip()[:300] for ln in text.splitlines() if ln.strip())
    if len(out) > max_rows:
      out.append("  [... pass --grep or --pages to narrow]")
      break
  doc.close()
  return "\n".join(out)


def xlsx_text(path, sheet=None, max_rows=60):
  import openpyxl

  wb = openpyxl.load_workbook(path, data_only=True)
  out = [f"== XLSX {os.path.basename(path)} "
         f"({', '.join(wb.sheetnames)})"]
  for ws in wb.worksheets:
    if sheet and sheet.lower() not in ws.title.lower():
      continue
    out.append(f"-- [{ws.title}] {ws.max_row} row(s) x {ws.max_column} column(s)")
    for n, row in enumerate(ws.iter_rows(values_only=True)):
      if n >= max_rows:
        out.append(f"  ... {max(0, (ws.max_row or 0) - max_rows)} more row(s)")
        break
      if row is None or all(c is None or str(c).strip() == "" for c in row):
        continue
      out.append("  " + " | ".join("" if c is None else str(c).strip()[:80]
                                   for c in row))
  wb.close()
  return "\n".join(out)


def dxf_text(path, max_rows=120):
  import ezdxf

  doc = ezdxf.readfile(path)
  per = {}
  polys, texts = [], []
  for e in doc.modelspace():
    lay = str(getattr(e.dxf, "layer", ""))
    per[lay] = per.get(lay, 0) + 1
    t = e.dxftype()
    if t == "LWPOLYLINE" and len(polys) < 40:
      pts = [(round(p[0], 2), round(p[1], 2)) for p in e.get_points("xy")]
      polys.append(f"  {lay} LWPOLYLINE closed={bool(e.closed)} {pts[:14]}")
    elif t in ("TEXT", "MTEXT") and len(texts) < 60:
      body = getattr(e.dxf, "text", "") or (e.plain_text() if hasattr(e, "plain_text") else "")
      texts.append(f"  {lay} {str(body).strip()[:120]}")
  out = [f"== DXF {os.path.basename(path)}: {len(doc.layers)} layer(s), "
         f"{sum(per.values())} entit(ies)"]
  out.append("  layers: " + ", ".join(sorted(per)))
  out.extend(f"  layer {l}: {c} entit(ies)" for l, c in sorted(per.items()))
  if polys:
    out.append("-- polylines")
    out.extend(polys[:max_rows])
  if texts:
    out.append("-- text")
    out.extend(texts[:max_rows])
  return "\n".join(out)


def csv_text(path, max_rows=30):
  with open(path, encoding="utf-8", errors="replace", newline="") as f:
    sample = f.read(4096)
    f.seek(0)
    try:
      dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
      dialect = csv.excel
    rows = list(csv.reader(f, dialect))
  out = [f"== CSV {os.path.basename(path)}: {len(rows)} row(s), "
         f"{len(rows[0]) if rows else 0} column(s)"]
  out.extend("  " + " | ".join(c[:60] for c in r) for r in rows[:max_rows])
  if len(rows) > max_rows:
    out.append(f"  ... {len(rows) - max_rows} more row(s)")
  return "\n".join(out)


def text_lines(path, grep=None, max_rows=200):
  """A prose or markup document: its lines, or only those matching `grep`."""
  with open(path, encoding="utf-8", errors="replace") as f:
    lines = f.read().splitlines()
  out = [f"== TEXT {os.path.basename(path)} ({len(lines)} line(s))"]
  for ln in lines:
    if grep and not re.search(grep, ln, re.I):
      continue
    if ln.strip():
      out.append("  " + ln.strip()[:300])
    if len(out) > max_rows:
      out.append("  [...] narrowed by --grep" if grep else "  [...] pass --grep to narrow]")
      break
  return "\n".join(out)


def docx_text(path, max_rows=200):
  import docx

  d = docx.Document(path)
  out = [f"== DOCX {os.path.basename(path)}"]
  for p in d.paragraphs:
    if p.text.strip():
      out.append("  " + p.text.strip()[:300])
  for table in d.tables:
    out.append("-- table")
    for row in table.rows:
      out.append("  " + " | ".join(c.text.strip()[:60] for c in row.cells))
  return "\n".join(out[:max_rows])


def main(argv=None):
  ap = argparse.ArgumentParser()
  ap.add_argument("--file", required=True)
  ap.add_argument("--mode", choices=("ifc", "pdf", "xlsx", "dxf", "csv", "docx",
                                     "text"))
  ap.add_argument("--grep", help="pdf: only lines matching this regular expression")
  ap.add_argument("--pages", help="pdf: comma-separated page numbers, 1-based")
  ap.add_argument("--sheet", help="xlsx: only worksheets whose name contains this")
  ap.add_argument("--max-rows", type=int, default=120)
  ap.add_argument("--max-chars", type=int, default=7000)
  args = ap.parse_args(argv)

  path = args.file
  if not os.path.exists(path):
    print(f"error: {path} does not exist")
    return 2
  ext = os.path.splitext(path)[1].lower().lstrip(".")
  mode = args.mode or {"ifc": "ifc", "pdf": "pdf", "xlsx": "xlsx", "xls": "xlsx",
                       "dxf": "dxf", "csv": "csv", "docx": "docx", "md": "text",
                       "txt": "text", "json": "text", "xml": "text"}.get(ext)
  if not mode:
    print(f"error: no reader for '{ext}'; pass --mode")
    return 2
  try:
    if mode == "ifc":
      text = ifc_summary(path, args.max_rows)
    elif mode == "pdf":
      pages = [int(x) for x in re.split(r"[,\s]+", args.pages or "") if x.strip()]
      text = pdf_text(path, args.grep, pages or None, args.max_rows)
    elif mode == "xlsx":
      text = xlsx_text(path, args.sheet, args.max_rows)
    elif mode == "dxf":
      text = dxf_text(path, args.max_rows)
    elif mode == "csv":
      text = csv_text(path, args.max_rows)
    elif mode == "docx":
      text = docx_text(path, args.max_rows)
    else:
      text = text_lines(path, args.grep, args.max_rows)
  except Exception as exc:  # noqa: BLE001
    print(f"error: could not read {path}: {type(exc).__name__}: {exc}")
    return 1
  if len(text) > args.max_chars:
    text = text[: args.max_chars] + f"\n[... trimmed at {args.max_chars} characters]"
  print(text)
  return 0


if __name__ == "__main__":
  sys.exit(main())
