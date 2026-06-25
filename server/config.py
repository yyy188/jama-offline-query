"""Cross-platform paths, tunable constants, and env-var overrides.

All filesystem paths are resolved lazily through the functions here so tests can
point everything at a temp dir via JAMA_OFFLINE_DIR. Mirrors the original
jama_offline project's path strategy but centralised in one place.
"""

import os
import sys
import tempfile
from pathlib import Path

# ---- versions / schema ------------------------------------------------------
ENGINE_VERSION = "1.0.0-py"
SCHEMA_VERSION = "5"          # same flattened-items schema as the original tool
VEC_SCHEMA = "2"              # chunked vector index

# ---- paging / concurrency ---------------------------------------------------
PAGE = 50                     # Jama REST maxResults cap
CONCURRENCY_DEFAULT = 16      # measured sweet spot for the big initial sweep
MAX_PROJECTS = 5              # project-name resolution safety gate

# ---- vector config (optional module) ---------------------------------------
EMBED_MODEL = "BAAI/bge-base-en-v1.5"
EMBED_DIM = 768

# ---- GPU embedding deps ----------------------------------------------------
# onnxruntime-gpu version pinned to a CUDA 12.x line. The unpinned "latest"
# (1.27+) defaults to CUDA 13 and silently fails the CUDA EP on CUDA 12 hosts,
# falling back to CPU with no error. 1.20.1 is a verified CUDA 12 release;
# bump only after confirming the new version's CUDA line matches the target host.
ONNXRUNTIME_GPU_VERSION = "1.20.1"
# nvidia-cudnn-cu12 provides cudnn64_9.dll/.so that onnxruntime-gpu's CUDA EP
# loads at provider-factory creation. fastembed does NOT pull this (or torch),
# so without it the CUDA EP fails to register on a fresh machine.
CUDNN_PIP_PKG = "nvidia-cudnn-cu12"
VEC_BATCH = 16
VEC_ITEM_WAVE = 200
CHUNK_CHARS = 1500
CHUNK_OVERLAP = 200
MAX_EMBED_CHARS = 50000
VEC_MAX_DISTANCE = 0.30       # cosine distance ceiling (similarity >= 0.70)
LEG_CANDIDATES = 200          # per-leg candidate depth fed into RRF fusion

# ---- reference data cache ---------------------------------------------------
REF_TTL = 21600               # seconds (6h) for projects/itemtypes cache
TOKEN_TTL = 3300              # seconds; Jama tokens are ~1h, refresh early

# ---- HTTP service -----------------------------------------------------------
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

# ---- files / globs ----------------------------------------------------------
CACHE_GLOB = "jama-proj-*.db"
CACHE_RE = r"^jama-proj-(\d+)\.db$"   # anchored; ignores .vec.db siblings
TMP_PREFIX = ".tmp-"                  # build temp files (cleaned by `cache cleanup`)


# ---- paths ------------------------------------------------------------------
def tmp_root():
    """OS temp dir for transient files (token cache, reference data, probes)."""
    return Path(tempfile.gettempdir())


def user_data_dir():
    """Persistent per-user data dir: caches, vectors, credentials, model.

    Override with JAMA_OFFLINE_DIR. Windows uses LOCALAPPDATA (non-roaming)."""
    if env := os.environ.get("JAMA_OFFLINE_DIR"):
        d = Path(env)
    elif sys.platform == "win32":
        d = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "jama-offline"
    elif sys.platform == "darwin":
        d = Path.home() / "Library" / "Application Support" / "jama-offline"
    else:
        d = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "jama-offline"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path(proj_id):
    """Main SQLite cache path for a project."""
    return user_data_dir() / f"jama-proj-{proj_id}.db"


def vec_db_path(proj_id):
    """Optional vector-index SQLite path (separate file so main stays pure-stdlib)."""
    return user_data_dir() / f"jama-proj-{proj_id}.vec.db"


def creds_file():
    """User-level credential store, independent of the project folder."""
    return user_data_dir() / "credentials.json"


