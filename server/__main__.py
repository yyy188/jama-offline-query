"""Entry point:  python -m server serve [...]  |  python -m server admin <cmd> [...]

`serve` runs the HTTP service (foreground). `admin` exposes the ops commands listed
in DESIGN.md section 六: login/logout/auth, status/cache/purge, vectors, deps/model,
jobs, doctor, config. Long builds can also be run synchronously here (foreground,
streamed progress) for an operator who doesn't want to poll a job.
"""

import argparse
import json
import sys

from . import cache, config, credentials, jama_client, jobs, vectors


def _print_json(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _print_rows(rows, header):
    print(header)
    if not rows:
        return
    if isinstance(rows[0], dict):
        cols = list(rows[0].keys())
        for r in rows:
            print("  ".join(str(r.get(c, ""))[:60].ljust(20) for c in cols))
    else:
        for r in rows:
            print(r)


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    p = argparse.ArgumentParser(prog="python -m server",
                                description="Jama query + management service")
    sub = p.add_subparsers(dest="cmd", required=True)
    # serve
    sp = sub.add_parser("serve", help="run the HTTP service")
    sp.add_argument("--host", default=config.DEFAULT_HOST)
    sp.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    # admin
    ap = sub.add_parser("admin", help="run an ops/admin command")
    asub = ap.add_subparsers(dest="admin_cmd", required=True)
    _build_admin_parsers(asub)
    args = p.parse_args(argv)
    if args.cmd == "serve":
        from . import server
        server.serve(args.host, args.port)
        return 0
    try:
        return _run_admin(args)
    except Exception as e:
        from . import network
        if isinstance(e, network.NetworkError):
            sys.stderr.write(f"网络异常 / Network error: {e}\n"
                             f"  请检查网络 / VPN / 翻墙后重试。\n")
            return 4
        raise


# ---- admin command parsers --------------------------------------------------
def _build_admin_parsers(asub):
    # auth
    sp = asub.add_parser("login")
    sp.add_argument("--base", required=True)
    sp.add_argument("--client-id", required=True, dest="client_id")
    sp.add_argument("--client-secret", required=True, dest="client_secret")
    asub.add_parser("logout")
    asub.add_parser("auth-status")
    sp = asub.add_parser("auth-verify")

    # projects (online list, to find an id)
    sp = asub.add_parser("projects")
    sp.add_argument("--name", default=None, help="regex to filter by name")

    # status / cache ops
    sp = asub.add_parser("status")
    sp.add_argument("--project", default=None)
    asub.add_parser("ping")
    asub.add_parser("doctor")
    asub.add_parser("config-show")
    sp = asub.add_parser("cache-verify")
    sp.add_argument("--project", default=None)
    sp = asub.add_parser("cache-inspect")
    sp.add_argument("--project", required=True)
    asub.add_parser("cache-cleanup")
    sp = asub.add_parser("purge")
    sp.add_argument("--project", default=None)
    sp.add_argument("--all", action="store_true")

    # build (synchronous foreground, streamed progress)
    for cmd in ("init", "rebuild", "update"):
        sp = asub.add_parser(cmd)
        sp.add_argument("--project", required=True)
        sp.add_argument("--no-vectors", action="store_true", dest="no_vectors")
        sp.add_argument("--prune-deleted", action="store_true", dest="prune_deleted")
        sp.add_argument("--with-links", action="store_true", dest="with_links")
    # batch build (multi-project, async via the running service)
    sp = asub.add_parser("batch-build")
    sp.add_argument("--projects", required=True,
                    help="comma-separated project ids/names, e.g. 12345,MyProj,67890")
    sp.add_argument("--kind", required=True, choices=["init", "rebuild", "update"])
    sp.add_argument("--no-vectors", action="store_true", dest="no_vectors")
    sp.add_argument("--prune-deleted", action="store_true", dest="prune_deleted")

    # vectors
    sp = asub.add_parser("vectors-status")
    sp.add_argument("--project", default=None)
    sp = asub.add_parser("vectors-build")
    sp.add_argument("--project", required=True)
    sp = asub.add_parser("vectors-rebuild")
    sp.add_argument("--project", required=True)
    sp = asub.add_parser("vectors-purge")
    sp.add_argument("--project", required=True)

    # deps / model
    asub.add_parser("deps-status")
    asub.add_parser("deps-install")
    asub.add_parser("model-status")
    asub.add_parser("model-download")
    asub.add_parser("model-redownload")
    asub.add_parser("model-purge")

    # jobs
    asub.add_parser("jobs-list")
    sp = asub.add_parser("jobs-show")
    sp.add_argument("job_id")
    sp = asub.add_parser("jobs-cancel")
    sp.add_argument("job_id")
    asub.add_parser("jobs-purge")

    # sync schedule management (talks to a running service via HTTP)
    asub.add_parser("sync-list")
    sp = asub.add_parser("sync-show")
    sp.add_argument("--project", required=True)
    sp = asub.add_parser("sync-set")
    sp.add_argument("--project", required=True)
    sp.add_argument("--enabled", default=None, help="true|false")
    sp.add_argument("--interval", type=int, default=None, help="seconds (min 300)")
    sp.add_argument("--no-vectors", default=None, dest="no_vectors", help="true|false")
    sp.add_argument("--prune", default=None, help="true|false")
    sp = asub.add_parser("sync-run")
    sp.add_argument("--project", required=True)
    sp = asub.add_parser("sync-remove")
    sp.add_argument("--project", required=True)


# (command dispatch continues in the next section)
def _progress(done, total, label):
    pct = int(done * 100 / total) if total else 0
    sys.stderr.write(f"\r  {label or 'work'}  {done}/{total or '?'}  {pct}%{' ' * 20}")
    sys.stderr.flush()
    if total and done >= total:
        sys.stderr.write("\n")


def _run_admin(args):
    c = args.admin_cmd
    if c == "login":
        return _cmd_login(args)
    if c == "logout":
        removed = credentials.logout()
        jama_client.reset_cfg(); jama_client.reset_memo(); jama_client.invalidate_ref()
        print(f"Logged out (removed={removed})." if removed else "No saved credentials.")
        return 0
    if c == "auth-status":
        _print_json(credentials.status()); return 0
    if c == "auth-verify":
        return _cmd_auth_verify(args)
    if c == "projects":
        return _cmd_projects(args)
    if c == "status":
        return _cmd_status(args)
    if c == "ping":
        return _cmd_ping(args)
    if c == "doctor":
        return _cmd_doctor(args)
    if c == "config-show":
        _print_json(_config_view()); return 0
    if c in ("cache-verify", "cache-inspect", "cache-cleanup"):
        return _cmd_cache_ops(args, c)
    if c == "purge":
        return _cmd_purge(args)
    if c in ("init", "rebuild", "update"):
        return _cmd_build(args, c)
    if c == "batch-build":
        return _cmd_batch_build(args)
    if c.startswith("vectors-"):
        return _cmd_vectors(args, c)
    if c in ("deps-status", "deps-install", "model-status",
             "model-download", "model-redownload", "model-purge"):
        return _cmd_deps_model(args, c)
    if c.startswith("jobs-"):
        return _cmd_jobs(args, c)
    if c.startswith("sync-"):
        return _cmd_sync(args, c)
    print(f"unknown admin command: {c}")
    return 2


def _cmd_login(args):
    try:
        f = credentials.login(args.base, args.client_id, args.client_secret)
    except Exception as e:
        print(f"Login FAILED: {e}"); return 1
    jama_client.reset_cfg(); jama_client.reset_memo(); jama_client.invalidate_ref()
    print(f"Login OK — credentials saved to {f}")
    return 0


def _cmd_auth_verify(args):
    if not credentials.is_logged_in():
        print("Not logged in."); return 1
    try:
        cr = credentials.load_credentials()
        credentials.fetch_token(cr["JAMA_BASE"], cr["JAMA_CLIENT_ID"], cr["JAMA_CLIENT_SECRET"])
    except Exception as e:
        print(f"Verify FAILED: {e}"); return 1
    print("Credentials valid — token fetched OK.")
    return 0


def _cmd_projects(args):
    try:
        projs = jama_client.all_projects()
    except Exception as e:
        print(f"Error: {e}"); return 1
    if args.name:
        import re
        try:
            projs = [p for p in projs if re.search(args.name, p["fields"]["name"], re.I)]
        except re.error as e:
            print(f"invalid --name regex {args.name!r}: {e}"); return 1
    projs.sort(key=lambda p: p["fields"]["name"])
    for p in projs:
        print(f"{p['id']:<8} {p.get('projectKey', ''):<12} {p['fields']['name']}")
    print(f"({len(projs)} project(s))")
    return 0


def _config_view():
    cr = credentials.status()
    return {
        "version": config.ENGINE_VERSION, "schema_version": config.SCHEMA_VERSION,
        "data_dir": str(config.user_data_dir()),
        "host": config.DEFAULT_HOST, "port": config.DEFAULT_PORT,
        "embed_model": config.EMBED_MODEL, "embed_dim": config.EMBED_DIM,
        "page_size": config.PAGE, "concurrency": config.CONCURRENCY_DEFAULT,
        "max_projects": config.MAX_PROJECTS,
        "min_kbps": config.min_kbps(), "delta_limit": config.delta_limit(),
        "auth": cr, "vector_deps_importable": vectors.deps_importable(),
    }


def _cmd_ping(args):
    print("service: (local CLI — no HTTP) ; config:")
    _print_json(_config_view())
    return 0


def _fmt_epoch(epoch_repr):
    import time
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(epoch_repr)))
    except (TypeError, ValueError):
        return "?"


