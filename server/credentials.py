"""Credential management: login / logout / status / verify.

Credentials are saved to a USER-LEVEL file (outside the project folder, non-roaming
on Windows) so secrets never live next to shared code. Owner-only perms where the
OS supports it. The store is the single source of truth for the Jama base URL and
OAuth client_credentials; the query surface never needs it (read-only local cache).

Jama writes are FORBIDDEN by the global rule; this module only ever fetches a token
(the sole permitted non-GET: POST /rest/oauth/token with client_credentials).
"""

import base64
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config


def _load_store():
    """Read the credential file as a dict, or {} if absent/corrupt."""
    f = config.creds_file()
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_credentials(base, cid, csec):
    """Persist creds to the user-level store, atomically (temp + os.replace) so a
    crash mid-write can't leave a half-written file. Owner-only perms where supported."""
    f = config.creds_file()
    payload = json.dumps({
        "JAMA_BASE": base.rstrip("/"),
        "JAMA_CLIENT_ID": cid,
        "JAMA_CLIENT_SECRET": csec,
    }, indent=2)
    fd, tmp = tempfile.mkstemp(dir=str(f.parent), prefix=".creds-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.chmod(tmp, 0o600)  # POSIX: rw owner only. Best-effort on Windows.
        os.replace(tmp, str(f))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return f


def load_credentials():
    """Resolve creds (first non-empty per field): env vars -> user store.

    Returns dict {JAMA_BASE, JAMA_CLIENT_ID, JAMA_CLIENT_SECRET} (values may be None).
    """
    creds = {k: os.environ.get(k) for k in config.CRED_KEYS}
    store = _load_store()
    for k in config.CRED_KEYS:
        if not creds[k]:
            creds[k] = store.get(k)
    return creds


def is_logged_in():
    """True iff all three credential fields are present."""
    c = load_credentials()
    return all(c.values())


def status():
    """Return {logged_in, base} for display. Never returns the secret."""
    c = load_credentials()
    return {"logged_in": bool(all(c.values())), "base": c.get("JAMA_BASE") or None}


def fetch_token(base, cid, csec, timeout=60):
    """Fetch an OAuth access_token via client_credentials. Raises RuntimeError on failure.

    This is the ONLY permitted non-GET against Jama (authentication, no data mutation).
    Used by both `login` (validate-then-save) and `auth verify` (validate, no save).
    Pre-flights the network — NetworkError if Jama is unreachable/slow."""
    from . import network
    network.ensure_reachable(base)  # abort fast if Jama is down/slow before the token POST
    auth = base64.b64encode(f"{cid}:{csec}".encode()).decode()
    body = urllib.parse.urlencode({"grant_type": "client_credentials"}).encode()
    req = urllib.request.Request(
        base.rstrip("/") + "/rest/oauth/token", data=body,
        headers={"Authorization": "Basic " + auth,
                 "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    # Retry only transient 429/5xx and connection errors; a 4xx (e.g. 401) is real.
    last = None
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())["access_token"]
        except urllib.error.HTTPError as e:
            if e.code != 429 and not (500 <= e.code < 600):
                raise RuntimeError(f"token fetch failed: {e.code} {e.reason}")
            last = e
        except (urllib.error.URLError, OSError) as e:
            last = e
        if attempt < 5:
            time.sleep(min(20, 1 + attempt * 2))
    raise RuntimeError(f"token fetch failed after retries: {last}")


def login(base, cid, csec):
    """Validate creds by fetching a token, then persist them. Returns the saved path.

    Raises RuntimeError if the token call fails (nothing is saved on failure)."""
    token = fetch_token(base, cid, csec)  # validate first
    f = save_credentials(base, cid, csec)
    return f


def logout():
    """Delete the credential file. Returns True if it existed."""
    f = config.creds_file()
    if f.exists():
        f.unlink()
        return True
    return False
