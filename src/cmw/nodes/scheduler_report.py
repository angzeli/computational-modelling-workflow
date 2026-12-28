"""The scheduler-neutral report of a scheduler-backed node's jobs (#81 S07).

An adapter behind `scheduler.SchedulerBackend` fills it; the frontend, the CLI
and the portal lane only read it, whatever scheduler produced it. Rows are
scheduler-reported and read-only: they carry no CMW target and authorize nothing.

A node that can submit also reports CMW's own jobs as managed rows. Such a row
may carry `scheduler`: what the scheduler reported about that submission, with
a report row's field names. The report lists those jobs again, so the CLI and
the lane show each one once, as its CMW row (S15).
"""
from __future__ import annotations

from collections import Counter

from .protocol import NodeError

PHASES = ('queued', 'running', 'finished', 'other')
QUALIFICATION = 'Scheduler-reported, read-only; not CMW-managed and never adopted'
TEXT_FIELDS = ('name', 'state', 'queue', 'server', 'elapsed', 'comment')
# CMW states as a scheduler-backed node shows them; a released job shows as Queue.
SHOWN = ('Hold', 'Queue', 'Run', 'Cancelling', 'Unknown', 'Done', 'Fail', 'Cancelled')
ACTIVE = SHOWN[:5]


def _text(value, limit, *, optional=True):
    if value is None:
        return optional
    return isinstance(value, str) and len(value) <= limit and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _job_id(value):
    """A scheduler job ID: an opaque token, never parsed."""
    return _text(value, 255, optional=False) and bool(value) and not any(c.isspace() for c in value)


def validate_report(report):
    """Refuse a malformed report before it can replace a lane's rows."""
    if (not isinstance(report, dict) or type(report.get('schema')) is not int or report['schema'] != 1
            or not _text(report.get('kind'), 32, optional=False) or not isinstance(report.get('jobs'), list)
            or len(report['jobs']) > 1000 or not isinstance(report.get('counts'), dict)
            or set(report['counts']) != set(PHASES)
            or any(type(count) is not int or count < 0 for count in report['counts'].values())):
        raise NodeError('INVALID_RESPONSE', 'Invalid scheduler report')
    for job in report['jobs']:
        if (not isinstance(job, dict) or not _job_id(job.get('id')) or job.get('phase') not in PHASES
                or not all(_text(job.get(key), 512) for key in TEXT_FIELDS)
                or not all(isinstance(job.get(key, {}), dict) for key in ('requested', 'used'))):
            raise NodeError('INVALID_RESPONSE', 'Invalid scheduler-reported job row')
    return report


def validate_managed(facts):
    """Refuse malformed scheduler facts on a CMW row; return its scheduler job ID, if bound.

    `id` stays null until the scheduler's job ID is confirmed. `used` is the
    scheduler-reported resource use, kept as the scheduler gave it.
    """
    if (not isinstance(facts, dict) or (facts.get('id') is not None and not _job_id(facts['id']))
            or not all(_text(facts.get(key), 512) for key in ('state', 'comment'))
            or (facts.get('exit_status') is not None and type(facts['exit_status']) is not int)
            or not isinstance(facts.get('used', {}), dict)):
        raise NodeError('INVALID_RESPONSE', 'Invalid scheduler facts on a managed job row')
    return facts.get('id')


def validate_space(space):
    """Refuse malformed free-space evidence of the node's enrolled storage."""
    fields = {'storage', 'free_bytes', 'total_bytes', 'quota_reported', 'low'}
    if (not isinstance(space, dict) or not _text(space.get('storage'), 128, optional=False)
            or not (set(space) == {'storage', 'error'} and _text(space['error'], 512, optional=False)
                    or set(space) == fields and all(type(space[key]) is int and space[key] >= 0
                                                    for key in ('free_bytes', 'total_bytes'))
                    and all(type(space[key]) is bool for key in ('quota_reported', 'low')))):
        raise NodeError('INVALID_RESPONSE', 'Invalid free-space report')
    return space


def space_text(space):
    """Free space of the enrolled storage in one line, starting with the warning when it is low."""
    if 'error' in space:
        return f"{space['storage']}: free space unknown ({space['error']})"
    size = lambda count: f'{count / 2**40:.1f} TiB' if count >= 10 * 2**40 else f'{count / 2**30:.1f} GiB'
    text = (f"{space['storage']}: {size(space['free_bytes'])} free "
            + (f"of {size(space['total_bytes'])}" if space['quota_reported'] else 'on the whole filesystem, quota unknown'))
    return f'LOW SPACE {text}; VASP may not be able to write a complete WAVECAR' if space['low'] else text


def _value(value):
    return '—' if value is None else str(value)


def job_status(job):
    """A row's phase with the scheduler's own state code, e.g. `running R`."""
    return job['phase'] + (f" {job['state']}" if job.get('state') else '')


def managed_status(job):
    """How a CMW row on a scheduler-backed node shows its state (#81 §3).

    A released job is stored as `Starting`, because the scheduler, not a CMW
    worker, launches it. It shows as `Queue`, or `Queue?` until the scheduler's
    job ID is confirmed. Every other state shows as stored.
    """
    status = job.get('status', 'Unknown')
    if status != 'Starting':
        return status
    return 'Queue' if (job.get('scheduler') or {}).get('id') else 'Queue?'


