#!/usr/bin/env python
"""Re-score the already collected KIRANA answers with a stronger CLOUD judge.

Nothing is collected again: samples.jsonl and references.jsonl of the local run are
reused unchanged, the same four ragas metrics, the same local embedding model and the
same scoring loop (evaluate_ragas.run_metric / evaluate_ragas._score) are used. The only
thing that changes is which model answers the judge prompts.

    python evaluate_ragas_cloud.py score     # -> ragas_scores_cloud.jsonl, judge_calls_cloud.jsonl
    python evaluate_ragas_cloud.py report    # -> ragas_report_cloud.json (with local vs cloud)

API key: read from the environment only, first match of OPENAI_API_KEY, ANTHROPIC_API_KEY,
GOOGLE_API_KEY, GEMINI_API_KEY (process environment, then the Windows user or machine
environment). The key is passed to the provider SDK in memory. It is never printed,
logged or written to any file.

What is sent to the provider: for each judge call, the ragas prompt text, which contains
the benchmark question, KIRANA's answer, the retrieved contexts and/or the mechanical
reference. Embeddings stay local. The local-judge files are never modified.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import json
import os
import platform
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import evaluate_ragas as ev  # reused unchanged; also fixes the environment (no telemetry)

SCORES_CLOUD_PATH = ev.RUN_DIR / "ragas_scores_cloud.jsonl"
JUDGE_CALLS_CLOUD_PATH = ev.RUN_DIR / "judge_calls_cloud.jsonl"
REPORT_CLOUD_PATH = ev.RUN_DIR / "ragas_report_cloud.json"
STATE_KEY = "score_cloud"
SCORE_STEP = "score-cloud"      # segment name of the scoring step (overridden by other judge variants)
REPORT_STEP = "report-cloud"
EXTRA_HASHED_FILES: Tuple[str, ...] = ()
REPORT_TITLE = "RAGAS re-scoring of the same KIRANA answers with a cloud judge"

# Order fixed by the task: the first variable that is set decides the provider.
KEY_VARIABLES = [("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY"),
                 ("google", "GOOGLE_API_KEY"), ("google", "GEMINI_API_KEY")]

# Official endpoints, set explicitly so that no *_BASE_URL variable of the shell can redirect the key.
BASE_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}
# Judge model per provider, fixed before any cloud score exists. First id the key can use wins.
# Google: models that Google's pricing page lists as free of charge (checked 2026-12-05); the
# stable Flash model first.
DEFAULT_MODELS = {"openai": ["gpt-4.1", "gpt-4o"], "anthropic": ["claude-opus-5-5"],
                  "google": ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.6-flash"]}
GOOGLE_SEED = 0
GOOGLE_MIN_SECONDS_BETWEEN_CALLS = 5.0   # stay under free-tier per-minute limits instead of hitting them
# The free tier sometimes queues a request until the deadline. Normal answers arrive in 7 to 30 s,
# so a request without an answer after this long counts as a timeout (retryable, at most 2 per metric).
GOOGLE_TIMEOUT_S = 180.0

CLOUD_MAX_TOKENS = 16000          # per judge answer (non-streaming)
CLOUD_TIMEOUT_S = 600.0           # per request; a timeout counts as a retryable judge error
CLOUD_TEMPERATURE = 0             # sent where the model accepts it (see judge description)
OPENAI_SEED = 0
ANTHROPIC_EFFORT = "medium"       # the model's own default, set explicitly
# A 429 / 5xx / connection error means the provider did not process the request at all.
# Such a request is sent again after a wait, at most this many times per judge call. These
# waits are logged per call and are separate from the "2 retries on parse or timeout" rule.
TRANSPORT_MAX_TRIES = 10          # 5, 10, 20, 40, 80, then 120 s waits: about 10 minutes of patience per call
TRANSPORT_MAX_WAIT_S = 120.0

# List prices in USD per million tokens (input, output) used only for the cost estimate.
PRICES = {
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "as_of": "2026-11-03 (Anthropic list price)"},
    "gemini-3.8-flash": {"input": 0.0, "output": 0.0,
                         "as_of": "2026-12-05: listed as free of charge on the Gemini API free tier"},
    "gemini-4-hydrogen": {"input": 0.0, "output": 0.0,
                          "as_of": "2026-12-05: listed as free of charge on the Gemini API free tier"},
    "gemini-3.6-flash": {"input": 0.0, "output": 0.0,
                         "as_of": "2026-12-05: listed as free of charge on the Gemini API free tier"},
}


def force_ipv4() -> None:
    """Resolve host names to IPv4 only.

    The IPv6 route of this laptop's network is unreliable (TLS resets to huggingface.co, stalled
    requests to generativelanguage.googleapis.com, which resolves to IPv6 first). This changes
    only which address the HTTPS connection uses, nothing that is sent or received.
    """
    import socket
    if getattr(socket.getaddrinfo, "_ipv4_only", False):
        return
    real = socket.getaddrinfo

    def ipv4_only(host, port, family=0, type=0, proto=0, flags=0):
        return real(host, port, socket.AF_INET, type, proto, flags)

    ipv4_only._ipv4_only = True
    socket.getaddrinfo = ipv4_only


class JudgeRefusal(ev.JudgeError):
    """The provider declined to answer (not retried; the metric is stored as failed)."""


class ProviderUnavailable(BaseException):
    """The provider keeps refusing service (rate or daily limit, 5xx, network, rejected key).

    Not a judge answer, so nothing is scored: deliberately NOT an Exception subclass, so the
    scoring loop stops without storing the unfinished case and a later run resumes with it.
    """


class _Transport(Exception):
    def __init__(self, status: Optional[int], retry_after: Optional[float], message: str) -> None:
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def _read_windows_env(name: str) -> Optional[str]:
    """Persistent user / machine environment variable (so a newly set key needs no app restart)."""
    try:
        import winreg
    except ImportError:
        return None
    locations = ((winreg.HKEY_CURRENT_USER, "Environment"),
                 (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"))
    for root, sub in locations:
        try:
            with winreg.OpenKey(root, sub) as key:
                value, _ = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def find_key() -> Optional[Tuple[str, str, str, str]]:
    """(provider, variable name, where it was found, key). The key itself is never logged."""
    for provider, variable in KEY_VARIABLES:
        value = (os.environ.get(variable) or "").strip()
        source = "process environment"
        if not value:
            value = _read_windows_env(variable) or ""
            source = "Windows user or machine environment"
        if value:
            return provider, variable, source, value
    return None


def _retry_after(headers: Any) -> Optional[float]:
    try:
        return float(headers.get("retry-after"))
    except (TypeError, ValueError, AttributeError):
        return None


# ------------------------------------------------------------------------------------
# Provider adapters: one request in, raw text + usage out. No SDK-side retries.
# ------------------------------------------------------------------------------------

def make_client(provider: str, api_key: str, base_url: Optional[str] = None):
    if provider == "openai":
        from openai import OpenAI
        return OpenAI(api_key=api_key, base_url=base_url or BASE_URLS["openai"],
                      max_retries=0, timeout=CLOUD_TIMEOUT_S)
    if provider == "anthropic":
        import anthropic
        return anthropic.Anthropic(api_key=api_key, base_url=base_url or BASE_URLS["anthropic"],
                                   max_retries=0, timeout=CLOUD_TIMEOUT_S)
    if provider == "google":
        from google import genai
        from google.genai import types
        options: Dict[str, Any] = {"timeout": int(GOOGLE_TIMEOUT_S * 1000),
                                   "retry_options": types.HttpRetryOptions(attempts=1)}
        if base_url:
            options["base_url"] = base_url
        return genai.Client(api_key=api_key, http_options=types.HttpOptions(**options))
    raise SystemExit(f"provider {provider!r} has no adapter in this script yet")


def pick_model(client, provider: str, requested: Optional[str]) -> str:
    """First model id of the fixed preference list that this key can use (no token is spent)."""
    candidates = [requested] if requested else DEFAULT_MODELS[provider]
    problems = []
    for model in candidates:
        try:
            if provider == "google":
                client.models.get(model=model)
            else:
                client.models.retrieve(model)
            return model
        except Exception as exc:  # 404 unknown model, 401 bad key, network
            problems.append(f"{model}: {type(exc).__name__}: {str(exc)[:200]}")
    ev.die("no usable judge model with this key: " + " | ".join(problems))
    raise AssertionError  # unreachable


def call_openai(client, model: str, prompt: str, response_model) -> Dict[str, Any]:
    import openai
    try:
        resp = client.chat.completions.parse(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            response_format=response_model,          # strict JSON schema of the ragas output model
            temperature=CLOUD_TEMPERATURE,
            seed=OPENAI_SEED,
            max_completion_tokens=CLOUD_MAX_TOKENS,
        )
    except openai.LengthFinishReasonError as exc:
        raise ev.JudgeParseError(f"judge output truncated at max_completion_tokens={CLOUD_MAX_TOKENS}") from exc
    except openai.ContentFilterFinishReasonError as exc:
        raise JudgeRefusal("provider content filter stopped the judge answer") from exc
    except openai.APITimeoutError as exc:
        raise ev.JudgeTimeoutError(f"no answer within {CLOUD_TIMEOUT_S:.0f} s") from exc
    except openai.RateLimitError as exc:
        raise _Transport(429, _retry_after(exc.response.headers), str(exc)[:300]) from exc
    except openai.APIConnectionError as exc:
        raise _Transport(None, None, f"connection error: {str(exc)[:300]}") from exc
    except openai.APIStatusError as exc:
        if exc.status_code >= 500:
            raise _Transport(exc.status_code, _retry_after(exc.response.headers), str(exc)[:300]) from exc
        raise
    choice = resp.choices[0]
    usage = resp.usage
    return {
        "text": choice.message.content or "",
        "model": resp.model,
        "stop_reason": choice.finish_reason,
        "truncated": choice.finish_reason == "length",
        "refusal": getattr(choice.message, "refusal", None),
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "usage": usage.model_dump() if usage is not None else None,
    }


def call_anthropic(client, model: str, prompt: str, response_model) -> Dict[str, Any]:
    import anthropic
    try:
        # messages.create (not .parse): the raw text comes back even when it is cut off or invalid,
        # so it is logged and classified here exactly like a local judge answer.
        resp = client.messages.create(
            model=model,
            max_tokens=CLOUD_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
            output_config={
                "effort": ANTHROPIC_EFFORT,
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(response_model)},
            },
        )
    except anthropic.APITimeoutError as exc:
        raise ev.JudgeTimeoutError(f"no answer within {CLOUD_TIMEOUT_S:.0f} s") from exc
    except anthropic.RateLimitError as exc:
        raise _Transport(429, _retry_after(exc.response.headers), str(exc)[:300]) from exc
    except anthropic.APIConnectionError as exc:
        raise _Transport(None, None, f"connection error: {str(exc)[:300]}") from exc
    except anthropic.APIStatusError as exc:
        if exc.status_code >= 500:
            raise _Transport(exc.status_code, _retry_after(exc.response.headers), str(exc)[:300]) from exc
        raise
    text = next((block.text for block in resp.content if block.type == "text"), "")
    usage = resp.usage
    refusal = None
    if resp.stop_reason == "refusal":
        details = getattr(resp, "stop_details", None)
        refusal = f"refusal ({getattr(details, 'category', None)})"
    return {
        "text": text,
        "model": resp.model,
        "stop_reason": resp.stop_reason,
        "truncated": resp.stop_reason == "max_tokens",
        "refusal": refusal,
        "prompt_tokens": getattr(usage, "input_tokens", None),
        "completion_tokens": getattr(usage, "output_tokens", None),
        "usage": usage.model_dump() if usage is not None else None,
    }


def _inline_refs(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Same JSON schema with every $ref replaced by its definition (no meaning changes)."""
    defs = schema.get("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                target = defs[node["$ref"].rsplit("/", 1)[-1]]
                return walk({**target, **{k: v for k, v in node.items() if k != "$ref"}})
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


_GOOGLE_LAST_CALL = [0.0]


def call_google(client, model: str, prompt: str, response_model) -> Dict[str, Any]:
    import re
    pause = GOOGLE_MIN_SECONDS_BETWEEN_CALLS - (time.monotonic() - _GOOGLE_LAST_CALL[0])
    if pause > 0:
        time.sleep(pause)
    _GOOGLE_LAST_CALL[0] = time.monotonic()
    try:
        interaction = client.interactions.create(
            model=model,
            input=prompt,
            response_format={"type": "text", "mime_type": "application/json",
                             "schema": _inline_refs(response_model.model_json_schema())},
            generation_config={"temperature": CLOUD_TEMPERATURE, "seed": GOOGLE_SEED,
                               "max_output_tokens": CLOUD_MAX_TOKENS},
            timeout=GOOGLE_TIMEOUT_S,
        )
    except Exception as exc:
        # The Interactions API raises its own error classes (not google.genai.errors.APIError), so
        # classify by HTTP status and class name: 429 / 5xx ("high demand") and connection problems
        # mean the request was not processed; they are waited out, never recorded as a judge answer.
        name = type(exc).__name__
        text = str(exc)
        status = getattr(exc, "status_code", None)
        if not isinstance(status, int):
            status = getattr(exc, "code", None)
        if not isinstance(status, int):
            found = re.search(r"Error code:\s*(\d{3})", text)
            status = int(found.group(1)) if found else None
        if "Timeout" in name or status == 504 or "DEADLINE_EXCEEDED" in text:
            # client timeout or the server's own deadline: a timeout in the sense of the retry rule
            raise ev.JudgeTimeoutError(f"no answer within {GOOGLE_TIMEOUT_S:.0f} s ({name}, status {status})") from exc
        if status == 429 or (isinstance(status, int) and status >= 500):
            # "Please retry in 18h11m44s" (daily limit) or "retry in 34.5s" (per-minute limit)
            wait = None
            found = re.search(r"retry in\s+(?:(\d+)h)?(?:(\d+)m)?(?:([0-9.]+)s)?", text)
            if found and any(found.groups()):
                wait = (int(found.group(1) or 0) * 3600 + int(found.group(2) or 0) * 60
                        + float(found.group(3) or 0))
            raise _Transport(status, wait, f"{name}: {text[:260]}") from exc
        if any(word in name for word in ("Connect", "Network", "Protocol", "Transport", "ReadError")):
            raise _Transport(None, None, f"connection error: {name}: {text[:200]}") from exc
        raise
    usage = interaction.usage
    status = interaction.status
    refusal = None
    if status not in ("completed", "incomplete"):
        refusal = f"interaction status {status!r}; errors={str(getattr(interaction, 'errors', None))[:200]}"
    return {
        "text": interaction.output_text or "",
        "model": str(interaction.model),
        "stop_reason": status,
        "truncated": status == "incomplete",
        "refusal": refusal,
        "prompt_tokens": getattr(usage, "total_input_tokens", None),
        # reasoning tokens are generated by the model too, so they count as output here
        "completion_tokens": ((getattr(usage, "total_output_tokens", None) or 0)
                              + (getattr(usage, "total_thought_tokens", None) or 0)) if usage is not None else None,
        "usage": usage.model_dump(exclude_none=True) if usage is not None else None,
    }


CALLERS = {"openai": call_openai, "anthropic": call_anthropic, "google": call_google}


def build_cloud_judge(provider: str, model: str, client, calls_path):
    """ragas-compatible judge backed by a cloud model, with the same bookkeeping as the local judge."""
    import pydantic
    from ragas.llms.base import InstructorBaseRagasLLM

    caller = CALLERS[provider]

    class CloudJudge(InstructorBaseRagasLLM):
        def __init__(self) -> None:
            self.provider, self.model = provider, model
            self._lock = threading.Lock()
            self.context: Dict[str, Any] = {"case_id": None, "metric": None, "attempt": 0}
            self.calls_in_attempt = 0
            self.total_calls = 0
            self.outputs_in_attempt: List[Dict[str, Any]] = []
            self.served_models: Dict[str, int] = {}

        def set_context(self, case_id: str, metric: str, attempt: int) -> None:
            self.context = {"case_id": case_id, "metric": metric, "attempt": attempt}
            self.calls_in_attempt = 0
            self.outputs_in_attempt = []

        def generate(self, prompt: str, response_model):
            with self._lock:
                return self._generate(prompt, response_model)

        async def agenerate(self, prompt: str, response_model):
            return await asyncio.to_thread(self.generate, prompt, response_model)

        def _generate(self, prompt: str, response_model):
            self.calls_in_attempt += 1
            self.total_calls += 1
            record: Dict[str, Any] = {**self.context, "call_in_attempt": self.calls_in_attempt,
                                      "response_model": response_model.__name__, "provider": provider,
                                      "requested_model": model, "started_utc": ev._now_utc()}
            text, error, result = "", None, None
            waits: List[Dict[str, Any]] = []
            t0 = time.perf_counter()
            try:
                for attempt in range(1, TRANSPORT_MAX_TRIES + 1):
                    try:
                        try:
                            result = caller(client, model, prompt, response_model)
                        except (_Transport, ev.JudgeError):
                            raise
                        except Exception as exc:
                            status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                            if status in (401, 403):  # key rejected: stop, do not record failed scores
                                raise ProviderUnavailable(f"provider rejected the key or the access "
                                                          f"(HTTP {status}): {str(exc)[:200]}") from exc
                            if status == 429 or (isinstance(status, int) and status >= 500):
                                # safety net for any provider: an unprocessed request is never a judge answer
                                raise _Transport(status, None, f"{type(exc).__name__}: {str(exc)[:260]}") from exc
                            raise
                        break
                    except _Transport as exc:
                        daily = exc.retry_after is not None and exc.retry_after > 15 * 60
                        if attempt == TRANSPORT_MAX_TRIES or daily:
                            raise ProviderUnavailable(
                                f"provider did not process the request (try {attempt}, status {exc.status}, "
                                f"retry-after {exc.retry_after}): {exc}") from exc
                        wait = exc.retry_after if exc.retry_after is not None else 5.0 * (2 ** (attempt - 1))
                        wait = max(1.0, min(TRANSPORT_MAX_WAIT_S, wait))
                        waits.append({"try": attempt, "status": exc.status, "wait_seconds": wait,
                                      "message": str(exc)[:200]})
                        time.sleep(wait)
                text = result["text"]
                self.served_models[result["model"]] = self.served_models.get(result["model"], 0) + 1
                if result["refusal"]:
                    raise JudgeRefusal(str(result["refusal"])[:300])
                if result["truncated"]:
                    raise ev.JudgeParseError(f"judge output truncated at max_tokens={CLOUD_MAX_TOKENS}")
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
                record.update({
                    "seconds": time.perf_counter() - t0,
                    "transport_waits": waits,
                    "served_model": result["model"] if result else None,
                    "finish_reason": result["stop_reason"] if result else None,
                    "prompt_tokens": result["prompt_tokens"] if result else None,
                    "completion_tokens": result["completion_tokens"] if result else None,
                    "usage": result["usage"] if result else None,
                    "error": error, "output": text, "prompt": prompt,
                })
                ev.append_jsonl(calls_path, record)

    return CloudJudge()


def judge_description(provider: str, model: str) -> Dict[str, Any]:
    description: Dict[str, Any] = {
        "provider": provider,
        "requested_model": model,
        "runtime": f"official {provider} Python SDK, one user message per ragas prompt, no system prompt",
        "max_tokens": CLOUD_MAX_TOKENS,
        "request_timeout_seconds": CLOUD_TIMEOUT_S,
        "sdk_retries": 0,
        "max_retries_on_parse_or_timeout": ev.MAX_RETRIES,
        "transport_resends": (f"a 429 / 5xx / connection error is waited out and the same request sent again, "
                              f"at most {TRANSPORT_MAX_TRIES} tries per judge call; logged per call"),
        "output_constraint": "structured output: JSON schema of the ragas output model, validated again locally",
    }
    if provider == "openai":
        description.update({"temperature": CLOUD_TEMPERATURE, "seed": OPENAI_SEED})
    if provider == "anthropic":
        description.update({
            "temperature": "not sent: this model rejects sampling parameters",
            "thinking": "adaptive (always on for this model)",
            "effort": ANTHROPIC_EFFORT,
            "fallback_model": "none: a refusal is stored as a failed metric so every score comes from one judge",
        })
    if provider == "google":
        description.update({
            "temperature": CLOUD_TEMPERATURE, "seed": GOOGLE_SEED,
            "api": "Gemini Interactions API (client.interactions.create), thinking left at the model default",
            "pacing": f"at least {GOOGLE_MIN_SECONDS_BETWEEN_CALLS:.0f} s between requests (free-tier rate limits)",
            "request_timeout_seconds": GOOGLE_TIMEOUT_S,
            "free_tier_note": "Google states that free-tier content is used to improve its products",
        })
    return description


PREFLIGHT_SAMPLE = {
    "user_input": "What is the capital of France?",
    "reference": "Paris is the capital of France.",
    "retrieved_contexts": ["Paris is the capital and largest city of France."],
}


def preflight(provider: str, model: str, client) -> None:
    """One judge call on a toy example (no benchmark data) to prove key, model and JSON output work.

    If it fails the run stops here, before any benchmark case is touched or recorded.
    """
    path = ev.RUN_DIR / "preflight_cloud_calls.jsonl"
    judge = build_cloud_judge(provider, model, client, path)
    from ragas.metrics.collections import ContextPrecisionWithReference
    metric = ContextPrecisionWithReference(llm=judge)
    outcome = asyncio.run(ev.run_metric(judge, metric, "context_precision", "PREFLIGHT", PREFLIGHT_SAMPLE))
    ev.log(f"score-cloud preflight (toy example): status={outcome['status']} score={outcome['score']} "
           f"attempts={outcome['attempts']} served={json.dumps(judge.served_models)} error={outcome['error']}")
    if outcome["status"] != "ok":
        ev.die("the cloud judge failed the preflight call; nothing was scored")


# ------------------------------------------------------------------------------------
# score
# ------------------------------------------------------------------------------------

def cmd_score(args: argparse.Namespace) -> None:
    state = ev.load_state()
    references = ev.check_references(state)
    cases = ev.load_cases()
    samples = {row["case_id"]: row for row in ev.read_jsonl(ev.SAMPLES_PATH)}
    missing = [c["id"] for c in cases if c["id"] not in samples]
    if missing:
        ev.die(f"samples.jsonl is incomplete, missing {missing}")
    samples_sha = ev.sha256_file(ev.SAMPLES_PATH)
    if samples_sha != state.get("score", {}).get("samples_sha256"):
        ev.die("samples.jsonl is not the file the local judge scored; refusing to compare different answers")
    previous = state.get(STATE_KEY, {})
    done = {row["case_id"] for row in ev.read_jsonl(SCORES_CLOUD_PATH)}
    todo = [c for c in cases if c["id"] not in done]
    if not todo:
        ev.log("score-cloud: ragas_scores_cloud.jsonl already holds every case; nothing to do")
        return

    found = find_key()
    if found is None:
        ev.die("no cloud API key in the environment. Set ONE of these user environment variables on this "
               "laptop and run again: " + ", ".join(v for _, v in KEY_VARIABLES))
    provider, variable, source, api_key = found
    if provider not in CALLERS:
        ev.die(f"{variable} is set, but this script has no {provider} adapter yet")
    ev.log(f"score-cloud: using the key in {variable} ({source}); provider={provider}. The key is not logged.")

    os.environ["HF_HUB_OFFLINE"] = "1"  # embeddings stay local and offline
    os.chdir(ev.RUN_DIR)
    force_ipv4()
    client = make_client(provider, api_key)
    del api_key
    model = pick_model(client, provider, args.model or previous.get("judge", {}).get("requested_model"))
    if done and previous.get("judge", {}).get("requested_model") not in (None, model):
        ev.die("a different judge model already scored part of the cases; refusing to mix judges")
    ev.log(f"score-cloud: judge model={model}; {len(done)} cases already scored, {len(todo)} to do")
    preflight(provider, model, client)

    with ev.segment("score-cloud"):
        judge = build_cloud_judge(provider, model, client, JUDGE_CALLS_CLOUD_PATH)
        metrics = ev.build_metrics(judge, ev.build_embeddings())
        state = ev.load_state()
        previous = state.get(STATE_KEY, {})
        state[STATE_KEY] = {
            **previous,
            "started_utc": previous.get("started_utc") or ev._now_utc(),
            "samples_sha256": samples_sha,
            "references_sha256": state["references"]["sha256"],
            "key_variable": variable,
            "key_source": source,
            "judge": judge_description(provider, model),
            "embedding_model": ev.EMBED_MODEL,
            "answer_relevancy_strictness": ev.ANSWER_RELEVANCY_STRICTNESS,
            "package_versions": {**ev.package_versions(), **_sdk_versions()},
            "invocations": previous.get("invocations", 0) + 1,
        }
        ev.save_state(state)
        ev.SCORES_PATH = SCORES_CLOUD_PATH  # the unchanged local scoring loop now appends to the cloud file
        asyncio.run(ev._score(todo, len(cases), samples, references, judge, metrics))
        state = ev.load_state()
        served = dict(state[STATE_KEY].get("served_models", {}))
        for name, count in judge.served_models.items():
            served[name] = served.get(name, 0) + count
        state[STATE_KEY]["served_models"] = served
        state[STATE_KEY]["finished_utc"] = ev._now_utc()
        ev.save_state(state)
    ev.log(f"score-cloud: models that answered: {json.dumps(judge.served_models)}")


def _sdk_versions() -> Dict[str, str]:
    from importlib import metadata
    out = {}
    for name in ("openai", "anthropic", "google-genai", "httpx", "httpx2", "tenacity"):
        try:
            out[name] = metadata.version(name)
        except Exception:
            out[name] = "not installed"
    return out


# ------------------------------------------------------------------------------------
# report
# ------------------------------------------------------------------------------------

def _block(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {name: ev._metric_summary(rows, name) for name in ev.METRIC_NAMES}


def cmd_report(_args: argparse.Namespace) -> None:
    with ev.segment(REPORT_STEP):
        state = ev.load_state()
        ev.check_references(state)
        cloud_state = state.get(STATE_KEY, {})
        order = [c["id"] for c in ev.load_cases()]
        samples = {r["case_id"]: r for r in ev.read_jsonl(ev.SAMPLES_PATH)}
        local = {r["case_id"]: r for r in ev.read_jsonl(ev.RUN_DIR / "ragas_scores.jsonl")}
        cloud = {r["case_id"]: r for r in ev.read_jsonl(SCORES_CLOUD_PATH)}
        missing = [i for i in order if i not in cloud]
        cloud_rows = [cloud[i] for i in order if i in cloud]
        local_rows = [local[i] for i in order if i in local]

        def split(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
            by_category = {}
            for cat in ev.CATEGORIES:
                subset = [r for r in rows if r["category"] == cat]
                by_category[cat] = {"cases": len(subset), **_block(subset)}
            by_model = {}
            for label, flag in (("model_invoked", True), ("model_not_invoked", False)):
                subset = [r for r in rows if bool(r["llm_invoked"]) is flag]
                by_model[label] = {"cases": len(subset), "case_ids": [r["case_id"] for r in subset], **_block(subset)}
            return {"overall": _block(rows), "by_category": by_category, "by_model_invocation": by_model}

        cloud_split, local_split = split(cloud_rows), split(local_rows)

        def side_by_side(cloud_part: Dict[str, Any], local_part: Dict[str, Any]) -> Dict[str, Any]:
            out = {}
            for name in ev.METRIC_NAMES:
                c, l = cloud_part[name], local_part[name]
                out[name] = {
                    "cloud_mean_over_scored": c["mean_over_scored"], "local_mean_over_scored": l["mean_over_scored"],
                    "cloud_mean_failed_as_zero": c["mean_counting_failed_as_zero"],
                    "local_mean_failed_as_zero": l["mean_counting_failed_as_zero"],
                    "cloud_scored": c["scored"], "cloud_failed": c["failed"],
                    "local_scored": l["scored"], "local_failed": l["failed"],
                }
            return out

        comparison = {
            "overall": side_by_side(cloud_split["overall"], local_split["overall"]),
            "by_category": {cat: side_by_side(cloud_split["by_category"][cat], local_split["by_category"][cat])
                            for cat in ev.CATEGORIES},
            "by_model_invocation": {k: side_by_side(cloud_split["by_model_invocation"][k],
                                                    local_split["by_model_invocation"][k])
                                    for k in ("model_invoked", "model_not_invoked")},
        }

        per_case = []
        for i in order:
            c, l, s = cloud.get(i), local.get(i), samples.get(i)
            per_case.append({
                "case_id": i,
                "category": s["category"] if s else None,
                "route": s["route"] if s else None,
                "answer_source": s["answer_source"] if s else None,
                "llm_invoked": s["llm_invoked"] if s else None,
                "n_retrieved_contexts": len(s["retrieved_contexts"]) if s else None,
                "cloud": {n: (c[n] if c else None) for n in ev.METRIC_NAMES},
                "local": {n: (l[n] if l else None) for n in ev.METRIC_NAMES},
                "cloud_status": {n: (c["metrics"][n]["status"] if c else "not_run") for n in ev.METRIC_NAMES},
                "cloud_attempts": {n: (c["metrics"][n]["attempts"] if c else None) for n in ev.METRIC_NAMES},
                "cloud_errors": {n: c["metrics"][n]["error"] for n in ev.METRIC_NAMES
                                 if c and c["metrics"][n]["error"]},
            })

        calls = ev.read_jsonl(JUDGE_CALLS_CLOUD_PATH)
        tokens_in = sum(c.get("prompt_tokens") or 0 for c in calls)
        tokens_out = sum(c.get("completion_tokens") or 0 for c in calls)
        requested_model = cloud_state.get("judge", {}).get("requested_model")
        price = PRICES.get(requested_model)
        cost = None
        if price:
            cost = {"usd": tokens_in / 1e6 * price["input"] + tokens_out / 1e6 * price["output"],
                    "price_usd_per_million_tokens": price,
                    "note": "estimate from list prices; the provider's invoice is authoritative"}
        segments = state.get("segments", [])
        seconds = sum(s["seconds"] for s in segments if s["step"] == SCORE_STEP)
        unclean = [s for s in segments if s["step"] == SCORE_STEP and s.get("outcome") == "running"]
        files = {name: (ev.sha256_file(ev.RUN_DIR / name) if (ev.RUN_DIR / name).exists() else None)
                 for name in ("samples.jsonl", "references.jsonl", "ragas_scores.jsonl", "ragas_report.json",
                              SCORES_CLOUD_PATH.name, JUDGE_CALLS_CLOUD_PATH.name,
                              "evaluate_ragas.py", "evaluate_ragas_cloud.py", *EXTRA_HASHED_FILES)}
        files["benchmark_cases.json"] = ev.sha256_file(ev.BENCHMARK_PATH)
        report = {
            "title": REPORT_TITLE,
            "generated_local": ev._now_local(),
            "generated_utc": ev._now_utc(),
            "complete": not missing,
            "missing_scores": missing,
            "total_cases": len(order),
            "what_is_identical_to_the_local_run": (
                "samples.jsonl (KIRANA answers, retrieved contexts), references.jsonl, the four ragas metric "
                "classes and their prompts, strictness 3, the local embedding model, the scoring loop, the "
                "retry rule and the handling of null scores. Only the judge model differs."),
            "metrics": {
                "faithfulness": "ragas.metrics.collections.Faithfulness",
                "answer_relevancy": "ragas.metrics.collections.AnswerRelevancy (Response Relevancy), strictness=3",
                "context_precision": "ragas.metrics.collections.ContextPrecisionWithReference",
                "context_recall": "ragas.metrics.collections.ContextRecall",
            },
            "judge_model": cloud_state.get("judge"),
            "judge_models_that_answered": cloud_state.get("served_models"),
            "api_key": {"variable": cloud_state.get("key_variable"), "found_in": cloud_state.get("key_source"),
                        "value": "never stored"},
            "overall": cloud_split["overall"],
            "by_category": cloud_split["by_category"],
            "by_model_invocation": cloud_split["by_model_invocation"],
            "comparison_cloud_vs_local": comparison,
            "local_judge": state.get("score", {}).get("judge"),
            "judge_calls": {
                "total": len(calls),
                "with_error": sum(1 for c in calls if c.get("error")),
                "with_transport_waits": sum(1 for c in calls if c.get("transport_waits")),
                "transport_waits_total": sum(len(c.get("transport_waits") or []) for c in calls),
                "seconds_total": sum(c.get("seconds") or 0.0 for c in calls),
            },
            "judge_token_usage": {"input_tokens": tokens_in, "output_tokens": tokens_out,
                                  "total_tokens": tokens_in + tokens_out,
                                  "source": "usage reported by the provider for each call",
                                  "cost_estimate": cost},
            "embedding_model": state.get("embeddings"),
            "reference_rule": ev.REFERENCE_RULE,
            "retrieved_context_rule": ev.CONTEXT_RULE,
            "references_built_utc": state["references"]["built_utc"],
            "kirana_model": {k: state.get("collect", {}).get(k) for k in ("weights_file", "weights_bytes", "weights_sha256")},
            "answers_collected_utc": {"started": state.get("collect", {}).get("started_utc"),
                                      "finished": state.get("collect", {}).get("finished_utc")},
            "versions": {"python": platform.python_version(),
                         "at_cloud_score": cloud_state.get("package_versions"),
                         "at_report": {**ev.package_versions(), **_sdk_versions()}},
            "scores_belong_to_these_samples": files["samples.jsonl"] == cloud_state.get("samples_sha256"),
            "file_sha256": files,
            "machine": ev.machine_info(),
            "runtime_seconds": {"score_cloud": seconds, "score_cloud_invocations": cloud_state.get("invocations"),
                                "invocations_without_clean_exit": unclean,
                                "started_utc": cloud_state.get("started_utc"),
                                "finished_utc": cloud_state.get("finished_utc")},
            "per_case": per_case,
        }
        REPORT_CLOUD_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        ev.log(f"report-cloud written: {REPORT_CLOUD_PATH} (complete={not missing})")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    score = sub.add_parser("score")
    score.add_argument("--model", default=None, help="judge model id (default: the provider's entry in DEFAULT_MODELS)")
    score.set_defaults(func=cmd_score)
    sub.add_parser("report").set_defaults(func=cmd_report)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