def model_cache_dir():
    """Persistent embedding-model cache dir (NOT the harness temp dir)."""
    d = user_data_dir() / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---- env-driven tunables ----------------------------------------------------
def min_kbps():
    """'Too slow' cutoff (KB/s) for download speed tests. $JAMA_MIN_KBPS override."""
    try:
        return float(os.environ.get("JAMA_MIN_KBPS", "150"))
    except ValueError:
        return 150.0


def delta_limit():
    """Unused for query auto-sync (we don't auto-sync), kept for admin update gating."""
    try:
        return max(0, int(os.environ.get("JAMA_DELTA_LIMIT", "200")))
    except ValueError:
        return 200


def embed_threads():
    """~80% of logical CPUs for embedding, at least 1."""
    return max(1, int((os.cpu_count() or 1) * 0.8))


def embed_force_cpu():
    """Escape hatch: force the embedder to CPU even when a CUDA GPU is present.

    ONNX Runtime's provider list normally auto-selects CUDA when available. Set
    JAMA_EMBED_DEVICE=cpu to override (e.g. a GPU is flaky or you want to compare).
    Only "cpu" is a recognised value — there is no "gpu" override (CUDA is already
    the auto default); any other value (including unset) leaves the [CUDA, CPU]
    chain in place, so a misconfigured CUDA EP silently falls back to CPU."""
    return os.environ.get("JAMA_EMBED_DEVICE", "").lower() == "cpu"


# ---- credential keys --------------------------------------------------------
CRED_KEYS = ("JAMA_BASE", "JAMA_CLIENT_ID", "JAMA_CLIENT_SECRET")

# PyPI / HuggingFace mirrors for the OPTIONAL vector deps + model download.
# China-first by live speed test, international fallback, abort if both slow.
PYPI_MIRRORS = [
    ("tuna-tsinghua", "https://pypi.tuna.tsinghua.edu.cn/simple", True),
    ("aliyun",        "https://mirrors.aliyun.com/pypi/simple",   True),
    ("tencent",       "https://mirrors.cloud.tencent.com/pypi/simple", True),
    ("pypi.org",      "https://pypi.org/simple",                  False),
]
HF_MIRRORS = [
    ("hf-mirror.com",  "https://hf-mirror.com",  True),
    ("huggingface.co", "https://huggingface.co", False),
]
# PyTorch CUDA-12 wheel mirrors. The official download.pytorch.org is
# international-only and routinely times out from China, so China-first mirrors
# are tried first; the official index is the international fallback.
# Verified 2026-06: the dedicated pytorch-wheels/* paths on tuna/sjtu return 404
# (their directory layout differs), but the standard PyPI simple index on
# tuna/aliyun DOES carry torch wheels (HTTP 200, contains torch entries). So we
# use the PyPI simple indexes as the China-first source — same place pip would
# look anyway, just speed-tested and China-prioritised. download.pytorch.org/whl/cu121
# remains the international fallback (it's the only place carrying the GPU/cu121
# variant explicitly, though the PyPI torch wheel also bundles CUDA libs).
TORCH_INDEX_MIRRORS = [
    ("tuna-torch",  "https://pypi.tuna.tsinghua.edu.cn/simple", True),
    ("aliyun-torch","https://mirrors.aliyun.com/pypi/simple",   True),
    ("pytorch-off", "https://download.pytorch.org/whl/cu121",   False),
]
HF_MODEL_REPO = "qdrant/bge-base-en-v1.5-onnx-q"
HF_MODEL_FILE = "model_optimized.onnx"
PROBE_BYTES = 1 << 20
PROBE_TIMEOUT = 12

# ---- scheduled auto-sync (the resident service keeps caches fresh) ---------
SYNC_DEFAULT_INTERVAL = 3600   # default per-project sync period, seconds (1h)
SYNC_MIN_INTERVAL = 300        # floor; configs below this are clamped up (5min)
SYNC_TICK = 30                 # how often the scheduler scans for due projects (s)
SYNC_WORKERS = 2               # max projects synced concurrently by the scheduler
