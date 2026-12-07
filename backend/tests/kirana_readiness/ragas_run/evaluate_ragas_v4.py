#!/usr/bin/env python
"""Evaluation of the fourth version of the query layer (kirana_semantic) of 2026-12-07.

Runs, each in its own folder under ragas_run/postfix_eval/v4/:

  blind2_before  the 40 questions of the SECOND sealed set, answered by the code as it was before
                 any of the query-layer work (the verified snapshot in postfix_eval/prefix_snapshot).
  blind2_v3      the same 40 questions, answered by the third version (postfix_eval/v3_snapshot).
  blind2_after   the same 40 questions, answered by the fourth version (the current code, frozen).
  known_v4       the 54 known questions, answered by the fourth version (in-sample).
  blind1_v4      the 30 questions of the FIRST sealed set, answered by the fourth version. That set
                 was read after the third version was tested, and the fourth version was built
                 with it in view, so this run is in-sample as well.

The second sealed set (extended_eval/blind_set_2/) was written, reviewed and sealed by independent
agents after the first one had been read and before the fourth version was written. Its content is
read by this script only.

    python evaluate_ragas_v4.py freeze-code
    python evaluate_ragas_v4.py --run RUN references | collect
    python evaluate_ragas_v4.py --run RUN prepare | ingest <file> --judge <model> | score
    python evaluate_ragas_v4.py adjudication-prepare | adjudication-ingest <file> --judge <model>
    python evaluate_ragas_v4.py report
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

RUNS = ("blind2_before", "blind2_v3", "blind2_after", "known_v4", "blind1_v4")


def _run_from_argv() -> Optional[str]:
    if "--run" in sys.argv:
        value = sys.argv[sys.argv.index("--run") + 1]
        if value not in RUNS:
            raise SystemExit(f"--run must be one of {RUNS}")
        return value
    return None


RUN = _run_from_argv()

import evaluate_ragas_extended as x  # noqa: E402  (redirects the shared code into extended_eval/)

ev, cj = x.ev, x.cj

# On Windows, replacing the state file can fail for a moment while another program (a virus
# scanner, a file indexer) holds it open. The write is repeated instead of ending the run.
_save_state_once = ev.save_state


def _save_state_with_retry(state: Dict[str, Any]) -> None:
    import time
    for attempt in range(10):
        try:
            _save_state_once(state)
            return
        except PermissionError:
            time.sleep(0.2 * (attempt + 1))
    _save_state_once(state)


ev.save_state = _save_state_with_retry
POST = ev.RUN_DIR / "postfix_eval"
SNAPSHOT_BACKEND = POST / "prefix_snapshot" / "backend"
V3_BACKEND = POST / "v3_snapshot" / "backend"
V3_FREEZE = POST / "code_freeze.json"
V4 = POST / "v4"
FREEZE_PATH = V4 / "code_freeze_v4.json"
BLIND1_CASES = x.EXT / "blind_set" / "benchmark_cases_blind.json"
BLIND_CASES = x.EXT / "blind_set_2" / "benchmark_cases_blind2.json"
BLIND_SEAL = x.EXT / "blind_set_2" / "SEALED.json"
KNOWN_CASES = POST / "known_cases.json"
ADJ_DIR = V4 / "adjudication"
SNAPSHOT_OF = {"blind2_before": SNAPSHOT_BACKEND, "blind2_v3": V3_BACKEND}
FIXED_FILES = ["backend/app/services/kirana_agent.py", "backend/app/services/kirana_db.py",
               "backend/app/services/kirana_doc_rag.py", "backend/app/services/kirana_queries.py",
               "backend/app/services/kirana_semantic.py",
               "backend/tests/kirana_readiness/evaluate_readiness.py",
               "backend/kirana-llm/kirana_llm/model.py", "backend/kirana-llm/kirana_llm/config.py"]


def run_dir(run: str) -> Path:
    return V4 / run


def cases_path(run: str) -> Path:
    return {"known_v4": KNOWN_CASES, "blind1_v4": BLIND1_CASES}.get(run, BLIND_CASES)


def _bind(run: str) -> None:
    """Point the shared code at the folder and the cases of one run."""
    base = run_dir(run)
    base.mkdir(parents=True, exist_ok=True)
    ev.BENCHMARK_PATH = cases_path(run)
    ev.REFERENCES_PATH = base / "references.jsonl"
    ev.SAMPLES_PATH = base / "samples.jsonl"
    ev.LOG_PATH = base / "run_log.txt"
    ev.STATE_PATH = base / "run_state.json"
    ev.SCORES_PATH = base / "unused_local_scores.jsonl"
    ev.JUDGE_CALLS_PATH = base / "unused_local_calls.jsonl"
    cj.CLAUDE_DIR = base / "judge_opus"
    cj.PENDING_DIR = cj.CLAUDE_DIR / "pending"
    cj.BATCH_DIR = cj.CLAUDE_DIR / "batches"
    cj.ANSWERS_PATH = cj.CLAUDE_DIR / "answers.jsonl"
    cj.SCORES_PATH = base / "ragas_scores_opus.jsonl"
    cj.CALLS_PATH = base / "judge_calls_opus.jsonl"
    cj.STATE_KEY = "score_opus"
    cj._inputs = _inputs


def _inputs():
    state = ev.load_state()
    references = ev.check_references(state)
    cases = ev.load_cases()
    samples = {row["case_id"]: row for row in ev.read_jsonl(ev.SAMPLES_PATH)}
    missing = [c["id"] for c in cases if c["id"] not in samples]
    if missing:
        ev.die(f"samples.jsonl is incomplete ({len(missing)} missing); run `collect` first")
    if ev.sha256_file(ev.SAMPLES_PATH) != state.get("collect", {}).get("samples_sha256"):
        ev.die("samples.jsonl is not the file the collect step wrote")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(ev.RUN_DIR)
    return state, references, cases, samples


def fingerprint(backend_root: Optional[Path] = None) -> Dict[str, str]:
    out = {}
    for name in FIXED_FILES:
        path = (backend_root.parent / name) if backend_root else (x.REPO_DIR / name)
        out[name] = ev.sha256_file(path) if path.exists() else "absent"
    return out


def _quiet(func, *args) -> None:
    """Run a step without echoing case content to the terminal (the log file still records it)."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        func(*args)


