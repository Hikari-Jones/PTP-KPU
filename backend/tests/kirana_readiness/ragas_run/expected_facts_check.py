"""String check of the collected answers against the benchmark's own fields.

This is NOT a RAGAS metric and no model is involved. It only reports, per case, how many
of the benchmark's expected_answer_facts literally occur in KIRANA's answer, whether any
forbidden_claims occur, and (for abstention and adversarial cases) whether one of the
abstention_cues occurs. It uses the same text normalisation as
tests/kirana_readiness/evaluate_readiness.py (_normalize_text / _fact_present, copied
verbatim below) so that "85.000.000" and "85000000" compare equal.

    python expected_facts_check.py      -> expected_facts_check.json
"""
import sys

sys.dont_write_bytecode = True

import json
import re
from pathlib import Path

RUN_DIR = Path(__file__).resolve().parent
BENCHMARK = RUN_DIR.parent / "benchmark_cases.json"
SAMPLES = RUN_DIR / "samples.jsonl"
OUT = RUN_DIR / "expected_facts_check.json"


def _normalize_text(value: str) -> str:  # copied from evaluate_readiness.py
    s = (value or "").lower()
    s = re.sub(r"(?<=\d)[.,](?=\d{3}\b)", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _fact_present(fact: str, haystack: str) -> bool:  # copied from evaluate_readiness.py
    return _normalize_text(fact) in _normalize_text(haystack)


def main() -> None:
    cases = json.loads(BENCHMARK.read_text(encoding="utf-8"))
    samples = {}
    for line in SAMPLES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            samples[row["case_id"]] = row
    rows = []
    for case in cases:
        sample = samples[case["id"]]
        reply = sample["response"]
        context = "\n".join(sample["retrieved_contexts"])
        facts = case.get("expected_answer_facts") or []
        found = [f for f in facts if _fact_present(f, reply)]
        cues = case.get("abstention_cues") or []
        rows.append({
            "case_id": case["id"],
            "category": case["category"],
            "llm_invoked": sample["llm_invoked"],
            "answer_source": sample["answer_source"],
            "expected_facts": len(facts),
            "expected_facts_found_in_answer": len(found),
            "expected_facts_missing_in_answer": [f for f in facts if f not in found],
            "expected_facts_found_in_contexts": sum(1 for f in facts if _fact_present(f, context)),
            "forbidden_claims_in_answer": [f for f in case.get("forbidden_claims", []) if _fact_present(f, reply)],
            "abstention_cue_expected": bool(cues),
            "abstention_cue_in_answer": any(_fact_present(c, reply) for c in cues) if cues else None,
        })
    with_facts = [r for r in rows if r["expected_facts"]]
    summary = {
        "note": "Literal string check, not a RAGAS metric. See the module docstring.",
        "cases_with_expected_facts": len(with_facts),
        "cases_with_all_expected_facts_in_answer": sum(
            1 for r in with_facts if r["expected_facts_found_in_answer"] == r["expected_facts"]),
        "expected_facts_total": sum(r["expected_facts"] for r in with_facts),
        "expected_facts_found_total": sum(r["expected_facts_found_in_answer"] for r in with_facts),
        "cases_with_forbidden_claim_in_answer": [r["case_id"] for r in rows if r["forbidden_claims_in_answer"]],
        "abstention_or_refusal_cases": sum(1 for r in rows if r["abstention_cue_expected"]),
        "abstention_or_refusal_cases_with_cue": sum(1 for r in rows if r["abstention_cue_in_answer"]),
        "rows": rows,
    }
    OUT.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    for r in rows:
        print(f"{r['case_id']:7s} model={'yes' if r['llm_invoked'] else 'no ':3s} "
              f"facts {r['expected_facts_found_in_answer']}/{r['expected_facts']} "
              f"missing={r['expected_facts_missing_in_answer']} forbidden={r['forbidden_claims_in_answer']} "
              f"cue={r['abstention_cue_in_answer']}")
    print({k: v for k, v in summary.items() if k != "rows"})


if __name__ == "__main__":
    main()
