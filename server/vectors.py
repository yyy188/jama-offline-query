"""OPTIONAL vector / semantic search via fastembed + sqlite-vec.

Fully optional via lazy imports: the core engine (query.py's FTS/LIKE/SQL legs)
imports nothing here unless a semantic query is requested. Semantic search needs
`pip install fastembed sqlite-vec` + a one-time ~210MB model download.

Vectors live in a SEPARATE jama-proj-<id>.vec.db so the main cache stays pure-stdlib
(openable read-only without the extension). The index is CHUNKED: one item -> one or
more overlapping chunks; chunk hits fold back to one row per item at query time.

This module is used by BOTH the query surface (semantic_search / the vector leg of
hybrid_search) and the admin surface (build_vectors / refresh_vectors / ops).
"""

import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

from . import cache, config, filelock

# Pin OpenMP to a single thread BEFORE any onnxruntime/torch import. ONNX Runtime's
# own intra-op threads (config.embed_threads(), set in get_embedder) already drive
# parallelism; letting OpenMP spawn the same count again on top oversubscribes the
# CPU. Setting this at import time (not lazily in get_embedder) matters: once
# onnxruntime/torch is imported the OpenMP runtime is already initialised and a
# later setdefault is a no-op. setdefault respects an explicit user override.
os.environ.setdefault("OMP_NUM_THREADS", "1")


# ---- connect / state --------------------------------------------------------
def _importable():
    """True iff fastembed + sqlite_vec can be imported."""
    import importlib.util
    return all(importlib.util.find_spec(m) for m in ("fastembed", "sqlite_vec"))


def connect(path, create=False):
    """Open a vec DB (loading the sqlite_vec extension). create=True also makes the schema."""
    import sqlite_vec
    con = sqlite3.connect(str(path))
    con.enable_load_extension(True)
    sqlite_vec.load(con)
    con.enable_load_extension(False)
    if create:
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS vec USING vec0("
                    f"chunk_id INTEGER PRIMARY KEY, embedding float[{config.EMBED_DIM}] distance_metric=cosine)")
        con.execute("CREATE TABLE IF NOT EXISTS chunk_map(chunk_id INTEGER PRIMARY KEY, item_id INTEGER)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_chunk_item ON chunk_map(item_id)")
        con.execute("CREATE TABLE IF NOT EXISTS vmeta(key TEXT PRIMARY KEY, value TEXT)")
    return con


def safe_copy_vec(src_path, dst_path):
    """Copy a live vec DB to dst via the online backup API (WAL-safe).

    The vec extension must be loaded into the SOURCE connection so its virtual
    table schema is understood by backup. The destination is created fresh
    (connect() re-creates the schema via IF NOT EXISTS on a normal connection
    afterwards, but backup of an existing source carries its own schema)."""
    src = connect(src_path)
    try:
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()


# keep the old private name for any in-module references during the transition
_safe_copy_vec = safe_copy_vec


def index_state(proj_id):
    """('absent'|'stale'|'ready', meta). 'stale' = built with a different model/dim/schema."""
    p = config.vec_db_path(proj_id)
    if not p.exists():
        return "absent", {}
    try:
        con = sqlite3.connect(f"{Path(p).resolve().as_uri()}?mode=ro", uri=True)
        try:
            m = dict(con.execute("SELECT key,value FROM vmeta").fetchall())
        finally:
            con.close()
    except sqlite3.Error:
        return "absent", {}
    if (m.get("embed_model") != config.EMBED_MODEL or m.get("dim") != str(config.EMBED_DIM)
            or m.get("vec_schema") != config.VEC_SCHEMA):
        return "stale", m
    return "ready", m


def status(proj_id):
    """Human/ops view of the vector index: state + counts + size."""
    state, m = index_state(proj_id)
    p = config.vec_db_path(proj_id)
    out = {"state": state}
    if state != "absent":
        out.update(model=m.get("embed_model"), dim=m.get("dim"),
                   vec_count=m.get("vec_count"), item_count=m.get("item_count"),
                   vec_watermark=(m.get("vec_watermark") or "")[:19],
                   built_at=m.get("built_at"),
                   size_mb=round(p.stat().st_size / 1048576, 2))
    return out


# ---- text composition + chunking -------------------------------------------
def _item_text(name, description, steps):
    """Compose an item's full embeddable text: name, then description, then steps.
    No length cap here — chunking handles long items."""
    n, d, s = (name or "").strip(), (description or "").strip(), (steps or "").strip()
    core = (n + ". " + d) if (n and d) else (n or d)
    if s:
        core = (core + " " + s) if core else s
    return core.strip()


# Recursive chunking separators in priority order (LangChain-style): try to split
# on the most semantic boundary first (blank line), falling back to single newline,
# sentence enders, then space, then hard char cut. This keeps sentences/paragraphs
# intact within a chunk instead of slicing mid-sentence like the old fixed window.
_CHUNK_SEPARATORS = ["\n\n", "\n", "。", ". ", "! ", "? ", "; ", " ", ""]
# A small overlap so consecutive chunks share context. With recursive splitting the
# overlap is in WHOLE sentences (the last sentence(s) of chunk N repeat at the top of
# N+1), which is far more meaningful than the old fixed 200-character window that
# could split a word.
_CHUNK_OVERLAP_SENTS = 1


def _split_recursive(text, separators):
    """Recursively split text on the first separator that produces pieces under
    CHUNK_CHARS; if a piece is still too long, recurse with the next separator.
    Returns a flat list of (possibly short) text pieces, each ideally <= CHUNK_CHARS
    and not split mid-sentence."""
    size = config.CHUNK_CHARS
    if len(text) <= size or not separators:
        return [text]
    sep = separators[0]
    if sep == "":
        # last resort: hard character split
        return [text[i:i + size] for i in range(0, len(text), size)]
    parts = text.split(sep)
    pieces = []
    for p in parts:
        if len(p) <= size:
            pieces.append(p)
        else:
            pieces.extend(_split_recursive(p, separators[1:]))
    # re-join the separator that was removed by split, so pieces read naturally
    return [s for s in pieces if s]


def _merge_with_overlap(pieces):
    """Greedily merge pieces into chunks <= CHUNK_CHARS, with a sentence-level
    overlap: the last sentence of the previous chunk is prepended to the next.

    Reliable over weird text (tables/Q&A with no clear sentence ends): if a
    single piece already exceeds CHUNK_CHARS it's emitted alone (the recursive
    splitter already tried its best). Overlap is added only when it fits."""
    size = config.CHUNK_CHARS
    chunks = []
    cur = ""          # accumulated chunk text so far
    overlap_carry = ""  # last sentence to carry into the next chunk
    for p in pieces:
        p = p.strip()
        if not p:
            continue
        candidate = (cur + " " + p).strip() if cur else p
        if len(candidate) <= size:
            cur = candidate
            continue
        # candidate too long — flush cur (if any) and start fresh
        if cur:
            chunks.append(cur)
            overlap_carry = _last_sentences(cur, _CHUNK_OVERLAP_SENTS)
        # start the new chunk: overlap carry + this piece
        if overlap_carry and len(overlap_carry) + 1 + len(p) <= size:
            cur = (overlap_carry + " " + p).strip()
        else:
            cur = p  # piece alone (may itself exceed size — emit as-is)
    if cur:
        chunks.append(cur)
    return chunks


