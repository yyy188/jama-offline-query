#!/usr/bin/env python3
"""jama_query.py — a QUERY-ONLY client for the Jama query service.

This skill client is read-only by construction: it has NO login/init/update/rebuild
subcommands. It only talks to the read-only QUERY surface of the local Jama query
service (GET /api/projects, GET/POST /api/projects/:p/...). Building / refreshing
caches, logging in, etc. are the OPERATOR's job (run `python -m server admin ...`),
NOT this skill's — if a query returns 409 "no_cache"/"no_vector_index", surface the
hint to the user; do NOT try to fix it from here.

Server address: $JAMA_QUERY_SERVER (default http://127.0.0.1:8787).

Commands:
    projects [--name REGEX]                              list Jama projects -> get the id
    status   --project <id|name>                         cache state for a project (read-only)
    items    --project <id> [--keyword K] [--type T] ... filter items (no ranking)
    search   --project <id> --keyword a,b | --query "..."   hybrid: FTS+LIKE+semantic (RRF)
    semantic --project <id> --query "..."                pure vector (meaning-based) search
    query    --project <id> --sql "SELECT ..."           read-only SQL (counts/stats/joins)
    ping                                                is the service up?

USE THIS WHEN: the user names a specific project and wants to find/list/count/filter
its Jama items — especially repeated queries. The service holds the cache + creds.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_SERVER = "http://127.0.0.1:8787"


def server_base():
    return os.environ.get("JAMA_QUERY_SERVER", DEFAULT_SERVER).rstrip("/")


# Populated from CLI args in main(); defaults make _request usable standalone.
_RETRIES = 3          # how many times to retry a 503-syncing before giving up
_AS_JSON = False      # when True, errors are emitted as JSON on stdout


def _emit_error(err, exit_code):
    """Print an error. In --json mode, emit a JSON object on stdout (so agents
    parsing stdout always get structured output); otherwise text on stderr."""
    if _AS_JSON:
        sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    else:
        # network_error gets a bilingual, actionable message
        if err.get("error") == "network_error":
            sys.stderr.write(f"网络异常 / Network error: {err.get('message', '')}\n"
                             f"  请检查网络 / VPN / 翻墙后重试。\n")
        else:
            sys.stderr.write(f"ERROR {err.get('status', exit_code)}: "
                             f"{err.get('error', '')}: {err.get('message', '')}\n")
            if err.get("hint"):
                sys.stderr.write(f"  hint: {err['hint']}\n")
    sys.exit(exit_code)


def _request(method, path, body=None, timeout=120):
    """Issue a request to the query service. On a 503-syncing response, auto-retry
    with backoff up to _RETRIES times (syncs are usually seconds); other errors
    fail fast. In --json mode, failures are emitted as JSON on stdout."""
    url = server_base() + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}

    for attempt in range(_RETRIES + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                err = {"error": f"HTTP {e.code}", "message": e.reason}
            err["status"] = e.code
            # 503-syncing is expected & transient -> retry with backoff (unless disabled).
            if e.code == 503 and err.get("error") == "syncing" and attempt < _RETRIES:
                wait = 2 * (attempt + 1)  # 2s, 4s, 6s
                sys.stderr.write(f"project is syncing, retrying in {wait}s "
                                 f"(attempt {attempt + 1}/{_RETRIES})...\n")
                sys.stderr.flush()
                time.sleep(wait)
                continue
            if e.code == 503 and err.get("error") == "syncing" and _RETRIES > 0:
                # retried but still syncing after exhausting retries
                err["message"] = (err.get("message", "") +
                                  f" (still syncing after {_RETRIES} retries)")
            # network_error gets its own exit code (4); syncing/other stay by status
            if err.get("error") == "network_error":
                _emit_error(err, 4)
            _emit_error(err, 503 if e.code == 503 else 2)
        except urllib.error.URLError as e:
            _emit_error({"error": "unreachable",
                         "message": f"cannot reach {server_base()}: {e}",
                         "hint": "start it with: python -m server serve"}, 3)
    # unreachable (loop exhausted without return/exit)
    _emit_error({"error": "unreachable", "message": "request failed"}, 3)


def _p(*a):
    print(*a)


# ---- commands ---------------------------------------------------------------
def cmd_projects(args):
    qs = f"?name={urllib.parse.quote(args.name)}" if args.name else ""
    res = _request("GET", f"/api/projects{qs}")
    for p in res.get("projects", []):
        _p(f"{p['id']:<8} {p.get('key', ''):<12} {p['name']}")
    _p(f"({res.get('count', 0)} project(s))")


def cmd_status(args):
    res = _request("GET", f"/api/projects/{_enc(args.project)}/status")
    if args.json:
        _p(json.dumps(res, ensure_ascii=False, indent=2)); return
    _p(f"project {res.get('project')}  {res.get('name', '')}")
    _p(f"  items={res.get('item_count')}  last_sync={res.get('last_sync_at')}  "
       f"watermark={res.get('watermark', '')}")


def cmd_items(args):
    qs = {"top": str(args.top), "offset": str(args.offset)}
    if args.keyword:
        qs["keyword"] = args.keyword
    if args.type:
        qs["type"] = args.type
    for k in ("created_after", "created_before", "modified_after", "modified_before"):
        v = getattr(args, k, None)
        if v:
            qs[k] = v
    q = "?" + urllib.parse.urlencode(qs)
    res = _request("GET", f"/api/projects/{_enc(args.project)}/items{q}")
    if args.json:
        _p(json.dumps(res, ensure_ascii=False, indent=2)); return
    _p(f"{res.get('count', 0)} of {res.get('total', 0)} item(s)")
    for it in res.get("items", []):
        _p(f"  {it['id']:<8} {it.get('documentKey', ''):<14} {it.get('typeKey', ''):<6} "
            f"{it.get('name', '')[:60]}")


def cmd_search(args):
    body = {"field": args.field, "match": args.match, "top": args.top,
            "max_distance": args.max_distance}
    if args.keyword:
        body["keyword"] = args.keyword
    if args.expr:
        body["expr"] = args.expr
    if args.query:
        body["query"] = args.query
    if args.type:
        body["type"] = args.type
    if any(getattr(args, k, None) for k in
           ("created_after", "created_before", "modified_after", "modified_before")):
        body["dates"] = {k: getattr(args, k) for k in
                         ("created_after", "created_before", "modified_after", "modified_before")
                         if getattr(args, k, None)}
    res = _request("POST", f"/api/projects/{_enc(args.project)}/search", body)
    if args.json:
        _p(json.dumps(res, ensure_ascii=False, indent=2)); return
    _p(f"{res.get('count', 0)} match(es)  legs={res.get('legs', {})}")
    for m in res.get("matches", []):
        _p(f"  {m['id']:<8} {m.get('documentKey', ''):<14} {m.get('typeKey', ''):<6} "
            f"score={m.get('score', ''):<8} via={m.get('via', ''):<14} {m.get('name', '')[:50]}")


def cmd_semantic(args):
    body = {"query": args.query, "top": args.top, "max_distance": args.max_distance}
    if args.type:
        body["type"] = args.type
    if any(getattr(args, k, None) for k in
           ("created_after", "created_before", "modified_after", "modified_before")):
        body["dates"] = {k: getattr(args, k) for k in
                         ("created_after", "created_before", "modified_after", "modified_before")
                         if getattr(args, k, None)}
    res = _request("POST", f"/api/projects/{_enc(args.project)}/semantic", body)
    if args.json:
        _p(json.dumps(res, ensure_ascii=False, indent=2)); return
    _p(f"{res.get('count', 0)} match(es)  (max_distance={res.get('max_distance')})")
    for m in res.get("matches", []):
        _p(f"  {m['id']:<8} {m.get('documentKey', ''):<14} {m.get('typeKey', ''):<6} "
            f"score={m.get('score', ''):<8} {m.get('name', '')[:50]}")


def cmd_query(args):
    res = _request("POST", f"/api/projects/{_enc(args.project)}/query", {"sql": args.sql})
    if args.json:
        _p(json.dumps(res, ensure_ascii=False, indent=2)); return
    cols = res.get("columns", [])
    if cols:
        _p("  ".join(c[:20].ljust(20) for c in cols))
    for row in res.get("rows", []):
        _p("  ".join(str(row.get(c, ""))[:20].ljust(20) for c in cols))
    _p(f"({res.get('count', 0)} row(s))")


def cmd_ping(args):
    res = _request("GET", "/api/health")
    if args.json:
        _p(json.dumps(res, ensure_ascii=False, indent=2)); return
    _p(f"service: {res.get('status')}  version={res.get('version')}  "
       f"logged_in={res.get('auth', {}).get('logged_in')}  "
       f"vector_deps={res.get('vector_deps')}  cached_projects={res.get('cached_projects')}")


def _enc(s):
    return urllib.parse.quote(str(s), safe="")


def _add_date_args(sp):
    for k in ("created-after", "created-before", "modified-after", "modified-before"):
        sp.add_argument(f"--{k}", dest=k.replace("-", "_"), default=None, metavar="DATE",
                        help="YYYY-MM-DD (a bare date for an upper bound includes the whole day)")


def _add_retry_args(sp):
    """Add --retries / --no-retry to a subcommand (503-syncing auto-retry control)."""
    sp.add_argument("--retries", type=int, default=3,
                    help="retry count on 503-syncing (default 3); 0 = no retry")
    sp.add_argument("--no-retry", action="store_true",
                    help="disable 503 auto-retry (fail immediately)")


def build_parser():
    p = argparse.ArgumentParser(prog="jama_query.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("projects", help="list Jama projects (-> get the id)")
    sp.add_argument("--name", default=None, help="regex to filter by name")
    sp.set_defaults(fn=cmd_projects)

    sp = sub.add_parser("status", help="read-only cache state for a project")
    sp.add_argument("--project", required=True)
    sp.add_argument("--json", action="store_true")
    _add_retry_args(sp)
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("items", help="filter items (no ranking)")
    sp.add_argument("--project", required=True)
    sp.add_argument("--keyword", default=None)
    sp.add_argument("--type", default=None)
    sp.add_argument("--top", type=int, default=200)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--json", action="store_true")
    _add_date_args(sp)
    _add_retry_args(sp)
    sp.set_defaults(fn=cmd_items)

    sp = sub.add_parser("search", help="hybrid search (FTS + LIKE + semantic)")
    sp.add_argument("--project", required=True)
    sp.add_argument("--keyword", default=None, help="comma-separated keywords")
    sp.add_argument("--expr", default=None, help='boolean: (a or b) and not c')
    sp.add_argument("--query", default=None, help="natural-language text (vector leg)")
    sp.add_argument("--match", choices=["any", "all"], default="any")
    sp.add_argument("--field", choices=["name", "all"], default="all")
    sp.add_argument("--type", default=None)
    sp.add_argument("--top", type=int, default=0, help="0 = no cap")
    sp.add_argument("--max-distance", type=float, default=0.30, dest="max_distance")
    sp.add_argument("--json", action="store_true")
    _add_date_args(sp)
    _add_retry_args(sp)
    sp.set_defaults(fn=cmd_search)

    sp = sub.add_parser("semantic", help="pure vector (meaning-based) search")
    sp.add_argument("--project", required=True)
    sp.add_argument("--query", required=True)
    sp.add_argument("--type", default=None)
    sp.add_argument("--top", type=int, default=0)
    sp.add_argument("--max-distance", type=float, default=0.30, dest="max_distance")
    sp.add_argument("--json", action="store_true")
    _add_date_args(sp)
    _add_retry_args(sp)
    sp.set_defaults(fn=cmd_semantic)

    sp = sub.add_parser("query", help="read-only SQL")
    sp.add_argument("--project", required=True)
    sp.add_argument("--sql", required=True)
    sp.add_argument("--json", action="store_true")
    _add_retry_args(sp)
    sp.set_defaults(fn=cmd_query)

    sp = sub.add_parser("ping", help="is the service up?")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_ping)
    return p


def main(argv=None):
    global _RETRIES, _AS_JSON
    a = build_parser().parse_args(argv)
    # inject retry + json-mode settings from the chosen subcommand (defaults apply
    # for subcommands without these flags, e.g. ping/projects)
    _RETRIES = 0 if getattr(a, "no_retry", False) else getattr(a, "retries", 3)
    _AS_JSON = getattr(a, "json", False)
    a.fn(a)


if __name__ == "__main__":
    main()
