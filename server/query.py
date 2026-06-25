"""READ-ONLY query engine — the QUERY surface. ZERO sync, ZERO Jama API calls.

This module reads the local SQLite cache only. It NEVER mutates the cache and NEVER
touches the network. If the cache is missing/corrupt or a needed vector index is
absent, it raises QueryError (mapped to HTTP 409 by the server) with an actionable
hint — it does NOT auto-build or auto-sync (that is the admin surface's job, on
explicit user request).

Search = FTS5/BM25 + LIKE substring + optional semantic (vector), fused by
Reciprocal Rank Fusion and de-duped. Plus a pass-through read-only SQL endpoint.
"""


class QueryError(Exception):
    """Raised when a query cannot be served from the local cache. `hint` carries the
    actionable next command for the client. Mapped to HTTP 409 by the server."""

    def __init__(self, code, message, hint=None):
        super().__init__(message)
        self.code = code        # e.g. "no_cache", "corrupt_cache", "no_vector_index"
        self.hint = hint


import re
import sqlite3

from . import bool_expr, cache, config


# ---- preflight (read-only gate, NO sync) -----------------------------------
def preflight(proj_id, need_vectors=False):
    """Verify the cache (and vector index, if needed) is usable. Raises QueryError
    with an actionable hint otherwise. Does NOT sync, does NOT call Jama."""
    info = cache.cache_state(proj_id)
    if info["state"] == "missing":
        raise QueryError("no_cache", f"no offline cache for project {proj_id}",
                         hint=f"POST /api/admin/projects/{proj_id}/init (or: python -m server admin init --project {proj_id})")
    if info["state"] == "corrupt":
        raise QueryError("corrupt_cache", f"cache for project {proj_id} is unreadable or built by an older schema",
                         hint=f"POST /api/admin/projects/{proj_id}/rebuild (or: python -m server admin rebuild --project {proj_id})")
    if need_vectors:
        from . import vectors
        vstate = vectors.index_state(proj_id)[0]
        if vstate == "absent":
            raise QueryError("no_vector_index", f"no vector index for project {proj_id}",
                             hint=f"POST /api/admin/projects/{proj_id}/update (or: python -m server admin update --project {proj_id})")
        if vstate == "stale":
            raise QueryError("stale_vector_index", f"vector index for project {proj_id} built with a different model",
                             hint=f"POST /api/admin/projects/{proj_id}/rebuild")
    return info["meta"]


# ---- SQL helpers ------------------------------------------------------------
def sql_lit(s):
    """SQL single-quoted literal."""
    return "'" + str(s).replace("'", "''") + "'"


def type_clause(type_arg):
    """Build a 'itemType=.. OR typeKey=..' clause from a comma-separated --type value, or ''."""
    if not type_arg:
        return ""
    parts = [f"itemType = {t}" if t.isdigit() else f"typeKey = {sql_lit(t)} COLLATE NOCASE"
             for t in (x.strip() for x in type_arg.split(",")) if t]
    return "(" + " OR ".join(parts) + ")" if parts else ""


_DATE_INPUT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ].*)?$")


def normalize_dates(dates):
    """Normalize a {created_after, created_before, modified_after, modified_before} dict
    into a 4-tuple of SQL-comparable strings (None when unset). Bare-date upper bounds
    are widened with 'T99' so the whole day is included. Returns None if all unset."""
    if not dates:
        return None
    raw = {k: dates.get(k) for k in ("created_after", "created_before", "modified_after", "modified_before")}
    for k, v in raw.items():
        if v and not _DATE_INPUT_RE.match(str(v)):
            raise QueryError("bad_date", f"invalid --{k.replace('_', '-')} {v!r}: expected YYYY-MM-DD")
    day_end = lambda v: (str(v) + "T99") if (v and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(v))) else v
    out = (raw["created_after"], day_end(raw["created_before"]),
           raw["modified_after"], day_end(raw["modified_before"]))
    return out if any(out) else None