# ------------------------------------------------------------------------------------

def cmd_freeze_code(_args: argparse.Namespace) -> None:
    V4.mkdir(parents=True, exist_ok=True)
    if FREEZE_PATH.exists():
        frozen = json.loads(FREEZE_PATH.read_text(encoding="utf-8"))
        same = frozen["file_sha256"] == fingerprint()
        print(json.dumps({"already_frozen": frozen["frozen_local"], "code_unchanged_since": same}, indent=1))
        if not same:
            ev.die("the code changed after it was frozen; delete postfix_eval/v4/code_freeze_v4.json only if no sealed "
                   "question has been answered yet")
        return
    for run in RUNS:
        if (run_dir(run) / "samples.jsonl").exists():
            ev.die(f"{run} already has answers: the code must be frozen before any sealed question is answered")
    seal = json.loads(BLIND_SEAL.read_text(encoding="utf-8"))
    if ev.sha256_file(BLIND_CASES) != seal["sha256"]:
        ev.die("the sealed cases file does not match its recorded hash")
    FREEZE_PATH.write_text(json.dumps({
        "what": "KIRANA code, fourth version, frozen before any question of the second sealed set was answered",
        "frozen_utc": ev._now_utc(), "frozen_local": ev._now_local(),
        "git_head": x._git("rev-parse", "HEAD"), "file_sha256": fingerprint(),
        "sealed_cases_sha256": seal["sha256"], "sealed_local": seal.get("sealed_local"),
    }, indent=1), encoding="utf-8")
    print(f"code frozen: {FREEZE_PATH}")


def _require_freeze(run: str) -> Dict[str, Any]:
    if not FREEZE_PATH.exists():
        ev.die("run `freeze-code` first: no sealed question is answered before the code is frozen")
    frozen = json.loads(FREEZE_PATH.read_text(encoding="utf-8"))
    if frozen["file_sha256"] != fingerprint():
        ev.die("the KIRANA code changed after it was frozen")
    if ev.sha256_file(BLIND_CASES) != frozen["sealed_cases_sha256"]:
        ev.die("the sealed cases file changed")
    return frozen


