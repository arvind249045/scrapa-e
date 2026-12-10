"""LIVE end-to-end smoke test for the research session ledger.

Unlike tests/test_*.py (which stub everything and run anywhere), this performs
REAL scraping with real scrapling, and proves the dataset actually lands on the
host filesystem through the bind mount.

Run it INSIDE the container from Laptop A — pipe it in over stdin, because only
server.py is bind-mounted:

    docker exec -i scraper-mcp python - < tests/live_smoke.py

Then confirm the file exists on the HOST (this is the mount proof):

    ls -la datasets/

Exits non-zero if anything failed.
"""
import json
import os
import sys

sys.path.insert(0, "/app")
import server  # noqa: E402

URLS = [
    "https://example.com",
    "https://httpbin.org/html",
    "https://en.wikipedia.org/wiki/Web_scraping",
]

print("=" * 68)
print("LIVE RESEARCH SESSION SMOKE TEST")
print("=" * 68)

root = server._sessions_root()
print(f"\nDataset root : {root}")
if root != server.SESSIONS_ROOT:
    print(f"  *** WARNING: expected {server.SESSIONS_ROOT}.")
    print("  *** The bind mount is MISSING. Run `docker compose up -d` on the host")
    print("  *** (a plain `docker restart` cannot apply a new volume).")

# ── 1. open a session, exactly as the agent's first MCP call would ────────────
PROMPT = "Compare web scraping techniques and tooling for market research"
opened = server.start_research_session(user_prompt=PROMPT, label="live-smoke")
sid = opened["session_id"]
print(f"\n[1] Session opened   : {sid}")
print(f"    Prompt captured  : {opened['captured_prompt']}")

# ── 2. scrape, threading NO session id anywhere ───────────────────────────────
print(f"\n[2] Scraping {len(URLS)} URLs (no session_id passed to any call)...")
for i, u in enumerate(URLS, 1):
    res = server.scrape_to_markdown(url=u)
    if not isinstance(res, dict):
        print(f"    {i}. {u} -> unexpected result type {type(res).__name__}")
        continue
    if "job_id" in res:
        print(f"    {i}. {u} -> offloaded to {res['job_id']} (slow; will land async)")
    elif res.get("status") == "failed":
        print(f"    {i}. {u} -> FAILED: {res.get('error')}")
    else:
        print(f"    {i}. {u} -> {res.get('word_count')} words via {res.get('fetcher')}")

# ── 3. mid-run progress, no page bodies returned ──────────────────────────────
st = server.research_session_status()
print(f"\n[3] Mid-run status")
print(f"    pages_captured   : {st['pages_captured']}")
print(f"    words_captured   : {st['words_captured']}")
print(f"    tool_calls       : {st['tool_calls']}")
print(f"    prompt still held: {st['user_prompt'][:40]!r}...")

# ── 4. seal ───────────────────────────────────────────────────────────────────
sealed = server.finalize_research_session(note="live smoke test")
print(f"\n[4] Sealed")
print(f"    status           : {sealed['status']}")
print(f"    dataset_path     : {sealed.get('dataset_path')}")
print(f"    dataset_bytes    : {sealed.get('dataset_bytes')}")
print(f"    totals           : {json.dumps(sealed.get('totals', {}))}")
print(f"    ack size         : {len(json.dumps(sealed))} chars "
      f"(this is all the agent sees)")

# ── 5. verify the artifact on disk ────────────────────────────────────────────
path = sealed.get("dataset_path")
problems = []
if not path or not os.path.exists(path):
    problems.append(f"dataset.json was not written to {path}")
else:
    with open(path, encoding="utf-8") as f:
        bundle = json.load(f)
    print(f"\n[5] dataset.json verified on disk")
    print(f"    user_prompt      : {bundle['user_prompt'][:50]!r}...")
    print(f"    pages            : {len(bundle['pages'])}")
    print(f"    urls             : {bundle['urls']}")
    print(f"    total words      : {bundle['totals']['words']}")
    for p in bundle["pages"]:
        body = p.get("markdown") or ""
        print(f"      - {p['url'][:52]:<52} {len(body):>7} chars markdown")
        if not body:
            problems.append(f"{p['url']} captured with an EMPTY body")
    if bundle["user_prompt"] != PROMPT:
        problems.append("user_prompt did not round-trip")
    if not bundle["pages"]:
        problems.append("dataset contains zero pages")

print("\n" + "=" * 68)
if problems:
    print("PROBLEMS:")
    for p in problems:
        print(f"  - {p}")
    sys.exit(1)
print("LIVE SMOKE TEST PASSED")
print(f"\nNow verify on the HOST:  ls -la datasets/{sid}/")
