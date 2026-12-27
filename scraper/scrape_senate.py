"""Scrapes Senate Periodic Transaction Reports from efdsearch.senate.gov.

The public report index is refreshed for the requested years. Previously
downloaded reports are reused by report URL and submission date; newly listed
reports (including separately submitted amendments) are downloaded once. An
updated submission date invalidates the cached report. Access denials or other
incomplete refreshes fail before changing the published data or cache.

Usage: python3 scrape_senate.py [years...]
Writes ../data/senate_trades.json and ../data/senate_reports.json.
"""
import datetime
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from build_senate_lookup import norm
from slugify import member_url as build_member_url

# efdsearch's own search results are the *only* place these two problems
# show up — checked directly against the raw JSON response:
#   1. Some last names carry a trailing ", Jr."/", II" suffix or a stray
#      comma (e.g. "Moran,  ", "King, Jr.") that the Senate's official
#      roster XML doesn't have, so a plain last-name match misses them.
#   2. Sen. Markwayne Mullin (R-OK) is absent from senate.gov's own
#      contact-info XML entirely — confirmed by searching that feed for
#      both "Mullin" and "Markwayne" and finding neither. Not a join bug;
#      the source government feed itself has a gap for him. His party/state
#      are public record, so it's patched in manually here rather than left
#      silently blank.
SUFFIX_RE = re.compile(r',?\s*(jr\.?|sr\.?|i{2,3}|iv)\s*$', re.I)
MANUAL_SENATOR_OVERRIDES = {
    # bioguide_id verified directly against congress.gov's own member URL
    # (congress.gov/member/markwayne-mullin/M001190), not guessed.
    'mullin': [{'party': 'R', 'state': 'OK', 'name': 'Markwayne Mullin', 'first_name': 'Markwayne', 'bioguide_id': 'M001190'}],
}


def clean_last_name(last_name):
    return SUFFIX_RE.sub('', norm(last_name).rstrip(',').strip())


def days_between(transaction_date, filed_date):
    try:
        fmt = '%m/%d/%Y'
        return (datetime.datetime.strptime(filed_date, fmt) - datetime.datetime.strptime(transaction_date, fmt)).days
    except (ValueError, TypeError):
        return None


def lookup_senator(lookup, first_name, last_name):
    key = clean_last_name(last_name)
    candidates = lookup.get(key) or MANUAL_SENATOR_OVERRIDES.get(key, [])
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        # Collision (e.g. two Sen. Scotts) — disambiguate by first initial,
        # since PTR filings use legal first names that otherwise rarely
        # match the roster's commonly-known name at all.
        initial = norm(first_name)[:1]
        for c in candidates:
            if norm(c['first_name'])[:1] == initial:
                return c
    return {}

ROOT = 'https://efdsearch.senate.gov'
LANDING_PAGE_URL = f'{ROOT}/search/home/'
REPORTS_URL = f'{ROOT}/search/report/data/'
BATCH_SIZE = 100
DELAY = 0.4

TYPE_MAP = {
    'Purchase': 'Purchase',
    'Sale (Full)': 'Sale (Full)',
    'Sale (Partial)': 'Sale (Partial)',
    'Exchange': 'Exchange',
}


def make_session():
    client = requests.Session()
    client.headers.update({'User-Agent': 'Mozilla/5.0 (compatible; senate-stock-watcher/1.0; personal portfolio project)'})
    resp = client.get(LANDING_PAGE_URL, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, 'lxml')
    form_csrf = soup.find(attrs={'name': 'csrfmiddlewaretoken'})['value']
    agreement = client.post(LANDING_PAGE_URL, data={'csrfmiddlewaretoken': form_csrf, 'prohibition_agreement': '1'},
                headers={'Referer': LANDING_PAGE_URL}, timeout=30)
    agreement.raise_for_status()
    return client


