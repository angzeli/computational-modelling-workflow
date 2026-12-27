"""Report whether one commit has passed a full main or nightly CI run.

A run's own conclusion is not enough. GitHub marks a run red when no hosted
runner was ever assigned, and green when a nightly skipped every suite. This
reads the jobs instead. Read-only; the `gh` command supplies API access.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

WORKFLOW = 'python-package.yml'
# Every job of a full run, by displayed name. A test compares it with the workflow.
FULL_RUN_JOBS = (
    'Select CI tiers and check docs',
    'Lint and publication hygiene',
    'Tests / ubuntu-24.04 / Python 3.11',
    'Tests / macos-15 / Python 3.14',
    'Full ownership matrix / ubuntu-24.04 / Python 3.11',
    'Full ownership matrix / macos-15 / Python 3.14',
    'Installed artifacts / ubuntu-24.04 / all',
    'Installed artifacts / macos-15 / all',
)
EXIT_CODES = {'QUALIFIED': 0, 'FAILED': 1, 'PENDING': 75, 'NO_RUNNER': 75, 'NOT_RUN': 75}


def job_verdict(job):
    if job is None or job['conclusion'] == 'skipped':
        return 'NOT_RUN'
    if job['status'] != 'completed':
        return 'PENDING'
    if job['conclusion'] == 'success':
        return 'QUALIFIED'
    # A job that hit its time limit is also "cancelled", but it had a runner.
    if job['conclusion'] == 'cancelled' and not job['runner_id'] and not job['steps']:
        return 'NO_RUNNER'
    return 'FAILED'


def run_verdict(jobs):
    """Return the run's verdict and each job's; an absent or extra job counts."""
    found = {job['name']: job for job in jobs}
    each = {name: job_verdict(found.get(name)) for name in (*FULL_RUN_JOBS, *found)}
    for verdict in ('FAILED', 'PENDING', 'NO_RUNNER', 'NOT_RUN'):
        if verdict in each.values():
            return verdict, each
    return 'QUALIFIED', each


def commit_verdict(verdicts):
    """One fully green run qualifies a commit; partial runs are never combined."""
    for verdict in ('QUALIFIED', 'FAILED', 'PENDING', 'NO_RUNNER'):
        if verdict in verdicts:
            return verdict
    return 'NOT_RUN'


def api(path, key):
    """Return the entries under key from every page; skipped nightlies add up."""
    result = subprocess.run(['gh', 'api', '--paginate', '--slurp', 'repos/{owner}/{repo}/actions/' + path],
                            check=True, capture_output=True, text=True, timeout=60)
    return [entry for page in json.loads(result.stdout) for entry in page[key]]


def main_runs(sha):
    """Push and nightly runs of this commit on main, oldest first."""
    runs = api(f'workflows/{WORKFLOW}/runs?head_sha={sha}&branch=main&per_page=100', 'workflow_runs')
    return [run for run in reversed(runs) if run['event'] in {'push', 'schedule'}]


def run_jobs(run):
    return api(f'runs/{run["id"]}/jobs?per_page=100', 'jobs')


def nightly(sha):
    """Tell the workflow whether to skip. Any lookup problem runs the full nightly."""
    green = None
    try:
        green = next((run for run in main_runs(sha) if run['conclusion'] == 'success'
                      and run_verdict(run_jobs(run))[0] == 'QUALIFIED'), None)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(f'::warning title=Full nightly::Earlier runs could not be read ({type(error).__name__})')
    if green:
        print(f'::notice title=Nightly skipped::{sha} already passed the full run {green["html_url"]}')
    if output := os.environ.get('GITHUB_OUTPUT'):
        with open(output, 'a') as handle:
            handle.write(f'qualified={"true" if green else "false"}\n')
    return 0


def report(sha):
    rows = [(run, *run_verdict(run_jobs(run))) for run in main_runs(sha)]
    verdict = commit_verdict([row[1] for row in rows])
    print(verdict, sha)
    for run, outcome, each in rows:
        print(f'  {run["created_at"]}  {run["event"]:<8}  {outcome:<9}  {run["html_url"]}')
        if outcome not in {'QUALIFIED', 'NOT_RUN'}:
            for name, result in each.items():
                if result != 'QUALIFIED':
                    print(f'      {result:<9}  {name}')
    return EXIT_CODES[verdict]


def main():
    parser = argparse.ArgumentParser(
        description='Report whether a commit has passed a full main or nightly CI run.',
        epilog='Exit codes: 0 QUALIFIED; 1 FAILED; 75 PENDING, NO_RUNNER or NOT_RUN; 2 lookup error.')
    parser.add_argument('commit')
    parser.add_argument('--nightly', action='store_true', help='for the scheduled workflow: write qualified=true|false')
    args = parser.parse_args()
    if args.nightly:
        return nightly(args.commit)
    try:
        sha = subprocess.run(['git', 'rev-parse', '--verify', '--end-of-options', args.commit + '^{commit}'],
                             check=True, capture_output=True, text=True).stdout.strip()
        return report(sha)
    except subprocess.CalledProcessError as error:
        print(error.stderr.strip(), file=sys.stderr)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
