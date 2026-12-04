#!/usr/bin/env python3
"""Reconcile bot updates after CI; never execute or check out pull-request code."""
import argparse
import base64
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import time
import zipfile


spec = importlib.util.spec_from_file_location('dependency_policy', Path(__file__).with_name('dependency-policy.py'))
policy_engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy_engine)
source_spec = importlib.util.spec_from_file_location('_dependency_source_config', Path(__file__).with_name('source_config.py'))
source_config = importlib.util.module_from_spec(source_spec)
source_spec.loader.exec_module(source_config)
SHA = re.compile(r'[a-f0-9]{40}')
WORKFLOW = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml')
MAX_BYTES = 1024 * 1024
# GitHub computes mergeability lazily; the first read after main moves is often null.
MERGEABLE_RETRY_DELAYS = (2, 4, 8)
sleep = time.sleep


class UnsignedDependabotCommit(ValueError):
    """An unsigned bot commit needs review before it can proceed."""


def api(path, method='GET', body=None, binary=False):
    command = ['gh', 'api', '--method', method, '-H', 'Accept: application/vnd.github+json', path]
    if body is not None:
        command += ['--input', '-']
    result = subprocess.run(command, input=json.dumps(body).encode() if body is not None else None,
                            capture_output=True, timeout=60)
    if result.returncode:
        # gh's useful HTTP diagnosis was previously swallowed by CalledProcessError.
        raise ValueError(f'GitHub API {method} failed: {result.stderr.decode()[:500]}')
    if len(result.stdout) > 8 * MAX_BYTES:
        raise ValueError('GitHub response exceeds the byte limit')
    return result.stdout if binary else json.loads(result.stdout) if result.stdout.strip() else None


def pages(path, key=None):
    rows = []
    for page in range(1, 11):
        result = api(f'{path}{"&" if "?" in path else "?"}per_page=100&page={page}')
        chunk = result[key] if key else result
        if not isinstance(chunk, list):
            raise ValueError('invalid paginated response')
        rows.extend(chunk)
        if len(chunk) < 100:
            return rows
    raise ValueError('pagination exceeds its reviewed limit')


def contents(repo, ref, path):
    value = api(f'repos/{repo}/contents/{path}?ref={ref}')
    if value.get('type') != 'file' or value.get('encoding') != 'base64':
        raise ValueError('policy must be a regular Git file')
    raw = base64.b64decode(value['content'], validate=False)
    if len(raw) > MAX_BYTES:
        raise ValueError('policy exceeds its byte limit')
    return source_config.loads(raw, maximum=MAX_BYTES)


def validate_policy(value):
    common = {'version', 'mode', 'ci_workflow', 'required_checks', 'max_group_size',
              'managed_dependencies', 'sensitive_dependencies'}
    if not isinstance(value, dict) or value.get('version') not in {1, 2}:
        raise ValueError('complete dependency policy v1 or v2 required')
    keys = common | {'dispatch_workflow'}
    if value['version'] == 1:
        keys.add('integration_job')
    if set(value) != keys:
        raise ValueError('complete versioned dependency policy required')
    if value['mode'] not in ('auto', 'review', 'merge-on-green') or not WORKFLOW.fullmatch(value['ci_workflow']):
        raise ValueError('invalid dependency mode or workflow')
    if value['version'] == 1:
        if not WORKFLOW.fullmatch(value['dispatch_workflow']):
            raise ValueError('explicit merged-main workflow required')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*', value['integration_job']):
            raise ValueError('explicit integration job required')
    elif value['ci_workflow'] != 'build-and-test.yml' or value['dispatch_workflow'] not in {'build-and-test.yml', 'deploy.yml'}:
        raise ValueError('native dependency merges require full PR CI and an exact main workflow')
    checks = value['required_checks']
    if not isinstance(checks, list) or not checks or len(set(checks)) != len(checks) or not all(isinstance(c, str) and c for c in checks):
        raise ValueError('nonempty unique required checks required')
    if type(value['max_group_size']) is not int or not 1 <= value['max_group_size'] <= 20:
        raise ValueError('invalid group size')
    for key in ('managed_dependencies', 'sensitive_dependencies'):
        if not isinstance(value[key], list) or not all(isinstance(p, str) and p for p in value[key]):
            raise ValueError('dependency patterns must be nonempty strings')
    return value


