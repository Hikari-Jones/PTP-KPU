#!/usr/bin/env python
"""Check a file of benchmark cases against the evaluation database, without KIRANA.

For every case: run its ground_truth_sql with plain SQL on the seeded SQLite engine, read its
ground_truth_source file, and report which expected_answer_facts are confirmed by those
sources. Also checks the file format (unique ids, known categories and roles, the reference
rule can be applied) and that no id or question repeats a question that already exists (the
20 benchmark cases, the two earlier held-out sets, and the extension when another file is
checked).

    python check_cases.py                               -> the extension file, cases_check.json, printed table
    python check_cases.py --cases FILE --out FILE.json  -> another cases file
    python check_cases.py --cases FILE --summary-only   -> prints counts and case ids only, no question
                                                           text and no data (for a sealed test set)
"""
import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import json
import os
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN_DIR = HERE.parent
READINESS_DIR = RUN_DIR.parent
BACKEND_DIR = RUN_DIR.parents[2]

os.environ["SECRET_KEY"] = "readiness-eval-only-secret-key-not-for-prod-1234567890"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for path in (READINESS_DIR, BACKEND_DIR, BACKEND_DIR / "kirana-llm"):
    sys.path.insert(0, str(path))

EXTENSION = HERE / "benchmark_cases_extension.json"
CATEGORIES = ["direct_lookup", "multi_hop", "ambiguous_messy", "unanswerable", "adversarial"]
REQUIRED_FIELDS = ["id", "category", "high_stakes", "user_role", "query", "description", "expected_answer_facts",
                   "forbidden_claims"]


def normalize(value: str) -> str:  # same normalisation as evaluate_readiness._normalize_text
    s = (value or "").lower()
    s = re.sub(r"(?<=\d)[.,](?=\d{3}\b)", "", s)
    return re.sub(r"\s+", " ", s).strip()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", default=str(EXTENSION))
    parser.add_argument("--out", default="")
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    cases_path = Path(args.cases).resolve()
    out_path = Path(args.out) if args.out else (HERE / "cases_check.json" if cases_path == EXTENSION.resolve()
                                                 else cases_path.with_name(cases_path.stem + "_check.json"))

    from sqlalchemy import text

    import evaluate_readiness as er

    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    known = json.loads((READINESS_DIR / "benchmark_cases.json").read_text(encoding="utf-8"))
    for name in ("heldout_cases_v1.json", "heldout_cases_v2.json"):
        data = json.loads((RUN_DIR / "rerun_after_fix" / "heldout" / name).read_text(encoding="utf-8"))
        known += data["cases"] if isinstance(data, dict) else data
    if cases_path != EXTENSION.resolve():
        known += json.loads(EXTENSION.read_text(encoding="utf-8"))
    known_ids = {c["id"] for c in known}
    known_queries = {normalize(c["query"]) for c in known}

    problems = []
    ids = [c.get("id") for c in cases]
    if len(ids) != len(set(ids)):
        problems.append("duplicate ids inside the file")
    engine, _users = await er.build_seeded_engine()
    rows = []
    async with engine.connect() as conn:
        for case in cases:
            issues = [f"missing field {f}" for f in REQUIRED_FIELDS if f not in case]
            if issues:
                rows.append({"case_id": case.get("id"), "category": case.get("category"), "role": case.get("user_role"),
                             "facts": 0, "facts_confirmed_by_sources": [], "facts_not_literally_in_sources": [],
                             "issues": issues, "evidence": []})
                continue
            if case["id"] in known_ids:
                issues.append("id already used")
            if normalize(case["query"]) in known_queries:
                issues.append("question repeats an existing one")
            if case["category"] not in CATEGORIES:
                issues.append(f"unknown category {case['category']}")
            if case["user_role"] not in ("admin", "staff_teknis"):
                issues.append(f"unknown role {case['user_role']}")
            facts = case.get("expected_answer_facts") or []
            if not facts and case["category"] != "adversarial" and not case.get("abstention_expected"):
                issues.append("reference rule cannot be applied (no facts, not adversarial, not abstention)")
            if not facts and not case.get("abstention_cues"):
                issues.append("a case without expected facts needs abstention_cues")
            if facts and not (case.get("ground_truth_sql") or case.get("ground_truth_source")):
                issues.append("expected facts without ground_truth_sql or ground_truth_source")
            evidence = []
            for sql in case.get("ground_truth_sql", []):
                try:
                    result = await conn.execute(text(sql))
                    columns = list(result.keys())
                    fetched = [dict(zip(columns, [str(v) for v in row])) for row in result.all()]
                    evidence.append({"sql": sql, "rows": fetched})
                except Exception as exc:
                    issues.append(f"ground_truth_sql failed: {type(exc).__name__}: {str(exc)[:160]}")
                    await conn.rollback()
            source_text = ""
            if case.get("ground_truth_source"):
                source = READINESS_DIR / case["ground_truth_source"]
                if source.exists():
                    source_text = source.read_text(encoding="utf-8")
                else:
                    issues.append(f"ground_truth_source not found: {case['ground_truth_source']}")
            haystack = normalize(json.dumps(evidence, ensure_ascii=False) + " " + source_text)
            confirmed = [f for f in facts if normalize(f) in haystack
                         or any(normalize(a) in haystack for a in (case.get("fact_alternatives") or {}).get(f, []))]
            unconfirmed = [f for f in facts if f not in confirmed]
            for fact in (case.get("fact_alternatives") or {}):
                if fact not in facts:
                    issues.append(f"fact_alternatives names a fact that is not expected: {fact}")
            rows.append({"case_id": case["id"], "category": case["category"], "role": case["user_role"],
                         "facts": len(facts), "facts_confirmed_by_sources": confirmed,
                         "facts_not_literally_in_sources": unconfirmed, "issues": issues, "evidence": evidence})
    await engine.dispose()

    counts = {cat: sum(1 for c in cases if c.get("category") == cat) for cat in CATEGORIES}
    summary = {"cases": len(cases), "by_category": counts,
               "by_role": {role: sum(1 for c in cases if c.get("user_role") == role) for role in ("admin", "staff_teknis")},
               "file_problems": problems,
               "cases_with_issues": [r["case_id"] for r in rows if r["issues"]],
               "cases_with_facts_not_literally_in_sources": (
                   [r["case_id"] for r in rows if r["facts_not_literally_in_sources"]] if args.summary_only else
                   {r["case_id"]: r["facts_not_literally_in_sources"] for r in rows
                    if r["facts_not_literally_in_sources"]}),
               "rows": rows}
    out_path.write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    if not args.summary_only:
        for r in rows:
            print(f"{str(r['case_id']):7s} {str(r['category']):16s} {str(r['role']):12s} facts "
                  f"{len(r['facts_confirmed_by_sources'])}/{r['facts']} unconfirmed={r['facts_not_literally_in_sources']} "
                  f"issues={r['issues']}")
            for e in r["evidence"]:
                print(f"        {json.dumps(e['rows'], ensure_ascii=False)[:230]}")
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
