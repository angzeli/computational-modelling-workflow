"""An executing stand-in for a PBS server and its four clients (#81 Phase 2).

``qsub`` really runs the submitted script, in its own session with ``PBS_JOBID``
and the output paths its directives name. Walltime and ``qdel`` send TERM and
then KILL to that session, as PBS does, and finished jobs stay in a history that
a test can expire. Faults come from ``faults.json``. No job here is real, and
nothing here can reach a PBS server: every client only touches the state directory.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import psutil

KILL_DELAY = 10  # As PBS: long enough for a payload that stops on TERM to leave its receipt.
SERVER = 'server1'


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def store(path, value):
    path = Path(path)
    temporary = path.with_name(f'.{path.name}.{os.getpid()}')
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def fail(client, text, code):
    print(f'{client}: {text}', file=sys.stderr)
    return code


def directives(script):
    values = {'l': {}}
    for line in Path(script).read_text().splitlines():
        if line.startswith('#PBS -'):
            flag, _, value = line[len('#PBS -'):].partition(' ')
            if flag == 'l':
                key, _, item = value.partition('=')
                values['l'][key] = item
            else:
                values[flag] = value
    return values


def chunks(resources):
    """The node count and per-chunk values of a `select` with equal chunks."""
    count, *items = resources['select'].split(':')
    return int(count), dict(item.split('=', 1) for item in items)


def qsub(state, faults, *arguments):
    script = arguments[-1]
    if '-f' not in arguments[:-1]:  # As PBS by default: a background process that keeps the client's output open.
        register(state, subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                         stdin=subprocess.DEVNULL, start_new_session=True).pid)
    if faults.get('qsub') == 'refuse':  # Nothing is created.
        return fail('qsub', 'Job violates queue and/or server resource limits', 188)
    if faults.get('qsub') == 'slow':
        time.sleep(1.5)
    wanted, number = directives(script), 1
    while True:
        try:
            (state / 'numbers' / str(number)).mkdir()
            break
        except FileExistsError:
            number += 1
    job_id = f'{number}.{SERVER}'
    record = {'Job_Name': wanted['N'], 'Job_Owner': load(state / 'user.json') + '@login1', 'job_state': 'Q',
              'substate': 10, 'queue': 'workq', 'server': SERVER, 'Output_Path': 'login1:' + wanted['o'],
              'Error_Path': 'login1:' + wanted['e'], 'Rerunable': 'False' if wanted['r'] == 'n' else 'True',
              'Resource_List': {**wanted['l'], 'nodect': chunks(wanted['l'])[0]}, 'qtime': 'Mon Dec 14 09:00:00 2026'}
    store(state / 'jobs' / f'{job_id}.json', {'script_text': Path(script).read_text(), 'record': record})
    subprocess.Popen([sys.executable, __file__, 'mom', str(state), job_id], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    if faults.get('qsub') == 'hang':
        time.sleep(60)
    if faults.get('qsub') == 'fail-after-accepting':
        return fail('qsub', 'End of File', 1)
    if faults.get('qsub') != 'silent':
        print(job_id)
    return 0


def known(state):
    paths = sorted((state / 'jobs').glob('*.json'), key=lambda path: int(path.name.split('.')[0]))
    return {path.name[:-len('.json')]: load(path) for path in paths}


def qselect(state, faults, *arguments):
    user, name = arguments[2], arguments[4] if len(arguments) > 3 else None
    for job_id, job in known(state).items():
        if job and user == load(state / 'user.json') and name in (None, job['record']['Job_Name']):
            print(job_id)
    return 0


def qstat(state, faults, *arguments):
    jobs, code = known(state), 0
    found = {job_id: jobs[job_id]['record'] for job_id in arguments[4:] if jobs.get(job_id)}
    for job_id in arguments[4:]:
        if job_id not in found:
            code = fail('qstat', f'Unknown Job Id {job_id}', 153)
    print(json.dumps({'timestamp': int(time.time()), 'pbs_version': '2026.1.0', 'pbs_server': SERVER, 'Jobs': found}))
    return code


def qdel(state, faults, job_id):
    with open(state / 'qdel.log', 'a') as log:
        log.write(job_id + '\n')
    if faults.get('qdel') == 'refuse':
        return fail('qdel', 'Server could not connect to MOM ' + job_id, 1)
    path = state / 'jobs' / f'{job_id}.json'
    job = load(path)
    if job is None:
        return fail('qdel', f'Unknown Job Id {job_id}', 153)
    if job['record']['job_state'] == 'F':
        return fail('qdel', f'Job has finished {job_id}', 35)
    (state / 'deleted' / job_id).touch()
    return 0


def members(session):
    found = []
    for pid in psutil.pids():
        try:
            if pid > 0 and os.getsid(pid) == session and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                found.append(pid)
        except (ProcessLookupError, PermissionError, psutil.Error):
            continue
    return found


def signal_session(session, signum):
    for pid in members(session):
        try:
            os.kill(pid, signum)
        except ProcessLookupError:
            pass


def mom(state, faults, job_id):
    """The execution side of one job: what a MOM and the server do from start to history."""
    path, deleted = state / 'jobs' / f'{job_id}.json', state / 'deleted' / job_id

    def update(**changes):
        job = load(path)
        if job is not None:  # Expired by the test; the job itself goes on.
            job['record'].update(changes)
            store(path, job)
    register(state, os.getpid())
    environment = {'PATH': '/usr/bin:/bin', 'HOME': str(state), 'PBS_JOBID': job_id,
                   **{key: os.environ[key] for key in ('LD_LIBRARY_PATH',) if key in os.environ}}
    count, chunk = chunks(load(path)['record']['Resource_List'])
    nodefile = state / 'spool' / f'{job_id}.nodes'
    nodefile.write_text(''.join(f'node{number}\n' * int(chunk['mpiprocs']) for number in range(1, count + 1)))
    environment.update(PBS_NODEFILE=str(nodefile), OMP_NUM_THREADS=chunk.get('ompthreads', chunk['ncpus']))
    while (state / 'hold').exists() and not deleted.exists():
        time.sleep(.02)
    if deleted.exists():
        update(job_state='F', substate=91, comment='Not Running: deleted and terminated')
        return 0
    job = load(path)
    record, limit = job['record'], int(job['record']['Resource_List']['walltime'].split(':')[-1])
    limit += 60 * int(job['record']['Resource_List']['walltime'].split(':')[-2])
    script = state / 'spool' / f'{job_id}.SC'
    script.write_text(job['script_text'])
    for run in range(1, 1 + faults.get('runs', 1)):
        with open(record['Output_Path'].split(':', 1)[1], 'ab') as output, \
                open(record['Error_Path'].split(':', 1)[1], 'ab') as errors:
            process = subprocess.Popen(['/bin/bash', str(script)], stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                cwd=state, start_new_session=True, env=environment)
        register(state, process.pid)
        update(job_state='R', substate=42, run_count=run, stime='Mon Dec 14 09:00:01 2026', comment='Job run at a fixture node')
        started, ended_by, killed = time.monotonic(), None, False
        while process.poll() is None:
            used = time.monotonic() - started
            if ended_by is None and (deleted.exists() or used > limit):
                ended_by = ('qdel' if deleted.exists() else 'walltime', time.monotonic())
                signal_session(process.pid, signal.SIGTERM)
            elif ended_by and not killed and time.monotonic() - ended_by[1] > faults.get('kill_delay', KILL_DELAY):
                signal_session(process.pid, signal.SIGKILL)
                killed = True
            time.sleep(.02)
        seconds = int(time.monotonic() - started)
        signal_session(process.pid, signal.SIGKILL)  # A MOM leaves nothing of the job's session behind.
        status = process.returncode if process.returncode >= 0 else 256 - process.returncode
        if ended_by:
            status = -29 if ended_by[0] == 'walltime' else status
        update(job_state='E', resources_used={'walltime': f'00:{seconds // 60:02d}:{seconds % 60:02d}', 'ncpus': 1,
                                              'cput': '00:00:00', 'mem': '1024kb', 'cpupercent': 0})
    comment = 'Job run at a fixture node' + (' and exceeded walltime' if ended_by and ended_by[0] == 'walltime' else ' and finished')
    update(job_state='F', substate=92, Exit_status=status, comment=comment)
    return 0


def register(state, pid):
    """This fixture's own processes with their birth times, for a cleanup that signals nothing else."""
    try:
        birth = psutil.Process(pid).create_time()
    except psutil.Error:
        return
    with open(state / 'processes.jsonl', 'a') as log:
        log.write(json.dumps([pid, birth]) + '\n')