def list_filings(client, year):
    csrftoken = client.cookies.get('csrftoken') or client.cookies.get('csrf')
    filings = []
    start = 0
    while True:
        payload = {
            'start': start, 'length': BATCH_SIZE, 'report_types': '[11]', 'filer_types': '[]',
            'submitted_start_date': f'01/01/{year} 00:00:00', 'submitted_end_date': f'12/31/{year} 23:59:59',
            'candidate_state': '', 'senator_state': '', 'office_id': '', 'first_name': '',
            'last_name': '', 'csrfmiddlewaretoken': csrftoken,
        }
        resp = client.post(REPORTS_URL, data=payload, headers={'Referer': f'{ROOT}/search/'}, timeout=30)
        resp.raise_for_status()
        rows = resp.json()['data']
        if not isinstance(rows, list):
            raise ValueError('Unexpected Senate report index response')
        if not rows:
            break
        for row in rows:
            first_name, last_name, _office, link_html, filing_date = row
            m = re.search(r'href="([^"]+)"', link_html)
            if not m:
                raise ValueError('A Senate index row is missing its report link')
            href = m.group(1)
            if not href.startswith(('/search/view/ptr/', '/search/view/paper/')):
                raise ValueError(f'Unexpected Senate report link: {href}')
            filings.append({
                'first_name': first_name, 'last_name': last_name,
                'url': f'{ROOT}{href}', 'filing_date': filing_date,
                'is_paper': '/search/view/paper/' in href,
            })
        start += BATCH_SIZE
        time.sleep(DELAY)
    return filings


def parse_ptr_page(client, url):
    resp = client.get(url, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, 'lxml')
    table = soup.find('table')
    if table is None or table.find('tbody') is None:
        raise ValueError(f'Expected Senate transaction table at {url}')
    trades = []
    for tr in table.find('tbody').find_all('tr'):
        cells = tr.find_all('td')
        if len(cells) < 9:
            continue
        _idx, tx_date, owner, ticker_cell, asset_cell, asset_type, txn_type, amount, comment = cells[:9]
        # Exchange transactions can list two tickers in this cell (old
        # ticker <br/> new ticker); take just the first (the "from" side)
        # rather than get_text(), which would run them together with no
        # separator (e.g. "ETRN" + "EQT" -> "ETRNEQT").
        ticker_link = ticker_cell.find('a')
        ticker = ticker_link.get_text(strip=True) if ticker_link else ticker_cell.get_text(strip=True)
        asset_desc = asset_cell.contents[0].strip() if asset_cell.contents else asset_cell.get_text(strip=True)
        if not ticker or ticker == '--':
            continue
        trades.append({
            'ticker': ticker,
            'asset_description': re.sub(r'\s+', ' ', asset_desc),
            'asset_type': asset_type.get_text(strip=True),
            'type': TYPE_MAP.get(txn_type.get_text(strip=True), txn_type.get_text(strip=True)),
            'transaction_date': tx_date.get_text(strip=True),
            'owner': owner.get_text(strip=True),
            'amount': amount.get_text(strip=True),
        })
    return trades


DATA_DIR = Path(__file__).parent.parent / 'data'
CACHE_VERSION = 1


def filing_year(value):
    return datetime.datetime.strptime(value, '%m/%d/%Y').year


def load_previous(data_dir):
    path = data_dir / 'senate_trades.json'
    previous = json.loads(path.read_text()) if path.exists() else []
    if not isinstance(previous, list) or any(not isinstance(row, dict) for row in previous):
        raise ValueError('Invalid previous Senate dataset')
    return previous


def valid_report_url(url):
    parts = urlsplit(url)
    return (parts.scheme == 'https' and parts.netloc == 'efdsearch.senate.gov'
            and parts.path.startswith('/search/view/ptr/') and not parts.query
            and not parts.fragment)


def load_cache(data_dir, previous):
    path = data_dir / 'senate_reports.json'
    if path.exists():
        document = json.loads(path.read_text())
        if document.get('version') != CACHE_VERSION or not isinstance(document.get('reports'), dict):
            raise ValueError('Invalid Senate report cache (retaining prior data)')
        cache = document['reports']
    else:
        cache = {}
    # Bootstrap from the last successfully published rows. Some reports have
    # zero ticker rows or were entirely deduplicated; their absence is not
    # evidence that they were fetched. Fetch those unknown links once.
    seeded = {}
    for row in previous:
        url = row.get('ptr_link')
        if not url or not valid_report_url(url):
            raise ValueError('Previous Senate trade has an invalid report link')
        date = row['filed_date']
        filing_year(date)
        entry = seeded.setdefault(url, {'filing_date': date, 'trades': []})
        if entry['filing_date'] != date:
            raise ValueError(f'Conflicting dates for cached report {url}')
        entry['trades'].append(row)
    for url, entry in seeded.items():
        if url not in cache:
            cache[url] = entry
    # A corrupt cache should never silently become a clean-looking dataset.
    for url, entry in cache.items():
        if not valid_report_url(url) or not isinstance(entry, dict):
            raise ValueError('Invalid cached Senate report')
        filing_year(entry['filing_date'])
        if not isinstance(entry.get('trades'), list) or any(
                not isinstance(row, dict) or not row.get('ticker') or
                not all(k in row for k in ('transaction_date', 'owner', 'type', 'amount'))
                for row in entry['trades']):
            raise ValueError(f'Invalid cached trades for {url}')
    return cache