def _last_sentences(text, n):
    """Return the last n sentence(s) of text (by '. ' / '。' / newline), or the
    whole thing if it has < n sentences. Used for chunk overlap."""
    if not text:
        return ""
    import re
    sents = re.split(r'(?<=[.。!?\n])\s+', text.strip())
    sents = [s for s in sents if s.strip()]
    if len(sents) <= n:
        return text.strip()
    return " ".join(sents[-n:]).strip()


def _chunk_text(text):
    """Recursive character chunking: split on semantic boundaries (paragraph >
    newline > sentence > word) so chunks never break mid-sentence, then merge
    into CHUNK_CHARS-sized chunks with sentence-level overlap. Replaces the old
    fixed 1500-char sliding window that sliced sentences in half."""
    t = (text or "").strip()
    if not t:
        return []
    if len(t) <= config.CHUNK_CHARS:
        return [t]
    pieces = _split_recursive(t, _CHUNK_SEPARATORS)
    return _merge_with_overlap(pieces)


def item_chunks(name, description, steps):
    """Compose (name+description+steps) then chunk. MAX_EMBED_CHARS caps
    pathological items. Each chunk is PREFIXED with the item name so a chunk from
    the middle of a long description still carries the item's identity — without
    this, the 2nd+ chunks of a long CR lose the project name and become hard to
    recall by name-based queries."""
    body = _item_text(name, description, steps)[:config.MAX_EMBED_CHARS]
    chunks = _chunk_text(body)
    n = (name or "").strip()
    if not n:
        return chunks
    # prefix every chunk with the name (the first chunk already starts with name
    # via _item_text; only inject into chunks that DON'T already lead with it).
    # Strip a trailing sentence-ender from the name so we don't get "Name.. text".
    name_prefix = n.rstrip(".。!?！？") + ". "
    out = []
    for c in chunks:
        if c.startswith(n):
            out.append(c)
        else:
            out.append(name_prefix + c)
    return out


def _chunk_units(rows, start=0):
    """Expand item rows into per-chunk embedding units. Returns (chunk_ids, item_ids, texts)
    with chunk_id a contiguous sequence beginning at start+1."""
    chunk_ids, item_ids, texts = [], [], []
    cid = start
    for r in rows:
        chunks = item_chunks(r["name"], r["description"], r["stepsText"]) or [(r["name"] or "")]
        for c in chunks:
            cid += 1
            chunk_ids.append(cid)
            item_ids.append(r["id"])
            texts.append(c)
    return chunk_ids, item_ids, texts


def _lensort(chunk_ids, item_ids, texts):
    """Reorder by ascending text length so each fastembed batch is length-homogeneous
    (it pads to the longest member). chunk<->item<->text alignment preserved."""
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    return ([chunk_ids[i] for i in order], [item_ids[i] for i in order], [texts[i] for i in order])


# ---- model + deps (lazy; China-first mirror download) ---------------------
_embedder = None
_embedder_device = None   # "gpu" | "cpu" | None (reported after first load; not a decision input)
_embedder_warmup_error = None  # if the warmup embed failed, its str(exc); surfaced by doctor
_vectors_ready = False
_singleton_lock = threading.Lock()


def deps_importable():
    return _importable()


def model_cached():
    """True if the embedding model's ONNX weights are already in the cache."""
    try:
        for d in config.model_cache_dir().glob("models--*bge-base-en-v1.5*"):
            if any(d.rglob(config.HF_MODEL_FILE)):
                return True
    except OSError:
        pass
    return False


def model_status():
    """Ops view: deps importable, model downloaded, size, path."""
    p = config.model_cache_dir()
    size_mb = 0.0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file():
                    size_mb += f.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return {"deps_importable": deps_importable(),
            "model_cached": model_cached(),
            "model": config.EMBED_MODEL, "dim": config.EMBED_DIM,
            "size_mb": round(size_mb / 1048576, 2), "path": str(p)}


# A complete bge-base-en-v1.5 ONNX is ~208MB; below this the download is
# incomplete (interrupted mid-fetch). 100MB cleanly separates it from the
# smaller bge-small variant (~66MB) which is NOT the configured model.
_MODEL_MIN_BYTES = 100 * 1024 * 1024


def model_state():
    """Coarse model-download state from the filesystem alone (no job lookup, no
    model load): "absent" | "incomplete" | "ready".

    "downloading" is NOT detected here — it requires checking the job queue
    (jobs imports vectors, so vectors can't import jobs without a cycle). The
    HTTP layer overlays it: a running model-download job flips ready/absent ->
    "downloading" for display. This function stays a pure, cheap FS probe."""
    d = config.model_cache_dir()
    try:
        dirs = list(d.glob("models--*bge-base-en-v1.5*"))
    except OSError:
        return "absent"
    if not dirs:
        return "absent"
    onnx = None
    for md in dirs:
        for f in md.rglob(config.HF_MODEL_FILE):
            onnx = f
            break
        if onnx:
            break
    if onnx is None:
        return "incomplete"  # dir present but the weight is gone (interrupted)
    try:
        if onnx.stat().st_size < _MODEL_MIN_BYTES:
            return "incomplete"  # weight too small (partial download)
    except OSError:
        return "incomplete"
    return "ready" if _importable() else "incomplete"


def vector_capability():
    """Can this host generate vectors RIGHT NOW, and why/why-not.

    A read-only aggregate (no model load — that's ~210MB + seconds) of: deps
    importable, model state, and any recorded warmup failure. `device` is the
    actually-loaded embedder's device if known, else a prediction from the GPU
    diagnostic. `capable` is True iff deps + a ready model are present and no
    warmup has failed (a not-yet-loaded embedder with deps+model ready counts
    as capable — the first embed triggers the real load)."""
    deps = _importable()
    mstate = model_state()
    gpu = gpu_diagnostic()
    warmup = _embedder_warmup_error
    capable = bool(deps and mstate == "ready" and not warmup)
    reasons = []
    if not deps:
        reasons.append("向量依赖未安装 (fastembed/sqlite-vec/onnxruntime)")
    if mstate != "ready":
        reasons.append(f"模型未就绪: {mstate}")
    if warmup:
        reasons.append(f"加载预热失败: {warmup[:120]}")
    device = _embedder_device or ("gpu" if gpu.get("nvidia_gpu") and gpu.get("cuda_ep_available") else "cpu")
    return {
        "capable": capable, "device": device,
        "device_confirmed": _embedder_device is not None,
        "gpu_available": bool(gpu.get("nvidia_gpu")), "gpu_name": gpu.get("gpu_name"),
        "cuda_ep_available": bool(gpu.get("cuda_ep_available")),
        "forced_cpu": config.embed_force_cpu(), "model_state": mstate,
        "deps_importable": deps, "warmup_error": warmup, "reasons": reasons,
    }


