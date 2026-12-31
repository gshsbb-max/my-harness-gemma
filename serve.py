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

"""Plan-work-verify harness with PDF, CAD, BIM, table, and math verification tools."""

import ast
import asyncio
from collections import Counter
import csv
import io
import json
import os
import re
import tempfile
import textwrap

import ezdxf
import ifcopenshell
import openai
import openpyxl
from pypdf import PdfReader
import taskbridge

MODEL = os.environ["MODEL_NAME"]
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS) else "high"
)
WRAP_UP_SEC = 240
WRAP_UP = {
    "role": "user",
    "content": "Time is up for this step. Stop and reply with your answer.",
}
RESULT_CHARS = 20_000
RETRY_WAITS = (5, 15, 30, 60, 120)
CONTEXT_FULL = re.compile(r"context[_ -]?(?:length|window)|too many tokens|maximum (?:context|prompt)|longer than the context|prompt is too long|exceeds the context", re.I)
CUT_KEEP = 1000
MAX_NUDGES = 3
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
CACHE_MARK = "claude" in MODEL.lower()

PLAN_SHARE = 0.1
CHECK_SHARE = 0.25
MIN_STEP_SEC = 120
MAX_FIX_ROUNDS = 2

client = openai.AsyncOpenAI(max_retries=5, timeout=1800)

PLANNER = """You plan an engineering task that another engineer will carry out in a Linux container with no internet \
access. Inspect the task's files with your tools (bash starts in {workdir}), and use inspect_pdf, search_pdf, \
inspect_dxf, inspect_ifc, and inspect_table for structured or CAD/BIM inputs, but do not create or change any file. \
Then reply with the plan: each deliverable with its exact path and format, what it must contain, safety and physical \
feasibility constraints to satisfy, the exact input files/data and deterministic method to use, and how to verify it."""

