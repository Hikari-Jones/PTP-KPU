#!/usr/bin/env python
"""Second RAGAS run of KIRANA, after the fixes for the weaknesses the first Claude-judge run found.

Same 20 benchmark cases, same references, same collection code, same four ragas metrics,
same embedding model and the same kind of judge (Claude helper agents whose answers are
stored and replayed) as the first run. What differs is the KIRANA code under test
(backend/app/services/kirana_*.py with the fixes) and the place the results go to. Nothing
of the first run is modified: every file this script writes is in ragas_run/rerun_after_fix/.

    python evaluate_ragas_rerun.py init      # new state file and seeded judge-answer store
    python evaluate_ragas_rerun.py collect   # live KIRANA answers -> rerun_after_fix/samples.jsonl
    python evaluate_ragas_rerun.py prepare   # judge prompts that still need an answer -> batch files
    python evaluate_ragas_rerun.py ingest <workflow-output.json> --judge <model id>
    python evaluate_ragas_rerun.py score     # ragas scores -> rerun_after_fix/ragas_scores_claude.jsonl
    python evaluate_ragas_rerun.py report    # before/after -> rerun_after_fix/ragas_report_claude.json

    python evaluate_ragas_rerun.py store-prepare   # one judge for both sides (see "One judge for both sides")
    python evaluate_ragas_rerun.py store-ingest <workflow-output.json> --judge <model id>
    python evaluate_ragas_rerun.py store-score     # -> ragas_scores_opus_before.jsonl / _after.jsonl
    python evaluate_ragas_rerun.py report          # -> ragas_report_opus_before_after.json

    python evaluate_ragas_rerun.py trial --cases DIR-03,AMB-02     # development aid, never scored
    python evaluate_ragas_rerun.py heldout --set v2 --label after  # out-of-sample check (see below)
    python evaluate_ragas_rerun.py heldout --set v2 --label before --backend <export of HEAD>/backend

Judge answers of the first run are reused for judge prompts whose text is byte-identical.
The answer store is keyed by the hash of the prompt text, which is the rule the first run
already applied inside one run. A case whose answer and contexts did not change therefore
keeps its verdicts, so a changed score always comes from a changed answer or context and
never from the judge answering the same prompt differently a second time. Reused answers
keep their first-run round number, carry reused_from_first_run, and the report counts them.

The fixes were developed with `trial` runs on some benchmark cases, so the 20 cases are
in-sample for them. `heldout` runs paraphrased questions that were written after the fixes
and never used to develop them, on the fixed code and on the code of the commit before the
fixes, and checks the expected facts mechanically (no judge). The report includes both.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import evaluate_ragas as ev

# Files of the first run. They are only read here.
FIRST_SAMPLES = ev.RUN_DIR / "samples.jsonl"
FIRST_SCORES = ev.RUN_DIR / "ragas_scores_claude.jsonl"
FIRST_CALLS = ev.RUN_DIR / "judge_calls_claude.jsonl"
FIRST_ANSWERS = ev.RUN_DIR / "claude_judge" / "answers.jsonl"
FIRST_STATE = ev.RUN_DIR / "run_state.json"
FIRST_REPORT = ev.RUN_DIR / "ragas_report_claude.json"
FIRST_RUN_FILES = (FIRST_SAMPLES, FIRST_SCORES, FIRST_CALLS, FIRST_ANSWERS, FIRST_REPORT, FIRST_STATE,
                   ev.RUN_DIR / "run_log.txt")

OUT = ev.RUN_DIR / "rerun_after_fix"
TRIALS_DIR = OUT / "trials"
HELDOUT_DIR = OUT / "heldout"

# Everything the shared code writes is redirected into OUT before any step runs.
ev.SAMPLES_PATH = OUT / "samples.jsonl"
ev.LOG_PATH = OUT / "run_log.txt"
ev.STATE_PATH = OUT / "run_state.json"
ev.SCORES_PATH = OUT / "unused_local_judge_scores.jsonl"       # the local judge is not run again
ev.JUDGE_CALLS_PATH = OUT / "unused_local_judge_calls.jsonl"
ev.REPORT_PATH = OUT / "unused_local_judge_report.json"

import evaluate_ragas_claude as cj  # noqa: E402  (imported after the redirection above)

cj.CLAUDE_DIR = OUT / "claude_judge"
cj.PENDING_DIR = cj.CLAUDE_DIR / "pending"
cj.BATCH_DIR = cj.CLAUDE_DIR / "batches"
cj.ANSWERS_PATH = cj.CLAUDE_DIR / "answers.jsonl"
cj.SCORES_PATH = OUT / "ragas_scores_claude.jsonl"
cj.CALLS_PATH = OUT / "judge_calls_claude.jsonl"
cj.REPORT_PATH = OUT / "ragas_report_claude.json"

REPO_DIR = ev.BACKEND_DIR.parent
CODE_UNDER_TEST = ["backend/app/services/kirana_agent.py", "backend/app/services/kirana_db.py",
                   "backend/app/services/kirana_doc_rag.py", "backend/app/services/kirana_queries.py"]
# Not changed by the fixes, but they decide what is collected; pinned so a change would show.
PINNED_ALSO = ["backend/tests/kirana_readiness/evaluate_readiness.py",
               "backend/kirana-llm/kirana_llm/model.py", "backend/kirana-llm/kirana_llm/config.py"]


def _git(*args: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", str(REPO_DIR), *args], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60)
        return out.stdout.strip() if out.returncode == 0 else None
    except Exception:
        return None


def code_fingerprint() -> Dict[str, Any]:
    """Which KIRANA code answered: the commit it is based on plus the hash of each relevant file."""
    diff = _git("diff", "HEAD", "--", *CODE_UNDER_TEST, *PINNED_ALSO)
    return {
        "git_head": _git("rev-parse", "HEAD"),
        "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "files_with_uncommitted_changes": (_git("diff", "--name-only", "HEAD", "--", *CODE_UNDER_TEST, *PINNED_ALSO)
                                           or "").splitlines(),
        "uncommitted_diff_sha256": hashlib.sha256(diff.encode("utf-8")).hexdigest() if diff else None,
        "file_sha256": {name: ev.sha256_file(REPO_DIR / name) for name in (*CODE_UNDER_TEST, *PINNED_ALSO)},
        "first_run_code": ("the first run recorded no code fingerprint; its answers were collected on "
                           "2026-12-04 from the code of the commit this run is based on (git_head), "
                           "which the fixes have not been committed on top of"),
    }


def _rerun_inputs():
    """Same checks as the first run's scoring, against the samples of THIS run."""
    state = ev.load_state()
    if not state.get("rerun", {}).get("judge_answers_seeded_from_first_run"):
        ev.die("the judge-answer store was not seeded completely; run `init` again")
    references = ev.check_references(state)
    cases = ev.load_cases()
    samples = {row["case_id"]: row for row in ev.read_jsonl(ev.SAMPLES_PATH)}
    missing = [c["id"] for c in cases if c["id"] not in samples]
    if missing:
        ev.die(f"rerun samples.jsonl is incomplete, missing {missing}; run `collect` first")
    if ev.sha256_file(ev.SAMPLES_PATH) != state.get("collect", {}).get("samples_sha256"):
        ev.die("rerun samples.jsonl is not the file the collect step of this run wrote")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(ev.RUN_DIR)
    return state, references, cases, samples