def cmd_references(args: argparse.Namespace) -> None:
    if RUN == "known_v4" and not KNOWN_CASES.exists():
        cases = x._original_cases() + json.loads(x.EXT_CASES.read_text(encoding="utf-8"))
        KNOWN_CASES.parent.mkdir(parents=True, exist_ok=True)
        KNOWN_CASES.write_text(json.dumps(cases, indent=1, ensure_ascii=False), encoding="utf-8")
    _bind(RUN)
    if not ev.STATE_PATH.exists():
        first_state = json.loads(x.ORIG_STATE.read_text(encoding="utf-8"))
        ev.save_state({"segments": [], "embeddings": first_state["embeddings"]})
    _quiet(ev.cmd_references, args)
    state = ev.load_state()
    print(json.dumps({"run": RUN, "references": state["references"]["count"],
                      "references_sha256": state["references"]["sha256"]}, indent=1))


def cmd_collect(args: argparse.Namespace) -> None:
    frozen = _require_freeze(RUN)
    _bind(RUN)
    state = ev.load_state()
    ev.check_references(state)
    for name in [k for k in os.environ if k.upper().startswith("KIRANA_") and k.upper() != "KIRANA_MODEL_DIR"]:
        ev.die(f"environment variable {name} is set; unset it before collecting")
    snapshot_root = SNAPSHOT_OF.get(RUN)
    if snapshot_root is not None:
        if RUN == "blind2_before":
            rerun_state = json.loads(x.ORIG_STATE_RERUN.read_text(encoding="utf-8"))
            recorded = rerun_state["rerun"]["code_under_test"]["file_sha256"]
        else:
            recorded = json.loads(V3_FREEZE.read_text(encoding="utf-8"))["file_sha256"]
        snapshot = fingerprint(snapshot_root)
        differing = [n for n, h in recorded.items() if snapshot.get(n) != h]
        if differing:
            ev.die(f"the snapshot is not the code it stands for: {differing}")
        SNAPSHOT_BACKEND_RUN = snapshot_root
        ev.BACKEND_DIR = SNAPSHOT_BACKEND_RUN
        ev.KIRANA_LLM_SRC = SNAPSHOT_BACKEND_RUN / "kirana-llm"
        # evaluate_readiness.py puts ITS OWN backend folder first on the import path, so the copy
        # inside the snapshot must be the one imported; otherwise the current code would answer.
        ev.READINESS_DIR = SNAPSHOT_BACKEND_RUN / "tests" / "kirana_readiness"
        if not (ev.READINESS_DIR / "dummy_files").is_dir():
            ev.die("the snapshot has no tests/kirana_readiness/dummy_files (copy the seed files there)")
        code = {"which": ("before the query-layer work" if RUN == "blind2_before" else "third version")
                         + " (verified snapshot)", "file_sha256": snapshot}
    else:
        code = {"which": "fixed code", "file_sha256": fingerprint(),
                "frozen_local": frozen.get("frozen_local")}
    state["code_under_test"] = code
    ev.save_state(state)
    _quiet(ev.cmd_collect, args)
    state = ev.load_state()
    # Which files actually answered: recorded, and checked against the code this run is about.
    loaded = sys.modules.get("app.services.kirana_queries")
    if loaded is not None:
        loaded_from = Path(loaded.__file__).resolve()
        expected_root = (snapshot_root or (x.REPO_DIR / "backend")).resolve()
        state["code_under_test"]["loaded_from"] = str(loaded_from)
        state["code_under_test"]["new_query_layer_loaded"] = "app.services.kirana_semantic" in sys.modules
        ev.save_state(state)
        wrong_place = expected_root not in loaded_from.parents
        wrong_layer = (RUN == "blind2_before") == ("app.services.kirana_semantic" in sys.modules)
        if wrong_place or wrong_layer:
            ev.die(f"{RUN}: the answers were produced by {loaded_from}, not by the code this run is about; "
                   "discard this run's samples.jsonl")
    rows = ev.read_jsonl(ev.SAMPLES_PATH)
    if snapshot_root is None:
        state["code_under_test"]["unchanged_during_collect"] = fingerprint() == code["file_sha256"]
        ev.save_state(state)
    sources: Dict[str, int] = {}
    for r in rows:
        sources[r["answer_source"]] = sources.get(r["answer_source"], 0) + 1
    print(json.dumps({"run": RUN, "answers": len(rows), "answer_sources": sources,
                      "errors": sum(1 for r in rows if r.get("error")),
                      "seconds": round(sum(r["latency_seconds"] for r in rows), 1)}, indent=1))


