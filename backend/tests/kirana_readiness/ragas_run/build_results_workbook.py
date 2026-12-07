"""Build RAGAS_KIRANA_questions_and_results.xlsx from the stored run files.

Nothing is re-measured here: the workbook is an export of samples.jsonl (questions, KIRANA
answers), references.jsonl, ragas_scores_claude.jsonl (Claude judge) and ragas_scores.jsonl
(local 3B judge). Summary figures are Excel formulas over the per-case sheet.

    python build_results_workbook.py
"""
import sys

sys.dont_write_bytecode = True

import hashlib
import json
import math
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

RUN = Path(__file__).resolve().parent
OUT = RUN / "RAGAS_KIRANA_questions_and_results.xlsx"
METRICS = ["faithfulness", "answer_relevancy", "context_precision", "context_recall"]
LABELS = {"faithfulness": "Faithfulness", "answer_relevancy": "Answer relevancy",
          "context_precision": "Context precision", "context_recall": "Context recall"}


def rows(name):
    return [json.loads(line) for line in (RUN / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def sha(name):
    return hashlib.sha256((RUN / name).read_bytes()).hexdigest()


samples = rows("samples.jsonl")
refs = {r["case_id"]: r["reference"] for r in rows("references.jsonl")}
claude = {r["case_id"]: r for r in rows("ragas_scores_claude.jsonl")}
local = {r["case_id"]: r for r in rows("ragas_scores.jsonl")}
n = len(samples)
first, last = 2, n + 1  # data rows on the per-case sheet

FONT = Font(name="Arial", size=10)
BOLD = Font(name="Arial", size=10, bold=True)
TITLE = Font(name="Arial", size=14, bold=True)
HEAD_FILL = PatternFill("solid", fgColor="D9E1F2")
THIN = Side(style="thin", color="999999")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")
CENTER = Alignment(horizontal="center", vertical="top", wrap_text=True)

wb = Workbook()

# ---------------------------------------------------------------- per case
pc = wb.create_sheet("Per case")
headers = ["No", "Case ID", "Category", "Question (as asked)", "KIRANA answer (full text)", "Answered by",
           "Model calls", "Latency (s)", "Retrieved contexts", "Reference used by RAGAS",
           "Faithfulness (Claude judge)", "Answer relevancy (Claude judge)", "Context precision (Claude judge)",
           "Context recall (Claude judge)", "Faithfulness (local 3B judge)", "Answer relevancy (local 3B judge)",
           "Context precision (local 3B judge)", "Context recall (local 3B judge)", "Note"]
pc.append(headers)
for i, s in enumerate(samples, start=1):
    cid = s["case_id"]
    note = ""
    if not s["retrieved_contexts"]:
        note = ("Request refused before any retrieval, so faithfulness, context precision and context recall "
                "cannot be computed (empty cells, counted as failed, never as a pass).")
    pc.append([i, cid, s["category"], s["user_input"], s["response"],
               "KIRANA model (Qwen2.5-3B)" if s["llm_invoked"] else "Resolver (no model call)",
               s["llm_calls"], s["latency_seconds"], len(s["retrieved_contexts"]), refs[cid],
               *[claude[cid][m] for m in METRICS], *[local[cid][m] for m in METRICS], note])
widths = [5, 9, 16, 46, 70, 22, 8, 10, 10, 46, 13, 13, 13, 13, 13, 13, 13, 13, 44]
for col, width in enumerate(widths, start=1):
    pc.column_dimensions[get_column_letter(col)].width = width
for cell in pc[1]:
    cell.font, cell.fill, cell.alignment, cell.border = BOLD, HEAD_FILL, CENTER, BOX
for row in pc.iter_rows(min_row=first, max_row=last):
    for cell in row:
        cell.font, cell.border = FONT, BOX
        cell.alignment = CENTER if cell.column in (1, 2, 3, 6, 7, 8, 9) or 11 <= cell.column <= 18 else WRAP
        if 11 <= cell.column <= 18:
            cell.number_format = "0.0000"
        if cell.column == 8:
            cell.number_format = "0.000"
pc.freeze_panes = "D2"
pc.row_dimensions[1].height = 45

# ---------------------------------------------------------------- summary
sm = wb.active
sm.title = "Summary"
sm["A1"] = "RAGAS evaluation of the KIRANA assistant (PTP-KPU): questions and results"
sm["A1"].font = TITLE
sm["A2"] = ("20 benchmark questions answered live by KIRANA with its own Qwen2.5-3B model on 5 Dec 2026; the same "
            "answers were scored by two judges. Scores range from 0 to 1, higher is better.")
sm["A2"].font = FONT
sm.merge_cells("A2:I2")
sm["A2"].alignment = WRAP
sm.row_dimensions[2].height = 30

top = 4
sm.cell(row=top, column=1, value="Metric")
groups = [("Claude judge (claude-fable-5-2, inside Claude Code)", "K"), ("Local judge (Qwen2.5-3B, same model as KIRANA)", "O")]
sub = ["Mean over scored cases", "Cases scored", "Cases failed (no score)", "Mean with failed counted as 0"]
col = 2
for title, _start in groups:
    sm.cell(row=top, column=col, value=title)
    sm.merge_cells(start_row=top, start_column=col, end_row=top, end_column=col + 3)
    for k, label in enumerate(sub):
        sm.cell(row=top + 1, column=col + k, value=label)
    col += 4
sm.cell(row=top + 1, column=1, value="")
for r, metric in enumerate(METRICS):
    row = top + 2 + r
    sm.cell(row=row, column=1, value=LABELS[metric])
    col = 2
    for _title, start in groups:
        letter = get_column_letter(ord(start) - ord("A") + 1 + r)
        rng = f"'Per case'!{letter}{first}:{letter}{last}"
        sm.cell(row=row, column=col, value=f"=AVERAGE({rng})").number_format = "0.0000"
        sm.cell(row=row, column=col + 1, value=f"=COUNT({rng})").number_format = "0"
        sm.cell(row=row, column=col + 2, value=f"={n}-COUNT({rng})").number_format = "0"
        sm.cell(row=row, column=col + 3, value=f"=SUM({rng})/{n}").number_format = "0.0000"
        col += 4
for row in sm.iter_rows(min_row=top, max_row=top + 1 + len(METRICS), min_col=1, max_col=9):
    for cell in row:
        cell.border = BOX
        cell.font = BOLD if cell.row <= top + 1 or cell.column == 1 else FONT
        cell.alignment = CENTER if cell.column > 1 or cell.row <= top + 1 else WRAP
        if cell.row <= top + 1:
            cell.fill = HEAD_FILL
sm.row_dimensions[top + 1].height = 45

facts = top + 3 + len(METRICS)
items = [
    ("Benchmark questions", f"=COUNTA('Per case'!B{first}:B{last})", "0"),
    ("Cases in which KIRANA's language model was called", f"=COUNTIF('Per case'!G{first}:G{last},\">0\")", "0"),
    ("Cases answered by the deterministic resolver (no model call)", f"=COUNTIF('Per case'!G{first}:G{last},0)", "0"),
    ("Model calls in total", f"=SUM('Per case'!G{first}:G{last})", "0"),
    ("Mean answer time per question (s)", f"=AVERAGE('Per case'!H{first}:H{last})", "0.000"),
    ("Longest answer time (s)", f"=MAX('Per case'!H{first}:H{last})", "0.000"),
    ("Mean answer time when the model was called (s)", f"=AVERAGEIF('Per case'!G{first}:G{last},\">0\",'Per case'!H{first}:H{last})", "0.000"),
    ("Mean answer time without a model call (s)", f"=AVERAGEIF('Per case'!G{first}:G{last},0,'Per case'!H{first}:H{last})", "0.000"),
]
for k, (label, formula, fmt) in enumerate(items):
    a = sm.cell(row=facts + k, column=1, value=label)
    b = sm.cell(row=facts + k, column=2, value=formula)
    a.font, b.font, b.number_format = FONT, FONT, fmt
    a.border = b.border = BOX
    a.alignment, b.alignment = WRAP, CENTER
sm.column_dimensions["A"].width = 52
for letter in "BCDEFGHI":
    sm.column_dimensions[letter].width = 16
sm.cell(row=facts + len(items) + 1, column=1,
        value="All figures on this sheet are formulas over the sheet 'Per case'. See the sheet 'Notes' for how to read them.").font = FONT

# ---------------------------------------------------------------- notes
nt = wb.create_sheet("Notes")
notes = [
    ("What this is", "Export of one real evaluation run. Nothing in this workbook was re-measured or edited by hand."),
    ("Questions", "The 20 cases of backend/tests/kirana_readiness/benchmark_cases.json, unchanged, asked through "
                  "kirana_agent.run_agent on a throwaway in-memory database seeded from the dummy files."),
    ("Answers", "Collected on 2026-12-05 04:26 to 04:30 WITA on the laptop (i5-12500H, 16 GB RAM, CPU only) with "
                "qwen2.5-3b-instruct-q4_k_m.gguf, KIRANA settings unchanged."),
    ("Metrics", "ragas 0.4.4: Faithfulness, Answer relevancy (strictness 3), Context precision with reference, "
                "Context recall. Local embedding model paraphrase-multilingual-MiniLM-L12-v2 for answer relevancy."),
    ("Claude judge", "claude-fable-5-2 as judge inside Claude Code (helper agents answered the ragas judge prompts in "
                     "batches of one prompt kind; answers stored in claude_judge/answers.jsonl). Not repeatable with a "
                     "plain script; scores can be recomputed from the stored answers."),
    ("Local judge", "The same Qwen2.5-3B GGUF as KIRANA, temperature 0, JSON-constrained output. Visibly unreliable as a "
                    "judge (for example faithfulness 0 for answers whose numbers are all in the retrieved rows)."),
    ("Empty score cells", "ADV-01 and ADV-02 are refused before anything is retrieved. ragas cannot compute the three "
                          "context-based metrics without retrieved contexts. These are failures to score, never passes."),
    ("Reference rule", "Mechanical: benchmark description + ' Expected answer facts: ' + facts; for unanswerable and "
                       "adversarial cases a fixed sentence. Built before any answer was collected."),
    ("Rounding", "Cells hold the full-precision values. Excel shows them rounded to 4 decimals; the text reports cut to "
                 "4 decimals without rounding, so the last digit can differ by 1 (0.9874 here, 0.9873 there)."),
    ("Context precision 0.9999", "ragas divides by (count + 1e-10), so a perfect score is stored as 0.9999999999 and 0.5 "
                                  "as 0.49999999995."),
    ("Formulas", "The Summary sheet is calculated by Excel when the file is opened."),
    ("Source files (SHA256)", f"samples.jsonl {sha('samples.jsonl')}; ragas_scores_claude.jsonl "
                              f"{sha('ragas_scores_claude.jsonl')}; ragas_scores.jsonl {sha('ragas_scores.jsonl')}; "
                              f"references.jsonl {sha('references.jsonl')}"),
    ("Workbook built", datetime.now().astimezone().isoformat(timespec="seconds")),
]
nt.append(["Topic", "Note"])
for topic, text in notes:
    nt.append([topic, text])
nt.column_dimensions["A"].width = 26
nt.column_dimensions["B"].width = 120
for cell in nt[1]:
    cell.font, cell.fill, cell.border = BOLD, HEAD_FILL, BOX
for row in nt.iter_rows(min_row=2, max_row=len(notes) + 1):
    for cell in row:
        cell.font, cell.alignment, cell.border = (BOLD if cell.column == 1 else FONT), WRAP, BOX

wb.calculation.fullCalcOnLoad = True
wb.save(OUT)

# ---------------------------------------------------------------- self-check of the formula ranges
def mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals)


for metric in METRICS:
    c = [claude[s["case_id"]][metric] for s in samples]
    l = [local[s["case_id"]][metric] for s in samples]
    print(f"{metric:18s} claude mean {mean(c):.10f} scored {sum(v is not None for v in c)} | "
          f"local mean {mean(l):.10f} scored {sum(v is not None for v in l)}")
print("saved", OUT, "| rows", n, "| any NaN:", any(isinstance(v, float) and math.isnan(v) for s in samples for v in [s["latency_seconds"]]))