def managed_ids(jobs):
    """The scheduler job IDs of CMW's own rows; the report lists those jobs too."""
    return {(job.get('scheduler') or {}).get('id') for job in jobs} - {None}


def managed_counts_text(counts, *, active_only=False):
    """CMW's own jobs by shown state, e.g. `CMW Hold 1 · Queue 2`."""
    shown = dict.fromkeys(SHOWN, 0)
    for status, count in counts.items():
        key = 'Queue' if status == 'Starting' else status
        shown[key] = shown.get(key, 0) + count
    names = [name for name, count in shown.items() if count and (name in ACTIVE or not active_only)]
    return 'CMW ' + (' · '.join(f'{name} {shown[name]}' for name in names)
                     or ('none active' if active_only else 'none'))


def managed_facts(job):
    """A CMW row's scheduler facts and scheduler-reported use, one line each."""
    facts = job.get('scheduler')
    if not facts:
        return 'Scheduler: not submitted', 'Scheduler-reported use: —'
    used = ' '.join(f'{key}={value}' for key, value in (facts.get('used') or {}).items()) or '—'
    return (f"Scheduler: {facts.get('id') or 'job ID unconfirmed'} · state {_value(facts.get('state'))} · "
            f"exit {_value(facts.get('exit_status'))}",
            f'Scheduler-reported use: {used}' + (f" · {facts['comment']}" if facts.get('comment') else ''))


def counts_text(report):
    counts = report['counts']
    return f"{report['kind'].upper()} " + ' · '.join(f'{phase} {counts[phase]}' for phase in PHASES[:3]) + (
        f" · other {counts['other']}" if counts['other'] else '')


def coverage_text(report):
    """What the listed rows do and do not cover."""
    shown, total = len(report['jobs']), report.get('total', len(report['jobs']))
    notes = [f'{shown} of {total} shown']
    if report.get('truncated'):
        notes.append('older jobs beyond the listing bound are not shown')
    if report.get('missing'):
        notes.append(f"{report['missing']} left the scheduler's history between calls")
    return ' · '.join(notes)


def job_facts(job):
    substate = f"/{job['substate']}" if job.get('substate') is not None else ''
    return (f"{job['phase']} ({_value(job.get('state'))}{substate}) · queue {_value(job.get('queue'))} · "
            f"server {_value(job.get('server'))} · exit {_value(job.get('exit_status'))} · "
            f"runs {_value(job.get('run_count'))}")


def job_resources(job):
    def pairs(values):
        return ' '.join(f'{key}={value}' for key, value in values.items()) or '—'
    text = f"requested {pairs(job.get('requested') or {})} · used {pairs(job.get('used') or {})}"
    return text + (f" · {job['comment']}" if job.get('comment') else '')


def report_text(report, *, exclude=frozenset()):
    """Plain text for a scheduler report; `exclude` names CMW's own jobs, printed above it."""
    from cmw.jobs.cli import name_text
    version = f" {report['version']}" if report.get('version') else ''
    jobs = [job for job in report['jobs'] if job['id'] not in exclude]
    above = len(report['jobs']) - len(jobs)
    # The scheduler's counts include CMW's own jobs, so they are labelled as all jobs.
    lines = [f"SCHEDULER JOBS — {report['kind'].upper()}{version} · {report.get('qualification') or QUALIFICATION}",
             ('all ' if above else '') + counts_text(report) + ' · ' + coverage_text(report)
             + (f' · {above} listed above as CMW jobs' if above else ''),
             f"{'JOB ID':<24}  {'STATUS':<10}  {'NAME':<24}  {'QUEUE':<12}  {'ELAPSED':>10}  EXIT"]
    for job in jobs:
        lines.append(f"{name_text(job['id'])[:24]:<24}  {job_status(job)[:10]:<10}  "
                     f"{name_text(_value(job.get('name')))[:24]:<24}  {name_text(_value(job.get('queue')))[:12]:<12}  "
                     f"{name_text(_value(job.get('elapsed')))[:10]:>10}  {_value(job.get('exit_status'))}")
    if not jobs:
        lines.append('No other scheduler jobs reported for this user.' if above
                     else 'No scheduler jobs reported for this user.')
    if report.get('next_offset') is not None:
        lines.append(f"Rows from offset {report['next_offset']} did not fit this bounded status page.")
    return '\n'.join(lines)


def managed_text(jobs, report):
    """`cmw jobs --node ALIAS status` on a scheduler-backed node: CMW's own jobs, then the rest."""
    if not jobs:
        return report_text(report)
    from cmw.jobs.cli import name_text
    kind = report['kind'].upper()
    counts = Counter(job['status'] for job in jobs)
    lines = [f'CMW JOBS — submitted by CMW, run by {kind} · {managed_counts_text(counts)}',
             f"{'JOB ID':<10}  {'STATUS':<10}  {kind + ' JOB ID':<24}  {'STATE':<5}  {'EXIT':>4}  NAME"]
    for job in jobs:
        facts = job.get('scheduler') or {}
        lines.append(f"{name_text(str(job.get('display_id') or job['id']))[:10]:<10}  {managed_status(job):<10}  "
                     f"{name_text(_value(facts.get('id')))[:24]:<24}  {name_text(_value(facts.get('state')))[:5]:<5}  "
                     f"{_value(facts.get('exit_status')):>4}  {name_text(job['name'])}")
    return '\n'.join(lines) + '\n\n' + report_text(report, exclude=managed_ids(jobs))