class Cluster:
    """The test's side: installs the clients over stub tools and drives faults, holds and history."""

    def __init__(self, state, tools, user):
        self.state, self.tools = Path(state), Path(tools)
        for name in ('jobs', 'numbers', 'deleted', 'spool'):
            (self.state / name).mkdir(parents=True)
        store(self.state / 'user.json', user)
        self.fault()
        for client in ('qsub', 'qselect', 'qstat', 'qdel'):
            (self.tools / client).write_text('#!/bin/bash\nexec {} {} {} {} "$@"\n'.format(
                *map(json.dumps, (sys.executable, __file__, client, str(self.state)))))
            (self.tools / client).chmod(0o755)

    def fault(self, **faults):
        store(self.state / 'faults.json', faults)

    def hold(self, held=True):
        (self.state / 'hold').touch() if held else (self.state / 'hold').unlink(missing_ok=True)

    def jobs(self):
        return {job_id: job['record'] for job_id, job in known(self.state).items() if job}

    def expire(self, job_id):
        (self.state / 'jobs' / f'{job_id}.json').unlink()

    def alter(self, job_id, **changes):
        path = self.state / 'jobs' / f'{job_id}.json'
        job = load(path)
        job['record'].update(changes)
        store(path, job)

    def deletions(self):
        path = self.state / 'qdel.log'
        return path.read_text().split() if path.exists() else []

    def close(self):
        """End what this cluster started, and only processes still matching their recorded birth."""
        self.hold(False)
        path = self.state / 'processes.jsonl'
        for pid, birth in map(json.loads, path.read_text().splitlines() if path.exists() else ()):
            try:
                if psutil.Process(pid).create_time() == birth and os.getsid(pid) == pid:
                    signal_session(pid, signal.SIGKILL)
            except (psutil.Error, ProcessLookupError):
                continue


def main(tool, state, *arguments):
    state = Path(state)
    faults = load(state / 'faults.json', {})
    if tool != 'mom' and (faults.get('down') or tool in faults.get('unavailable', ())):
        return fail(tool, 'cannot connect to server server1 (errno=111)', 111)
    return {'qsub': qsub, 'qselect': qselect, 'qstat': qstat, 'qdel': qdel, 'mom': mom}[tool](state, faults, *arguments)


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:]))
