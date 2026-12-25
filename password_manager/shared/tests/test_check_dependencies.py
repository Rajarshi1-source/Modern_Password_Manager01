"""A vulnerability scan must never report "none found" when it found some, or did not run."""

import json
import sys
from io import StringIO
from subprocess import CompletedProcess
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from shared.management.commands.check_dependencies import Command
from shared.models import DependencyVersion

RUN = 'shared.management.commands.check_dependencies.subprocess.run'
INSTALLED = 'shared.management.commands.check_dependencies.metadata.version'
REPORT = {
    'dependencies': [
        {'name': 'safe-pkg', 'version': '1.0', 'vulns': []},
        {'name': 'skipped-pkg', 'skip_reason': 'not on PyPI'},
        {'name': 'bad-pkg', 'version': '1.0', 'vulns': [
            {'id': 'CVE-1', 'fix_versions': ['1.1'], 'aliases': [], 'description': 'An XSS'},
        ]},
    ],
    'fixes': [],
}
OUTDATED = [{'name': 'bad-pkg', 'version': '1.0', 'latest_version': '2.0'}]


def tool(cmd):
    """The program a command runs; one with `-m` must use this interpreter."""
    if cmd[1:2] == ['-m']:
        assert cmd[0] == sys.executable
        return cmd[2]
    return cmd[0]


def outdated_only(cmd, listed):
    """What pip prints when every package in ``listed`` is outdated."""
    return json.dumps([] if '--uptodate' in cmd else listed)


def fake_run(audit, safety=FileNotFoundError('safety')):
    def run(cmd, **kwargs):
        result = {'pip_audit': audit, 'safety': safety}.get(
            tool(cmd), CompletedProcess(cmd, 0, outdated_only(cmd, OUTDATED), ''))
        if isinstance(result, Exception):
            raise result
        return result
    return patch(RUN, side_effect=run)


class CheckDependenciesTests(SimpleTestCase):
    def test_reports_what_pip_audit_found(self):
        out = StringIO()
        with fake_run(CompletedProcess([], 1, json.dumps(REPORT), '')):
            call_command('check_dependencies', stdout=out)
        self.assertIn('CVE-1', out.getvalue())
        self.assertNotIn('No vulnerabilities found', out.getvalue())

    def test_clean_report(self):
        out = StringIO()
        with fake_run(CompletedProcess([], 0, json.dumps({'dependencies': []}), '')):
            call_command('check_dependencies', stdout=out)
        self.assertIn('No vulnerabilities found', out.getvalue())

    def test_no_scanner_is_an_error_not_a_clean_result(self):
        for audit in (CompletedProcess([], 1, '', 'No module named pip_audit'), FileNotFoundError('python')):
            with self.subTest(audit=audit), fake_run(audit), self.assertRaises(CommandError):
                call_command('check_dependencies', stdout=StringIO())

    def test_safety_scans_this_environment_and_reads_its_report(self):
        report = {'report_meta': {}, 'vulnerabilities': [{
            'vulnerability_id': '38372', 'package_name': 'Django', 'analyzed_version': '3.0.0',
            'advisory': 'An XSS', 'CVE': 'CVE-2020-13596', 'fixed_versions': ['3.0.7']}]}
        out = StringIO()
        with fake_run(FileNotFoundError('pip-audit'), CompletedProcess([], 64, json.dumps(report), '')) as run:
            call_command('check_dependencies', stdout=out)
        safety = next(c for c in run.call_args_list if c.args[0][0] == 'safety')
        self.assertIn('--stdin', safety.args[0])
        self.assertEqual(safety.kwargs['input'], json.dumps(OUTDATED))  # what the inventory printed
        # name==version for every package, local wheels included (not `pip freeze`).
        self.assertTrue(any(c.args[0][-3:] == ['pip', 'list', '--format=freeze']
                            for c in run.call_args_list))
        self.assertIn('CVE-2020-13596', out.getvalue())
        self.assertIn('[HIGH] django 3.0.0', out.getvalue())

    def test_fix_never_pins_below_the_installed_version(self):
        report = {'dependencies': [{'name': 'django', 'version': '3.0.0', 'vulns': [
            {'id': 'CVE-A', 'fix_versions': ['2.2.13', '3.0.7'], 'aliases': [], 'description': ''},
            {'id': 'CVE-B', 'fix_versions': ['3.0.8'], 'aliases': [], 'description': ''},
            {'id': 'CVE-C', 'fix_versions': ['2.2.1'], 'aliases': [], 'description': ''},
        ]}]}
        out = StringIO()
        with fake_run(CompletedProcess([], 1, json.dumps(report), '')) as run, \
                patch(INSTALLED, return_value='3.0.0'):
            call_command('check_dependencies', '--fix', stdout=out)
        installs = [c.args[0] for c in run.call_args_list if 'install' in c.args[0]]
        self.assertEqual(installs, [[sys.executable, '-m', 'pip', 'install', '--upgrade', 'django==3.0.8']])
        self.assertIn('no fix above 3.0.0 for CVE-C', out.getvalue())

    def test_fix_leaves_a_package_updated_since_the_scan_alone(self):
        for installed, updates in (('1.0', 1), ('1.1', 0), ('1.10', 0)):
            with self.subTest(installed), patch(INSTALLED, return_value=installed), \
                    fake_run(CompletedProcess([], 1, json.dumps(REPORT), '')) as run:
                call_command('check_dependencies', '--fix', stdout=StringIO())
                self.assertEqual(sum('install' in c.args[0] for c in run.call_args_list), updates)

    def test_severity_does_not_read_rce_in_resource(self):
        for description, severity in (
                ('Denial of service through resource exhaustion', 'MEDIUM'),
                ('Pre-auth RCE in the parser', 'CRITICAL'),
                ('ReDoS in the parser', 'MEDIUM')):
            with self.subTest(description):
                self.assertEqual(Command()._determine_severity(description), severity)


