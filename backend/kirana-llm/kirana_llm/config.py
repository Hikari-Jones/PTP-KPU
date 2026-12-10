"""Configuration, read from environment variables (and a .env file if present)."""

import os

try:
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
except ImportError:  # e.g. during `pip install`, before dependencies exist
    pass


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


# Optional quality profiles (only applied when KIRANA_MODEL_REPO/FILE are not explicitly set):
# - balanced : Qwen2.5-3B Q4_K_M (~2.1 GB, fits 8 GB AIO server comfortably)
# - quality  : Qwen2.5-3B Q5_K_M (~2.4 GB, sharper reasoning & SQL on 8-12 GB RAM)
# - pro_7b   : Qwen2.5-7B Q4_K_M (~4.7 GB, near-Flash quality on 16 GB+ workstations)
_MODEL_PROFILES = {
    "balanced": ("Qwen/Qwen2.5-3B-Instruct-GGUF", "qwen2.5-3b-instruct-q4_k_m.gguf"),
    "quality": ("Qwen/Qwen2.5-3B-Instruct-GGUF", "qwen2.5-3b-instruct-q5_k_m.gguf"),
    "pro_7b": ("Qwen/Qwen2.5-7B-Instruct-GGUF", "qwen2.5-7b-instruct-q4_k_m.gguf"),
}
_PROFILE_NAME = (os.environ.get("KIRANA_MODEL_PROFILE") or "balanced").strip().lower()
_DEFAULT_REPO, _DEFAULT_FILE = _MODEL_PROFILES.get(_PROFILE_NAME, _MODEL_PROFILES["balanced"])

# Hugging Face repo + file of the GGUF weights.
MODEL_REPO = os.environ.get("KIRANA_MODEL_REPO", _DEFAULT_REPO)
MODEL_FILE = os.environ.get("KIRANA_MODEL_FILE", _DEFAULT_FILE)

MODEL_REVISION = os.environ.get("KIRANA_MODEL_REVISION", "main")
HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")

# Optional: path to a local .gguf file. If set, nothing is downloaded.
MODEL_PATH = os.environ.get("KIRANA_MODEL_PATH") or None

# Folder the downloaded weights are kept in (shared by every virtualenv).
MODEL_DIR = os.environ.get("KIRANA_MODEL_DIR") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache"),
    "kirana-llm",
    "models",
)

# Context window in tokens (prompt + answer). 8192 costs roughly 300 MB of RAM
# on top of the weights and leaves room for chat history and database results.
N_CTX = _int("KIRANA_N_CTX", 8192)
# Tokens evaluated per batch while reading the prompt.
N_BATCH = _int("KIRANA_N_BATCH", 512)
# 0 = CPU only, -1 = offload everything to GPU (needs a GPU build of llama-cpp).
N_GPU_LAYERS = _int("KIRANA_N_GPU_LAYERS", 0)
# 0 = automatic: physical cores for generation, all logical cores for the prompt.
N_THREADS = _int("KIRANA_N_THREADS", 0) or None
N_THREADS_BATCH = _int("KIRANA_N_THREADS_BATCH", 0) or None
# Enable Flash Attention when supported by llama-cpp-python (faster prefill, lower KV overhead).
FLASH_ATTN = os.environ.get("KIRANA_FLASH_ATTN", "1") != "0"
# Bounded in-RAM KV-prefix cache (MB) so repeated system prompts reuse evaluated KV states.
# Each cached prompt of the query-plan step (about 1,500 to 2,200 tokens) takes 55 to 80 MB with
# the 3B model; 768 MB keeps the routing prompt and about ten source prompts, so a question
# about a source asked before skips 20 to 30 s of prompt reading on CPU. It fits in the
# backend's 5 GB container next to the 2.1 GB weights.
PROMPT_CACHE_MB = _int("KIRANA_PROMPT_CACHE_MB", 768)
# Dynamic min-p sampling prunes low-probability hallucination tails on 3B models.
MIN_P = _float("KIRANA_MIN_P", 0.05)
# Upper bound on the length of one answer, in tokens.
MAX_TOKENS = _int("KIRANA_MAX_TOKENS", 1024)
# Free the model's memory (about 3.5 GB with the default model) after this many
# minutes without use; the next question loads it again in a few seconds.
# 0 = keep it loaded until the process exits.
IDLE_UNLOAD_MINUTES = _int("KIRANA_IDLE_UNLOAD_MINUTES", 15)

MODEL_NAME = os.path.basename(MODEL_PATH) if MODEL_PATH else MODEL_FILE
