#!/usr/bin/env python
"""Re-score the already collected KIRANA answers with Claude as the judge, without an API key.

The judge answers are produced by Claude helper agents inside a Claude Code session (each
helper sees only the judge prompts of its batch) and are stored on disk. This script never
calls a model itself. It does three things:

    python evaluate_ragas_claude.py prepare  # run ragas until a judge answer is missing; write the missing
                                             # prompts to claude_judge/pending/<key>.txt and batch files
    python evaluate_ragas_claude.py ingest <workflow-output.json>   # store the helpers' answers
    python evaluate_ragas_claude.py score    # all answers present: ragas computes the scores
    python evaluate_ragas_claude.py report   # -> ragas_report_claude.json (with local vs Claude)

Everything else is the local run unchanged: samples.jsonl, references.jsonl, the four ragas
metric classes and prompts, strictness 3, the local embedding model, the scoring loop and the
retry rule of evaluate_ragas.py. Because every prompt and every answer is stored
(claude_judge/answers.jsonl), `score` can be repeated by anyone and gives the same numbers;
only producing new judge answers needs Claude.

A judge prompt is identified by the hash of its exact text (plus the attempt number), so an
identical prompt gets one answer. ragas asks the answer-relevancy prompt three times per
case with identical text; here those three calls use the same stored answer.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import hashlib
import json
import os
from typing import Any, Dict, List

import evaluate_ragas as ev
import evaluate_ragas_cloud as cloud  # only for the shared report code

CLAUDE_DIR = ev.RUN_DIR / "claude_judge"
PENDING_DIR = CLAUDE_DIR / "pending"
BATCH_DIR = CLAUDE_DIR / "batches"
ANSWERS_PATH = CLAUDE_DIR / "answers.jsonl"
SCORES_PATH = ev.RUN_DIR / "ragas_scores_claude.jsonl"
CALLS_PATH = ev.RUN_DIR / "judge_calls_claude.jsonl"
REPORT_PATH = ev.RUN_DIR / "ragas_report_claude.json"
STATE_KEY = "score_claude"
# One helper agent costs about 60,000 tokens of fixed overhead (measured in a pilot on toy prompts),
# so prompts of the same kind are answered in batches: one file per batch, one helper per file.
BATCH_SIZE = 18
# Files are kept below about 60 KB so that a helper can read each one in a single read.
BATCH_SIZES = {"ContextPrecisionOutput": 11, "ContextRecallOutput": 9, "NLIStatementOutput": 9}
NL = chr(10)


class PendingAnswer(BaseException):
    """A judge answer is not on disk yet. Not an Exception, so nothing is scored or stored for it."""


def prompt_key(model_name: str, prompt: str, attempt: int) -> str:
    digest = hashlib.sha256((model_name + "\n" + prompt).encode("utf-8")).hexdigest()[:20]
    return f"{digest}-a{attempt}"


def load_answers() -> Dict[str, Dict[str, Any]]:
    return {row["key"]: row for row in ev.read_jsonl(ANSWERS_PATH)}


def build_replay_judge(answers: Dict[str, Dict[str, Any]], record_calls: bool, discovery: bool = False):
    import pydantic
    from ragas.llms.base import InstructorBaseRagasLLM

    class ReplayJudge(InstructorBaseRagasLLM):
        def __init__(self) -> None:
            self.has_placeholder = False
            self.context: Dict[str, Any] = {"case_id": None, "metric": None, "attempt": 0}
            self.calls_in_attempt = 0
            self.outputs_in_attempt: List[Dict[str, Any]] = []
            self.pending: Dict[str, Dict[str, Any]] = {}

        def set_context(self, case_id: str, metric: str, attempt: int) -> None:
            self.context = {"case_id": case_id, "metric": metric, "attempt": attempt}
            self.calls_in_attempt = 0
            self.outputs_in_attempt = []

        def generate(self, prompt: str, response_model):
            self.calls_in_attempt += 1
            key = prompt_key(response_model.__name__, prompt, self.context["attempt"])
            if key not in answers:
                self.pending[key] = {"key": key, "response_model": response_model.__name__, "prompt": prompt,
                                     "first_needed_by": dict(self.context)}
                if discovery and response_model.__name__ == "ContextPrecisionOutput":
                    # Discovery only (nothing is scored): a dummy verdict lets ragas go on to the next
                    # retrieved context, so all context-precision prompts of a case are found in one round.
                    self.has_placeholder = True
                    return response_model(reason="", verdict=0)
                raise PendingAnswer(key)
            stored = answers[key]
            text = json.dumps(stored["answer"], ensure_ascii=False)
            error = None
            try:
                try:
                    parsed = response_model.model_validate_json(text)
                except pydantic.ValidationError as exc:
                    raise ev.JudgeParseError(
                        f"judge output does not match {response_model.__name__}: {exc}") from exc
                self.outputs_in_attempt.append({"response_model": response_model.__name__,
                                                "output": parsed.model_dump()})
                return parsed
            except BaseException as exc:
                error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                if record_calls:
                    ev.append_jsonl(CALLS_PATH, {**self.context, "call_in_attempt": self.calls_in_attempt,
                                                 "response_model": response_model.__name__, "key": key,
                                                 "answered_in_round": stored.get("round"),
                                                 "answered_utc": stored.get("ingested_utc"),
                                                 "error": error, "output": text, "prompt": prompt})

        async def agenerate(self, prompt: str, response_model):
            return self.generate(prompt, response_model)

    return ReplayJudge()


def _inputs():
    state = ev.load_state()
    references = ev.check_references(state)
    cases = ev.load_cases()
    samples = {row["case_id"]: row for row in ev.read_jsonl(ev.SAMPLES_PATH)}
    if ev.sha256_file(ev.SAMPLES_PATH) != state.get("score", {}).get("samples_sha256"):
        ev.die("samples.jsonl is not the file the local judge scored")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(ev.RUN_DIR)
    return state, references, cases, samples


def cmd_prepare(_args: argparse.Namespace) -> None:
    """Find every judge prompt that still has no stored answer and write it out for the helpers."""
    _state, references, cases, samples = _inputs()
    answers = load_answers()
    judge = build_replay_judge(answers, record_calls=False, discovery=True)
    metrics = ev.build_metrics(judge, ev.build_embeddings())

    async def discover() -> None:
        for case in cases:
            sample = samples[case["id"]]
            for name in ev.METRIC_NAMES:
                try:
                    await ev.run_metric(judge, metrics[name], name, case["id"],
                                        ev.metric_kwargs(name, sample, references[case["id"]]))
                except PendingAnswer:
                    pass

    asyncio.run(discover())
    for folder in (PENDING_DIR, BATCH_DIR):
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("*"):
            old.unlink()
    round_no = 1 + max((a.get("round") or 0 for a in answers.values()), default=0)
    pending = sorted(judge.pending.values(), key=lambda p: (p["response_model"], p["key"]))
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    mapping: Dict[str, Dict[str, Any]] = {}
    for number, item in enumerate(pending, start=1):
        item["id"] = f"r{round_no}p{number:03d}"  # short id the helpers use instead of the long hash
        (PENDING_DIR / f"{item['id']}.txt").write_text(item["prompt"], encoding="utf-8", newline=NL)
        by_model.setdefault(item["response_model"], []).append(item)
    batches = []
    for model_name, items in by_model.items():
        batch_size = BATCH_SIZES.get(model_name, BATCH_SIZE)
        n_batches = max(1, -(-len(items) // batch_size))
        size = -(-len(items) // n_batches)
        for index in range(n_batches):
            chunk = items[index * size:(index + 1) * size]
            name = f"r{round_no}_{model_name}_{index + 1:02d}.txt"
            text = NL.join(f"===== PROMPT {c['id']} BEGIN ====={NL}{c['prompt']}{NL}===== PROMPT {c['id']} END ====={NL}"
                           for c in chunk)
            (BATCH_DIR / name).write_text(text, encoding="utf-8", newline=NL)
            for c in chunk:
                mapping[c["id"]] = {"key": c["key"], "response_model": model_name, "batch": name}
            batches.append({"batch_file": name, "response_model": model_name, "prompts": len(chunk),
                            "first_id": chunk[0]["id"], "last_id": chunk[-1]["id"], "chars": len(text)})
    summary = {"round": round_no, "answers_on_disk": len(answers), "pending_prompts": len(pending),
               "pending_by_response_model": {k: len(v) for k, v in by_model.items()},
               "batch_dir": str(BATCH_DIR), "batches": batches, "map": mapping}
    (CLAUDE_DIR / "pending_index.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    ev.log(f"claude-judge prepare: round {round_no}, {len(answers)} answers on disk, {len(pending)} prompts pending "
           f"{summary['pending_by_response_model']} in {len(batches)} batch files")
    print(json.dumps({k: v for k, v in summary.items() if k != "map"}, indent=2))


def cmd_ingest(args: argparse.Namespace) -> None:
    """Store the helpers' answers. Input: the workflow output JSON ({"result": {"answers": [{"id", "answer"}]}})."""
    import pydantic
    from ragas.metrics.collections.answer_relevancy.util import AnswerRelevanceOutput
    from ragas.metrics.collections.context_precision.util import ContextPrecisionOutput
    from ragas.metrics.collections.context_recall.util import ContextRecallOutput
    from ragas.metrics.collections.faithfulness.util import NLIStatementOutput, StatementGeneratorOutput
    models = {m.__name__: m for m in (AnswerRelevanceOutput, ContextPrecisionOutput, ContextRecallOutput,
                                      NLIStatementOutput, StatementGeneratorOutput)}
    data = json.loads(open(args.path, encoding="utf-8").read())
    result = data.get("result", data)
    index = json.loads((CLAUDE_DIR / "pending_index.json").read_text(encoding="utf-8"))
    mapping = index["map"]
    existing = load_answers()
    stored, problems, seen = 0, [], set()
    for item in result.get("answers", []):
        ident, answer = item.get("id"), item.get("answer")
        if ident not in mapping:
            problems.append(f"{ident}: not a pending prompt id")
            continue
        if ident in seen:
            problems.append(f"{ident}: answered twice, second answer ignored")
            continue
        seen.add(ident)
        key, model_name = mapping[ident]["key"], mapping[ident]["response_model"]
        if item.get("batch") and item["batch"] != mapping[ident]["batch"]:
            problems.append(f"{ident}: came from batch {item['batch']}, expected {mapping[ident]['batch']}; ignored")
            continue
        if key in existing:
            problems.append(f"{ident}: already answered, ignored")
            continue
        try:
            models[model_name].model_validate(answer)
            schema_valid = True
        except pydantic.ValidationError:
            schema_valid = False  # kept as is: scoring will treat it as a parse error (retry rule)
        ev.append_jsonl(ANSWERS_PATH, {"key": key, "id": ident, "response_model": model_name, "answer": answer,
                                       "schema_valid": schema_valid, "round": index["round"],
                                       "batch": mapping[ident]["batch"], "judge": args.judge,
                                       "source_file": os.path.basename(args.path), "ingested_utc": ev._now_utc()})
        existing[key] = {}
        stored += 1
    missing = sorted(i for i, m in mapping.items() if m["key"] not in existing)
    state = ev.load_state()
    entry = state.setdefault(STATE_KEY, {"rounds": []})
    entry["rounds"].append({"round": index["round"], "stored": stored, "still_missing": len(missing),
                            "judge": args.judge, "workflow_total_tokens": data.get("totalTokens"),
                            "workflow_agents": data.get("agentCount"), "ingested_utc": ev._now_utc()})
    ev.save_state(state)
    ev.log(f"claude-judge ingest: stored {stored} answers of round {index['round']}; still missing {len(missing)}; "
           f"problems {len(problems)}")
    print(json.dumps({"stored": stored, "still_missing": missing, "problems": problems}, indent=2))


