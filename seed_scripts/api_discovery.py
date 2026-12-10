r"""Answer the question that decides every scrape job: HTML or API?

Run this FIRST on any unfamiliar site. It takes one page load and tells you whether
to parse HTML or replay a JSON endpoint — the decision that, gotten wrong, wastes the
entire job. On one metrics dashboard that mistake cost four runs, a 49-page crawl that
collapsed to 23 identical pages, and a 65,773-byte payload truncated to 300 bytes,
all to eventually find one POST endpoint the network tab shows immediately.

Works on any URL. Not site-specific — that is the point.

What it does:
  1. Fetches the raw HTML (no browser) and measures how much text is actually in it.
  2. Loads the same URL in a real browser, capturing every JSON request/response with
     FULL bodies — including request post_data, which is what a POST API needs and
     what a query-string-only view misses.
  3. Compares raw vs rendered, looks for framework hydration markers, and returns a
     verdict with the endpoints a harvester would target.

Response bodies are written to disk in full. Request HEADER NAMES are recorded;
values never are, because one of them is usually a token.
"""
import json, re, time, hashlib
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse, parse_qs
from scrapling import Fetcher

params = mcp_params()
url = params.get('url') or params.get('base_url')
if not url:
    mcp_save({'status': 'failed', 'error': "pass params={'url': '<the page to inspect>'}"})
    raise SystemExit(0)
run = params.get('run', 'api_discovery_' + datetime.utcnow().strftime('%Y%m%d_%H%M%S'))
outdir = Path('/app/datasets') / run
(outdir / 'bodies').mkdir(parents=True, exist_ok=True)
# Strings you can see on the page. The single most reliable test: if a value you can
# read is absent from the raw HTML, the page is client-rendered.
probes = params.get('probe_values') or []
settle = float(params.get('settle_seconds', 5))
clicks = int(params.get('probe_clicks', 0))

report = {'url': url, 'run': run}

# ---------------- 1. raw HTML, no browser ----------------
raw_html, raw_text = '', ''
try:
    r = Fetcher.get(url, timeout=30, stealthy_headers=True, follow_redirects=True)
    body = getattr(r, 'body', None)
    raw_html = body.decode('utf-8', 'ignore') if isinstance(body, bytes) else (getattr(r, 'text', '') or str(body or ''))
    report['raw_status'] = getattr(r, 'status', None) or getattr(r, 'status_code', None)
except Exception as exc:
    report['raw_error'] = repr(exc)[:200]
raw_text = re.sub(r'<script[^>]*>.*?</script>|<style[^>]*>.*?</style>', ' ', raw_html, flags=re.S | re.I)
raw_text = re.sub(r'<[^>]+>', ' ', raw_text)
raw_text = re.sub(r'\s+', ' ', raw_text).strip()
report['raw_html_bytes'] = len(raw_html)
report['raw_visible_text_chars'] = len(raw_text)

# Hydration markers mean a JS framework builds the page after delivery.
markers = [m for m in ('__NEXT_DATA__', '__NUXT__', '__remixContext', 'window.__INITIAL_STATE__',
                       'data-reactroot', 'ng-version', 'id="root"', 'id="__next"')
           if m in raw_html]
report['framework_markers'] = markers

# ---------------- 2. the browser, capturing everything JSON ----------------
calls = []
page, done = mcp_new_page()
try:
    def on_response(resp):
        try:
            u = resp.url
            ct = (resp.headers.get('content-type') or '')
            if 'json' not in ct and '/api/' not in u and '/v1/' not in u and '/v2/' not in u and '/v3/' not in u and '/v4/' not in u:
                return
            if any(n in u for n in ('clarity', 'google-analytics', 'googletagmanager',
                                    'doubleclick', 'facebook', 'hotjar', 'segment',
                                    'posthog', 'sentry', 'formbricks', 'rudder')):
                return          # telemetry, not data
            entry = {'url': u.split('?')[0], 'full_url': u[:500], 'status': resp.status,
                     'content_type': ct[:80],
                     'method': (resp.request.method if resp.request else None),
                     'query_keys': sorted(parse_qs(urlparse(u).query).keys()),
                     'post_data': None, 'request_header_names': [], 'body_bytes': 0}
            try:
                req = resp.request
                if req:
                    # The parameters of a POST API live HERE, not in the query string.
                    entry['post_data'] = (req.post_data or None)
                    entry['request_header_names'] = sorted((req.headers or {}).keys())
                    entry['auth_header_present'] = any(
                        k.lower() in ('authorization', 'x-api-key', 'x-auth-token')
                        for k in (req.headers or {}))
            except Exception:
                pass
            try:
                txt = resp.text()
                entry['body_bytes'] = len(txt)
                # Full body to disk. Truncating to a teaser is exactly how a 65KB
                # payload got thrown away four times on the last job.
                if len(txt) > 40:
                    key = hashlib.md5((entry['url'] + '|' + str(len(txt))).encode()).hexdigest()[:12]
                    fp = outdir / 'bodies' / (key + '.json')
                    if not fp.exists():
                        with open(fp, 'w', encoding='utf-8') as f:
                            f.write(txt)
                    entry['body_path'] = str(fp)
                try:
                    parsed = json.loads(txt)
                    entry['top_level_type'] = type(parsed).__name__
                    if isinstance(parsed, dict):
                        entry['top_level_keys'] = sorted(parsed.keys())[:25]
                        d = parsed.get('data')
                        entry['data_is_empty'] = (d == [] or d == {} or d is None)
                        if isinstance(d, dict):
                            entry['data_keys'] = sorted(d.keys())[:25]
                    elif isinstance(parsed, list):
                        entry['list_length'] = len(parsed)
                        if parsed and isinstance(parsed[0], dict):
                            entry['item_keys'] = sorted(parsed[0].keys())[:25]
                except Exception:
                    entry['json_parse'] = 'not valid JSON'
            except Exception:
                pass
            calls.append(entry)
        except Exception:
            pass

    page.on('response', on_response)
    page.goto(url, wait_until='networkidle', timeout=90000)
    time.sleep(settle)
    rendered_text = page.evaluate(r"() => document.body.innerText") or ''
    report['rendered_visible_text_chars'] = len(re.sub(r'\s+', ' ', rendered_text).strip())

    # Optionally click things — many apps fetch nothing until a filter is touched.
    if clicks:
        try:
            targets = page.evaluate(r"""() =>
              Array.from(document.querySelectorAll('button,[role=button],[role=combobox],select'))
                .map((e,i)=>({i, text:(e.innerText||'').trim().slice(0,40)}))
                .filter(x=>x.text).slice(0, 40)
            """) or []
            report['clickable_controls_found'] = len(targets)
            before = len(calls)
            for t in targets[:clicks]:
                try:
                    page.evaluate(
                        r"(i) => {const es=Array.from(document.querySelectorAll('button,[role=button],[role=combobox],select')); if(es[i]) es[i].click();}",
                        t['i'])
                    time.sleep(1.2)
                except Exception:
                    pass
            report['api_calls_triggered_by_clicks'] = len(calls) - before
        except Exception as exc:
            report['click_probe_error'] = repr(exc)[:150]
