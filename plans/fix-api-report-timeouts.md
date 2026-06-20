# Plan: Fix /api/report Timeout Errors

## Context

`batch_convert_video.py` agents are hitting `timed out` errors when POSTing to `/api/report` every 5 seconds during encoding, and more critically when idle agents request a new file. The root cause is that Flask runs single-threaded, so one slow request blocks every other agent. The slow request is caused by `assign_next_file()` → `scan_queue()`, which does a full `os.walk()` of source folders (potentially a network drive) plus multiple full-table DB reads — all synchronously inside the HTTP handler.

## Root Causes (in order of impact)

1. **Flask single-threaded** — `app.run()` had no `threaded=True`. One slow file-scan request blocked all other agents.
2. **`scan_queue()` ran inside the request handler** — `os.walk()` on a network source folder can take 10–60 s. Called on every idle `request_file=True` POST.
3. **SQLite write-lock contention** — no WAL mode; concurrent writes from multiple agents block each other (10 s timeout → cascading failures).
4. **Agent timeout too short** — 15 s flat for all calls; file-request responses can legitimately take longer.

## Fixes Applied

### Fix 1 — Flask threading (`app.py`)

```python
app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
```

Agents no longer block each other on slow requests.

---

### Fix 2 — SQLite WAL mode (`app.py`, `init_db()`)

```python
conn.execute("PRAGMA journal_mode=WAL")
```

WAL allows concurrent readers while a writer holds the lock, eliminating most read-blocked-by-write contention.

---

### Fix 3 — Background scan cache (`app.py`)

Module-level cache refreshed by a daemon thread every 60 seconds. `assign_next_file()` reads from the cache instead of calling `scan_queue()` directly on every request. The initial cache is warmed synchronously at startup.

Key globals added:
```python
_scan_cache: list = []
_scan_cache_lock = threading.Lock()
SCAN_CACHE_TTL = 60
```

Background thread started in `__main__`:
```python
threading.Thread(target=_refresh_scan_cache_loop, daemon=True, name="scan-cache").start()
```

`assign_next_file()` fallback changed from:
```python
pending = scan_queue(limit=1000)
```
to:
```python
with _scan_cache_lock:
    pending = list(_scan_cache)
```

---

### Fix 4 — Agent timeout for file-request calls (`batch_convert_video.py`)

```python
timeout = 45 if request_file else 15
return _api(dashboard_url, "/api/report", method="POST", payload=payload, timeout=timeout)
```

Progress reports stay at 15 s; file-request polls get 45 s headroom.

---

## Verification

1. Restart the dashboard server and confirm startup logs show no errors and `[scan-cache]` thread starts.
2. Start 2+ agents simultaneously; confirm all agents receive responses without timeout messages.
3. With agents idle, watch logs — no `API error POST .../api/report: timed out` messages should appear.
4. Confirm new files are picked up by agents within ~60 s of appearing in the source folder.
