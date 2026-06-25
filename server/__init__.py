"""Jama query + management service.

Two strictly separated surfaces:
  * QUERY surface (query.py)  — read-only, ZERO sync, ZERO Jama API calls
    (except the lightweight project-list reference lookup).
  * ADMIN surface (cache.py, vectors.py, jobs.py) — init/rebuild/update,
    credentials, vectors, diagnostics. Long tasks run as async jobs.

Run the HTTP service:  python -m server serve [--host 127.0.0.1] [--port 8787]
Run an admin command:  python -m server admin <cmd> [opts]
"""

__version__ = "1.0.0"
