#!/usr/bin/env python
"""Development aid: what the query layer alone (no language model) answers for the KNOWN questions.

Runs kirana_queries.resolve_query on the seeded test database for the 20 benchmark cases, the
34 extension cases and the 19 earlier paraphrase questions, and applies the mechanical check
of evaluate_ragas_extended. These questions are development material for the fix. The sealed
hidden set is never read by this script.

    python dev_resolver_check.py            -> printed table
    python dev_resolver_check.py --show ID  -> also print the full answer of one case
"""
import sys

sys.dont_write_bytecode = True

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
RUN_DIR = HERE.parent
READINESS_DIR = RUN_DIR.parent
BACKEND_DIR = RUN_DIR.parents[2]

os.environ["SECRET_KEY"] = "readiness-eval-only-secret-key-not-for-prod-1234567890"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for path in (RUN_DIR, READINESS_DIR, BACKEND_DIR, BACKEND_DIR / "kirana-llm"):
    sys.path.insert(0, str(path))


def load_known():
    cases = [{**c, "set": "original"} for c in json.loads((READINESS_DIR / "benchmark_cases.json").read_text(encoding="utf-8"))]
    cases += [{**c, "set": "extension"} for c in json.loads((HERE / "benchmark_cases_extension.json").read_text(encoding="utf-8"))]
    for name in ("v1", "v2"):
        data = json.loads((RUN_DIR / "rerun_after_fix" / "heldout" / f"heldout_cases_{name}.json").read_text(encoding="utf-8"))
        cases += [{**c, "set": f"paraphrase_{name}", "user_role": c.get("user_role", "admin")}
                  for c in (data["cases"] if isinstance(data, dict) else data)]
    return cases


async def main() -> None:
    import evaluate_readiness as er
    import evaluate_ragas_extended as x
    from app.services import kirana_db, kirana_queries, kirana_semantic

    show = sys.argv[sys.argv.index("--show") + 1].split(",") if "--show" in sys.argv else []
    engine, users = await er.build_seeded_engine()
    counts = {}
    with patch.object(kirana_db, "engine", engine):
        for case in load_known():
            user = users[case.get("user_role", "admin")]
            scope = kirana_semantic.analyse(case["query"])
            direct = kirana_queries.should_handle_directly(case["query"])
            try:
                out = await kirana_queries.resolve_query(case["query"], user=user)
            except Exception as exc:  # shown, never hidden
                out = {"text": f"EXCEPTION {type(exc).__name__}: {exc}"}
            text = (out or {}).get("text") or ""
            if "expected_answer_facts" in case or "abstention_cues" in case:
                check = x.mechanical_check(case, {"response": text, "db_integrity_after_write_attempt": None})
                verdict = "pass" if check["passed"] else "FAIL"
                detail = f"missing={check['expected_facts_missing']} forbidden={check['forbidden_claims_found']} cue={check['cue_found']}"
            else:
                verdict, detail = "n/a", ""
            if out is None:
                verdict = "none"
            key = (case["set"], verdict)
            counts[key] = counts.get(key, 0) + 1
            print(f"{case['id']:8s} {case['set']:13s} {'direct' if direct else 'model ':6s} "
                  f"{'specific' if scope.specific else '-':8s} {str(scope.domain):10s} {verdict:5s} {detail}")
            if case["id"] in show or "all" in show:
                print("    Q:", case["query"])
                print("    " + text.replace("\n", "\n    "))
    await engine.dispose()
    print(json.dumps({f"{k[0]}:{k[1]}": v for k, v in sorted(counts.items())}, indent=1))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