WORKER = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. A plan for the task follows it; use it, and correct it where the files \
show it is wrong. Compute and check margins with code or calc_check, not by hand. Check dimensions, units, \
sign conventions, and physical feasibility so no hard constraint is violated. Write each deliverable exactly where \
and in the format the task asks, then re-open or inspect it to verify it is non-empty and accurate. When you are \
done, reply without calling a tool: a short summary of each deliverable, where it is, and the key results."""

VERIFIER = """You check an engineer's work on a task in a Linux container. You get the task, the plan, and the \
engineer's summary of what was delivered. Open and verify every deliverable with your tools (bash starts in {workdir}) \
against the task: the exact path, the format, every part the task asks for, physical feasibility and units, and key \
calculations recomputed. Check (1) units and datum crosswalks against source inputs, (2) causal separation that distinguishes shared/systemic bias from single-path faults and falsifies competing causes with data, and (3) scoped rework boundaries tied strictly to verified root causes. Do not create or change any file. If everything holds, reply with the single word PASS and \
nothing else. Otherwise reply with a numbered list of the gaps, each specific enough to fix."""


def tool(name, description, properties, required):
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": properties,
              "required": required,
          },
      },
  }


TOOLS = [
    tool(
        "bash",
        "Run a bash command (120 s limit) and return its exit code and output.",
        {"command": {"type": "string"}},
        ["command"],
    ),
    tool(
        "read_file",
        "Read a text file from the task container.",
        {"path": {"type": "string"}},
        ["path"],
    ),
    tool(
        "write_file",
        "Create or overwrite a file in the task container; parent folders are created.",
        {"path": {"type": "string"}, "content": {"type": "string"}},
        ["path", "content"],
    ),
    tool(
        "inspect_pdf",
        "Extract text from a bounded 1-indexed page slice of a PDF in the task container (up to 5 pages per call).",
        {
            "path": {"type": "string"},
            "start_page": {"type": "integer"},
            "end_page": {"type": "integer"},
            "max_chars_per_page": {"type": "integer"},
        },
        ["path"],
    ),
    tool(
        "search_pdf",
        "Search a PDF in the task container for a keyword or phrase and return matching page numbers and snippets.",
        {
            "path": {"type": "string"},
            "query": {"type": "string"},
            "max_hits": {"type": "integer"},
        },
        ["path", "query"],
    ),
    tool(
        "inspect_dxf",
        "Inspect a DXF CAD file: DXF version, layer names, entity counts, bounding box, and text/dimension callouts.",
        {
            "path": {"type": "string"},
            "max_annotations": {"type": "integer"},
        },
        ["path"],
    ),
    tool(
        "inspect_ifc",
        "Inspect an IFC BIM file: schema, storeys, element type counts, and property/quantity samples.",
        {
            "path": {"type": "string"},
            "max_props": {"type": "integer"},
        },
        ["path"],
    ),
    tool(
        "inspect_table",
        "Inspect a CSV, TSV, or XLSX file: sheets, columns, row counts, numeric summaries, and a bounded row slice.",
        {
            "path": {"type": "string"},
            "sheet": {"type": "string"},
            "start_row": {"type": "integer"},
            "max_rows": {"type": "integer"},
        },
        ["path"],
    ),
    tool(
        "calc_check",
        "Safely evaluate an arithmetic expression, optionally convert units, and check min/max engineering limits.",
        {
            "expression": {"type": "string"},
            "from_unit": {"type": "string"},
            "to_unit": {"type": "string"},
            "min_limit": {"type": "number"},
            "max_limit": {"type": "number"},
        },
        ["expression"],
    ),
]
READ_ONLY = [t for t in TOOLS if t["function"]["name"] != "write_file"]


def clip(text):
  if len(text) <= RESULT_CHARS:
    return text
  half = RESULT_CHARS // 2
  return (
      f"{text[:half]}\n[... {len(text) - RESULT_CHARS} characters cut"
      f" ...]\n{text[-half:]}"
  )


def marked(messages):
  if not CACHE_MARK or "gemini-4-" in MODEL.lower():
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


def _inspect_pdf_bytes(
    pdf_bytes: bytes,
    path: str,
    start_page: int,
    end_page: int,
    max_chars_per_page: int,
) -> str:
  reader = PdfReader(io.BytesIO(pdf_bytes))
  total_pages = len(reader.pages)
  if total_pages == 0:
    return json.dumps({"ok": True, "path": path, "total_pages": 0, "pages": []})

  s = max(1, min(int(start_page), total_pages))
  e = max(s, min(int(end_page), total_pages, s + 4))
  cap = max(200, min(int(max_chars_per_page), 8000))

  pages_out = []
  empty_pages = []
  for p_num in range(s, e + 1):
    raw_text = reader.pages[p_num - 1].extract_text() or ""
    cleaned = " ".join(raw_text.split())
    if not cleaned:
      empty_pages.append(p_num)
    pages_out.append({
        "page": p_num,
        "chars": len(cleaned),
        "text": cleaned[:cap],
        "truncated": len(cleaned) > cap,
    })

  return json.dumps(
      {
          "ok": True,
          "path": path,
          "total_pages": total_pages,
          "page_range": [s, e],
          "empty_text_pages": empty_pages,
          "pages": pages_out,
      },
      ensure_ascii=False,
  )


def _search_pdf_bytes(
    pdf_bytes: bytes, path: str, query: str, max_hits: int
) -> str:
  needle = _as_text(query).strip().lower()
  if not needle:
    return json.dumps({"ok": False, "error": "query cannot be empty"})

  reader = PdfReader(io.BytesIO(pdf_bytes))
  limit = max(1, min(int(max_hits), 25))
  hits = []
  for idx, page in enumerate(reader.pages, start=1):
    text = " ".join((page.extract_text() or "").split())
    pos = text.lower().find(needle)
    if pos != -1:
      start = max(0, pos - 120)
      end = min(len(text), pos + len(needle) + 160)
      hits.append({"page": idx, "snippet": text[start:end]})
      if len(hits) >= limit:
        break

  return json.dumps(
      {
          "ok": True,
          "path": path,
          "query": query,
          "total_pages": len(reader.pages),
          "hits_count": len(hits),
          "hits": hits,
      },
      ensure_ascii=False,
  )


def _inspect_dxf_bytes(dxf_bytes: bytes, path: str, max_annotations: int) -> str:
  cap = max(1, min(int(max_annotations), 80))
  tmp_path = None
  try:
    with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tmp:
      tmp.write(dxf_bytes)
      tmp_path = tmp.name
    doc = ezdxf.readfile(tmp_path)
  finally:
    if tmp_path and os.path.exists(tmp_path):
      os.remove(tmp_path)

  msp = doc.modelspace()
  entity_counts = Counter()
  xs, ys, zs = [], [], []
  annotations = []

  def record_pt(pt):
    if pt is None:
      return
    try:
      xs.append(float(pt.x))
      ys.append(float(pt.y))
      zs.append(float(pt.z))
    except (AttributeError, TypeError, ValueError):
      pass

  for ent in msp:
    etype = ent.dxftype()
    entity_counts[etype] += 1
    if etype == "LINE":
      record_pt(ent.dxf.start)
      record_pt(ent.dxf.end)
    elif etype in ("CIRCLE", "ARC"):
      record_pt(ent.dxf.center)
      r = abs(float(getattr(ent.dxf, "radius", 0.0) or 0.0))
      if xs and ys:
        xs.extend([xs[-1] - r, xs[-1] + r])
        ys.extend([ys[-1] - r, ys[-1] + r])
    elif etype == "LWPOLYLINE":
      for pt in ent.get_points("xy"):
        xs.append(float(pt[0]))
        ys.append(float(pt[1]))
    elif etype == "POLYLINE":
      for v in ent.vertices:
        record_pt(getattr(v.dxf, "location", None))
    elif etype == "INSERT":
      record_pt(getattr(ent.dxf, "insert", None))
    elif etype == "TEXT" and len(annotations) < cap:
      record_pt(getattr(ent.dxf, "insert", None))
      txt = (ent.dxf.text or "").strip()
      if txt:
        annotations.append({"type": "TEXT", "layer": ent.dxf.layer, "text": txt})
    elif etype == "MTEXT" and len(annotations) < cap:
      record_pt(getattr(ent.dxf, "insert", None))
      txt = " ".join((ent.plain_text() or "").split())
      if txt:
        annotations.append({"type": "MTEXT", "layer": ent.dxf.layer, "text": txt})
    elif etype == "DIMENSION" and len(annotations) < cap:
      txt = (getattr(ent.dxf, "text", "") or "").strip()
      measurement = getattr(ent, "get_measurement", lambda: None)()
      annotations.append({
          "type": "DIMENSION",
          "layer": ent.dxf.layer,
          "text": txt,
          "measurement": measurement,
      })

  bounds = None
  if xs and ys:
    bounds = {
        "x": [min(xs), max(xs)],
        "y": [min(ys), max(ys)],
        "z": [min(zs), max(zs)] if zs else [0.0, 0.0],
    }

  layers = [layer.dxf.name for layer in doc.layers]
  return json.dumps(
      {
          "ok": True,
          "path": path,
          "dxf_version": doc.dxfversion,
          "layer_count": len(layers),
          "layers": layers[:100],
          "modelspace_entities": sum(entity_counts.values()),
          "entity_counts": dict(entity_counts.most_common(40)),
          "bounds": bounds,
          "annotations_sample": annotations,
      },
      ensure_ascii=False,
  )


def _inspect_ifc_bytes(ifc_bytes: bytes, path: str, max_props: int) -> str:
  prop_cap = max(1, min(int(max_props), 60))
  tmp_path = None
  try:
    with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as tmp:
      tmp.write(ifc_bytes)
      tmp_path = tmp.name
    model = ifcopenshell.open(tmp_path)
  finally:
    if tmp_path and os.path.exists(tmp_path):
      os.remove(tmp_path)

  products = model.by_type("IfcProduct")
  class_counts = Counter(p.is_a() for p in products)
  storeys = [
      {"name": getattr(s, "Name", None), "elevation": getattr(s, "Elevation", None)}
      for s in model.by_type("IfcBuildingStorey")
  ]

  pset_samples = []
  for pset in model.by_type("IfcPropertySet"):
    if len(pset_samples) >= prop_cap:
      break
    props = {}
    for prop in getattr(pset, "HasProperties", []) or []:
      pname = getattr(prop, "Name", None)
      val = getattr(getattr(prop, "NominalValue", None), "wrappedValue", None)
      if pname is not None:
        props[pname] = val
    if props:
      pset_samples.append({"pset": getattr(pset, "Name", None), "properties": props})

  qset_samples = []
  for qset in model.by_type("IfcElementQuantity"):
    if len(qset_samples) >= prop_cap:
      break
    quants = {}
    for q in getattr(qset, "Quantities", []) or []:
      qname = getattr(q, "Name", None)
      for attr in ("LengthValue", "AreaValue", "VolumeValue", "WeightValue", "CountValue"):
        if hasattr(q, attr) and getattr(q, attr) is not None:
          quants[qname] = getattr(q, attr)
          break
    if quants:
      qset_samples.append({"qset": getattr(qset, "Name", None), "quantities": quants})

  return json.dumps(
      {
          "ok": True,
          "path": path,
          "schema": model.schema,
          "total_products": len(products),
          "top_element_types": dict(class_counts.most_common(35)),
          "storeys": storeys[:50],
          "property_sets_sample": pset_samples,
          "quantity_sets_sample": qset_samples,
      },
      ensure_ascii=False,
  )


def _summarize_rows(headers, rows):
  stats = {}
  for idx, col in enumerate(headers):
    key = col if col else f"col_{idx}"
    nums = []
    for r in rows:
      if idx < len(r):
        raw = str(r[idx]).strip().replace(",", "")
        try:
          nums.append(float(raw))
        except ValueError:
          pass
    if nums:
      stats[key] = {
          "count": len(nums),
          "min": min(nums),
          "max": max(nums),
          "mean": round(sum(nums) / len(nums), 6),
      }
  return stats


def _inspect_table_bytes(
    raw_bytes: bytes, path: str, sheet: str | None, start_row: int, max_rows: int
) -> str:
  ext = os.path.splitext(path.lower())[1]
  row_cap = max(1, min(int(max_rows), 100))
  start = max(0, int(start_row))

  if ext == ".xlsx":
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    sheet_names = wb.sheetnames
    target_sheet = sheet if sheet in sheet_names else sheet_names[0]
    ws = wb[target_sheet]
    all_rows = [list(r) for r in ws.iter_rows(values_only=True)]
    headers = [str(c) if c is not None else "" for c in (all_rows[0] if all_rows else [])]
    data_rows = all_rows[1:] if len(all_rows) > 1 else []
    sliced = data_rows[start : start + row_cap]
    return json.dumps(
        {
            "ok": True,
            "path": path,
            "sheets": sheet_names,
            "active_sheet": target_sheet,
            "columns": headers,
            "total_data_rows": len(data_rows),
            "row_range": [start, start + len(sliced)],
            "numeric_summary": _summarize_rows(headers, data_rows),
            "rows": sliced,
        },
        ensure_ascii=False,
        default=str,
    )

  delimiter = "\t" if ext == ".tsv" else ","
  text = raw_bytes.decode("utf-8-sig", errors="replace")
  reader = csv.reader(io.StringIO(text), delimiter=delimiter)
  all_rows = list(reader)
  headers = all_rows[0] if all_rows else []
  data_rows = all_rows[1:] if len(all_rows) > 1 else []
  sliced = data_rows[start : start + row_cap]
  return json.dumps(
      {
          "ok": True,
          "path": path,
          "delimiter": delimiter,
          "columns": headers,
          "total_data_rows": len(data_rows),
          "row_range": [start, start + len(sliced)],
          "numeric_summary": _summarize_rows(headers, data_rows),
          "rows": sliced,
      },
      ensure_ascii=False,
  )


_ALLOWED_BINOPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
    ast.Pow: lambda a, b: a ** b,
}
_ALLOWED_UNARYOPS = {
    ast.UAdd: lambda a: +a,
    ast.USub: lambda a: -a,
}
_UNIT_FACTORS_TO_SI = {
    "mm": 1e-3,
    "cm": 1e-2,
    "m": 1.0,
    "km": 1e3,
    "in": 0.0254,
    "ft": 0.3048,
    "n": 1.0,
    "kn": 1e3,
    "pa": 1.0,
    "kpa": 1e3,
    "mpa": 1e6,
    "w": 1.0,
    "kw": 1e3,
}
_UNIT_GROUPS = {
    "mm": "length", "cm": "length", "m": "length", "km": "length", "in": "length", "ft": "length",
    "n": "force", "kn": "force",
    "pa": "pressure", "kpa": "pressure", "mpa": "pressure",
    "w": "power", "kw": "power",
}


def _eval_ast_num(node):
  if isinstance(node, ast.Expression):
    return _eval_ast_num(node.body)
  if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
    return float(node.value)
  if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARYOPS:
    return _ALLOWED_UNARYOPS[type(node.op)](_eval_ast_num(node.operand))
  if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BINOPS:
    return _ALLOWED_BINOPS[type(node.op)](_eval_ast_num(node.left), _eval_ast_num(node.right))
  raise ValueError(f"Unsupported expression construct: {type(node).__name__}")


def _calc_check(
    expression: str,
    from_unit: str | None = None,
    to_unit: str | None = None,
    min_limit: float | None = None,
    max_limit: float | None = None,
) -> str:
  tree = ast.parse(expression, mode="eval")
  raw_val = _eval_ast_num(tree)
  val = raw_val

  if from_unit or to_unit:
    if not (from_unit and to_unit):
      return json.dumps({"ok": False, "error": "Both from_unit and to_unit are required for unit conversion."})
    u_from = _as_text(from_unit).strip().lower()
    u_to = _as_text(to_unit).strip().lower()
    if u_from not in _UNIT_FACTORS_TO_SI or u_to not in _UNIT_FACTORS_TO_SI:
      return json.dumps({"ok": False, "error": f"Unsupported unit conversion: {from_unit} -> {to_unit}"})
    if _UNIT_GROUPS[u_from] != _UNIT_GROUPS[u_to]:
      return json.dumps({"ok": False, "error": f"Incompatible unit dimensions: {from_unit} -> {to_unit}"})
    val = raw_val * (_UNIT_FACTORS_TO_SI[u_from] / _UNIT_FACTORS_TO_SI[u_to])

  checks = []
  ok_limits = True
  if min_limit is not None:
    passed = val >= float(min_limit)
    ok_limits = ok_limits and passed
    checks.append({"type": "min_limit", "limit": float(min_limit), "margin": val - float(min_limit), "passed": passed})
  if max_limit is not None:
    passed = val <= float(max_limit)
    ok_limits = ok_limits and passed
    checks.append({"type": "max_limit", "limit": float(max_limit), "margin": float(max_limit) - val, "passed": passed})

  return json.dumps(
      {
          "ok": True,
          "expression": expression,
          "raw_value": raw_val,
          "value": val,
          "unit": to_unit or from_unit,
          "all_limits_passed": ok_limits,
          "limit_checks": checks,
      },
      ensure_ascii=False,
  )


def deterministic_feasibility_flags(summary_text: str) -> list[str]:
  """Deterministic checks for placeholders and non-positive physical quantities."""
  flags = []
  if re.search(r"\b(TODO|TBD|FIXME|placeholder)\b", summary_text, re.I):
    flags.append("Unfinished placeholder marker (TODO/TBD/FIXME/placeholder) found in summary.")
  for match in re.finditer(
      r"(?:clearance|length|width|height|diameter|thickness|span|radius|load|force|pressure|stress|power|capacity)\s*(?:of|=|:)?\s*(-?\d+(?:\.\d+)?)\s*(mm|cm|m|km|ft|in|n|kn|pa|kpa|mpa|w|kw)\b",
      summary_text,
      re.I,
  ):
    if float(match.group(1)) <= 0:
      flags.append(f"Non-positive physical quantity reported: {match.group(0)}.")
  return flags


async def run_tool(session, fn):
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
    if name == "inspect_pdf":
      raw_bytes = await session.read_file(args["path"])
      return clip(
          _inspect_pdf_bytes(
              raw_bytes,
              args["path"],
              args.get("start_page", 1),
              args.get("end_page", 3),
              args.get("max_chars_per_page", 2500),
          )
      )
    if name == "search_pdf":
      raw_bytes = await session.read_file(args["path"])
      return clip(
          _search_pdf_bytes(
              raw_bytes,
              args["path"],
              args["query"],
              args.get("max_hits", 10),
          )
      )
    if name == "inspect_dxf":
      raw_bytes = await session.read_file(args["path"])
      return clip(
          _inspect_dxf_bytes(
              raw_bytes,
              args["path"],
              args.get("max_annotations", 30),
          )
      )
    if name == "inspect_ifc":
      raw_bytes = await session.read_file(args["path"])
      return clip(
          _inspect_ifc_bytes(
              raw_bytes,
              args["path"],
              args.get("max_props", 25),
          )
      )
    if name == "inspect_table":
      raw_bytes = await session.read_file(args["path"])
      return clip(
          _inspect_table_bytes(
              raw_bytes,
              args["path"],
              args.get("sheet"),
              args.get("start_row", 0),
              args.get("max_rows", 25),
          )
      )
    if name == "calc_check":
      return clip(
          _calc_check(
              args["expression"],
              args.get("from_unit"),
              args.get("to_unit"),
              args.get("min_limit"),
              args.get("max_limit"),
          )
      )
    return f"error: there is no tool named {name}"
  except (taskbridge.TaskError, KeyError, ValueError, OSError, SyntaxError) as exc:
    return f"error: {type(exc).__name__}: {exc}"


async def recover(session, messages, exc, waits, until):
  status = getattr(exc, "status_code", None)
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


def conversation(system, session, prompt):
  return [
      {"role": "system", "content": system.format(workdir=session.workdir)},
      {"role": "user", "content": prompt},
  ]





# === PLE_CTX_GUARD_V7 ===
def _compact_messages(messages, keep_tool_tail=4, max_tool_chars=None, max_total_chars=None, keep_last=None, max_chars=None):
  if not isinstance(messages, list):
    return messages
  keep_n = keep_last if keep_last is not None else keep_tool_tail
  cap_chars = max_chars if max_chars is not None else max_tool_chars
  if cap_chars is None:
    env_cap = os.environ.get('PLE_MAX_TOOL_CHARS', '').strip()
    cap_chars = int(env_cap) if env_cap.isdigit() else 16000
  total_cap = max_total_chars
  if total_cap is None:
    env_total = os.environ.get('PLE_MAX_TOTAL_CHARS', '').strip()
    total_cap = int(env_total) if env_total.isdigit() else 320000
  total = sum(len(str(m.get('content', ''))) for m in messages if isinstance(m, dict))
  if total <= total_cap:
    return messages
  tool_idxs = [i for i, m in enumerate(messages) if isinstance(m, dict) and m.get('role') == 'tool']
  protected = set(tool_idxs[-keep_n:]) if keep_n > 0 else set()
  tag = chr(10) + '[trimmed for ctx]'
  for i in tool_idxs:
    if i in protected:
      continue
    c = messages[i].get('content')
    if isinstance(c, str) and len(c) > cap_chars:
      messages[i] = dict(messages[i])
      messages[i]['content'] = c[:cap_chars] + tag
  return messages

async def agent(session, messages, tools, until, final=False):
  nudges, head, waits = 0, "", iter(RETRY_WAITS)
  while True:
    left = session.time_left()
    wrap_up = left is not None and left < until
    if wrap_up and messages[-1:] != [WRAP_UP]:
      messages.append(dict(WRAP_UP))
    if left is None:
      timeout = None
    elif wrap_up:
      timeout = min(WRAP_UP_SEC, left)
    else:
      timeout = left - until
    _compact_messages(messages)
    try:
      reply = await asyncio.wait_for(
          client.chat.completions.create(
              model=MODEL,
              messages=marked(messages),
              tools=tools,
              tool_choice="none" if wrap_up else "auto",
              reasoning_effort="low" if wrap_up else EFFORT,
              max_completion_tokens=MAX_OUTPUT_TOKENS,
          ),
          timeout,
      )
    except asyncio.TimeoutError:
      if wrap_up:
        return head
      continue
    except openai.APIError as exc:
      if await recover(session, messages, exc, waits, until):
        continue
      raise
    waits = iter(RETRY_WAITS)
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
    if final and text:
      session.final_message = text
    turn = message.model_dump(exclude_none=True)
    if wrap_up or not message.tool_calls:
      turn.pop("tool_calls", None)
      if message.content:
        messages.append(turn)
      if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
        return text
      nudges, head = nudges + 1, text
      messages.append({
          "role": "user",
          "content": (
              "Your reply was cut off; continue where it stopped."
              if cut
              else "Continue, and finish with your answer."
          ),
      })
      continue
    nudges, head = 0, ""
    messages.append(turn)
    for call in turn["tool_calls"]:
      await session.log(
          f"{call['function']['name']} {call['function']['arguments'][:200]}"
      )
      content = await run_tool(session, call["function"])
      messages.append(
          {"role": "tool", "tool_call_id": call["id"], "content": content}
      )
    if left is not None:
      messages[-1]["content"] += (
          f"\n[{int((session.time_left() - until) // 60)} minutes left for this"
          " step]"
      )




def _as_text(val) -> str:
  if val is None:
    return ""
  if isinstance(val, str):
    return val
  if isinstance(val, dict):
    for k in ("text", "content", "message", "output", "verdict", "summary"):
      v = val.get(k)
      if isinstance(v, str) and v.strip():
        return v
    return str(val)
  return str(val)



# === GENERIC_DELIVERABLE_CONTRACT ===
async def deliverable_gate_flags(session, task: str) -> list[str]:
  roots = sorted(set(
      re.findall(r"(/(?:filesystem|app/files)/[A-Za-z0-9_./-]+)", task)
  ))
  if not roots:
    m = re.search(r"(/filesystem/[A-Za-z0-9_.-]+)", task)
    roots = [m.group(1) if m else "/filesystem"]
  payload = textwrap.dedent(f"""
