import json, os, csv, re, html, time
from datetime import datetime, timezone
from scrapling import Fetcher

P = mcp_params() or {}
base = (P.get('base_url') or 'https://dreammakeup.in').rstrip('/')
run = P.get('run_name') or 'wc_products'
root = '/app/datasets/' + run
pages_dir = root + '/pages'
os.makedirs(pages_dir, exist_ok=True)

def strip(t):
    t = re.sub(r'<[^>]+>', ' ', t or '')
    return re.sub(r'\s+', ' ', html.unescape(t)).strip()

discovered = 0
failed = 0
raw = []
page = 1
while page <= 200:
    cache = pages_dir + '/page_%d.json' % page
    data = None
    if os.path.exists(cache):
        try:
            data = json.load(open(cache))
        except Exception:
            data = None
    if data is None:
        url = base + '/wp-json/wc/store/v1/products?per_page=100&page=%d' % page
        ok = False
        for attempt in range(3):
            try:
                r = Fetcher.get(url, timeout=60)
                body = r.body.decode() if isinstance(r.body, (bytes, bytearray)) else r.body
                if r.status == 429:
                    time.sleep([5, 15, 35][attempt]); continue
                data = json.loads(body)
                ok = True
                break
            except Exception:
                time.sleep([5, 15, 35][attempt])
        if not ok:
            failed += 1
            break
        json.dump(data, open(cache, 'w'))
    if not isinstance(data, list) or not data:
        break
    raw.extend(data)
    discovered += len(data)
    if len(data) < 100:
        break
    page += 1

rows = []
for p in raw:
    pr = p.get('prices') or {}
    mn = int(pr.get('currency_minor_unit') or 2)
    def money(v):
        try:
            return round(float(v) / (10 ** mn), 2)
        except Exception:
            return None
    rows.append({
        'id': p.get('id'),
        'name': strip(p.get('name')),
        'url': p.get('permalink'),
        'sku': p.get('sku'),
        'type': p.get('type'),
        'price': money(pr.get('price')),
        'regular_price': money(pr.get('regular_price')),
        'sale_price': money(pr.get('sale_price')),
        'on_sale': p.get('on_sale'),
        'in_stock': p.get('is_in_stock', True),
        'categories': [c.get('name') for c in (p.get('categories') or [])],
        'tags': [t.get('name') for t in (p.get('tags') or [])],
        'short_description': strip(p.get('short_description'))[:400],
        'description': strip(p.get('description'))[:1500],
        'image': (p.get('images') or [{}])[0].get('src'),
        'variations': len(p.get('variations') or []),
        'attributes': {a.get('name'): [t.get('name') for t in (a.get('terms') or [])] for a in (p.get('attributes') or [])},
        'avg_rating': p.get('average_rating'),
        'review_count': p.get('review_count'),
    })

jl = root + '/products.jsonl'
with open(jl, 'w') as f:
    for r_ in rows:
        f.write(json.dumps(r_, ensure_ascii=False) + '\n')
csv_path = root + '/products.csv'
with open(csv_path, 'w', newline='') as f:
    w = csv.writer(f)
    w.writerow(['id', 'name', 'price', 'regular_price', 'in_stock', 'type', 'variations', 'categories', 'url'])
    for r_ in rows:
        w.writerow([r_['id'], r_['name'], r_['price'], r_['regular_price'], 'yes' if r_['in_stock'] else 'no', r_['type'], r_['variations'], '; '.join(r_['categories']), r_['url']])

mcp_save({
    'status': 'success' if rows and failed == 0 else 'partial',
    'workflow_complete': True,
    'source_fetched_at': datetime.now(timezone.utc).isoformat(),
    'records_written': len(rows),
    'artifacts': [jl, csv_path],
    'scope': {'discovered': discovered, 'processed': len(rows), 'failed': failed},
})
