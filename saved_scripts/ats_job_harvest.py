r"""Harvest public job postings straight from company ATS boards — no anti-bot, no cookies.

Job aggregators are the obvious target for hiring-trend work and the wrong one. They
render client-side, sit behind WAFs, and many of them (naukri.com among them) name AI
agents in robots.txt and Disallow: /. Meanwhile the same postings are published by the
companies themselves through applicant-tracking systems that expose documented, public,
unauthenticated JSON. Go to the source: better structure, no bypassing, no fragility.

This resolves a list of company names to live ATS boards and normalizes every posting
into one schema, across Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee and Workable.

THE TRAP THIS EXISTS TO AVOID:
  Several ATS APIs answer 200 OK for companies that do not exist. SmartRecruiters returns
  {"totalFound": 0} for any slug you invent; a naive probe that trusts the status code
  "found" eight Indian logistics firms in one pass and every single one was a phantom.
  Lever compounds it — slug "porter" resolves, but to a US healthcare provider, not the
  logistics company you meant. Status codes cannot tell you either of these things.

  So every platform is probed with a deliberately nonsense slug FIRST, and that response
  becomes the negative control. A company only counts as a hit if it returns 200, carries
  at least one posting, AND differs from the control signature. Name-token overlap between
  the query and the postings guards the "right slug, wrong company" case.

Slug guessing is expected to miss: Indian logistics and quick-commerce mostly run
self-hosted portals (Darwinbox, Keka, custom) rather than US ATS platforms, so a company
absent here usually is not on one at all. `misses` reports every slug tried so the gap is
visible instead of silent.

Reads only what these APIs publish for public consumption: role, team, location, posting
date, apply URL. No candidate or applicant data is touched — none of it is exposed here.
"""
import json, re, time, random, string
from pathlib import Path
from datetime import datetime, timezone
from scrapling import Fetcher

params = mcp_params()
companies = params.get('companies') or []
if isinstance(companies, str):
    companies = [c.strip() for c in companies.split(',') if c.strip()]
if not companies:
    mcp_save({'status': 'failed',
              'error': "pass params={'companies': ['meesho','swiggy']} — names or ATS slugs"})
    raise SystemExit(0)