# short-lived cache so /api/health polling doesn't fork nvidia-smi + import
# torch on every request. doctor passes force=True for a fresh read. 30s is a
# trade-off: short enough that a post-load device flip (None -> gpu|cpu) shows up
# in the next poll, long enough to spare the hot health endpoint.
_gpu_diag_cache = {"t": 0.0, "data": None}
_GPU_DIAG_TTL = 30.0


def gpu_diagnostic(force=False):
    """Diagnose the GPU embedding setup so a fresh-machine problem isn't silent.

    Returns a dict the doctor and /api/health surface to the operator. The key
    insight it catches: a CUDA GPU IS present but the embedder reports 'cpu' —
    which means the CUDA EP failed to register (wrong onnxruntime-gpu CUDA line,
    missing cuDNN, etc.). Without this check the user sees 'cpu' and assumes the
    machine has no GPU, when really a dep is misconfigured.

    Results are cached for _GPU_DIAG_TTL seconds: torch import + nvidia-smi are
    too costly to run on every health poll. Pass force=True for a fresh read
    (doctor does this after loading the embedder so its verdict is current).

    Fields:
      nvidia_gpu (bool): an NVIDIA CUDA-capable GPU is detected
      gpu_name (str|None): device name if detected
      cuda_ep_available (bool): onnxruntime reports CUDAExecutionProvider
      embed_device (str|None): 'gpu'|'cpu' if embedder loaded, else None
      forced_cpu (bool): JAMA_EMBED_DEVICE=cpu override is active
      warmup_error (str|None): the warmup embed's failure reason, if any
      status (str): 'ok'|'warn'|'fail' — 'warn' = GPU present but running cpu
      hint (str|None): actionable cause for any non-ok status"""
    if not force:
        cached = _gpu_diag_cache["data"]
        if cached is not None and time.time() - _gpu_diag_cache["t"] < _GPU_DIAG_TTL:
            return dict(cached)  # copy: callers may mutate, cache must stay pristine
    import importlib.util
    out = {"nvidia_gpu": False, "gpu_name": None, "cuda_ep_available": False,
           "embed_device": _embedder_device, "forced_cpu": config.embed_force_cpu(),
           "warmup_error": _embedder_warmup_error, "status": "ok", "hint": None}
    # detect NVIDIA GPU via torch (already a dep candidate) — fall back to nvidia-smi
    try:
        if importlib.util.find_spec("torch"):
            import torch
            if torch.cuda.is_available():
                out["nvidia_gpu"] = True
                out["gpu_name"] = torch.cuda.get_device_name(0)
    except Exception:
        pass
    if not out["nvidia_gpu"]:
        name = _nvidia_gpu_name()
        if name:
            out["nvidia_gpu"] = True
            out["gpu_name"] = name
    # onnxruntime CUDA EP availability
    try:
        if importlib.util.find_spec("onnxruntime"):
            import onnxruntime as ort
            out["cuda_ep_available"] = "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception:
        pass
    # is torch present? (Windows: required for onnxruntime CUDA EP to actually activate)
    try:
        out["torch_present"] = bool(importlib.util.find_spec("torch"))
    except Exception:
        out["torch_present"] = False
    # verdict
    if out["forced_cpu"] and out["nvidia_gpu"]:
        out["status"] = "warn"
        out["hint"] = "GPU present but JAMA_EMBED_DEVICE=cpu forces CPU; unset to use GPU"
    elif out["nvidia_gpu"] and out["embed_device"] is None:
        # embedder not yet loaded (no build/query has triggered get_embedder). We
        # can't tell yet whether CUDA will activate — surface this instead of a
        # false "ok", otherwise a fresh machine looks healthy right up until the
        # first slow CPU embed reveals the CUDA EP never registered.
        out["status"] = "warn"
        out["hint"] = ("GPU detected but embedder not loaded yet — device unknown. "
                       "Trigger a build/query to load the embedder, then re-check; "
                       "a misconfigured CUDA EP would otherwise stay silent.")
    elif out["nvidia_gpu"] and out["embed_device"] == "cpu":
        out["status"] = "warn"
        if not out["cuda_ep_available"]:
            out["hint"] = (f"GPU detected ({out['gpu_name']}) but onnxruntime has no "
                           f"CUDAExecutionProvider — onnxruntime-gpu=={config.ONNXRUNTIME_GPU_VERSION} "
                           f"may be missing or its CUDA line doesn't match the driver. "
                           f"Re-run: python -m server admin doctor")
        elif not out["torch_present"] and sys.platform == "win32":
            out["hint"] = (f"GPU detected ({out['gpu_name']}) but torch is not installed. "
                           f"On Windows, onnxruntime's CUDA EP activates only after torch is "
                           f"imported (its import-time DLL setup). Install a CUDA-12 torch wheel: "
                           f"pip install torch --index-url https://download.pytorch.org/whl/cu121")
        elif out["warmup_error"]:
            out["hint"] = (f"GPU detected and CUDA EP listed, but warmup failed: "
                           f"{out['warmup_error']}. Likely cuDNN missing — ensure "
                           f"{config.CUDNN_PIP_PKG} is installed.")
        else:
            out["hint"] = (f"GPU detected ({out['gpu_name']}) but embedder runs on CPU. "
                           f"CUDA EP may have failed to load at runtime (cuDNN/cuBLAS DLL).")
    _gpu_diag_cache["t"] = time.time()
    _gpu_diag_cache["data"] = dict(out)
    return out


