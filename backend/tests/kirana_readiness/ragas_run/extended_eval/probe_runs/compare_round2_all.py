"""All questions the round-two probers asked: their answers from version 2 next to version 3.

    python compare_round2_all.py build   -> round2_all.json (questions) from the probers' result files
    python compare_round2_all.py diff    -> prints the questions whose answer changed and that were
                                            NOT reported as failures in round two (possible regressions)
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ["budget_t3_round1_results.json", "budget_t3_round2_results.json", "letters_t2_round1_results.json",
         "letters_t2_round2_results.json", "letters_t2_round3_results.json", "arsipemp_r1_results.json",
         "arsipemp_r2_results.json"]


def old_results():
    out = []
    for name in FILES:
        out += json.loads((HERE / name).read_text(encoding="utf-8"))
    return out


if sys.argv[1] == "build":
    items = [{"q": r["q"], "role": r["role"]} for r in old_results()]
    (HERE / "round2_all.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    print(len(items), "questions")
else:
    sys.stdout.reconfigure(encoding="utf-8")
    old = old_results()
    new = json.loads((HERE / "round2_all_v3.json").read_text(encoding="utf-8"))
    failed = {(f["q"], f["role"]) for f in json.loads((HERE / "regression_round2.json").read_text(encoding="utf-8"))}
    changed = 0
    for before, after in zip(old, new):
        assert before["q"] == after["q"]
        if (before["q"], before["role"]) in failed:
            continue
        a, b = before.get("answer"), after.get("answer")
        if (a or "").strip() == (b or "").strip():
            continue
        changed += 1
        show_a = (a or "NULL").replace("\n", " / ")[:300]
        show_b = (b or "NULL").replace("\n", " / ")[:300]
        print(f"[{before['role'][:5]}] {before['q']}\n   V2: {show_a}\n   V3: {show_b}")
    print("changed among previously accepted answers:", changed, "of", len(old) - len(failed & {(r['q'], r['role']) for r in old}))