def _cmd_status(args):
    if args.project:
        try:
            pid = jama_client.resolve_project_id(args.project)["id"]
        except (ValueError, RuntimeError) as e:
            print(f"Error: {e}"); return 1
        return _status_one(pid)
    pids = cache.cached_project_ids()
    if not pids:
        print(f"No caches found in {config.user_data_dir()}.")
        return 0
    for pid in pids:
        _status_one(pid)
    print(f"cache dir: {config.user_data_dir()}")
    return 0


def _status_one(pid):
    info = cache.cache_state(pid)
    line = {"project": pid, "state": info["state"]}
    if info["state"] == "present":
        m = info["meta"]
        line.update(name=m.get("project_name"), items=m.get("item_count"),
                    links=m.get("relationship_count"),
                    last_sync=_fmt_epoch(m.get("last_sync_at")),
                    watermark=(m.get("watermark") or "")[:19],
                    size_mb=round(info["db"].stat().st_size / 1048576, 2))
    vst = vectors.index_state(pid)
    if vst[0] != "absent":
        vm = vst[1]
        line["vectors"] = f"{vst[0]}({vm.get('vec_count', '?')}ch/{vm.get('item_count', '?')}it)"
    print("  " + "  ".join(f"{k}={v}" for k, v in line.items()))
    return 0


