"""admin_ui — a tkinter management GUI for the Jama query service.

A **pure-standard-library** (tkinter is bundled with Windows Python) management
dashboard that talks to the running `server` HTTP service over localhost. It
covers the FULL admin surface (auth, builds, sync, vectors, deps/model, cache,
jobs, doctor, diagnostics) plus a lightweight read-only query console, and runs
a background monitor that auto-refreshes service + project state and alerts on
service-down / failed-job / sync-error.

Design constraints (mirroring the rest of the repo):
  * Pure HTTP client — NEVER imports `server.jama_client`, so Jama stays
    read-only by construction (the service is the only Jama touch point).
  * Standard library only — no third-party deps; runs on a stock Windows Python.
  * Threading rule: only the Tk main thread touches widgets. Worker threads
    (monitor, server launcher) gather data then schedule a `root.after(0, cb)`
    hop back to the main thread to mutate the UI.
  * Resilient: each monitor tick is wrapped so a single failed fetch can never
    kill the refresh loop (mirrors the scheduler's resilience).

Launch:  `pythonw -m admin_ui`  (no console window)  or double-click `admin_ui.pyw`.
"""

__version__ = "1.0.0"
