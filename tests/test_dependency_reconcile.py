"""Dependency merge authority: real signed-metadata parsing and negative controls."""
import base64
import copy
import importlib.util
import io
import os
import subprocess
import tempfile
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import zipfile



spec = importlib.util.spec_from_file_location('reconcile', Path(__file__).resolve().parents[1]/'helpers/dependency-reconcile.py')
reconcile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reconcile)


def setUpModule():
    global _directory, _environment
    _directory = tempfile.TemporaryDirectory()
    executable = str(Path(_directory.name)/'tools-operator')
    source = Path(__file__).resolve().parents[1]
    subprocess.run(['cargo', 'build', '--locked', '-p', 'tools-operator'], cwd=source, check=True, capture_output=True, timeout=120)
    import shutil
    target = Path(os.environ.get('CARGO_TARGET_DIR', source/'target')).resolve()
    shutil.copyfile(target/'debug/tools-operator', executable)
    Path(executable).chmod(0o700)
    _environment = patch.dict(os.environ, {'TOOLS_OPERATOR_EXECUTABLE':executable})
    _environment.start()


def tearDownModule():
    _environment.stop()
    _directory.cleanup()


class DependencyGroups(unittest.TestCase):
    def test_report_creation_preserves_existing_files_and_refuses_links(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory)/'report.json'
            reconcile.write_report(report, {'version': 1})
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                reconcile.write_report(report, {'version': 2})
            self.assertEqual(json.loads(report.read_text()), {'version': 1})
            link = Path(directory)/'link.json'
            link.symlink_to(report)
            with self.assertRaises(FileExistsError):
                reconcile.write_report(link, {'version': 3})

    def setUp(self):
        self.updates = [{'dependency-name': 'example', 'dependency-version': '1.2.3', 'update-type': 'version-update:semver-patch'},
                        {'dependency-name': 'another', 'dependency-version': '2.4.0', 'update-type': 'version-update:semver-minor'}]

    def test_every_member_is_checked(self):
        judge = reconcile.policy_engine.review_reason
        self.assertIsNone(judge(self.updates))
        for change in ({'dependency-name': '@noble/curves'}, {'dependency-version': '0.4.0'},
                       {'update-type': 'version-update:semver-major'}, {'dependency-version': '2.4.0-rc.1'},
                       {'dependency-version': 'sha256:abcd'}, {'dependency-name': 'example'}):
            with self.subTest(change=change):
                updates = copy.deepcopy(self.updates)
                updates[1].update(change)
                self.assertIsNotNone(judge(updates))
        self.assertIsNotNone(judge(self.updates, maximum=1))
        self.assertIsNotNone(judge(self.updates, managed=['anoth*']))
        self.assertIsNotNone(judge(self.updates, sensitive=['anoth*']))
        for invalid in ([], {}, [None], [{'dependency-name': 'missing-version'}]):
            self.assertIsNotNone(judge(invalid))

    def commit(self, block=None):
        return {'sha': 'a'*40, 'author': {'login': 'dependabot[bot]'}, 'commit': {
            'verification': {'verified': True, 'reason': 'valid'},
            'message': 'Update dependencies\n\n---\n'+(block or 'updated-dependencies:\n- dependency-name: example\n  dependency-version: 1.2.3\n  update-type: version-update:semver-patch\n')+'...\n'}}

    def test_only_unchanged_verified_bot_metadata_is_admitted(self):
        commit = self.commit()
        self.assertEqual(reconcile.metadata([commit], 'a'*40)[0]['dependency-name'], 'example')
        for change in ({'author': {'login': 'maintainer'}}, {'sha': 'b'*40}):
            value = copy.deepcopy(commit); value.update(change)
            with self.assertRaises(ValueError): reconcile.metadata([value], 'a'*40)
        value = copy.deepcopy(commit); value['commit']['verification']['verified'] = False
        with self.assertRaises(ValueError): reconcile.metadata([value], 'a'*40)
        with self.assertRaises(ValueError): reconcile.metadata([commit, commit], 'a'*40)
        for block in ('updated-dependencies: &a [*a]\n', 'updated-dependencies: []\nupdated-dependencies: []\n', 'extra: data\n'):
            with self.subTest(block=block), self.assertRaises(ValueError):
                reconcile.metadata([self.commit(block)], 'a'*40)