def _cmd_doctor(args):
    """One-shot health check: disk, deps, model, caches, vector consistency, Jama reachability.

    Delegates the check collection to `diagnostics.doctor_report` (shared with the
    HTTP admin surface) and just formats the result for the CLI."""
    from . import diagnostics
    print("== doctor ==")
    rep = diagnostics.doctor_report()
    for c in rep["checks"]:
        print(f"  [{c['status']:4}] {c['name']:<22} {c['detail']}")
    fails = rep["fails"]
    print("\n== result ==")
    if fails:
        print(f"  {len(fails)} FAIL: {', '.join(fails)}")
        return 1
    print("  all checks passed (WARNs are non-blocking).")
    return 0


def _cmd_cache_ops(args, c):
    if c == "cache-cleanup":
        res = cache.cleanup_temps()
        print(f"Removed {res['removed']} orphan temp file(s).")
        for f in res["files"]:
            print(f"  {f}")
        return 0
    if c == "cache-inspect":
        try:
            pid = jama_client.resolve_project_id(args.project)["id"]
        except (ValueError, RuntimeError) as e:
            print(f"Error: {e}"); return 1
        _print_json(cache.inspect_cache(pid)); return 0
    if c == "cache-verify":
        pids = ([jama_client.resolve_project_id(args.project)["id"]] if args.project
                else cache.cached_project_ids())
        if not pids:
            print("No caches to verify."); return 0
        rc = 0
        for pid in pids:
            v = cache.verify_cache(pid)
            print(f"project {pid}: {'OK' if v['ok'] else 'FAIL'}")
            for ch in v["checks"]:
                print(f"  [{'OK' if ch['ok'] else 'FAIL'}] {ch['name']}: {ch['detail']}")
            if not v["ok"]:
                rc = 1
        return rc
    return 2