import os, zipfile
roots = {roots[:8]!r}
text_exts = ('.md', '.txt', '.csv', '.tsv', '.json', '.yaml', '.yml', '.py', '.sh')
candidate_dirs = []
for r in roots:
    for d in (os.path.join(r, 'output'), r):
        if os.path.isdir(d) and d not in candidate_dirs:
            candidate_dirs.append(d)
flags = []
found_files = 0
seen_basenames = []
for out_dir in candidate_dirs:
    for cur, _, fnames in os.walk(out_dir):
        for f in fnames:
            fp = os.path.join(cur, f)
            if not os.path.isfile(fp):
                continue
            found_files += 1
            seen_basenames.append(f.lower())
            sz = os.path.getsize(fp)
            if sz == 0:
                flags.append('ZERO_BYTE_FILE:' + fp)
                continue
            low = f.lower()
            if low.endswith(text_exts) and sz < 32:
                try:
                    raw = open(fp, 'rb').read(256).decode('utf-8', errors='replace').strip()
                    if len(raw) < 16:
                        flags.append('STUB_DELIVERABLE:' + fp)
                except Exception as e:
                    flags.append('TEXT_READ_ERROR:' + fp + ':' + str(e))
            if low.endswith(('.zip', '.xlsx', '.docx')):
                try:
                    with zipfile.ZipFile(fp, 'r') as zf:
                        bad = zf.testzip()
                        if bad:
                            flags.append('CORRUPT_ZIP:' + bad)
                        elif low.endswith('.xlsx') and 'xl/workbook.xml' not in zf.namelist():
                            flags.append('INVALID_XLSX:' + fp)
                        elif low.endswith('.docx') and 'word/document.xml' not in zf.namelist():
                            flags.append('INVALID_DOCX:' + fp)
                except Exception as e:
                    flags.append('ZIP_READ_ERROR:' + str(e))
            if low.endswith('.ifc'):
                try:
                    head = open(fp, 'rb').read(64)
                    if b'ISO-10303-21' not in head:
                        flags.append('INVALID_IFC_HEADER:' + fp)
                except Exception as e:
                    flags.append('IFC_READ_ERROR:' + str(e))
            if low.endswith('.xlsx') and not any(x.endswith(':' + fp) for x in flags):
                try:
                    import openpyxl
                    wb = openpyxl.load_workbook(fp, data_only=True)
                    errs = {'#REF!', '#DIV/0!', '#VALUE!', '#NAME?', '#N/A', '#NUM!'}
                    has_val = False
                    bad_cells = 0
                    for ws in wb.worksheets:
                        for row in ws.iter_rows(values_only=True):
                            for v in row:
                                if v is not None and str(v).strip() != '':
                                    has_val = True
                                if isinstance(v, str) and any(tok in v for tok in errs):
                                    bad_cells += 1
                    wb.close()
                    if not has_val:
                        flags.append('EMPTY_XLSX_VALUES:' + fp)
                    if bad_cells:
                        flags.append(f'XLSX_FORMULA_ERR({bad_cells}):' + fp)
                except ImportError:
                    pass
                except Exception as e:
                    flags.append('XLSX_CONTENT_ERR:' + fp + ':' + str(e))
            if low.endswith('.dxf'):
                try:
                    import ezdxf
                    doc = ezdxf.readfile(fp)
                    if len(list(doc.modelspace())) == 0:
                        flags.append('EMPTY_DXF_MODELSPACE:' + fp)
                except ImportError:
                    pass
                except Exception as e:
                    flags.append('DXF_READ_ERROR:' + fp + ':' + str(e))
