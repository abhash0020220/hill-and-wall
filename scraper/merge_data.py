"""Combine the refreshed House and Senate reports with retained historical trades.

The scrapers refresh the current and previous filing years. Once records age
out of that window, carry them forward from the last published dataset rather
than dropping them from the dashboard. Filing year, not trade year, determines
whether a record is historical.
"""
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(__file__).parent.parent / 'data'


def read_trades(path):
    if not path.exists():
        return []
    rows = json.loads(path.read_text())
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f'Expected a list of trade records in {path}')
    return rows


def filing_year(trade):
    try:
        return datetime.strptime(trade.get('filed_date') or '', '%m/%d/%Y').year
    except (TypeError, ValueError):
        return None


def report_key(trade):
    link = trade.get('ptr_link')
    return (trade.get('chamber'), link) if link else None


def retain_history(previous, fresh, current_year):
    cutoff = current_year - 1
    refreshed_reports = {report_key(trade) for trade in fresh if report_key(trade)}
    # Fallback for an unusual row without a report URL: match exact rows,
    # preserving multiplicity rather than collapsing legitimate identical trades.
    fresh_without_link = Counter(
        json.dumps(trade, sort_keys=True) for trade in fresh if not report_key(trade)
    )
    archived = []
    for trade in previous:
        year = filing_year(trade)
        if year is not None and year >= cutoff:
            continue
        # If an older filing is explicitly refreshed, use its new contents.
        key = report_key(trade)
        if key in refreshed_reports:
            continue
        if key is None:
            row_key = json.dumps(trade, sort_keys=True)
            if fresh_without_link[row_key]:
                fresh_without_link[row_key] -= 1
                continue
        archived.append(trade)
    return archived


def merge(current_year=None):
    if current_year is None:
        current_year = datetime.now(timezone.utc).year
    output = DATA_DIR / 'transactions.json'
    house = read_trades(DATA_DIR / 'house_trades.json')
    senate = read_trades(DATA_DIR / 'senate_trades.json')
    previous = read_trades(output)
    fresh = house + senate
    archived = retain_history(previous, fresh, current_year)
    combined = fresh + archived
    temporary = output.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(combined, indent=2))
    temporary.replace(output)
    print(f'Merged {len(house)} House + {len(senate)} Senate + '
          f'{len(archived)} historical = {len(combined)} trades into transactions.json')


if __name__ == '__main__':
    merge()
