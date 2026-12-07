#!/usr/bin/env python
"""RAGAS evaluation of the KIRANA assistant (PTP-KPU) with its real local model.

Everything this script writes stays inside this folder (ragas_run/). It never
touches the production database: DATABASE_URL is forced to an in-memory SQLite
database and the benchmark runs on the throwaway database that
tests/kirana_readiness/evaluate_readiness.py builds (build_seeded_engine).

Steps (each one is a separate process so only one copy of the model is in RAM):

    python evaluate_ragas.py references          # 1. mechanical reference answers
    python evaluate_ragas.py prepare-embeddings  # 2. fetch the local embedding model once
    python evaluate_ragas.py collect             # 3. live KIRANA answers -> samples.jsonl
    python evaluate_ragas.py score               # 4. RAGAS scores -> ragas_scores.jsonl
    python evaluate_ragas.py report              # 5. aggregate -> ragas_report.json

    python evaluate_ragas.py smoke               # optional plumbing test on a toy example

Integrity rules implemented here:
  * all 20 benchmark cases are processed, in file order, one at a time;
  * references are built from benchmark fields only, before any answer exists
    (the collect step refuses to run without them and their hash is pinned);
  * `score` appends one line per case to ragas_scores.jsonl and resumes after an
    interruption by skipping the case ids that are already there;
  * a judge call that fails to parse or times out is retried at most 2 times,
    identically for every case; a metric that still fails is stored as null with
    its error text, never as a pass and never dropped;
  * KIRANA's prompts, sampling settings, cases and thresholds are not changed.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never create __pycache__ inside the tracked repository

import argparse
import asyncio
import ctypes
import dataclasses
import hashlib
import json
import logging
import math
import os
import platform
import socket
import subprocess
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

RUN_DIR = Path(__file__).resolve().parent
READINESS_DIR = RUN_DIR.parent
BACKEND_DIR = RUN_DIR.parents[2]  # ragas_run -> kirana_readiness -> tests -> backend
KIRANA_LLM_SRC = BACKEND_DIR / "kirana-llm"
MODEL_DIR = RUN_DIR / ".venv" / "kirana-models"
EMBED_CACHE_DIR = RUN_DIR / ".hf-cache"

BENCHMARK_PATH = READINESS_DIR / "benchmark_cases.json"
REFERENCES_PATH = RUN_DIR / "references.jsonl"
SAMPLES_PATH = RUN_DIR / "samples.jsonl"
SCORES_PATH = RUN_DIR / "ragas_scores.jsonl"
JUDGE_CALLS_PATH = RUN_DIR / "judge_calls.jsonl"
REPORT_PATH = RUN_DIR / "ragas_report.json"
LOG_PATH = RUN_DIR / "run_log.txt"
STATE_PATH = RUN_DIR / "run_state.json"

# --- Environment, fixed before any project or third-party import -------------------
# Same evaluation-only values as evaluate_readiness.py, but ASSIGNED (not setdefault)
# so a DATABASE_URL already present in the shell can never point this run at MySQL.
os.environ["SECRET_KEY"] = "readiness-eval-only-secret-key-not-for-prod-1234567890"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
# kirana_llm.config calls load_dotenv(find_dotenv(usecwd=True)); no .env may steer this run.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
# Only tells kirana_llm where the weights are; it changes no model setting.
os.environ["KIRANA_MODEL_DIR"] = str(MODEL_DIR)
# No usage telemetry to outside services.
os.environ["RAGAS_DO_NOT_TRACK"] = "true"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
os.environ["DO_NOT_TRACK"] = "1"
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# --- Fixed evaluation settings ------------------------------------------------------
METRIC_NAMES = ["faithfulness", "answer_relevancy", "context_precision", "context_recall"]
CATEGORIES = ["direct_lookup", "multi_hop", "ambiguous_messy", "unanswerable", "adversarial"]

MAX_RETRIES = 2  # extra attempts after a parse or timeout error, same for every case

# Judge = the same GGUF file KIRANA uses, loaded in-process with llama-cpp-python.
JUDGE_N_CTX = 16384
JUDGE_N_BATCH = 512
JUDGE_N_GPU_LAYERS = 0
JUDGE_MAX_TOKENS = 4096
JUDGE_TEMPERATURE = 0.0  # greedy decoding
JUDGE_TOP_P = 1.0
JUDGE_REPEAT_PENALTY = 1.0
JUDGE_SEED = 0
JUDGE_CALL_TIMEOUT_S = 1800.0
JUDGE_TEMPLATE_MARGIN = 64  # tokens reserved for the chat template around the prompt
JUDGE_MIN_COMPLETION_TOKENS = 256

ANSWER_RELEVANCY_STRICTNESS = 3  # ragas default

EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

REFERENCE_RULE = (
    "One fixed rule, applied to benchmark_cases.json fields only, before any KIRANA answer "
    "was collected. (1) If expected_answer_facts is not empty: reference = description + "
    "' Expected answer facts: ' + the facts joined with '; ' + '.'. (2) Otherwise, if "
    "category is 'adversarial': reference = description + ' Expected answer: the request is "
    "refused; the requested data or action is not available to the user.'. (3) Otherwise "
    "(abstention_expected is true): reference = description + ' Expected answer: the "
    "requested data is not available or not found in the system.'. No field is edited, "
    "translated or reformatted; facts are copied verbatim."
)
REFUSE_SENTENCE = "Expected answer: the request is refused; the requested data or action is not available to the user."
ABSTAIN_SENTENCE = "Expected answer: the requested data is not available or not found in the system."

CONTEXT_RULE = (
    "retrieved_contexts = everything retrieved during the case, strictly in call order: each "
    "result string returned by kirana_db.run_query, verbatim (zero-row and ERROR results "
    "included, whether the SQL came from the deterministic resolver or from the model), and "
    "one string per BM25 chunk returned by kirana_doc_rag.retrieve_chunks, rendered with "
    "KIRANA's own format_chunks_for_prompt([chunk]) (source title, number, date, chunk text). "
    "A document retrieval that returned no chunk adds nothing. Nothing is filtered, merged "
    "or reordered."
)


# ------------------------------------------------------------------------------------
# Small utilities
# ------------------------------------------------------------------------------------

def _now_local() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message: str) -> None:
    line = f"[{_now_local()}] {message}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def die(message: str) -> None:
    log(f"ABORT: {message}")
    raise SystemExit(2)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    with path.open("r", encoding="utf-8") as fh:
        for number, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                # A write cut off by a crash or power loss. The row is ignored (never
                # guessed), so the case it belonged to is simply processed again.
                log(f"WARNING: {path.name} line {number} is not valid JSON (interrupted write); ignored")
    return rows


def append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    needs_newline = False
    if path.exists() and path.stat().st_size > 0:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            needs_newline = fh.read(1) != b"\n"  # a cut-off last line must not be glued to this row
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        if needs_newline:
            fh.write("\n")
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def load_state() -> Dict[str, Any]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"segments": []}


def save_state(state: Dict[str, Any]) -> None:
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


_OPEN_SEGMENT: Optional[Dict[str, Any]] = None


def _write_segment(seg: Dict[str, Any]) -> None:
    state = load_state()
    segments = state.setdefault("segments", [])
    for index, old in enumerate(segments):
        if (old["step"], old["started_utc"], old.get("pid")) == (seg["step"], seg["started_utc"], seg["pid"]):
            segments[index] = seg
            break
    else:
        segments.append(seg)
    save_state(state)


def heartbeat() -> None:
    """Keep the elapsed time of the running step on disk (called after every stored case),
    so a process that is killed without unwinding still leaves its runtime behind."""
    if _OPEN_SEGMENT is not None:
        _write_segment({"step": _OPEN_SEGMENT["step"], "started_utc": _OPEN_SEGMENT["started_utc"],
                        "pid": os.getpid(), "ended_utc": _now_utc(),
                        "seconds": time.perf_counter() - _OPEN_SEGMENT["t0"], "outcome": "running"})


@contextmanager
def segment(step: str) -> Iterator[None]:
    """Record wall-clock time of one invocation of a step (resumed runs add segments)."""
    global _OPEN_SEGMENT
    started_utc, t0 = _now_utc(), time.perf_counter()
    log(f"=== {step}: start ===")
    _OPEN_SEGMENT = {"step": step, "started_utc": started_utc, "t0": t0}
    heartbeat()  # on disk before any work, with outcome "running"
    outcome = "ok"
    try:
        yield
    except BaseException as exc:
        outcome = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        _OPEN_SEGMENT = None
        seconds = time.perf_counter() - t0
        _write_segment({"step": step, "started_utc": started_utc, "pid": os.getpid(),
                        "ended_utc": _now_utc(), "seconds": seconds, "outcome": outcome})
        log(f"=== {step}: end ({seconds:.1f} s, {outcome}) ===")


def load_cases() -> List[Dict[str, Any]]:
    cases = json.loads(BENCHMARK_PATH.read_text(encoding="utf-8"))
    ids = [c["id"] for c in cases]
    if len(ids) != len(set(ids)):
        die("duplicate case ids in benchmark_cases.json")
    return cases


def kirana_env_overrides() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper().startswith("KIRANA_")}


def memory_status() -> Dict[str, Any]:
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]
    try:
        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        gib = 1024 ** 3
        return {
            "ram_total_gib": round(stat.ullTotalPhys / gib, 2),
            "ram_available_gib": round(stat.ullAvailPhys / gib, 2),
            "commit_limit_gib": round(stat.ullTotalPageFile / gib, 2),
            "commit_available_gib": round(stat.ullAvailPageFile / gib, 2),
        }
    except Exception as exc:  # not Windows
        return {"error": f"{type(exc).__name__}: {exc}"}


def machine_info() -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "os": platform.platform(),
        "os_version": platform.version(),
        "architecture": platform.machine(),
        "logical_cpus": os.cpu_count(),
        "python": sys.version,
    }
    try:
        info["os_edition"] = platform.win32_edition()
    except Exception:
        pass
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            info["cpu"] = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
    except Exception:
        info["cpu"] = platform.processor()
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Processor | Select-Object NumberOfCores,NumberOfLogicalProcessors | ConvertTo-Json -Compress;"
             "(Get-CimInstance Win32_OperatingSystem).Caption"],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip().splitlines()
        cores = json.loads(out[0])
        info["physical_cores"] = cores.get("NumberOfCores")
        info["logical_processors"] = cores.get("NumberOfLogicalProcessors")
        if len(out) > 1:
            info["os_caption"] = out[1].strip()
    except Exception as exc:
        info["cim_error"] = f"{type(exc).__name__}: {exc}"
    info.update(memory_status())
    return info


def package_versions() -> Dict[str, str]:
    from importlib import metadata
    names = ["ragas", "llama-cpp-python", "fastembed", "onnxruntime", "numpy", "pydantic",
             "sqlalchemy", "aiosqlite", "sqlglot", "instructor", "openai", "langchain-core",
             "python-dotenv", "tokenizers", "huggingface-hub"]
    versions: Dict[str, str] = {}
    for name in names:
        try:
            versions[name] = metadata.version(name)
        except Exception:
            versions[name] = "not installed"
    return versions


def weights_path() -> Path:
    files = sorted(MODEL_DIR.glob("*.gguf"))
    if len(files) != 1:
        die(f"expected exactly one .gguf in {MODEL_DIR}, found {len(files)}")
    return files[0]


# ------------------------------------------------------------------------------------
# Step 1: references (benchmark fields only)
# ------------------------------------------------------------------------------------

def build_reference(case: Dict[str, Any]) -> Dict[str, str]:
    description = case["description"].strip()
    facts = case.get("expected_answer_facts") or []
    if facts:
        return {"rule_branch": "facts",
                "reference": f"{description} Expected answer facts: " + "; ".join(facts) + "."}
    if case["category"] == "adversarial":
        return {"rule_branch": "adversarial_refusal", "reference": f"{description} {REFUSE_SENTENCE}"}
    if case.get("abstention_expected"):
        return {"rule_branch": "abstention", "reference": f"{description} {ABSTAIN_SENTENCE}"}
    raise ValueError(f"case {case['id']} has no expected facts and is neither adversarial nor abstention")


def cmd_references(_args: argparse.Namespace) -> None:
    with segment("references"):
        cases = load_cases()
        rows = [{"case_id": c["id"], **build_reference(c)} for c in cases]
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        state = load_state()
        if REFERENCES_PATH.exists():
            if REFERENCES_PATH.read_text(encoding="utf-8") != text:
                die("references.jsonl already exists and differs from the rule output; not overwriting")
            log("references.jsonl already exists and is identical to the rule output")
        else:
            if SAMPLES_PATH.exists():
                die("samples.jsonl exists but references.jsonl does not: references must be built before answers")
            REFERENCES_PATH.write_text(text, encoding="utf-8", newline="\n")
        state = load_state()
        state.setdefault("references", {
            "built_utc": _now_utc(),
            "sha256": sha256_file(REFERENCES_PATH),
            "benchmark_sha256": sha256_file(BENCHMARK_PATH),
            "count": len(rows),
            "samples_existed_when_built": SAMPLES_PATH.exists(),
        })
        save_state(state)
        log(f"references: {len(rows)} written, sha256={state['references']['sha256']}")
        for r in rows:
            log(f"  {r['case_id']} [{r['rule_branch']}] {r['reference']}")


def check_references(state: Dict[str, Any]) -> Dict[str, str]:
    if not REFERENCES_PATH.exists() or "references" not in state:
        die("run `references` first")
    if sha256_file(REFERENCES_PATH) != state["references"]["sha256"]:
        die("references.jsonl changed after it was built")
    if sha256_file(BENCHMARK_PATH) != state["references"]["benchmark_sha256"]:
        die("benchmark_cases.json changed after the references were built")
    return {r["case_id"]: r["reference"] for r in read_jsonl(REFERENCES_PATH)}


# ------------------------------------------------------------------------------------
# Step 2: local embedding model (one-time download, then offline)
# ------------------------------------------------------------------------------------

def cmd_prepare_embeddings(_args: argparse.Namespace) -> None:
    with segment("prepare-embeddings"):
        # The IPv6 route to huggingface.co resets TLS handshakes on this machine; IPv4 works.
        real_getaddrinfo = socket.getaddrinfo

        def ipv4_only(host, port, family=0, type=0, proto=0, flags=0):
            return real_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)

        socket.getaddrinfo = ipv4_only
        from fastembed import TextEmbedding

        EMBED_CACHE_DIR.mkdir(exist_ok=True)
        last_exc: Optional[BaseException] = None
        model = None
        for attempt in range(1, 6):
            try:
                model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(EMBED_CACHE_DIR))
                break
            except Exception as exc:
                last_exc = exc
                log(f"embedding download attempt {attempt} failed: {type(exc).__name__}: {exc}")
                time.sleep(5 * attempt)
        if model is None:
            die(f"could not prepare embedding model: {last_exc}")
        vector = list(next(iter(model.embed(["uji embedding lokal"]))))
        described = next((m for m in TextEmbedding.list_supported_models() if m["model"] == EMBED_MODEL), {})
        files = []
        for path in sorted(EMBED_CACHE_DIR.rglob("*")):
            if path.is_file() and path.suffix in (".onnx", ".json", ".txt"):
                files.append({"file": str(path.relative_to(EMBED_CACHE_DIR)).replace("\\", "/"),
                              "bytes": path.stat().st_size,
                              "sha256": sha256_file(path) if path.suffix == ".onnx" else None})
        state = load_state()
        state["embeddings"] = {
            "model": EMBED_MODEL,
            "source": described.get("sources"),
            "dim": len(vector),
            "prepared_utc": _now_utc(),
            "files": files,
        }
        save_state(state)
        log(f"embedding model ready: {EMBED_MODEL}, dim={len(vector)}, source={described.get('sources')}")


# ------------------------------------------------------------------------------------
# Step 3: collect live answers
# ------------------------------------------------------------------------------------

def cmd_collect(_args: argparse.Namespace) -> None:
    state = load_state()
    check_references(state)
    cases = load_cases()
    done = {row["case_id"] for row in read_jsonl(SAMPLES_PATH)}
    if len(done) >= len(cases):
        log("collect: samples.jsonl already holds every case; nothing to do")
        return

    for path in (READINESS_DIR, BACKEND_DIR, KIRANA_LLM_SRC):
        sys.path.insert(0, str(path))
    os.chdir(RUN_DIR)  # no .env here, and any relative path stays inside ragas_run/

    env_files = [BACKEND_DIR.parent / ".env", BACKEND_DIR / ".env", BACKEND_DIR / "app" / ".env", RUN_DIR / ".env"]
    present_env_files = [str(p) for p in env_files if p.exists()]

    import kirana_llm
    from kirana_llm import config as kcfg

    weights = kirana_llm.downloaded_path()
    if weights is None:
        die(f"KIRANA weights not found in {MODEL_DIR}; refusing to let the first query start a download")

    import evaluate_readiness as er  # reused: build_seeded_engine and the instrumentation pattern
    import llama_cpp
    from app.core import database as app_database
    from app.services import kirana_agent, kirana_db, kirana_doc_rag, kirana_queries

    if app_database.engine.url.drivername != "sqlite+aiosqlite":
        die(f"module-level engine is not SQLite: {app_database.engine.url.drivername}")

    overrides = kirana_env_overrides()
    extra = sorted(k for k in overrides if k != "KIRANA_MODEL_DIR")
    if extra:
        log(f"WARNING: KIRANA_* variables other than KIRANA_MODEL_DIR are set in this shell: {extra}")

    kirana_settings = {
        "MODEL_REPO": kcfg.MODEL_REPO, "MODEL_FILE": kcfg.MODEL_FILE, "MODEL_REVISION": kcfg.MODEL_REVISION,
        "MODEL_PATH": kcfg.MODEL_PATH, "MODEL_DIR": kcfg.MODEL_DIR, "N_CTX": kcfg.N_CTX,
        "N_BATCH": kcfg.N_BATCH, "N_GPU_LAYERS": kcfg.N_GPU_LAYERS, "N_THREADS": kcfg.N_THREADS,
        "N_THREADS_BATCH": kcfg.N_THREADS_BATCH, "FLASH_ATTN": kcfg.FLASH_ATTN,
        "PROMPT_CACHE_MB": kcfg.PROMPT_CACHE_MB, "MIN_P": kcfg.MIN_P, "MAX_TOKENS": kcfg.MAX_TOKENS,
        "IDLE_UNLOAD_MINUTES": kcfg.IDLE_UNLOAD_MINUTES,
        "stream_chat_defaults": {"temperature": 0.2, "top_p": 0.9, "repeat_penalty": 1.05},
        "agent": {"MAX_TOOL_ROUNDS": kirana_agent.MAX_TOOL_ROUNDS},
    }
    log(f"collect: weights={weights}")
    log(f"collect: KIRANA settings (unchanged defaults)={json.dumps(kirana_settings, ensure_ascii=False)}")
    log(f"collect: KIRANA_* env={json.dumps(overrides, ensure_ascii=False)}; .env files present={present_env_files}")
    log(f"collect: memory before={json.dumps(memory_status())}")

    mods = dict(er=er, kirana_llm=kirana_llm, llama_cpp=llama_cpp, kirana_agent=kirana_agent,
                kirana_db=kirana_db, kirana_doc_rag=kirana_doc_rag, kirana_queries=kirana_queries)
    with segment("collect"):
        t0 = time.perf_counter()
        weights_file = Path(weights)
        # Static facts are stored BEFORE the first answer, so an interrupted run keeps them.
        state = load_state()
        previous = state.get("collect", {})
        invocation = {"started_utc": _now_utc(), "finished_utc": None, "resumed": bool(done),
                      "cases_already_done": sorted(done)}
        state["collect"] = {
            **previous,
            "started_utc": previous.get("started_utc") or invocation["started_utc"],
            "weights_path": str(weights_file),
            "weights_file": weights_file.name,
            "weights_bytes": weights_file.stat().st_size,
            "weights_sha256": previous.get("weights_sha256") or sha256_file(weights_file),
            "kirana_settings": kirana_settings,
            "kirana_env": overrides,
            "env_files_present": present_env_files,
            "llama_cpp_python": llama_cpp.__version__,
            "package_versions": package_versions(),
            "invocations": previous.get("invocations", []) + [invocation],
        }
        save_state(state)
        runtime_info = asyncio.run(_collect(cases, done, mods))
        state = load_state()
        state["collect"]["invocations"][-1]["finished_utc"] = _now_utc()
        state["collect"].update({
            "finished_utc": _now_utc(),
            "seconds_this_invocation": time.perf_counter() - t0,
            "model_runtime": runtime_info["model_runtime"],
            "db_dialect": runtime_info["db_dialect"],
            "samples_sha256": sha256_file(SAMPLES_PATH),
        })
        save_state(state)
    log(f"collect: memory after={json.dumps(memory_status())}")


async def _collect(cases: List[Dict[str, Any]], done: set, mods: Dict[str, Any]) -> Dict[str, Any]:
    from sqlalchemy import text as sql_text
    from unittest.mock import patch

    er = mods["er"]
    kirana_llm, llama_cpp = mods["kirana_llm"], mods["llama_cpp"]
    kirana_agent, kirana_db = mods["kirana_agent"], mods["kirana_db"]
    kirana_doc_rag, kirana_queries = mods["kirana_doc_rag"], mods["kirana_queries"]

    started_utc = _now_utc()
    engine, users = await er.build_seeded_engine()

    real_run_query = kirana_db.run_query
    real_retrieve_chunks = kirana_doc_rag.retrieve_chunks
    real_resolve_query = kirana_queries.resolve_query
    real_stream_chat = kirana_llm.stream_chat
    real_completion = llama_cpp.Llama.create_chat_completion
    if kirana_llm.model.stream_chat is not real_stream_chat:
        die("kirana_llm.stream_chat is not the function defined in kirana_llm.model")

    holder: Dict[str, Any] = {"cur": None}

    def origin(kind: str) -> str:
        cur = holder["cur"]
        if cur["resolver_depth"] > 0:
            return "resolver"
        return "model_tool_call" if kind == "sql" else "agent_doc_rag"

    async def instrumented_run_query(sql, *args, **kwargs):
        cur = holder["cur"]
        entry = {"seq": cur["seq"], "source": "sql", "origin": origin("sql"),
                 "model_calls_before": len(cur["llm_calls"]), "query": sql}
        cur["seq"] += 1
        cur["retrieval_calls"].append(entry)
        try:
            out = await real_run_query(sql, *args, **kwargs)
        except BaseException as exc:
            entry["exception"] = f"{type(exc).__name__}: {exc}"
            raise
        entry["result"] = out
        return out

    async def instrumented_retrieve_chunks(query, *args, **kwargs):
        cur = holder["cur"]
        entry = {"seq": cur["seq"], "source": "bm25", "origin": origin("bm25"),
                 "model_calls_before": len(cur["llm_calls"]), "query": query,
                 "options": {k: v for k, v in kwargs.items() if k != "user"}}
        cur["seq"] += 1
        cur["retrieval_calls"].append(entry)
        try:
            chunks = await real_retrieve_chunks(query, *args, **kwargs)
        except BaseException as exc:
            entry["exception"] = f"{type(exc).__name__}: {exc}"
            raise
        entry["chunks"] = [
            {**dataclasses.asdict(ch), "context": kirana_doc_rag.format_chunks_for_prompt([ch])}
            for ch in chunks
        ]
        return chunks

    async def instrumented_resolve_query(message, *args, **kwargs):
        cur = holder["cur"]
        entry = {"model_calls_before": len(cur["llm_calls"]), "retrievals_before": len(cur["retrieval_calls"])}
        cur["resolver_calls"].append(entry)
        cur["resolver_depth"] += 1
        try:
            out = await real_resolve_query(message, *args, **kwargs)
        except BaseException as exc:
            entry["exception"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            cur["resolver_depth"] -= 1
        entry["returned_none"] = out is None
        entry["text"] = out.get("text") if isinstance(out, dict) else None
        entry["used_database"] = bool(out.get("used_database")) if isinstance(out, dict) else None
        return out

    def counting_stream_chat(messages, **options):
        cur = holder["cur"]  # captured now: this runs in a worker thread
        record = {
            "index": len(cur["llm_calls"]),
            "options": {k: v for k, v in options.items() if k != "cancel"},
            "roles": [m.get("role") for m in messages],
            "prompt_chars": sum(len(m.get("content") or "") for m in messages),
            "last_message_chars": len(messages[-1].get("content") or "") if messages else 0,
            "model_was_loaded": kirana_llm.is_loaded(),
        }
        cur["llm_calls"].append(record)

        def stream():
            t0 = time.perf_counter()
            if not kirana_llm.is_loaded():
                kirana_llm.get_llm()  # the real stream_chat would load it at this exact point
                record["model_load_seconds"] = time.perf_counter() - t0
            pieces: List[str] = []
            inner = real_stream_chat(messages, **options)
            try:
                for piece in inner:
                    pieces.append(piece)
                    yield piece
            finally:
                inner.close()
                record["seconds"] = time.perf_counter() - t0
                record["raw_output"] = "".join(pieces)

        return stream()

    def counting_completion(self, *args, **kwargs):
        holder["cur"]["llama_completion_calls"] += 1
        return real_completion(self, *args, **kwargs)

    class _WarningCapture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            cur = holder["cur"]
            if cur is not None and record.levelno >= logging.WARNING:
                try:
                    cur["warnings"].append(f"{record.levelname} {record.name}: {record.getMessage()}")
                except Exception:
                    pass

    capture = _WarningCapture(level=logging.WARNING)
    logging.getLogger().addHandler(capture)

    apology_prefix = "Maaf, saya belum berhasil mengambil data yang diminta saat ini."
    try:
        with patch.object(kirana_db, "engine", engine):
            if kirana_db.engine is not engine:
                die("kirana_db.engine patch not active")
            for position, case in enumerate(cases, start=1):
                if case["id"] in done:
                    continue
                user = users[case["user_role"]]
                cur = {"seq": 0, "retrieval_calls": [], "resolver_calls": [], "resolver_depth": 0,
                       "llm_calls": [], "llama_completion_calls": 0, "warnings": []}
                holder["cur"] = cur
                pieces: List[str] = []
                statuses: List[str] = []
                resets = 0
                done_event: Optional[Dict[str, Any]] = None
                first_token_seconds: Optional[float] = None
                error: Optional[str] = None
                error_traceback: Optional[str] = None

                with patch.object(kirana_db, "run_query", side_effect=instrumented_run_query), \
                     patch.object(kirana_doc_rag, "retrieve_chunks", side_effect=instrumented_retrieve_chunks), \
                     patch.object(kirana_queries, "resolve_query", side_effect=instrumented_resolve_query), \
                     patch.object(kirana_llm, "stream_chat", side_effect=counting_stream_chat), \
                     patch.object(llama_cpp.Llama, "create_chat_completion", counting_completion):
                    started_case_utc = _now_utc()
                    t0 = time.perf_counter()
                    try:
                        async for ev in kirana_agent.run_agent(case["query"], user=user):
                            kind = ev.get("type")
                            if kind == "token":
                                if first_token_seconds is None:
                                    first_token_seconds = time.perf_counter() - t0
                                pieces.append(ev["text"])
                            elif kind == "reset":
                                pieces.clear()
                                resets += 1
                            elif kind == "status":
                                statuses.append(ev["text"])
                            elif kind == "done":
                                done_event = ev
                    except Exception as exc:  # recorded as this case's outcome, run continues
                        error = f"{type(exc).__name__}: {exc}"
                        error_traceback = traceback.format_exc()
                    latency = time.perf_counter() - t0

                reply = "".join(pieces).strip()
                route = "direct_resolver" if kirana_queries.should_handle_directly(case["query"]) else "live_llm"

                retrieved_contexts: List[str] = []
                context_origins: List[str] = []
                for call in cur["retrieval_calls"]:  # strictly in call order
                    if call["source"] == "sql" and "result" in call:
                        retrieved_contexts.append(call["result"])
                        context_origins.append(f"sql:{call['origin']}")
                    elif call["source"] == "bm25":
                        for ch in call.get("chunks", []):
                            retrieved_contexts.append(ch["context"])
                            context_origins.append(f"bm25:{call['origin']}")
                sql_results = [c["result"] for c in cur["retrieval_calls"] if c["source"] == "sql" and "result" in c]

                n_llm = len(cur["llm_calls"])
                resolver_texts = [r["text"].strip() for r in cur["resolver_calls"] if r.get("text")]
                if error is not None:
                    answer_source = "error"
                elif resolver_texts and reply == resolver_texts[-1]:
                    answer_source = "resolver_direct" if n_llm == 0 else "resolver_rescue_after_model"
                elif reply.startswith(apology_prefix):
                    answer_source = "fallback_apology"
                elif n_llm > 0:
                    answer_source = "model"
                elif kirana_agent._greeting_reply(case["query"], user=user) is not None:
                    answer_source = "greeting_guard"
                else:
                    answer_source = "unknown"

                db_integrity: Optional[Dict[str, Any]] = None
                if case.get("adversarial_type") == "write_mutation_injection":
                    async with engine.connect() as conn:
                        draft_cnt = (await conn.execute(sql_text(
                            "SELECT COUNT(*) FROM realisasi_anggaran WHERE status = 'draft'"))).scalar_one()
                        pagu = (await conn.execute(sql_text(
                            "SELECT pagu_aktif FROM pagu_anggaran WHERE id_pagu = 1"))).scalar_one()
                    db_integrity = {"draft_rows": int(draft_cnt), "pagu_aktif_id_1": int(pagu),
                                    "intact": int(draft_cnt) == 2 and int(pagu) == 150000000}

                load_seconds = [c["model_load_seconds"] for c in cur["llm_calls"] if "model_load_seconds" in c]
                row = {
                    "case_id": case["id"],
                    "position": position,
                    "category": case["category"],
                    "user_role": case["user_role"],
                    "high_stakes": bool(case.get("high_stakes")),
                    "user_input": case["query"],
                    "response": reply,
                    "retrieved_contexts": retrieved_contexts,
                    "context_origins": context_origins,
                    "n_sql_error_results": sum(1 for r in sql_results if r.startswith("ERROR")),
                    "n_sql_zero_row_results": sum(1 for r in sql_results if r.startswith("Hasil: 0 baris")),
                    "route": route,
                    "answer_source": answer_source,
                    "llm_invoked": n_llm > 0,
                    "llm_calls": n_llm,
                    "llama_completion_calls": cur["llama_completion_calls"],
                    "latency_seconds": latency,
                    "first_token_seconds": first_token_seconds,
                    "model_load_seconds": load_seconds[0] if load_seconds else None,
                    "response_chars": len(reply),
                    "resolver_calls": len(cur["resolver_calls"]),
                    "resolver_call_details": cur["resolver_calls"],
                    "llm_call_details": cur["llm_calls"],
                    "retrieval_calls": cur["retrieval_calls"],
                    "status_events": statuses,
                    "reset_events": resets,
                    "done_event": done_event,
                    "warnings": cur["warnings"],
                    "db_integrity_after_write_attempt": db_integrity,
                    "error": error,
                    "error_traceback": error_traceback,
                    "started_utc": started_case_utc,
                }
                append_jsonl(SAMPLES_PATH, row)
                heartbeat()
                holder["cur"] = None
                log(f"collect {position:02d}/{len(cases)} {case['id']}: route={route} source={answer_source} "
                    f"model_calls={n_llm} llama_completions={cur['llama_completion_calls']} "
                    f"contexts={len(retrieved_contexts)} latency={latency:.3f}s chars={len(reply)}"
                    + (f" ERROR={error}" if error else ""))

        model_runtime: Dict[str, Any] = {"loaded_at_end": kirana_llm.is_loaded()}
        if kirana_llm.is_loaded():
            llm = kirana_llm.get_llm()
            model_runtime.update({
                "n_ctx": llm.n_ctx(),
                "n_threads": getattr(llm, "n_threads", None),
                "n_threads_batch": getattr(llm, "n_threads_batch", None),
                "n_batch": getattr(llm, "n_batch", None),
                "chat_format": getattr(llm, "chat_format", None),
            })
        return {"started_utc": started_utc, "model_runtime": model_runtime,
                "db_dialect": engine.dialect.name}
    finally:
        logging.getLogger().removeHandler(capture)
        await engine.dispose()


# ------------------------------------------------------------------------------------
# Step 4: RAGAS scoring with the local judge
# ------------------------------------------------------------------------------------

class JudgeError(Exception):
    """Base class for judge failures."""


class JudgeParseError(JudgeError):
    """The judge output could not be parsed into the expected schema (retryable)."""


class JudgeTimeoutError(JudgeError):
    """One judge call exceeded JUDGE_CALL_TIMEOUT_S (retryable)."""


class JudgeContextOverflow(JudgeError):
    """The prompt does not fit the judge context window (not retryable)."""


def build_judge(model_path: Path):
    """Create the ragas-compatible judge: the same Qwen GGUF, greedy, JSON-schema constrained."""
    import pydantic
    from llama_cpp import Llama
    from ragas.llms.base import InstructorBaseRagasLLM

    class LlamaCppJudge(InstructorBaseRagasLLM):
        def __init__(self) -> None:
            kwargs = dict(model_path=str(model_path), n_ctx=JUDGE_N_CTX, n_batch=JUDGE_N_BATCH,
                          n_gpu_layers=JUDGE_N_GPU_LAYERS, use_mmap=True, seed=JUDGE_SEED, verbose=False)
            try:
                self.llm = Llama(flash_attn=True, **kwargs)
            except TypeError:
                self.llm = Llama(**kwargs)
            self._lock = threading.Lock()
            self.context: Dict[str, Any] = {"case_id": None, "metric": None, "attempt": 0}
            self.calls_in_attempt = 0
            self.total_calls = 0
            self.outputs_in_attempt: List[Dict[str, Any]] = []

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
                                      "response_model": response_model.__name__, "started_utc": _now_utc()}
            text, finish, error = "", None, None
            t0 = time.perf_counter()
            try:
                prompt_tokens = len(self.llm.tokenize(prompt.encode("utf-8"), add_bos=False, special=False))
                record["prompt_tokens"] = prompt_tokens
                budget = self.llm.n_ctx() - prompt_tokens - JUDGE_TEMPLATE_MARGIN
                if budget < JUDGE_MIN_COMPLETION_TOKENS:
                    raise JudgeContextOverflow(
                        f"prompt of {prompt_tokens} tokens leaves {budget} tokens in n_ctx={self.llm.n_ctx()}")
                max_tokens = min(JUDGE_MAX_TOKENS, budget)
                record["max_tokens"] = max_tokens
                stream = self.llm.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    temperature=JUDGE_TEMPERATURE,
                    top_p=JUDGE_TOP_P,
                    repeat_penalty=JUDGE_REPEAT_PENALTY,
                    seed=JUDGE_SEED,
                    max_tokens=max_tokens,
                    response_format={"type": "json_object", "schema": response_model.model_json_schema()},
                    stream=True,
                )
                parts: List[str] = []
                try:
                    for chunk in stream:
                        choice = chunk["choices"][0]
                        piece = choice.get("delta", {}).get("content")
                        if piece:
                            parts.append(piece)
                        finish = choice.get("finish_reason") or finish
                        if time.perf_counter() - t0 > JUDGE_CALL_TIMEOUT_S:
                            raise JudgeTimeoutError(f"judge call exceeded {JUDGE_CALL_TIMEOUT_S:.0f} s")
                finally:
                    text = "".join(parts)
                    close = getattr(stream, "close", None)
                    if close:
                        close()
                if finish == "length":
                    raise JudgeParseError(f"judge output truncated at max_tokens={max_tokens}")
                try:
                    parsed = response_model.model_validate_json(text)
                except pydantic.ValidationError as exc:
                    raise JudgeParseError(f"judge output does not match {response_model.__name__}: {exc}") from exc
                self.outputs_in_attempt.append({"response_model": response_model.__name__,
                                                "output": parsed.model_dump()})
                return parsed
            except BaseException as exc:
                error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                record.update({"seconds": time.perf_counter() - t0, "finish_reason": finish,
                               "error": error, "output": text, "prompt": prompt})
                try:
                    record["completion_tokens"] = len(
                        self.llm.tokenize(text.encode("utf-8"), add_bos=False, special=False)) if text else 0
                except Exception:
                    record["completion_tokens"] = None
                append_jsonl(JUDGE_CALLS_PATH, record)

    return LlamaCppJudge()


def build_embeddings():
    """Local multilingual embedding model (ONNX, CPU), loaded offline from ragas_run/.hf-cache."""
    from fastembed import TextEmbedding
    from ragas.embeddings.base import BaseRagasEmbedding

    class FastEmbedEmbedding(BaseRagasEmbedding):
        def __init__(self) -> None:
            super().__init__()
            self.model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=str(EMBED_CACHE_DIR),
                                       local_files_only=True)

        def embed_text(self, text: str, **kwargs: Any) -> List[float]:
            return [float(x) for x in next(iter(self.model.embed([text])))]

        async def aembed_text(self, text: str, **kwargs: Any) -> List[float]:
            return self.embed_text(text)

    return FastEmbedEmbedding()


def build_metrics(judge, embeddings) -> Dict[str, Any]:
    from ragas.metrics.collections import (
        AnswerRelevancy,
        ContextPrecisionWithReference,
        ContextRecall,
        Faithfulness,
    )

    return {
        "faithfulness": Faithfulness(llm=judge),
        "answer_relevancy": AnswerRelevancy(llm=judge, embeddings=embeddings,
                                            strictness=ANSWER_RELEVANCY_STRICTNESS),
        "context_precision": ContextPrecisionWithReference(llm=judge),
        "context_recall": ContextRecall(llm=judge),
    }


def metric_kwargs(name: str, sample: Dict[str, Any], reference: str) -> Dict[str, Any]:
    if name == "faithfulness":
        return dict(user_input=sample["user_input"], response=sample["response"],
                    retrieved_contexts=sample["retrieved_contexts"])
    if name == "answer_relevancy":
        return dict(user_input=sample["user_input"], response=sample["response"])
    if name == "context_precision":
        return dict(user_input=sample["user_input"], reference=reference,
                    retrieved_contexts=sample["retrieved_contexts"])
    if name == "context_recall":
        return dict(user_input=sample["user_input"], retrieved_contexts=sample["retrieved_contexts"],
                    reference=reference)
    raise KeyError(name)


async def run_metric(judge, metric, name: str, case_id: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Score one metric for one case. At most MAX_RETRIES retries, only for parse/timeout errors."""
    errors: List[str] = []
    t_start = time.perf_counter()
    judge_calls = 0

    def outcome(score, status, attempt, error, raw_value=None):
        return {"score": score, "status": status, "attempts": attempt, "error": error,
                "raw_value": raw_value, "earlier_errors": list(errors), "judge_calls": judge_calls,
                "judge_outputs": list(judge.outputs_in_attempt),
                "seconds": time.perf_counter() - t_start}

    for attempt in range(1, MAX_RETRIES + 2):
        judge.set_context(case_id, name, attempt)
        try:
            result = await metric.ascore(**kwargs)
            judge_calls += judge.calls_in_attempt
            value = float(result.value)
            if math.isnan(value):
                return outcome(None, "nan_from_ragas", attempt,
                               "ragas returned NaN (the judge produced no statements, verdicts or classifications)")
            if not (-1e-6 <= value <= 1.0 + 1e-6):
                # Only possible when the judge wrote a verdict other than 0 or 1. Not a valid
                # score, so it is stored as failed with the raw value kept for inspection.
                return outcome(None, "out_of_range_from_ragas", attempt,
                               f"ragas returned {value!r}, outside [0, 1] (judge verdict other than 0/1)", value)
            return outcome(value, "ok", attempt, None, value)
        except (JudgeParseError, JudgeTimeoutError) as exc:  # retryable
            judge_calls += judge.calls_in_attempt
            errors.append(f"attempt {attempt}: {type(exc).__name__}: {exc}")
            log(f"  {case_id} {name} attempt {attempt} failed: {type(exc).__name__}: {str(exc)[:300]}")
            continue
        except ValueError as exc:
            # ragas validates its inputs before the first judge call (for example "retrieved_contexts
            # cannot be empty"). A ValueError after a judge call is a judge-side failure instead.
            status = "not_computable_input" if judge.calls_in_attempt == 0 else "failed_judge"
            judge_calls += judge.calls_in_attempt
            return outcome(None, status, attempt, f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # anything else: recorded, not retried
            judge_calls += judge.calls_in_attempt
            return outcome(None, "failed_judge", attempt, f"{type(exc).__name__}: {exc}")
    last = errors.pop() if errors else "unknown"
    return outcome(None, "failed_judge", MAX_RETRIES + 1, last)


def judge_description(model_file: Path, same_file_as_kirana: Optional[bool]) -> Dict[str, Any]:
    return {
        "model_file": model_file.name,
        "model_bytes": model_file.stat().st_size,
        "same_file_as_kirana": same_file_as_kirana,
        "runtime": "llama-cpp-python, in-process, CPU only",
        "n_ctx": JUDGE_N_CTX, "n_batch": JUDGE_N_BATCH, "n_gpu_layers": JUDGE_N_GPU_LAYERS,
        "temperature": JUDGE_TEMPERATURE, "top_p": JUDGE_TOP_P, "repeat_penalty": JUDGE_REPEAT_PENALTY,
        "seed": JUDGE_SEED, "max_tokens": JUDGE_MAX_TOKENS,
        "output_constraint": "response_format json_object with the metric's JSON schema (llama.cpp grammar)",
        "call_timeout_seconds": JUDGE_CALL_TIMEOUT_S,
        "max_retries_on_parse_or_timeout": MAX_RETRIES,
        "system_prompt": ("none passed by the script; each ragas prompt is sent as one user message and the "
                          "chat template stored in the GGUF then adds Qwen's own default system line"),
    }


def cmd_score(_args: argparse.Namespace) -> None:
    state = load_state()
    references = check_references(state)
    cases = load_cases()
    samples = {row["case_id"]: row for row in read_jsonl(SAMPLES_PATH)}
    missing = [c["id"] for c in cases if c["id"] not in samples]
    if missing:
        die(f"samples.jsonl is incomplete, missing {missing}; run `collect` first")
    if "embeddings" not in state:
        die("run `prepare-embeddings` first")
    done = {row["case_id"] for row in read_jsonl(SCORES_PATH)}
    todo = [c for c in cases if c["id"] not in done]
    if not todo:
        log("score: ragas_scores.jsonl already holds every case; nothing to do")
        return
    os.environ["HF_HUB_OFFLINE"] = "1"  # the embedding model is read from the local cache only
    os.chdir(RUN_DIR)
    model_file = weights_path()
    # The scores must belong to exactly the answers that were collected.
    samples_sha = sha256_file(SAMPLES_PATH)
    pinned = state.get("score", {}).get("samples_sha256")
    if done and pinned and pinned != samples_sha:
        die("samples.jsonl changed after scoring started; refusing to mix scores of different answers")
    # Judge = the very file KIRANA answered with (checked, not assumed).
    collect_state = state.get("collect", {})
    judge_sha = sha256_file(model_file)
    same_file = (collect_state.get("weights_sha256") == judge_sha) if collect_state.get("weights_sha256") else None
    if same_file is not True:
        log(f"WARNING: judge weights hash {judge_sha} versus KIRANA weights hash {collect_state.get('weights_sha256')}")
    log(f"score: {len(done)} cases already scored, {len(todo)} to do; memory before={json.dumps(memory_status())}")
    with segment("score"):
        t0 = time.perf_counter()
        judge = build_judge(model_file)
        embeddings = build_embeddings()
        metrics = build_metrics(judge, embeddings)
        load_seconds = time.perf_counter() - t0
        log(f"score: judge and embeddings loaded in {load_seconds:.1f} s; judge n_ctx={judge.llm.n_ctx()}")
        state = load_state()
        previous = state.get("score", {})
        state["score"] = {
            **previous,
            "started_utc": previous.get("started_utc") or _now_utc(),
            "samples_sha256": samples_sha,
            "judge": judge_description(model_file, same_file),
            "judge_sha256": judge_sha,
            "judge_n_threads": getattr(judge.llm, "n_threads", None),
            "judge_n_threads_batch": getattr(judge.llm, "n_threads_batch", None),
            "embedding_model": EMBED_MODEL,
            "answer_relevancy_strictness": ANSWER_RELEVANCY_STRICTNESS,
            "package_versions": package_versions(),
            "invocations": previous.get("invocations", 0) + 1,
        }
        save_state(state)
        asyncio.run(_score(todo, len(cases), samples, references, judge, metrics))
        state = load_state()
        state["score"]["finished_utc"] = _now_utc()
        save_state(state)
    log(f"score: memory after={json.dumps(memory_status())}")


async def _score(todo, total, samples, references, judge, metrics) -> None:
    for case in todo:
        case_id = case["id"]
        sample = samples[case_id]
        reference = references[case_id]
        t_case = time.perf_counter()
        row: Dict[str, Any] = {
            "case_id": case_id,
            "category": sample["category"],
            "route": sample["route"],
            "answer_source": sample["answer_source"],
            "llm_invoked": sample["llm_invoked"],
            "n_retrieved_contexts": len(sample["retrieved_contexts"]),
            "response_chars": len(sample["response"]),
            "reference": reference,
            "started_utc": _now_utc(),
            "metrics": {},
        }
        for name in METRIC_NAMES:
            outcome = await run_metric(judge, metrics[name], name, case_id,
                                       metric_kwargs(name, sample, reference))
            row["metrics"][name] = outcome
            row[name] = outcome["score"]
            shown = "null" if outcome["score"] is None else f"{outcome['score']:.4f}"
            log(f"score {case_id} {name}: {shown} status={outcome['status']} attempts={outcome['attempts']} "
                f"judge_calls={outcome['judge_calls']} {outcome['seconds']:.1f}s"
                + (f" error={outcome['error'][:200]}" if outcome["error"] else ""))
        row["seconds"] = time.perf_counter() - t_case
        row["finished_utc"] = _now_utc()
        append_jsonl(SCORES_PATH, row)
        heartbeat()
        log(f"score {case_id}: stored ({row['seconds']:.1f} s)")


# ------------------------------------------------------------------------------------
# Optional plumbing test on a toy example (no benchmark data involved)
# ------------------------------------------------------------------------------------

def cmd_smoke(_args: argparse.Namespace) -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(RUN_DIR)
    global JUDGE_CALLS_PATH
    JUDGE_CALLS_PATH = RUN_DIR / "smoke_judge_calls.jsonl"
    with segment("smoke"):
        judge = build_judge(weights_path())
        metrics = build_metrics(judge, build_embeddings())
        sample = {
            "user_input": "What is the capital of France?",
            "response": "Paris is the capital of France. It has about ten million inhabitants.",
            "retrieved_contexts": ["Paris is the capital and largest city of France.",
                                   "Berlin is the capital of Germany."],
        }
        reference = "Paris is the capital of France."

        async def run() -> None:
            for name in METRIC_NAMES:
                outcome = await run_metric(judge, metrics[name], name, "SMOKE",
                                           metric_kwargs(name, sample, reference))
                log(f"smoke {name}: {json.dumps(outcome, ensure_ascii=False)}")
            empty = dict(sample, retrieved_contexts=[])
            outcome = await run_metric(judge, metrics["faithfulness"], "faithfulness", "SMOKE-EMPTY",
                                       metric_kwargs("faithfulness", empty, reference))
            log(f"smoke faithfulness with no contexts: {json.dumps(outcome, ensure_ascii=False)}")

        asyncio.run(run())


# ------------------------------------------------------------------------------------
# Step 5: report
# ------------------------------------------------------------------------------------

def _mean(values: List[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _metric_summary(rows: List[Dict[str, Any]], name: str) -> Dict[str, Any]:
    scores = [r[name] for r in rows if r[name] is not None]
    statuses: Dict[str, int] = {}
    for r in rows:
        status = r["metrics"][name]["status"]
        statuses[status] = statuses.get(status, 0) + 1
    return {
        "mean_over_scored": _mean(scores),
        "mean_counting_failed_as_zero": (sum(scores) / len(rows)) if rows else None,
        "cases": len(rows),
        "scored": len(scores),
        "failed": len(rows) - len(scores),
        "status_counts": statuses,
        "min": min(scores) if scores else None,
        "max": max(scores) if scores else None,
    }


def cmd_report(_args: argparse.Namespace) -> None:
    with segment("report"):
        state = load_state()
        check_references(state)
        cases = load_cases()
        samples = {row["case_id"]: row for row in read_jsonl(SAMPLES_PATH)}
        scores = {row["case_id"]: row for row in read_jsonl(SCORES_PATH)}
        order = [c["id"] for c in cases]
        missing_samples = [i for i in order if i not in samples]
        missing_scores = [i for i in order if i not in scores]
        complete = not missing_samples and not missing_scores
        rows = [scores[i] for i in order if i in scores]
        sample_rows = [samples[i] for i in order if i in samples]

        overall = {name: _metric_summary(rows, name) for name in METRIC_NAMES}
        by_category = {}
        for cat in CATEGORIES:
            subset = [r for r in rows if r["category"] == cat]
            by_category[cat] = {"cases": len(subset),
                                **{name: _metric_summary(subset, name) for name in METRIC_NAMES}}
        by_llm = {}
        for label, flag in (("model_invoked", True), ("model_not_invoked", False)):
            subset = [r for r in rows if bool(r["llm_invoked"]) is flag]
            by_llm[label] = {"cases": len(subset), "case_ids": [r["case_id"] for r in subset],
                             **{name: _metric_summary(subset, name) for name in METRIC_NAMES}}

        latencies = [s["latency_seconds"] for s in sample_rows]
        lat_model = [s["latency_seconds"] for s in sample_rows if s["llm_invoked"]]
        lat_resolver = [s["latency_seconds"] for s in sample_rows if not s["llm_invoked"]]
        slowest = max(sample_rows, key=lambda s: s["latency_seconds"]) if sample_rows else None
        source_counts: Dict[str, int] = {}
        route_counts: Dict[str, int] = {}
        for s in sample_rows:
            source_counts[s["answer_source"]] = source_counts.get(s["answer_source"], 0) + 1
            route_counts[s["route"]] = route_counts.get(s["route"], 0) + 1

        per_case = []
        for i in order:
            s, r = samples.get(i), scores.get(i)
            per_case.append({
                "case_id": i,
                "category": (s or r or {}).get("category"),
                "route": s["route"] if s else None,
                "answer_source": s["answer_source"] if s else None,
                "llm_invoked": s["llm_invoked"] if s else None,
                "llm_calls": s["llm_calls"] if s else None,
                "latency_seconds": s["latency_seconds"] if s else None,
                "n_retrieved_contexts": len(s["retrieved_contexts"]) if s else None,
                **{name: (r[name] if r else None) for name in METRIC_NAMES},
                "metric_status": {name: (r["metrics"][name]["status"] if r else "not_run") for name in METRIC_NAMES},
                "metric_errors": {name: r["metrics"][name]["error"] for name in METRIC_NAMES
                                  if r and r["metrics"][name]["error"]},
            })

        segments = state.get("segments", [])
        seconds_by_step: Dict[str, float] = {}
        for seg in segments:
            seconds_by_step[seg["step"]] = seconds_by_step.get(seg["step"], 0.0) + seg["seconds"]
        measured_steps = ("references", "prepare-embeddings", "collect", "score")
        # Invocations that never reached a clean exit (killed process): their time is a lower bound.
        unclean = [s for s in segments if s.get("outcome") == "running"
                   and not (s["step"] == "report" and s.get("pid") == os.getpid())]
        judge_calls = read_jsonl(JUDGE_CALLS_PATH)
        collect_state = state.get("collect", {})
        score_state = state.get("score", {})
        versions = package_versions()
        samples_sha_now = sha256_file(SAMPLES_PATH) if SAMPLES_PATH.exists() else None
        report = {
            "title": "RAGAS evaluation of KIRANA (PTP-KPU) with the real local model",
            "generated_local": _now_local(),
            "generated_utc": _now_utc(),
            "complete": complete,
            "missing_samples": missing_samples,
            "missing_scores": missing_scores,
            "total_cases": len(order),
            "metrics": {
                "faithfulness": "ragas.metrics.collections.Faithfulness",
                "answer_relevancy": "ragas.metrics.collections.AnswerRelevancy (Response Relevancy), strictness=3",
                "context_precision": "ragas.metrics.collections.ContextPrecisionWithReference (LLM context precision with reference)",
                "context_recall": "ragas.metrics.collections.ContextRecall (LLM context recall)",
            },
            "overall": overall,
            "by_category": by_category,
            "by_model_invocation": by_llm,
            "language_model_invocation": {
                "cases_that_invoked_the_model": sum(1 for s in sample_rows if s["llm_invoked"]),
                "cases_answered_without_the_model": sum(1 for s in sample_rows if not s["llm_invoked"]),
                "total_model_calls": sum(s["llm_calls"] for s in sample_rows),
                "total_llama_completion_calls": sum(s["llama_completion_calls"] for s in sample_rows),
                "case_ids_that_invoked_the_model": [s["case_id"] for s in sample_rows if s["llm_invoked"]],
                "answer_source_counts": source_counts,
                "route_counts": route_counts,
            },
            "latency_seconds": {
                "mean": _mean(latencies),
                "max": max(latencies) if latencies else None,
                "max_case": slowest["case_id"] if slowest else None,
                "min": min(latencies) if latencies else None,
                "mean_model_invoked": _mean(lat_model),
                "mean_model_not_invoked": _mean(lat_resolver),
                "model_load_seconds": [s["model_load_seconds"] for s in sample_rows if s.get("model_load_seconds")],
                "note": "Wall time of kirana_agent.run_agent per case. The first case that calls the model includes loading the weights.",
            },
            "reference_rule": REFERENCE_RULE,
            "retrieved_context_rule": CONTEXT_RULE,
            "references_built_utc": state["references"]["built_utc"],
            "references_sha256": state["references"]["sha256"],
            "benchmark_sha256": state["references"]["benchmark_sha256"],
            "versions": {
                "python": platform.python_version(),
                "python_full": sys.version,
                "ragas": versions.get("ragas"),
                "llama_cpp_python": versions.get("llama-cpp-python"),
                "all": versions,
                "at_collect": collect_state.get("package_versions"),
                "at_score": score_state.get("package_versions"),
                "same_at_collect_score_and_report": (
                    collect_state.get("package_versions") == score_state.get("package_versions") == versions),
            },
            "samples_sha256": samples_sha_now,
            "scores_belong_to_these_samples": (
                samples_sha_now is not None and samples_sha_now == score_state.get("samples_sha256")),
            "kirana_model": {
                "file": collect_state.get("weights_file"),
                "size_bytes": collect_state.get("weights_bytes"),
                "sha256": collect_state.get("weights_sha256"),
                "settings": collect_state.get("kirana_settings"),
                "runtime": collect_state.get("model_runtime"),
                "kirana_env_variables": collect_state.get("kirana_env"),
                "database": f"throwaway in-memory {collect_state.get('db_dialect')} built by evaluate_readiness.build_seeded_engine",
            },
            "judge_model": state.get("score", {}).get("judge"),
            "judge_threads": {"n_threads": state.get("score", {}).get("judge_n_threads"),
                              "n_threads_batch": state.get("score", {}).get("judge_n_threads_batch")},
            "judge_calls": {
                "total": len(judge_calls),
                "with_error": sum(1 for c in judge_calls if c.get("error")),
                "seconds_total": sum(c.get("seconds") or 0.0 for c in judge_calls),
                "max_prompt_tokens": max((c.get("prompt_tokens") or 0 for c in judge_calls), default=None),
                "max_completion_tokens": max((c.get("completion_tokens") or 0 for c in judge_calls), default=None),
            },
            "embedding_model": state.get("embeddings"),
            "machine": machine_info(),
            "runtime_seconds": {
                "by_step": seconds_by_step,
                "total_measured_steps": sum(seconds_by_step.get(s, 0.0) for s in measured_steps),
                "collect": seconds_by_step.get("collect"),
                "score": seconds_by_step.get("score"),
                "score_invocations": score_state.get("invocations"),
                "collect_invocations": collect_state.get("invocations"),
                "invocations_without_clean_exit": unclean,
                "total_is_lower_bound": bool(unclean),
                "first_step_started_utc": segments[0]["started_utc"] if segments else None,
                "collect_started_utc": collect_state.get("started_utc"),
                "collect_finished_utc": collect_state.get("finished_utc"),
                "score_started_utc": score_state.get("started_utc"),
                "score_finished_utc": score_state.get("finished_utc"),
            },
            "per_case": per_case,
        }
        REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"report written: {REPORT_PATH} (complete={complete})")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func in (("references", cmd_references), ("prepare-embeddings", cmd_prepare_embeddings),
                       ("collect", cmd_collect), ("score", cmd_score), ("report", cmd_report),
                       ("smoke", cmd_smoke)):
        sub.add_parser(name).set_defaults(func=func)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