def cmd_score(_args: argparse.Namespace) -> None:
    state, references, cases, samples = _inputs()
    answers = load_answers()
    done = {row["case_id"] for row in ev.read_jsonl(SCORES_PATH)}
    todo = [c for c in cases if c["id"] not in done]
    if not todo:
        ev.log("score-claude: every case is already stored")
        return
    judge = build_replay_judge(answers, record_calls=True)
    metrics = ev.build_metrics(judge, ev.build_embeddings())
    with ev.segment("score-claude"):
        state = ev.load_state()
        entry = state.setdefault(STATE_KEY, {"rounds": []})
        judges = sorted({a.get("judge") for a in answers.values() if a.get("judge")})
        entry.update({
            "started_utc": entry.get("started_utc") or ev._now_utc(),
            "samples_sha256": ev.sha256_file(ev.SAMPLES_PATH),
            "references_sha256": state["references"]["sha256"],
            "judge": {
                "provider": "Anthropic Claude, inside a Claude Code session (helper agents), no API key",
                "requested_model": ", ".join(judges) or None,
                "runtime": ("each helper agent received only the ragas judge prompts of its batch (about "
                            f"{BATCH_SIZE} prompts of one kind) and returned JSON through a schema-validated "
                            "structured output; answers are stored in claude_judge/answers.jsonl and replayed "
                            "into ragas by this script"),
                "temperature": "not controllable in this setup (default sampling)",
                "output_constraint": "JSON schema of the ragas output model, validated again locally",
                "identical_prompts": "one stored answer per identical prompt text (answer relevancy asks 3 times)",
                "max_retries_on_parse_or_timeout": ev.MAX_RETRIES,
            },
            "embedding_model": ev.EMBED_MODEL,
            "answer_relevancy_strictness": ev.ANSWER_RELEVANCY_STRICTNESS,
            "package_versions": ev.package_versions(),
            "answers_sha256": ev.sha256_file(ANSWERS_PATH),
            "invocations": entry.get("invocations", 0) + 1,
        })
        ev.save_state(state)
        ev.SCORES_PATH = SCORES_PATH  # the unchanged local scoring loop appends to the Claude file
        try:
            asyncio.run(ev._score(todo, len(cases), samples, references, judge, metrics))
        except PendingAnswer as exc:
            ev.die(f"a judge answer is missing ({exc}); run `prepare`, get it answered, `ingest`, then `score` again")
        state = ev.load_state()
        state[STATE_KEY]["finished_utc"] = ev._now_utc()
        ev.save_state(state)


