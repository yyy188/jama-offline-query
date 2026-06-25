---
name: jama-query
description: >-
  QUERY-ONLY search of Jama Connect items via a LOCAL read-only cache served by the
  Jama query service. Lists projects, and finds / lists / counts / filters / cross-
  references a named project's requirements, features, test cases, or any items —
  keyword (FTS5/BM25 + substring) and semantic (vector) search, plus read-only SQL.
  USE THIS WHEN: the user names a specific project (e.g. "MyProject") and wants to
  find / list / count / filter its Jama items, especially repeated queries.
  DO NOT USE FOR: building/refreshing the cache, logging in, or anything that writes
  to Jama — those are OPERATOR tasks (python -m server admin ...), NOT this skill.
  This skill is READ-ONLY by construction: it has no login/init/update subcommands.
  Triggers on "Jama", "jamacloud", named projects, and requests to search/list/count
  Jama items offline.
---

# Jama Query (query-only skill)

Query a LOCAL read-only cache of Jama Connect items — find / list / count / filter /
cross-reference a named project's requirements, features, test cases, or any items.
This skill is **read-only by construction**: it only calls the QUERY surface of the
local Jama query service and has NO login/init/update/rebuild subcommands.

One client: **`jama_query.py`** (commands: `projects, status, items, search, semantic, query, ping`).

## ⚠️ Read-only policy (hard rules)

- This skill **NEVER writes to Jama** and **NEVER builds/refreshes the cache**.
- If a query returns an error like `no_cache` / `no_vector_index` / `corrupt_cache`,
  **surface the hint to the user** (the response carries the exact fix) and STOP. Do
  NOT try to run init/update from this skill — that is the operator's job:
  `python -m server admin init --project <id>` (etc.).
- If the service is unreachable, tell the user to start it:
  `python -m server serve`.

## How to run

- The skill talks to a local HTTP service (default `http://127.0.0.1:8787`, override
  with `$JAMA_QUERY_SERVER`). Start it once: `python -m server serve`.
- Run with Python 3.8+: `python "SKILL_DIR/jama_query.py" <command> [options]`.
  `SKILL_DIR` = the folder THIS SKILL.md lives in (the harness gives it as the skill's
  "Base directory"). Substitute the real path; never write the literal `SKILL_DIR`.
- Output is plain text by default; add `--json` for machine-readable output.

## 🚦 Decision flow

1. **Find the project id.** `python "SKILL_DIR/jama_query.py" projects --project <name>`
   — wait, `projects` takes `--name`, not `--project`. Print lines like
   `12345   PA   MyProject`; the first number is the **id**.
   - Don't guess a project id. Resolve it with `projects` first.
   - STOP and ask the user if `projects` returns 0 matches or you can't tell which
     project they mean. (If it errors `not_logged_in`, tell the operator to run
     `python -m server admin login ...`.)
2. **Check the cache is ready** (optional): `jama_query.py status --project <id>`.
   If it errors `no_cache`, the operator must run
   `python -m server admin init --project <id>` once before queries work.
3. **Pick the query that fits the goal:**
   - **Exact statistics** (counts, group-by, %, exact-condition sets) → **`query` (SQL)**
     is the reliable, reproducible tool. e.g. `--sql "SELECT typeKey, COUNT(*) c FROM items GROUP BY typeKey"`.
   - **Finding / exploring** ("what's there about X") → **`search`** (hybrid: keyword +
     substring + semantic, RRF-fused). Pass `--keyword` for specific terms,
     `--query "natural language"` for fuzzy intent.
   - **Meaning-based recall** (paraphrases/synonyms) → **`semantic`** (pure vector).
   - **Listing / filtering** (no ranking) → **`items`** with `--keyword`/`--type`/dates.
4. **Report** the `documentKey` + `name` (+ sequence/score) rows back to the user.

## TL;DR — the commands you need 99% of the time

```bash
python "SKILL_DIR/jama_query.py" projects --name myproject                 # 1. find the id
python "SKILL_DIR/jama_query.py" status   --project 12345                 # 2. cache ready?
python "SKILL_DIR/jama_query.py" search   --project 12345 --keyword upload --type REQ
python "SKILL_DIR/jama_query.py" search   --project 12345 --query "user can't upload a large file"
python "SKILL_DIR/jama_query.py" semantic --project 12345 --query "session timeout"
python "SKILL_DIR/jama_query.py" query    --project 12345 --sql "SELECT typeKey, COUNT(*) c FROM items GROUP BY typeKey"
python "SKILL_DIR/jama_query.py" items    --project 12345 --keyword export --type REQ --top 50
```

