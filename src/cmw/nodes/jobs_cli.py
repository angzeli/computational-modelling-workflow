"""Explicit node-selected Jobs commands; ordinary local routing stays unchanged."""
from __future__ import annotations

import json
import time

from .connections import connect, observed_status_usage
from .protocol import NodeError

# How often one command asks a scheduler-backed node to read on in a large output.
MORE_READS = 9


def _status(backend):
    """One node's status envelope, with every reported usage aged for display."""
    started = time.monotonic()
    envelope = backend.call('status')
    received = time.monotonic()
    state = observed_status_usage(envelope, received, received, transport_age=received-started)
    return {**envelope, 'result': {**envelope['result'], 'state': state}}


def _status_text(backend, state):
    from cmw.jobs.cli import status_text
    from .scheduler_report import managed_text, space_text
    return (f"NODE {backend.alias} / {backend.queue} ({backend.node_id})\n"
            + (f"STORAGE {space_text(state['free_space'])}\n" if 'free_space' in state else '')
            + (managed_text(state['jobs'], state['scheduler_report']) if 'scheduler_report' in state
               else status_text(state)))


def status_all(args):
    """`jobs status --all-nodes`: every enrolled node's default queue; an unanswered node is reported."""
    from .cli import refusal
    from .connections import connect_all, read_connections
    if args.node or args.queue:
        raise NodeError('INVALID_SELECTION', '--all-nodes selects enrolled default queues and cannot also select --node or --queue')
    entries = read_connections(args.nodes_config)
    if not entries:
        raise NodeError('UNKNOWN_NODE', 'No nodes are explicitly enrolled; ordinary jobs status remains local')
    nodes, blocks = [], []
    with connect_all(entries) as backends:
        for alias, backend in backends.items():
            origin = {'alias': alias, 'node_id': backend.node_id, 'queue': backend.queue, 'queue_id': backend.queue_id}
            try:
                envelope = _status(backend)
            except (NodeError, OSError, ValueError) as exc:
                error = refusal(exc)
                nodes.append({**origin, 'envelope': None, 'error': error})
                blocks.append(f"NODE {alias} / {backend.queue} ({backend.node_id})\nUNAVAILABLE {error['code']}: {error['message']}"
                              + (f"\nRun: {error['command']}" if 'command' in error else ''))
                continue
            nodes.append({**origin, 'envelope': envelope, 'error': None})
            blocks.append(_status_text(backend, envelope['result']['state']))
    partial = any(node['error'] is not None for node in nodes)
    if args.json:
        print(json.dumps({'schema': 1, 'partial': partial, 'nodes': nodes}, indent=2, ensure_ascii=True, allow_nan=False))
    else:
        from cmw.jobs.cli import safe_text
        print(safe_text('\n\n'.join(blocks)))
    return 2 if partial else 0


def watch(args):
    from .connections import ConnectedBackend, read_connections
    try:
        from .portal import NodesApp
    except ModuleNotFoundError as exc:
        raise NodeError('CONSOLE_UNAVAILABLE', 'Console dependency missing; install the CMW jobs extra') from exc
    entries = read_connections(args.nodes_config)
    if args.all_nodes:
        if args.node or args.queue:
            raise NodeError('INVALID_SELECTION', '--all-nodes cannot also select --node or --queue')
        if not entries:
            raise NodeError('UNKNOWN_NODE', 'No nodes are explicitly enrolled; ordinary jobs watch remains local')
        selected = entries
    else:
        if not args.node or args.node not in entries:
            raise NodeError('UNKNOWN_NODE', 'Select an explicitly enrolled node')
        selected = {args.node: entries[args.node]}
    backends = {}
    try:
        for alias, entry in selected.items():
            backends[alias] = ConnectedBackend(alias, entry, args.queue if not args.all_nodes else None)
        NodesApp(backends, request_root=args.nodes_config).run()
    finally:
        for backend in backends.values():
            backend.close()
    return 0


