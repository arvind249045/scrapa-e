"""Camoufox / browser-stack diagnostic. Run on Laptop A, report output verbatim.

WHY THIS EXISTS
Camoufox is what makes Scrapling worth shipping. Without the browser binary,
StealthyFetcher cannot work, SERP tier 2 can never succeed, and the anti-bot story
collapses to plain HTTP with a large image attached.

The build currently lets `camoufox fetch` fail without failing the build, so the
image ships Camoufox-less and silently degrades. This tells us WHY the fetch fails.
The distinction matters enormously, because these need completely different fixes:

  * GitHub rate limit / 403        -> retry, or fetch via a token
  * CLI contract changed           -> pin camoufox to a scrapling-0.4.12-era version
  * browserforge data mismatch     -> run `browserforge update` BEFORE the fetch
  * disk / permissions             -> infrastructure

Guessing between them costs a 10-15 minute rebuild each time.

USAGE — no rebuild needed, the repo is bind-mounted at /app:

    docker exec scraper-mcp python /app/tests/diagnose_camoufox.py

READ-ONLY with one exception: it attempts a real `camoufox fetch`, because the
error text from a genuine attempt is the entire point. If that attempt SUCCEEDS,
the running container is fixed until the next rebuild — report that too.
"""
import glob
import os
import subprocess
import sys

sys.path.insert(0, "/app")


def hdr(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def run(args, timeout=420):
    try:
        r = subprocess.run([sys.executable] + args, capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode, (r.stdout or ""), (r.stderr or "")
    except subprocess.TimeoutExpired:
        return None, "", f"TIMED OUT after {timeout}s"
    except Exception as exc:
        return None, "", f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 1. versions
hdr("1. INSTALLED PACKAGE VERSIONS")
print("The camoufox version is the key one: scrapling[all]==0.4.12 does not")
print("constrain it, so pip may have taken a newer camoufox whose CLI dropped the")
print("--browserforge flag that `scrapling install` passes.\n")
import importlib.metadata as md  # noqa: E402

for pkg in ("scrapling", "camoufox", "browserforge", "playwright", "mcp", "markdownify"):
    try:
        print(f"  {pkg:14} {md.version(pkg)}")
    except Exception as exc:
        print(f"  {pkg:14} NOT INSTALLED ({type(exc).__name__})")

# ------------------------------------------- 2. is the BROWSER really there?
hdr("2. IS THE CAMOUFOX BROWSER BINARY ACTUALLY DOWNLOADED?")
print("The python package installs with scrapling[all] regardless. This is the")
print("question that actually matters.\n")
try:
    import camoufox
    print(f"  camoufox package at: {os.path.dirname(camoufox.__file__)}")
except Exception as exc:
    print(f"  camoufox NOT IMPORTABLE: {type(exc).__name__}: {exc}")

try:
    from camoufox.pkgman import installed_verstr
    print(f"  installed_verstr() -> {installed_verstr()!r}")
except Exception as exc:
    print(f"  installed_verstr() FAILED: {type(exc).__name__}: {exc}")

# --------------------------------------------------------- 3. files on disk
hdr("3. CAMOUFOX / PLAYWRIGHT FILES ON DISK")
roots = [
    "/root/.cache/camoufox",
    os.path.expanduser("~/.cache/camoufox"),
    "/root/.local/share/camoufox",
    "/usr/local/lib/python3.12/site-packages/camoufox",
    os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "/root/.cache/ms-playwright",
]
for root in roots:
    if not root:
        continue
    if not os.path.isdir(root):
        print(f"  {root} -> DOES NOT EXIST")
        continue
    try:
        entries = sorted(os.listdir(root))[:10]
        print(f"  {root} -> {len(entries)} entries: {entries}")
    except Exception as exc:
        print(f"  {root} -> unreadable ({exc})")

hits = glob.glob("/root/.cache/**/*camoufox*", recursive=True)[:8]
print(f"\n  glob /root/.cache/**/*camoufox* -> {len(hits)} hits")
for h in hits:
    print(f"     {h}")

# --------------------------------------------------------- 4. CLI contract
hdr("4. DID THE CAMOUFOX CLI CHANGE?")
print("If `fetch` no longer accepts what scrapling 0.4.12 passes, pinning camoufox")
print("back may restore `scrapling install` and delete the whole workaround chain.\n")
for args in (["-m", "camoufox", "--help"], ["-m", "camoufox", "fetch", "--help"]):
    rc, out, err = run(args, timeout=60)
    print(f"  $ python {' '.join(args)}  -> returncode {rc}")
    print("  " + ((out or err).strip()[-900:] or "(no output)").replace("\n", "\n  "))
    print()

# ------------------------------------------------------ 5. THE REAL ERROR
hdr("5. THE ACTUAL FETCH ERROR  <-- the important one")
rc, out, err = run(["-m", "camoufox", "fetch"])
print(f"  returncode: {rc}")
print("\n  --- STDOUT (last 2500 chars) ---")
print("  " + (out[-2500:].strip() or "(empty)").replace("\n", "\n  "))
print("\n  --- STDERR (last 2500 chars) ---")
print("  " + (err[-2500:].strip() or "(empty)").replace("\n", "\n  "))
if rc == 0:
    print("\n  *** FETCH SUCCEEDED. The running container now has Camoufox, until the")
    print("  *** next rebuild. Report this — it means the failure is transient")
    print("  *** (rate limit / network), not a CLI or data problem.")

# --------------------------------------------- 6. does scrapling install work?
hdr("6. DOES `scrapling install` STILL FAIL?")
print("If this works once camoufox is present, the manual playwright/camoufox calls")
print("and the sed on fingerprints.py can all be deleted.")
print("NB: `scrapling` is a console script, not a module — an earlier version of this")
print("script ran `python -m scrapling install`, which fails with")
print("'No module named scrapling.__main__' and measured nothing.\n")
try:
    r = subprocess.run(["scrapling", "install"], capture_output=True,
                       text=True, timeout=420)
    rc, out, err = r.returncode, (r.stdout or ""), (r.stderr or "")
except FileNotFoundError:
    rc, out, err = None, "", "`scrapling` console script not on PATH"
except subprocess.TimeoutExpired:
    rc, out, err = None, "", "TIMED OUT after 420s"
except Exception as exc:
    rc, out, err = None, "", f"{type(exc).__name__}: {exc}"
print(f"  returncode: {rc}")
print("  " + ((err or out).strip()[-1800:] or "(no output)").replace("\n", "\n  "))

# ------------------------------------------------- 7. can stealth actually fetch?
hdr("7. CAN StealthyFetcher LAUNCH AT ALL?")
try:
    from scrapling import StealthyFetcher
    res = StealthyFetcher.fetch("https://example.com", headless=True)
    body = getattr(res, "body", b"") or b""
    print(f"  OK — status {getattr(res, 'status', None)}, {len(body)} bytes")
    print("  *** StealthyFetcher WORKS. Report this. ***")
except Exception:
    import traceback
    print("  FAILED:")
    print("  " + traceback.format_exc().replace("\n", "\n  "))

# --------------------------------------------------- 8. what the server thinks
hdr("8. WHAT THE SERVER'S OWN STARTUP PROBE REPORTS")
try:
    import server
    print(f"  playwright chromium: {server._probe_playwright_chromium()}")
    print(f"  camoufox browser   : {server._probe_camoufox()}")
except Exception as exc:
    print(f"  could not import server: {type(exc).__name__}: {exc}")

hdr("DONE — paste this entire output back verbatim, untrimmed")
