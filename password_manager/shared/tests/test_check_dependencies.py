"""A vulnerability scan must never report "none found" when it found some, or did not run."""

import json
from io import StringIO
from subprocess import CompletedProcess
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from shared.models import DependencyVersion

RUN = 'shared.management.commands.check_dependencies.subprocess.run'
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


def fake_run(audit, safety=FileNotFoundError('safety')):
    def run(cmd, **kwargs):
        result = {'pip-audit': audit, 'safety': safety}.get(
            cmd[0], CompletedProcess(cmd, 0, json.dumps(OUTDATED), ''))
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
        for audit in (CompletedProcess([], 1, '', 'network down'), FileNotFoundError('pip-audit')):
            with self.subTest(audit=audit), fake_run(audit), self.assertRaises(CommandError):
                call_command('check_dependencies', stdout=StringIO())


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

    def test_a_skipped_package_keeps_its_finding(self):
        self.save(REPORT)
        self.save({'dependencies': [{'name': 'Bad_Pkg', 'skip_reason': 'not on PyPI'}]})
        self.assertTrue(DependencyVersion.objects.get(name='bad-pkg').has_vulnerabilities)

    def test_an_upgraded_package_is_no_longer_outdated(self):
        self.save(REPORT)
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 0, json.dumps({'dependencies': []}) if cmd[0] == 'pip-audit' else '[]', '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        self.assertFalse(DependencyVersion.objects.get(name='bad-pkg').update_available)

    def test_spellings_of_one_package_share_a_record(self):
        report = {'dependencies': [{'name': 'PyJWT', 'version': '1.0', 'vulns': [
            {'id': 'CVE-2', 'fix_versions': [], 'aliases': [], 'description': ''}]}]}
        with patch(RUN, side_effect=lambda cmd, **kw: CompletedProcess(
                cmd, 1 if cmd[0] == 'pip-audit' else 0, json.dumps(report) if cmd[0] == 'pip-audit'
                else json.dumps([{'name': 'PyJWT', 'version': '1.0', 'latest_version': '2.0'}]), '')):
            call_command('check_dependencies', '--save', stdout=StringIO())
        saved = DependencyVersion.objects.get()
        self.assertEqual(saved.name, 'pyjwt')
        self.assertTrue(saved.has_vulnerabilities and saved.update_available)