def _probe_kbps(url, sample=config.PROBE_BYTES, timeout=config.PROBE_TIMEOUT):
    """Download up to `sample` bytes from url and return throughput in KB/s, or None."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "jama-query/1.0",
                                                   "Range": f"bytes=0-{sample - 1}"})
        t0 = time.time()
        got = 0
        with urllib.request.urlopen(req, timeout=timeout) as r:
            while got < sample and time.time() - t0 <= timeout:
                chunk = r.read(65536)
                if not chunk:
                    break
                got += len(chunk)
        el = time.time() - t0
        if got <= 0 or el <= 0:
            return None
        return (got / 1024.0) / el
    except Exception:
        return None


class DownloadUnavailable(RuntimeError):
    """All download sources (China-first then international) are unreachable OR
    too slow. Raised so callers can surface a clear 网络异常 message to the user
    instead of a generic pip error. Carries the probe details for diagnostics."""


def choose_mirror(candidates, probe_url, what):
    """Pick a download source by live speed test. China-first, international fallback.

    Returns the (label, base) of the first mirror meeting config.min_kbps(), or
    None if none is fast enough. Probes in listed order (callers put China-first),
    so a fast China mirror short-circuits before the international fallback.

    NEVER raises: a probe failure just means that source is skipped. Callers that
    need to abort on "all sources unusable" check the None return and raise
    DownloadUnavailable with a Chinese network-error message."""
    need = config.min_kbps()
    for label, base, is_cn in candidates:
        kbps = _probe_kbps(probe_url(base))
        if kbps is None:
            continue
        if kbps >= need:
            return label, base
    return None


def _require_mirror_or_abort(candidates, probe_url, what, env_hint):
    """choose_mirror wrapper that raises DownloadUnavailable (Chinese message) when
    no mirror is fast enough, distinguishing 'all unreachable' from 'all too slow'
    so the user knows whether it's a DNS/connection problem or a bandwidth one.

    Probes China-first; returns on the FIRST fast-enough mirror (no point probing
    the rest once we have a good source). Only when every candidate fails do we
    build the full diagnostic list for the abort message."""
    need = config.min_kbps()
    tried = []
    any_reachable = False
    for label, base, _ in candidates:
        kbps = _probe_kbps(probe_url(base))
        if kbps is None:
            tried.append(f"{label}: 连接失败")
            continue
        any_reachable = True
        if kbps >= need:
            return label, base  # first fast mirror wins; skip the rest
        tried.append(f"{label}: {kbps:.0f} KB/s")
    detail = "所有源都太慢（均低于 %.0f KB/s）" % need if any_reachable else "所有源都无法连接"
    raise DownloadUnavailable(
        f"网络异常：下载{what}失败 — {detail}。已尝试：{'; '.join(tried)}。"
        f"请检查网络/VPN，或设置 {env_hint} 指定可用源，"
        f"或降低 JAMA_MIN_KBPS 阈值后重试。")


def _choose_torch_index():
    """Pick a PyTorch cu121 wheel index by speed test, China-first.

    Returns the index URL (for pip --index-url), or None if none is fast enough.
    torch is a GPU-only accelerator (CPU-only hosts skip it entirely), so a None
    return is non-fatal — the caller reports that GPU will fall back to CPU but
    does NOT abort the whole install."""
    def probe(base):
        # probe a smallish file path under the index; 404 is fine, we only need
        # the connect+TTFB throughput, but a real (Range) GET of the index root
        # gives a more honest bandwidth sample. Fall back to the index base.
        return f"{base}/torch/"
    chosen = choose_mirror(config.TORCH_INDEX_MIRRORS, probe, "torch wheel index")
    return chosen[1] if chosen else None


def _nvidia_gpu_name():
    """First NVIDIA GPU name via nvidia-smi, or None if nvidia-smi is absent or
    fails. Never raises. Shared by gpu_diagnostic (reporting) and
    _detect_nvidia_gpu (install_deps torch decision) so the nvidia-smi probe
    lives in exactly one place."""
    try:
        import subprocess
        r = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return None


def _detect_nvidia_gpu():
    """True if an NVIDIA CUDA-capable GPU is present (nvidia-smi works). Used by
    install_deps to decide whether to pull torch (Windows GPU EP needs it)."""
    return _nvidia_gpu_name() is not None


def _run_pip(packages, index_url=None, no_deps=False):
    """Run a pip install, returning (ok, output). Never raises: callers decide
    whether an install failure is fatal. Centralised so every pip call streams
    stderr the same way and uses --disable-pip-version-check consistently."""
    import subprocess, sys
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    if index_url:
        cmd += ["--index-url", index_url]
    if no_deps:
        cmd.append("--no-deps")
    cmd += packages
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode == 0, (r.stdout or "") + (r.stderr or "")


def _install_torch():
    """Install the CUDA-12 torch wheel (Windows GPU only). China-first mirror,
    international fallback, speed-tested — same policy as the rest of the install.

    torch is a GPU ACCELERATOR: its absence degrades the embedder to CPU but does
    NOT break core functionality. So a download failure is reported clearly to the
    user (Chinese message) and propagated as DownloadUnavailable ONLY when no
    mirror is fast enough — but the caller catches that, logs it, and continues,
    because falling back to CPU is an acceptable degraded mode. pip-level failures
    (wheel incompatible, etc.) are also reported but non-fatal."""
    import sys
    index = _choose_torch_index()
    if index is None:
        raise DownloadUnavailable(
            f"网络异常：下载 torch（GPU 加速依赖）失败 — 所有 PyTorch 镜像源都无法连接或太慢。"
            f"GPU 将降级为 CPU 运行，语义搜索仍可用但较慢。"
            f"请检查网络/VPN，或手动安装："
            f"pip install torch --index-url https://download.pytorch.org/whl/cu121")
    ok, out = _run_pip(["torch"], index_url=index)
    if not ok:
        raise RuntimeError(
            f"torch 安装失败（GPU 将降级为 CPU，语义搜索仍可用但较慢）。"
            f"镜像：{index}。pip 输出：{out[-400:]}")


def install_deps():
    """pip install the vector/embedding stack so a FRESH machine ends up GPU-ready.

    The tricky part: fastembed declares a dependency on the pure-CPU `onnxruntime`
    package (NOT `onnxruntime-gpu`). If we let pip resolve it normally, it pulls
    `onnxruntime` (CPU) which installs the same `onnxruntime/` module dir and
    clobbers `onnxruntime-gpu` — so the CUDA provider silently disappears and we
    fall back to CPU with no error.

    Fix: install fastembed WITHOUT deps, then explicitly install exactly the deps
    we want: onnxruntime-gpu (pinned to a CUDA-12 line) + nvidia-cudnn-cu12 (the
    cuDNN 9 DLLs the CUDA EP loads; neither fastembed nor onnxruntime-gpu pulls
    it) + fastembed's other (non-onnxruntime) runtime deps. sqlite-vec too.

    One install works on CPU-only AND CUDA hosts: onnxruntime-gpu bundles both
    CPUExecutionProvider and CUDAExecutionProvider; get_embedder()'s provider
    list picks whichever actually loads.

    Download policy (per project rule): EVERY download is China-first, then
    international, speed-tested before use; if all sources are slow/unreachable,
    abort with a Chinese 网络异常 message. The sole exception is torch, a GPU
    accelerator whose failure degrades to CPU (reported, not fatal)."""
    import subprocess, sys
    # remove any conflicting pure-CPU onnxruntime first (-gpu supersedes it)
    subprocess.run([sys.executable, "-m", "pip", "uninstall", "-y",
                    "onnxruntime", "onnxruntime-gpu"], capture_output=True)

    ort_gpu = f"onnxruntime-gpu=={config.ONNXRUNTIME_GPU_VERSION}"
    # fastembed's runtime deps EXCEPT onnxruntime (we provide onnxruntime-gpu instead)
    fb_deps = ["huggingface-hub>=0.20,<2.0", "loguru>=0.7.2,<0.8.0",
               "mmh3>=4.1.0,<6.0.0", "pillow>=10.3.0,<13.0.0",
               "py-rust-stemmers>=0.1.0,<0.2.0", "requests>=2.31,<3.0",
               "tokenizers>=0.15,<1.0", "tqdm>=4.66,<5.0"]
    # CUDA support libs for onnxruntime's CUDA EP: cuDNN 9 + cuBLAS 12 + cudart 12.
    # Neither fastembed nor onnxruntime-gpu pulls these; without them the CUDA EP
    # silently fails to register on a fresh machine and falls back to CPU.
    cuda_libs = [config.CUDNN_PIP_PKG, "nvidia-cublas-cu12", "nvidia-cuda-runtime-cu12"]
    # On Windows, onnxruntime's CUDA EP additionally requires torch to be imported
    # (torch's import-time DLL setup is what makes the EP actually activate — verified
    # in a clean venv). So if an NVIDIA GPU is detected, install a CUDA-12 torch wheel
    # too. On CPU-only hosts torch is skipped (saves ~2.5GB).
    want_torch = sys.platform == "win32" and _detect_nvidia_gpu()

    # PyPI mirror: China-first, speed-tested, abort with Chinese message if all slow.
    # A user-set PIP_INDEX_URL is honoured as the FIRST candidate (they set it because
    # they know their network — e.g. an internal mirror), but it is STILL speed-tested:
    # a slow user-configured source is no better than a slow default one, and silently
    # using it would violate the "speed-test every download" rule.
    candidates = list(config.PYPI_MIRRORS)
    user_idx = os.environ.get("PIP_INDEX_URL")
    if user_idx:
        candidates.insert(0, ("user-pip-index", user_idx.rstrip("/"), False))
    chosen = _require_mirror_or_abort(
        candidates, lambda b: f"{b}/numpy/", "pip 依赖",
        env_hint="PIP_INDEX_URL")
    order = [chosen]
    intl = config.PYPI_MIRRORS[-1]
    if chosen[1] != intl[1]:
        order.append(intl)
    last = ""
    for label, base in order:
        # two separate install commands: --no-deps is a GLOBAL flag in pip, so it must
        # NOT share a command with the packages whose transitive deps we DO want
        # (onnxruntime-gpu needs sympy/flatbuffers; nvidia-cudnn-cu12 pulls
        # nvidia-cuda-nvrtc-cu12; numpy is needed by fastembed at runtime, etc.).
        # cmd 1: fastembed alone, no deps (so it does NOT drag in pure-CPU onnxruntime)
        ok1, out1 = _run_pip(["fastembed"], index_url=base, no_deps=True)
        if not ok1:
            last = out1
            continue
        # cmd 2: the rest with normal dep resolution (numpy, sympy, nvrtc, ...)
        ok2, out2 = _run_pip(["sqlite-vec", ort_gpu] + cuda_libs + fb_deps, index_url=base)
        if ok2:
            # torch (Windows GPU only): China-first speed-tested mirror, international
            # fallback. Non-fatal on failure — it's an accelerator, CPU fallback works.
            # Reported clearly so the user knows GPU is off, not silently swallowed.
            if want_torch:
                try:
                    _install_torch()
                except DownloadUnavailable as e:
                    sys.stderr.write(f"[vectors] {e}\n"); sys.stderr.flush()
                except RuntimeError as e:
                    sys.stderr.write(f"[vectors] {e}\n"); sys.stderr.flush()
            return
        last = out2
    # All PyPI mirrors failed at the pip level (not the speed test — that already
    # aborted above). Surface a Chinese message with the last pip output.
    raise DownloadUnavailable(
        f"网络异常：pip 依赖安装失败（国内与国际源均安装失败）。"
        f"请检查网络/VPN后重试。最后输出：\n{last[-600:]}")


def ensure_vectors():
    """Vectors are REQUIRED for semantic search — no graceful degradation. Auto
    `pip install` once if absent. Exits only if install fails."""
    global _vectors_ready
    if _vectors_ready:
        return
    with _singleton_lock:
        if _vectors_ready:  # double-check after acquiring the lock
            return
        if _importable():
            _vectors_ready = True
            return
        install_deps()
        import importlib
        importlib.invalidate_caches()
        if not _importable():
            raise RuntimeError("vector deps still unavailable after install")
        _vectors_ready = True


def _configure_hf_endpoint():
    """Point huggingface_hub at a China mirror (speed-tested) before fastembed import.
    No-op when HF_ENDPOINT is set or the model is already cached. Aborts with a
    Chinese 网络异常 message if no HF mirror (China-first then international) is
    fast enough — the model is required for semantic search, no graceful degrade."""
    if os.environ.get("HF_ENDPOINT") or model_cached():
        return
    probe = lambda base: f"{base}/{config.HF_MODEL_REPO}/resolve/main/{config.HF_MODEL_FILE}"
    chosen = _require_mirror_or_abort(
        config.HF_MIRRORS, probe, "嵌入模型",
        env_hint="HF_ENDPOINT")
    os.environ["HF_ENDPOINT"] = chosen[1]


def get_embedder():
    """Lazy singleton TextEmbedding pinned to a persistent cache dir.

    One code path for CPU and GPU: ONNX Runtime's provider priority list picks
    CUDAExecutionProvider when the host has a CUDA-capable GPU + driver, and
    silently falls back to CPUExecutionProvider otherwise — no Python-side branch.
    Set JAMA_EMBED_DEVICE=cpu to force CPU (escape hatch for a misbehaving GPU).

    Double-checked locking so concurrent first callers don't each load the ~210MB model."""
    global _embedder, _embedder_device, _embedder_warmup_error
    if _embedder is None:
        with _singleton_lock:
            if _embedder is None:  # double-check
                _configure_hf_endpoint()
                _ensure_cuda_libs()  # put cuDNN/cublas DLLs on PATH + import torch before onnxruntime
                from fastembed import TextEmbedding
                providers = (["CPUExecutionProvider"]
                             if config.embed_force_cpu()
                             else ["CUDAExecutionProvider", "CPUExecutionProvider"])
                _embedder = TextEmbedding(model_name=config.EMBED_MODEL,
                                          threads=config.embed_threads(),
                                          cache_dir=str(config.model_cache_dir()),
                                          providers=providers)
                # fastembed lazily creates its ONNX session on first embed(); trigger a
                # 1-token warmup so the session exists and _embedder_on_cuda() can read
                # the actually-registered providers (a CUDA EP that failed to load is
                # absent from get_providers(), so this is an accurate GPU check).
                try:
                    next(_embedder.embed(["warmup"], batch_size=1))
                    _embedder_warmup_error = None
                except Exception as e:
                    # Warmup is best-effort: the real embed path has its own error
                    # handling. But RECORD the failure so doctor/health can tell the
                    # user WHY (model download in progress, cuDNN mismatch, etc.)
                    # instead of silently reporting "cpu" with no explanation.
                    _embedder_warmup_error = f"{type(e).__name__}: {str(e)[:200]}"
                    sys.stderr.write(f"[vectors] warmup failed ({_embedder_warmup_error}); "
                                     f"will retry on first real embed\n")
                    sys.stderr.flush()
                _embedder_device = "gpu" if _embedder_on_cuda() else "cpu"
                sys.stderr.write(f"[vectors] embedder on {_embedder_device} "
                                 f"({'forced' if config.embed_force_cpu() else 'auto'})\n")
                sys.stderr.flush()
    return _embedder