class MergeBoundaries(unittest.TestCase):
    def setUp(self):
        self.policy = {'version': 1, 'mode': 'auto', 'ci_workflow': 'build-and-test.yml', 'required_checks': ['Test', 'Build'],
                       'integration_job': 'test', 'dispatch_workflow': 'deploy.yml', 'max_group_size': 10,
                       'managed_dependencies': [], 'sensitive_dependencies': []}
        self.repo, self.head, self.base, self.merged = 'example/widget', 'a'*40, 'b'*40, 'c'*40
        self.pull = {'state': 'open', 'draft': False, 'user': {'login': 'dependabot[bot]'},
                     'base': {'ref': 'main'}, 'head': {'sha': self.head, 'repo': {'full_name': self.repo}}, 'mergeable': True}
        self.receipt = {'tree': 'd'*40}
        self.commit = {'parents': [{'sha': self.base}, {'sha': self.head}], 'tree': {'sha': self.receipt['tree']}}

    def test_policy_fails_closed(self):
        self.assertEqual(reconcile.validate_policy(self.policy), self.policy)
        for key, value in (('required_checks', []), ('max_group_size', 21), ('ci_workflow', '../build-and-test.yml'),
                           ('integration_job', 'test;true'), ('dispatch_workflow', ''), ('managed_dependencies', 'all')):
            policy = copy.deepcopy(self.policy); policy[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError): reconcile.validate_policy(policy)

    def run_merge(self, responses, state='ready', apply=True):
        with patch.object(reconcile, 'api', side_effect=responses) as api, \
                patch.object(reconcile, 'pages', side_effect=[[DependencyGroups().commit()], [{'filename': 'bun.lock'}]]), \
                patch.object(reconcile, 'ci_evidence', return_value=(state, 'fixture decision', self.receipt)):
            result = reconcile.inspect(self.repo, 7, self.base, self.policy, apply)
        return result, api

    def test_ready_head_merges_only_the_tested_tree_and_dispatches(self):
        result, api = self.run_merge([self.pull, {'id': 9, 'state': 'active'}, self.pull,
                                     {'object': {'sha': self.base}}, {'merged': True, 'sha': self.merged},
                                     self.commit, {'object': {'sha': self.merged}}, {'object': {'sha': self.merged}}, None])
        self.assertEqual(result['state'], 'merged')
        self.assertEqual(api.call_args_list[4].args, (f'repos/{self.repo}/pulls/7/merge', 'PUT', {'sha': self.head, 'merge_method': 'merge'}))
        self.assertEqual(api.call_args_list[-1].args, (f'repos/{self.repo}/actions/workflows/9/dispatches', 'POST', {'ref': 'main'}))

    def test_mergeability_is_refetched_until_computed(self):
        unknown = {**self.pull, 'mergeable': None, 'mergeable_state': 'unknown'}
        with patch.object(reconcile, 'sleep') as sleep:
            result, api = self.run_merge([unknown, unknown, self.pull], apply=False)
        self.assertEqual(result['state'], 'ready')
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4])
        self.assertEqual(api.call_count, 3)

    def test_mergeability_that_never_resolves_waits_without_real_sleep(self):
        unknown = {**self.pull, 'mergeable': None, 'mergeable_state': 'unknown'}
        with patch.object(reconcile, 'sleep') as sleep:
            result, api = self.run_merge([unknown] * 4, apply=False)
        self.assertEqual(result['state'], 'waiting')
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4, 8])
        self.assertEqual(api.call_count, 4)

    def run_main(self, rows, refs):
        """Run main() over PRs 7, 8, ... with inspect stubbed; returns (calls, report rows)."""
        calls = []
        def fake_inspect(repo, number, base, policy, apply):
            calls.append((number, base))
            return rows[number]
        responses = [{'object': {'sha': r}} for r in refs]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)/'report.json'
            environment = {'GITHUB_REPOSITORY': self.repo, 'GITHUB_EVENT_PATH': str(Path(directory)/'e.json'),
                           'GITHUB_EVENT_NAME': 'schedule'}
            Path(environment['GITHUB_EVENT_PATH']).write_text('{}')
            with patch.dict(os.environ, environment), \
                    patch('sys.argv', ['reconcile', '--apply', '--output', str(output)]), \
                    patch.object(reconcile, 'api', side_effect=responses), \
                    patch.object(reconcile, 'contents', return_value=self.policy), \
                    patch.object(reconcile, 'candidates', return_value=list(rows)), \
                    patch.object(reconcile, 'inspect', side_effect=fake_inspect), \
                    patch('builtins.print'):
                reconcile.main()
            return calls, json.loads(output.read_text())['pull_requests']

    def test_queue_drains_through_consecutive_merges_on_refreshed_base(self):
        second = 'd'*40
        rows = {7: {'pull_request': 7, 'state': 'merged'}, 8: {'pull_request': 8, 'state': 'merged'}}
        calls, report = self.run_main(rows, [self.base, self.merged, second])
        self.assertEqual(calls, [(7, self.base), (8, self.merged)])
        self.assertEqual([r['pull_request'] for r in report], [7, 8])

    def test_loop_continues_after_merge_and_records_blocked_and_review(self):
        rows = {7: {'pull_request': 7, 'state': 'merged'}, 8: {'pull_request': 8, 'state': 'blocked'},
                9: {'pull_request': 9, 'state': 'review'}}
        calls, report = self.run_main(rows, [self.base, self.merged])
        self.assertEqual(calls, [(7, self.base), (8, self.merged), (9, self.merged)])
        self.assertEqual([r['state'] for r in report], ['merged', 'blocked', 'review'])

    def test_waiting_failed_stale_and_read_only_never_mutate(self):
        for state in ('waiting', 'blocked', 'stale', 'ready'):
            with self.subTest(state=state):
                result, api = self.run_merge([self.pull], state, apply=False)
                self.assertEqual(result['state'], state)
                self.assertEqual(api.call_count, 1)

    def test_moved_head_or_base_never_merges(self):
        for fresh, base in (({**self.pull, 'head': {'sha': 'e'*40}}, self.base), (self.pull, 'e'*40)):
            result, api = self.run_merge([self.pull, {'id': 9, 'state': 'active'}, fresh, {'object': {'sha': base}}])
            self.assertEqual(result['state'], 'stale')
            self.assertFalse(any(len(c.args) > 1 for c in api.call_args_list))

    def test_wrong_merged_tree_never_dispatches(self):
        commit = copy.deepcopy(self.commit); commit['tree']['sha'] = 'e'*40
        with self.assertRaisesRegex(ValueError, 'deployment refused'):
            self.run_merge([self.pull, {'id': 9, 'state': 'active'}, self.pull, {'object': {'sha': self.base}},
                            {'merged': True, 'sha': self.merged}, commit])

    def test_behind_base_receipt_is_accepted_and_merge_checks_parents_only(self):
        behind = {'tree': 'd'*40, 'behind': True}
        commit = {'parents': [{'sha': self.base}, {'sha': self.head}], 'tree': {'sha': 'e'*40}}
        with patch.object(reconcile, 'api', side_effect=[self.pull, {'id': 9, 'state': 'active'}, self.pull,
                {'object': {'sha': self.base}}, {'merged': True, 'sha': self.merged}, commit,
                {'object': {'sha': self.merged}}, {'object': {'sha': self.merged}}, None]), \
                patch.object(reconcile, 'pages', side_effect=[[DependencyGroups().commit()], [{'filename': 'bun.lock'}]]), \
                patch.object(reconcile, 'ci_evidence', return_value=('ready', 'fixture', behind)):
            self.assertEqual(reconcile.inspect(self.repo, 7, self.base, self.policy, True)['state'], 'merged')

    def test_integration_receipt_for_older_base_is_valid_but_flagged(self):
        run = {'id': 5, 'run_attempt': 1}
        receipt = {'version': 1, 'repository': self.repo, 'run_id': 5, 'attempt': 1, 'job': 'test',
                   'head': self.head, 'base': 'e'*40, 'commit': 'f'*40, 'tree': 'd'*40}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as archive:
            archive.writestr('fleet-integration.json', json.dumps(receipt))
        artifacts = [{'name': 'fleet-integration-5-1', 'id': 8, 'expired': False, 'size_in_bytes': 10}]
        with patch.object(reconcile, 'pages', return_value=artifacts), \
                patch.object(reconcile, 'api', return_value=buffer.getvalue()) as api:
            self.assertEqual(reconcile.integration(self.repo, self.head, self.base, run, self.policy), {**receipt, 'behind': True})
            self.assertEqual(api.call_count, 1)
            with self.assertRaises(ValueError):
                reconcile.integration(self.repo, 'e'*40, self.base, run, self.policy)

    def test_event_names_do_not_grant_merge_authority(self):
        with patch.object(reconcile, 'api', return_value={'path': '.github/workflows/other.yml', 'event': 'pull_request', 'status': 'completed'}) as api:
            self.assertEqual(reconcile.candidates(self.repo, {'workflow_run': {'id': 123}}, 'workflow_run', self.policy), [])
        with self.assertRaises(ValueError): reconcile.candidates(self.repo, {}, 'issue_comment', self.policy)

    def test_ci_identity_and_required_jobs_are_enforced(self):
        run = {'id': 123, 'run_attempt': 2, 'workflow_id': 4, 'path': '.github/workflows/build-and-test.yml',
               'head_sha': self.head, 'event': 'pull_request', 'head_repository': {'full_name': self.repo},
               'repository': {'full_name': self.repo},
               'status': 'completed', 'conclusion': 'success'}
        jobs = [{'name': n, 'conclusion': 'success', 'status': 'completed', 'head_sha': self.head,
                 'run_attempt': 2} for n in ('Test', 'Build')]
        for mutate in ('none', 'wrong-workflow', 'failed', 'pending', 'skipped'):
            current = copy.deepcopy(run); selected = copy.deepcopy(jobs)
            if mutate == 'wrong-workflow': current['workflow_id'] = 99
            if mutate == 'failed': current['conclusion'] = 'failure'
            if mutate == 'pending': current['status'] = 'in_progress'
            if mutate == 'skipped': selected[1]['conclusion'] = 'skipped'
            with self.subTest(mutate=mutate), patch.object(reconcile, 'api', return_value={'id': 4}), \
                    patch.object(reconcile, 'pages', side_effect=[[current], selected, [], []]), \
                    patch.object(reconcile, 'integration', return_value=self.receipt):
                if mutate == 'skipped':
                    with self.assertRaises(ValueError): reconcile.ci_evidence(self.repo, self.head, self.base, self.policy)
                else:
                    state, _, _ = reconcile.ci_evidence(self.repo, self.head, self.base, self.policy)
                    self.assertEqual(state, {'none':'ready', 'wrong-workflow':'waiting', 'failed':'blocked', 'pending':'waiting'}[mutate])


if __name__ == '__main__':
    unittest.main()
