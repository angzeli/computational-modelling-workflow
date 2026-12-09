"""Reviewed batch registration of ORCA workflow jobs: plan with a digest, then register on Hold.

A batch file names one workflow profile and configuration for up to 64
structures. Each structure becomes one ordinary reviewed molecular submission;
this module only derives those submissions and calls ``molecular.check`` and
``molecular.submit``. Derivations (all covered by the digest):

* request ID: ``uuid5(batch_id, structure name)``, so a retry replays;
* working directory: ``batch_root/<structure name>``, new or empty;
* job name: ``<batch name>/<structure name>``.

Planning writes nothing. Registration recomputes the plan, refuses unless its
digest is the approved one and every row is ready, and registers each job on
Hold. Nothing is released or started.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
from uuid import UUID, uuid5

from cmw.core.provenance import stable_hash
from . import molecular
from .store import JobsError

MAX_STRUCTURES = 64
PROFILES = ('opt', 'opt+sp', 'opt+freq', 'opt+freq+sp')
_FIELDS = {'schema', 'batch_id', 'engine', 'name', 'intent', 'resources', 'runtime', 'batch_root',
           'scientific', 'structures', 'note'}
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_LIMIT = 256 * 1024


def _absolute(value, label):
    if not isinstance(value, str) or '\0' in value or not Path(value).is_absolute() or str(Path(value)) != value:
        raise JobsError(f'{label} must be an absolute canonical path')
    return value


def normalize(batch):
    """The batch file as reviewed; every field is explicit and nothing is defaulted."""
    if not isinstance(batch, dict) or set(batch) - _FIELDS or not _FIELDS - {'note'} <= set(batch):
        raise JobsError('Batch file has missing or unexpected fields')
    if type(batch['schema']) is not int or batch['schema'] != 1 or batch['intent'] != 'held':
        raise JobsError('Batch file requires schema 1 and explicit held intent')
    if batch['engine'] != 'ORCA':
        raise JobsError('Batch registration supports ORCA workflow profiles only')
    try:
        UUID(batch['batch_id'])
    except (ValueError, TypeError, AttributeError) as exc:
        raise JobsError('batch_id must be a UUID') from exc
    root = Path(_absolute(batch['batch_root'], 'batch_root'))
    if root.resolve(strict=False) != root or not root.is_dir():
        raise JobsError('batch_root must be an existing directory reached without symlinks')
    scientific = batch['scientific']
    if not isinstance(scientific, dict) or set(scientific) != {'workflow', 'profile', 'config'}:
        raise JobsError('scientific must hold exactly workflow, profile and config')
    if scientific['workflow'] is not True or scientific['profile'] not in PROFILES:
        raise JobsError(f'Batches take workflow profiles only: {", ".join(PROFILES)}')
    _absolute(scientific['config'], 'scientific.config')
    structures = batch['structures']
    if not isinstance(structures, list) or not 1 <= len(structures) <= MAX_STRUCTURES:
        raise JobsError(f'A batch names 1 to {MAX_STRUCTURES} structures')
    names = set()
    for item in structures:
        if not isinstance(item, dict) or set(item) != {'name', 'path', 'sha256'}:
            raise JobsError('Each structure is exactly {name, path, sha256}')
        if not isinstance(item['name'], str) or not _NAME.fullmatch(item['name']) or item['name'] in names:
            raise JobsError('Structure names must be unique, 1-64 of A-Z a-z 0-9 . _ -, starting alphanumeric')
        names.add(item['name'])
        _absolute(item['path'], f'structure {item["name"]} path')
        if not isinstance(item['sha256'], str) or not _SHA256.fullmatch(item['sha256']):
            raise JobsError(f'structure {item["name"]} sha256 must be 64 lowercase hex digits')
    return batch


def _specs(batch):
    """One reviewed molecular submission per structure, in file order."""
    namespace = UUID(batch['batch_id'])
    extra = {'note': batch['note']} if 'note' in batch else {}
    return [{'schema': 1, 'request_id': str(uuid5(namespace, item['name'])), 'engine': 'ORCA',
             'name': f'{batch["name"]}/{item["name"]}', 'intent': 'held', 'resources': batch['resources'],
             'workdir': str(Path(batch['batch_root']) / item['name']), 'runtime': batch['runtime'],
             'scientific': {**batch['scientific'], 'structure': item['path']}, **extra}
            for item in batch['structures']]


def _row(store, item, spec):
    from .runner_assets import file_identity
    row = {'name': item['name'], 'request_id': spec['request_id'], 'job_name': spec['name'],
           'workdir': spec['workdir'], 'findings': []}
    previous = molecular.lookup_request(store, spec['request_id'])
    if previous is not None:
        if previous['molecular_submission']['digest'] != molecular.digest(spec):
            return {**row, 'status': 'CONFLICT',
                    'findings': [{'message': 'Request ID already belongs to a different submission'}]}
        return {**row, 'status': 'REGISTERED', 'job_id': previous['display_id']}
    try:
        identity = file_identity(item['path'])
    except (OSError, ValueError) as exc:
        return {**row, 'status': 'ERROR', 'findings': [{'message': f'Structure unreadable: {exc}'}]}
    if identity['sha256'] != item['sha256']:
        return {**row, 'status': 'ERROR', 'findings': [{'message': 'Structure SHA-256 differs from the batch file'}]}
    workdir = Path(spec['workdir'])
    # As molecular.prepare: an empty directory (left by a failed preparation) is reused, anything else is kept.
    if workdir.is_symlink() or (workdir.exists() and (not workdir.is_dir() or any(workdir.iterdir()))):
        return {**row, 'status': 'EXISTS', 'findings': [{'message': 'Working directory exists and is not empty'}]}
    checked = molecular.check(spec)
    return {**row, 'status': checked['status'], 'findings': checked.get('findings', [])}


def _plan(store, path):
    from .locations import read_location_metadata
    batch = normalize(read_location_metadata(path, max_bytes=_LIMIT))
    specs = _specs(batch)
    for spec in specs:
        molecular.normalize(spec)  # every derived submission must itself be valid
    digest = stable_hash({'schema': 1, 'batch': batch, 'jobs': specs})
    rows = [_row(store, item, spec) for item, spec in zip(batch['structures'], specs)]
    ready = all(row['status'] in {'READY', 'REGISTERED'} for row in rows)
    result = {'schema': 1, 'status': 'READY' if ready else 'BLOCKED', 'batch_id': batch['batch_id'],
              'name': batch['name'], 'profile': batch['scientific']['profile'], 'digest': digest,
              'counts': {status: sum(row['status'] == status for row in rows)
                         for status in sorted({row['status'] for row in rows})},
              'rows': rows, 'intent': 'Hold',
              'execution': 'Registration holds every job; release and dispatch are separate'}
    return result, specs


def plan(store, path):
    """Validate the batch and every derived submission; writes nothing."""
    return _plan(store, path)[0]


def register(store, path, approved_digest):
    """Register every planned job on Hold, only for the approved digest and a fully ready plan."""
    planned, specs = _plan(store, path)
    if approved_digest != planned['digest']:
        return {**planned, 'status': 'DIGEST_MISMATCH', 'approved_digest': approved_digest}
    if planned['status'] != 'READY':
        return planned
    rows = []
    for row, spec in zip(planned['rows'], specs):
        try:
            result = molecular.submit(store, spec)
        except (OSError, ValueError, KeyError, TypeError, JobsError) as exc:
            rows.append({**row, 'status': 'FAILED', 'findings': [{'message': str(exc)}]})
            continue
        if result.get('status') != 'REGISTERED':
            rows.append({**row, 'status': 'FAILED', 'findings': result.get('findings', [])})
        else:
            rows.append({**row, 'status': 'REPLAYED' if result['replayed'] else 'REGISTERED',
                         'job_id': result['job']['display_id'], 'findings': []})
    complete = all(row['status'] in {'REGISTERED', 'REPLAYED'} for row in rows)
    return {**planned, 'status': 'REGISTERED' if complete else 'PARTIAL', 'rows': rows,
            'counts': {status: sum(row['status'] == status for row in rows)
                       for status in sorted({row['status'] for row in rows})}}


def text(result, action):
    from .cli import name_text, safe_text
    lines = [f'Batch {name_text(result["name"])} ({result["batch_id"]}), profile {result["profile"]}: '
             f'{result["status"]} · ' + ', '.join(f'{count} {status}' for status, count in result['counts'].items()),
             f'Digest: {result["digest"]}']
    for row in result['rows']:
        lines.append(f'  {row["name"]:<20} {row["status"]:<11} {row.get("job_id") or row["request_id"]}  {row["workdir"]}')
        lines += [f'      {item["message"]}' for item in row['findings'] if item.get('status') != 'READY']
    if result['status'] == 'DIGEST_MISMATCH':
        lines.append('Refused: the batch or a derived submission differs from the approved digest. Plan again and review.')
    elif action == 'plan' and result['status'] == 'READY':
        lines.append('Register on Hold with: cmw jobs batch register --spec FILE --approve-digest ' + result['digest'])
    elif result['status'] == 'PARTIAL':
        lines.append('Some jobs were not registered; fix them and rerun the same register command to resume.')
    return safe_text('\n'.join(lines))


def cli(store, args):
    try:
        if args.batch_operation == 'plan':
            result = plan(store, args.spec)
        else:
            result = register(store, args.spec, args.approve_digest)
    except (OSError, ValueError, TypeError, KeyError, JobsError) as exc:
        payload = {'status': 'ERROR', 'message': str(exc)}
        print(json.dumps(payload, ensure_ascii=True))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False) if args.json
          else text(result, args.batch_operation))
    return 0 if result['status'] in {'READY', 'REGISTERED'} else 2