## Commands (quick reference)

| Command | What it does |
|---------|--------------|
| `projects [--name REGEX]` | List Jama projects → get the **id**. Step 1, always. |
| `status --project <id>` | Read-only cache state for a project (items, last_sync, watermark). |
| `items --project <id> [--keyword K] [--type T] [--top N] [--offset N] [dates]` | Filter items, no ranking. |
| `search --project <id> --keyword a,b \| --expr "..." \| --query "..."` | HYBRID = FTS + LIKE + semantic, RRF-fused & de-duped. `--type`, `--top`, `--max-distance`, `--field name|all`, `--match any|all`, date filters. |
| `semantic --project <id> --query "..."` | Pure vector (meaning-based) search. `--type`, `--top`, `--max-distance`, date filters. |
| `query --project <id> --sql "SELECT ..."` | Read-only SQL (only SELECT/WITH) for counts/stats/joins. |
| `ping` | Is the service up? (+ auth/deps/cache overview) |

## `search` rules

- At least one of `--keyword a,b` (comma = OR; `--match all` = AND), `--expr "(a or b) and not c"`
  (AND/OR/NOT + parens; full-width `（）` accepted), or `--query "natural language"` is required.
- The FTS + LIKE legs honour the boolean keyword expression; the vector leg uses `--query`
  (or the positive terms) for meaning-based recall.
- `--max-distance D` tunes the vector threshold (default 0.30 = cosine similarity >= 0.70;
  lower = stricter, e.g. 0.20; higher = looser, e.g. 0.45).
- `--type REQ,FEAT` limits kinds. `--top N` caps rows (0 = no cap, return all matches).
- Output columns: `id  documentKey  typeKey  score  via  name`. Report `documentKey` + `name`.

### Common item types for `--type`
| typeKey | meaning | | typeKey | meaning |
|---|---|---|---|---|
| `REQ` | requirement | | `TSTRN` | test run |
| `FEAT` | feature | | `FLD` | folder |
| `TC` | test case | | `ATT` | attachment |

## `query` — read-only SQL

Only `SELECT`/`WITH` allowed. Tables: **`items`** (main), **`fields_kv`** (every other field),
**`picklist`** (id→label), **`fts`** (FTS5; `SELECT rowid FROM fts WHERE fts MATCH 'foo'`).
Key `items` columns: `id, documentKey, typeKey, typeName, name, description, status, statusName,
priority, priorityName, sequence, parentItem, createdDate, modifiedDate`.

> ⚠️ `status`/`priority` hold numeric picklist ids (e.g. `156410`), so `WHERE status='Approved'`
> finds NOTHING. Filter on the resolved text column: `WHERE statusName='Approved'`.

```bash
python "SKILL_DIR/jama_query.py" query --project 12345 --sql "SELECT typeKey, COUNT(*) c FROM items GROUP BY typeKey ORDER BY c DESC"
python "SKILL_DIR/jama_query.py" query --project 12345 --sql "SELECT documentKey, statusName, name FROM items WHERE typeKey='REQ' AND statusName LIKE '%approved%'"
```

## If you hit an error

| Error | Meaning | What to tell the user |
|-------|---------|------------------------|
| `not_logged_in` | No credentials on the service | Operator: `python -m server admin login --base <url> --client-id <id> --client-secret <s>` |
| `no_cache` | Project never built locally | Operator: `python -m server admin init --project <id>` |
| `corrupt_cache` | Cache unreadable / old schema | Operator: `python -m server admin rebuild --project <id>` |
| `no_vector_index` | search/semantic needs a vector index | Operator: `python -m server admin update --project <id>` |
| `not_select` / `sql_error` | Bad SQL passed to `query` | Rewrite as `SELECT`/`WITH`; check column names. |
| `bad_expr` | Malformed boolean expression | Balance parens; use `and`/`or`/`not`; quote phrases with spaces. |
| (service unreachable) | The HTTP service isn't running | Operator: `python -m server serve` |

Remember: this skill **only queries**. Any build/login/refresh action is the operator's,
via `python -m server admin ...` — never from here.