def metadata(commits, head):
    # Added maintainer commits invalidate auto-merge, even if the PR author is a bot.
    if len(commits) != 1 or commits[0].get('sha') != head:
        raise ValueError('automatic updates require one unchanged bot commit')
    commit = commits[0]
    verification = commit['commit'].get('verification', {})
    if commit.get('author', {}).get('login') != 'dependabot[bot]':
        raise ValueError('verified Dependabot commit required')
    if verification.get('verified') is False and verification.get('reason') == 'unsigned':
        raise UnsignedDependabotCommit('unsigned Dependabot commit requires review')
    if verification.get('verified') is not True or verification.get('reason') != 'valid':
        raise ValueError('verified Dependabot commit required')
    message = commit['commit']['message']
    if len(message) > 65536:
        raise ValueError('bot metadata exceeds its byte limit')
    blocks = re.findall(r'^---\s*\n(updated-dependencies:\n.*?)(?:^\.\.\.\s*$)', message, re.M | re.S)
    if len(blocks) != 1:
        raise ValueError('one signed dependency metadata block required')
    result = subprocess.run([os.environ['TOOLS_OPERATOR_EXECUTABLE'], 'metadata'],
        input=blocks[0].encode(), capture_output=True, timeout=10)
    if result.returncode or len(result.stdout)>65536:
        raise ValueError('dependency metadata parser refused the signed block')
    value=json.loads(result.stdout)
    if not isinstance(value,dict) or set(value) != {'updated-dependencies'} or not isinstance(value['updated-dependencies'],list):
        raise ValueError('invalid dependency metadata parser response')
    return value['updated-dependencies']


def integration(repo, head, base, run, policy):
    artifacts = pages(f"repos/{repo}/actions/runs/{run['id']}/artifacts", 'artifacts')
    name = f"fleet-integration-{run['id']}-{run['run_attempt']}"
    matches = [a for a in artifacts if a.get('name') == name]
    if len(matches) != 1 or matches[0].get('expired') or not 0 < matches[0].get('size_in_bytes', 0) <= MAX_BYTES:
        raise ValueError('current CI integration receipt missing, expired or ambiguous')
    raw = api(f"repos/{repo}/actions/artifacts/{matches[0]['id']}/zip", binary=True)
    if len(raw) > MAX_BYTES:
        raise ValueError('integration archive exceeds its byte limit')
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != 1 or entries[0].filename != 'fleet-integration.json' or entries[0].file_size > MAX_BYTES:
            raise ValueError('unexpected integration archive contents')
        receipt = json.loads(archive.read(entries[0]))
    if (receipt.get('version') != 1 or receipt.get('repository') != repo
            or receipt.get('run_id') != run['id'] or receipt.get('attempt') != run['run_attempt']
            or receipt.get('job') != policy['integration_job'] or receipt.get('head') != head
            or not SHA.fullmatch(receipt.get('commit', '')) or not SHA.fullmatch(receipt.get('tree', ''))):
        raise ValueError('integration receipt does not match this CI attempt')
    if receipt.get('base') != base:
        # Behind main is acceptable: GitHub's conflict check plus green CI decide,
        # and the merged-main workflow tests the real merged result.
        return {**receipt, 'behind': True}
    commit = api(f"repos/{repo}/git/commits/{receipt['commit']}")
    if ([p.get('sha') for p in commit.get('parents', [])] != [base, head]
            or commit.get('tree', {}).get('sha') != receipt['tree']):
        raise ValueError('integration receipt differs from immutable Git objects')
    return receipt


