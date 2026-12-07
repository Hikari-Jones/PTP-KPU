#!/usr/bin/env python
"""Turn ragas_report_opus_before_after.json into the tables of the before/after comparison.

Reads only the report next to this folder and writes, into this folder:
    overall.json        one row per RAGAS metric: mean before, mean after, change
    per_question.json   one row per benchmark question: the four scores before and after
    heldout.json        one row per held-out question: passed before / after
    RAGAS_before_after.csv   per_question.json as a spreadsheet table, with a mean row

Scores are rounded to 3 decimals; a score that RAGAS could not compute (the two refusal cases
retrieve nothing, so three metrics have no input) is null and shown as n/a. Nothing is
recomputed here: every number is copied from the report.
"""
import csv
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORT = HERE.parent / "ragas_report_opus_before_after.json"
METRICS = [("faithfulness", "Faithfulness"), ("answer_relevancy", "Answer relevancy"),
           ("context_precision", "Context precision"), ("context_recall", "Context recall")]
SOURCE_WORDS = {"resolver_direct": "fixed query", "model": "language model",
                "resolver_rescue_after_model": "fixed query after the model failed"}


def r3(value):
    return None if value is None else round(float(value) + 0.0, 3)


def main():
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    code = Path(__file__).read_text(encoding="utf-8")
    meta = [{"label": "build_comparison_files.py", "value": code, "type": "code", "lang": "python"},
            {"label": "Input", "value": "ragas_report_opus_before_after.json (written by evaluate_ragas_rerun.py report)"},
            {"label": "Judge", "value": ", ".join(sorted(report["judge_models_that_answered"]))},
            {"label": "Scored", "value": report["generated_local"]}]

    paired = report["comparison_before_after"]["overall"]
    first_judge = report["judge_sensitivity"]["first_run_judge"]
    overall = []
    for key, label in METRICS:
        p = paired[key]
        overall.append({
            "metric_key": key, "metric": label,
            "before": r3(p["before_mean"]), "after": r3(p["after_mean"]), "change": r3(p["change"]),
            "cases": p["cases_scored_in_both"],
            "improved": len(p["cases_improved"]), "worse": len(p["cases_worse"]),
            "improved_cases": ", ".join(p["cases_improved"]) or "none",
            "worse_cases": ", ".join(p["cases_worse"]) or "none",
            "first_run_judge_before": r3(first_judge[key]["mean_over_scored"]),
        })

    per_question = []
    for case in report["per_case"]:
        row = {
            "case_id": case["case_id"], "category": case["category"].replace("_", " "),
            "question": case["question"],
            "answered_by_before": SOURCE_WORDS.get(case["before"]["answer_source"], case["before"]["answer_source"]),
            "answered_by_after": SOURCE_WORDS.get(case["after"]["answer_source"], case["after"]["answer_source"]),
            "answer_changed": "yes" if case["answer_changed"] else "no",
            "contexts_changed": "yes" if case["contexts_changed"] else "no",
        }
        for key, _label in METRICS:
            row[f"{key}_before"] = r3(case["before"][key])
            row[f"{key}_after"] = r3(case["after"][key])
        per_question.append(row)

    heldout = []
    checks = report.get("heldout_check") or {}
    for set_name in sorted(k for k in checks if k != "notes"):
        labels = checks[set_name]
        ids = [c["case_id"] for c in next(iter(labels.values()))["checks"]]
        for case_id in ids:
            row = {"set": set_name, "id": case_id}
            for label, check in labels.items():
                item = next(c for c in check["checks"] if c["case_id"] == case_id)
                row["question"] = item["query"]
                row["about"] = item.get("about")
                row[label] = "pass" if item["passed"] else "fail"
            heldout.append(row)

    for name, rows in (("overall", overall), ("per_question", per_question), ("heldout", heldout)):
        (HERE / f"{name}.json").write_text(json.dumps({"rows": rows, "meta": meta}, indent=1, ensure_ascii=False),
                                           encoding="utf-8")

    columns = ["case_id", "category", "question", "answered_by_before", "answered_by_after", "answer_changed"]
    columns += [f"{key}_{side}" for key, _ in METRICS for side in ("before", "after")]
    with (HERE / "RAGAS_before_after.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for row in per_question:
            writer.writerow(["n/a" if row[c] is None else row[c] for c in columns])
        means = {f"{o['metric_key']}_{side}": o[side] for o in overall for side in ("before", "after")}
        writer.writerow(["MEAN", "cases scored in both runs", "", "", "", ""]
                        + [means[f"{key}_{side}"] for key, _ in METRICS for side in ("before", "after")])
    print(json.dumps({"overall": overall, "questions": len(per_question), "heldout": len(heldout)}, indent=1))


if __name__ == "__main__":
    main()
