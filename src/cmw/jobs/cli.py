"""Argparse integration, with lazy optional console imports."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import time
import unicodedata

from .store import JobsError, Store


def safe_text(value):
    text = str(value)
    # Strip entire CSI/OSC sequences, then remaining control/format characters.
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cf", "Cs"})


def name_text(value):
    """Literal single-line presentation; the persisted name remains unchanged."""
    return " ".join(safe_text(value).replace("\t", " ").splitlines())


def elapsed(value):
    if value is None:
        return "—"
    seconds = int(value)
    hours, rem = divmod(seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def metric(value, quality, pattern, *, stale=False):
    if value is None:
        return "…" if quality == "warming-up" else "—"
    marker = "~" if stale else "*" if quality == "partial" else "?" if quality == "unavailable" else ""
    return pattern.format(value) + marker


def usage_cells(usage):
    usage = usage or {}
    cores = usage.get("cpu_cores")
    cpu = metric(None if cores is None else cores * 100, usage.get("cpu_quality"), "{:.0f}%", stale=usage.get("stale", False))
    rss = usage.get("rss_bytes")
    memory = metric(None if rss is None else rss / 2**30, usage.get("memory_quality"), "{:.1f} GiB RSSΣ", stale=usage.get("stale", False))
    return cpu, memory


def usage_summary(usage, *, width=None):
    """Fit resource coverage into the existing selected-job line."""
    value = usage or {}
    cpu, memory = usage_cells(value)
    parts = []
    if value.get('total_members') is not None:
        count = value.get('memory_members', 0)
        total = value['total_members']
        scope = 'session ' if value.get('scope') == 'verified payload session' else ''
        parts.append(scope + (f'{count}p' if count == total else f'{count}/{total}p'))
    expected, observed = value.get('expected_vasp_ranks'), value.get('observed_vasp_ranks')
    if expected is not None:
        parts.append(f"VASP {observed if observed is not None else '—'}/{expected}")
    if value.get('coverage_quality') == 'partial':
        parts.append('partial')
    age = value.get('age_seconds')
    parts.append(('stale ' if value.get('stale') else '') + (f'{age:.0f}s' if age is not None else 'age —'))
    suffix = ' · ' + ' · '.join(parts) if usage else ''
    text = f'CPU NOW: {cpu}   RAM NOW: {memory}' + suffix
    if width is not None and len(text) > width:
        text = f'CPU {cpu} · {memory}' + suffix
    if width is not None and len(text) > width:
        text = text[:max(0, width-1)] + '…'
    return text


def usage_detail(usage):
    if not usage:
        return "CPU NOW: —   RAM NOW: — (no current workload sample)"
    cpu, memory = usage_cells(usage)
    age = usage.get("age_seconds")
    observed = usage.get('observed_at')
    stamp = '—' if observed is None else datetime.fromtimestamp(observed, timezone.utc).isoformat()
    footprint = usage.get('footprint_bytes')
    footprint_text = metric(None if footprint is None else footprint / 2**30,
                            usage.get('footprint_quality'), '{:.1f} GiB', stale=usage.get('stale', False))
    lines = [f"CPU NOW: {cpu} (100% = one logical CPU)   RAM NOW: {memory}",
             f"Resource scope: {usage.get('scope', 'verified observed members')} · "
             f"Coverage: {usage.get('coverage_quality', 'not recorded')}",
             f"Measurement age: {'—' if age is None else f'{age:.1f}s'}{' STALE' if usage.get('stale') else ''}",
             f"Sample time: {stamp}",
             f"CPU quality: {usage.get('cpu_quality', 'unavailable')} ({usage.get('cpu_members', 0)}/{usage.get('total_members', 0)} members); "
             f"RAM quality: {usage.get('memory_quality', 'unavailable')} ({usage.get('memory_members', 0)}/{usage.get('total_members', 0)} members)",
             f"RSS source: {usage.get('memory_source', 'psutil.Process.memory_info().rss')}",
             f"Job footprint Σ: {footprint_text} · {usage.get('footprint_quality', 'unavailable')} "
             f"({usage.get('footprint_members', 0)}/{usage.get('total_members', 0)} members)",
             f"Footprint source: {usage.get('footprint_source') or 'unavailable'}"]
    expected, observed = usage.get('expected_vasp_ranks'), usage.get('observed_vasp_ranks')
    if expected is not None:
        lines.append(f"VASP ranks observed/declared: {observed if observed is not None else '—'}/{expected}")
    lines.extend(["RSS sums may count shared pages more than once; aggregates are not unique physical RAM or machine Memory Used.",
                  "Observed usage is not requested resources or scientific acceptance.",
                  usage.get('coverage_reason') or '', usage.get('reason') or ''])
    return '\n'.join(line for line in lines if line)


def machine_text(usage):
    usage = usage or {}
    cpu = metric(usage.get("cpu_percent"), usage.get("cpu_quality"), "{:.0f}%", stale=usage.get("stale", False))
    used, total = usage.get("ram_used_bytes"), usage.get("ram_total_bytes")
    memory = "—" if used is None or total is None else f"{used / 2**30:.1f} / {total / 2**30:.1f} GiB"
    if usage.get("stale"):
        memory += "~"
    from .thermal import age_thermal
    thermal = age_thermal(usage.get('thermal'), now=0.)
    temperature = thermal.get('temperature_celsius')
    temp = '—' if temperature is None or thermal['quality'] == 'unavailable' else f'{temperature:.0f}°C'
    if thermal['quality'] == 'stale' and temp != '—':
        temp += '~'
    return f"Machine: CPU {cpu}; avg {temp} RAM {memory}"


def machine_detail(usage):
    """Explain native counters in the existing details view, without summing categories."""
    value = usage or {}
    def gib(counter):
        return 'unavailable' if counter is None else f'{counter / 2**30:.2f} GiB'
    lines = [machine_text(value),
             'Machine RAM = total − available; availability follows psutil platform accounting.',
             f"Machine source: {value.get('memory_source', 'psutil.virtual_memory')}",
             f"System swap used: {gib(value.get('swap_used_bytes'))}; separate from physical RAM."]
    from .thermal import age_thermal
    thermal = age_thermal(value.get('thermal'), now=0.)
    age = thermal.get('sample_age')
    lines.extend([
        'RAM convention: psutil T−avail; available is platform-defined and includes reclaimable/cache accounting.',
        f"Machine CPU source: psutil.cpu_times(); quality: {value.get('cpu_quality', 'unavailable')}; "
        f"CPU/RAM sample: {value.get('observed_at', '—')}; age: {value.get('age_seconds', '—')}s.",
        f"CPU temperature: {thermal.get('temperature_celsius') if thermal['quality'] != 'unavailable' else '—'} "
        f"{thermal.get('units', 'Celsius')}; kind: {thermal.get('temperature_kind', 'average CPU sensors')}; "
        f"source: {thermal.get('source') or 'unavailable'}; quality: {thermal['quality']}.",
        f"Thermal sample: {thermal.get('sample_timestamp')}; age: {'—' if age is None else f'{age:.1f}s'}; "
        f"reason: {thermal.get('availability_reason') or 'available'}.",
        'CPU, RAM and thermal observations have independent sample clocks; they are not atomic.'
    ])
    def diagnostic(item, fallback='—', limit=256):
        return name_text(fallback if item is None else item)[:limit]
    lines.extend([
        f"Thermal provider: {diagnostic(thermal.get('provider_status'), 'not reported', 64)}; "
        f"version: {diagnostic(thermal.get('provider_version'), limit=32)}; "
        f"observation: {diagnostic(thermal.get('observation_status'), thermal['quality'], 32)}.",
        f"Thermal failures: {diagnostic(thermal.get('consecutive_failures'), limit=16)} consecutive; "
        f"category: {diagnostic(thermal.get('failure_category'), 'none', 64)}; "
        f"successful samples: {diagnostic(thermal.get('successful_samples'), limit=16)}."
    ])
    last_success = thermal.get('last_successful_observation')
    if isinstance(last_success, dict):
        lines.append(
            f"Thermal last success (historical, not current evidence): "
            f"{diagnostic(last_success.get('temperature_celsius'), limit=32)} Celsius; "
            f"sample: {diagnostic(last_success.get('sample_timestamp'), limit=32)}; "
            f"reported age: {diagnostic(last_success.get('sample_age'), limit=32)}s.")
    elif 'last_successful_observation' in thermal:
        lines.append('Thermal last success: none in this observer session.')
    retry = thermal.get('retry_after_seconds')
    if retry is not None:
        lines.append(f"Thermal retry delay (reported): {diagnostic(retry, limit=32)}s.")
    if thermal.get('retry_guidance'):
        lines.append('Thermal recovery: ' + diagnostic(thermal['retry_guidance']))
    categories = value.get('memory_categories_bytes') or {}
    if categories:
        lines.append('Native memory categories (overlapping; do not add): ' + '; '.join(
            f'{name}: {gib(counter)}' for name, counter in categories.items()))
    lines.append('This is not an Activity Monitor equivalence claim or a memory-pressure percentage.')
    return '\n'.join(lines)


def tail(path, limit=16384):
    if limit < 1 or limit > 1024 * 1024:
        raise JobsError("Tail bytes must be between 1 and 1048576")
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - limit))
            return safe_text(handle.read(limit).decode("utf-8", errors="replace"))
    except FileNotFoundError:
        return "No log yet."


def _unknown_worker_observation(owner):
    from .lifecycle import observe_process

    return observe_process(owner).to_dict()


def _unknown_lock_observation(store, attempt_id):
    from .lifecycle import observe_lock

    return observe_lock(store, attempt_id).to_dict()


def _unknown_ownership_observation(store, job, *, observation=None):
    """Compatibility projection of the shared read-only lifecycle evidence."""
    if observation is not None:
        return {'advisory': True, 'observed_at': observation['observed_at'],
                'worker': observation['evidence']['worker'],
                'worker_lock': observation['evidence']['worker_lock']}
    return {'advisory': True, 'observed_at': time.time(),
            'worker': _unknown_worker_observation(job.get('worker')),
            'worker_lock': _unknown_lock_observation(store, job.get('attempt_id'))}


def execution_text(observation):
    """Describe stored state and narrow operational evidence separately."""
    evidence = observation.get('evidence', {})
    age = observation.get('age_seconds')
    displayed_age = 'unavailable' if age is None else f'{age:.1f}s'
    lines = [f"Job: {observation.get('job_id')}",
             f"Persisted status: {observation['persisted_status']}",
             f"Execution observation: {observation['observed_execution']}",
             f"Quality: {observation['observation_quality']}",
             f"Observation age: {displayed_age}"
             + (' STALE' if observation.get('stale') else '')]
    for key, label in (('worker', 'Worker'), ('worker_lock', 'Worker lock'),
                       ('domain', 'Process domain'), ('receipt', 'Receipt'),
                       ('controller', 'Controller')):
        item = evidence.get(key, {})
        lines.append(f"{label}: {item.get('verdict', 'unavailable')} — {item.get('reason', '')}")
    suspension = evidence.get('suspension', {})
    if suspension and suspension.get('verdict') != 'not_applicable':
        flag = suspension.get('inhibited')
        inhibited = 'yes' if flag is True else 'no' if flag is False else 'unknown'
        lines.append(f"Stored suspension: {suspension.get('phase', 'unknown')} · "
                     f"desired {suspension.get('desired', 'unknown')} · inhibited {inhibited}")
        lines.append(f"Suspension evidence: {suspension.get('verdict', 'unavailable')} — "
                     f"{suspension.get('reason', '')}")
    lines.extend([f"Conclusion: {observation['summary']}",
                  'Reconciliation: ' + ('Review required.' if observation['reconciliation_required'] else 'No action indicated.')])
    lines.extend(f"Limit: {item}" for item in observation.get('limitations', []))
    return '\n'.join(lines)


def _managed_job(store, job_id):
    from .lifecycle import read_job

    if str(job_id).startswith('E'):
        raise JobsError('External observations are read-only and cannot be reconciled or adopted as managed jobs')
    return read_job(store, job_id)


def inspect_lifecycle(store, args):
    from .lifecycle import observe_execution

    job, _ = _managed_job(store, args.job_id)
    result = observe_execution(store, job).to_dict()
    print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False)
          if args.json else safe_text(execution_text(result)))
    return 0


def inspect_ownership(store, args):
    from .lifecycle import queue_read_unavailable
    from .ownership import observe_owner

    def binding():
        job, control = _managed_job(store, args.job_id)
        owner = control.get('owner') if args.role == 'controller' else job.get(args.role)
        return job['attempt_id'], owner

    try:
        attempt, owner = binding()
        result = observe_owner(owner).as_dict()
        if binding() != (attempt, owner):
            result.update(status='UNVERIFIABLE', deciding_check='binding')
            result['checks']['binding'] = {'result': 'UNVERIFIABLE', 'recorded': attempt,
                                           'observed': None, 'reason': 'Attempt or owner changed during inspection'}
    except (OSError, JobsError) as exc:
        if not queue_read_unavailable(exc):
            raise
        result = {'status': 'UNVERIFIABLE', 'deciding_check': 'queue', 'record_version': None,
                  'boot_session': None, 'checks': {'queue': {'recorded': None, 'observed': None,
                  'result': 'UNVERIFIABLE', 'reason': 'Could not read the original queue'}}}
    result.update(job=args.job_id, role=args.role)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=True))
    else:
        print(safe_text(f"{args.job_id} {args.role}: {result['status']} ({result['deciding_check']})"
                        f"  record version {result['record_version']}  boot session {result['boot_session']}"))
        for field, evidence in result['checks'].items():
            print(safe_text(f"  {field}: {evidence['result']}  recorded={evidence['recorded']!r}"
                            f"  observed={evidence['observed']!r}  {evidence['reason']}"))
    return {'VERIFIED': 0, 'GONE': 2, 'UNVERIFIABLE': 75}[result['status']]


def inspect_reconciliation(store, args):
    if args.apply:
        raise JobsError('P2 lifecycle recovery apply not implemented/qualified. Reconciliation --apply is unavailable; use --preview.')
    from .reconciliation import preview_reconciliation, preview_text

    job, control = _managed_job(store, args.job_id)
    result = preview_reconciliation(store, job, state={'schema': control['schema'], 'controller': control}).to_dict()
    print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False)
          if args.json else safe_text(preview_text(result)))
    return 0


def guard_text(state):
    guard = state.get("external_activity")
    if not guard:
        return "Guard: UNAVAILABLE — observation pending; admission blocked"
    admission = state.get("admission", {})
    age = elapsed(guard.get("age_seconds"))
    previous = state.get("controller_guard")
    controller_note = (f"\nController last evaluation: {previous.get('state', 'UNAVAILABLE')} at {previous.get('observed_at', 'unknown')} (separate from client scan)"
                       if previous else "")
    return (f"Admission: {'AWAITING CONTROLLER CHECK' if admission.get('permitted') else 'BLOCKED'} — {admission.get('reason', guard['reason'])}\n"
            f"Guard: {guard['state']} — {guard['reason']}  Scan age: {age}{' STALE' if guard.get('stale') else ''}\n"
            f"Scope: {guard.get('scope', 'current local user / recognized accessible executables')}  Source: {guard.get('source', 'client')}"
            + controller_note
            + ("\nCONFLICT: managed and external activity overlap; neither is interrupted." if admission.get('conflict') else "")
            + "".join(f"\nCoverage: {warning}" for warning in guard.get('coverage', {}).get('warnings', [])))


def sharing_text(state, *, compact=False):
    decision = state.get("admission", {})
    if state.get("mode", decision.get("mode")) != "Bounded Sharing":
        return ""
    number = lambda value: "—" if value is None else f"{value:g}" if isinstance(value, (int, float)) else str(value)
    committed = (f"Committed: CPU {number(decision.get('cpu_committed'))}/{number(decision.get('cpu_budget'))}   "
                 f"RAM {number(decision.get('memory_committed_gib'))}/{number(decision.get('memory_budget_gib'))} GiB")
    if compact:
        return committed + (" !" if decision.get('warnings') else "")
    anchor = decision.get('anchor_primary')
    if anchor is None:
        anchor = next((job.get('sharing_anchor') for job in state.get('jobs', []) if job.get('sharing_anchor') and job['status'] in {'Starting', 'Run', 'Cancelling', 'Unknown'}), None)
    if isinstance(anchor, dict):
        anchor = anchor.get('id', anchor)
    available = decision.get('host_memory_available_bytes')
    return (committed + f"\nAuxiliary slot: {decision.get('auxiliary_slot', '—')}   Anchor: {anchor or '—'}\n"
            f"External reservation: {decision.get('external_reservation_state', 'none')}   Write scopes: {decision.get('write_scope_result', '—')}\n"
            + "".join(f"Sharing warning: {warning}\n" for warning in decision.get('warnings', []))
            + f"Host CPU headroom: {number(decision.get('host_cpu_headroom'))} logical CPUs   "
            f"Available RAM: {'—' if available is None else f'{available / 2**30:.1f} GiB'}")


def job_sharing_detail(job):
    scheduling = job.get('scheduling', {})
    return (f"Role: {scheduling.get('role', 'primary').title()}   Auxiliary coexistence: {'Allowed' if scheduling.get('allow_auxiliary') else 'Exclusive'}\n"
            f"Independent: {bool(scheduling.get('independent'))}   Resource contract: {scheduling.get('resource_contract') or 'none'}\n"
            f"Write scope: {scheduling.get('write_scope') or job.get('cwd') or '—'}\n"
            f"Sharing anchor: {job.get('sharing_anchor') or '—'}")


def observation_sharing(state):
    return {'reservation': state.get('scheduler', {}).get('external_reservation'),
            'reservation_state': state.get('admission', {}).get('external_reservation_state', 'none'),
            'admission_reason': state.get('admission', {}).get('reason')}


def external_detail(observation):
    return (f"EXTERNAL OBSERVATION: {observation['id']} — READ ONLY\n"
            f"Ownership: {observation.get('ownership', 'External / unattributed')} — not managed by this queue\n"
            f"Engine: {observation['engine']}   PID: {observation['pid']}   Observed OS state: {observation.get('status', '—')}\n"
            f"NPROC (observed processes): {observation.get('nproc', 1)}   Process age: {elapsed(observation.get('age_seconds'))}\n"
            f"{usage_detail(observation.get('usage'))}\n"
            f"Executable: {observation.get('exe') or '—'}\nWorking directory: {observation.get('cwd') or '—'}\n"
            "CPUs requested: —   RAM requested: —   Scientific status: Not evaluated\n"
            f"Evidence: {json.dumps(observation.get('evidence', []), ensure_ascii=False)}\n"
            f"Selected queue sharing declaration (not process ownership): {json.dumps(observation.get('scheduling_context'), ensure_ascii=False)}\n"
            "Observation only. No cancel, hold, reorder, retry, or logs.\n"
            + json.dumps(observation, indent=2, ensure_ascii=False))


def status_text(state):
    control = state["controller"]
    online = "Stale" if control["stale"] else "Online" if control["online"] else "Offline"
    lines = ["CMW / JOBS — local", f"Controller: {online}   Dispatch: {'ON' if control['dispatch'] else 'OFF'}   Mode: {state.get('mode', 'Sequential')}",
             machine_text(state.get("machine_usage")),
             "ORDER  JOB ID      NAME  ENGINE      STATUS       CPUS  CPU NOW  RAM NOW          ELAPSED     REASON"]
    if sharing_text(state):
        lines.insert(3, sharing_text(state))
    from .suspension_presentation import effective_status, suspension_summary
    for job in state["jobs"]:
        cpu_now, ram_now = usage_cells(job.get("usage"))
        lines.append(f"{str(job['order'] or '—'):>5}  {job['display_id']:<10}  {name_text(job['name'])}  {safe_text(job['engine'])[:10]:10}  "
                     f"{effective_status(job):11}  {str(job['resources']['cpus'] or '—'):>4}  {cpu_now:>7}  {ram_now:>15}  {elapsed(job['elapsed']):>10}  {safe_text(job['reason'])}  ROLE {job.get('scheduling', {}).get('role', 'primary')}"
                     + (f"  NATIVE {safe_text(job['manifest']['id'])}" if (job.get('manifest') or {}).get('id') else ""))
        if suspension_summary(job):
            lines.append("       " + suspension_summary(job))
    if not state["jobs"]:
        lines.append("No jobs. Add a prepared command with cmw jobs add, then explicitly start.")
    lines.append(guard_text(state))
    lines.append("EXTERNAL ACTIVITY — READ ONLY (NPROC = observed processes; AGE = process age)")
    for item in state.get("external_activity", {}).get("observations", []):
        cpu_now, ram_now = usage_cells(item.get("usage"))
        lines.append(f"{item['id']}  {item['engine']}  PID {item['pid']}  NPROC {item.get('nproc', 1)}  "
                     f"OS {item.get('status', '—')}  CPU NOW {cpu_now}  RAM NOW {ram_now}  AGE {elapsed(item.get('age_seconds'))}  {item.get('exe') or '—'}")
    lines.append("CPU NOW: 100% = one logical CPU; RAM NOW: aggregate RSS (shared pages may repeat). … warming up; * partial; ~ stale; ? unavailable cached value.")
    lines.append("Best-effort pre-dispatch observation; no machine-wide reservation or exclusion.")
    lines.append(f"State: {state['state_directory']}")
    return "\n".join(lines)


_QUEUE_HELP = {
    "status": "show the controller, dispatch state and every job row; reads only",
    "start": "start a detached controller and enable dispatch of queued jobs",
    "stop": "request controller shutdown; an active job's supervisor finishes it",
    "pause": "stop future dispatch; an active job keeps running",
    "resume": "re-enable dispatch on an existing controller",
    "watch": "open the terminal console; never starts or resumes execution",
}
_JOB_HELP = {
    "show": "show one job's record, lifecycle and current usage; reads only",
    "logs": "print the tail of one job's stdout or stderr log; reads only",
    "hold": "keep a pending job from being dispatched",
    "release": "let a held pending job be dispatched again",
    "move": "set a pending job's position in the dispatch order",
    "cancel": "cancel a pending job, or terminate a running one with --yes",
    "wait": "block until one job ends; exit 0 Done, 1 Fail, 3 Cancelled, 75 Unknown/unverifiable, 124 timeout; reads only",
}
_JOB_ID_HELP = "job ID as shown by status: J1.1, the short J1, the number 1, or a renamed label such as M1.1"
_JOBS_EPILOG = """daily loop:
  cmw jobs add --name NAME --engine ORCA --cwd DIR --cpus 8 --memory-gib 20 -- ARGV...
  cmw jobs status                    queue, controller and job rows
  cmw jobs start                     start the controller and dispatch
  cmw jobs show J1.1                 one job's record
  cmw jobs logs J1.1 --stream stderr
  cmw jobs wait J1.1 --timeout 3600  block until it ends; the exit code is the outcome
  cmw jobs hold J2.1 / release J2.1 / move J3.1 1 / cancel J3.1

