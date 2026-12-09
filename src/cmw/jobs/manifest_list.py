"""Owner-side listing of native and backfilled manifest jobs (#41 Phase 3c, #74; backfilled #76).

Rows come from one read-only pass of the Phase 3b checker, so each row carries
its integrity status and shows fields only from sources the checker accepted:
an edited job.json or annotations.json contributes nothing. Nothing is cached or
written, so a listing can never become an integrity anchor. Remote jobs'
state.json lives on their target, so their status and SCF result are unavailable.
"""
from __future__ import annotations

from .catalogue_models import text_value
from .manifest_annotations import FIELDS, OUTCOMES
from .manifest_check import check
from .manifest_legacy import QUALIFIED, order_key
from .manifest_state import STATUS
from .manifests import NATIVE_ID, ManifestError

STATUSES = tuple(dict.fromkeys(value for value in STATUS.values() if value))
# The SCF classifier's vocabulary (cmw.periodic.vasp.scf_classifier.RESULTS), kept
# literal so listing never imports the VASP output readers.
SCF_RESULTS = ('converged', 'labort', 'nelm_reached', 'crashed', 'unknown')
FILTERS = ('system', 'status', 'scf_result', 'outcome', 'parent', 'engine')
ENGINES = ('VASP', 'ORCA', 'Multiwfn', 'Command')  # manifests.add_native and backfill


def _filters(filters):
    unknown = set(filters) - set(FILTERS)
    if unknown:
        raise ManifestError(f'Manifest listing filters are {", ".join(FILTERS)}')
    chosen = {key: value for key, value in filters.items() if value is not None}
    allowed = {'status': STATUSES, 'scf_result': SCF_RESULTS, 'outcome': OUTCOMES, 'engine': ENGINES}
    for key, values in allowed.items():
        if key in chosen and chosen[key] not in values:
            raise ManifestError(f'{key} must be one of {", ".join(values)}')
    if 'parent' in chosen and not (isinstance(chosen['parent'], str) and (
            NATIVE_ID.fullmatch(chosen['parent']) or QUALIFIED.fullmatch(chosen['parent']))):
        raise ManifestError('parent must be a native project ID (J<n>) or a queue-qualified legacy ID')
    if 'system' in chosen:
        try:
            chosen['system'] = text_value(chosen['system'], 'System', empty=False)
        except ValueError as exc:
            raise ManifestError(str(exc)) from exc
    return chosen


def _row(job):
    notes = job.get('annotations') or {}
    codes = [item['code'] for item in job['findings']]
    # A state.json the checker rejected (unreadable, wrong identity or binding) contributes nothing.
    state_ok = not any(item['level'] == 'error' and item['code'].startswith('state') for item in job['findings'])
    return {'id': job['id'], 'integrity': job['status'], 'engine': job.get('engine'),
            'status': job.get('state') if state_ok else None,
            'scf_result': job.get('scf_result') if state_ok else None,
            'system': notes.get('system'), 'outcome': notes.get('outcome'), 'label': notes.get('label'),
            'parent': job.get('parent'), 'remote': 'remote' in codes, 'queue_job_id': job.get('queue_job_id'),
            'errors': sum(item['level'] == 'error' for item in job['findings'])}


def list_jobs(store, root, *, volume_uuid_of=None, **filters):
    """Known native and backfilled jobs in numeric ID order, each with its integrity status; exact AND filters."""
    chosen = _filters(filters)
    result = check(store, root, volume_uuid_of=volume_uuid_of)
    rows = sorted((_row(job) for job in result['jobs']), key=lambda row: order_key(row['id']))
    records = [row for row in rows if all(row[key] == value for key, value in chosen.items())]
    return {'project': result['project'], 'root': result['root'], 'integrity': result['status'],
            'errors': result['errors'], 'findings': result['findings'], 'filters': chosen,
            'matching_count': len(records), 'total_count': len(rows), 'records': records}


def summary_text(result):
    lines = [f'{result["project"]}: {result["matching_count"]} matching / {result["total_count"]} total jobs '
             f'· integrity {result["integrity"]} at {result["root"]}']
    for row in result['records']:
        status = 'remote' if row['remote'] else row['status'] or '—'
        lines.append('  '.join([row['id'], row['integrity'], row['engine'] or '—', status, row['scf_result'] or '—',
                                row['system'] or '—', row['outcome'] or '—',
                                f'parent {row["parent"]}' if row['parent'] else '',
                                f'queue {row["queue_job_id"]}' if row['queue_job_id'] else '', row['label'] or '']).rstrip())
    if result['errors']:
        lines.append(f'{result["errors"]} integrity error(s); run `cmw jobs check --manifest-project` for details')
    return '\n'.join(lines)


def annotation_view(store, root, job_id):
    """One job's current annotations and their receipt-matched history, from one integrity check."""
    result = check(store, root, [job_id], history=True)
    job = result['jobs'][0]
    if 'annotations' in job:
        current, events = job['annotations'], job.get('annotation_events', [])
    elif 'job_sha256' in job and not any(item['code'].startswith('annotations') for item in job['findings']):
        current, events = dict.fromkeys(FIELDS), []  # a verified job.json that was never annotated
    else:
        current, events = None, []  # unverified: nothing is shown
    # Project-level errors (a damaged journal, a foreign ledger) fail `check` for this ID too.
    return {'schema': 1, 'project': result['project'], 'id': job['id'], 'integrity': job['status'],
            'project_integrity': result['status'], 'project_findings': result['findings'],
            'revision': job.get('annotation_revision', 0 if current is not None else None),
            'current': current,
            'history': [{'sequence': event['sequence'], 'timestamp': event['timestamp'],
                         'author_node': event['author_node'],
                         'changes': {key: event[key] for key in FIELDS if event[key] is not None}}
                        for event in events],
            'findings': job['findings']}


def annotation_text(view):
    from .cli import name_text
    lines = [f'{view["id"]} · integrity {view["integrity"]} · project {view["project_integrity"]} '
             f'· annotation revision {view["revision"]}']
    if view['current'] is None:
        lines.append('  Annotations are not shown: they could not be verified against their receipts.')
    else:
        lines += [f'  {key:<8} {name_text(view["current"][key])[:100] if view["current"][key] else "—"}'
                  for key in FIELDS]
        lines.append('History (receipt-matched):' if view['history'] else 'No annotation events.')
        for event in view['history']:
            changes = ', '.join(f'{key}={name_text(value)[:40]}' if value else f'{key} cleared'
                                for key, value in event['changes'].items())
            lines.append(f'  {event["sequence"]}  {event["timestamp"]}  author {event["author_node"]}  {changes}')
    lines += [f'  {item["level"]} {item["code"]}: {item["message"]}'
              for item in (*view['project_findings'], *view['findings']) if item['level'] == 'error']
    return '\n'.join(lines)