def _cmd_purge(args):
    if args.all:
        res = cache.purge_all()
        print(f"Deleted {res['removed']} file(s) for {len(res['projects'])} project(s).")
        return 0
    if not args.project:
        print("purge needs --project <id|name> or --all"); return 1
    try:
        pid = jama_client.resolve_project_id(args.project)["id"]
    except (ValueError, RuntimeError) as e:
        print(f"Error: {e}"); return 1
    n = cache.purge_project(pid)
    print(f"Deleted cache for {pid} ({n} file(s))." if n else f"No cache for {pid}.")
    return 0


def _cmd_build(args, kind):
    """Synchronous foreground build (init/rebuild/update) with streamed progress."""
    try:
        pr = jama_client.resolve_project_id(args.project)
        pid, name = pr["id"], pr["name"]
    except (ValueError, RuntimeError) as e:
        print(f"Error: {e}"); return 1
    st = cache.cache_state(pid)["state"]
    if kind == "init" and st == "present":
        print(f"[{pid} {name}] already initialized (cache present) — use rebuild/update."); return 0
    if kind == "update" and st == "missing":
        print(f"[{pid} {name}] no cache yet — run init first."); return 1
    try:
        if kind == "rebuild":
            cache.purge_project(pid)
        if kind in ("init", "rebuild"):
            res = cache.build_db(pid, name, with_links=args.with_links, progress=_progress)
        else:
            res = cache.incremental_sync(pid, name, progress=_progress)
            if res is None:
                print(f"[{pid} {name}] no watermark -> full build...")
                res = cache.build_db(pid, name, with_links=args.with_links, progress=_progress)
        if not args.no_vectors:
            vstate = vectors.index_state(pid)[0]
            if vstate == "ready":
                vectors.refresh_vectors(pid, progress=_progress)
            else:
                vectors.build_vectors(pid, progress=_progress)
        if args.prune_deleted:
            rec = cache.reconcile_deletions(pid, name)
            res["pruned_deleted"] = rec.get("deleted", 0)
        _print_json(res)
        return 0
    except Exception as e:
        print(f"\nFAILED: {e}"); return 1


def _cmd_batch_build(args):
    """Submit init/rebuild/update for several projects at once (async via HTTP).
    Prints submitted/skipped; poll each job with `admin jobs-show <id>`."""
    pids = [t.strip() for t in args.projects.split(",") if t.strip()]
    if not pids:
        print("no projects (use --projects id1,id2,...)"); return 1
    body = {"projects": pids, "kind": args.kind,
            "no_vectors": args.no_vectors, "prune_deleted": args.prune_deleted}
    res = _svc_request("POST", "/api/admin/projects/batch", body)
    print(f"kind={res.get('kind')}  submitted={res.get('submitted_count')}  skipped={res.get('skipped_count')}")
    for s in res.get("submitted", []):
        print(f"  + project {s.get('project')}  ({s.get('kind')})")
    for s in res.get("skipped", []):
        print(f"  - project {s.get('project')}  reason: {s.get('reason')}")
    return 0


def _cmd_vectors(args, c):
    if c == "vectors-status":
        pids = ([jama_client.resolve_project_id(args.project)["id"]] if args.project
                else cache.cached_project_ids())
        for pid in pids:
            print(f"project {pid}: ", end="")
            _print_json(vectors.status(pid))
        return 0
    try:
        pid = jama_client.resolve_project_id(args.project)["id"]
    except (ValueError, RuntimeError) as e:
        print(f"Error: {e}"); return 1
    if c == "vectors-build":
        st = cache.cache_state(pid)["state"]
        if st != "present":
            print(f"[{pid}] no main cache — init first."); return 1
        if vectors.index_state(pid)[0] == "ready":
            print(f"[{pid}] vector index already present — use vectors-rebuild."); return 0
        _print_json(vectors.build_vectors(pid, progress=_progress)); return 0
    if c == "vectors-rebuild":
        vectors.purge_index(pid)
        _print_json(vectors.build_vectors(pid, progress=_progress)); return 0
    if c == "vectors-purge":
        removed = vectors.purge_index(pid)
        print(f"[{pid}] vector index {'removed' if removed else 'was absent'}."); return 0
    return 2


