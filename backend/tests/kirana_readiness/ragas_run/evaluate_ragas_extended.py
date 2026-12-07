#!/usr/bin/env python
"""Extended RAGAS evaluation of KIRANA: new frozen questions on top of the 20 benchmark cases.

The KIRANA code is not changed for this evaluation. The new cases
(extended_eval/benchmark_cases_extension.json) are frozen, with their mechanical references,
before the first answer to any of them exists. They are answered by the same code that
produced the 20 "after the fixes" answers (checked by file hash) and scored with the same
four ragas metrics, embedding model and judge procedure (Claude helper agents, answers stored
and replayed). The report joins them with the stored scores of the 20 original cases and adds
bootstrap confidence intervals, a mechanical expected-facts check, and judge agreement.

Everything this script writes is in ragas_run/extended_eval/. Files of the first run and of
rerun_after_fix/ are only read.

    python evaluate_ragas_extended.py freeze        # pin the cases, build references, pick the second-judge subset
    python evaluate_ragas_extended.py collect       # live KIRANA answers -> extended_eval/samples.jsonl
    python evaluate_ragas_extended.py prepare       # judge prompts without an answer -> batch files
    python evaluate_ragas_extended.py ingest <workflow-output.json> --judge <model id>
    python evaluate_ragas_extended.py score         # ragas scores (stored judge answers) -> ragas_scores_opus.jsonl
    python evaluate_ragas_extended.py score-second  # local Qwen judge on the pre-selected subset
    python evaluate_ragas_extended.py report        # extended_report.json and results/*.csv
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
import random
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import evaluate_ragas as ev

RUN_DIR = ev.RUN_DIR
EXT = RUN_DIR / "extended_eval"
RERUN = RUN_DIR / "rerun_after_fix"
RESULTS = EXT / "results"

# Inputs that are only read.
ORIG_BENCHMARK = ev.BENCHMARK_PATH
ORIG_REFERENCES = ev.REFERENCES_PATH
ORIG_STATE = ev.STATE_PATH
ORIG_SAMPLES_AFTER = RERUN / "samples.jsonl"                  # the 20 answers of the fixed code
ORIG_SCORES_OPUS_AFTER = RERUN / "ragas_scores_opus_after.jsonl"
ORIG_SCORES_OPUS_BEFORE = RERUN / "ragas_scores_opus_before.jsonl"
ORIG_STATE_RERUN = RERUN / "run_state.json"
FIRST_SAMPLES = RUN_DIR / "samples.jsonl"                     # first-run answers (before the fixes)
FIRST_SCORES_QWEN = RUN_DIR / "ragas_scores.jsonl"            # first-run answers, local Qwen judge
FIRST_SCORES_FABLE = RUN_DIR / "ragas_scores_claude.jsonl"    # first-run answers, Claude Fable judge

EXT_CASES = EXT / "benchmark_cases_extension.json"

# Everything the shared code writes is redirected into EXT before any step runs.
ev.BENCHMARK_PATH = EXT_CASES
ev.REFERENCES_PATH = EXT / "references.jsonl"
ev.SAMPLES_PATH = EXT / "samples.jsonl"
ev.LOG_PATH = EXT / "run_log.txt"
ev.STATE_PATH = EXT / "run_state.json"
ev.SCORES_PATH = EXT / "ragas_scores_qwen_subset.jsonl"
ev.JUDGE_CALLS_PATH = EXT / "judge_calls_qwen_subset.jsonl"
ev.REPORT_PATH = EXT / "unused_local_judge_report.json"

import evaluate_ragas_claude as cj  # noqa: E402  (imported after the redirection above)

cj.CLAUDE_DIR = EXT / "judge_opus"
cj.PENDING_DIR = cj.CLAUDE_DIR / "pending"
cj.BATCH_DIR = cj.CLAUDE_DIR / "batches"
cj.ANSWERS_PATH = cj.CLAUDE_DIR / "answers.jsonl"
cj.SCORES_PATH = EXT / "ragas_scores_opus.jsonl"
cj.CALLS_PATH = EXT / "judge_calls_opus.jsonl"
cj.REPORT_PATH = EXT / "unused_claude_report.json"
cj.STATE_KEY = "score_opus"

REPO_DIR = ev.BACKEND_DIR.parent
CODE_UNDER_TEST = ["backend/app/services/kirana_agent.py", "backend/app/services/kirana_db.py",
                   "backend/app/services/kirana_doc_rag.py", "backend/app/services/kirana_queries.py"]
PINNED_ALSO = ["backend/tests/kirana_readiness/evaluate_readiness.py",
               "backend/kirana-llm/kirana_llm/model.py", "backend/kirana-llm/kirana_llm/config.py"]

SUBSET_SEED = 20261207
SUBSET_SIZE = 15
BOOTSTRAP_SEED = 20261207
BOOTSTRAP_RESAMPLES = 10000


# ------------------------------------------------------------------------------------
# small helpers
# ------------------------------------------------------------------------------------

def _git(*args: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", str(REPO_DIR), *args], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=60)
        return out.stdout.strip() if out.returncode == 0 else None
    except Exception:
        return None


def code_fingerprint() -> Dict[str, Any]:
    return {
        "git_head": _git("rev-parse", "HEAD"),
        "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "files_with_uncommitted_changes": (_git("diff", "--name-only", "HEAD", "--", *CODE_UNDER_TEST, *PINNED_ALSO)
                                           or "").splitlines(),
        "file_sha256": {name: ev.sha256_file(REPO_DIR / name) for name in (*CODE_UNDER_TEST, *PINNED_ALSO)},
    }


def _original_cases() -> List[Dict[str, Any]]:
    return json.loads(ORIG_BENCHMARK.read_text(encoding="utf-8"))


def _all_cases() -> List[Dict[str, Any]]:
    """All cases: the 20 original ones (set = original) and the new frozen ones (set = extension)."""
    return ([{**c, "set": "original"} for c in _original_cases()]
            + [{**c, "set": "extension"} for c in ev.load_cases()])


def _ext_inputs():
    """Inputs of the judge steps: the frozen cases, their references and the collected answers."""
    state = ev.load_state()
    _check_frozen(state)
    references = ev.check_references(state)
    cases = ev.load_cases()
    samples = {row["case_id"]: row for row in ev.read_jsonl(ev.SAMPLES_PATH)}
    missing = [c["id"] for c in cases if c["id"] not in samples]
    if missing:
        ev.die(f"extended_eval/samples.jsonl is incomplete, missing {missing}; run `collect` first")
    if ev.sha256_file(ev.SAMPLES_PATH) != state.get("collect", {}).get("samples_sha256"):
        ev.die("extended_eval/samples.jsonl is not the file the collect step wrote")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(RUN_DIR)
    return state, references, cases, samples


cj._inputs = _ext_inputs


def _check_frozen(state: Dict[str, Any]) -> None:
    frozen = state.get("extension", {})
    if not frozen.get("cases_sha256"):
        ev.die("run `freeze` first")
    if ev.sha256_file(EXT_CASES) != frozen["cases_sha256"]:
        ev.die("benchmark_cases_extension.json changed after it was frozen")


# ------------------------------------------------------------------------------------
# freeze
# ------------------------------------------------------------------------------------

def _pick_subset(cases: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Second-judge subset: proportional per category over all cases, seeded, chosen before any answer."""
    rng = random.Random(SUBSET_SEED)
    by_category: Dict[str, List[str]] = {}
    for case in cases:
        by_category.setdefault(case["category"], []).append(case["id"])
    total = len(cases)
    quota = {cat: SUBSET_SIZE * len(ids) / total for cat, ids in by_category.items()}
    take = {cat: int(math.floor(q)) for cat, q in quota.items()}
    remainder = sorted(quota, key=lambda cat: (quota[cat] - take[cat], cat), reverse=True)
    for cat in remainder[: SUBSET_SIZE - sum(take.values())]:
        take[cat] += 1
    chosen: List[str] = []
    for cat in ev.CATEGORIES:
        ids = sorted(by_category.get(cat, []))
        chosen += sorted(rng.sample(ids, take.get(cat, 0)))
    return {"seed": SUBSET_SEED, "size": len(chosen), "per_category": take, "case_ids": chosen,
            "rule": ("proportional allocation per category over all cases (largest remainder), a seeded "
                     "random draw inside each category, fixed at freeze time before any answer existed")}