class SaveResultsTests(TestCase):
    def save(self, report):
        with fake_run(CompletedProcess([], 1, json.dumps(report), '')):
            call_command('check_dependencies', '--save', stdout=StringIO())

    def test_an_outdated_package_keeps_its_finding(self):
        self.save(REPORT)
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertTrue(saved.has_vulnerabilities)
        self.assertEqual(saved.vulnerability_count, 1)
        self.assertEqual(saved.vulnerability_details[0]['vulnerability_id'], 'CVE-1')
        self.assertTrue(saved.update_available)
        self.assertEqual(saved.latest_version, '2.0')

    def test_a_package_no_longer_reported_is_cleared(self):
        self.save(REPORT)
        self.save({'dependencies': [{'name': 'Bad_Pkg', 'version': '1.1', 'vulns': []}]})
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertFalse(saved.has_vulnerabilities)
        self.assertEqual(saved.vulnerability_count, 0)

    def test_an_older_scan_does_not_undo_a_newer_one(self):
        # It saw bad-pkg gone; before it saves, a scan that began later finds it vulnerable.
        def run(cmd, **kwargs):
            if 'pip_audit' in cmd:
                self.save(REPORT)
                return CompletedProcess(cmd, 0, json.dumps(
                    {'dependencies': [{'name': 'safe-pkg', 'version': '1.0', 'vulns': []}]}), '')
            return CompletedProcess(cmd, 0, '[]', '')
        out = StringIO()
        with patch(RUN, side_effect=run):
            call_command('check_dependencies', '--save', stdout=out)
        self.assertIn('Not saved', out.getvalue())
        self.assertTrue(DependencyVersion.objects.get(name='bad-pkg').has_vulnerabilities)

    def test_an_unchanged_package_is_marked_checked(self):
        from datetime import datetime, timezone as tz
        old = datetime(2020, 1, 1, tzinfo=tz.utc)
        DependencyVersion.objects.create(name='safe-pkg', ecosystem='python',
                                         current_version='1.0', last_checked=old)
        self.save({'dependencies': [{'name': 'safe-pkg', 'version': '1.0', 'vulns': []}]})
        self.assertGreater(DependencyVersion.objects.get(name='safe-pkg').last_checked, old)

    def test_an_uninstalled_package_is_forgotten(self):
        self.save(REPORT)
        left = {'dependencies': [
            {'name': 'safe-pkg', 'version': '1.0', 'vulns': []},
            {'name': 'skipped-pkg', 'skip_reason': 'not on PyPI'},
        ]}
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 0, json.dumps(left) if 'pip_audit' in cmd else '[]', '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        self.assertFalse(DependencyVersion.objects.filter(name='bad-pkg').exists())

    def test_the_outdated_list_keeps_the_audited_version(self):
        # Upgraded between the two scans: the findings belong to the audited 1.0.
        # A clean package new to the records takes its audited version too.
        listed = [{'name': 'bad-pkg', 'version': '1.1', 'latest_version': '2.0'},
                  {'name': 'safe-pkg', 'version': '1.1', 'latest_version': '2.0'}]
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 0, json.dumps(REPORT) if 'pip_audit' in cmd else outdated_only(cmd, listed), '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        bad = DependencyVersion.objects.get(name='bad-pkg')
        self.assertEqual((bad.current_version, bad.latest_version, bad.has_vulnerabilities),
                         ('1.0', '2.0', True))
        self.assertEqual(DependencyVersion.objects.get(name='safe-pkg').current_version, '1.0')

    def test_a_skipped_package_keeps_its_finding(self):
        self.save(REPORT)
        self.save({'dependencies': [{'name': 'Bad_Pkg', 'skip_reason': 'not on PyPI'}]})
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertTrue(saved.has_vulnerabilities)
        self.assertEqual(saved.current_version, '1.0')

    def test_a_finding_kept_for_a_skipped_package_keeps_its_version(self):
        # Installed at 1.1 by now, but nothing has said 1.1 is vulnerable.
        self.save(REPORT)
        skipped = {'dependencies': [{'name': 'bad-pkg', 'skip_reason': 'not on PyPI'}]}
        listed = [{'name': 'bad-pkg', 'version': '1.1', 'latest_version': '2.0'}]
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 0, json.dumps(skipped) if 'pip_audit' in cmd else outdated_only(cmd, listed), '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertEqual((saved.current_version, saved.has_vulnerabilities), ('1.0', True))

    def save_after_upgrade(self, uptodate):
        audit = {'dependencies': [{'name': 'bad-pkg', 'version': '2.0', 'vulns': []}]}
        out = StringIO()
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 0, json.dumps(audit if 'pip_audit' in cmd
                                   else uptodate if '--uptodate' in cmd else []), '')):
            call_command('check_dependencies', '--save', stdout=out)
        return out.getvalue()

    def test_an_unreachable_index_clears_no_update(self):
        # pip then prints [] for both lists and exits 0.
        self.save(REPORT)
        out = self.save_after_upgrade([])
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertEqual((saved.update_available, saved.latest_version), (True, '2.0'))
        self.assertIn('Could not check for updates', out)
        self.assertNotIn('No outdated packages', out)

    def test_a_package_upgraded_between_the_two_lists_is_current(self):
        self.save(REPORT)
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 0, json.dumps(REPORT if 'pip_audit' in cmd else OUTDATED), '')):
            # Both lists name bad-pkg; the --uptodate one was made later.
            out = StringIO()
            call_command('check_dependencies', '--save', stdout=out)
        self.assertIn('Found 0 outdated packages', out.getvalue())
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertEqual((saved.update_available, saved.latest_version), (False, None))

    def test_an_upgraded_package_is_no_longer_outdated(self):
        self.save(REPORT)
        self.save_after_upgrade([{'name': 'Bad_Pkg', 'version': '2.0'}])
        saved = DependencyVersion.objects.get(name='bad-pkg')
        self.assertFalse(saved.update_available or saved.has_vulnerabilities)
        self.assertEqual(saved.current_version, '2.0')

    def test_a_clean_package_takes_the_uptodate_version_when_not_audited(self):
        # pip-audit fails and Safety finds nothing: no scan says which version is installed.
        for name, vulnerable in (('safe-pkg', False), ('bad-pkg', True)):
            DependencyVersion.objects.create(name=name, ecosystem='python', current_version='1.0',
                                             update_available=True, latest_version='2.0',
                                             has_vulnerabilities=vulnerable)
        with patch.object(Command, 'check_vulnerabilities', autospec=True,
                          side_effect=lambda self: setattr(self, 'audited', None) or []), \
                patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(cmd, 0, json.dumps([
                    {'name': 'Safe_Pkg', 'version': '2.0'}, {'name': 'bad-pkg', 'version': '2.0'},
                ] if '--uptodate' in cmd else []), '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        saved = {row.name: row for row in DependencyVersion.objects.all()}
        self.assertEqual(saved['safe-pkg'].current_version, '2.0')
        self.assertEqual(saved['bad-pkg'].current_version, '1.0')  # its kept finding is about 1.0
        self.assertFalse(saved['safe-pkg'].update_available or saved['bad-pkg'].update_available)

    def test_spellings_of_one_package_share_a_record(self):
        report = {'dependencies': [{'name': 'PyJWT', 'version': '1.0', 'vulns': [
            {'id': 'CVE-2', 'fix_versions': [], 'aliases': [], 'description': ''}]}]}
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 1 if 'pip_audit' in cmd else 0, json.dumps(report) if 'pip_audit' in cmd
                else outdated_only(cmd, [{'name': 'PyJWT', 'version': '1.0', 'latest_version': '2.0'}]), '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        saved = DependencyVersion.objects.get()
        self.assertEqual(saved.name, 'pyjwt')
        self.assertTrue(saved.has_vulnerabilities and saved.update_available)