def _cmd_deps_model(args, c):
    if c == "deps-status":
        print(f"vector deps importable: {vectors.deps_importable()}")
        return 0
    if c == "deps-install":
        try:
            vectors.install_deps()
            print("OK: fastembed + sqlite-vec installed.")
            return 0
        except Exception as e:
            print(f"FAILED: {e}"); return 1
    if c == "model-status":
        # show the full state (absent/incomplete/ready/downloading) + capability,
        # via HTTP so the 'downloading' overlay (a running download job) shows.
        try:
            res = _svc_request("GET", "/api/admin/model")
            _print_json(res); return 0
        except SystemExit:
            return 3
    if c == "model-download":
        try:
            vectors.ensure_vectors(); vectors.get_embedder()
            print("OK: model ready.")
            return 0
        except Exception as e:
            print(f"FAILED: {e}"); return 1
    if c == "model-redownload":
        # purge + re-download as a background job (fresh, complete re-fetch)
        res = _svc_request("POST", "/api/admin/model/redownload")
        print(f"submitted model-redownload job: {res.get('job_id')} (poll: admin jobs-show {res.get('job_id')})")
        return 0
    if c == "model-purge":
        _print_json(vectors.purge_model()); return 0
    return 2


def _cmd_jobs(args, c):
    if c == "jobs-list":
        _print_json(jobs.list_jobs()); return 0
    if c == "jobs-show":
        j = jobs.get(args.job_id)
        if not j:
            print(f"no job {args.job_id}"); return 1
        _print_json(j); return 0
    if c == "jobs-cancel":
        ok = jobs.cancel(args.job_id)
        print(f"cancel requested: {ok}"); return 0 if ok else 1
    if c == "jobs-purge":
        _print_json(jobs.purge_history()); return 0
    return 2


def _svc_request(method, path, body=None, timeout=30):
    """Call the running service over HTTP. Returns parsed JSON, or exits on error."""
    import os, urllib.request, urllib.error, json as _json
    base = os.environ.get("JAMA_QUERY_SERVER", "http://127.0.0.1:8787").rstrip("/")
    data = _json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            err = _json.loads(e.read().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            err = {"message": e.reason}
        sys.stderr.write(f"ERROR {e.code}: {err.get('error', '')}: {err.get('message', '')}\n")
        if err.get("hint"):
            sys.stderr.write(f"  hint: {err['hint']}\n")
        sys.exit(2)
    except urllib.error.URLError as e:
        sys.stderr.write(f"Cannot reach the service at {base}: {e}\n  Start it: python -m server serve\n")
        sys.exit(3)


def _svc_enc(s):
    import urllib.parse
    return urllib.parse.quote(str(s), safe="")


def _cmd_sync(args, c):
    if c == "sync-list":
        res = _svc_request("GET", "/api/admin/sync")
        for p in res.get("projects", []):
            print(f"  {p['project']:<8} {(p.get('name') or '')[:24]:<24} "
                  f"enabled={p.get('enabled')} interval={p.get('interval')}s "
                  f"syncing={p.get('syncing')} last={p.get('last_result') or '-'}")
        print(f"({len(res.get('projects', []))} project(s))")
        return 0
    if c == "sync-show":
        res = _svc_request("GET", f"/api/admin/sync/{_svc_enc(args.project)}")
        _print_json(res); return 0
    if c == "sync-set":
        body = {}
        if args.enabled is not None:
            body["enabled"] = args.enabled.lower() in ("true", "1", "yes")
        if args.interval is not None:
            body["interval"] = args.interval
        if args.no_vectors is not None:
            body["no_vectors"] = args.no_vectors.lower() in ("true", "1", "yes")
        if args.prune is not None:
            body["prune"] = args.prune.lower() in ("true", "1", "yes")
        if not body:
            print("sync-set needs at least one of --enabled/--interval/--no-vectors/--prune"); return 1
        res = _svc_request("POST", f"/api/admin/sync/{_svc_enc(args.project)}", body)
        print("updated:"); _print_json(res); return 0
    if c == "sync-run":
        res = _svc_request("POST", f"/api/admin/sync/{_svc_enc(args.project)}/run")
        print(f"triggered sync job: {res.get('job_id')} for project {res.get('project')}")
        return 0
    if c == "sync-remove":
        res = _svc_request("DELETE", f"/api/admin/sync/{_svc_enc(args.project)}")
        print(f"removed schedule for project {res.get('removed')}"); return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
