"""HTTP client for the admin UI — talks to the local `server` HTTP service.

Modeled on `jama_query_skill/jama_query.py`'s `_request` (same 503-syncing
auto-retry, same error-envelope shape), but extended to the full admin surface.
This is the ONLY place the GUI touches the network — the rest of the GUI calls
these typed wrappers, so Jama stays read-only by construction (no jama_client
import here).

All calls return the parsed JSON body on success and raise `ApiClientError`
(StatusCodeError subclass, carries .status + .code + .hint) or
`ApiUnreachableError` on failure. Callers show these in a log pane / banner.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SERVER = "http://127.0.0.1:8787"


def server_base():
    import os
    return os.environ.get("JAMA_QUERY_SERVER", DEFAULT_SERVER).rstrip("/")


class ApiUnreachableError(RuntimeError):
    """The HTTP service is not running / not reachable."""


class StatusCodeError(RuntimeError):
    """A non-2xx HTTP response. Carries status code + machine error code + hint."""
    def __init__(self, status, err):
        self.status = status
        self.code = (err or {}).get("error", f"HTTP {status}")
        self.hint = (err or {}).get("hint")
        super().__init__((err or {}).get("message", "") or self.code)


# Default retry count on 503-syncing (syncs are usually seconds). 0 = no retry.
SYNC_RETRIES = 3


def _request(method, path, body=None, timeout=30, sync_retries=SYNC_RETRIES):
    """Issue a request to the service. On 503-syncing, auto-retry with backoff.
    Returns parsed JSON. Raises ApiUnreachableError / StatusCodeError."""
    url = server_base() + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    for attempt in range(sync_retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                txt = r.read().decode("utf-8")
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                err = {"message": e.reason}
            if e.code == 503 and err.get("error") == "syncing" and attempt < sync_retries:
                time.sleep(2 * (attempt + 1))  # 2s, 4s, 6s
                continue
            raise StatusCodeError(e.code, err)
        except urllib.error.URLError as e:
            raise ApiUnreachableError(f"cannot reach {server_base()}: {e}")


def _enc(s):
    return urllib.parse.quote(str(s), safe="")


def _qs(params):
    pairs = [(k, v) for k, v in params.items() if v is not None]
    return ("?" + urllib.parse.urlencode(pairs)) if pairs else ""


# ---- typed endpoint wrappers (one per admin surface) ------------------------
class HttpClient:
    """All admin/monitor HTTP calls, grouped. Methods raise on failure."""

    # -- liveness / config ---------------------------------------------------
    def health(self):
        return _request("GET", "/api/health", timeout=15)

    def config(self):
        return _request("GET", "/api/config")

    # -- auth ----------------------------------------------------------------
    def auth_status(self):
        return _request("GET", "/api/auth/status")

    def login(self, base, client_id, client_secret):
        return _request("POST", "/api/auth/login",
                        {"base": base, "client_id": client_id, "client_secret": client_secret})

    def logout(self):
        return _request("POST", "/api/auth/logout")

    def auth_verify(self):
        return _request("POST", "/api/auth/verify")

    # -- projects / projects overview ---------------------------------------
    def projects_list(self, name=None):
        return _request("GET", "/api/projects" + _qs({"name": name}))

    def admin_projects(self):
        return _request("GET", "/api/admin/projects")

    def project_status(self, proj_id):
        return _request("GET", f"/api/projects/{_enc(proj_id)}/status")

    # -- builds (async jobs) -------------------------------------------------
    def build(self, proj_id, kind, *, no_vectors=False, prune=False):
        return _request("POST", f"/api/admin/projects/{_enc(proj_id)}/{kind}",
                        {"no_vectors": no_vectors, "prune_deleted": prune})

    def purge_project(self, proj_id):
        return _request("DELETE", f"/api/admin/projects/{_enc(proj_id)}")

    def batch_build(self, projects, kind, *, no_vectors=False, prune=False):
        """Submit init/rebuild/update for several projects at once. `projects` is
        a list of ids/names. Returns {submitted, skipped, ...}."""
        return _request("POST", "/api/admin/projects/batch",
                        {"projects": projects, "kind": kind,
                         "no_vectors": no_vectors, "prune": prune})

    # -- sync schedule -------------------------------------------------------
    def sync_list(self):
        return _request("GET", "/api/admin/sync")

    def sync_show(self, proj_id):
        return _request("GET", f"/api/admin/sync/{_enc(proj_id)}")

    def sync_set(self, proj_id, **fields):
        return _request("POST", f"/api/admin/sync/{_enc(proj_id)}", fields)

    def sync_run(self, proj_id):
        return _request("POST", f"/api/admin/sync/{_enc(proj_id)}/run")

    def sync_remove(self, proj_id):
        return _request("DELETE", f"/api/admin/sync/{_enc(proj_id)}")

    # -- jobs ----------------------------------------------------------------
    def jobs_list(self):
        return _request("GET", "/api/admin/jobs")

    def job_show(self, job_id):
        return _request("GET", f"/api/admin/jobs/{_enc(job_id)}")

    def job_cancel(self, job_id):
        return _request("DELETE", f"/api/admin/jobs/{_enc(job_id)}")

    def jobs_purge(self):
        return _request("DELETE", "/api/admin/jobs")

    def shutdown(self):
        """Ask the service to self-terminate (POST /api/admin/shutdown). Works
        for ANY service — GUI-launched child OR externally started — because the
        service exits itself rather than us killing a PID we may not hold.
        sync_retries=0: don't retry on the (expected) connection drop as it dies."""
        return _request("POST", "/api/admin/shutdown", sync_retries=0)

    # -- doctor / cache / vectors / deps / model -----------------------------
    def doctor(self):
        return _request("GET", "/api/admin/doctor", timeout=120)

    def cache_verify(self, project=None):
        return _request("GET", "/api/admin/cache/verify" + _qs({"project": project}), timeout=120)

    def cache_inspect(self, project):
        return _request("GET", "/api/admin/cache/inspect" + _qs({"project": project}))

    def cache_cleanup(self):
        return _request("POST", "/api/admin/cache/cleanup")

    def cache_purge_all(self):
        return _request("DELETE", "/api/admin/cache" + _qs({"all": "true"}))

    def vectors_overview(self, project=None):
        return _request("GET", "/api/admin/vectors" + _qs({"project": project}))

    def vectors_status(self, proj_id):
        return _request("GET", f"/api/admin/projects/{_enc(proj_id)}/vectors/status")

    def vectors_build(self, proj_id):
        return _request("POST", f"/api/admin/projects/{_enc(proj_id)}/vectors/build")

    def vectors_rebuild(self, proj_id):
        return _request("POST", f"/api/admin/projects/{_enc(proj_id)}/vectors/rebuild")

    def vectors_purge(self, proj_id):
        return _request("DELETE", f"/api/admin/projects/{_enc(proj_id)}/vectors")

    def deps_status(self):
        return _request("GET", "/api/admin/deps")

    def deps_install(self):
        return _request("POST", "/api/admin/deps/install")

    def model_status(self):
        return _request("GET", "/api/admin/model")

    def model_download(self):
        return _request("POST", "/api/admin/model/download")

    def model_redownload(self):
        return _request("POST", "/api/admin/model/redownload")

    def model_purge(self):
        return _request("DELETE", "/api/admin/model")

    # -- read-only query console --------------------------------------------
    def list_types(self, proj_id):
        """Distinct (typeKey, typeName) in a project's cache — for the type dropdown."""
        return _request("GET", f"/api/projects/{_enc(proj_id)}/types")

    def query_items(self, proj_id, **qs):
        return _request("GET", f"/api/projects/{_enc(proj_id)}/items" + _qs(qs))

    def query_search(self, proj_id, body):
        return _request("POST", f"/api/projects/{_enc(proj_id)}/search", body)

    def query_semantic(self, proj_id, body):
        return _request("POST", f"/api/projects/{_enc(proj_id)}/semantic", body)

    def query_sql(self, proj_id, sql):
        return _request("POST", f"/api/projects/{_enc(proj_id)}/query", {"sql": sql})