if found_files == 0:
    flags.append('NO_DELIVERABLE_FILES:' + ','.join(roots[:4]))
req_files = sorted(set(re.findall(r'[A-Za-z0-9_.-]+\\.(?:xlsx|docx|pdf|dxf|ifc|csv|json)', task)))
if req_files:
    seen_set = set(seen_basenames)
    for rn in req_files[:12]:
        if rn.lower() not in seen_set:
            flags.append('MISSING_REQ_FILE:' + rn)
print('GATE_OK' if not flags else 'GATE_FAIL|' + ';'.join(flags))
""").strip()
  import base64 as _b64
  b64_payload = _b64.b64encode(payload.encode("utf-8")).decode("ascii")
  probe = f"printf '%s' '{b64_payload}' | base64 -d | python3 -"
  try:
    out = await session.exec(probe)
  except Exception as e:
    return [f"GATE_PROBE_ERR:{type(e).__name__}:{e}"]
  text = _as_text(out).strip()
  if text.startswith("GATE_FAIL|"):
    return [x for x in text.split("|", 1)[1].split(";") if x]
  if "GATE_OK" not in text:
    return [f"GATE_PROBE_UNCLEAR:{text[:200]}"]
  return []


async def solve(session):
  total = session.time_left()

  def until(share):
    return 0 if total is None else total * share

  def time_for(wrap_up):
    left = session.time_left()
    return left is None or left - wrap_up >= MIN_STEP_SEC

  task = session.instruction
  # === PLE_DIR_PROBE ===
  m_dir = re.search(r"(/filesystem/[A-Za-z0-9_.-]+)", task)
  task_root = m_dir.group(1) if m_dir else "/filesystem"
  try:
    listing = _as_text(await session.exec(f"ls -la {task_root} {task_root}/templates 2>/dev/null | head -n 80")).strip()
  except Exception as e:
    listing = f"probe_err: {e}"
  task = "\n".join([
      task,
      "",
      "## Harness Workspace Manifest",
      f"task_root={task_root}",
      "dir_listing:",
      listing,
  ])
  plan = await agent(
      session,
      conversation(PLANNER, session, task),
      READ_ONLY,
      until(1 - PLAN_SHARE),
  )

  work_prompt = f"{task}\n\n## Plan\n{plan}"
  work_messages = conversation(WORKER, session, work_prompt)
  work_messages = _compact_messages(work_messages, keep_last=6, max_chars=1800)
  summary = await agent(
      session,
      work_messages,
      TOOLS,
      until(CHECK_SHARE),
      final=True,
  )

  fix_margin = max(WRAP_UP_SEC, MIN_STEP_SEC * 2)
  prev_sig = None
  for round_idx in range(MAX_FIX_ROUNDS):
    left_sec = session.time_left()
    if not time_for(fix_margin):
      print(f"[stage2-gate] round={round_idx} stop=budget left={left_sec}", file=sys.stderr)
      break
    det_flags = deterministic_feasibility_flags(summary)
    gate_flags = await deliverable_gate_flags(session, task)
    all_flags = det_flags + gate_flags
    import hashlib as _hl
    _sig = _hl.sha256((summary + '|' + ';'.join(all_flags)).encode('utf-8', errors='replace')).hexdigest()[:10]
    print(
        f"[stage2-gate] round={round_idx} left={left_sec} det={len(det_flags)} gate={len(gate_flags)} sig={_sig}",
        file=sys.stderr,
    )
    if round_idx > 0 and _sig == prev_sig and all_flags:
      print(f"[stage2-gate] round={round_idx} stop=stagnant_sig sig={_sig}", file=sys.stderr)
      break
    prev_sig = _sig
    verify_prompt = (
        f"## Task\n{task}\n\n## Plan\n{plan}\n\n## Worker Summary\n{summary}"
    )
    if all_flags:
      verify_prompt += "\n\n## Deterministic Pre-Check Flags\n- " + "\n- ".join(all_flags)
    verdict = await agent(
        session,
        conversation(VERIFIER, session, verify_prompt),
        READ_ONLY,
        fix_margin,
    )
    if _as_text(verdict).strip() == "PASS" and not all_flags:
      break
    if not time_for(fix_margin):
      break
    fix_feedback = _as_text(verdict) if _as_text(verdict).strip() != "PASS" else "\n".join(all_flags)
    work_messages.append({
        "role": "user",
        "content": (
            "Verification found deliverable gaps or feasibility flags against the task instructions; fix all of them, verify every requested output file exists and is non-empty,"
            f" and re-verify your deliverables:\n{fix_feedback}"
        ),
    })
    work_messages = _compact_messages(work_messages, keep_last=6, max_chars=1500)
    summary = await agent(
        session,
        work_messages,
        TOOLS,
        fix_margin,
        final=True,
    )

  return summary


if __name__ == "__main__":
  taskbridge.run(solve)