def _preload_cuda_libs(lib_dirs):
    """Best-effort dlopen of the CUDA EP's shared libs (Linux) into the global
    symbol namespace so onnxruntime's later dlopen resolves their cross-deps.

    glibc's ld.so caches LD_LIBRARY_PATH at process start, so a runtime
    assignment to LD_LIBRARY_PATH is unreliable for dlopen calls made later in
    the same process. Preloading the libs with ctypes (RTLD_GLOBAL) puts their
    symbols where a subsequent dlopen("libcudnn.so*") can find them. cuDNN pulls
    in cuBLAS/cublasLt at load time, so order matters: cudart -> cublas ->
    cublasLt -> cudnn.

    Never raises: a miss just leaves the EP on CPU (gpu_diagnostic reports it)."""
    try:
        import ctypes
        mode = ctypes.RTLD_GLOBAL
    except (ImportError, AttributeError):
        return  # non-POSIX or no RTLD_GLOBAL; nothing we can do portably
    want = ("libcudart.so", "libcublas.so", "libcublasLt.so", "libcudnn.so")
    for prefix in want:
        for d in lib_dirs:
            try:
                if not os.path.isdir(d):
                    continue
                for fn in sorted(os.listdir(d)):
                    if fn.startswith(prefix):
                        try:
                            ctypes.CDLL(os.path.join(d, fn), mode=mode)
                        except OSError:
                            pass
                        break  # one match per prefix per dir is enough
            except OSError:
                continue


