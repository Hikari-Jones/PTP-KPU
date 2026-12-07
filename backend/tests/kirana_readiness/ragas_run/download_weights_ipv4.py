"""Fetch the KIRANA GGUF weights with the project's own downloader, forcing IPv4.

Why this wrapper exists: on this machine the IPv6 route to huggingface.co resets
the TLS handshake (WinError 10054), while IPv4 works. `python -m kirana_llm --download`
therefore failed. This script calls the unchanged `kirana_llm.ensure_model()` (same
repo, same file, same URL) after restricting name resolution to IPv4, and retries
because the downloader can resume from its `.part` file.

Run from ragas_run/ with:
    KIRANA_MODEL_DIR=<ragas_run>/.venv/kirana-models
    PYTHONPATH=<backend>/kirana-llm
"""
import hashlib
import os
import socket
import sys
import time

sys.dont_write_bytecode = True

_real_getaddrinfo = socket.getaddrinfo


def _ipv4_only(host, port, family=0, type=0, proto=0, flags=0):
    return _real_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)


socket.getaddrinfo = _ipv4_only

import kirana_llm  # noqa: E402
from kirana_llm import config  # noqa: E402

MAX_ATTEMPTS = 12


def main() -> int:
    print(f"repo={config.MODEL_REPO} file={config.MODEL_FILE} dir={config.MODEL_DIR}", flush=True)
    path = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            path = kirana_llm.ensure_model()
            break
        except Exception as exc:  # network resets: resume on the next attempt
            print(f"attempt {attempt} failed: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(min(60, 5 * attempt))
    if path is None:
        print("DOWNLOAD FAILED", flush=True)
        return 1
    size = os.path.getsize(path)
    sha = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            sha.update(block)
    print(f"OK path={path}", flush=True)
    print(f"size_bytes={size}", flush=True)
    print(f"sha256={sha.hexdigest()}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
