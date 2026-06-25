"""HTTP service: read-only QUERY surface + admin/auth/ops surface.

Uses only the Python standard library (http.server.ThreadingHTTPServer). Two strictly
separated surfaces:

  * QUERY (GET/POST /api/projects*): read-only, ZERO sync, ZERO Jama calls (except the
    lightweight project-list reference). Errors -> HTTP 409 with an actionable hint.
  * ADMIN (POST /api/admin/*, /api/auth/*): credentials, init/rebuild/update (async
    jobs), purge, status, health, config. Long tasks return a job_id for polling.

Jama writes are FORBIDDEN by the global rule; this server only ever reads Jama (via
jama_client.api_get) to BUILD caches on explicit admin request. Queries never call Jama.
"""

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import cache, config, credentials, diagnostics, jama_client, jobs, network, query, vectors


def _json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")


MAX_BODY = 1 << 20  # 1 MiB cap on request bodies (DoS guard for _read_json)


def _as_bool(v):
    """Coerce JSON/query values (true/false/1/0/yes/no) to bool; None stays None."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 + Connection: close per response keeps clients from hanging on keep-alive.
    protocol_version = "HTTP/1.1"

    # Keep the log quiet-ish: one line per request to stderr (default is verbose).
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}\n")

    # ---- response helpers ---------------------------------------------------
    def _send(self, code, obj, headers=None):
        body = _json_bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")  # no keep-alive -> client reads body then EOFs
        # No Access-Control-Allow-Origin: this is a LOCAL service bound to 127.0.0.1
        # that exposes unauthenticated admin write endpoints (init/rebuild/purge/login).
        # A wildcard CORS header would let any web page the user visits drive those
        # endpoints via the user's browser (CSRF via fetch). Local CLI clients and
        # same-origin tooling don't need CORS; browsers are blocked by default.
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        # Writing the body can raise if the client already closed (e.g. a probe
        # that timed out while _health was computing the GPU diagnostic). For a
        # LOCAL service that's expected, not an error — swallow it so the log
        # isn't spammed with ConnectionAbortedError + a spurious 500.
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        self.close_connection = True  # tell BaseHTTPRequestHandler to close after this

    def _ok(self, obj):
        self._send(200, obj)

    def _err(self, code, message, hint=None, status=400):
        """Send an error response. `code` is the short machine-readable error code
        (e.g. "syncing", "no_cache"); `message` is the human-readable detail."""
        self._send(status, {"error": code, "message": message, "hint": hint})

    def _query_err(self, e):
        """Map a query.QueryError to HTTP 409 (or 400 for bad input)."""
        status = 400 if e.code in ("bad_date", "bad_expr", "no_query", "not_select", "sql_error") else 409
        self._send(status, {"error": e.code, "message": str(e), "hint": e.hint})

    def _read_json(self):
        """Read+parse a JSON body. Returns {} on empty body, raises ValueError on bad JSON
        or an out-of-range/oversized Content-Length (DoS guard)."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError(f"request body too large ({length} > {MAX_BODY} bytes)")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"invalid JSON body: {e}")

    def _body_or_query(self):
        """For POST endpoints that accept params in either JSON body or query string."""
        parsed = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            body = self._read_json()
        except ValueError as e:
            raise ValueError(str(e))
        # body takes precedence over query string
        merged = {**qs, **body}
        return merged, parsed

    def do_OPTIONS(self):
        # No CORS preflight is honoured: this local service does not allow cross-origin
        # browser requests (see _send). Return 405 so a browser fetch is clearly rejected
        # rather than silently relying on absent CORS headers.
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    # ---- routing ------------------------------------------------------------
    def do_GET(self):
        try:
            self._route("GET")
        except query.QueryError as e:
            self._query_err(e)
        except network.NetworkError as e:
            self._err("network_error", str(e),
                      hint="check your network / VPN / proxy and retry", status=503)
        except Exception as e:
            self._fail("internal", e)

    def do_POST(self):
        try:
            self._route("POST")
        except query.QueryError as e:
            self._query_err(e)
        except network.NetworkError as e:
            self._err("network_error", str(e),
                      hint="check your network / VPN / proxy and retry", status=503)
        except ValueError as e:
            self._err("bad_request", str(e), status=400)
        except Exception as e:
            self._fail("internal", e)

    def do_DELETE(self):
        try:
            self._route("DELETE")
        except query.QueryError as e:
            self._query_err(e)
        except network.NetworkError as e:
            self._err("network_error", str(e),
                      hint="check your network / VPN / proxy and retry", status=503)
        except Exception as e:
            self._fail("internal", e)

    def _fail(self, code, e):
        """Log + send a 500 for an unexpected handler exception (also survives a
        broken pipe if the client already disconnected)."""
        import traceback
        sys.stderr.write(f"[handler] {code}: {e}\n{traceback.format_exc()}\n")
        sys.stderr.flush()
        try:
            self._err(code, str(e), status=500)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # (routes continue in the next section)
    def _route(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        # health / config (no auth needed)
        if method == "GET" and path in ("/api/health", "/api/ping", "/ping"):
            return self._health()
        if method == "GET" and path == "/api/config":
            return self._config()
        # auth
        if path == "/api/auth/login" and method == "POST":
            return self._auth_login()
        if path == "/api/auth/logout" and method == "POST":
            return self._auth_logout()
        if path == "/api/auth/status" and method == "GET":
            return self._auth_status()
        if path == "/api/auth/verify" and method == "POST":
            return self._auth_verify()
        # query surface
        if path == "/api/projects" and method == "GET":
            return self._projects_list(parsed)
        # admin surface
        if path == "/api/admin/jobs" and method == "GET":
            return self._ok({"jobs": jobs.list_jobs()})
        mjob = re.match(r"^/api/admin/jobs/(.+)$", path)
        if mjob:
            jid = mjob.group(1)
            if method == "GET":
                j = jobs.get(jid)
                return self._ok(j) if j else self._err("not_found", f"no job {jid}", status=404)
            if method == "DELETE":
                ok = jobs.cancel(jid)
                return self._ok({"ok": ok, "cancelled": ok})
            return self._err("method_not_allowed", f"{method} not allowed for {path}", status=405)
        # sync schedule management (auto-sync config + status + trigger)
        if path == "/api/admin/sync" and method == "GET":
            from . import scheduler
            return self._ok({"projects": scheduler.get_status()})
        msync = re.match(r"^/api/admin/sync/(.+)$", path)
        if msync:
            return self._sync_route(method, unquote(msync.group(1)))
        # ---- admin top-level (doctor / cache / vectors / deps / model) ----
        if path == "/api/admin/doctor" and method == "GET":
            return self._ok(diagnostics.doctor_report())
        if path == "/api/admin/cache" and method == "DELETE":
            qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if str(qs.get("all", "")).lower() in ("true", "1", "yes"):
                return self._ok(cache.purge_all())
            return self._err("bad_request", "DELETE /api/admin/cache requires ?all=true", status=400)
        if path == "/api/admin/cache/cleanup" and method == "POST":
            return self._ok(cache.cleanup_temps())
        if path == "/api/admin/cache/verify" and method == "GET":
            return self._cache_verify(parsed)
        if path == "/api/admin/cache/inspect" and method == "GET":
            return self._cache_inspect(parsed)
        if path == "/api/admin/vectors" and method == "GET":
            return self._vectors_overview(parsed)
        if path == "/api/admin/deps" and method == "GET":
            return self._ok({"importable": vectors.deps_importable()})
        if path == "/api/admin/deps/install" and method == "POST":
            return self._submit_simple_job("deps-install", None, lambda p, c: vectors.install_deps())
        if path == "/api/admin/model" and method == "GET":
            return self._model_status()
        if path == "/api/admin/model/download" and method == "POST":
            return self._submit_simple_job("model-download", None, self._model_download_runner())
        if path == "/api/admin/model/redownload" and method == "POST":
            # purge then download in one job (a fresh, complete re-fetch)
            return self._submit_simple_job("model-redownload", None, self._model_redownload_runner())
        if path == "/api/admin/model" and method == "DELETE":
            return self._ok(vectors.purge_model())
        if path == "/api/admin/jobs" and method == "DELETE":
            return self._ok(jobs.purge_history())
        # Force shutdown: lets the GUI stop a service it didn't launch (an
        # externally-started `python -m server serve` has no child PID the GUI
        # can terminate). The service exits itself on request. No auth: this is
        # a localhost-only service and the GUI confirms before calling. Returns
        # 200 immediately, then os._exit(0) ~0.5s later (deferred so the response
        # is actually sent before the socket closes).
        if path == "/api/admin/shutdown" and method == "POST":
            return self._shutdown()
        # batch build (multi-project init/rebuild/update) — MUST sit before the
        # /api/(admin/)?projects/:p catch-all, else "batch" parses as a project id.
        if path == "/api/admin/projects/batch" and method == "POST":
            return self._admin_batch_build()
        if path == "/api/admin/projects" and method == "GET":
            return self._admin_projects_overview()
        m = re.match(r"^/api/(admin/)?projects/([^/]+)(/.*)?$", path)
        if not m:
            return self._err("not_found", f"no route for {method} {path}", status=404)
        is_admin = bool(m.group(1))
        proj_token = unquote(m.group(2))  # decode %XX (Chinese/space names)
        sub = (m.group(3) or "").rstrip("/")
        if is_admin:
            return self._admin_project(method, proj_token, sub)
        return self._query_project(method, proj_token, sub, parsed)

    # ---- health / config ----------------------------------------------------
    def _health(self):
        import shutil as _sh
        cstat = credentials.status()
        data_dir = config.user_data_dir()
        du = _sh.disk_usage(str(data_dir))
        deps_ok = vectors.deps_importable()
        self._ok({
            "status": "ok",
            "service": "jama-query",
            "version": config.ENGINE_VERSION,
            "time": time.time(),
            "auth": cstat,
            "data_dir": str(data_dir),
            "disk": {"free_gb": round(du.free / 1073741824, 2),
                     "total_gb": round(du.total / 1073741824, 2)},
            "vector_deps": deps_ok,
            "model_cached": vectors.model_cached(),
            "embed_device": vectors._embedder_device,  # "gpu"|"cpu"|None (auto-selected by ONNX RT)
            "gpu": vectors.gpu_diagnostic(),  # full GPU diagnostic incl. silent-fallback alert
            "cached_projects": cache.cached_project_ids(),
        })

    def _config(self):
        cstat = credentials.status()
        self._ok({
            "version": config.ENGINE_VERSION,
            "schema_version": config.SCHEMA_VERSION,
            "vec_schema": config.VEC_SCHEMA,
            "data_dir": str(config.user_data_dir()),
            "host": config.DEFAULT_HOST, "port": config.DEFAULT_PORT,
            "embed_model": config.EMBED_MODEL, "embed_dim": config.EMBED_DIM,
            "page_size": config.PAGE, "concurrency": config.CONCURRENCY_DEFAULT,
            "max_projects": config.MAX_PROJECTS,
            "min_kbps": config.min_kbps(), "delta_limit": config.delta_limit(),
            "auth": cstat,
            "vector_deps_importable": vectors.deps_importable(),
        })

    # ---- auth ---------------------------------------------------------------
    def _auth_login(self):
        body, _ = self._body_or_query()
        base = body.get("base") or body.get("JAMA_BASE")
        cid = body.get("client_id") or body.get("JAMA_CLIENT_ID")
        csec = body.get("client_secret") or body.get("JAMA_CLIENT_SECRET")
        if not (base and cid and csec):
            return self._err("bad_request", "login needs base, client_id, client_secret")
        # force a fresh probe (a cached failure from a VPN-off moment would block this login)
        network.invalidate(base)
        try:
            f = credentials.login(base, cid, csec)
        except network.NetworkError:
            raise  # let do_POST's NetworkError handler return 503 network_error
        except Exception as e:
            return self._err("login_failed", f"could not get a token: {e}", status=401)
        network.invalidate(base)  # clear the (now-stale) probe cache after a successful login
        jama_client.reset_cfg()
        jama_client.reset_memo()
        jama_client.invalidate_ref()
        return self._ok({"ok": True, "base": base.rstrip("/"), "saved_to": str(f)})

    def _auth_logout(self):
        removed = credentials.logout()
        network.invalidate()  # drop any cached probe (base may change on next login)
        jama_client.reset_cfg()
        jama_client.reset_memo()
        jama_client.invalidate_ref()
        return self._ok({"ok": True, "removed": removed})

    def _auth_status(self):
        return self._ok(credentials.status())

    # ---- query: project list ------------------------------------------------
    def _projects_list(self, parsed):
        """List Jama projects (lightweight reference query; short-lived cache)."""
        if not credentials.is_logged_in():
            return self._err("not_logged_in", "no credentials; POST /api/auth/login first", status=401)
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        rx = qs.get("name")
        try:
            projs = jama_client.all_projects()
        except network.NetworkError:
            raise  # let do_GET's NetworkError handler return a 503 network_error
        except Exception as e:
            return self._err("jama_error", f"could not list projects: {e}", status=502)
        out = [{"id": p["id"], "key": p.get("projectKey", ""), "name": p["fields"]["name"]}
               for p in projs]
        if rx:
            try:
                out = [p for p in out if re.search(rx, p["name"], re.I)]
            except re.error as e:
                return self._err("bad_regex", f"invalid --name regex {rx!r}: {e}", status=400)
        out.sort(key=lambda p: p["name"])
        return self._ok({"projects": out, "count": len(out)})

    # ---- query surface: per-project ----------------------------------------
    def _resolve_proj_id(self, proj_token):
        """Resolve a project id-or-name to an int id, using the cache meta offline-first
        (no network) when possible. Raises query.QueryError if it can't be resolved locally."""
        tok = str(proj_token).strip()
        if tok.isdigit():
            return int(tok)
        # name -> id: prefer a cached project whose meta.name matches (offline, literal substring)
        tok_low = tok.lower()
        for pid in cache.cached_project_ids():
            meta = cache.read_meta(pid) or {}
            if tok_low in (meta.get("project_name") or "").lower():
                return pid
        # fall back to the Jama project list (lightweight reference query)
        if not credentials.is_logged_in():
            raise query.QueryError("unresolved", f"cannot resolve project '{tok}' offline",
                                   hint="POST /api/auth/login, then GET /api/projects to find the id")
        try:
            pr = jama_client.resolve_project_id(tok)
            return pr["id"]
        except network.NetworkError:
            raise  # preserve the network_error (don't mask it as "unresolved")
        except RuntimeError as e:
            raise query.QueryError("unresolved", str(e))

    def _query_project(self, method, proj_token, sub, parsed):
        proj_id = self._resolve_proj_id(proj_token)
        # A sync in flight for THIS project -> 503 (status stays queryable for liveness).
        if sub not in ("", "/status"):
            from . import scheduler
            if scheduler.is_syncing(proj_id):
                return self._err("syncing", f"project {proj_id} is syncing, retry shortly",
                                 hint="GET /api/admin/sync/" + str(proj_id) + " for status",
                                 status=503)
        if sub in ("", "/status") and method == "GET":
            return self._query_status(proj_id)
        if sub == "/items" and method == "GET":
            return self._query_items(proj_id, parsed)
        if sub == "/types" and method == "GET":
            return self._ok(query.list_types(proj_id))
        if sub == "/search" and method == "POST":
            return self._query_search(proj_id)
        if sub == "/semantic" and method == "POST":
            return self._query_semantic(proj_id)
        if sub == "/query" and method == "POST":
            return self._query_sql(proj_id)
        return self._err("not_found", f"no query route for {method} {sub}", status=404)

    def _query_status(self, proj_id):
        meta = cache.read_meta(proj_id)
        if meta is None:
            return self._err("no_cache", f"no cache for project {proj_id}",
                             hint=f"POST /api/admin/projects/{proj_id}/init", status=409)
        return self._ok({"project": proj_id, "name": meta.get("project_name"),
                         "item_count": meta.get("item_count"),
                         "last_sync_at": meta.get("last_sync_at"),
                         "watermark": (meta.get("watermark") or "")[:19]})

    def _query_items(self, proj_id, parsed):
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            top = int(qs.get("top", "200"))
            offset = int(qs.get("offset", "0"))
        except ValueError:
            return self._err("bad_request", "top/offset must be integers", status=400)
        top = max(0, min(top, 10000))      # clamp to [0, 10000]
        offset = max(0, offset)            # offset >= 0
        dates = {k: qs.get(k) for k in
                 ("created_after", "created_before", "modified_after", "modified_before") if qs.get(k)} or None
        res = query.list_items(proj_id, keyword=qs.get("keyword"), type_arg=qs.get("type"),
                               dates=dates, top=top, offset=offset)
        return self._ok(res)

    def _query_search(self, proj_id):
        body, _ = self._body_or_query()
        kw = body.get("keyword")
        if isinstance(kw, str):
            kw = [kw]
        res = query.hybrid_search(
            proj_id, keyword=kw, expr=body.get("expr"), query=body.get("query"),
            type_arg=body.get("type"), field=body.get("field", "all"),
            match=body.get("match", "any"), top=int(body.get("top", 0)),
            max_distance=float(body.get("max_distance", config.VEC_MAX_DISTANCE)),
            dates=body.get("dates"))
        return self._ok(res)

    def _query_semantic(self, proj_id):
        body, _ = self._body_or_query()
        res = query.semantic_search(
            proj_id, query=body.get("query"), type_arg=body.get("type"),
            top=int(body.get("top", 0)),
            max_distance=float(body.get("max_distance", config.VEC_MAX_DISTANCE)),
            dates=body.get("dates"))
        return self._ok(res)

    def _query_sql(self, proj_id):
        body, _ = self._body_or_query()
        res = query.run_sql(proj_id, body.get("sql", ""))
        return self._ok(res)

    # ---- admin surface: per-project ----------------------------------------
    def _admin_projects_overview(self):
        out = []
        for pid in cache.cached_project_ids():
            meta = cache.read_meta(pid) or {}
            vst = vectors.index_state(pid)[0]
            out.append({"project": pid, "name": meta.get("project_name"),
                        "state": cache.cache_state(pid)["state"],
                        "item_count": meta.get("item_count"),
                        "last_sync_at": meta.get("last_sync_at"),
                        "vectors": vst})
        return self._ok({"projects": out, "count": len(out)})

    def _admin_project(self, method, proj_token, sub):
        # resolve project name -> id via the Jama list (admin needs the real id)
        try:
            proj_id = int(proj_token) if str(proj_token).isdigit() else \
                      jama_client.resolve_project_id(proj_token)["id"]
        except network.NetworkError:
            raise  # preserve the network_error
        except (ValueError, RuntimeError) as e:
            return self._err("unresolved", str(e), status=400)
        if sub == "/init" and method == "POST":
            return self._admin_build("init", proj_id)
        if sub == "/rebuild" and method == "POST":
            return self._admin_build("rebuild", proj_id)
        if sub == "/update" and method == "POST":
            return self._admin_build("update", proj_id)
        if sub in ("", "/status") and method == "GET":
            return self._admin_status(proj_id)
        if sub == "/vectors/status" and method == "GET":
            return self._ok(vectors.status(proj_id))
        if sub == "/vectors/build" and method == "POST":
            return self._vectors_build_job(proj_id, rebuild=False)
        if sub == "/vectors/rebuild" and method == "POST":
            return self._vectors_build_job(proj_id, rebuild=True)
        if sub == "/vectors" and method == "DELETE":
            removed = vectors.purge_index(proj_id)
            return self._ok({"ok": True, "removed": removed, "project": proj_id})
        if method == "DELETE" and sub in ("", "/purge"):
            n = cache.purge_project(proj_id)
            return self._ok({"ok": True, "removed_files": n, "project": proj_id})
        return self._err("not_found", f"no admin route for {method} {sub}", status=404)

    def _admin_build(self, kind, proj_id, *, no_vectors=None, prune=None):
        """Submit an init/rebuild/update job. Returns the job_id for polling.

        no_vectors/prune default to None -> read from the JSON body (single-project
        POST path). The batch path passes them explicitly so each project in the
        batch shares the same flags without re-reading the (batch) body."""
        body, _ = self._body_or_query()
        if not credentials.is_logged_in():
            return self._err("not_logged_in", "no credentials; POST /api/auth/login first", status=401)
        # resolve the project name (for progress labels + meta)
        try:
            pr = jama_client.resolve_project_id(str(proj_id))
            name = pr["name"]
            proj_id = pr["id"]
        except network.NetworkError:
            raise  # preserve the network_error
        except RuntimeError as e:
            return self._err("unresolved", str(e), status=400)
        if no_vectors is None:
            no_vectors = bool(body.get("no_vectors"))
        if prune is None:
            prune = bool(body.get("prune_deleted"))
        # gate: init on an existing cache is a no-op; update on a missing cache needs init first
        st = cache.cache_state(proj_id)["state"]
        if kind == "init" and st == "present":
            return self._ok({"ok": True, "state": "present", "project": proj_id,
                             "message": "already initialized; use rebuild or update"})
        if kind == "update" and st == "missing":
            return self._err("no_cache", "no cache yet; init first",
                             hint=f"POST /api/admin/projects/{proj_id}/init", status=409)
        # don't stack duplicate jobs on the same project (per-project lock would only
        # serialize them, not bound the count) -> 409 busy if one is already queued/running
        if any(j.get("project") == proj_id and j.get("state") in ("queued", "running")
               for j in jobs.list_jobs(limit=200)):
            return self._err("busy", f"project {proj_id} already has a queued/running job",
                             status=409)
        runner = self._make_runner(kind, proj_id, name, no_vectors, prune)
        jid = jobs.submit(kind, proj_id, runner)
        return self._ok({"job_id": jid, "state": "queued", "project": proj_id, "kind": kind})

    def _make_runner(self, kind, proj_id, name, no_vectors, prune):
        """Build the runner callable for an admin build job.

        Marks the project as syncing so the query surface returns 503 (matching the
        auto-sync contract in DESIGN.md §8.5) for the duration of the build."""
        from . import scheduler

        def runner(progress, is_cancelled):
            scheduler._mark_syncing(proj_id, True)
            try:
                if is_cancelled():
                    raise jobs.Cancelled()
                if kind == "rebuild":
                    # force: clear existing cache first so it's a clean re-download
                    cache.purge_project(proj_id)
                if kind in ("init", "rebuild"):
                    res = cache.build_db(proj_id, name, concurrency=config.CONCURRENCY_DEFAULT,
                                         progress=progress)
                    if not no_vectors:
                        from . import vectors
                        vstate = vectors.index_state(proj_id)[0]
                        if vstate == "ready":
                            vectors.refresh_vectors(proj_id, progress=progress)
                        else:
                            vectors.build_vectors(proj_id, progress=progress)
                    if prune:
                        rec = cache.reconcile_deletions(proj_id, name)
                        res["pruned_deleted"] = rec.get("deleted", 0)
                else:  # update -> unified sync entry (shared with the auto-scheduler)
                    res = cache.sync_project(proj_id, name, progress=progress,
                                             no_vectors=no_vectors, prune=prune)
                return res
            finally:
                scheduler._mark_syncing(proj_id, False)
        return runner

    # ---- sync schedule management -------------------------------------------
    def _sync_resolve(self, proj_token):
        """Resolve a sync-route project token to an int id, using cached projects
        offline (sync only applies to already-built projects). Raises ValueError."""
        tok = str(proj_token).strip()
        if tok.isdigit():
            return int(tok)
        tok_low = tok.lower()
        for pid in cache.cached_project_ids():
            meta = cache.read_meta(pid) or {}
            if tok_low in (meta.get("project_name") or "").lower():
                return pid
        raise ValueError(f"cannot resolve project '{tok}' (sync needs an existing cache)")

    def _sync_route(self, method, proj_token):
        from . import scheduler, sync_config
        # /run sub-action: "123/run" -> trigger an immediate sync for project 123
        is_run = proj_token.endswith("/run")
        token = proj_token[:-4] if is_run else proj_token
        try:
            proj_id = self._sync_resolve(token)
        except ValueError as e:
            return self._err("unresolved", str(e), status=400)
        if method == "GET":
            for s in scheduler.get_status():
                if s["project"] == proj_id:
                    return self._ok(s)
            return self._err("no_cache", f"no cache for project {proj_id}",
                             hint=f"POST /api/admin/projects/{proj_id}/init", status=409)
        if method == "POST":
            if is_run:
                if not credentials.is_logged_in():
                    return self._err("not_logged_in", "no credentials; POST /api/auth/login first", status=401)
                if cache.cache_state(proj_id)["state"] != "present":
                    return self._err("no_cache", f"no cache for project {proj_id}", status=409)
                jid = scheduler.submit_now(proj_id)
                if jid is None:
                    return self._err("busy", f"project {proj_id} already syncing or has a running job",
                                     status=409)
                return self._ok({"job_id": jid, "project": proj_id, "kind": "auto-sync"})
            body, _ = self._body_or_query()
            e = sync_config.set_fields(proj_id,
                                       enabled=_as_bool(body.get("enabled")),
                                       interval=body.get("interval"),
                                       no_vectors=_as_bool(body.get("no_vectors")),
                                       prune=_as_bool(body.get("prune")))
            return self._ok(e)
        if method == "DELETE":
            sync_config.remove(proj_id)
            return self._ok({"ok": True, "removed": proj_id})
        return self._err("method_not_allowed", f"{method} not allowed", status=405)

    def _admin_status(self, proj_id):
        info = cache.cache_state(proj_id)
        out = {"project": proj_id, "state": info["state"]}
        if info["state"] == "present":
            m = info["meta"]
            out.update(name=m.get("project_name"), items=m.get("item_count"),
                       fields=m.get("field_kv_count"), links=m.get("relationship_count"),
                       last_sync_at=m.get("last_sync_at"),
                       watermark=(m.get("watermark") or "")[:19],
                       size_mb=round(info["db"].stat().st_size / 1048576, 2))
        out["vectors"] = vectors.status(proj_id)
        return self._ok(out)

    # ---- auth verify --------------------------------------------------------
    def _auth_verify(self):
        """Validate stored creds by fetching a token (the sole permitted non-GET,
        authentication only). Returns ok/fail; never returns the token."""
        if not credentials.is_logged_in():
            return self._err("not_logged_in", "no credentials; POST /api/auth/login first", status=401)
        try:
            cr = credentials.load_credentials()
            credentials.fetch_token(cr["JAMA_BASE"], cr["JAMA_CLIENT_ID"], cr["JAMA_CLIENT_SECRET"])
        except network.NetworkError:
            raise  # preserve the network_error (503)
        except Exception as e:
            return self._err("verify_failed", str(e), status=401)
        return self._ok({"ok": True, "base": cr["JAMA_BASE"].rstrip("/")})

    # ---- cache ops ----------------------------------------------------------
    def _resolve_admin_pid(self, parsed, required=False):
        """Resolve an optional ?project= id-or-name to an int id for cache/vectors
        admin ops (offline-first over cached projects). Returns int or None.
        Raises ValueError (-> 400) only when required and unresolvable."""
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        tok = qs.get("project")
        if not tok:
            if required:
                raise ValueError("--project is required")
            return None
        if str(tok).isdigit():
            return int(tok)
        tok_low = str(tok).lower()
        for pid in cache.cached_project_ids():
            meta = cache.read_meta(pid) or {}
            if tok_low in (meta.get("project_name") or "").lower():
                return pid
        raise ValueError(f"cannot resolve project '{tok}' offline (no matching cache)")

    def _cache_verify(self, parsed):
        try:
            pid = self._resolve_admin_pid(parsed, required=False)
        except ValueError as e:
            return self._err("unresolved", str(e), status=400)
        pids = [pid] if pid is not None else cache.cached_project_ids()
        if not pids:
            return self._ok({"projects": [], "count": 0, "ok": True})
        out, any_fail = [], False
        for p in pids:
            v = cache.verify_cache(p)
            if not v["ok"]:
                any_fail = True
            out.append({"project": p, "ok": v["ok"], "checks": v["checks"]})
        return self._ok({"projects": out, "count": len(out), "ok": not any_fail})

    def _cache_inspect(self, parsed):
        try:
            pid = self._resolve_admin_pid(parsed, required=True)
        except ValueError as e:
            return self._err("unresolved", str(e), status=400)
        return self._ok(cache.inspect_cache(pid))

    def _vectors_overview(self, parsed):
        """Vector-index status across all (or one) cached projects."""
        try:
            pid = self._resolve_admin_pid(parsed, required=False)
        except ValueError as e:
            return self._err("unresolved", str(e), status=400)
        pids = [pid] if pid is not None else cache.cached_project_ids()
        return self._ok({"projects": [{"project": p, "status": vectors.status(p)} for p in pids],
                         "count": len(pids)})

    # ---- model status / redownload -----------------------------------------
    def _model_download_runner(self):
        """Runner: ensure deps + load the embedder (downloads the ~210MB model
        on first load). Used by both /download and /redownload."""
        def runner(progress, is_cancelled):
            if is_cancelled():
                raise jobs.Cancelled()
            vectors.ensure_vectors()
            vectors.get_embedder()
            return vectors.model_status()
        return runner

    def _model_redownload_runner(self):
        """Runner: purge the model cache then re-download+load (fresh fetch)."""
        def runner(progress, is_cancelled):
            if is_cancelled():
                raise jobs.Cancelled()
            vectors.purge_model()
            vectors.ensure_vectors()
            vectors.get_embedder()
            return vectors.model_status()
        return runner

    def _model_status(self):
        """Model download state + capability. Overlays 'downloading' (a running
        model-download/redownload job) on the filesystem state from vectors."""
        base = vectors.model_status()
        fs_state = vectors.model_state()           # absent | incomplete | ready
        # a running model-download/redownload job flips the displayed state to
        # 'downloading' regardless of what's on disk right now.
        downloading = any(j.get("kind") in ("model-download", "model-redownload")
                          and j.get("state") in ("queued", "running")
                          for j in jobs.list_jobs(limit=200))
        state = "downloading" if downloading else fs_state
        base.update({"state": state, "fs_state": fs_state,
                     "downloading": downloading, "capability": vectors.vector_capability()})
        return self._ok(base)

    # ---- batch build (multi-project init/rebuild/update) -------------------
    def _admin_batch_build(self):
        """Submit init/rebuild/update for several projects at once.

        body: {projects: [id|name, ...], kind: "init"|"rebuild"|"update",
               no_vectors: bool, prune: bool}
        Each project is submitted as its own job (per-project lock serializes
        same-project builds). Projects that can't be resolved/submitted are
        returned in `skipped` with a reason; the rest go to `submitted` with
        their job_id. Sends ONE response for the whole batch (does NOT delegate
        to _admin_build, which sends its own response)."""
        body, _ = self._body_or_query()
        kind = body.get("kind")
        if kind not in ("init", "rebuild", "update"):
            return self._err("bad_request", "kind must be init|rebuild|update", status=400)
        pids = body.get("projects") or []
        if not isinstance(pids, list) or not pids:
            return self._err("bad_request", "projects must be a non-empty list of ids/names", status=400)
        if not credentials.is_logged_in():
            return self._err("not_logged_in", "no credentials; POST /api/auth/login first", status=401)
        no_vectors = bool(body.get("no_vectors"))
        prune = bool(body.get("prune"))
        submitted, skipped = [], []
        for tok in pids:
            res = self._submit_one_build(kind, tok, no_vectors, prune)
            # res is None on success (job submitted) or an error string (skipped)
            if res is None:
                submitted.append({"project": tok, "kind": kind})
            else:
                skipped.append({"project": tok, "reason": res})
        return self._ok({"kind": kind, "submitted": submitted, "skipped": skipped,
                         "submitted_count": len(submitted), "skipped_count": len(skipped)})

    def _submit_one_build(self, kind, tok, no_vectors, prune):
        """Resolve + gate + submit ONE build job (shared by single + batch paths).
        Returns None on success (job submitted), or an error string (skipped).
        Does NOT send an HTTP response — callers decide. Raises NetworkError on
        a Jama network failure (callers let it propagate to the 503 handler)."""
        try:
            proj_id = int(tok) if str(tok).strip().isdigit() else \
                      jama_client.resolve_project_id(tok)["id"]
            pr = jama_client.resolve_project_id(str(proj_id))
            name = pr["name"]; proj_id = pr["id"]
        except network.NetworkError:
            raise
        except (ValueError, RuntimeError, TypeError) as e:
            return f"unresolved: {e}"
        st = cache.cache_state(proj_id)["state"]
        if kind == "init" and st == "present":
            return "already initialized"
        if kind == "update" and st == "missing":
            return "no cache yet; init first"
        if any(j.get("project") == proj_id and j.get("state") in ("queued", "running")
               for j in jobs.list_jobs(limit=200)):
            return "already has a queued/running job"
        runner = self._make_runner(kind, proj_id, name, no_vectors, prune)
        jobs.submit(kind, proj_id, runner)
        return None

    # ---- force shutdown (GUI "关闭服务") ------------------------------------
    def _shutdown(self):
        """Self-terminate the service so the GUI can stop a service it didn't
        launch (no child PID to kill). Sends 200 first, then os._exit(0) ~0.5s
        later on a daemon thread — the delay lets the response flush before the
        socket/server die. os._exit (not sys.exit) skips finally/atexit handlers
        so a stuck job thread or open SQLite handle can't hang the shutdown."""
        def _die():
            time.sleep(0.5)
            os._exit(0)
        threading.Thread(target=_die, name="self-shutdown", daemon=True).start()
        return self._ok({"shutting_down": True})

    # ---- generic + vector build jobs ----------------------------------------
    def _submit_simple_job(self, kind, project, runner):
        """Submit a non-build background job (deps-install / model-download) with a
        caller-provided runner(progress, is_cancelled). Returns the job_id. project
        may be None (no per-project lock); vector builds use _vectors_build_job."""
        jid = jobs.submit(kind, project, runner)
        return self._ok({"job_id": jid, "state": "queued", "project": project, "kind": kind})

    def _vectors_build_job(self, proj_id, *, rebuild=False):
        """Submit an async vectors build (or purge+rebuild) job for a project.
        Serialized with the project's other build jobs via jobs' per-project lock;
        does NOT toggle the syncing flag (it's not a cache sync)."""
        if cache.cache_state(proj_id)["state"] != "present":
            return self._err("no_cache", f"no main cache for project {proj_id}; init first",
                             hint=f"POST /api/admin/projects/{proj_id}/init", status=409)
        # don't stack a duplicate job on the same project
        if any(j.get("project") == proj_id and j.get("state") in ("queued", "running")
               for j in jobs.list_jobs(limit=200)):
            return self._err("busy", f"project {proj_id} already has a queued/running job",
                             status=409)

        def runner(progress, is_cancelled):
            if is_cancelled():
                raise jobs.Cancelled()
            if rebuild:
                vectors.purge_index(proj_id)
            # refresh if the index already exists (same shape as the CLI build path)
            if vectors.index_state(proj_id)[0] == "ready" and not rebuild:
                return vectors.refresh_vectors(proj_id, progress=progress)
            return vectors.build_vectors(proj_id, progress=progress)
        jid = jobs.submit("vectors-build", proj_id, runner)
        return self._ok({"job_id": jid, "state": "queued", "project": proj_id,
                         "kind": "vectors-rebuild" if rebuild else "vectors-build"})


# ---- server bootstrap -------------------------------------------------------
def make_server(host=config.DEFAULT_HOST, port=config.DEFAULT_PORT):
    return ThreadingHTTPServer((host, port), Handler)


def serve(host=config.DEFAULT_HOST, port=config.DEFAULT_PORT):
    from . import scheduler
    # Clean up orphaned temp files from a previous crash before starting.
    cleaned = cache.cleanup_temps()
    if cleaned["removed"]:
        print(f"[jama-query] cleaned {cleaned['removed']} orphaned temp file(s)")
    httpd = make_server(host, port)
    scheduler.start()
    print(f"[jama-query] serving on http://{host}:{port}  (data dir: {config.user_data_dir()})")
    print(f"[jama-query] auto-sync scheduler started (tick={config.SYNC_TICK}s, "
          f"default interval={config.SYNC_DEFAULT_INTERVAL}s)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[jama-query] shutting down...")
    finally:
        scheduler.stop()
        httpd.server_close()