def cmd_report(args: argparse.Namespace) -> None:
    cloud.SCORES_CLOUD_PATH = SCORES_PATH
    cloud.JUDGE_CALLS_CLOUD_PATH = CALLS_PATH
    cloud.REPORT_CLOUD_PATH = REPORT_PATH
    cloud.STATE_KEY = STATE_KEY
    cloud.SCORE_STEP = "score-claude"
    cloud.REPORT_STEP = "report-claude"
    cloud.REPORT_TITLE = "RAGAS re-scoring of the same KIRANA answers with Claude as the judge"
    cloud.EXTRA_HASHED_FILES = ("evaluate_ragas_claude.py", "claude_judge/answers.jsonl")
    cloud.cmd_report(args)
    # Fields that only make sense for an API judge are replaced by what applies here.
    state = ev.load_state()
    entry = state.get(STATE_KEY, {})
    report = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    rounds = entry.get("rounds", [])
    answers = list(load_answers().values())
    report.pop("api_key", None)
    report["judge_models_that_answered"] = {
        judge: sum(1 for a in answers if a.get("judge") == judge)
        for judge in sorted({a.get("judge") for a in answers if a.get("judge")})}
    report["judge_answers"] = {
        "stored_answers": len(answers),
        "by_prompt_kind": {m: sum(1 for a in answers if a["response_model"] == m)
                           for m in sorted({a["response_model"] for a in answers})},
        "schema_valid": sum(1 for a in answers if a.get("schema_valid")),
        "rounds": rounds,
        "note": ("ragas made 145 judge calls; identical prompt texts share one stored answer, so 100 answers "
                 "were needed"),
    }
    helper_tokens = sum(r.get("workflow_total_tokens") or 0 for r in rounds)
    report["judge_token_usage"] = {
        "helper_agent_tokens_by_round": {str(r["round"]): r.get("workflow_total_tokens") for r in rounds},
        "helper_agent_tokens_total": helper_tokens,
        "pilot_on_toy_prompts_tokens": entry.get("pilot_tokens"),
        "source": ("token totals reported by the Claude Code workflow runner for the helper agents: all input and "
                   "output tokens over all turns, including each helper's fixed overhead"),
        "cost_estimate": "no API charge; counted against the Claude plan allowance of the account",
    }
    report["judge_session"] = entry.get("session")
    REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    ev.log(f"report-claude: judge fields written ({len(answers)} stored answers, {helper_tokens} helper tokens)")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare").set_defaults(func=cmd_prepare)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("path")
    ingest.add_argument("--judge", required=True, help="model id that answered, as reported by the session")
    ingest.set_defaults(func=cmd_ingest)
    sub.add_parser("score").set_defaults(func=cmd_score)
    sub.add_parser("report").set_defaults(func=cmd_report)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