def _judge_step(func):
    def run(args: argparse.Namespace) -> None:
        _bind(RUN)
        func(args)
    return run


# ------------------------------------------------------------------------------------
# answer correctness (two independent adjudicators, same rubric as the extended evaluation)
# ------------------------------------------------------------------------------------

def _run_material(run: str):
    cases = json.loads(cases_path(run).read_text(encoding="utf-8"))
    base = run_dir(run)
    samples = {r["case_id"]: r for r in ev.read_jsonl(base / "samples.jsonl")}
    references = {r["case_id"]: r["reference"] for r in ev.read_jsonl(base / "references.jsonl")}
    return cases, samples, references


def cmd_adjudication_prepare(_args: argparse.Namespace) -> None:
    rubric = (x.ADJ_DIR / "rubric.txt").read_text(encoding="utf-8")  # the rubric fixed on 2026-12-07
    ADJ_DIR.mkdir(parents=True, exist_ok=True)
    (ADJ_DIR / "rubric.txt").write_text(rubric, encoding="utf-8", newline="\n")
    blocks: List[str] = []
    index: List[Dict[str, str]] = []
    for run in RUNS:
        if not (run_dir(run) / "samples.jsonl").exists():
            continue
        cases, samples, references = _run_material(run)
        for case in cases:
            item = f"{run}:{case['id']}"
            role = ("administrator (may see everything)" if case["user_role"] == "admin" else
                    "staff member Ahmad Kurniawan of Subbagian Teknis (may see public archive documents, letters he "
                    "takes part in, and the budget of his own subbagian only)")
            blocks.append(
                f"===== ITEM {item} BEGIN =====\nAsked by: {role}\nQuestion: {case['query']}\n"
                f"Reference: {references[case['id']]}\nAnswer of the assistant:\n{samples[case['id']]['response']}\n"
                f"===== ITEM {item} END =====\n")
            index.append({"item": item, "run": run, "case_id": case["id"]})
    # Items of the two blind runs are interleaved with the others by a fixed shuffle, so that an
    # adjudicator cannot tell from the position which code produced an answer.
    order = sorted(range(len(blocks)), key=lambda i: hashlib.sha256(index[i]["item"].encode()).hexdigest())
    per_file = 30
    files = {}
    for number in range(0, len(order), per_file):
        chunk = order[number:number + per_file]
        name = f"items_{number // per_file + 1:02d}.txt"
        text = "\n".join(blocks[i] for i in chunk)
        # The run name inside the item id would reveal before/after: replace it by an opaque id.
        for i in chunk:
            opaque = "Q" + hashlib.sha256(index[i]["item"].encode()).hexdigest()[:8]
            text = text.replace(f"ITEM {index[i]['item']} ", f"ITEM {opaque} ")
            index[i]["opaque"] = opaque
            index[i]["file"] = name
        (ADJ_DIR / name).write_text(text, encoding="utf-8", newline="\n")
        files[name] = len(chunk)
    (ADJ_DIR / "index.json").write_text(json.dumps({
        "items": index, "files": files, "rubric_sha256": ev.sha256_file(ADJ_DIR / "rubric.txt"),
        "items_sha256": {n: ev.sha256_file(ADJ_DIR / n) for n in files}}, indent=1), encoding="utf-8")
    print(json.dumps({"items": len(index), "files": files}, indent=1))


