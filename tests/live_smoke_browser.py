"""LIVE end-to-end smoke test for VISUAL BROWSER AUTOMATION.

This is the half that tests/test_browser_tools.py cannot reach: the real
annotation JavaScript, real Playwright/Camoufox, the real virtual display, and
real screenshots.

Run INSIDE the container from Laptop A (piped over stdin, since only server.py is
bind-mounted):

    docker exec -i scraper-mcp python - < tests/live_smoke_browser.py

While it runs, open http://<laptop-a-host>:6080/vnc.html and you should SEE the
browser filling in a login form by itself.

Target is quotes.toscrape.com — a site published for exactly this purpose, so the
test does not depend on scraping anyone who would rather it did not.

Exits non-zero if anything failed.
"""
import os
import re
import sys

sys.path.insert(0, "/app")
import server  # noqa: E402

LOGIN_URL = "http://quotes.toscrape.com/login"
HOME_URL = "http://quotes.toscrape.com/"

FAILS = []


def ok(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        if detail:
            print(f"        {detail}")
        FAILS.append(label)


def refs(observation_text):
    """Parse the element index exactly the way an agent would."""
    found = []
    for line in observation_text.splitlines():
        m = re.match(r'\s*\[(\d+)\]\s+<(\w+)(?:\s+type=(\S+?))?>\s*(?:"(.*)")?', line)
        if m:
            found.append({"ref": int(m.group(1)), "tag": m.group(2),
                          "type": m.group(3), "label": m.group(4) or ""})
    return found


def find(elements, tag=None, type_=None, contains=None):
    for e in elements:
        if tag and e["tag"] != tag:
            continue
        if type_ and (e["type"] or "") != type_:
            continue
        if contains and contains.lower() not in e["label"].lower():
            continue
        return e
    return None


print("=" * 70)
print("LIVE VISUAL BROWSER AUTOMATION SMOKE TEST")
print("=" * 70)
print(f"\nDISPLAY env : {os.environ.get('DISPLAY', '(unset)')}")
print("Watch live  : http://<laptop-a-host>:6080/vnc.html")

# ── 1. open ───────────────────────────────────────────────────────────────────
print(f"\n[1] browser_open({LOGIN_URL})")
try:
    out = server.browser_open(url=LOGIN_URL, fresh=True, headful=True)
except Exception as exc:
    print(f"  FATAL: browser_open raised: {exc}")
    print("  If this is a display error, the Xvfb stack did not come up.")
    print("  Retry with headful=False to confirm the rest works.")
    sys.exit(1)

if isinstance(out, dict):
    print(f"  FATAL: got a dict instead of an observation: {out}")
    sys.exit(1)

ok("returns [text, image]", isinstance(out, list) and len(out) == 2, f"len={len(out)}")
text = out[0]
img = out[1] if len(out) > 1 else None
print("\n--- observation text ---")
print(text[:1200])
print("--- end ---\n")

ok("engine reported", "camoufox" in text.lower() or "chromium" in text.lower(), text[:200])
ok("screenshot is jpeg", getattr(img, "format", None) == "jpeg", getattr(img, "format", None))
ok("screenshot has bytes", bool(getattr(img, "data", None)),
   f"{len(getattr(img, 'data', b'') or b'')} bytes")
shot_kb = len(getattr(img, "data", b"") or b"") / 1024
print(f"       screenshot size: {shot_kb:.0f} KB")
ok("screenshot is token-reasonable (<400KB)", shot_kb < 400, f"{shot_kb:.0f} KB")

els = refs(text)
print(f"       parsed {len(els)} elements from the index")
ok("annotation JS found interactive elements", len(els) >= 3, els)
ok("login form fields detected",
   find(els, tag="input", type_="text") is not None
   or find(els, tag="input", contains="user") is not None, els)

# ── 2. type by ref ────────────────────────────────────────────────────────────
user = find(els, tag="input", type_="text") or find(els, tag="input", contains="user")
pwd = find(els, tag="input", type_="password") or find(els, tag="input", contains="pass")
submit = find(els, tag="input", type_="submit") or find(els, tag="button")

print(f"\n[2] browser_act(type) — username ref={user['ref'] if user else None}, "
      f"password ref={pwd['ref'] if pwd else None}")
if user:
    r = server.browser_act(action="type", ref=user["ref"], text="smoke-test-user", observe=False)
    ok("typing into username succeeded", isinstance(r, list), r)
else:
    ok("username field found", False, "could not identify it")

if pwd:
    r = server.browser_act(action="type", ref=pwd["ref"], text="smoke-test-pass", observe=False)
    ok("typing into password succeeded", isinstance(r, list), r)

# ── 3. submit and confirm the page moved ──────────────────────────────────────
print(f"\n[3] browser_act(click) — submit ref={submit['ref'] if submit else None}")
if submit:
    r = server.browser_act(action="click", ref=submit["ref"])
    ok("click returned an observation", isinstance(r, list), r)
    if isinstance(r, list):
        after = r[0]
        print("\n--- after submit ---")
        print(after[:700])
        print("--- end ---\n")
        ok("action reports what it did", "Clicked ref" in after, after[:120])
        ok("URL change is surfaced",
           "URL changed" in after or "quotes.toscrape.com" in after, after[:200])
else:
    ok("submit control found", False, "could not identify it")

# ── 4. stale refs must fail loudly ────────────────────────────────────────────
print("\n[4] stale ref handling")
stale = server.browser_act(action="click", ref=9999)
ok("nonexistent ref is refused",
   isinstance(stale, dict) and stale.get("status") == "failed", stale)
ok("stale ref explains the fix",
   isinstance(stale, dict) and "browser_observe" in str(stale.get("error", "")), stale)

# ── 5. navigate, scroll, read ─────────────────────────────────────────────────
print(f"\n[5] navigate to {HOME_URL}, scroll, read text")
r = server.browser_act(action="navigate", url=HOME_URL, observe=False)
ok("navigate ok", isinstance(r, list), r)

r = server.browser_act(action="scroll", direction="bottom")
ok("scroll ok", isinstance(r, list), r)
if isinstance(r, list):
    ok("scroll position advanced", "SCROLL" in r[0], r[0][:200])

rt = server.browser_read_text(max_chars=3000)
ok("read_text returned content", isinstance(rt, dict) and rt.get("word_count", 0) > 20, rt)
if isinstance(rt, dict):
    print(f"       {rt['word_count']} words, {rt['total_chars']} chars total")
    ok("text is real page content", "quote" in rt.get("text", "").lower(), rt.get("text", "")[:200])
    ok("ref numbers not leaking into the text",
       not re.search(r"^\s*\d+\s*$", rt.get("text", ""), re.M), "overlay text leaked")

# ── 6. clicking a link by ref ─────────────────────────────────────────────────
print("\n[6] click a real link by ref")
obs = server.browser_observe()
link = find(refs(obs[0]), tag="a")
if link:
    before = server._active_page().url
    r = server.browser_act(action="click", ref=link["ref"], observe=False)
    after_url = server._active_page().url
    ok("link click changed the URL", after_url != before, f"{before} -> {after_url}")
    print(f"       {before} -> {after_url}")
else:
    ok("a link was indexed", False, "none found")

# ── 7. console + teardown ─────────────────────────────────────────────────────
print("\n[7] console and teardown")
c = server.browser_console()
ok("console tool responds", isinstance(c, dict) and "entries" in c, c)
print(f"       engine={c.get('engine')}, console entries={c.get('count')}")

closed = server.browser_close()
ok("close reports ok", isinstance(closed, dict) and closed.get("status") == "ok", closed)
ok("session really gone", server._active_page() is None)
ok("observe after close is handled",
   server.browser_observe().get("status") == "no_session")

print("\n" + "=" * 70)
if FAILS:
    print(f"{len(FAILS)} FAILURE(S):")
    for f in FAILS:
        print(f"  - {f}")
    sys.exit(1)
print("LIVE BROWSER SMOKE TEST PASSED")