cj._inputs = _rerun_inputs


def _first_run_inputs():
    """The first run's answers and contexts, checked against the first run's own state."""
    first = json.loads(FIRST_STATE.read_text(encoding="utf-8"))
    references = ev.check_references(first)
    cases = ev.load_cases()
    samples = {row["case_id"]: row for row in ev.read_jsonl(FIRST_SAMPLES)}
    if ev.sha256_file(FIRST_SAMPLES) != first.get("score", {}).get("samples_sha256"):
        ev.die("first-run samples.jsonl is not the file the first run scored")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(ev.RUN_DIR)
    return ev.load_state(), references, cases, samples


# ------------------------------------------------------------------------------------
# One judge for both sides
#
# The first run was judged by claude-fable-5-2. When the rerun was scored that model was at
# its usage limit, so the new prompts could not be answered by it. Mixing judges would
# confound the comparison, so the answers of BOTH runs are scored again by one judge whose
# answers go to their own store (judge_<name>/). An identical prompt (a case whose answer
# and contexts did not change) gets one answer, used for both sides. The first run's own
# scores stay as they are and are shown next to the new ones as a judge-sensitivity check.
# ------------------------------------------------------------------------------------

JUDGE_STORE = "opus"
STORE_DIR = OUT / f"judge_{JUDGE_STORE}"


def _scores_path(side: str) -> Path:
    return OUT / f"ragas_scores_{JUDGE_STORE}_{side}.jsonl"


def _calls_path(side: str) -> Path:
    return OUT / f"judge_calls_{JUDGE_STORE}_{side}.jsonl"


def _use_store(side: Optional[str] = None) -> None:
    cj.CLAUDE_DIR = STORE_DIR
    cj.PENDING_DIR = STORE_DIR / "pending"
    cj.BATCH_DIR = STORE_DIR / "batches"
    cj.ANSWERS_PATH = STORE_DIR / "answers.jsonl"
    cj.STATE_KEY = f"score_{JUDGE_STORE}" if side is None else f"score_{JUDGE_STORE}_{side}"
    if side is not None:
        cj.SCORES_PATH = _scores_path(side)
        cj.CALLS_PATH = _calls_path(side)
        cj._inputs = _first_run_inputs if side == "before" else _rerun_inputs