--state, --node, --queue and --nodes-config may come before or after the
operation name: `cmw jobs --state DIR status` and `cmw jobs status --state DIR`
are equivalent."""
_LOCATION_OPTIONS = (
    ("--state", {"type": Path, "help": "isolated state directory (or CMW_JOBS_STATE)"}),
    ("--node", {"help": "explicitly enrolled execution node; no local fallback"}),
    ("--queue", {"help": "enrolled queue alias on the selected node"}),
    ("--nodes-config", {"type": Path, "help": "private frontend connection registry"}),
)


def _accept_location_options_after(parser):
    """Also accept the jobs-level location options after the operation name.

    Each leaf operation gets copies whose default is SUPPRESS, so a value given
    before the operation name survives when the option is absent after it, and
    the later one wins when both are given. A leaf that already defines one of
    these option strings with its own meaning (``manifest bind-queue``) keeps it.
    """
    groups = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
    if groups:
        for group in groups:
            for child in {id(child): child for child in group.choices.values()}.values():
                _accept_location_options_after(child)
        return
    for flag, options in _LOCATION_OPTIONS:
        if flag not in parser._option_string_actions:
            parser.add_argument(flag, default=argparse.SUPPRESS, **options)


def register(subcommands):
    parser = subcommands.add_parser("jobs", help="local queue, optional bounded sharing and terminal console",
        description="Local queue: Sequential by default; opt-in Bounded Sharing permits one Primary plus at most one Auxiliary. "
                    "Telemetry may veto admission but never proves completion or releases commitments. "
                    "Resource declarations are not hard OS limits; external activity observation provides no machine-wide exclusion.",
        epilog=_JOBS_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    for flag, options in _LOCATION_OPTIONS:
        parser.add_argument(flag, **options)
    operations = parser.add_subparsers(dest="jobs_operation", required=True)
    for name in ("status", "start", "stop", "pause", "resume", "watch"):
        command = operations.add_parser(name, help=_QUEUE_HELP[name])
        if name == "status":
            command.add_argument("--all-nodes", action="store_true",
                                 help="status of every enrolled node's default queue; exit 2 if any node does not answer")
        if name == "watch":
            command.add_argument("--all-nodes", action="store_true", help="observe explicitly configured node default queues; never starts execution")
            command.description = ("Observe Jobs without starting execution. Enter: details; F: files; N: edit a managed job note. "
                "Editor: Ctrl-S saves, Esc cancels, Ctrl-C detaches without saving; Q inserts text. "
                "U opens selected-job Suspend/Continue readiness and confirmation. Outside text input Q or Ctrl-C detaches with execution state unchanged.")
        if name != "watch":
            command.add_argument("--json", action="store_true", help="machine-readable output")
        if name in {"start", "stop", "pause", "resume"}:
            command.add_argument("--preview", action="store_true", help="node-selected control preview")
            command.add_argument("--request-id", help="durable node control UUID; inspect the original request after a timeout")
        command.set_defaults(handler=handle)
    check = operations.add_parser("check", help="read-only molecular input, provenance and resource preflight",
        description="With --spec: molecular preflight. With --manifest-project: read-only integrity check of native "
                    "and backfilled job manifests on the project owner (#41 Phase 3b, #76); exit 0 when verified, "
                    "2 with any error.")
    check.add_argument("--spec", type=Path)
    check.add_argument("--manifest-project", type=Path, metavar="ROOT",
                       help="verify native manifests in this owned project instead of a molecular spec "
                            "(or CMW_MANIFEST_PROJECT when --spec is absent)")
    check.add_argument("job_ids", nargs="*", metavar="ID",
                       help="manifest only: native J<n> or backfilled NODE/QUEUE:J<n>.<m> jobs (default: all known)")
    check.add_argument("--rehash", action="store_true",
                       help="manifest only: also rehash multi-GiB restart input copies")
    check.add_argument("--json", action="store_true")
    check.set_defaults(handler=handle)
    listing = operations.add_parser("ls", help="list manifest jobs in numeric ID order; read-only, no cache",
        description="List the native (J<n>) and backfilled legacy jobs of a project on its owner (#41 Phase 3c, "
                    "#76). Each row is one pass of "
                    "the Phase 3b integrity check and shows only fields from verified sources; filters are exact "
                    "and combine with AND. Remote jobs' status is unavailable. Use `query` for the queue catalogue.")
    listing.add_argument("--manifest-project", type=Path, metavar="ROOT",
                         help="the owned native project to list (or CMW_MANIFEST_PROJECT)")
    listing.add_argument("--system", help="exact studied system from manifest annotations")
    listing.add_argument("--status", choices=("queued", "running", "done", "failed", "cancelled"))
    listing.add_argument("--scf-result", choices=("converged", "labort", "nelm_reached", "crashed", "unknown"))
    listing.add_argument("--outcome", choices=("reported", "superseded", "checkpoint-only", "discarded"))
    listing.add_argument("--parent", metavar="ID", help="jobs restarted from this native or backfilled parent")
    listing.add_argument("--engine", choices=("VASP", "ORCA", "Multiwfn", "Command"))
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(handler=handle)
    viewer = operations.add_parser("annotations", help="show a manifest job's annotations and their history; read-only",
        description="Run the integrity check for one native (J<n>) or backfilled job and show its current label, "
                    "purpose, system, outcome and note, with each receipt-matched annotation event (sequence, "
                    "timestamp, author node, changed fields). Exit 0 when the job and the project verify, 2 otherwise "
                    "(as `check` for that ID).")
    viewer.add_argument("job_id", metavar="ID", help="native J<n> or backfilled NODE/QUEUE:J<n>.<m>")
    viewer.add_argument("--manifest-project", type=Path, metavar="ROOT", required=True,
                             help="the owned project the job belongs to")
    viewer.add_argument("--json", action="store_true")
    viewer.set_defaults(handler=handle)
    views = operations.add_parser("views", help="regenerate disposable by-system symlink views of manifest jobs",
        description="Rebuild <project>/views/system/<system>/<job ID> symlinks to each verified native or backfilled "
                    "job whose manifest annotations name a system (#41 Phase 5), from one integrity-check pass on "
                    "the project owner. Views are disposable and never authoritative; a rebuild replaces only a "
                    "views/ this command generated. Exit 0 when written (or previewed), 2 on an error.")
    views.add_argument("--manifest-project", type=Path, metavar="ROOT",
                       help="the owned project whose views/ is regenerated (or CMW_MANIFEST_PROJECT)")
    views.add_argument("--dry-run", action="store_true", help="report the links without writing views/")
    views.add_argument("--json", action="store_true")
    views.set_defaults(handler=handle)
    backfill = operations.add_parser("backfill", help="manifests for terminated legacy jobs: dry-run report, "
                                     "then a reviewed --apply",
        description="Report, for each queue-qualified legacy job in a reviewed inventory (#41 Phase 4b), every "
                    "manifest field as evidence, missing or conflict, with the documents and legacy_alias receipts "
                    "an apply would publish. Owner-side: active or unresolved jobs are deferred and the dry-run "
                    "writes nothing (exit 0 when every job is ready, 1 when any is not, 2 on an error). With "
                    "--apply --report (Phase 4c), the saved --json report is replanned from its sources and, only "
                    "if every reviewed ready job is unchanged, their new .cmw-manifest/ files and journal receipts "
                    "are published; existing files are never replaced (exit 0 when applied, 2 when refused).")
    backfill.add_argument("--manifest-project", type=Path, metavar="ROOT",
                          help="the owned project whose bound legacy queues hold the jobs (or CMW_MANIFEST_PROJECT)")
    backfill.add_argument("--inventory", type=Path, metavar="FILE", required=True,
                          help="reviewed JSON: schema_version, project_key and jobs [{reference, wrapper, labels}]")
    backfill.add_argument("--apply", action="store_true",
                          help="publish the reviewed ready jobs; requires --report")
    backfill.add_argument("--report", type=Path, metavar="FILE",
                          help="with --apply: the reviewed --json output of the dry-run for this inventory")
    backfill.add_argument("--json", action="store_true")
    backfill.set_defaults(handler=handle)
    submit = operations.add_parser("submit", help="reviewed held submission locally or on an explicit node")
    submit.add_argument("--spec", type=Path, required=True)
    submit.add_argument("--preview", action="store_true", help="prepare a local manifest and inspect destination preflight; no remote mutation")
    submit.add_argument("--manifest-project", type=Path, metavar="ROOT",
                        help="with --node: this owner node reserves J<n> and freezes job.json; the target registers it on Hold")
    submit.add_argument("--continue-from", metavar="JOB",
                        help="with a PBS --node: start from the last structure of this finished VASP job there, and from the "
                             "WAVECAR and CHGCAR that vasp.restart names")
    submit.add_argument("--yes", action="store_true", help="confirm that --continue-from names the right job")
    submit.add_argument("--json", action="store_true")
    submit.set_defaults(handler=handle)
    fetch = operations.add_parser("fetch", help="explicit node only: copy selected declared artifacts as verified replicas")
    fetch.add_argument("job_id")
    fetch.add_argument("--spec", type=Path, required=True)
    fetch.add_argument("--destination", type=Path, required=True)
    fetch.add_argument("--request-id")
    fetch.add_argument("--json", action="store_true")
    fetch.set_defaults(handler=handle)
    request = operations.add_parser("request", help="explicit node only: look up the original durable request identity")
    request.add_argument("request_id")
    request.add_argument("--json", action="store_true")
    request.set_defaults(handler=handle)
    add = operations.add_parser("add", help="enqueue trusted foreground argv; never starts execution")
    add.add_argument("--name", required=True)
    add.add_argument("--note", default="", help="optional plain-text human annotation (4096 Unicode code points); before --")
    add.add_argument("--engine", default="Command")
    add.add_argument("--progress-source", action="append", default=[], metavar="ROLE[@STAGE]=ABSOLUTE_PATH",
                     help="optional attempt-scoped scientific source declaration; repeat before --; files may not exist yet")
    add.add_argument("--suspension-backend", choices=("local-command-v1", "vasp-port-v1", "orca-local-v1"),
                     help="opt in to a qualified local suspension runtime handshake; backend registration may refuse")
    add.add_argument("--cwd", required=True, type=Path)
    add.add_argument("--cpus", type=int)
    add.add_argument("--memory-gib", type=float)
    add.add_argument("--mpi-ranks", type=int)
    add.add_argument("--threads-per-rank", type=int)
    add.add_argument("--env", action="append", default=[], metavar="NAME=VALUE")
    add.add_argument("--on-failure", choices=("pause", "continue"), default="pause")
    add.add_argument("--hold", action="store_true")
    add.add_argument("--layout", type=Path, help="link and verify an existing CMW layout; does not bypass its runner")
    add.add_argument("--role", choices=("primary", "auxiliary"), default="primary")
    add.add_argument("--allow-auxiliary", action="store_true", help="primary scheduling consent; does not change the command")
    add.add_argument("--independent", action="store_true", help="assert no dependency on or unsafe writes to the primary")
    add.add_argument("--trust-resources", action="store_true", help="explicitly trust declared CPU/RAM bounds; not OS-enforced")
    add.add_argument("--write-scope", type=Path, help="declared write tree; defaults to resolved cwd")
    add.add_argument("--manifest-project", type=Path, metavar="ROOT",
                     help="register a reserved native job (cwd ROOT/jobs/J<n>) with a read-only job.json; owner node only")
    add.add_argument("--manifest-request", metavar="UUID", help="durable request UUID for the manifest receipts")
    add.add_argument("--restart-from", metavar="J<n>", help="copy the terminated parent's checkpoints for the runner "
                     "--restart mode into inputs/ and record the lineage; requires --manifest-project")
    add.add_argument("--json", action="store_true")
    add.add_argument("argv", nargs="...")
    add.set_defaults(handler=handle)
    manifest = operations.add_parser("manifest", help="native job manifests (#41): project init, ID reservation and legacy queue bindings")
    manifest_operations = manifest.add_subparsers(dest="manifest_operation", required=True)
    init = manifest_operations.add_parser("init", help="create .cmw-project.json and the ID ledger owned by this node")
    init.add_argument("--project-root", type=Path, required=True)
    init.add_argument("--project-key", required=True)
    legacy = init.add_mutually_exclusive_group(required=True)
    legacy.add_argument("--legacy-inventory", type=Path, metavar="FILE",
                        help="reviewed complete all-node legacy ID/label inventory; IDs start above its maximum")
    legacy.add_argument("--no-legacy-ids", action="store_true", help="assert the project has no legacy job IDs or labels")
    init.add_argument("--json", action="store_true")
    init.set_defaults(handler=handle)
    reserve = manifest_operations.add_parser("reserve", help="allocate the next J<n> and create ROOT/jobs/J<n>; never reused")
    reserve.add_argument("--project-root", type=Path, required=True)
    reserve.add_argument("--request-uuid", metavar="UUID", help="retry with the same UUID to get the same ID")
    reserve.add_argument("--json", action="store_true")
    reserve.set_defaults(handler=handle)
    bind = manifest_operations.add_parser("bind-queue",
        help="record one of this owner's legacy queues once in the project integrity journal (#41 Phase 4a)")
    bind.add_argument("--project-root", type=Path, required=True)
    bind.add_argument("--node", required=True, dest="legacy_node", metavar="TOKEN",
                      help="permanent node reference token used in node/queue:J<n>.<m>")
    bind.add_argument("--queue", required=True, dest="legacy_queue", metavar="TOKEN",
                      help="permanent queue reference token")
    bind.add_argument("--state-root", type=Path, required=True, metavar="PATH",
                      help="the legacy queue's state directory (holding queue.sqlite3); read, never changed")
    bind.add_argument("--request-uuid", metavar="UUID", help="retry with the same UUID to get the same receipt")
    bind.add_argument("--json", action="store_true")
    bind.set_defaults(handler=handle)
    resolve = manifest_operations.add_parser("resolve",
        help="show the queue record a node/queue:J<n>.<m> reference names; read-only")
    resolve.add_argument("reference", metavar="NODE/QUEUE:J<n>.<m>")
    resolve.add_argument("--project-root", type=Path, required=True)
    resolve.add_argument("--json", action="store_true")
    resolve.set_defaults(handler=handle)
    hashes = manifest_operations.add_parser("hash-outputs",
        help="hash a terminated native job's pending restart outputs now (the automatic hasher's retry)")
    hashes.add_argument("job_id")
    hashes.add_argument("--json", action="store_true")
    hashes.set_defaults(handler=handle)
    for name in ("show", "logs", "hold", "release", "move", "cancel"):
        command = operations.add_parser(name, help=_JOB_HELP[name])
        command.add_argument("job_id", help=_JOB_ID_HELP)
        command.add_argument("--json", action="store_true", help="machine-readable output")
        if name in {"hold", "release", "move", "cancel"}:
            command.add_argument("--preview", action="store_true", help="node-selected control preview")
            command.add_argument("--request-id", help="durable node control request UUID")
        if name == "move":
            command.add_argument("position", type=int, help="new 1-based position among pending jobs")
        if name == "cancel":
            command.add_argument("--yes", action="store_true", help="confirm termination of a running managed job")
        if name == "logs":
            command.add_argument("--stream", choices=("stdout", "stderr"), default="stdout")
            command.add_argument("--bytes", type=int, default=16384)
        command.set_defaults(handler=handle)
    wait = operations.add_parser("wait", help=_JOB_HELP["wait"])
    wait.add_argument("job_id", help=_JOB_ID_HELP)
    wait.add_argument("--timeout", type=float, help="give up after SECONDS with exit 124; default: no limit")
    wait.add_argument("--interval", type=float,
                      help="SECONDS between reads: default 5, minimum 1; with --node, the node's poll interval or more")
    wait.add_argument("--expected-attempt-id", help="exit 2 unless the job is still this attempt")
    wait.add_argument("--json", action="store_true", help="machine-readable output")
    wait.set_defaults(handler=handle)

    for name in ("suspend", "continue"):
        command = operations.add_parser(name, help=f"request {name} of a supported original managed attempt",
            description="Submit an asynchronous execution request to its existing worker. Accepted does not mean completed. "
                        "Use --preview for non-mutating readiness; show/status reports worker verification. "
                        "Memory, storage and admission commitments remain held; continuation is manual.")
        command.add_argument("job_id")
        command.add_argument("--preview", action="store_true", help="inspect readiness without creating or migrating Jobs state")
        command.add_argument("--request-id", help="durable node control request UUID")
        command.add_argument("--yes", action="store_true", help="confirm a node-selected suspend/continue request")
        command.add_argument("--reason", default="", help="optional literal operational reason; does not replace the job note")
        command.add_argument("--expected-revision", type=int, help="reject a request if suspension revision changed")
        command.add_argument("--expected-attempt-id", help="require this immutable attempt identity")
        command.add_argument("--json", action="store_true")
        command.set_defaults(handler=handle)

    observe = operations.add_parser("observe", help="read-only execution evidence for a managed job; never reconciles")
    observe.add_argument("job_id")
    observe.add_argument("--json", action="store_true")
    observe.set_defaults(handler=handle)

    ownership = operations.add_parser("ownership", help="diagnose a recorded local process identity without changing the queue")
    ownership.add_argument("job_id")
    ownership.add_argument("--role", choices=("group", "worker", "controller"), default="group",
                           help="recorded identity to inspect (default: protected group anchor)")
    ownership.add_argument("--json", action="store_true")
    ownership.set_defaults(handler=handle)

    retire = operations.add_parser("retire", help="retire an Unknown record after every recorded process is confirmed gone",
        description="Local administrative recovery after worker death, restart/reboot recovery or contradictory "
                    "execution evidence left a job Unknown. Every recorded identity must be GONE and its "
                    "session/groups empty. Records Fail with execution outcome unknown; never signals, "
                    "changes job files, verifies results or resumes dispatch. V1 boot/birth mismatches "
                    "remain UNVERIFIABLE (including after reboot); missing evidence refuses recovery.")
    retire.add_argument("job_id")
    retire.add_argument("--reason", required=True, help="operator's reason for administrative retirement")
    retire.add_argument("--json", action="store_true")
    retire.set_defaults(handler=handle)

    reconcile = operations.add_parser("reconcile", help="preview conservative recovery; persistent apply is unavailable",
        description="Read-only reconciliation preview. Does not start a controller, signal, update state or release resources.")
    reconcile.add_argument("job_id")
    mode = reconcile.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="read-only preview (the default)")
    mode.add_argument("--apply", action="store_true", help="not implemented or qualified; always rejected")
    reconcile.add_argument("--json", action="store_true")
    reconcile.set_defaults(handler=handle)

    files = operations.add_parser("files", help="inspect declared job locations; opens folders only with --open")
    files.add_argument("job_id")
    files.add_argument("--json", action="store_true")
    files.add_argument("--open", action="store_true", help="explicitly request a desktop folder open")
    files.add_argument("--role", help="select one location role, for example output or working-directory")
    files.add_argument("--key", help="select the exact location key from files JSON")
    files.set_defaults(handler=handle)

    from .review_cli import register as register_review
    register_review(operations, handle)
    from .catalogue_cli import register as register_catalogue
    register_catalogue(operations, handle)
    from .study_cli import register as register_study
    register_study(operations, handle)
    batch = operations.add_parser("batch", help="reviewed ORCA workflow batches: plan with a digest, then register on Hold",
        description="A batch file names one ORCA workflow profile and config for up to 64 structures, each with "
                    "its SHA-256. `plan` derives and checks one reviewed submission per structure and prints a "
                    "digest; it writes nothing. `register` recomputes the plan and, only for that exact digest and "
                    "a fully ready plan, registers every job on Hold on the local queue. Rerunning register "
                    "resumes a partial batch. Exit 0 when READY or REGISTERED, 2 otherwise.")
    batch_operations = batch.add_subparsers(dest="batch_operation", required=True)
    for action, text in (("plan", "check every derived submission and print the digest; writes nothing"),
                         ("register", "register the approved batch on Hold; never releases or starts")):
        command = batch_operations.add_parser(action, help=text)
        command.add_argument("--spec", type=Path, required=True, help="the reviewed batch JSON file")
        if action == "register":
            command.add_argument("--approve-digest", required=True, help="the digest printed by batch plan")
        command.add_argument("--json", action="store_true", help="machine-readable output")
        command.set_defaults(handler=handle)
    from .successor_cli import register as register_successor
    register_successor(operations, handle)

    progress = operations.add_parser("progress", help="observe declared scientific progress; never controls execution")
    progress.add_argument("job_id")
    progress.add_argument("--json", action="store_true")
    progress.add_argument("--engine", help="explicit client-local adapter declaration for an opaque wrapper")
    progress.add_argument("--source", action="append", default=[], metavar="ROLE[@STAGE]=ABSOLUTE_PATH",
                          help="explicit client-local source, optionally stage-qualified; repeat in stage order")
    progress.add_argument("--history", action="store_true", help="read a bounded native history page")
    progress.add_argument("--snapshot", choices=("summary", "diagnostics", "json"),
                          help="capture an untruncated read-only handoff; --json selects JSON")
    progress.add_argument("--redact-paths", action="store_true", help="redact paths in a handoff snapshot")
    progress.add_argument("--limit", type=int, default=50, help="history entries per page (1–200)")
    progress.add_argument("--cursor", help="opaque history page cursor")
    progress.add_argument("--parent", help="history entry ID whose immediate children to show; * shows all levels")
    progress.add_argument("--stage", help="history stage filter")
    progress.add_argument("--segment", type=int, help="history run-segment filter")
    progress.add_argument("--history-polls", type=int, default=32, help="maximum bounded reconstruction slices (1–4096)")
    progress.set_defaults(handler=handle)

    annotate = operations.add_parser("annotate", help="replace or clear a managed job note; never controls execution",
        description="Atomic plain-text annotation replacement. Without --expected-revision, replaces the latest note. "
                    "Use the revision from show/status JSON to reject a concurrent edit. Maximum 4096 Unicode code points. "
                    "With --manifest-project, appends one event to a native job's annotations.json on the project "
                    "owner instead (separate from the queue note); an empty value clears that field.")
    annotate.add_argument("job_id", help="managed job ID, or the native project ID J<n> with --manifest-project")
    edit = annotate.add_mutually_exclusive_group()
    edit.add_argument("--note", help="replacement note; CRLF and CR normalize to LF")
    edit.add_argument("--clear-note", action="store_true", help="explicitly clear the note")
    annotate.add_argument("--expected-revision", type=int,
                          help="require this nonnegative note (or annotations.json) revision; conflicts exit 2")
    annotate.add_argument("--manifest-project", type=Path, metavar="ROOT",
                          help="append to annotations.json of native job J<n> in this owned project (#41 Phase 3a)")
    annotate.add_argument("--label", help="manifest only: human-readable name; never a path or reference")
    annotate.add_argument("--purpose", help="manifest only: why the job was run")
    annotate.add_argument("--system", help="manifest only: the studied system")
    annotate.add_argument("--outcome", choices=("reported", "superseded", "checkpoint-only", "discarded"),
                          help="manifest only: human judgement of the result")
    annotate.add_argument("--request-uuid", metavar="UUID",
                          help="manifest only: retry with the same UUID to get the same event")
    annotate.add_argument("--json", action="store_true")
    annotate.set_defaults(handler=handle)

    rename = operations.add_parser("rename-id", help="change an unstarted job's display prefix; preserves attempt identity")
    rename.add_argument("job_id")
    rename.add_argument("display_id")
    rename.add_argument("--json", action="store_true")
    rename.set_defaults(handler=handle)

    config = operations.add_parser("config", help="view/configure scheduler policy; never enables dispatch")
    config.add_argument("--mode", choices=("sequential", "bounded-sharing"))
    config.add_argument("--cpu-budget", type=int)
    config.add_argument("--memory-budget-gib", type=float)
    config.add_argument("--cpu-reserve", type=float)
    config.add_argument("--min-available-gib", type=float)
    config.add_argument("--json", action="store_true")
    config.set_defaults(handler=handle)
    sharing = operations.add_parser("sharing", help="declare a managed role/consent; never restarts execution")
    sharing.add_argument("job_id")
    sharing.add_argument("--role", choices=("primary", "auxiliary"))
    consent = sharing.add_mutually_exclusive_group()
    consent.add_argument("--allow-auxiliary", dest="allow_auxiliary", action="store_true")
    consent.add_argument("--revoke-auxiliary", dest="allow_auxiliary", action="store_false")
    sharing.set_defaults(allow_auxiliary=None)
    sharing.add_argument("--independent", action="store_true", default=None)
    sharing.add_argument("--trust-resources", action="store_true", default=None)
    sharing.add_argument("--write-scope", type=Path)
    sharing.add_argument("--json", action="store_true")
    sharing.set_defaults(handler=handle)
    reserve = operations.add_parser("reserve", help="declare identity-bound external coexistence; never adopts/signals it")
    reserve.add_argument("observation_id")
    reserve.add_argument("--cpus", type=int, required=True)
    reserve.add_argument("--memory-gib", type=float, required=True)
    reserve.add_argument("--write-scope", type=Path)
    reserve.add_argument("--json", action="store_true")
    reserve.set_defaults(handler=handle)
    unreserve = operations.add_parser("unreserve", help="remove external coexistence consent; running work is untouched")
    unreserve.add_argument("--json", action="store_true")
    unreserve.set_defaults(handler=handle)
    _accept_location_options_after(parser)


def files_text(result):
    """Readable location evidence; no terminal markup or inferred ownership."""
    lines = [f"FILES {result['display_id']} — {result['status']}",
             f"State: {result['state_directory']}", f"Attempt: {result['attempt_id']}"]
    for location in result['locations']:
        stage = f" / {location['stage']}" if location.get('stage') else ""
        lines.append(f"{location['role']}{stage}: {location['accessibility']} — {location.get('path') or 'unknown'}")
        lines.append(f"  {location['kind']}; {location['origin']}; {location['qualification']}; key={location['key']}")
        if location.get('declared_path') and location.get('path') != location['declared_path']:
            lines.append(f"  Declared: {location['declared_path']}")
        if location.get('detail'):
            lines.append(f"  {location['detail']}")
    lines.extend(str(item) for item in result.get('diagnostics', ()))
    if 'open' in result:
        opened = result['open']
        lines.append(f"{opened['status']}: {opened['reason']}")
        if opened.get('path'):
            lines.append(opened['path'])
    return safe_text("\n".join(lines))


def inspect_files(store, args):
    from .locations import discover

    found = discover(store, args.job_id)
    result = found.to_dict()
    code = 0
    if args.open:
        from .folder_opener import open_location

        choices = list(found.locations)
        if args.key:
            choices = [item for item in choices if item.key == args.key]
        if args.role:
            choices = [item for item in choices if item.role == args.role]
        if not args.key and not args.role:
            choices = [item for item in choices if item.key == found.preferred_key]
        if len(choices) == 1:
            result['open'] = open_location(store, choices[0]).to_dict()
        else:
            result['open'] = {'status': 'AMBIGUOUS' if len(choices) > 1 or found.status == 'AMBIGUOUS' else 'LOCATION_UNKNOWN',
                              'path': None, 'reason': 'No unique selected location. Inspect the roles and full paths, then use --role or --key.'}
        code = 0 if result['open']['status'] == 'OPEN_REQUESTED' else 2
    elif args.key or args.role:
        # Filtering is a presentation choice, never a change to stored metadata.
        result['locations'] = [item for item in result['locations']
                               if (not args.key or item['key'] == args.key)
                               and (not args.role or item['role'] == args.role)]
    print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False) if args.json else files_text(result))
    return code


def inspect_progress(store, args):
    from cmw.progress.formatting import history_text, progress_text
    from cmw.progress.service import ObservationService
    from .locations import _read_job
    from .progress import resolve_context
    from .source_declarations import parse_sources

    job, state_identity = _read_job(store, args.job_id)
    sources = parse_sources(args.source, args.engine or job['engine'])
    context = resolve_context(store, args.job_id, expected_attempt_id=job['attempt_id'],
                              sources=tuple(sources), engine=args.engine)
    if args.snapshot and args.history:
        raise JobsError('Snapshot and history are separate read-only views')
    if args.redact_paths and not args.snapshot:
        raise JobsError('--redact-paths requires --snapshot')
    if args.history:
        if not 1 <= args.limit <= 200 or not 1 <= args.history_polls <= 4096:
            raise JobsError("History --limit must be 1–200 and --history-polls must be 1–4096")
        if args.segment is not None and args.segment < 1:
            raise JobsError("History --segment must be positive")
    elif args.cursor or args.parent or args.stage or args.segment is not None:
        raise JobsError("History filters require --history")
    observer = ObservationService()
    try:
        if args.history:
            for _ in range(args.history_polls):
                snapshot = observer.history_page(context, cursor=args.cursor, limit=args.limit,
                    parent_id=args.parent, stage=args.stage, segment=args.segment)
                if snapshot.status != 'LOADING':
                    break
        else:
            snapshot = observer.poll(context)
    finally:
        observer.close()
    if args.snapshot:
        from .lifecycle import observe_execution
        from .snapshot import capture_snapshot, render_snapshot
        current, current_identity = _read_job(store, args.job_id)
        if current_identity != state_identity:
            raise JobsError('Jobs state identity changed while capturing snapshot; select it again')
        if current['attempt_id'] != job['attempt_id']:
            raise JobsError('Attempt identity changed while capturing snapshot; select it again')
        execution = observe_execution(store, current).to_dict()
        capture = capture_snapshot(current, progress=snapshot, execution=execution)
        print(render_snapshot(capture, mode='json' if args.json else args.snapshot,
                              redact_paths=args.redact_paths))
    else:
        print(json.dumps(snapshot.to_dict(), indent=2, ensure_ascii=True, allow_nan=False)
              if args.json else safe_text(history_text(snapshot) if args.history else progress_text(snapshot, detailed=True)))
    return 0


def _check_manifests(args):
    from .manifest_check import check, summary_text
    try:
        result = check(Store(args.state), args.manifest_project, args.job_ids, rehash=args.rehash)
    except (JobsError, OSError) as exc:
        payload = {"status": "FAILED", "code": "JOBS_ERROR", "reason": str(exc), "exit_code": 2}
        print(json.dumps(payload, ensure_ascii=True) if args.json else f"cmw jobs: {safe_text(exc)}")
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else safe_text(summary_text(result)))
    return 0 if result["status"] == "VERIFIED" else 2


def _list_manifests(args):
    from .manifest_list import list_jobs, summary_text
    try:
        result = list_jobs(Store(args.state), args.manifest_project, system=args.system, status=args.status,
                           scf_result=args.scf_result, outcome=args.outcome, parent=args.parent, engine=args.engine)
    except (JobsError, OSError) as exc:
        payload = {"status": "FAILED", "code": "JOBS_ERROR", "reason": str(exc), "exit_code": 2}
        print(json.dumps(payload, ensure_ascii=True) if args.json else f"cmw jobs: {safe_text(exc)}")
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else safe_text(summary_text(result)))
    return 0


def _show_annotations(args):
    from .manifest_list import annotation_text, annotation_view
    try:
        view = annotation_view(Store(args.state), args.manifest_project, args.job_id)
    except (JobsError, OSError) as exc:
        payload = {"status": "FAILED", "code": "JOBS_ERROR", "reason": str(exc), "exit_code": 2}
        print(json.dumps(payload, ensure_ascii=True) if args.json else f"cmw jobs: {safe_text(exc)}")
        return 2
    print(json.dumps(view, indent=2, ensure_ascii=True) if args.json else safe_text(annotation_text(view)))
    return 0 if view["integrity"] == "verified" and view["project_integrity"] == "VERIFIED" else 2


def _manifest_views(args):
    from .manifest_views import generate, summary_text
    try:
        result = generate(Store(args.state), args.manifest_project, dry_run=args.dry_run)
    except (JobsError, OSError) as exc:
        payload = {"status": "FAILED", "code": "JOBS_ERROR", "reason": str(exc), "exit_code": 2}
        print(json.dumps(payload, ensure_ascii=True) if args.json else f"cmw jobs: {safe_text(exc)}")
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else safe_text(summary_text(result)))
    return 0


def _backfill_manifests(args):
    from .manifest_backfill import apply, apply_text, plan, summary_text
    try:
        if args.apply:
            result = apply(Store(args.state), args.manifest_project, args.inventory, args.report)
        else:
            result = plan(Store(args.state), args.manifest_project, args.inventory)
    except (JobsError, OSError) as exc:
        payload = {"status": "FAILED", "code": "JOBS_ERROR", "reason": str(exc), "exit_code": 2}
        print(json.dumps(payload, ensure_ascii=True) if args.json else f"cmw jobs: {safe_text(exc)}")
        return 2
    text = apply_text(result) if args.apply else summary_text(result)
    print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else safe_text(text))
    return 0 if args.apply or result["totals"]["ready"] == len(result["jobs"]) else 1


def _manifest_project_from_environment(args):
    """Owner-side manifest reads only: --manifest-project wins, else CMW_MANIFEST_PROJECT.

    Never applied to add, annotate or submit, where the option changes what the command does.
    """
    from cmw.core.cli_defaults import option_or_environment
    args.manifest_project = option_or_environment(args.manifest_project, "CMW_MANIFEST_PROJECT",
                                                  "--manifest-project", required=False)


def handle(args):
    if args.jobs_operation == "retire" and (getattr(args, "node", None) or getattr(args, "queue", None)):
        print("retire is local only; select the existing queue with --state. No endpoint operation is sent.")
        return 2
    if args.jobs_operation == "batch" and (getattr(args, "node", None) or getattr(args, "queue", None)):
        print("Batches register on the local queue only; select it with --state. No endpoint operation is sent.")
        return 2
    if args.jobs_operation in {"request", "fetch"} and not getattr(args, "node", None):
        print("request/fetch require an explicitly enrolled --node; no local fallback")
        return 2
    if args.jobs_operation == "check":
        if args.spec is None:
            _manifest_project_from_environment(args)
        if (args.spec is None) == (args.manifest_project is None):
            print("check needs exactly one of --spec (molecular preflight) or --manifest-project ROOT "
                  "(or CMW_MANIFEST_PROJECT)")
            return 2
        if args.spec is not None and (args.job_ids or args.rehash):
            print("Job IDs and --rehash require --manifest-project")
            return 2
        if args.manifest_project is not None and (getattr(args, "node", None) or getattr(args, "queue", None)):
            print("Manifest checks run on the project owner itself, without --node/--queue. No endpoint operation is sent.")
            return 2
    if args.jobs_operation in {"ls", "views", "backfill"}:
        _manifest_project_from_environment(args)
        if args.manifest_project is None:
            print(f"{args.jobs_operation} needs --manifest-project ROOT or CMW_MANIFEST_PROJECT"
                  + ("; use `cmw jobs query` for the queue catalogue" if args.jobs_operation == "ls" else ""))
            return 2
    if args.jobs_operation == "ls":
        if getattr(args, "node", None) or getattr(args, "queue", None):
            print("Manifest listings run on the project owner itself, without --node/--queue. No endpoint operation is sent.")
            return 2
        return _list_manifests(args)
    if args.jobs_operation == "annotations":
        if getattr(args, "node", None) or getattr(args, "queue", None):
            print("Manifest annotations are read on the project owner itself, without --node/--queue. "
                  "No endpoint operation is sent.")
            return 2
        return _show_annotations(args)
    if args.jobs_operation == "views":
        if getattr(args, "node", None) or getattr(args, "queue", None):
            print("Views are generated on the project owner itself, without --node/--queue. No endpoint operation is sent.")
            return 2
        return _manifest_views(args)
    if args.jobs_operation == "backfill":
        if getattr(args, "node", None) or getattr(args, "queue", None):
            print("Backfill reports run on the project owner itself, without --node/--queue. No endpoint operation is sent.")
            return 2
        if args.apply != (args.report is not None):
            print("--apply and --report go together: apply the reviewed --json report of a dry-run")
            return 2
        return _backfill_manifests(args)
    if args.jobs_operation == "annotate":
        manifest_only = [f"--{name.replace('_', '-')}" for name in ("label", "purpose", "system", "outcome", "request_uuid")
                         if getattr(args, name) is not None]
        if args.manifest_project is None and manifest_only:
            print(f"{', '.join(manifest_only)} require --manifest-project; the queue note takes only --note/--clear-note")
            return 2
        if args.manifest_project is None and args.note is None and not args.clear_note:
            print("annotate needs --note or --clear-note (or manifest fields with --manifest-project)")
            return 2
        if args.manifest_project is not None and (getattr(args, "node", None) or getattr(args, "queue", None)):
            print("Manifest annotations are written by the project owner itself; run annotate there without "
                  "--node/--queue. No endpoint operation is sent.")
            return 2
    if ((args.jobs_operation == "manifest" or (args.jobs_operation == "add" and getattr(args, "manifest_project", None)))
            and (getattr(args, "node", None) or getattr(args, "queue", None))):
        print("Native IDs are reserved by the owner node itself; use `jobs --node NODE submit --manifest-project` "
              "for a remote target. No endpoint operation is sent.")
        return 2
    if args.jobs_operation == "submit" and getattr(args, "manifest_project", None) and not getattr(args, "node", None):
        print("submit --manifest-project needs an explicit --node target; local native jobs use `jobs add --manifest-project`")
        return 2
    if args.jobs_operation == "submit" and getattr(args, "continue_from", None) and not getattr(args, "node", None):
        print("submit --continue-from needs an explicit --node target; local native jobs use `jobs add --restart-from`")
        return 2
    if getattr(args, "node", None) or getattr(args, "queue", None) or getattr(args, "all_nodes", False):
        from cmw.nodes.jobs_cli import handle as handle_node
        return handle_node(args)
    if ((getattr(args, "request_id", None) is not None and args.jobs_operation not in {"catalogue", "register-next", "study"}) or
            (getattr(args, "preview", False) and args.jobs_operation in {"start", "stop", "pause", "resume", "hold", "release", "move", "cancel"})):
        print("These preview/request options require an explicitly enrolled --node")
        return 2
    if args.jobs_operation == "check" and args.manifest_project is not None:
        return _check_manifests(args)
    if args.jobs_operation in {"check", "submit"}:
        from .molecular import handle as handle_molecular
        return handle_molecular(args)
    store = Store(args.state)
    operation = args.jobs_operation
    from .activity import project
    try:
        store.require_local()  # A PBS node's queue is reached only through its node (#81).
        if operation == "retire":
            from .retirement import RetirementRefused, retire
            try:
                result = retire(store, args.job_id, reason=args.reason)
            except RetirementRefused as exc:
                print(json.dumps(exc.result, indent=2, ensure_ascii=True) if args.json else
                      safe_text(f"{exc.result['status']}: {exc}"))
                return exc.exit_code
            print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else
                  safe_text(f"{result['job_id']}: {result['status']} (Fail; execution outcome unknown). "
                            "Dispatch policy unchanged; explicitly resume/start when the queue is safe."))
            return 0
        if operation in {"suspend", "continue"}:
            from .suspension import readiness, submit
            from .suspension_presentation import readiness_text, submission_text
            result = (readiness(store, args.job_id, operation) if args.preview else
                      submit(store, args.job_id, operation, reason=args.reason,
                             expected_attempt_id=args.expected_attempt_id,
                             expected_revision=args.expected_revision))
            print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False) if args.json else
                  safe_text(readiness_text(result) if args.preview else submission_text(result)))
            return 0
        if operation == "wait":
            from .wait import local
            return local(store, args)
        if operation == "ownership":
            return inspect_ownership(store, args)
        if operation == "observe":
            return inspect_lifecycle(store, args)
        if operation == "reconcile":
            return inspect_reconciliation(store, args)
        if operation == "files":
            return inspect_files(store, args)
        if operation in {"query", "catalogue"}:
            from .catalogue_cli import local
            try:
                return local(store, args)
            except ValueError as exc:
                raise JobsError(str(exc)) from exc
        if operation in {"plan-next", "materialize-next", "register-next"}:
            from .successor_cli import local
            return local(store, args)
        if operation == "batch":
            from .batch import cli as batch_cli
            return batch_cli(store, args)
        if operation == "study":
            from .study_cli import local
            return local(store, args)
        if operation == "review":
            from .review_cli import local
            return local(store, args)
        if operation == "progress":
            return inspect_progress(store, args)
        if operation == "watch":
            try:
                from .tui import JobsApp
            except ImportError as exc:
                raise JobsError('Console dependency missing; install with: pip install -e ".[jobs]"') from exc
            JobsApp(store).run()
            return 0
        if operation == "config":
            values = {"cpu_budget": args.cpu_budget, "memory_gib": args.memory_budget_gib,
                      "cpu_reserve": args.cpu_reserve, "min_available_gib": args.min_available_gib}
            current = store.snapshot()["scheduler"]
            result = (store.configure_sharing(args.mode or current["mode"], **values)
                      if args.mode is not None or any(value is not None for value in values.values()) else current)
        elif operation == "annotate" and args.manifest_project is not None:
            from .manifest_annotations import annotate as annotate_manifest
            changes = {name: getattr(args, name) for name in ("label", "purpose", "system", "outcome", "note")}
            if args.clear_note:
                changes["note"] = ""
            result = annotate_manifest(store, args.manifest_project, args.job_id, changes,
                                       expected_revision=args.expected_revision, request=args.request_uuid)
        elif operation == "annotate":
            result = store.annotate(args.job_id, "" if args.clear_note else args.note, expected_revision=args.expected_revision)
        elif operation == "rename-id":
            result = store.rename_id(args.job_id, args.display_id)
        elif operation == "sharing":
            result = store.set_sharing(args.job_id, role=args.role, allow_auxiliary=args.allow_auxiliary,
                                      independent=args.independent, resource_contract="trusted-declared" if args.trust_resources else None,
                                      write_scope=args.write_scope)
        elif operation == "reserve":
            from .sharing import make_reservation
            state = project(store)
            observation = next((item for item in state['external_activity']['observations'] if item['id'] == args.observation_id), None)
            if observation is None:
                raise JobsError(f"External observation no longer observed: {args.observation_id}")
            reservation = make_reservation(observation, state['external_activity'], args.cpus, args.memory_gib, write_scope=args.write_scope)
            result = store.set_external_reservation(reservation)
        elif operation == "unreserve":
            result = store.set_external_reservation(None)
        elif operation == "manifest":
            from . import manifests
            if args.manifest_operation == "init":
                inventory = None
                if args.legacy_inventory is not None:
                    try:
                        inventory = json.loads(args.legacy_inventory.read_text(encoding="utf-8"))
                    except ValueError as exc:
                        raise JobsError(f"Legacy inventory is not valid JSON: {exc}") from exc
                result = manifests.init_project(store, args.project_root, args.project_key, inventory=inventory,
                                                no_legacy=args.no_legacy_ids)
            elif args.manifest_operation == "bind-queue":
                from .manifest_legacy import bind_queue
                result = bind_queue(store, args.project_root, node=args.legacy_node, queue=args.legacy_queue,
                                    state_root=args.state_root, request=args.request_uuid)
            elif args.manifest_operation == "resolve":
                from .manifest_legacy import resolve, summary
                result = summary(resolve(args.project_root, args.reference))
            elif args.manifest_operation == "hash-outputs":
                from .manifest_hashing import hash_outputs
                with store.read_transaction() as con:
                    job_number = store.get(con, args.job_id)["id"]
                result = hash_outputs(store, job_number)
            else:
                result = manifests.reserve(store, args.project_root, request=args.request_uuid)
        elif operation == "add":
            from .source_declarations import parse_sources
            progress_sources = parse_sources(args.progress_source, args.engine)
            environment = {}
            for entry in args.env:
                if "=" not in entry:
                    raise JobsError("--env requires NAME=VALUE")
                key, value = entry.split("=", 1)
                environment[key] = value
            argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            options = dict(name=args.name, note=args.note,
                cpus=args.cpus, memory_gib=args.memory_gib, mpi_ranks=args.mpi_ranks,
                threads_per_rank=args.threads_per_rank, env=environment,
                suspension_backend=args.suspension_backend, progress_sources=progress_sources,
                on_failure=args.on_failure, layout=args.layout, role=args.role, allow_auxiliary=args.allow_auxiliary,
                independent=args.independent, resource_contract="trusted-declared" if args.trust_resources else None, write_scope=args.write_scope)
            if args.manifest_project is not None:
                from .manifests import add_native
                result = add_native(store, args.manifest_project, cwd=args.cwd, argv=argv, engine=args.engine,
                                    request=args.manifest_request, restart_from=args.restart_from, **options)
            elif args.manifest_request is not None or args.restart_from is not None:
                raise JobsError("--manifest-request and --restart-from require --manifest-project")
            else:
                result = store.add(argv=argv, cwd=args.cwd, engine=args.engine, hold=args.hold, **options)
        elif operation in {"start", "stop"}:
            from . import runtime
            getattr(runtime, operation)(store)
            result = project(store)
        elif operation in {"pause", "resume"}:
            store.dispatch(operation == "resume")
            result = project(store)
        elif operation in {"hold", "release", "move", "cancel"}:
            result = store.change(args.job_id, operation, position=getattr(args, "position", None), confirm=getattr(args, "yes", False))
        elif operation == "status":
            result = project(store)
        else:
            if str(args.job_id).startswith("E"):
                if operation != "show":
                    raise JobsError("External observations are read-only; external logs are not available")
                state = project(store)
                result = next((item for item in state["external_activity"]["observations"] if item["id"] == args.job_id), None)
                if result is None:
                    raise JobsError(f"External observation no longer observed: {args.job_id}")
                result = {**result, "scheduling_context": observation_sharing(state)}
                print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False) if args.json else safe_text(external_detail(result)))
                return 0
            state = project(store) if operation == "show" else store.snapshot()
            candidates = [j for j in state["jobs"] if str(args.job_id) in {str(j["id"]), f"J{j['id']}", j["display_id"]}]
            if not candidates:
                raise JobsError(f"No such job: {args.job_id}")
            result = candidates[0]
            if operation == "show":
                if 'completion' in result.get('ownership_holds', {}):
                    result = {**result, 'completion_state': 'PENDING'}
                if result.get('molecular_submission'):
                    from .molecular import inspect_result
                    result = {**result, 'scientific_result': inspect_result(result)}
                from cmw.periodic.vasp.backend_evidence import summarize
                backend = summarize(result)
                if backend is not None:
                    result = {**result, 'backend_evidence': backend}
                from .lifecycle import observe_execution
                from .store import ACTIVE
                if result['status'] in ACTIVE:
                    observation = observe_execution(store, result, state=state).to_dict()
                    result = {**result, 'execution_observation': observation}
                    if result['status'] == 'Unknown':
                        result['ownership_observation'] = _unknown_ownership_observation(store, result, observation=observation)
            if operation == "logs":
                result = {"job_id": result["display_id"], "stream": args.stream,
                          "text": tail(result["logs"][args.stream], args.bytes)}
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=True, allow_nan=False))
        elif "jobs" in result:
            print(safe_text(status_text(result)))
        elif "text" in result:
            print(result["text"])
        else:
            print(safe_text(json.dumps(result, indent=2, ensure_ascii=False)))
        return 0
    except (JobsError, OSError) as exc:
        if getattr(exc, 'code', None) == 'OWNERSHIP_UNVERIFIABLE':
            payload = {'status': 'UNVERIFIABLE', 'code': exc.code, 'reason': str(exc), 'exit_code': 75}
            print(json.dumps(payload, ensure_ascii=True) if args.json else safe_text(f'UNVERIFIABLE: {exc}'))
            return 75
        payload = {"status": "FAILED", "code": "JOBS_ERROR", "reason": str(exc), "exit_code": 2}
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=True))
        else:
            print(f"cmw jobs: {safe_text(exc)}", file=sys.stderr)
        return 2