def _date_conds(dates, alias=""):
    """SQL conditions for an optional created/modified range."""
    if not dates:
        return []
    ca, cb, ma, mb = dates
    out = []
    if ca:
        out.append(f"{alias}createdDate >= {sql_lit(ca)}")
    if cb:
        out.append(f"{alias}createdDate <= {sql_lit(cb)}")
    if ma:
        out.append(f"{alias}modifiedDate >= {sql_lit(ma)}")
    if mb:
        out.append(f"{alias}modifiedDate <= {sql_lit(mb)}")
    return out


def cache_meta_view(meta):
    """The small cache-metadata block attached to every query response."""
    return {"last_sync_at": meta.get("last_sync_at"),
            "item_count": meta.get("item_count"),
            "watermark": (meta.get("watermark") or "")[:19]}


# ---- items list (filter, no ranking) ---------------------------------------
# Every column on the items table — returned in full by list_items / matches so
# the GUI query console shows ALL fields (not just the search-card subset). Kept
# explicit (not SELECT *) so the FTS virtual-table columns never leak in.
_ITEM_COLS = [
    "id", "documentKey", "globalId", "itemType", "typeKey", "typeName", "project",
    "name", "description", "status", "statusName", "priority", "priorityName",
    "sequence", "globalSortOrder", "parentItem", "parentProject",
    "createdDate", "modifiedDate", "lastActivityDate", "createdBy", "modifiedBy",
    "stepsText",
]


def list_types(proj_id):
    """Distinct (typeKey, typeName) in a project's cache — for the GUI's type
    dropdown. Read-only, zero sync."""
    meta = preflight(proj_id)
    con = cache.open_ro(proj_id)
    try:
        rows = con.execute(
            "SELECT DISTINCT typeKey, COALESCE(typeName,'') AS typeName FROM items "
            "WHERE typeKey IS NOT NULL ORDER BY typeKey").fetchall()
    finally:
        con.close()
    return {"types": [{"typeKey": r["typeKey"], "typeName": r["typeName"]} for r in rows],
            "cache": cache_meta_view(meta)}


def list_items(proj_id, *, keyword=None, type_arg=None, dates=None, top=200, offset=0):
    """Filter items by optional keyword (substring over name+desc+steps), type, and
    date range. Paginated by top/offset. Read-only. Returns ALL item fields."""
    meta = preflight(proj_id)
    con = cache.open_ro(proj_id)
    try:
        where_parts = []
        params = []
        if keyword:
            # escape LIKE wildcards so %/_ in the keyword match literally
            esc = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            kw_clause = "(name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\' OR stepsText LIKE ? ESCAPE '\\')"
            params += [f"%{esc}%", f"%{esc}%", f"%{esc}%"]
            where_parts.append(kw_clause)
        tc = type_clause(type_arg)
        if tc:
            where_parts.append(tc)
        where_parts.extend(_date_conds(dates))
        where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        order = "ORDER BY CASE WHEN globalSortOrder IS NULL THEN 1 ELSE 0 END, globalSortOrder LIMIT ? OFFSET ?"
        params += [top, offset]
        cols = ", ".join(_ITEM_COLS)
        rows = con.execute(f"SELECT {cols} FROM items{where} {order}", params).fetchall()
        total = con.execute(f"SELECT COUNT(*) FROM items{where}", params[:-2]).fetchone()[0]
    finally:
        con.close()
    items = [dict(r) for r in rows]
    return {"items": items, "count": len(items), "total": total, "offset": offset,
            "cache": cache_meta_view(meta)}


# ---- FTS + LIKE legs (driven by the boolean AST) ---------------------------
def _fts_ids(con, ast, field, dates=None):
    """Top-LEG_CANDIDATES FTS (BM25) matches. [] when ast is None or not FTS-expressible."""
    if ast is None:
        return []
    try:
        m = bool_expr.to_fts(ast)
    except ValueError:
        return []  # e.g. top-level NOT -> not FTS-expressible; rely on LIKE + vector
    if field == "name":
        m = "name : (" + m + ")"
    where = "fts MATCH ?" + "".join(" AND " + c for c in _date_conds(dates, "i."))
    try:
        rows = con.execute(f"SELECT i.id FROM fts JOIN items i ON i.id = fts.rowid WHERE {where} "
                           "ORDER BY bm25(fts) LIMIT ?", (m, config.LEG_CANDIDATES)).fetchall()
        return [r[0] for r in rows]
    except sqlite3.OperationalError:
        return []  # odd chars -> fts5 syntax error: drop this leg


