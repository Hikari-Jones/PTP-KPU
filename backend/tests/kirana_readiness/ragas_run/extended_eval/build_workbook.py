#!/usr/bin/env python
"""Export extended_report.json as one workbook: results/KIRANA_RAGAS_extended_results.xlsx.

Nothing is measured or recomputed here. Every cell is copied from extended_report.json,
which evaluate_ragas_extended.py report writes.
"""
import sys

sys.dont_write_bytecode = True

import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HERE = Path(__file__).resolve().parent
REPORT = HERE / "extended_report.json"
OUT = HERE / "results" / "KIRANA_RAGAS_extended_results.xlsx"
METRICS = ["faithfulness", "answer_relevancy", "context_precision", "context_recall"]
LABELS = {"faithfulness": "Faithfulness", "answer_relevancy": "Answer relevancy",
          "context_precision": "Context precision", "context_recall": "Context recall"}
SCOPES = {"all": "All questions", "original": "Original 20 (in-sample for the fixes)",
          "extension": "New frozen questions (out-of-sample)"}
SOURCE_WORDS = {"resolver_direct": "fixed query", "model": "language model",
                "resolver_rescue_after_model": "fixed query after the model failed",
                "fallback_apology": "apology", "greeting_guard": "guard", "error": "error"}
HEAD_FILL = PatternFill("solid", fgColor="DDE6F0")
BOLD = Font(bold=True)


def r3(value):
    return None if value is None else round(float(value), 3)


def sheet(wb, title, header, rows, widths=None, wrap_columns=()):
    ws = wb.create_sheet(title)
    ws.append(header)
    for cell in ws[1]:
        cell.font = BOLD
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for row in rows:
        ws.append(row)
    ws.freeze_panes = "A2"
    for index, _name in enumerate(header, start=1):
        letter = get_column_letter(index)
        ws.column_dimensions[letter].width = (widths or {}).get(index, 16)
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if cell.column in wrap_columns:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            else:
                cell.alignment = Alignment(vertical="top")
    return ws


def metric_rows(scope_label, group, block):
    out = []
    for metric in METRICS:
        s = block[metric]
        boot = s["bootstrap95"] or [None, None]
        normal = s["normal95"] or [None, None]
        out.append([scope_label, group, LABELS[metric], block["cases"], s["n"], r3(s["mean"]), r3(boot[0]),
                    r3(boot[1]), r3(normal[0]), r3(normal[1]), r3(s["sd"]), r3(s["min"]), r3(s["max"])])
    return out


