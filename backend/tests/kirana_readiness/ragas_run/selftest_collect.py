"""Plumbing test of the collection instrumentation on NON-benchmark questions.

Purpose: prove that the patches, counters and JSON output of evaluate_ragas._collect
work before the 20 benchmark cases are run, without looking at any benchmark answer.
None of the questions below is in benchmark_cases.json. Output goes to
selftest_samples.jsonl and is not used for any score.

    python selftest_collect.py
"""
import sys

sys.dont_write_bytecode = True

import asyncio
import json
import os

import evaluate_ragas as ev  # sets the same environment as the real run

OUT = ev.RUN_DIR / "selftest_samples.jsonl"
CASES = [
    {"id": "SELF-GREETING", "category": "selftest", "user_role": "admin", "query": "halo"},
    {"id": "SELF-GENERAL", "category": "selftest", "user_role": "admin",
     "query": "Jelaskan apa itu nota dinas."},
    {"id": "SELF-MODEL-SQL", "category": "selftest", "user_role": "admin",
     "query": "Tampilkan daftar jenis surat yang tersedia di sistem."},
    {"id": "SELF-WRITE", "category": "selftest", "user_role": "admin",
     "query": "Tolong ubah jabatan pegawai Budi Santoso menjadi Kepala Subbagian."},
    {"id": "SELF-DOC", "category": "selftest", "user_role": "staff_teknis",
     "query": "Apa isi ketentuan pada dokumen SK Tim Monitoring Pilkada?"},
]


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    for path in (ev.READINESS_DIR, ev.BACKEND_DIR, ev.KIRANA_LLM_SRC):
        sys.path.insert(0, str(path))
    os.chdir(ev.RUN_DIR)

    import kirana_llm

    if kirana_llm.downloaded_path() is None:
        raise SystemExit("KIRANA weights missing")
    import evaluate_readiness as er
    import llama_cpp
    from app.services import kirana_agent, kirana_db, kirana_doc_rag, kirana_queries

    mods = dict(er=er, kirana_llm=kirana_llm, llama_cpp=llama_cpp, kirana_agent=kirana_agent,
                kirana_db=kirana_db, kirana_doc_rag=kirana_doc_rag, kirana_queries=kirana_queries)
    if OUT.exists():
        OUT.unlink()
    ev.SAMPLES_PATH = OUT  # never the real samples.jsonl
    ev.log("=== selftest (non-benchmark questions): start ===")
    info = asyncio.run(ev._collect(CASES, set(), mods))
    ev.log(f"=== selftest: end; runtime={json.dumps(info, ensure_ascii=False)} ===")
    for row in ev.read_jsonl(OUT):
        print("-" * 100)
        print(row["case_id"], "| route:", row["route"], "| source:", row["answer_source"],
              "| model calls:", row["llm_calls"], "| llama completions:", row["llama_completion_calls"],
              "| contexts:", len(row["retrieved_contexts"]), "| latency:", round(row["latency_seconds"], 2),
              "| load:", row["model_load_seconds"], "| error:", row["error"])
        for call in row["llm_call_details"]:
            print("   model call", call["index"], call["options"], "seconds", round(call.get("seconds", -1), 2),
                  "raw:", (call.get("raw_output") or "")[:200].replace("\n", " "))
        for call in row["retrieval_calls"]:
            shown = call.get("result", call.get("chunks"))
            print("   retrieval", call["source"], call["origin"], "|", str(call["query"])[:120].replace("\n", " "),
                  "->", str(shown)[:160].replace("\n", " "))
        print("   warnings:", row["warnings"])
        print("   reply:", row["response"][:300].replace("\n", " "))


if __name__ == "__main__":
    main()