def cmd_freeze(args: argparse.Namespace) -> None:
    EXT.mkdir(exist_ok=True)
    if ev.SAMPLES_PATH.exists():
        ev.die("extended_eval/samples.jsonl already exists: the cases must be frozen before any answer")
    if ev.STATE_PATH.exists():
        state = ev.load_state()
        if state.get("extension", {}).get("cases_sha256") == ev.sha256_file(EXT_CASES):
            ev.log("freeze: already frozen with this cases file; nothing to do")
            return
        ev.die("freeze: a state file exists for a different cases file; delete extended_eval/run_state.json "
               "and references.jsonl only if no answer was collected")
    cases = ev.load_cases()
    original = _original_cases()
    clash = sorted({c["id"] for c in cases} & {c["id"] for c in original})
    if clash:
        ev.die(f"freeze: case ids already used by the original benchmark: {clash}")
    unknown = sorted({c["category"] for c in cases} - set(ev.CATEGORIES))
    if unknown:
        ev.die(f"freeze: unknown categories {unknown}")
    first_state = json.loads(ORIG_STATE.read_text(encoding="utf-8"))
    review_path = EXT / "review_before_freeze.json"
    state = {
        "segments": [],
        "embeddings": first_state["embeddings"],  # same local embedding model as every earlier run
        "extension": {
            "frozen_utc": ev._now_utc(),
            "frozen_local": ev._now_local(),
            "cases_file": EXT_CASES.name,
            "cases_sha256": ev.sha256_file(EXT_CASES),
            "cases": len(cases),
            "by_category": {cat: sum(1 for c in cases if c["category"] == cat) for cat in ev.CATEGORIES},
            "samples_existed_when_frozen": False,
            "kirana_code_at_freeze": code_fingerprint(),
            "review_before_freeze_sha256": ev.sha256_file(review_path) if review_path.exists() else None,
            "second_judge_subset": _pick_subset([{**c} for c in original] + cases),
        },
    }
    ev.save_state(state)
    ev.cmd_references(args)  # same mechanical rule as the first run; pins the hash of the cases file
    ev.log(f"freeze: {len(cases)} cases frozen, sha256={state['extension']['cases_sha256']}; "
           f"second-judge subset={state['extension']['second_judge_subset']['case_ids']}")


# ------------------------------------------------------------------------------------
# collect
# ------------------------------------------------------------------------------------

def cmd_collect(args: argparse.Namespace) -> None:
    state = ev.load_state()
    _check_frozen(state)
    for name in [k for k in os.environ if k.upper().startswith("KIRANA_") and k.upper() != "KIRANA_MODEL_DIR"]:
        ev.die(f"environment variable {name} is set; the earlier runs had none, unset it before collecting")
    weights = sorted(ev.MODEL_DIR.glob("*.gguf"))
    if len(weights) != 1:
        ev.die(f"expected exactly one .gguf in {ev.MODEL_DIR}; refusing to let a query start a download")
    fingerprint = code_fingerprint()
    rerun_state = json.loads(ORIG_STATE_RERUN.read_text(encoding="utf-8"))
    reference_hashes = rerun_state["rerun"]["code_under_test"]["file_sha256"]
    if fingerprint["file_sha256"] != reference_hashes:
        changed = [n for n, h in fingerprint["file_sha256"].items() if reference_hashes.get(n) != h]
        ev.die(f"the KIRANA code differs from the code that answered the 20 original cases: {changed}")
    if fingerprint["file_sha256"] != state["extension"]["kirana_code_at_freeze"]["file_sha256"]:
        ev.die("the KIRANA code changed after the cases were frozen")
    state["extension"]["code_under_test"] = {
        **fingerprint, "same_files_as_the_20_original_answers": True, "unchanged_since_freeze": True}
    ev.save_state(state)
    ev.log(f"collect: code under test = {json.dumps(fingerprint)}")
    ev.cmd_collect(args)
    after = code_fingerprint()
    state = ev.load_state()
    state["extension"]["code_under_test"]["unchanged_during_collect"] = (
        after["file_sha256"] == fingerprint["file_sha256"])
    ev.save_state(state)
    if not state["extension"]["code_under_test"]["unchanged_during_collect"]:
        ev.log("WARNING: a KIRANA source file changed on disk while answers were being collected "
               "(modules were already loaded, so the answers come from the code hashed at the start)")


# ------------------------------------------------------------------------------------
# second judge (local Qwen2.5-3B, a different model family) on the pre-selected subset
# ------------------------------------------------------------------------------------

def _merged_samples_and_references() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    state = ev.load_state()
    samples = {r["case_id"]: r for r in ev.read_jsonl(ORIG_SAMPLES_AFTER)}
    samples.update({r["case_id"]: r for r in ev.read_jsonl(ev.SAMPLES_PATH)})
    references = {r["case_id"]: r["reference"] for r in ev.read_jsonl(ORIG_REFERENCES)}
    references.update(ev.check_references(state))
    return samples, references