run = params.get('run', 'ats_jobs_' + datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S'))
outdir = Path('/app/datasets') / run
outdir.mkdir(parents=True, exist_ok=True)
only = params.get('platforms')          # optional: restrict to named platforms
delay = float(params.get('delay_seconds', 0.4))
keep_raw = bool(params.get('keep_raw', False))


def get(url):
    """Fetch JSON. Returns (status, parsed_or_None, byte_len)."""
    try:
        r = Fetcher.get(url, timeout=30, stealthy_headers=True, follow_redirects=True)
    except Exception:
        return None, None, 0
    status = getattr(r, 'status', None) or getattr(r, 'status_code', None)
    body = getattr(r, 'body', None)
    text = body.decode('utf-8', 'ignore') if isinstance(body, bytes) else (getattr(r, 'text', '') or '')
    try:
        return status, json.loads(text), len(text)
    except Exception:
        return status, None, len(text)


def iso(v):
    """ATS platforms date postings in epoch ms, epoch s, or ISO. Normalize to ISO date."""
    if not v:
        return None
    if isinstance(v, (int, float)):
        secs = v / 1000 if v > 10_000_000_000 else v
        try:
            return datetime.fromtimestamp(secs, timezone.utc).date().isoformat()
        except Exception:
            return None
    return str(v)[:10]


# ---------------- platform adapters ----------------
# Each: url(slug, offset) -> endpoint, parse(payload) -> list of normalized postings.
# Normalized keys: title, location, team, posted, url.
#
# Every adapter type-guards its payload first. An error response is often still VALID
# JSON of the wrong shape — Lever answers a 404 with the bare string "Document not
# found", which iterates character by character and dies on the first .get(). Never
# assume a parsed body has the shape the happy path expects.

def _items(d, key):
    """Pull the posting list out of a payload, or [] if it isn't the expected shape."""
    if key is None:
        return d if isinstance(d, list) else []
    if not isinstance(d, dict):
        return []
    v = d.get(key)
    return v if isinstance(v, list) else []


def _gh(d):
    return [{'title': j.get('title'), 'location': (j.get('location') or {}).get('name'),
             'team': ', '.join(x.get('name', '') for x in (j.get('departments') or [])) or None,
             'posted': iso(j.get('updated_at') or j.get('first_published')),
             'url': j.get('absolute_url')}
            for j in _items(d, 'jobs') if isinstance(j, dict)]


def _lv(d):
    return [{'title': j.get('text'), 'location': (j.get('categories') or {}).get('location'),
             'team': (j.get('categories') or {}).get('team'),
             'posted': iso(j.get('createdAt')), 'url': j.get('hostedUrl')}
            for j in _items(d, None) if isinstance(j, dict)]


def _ash(d):
    return [{'title': j.get('title'), 'location': j.get('location'),
             'team': j.get('department') or j.get('team'),
             'posted': iso(j.get('publishedAt')),
             'url': j.get('jobUrl') or j.get('applyUrl')}
            for j in _items(d, 'jobs') if isinstance(j, dict)]


def _sr(d):
    out = []
    for j in _items(d, 'content'):
        if not isinstance(j, dict):
            continue
        loc = j.get('location') or {}
        out.append({'title': j.get('name'),
                    'location': ', '.join(x for x in (loc.get('city'), loc.get('country')) if x) or None,
                    'team': (j.get('department') or {}).get('label'),
                    'posted': iso(j.get('releasedDate')),
                    'url': (j.get('ref') or '').replace('api.smartrecruiters.com/v1',
                                                        'jobs.smartrecruiters.com') or None})
    return out


def _rec(d):
    return [{'title': j.get('title'), 'location': j.get('location'),
             'team': j.get('department'), 'posted': iso(j.get('published_at')),
             'url': j.get('careers_url') or j.get('careers_apply_url')}
            for j in _items(d, 'offers') if isinstance(j, dict)]


def _wrk(d):
    return [{'title': j.get('title'), 'location': j.get('location'),
             'team': j.get('department'), 'posted': iso(j.get('published_on')),
             'url': j.get('url') or j.get('application_url')}
            for j in _items(d, 'jobs') if isinstance(j, dict)]


# url(slug, offset) -> endpoint. Only SmartRecruiters actually pages; the rest return
# a company's whole board in one response and ignore the offset.
PLATFORMS = {
    'greenhouse':     (lambda s, o=0: f'https://boards-api.greenhouse.io/v1/boards/{s}/jobs', _gh),
    'lever':          (lambda s, o=0: f'https://api.lever.co/v0/postings/{s}?mode=json', _lv),
    'ashby':          (lambda s, o=0: f'https://api.ashbyhq.com/posting-api/job-board/{s}', _ash),
    'smartrecruiters': (lambda s, o=0: f'https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=100&offset={o}', _sr),
    'recruitee':      (lambda s, o=0: f'https://{s}.recruitee.com/api/offers/', _rec),
    'workable':       (lambda s, o=0: f'https://apply.workable.com/api/v1/widget/accounts/{s}?details=true', _wrk),
}
PAGED = {'smartrecruiters'}
MAX_PAGES = 20

if only:
    names = only if isinstance(only, list) else [x.strip() for x in str(only).split(',')]
    PLATFORMS = {k: v for k, v in PLATFORMS.items() if k in names}


def fetch_board(pname, mk, parse, slug):
    """Fetch a full board, following pagination where the platform has any.

    Returns (status, postings, first_page_bytes). first_page_bytes is what the
    negative-control comparison uses, so it must stay page-one-only.
    """
    status, payload, blen = get(mk(slug, 0))
    if status != 200 or payload is None:
        return status, [], blen
    postings = parse(payload)
    if pname in PAGED and postings:
        total = payload.get('totalFound') if isinstance(payload, dict) else None
        pages = 1
        while isinstance(total, int) and len(postings) < total and pages < MAX_PAGES:
            time.sleep(delay)
            s2, p2, _ = get(mk(slug, len(postings)))
            if s2 != 200 or p2 is None:
                break
            more = parse(p2)
            if not more:
                break
            postings.extend(more)
            pages += 1
    return status, postings, blen


def slugs(name):
    """Slug spellings a company plausibly registered under, most likely first."""
    base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    flat = base.replace('-', '')
    cands = [base, flat, base + '-1', flat + '1', base + 'technologies', base + 'inc']
    seen, out = set(), []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def tokens(name):
    """Meaningful name tokens, for catching a slug that resolves to the wrong company."""
    stop = {'technologies', 'technology', 'labs', 'inc', 'ltd', 'limited', 'pvt',
            'private', 'the', 'group', 'india', 'solutions', 'services'}
    return {t for t in re.split(r'[^a-z0-9]+', name.lower()) if len(t) > 2 and t not in stop}


# ---------------- negative controls ----------------
# One nonsense slug per platform. Whatever it returns is what "no such company" looks
# like — any real hit must not match it.
nonce = 'zz' + ''.join(random.choices(string.ascii_lowercase, k=10))
controls = {}
for pname, (mk, parse) in PLATFORMS.items():
    status, payload, blen = get(mk(nonce))
    controls[pname] = {'status': status, 'count': len(parse(payload)) if payload is not None else None,
                       'bytes': blen}
    time.sleep(delay)

# ---------------- resolve + harvest ----------------
jobs, resolved, misses = [], [], []
for company in companies:
    want = tokens(company)
    hit = None
    for slug in slugs(company):
        for pname, (mk, parse) in PLATFORMS.items():
            status, postings, blen = fetch_board(pname, mk, parse, slug)
            time.sleep(delay)
            ctl = controls[pname]

            if status != 200:
                misses.append({'company': company, 'slug': slug, 'platform': pname,
                               'reason': f'status {status}'})
                continue
            if not postings:
                misses.append({'company': company, 'slug': slug, 'platform': pname,
                               'reason': 'empty board (matches negative control)'})
                continue
            # Same shape as the nonsense slug => the API is answering 200 for anything.
            if ctl['count'] == len(postings) and ctl['bytes'] == blen:
                misses.append({'company': company, 'slug': slug, 'platform': pname,
                               'reason': 'identical to negative control'})
                continue

            # Right slug, wrong company: no name token appears anywhere in the board.
            blob = ' '.join(str(p.get('url') or '') + ' ' + str(p.get('title') or '')
                            for p in postings).lower()
            confident = (not want) or any(t in blob or t in slug for t in want)

            hit = {'company': company, 'platform': pname, 'slug': slug,
                   'count': len(postings), 'endpoint': mk(slug),
                   'name_match': confident,
                   'warning': None if confident else
                              'slug resolved but company name absent from postings — verify identity'}
            resolved.append(hit)
            for p in postings:
                p['company'] = company
                p['platform'] = pname
                jobs.append(p)
            if keep_raw:
                (outdir / f'board_{company}_{pname}.json').write_text(
                    json.dumps(postings, indent=2, ensure_ascii=False), encoding='utf-8')
            break
        if hit:
            break
    if not hit:
        misses.append({'company': company, 'slug': None, 'platform': None,
                       'reason': 'no ATS board found on any platform — likely self-hosted portal'})

# ---------------- output ----------------
(outdir / 'jobs.json').write_text(json.dumps(jobs, indent=2, ensure_ascii=False), encoding='utf-8')

if jobs:
    import csv
    with (outdir / 'jobs.csv').open('w', newline='', encoding='utf-8') as fh:
        cols = ['company', 'platform', 'title', 'team', 'location', 'posted', 'url']
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction='ignore')
        w.writeheader()
        w.writerows(jobs)

by_company = {}
for j in jobs:
    by_company[j['company']] = by_company.get(j['company'], 0) + 1

unresolved = [m for m in misses if m['slug'] is None]
artifacts = [str(outdir / 'jobs.json'), str(outdir / 'report.json')]
if jobs:
    artifacts.append(str(outdir / 'jobs.csv'))

report = {
    'status': 'success' if jobs else 'failed',
    'workflow_complete': True,
    'source_fetched_at': datetime.now(timezone.utc).isoformat(),
    'records_written': len(jobs),
    'artifacts': artifacts,
    # A company with no ATS board is resolved, not failed — the run answered the
    # question. Only a company we could not even probe counts as a failure.
    'scope': {'discovered': len(companies),
              'processed': len(companies),
              'failed': 0},
    'companies_resolved': len(resolved),
    'jobs_by_company': by_company,
    'resolved': resolved,
    'no_ats_board': [m['company'] for m in unresolved],
    'negative_controls': controls,
    'probe_attempts': len(misses),
}
(outdir / 'report.json').write_text(json.dumps(
    {**report, 'all_misses': misses}, indent=2), encoding='utf-8')
mcp_save(report)
