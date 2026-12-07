#!/usr/bin/env python
"""Ask KIRANA's query layer (no language model) one or more questions on the test database.

    python probe.py --q "Berapa pagu aktif akun 524111 tahun 2026?" [--role admin|staff_teknis]
    python probe.py --file questions.json --out results.json
        questions.json = [{"q": "...", "role": "admin"}, ...]

For each question it reports whether the query layer answers it directly, the scope it read
from the question, and the answer text. "answer": null means the query layer does not answer
this question itself; in the real assistant it then goes to the language model.
"""
import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import json
import logging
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
for path in (READINESS_DIR, BACKEND_DIR, BACKEND_DIR / "kirana-llm"):
    sys.path.insert(0, str(path))


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--q", action="append", default=[])
    parser.add_argument("--role", default="admin", choices=["admin", "staff_teknis"])
    parser.add_argument("--file", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    items = [{"q": q, "role": args.role} for q in args.q]
    if args.file:
        items += json.loads(Path(args.file).read_text(encoding="utf-8"))

    logging.disable(logging.CRITICAL)
    import evaluate_readiness as er
    from app.services import kirana_db, kirana_queries, kirana_semantic

    engine, users = await er.build_seeded_engine()
    results = []
    with patch.object(kirana_db, "engine", engine):
        for item in items:
            question, role = item["q"], item.get("role", "admin")
            scope = kirana_semantic.analyse(question)
            queries = []
            real = kirana_db.run_query

            async def spy(sql, *a, _real=real, _queries=queries, **kw):
                _queries.append(sql)
                return await _real(sql, *a, **kw)

            try:
                with patch.object(kirana_db, "run_query", spy):
                    out = await kirana_queries.resolve_query(question, user=users[role])
                answer = (out or {}).get("text")
                error = None
            except Exception as exc:
                answer, error = None, f"{type(exc).__name__}: {exc}"
            results.append({
                "q": question, "role": role,
                "normalised": kirana_semantic.normalize(question),
                "answered_directly_before_the_model": bool(kirana_queries.should_handle_directly(question)),
                "scope_domain": scope.domain, "names_specific_scope": scope.specific,
                "sql_queries_run": queries, "answer": answer, "exception": error,
            })
    await engine.dispose()
    text = json.dumps(results, indent=1, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"{len(results)} results written to {args.out}")
    else:
        print(text)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