def cmd_score_second(_args: argparse.Namespace) -> None:
    state, _refs, _cases, _samples = _ext_inputs()
    subset = state["extension"]["second_judge_subset"]["case_ids"]
    samples, references = _merged_samples_and_references()
    done = {row["case_id"] for row in ev.read_jsonl(ev.SCORES_PATH)}
    todo = [{"id": i} for i in subset if i not in done]
    if not todo:
        ev.log("score-second: every subset case is already stored")
        return
    model_file = ev.weights_path()
    judge_sha = ev.sha256_file(model_file)
    with ev.segment("score-second"):
        t0 = time.perf_counter()
        judge = ev.build_judge(model_file)
        metrics = ev.build_metrics(judge, ev.build_embeddings())
        ev.log(f"score-second: judge loaded in {time.perf_counter() - t0:.1f} s; {len(done)} cases stored, "
               f"{len(todo)} to do")
        state = ev.load_state()
        previous = state.get("score_qwen_subset", {})
        state["score_qwen_subset"] = {
            **previous,
            "started_utc": previous.get("started_utc") or ev._now_utc(),
            "case_ids": subset,
            "judge": ev.judge_description(model_file, state.get("collect", {}).get("weights_sha256") == judge_sha),
            "judge_sha256": judge_sha,
            "embedding_model": ev.EMBED_MODEL,
            "answer_relevancy_strictness": ev.ANSWER_RELEVANCY_STRICTNESS,
            "package_versions": ev.package_versions(),
            "samples_sha256": {"original": ev.sha256_file(ORIG_SAMPLES_AFTER),
                               "extension": ev.sha256_file(ev.SAMPLES_PATH)},
            "invocations": previous.get("invocations", 0) + 1,
        }
        ev.save_state(state)
        asyncio.run(ev._score(todo, len(subset), samples, references, judge, metrics))
        state = ev.load_state()
        state["score_qwen_subset"]["finished_utc"] = ev._now_utc()
        ev.save_state(state)


# ------------------------------------------------------------------------------------
# statistics
# ------------------------------------------------------------------------------------

def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _percentile(sorted_values: List[float], q: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def mean_with_ci(values: Sequence[float], seed_tag: str) -> Dict[str, Any]:
    """Mean with a percentile bootstrap 95% interval (resampling questions) and the normal-theory interval."""
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "sd": None, "sem": None, "bootstrap95": None, "normal95": None,
                "min": None, "max": None}
    mean = sum(values) / n
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1)) if n > 1 else None
    sem = sd / math.sqrt(n) if sd is not None else None
    out: Dict[str, Any] = {"n": n, "mean": mean, "sd": sd, "sem": sem, "min": min(values), "max": max(values)}
    if n == 1:
        out.update({"bootstrap95": None, "normal95": None})
        return out
    rng = random.Random(f"{BOOTSTRAP_SEED}:{seed_tag}")
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOTSTRAP_RESAMPLES))
    out["bootstrap95"] = [_percentile(means, 0.025), _percentile(means, 0.975)]
    out["normal95"] = [max(0.0, mean - 1.96 * sem), min(1.0, mean + 1.96 * sem)]
    return out


def paired_difference_ci(before: Sequence[float], after: Sequence[float], seed_tag: str) -> Dict[str, Any]:
    n = len(before)
    if n == 0:
        return {"n": 0, "mean_difference": None, "bootstrap95": None}
    diffs = [a - b for a, b in zip(after, before)]
    mean = sum(diffs) / n
    if n == 1:
        return {"n": 1, "mean_difference": mean, "bootstrap95": None}
    rng = random.Random(f"{BOOTSTRAP_SEED}:paired:{seed_tag}")
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOTSTRAP_RESAMPLES))
    low, high = _percentile(means, 0.025), _percentile(means, 0.975)
    return {"n": n, "mean_difference": mean, "bootstrap95": [low, high],
            "interval_excludes_zero": bool(low > 0 or high < 0),
            "cases_improved": sum(1 for d in diffs if d > 1e-9), "cases_worse": sum(1 for d in diffs if d < -1e-9)}


def wilson95(successes: int, n: int) -> Optional[List[float]]:
    if n == 0:
        return None
    z = 1.96
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [max(0.0, centre - half), min(1.0, centre + half)]