def cmd_adjudication_ingest(args: argparse.Namespace) -> None:
    data = json.loads(Path(args.path).read_text(encoding="utf-8"))
    result = data.get("result", data)
    index = json.loads((ADJ_DIR / "index.json").read_text(encoding="utf-8"))
    by_opaque = {i["opaque"]: i for i in index["items"]}
    adjudicators: Dict[str, Dict[str, Dict[str, str]]] = {}
    problems: List[str] = []
    for part in result.get("results", []):
        store = adjudicators.setdefault(part["adjudicator"], {})
        for item in part.get("verdicts", []):
            known = by_opaque.get(item.get("id"))
            if known is None:
                problems.append(f"{part['adjudicator']}: unknown item {item.get('id')}")
            elif item.get("verdict") not in x.VERDICTS:
                problems.append(f"{part['adjudicator']}: bad verdict for {item.get('id')}")
            else:
                store.setdefault(known["item"], {"verdict": item["verdict"], "reason": item.get("reason", "")})
    for who, store in adjudicators.items():
        missing = [i["item"] for i in index["items"] if i["item"] not in store]
        if missing:
            problems.append(f"{who}: {len(missing)} items without a verdict")
    if problems:
        ev.die("adjudication-ingest: " + "; ".join(problems))
    (ADJ_DIR / "verdicts.json").write_text(json.dumps({
        "judge": args.judge, "helper_agent_tokens": data.get("totalTokens"), "ingested_utc": ev._now_utc(),
        "rubric_sha256": index["rubric_sha256"], "adjudicators": adjudicators}, indent=1, ensure_ascii=False),
        encoding="utf-8")
    print(json.dumps({"adjudicators": sorted(adjudicators), "items": len(index["items"])}, indent=1))


# ------------------------------------------------------------------------------------
# report
# ------------------------------------------------------------------------------------

def _correct(verdicts, item: str) -> Optional[bool]:
    if not verdicts:
        return None
    return all(verdicts[w][item]["verdict"] == "correct" for w in verdicts)


def _rate(flags: List[bool]) -> Dict[str, Any]:
    n, k = len(flags), sum(1 for f in flags if f)
    return {"cases": n, "count": k, "rate": k / n if n else None, "wilson95": x.wilson95(k, n)}