def _ensure_cuda_libs():
    """Make onnxruntime's CUDA provider findable by putting the cuDNN/cuBLAS/cudart
    DLLs on the loader search path BEFORE onnxruntime is imported.

    onnxruntime-gpu's CUDAExecutionProvider loads cudnn64_9.dll + cublas64_12.dll +
    cudart64_12.dll at provider-factory creation time. None of fastembed /
    onnxruntime-gpu pulls these as deps, so on a fresh machine the CUDA EP silently
    fails to register and ONNX Runtime falls back to CPU with no error.

    Sources added to the loader path:
      1. EVERY nvidia-* pip package's lib/bin dir under site-packages (nvidia-cudnn-cu12,
         nvidia-cublas-cu12, nvidia-cuda-runtime-cu12, ...) — install_deps installs them.
         We scan the whole nvidia/ namespace rather than hardcoding names, so future
         onnxruntime versions needing another nvidia lib need no code change.
      2. torch's lib dir (torch cu12 wheels bundle all of cuDNN+cuBLAS+cudart) — a
         fallback for environments that already have torch installed.

    Platform-correct: Windows adds to PATH (DLL search), POSIX adds to
    LD_LIBRARY_PATH (.so search) — PATH is ignored by the ELF loader.

    No-op (and never raises) when neither source exists — the provider list still
    works, it just stays on CPU. Never raises: loader-path manipulation must not
    break the embed path."""
    if config.embed_force_cpu():
        return  # forced CPU; no point touching the loader path
    lib_dirs = []
    torch_imported = False
    # source 1: all nvidia-* pip packages (scan the namespace, don't hardcode names)
    lib_dirs.extend(_all_nvidia_pip_lib_dirs())
    # source 2: torch's bundled cuDNN/cuBLAS/cudart (fallback for torch envs).
    # Importing torch here also has a critical side effect on Windows (see below).
    try:
        import importlib.util
        if importlib.util.find_spec("torch"):
            import torch
            torch_imported = True
            tlib = os.path.join(os.path.dirname(torch.__file__), "lib")
            if os.path.isdir(tlib):
                lib_dirs.append(tlib)
    except Exception:
        pass
    if not lib_dirs:
        return
    if sys.platform == "win32":
        # Python 3.8+ no longer searches PATH for dependency DLLs; register each
        # dir explicitly with add_dll_directory so onnxruntime's CUDA EP can load
        # cudnn64_9.dll / cublas64_12.dll / cudart64_12.dll. PATH is still set too
        # (harmless, and helps any subprocess that shells out).
        for d in lib_dirs:
            try:
                os.add_dll_directory(d)
            except (OSError, AttributeError):
                pass  # AttributeError on <3.8; missing dir -> OSError. Never fatal.
        key = "PATH"
    else:
        # On Linux, glibc's ld.so caches LD_LIBRARY_PATH at process start, so a
        # runtime assignment is unreliable for later dlopen. Preload the CUDA EP's
        # shared libs into the global symbol namespace with ctypes so onnxruntime's
        # dlopen("libcudnn.so*") resolves. Best-effort: a miss leaves the EP on CPU.
        _preload_cuda_libs(lib_dirs)
        key = "LD_LIBRARY_PATH"
    cur = os.environ.get(key, "")
    added = [d for d in lib_dirs if d not in cur]
    if added:
        os.environ[key] = os.pathsep.join(added) + (os.pathsep + cur if cur else "")
    # Empirically (verified in a clean venv): on Windows, onnxruntime-gpu's CUDA EP
    # activates ONLY if torch has been imported in the process. torch's import-time
    # _load_global_deps() + CUDA init registers the cuDNN/cuBLAS/cudart DLLs in a way
    # PATH/add_dll_directory alone does NOT. The import above already triggered this;
    # on Windows additionally call torch.cuda.init() to fully establish the CUDA
    # context before onnxruntime creates its provider. On Linux the preloaded nvidia-*
    # .so libs are sufficient; torch is not required there, and the init call below is
    # harmless if present.
    if torch_imported and sys.platform == "win32":
        try:
            if torch.cuda.is_available():
                torch.cuda.init()
        except Exception:
            pass  # best-effort; never let CUDA init break the embed path


def _all_nvidia_pip_lib_dirs():
    """Return the lib/bin dirs of every installed nvidia-* pip package.

    nvidia-cudnn-cu12 etc. install as a PEP 420 namespace package `nvidia` with
    subpackages nvidia/cudnn, nvidia/cublas, nvidia/cuda_runtime, ... each holding
    its shared libs under lib/ (Linux) or bin/ (Windows). We scan the nvidia/
    namespace path and collect every subdir that has libs, rather than hardcoding
    package names — robust to onnxruntime needing a new nvidia lib later."""
    dirs = []
    try:
        import importlib
        nvidia = importlib.import_module("nvidia")
        bases = list(getattr(nvidia, "__path__", []) or [])
        for base in bases:
            if not os.path.isdir(base):
                continue
            for sub in os.listdir(base):
                pkg = os.path.join(base, sub)
                for libsub in ("lib", "bin"):
                    cand = os.path.join(pkg, libsub)
                    if os.path.isdir(cand):
                        dirs.append(cand)
    except Exception:
        pass
    return dirs


def _embedder_on_cuda():
    """Report whether the loaded embedder has the CUDA provider registered.

    Read-only: used only for logging/health reporting, NOT for any device decision
    (the provider list + ONNX Runtime already handle selection). Returns False
    before the embedder is loaded or if the CUDA EP didn't register.

    fastembed 0.8 lazily creates its ONNX session on first embed(), and stores it
    nested inside a worker object, so we walk the model's attributes to find the
    InferenceSession, then check whether CUDAExecutionProvider is among its
    registered providers (a provider that failed to load is NOT listed)."""
    if _embedder is None:
        return False
    try:
        import onnxruntime as ort
        sess = _find_onnx_session(getattr(_embedder, "model", None))
        if sess is None:
            return False  # not yet created (no embed call) -> report cpu conservatively
        return "CUDAExecutionProvider" in sess.get_providers()
    except Exception:
        return False