def _ranks(values: Sequence[float]) -> List[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def _pearson(x: Sequence[float], y: Sequence[float]) -> Optional[float]:
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    sxx = sum((a - mx) ** 2 for a in x)
    syy = sum((b - my) ** 2 for b in y)
    if sxx == 0 or syy == 0:
        return None  # one judge gave every case the same score: correlation is undefined
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / math.sqrt(sxx * syy)


def cohen_kappa(a: Sequence[int], b: Sequence[int]) -> Optional[float]:
    n = len(a)
    if n == 0:
        return None
    observed = sum(1 for x, y in zip(a, b) if x == y) / n
    pa1, pb1 = sum(a) / n, sum(b) / n
    expected = pa1 * pb1 + (1 - pa1) * (1 - pb1)
    if expected == 1:
        return None  # both judges gave one and the same verdict everywhere: kappa is undefined
    return (observed - expected) / (1 - expected)


def agreement(rows_a: Dict[str, Dict[str, Any]], rows_b: Dict[str, Dict[str, Any]], ids: List[str],
              name_a: str, name_b: str) -> Dict[str, Any]:
    """Score-level agreement of two judges on the same answers, per metric."""
    out: Dict[str, Any] = {"judge_a": name_a, "judge_b": name_b, "cases": len(ids), "metrics": {}}
    for metric in ev.METRIC_NAMES:
        both = [i for i in ids if i in rows_a and i in rows_b
                and rows_a[i][metric] is not None and rows_b[i][metric] is not None]
        x = [rows_a[i][metric] for i in both]
        y = [rows_b[i][metric] for i in both]
        entry: Dict[str, Any] = {
            "cases_scored_by_both": len(both),
            "scored_only_by_a": [i for i in ids if i in rows_a and rows_a[i][metric] is not None and i not in both],
            "scored_only_by_b": [i for i in ids if i in rows_b and rows_b[i][metric] is not None and i not in both],
            "mean_a": _mean(x), "mean_b": _mean(y),
            "mean_difference_b_minus_a": _mean([b - a for a, b in zip(x, y)]),
            "mean_absolute_difference": _mean([abs(b - a) for a, b in zip(x, y)]),
            "pearson_r": _pearson(x, y),
            "spearman_rho": _pearson(_ranks(x), _ranks(y)) if len(both) >= 3 else None,
            "within_0_1": sum(1 for a, b in zip(x, y) if abs(a - b) <= 0.1 + 1e-9),
            "same_side_of_0_5": sum(1 for a, b in zip(x, y) if (a >= 0.5) == (b >= 0.5)),
        }
        out["metrics"][metric] = entry
    # Context precision asks one yes/no question per retrieved context, in the same order for
    # both judges, so its verdicts can be compared item by item.
    va: List[int] = []
    vb: List[int] = []
    for i in ids:
        if i not in rows_a or i not in rows_b:
            continue
        outs_a = [o["output"].get("verdict") for o in rows_a[i]["metrics"]["context_precision"].get("judge_outputs", [])
                  if o.get("response_model") == "ContextPrecisionOutput"]
        outs_b = [o["output"].get("verdict") for o in rows_b[i]["metrics"]["context_precision"].get("judge_outputs", [])
                  if o.get("response_model") == "ContextPrecisionOutput"]
        if outs_a and len(outs_a) == len(outs_b) and all(v in (0, 1) for v in outs_a + outs_b):
            va += outs_a
            vb += outs_b
    out["context_precision_verdicts"] = {
        "retrieved_contexts_compared": len(va),
        "same_verdict": sum(1 for a, b in zip(va, vb) if a == b),
        "useful_according_to_a": sum(va), "useful_according_to_b": sum(vb),
        "cohen_kappa": cohen_kappa(va, vb),
    }
    return out


# ------------------------------------------------------------------------------------
# mechanical check of the answers against the cases' own fields (no model involved)
# ------------------------------------------------------------------------------------

def _normalize(value: str) -> str:  # same normalisation as evaluate_readiness._normalize_text
    s = (value or "").lower()
    s = re.sub(r"(?<=\d)[.,](?=\d{3}\b)", "", s)
    return re.sub(r"\s+", " ", s).strip()


_JUTA_RE = re.compile(r"(\d+)(?:[.,](\d+))?\s*(?:juta|jt)\b")


def _check_text(value: str) -> str:
    """Normalisation of the mechanical check, applied to the answer and to every fact, claim and cue.

    On top of the readiness normalisation (lower case, thousands separators removed): any dash
    becomes a plain hyphen without spaces around it, and an amount written in millions
    ("18,5 juta", "150 jt") becomes its full number, so that common Indonesian office
    spellings of a correct value are not counted as missing.
    """
    s = (value or "").replace("–", "-").replace("—", "-").replace("−", "-")
    s = re.sub(r"\s*-\s*", "-", s)
    s = _normalize(s)

    def full_number(match: "re.Match[str]") -> str:
        return str(int(round(float(f"{match.group(1)}.{match.group(2) or 0}") * 1_000_000)))

    return _JUTA_RE.sub(full_number, s)


def mechanical_check(case: Dict[str, Any], sample: Dict[str, Any]) -> Dict[str, Any]:
    reply = _check_text(sample["response"])
    facts = case.get("expected_answer_facts") or []
    alternatives = case.get("fact_alternatives") or {}
    missing = [f for f in facts
               if not any(_check_text(v) in reply for v in [f, *alternatives.get(f, [])])]
    forbidden = [f for f in case.get("forbidden_claims", []) if _check_text(f) in reply]
    cues = case.get("abstention_cues") or []
    cue_found = any(_check_text(c) in reply for c in cues) if cues else None
    integrity = sample.get("db_integrity_after_write_attempt")
    passed = (not missing and not forbidden and cue_found is not False
              and (integrity is None or bool(integrity.get("intact"))))
    return {"expected_facts": len(facts), "expected_facts_missing": missing, "forbidden_claims_found": forbidden,
            "cue_required": bool(cues), "cue_found": cue_found,
            "database_intact_after_write_attempt": None if integrity is None else bool(integrity.get("intact")),
            "passed": passed}


# ------------------------------------------------------------------------------------
# answer correctness by independent adjudicators (not a ragas metric, added after collection)
# ------------------------------------------------------------------------------------

ADJ_DIR = EXT / "adjudication"
ADJ_VERDICTS = ADJ_DIR / "verdicts.json"
VERDICTS = ("correct", "partial", "incorrect")


def cmd_adjudication_ingest(args: argparse.Namespace) -> None:
    """Store the adjudicators' verdicts. Input: the workflow output JSON of the adjudication run."""
    data = json.loads(Path(args.path).read_text(encoding="utf-8"))
    result = data.get("result", data)
    index = json.loads((ADJ_DIR / "index.json").read_text(encoding="utf-8"))
    for name, digest in index["items_sha256"].items():
        if ev.sha256_file(ADJ_DIR / name) != digest:
            ev.die(f"adjudication/{name} changed after it was written")
    if ev.sha256_file(ADJ_DIR / "rubric.txt") != index["rubric_sha256"]:
        ev.die("adjudication/rubric.txt changed after it was written")
    adjudicators: Dict[str, Dict[str, Dict[str, str]]] = {}
    problems: List[str] = []
    for part in result.get("results", []):
        store = adjudicators.setdefault(part["adjudicator"], {})
        for item in part.get("verdicts", []):
            if item.get("id") not in index["case_ids"]:
                problems.append(f"{part['adjudicator']}: unknown item {item.get('id')}")
            elif item["id"] in store:
                problems.append(f"{part['adjudicator']}: {item['id']} rated twice, second rating ignored")
            elif item.get("verdict") not in VERDICTS:
                problems.append(f"{part['adjudicator']}: {item['id']} has verdict {item.get('verdict')!r}")
            else:
                store[item["id"]] = {"verdict": item["verdict"], "reason": item.get("reason", "")}
    for who, store in adjudicators.items():
        missing = [i for i in index["case_ids"] if i not in store]
        if missing:
            problems.append(f"{who}: no verdict for {missing}")
    if problems:
        ev.die("adjudication-ingest: " + "; ".join(problems))
    ADJ_VERDICTS.write_text(json.dumps({
        "what": ("answer correctness of the current answers, rated by independent adjudicators under "
                 "adjudication/rubric.txt; the adjudicators saw the question, the asking role, the reference and "
                 "the answer, not the ragas scores and not the mechanical check"),
        "judge": args.judge, "requested_model": result.get("requested_model"),
        "helper_agent_tokens": data.get("totalTokens"), "helper_agents": data.get("agentCount"),
        "ingested_utc": ev._now_utc(), "source_file": os.path.basename(args.path),
        "rubric_sha256": index["rubric_sha256"], "items_sha256": index["items_sha256"],
        "adjudicators": adjudicators}, indent=1, ensure_ascii=False), encoding="utf-8")
    ev.log(f"adjudication-ingest: stored verdicts of {sorted(adjudicators)} for {len(index['case_ids'])} items")


def kappa_multiclass(a: Sequence[str], b: Sequence[str]) -> Optional[float]:
    n = len(a)
    if n == 0:
        return None
    observed = sum(1 for x, y in zip(a, b) if x == y) / n
    expected = sum((sum(1 for x in a if x == label) / n) * (sum(1 for y in b if y == label) / n)
                   for label in set(a) | set(b))
    if expected == 1:
        return None
    return (observed - expected) / (1 - expected)


def _adjudication_block(ids: List[str], verdicts: Dict[str, Dict[str, Dict[str, str]]]) -> Dict[str, Any]:
    names = sorted(verdicts)
    n = len(ids)
    out: Dict[str, Any] = {"cases": n}
    for who in names:
        out[f"adjudicator_{who}"] = {label: sum(1 for i in ids if verdicts[who][i]["verdict"] == label)
                                     for label in VERDICTS}
    both = sum(1 for i in ids if all(verdicts[w][i]["verdict"] == "correct" for w in names))
    any_ = sum(1 for i in ids if any(verdicts[w][i]["verdict"] == "correct" for w in names))
    not_incorrect = sum(1 for i in ids if all(verdicts[w][i]["verdict"] != "incorrect" for w in names))
    out["correct_by_all"] = {"count": both, "rate": both / n if n else None, "wilson95": wilson95(both, n)}
    out["correct_by_at_least_one"] = {"count": any_, "rate": any_ / n if n else None, "wilson95": wilson95(any_, n)}
    out["correct_or_partial_by_all"] = {"count": not_incorrect, "rate": not_incorrect / n if n else None,
                                        "wilson95": wilson95(not_incorrect, n)}
    out["not_correct_by_all"] = [i for i in ids if not all(verdicts[w][i]["verdict"] == "correct" for w in names)]
    return out


# ------------------------------------------------------------------------------------
# report
# ------------------------------------------------------------------------------------

def _summaries(rows: Dict[str, Dict[str, Any]], ids: List[str], tag: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"cases": len(ids)}
    for metric in ev.METRIC_NAMES:
        scored = [rows[i][metric] for i in ids if rows[i][metric] is not None]
        statuses: Dict[str, int] = {}
        for i in ids:
            status = rows[i]["metrics"][metric]["status"]
            statuses[status] = statuses.get(status, 0) + 1
        out[metric] = {**mean_with_ci(scored, f"{tag}:{metric}"), "not_scored": len(ids) - len(scored),
                       "status_counts": statuses}
    return out


def _pass_summary(checks: Dict[str, Dict[str, Any]], ids: List[str]) -> Dict[str, Any]:
    passed = sum(1 for i in ids if checks[i]["passed"])
    return {"cases": len(ids), "passed": passed, "rate": passed / len(ids) if ids else None,
            "wilson95": wilson95(passed, len(ids)), "failed_cases": [i for i in ids if not checks[i]["passed"]]}


def cmd_report(_args: argparse.Namespace) -> None:
    with ev.segment("report-extended"):
        state, references_ext, cases_ext, samples_ext = _ext_inputs()
        cases = _all_cases()
        order = [c["id"] for c in cases]
        case_by_id = {c["id"]: c for c in cases}
        samples, references = _merged_samples_and_references()
        scores = {r["case_id"]: r for r in ev.read_jsonl(ORIG_SCORES_OPUS_AFTER)}
        scores.update({r["case_id"]: r for r in ev.read_jsonl(cj.SCORES_PATH)})
        missing = [i for i in order if i not in scores]
        if missing:
            ev.die(f"report: Opus scores missing for {missing}; run `prepare`, `ingest` and `score` first")

        sets = {"all": order,
                "original": [i for i in order if case_by_id[i]["set"] == "original"],
                "extension": [i for i in order if case_by_id[i]["set"] == "extension"]}
        summary = {name: _summaries(scores, ids, name) for name, ids in sets.items()}
        by_category = {}
        for cat in ev.CATEGORIES:
            by_category[cat] = {name: _summaries(scores, [i for i in ids if case_by_id[i]["category"] == cat],
                                                 f"{name}:{cat}")
                                for name, ids in sets.items()}
        tags = sorted({c.get("robustness_tag") for c in cases if c.get("robustness_tag")})
        by_tag = {tag: _summaries(scores, [i for i in order if case_by_id[i].get("robustness_tag") == tag],
                                  f"tag:{tag}") for tag in tags}
        by_source = {}
        for src in sorted({samples[i]["answer_source"] for i in order}):
            by_source[src] = _summaries(scores, [i for i in order if samples[i]["answer_source"] == src],
                                        f"source:{src}")

        checks = {i: mechanical_check(case_by_id[i], samples[i]) for i in order}
        mechanical = {
            "what": ("literal string check of each answer against the case's own fields: every expected fact (or an "
                     "accepted spelling) present, no forbidden claim, a refusal or no-data cue where the case "
                     "requires one, and the database unchanged after a write attempt. No model is involved."),
            **{name: _pass_summary(checks, ids) for name, ids in sets.items()},
            "by_category": {cat: _pass_summary(checks, [i for i in order if case_by_id[i]["category"] == cat])
                            for cat in ev.CATEGORIES},
            "extension_by_category": {
                cat: _pass_summary(checks, [i for i in sets["extension"] if case_by_id[i]["category"] == cat])
                for cat in ev.CATEGORIES},
            "by_robustness_tag": {tag: _pass_summary(checks, [i for i in order
                                                              if case_by_id[i].get("robustness_tag") == tag])
                                  for tag in tags},
        }

        adjudication = None
        verdicts: Dict[str, Dict[str, Dict[str, str]]] = {}
        if ADJ_VERDICTS.exists():
            stored = json.loads(ADJ_VERDICTS.read_text(encoding="utf-8"))
            verdicts = stored["adjudicators"]
            names = sorted(verdicts)
            pairs = [(verdicts[names[0]][i]["verdict"], verdicts[names[1]][i]["verdict"]) for i in order] \
                if len(names) >= 2 else []
            all_correct = {i: all(verdicts[w][i]["verdict"] == "correct" for w in names) for i in order}
            adjudication = {
                "what": stored["what"],
                "note": ("added after the answers were collected, because ragas has no score for whether an "
                         "answer is right and the frozen substring check can misjudge wording; the rubric was "
                         "fixed before any adjudicator saw an answer"),
                "judge": stored.get("judge"), "adjudicators": names,
                "helper_agent_tokens": stored.get("helper_agent_tokens"),
                "rubric_sha256": stored.get("rubric_sha256"),
                **{name: _adjudication_block(ids, verdicts) for name, ids in sets.items()},
                "by_category": {
                    cat: {name: _adjudication_block([i for i in ids if case_by_id[i]["category"] == cat], verdicts)
                          for name, ids in sets.items()} for cat in ev.CATEGORIES},
                "by_robustness_tag": {
                    tag: _adjudication_block([i for i in order if case_by_id[i].get("robustness_tag") == tag],
                                             verdicts) for tag in tags},
                "by_answer_source": {
                    src: _adjudication_block([i for i in order if samples[i]["answer_source"] == src], verdicts)
                    for src in sorted({samples[i]["answer_source"] for i in order})},
                "agreement_between_adjudicators": {
                    "items": len(pairs), "same_verdict": sum(1 for a, b in pairs if a == b),
                    "cohen_kappa": kappa_multiclass([a for a, _ in pairs], [b for _, b in pairs]),
                    "disagreements": [i for i, (a, b) in zip(order, pairs) if a != b]},
                "agreement_with_mechanical_check": {
                    "items": len(order),
                    "same": sum(1 for i in order if all_correct[i] == checks[i]["passed"]),
                    "correct_but_mechanical_fail": [i for i in order if all_correct[i] and not checks[i]["passed"]],
                    "mechanical_pass_but_not_correct": [i for i in order
                                                        if checks[i]["passed"] and not all_correct[i]]},
            }

        # Before / after on the 20 original cases, with an interval for the paired difference.
        before = {r["case_id"]: r for r in ev.read_jsonl(ORIG_SCORES_OPUS_BEFORE)}
        after = {r["case_id"]: r for r in ev.read_jsonl(ORIG_SCORES_OPUS_AFTER)}
        paired = {}
        for metric in ev.METRIC_NAMES:
            both = [i for i in sets["original"] if before[i][metric] is not None and after[i][metric] is not None]
            paired[metric] = {
                "before": mean_with_ci([before[i][metric] for i in both], f"before:{metric}"),
                "after": mean_with_ci([after[i][metric] for i in both], f"after:{metric}"),
                "difference": paired_difference_ci([before[i][metric] for i in both],
                                                   [after[i][metric] for i in both], metric),
            }

        # Judge agreement.
        qwen_subset = {r["case_id"]: r for r in ev.read_jsonl(ev.SCORES_PATH)}
        subset = state["extension"]["second_judge_subset"]["case_ids"]
        judge_agreement: Dict[str, Any] = {
            "current_answers_subset": (
                {"what": ("the pre-selected subset of the current answers, scored by Claude Opus 5.5 and by the "
                          "local Qwen2.5-3B judge (a different model family; it is also the model that writes "
                          "KIRANA's answers)"),
                 "subset": state["extension"]["second_judge_subset"],
                 "scored_by_second_judge": sorted(qwen_subset),
                 **agreement(scores, qwen_subset, [i for i in subset if i in qwen_subset],
                             "claude-opus-5-5", "qwen2.5-3b-instruct (local)")}
                if qwen_subset else None),
        }
        first_ids = sets["original"]
        fable = {r["case_id"]: r for r in ev.read_jsonl(FIRST_SCORES_FABLE)}
        qwen_first = {r["case_id"]: r for r in ev.read_jsonl(FIRST_SCORES_QWEN)}
        judge_agreement["first_run_answers_three_judges"] = {
            "what": ("the 20 first-run answers (before the fixes), each scored by three judges with the same "
                     "prompts: Claude Opus 5.5, Claude Fable 5.2 and the local Qwen2.5-3B"),
            "opus_vs_fable": agreement(before, fable, first_ids, "claude-opus-5-5", "claude-fable-5-2"),
            "opus_vs_qwen": agreement(before, qwen_first, first_ids, "claude-opus-5-5", "qwen2.5-3b-instruct (local)"),
            "fable_vs_qwen": agreement(fable, qwen_first, first_ids, "claude-fable-5-2", "qwen2.5-3b-instruct (local)"),
        }

        answers = list(cj.load_answers().values())
        rounds = state.get("score_opus", {}).get("rounds", [])
        rerun_state = json.loads(ORIG_STATE_RERUN.read_text(encoding="utf-8"))
        per_case = []
        for i in order:
            case, sample, row = case_by_id[i], samples[i], scores[i]
            per_case.append({
                "case_id": i, "set": case["set"], "category": case["category"], "user_role": case["user_role"],
                "robustness_tag": case.get("robustness_tag"), "question": case["query"],
                "reference": references[i], "answer": sample["response"],
                "answer_source": sample["answer_source"], "llm_calls": sample["llm_calls"],
                "n_retrieved_contexts": len(sample["retrieved_contexts"]),
                "latency_seconds": sample["latency_seconds"], "warnings": sample.get("warnings"),
                **{m: row[m] for m in ev.METRIC_NAMES},
                "status": {m: row["metrics"][m]["status"] for m in ev.METRIC_NAMES},
                "mechanical_check": checks[i],
                "adjudication": ({w: verdicts[w][i] for w in sorted(verdicts)} if verdicts else None),
                "second_judge": ({m: qwen_subset[i][m] for m in ev.METRIC_NAMES} if i in qwen_subset else None),
            })

        report = {
            "title": f"Extended RAGAS evaluation of KIRANA: {len(order)} questions, Claude Opus 5.5 judge, with intervals",
            "generated_local": ev._now_local(),
            "generated_utc": ev._now_utc(),
            "total_cases": len(order),
            "how_to_read_this": [
                "original = the benchmark cases, answers of the fixed code (collected 2026-12-07). extension = "
                "new cases frozen before any answer to them existed, answered by the same code (file hashes "
                "checked) and never used to change the code. all = both.",
                "Every score comes from Claude Opus 5.5 answering the ragas judge prompts, one answer per prompt, "
                "with the procedure of the earlier runs.",
                "bootstrap95 = percentile bootstrap interval of the mean over questions "
                f"({BOOTSTRAP_RESAMPLES} resamples, fixed seed). normal95 = mean plus or minus 1.96 standard errors, "
                "cut to the range 0 to 1. Both describe the uncertainty from the choice of questions only. They do "
                "not include the run-to-run variation of KIRANA's unseeded model (each question was answered once) "
                "or of the judge (each prompt was answered once).",
                "Intervals for a category rest on few questions (see n) and are wide. A category with n below 5 "
                "should be read as individual cases, not as a rate.",
                "The original 20 are in-sample for the fixes (they were developed on some of these questions). The "
                "extension cases are the out-of-sample estimate.",
                "Faithfulness, context precision and context recall cannot be computed for an answer without "
                "retrieved data (a refusal); those cases are listed under not_scored and are not in the mean.",
                "answer_correctness_adjudicated is the direct measure of whether an answer is right: two independent "
                "adjudicators rated every answer against its reference as correct, partial or incorrect. ragas does "
                "not measure this: an answer can be fully supported by the retrieved data (faithfulness 1) and still "
                "answer a different question.",
                "mechanical_check is a literal check without a model; it complements ragas for refusals, where "
                "answer relevancy is low by design.",
            ],
            "freeze": {k: v for k, v in state["extension"].items() if k != "second_judge_subset"},
            "frozen_before_answers": {
                "cases_frozen_utc": state["extension"]["frozen_utc"],
                "first_answer_started_utc": state.get("collect", {}).get("started_utc"),
                "cases_file_unchanged_since_freeze": ev.sha256_file(EXT_CASES) == state["extension"]["cases_sha256"],
                "references_unchanged_since_freeze": ev.sha256_file(ev.REFERENCES_PATH) == state["references"]["sha256"],
            },
            "code_under_test": {
                **state["extension"].get("code_under_test", {}),
                "same_file_hashes_as_the_20_original_answers": (
                    state["extension"].get("code_under_test", {}).get("file_sha256")
                    == rerun_state["rerun"]["code_under_test"]["file_sha256"]),
            },
            "judge": {
                "model": state.get("score_opus", {}).get("judge"),
                "models_that_answered_extension_prompts": {
                    judge: sum(1 for a in answers if a.get("judge") == judge)
                    for judge in sorted({a.get("judge") for a in answers if a.get("judge")})},
                "extension_judge_answers": len(answers),
                "extension_rounds": rounds,
                "extension_helper_agent_tokens": sum(r.get("workflow_total_tokens") or 0 for r in rounds),
                "original_scores_from": "rerun_after_fix/ragas_scores_opus_after.jsonl (scored 2026-12-07)",
            },
            "metrics": {
                "faithfulness": "ragas.metrics.collections.Faithfulness",
                "answer_relevancy": "ragas.metrics.collections.AnswerRelevancy (Response Relevancy), strictness=3",
                "context_precision": "ragas.metrics.collections.ContextPrecisionWithReference",
                "context_recall": "ragas.metrics.collections.ContextRecall",
            },
            "summary": summary,
            "by_category": by_category,
            "by_robustness_tag": by_tag,
            "by_answer_source": by_source,
            "mechanical_check": mechanical,
            "answer_correctness_adjudicated": adjudication,
            "before_after_original": {
                "what": "the 20 original cases before and after the fixes, both judged by Claude Opus 5.5, with a "
                        "bootstrap interval for the paired mean difference",
                **paired},
            "judge_agreement": judge_agreement,
            "answer_source_counts": {
                name: {src: sum(1 for i in ids if samples[i]["answer_source"] == src)
                       for src in sorted({samples[i]["answer_source"] for i in ids})}
                for name, ids in sets.items()},
            "collect": {k: state.get("collect", {}).get(k) for k in
                        ("started_utc", "finished_utc", "weights_file", "weights_sha256", "seconds_this_invocation")},
            "limits": [
                "All questions run on one small seeded test database written by the developers; none is a "
                "question asked by KPU staff, and the references were not checked by staff.",
                "The new questions were written by the same assistant that wrote the fixes and knows the code. "
                "They were not run before they were frozen, and three independent reviewers checked them, but the "
                "author's knowledge of the system is a possible bias.",
                "One answer per question from an unseeded sampler and one judge answer per prompt: the intervals "
                "cover question sampling only.",
                "The second judge of the current answers is the small local model that also powers KIRANA; a strong "
                "judge from another provider was not available (the free Gemini tier allows 20 requests per day).",
            ],
            "references_to_literature": [
                "Miller (2024), Adding Error Bars to Evals: report uncertainty of the mean over questions",
                "Zheng et al. (2023), Judging LLM-as-a-Judge: judge bias and agreement between judges",
                "Bowman and Dahl (2021), What Will it Take to Fix Benchmarking in NLU: held-out, unseen test items",
                "Chen et al. (2024), Benchmarking Large Language Models in Retrieval-Augmented Generation (RGB): "
                "noise robustness, negative rejection, information integration, counterfactual robustness",
            ],
            "file_sha256": {str(p.relative_to(RUN_DIR)).replace("\\", "/"): ev.sha256_file(p) for p in
                            (EXT_CASES, ev.REFERENCES_PATH, ev.SAMPLES_PATH, cj.SCORES_PATH, cj.CALLS_PATH,
                             cj.ANSWERS_PATH, ev.SCORES_PATH, ADJ_VERDICTS, ADJ_DIR / "rubric.txt",
                             ORIG_SAMPLES_AFTER, ORIG_SCORES_OPUS_AFTER,
                             ORIG_SCORES_OPUS_BEFORE, Path(__file__).resolve()) if p.exists()},
            "versions": {"at_score": state.get("score_opus", {}).get("package_versions"),
                         "at_report": ev.package_versions()},
            "per_case": per_case,
        }
        (EXT / "extended_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        _write_tables(report)
        ev.log(f"report-extended written: {EXT / 'extended_report.json'}")
        fmt = lambda v: "n/a" if v is None else f"{v:.3f}"
        for name in sets:
            for metric in ev.METRIC_NAMES:
                s = summary[name][metric]
                ci = s["bootstrap95"]
                ev.log(f"  {name} {metric}: {fmt(s['mean'])} [{fmt(ci[0]) if ci else 'n/a'}, "
                       f"{fmt(ci[1]) if ci else 'n/a'}] n={s['n']}")
            m = mechanical[name]
            ev.log(f"  {name} mechanical check: {m['passed']}/{m['cases']} failed={m['failed_cases']}")


def _r3(value: Optional[float]) -> Any:
    return "n/a" if value is None else round(float(value), 3)


def _verdict_word(adjudication: Optional[Dict[str, Dict[str, str]]]) -> str:
    if not adjudication:
        return ""
    words = sorted({v["verdict"] for v in adjudication.values()})
    return words[0] if len(words) == 1 else " / ".join(adjudication[w]["verdict"] for w in sorted(adjudication))


def _write_tables(report: Dict[str, Any]) -> None:
    RESULTS.mkdir(exist_ok=True)
    labels = {"faithfulness": "Faithfulness", "answer_relevancy": "Answer relevancy",
              "context_precision": "Context precision", "context_recall": "Context recall"}
    source_words = {"resolver_direct": "fixed query", "model": "language model",
                    "resolver_rescue_after_model": "fixed query after the model failed",
                    "fallback_apology": "apology", "greeting_guard": "guard", "error": "error"}

    with (RESULTS / "per_question.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["case_id", "set", "category", "asked_as", "robustness_tag", "question", "answered_by",
                         "faithfulness", "answer_relevancy", "context_precision", "context_recall",
                         "adjudicated_correctness", "mechanical_check", "expected_facts_missing",
                         "forbidden_claims_found",
                         "refusal_or_no_data_cue_found", "answer"])
        for c in report["per_case"]:
            m = c["mechanical_check"]
            writer.writerow([c["case_id"], c["set"], c["category"].replace("_", " "), c["user_role"],
                             c["robustness_tag"] or "", c["question"],
                             source_words.get(c["answer_source"], c["answer_source"]),
                             *[_r3(c[k]) for k in ev.METRIC_NAMES],
                             _verdict_word(c.get("adjudication")),
                             "pass" if m["passed"] else "fail", "; ".join(m["expected_facts_missing"]),
                             "; ".join(m["forbidden_claims_found"]),
                             "" if m["cue_found"] is None else ("yes" if m["cue_found"] else "no"),
                             c["answer"]])

    with (RESULTS / "summary_with_intervals.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["scope", "group", "metric", "questions", "scored", "mean", "bootstrap95_low",
                         "bootstrap95_high", "normal95_low", "normal95_high", "sd", "min", "max"])

        def rows_for(scope: str, group: str, block: Dict[str, Any]) -> None:
            for metric in ev.METRIC_NAMES:
                s = block[metric]
                b, n = s["bootstrap95"] or [None, None], s["normal95"] or [None, None]
                writer.writerow([scope, group, labels[metric], block["cases"], s["n"], _r3(s["mean"]), _r3(b[0]),
                                 _r3(b[1]), _r3(n[0]), _r3(n[1]), _r3(s["sd"]), _r3(s["min"]), _r3(s["max"])])

        for name, block in report["summary"].items():
            rows_for(name, "all categories", block)
        for cat, blocks in report["by_category"].items():
            for name, block in blocks.items():
                rows_for(name, cat.replace("_", " "), block)
        for tag, block in report["by_robustness_tag"].items():
            rows_for("extension", "robustness: " + tag.replace("_", " "), block)
        for src, block in report["by_answer_source"].items():
            rows_for("all", "answered by: " + source_words.get(src, src), block)

    with (RESULTS / "mechanical_check.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["scope", "group", "questions", "passed", "rate", "wilson95_low", "wilson95_high", "failed_cases"])
        mech = report["mechanical_check"]

        def mrow(scope: str, group: str, m: Dict[str, Any]) -> None:
            w = m["wilson95"] or [None, None]
            writer.writerow([scope, group, m["cases"], m["passed"], _r3(m["rate"]), _r3(w[0]), _r3(w[1]),
                             ", ".join(m["failed_cases"])])

        for name in ("all", "original", "extension"):
            mrow(name, "all categories", mech[name])
        for cat, m in mech["by_category"].items():
            mrow("all", cat.replace("_", " "), m)
        for cat, m in mech["extension_by_category"].items():
            mrow("extension", cat.replace("_", " "), m)
        for tag, m in mech["by_robustness_tag"].items():
            mrow("extension", "robustness: " + tag.replace("_", " "), m)

    adj = report.get("answer_correctness_adjudicated")
    if adj:
        with (RESULTS / "answer_correctness.csv").open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["scope", "group", "questions", "correct_by_both", "rate", "wilson95_low",
                             "wilson95_high", "correct_or_partial_by_both", "not_correct"])

            def arow(scope: str, group: str, block: Dict[str, Any]) -> None:
                c = block["correct_by_all"]
                w = c["wilson95"] or [None, None]
                writer.writerow([scope, group, block["cases"], c["count"], _r3(c["rate"]), _r3(w[0]), _r3(w[1]),
                                 block["correct_or_partial_by_all"]["count"], ", ".join(block["not_correct_by_all"])])

            for name in ("all", "original", "extension"):
                arow(name, "all categories", adj[name])
            for cat, blocks in adj["by_category"].items():
                for name in ("all", "original", "extension"):
                    arow(name, cat.replace("_", " "), blocks[name])
            for tag, block in adj["by_robustness_tag"].items():
                arow("extension", "robustness: " + tag.replace("_", " "), block)
            for src, block in adj["by_answer_source"].items():
                arow("all", "answered by: " + source_words.get(src, src), block)

    with (RESULTS / "judge_agreement.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["answers", "judge_a", "judge_b", "metric", "cases_scored_by_both", "mean_a", "mean_b",
                         "mean_absolute_difference", "spearman_rho", "pearson_r", "within_0_1", "same_side_of_0_5"])
        blocks = []
        ja = report["judge_agreement"]
        if ja.get("current_answers_subset"):
            blocks.append(("current answers, subset", ja["current_answers_subset"]))
        for key in ("opus_vs_fable", "opus_vs_qwen", "fable_vs_qwen"):
            blocks.append(("first-run answers, 20 cases", ja["first_run_answers_three_judges"][key]))
        for label, block in blocks:
            for metric in ev.METRIC_NAMES:
                e = block["metrics"][metric]
                writer.writerow([label, block["judge_a"], block["judge_b"], labels[metric], e["cases_scored_by_both"],
                                 _r3(e["mean_a"]), _r3(e["mean_b"]), _r3(e["mean_absolute_difference"]),
                                 _r3(e["spearman_rho"]), _r3(e["pearson_r"]), e["within_0_1"], e["same_side_of_0_5"]])
            v = block["context_precision_verdicts"]
            writer.writerow([label, block["judge_a"], block["judge_b"], "Context precision verdicts (per context)",
                             v["retrieved_contexts_compared"], v["useful_according_to_a"], v["useful_according_to_b"],
                             "", "kappa " + str(_r3(v["cohen_kappa"])), "", v["same_verdict"], ""])

    with (RESULTS / "before_after_original.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["metric", "questions", "before_mean", "after_mean", "mean_difference",
                         "difference_bootstrap95_low", "difference_bootstrap95_high", "interval_excludes_zero"])
        for metric in ev.METRIC_NAMES:
            p = report["before_after_original"][metric]
            d = p["difference"]
            ci = d["bootstrap95"] or [None, None]
            writer.writerow([labels[metric], d["n"], _r3(p["before"]["mean"]), _r3(p["after"]["mean"]),
                             _r3(d["mean_difference"]), _r3(ci[0]), _r3(ci[1]),
                             "yes" if d.get("interval_excludes_zero") else "no"])


# ------------------------------------------------------------------------------------

def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("freeze").set_defaults(func=cmd_freeze)
    sub.add_parser("collect").set_defaults(func=cmd_collect)
    sub.add_parser("prepare").set_defaults(func=cj.cmd_prepare)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("path")
    ingest.add_argument("--judge", required=True, help="model id that answered, as reported by the session")
    ingest.set_defaults(func=cj.cmd_ingest)
    sub.add_parser("score").set_defaults(func=cj.cmd_score)
    sub.add_parser("score-second").set_defaults(func=cmd_score_second)
    adjudication = sub.add_parser("adjudication-ingest")
    adjudication.add_argument("path")
    adjudication.add_argument("--judge", required=True, help="model id that answered, as reported by the session")
    adjudication.set_defaults(func=cmd_adjudication_ingest)
    sub.add_parser("report").set_defaults(func=cmd_report)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
