"""Shared diagnostics: the `doctor` health report, used by both the CLI
(`admin doctor`) and the HTTP admin surface (`GET /api/admin/doctor`).

Extracted verbatim from `__main__._cmd_doctor`'s check-collecting logic, but
returns a structured dict instead of printing, so both callers share one
implementation. The check list, severities, and the FAIL-detection rule are
identical to the CLI so behaviour is unchanged.

Jama writes remain forbidden: the only Jama touch here is the read-only token
fetch (`credentials.fetch_token`, the sole permitted non-GET) used to probe
reachability when logged in. No new Jama call site is added.
"""

import shutil as _sh

from . import cache, config, credentials, vectors


def doctor_report():
    """Run all doctor checks and return a structured report.

    Returns:
        {"checks": [{"name","status","detail"}, ...],
         "fails":  [name, ...],          # FAIL-severity check names
         "ok":     bool}                  # True iff no FAILs (WARNs are non-blocking)
    """
    checks = []
    # disk
    du = _sh.disk_usage(str(config.user_data_dir()))
    free_gb = round(du.free / 1073741824, 2)
    checks.append(("disk_free", "OK" if free_gb > 1 else "WARN", f"{free_gb} GB free"))
    # deps + model
    deps_ok = vectors.deps_importable()
    checks.append(("vector_deps", "OK" if deps_ok else "WARN",
                   "importable" if deps_ok else "missing (pip install)"))
    model_ok = vectors.model_cached()
    checks.append(("embedding_model", "OK" if model_ok else "WARN",
                   "cached" if model_ok else "not downloaded"))
    # GPU / embedding device diagnostic — surface the silent "GPU present but CPU"
    # footgun instead of letting it hide behind a plain "cpu" report. Load the
    # embedder first so _embedder_device is populated; otherwise a present but
    # misconfigured GPU looks healthy (embed_device is None -> a stale "ok").
    if deps_ok and model_ok:
        try:
            vectors.get_embedder()
        except Exception as e:
            checks.append(("embed_load", "WARN", f"get_embedder failed: {str(e)[:80]}"))
    gpu = vectors.gpu_diagnostic(force=True)
    if gpu["nvidia_gpu"]:
        dev_detail = f"device={gpu['embed_device']} gpu={(gpu.get('gpu_name') or '?')[:30]}"
        if gpu["status"] == "warn":
            checks.append(("gpu_embedding", "WARN", (gpu.get("hint") or "")[:120]))
        else:
            checks.append(("gpu_embedding", "OK", dev_detail))
    else:
        checks.append(("gpu_embedding", "INFO", f"no GPU; device={gpu['embed_device']}"))
    if gpu["warmup_error"]:
        checks.append(("embed_warmup", "WARN", gpu["warmup_error"][:100]))
    # credentials
    auth = credentials.is_logged_in()
    checks.append(("credentials", "OK" if auth else "FAIL",
                   "logged in" if auth else "run: admin login"))
    # caches
    pids = cache.cached_project_ids()
    checks.append(("cached_projects", "OK" if pids else "INFO", f"{len(pids)} project(s)"))
    for pid in pids:
        v = cache.verify_cache(pid)
        checks.append((f"cache:{pid}", "OK" if v["ok"] else "FAIL",
                       f"state={cache.cache_state(pid)['state']}; " +
                       ", ".join(c["name"] for c in v["checks"] if not c["ok"])))
    # Jama reachability (only if logged in)
    if auth:
        try:
            cr = credentials.load_credentials()
            credentials.fetch_token(cr["JAMA_BASE"], cr["JAMA_CLIENT_ID"], cr["JAMA_CLIENT_SECRET"])
            checks.append(("jama_reachable", "OK", "token fetched"))
        except Exception as e:
            checks.append(("jama_reachable", "FAIL", str(e)[:80]))
    else:
        checks.append(("jama_reachable", "SKIP", "not logged in"))

    out = [{"name": n, "status": s, "detail": d} for (n, s, d) in checks]
    fails = [c["name"] for c in out if c["status"] == "FAIL"]
    return {"checks": out, "fails": fails, "ok": not fails, "fail_count": len(fails)}