def _like_ids(con, ast, field, dates=None):
    """Up-to-LEG_CANDIDATES substring (LIKE) matches, in document order."""
    if ast is None:
        return []
    col = ("(name || ' ' || COALESCE(description,'') || ' ' || COALESCE(stepsText,''))"
           if field == "all" else "name")
    where = bool_expr.to_like(ast, col) + "".join(" AND " + c for c in _date_conds(dates))
    rows = con.execute(f"SELECT id FROM items WHERE {where} "
                       f"ORDER BY CASE WHEN globalSortOrder IS NULL THEN 1 ELSE 0 END, globalSortOrder "
                       f"LIMIT ?", (config.LEG_CANDIDATES,)).fetchall()
    return [r[0] for r in rows]


def _join_items(proj_id, ids, type_arg, dates=None):
    """Map ids -> item rows (ALL fields), applying optional type + date filters.
    Shared by all legs. Returns {id: row_dict}."""
    if not ids:
        return {}
    con = cache.open_ro(proj_id)
    try:
        where = f"id IN ({','.join('?' * len(ids))})"
        tc = type_clause(type_arg)
        if tc:
            where += " AND " + tc
        where += "".join(" AND " + c for c in _date_conds(dates))
        cols = ", ".join(_ITEM_COLS)
        rows = con.execute(f"SELECT {cols} FROM items WHERE {where}", ids).fetchall()
    finally:
        con.close()
    return {r["id"]: dict(r) for r in rows}


# ---- hybrid + semantic + sql (continue in next section) --------------------
def build_ast(keyword, expr, query, match):
    """Resolve the boolean AST from CLI/HTTP args. Returns (ast, query_text)."""
    keywords = [k for v in (keyword or []) for k in (x.strip() for x in v.split(",")) if k]
    if expr:
        try:
            ast = bool_expr.parse(expr)
        except ValueError as e:
            raise QueryError("bad_expr", f'could not parse expr "{expr}": {e}')
    else:
        if not keywords and query:
            keywords = [k for k in (x.strip() for x in query.split()) if k]
        ast = bool_expr.from_keywords(keywords, match)
    # vector-leg text: explicit query, else the AST's positive leaf terms
    query_text = query or (" ".join(bool_expr.terms(ast)) if ast is not None else "")
    return ast, query_text