finally:
    _mcp_dispose(done)

# ---------------- 3. the verdict ----------------
rt = report.get('rendered_visible_text_chars') or 0
rw = report.get('raw_visible_text_chars') or 0
report['probe_values_in_raw_html'] = {p: (p in raw_html) for p in probes}
missing_probes = [p for p in probes if p not in raw_html]

with_payload = [c for c in calls if (c.get('body_bytes') or 0) > 200
                and not c.get('data_is_empty')]
report['json_calls_seen'] = len(calls)
report['json_calls_with_payload'] = len(with_payload)

# A probe value you can see but that is absent from the HTML is decisive. Otherwise
# fall back on the render-growth ratio plus hydration markers.
ratio = (rt / rw) if rw else (999 if rt else 0)
report['render_growth_ratio'] = round(ratio, 2)
client_rendered = bool(
    missing_probes or
    (with_payload and (ratio > 1.5 or markers)) or
    (rw < 500 and rt > 500))

if client_rendered:
    report['verdict'] = 'CLIENT_RENDERED — the API is the target, the DOM is a decoy'
    report['recommendation'] = (
        'Do NOT write DOM selectors and do NOT start from robots.txt or a sitemap. '
        'Replay the endpoints below. For a POST, the parameters are in post_data, not '
        'the query string. If an auth header is present, do not extract the token — '
        "issue calls through the page's own fetch() inside page.evaluate so the browser "
        'attaches it.')
else:
    report['verdict'] = 'SERVER_RENDERED — parse the HTML with Fetcher, skip the browser'
    report['recommendation'] = (
        'The text is already in the raw HTML, so a browser is ~20x wasted. Parse with '
        'Fetcher + lxml. robots.txt and sitemaps ARE useful here for enumerating URLs.')

# Rank endpoints the way a harvester cares about: biggest real payloads first.
seen = {}
for c in sorted(calls, key=lambda x: -(x.get('body_bytes') or 0)):
    k = (c['url'], c.get('method'))
    if k in seen:
        seen[k]['hits'] += 1
        continue
    c['hits'] = 1
    seen[k] = c
report['endpoints'] = list(seen.values())[:15]

with open(outdir / 'discovery.json', 'w', encoding='utf-8') as f:
    json.dump({'report': report, 'all_calls': calls}, f, ensure_ascii=False, indent=2)

mcp_save({
    'run': run,
    'url': url,
    'verdict': report['verdict'],
    'recommendation': report['recommendation'],
    'raw_visible_text_chars': rw,
    'rendered_visible_text_chars': rt,
    'render_growth_ratio': report['render_growth_ratio'],
    'framework_markers': markers,
    'probe_values_missing_from_html': missing_probes,
    'json_calls_seen': len(calls),
    'json_calls_with_payload': len(with_payload),
    # Everything a harvester needs to replay, without the response bodies inline.
    'endpoints': [{k: v for k, v in e.items()
                   if k in ('url', 'method', 'status', 'hits', 'body_bytes',
                            'query_keys', 'post_data', 'auth_header_present',
                            'top_level_keys', 'data_keys', 'item_keys', 'list_length',
                            'data_is_empty', 'body_path')}
                  for e in report['endpoints'][:8]],
    'bodies_dir': str(outdir / 'bodies'),
    'discovery_path': str(outdir / 'discovery.json'),
})