def _find_onnx_session(obj, depth=0, seen=None):
    """Recursively locate an onnxruntime InferenceSession inside fastembed's model
    object graph (it's nested in a lazily-created worker). Bounded depth + a seen
    set guard against cycles. Returns the session or None."""
    if seen is None:
        seen = set()
    if id(obj) in seen or depth > 4:
        return None
    seen.add(id(obj))
    try:
        import onnxruntime as ort
        if isinstance(obj, ort.InferenceSession):
            return obj
    except Exception:
        return None
    if hasattr(obj, "__dict__"):
        for v in vars(obj).values():
            if isinstance(v, (str, int, float, bytes, type(None))):
                continue
            if isinstance(v, dict):
                for vv in v.values():
                    s = _find_onnx_session(vv, depth + 1, seen)
                    if s is not None:
                        return s
                continue
            s = _find_onnx_session(v, depth + 1, seen)
            if s is not None:
                return s
    return None


def embed_corpus(texts):
    """Embed texts; returns list of float32 vectors (order preserved)."""
    emb = get_embedder()
    out = []
    for v in emb.embed(texts, batch_size=config.VEC_BATCH):
        out.append(v.astype("float32"))
    return out


# ---- build / refresh (streamed, bounded memory) ---------------------------
def _batches(seq, n=config.VEC_ITEM_WAVE):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _unique_tmp(p, ext):
    """A unique sibling temp path for an atomic build+swap (PID + counter)."""
    import os
    seq = int(getattr(_unique_tmp, "_seq", 0)) + 1
    _unique_tmp._seq = seq
    return p.with_name(f"{config.TMP_PREFIX}{p.stem}-{os.getpid()}-{seq}.{ext}")


def _atomic_swap(tmp, dest, retries=16, base_delay=0.1, max_delay=1.0):
    """os.replace with retry/backoff. On Windows a concurrent reader (a vector KNN
    query) can briefly hold dest (EACCES); retry so the swap usually wins once the
    short-lived read connection closes. 16 retries over ~20s covers any realistic
    read connection lifetime."""
    import sys
    for attempt in range(retries):
        try:
            os.replace(str(tmp), str(dest))
            return
        except OSError:
            if attempt == retries - 1:
                sys.stderr.write(f"[vectors] atomic swap failed after {retries} tries; "
                                 f"left temp {tmp.name} for cleanup\n")
                sys.stderr.flush()
                raise
            time.sleep(min(max_delay, base_delay * (2 ** attempt)))


def build_vectors(proj_id, progress=None):
    """Full (re)build of the chunked vector index from the main cache, STREAMED
    wave-by-wave so peak memory stays bounded. Per wave: fetch that wave's item rows
    (brief read lock only), chunk, length-sort, embed, INSERT+COMMIT into a per-process
    temp vec DB, release. Atomic swap at the end; a crash discards the temp.

    `progress(done, total, label)` is called per wave. Returns a summary dict.
    Requires the main cache to exist (read-only)."""
    progress = progress or (lambda d, t, l: None)
    ensure_vectors()
    main = cache.open_ro(proj_id)
    try:
        ids = [r[0] for r in main.execute("SELECT id FROM items ORDER BY id")]
        wmrow = main.execute("SELECT value FROM meta WHERE key='watermark'").fetchone()
    finally:
        main.close()
    n_items = len(ids)
    wm = (wmrow[0] if wmrow else "") or ""
    get_embedder()  # trigger model load/download up-front
    # Hold the vec lock across temp-create -> embed -> swap so a concurrent
    # vectors build/refresh (CLI vs. service) can't swap vec.db under us and lose
    # this build. Atomic swap already prevents corruption; the lock prevents lost
    # work. ensure_vectors/get_embedder (may pip-install / download) run unlocked.
    with filelock.file_lock(filelock.lock_path_for_vec(proj_id)):
        p = config.vec_db_path(proj_id)
        tmp = _unique_tmp(p, "vec.db")
        tmp.unlink(missing_ok=True)
        con = connect(tmp, create=True)
        cid, n_chunks, t = 0, 0, time.time()
        try:
            done = 0
            for wave_ids in _batches(ids):
                main = cache.open_ro(proj_id)
                try:
                    q = ",".join("?" * len(wave_ids))
                    rows = main.execute(
                        f"SELECT id, name, description, stepsText FROM items WHERE id IN ({q})",
                        wave_ids).fetchall()
                finally:
                    main.close()
                chunk_ids, item_ids, texts = _chunk_units(rows, start=cid)
                cid += len(chunk_ids)
                chunk_ids, item_ids, texts = _lensort(chunk_ids, item_ids, texts)
                vecs = embed_corpus(texts)
                con.executemany("INSERT INTO vec(chunk_id, embedding) VALUES (?, ?)",
                                ((c, v.tobytes()) for c, v in zip(chunk_ids, vecs)))
                con.executemany("INSERT INTO chunk_map(chunk_id, item_id) VALUES (?, ?)",
                                zip(chunk_ids, item_ids))
                con.commit()
                n_chunks += len(chunk_ids)
                done += len(rows)
                progress(done, n_items, f"embed {proj_id}")
                rows = chunk_ids = item_ids = texts = vecs = None
            meta = {"embed_model": config.EMBED_MODEL, "dim": str(config.EMBED_DIM),
                    "vec_count": str(n_chunks), "item_count": str(n_items),
                    "main_watermark": wm, "vec_watermark": wm,
                    "built_at": repr(time.time()), "vec_schema": config.VEC_SCHEMA,
                    "engine_version": config.ENGINE_VERSION}
            con.executemany("INSERT OR REPLACE INTO vmeta(key,value) VALUES (?,?)", list(meta.items()))
            con.commit()
        except BaseException:
            con.close()
            tmp.unlink(missing_ok=True)
            raise
        con.close()
        _atomic_swap(tmp, p)
    return {"vec_count": n_chunks, "item_count": n_items, "build_s": round(time.time() - t, 1)}


def _prune_orphan_chunks(vcon, proj_id):
    """Drop vector chunks whose item_id no longer exists in the main cache's items
    table. Heals orphan chunks left by a crash between the two-phase swap in
    _apply_deletions (main cache swapped, vector swap not yet). Cheap: an anti-join
    via ATTACH of the main cache, + batched deletes, no re-embedding.

    `vcon` is a connection to a vec DB (live or temp). The main cache is ATTACHed
    read-only under alias `main_cache` so its `items` table is queryable from vcon."""
    main_path = config.db_path(proj_id)
    if not main_path.exists():
        return 0  # no main cache -> nothing to prune against
    attached = False
    try:
        # ATTACH the main cache read-only so we can anti-join chunk_map.item_id
        # against main_cache.items.id without a second connection.
        vcon.execute("ATTACH DATABASE ? AS main_cache", (str(main_path),))
        attached = True
        orphan_cids = [r[0] for r in vcon.execute(
            "SELECT chunk_id FROM chunk_map WHERE item_id NOT IN "
            "(SELECT id FROM main_cache.items)"
        ).fetchall()]
    except sqlite3.Error:
        return 0  # ATTACH/query failed -> skip pruning this round (non-fatal)
    finally:
        if attached:
            try:
                vcon.execute("DETACH DATABASE main_cache")
            except sqlite3.Error:
                pass
    if not orphan_cids:
        return 0
    removed = 0
    for batch in _batches(orphan_cids):
        q = ",".join("?" * len(batch))
        vcon.execute(f"DELETE FROM vec WHERE chunk_id IN ({q})", batch)
        vcon.execute(f"DELETE FROM chunk_map WHERE chunk_id IN ({q})", batch)
        removed += len(batch)
    return removed