def cmd_store_prepare(_args: argparse.Namespace) -> None:
    """Judge prompts of both sides that still have no answer in the store -> batch files."""
    _use_store()
    answers = cj.load_answers()
    pending: Dict[str, Dict[str, Any]] = {}
    for side, inputs in (("before", _first_run_inputs), ("after", _rerun_inputs)):
        _state, references, cases, samples = inputs()
        judge = cj.build_replay_judge(answers, record_calls=False, discovery=True)
        metrics = ev.build_metrics(judge, ev.build_embeddings())

        async def discover() -> None:
            for case in cases:
                for name in ev.METRIC_NAMES:
                    try:
                        await ev.run_metric(judge, metrics[name], name, case["id"],
                                            ev.metric_kwargs(name, samples[case["id"]], references[case["id"]]))
                    except cj.PendingAnswer:
                        pass

        asyncio.run(discover())
        for key, item in judge.pending.items():
            pending.setdefault(key, {**item, "first_needed_by": {**item["first_needed_by"], "side": side}})

    for folder in (cj.PENDING_DIR, cj.BATCH_DIR):
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("*"):
            old.unlink()
    round_no = 1 + max((a.get("round") or 0 for a in answers.values()), default=0)
    items = sorted(pending.values(), key=lambda p: (p["response_model"], p["key"]))
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    mapping: Dict[str, Dict[str, Any]] = {}
    for number, item in enumerate(items, start=1):
        item["id"] = f"{JUDGE_STORE[0]}{round_no}p{number:03d}"
        (cj.PENDING_DIR / f"{item['id']}.txt").write_text(item["prompt"], encoding="utf-8", newline=cj.NL)
        by_model.setdefault(item["response_model"], []).append(item)
    batches = []
    for model_name, group in by_model.items():
        batch_size = cj.BATCH_SIZES.get(model_name, cj.BATCH_SIZE)
        n_batches = max(1, -(-len(group) // batch_size))
        size = -(-len(group) // n_batches)
        for index in range(n_batches):
            chunk = group[index * size:(index + 1) * size]
            name = f"{JUDGE_STORE[0]}{round_no}_{model_name}_{index + 1:02d}.txt"
            text = cj.NL.join(f"===== PROMPT {c['id']} BEGIN ====={cj.NL}{c['prompt']}{cj.NL}"
                              f"===== PROMPT {c['id']} END ====={cj.NL}" for c in chunk)
            (cj.BATCH_DIR / name).write_text(text, encoding="utf-8", newline=cj.NL)
            for c in chunk:
                mapping[c["id"]] = {"key": c["key"], "response_model": model_name, "batch": name,
                                    "first_needed_by": c["first_needed_by"]}
            batches.append({"batch_file": name, "response_model": model_name, "prompts": len(chunk),
                            "first_id": chunk[0]["id"], "last_id": chunk[-1]["id"], "chars": len(text)})
    summary = {"round": round_no, "answers_on_disk": len(answers), "pending_prompts": len(items),
               "pending_by_response_model": {k: len(v) for k, v in by_model.items()},
               "batch_dir": str(cj.BATCH_DIR), "batches": batches, "map": mapping}
    (cj.CLAUDE_DIR / "pending_index.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    ev.log(f"{JUDGE_STORE}-prepare: round {round_no}, {len(answers)} answers in the store, {len(items)} prompts "
           f"pending {summary['pending_by_response_model']} in {len(batches)} batch files")
    print(json.dumps({k: v for k, v in summary.items() if k != "map"}, indent=2))


def cmd_store_ingest(args: argparse.Namespace) -> None:
    _use_store()
    cj.cmd_ingest(args)


def cmd_store_score(args: argparse.Namespace) -> None:
    saved = ev.SAMPLES_PATH
    try:
        for side in ("before", "after"):
            _use_store(side)
            # cj.cmd_score records the hash of ev.SAMPLES_PATH; it only reads that file.
            ev.SAMPLES_PATH = FIRST_SAMPLES if side == "before" else saved
            cj.cmd_score(args)
    finally:
        ev.SAMPLES_PATH = saved
        _use_store()


# ------------------------------------------------------------------------------------
# init
# ------------------------------------------------------------------------------------

def cmd_init(_args: argparse.Namespace) -> None:
    OUT.mkdir(exist_ok=True)
    first_answers = ev.read_jsonl(FIRST_ANSWERS)
    if ev.STATE_PATH.exists():
        seeded = sum(1 for row in ev.read_jsonl(cj.ANSWERS_PATH) if row.get("reused_from_first_run"))
        state = ev.load_state()
        if seeded == len(first_answers) and state.get("rerun", {}).get("judge_answers_seeded_from_first_run") == seeded:
            ev.log("init: rerun_after_fix/run_state.json already exists and the seed is complete; nothing to do")
            return
        ev.die(f"init: state exists but only {seeded} of {len(first_answers)} first-run answers are seeded; "
               "delete rerun_after_fix/run_state.json and rerun_after_fix/claude_judge/answers.jsonl, then init")

    first_state = json.loads(FIRST_STATE.read_text(encoding="utf-8"))
    state = {
        "segments": [],
        # The references and the embedding model are those of the first run, unchanged.
        "references": first_state["references"],
        "embeddings": first_state["embeddings"],
    }
    ev.check_references(state)  # references.jsonl and benchmark_cases.json still match their pinned hashes

    # Seed into a temporary file, then rename: an interrupted init leaves no partial store.
    cj.CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
    if cj.ANSWERS_PATH.exists():
        ev.die("init: claude_judge/answers.jsonl exists without a state file; delete it, then init")
    tmp = cj.ANSWERS_PATH.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        for row in first_answers:
            # The first-run round number is kept, so new rounds start after it (r3...) and a
            # prompt id of this run can never be confused with an id of the first run.
            fh.write(json.dumps({**row, "reused_from_first_run": True, "run": "first"}, ensure_ascii=False) + "\n")
    os.replace(tmp, cj.ANSWERS_PATH)

    state["rerun"] = {
        "created_utc": ev._now_utc(),
        "first_run_files_sha256": {p.name: ev.sha256_file(p) for p in FIRST_RUN_FILES},
        "judge_answers_seeded_from_first_run": len(first_answers),
    }
    ev.save_state(state)  # last: its existence means the seed is complete
    ev.log(f"init: state created; {len(first_answers)} judge answers of the first run are available for identical prompts")


# ------------------------------------------------------------------------------------
# collect
# ------------------------------------------------------------------------------------

def _require_weights() -> None:
    weights = sorted(ev.MODEL_DIR.glob("*.gguf"))
    if len(weights) != 1:
        ev.die(f"expected exactly one .gguf in {ev.MODEL_DIR}; refusing to let a query start a download")


def cmd_collect(args: argparse.Namespace) -> None:
    state = ev.load_state()
    if "rerun" not in state:
        ev.die("run `init` first")
    for name in [k for k in os.environ if k.upper().startswith("KIRANA_") and k.upper() != "KIRANA_MODEL_DIR"]:
        ev.die(f"environment variable {name} is set; the first run had none, unset it before collecting")
    fingerprint = code_fingerprint()
    pinned = state["rerun"].get("code_under_test")
    already = ev.read_jsonl(ev.SAMPLES_PATH)
    if already and pinned and pinned["file_sha256"] != fingerprint["file_sha256"]:
        ev.die("the KIRANA code changed after some answers were collected; "
               "refusing to mix answers of different code in one run")
    state["rerun"]["code_under_test"] = fingerprint
    ev.save_state(state)
    ev.log(f"collect: code under test = {json.dumps(fingerprint)}")
    ev.cmd_collect(args)


# ------------------------------------------------------------------------------------
# trial (development aid; writes only to rerun_after_fix/trials/, never scored)
# ------------------------------------------------------------------------------------

def _import_kirana(backend_dir: Path):
    """Import KIRANA from `backend_dir` (this checkout, or an export of another commit)."""
    readiness_dir = backend_dir / "tests" / "kirana_readiness"
    for path in (readiness_dir, backend_dir, backend_dir / "kirana-llm"):
        sys.path.insert(0, str(path))
    os.chdir(ev.RUN_DIR)
    import kirana_llm
    import evaluate_readiness as er
    import llama_cpp
    from app.services import kirana_agent, kirana_db, kirana_doc_rag, kirana_queries

    loaded_from = Path(kirana_agent.__file__).resolve()
    if backend_dir.resolve() not in loaded_from.parents:
        ev.die(f"KIRANA was imported from {loaded_from}, not from {backend_dir}")
    return dict(er=er, kirana_llm=kirana_llm, llama_cpp=llama_cpp, kirana_agent=kirana_agent,
                kirana_db=kirana_db, kirana_doc_rag=kirana_doc_rag, kirana_queries=kirana_queries)


def cmd_trial(args: argparse.Namespace) -> None:
    _require_weights()
    TRIALS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ev.SAMPLES_PATH = TRIALS_DIR / f"trial_{stamp}.jsonl"
    ev.LOG_PATH = TRIALS_DIR / "trial_log.txt"

    wanted = [c.strip() for c in (args.cases or "").split(",") if c.strip()]
    cases = [c for c in ev.load_cases() if c["id"] in wanted]
    for number, query in enumerate(args.query or [], start=1):
        cases.append({"id": f"ADHOC-{number:02d}", "category": "adhoc", "user_role": args.role, "query": query})
    if not cases:
        ev.die("trial: give --cases and/or --query")

    mods = _import_kirana(ev.BACKEND_DIR)
    asyncio.run(ev._collect(cases, set(), mods))
    _print_rows(ev.read_jsonl(ev.SAMPLES_PATH))
    print(f"\ntrial rows: {ev.SAMPLES_PATH}")


def _print_rows(rows: List[Dict[str, Any]]) -> None:
    for row in rows:
        print("=" * 100)
        print(f"{row['case_id']} | route={row['route']} source={row['answer_source']} llm_calls={row['llm_calls']} "
              f"latency={row['latency_seconds']:.1f}s")
        print("Q:", row["user_input"])
        for call in row["llm_call_details"]:
            print(f"  model call {call['index']} ({call.get('seconds', 0):.1f}s): {call.get('raw_output', '')!r}"[:1500])
        for call in row["retrieval_calls"]:
            if call["source"] == "sql":
                print("  SQL  :", call["query"][:600])
        for number, context in enumerate(row["retrieved_contexts"]):
            print(f"  ctx[{number}]:", context[:1200].replace("\n", "\n          "))
        for warning in row["warnings"]:
            print("  warn :", warning[:400])
        if row["error"]:
            print("  ERROR:", row["error"])
        print("A:", row["response"])


def _trial_record() -> List[Dict[str, Any]]:
    """Every development trial run: when, which case ids. They make those cases in-sample."""
    out = []
    for path in sorted(TRIALS_DIR.glob("trial_*.jsonl")):
        rows = ev.read_jsonl(path)
        out.append({"file": str(path.relative_to(OUT)).replace("\\", "/"), "sha256": ev.sha256_file(path),
                    "case_ids": [r["case_id"] for r in rows],
                    "queries_of_adhoc_rows": [r["user_input"] for r in rows if r["case_id"].startswith("ADHOC")]})
    return out


# ------------------------------------------------------------------------------------
# heldout (out-of-sample check, mechanical, no judge)
# ------------------------------------------------------------------------------------

def _fact_found(fact: Dict[str, Any], text: str) -> bool:
    if "regex" in fact:
        return re.search(fact["regex"], text, re.IGNORECASE) is not None
    norm = lambda s: re.sub(r"[.\s]", "", s.lower())  # 85.000.000 == 85000000
    return norm(fact["text"]) in norm(text)


def _heldout_paths(set_name: str, label: str):
    return (HELDOUT_DIR / f"heldout_cases_{set_name}.json", HELDOUT_DIR / f"heldout_{set_name}_{label}.jsonl",
            HELDOUT_DIR / f"heldout_{set_name}_{label}_check.json")


def _heldout_check(set_name: str, label: str, backend: Optional[Path] = None) -> Dict[str, Any]:
    """Mechanical check of stored held-out answers against the expected and forbidden facts."""
    cases_path, rows_path, check_path = _heldout_paths(set_name, label)
    spec = json.loads(cases_path.read_text(encoding="utf-8"))
    rows = {r["case_id"]: r for r in ev.read_jsonl(rows_path)}
    previous = json.loads(check_path.read_text(encoding="utf-8")) if check_path.exists() else {}
    checks = []
    for case in spec["cases"]:
        row = rows.get(case["id"])
        answer = row["response"] if row else ""
        required = [{"fact": f, "found": _fact_found(f, answer)} for f in case.get("expected", [])]
        forbidden = [{"fact": f, "found": _fact_found(f, answer)} for f in case.get("forbidden", [])]
        checks.append({"case_id": case["id"], "query": case["query"], "about": case.get("about"),
                       "answer_source": row["answer_source"] if row else None,
                       "llm_calls": row["llm_calls"] if row else None,
                       "answer": answer,
                       "passed": bool(row) and all(r["found"] for r in required) and not any(f["found"] for f in forbidden),
                       "required": required, "forbidden": forbidden})
    result = {"set": set_name, "label": label,
              "backend": str(backend) if backend else previous.get("backend"),
              "code_file_sha256": ({name: ev.sha256_file(backend.parent / name) for name in CODE_UNDER_TEST}
                                   if backend else previous.get("code_file_sha256")),
              "cases_file_sha256": ev.sha256_file(cases_path),
              "rows_file": rows_path.name, "rows_sha256": ev.sha256_file(rows_path),
              "passed": sum(1 for c in checks if c["passed"]), "total": len(checks), "checks": checks}
    check_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def cmd_heldout(args: argparse.Namespace) -> None:
    cases_path, rows_path, _check_path = _heldout_paths(args.set, args.label)
    if not cases_path.exists():
        ev.die(f"{cases_path} is missing")
    ev.LOG_PATH = HELDOUT_DIR / "heldout_log.txt"
    if args.recheck:
        result = _heldout_check(args.set, args.label)
        ev.log(f"heldout {args.set} {args.label} (recheck of stored answers): {result['passed']}/{result['total']} passed")
        return
    _require_weights()
    spec = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = [{"id": c["id"], "category": "heldout", "user_role": c.get("user_role", "admin"), "query": c["query"]}
             for c in spec["cases"]]
    backend = Path(args.backend).resolve() if args.backend else ev.BACKEND_DIR
    if rows_path.exists():
        ev.die(f"{rows_path.name} exists; move it away to run this label again")
    ev.SAMPLES_PATH = rows_path
    ev.log(f"heldout {args.set} {args.label}: backend={backend}; cases file sha256={ev.sha256_file(cases_path)}")
    mods = _import_kirana(backend)
    asyncio.run(ev._collect(cases, set(), mods))
    result = _heldout_check(args.set, args.label, backend)
    _print_rows(ev.read_jsonl(rows_path))
    ev.log(f"heldout {args.set} {args.label}: {result['passed']}/{result['total']} passed")


# ------------------------------------------------------------------------------------
# report (before / after)
# ------------------------------------------------------------------------------------

def _block(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {name: ev._metric_summary(rows, name) for name in ev.METRIC_NAMES}


def _split(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_category = {}
    for cat in ev.CATEGORIES:
        subset = [r for r in rows if r["category"] == cat]
        by_category[cat] = {"cases": len(subset), **_block(subset)}
    by_model = {}
    for label, flag in (("model_invoked", True), ("model_not_invoked", False)):
        subset = [r for r in rows if bool(r["llm_invoked"]) is flag]
        by_model[label] = {"cases": len(subset), "case_ids": [r["case_id"] for r in subset], **_block(subset)}
    return {"overall": _block(rows), "by_category": by_category, "by_model_invocation": by_model}


def _paired(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]], ids: List[str]) -> Dict[str, Any]:
    """Per metric: means over the cases scored in BOTH runs, and the cases scored in only one."""
    out = {}
    for name in ev.METRIC_NAMES:
        both = [i for i in ids if i in before and i in after
                and before[i][name] is not None and after[i][name] is not None]
        b = [before[i][name] for i in both]
        a = [after[i][name] for i in both]
        out[name] = {
            "cases_scored_in_both": len(both),
            "before_mean": sum(b) / len(b) if b else None,
            "after_mean": sum(a) / len(a) if a else None,
            "change": (sum(a) - sum(b)) / len(both) if both else None,
            "cases_improved": [i for i in both if after[i][name] > before[i][name] + 1e-9],
            "cases_worse": [i for i in both if after[i][name] < before[i][name] - 1e-9],
            "scored_only_before": {i: before[i][name] for i in ids if i in before and before[i][name] is not None
                                   and (i not in after or after[i][name] is None)},
            "scored_only_after": {i: after[i][name] for i in ids if i in after and after[i][name] is not None
                                  and (i not in before or before[i][name] is None)},
        }
    return out


def _same_as_first_run(state: Dict[str, Any], judge_state: Dict[str, Any], judge_answers: List[Dict[str, Any]]) -> Dict[str, Any]:
    first = json.loads(FIRST_STATE.read_text(encoding="utf-8"))
    first_report = json.loads(FIRST_REPORT.read_text(encoding="utf-8"))
    fc, rc = first.get("collect", {}), state.get("collect", {})
    checks = {
        "kirana_weights_sha256": (fc.get("weights_sha256"), rc.get("weights_sha256")),
        "kirana_settings": (fc.get("kirana_settings"), rc.get("kirana_settings")),
        "kirana_env_variables": (fc.get("kirana_env"), rc.get("kirana_env")),
        "package_versions_at_collect": (fc.get("package_versions"), rc.get("package_versions")),
        "package_versions_at_score": (first.get("score_claude", {}).get("package_versions"),
                                      judge_state.get("package_versions")),
        "embedding_model": (first.get("embeddings"), state.get("embeddings")),
        "references_sha256": (first.get("references", {}).get("sha256"), ev.sha256_file(ev.REFERENCES_PATH)),
        "benchmark_sha256": (first.get("references", {}).get("benchmark_sha256"), ev.sha256_file(ev.BENCHMARK_PATH)),
        "evaluate_ragas.py": (first_report.get("file_sha256", {}).get("evaluate_ragas.py"),
                              ev.sha256_file(ev.RUN_DIR / "evaluate_ragas.py")),
        "evaluate_ragas_claude.py": (first_report.get("file_sha256", {}).get("evaluate_ragas_claude.py"),
                                     ev.sha256_file(ev.RUN_DIR / "evaluate_ragas_claude.py")),
        "judge_model_ids": (sorted(first_report.get("judge_models_that_answered", {})),
                            sorted({a.get("judge") for a in judge_answers if a.get("judge")})),
    }
    detail = {name: {"first_run": f, "rerun": r, "equal": f == r} for name, (f, r) in checks.items()}
    return {
        "all_equal": all(d["equal"] for d in detail.values()),
        "all_equal_except_judge": all(d["equal"] for n, d in detail.items() if n != "judge_model_ids"),
        "note": ("the judge differs on purpose: the first run's judge was at its usage limit, so both sides of "
                 "the comparison are scored by the rerun's judge (see judge_model_ids)"),
        "checks": detail,
    }


def cmd_report(_args: argparse.Namespace) -> None:
    with ev.segment("report-rerun"):
        state = ev.load_state()
        ev.check_references(state)
        _use_store()
        store_state = state.get(f"score_{JUDGE_STORE}", {})
        after_state = state.get(f"score_{JUDGE_STORE}_after", {})
        before_state = state.get(f"score_{JUDGE_STORE}_before", {})
        order = [c["id"] for c in ev.load_cases()]
        samples_after = {r["case_id"]: r for r in ev.read_jsonl(ev.SAMPLES_PATH)}
        samples_before = {r["case_id"]: r for r in ev.read_jsonl(FIRST_SAMPLES)}
        after = {r["case_id"]: r for r in ev.read_jsonl(_scores_path("after"))}
        before = {r["case_id"]: r for r in ev.read_jsonl(_scores_path("before"))}
        first_run = {r["case_id"]: r for r in ev.read_jsonl(FIRST_SCORES)}
        missing = [f"{side}:{i}" for side, rows in (("before", before), ("after", after)) for i in order if i not in rows]
        if missing:
            ev.die(f"report: scores missing for {missing}; run `store-score` first")
        after_rows = [after[i] for i in order]
        before_rows = [before[i] for i in order]
        first_rows = [first_run[i] for i in order]

        answer_changed = [i for i in order if samples_before[i]["response"] != samples_after[i]["response"]]
        contexts_changed = [i for i in order
                            if samples_before[i]["retrieved_contexts"] != samples_after[i]["retrieved_contexts"]]
        unchanged = [i for i in order if i not in answer_changed and i not in contexts_changed]
        comparison = {
            "overall": _paired(before, after, order),
            "by_category": {cat: _paired(before, after, [i for i in order if after[i]["category"] == cat])
                            for cat in ev.CATEGORIES},
            "cases_whose_answer_changed": _paired(before, after, answer_changed),
            "cases_whose_answer_did_not_change_but_contexts_did": _paired(
                before, after, [i for i in contexts_changed if i not in answer_changed]),
            "cases_with_identical_answer_and_contexts": _paired(before, after, unchanged),
        }
        judge_sensitivity = {
            "what": ("the same first-run answers scored by the first run's judge and by this run's judge; the "
                     "difference is the effect of the judge alone"),
            "first_run_judge": _block(first_rows),
            "this_run_judge_on_the_same_answers": _block(before_rows),
            "paired": _paired(first_run, before, order),
        }

        per_case = []
        for i in order:
            sb, sa, rb, ra, rf = samples_before[i], samples_after[i], before[i], after[i], first_run[i]
            per_case.append({
                "case_id": i,
                "category": sa["category"],
                "question": sa["user_input"],
                "answer_changed": i in answer_changed,
                "contexts_changed": i in contexts_changed,
                "before": {"answer_source": sb["answer_source"], "llm_calls": sb["llm_calls"],
                           "n_retrieved_contexts": len(sb["retrieved_contexts"]),
                           "latency_seconds": sb["latency_seconds"], "answer": sb["response"],
                           **{n: rb[n] for n in ev.METRIC_NAMES}},
                "after": {"answer_source": sa["answer_source"], "llm_calls": sa["llm_calls"],
                          "n_retrieved_contexts": len(sa["retrieved_contexts"]),
                          "latency_seconds": sa["latency_seconds"], "warnings": sa["warnings"],
                          "answer": sa["response"], **{n: ra[n] for n in ev.METRIC_NAMES}},
                "first_run_judge_before": {n: rf[n] for n in ev.METRIC_NAMES},
                "status": {side: {n: r["metrics"][n]["status"] for n in ev.METRIC_NAMES}
                           for side, r in (("before", rb), ("after", ra))},
            })

        answers = list(cj.load_answers().values())
        calls = {}
        for side in ("before", "after"):
            dedup: Dict[Any, Dict[str, Any]] = {}
            for c in ev.read_jsonl(_calls_path(side)):  # append-only: keep the last record of each call
                dedup[(c.get("case_id"), c.get("metric"), c.get("attempt"), c.get("call_in_attempt"))] = c
            calls[side] = list(dedup.values())
        keys_before = {c.get("key") for c in calls["before"]}
        rounds = store_state.get("rounds", [])
        heldout = {}
        for path in sorted(HELDOUT_DIR.glob("heldout_*_check.json")):
            check = json.loads(path.read_text(encoding="utf-8"))
            heldout.setdefault(check["set"], {})[check["label"]] = check
        notes_path = HELDOUT_DIR / "README.json"
        if heldout and notes_path.exists():
            heldout["notes"] = json.loads(notes_path.read_text(encoding="utf-8"))
        files_now = {p.name: ev.sha256_file(p) for p in FIRST_RUN_FILES}

        report = {
            "title": "RAGAS of KIRANA before and after the fixes, both scored by one Claude judge",
            "generated_local": ev._now_local(),
            "generated_utc": ev._now_utc(),
            "complete": True,
            "total_cases": len(order),
            "how_to_read_this": [
                "before = the answers collected in the first run (2026-12-04, code of git_head); after = the answers "
                "collected from the fixed code. Both sides are scored by the same judge (judge_model).",
                "comparison_before_after.overall gives, per metric, the mean over the cases scored in both runs.",
                "Cases whose answer text did not change can still change in context precision or recall, because the "
                "retrieved contexts changed (budget questions: the fiscal-year lookup is no longer retrieved when the "
                "question names the year, and the requested breakdown is retrieved before the totals). Those cases "
                "measure retrieval, not answers.",
                "judge_sensitivity compares the first run's published scores with this judge's scores of the very same "
                "answers.",
                "The fixes were developed with trial runs on some benchmark cases (development_trials), so those cases "
                "are in-sample. heldout_check is an out-of-sample check on paraphrased questions (no judge).",
                "Each case is one answer of an unseeded sampler (temperature 0.05 to 0.10 for the model calls); a second "
                "collection can word answers differently.",
            ],
            "what_changed": ("The KIRANA code under test (backend/app/services/kirana_agent.py, kirana_db.py, "
                             "kirana_queries.py): see code_under_test. All 20 answers and their retrieved contexts were "
                             "collected again from that code with the same local model file."),
            "same_as_first_run": _same_as_first_run(state, after_state, answers),
            "judge_model": after_state.get("judge"),
            "judge_models_that_answered": {
                judge: sum(1 for a in answers if a.get("judge") == judge)
                for judge in sorted({a.get("judge") for a in answers if a.get("judge")})},
            "judge_answers": {
                "stored": len(answers),
                "schema_valid": sum(1 for a in answers if a.get("schema_valid")),
                "by_prompt_kind": {m: sum(1 for a in answers if a["response_model"] == m)
                                   for m in sorted({a["response_model"] for a in answers})},
                "judge_calls_before": len(calls["before"]),
                "judge_calls_after": len(calls["after"]),
                "judge_calls_after_sharing_an_answer_with_before": sum(
                    1 for c in calls["after"] if c.get("key") in keys_before),
                "rule": "an identical prompt text gets one stored answer, used wherever it occurs",
                "rounds": rounds,
            },
            "judge_token_usage": {
                "helper_agent_tokens_by_round": {str(r["round"]): r.get("workflow_total_tokens") for r in rounds},
                "helper_agent_tokens_total": sum(r.get("workflow_total_tokens") or 0 for r in rounds),
                "source": "token totals reported by the Claude Code workflow runner for the helper agents",
                "cost_estimate": "no API charge; counted against the Claude plan allowance of the account",
            },
            "metrics": {
                "faithfulness": "ragas.metrics.collections.Faithfulness",
                "answer_relevancy": "ragas.metrics.collections.AnswerRelevancy (Response Relevancy), strictness=3",
                "context_precision": "ragas.metrics.collections.ContextPrecisionWithReference",
                "context_recall": "ragas.metrics.collections.ContextRecall",
            },
            "comparison_before_after": comparison,
            "after": _split(after_rows),
            "before": _split(before_rows),
            "judge_sensitivity": judge_sensitivity,
            "answer_changed": answer_changed,
            "contexts_changed": contexts_changed,
            "answer_source_counts": {
                label: {src: sum(1 for s in samples.values() if s["answer_source"] == src)
                        for src in sorted({s["answer_source"] for s in samples.values()})}
                for label, samples in (("before", samples_before), ("after", samples_after))},
            "cases_that_invoked_the_model": {
                "before": [i for i in order if samples_before[i]["llm_invoked"]],
                "after": [i for i in order if samples_after[i]["llm_invoked"]],
            },
            "development_trials": _trial_record(),
            "aborted_collects": state.get("rerun", {}).get("aborted_collects"),
            "collect_invocations": state.get("collect", {}).get("invocations"),
            "heldout_check": heldout or None,
            "code_under_test": state.get("rerun", {}).get("code_under_test"),
            "kirana_model": {k: state.get("collect", {}).get(k) for k in ("weights_file", "weights_bytes", "weights_sha256")},
            "answers_collected_utc": {"started": state.get("collect", {}).get("started_utc"),
                                      "finished": state.get("collect", {}).get("finished_utc")},
            "reference_rule": ev.REFERENCE_RULE,
            "retrieved_context_rule": ev.CONTEXT_RULE,
            "scores_belong_to_these_samples": {
                "before": ev.sha256_file(FIRST_SAMPLES) == before_state.get("samples_sha256"),
                "after": ev.sha256_file(ev.SAMPLES_PATH) == after_state.get("samples_sha256"),
            },
            "file_sha256": {
                "first_run_now": files_now,
                "first_run_unchanged_since_init": files_now == state.get("rerun", {}).get("first_run_files_sha256"),
                "rerun": {str(p.relative_to(OUT)).replace("\\", "/"): ev.sha256_file(p) for p in
                          (ev.SAMPLES_PATH, _scores_path("before"), _scores_path("after"), _calls_path("before"),
                           _calls_path("after"), cj.ANSWERS_PATH) if p.exists()},
                "evaluate_ragas_rerun.py": ev.sha256_file(Path(__file__).resolve()),
            },
            "versions": {"at_collect": state.get("collect", {}).get("package_versions"),
                         "at_score": after_state.get("package_versions"),
                         "at_report": ev.package_versions()},
            "machine": ev.machine_info(),
            "per_case": per_case,
        }
        cj.REPORT_PATH = OUT / f"ragas_report_{JUDGE_STORE}_before_after.json"
        cj.REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        ev.log(f"report-rerun written: {cj.REPORT_PATH}")
        fmt = lambda v: "n/a" if v is None else f"{v:.4f}"
        for name in ev.METRIC_NAMES:
            c = comparison["overall"][name]
            ev.log(f"  {name}: {fmt(c['before_mean'])} -> {fmt(c['after_mean'])} over {c['cases_scored_in_both']} "
                   f"cases; improved {c['cases_improved']}, worse {c['cases_worse']}")


# ------------------------------------------------------------------------------------
# report with the first run's own judge
#
# When that judge was available again, the prompts of the rerun that it had not answered
# yet were answered by it (`prepare`, `ingest`, `score`). Before = the first run's published
# scores, untouched. After = the rerun scored from the seeded store plus the new answers.
# ------------------------------------------------------------------------------------

FABLE_REPORT = OUT / "ragas_report_fable_before_after.json"


def cmd_report_fable(_args: argparse.Namespace) -> None:
    with ev.segment("report-rerun-fable"):
        state = ev.load_state()
        ev.check_references(state)
        first_state = json.loads(FIRST_STATE.read_text(encoding="utf-8"))
        after_state = state.get("score_claude", {})
        order = [c["id"] for c in ev.load_cases()]
        samples_after = {r["case_id"]: r for r in ev.read_jsonl(ev.SAMPLES_PATH)}
        samples_before = {r["case_id"]: r for r in ev.read_jsonl(FIRST_SAMPLES)}
        before = {r["case_id"]: r for r in ev.read_jsonl(FIRST_SCORES)}
        after = {r["case_id"]: r for r in ev.read_jsonl(cj.SCORES_PATH)}
        missing = [f"{side}:{i}" for side, rows in (("before", before), ("after", after)) for i in order if i not in rows]
        if missing:
            ev.die(f"report-fable: scores missing for {missing}; run `prepare`, `ingest` and `score` first")
        other = {side: {r["case_id"]: r for r in ev.read_jsonl(_scores_path(side))} for side in ("before", "after")}
        has_other = all(i in other[side] for side in other for i in order)

        answer_changed = [i for i in order if samples_before[i]["response"] != samples_after[i]["response"]]
        contexts_changed = [i for i in order
                            if samples_before[i]["retrieved_contexts"] != samples_after[i]["retrieved_contexts"]]
        unchanged = [i for i in order if i not in answer_changed and i not in contexts_changed]
        comparison = {
            "overall": _paired(before, after, order),
            "by_category": {cat: _paired(before, after, [i for i in order if after[i]["category"] == cat])
                            for cat in ev.CATEGORIES},
            "cases_whose_answer_changed": _paired(before, after, answer_changed),
            "cases_whose_answer_did_not_change_but_contexts_did": _paired(
                before, after, [i for i in contexts_changed if i not in answer_changed]),
            "cases_with_identical_answer_and_contexts": _paired(before, after, unchanged),
        }
        # A case with the same answer and the same contexts is scored from the same stored judge answers,
        # so its scores must be identical; anything else would mean the replay is not deterministic.
        unchanged_but_different = [
            i for i in unchanged
            if any(before[i][n] != after[i][n] for n in ev.METRIC_NAMES if n != "answer_relevancy")]

        per_case = []
        for i in order:
            row = {
                "case_id": i,
                "category": samples_after[i]["category"],
                "question": samples_after[i]["user_input"],
                "answer_changed": i in answer_changed,
                "contexts_changed": i in contexts_changed,
                "before": {"answer_source": samples_before[i]["answer_source"],
                           **{n: before[i][n] for n in ev.METRIC_NAMES}},
                "after": {"answer_source": samples_after[i]["answer_source"],
                          **{n: after[i][n] for n in ev.METRIC_NAMES}},
                "status": {side: {n: r["metrics"][n]["status"] for n in ev.METRIC_NAMES}
                           for side, r in (("before", before[i]), ("after", after[i]))},
            }
            if has_other:
                row["second_judge"] = {side: {n: other[side][i][n] for n in ev.METRIC_NAMES} for side in other}
            per_case.append(row)

        answers = list(cj.load_answers().values())
        new_answers = [a for a in answers if not a.get("reused_from_first_run")]
        rounds = after_state.get("rounds", [])
        calls: Dict[Any, Dict[str, Any]] = {}
        for c in ev.read_jsonl(cj.CALLS_PATH):  # append-only: keep the last record of each call
            calls[(c.get("case_id"), c.get("metric"), c.get("attempt"), c.get("call_in_attempt"))] = c
        new_keys = {a["key"] for a in new_answers}
        same = _same_as_first_run(state, after_state, answers)
        same["note"] = "the judge is the first run's judge; every check, the judge model id included, should be equal"
        files_now = {p.name: ev.sha256_file(p) for p in FIRST_RUN_FILES}

        report = {
            "title": "RAGAS of KIRANA before and after the fixes, both scored by the first run's judge",
            "generated_local": ev._now_local(),
            "generated_utc": ev._now_utc(),
            "complete": True,
            "total_cases": len(order),
            "how_to_read_this": [
                "before = the first run's published scores (ragas_scores_claude.jsonl of 2026-12-06), not recomputed. "
                "after = the answers collected from the fixed code, scored by the same judge model.",
                "A judge prompt of the rerun whose text is byte-identical to a first-run prompt reuses the first run's "
                "stored answer; only prompts that changed (a changed answer or changed contexts) were answered anew. "
                "A changed score therefore comes from a changed answer or context.",
                "second_judge shows the scores another Claude model gave to the same answers "
                f"({OUT.name}/ragas_report_{JUDGE_STORE}_before_after.json). The two judges agree on the direction of "
                "every metric and differ in level, mostly on faithfulness.",
                "Trials, discarded collections, the held-out check and the code under test are documented in that "
                "second report and apply unchanged: the answers are the same.",
            ],
            "same_as_first_run": same,
            "judge_model": after_state.get("judge"),
            "judge_models_that_answered": {
                judge: sum(1 for a in answers if a.get("judge") == judge)
                for judge in sorted({a.get("judge") for a in answers if a.get("judge")})},
            "judge_answers": {
                "stored": len(answers),
                "reused_from_first_run": len(answers) - len(new_answers),
                "answered_for_the_rerun": len(new_answers),
                "answered_for_the_rerun_by_prompt_kind": {
                    m: sum(1 for a in new_answers if a["response_model"] == m)
                    for m in sorted({a["response_model"] for a in new_answers})},
                "schema_valid": sum(1 for a in answers if a.get("schema_valid")),
                "judge_calls_after": len(calls),
                "judge_calls_after_answered_from_first_run_store": sum(
                    1 for c in calls.values() if c.get("key") not in new_keys),
                "rule": "an identical prompt text gets one stored answer, used wherever it occurs",
                "rounds_of_the_rerun": rounds,
            },
            "judge_token_usage": {
                "helper_agent_tokens_by_round": {str(r["round"]): r.get("workflow_total_tokens") for r in rounds},
                "helper_agent_tokens_total": sum(r.get("workflow_total_tokens") or 0 for r in rounds),
                "source": "token totals reported by the Claude Code workflow runner for the helper agents",
                "cost_estimate": "no API charge; counted against the Claude plan allowance of the account",
            },
            "comparison_before_after": comparison,
            "after": _split([after[i] for i in order]),
            "before": _split([before[i] for i in order]),
            "second_judge": ({"judge": state.get(f"score_{JUDGE_STORE}_after", {}).get("judge"),
                              "comparison_before_after": _paired(other["before"], other["after"], order)}
                             if has_other else None),
            "answer_changed": answer_changed,
            "contexts_changed": contexts_changed,
            "cases_with_identical_answer_and_contexts": unchanged,
            "identical_cases_with_a_different_score": unchanged_but_different,
            "code_under_test": state.get("rerun", {}).get("code_under_test"),
            "scores_belong_to_these_samples": {
                "before": ev.sha256_file(FIRST_SAMPLES) == first_state.get("score_claude", {}).get("samples_sha256"),
                "after": ev.sha256_file(ev.SAMPLES_PATH) == after_state.get("samples_sha256"),
            },
            "file_sha256": {
                "first_run_now": files_now,
                "first_run_unchanged_since_init": files_now == state.get("rerun", {}).get("first_run_files_sha256"),
                "rerun": {str(p.relative_to(OUT)).replace("\\", "/"): ev.sha256_file(p) for p in
                          (ev.SAMPLES_PATH, cj.SCORES_PATH, cj.CALLS_PATH, cj.ANSWERS_PATH) if p.exists()},
                "evaluate_ragas_rerun.py": ev.sha256_file(Path(__file__).resolve()),
            },
            "versions": {"at_score": after_state.get("package_versions"), "at_report": ev.package_versions()},
            "per_case": per_case,
        }
        FABLE_REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        ev.log(f"report-rerun-fable written: {FABLE_REPORT}")
        fmt = lambda v: "n/a" if v is None else f"{v:.4f}"
        for name in ev.METRIC_NAMES:
            c = comparison["overall"][name]
            ev.log(f"  {name}: {fmt(c['before_mean'])} -> {fmt(c['after_mean'])} over {c['cases_scored_in_both']} "
                   f"cases; improved {c['cases_improved']}, worse {c['cases_worse']}")
        if unchanged_but_different:
            ev.log(f"  WARNING identical cases with a different score: {unchanged_but_different}")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("collect").set_defaults(func=cmd_collect)
    sub.add_parser("prepare").set_defaults(func=cj.cmd_prepare)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("path")
    ingest.add_argument("--judge", required=True, help="model id that answered, as reported by the session")
    ingest.set_defaults(func=cj.cmd_ingest)
    sub.add_parser("score").set_defaults(func=cj.cmd_score)
    sub.add_parser("report").set_defaults(func=cmd_report)
    sub.add_parser("report-fable").set_defaults(func=cmd_report_fable)
    sub.add_parser("store-prepare").set_defaults(func=cmd_store_prepare)
    store_ingest = sub.add_parser("store-ingest")
    store_ingest.add_argument("path")
    store_ingest.add_argument("--judge", required=True, help="model id that answered, as reported by the session")
    store_ingest.set_defaults(func=cmd_store_ingest)
    sub.add_parser("store-score").set_defaults(func=cmd_store_score)
    trial = sub.add_parser("trial")
    trial.add_argument("--cases", default="", help="comma-separated benchmark case ids")
    trial.add_argument("--query", action="append", help="an ad hoc question (repeatable)")
    trial.add_argument("--role", default="admin", choices=["admin", "staff_teknis"])
    trial.set_defaults(func=cmd_trial)
    heldout = sub.add_parser("heldout")
    heldout.add_argument("--set", required=True, help="name of the question set (heldout_cases_<set>.json)")
    heldout.add_argument("--label", required=True, help="before, after, or a named earlier attempt")
    heldout.add_argument("--recheck", action="store_true", help="check the stored answers again, run nothing")
    heldout.add_argument("--backend", default="", help="backend folder to import KIRANA from (default: this checkout)")
    heldout.set_defaults(func=cmd_heldout)
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    args.func(args)


if __name__ == "__main__":
    main()