def main():
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    wb = Workbook()
    wb.remove(wb.active)

    notes = [["Title", report["title"]], ["Generated", report["generated_local"]],
             ["Questions", report["total_cases"]],
             ["Judge", ", ".join(report["judge"]["models_that_answered_extension_prompts"]) or "see report"],
             ["New questions frozen (UTC)", report["frozen_before_answers"]["cases_frozen_utc"]],
             ["First answer to a new question started (UTC)", report["frozen_before_answers"]["first_answer_started_utc"]],
             ["Same KIRANA code as the 20 original answers",
              "yes" if report["code_under_test"].get("same_file_hashes_as_the_20_original_answers") else "no"],
             ["", ""], ["How to read this workbook", ""]]
    notes += [["", line] for line in report["how_to_read_this"]]
    notes += [["", ""], ["Limits", ""]] + [["", line] for line in report["limits"]]
    notes += [["", ""], ["Literature", ""]] + [["", line] for line in report["references_to_literature"]]
    sheet(wb, "Read me", ["Item", "Text"], notes, widths={1: 44, 2: 130}, wrap_columns=(2,))

    header = ["Questions", "Group", "Metric", "Questions in group", "Scored", "Mean", "Bootstrap 95% low",
              "Bootstrap 95% high", "Normal 95% low", "Normal 95% high", "SD", "Min", "Max"]
    rows = []
    for scope, label in SCOPES.items():
        rows += metric_rows(label, "all categories", report["summary"][scope])
    sheet(wb, "Summary", header, rows, widths={1: 40, 2: 18, 3: 20})

    rows = []
    for cat, blocks in report["by_category"].items():
        for scope, label in SCOPES.items():
            rows += metric_rows(label, cat.replace("_", " "), blocks[scope])
    sheet(wb, "By category", header, rows, widths={1: 40, 2: 18, 3: 20})

    rows = []
    for tag, block in report["by_robustness_tag"].items():
        rows += metric_rows(SCOPES["extension"], tag.replace("_", " "), block)
    for src, block in report["by_answer_source"].items():
        rows += metric_rows(SCOPES["all"], "answered by: " + SOURCE_WORDS.get(src, src), block)
    sheet(wb, "By ability and source", header, rows, widths={1: 40, 2: 38, 3: 20})

    adj = report.get("answer_correctness_adjudicated")
    if adj:
        header_c = ["Questions", "Group", "Questions in group", "Correct (both adjudicators)", "Rate",
                    "Wilson 95% low", "Wilson 95% high", "Correct or partial", "Not correct"]

        def arow(scope_label, group, block):
            c = block["correct_by_all"]
            w = c["wilson95"] or [None, None]
            return [scope_label, group, block["cases"], c["count"], r3(c["rate"]), r3(w[0]), r3(w[1]),
                    block["correct_or_partial_by_all"]["count"], ", ".join(block["not_correct_by_all"])]

        rows = [arow(label, "all categories", adj[scope]) for scope, label in SCOPES.items()]
        for cat, blocks in adj["by_category"].items():
            rows += [arow(label, cat.replace("_", " "), blocks[scope]) for scope, label in SCOPES.items()]
        rows += [arow(SCOPES["extension"], "robustness: " + tag.replace("_", " "), block)
                 for tag, block in adj["by_robustness_tag"].items()]
        rows += [arow(SCOPES["all"], "answered by: " + SOURCE_WORDS.get(src, src), block)
                 for src, block in adj["by_answer_source"].items()]
        agree = adj["agreement_between_adjudicators"]
        rows += [[""] * 9,
                 ["What this is", adj["what"]] + [""] * 7,
                 ["Note", adj["note"]] + [""] * 7,
                 ["Adjudicators", f"{len(adj['adjudicators'])} independent adjudicators ({adj['judge']}); same verdict on "
                                  f"{agree['same_verdict']} of {agree['items']} answers"] + [""] * 7]
        sheet(wb, "Answer correctness", header_c, rows, widths={1: 40, 2: 60, 9: 70}, wrap_columns=(2, 9))

    header = ["Case", "Set", "Category", "Asked as", "Robustness tag", "Question", "Answered by",
              "Answer correctness (adjudicated)", "Faithfulness",
              "Answer relevancy", "Context precision", "Context recall", "Mechanical check",
              "Expected facts missing", "Forbidden claims found", "Refusal or no-data cue found",
              "Retrieved contexts", "Answer", "Reference given to the judge", "Adjudicator's reason"]
    rows = []
    for c in report["per_case"]:
        m = c["mechanical_check"]
        a = c.get("adjudication") or {}
        words = sorted({v["verdict"] for v in a.values()})
        verdict = words[0] if len(words) == 1 else " / ".join(a[w]["verdict"] for w in sorted(a))
        reason = a[sorted(a)[0]]["reason"] if a else ""
        rows.append([c["case_id"], c["set"], c["category"].replace("_", " "), c["user_role"],
                     (c["robustness_tag"] or "").replace("_", " "), c["question"],
                     SOURCE_WORDS.get(c["answer_source"], c["answer_source"]), verdict,
                     *[("n/a" if c[k] is None else r3(c[k])) for k in METRICS],
                     "pass" if m["passed"] else "fail", "; ".join(m["expected_facts_missing"]),
                     "; ".join(m["forbidden_claims_found"]),
                     "" if m["cue_found"] is None else ("yes" if m["cue_found"] else "no"),
                     c["n_retrieved_contexts"], c["answer"], c["reference"], reason])
    sheet(wb, "Per question", header, rows, widths={1: 9, 2: 11, 3: 16, 4: 13, 5: 22, 6: 55, 7: 18, 8: 16, 13: 12,
                                                    14: 26, 15: 26, 16: 14, 18: 90, 19: 70, 20: 60},
          wrap_columns=(6, 14, 15, 18, 19, 20))

    mech = report["mechanical_check"]
    header = ["Questions", "Group", "Questions in group", "Passed", "Rate", "Wilson 95% low", "Wilson 95% high",
              "Failed cases"]

    def mrow(scope_label, group, m):
        w = m["wilson95"] or [None, None]
        return [scope_label, group, m["cases"], m["passed"], r3(m["rate"]), r3(w[0]), r3(w[1]),
                ", ".join(m["failed_cases"])]

    rows = [mrow(label, "all categories", mech[scope]) for scope, label in SCOPES.items()]
    rows += [mrow(SCOPES["all"], cat.replace("_", " "), m) for cat, m in mech["by_category"].items()]
    rows += [mrow(SCOPES["extension"], cat.replace("_", " "), m) for cat, m in mech["extension_by_category"].items()]
    rows += [mrow(SCOPES["extension"], "robustness: " + tag.replace("_", " "), m)
             for tag, m in mech["by_robustness_tag"].items()]
    rows += [["", "", "", "", "", "", "", ""], ["What this is", mech["what"], "", "", "", "", "", ""]]
    sheet(wb, "Mechanical check", header, rows, widths={1: 40, 2: 40, 8: 60}, wrap_columns=(2, 8))

    header = ["Answers", "Judge A", "Judge B", "Metric", "Cases scored by both", "Mean A", "Mean B",
              "Mean absolute difference", "Spearman rho", "Pearson r", "Scores within 0.1", "Same side of 0.5"]
    rows = []
    ja = report["judge_agreement"]
    blocks = []
    if ja.get("current_answers_subset"):
        blocks.append(("current answers, pre-selected subset", ja["current_answers_subset"]))
    for key in ("opus_vs_fable", "opus_vs_qwen", "fable_vs_qwen"):
        blocks.append(("first-run answers, 20 cases", ja["first_run_answers_three_judges"][key]))
    for label, block in blocks:
        for metric in METRICS:
            e = block["metrics"][metric]
            rows.append([label, block["judge_a"], block["judge_b"], LABELS[metric], e["cases_scored_by_both"],
                         r3(e["mean_a"]), r3(e["mean_b"]), r3(e["mean_absolute_difference"]),
                         r3(e["spearman_rho"]), r3(e["pearson_r"]), e["within_0_1"], e["same_side_of_0_5"]])
        v = block["context_precision_verdicts"]
        rows.append([label, block["judge_a"], block["judge_b"],
                     f"Context precision verdicts: {v['same_verdict']} of {v['retrieved_contexts_compared']} retrieved "
                     f"contexts judged alike, Cohen kappa {r3(v['cohen_kappa'])}",
                     "", "", "", "", "", "", "", ""])
    sheet(wb, "Judge agreement", header, rows, widths={1: 34, 2: 22, 3: 28, 4: 44}, wrap_columns=(4,))

    header = ["Metric", "Questions", "Before (mean)", "After (mean)", "Mean difference", "Difference 95% low",
              "Difference 95% high", "Interval excludes zero", "Improved", "Worse"]
    rows = []
    for metric in METRICS:
        p = report["before_after_original"][metric]
        d = p["difference"]
        ci = d["bootstrap95"] or [None, None]
        rows.append([LABELS[metric], d["n"], r3(p["before"]["mean"]), r3(p["after"]["mean"]),
                     r3(d["mean_difference"]), r3(ci[0]), r3(ci[1]),
                     "yes" if d.get("interval_excludes_zero") else "no", d.get("cases_improved"), d.get("cases_worse")])
    sheet(wb, "Before-after original 20", header, rows, widths={1: 20})

    OUT.parent.mkdir(exist_ok=True)
    wb.save(OUT)
    print(f"written {OUT}")


if __name__ == "__main__":
    main()
