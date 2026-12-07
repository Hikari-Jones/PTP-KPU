"""Offline test of the cloud judge adapters against a local mock server.

No real provider is contacted and no real key is used: the OpenAI and Anthropic SDK
clients are pointed at http://127.0.0.1:<port> with the dummy key "test-key". The mock
returns canned JSON in each provider's response format. The test checks request
construction, response parsing, token accounting, the 429 wait and the truncation path,
and runs the four ragas metrics on a toy example through evaluate_ragas.run_metric.

    python selftest_cloud_adapters.py
"""
import sys

sys.dont_write_bytecode = True

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import evaluate_ragas as ev
import evaluate_ragas_cloud as cloud

CANNED = {
    "ContextPrecisionOutput": {"reason": "mock reason", "verdict": 1},
    "StatementGeneratorOutput": {"statements": ["Paris is the capital of France.", "Paris has ten million inhabitants."]},
    "NLIStatementOutput": {"statements": [
        {"statement": "Paris is the capital of France.", "reason": "stated", "verdict": 1},
        {"statement": "Paris has ten million inhabitants.", "reason": "not stated", "verdict": 0}]},
    "AnswerRelevanceOutput": {"question": "What is the capital of France?", "noncommittal": 0},
    "ContextRecallOutput": {"classifications": [{"statement": "Paris is the capital of France.", "reason": "stated", "attributed": 1}]},
}
STATE = {"requests": [], "fail_429": 0, "truncate": 0}


def _which(schema: dict) -> str:
    props = schema.get("properties", {})
    if "classifications" in props:
        return "ContextRecallOutput"
    if "question" in props:
        return "AnswerRelevanceOutput"
    if "verdict" in props:
        return "ContextPrecisionOutput"
    items = props.get("statements", {}).get("items", {})
    return "StatementGeneratorOutput" if items.get("type") == "string" else "NLIStatementOutput"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def _send(self, status: int, body: dict, headers: dict = None):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        model = self.path.rsplit("/", 1)[-1]
        if model == "gpt-4.1":  # pretend the first preference is unavailable for this key
            return self._send(404, {"error": {"message": "model not found", "type": "invalid_request_error"}})
        self._send(200, {"id": model, "object": "model", "type": "model", "created": 0, "owned_by": "mock",
                         "display_name": model, "created_at": "2026-01-01T00:00:00Z"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))) or b"{}")
        auth = self.headers.get("authorization") or self.headers.get("x-api-key") or ""
        STATE["requests"].append({"path": self.path, "body": body, "auth_is_test_key": "test-key" in auth})
        if STATE["fail_429"] > 0:
            STATE["fail_429"] -= 1
            return self._send(429, {"error": {"message": "slow down", "type": "rate_limit_error"},
                                    "type": "error"}, {"retry-after": "1"})
        truncated = STATE["truncate"] > 0
        if truncated:
            STATE["truncate"] -= 1
        if self.path.endswith("/chat/completions"):
            schema = body["response_format"]["json_schema"]["schema"]
            text = json.dumps(CANNED[_which(schema)])
            if truncated:
                text = text[: len(text) // 2]
            return self._send(200, {
                "id": "chatcmpl-mock", "object": "chat.completion", "created": 0, "model": body["model"] + "-mock",
                "choices": [{"index": 0, "finish_reason": "length" if truncated else "stop",
                             "message": {"role": "assistant", "content": text, "refusal": None}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})
        if self.path.endswith("/messages"):
            schema = body["output_config"]["format"]["schema"]
            text = json.dumps(CANNED[_which(schema)])
            if truncated:
                text = text[: len(text) // 2]
            return self._send(200, {
                "id": "msg_mock", "type": "message", "role": "assistant", "model": body["model"],
                "content": [{"type": "text", "text": text}],
                "stop_reason": "max_tokens" if truncated else "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 100, "output_tokens": 20}})
        self._send(404, {"error": {"message": "unknown path"}})


def main() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.chdir(ev.RUN_DIR)
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    calls_path = ev.RUN_DIR / "selftest_cloud_calls.jsonl"
    if calls_path.exists():
        calls_path.unlink()
    embeddings = ev.build_embeddings()
    sample = {"user_input": "What is the capital of France?",
              "response": "Paris is the capital of France. It has about ten million inhabitants.",
              "retrieved_contexts": ["Paris is the capital and largest city of France.", "Berlin is the capital of Germany."]}
    reference = "Paris is the capital of France."
    ok = True
    for provider, base in (("openai", f"http://127.0.0.1:{port}/v1"), ("anthropic", f"http://127.0.0.1:{port}")):
        STATE["requests"].clear()
        client = cloud.make_client(provider, "test-key", base_url=base)
        model = cloud.pick_model(client, provider, None)
        judge = cloud.build_cloud_judge(provider, model, client, calls_path)
        metrics = ev.build_metrics(judge, embeddings)

        async def run() -> dict:
            out = {}
            for name in ev.METRIC_NAMES:
                out[name] = await ev.run_metric(judge, metrics[name], name, f"MOCK-{provider}",
                                                ev.metric_kwargs(name, sample, reference))
            STATE["fail_429"] = 1  # one 429, then success: must be waited out inside the call
            out["after_429"] = await ev.run_metric(judge, metrics["context_recall"], "context_recall",
                                                   f"MOCK-{provider}-429", ev.metric_kwargs("context_recall", sample, reference))
            STATE["truncate"] = 3  # truncated on every attempt: must end as failed after 1 + 2 retries
            out["truncated"] = await ev.run_metric(judge, metrics["context_recall"], "context_recall",
                                                   f"MOCK-{provider}-TRUNC", ev.metric_kwargs("context_recall", sample, reference))
            return out

        results = asyncio.run(run())
        first = STATE["requests"][0]["body"]
        print(f"--- {provider}: picked model {model}; served {judge.served_models}")
        for name, o in results.items():
            print(f"   {name:18s} score={o['score']} status={o['status']} attempts={o['attempts']} "
                  f"judge_calls={o['judge_calls']} error={(o['error'] or '')[:80]}")
        print("   request keys:", sorted(first.keys()))
        print("   dummy key reached only the mock:", all(r["auth_is_test_key"] for r in STATE["requests"]),
              "| temperature in request:", first.get("temperature", "absent"),
              "| output_config keys:", sorted(first.get("output_config", {}).keys()) or "n/a",
              "| effort:", first.get("output_config", {}).get("effort", "n/a"))
        expected = {"faithfulness": 0.5, "context_recall": 1.0}
        ok &= all(abs(results[k]["score"] - v) < 1e-9 for k, v in expected.items())
        ok &= results["answer_relevancy"]["status"] == "ok" and results["context_precision"]["status"] == "ok"
        ok &= results["after_429"]["status"] == "ok" and results["after_429"]["attempts"] == 1
        ok &= results["truncated"]["status"] == "failed_judge" and results["truncated"]["attempts"] == 3
    rows = ev.read_jsonl(calls_path)
    print("--- logged calls:", len(rows), "| with transport waits:", sum(1 for r in rows if r["transport_waits"]),
          "| token fields present:", all(r["prompt_tokens"] == 100 for r in rows if not r["error"] or r["output"]),
          "| any 'test-key' text in the log:", any("test-key" in json.dumps(r) for r in rows))
    calls_path.unlink()
    server.shutdown()
    print("SELFTEST", "PASSED" if ok else "FAILED")
    raise SystemExit(0 if ok else 1)


if __name__ == "__main__":
    main()