def handle(args):
    backend = None
    try:
        # Native submission reads the owner's own local queue identity; it is never sent to the endpoint.
        owner_state = args.jobs_operation == 'submit' and getattr(args, 'manifest_project', None) is not None
        if args.state is not None and not owner_state:
            raise NodeError('INVALID_SELECTION', '--state is local only; select an enrolled remote --queue')
        if args.jobs_operation == 'query' and args.all_nodes:
            from cmw.jobs.catalogue_cli import federation
            return federation(args)
        if args.jobs_operation == 'watch':
            return watch(args)
        if args.jobs_operation == 'status' and getattr(args, 'all_nodes', False):
            return status_all(args)
        if not args.node:
            raise NodeError('INVALID_SELECTION', '--queue and --all-nodes require explicit node selection')
        backend = connect(args.node, root=args.nodes_config, queue=args.queue)
        operation = args.jobs_operation
        if operation in {'query', 'catalogue'}:
            from cmw.jobs.catalogue_cli import remote
            return remote(backend, args)
        if operation in {'plan-next', 'materialize-next', 'register-next'}:
            from cmw.jobs.successor_cli import remote
            return remote(backend, args)
        if operation == 'wait':
            from cmw.jobs.wait import remote
            return remote(backend, args)
        if operation == 'study':
            from cmw.jobs.study_cli import remote
            return remote(backend, args)
        if operation == 'review':
            from cmw.jobs.review_cli import remote
            return remote(backend,args)
        if operation == 'check':
            from .client import check
            from .cli import _read_spec
            envelope = check(backend, _read_spec(args.spec))
        elif operation == 'submit':
            from .client import submit
            from .cli import _read_spec
            local_store = None
            if args.manifest_project is not None:
                from cmw.jobs.store import Store
                local_store = Store(args.state)
            envelope = submit(backend, _read_spec(args.spec), root=args.nodes_config, preview=args.preview,
                              manifest_project=args.manifest_project, local_store=local_store,
                              continue_from=args.continue_from, confirmed=args.yes)
        elif operation == 'request':
            envelope = backend.call('request', {'request_id': args.request_id})
        elif operation == 'status':
            envelope = _status(backend)
        elif operation == 'fetch':
            from .client import fetch
            from .cli import _read_spec
            target = backend.call('lookup', {'id': args.job_id})['result']['target']
            envelope = fetch(backend, target, _read_spec(args.spec), args.destination,
                             root=args.nodes_config, request_id=args.request_id)
        elif operation in {'hold', 'release', 'move', 'cancel', 'suspend', 'continue', 'start', 'stop', 'pause', 'resume'}:
            from .client import apply_control
            queue_actions = {'start': 'controller.start', 'stop': 'controller.stop',
                             'pause': 'dispatch.pause', 'resume': 'dispatch.resume'}
            target = None
            if operation not in queue_actions:
                selected = backend.call('lookup', {'id': args.job_id})['result']
                target = selected['target']
                if getattr(args, 'expected_attempt_id', None) not in (None, target['attempt_id']):
                    raise NodeError('ATTEMPT_CHANGED', 'Expected attempt differs from the selected immutable target')
                expected_suspension = getattr(args, 'expected_revision', None)
                if expected_suspension is not None and expected_suspension != (selected['job'].get('suspension') or {}).get('revision'):
                    raise NodeError('REVISION_CONFLICT', 'Suspension revision differs from the explicitly expected value')
            params = {'action': queue_actions.get(operation, operation)}
            if operation == 'move':
                params['position'] = args.position
            envelope = backend.call('control.preview', params, target)
            if not args.preview:
                envelope = apply_control(backend, envelope['result'], root=args.nodes_config,
                    confirm=getattr(args, 'yes', False), reason=getattr(args, 'reason', ''), request_id=args.request_id)
        elif operation in {'show', 'observe', 'logs', 'files', 'progress'}:
            found = backend.call('lookup', {'id': args.job_id})
            target = found['result']['target']
            params = {}
            wire_operation = operation
            if operation == 'files':
                if args.open:
                    raise NodeError('REMOTE_LOCATION', 'Remote paths cannot be opened as local folders; use an explicitly verified share or Fetch')
                wire_operation = 'locations'
            if operation == 'logs':
                params = {'stream': args.stream, 'bytes': args.bytes}
            if operation == 'progress':
                if args.source or args.engine:
                    raise NodeError('SOURCE_SELECTION', 'Remote Sources must be validated by the owning endpoint through its source-selection operation')
                if args.history:
                    wire_operation = 'history'
                    params = {'cursor': args.cursor, 'limit': args.limit, 'parent_id': args.parent,
                              'stage': args.stage, 'segment': args.segment}
                    params = {key: value for key, value in params.items() if value is not None}
            envelope = backend.call(wire_operation, params, target)
            for _ in range(MORE_READS):  # The same session goes on where its time limit stopped it.
                if wire_operation not in {'progress', 'history'} or not envelope['result'].get('more'):
                    break
                envelope = backend.call(wire_operation, params, target)
        else:
            raise NodeError('UNSUPPORTED_OPERATION', f'Node-selected operation is not yet available: {operation}')
        if args.json:
            print(json.dumps(envelope, indent=2, ensure_ascii=True, allow_nan=False))
        elif operation == 'status':
            print(_status_text(backend, envelope['result']['state']))
        elif operation == 'progress':
            from cmw.progress.formatting import progress_text, history_text
            from .codec import decode_typed
            if args.history:
                print(history_text(decode_typed(envelope['result']['page'])))
            else:
                print(progress_text(decode_typed(envelope['result']['snapshot']), now=envelope['observed_at']))
        elif operation == 'logs':
            print(envelope['result']['text'])
        else:
            print(json.dumps(envelope, indent=2, ensure_ascii=True, allow_nan=False))
        if operation == 'check' and envelope['result'].get('status') != 'READY':
            return 2
        return 0
    except (NodeError, OSError, ValueError) as exc:
        code = getattr(exc, 'code', 'NODE_REFUSED')
        if code == 'OWNERSHIP_UNVERIFIABLE':
            from cmw.jobs.cli import safe_text
            payload = {'status': 'UNVERIFIABLE', 'code': code, 'reason': str(exc), 'exit_code': 75}
            print(json.dumps(payload, ensure_ascii=True) if args.json else safe_text(f'UNVERIFIABLE: {exc}'))
            return 75
        if (args.jobs_operation in {'plan-next', 'materialize-next', 'register-next'}
                and code in {'QUEUE_UNAVAILABLE', 'SUCCESSOR_UNVERIFIABLE', 'SUCCESSOR_PENDING_VERIFICATION'}):
            from cmw.jobs.successor_cli import print_retry
            return print_retry('SUCCESSOR_UNVERIFIABLE' if code == 'QUEUE_UNAVAILABLE' else code, str(exc), args)
        from .cli import refusal
        print(json.dumps(refusal(exc)))
        return 2
    finally:
        if backend is not None:
            backend.close()