def ci_evidence(repo, head, base, policy):
    workflow = api(f"repos/{repo}/actions/workflows/{policy['ci_workflow']}")
    runs = pages(f"repos/{repo}/actions/workflows/{workflow['id']}/runs?event=pull_request&head_sha={head}", 'workflow_runs')
    matching = [r for r in runs if r.get('head_sha') == head and r.get('event') == 'pull_request'
                and r.get('workflow_id') == workflow['id'] and r.get('path') == '.github/workflows/'+policy['ci_workflow']
                and r.get('repository', {}).get('full_name', '').lower() == repo.lower()
                and r.get('head_repository', {}).get('full_name', '').lower() == repo.lower()]
    if not matching:
        return 'waiting', 'required CI has not run', None
    run = max(matching, key=lambda r: r['id'])
    if run['status'] != 'completed':
        return 'waiting', 'required CI is still running', None
    if run['conclusion'] != 'success':
        return 'blocked', 'required CI failed', None
    jobs = pages(f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", 'jobs')
    for name in policy['required_checks']:
        matches = [j for j in jobs if j.get('name') == name]
        if (len(matches) != 1 or matches[0].get('conclusion') != 'success'
                or matches[0].get('status') != 'completed' or matches[0].get('head_sha') != head
                or matches[0].get('run_attempt') != run['run_attempt']):
            raise ValueError('required CI job is missing, skipped or ambiguous: '+name)
    # Failed auxiliary checks also block merging. Only this policy workflow is
    # excluded by authenticated workflow identity, never by a check-name prefix.
    checks = pages(f'repos/{repo}/commits/{head}/check-runs?filter=latest', 'check_runs')
    authenticated = {}
    for check in checks:
        if check.get('head_sha') != head:
            raise ValueError('check belongs to a different head')
        url = check.get('details_url', '')
        match = re.fullmatch(re.escape(f'https://github.com/{repo}/actions/runs/')+r'(\d+)/job/\d+', url)
        if match and check.get('app', {}).get('id') == 15368:
            number = int(match[1])
            if number not in authenticated:
                authenticated[number] = api(f'repos/{repo}/actions/runs/{number}')
            producer = authenticated[number]
            if (producer.get('head_sha') == head and producer.get('path') in
                    ('.github/workflows/dependency-policy.yml', '.github/workflows/dependabot.yml')):
                continue
        if check.get('status') != 'completed':
            return 'waiting', 'additional checks are still running', None
        if check.get('conclusion') not in ('success', 'skipped'):
            return 'blocked', 'an additional check failed', None
    statuses = pages(f'repos/{repo}/commits/{head}/statuses')
    latest = {}
    for status in statuses:
        latest.setdefault(status['context'], status)
    if any(s['state'] not in ('success', 'pending') for s in latest.values()):
        return 'blocked', 'an external status failed', None
    if any(s['state'] != 'success' for s in latest.values()):
        return 'waiting', 'an external status is pending', None
    if policy['version'] == 2:
        comparison = api(f'repos/{repo}/compare/{base}...{head}')
        behind = (comparison.get('status') != 'ahead'
                  or comparison.get('merge_base_commit', {}).get('sha') != base)
        tree = api(f'repos/{repo}/git/commits/{head}').get('tree', {}).get('sha', '')
        if not SHA.fullmatch(tree):
            raise ValueError('PR head must identify one immutable tree')
        return 'ready', 'complete current PR checks passed', {'tree': tree, 'behind': behind}
    receipt = integration(repo, head, base, run, policy)
    return 'ready', 'all required checks and current-base integration passed', receipt


PIN = re.compile(r'(\s*(?:-\s*)?uses:\s*nicodes/tools/[A-Za-z0-9_./-]+@)([a-f0-9]{40})(\s*#.*)?')


def pin_only(file):
    """True when the patch only moves nicodes/tools pins to commits on tools main."""
    patch = file.get('patch')
    if not isinstance(patch, str) or not patch or file.get('status') not in (None, 'modified'):
        return False
    removed, added = [], []
    for line in patch.split('\n'):
        if line.startswith('@@') or line.startswith(' ') or line.startswith('\\') or not line:
            continue
        if line[0] == '-':
            removed.append(line[1:])
        elif line[0] == '+':
            added.append(line[1:])
        else:
            return False
    if not removed or len(removed) != len(added):
        return False
    shas = set()
    for old, new in zip(removed, added):
        old, new = PIN.fullmatch(old.rstrip()), PIN.fullmatch(new.rstrip())
        if not old or not new or old[1] != new[1]:
            return False
        shas.add(new[2])
    for sha in shas:
        try:
            status = api(f'repos/nicodes/tools/compare/{sha}...main').get('status')
        except ValueError:
            return False
        if status not in ('ahead', 'identical'):
            return False
    return True


def inspect(repo, number, base, policy, apply=False):
    pull = api(f'repos/{repo}/pulls/{number}')
    head = pull['head']['sha']
    result = {'pull_request': number, 'head': head}
    if (pull.get('state') != 'open' or pull.get('draft') or pull['user']['login'] != 'dependabot[bot]'
            or pull['base']['ref'] != 'main' or pull['head']['repo']['full_name'].lower() != repo.lower()):
        return {**result, 'state': 'excluded', 'reason': 'not an open same-repository Dependabot update to main'}
    if policy['mode'] == 'review':
        return {**result, 'state': 'review', 'reason': 'shared-library updates require an agent review'}
    commits = pages(f'repos/{repo}/pulls/{number}/commits')
    try:
        updates = metadata(commits, head)
    except UnsignedDependabotCommit as error:
        return {**result, 'state': 'review', 'reason': str(error)}
    if policy['mode'] == 'auto':
        reason = policy_engine.review_reason(updates, policy['max_group_size'], policy['managed_dependencies'], policy['sensitive_dependencies'])
        if reason:
            return {**result, 'state': 'review', 'reason': reason}
    files = pages(f'repos/{repo}/pulls/{number}/files')
    native = policy['version'] == 2
    if not files or any(f['filename'] in ('.github/dependency-policy.toml', '.github/workflows/dependabot.yml', 'cookbook.toml', 'Makefile', 'mise.toml', '.mise.toml') for f in files):
        return {**result, 'state': 'review', 'reason': 'merge policy changes require review'}
    if any(f['filename'] == '.github/workflows/dependency-policy.yml' and not pin_only(f) for f in files):
        return {**result, 'state': 'review', 'reason': 'merge policy changes require review'}
    if native and any(f['filename'] == '.github/workflows/' + policy['ci_workflow'] and not pin_only(f) for f in files):
        return {**result, 'state': 'review', 'reason': 'changes to required PR checks require review'}
    for delay in MERGEABLE_RETRY_DELAYS:
        if pull.get('mergeable') is not None:
            break
        sleep(delay)
        pull = api(f'repos/{repo}/pulls/{number}')
        if pull['head']['sha'] != head:
            return {**result, 'state': 'stale', 'reason': 'head moved while waiting for mergeability'}
        if pull.get('state') != 'open' or pull.get('draft'):
            return {**result, 'state': 'excluded', 'reason': 'not an open same-repository Dependabot update to main'}
    if pull.get('mergeable_state') == 'dirty' or pull.get('mergeable') is False:
        return {**result, 'state': 'blocked', 'reason': 'merge conflict requires a bot rebase'}
    if pull.get('mergeable') is None:
        return {**result, 'state': 'waiting', 'reason': 'GitHub has not computed mergeability yet'}
    state, reason, receipt = ci_evidence(repo, head, base, policy)
    result.update(state=state, reason=reason)
    if state != 'ready' or not apply:
        return result
    # Probe the explicitly declared dispatch before an irreversible merge.
    target = api(f"repos/{repo}/actions/workflows/{policy['dispatch_workflow']}")
    if (target.get('state') != 'active'
            or (native and (target.get('path') != '.github/workflows/' + policy['dispatch_workflow']
                            or type(target.get('id')) is not int or target['id'] <= 0))):
        raise ValueError('merged-main workflow is not active')
    fresh = api(f'repos/{repo}/pulls/{number}')
    if (fresh['head']['sha'] != head or fresh['state'] != 'open' or fresh.get('draft')
            or api(f'repos/{repo}/git/ref/heads/main')['object']['sha'] != base):
        return {**result, 'state': 'stale', 'reason': 'head or base moved before merge'}
    method = 'squash' if native else 'merge'
    merged = api(f'repos/{repo}/pulls/{number}/merge', 'PUT', {'sha': head, 'merge_method': method})
    if merged.get('merged') is not True or not SHA.fullmatch(merged.get('sha', '')):
        raise ValueError('GitHub did not confirm the exact-head merge')
    commit = api(f"repos/{repo}/git/commits/{merged['sha']}")
    parents = [base] if native else [base, head]
    # A PR behind main cannot reproduce the tested tree; the main workflow tests
    # the real merged result. Parents still prove base plus this exact head.
    if ([p.get('sha') for p in commit.get('parents', [])] != parents
            or (not receipt.get('behind') and commit.get('tree', {}).get('sha') != receipt['tree'])):
        raise ValueError('merged tree differs from tested integration; deployment refused')
    if api(f'repos/{repo}/git/ref/heads/main')['object']['sha'] != merged['sha']:
        raise ValueError('main moved after merge; verify the newer main deployment')
    # Retain the merged identity even if dispatch fails; a red policy run must
    # distinguish a deployment failure from an unmerged pull request.
    dispatch = {'ref': 'main'}
    if native:
        dispatch['inputs'] = {'source': merged['sha']}
    errors = []
    for _ in range(3):
        try:
            if api(f'repos/{repo}/git/ref/heads/main')['object']['sha'] != merged['sha']:
                raise ValueError('main advanced; review the newer main deployment')
            api(f"repos/{repo}/actions/workflows/{target['id']}/dispatches", 'POST', dispatch)
            break
        except ValueError as error:
            errors.append(str(error))
    else:
        return {**result, 'state': 'delivery-error', 'reason': errors[-1], 'merge_commit': merged['sha'],
                'dispatch_workflow': policy['dispatch_workflow']}
    return {**result, 'state': 'merged', 'reason': 'tested integration merged; main workflow dispatched',
            'merge_commit': merged['sha'], 'dispatch_workflow': policy['dispatch_workflow']}



def candidates(repo, event, name, policy):
    if name == 'pull_request_target':
        return [event['pull_request']['number']]
    if name == 'workflow_run':
        # Event data selects a lookup only; authenticated API evidence decides.
        run = api(f"repos/{repo}/actions/runs/{int(event['workflow_run']['id'])}")
        if (run.get('path') != '.github/workflows/'+policy['ci_workflow'] or run.get('event') != 'pull_request'
                or run.get('status') != 'completed'):
            return []
        return [p['number'] for p in run.get('pull_requests', [])]
    if name not in ('workflow_dispatch', 'schedule'):
        raise ValueError('unsupported dependency event')
    return [p['number'] for p in pages(f'repos/{repo}/pulls?state=open&base=main')
            if p['user']['login'] == 'dependabot[bot]' and not p.get('draft')][:20]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--pr', type=int, help='inspect one PR without modifying it; --apply required to merge')
    parser.add_argument('--output', type=Path, default=Path('dependency-report.json'))
    args = parser.parse_args()
    repo = os.environ['GITHUB_REPOSITORY']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
        raise ValueError('invalid repository identity')
    base = api(f'repos/{repo}/git/ref/heads/main')['object']['sha']
    if not SHA.fullmatch(base):
        raise ValueError('invalid main identity')
    policy = validate_policy(contents(repo, base, '.github/dependency-policy.toml'))
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()) if not args.pr else {}
    numbers = [args.pr] if args.pr else candidates(repo, event, os.environ['GITHUB_EVENT_NAME'], policy)
    rows = []
    for number in numbers:
        try:
            row = inspect(repo, number, base, policy, args.apply)
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
            row = {'pull_request': number, 'state': 'error', 'reason': str(error)[:1000]}
        rows.append(row)
        print(json.dumps(row), flush=True)
        if row['state'] in ('merged', 'delivery-error'):
            # Main moved by our own merge; later PRs are inspected against the new main.
            base = api(f'repos/{repo}/git/ref/heads/main')['object']['sha']
            if not SHA.fullmatch(base):
                raise ValueError('invalid main identity')
    report = {'version': 1, 'repository': repo, 'base': base,
              'observed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'pull_requests': rows}
    write_report(args.output, report)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as summary:
            summary.write('Dependency decisions (review is a normal outcome):\n\n```json\n'+json.dumps(rows, indent=2)+'\n```\n')
    if any(r['state'] in ('error', 'delivery-error') for r in rows):
        raise SystemExit(1)


def write_report(path, value):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        output.write(json.dumps(value, indent=2)+'\n')


if __name__ == '__main__':
    main()