def refresh_vectors(proj_id, progress=None):
    """Bring the EXISTING vec index up to date with the main cache (copy+swap), streamed.
    Re-embeds every item whose modifiedDate >= the index's vec_watermark, reading text
    LOCALLY from the main cache (no network). Drops changed items' old chunks up-front,
    then embeds fresh chunks wave-by-wave. No-op if the index is absent/stale or nothing
    changed. Returns a summary dict or None."""
    progress = progress or (lambda d, t, l: None)
    state, vmeta = index_state(proj_id)
    if state != "ready":
        return None
    wm = vmeta.get("vec_watermark") or vmeta.get("main_watermark") or ""
    if not wm:
        return None
    main = cache.open_ro(proj_id)
    try:
        ids = [r[0] for r in main.execute("SELECT id FROM items WHERE modifiedDate >= ? ORDER BY id", (wm,))]
        wmrow = main.execute("SELECT value FROM meta WHERE key='watermark'").fetchone()
    finally:
        main.close()
    if not ids:
        return None
    new_wm = (wmrow[0] if wmrow else wm) or wm
    ensure_vectors()
    get_embedder()
    # Hold the vec lock across copy -> re-embed -> swap (same contract as
    # build_vectors): prevents a concurrent vec writer from swapping vec.db under
    # us. ensure_vectors/get_embedder run unlocked.
    with filelock.file_lock(filelock.lock_path_for_vec(proj_id)):
        p = config.vec_db_path(proj_id)
        tmp = _unique_tmp(p, "vec.db")
        tmp.unlink(missing_ok=True)
        _safe_copy_vec(p, tmp)
        con = connect(tmp)
        try:
            # drop every existing chunk of the changed items first (count may change)
            for batch in _batches(ids):
                qb = ",".join("?" * len(batch))
                old = [r[0] for r in
                       con.execute(f"SELECT chunk_id FROM chunk_map WHERE item_id IN ({qb})", batch).fetchall()]
                for ob in _batches(old):
                    cm = ",".join("?" * len(ob))
                    con.execute(f"DELETE FROM vec WHERE chunk_id IN ({cm})", ob)
                    con.execute(f"DELETE FROM chunk_map WHERE chunk_id IN ({cm})", ob)
            # also heal any orphan chunks left by a crash in _apply_deletions' two-phase swap
            _prune_orphan_chunks(con, proj_id)
            cid = con.execute("SELECT COALESCE(MAX(chunk_id), 0) FROM chunk_map").fetchone()[0]
            con.commit()
            done = 0
            for wave_ids in _batches(ids):
                main = cache.open_ro(proj_id)
                try:
                    q = ",".join("?" * len(wave_ids))
                    rows = main.execute(
                        f"SELECT id, name, description, stepsText FROM items WHERE id IN ({q})",
                        wave_ids).fetchall()
                finally:
                    main.close()
                cids, iids, texts = _chunk_units(rows, start=cid)
                cid += len(cids)
                cids, iids, texts = _lensort(cids, iids, texts)
                vecs = embed_corpus(texts)
                con.executemany("INSERT INTO vec(chunk_id, embedding) VALUES (?, ?)",
                                ((c, v.tobytes()) for c, v in zip(cids, vecs)))
                con.executemany("INSERT INTO chunk_map(chunk_id, item_id) VALUES (?, ?)", zip(cids, iids))
                con.commit()
                done += len(rows)
                progress(done, len(ids), f"re-embed {proj_id}")
                rows = cids = iids = texts = vecs = None
            vc = con.execute("SELECT COUNT(*) FROM vec").fetchone()[0]
            ic = con.execute("SELECT COUNT(DISTINCT item_id) FROM chunk_map").fetchone()[0]
            con.executemany("INSERT OR REPLACE INTO vmeta(key,value) VALUES (?,?)",
                            [("built_at", repr(time.time())), ("vec_count", str(vc)),
                             ("item_count", str(ic)), ("vec_watermark", new_wm)])
            con.commit()
        except BaseException:
            con.close()
            tmp.unlink(missing_ok=True)
            raise
        con.close()
        _atomic_swap(tmp, p)
    return {"updated": len(ids)}


# ---- semantic KNN ----------------------------------------------------------
def semantic_ids(proj_id, query, max_distance=config.VEC_MAX_DISTANCE):
    """ALL (item_id, cosine_score) within the distance threshold, nearest first.
    CHUNKED: KNN runs over chunks, folded back to items (nearest chunk per item)."""
    ensure_vectors()
    _, vmeta = index_state(proj_id)
    k = min(int(vmeta.get("vec_count") or 4096), 4096)  # vec0 needs a LIMIT
    qv = list(get_embedder().query_embed([query]))[0].astype("float32")
    con = connect(config.vec_db_path(proj_id))
    try:
        knn = con.execute(
            "SELECT m.item_id, k.distance FROM "
            "(SELECT chunk_id, distance FROM vec WHERE embedding MATCH ? ORDER BY distance LIMIT ?) k "
            "JOIN chunk_map m ON m.chunk_id = k.chunk_id ORDER BY k.distance",
            (qv.tobytes(), k)).fetchall()
    finally:
        con.close()
    best = {}  # item_id -> nearest distance (knn is distance-sorted, first seen = nearest)
    for iid, dist in knn:
        if dist <= max_distance and iid not in best:
            best[iid] = dist
    return [(iid, round(1 - dist, 3)) for iid, dist in best.items()]  # distance = 1 - cos sim


# ---- ops: purge ------------------------------------------------------------
def purge_index(proj_id):
    """Delete the vector index file (keeps the main cache). Returns True if it existed."""
    p = config.vec_db_path(proj_id)
    if p.exists():
        p.unlink(missing_ok=True)
        return True
    return False


def purge_model():
    """Delete the embedding model cache (frees ~210MB). Returns files removed."""
    d = config.model_cache_dir()
    n = 0
    for f in d.rglob("*"):
        try:
            if f.is_file():
                f.unlink()
                n += 1
        except OSError:
            pass
    # remove now-empty subdirs
    for f in sorted(d.rglob("*"), reverse=True):
        try:
            if f.is_dir():
                f.rmdir()
        except OSError:
            pass
    return {"removed_files": n}