def enrich(trades, filing, lookup):
    info = lookup_senator(lookup, filing['first_name'], filing['last_name'])
    member = info.get('name') or f"{filing['first_name']} {filing['last_name']}".strip()
    for trade in trades:
        yield dict(trade, member=member, office=info.get('state', ''),
                   state=info.get('state', ''), party=info.get('party'),
                   chamber='Senate', ptr_link=filing['url'],
                   member_url=build_member_url(member, info.get('bioguide_id')),
                   filed_date=filing['filing_date'],
                   days_to_file=days_between(trade['transaction_date'], filing['filing_date']))


def refresh(years, data_dir=DATA_DIR, client=None):
    years = set(years)
    previous = load_previous(data_dir)
    cache = load_cache(data_dir, previous)
    lookup = json.loads((data_dir / 'senate_lookup.json').read_text())
    if client is None:
        client = make_session()

    # Read every index first. Do not replace a complete snapshot with an
    # apparently incomplete list; missing known reports require investigation.
    indexed = {}
    for year in sorted(years):
        filings = list_filings(client, year)
        parseable = [f for f in filings if not f['is_paper']]
        print(f'{year}: {len(filings)} filings ({len(parseable)} parseable, '
              f'{len(filings) - len(parseable)} scanned/paper)', file=sys.stderr)
        for filing in parseable:
            url = filing['url']
            if not valid_report_url(url) or filing_year(filing['filing_date']) != year:
                raise ValueError(f'Invalid report in Senate index: {url}')
            if url in indexed and indexed[url] != filing:
                raise ValueError(f'Conflicting index rows for {url}')
            indexed[url] = filing
    missing = [url for url, entry in cache.items()
               if filing_year(entry['filing_date']) in years and url not in indexed]
    if missing:
        raise ValueError(f'Senate index omitted {len(missing)} known reports; retaining prior data')

    fetched = reused = 0
    for url, f in indexed.items():
        entry = cache.get(url)
        if entry is not None and entry['filing_date'] == f['filing_date']:
            reused += 1
            continue
        # Do not retry a denied report within this run. A failed refresh
        # must leave both the previous cache and published trades untouched.
        trades = parse_ptr_page(client, url)
        cache[url] = {'filing_date': f['filing_date'], 'trades': trades}
        fetched += 1
        time.sleep(DELAY)

    # Keep previously published report order for duplicate resolution, then
    # append newly listed reports. Otherwise a newly discovered duplicate
    # can unnecessarily replace the provenance of an existing trade.
    ordered = list(dict.fromkeys(row['ptr_link'] for row in previous))
    previous_links = set(ordered)
    ordered.extend(url for url in indexed if url not in previous_links)
    seen = set()
    all_trades = []
    for url in ordered:
        if url not in indexed:
            continue
        for trade in enrich(cache[url]['trades'], indexed[url], lookup):
            key = tuple(trade.get(k) for k in
                        ('member', 'ticker', 'transaction_date', 'type', 'amount', 'owner'))
            if key not in seen:
                seen.add(key)
                all_trades.append(trade)
    print(f'Senate reports reused: {reused}; downloaded: {fetched}; '
          f'{len(all_trades)} unique trades', file=sys.stderr)
    return all_trades, cache


def write_outputs(data_dir, trades, cache):
    # Stage both outputs before replacing either. GitHub Actions commits them
    # together only if this and every later workflow step succeeds.
    outputs = {
        data_dir / 'senate_trades.json': trades,
        data_dir / 'senate_reports.json': {'version': CACHE_VERSION, 'reports': cache},
    }
    for path, value in outputs.items():
        path.with_suffix('.json.tmp').write_text(json.dumps(value, indent=2))
    for path in outputs:
        path.with_suffix('.json.tmp').replace(path)


if __name__ == '__main__':
    current_year = datetime.date.today().year
    years = [int(a) for a in sys.argv[1:]] or [current_year - 1, current_year]
    trades, cache = refresh(years)
    write_outputs(DATA_DIR, trades, cache)
    print(f'Wrote {len(trades)} trades to {DATA_DIR / "senate_trades.json"}', file=sys.stderr)