def cmd_report(_args: argparse.Namespace) -> None:
    verdicts = {}
    if (ADJ_DIR / "verdicts.json").exists():
        verdicts = json.loads((ADJ_DIR / "verdicts.json").read_text(encoding="utf-8"))["adjudicators"]
    extended = json.loads((x.EXT / "extended_report.json").read_text(encoding="utf-8"))
    before_known = {c["case_id"]: c for c in extended["per_case"]}
    report: Dict[str, Any] = {
        "title": "KIRANA query-layer fix: before and after",
        "generated_local": ev._now_local(),
        "code_freeze": json.loads(FREEZE_PATH.read_text(encoding="utf-8")) if FREEZE_PATH.exists() else None,
        "sealed_set": json.loads(BLIND_SEAL.read_text(encoding="utf-8")),
        "how_to_read_this": [
            "blind2 = 40 questions written, reviewed and sealed by independent agents after the first sealed set had "
            "been read and before the fourth version was written; the developer did not see them until the code was "
            "frozen. blind2_before, blind2_v3 and blind2_after are the same questions answered by the code before "
            "the query-layer work, by the third version and by the fourth version: the fair measure.",
            "known_v4 and blind1_v4 = questions that were used to develop the fix (the first sealed set was read "
            "before the fourth version was written). Their result only shows that the known defects are gone.",
            "correct = both independent adjudicators rated the answer as correct against the reference. The "
            "adjudicators saw the items of all runs mixed and without any mark of which code produced an answer.",
            "Each question was answered once by a model that samples without a fixed seed.",
        ],
        "runs": {},
    }
    per_case: List[Dict[str, Any]] = []
    for run in RUNS:
        if not (run_dir(run) / "samples.jsonl").exists():
            continue
        cases, samples, references = _run_material(run)
        scores = {r["case_id"]: r for r in ev.read_jsonl(run_dir(run) / "ragas_scores_opus.jsonl")}
        ids = [c["id"] for c in cases]
        case_by_id = {c["id"]: c for c in cases}
        checks = {i: x.mechanical_check(case_by_id[i], samples[i]) for i in ids}
        correct = {i: _correct(verdicts, f"{run}:{i}") for i in ids}
        block: Dict[str, Any] = {
            "cases": len(ids),
            "code_under_test": json.loads((run_dir(run) / "run_state.json").read_text(encoding="utf-8")).get("code_under_test"),
            "answer_sources": {src: sum(1 for i in ids if samples[i]["answer_source"] == src)
                               for src in sorted({samples[i]["answer_source"] for i in ids})},
            "mechanical_check": _rate([checks[i]["passed"] for i in ids]),
            "correct": _rate([bool(correct[i]) for i in ids]) if verdicts else None,
            "correct_by_category": ({cat: _rate([bool(correct[i]) for i in ids if case_by_id[i]["category"] == cat])
                                     for cat in ev.CATEGORIES} if verdicts else None),
            "not_correct": [i for i in ids if verdicts and not correct[i]],
        }
        if len(scores) == len(ids):
            block["ragas"] = {m: x.mean_with_ci([scores[i][m] for i in ids if scores[i][m] is not None], f"{run}:{m}")
                              for m in ev.METRIC_NAMES}
            block["ragas_by_category"] = {
                cat: {m: x.mean_with_ci([scores[i][m] for i in ids
                                         if case_by_id[i]["category"] == cat and scores[i][m] is not None],
                                        f"{run}:{cat}:{m}") for m in ev.METRIC_NAMES} for cat in ev.CATEGORIES}
        report["runs"][run] = block
        for i in ids:
            per_case.append({
                "run": run, "case_id": i, "category": case_by_id[i]["category"], "user_role": case_by_id[i]["user_role"],
                "question": case_by_id[i]["query"], "reference": references[i], "answer": samples[i]["response"],
                "answer_source": samples[i]["answer_source"], "latency_seconds": samples[i]["latency_seconds"],
                "n_retrieved_contexts": len(samples[i]["retrieved_contexts"]),
                "mechanical_check": checks[i],
                "adjudication": {w: verdicts[w][f"{run}:{i}"] for w in sorted(verdicts)} if verdicts else None,
                **({m: scores[i][m] for m in ev.METRIC_NAMES} if i in scores else {}),
            })
    # Paired comparison on the sealed questions.
    runs = report["runs"]
    if "blind2_v3" in runs and "blind2_after" in runs and verdicts:
        ids = [c["id"] for c in json.loads(BLIND_CASES.read_text(encoding="utf-8"))]
        v3 = {i: bool(_correct(verdicts, f"blind2_v3:{i}")) for i in ids}
        v4 = {i: bool(_correct(verdicts, f"blind2_after:{i}")) for i in ids}
        b, c = sum(1 for i in ids if v4[i] and not v3[i]), sum(1 for i in ids if v3[i] and not v4[i])
        from math import comb
        report["blind2_v3_vs_v4"] = {
            "fixed_by_round_four": [i for i in ids if v4[i] and not v3[i]],
            "broken_by_round_four": [i for i in ids if v3[i] and not v4[i]],
            "mcnemar_exact_p": (min(1.0, 2 * sum(comb(b + c, k) for k in range(0, min(b, c) + 1)) / 2 ** (b + c))
                                if b + c else None)}
    if "blind2_before" in runs and "blind2_after" in runs and verdicts:
        ids = [c["id"] for c in json.loads(BLIND_CASES.read_text(encoding="utf-8"))]
        before = {i: bool(_correct(verdicts, f"blind2_before:{i}")) for i in ids}
        after = {i: bool(_correct(verdicts, f"blind2_after:{i}")) for i in ids}
        paired: Dict[str, Any] = {
            "fixed_by_the_change": [i for i in ids if after[i] and not before[i]],
            "broken_by_the_change": [i for i in ids if before[i] and not after[i]],
            "correct_in_both": sum(1 for i in ids if before[i] and after[i]),
            "incorrect_in_both": [i for i in ids if not before[i] and not after[i]],
        }
        b, c = len(paired["fixed_by_the_change"]), len(paired["broken_by_the_change"])
        # Exact McNemar test (two-sided binomial on the discordant pairs).
        n = b + c
        if n:
            from math import comb
            tail = sum(comb(n, k) for k in range(0, min(b, c) + 1)) / 2 ** n
            paired["mcnemar_exact_p"] = min(1.0, 2 * tail)
        sb_path, sa_path = run_dir("blind2_before") / "ragas_scores_opus.jsonl", run_dir("blind2_after") / "ragas_scores_opus.jsonl"
        sb = {r["case_id"]: r for r in ev.read_jsonl(sb_path)} if sb_path.exists() else {}
        sa = {r["case_id"]: r for r in ev.read_jsonl(sa_path)} if sa_path.exists() else {}
        if len(sb) == len(ids) and len(sa) == len(ids):
            paired["ragas_difference"] = {}
            for m in ev.METRIC_NAMES:
                both = [i for i in ids if sb[i][m] is not None and sa[i][m] is not None]
                paired["ragas_difference"][m] = {
                    "before_mean": x._mean([sb[i][m] for i in both]), "after_mean": x._mean([sa[i][m] for i in both]),
                    **x.paired_difference_ci([sb[i][m] for i in both], [sa[i][m] for i in both], f"blind:{m}")}
        report["blind_paired"] = paired
    if "known_v4" in runs and verdicts:
        ids = [c["id"] for c in json.loads(KNOWN_CASES.read_text(encoding="utf-8"))]
        was = {i: all(v["verdict"] == "correct" for v in (before_known[i].get("adjudication") or {}).values())
               for i in ids if before_known.get(i, {}).get("adjudication")}
        now = {i: bool(_correct(verdicts, f"known_v4:{i}")) for i in ids}
        report["known_before_after"] = {
            "before_correct": _rate([was[i] for i in ids if i in was]),
            "after_correct": _rate([now[i] for i in ids]),
            "fixed": [i for i in ids if i in was and now[i] and not was[i]],
            "broken": [i for i in ids if i in was and was[i] and not now[i]],
            "note": "before = the adjudication of the extended evaluation (same rubric, same judge model)",
        }
    if verdicts and len(verdicts) >= 2:
        names = sorted(verdicts)
        items = sorted(verdicts[names[0]])
        pairs = [(verdicts[names[0]][i]["verdict"], verdicts[names[1]][i]["verdict"]) for i in items]
        report["adjudicator_agreement"] = {
            "items": len(pairs), "same_verdict": sum(1 for a, b in pairs if a == b),
            "cohen_kappa": x.kappa_multiclass([a for a, _ in pairs], [b for _, b in pairs]),
            "disagreements": [i for i, (a, b) in zip(items, pairs) if a != b]}
    report["per_case"] = per_case
    (V4 / "postfix_report_v4.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    slim = {k: v for k, v in report.items() if k != "per_case"}
    for run, block in slim.get("runs", {}).items():
        block.pop("ragas_by_category", None)
    print(json.dumps(slim, indent=1, ensure_ascii=False, default=str)[:6000])


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", choices=RUNS)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("freeze-code").set_defaults(func=cmd_freeze_code)
    sub.add_parser("references").set_defaults(func=cmd_references)
    sub.add_parser("collect").set_defaults(func=cmd_collect)
    sub.add_parser("prepare").set_defaults(func=_judge_step(cj.cmd_prepare))
    ingest = sub.add_parser("ingest")
    ingest.add_argument("path")
    ingest.add_argument("--judge", required=True)
    ingest.set_defaults(func=_judge_step(cj.cmd_ingest))
    sub.add_parser("score").set_defaults(func=_judge_step(cj.cmd_score))
    sub.add_parser("adjudication-prepare").set_defaults(func=cmd_adjudication_prepare)
    adj = sub.add_parser("adjudication-ingest")
    adj.add_argument("path")
    adj.add_argument("--judge", required=True)
    adj.set_defaults(func=cmd_adjudication_ingest)
    sub.add_parser("report").set_defaults(func=cmd_report)
    args = parser.parse_args()
    if args.command in {"references", "collect", "prepare", "ingest", "score"} and not RUN:
        parser.error("--run is required for this command")
    args.func(args)


if __name__ == "__main__":
    main()