def hybrid_search(proj_id, *, keyword=None, expr=None, query=None, type_arg=None,
                  field="all", match="any", top=0, max_distance=config.VEC_MAX_DISTANCE,
                  dates=None):
    """DEFAULT content search: UNION of FTS (BM25) + LIKE (substring) + semantic
    (vector, thresholded), fused by Reciprocal Rank Fusion (k=60), de-duped by item id.
    The FTS+LIKE legs honour the boolean AST; the vector leg uses `query` (meaning-
    search can't express boolean logic). `dates` filters all legs. Read-only, zero sync.

    Returns {matches:[...], count, cache}. Raises QueryError if cache/vector missing."""
    meta = preflight(proj_id, need_vectors=bool(query))
    ast, query_text = build_ast(keyword, expr, query, match)
    if ast is None and not query_text:
        raise QueryError("no_query", "search needs keyword, expr, or query")
    dates = normalize_dates(dates)

    con = cache.open_ro(proj_id)
    try:
        legs = {"fts": _fts_ids(con, ast, field, dates),
                "like": _like_ids(con, ast, field, dates)}
    finally:
        con.close()
    # vector leg: only if a query text was provided AND the index is usable
    if query_text:
        from . import vectors
        if vectors.index_state(proj_id)[0] == "ready":
            try:
                legs["vec"] = [i for i, _ in vectors.semantic_ids(proj_id, query_text, max_distance)]
            except Exception as e:
                # vector leg failed (e.g. model file missing despite a ready index) ->
                # degrade gracefully: drop the vector leg, keep FTS + LIKE results.
                import sys
                sys.stderr.write(f"[query] vector leg failed, degrading to FTS+LIKE: {e}\n")
                sys.stderr.flush()
        elif query:
            # explicit semantic intent but no index -> actionable error
            raise QueryError("no_vector_index", f"no vector index for project {proj_id}",
                             hint=f"POST /api/admin/projects/{proj_id}/update")
    fused, srcs = {}, {}
    for leg, ids in legs.items():
        for rank, iid in enumerate(ids):
            fused[iid] = fused.get(iid, 0.0) + 1.0 / (60 + rank + 1)
            srcs.setdefault(iid, set()).add(leg)
    if not fused:
        return {"matches": [], "count": 0, "legs": {k: len(v) for k, v in legs.items()},
                "cache": cache_meta_view(meta)}
    by_id = _join_items(proj_id, list(fused.keys()), type_arg, dates)
    ranked = sorted((i for i in fused if i in by_id), key=lambda i: -fused[i])
    if top:
        ranked = ranked[:top]
    matches = []
    for iid in ranked:
        row = dict(by_id[iid])  # all item fields
        row["score"] = round(fused[iid], 4)
        row["via"] = "+".join(sorted(srcs[iid]))
        matches.append(row)
    return {"matches": matches, "count": len(matches),
            "legs": {k: len(v) for k, v in legs.items()}, "cache": cache_meta_view(meta)}


def semantic_search(proj_id, *, query, type_arg=None, top=0,
                    max_distance=config.VEC_MAX_DISTANCE, dates=None):
    """Pure vector (KNN) search: every item within the cosine-distance threshold, nearest
    first. top=0 = no cap. Read-only, zero sync. Raises QueryError if no vector index."""
    if not query:
        raise QueryError("no_query", "semantic needs a query")
    meta = preflight(proj_id, need_vectors=True)
    from . import vectors
    if vectors.index_state(proj_id)[0] != "ready":
        raise QueryError("no_vector_index", f"no vector index for project {proj_id}",
                         hint=f"POST /api/admin/projects/{proj_id}/update")
    dates = normalize_dates(dates)
    try:
        hits = vectors.semantic_ids(proj_id, query, max_distance)  # (item_id, cosine_score)
    except Exception as e:
        raise QueryError("vector_failed", f"vector search failed: {e}",
                         hint=f"model may be missing; run: python -m server admin model-download, then update")
    by_id = _join_items(proj_id, [i for i, _ in hits], type_arg, dates)
    cos = dict(hits)
    out = []
    for iid, _ in hits:
        if iid in by_id:
            if top and len(out) >= top:
                break
            r = by_id[iid]
            row = dict(r)  # all item fields
            row["score"] = cos[iid]
            out.append(row)
    return {"matches": out, "count": len(out),
            "max_distance": max_distance, "cache": cache_meta_view(meta)}


_SQL_OK = re.compile(r"(?is)^\s*(SELECT|WITH)\b")


def run_sql(proj_id, sql):
    """Pass-through read-only SQL (only SELECT/WITH allowed). Read-only, zero sync.
    Returns {rows:[...], columns, count, cache}. Raises QueryError on non-SELECT."""
    if not sql or not _SQL_OK.match(sql):
        raise QueryError("not_select", "only read-only SELECT/WITH queries are allowed")
    meta = preflight(proj_id, need_vectors=False)
    con = cache.open_ro(proj_id)
    try:
        rows = con.execute(sql).fetchall()
        columns = rows[0].keys() if rows else []
        data = [{c: r[c] for c in columns} for r in rows]
    except sqlite3.Error as e:
        raise QueryError("sql_error", f"SQL error: {e}")
    finally:
        con.close()
    return {"rows": data, "columns": list(columns), "count": len(data),
            "cache": cache_meta_view(meta)}
