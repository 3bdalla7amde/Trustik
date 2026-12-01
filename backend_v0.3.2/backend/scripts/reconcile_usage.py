"""Compare provider totals against a matching closed ledger window."""
import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sqlite3


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('Use a timezone in every window boundary.')
    return result.timestamp()


def reconcile(db, *, provider, project, start, end, external=None):
    if start >= end:
        raise ValueError('The observation window must have a positive duration.')
    rows = db.execute("""SELECT outcome,usage FROM provider_attempts WHERE provider=? AND project=?
                       AND started>=? AND started<?""", (provider, project, start, end)).fetchall()
    summary = Counter()
    tokens = Counter()
    for outcome, encoded in rows:
        summary[outcome] += 1
        usage = json.loads(encoded) if encoded else {}
        tokens.update(usage)
        if 'totalTokenCount' in usage or 'total_tokens' in usage:
            summary['reported_total'] += 1
            if usage.get('totalTokenCount', usage.get('total_tokens')) == 0:
                summary['confirmed_zero'] += 1
        elif not outcome.startswith('http_'):
            summary['unknown_billing'] += 1
        else:
            summary['missing_usage'] += 1
    total = tokens['totalTokenCount'] + tokens['total_tokens']
    unassigned = db.execute("""SELECT count(*) FROM provider_attempts
                              WHERE provider=? AND project IS NULL AND started>=? AND started<?""",
                            (provider, start, end)).fetchone()[0]
    return {'provider': provider, 'project': project, 'window_start': start, 'window_end': end,
            'started': len(rows), 'outcomes': dict(summary), 'usage_fields': dict(tokens),
            'reported_tokens': total, 'unassigned_provider_attempts': unassigned,
            'dashboard_tokens': external, 'dashboard_minus_reported': external-total if external is not None else None}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--provider', default='gemini')
    parser.add_argument('--project', required=True)
    parser.add_argument('--start', required=True, type=timestamp)
    parser.add_argument('--end', required=True, type=timestamp)
    parser.add_argument('--dashboard-total', type=int)
    args = parser.parse_args()
    with sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True) as db:
        print(json.dumps(reconcile(db, provider=args.provider, project=args.project, start=args.start,
                                   end=args.end, external=args.dashboard_total), indent=2))
