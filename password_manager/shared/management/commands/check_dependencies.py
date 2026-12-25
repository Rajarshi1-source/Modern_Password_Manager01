"""
Dependency Vulnerability Scanner
=================================
Checks Python dependencies for known vulnerabilities and outdated versions.

Usage:
    python manage.py check_dependencies

Author: Password Manager Team
Date: October 2025
"""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from importlib import metadata
import subprocess
import sys
import json
import re
from packaging import version as pkg_version
from packaging.utils import canonicalize_name
from shared.models import DependencyVersion
import logging

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Check dependencies for vulnerabilities and updates'

    def add_arguments(self, parser):
        parser.add_argument(
            '--fix',
            action='store_true',
            help='Automatically update vulnerable dependencies (use with caution)',
        )
        parser.add_argument(
            '--save',
            action='store_true',
            help='Save results to database. The records describe one Python environment: '
                 'always save from the same one, or each save replaces the findings of the other',
        )

    def handle(self, *args, **options):
        self.stdout.write(self.style.SUCCESS('🔍 Checking Python dependencies...'))
        
        # Run checks
        self.started = timezone.now()
        vulnerabilities = self.check_vulnerabilities()
        outdated = self.check_outdated_packages()
        
        # Display results
        self.display_results(vulnerabilities, outdated)
        
        # Save to database if requested
        if options['save']:
            self.save_results(vulnerabilities, outdated)
        
        # Auto-fix if requested
        if options['fix']:
            self.fix_vulnerabilities(vulnerabilities)
    
    def check_vulnerabilities(self):
        """Check for known vulnerabilities using pip-audit."""
        self.stdout.write('Running pip-audit...')
        
        vulnerabilities = []
        # Versions of the packages the scan assessed, by canonical name; None when that is
        # unknown (safety), so save_results clears no earlier finding.
        self.audited = None
        # Every package pip-audit listed, skipped ones too: what is installed.
        self.installed = None
        
        try:
            # Try pip-audit first (recommended)
            result = subprocess.run(
                # This interpreter's packages: a `pip-audit` on PATH may belong to
                # another one, and what it does not list is deleted below.
                [sys.executable, '-m', 'pip_audit', '--format', 'json'],
                capture_output=True,
                text=True,
                timeout=600
            )
            
            # pip-audit exits 1 when it finds vulnerabilities, and when it cannot
            # run; only the first prints a report.
            if result.returncode in (0, 1) and result.stdout.strip():
                data = json.loads(result.stdout)
                # A skipped package (not on PyPI, say) was not assessed.
                audited = {canonicalize_name(dep['name']): dep['version']
                           for dep in data['dependencies'] if not dep.get('skip_reason')}
                installed = {canonicalize_name(dep['name']) for dep in data['dependencies']}
                
                for dep in data['dependencies']:
                    for vuln in dep.get('vulns', []):
                        description = vuln.get('description') or 'No description'
                        vulnerabilities.append({
                            'package': canonicalize_name(dep['name']),
                            'current_version': dep['version'],
                            'vulnerability_id': vuln.get('id', 'Unknown'),
                            'description': description,
                            'fixed_versions': vuln.get('fix_versions', []),
                            'severity': self._determine_severity(description)
                        })
                
                self.audited = audited
                self.installed = installed
                self.stdout.write(self.style.SUCCESS(f'✅ Found {len(vulnerabilities)} vulnerabilities with pip-audit'))
            else:
                self.stdout.write(self.style.WARNING(f'⚠ pip-audit failed, trying safety... {result.stderr[-500:]}'))
                vulnerabilities = self.check_with_safety()
        
        except FileNotFoundError:
            self.stdout.write(self.style.WARNING('⚠ pip-audit not installed, trying safety...'))
            vulnerabilities = self.check_with_safety()
        
        except Exception as e:
            self.stdout.write(self.style.ERROR(f'Error running pip-audit: {e}'))
            vulnerabilities = self.check_with_safety()
        
        return vulnerabilities
    
    def check_with_safety(self):
        """Check for vulnerabilities using safety (fallback)."""
        vulnerabilities = []
        
        try:
            # Safety cannot be installed here (it needs filelock<4), so it runs
            # from its own environment: given nothing to read, it would scan
            # that one and report this one clean.
            installed = subprocess.run(
                # name==version for every package: `pip freeze` writes a local
                # wheel as `name @ file://...`, which Safety skips unread.
                [sys.executable, '-m', 'pip', 'list', '--format=freeze'],
                capture_output=True, text=True, timeout=60, check=True,
            ).stdout
            result = subprocess.run(
                ['safety', 'check', '--json', '--stdin'],
                input=installed,
                capture_output=True,
                text=True,
                timeout=60
            )
            
            if result.stdout:
                # The Safety 2.x report: an object, findings under "vulnerabilities".
                data = json.loads(result.stdout)
                
                for vuln in data['vulnerabilities']:
                    description = vuln.get('advisory') or 'No description'
                    vulnerabilities.append({
                        'package': canonicalize_name(vuln['package_name']),
                        'current_version': vuln['analyzed_version'],
                        'vulnerability_id': vuln.get('CVE') or vuln['vulnerability_id'],
                        'description': description,
                        'fixed_versions': vuln.get('fixed_versions') or [],
                        'severity': self._determine_severity(description)
                    })
                
                self.stdout.write(self.style.SUCCESS(f'✅ Found {len(vulnerabilities)} vulnerabilities with safety'))
        
            else:
                raise CommandError(f'No scanner could run, so nothing was checked: {result.stderr[-500:]}')
        
        # An empty list would be reported as "No vulnerabilities found".
        except FileNotFoundError as e:
            raise CommandError(
                'No scanner could run, so nothing was checked: pip-audit did not run (see above) and '
                'Safety is not installed here. Fix pip-audit; Safety cannot share this '
                'environment, since it needs filelock<4.') from e
        
        except CommandError:
            raise
        
        except Exception as e:
            raise CommandError(f'No scanner could run, so nothing was checked: {e}') from e
        
        return vulnerabilities
    
    def check_outdated_packages(self):
        """Check for outdated packages."""
        self.stdout.write('Checking for outdated packages...')
        
        outdated = []
        # Packages the index confirms are at their latest version, and that version. pip leaves a package it
        # could not look up out of both lists and still exits 0, so missing from the
        # outdated list proves nothing.
        self.current = {}
        
        try:
            result = subprocess.run(
                [sys.executable, '-m', 'pip', 'list', '--outdated', '--format', 'json'],
                capture_output=True,
                text=True,
                timeout=60
            )
            
            if result.returncode == 0 and result.stdout:
                data = json.loads(result.stdout)
                
                for package in data:
                    outdated.append({
                        'package': canonicalize_name(package['name']),
                        'current_version': package['version'],
                        'latest_version': package['latest_version'],
                        'update_type': self._determine_update_type(
                            package['version'],
                            package['latest_version']
                        )
                    })
                
                uptodate = subprocess.run(
                    [sys.executable, '-m', 'pip', 'list', '--uptodate', '--format', 'json'],
                    capture_output=True,
                    text=True,
                    timeout=60
                )
                if uptodate.returncode == 0 and uptodate.stdout:
                    self.current = {canonicalize_name(package['name']): package['version']
                                    for package in json.loads(uptodate.stdout)}
                    # Upgraded between the two calls: the later one is right.
                    outdated = [pkg for pkg in outdated if pkg['package'] not in self.current]

                self.stdout.write(self.style.SUCCESS(f'✅ Found {len(outdated)} outdated packages'))
        
        except Exception as e:
            self.stdout.write(self.style.ERROR(f'Error checking outdated packages: {e}'))
        
        return outdated
    
    def display_results(self, vulnerabilities, outdated):
        """Display check results in a formatted manner."""
        self.stdout.write('\n' + '='*80)
        self.stdout.write(self.style.HTTP_INFO('VULNERABILITY REPORT'))
        self.stdout.write('='*80 + '\n')
        
        if vulnerabilities:
            self.stdout.write(self.style.ERROR(f'❌ Found {len(vulnerabilities)} VULNERABILITIES:\n'))
            
            for vuln in vulnerabilities:
                severity_style = self._get_severity_style(vuln['severity'])
                
                self.stdout.write(severity_style(f"[{vuln['severity']}] {vuln['package']} {vuln['current_version']}"))
                self.stdout.write(f"  ID: {vuln['vulnerability_id']}")
                self.stdout.write(f"  Description: {vuln['description'][:100]}...")
                
                if vuln['fixed_versions']:
                    self.stdout.write(self.style.SUCCESS(f"  Fixed in: {', '.join(vuln['fixed_versions'])}"))
                
                self.stdout.write('')
        else:
            self.stdout.write(self.style.SUCCESS('✅ No vulnerabilities found!\n'))
        
        self.stdout.write('='*80)
        self.stdout.write(self.style.HTTP_INFO('OUTDATED PACKAGES'))
        self.stdout.write('='*80 + '\n')
        
        if outdated:
            self.stdout.write(self.style.WARNING(f'⚠ Found {len(outdated)} OUTDATED packages:\n'))
            
            # Group by update type
            major = [p for p in outdated if p['update_type'] == 'MAJOR']
            minor = [p for p in outdated if p['update_type'] == 'MINOR']
            patch = [p for p in outdated if p['update_type'] == 'PATCH']
            
            if major:
                self.stdout.write(self.style.ERROR(f'\n🔴 MAJOR updates ({len(major)}):'))
                for pkg in major:
                    self.stdout.write(f"  {pkg['package']}: {pkg['current_version']} → {pkg['latest_version']}")
            
            if minor:
                self.stdout.write(self.style.WARNING(f'\n🟡 MINOR updates ({len(minor)}):'))
                for pkg in minor:
                    self.stdout.write(f"  {pkg['package']}: {pkg['current_version']} → {pkg['latest_version']}")
            
            if patch:
                self.stdout.write(self.style.SUCCESS(f'\n🟢 PATCH updates ({len(patch)}):'))
                for pkg in patch:
                    self.stdout.write(f"  {pkg['package']}: {pkg['current_version']} → {pkg['latest_version']}")
            
            self.stdout.write('')
        elif self.current:
            self.stdout.write(self.style.SUCCESS('✅ No outdated packages found!\n'))
        else:
            self.stdout.write(self.style.WARNING('⚠ Could not check for updates (is the package index reachable?)\n'))
        
        self.stdout.write('='*80 + '\n')
    
    def save_results(self, vulnerabilities, outdated):
        """Save results to database."""
        self.stdout.write('Saving results to database...')

        found = {}
        for vuln in vulnerabilities:
            found.setdefault(vuln['package'], []).append(vuln)
        # When the scan began: what it saw may have changed since.
        now = self.started
        python = DependencyVersion.objects.filter(ecosystem='python')

        with transaction.atomic():
            # Two scans can overlap, and the older one must not undo the newer one's findings.
            if any(row.last_checked > now for row in python.select_for_update()):
                self.stdout.write(self.style.WARNING(
                    '⚠ Not saved: a scan that began later has saved its results'))
                return
            # A package the scan assessed is at the version it saw, and clean
            # if it no longer reports it.
            if self.audited is not None:
                # No longer installed: its finding no longer applies here.
                python.exclude(name__in=list(self.installed)).delete()
                for row in python.filter(name__in=list(self.audited)):
                    fields = []
                    if row.current_version != self.audited[row.name]:
                        row.current_version = self.audited[row.name]
                        fields.append('current_version')
                    if row.has_vulnerabilities and row.name not in found:
                        row.has_vulnerabilities = False
                        row.vulnerability_count = 0
                        row.vulnerability_details = None
                        fields += ['has_vulnerabilities', 'vulnerability_count',
                                   'vulnerability_details']
                    row.last_checked = now
                    row.save(update_fields=[*fields, 'last_checked'])
            python.filter(update_available=True, name__in=list(self.current)).update(
                update_available=False, latest_version=None, last_checked=now)
            # The version too, unless a scan just assessed one or a kept finding is about it.
            for row in python.filter(has_vulnerabilities=False, name__in=list(self.current)).exclude(
                    name__in=list(self.audited or ())):
                row.current_version = self.current[row.name]
                row.last_checked = now
                row.save(update_fields=['current_version', 'last_checked'])
            for name, vulns in found.items():
                DependencyVersion.objects.update_or_create(
                    name=name, ecosystem='python',
                    defaults={
                        'current_version': vulns[0]['current_version'],
                        'has_vulnerabilities': True,
                        'vulnerability_count': len(vulns),
                        'vulnerability_details': vulns,
                        'last_checked': now,
                    }
                )
            # Says nothing about vulnerabilities, so it leaves those fields alone,
            # and the version of a package a scan assessed: it was listed later,
            # and an upgrade in between would pair the old findings with it.
            # So does a finding kept from an earlier scan (the package was skipped
            # by this one): it was made about the version stored with it.
            assessed = {*found, *(self.audited or ()),
                        *python.filter(has_vulnerabilities=True).values_list('name', flat=True)}
            for pkg in outdated:
                defaults = {
                    'latest_version': pkg['latest_version'],
                    'update_available': True,
                    'last_checked': now,
                }
                version = (self.audited or {}).get(pkg['package'], pkg['current_version'])
                if pkg['package'] not in assessed:
                    defaults['current_version'] = version
                DependencyVersion.objects.update_or_create(
                    name=pkg['package'], ecosystem='python', defaults=defaults,
                    create_defaults={**defaults, 'current_version': version},
                )

        saved_count = len({*found, *(pkg['package'] for pkg in outdated)})
        self.stdout.write(self.style.SUCCESS(f'✅ Saved {saved_count} dependency records'))

    def fix_vulnerabilities(self, vulnerabilities):
        """Automatically update vulnerable dependencies."""
        if not vulnerabilities:
            self.stdout.write(self.style.SUCCESS('✅ Nothing to fix!'))
            return
        
        self.stdout.write(self.style.WARNING('\n⚠ AUTO-FIX MODE - Updating vulnerable packages...'))
        
        for package, fixed_version in self._fix_targets(vulnerabilities).items():
                # Read again: another update since the scan may have gone further.
                if self._installed_at_least(package, fixed_version):
                    self.stdout.write(f"{package} is already at {fixed_version} or newer")
                    continue
                self.stdout.write(f"Updating {package} to {fixed_version}...")
                
                try:
                    result = subprocess.run(
                        [sys.executable, '-m', 'pip', 'install', '--upgrade', f"{package}=={fixed_version}"],
                        capture_output=True,
                        text=True,
                        timeout=120
                    )
                    
                    if result.returncode == 0:
                        self.stdout.write(self.style.SUCCESS(f'✅ Updated {package}'))
                    else:
                        self.stdout.write(self.style.ERROR(f'❌ Failed to update {package}: {result.stderr}'))
                
                except Exception as e:
                    self.stdout.write(self.style.ERROR(f'❌ Error updating {package}: {e}'))
        
        self.stdout.write(self.style.WARNING('\n⚠ Please test your application after updates!'))
    
    @staticmethod
    def _installed_at_least(package, version):
        try:
            return pkg_version.Version(metadata.version(package)) >= pkg_version.Version(version)
        except (metadata.PackageNotFoundError, pkg_version.InvalidVersion):
            return False

    def _fix_targets(self, vulnerabilities):
        """One version per package to install: the highest fix any finding
        lists above the installed version. Never one below it: a fix list can
        start on an older release line, and pinning that would downgrade."""
        targets = {}
        for vuln in vulnerabilities:
            package = vuln['package']
            try:
                current = pkg_version.Version(vuln['current_version'])
            except pkg_version.InvalidVersion:
                current = None
            ahead = []
            for fix in vuln['fixed_versions']:
                try:
                    candidate = pkg_version.Version(fix)
                except pkg_version.InvalidVersion:
                    continue
                if current is not None and candidate > current:
                    ahead.append(candidate)
            if not ahead:
                self.stdout.write(self.style.WARNING(
                    f"⚠ {package}: no fix above {vuln['current_version']} for "
                    f"{vuln['vulnerability_id']}; update it by hand"))
                continue
            targets[package] = max(ahead + ([targets[package]] if package in targets else []))
        return {package: str(target) for package, target in targets.items()}

    def _determine_severity(self, description):
        """Determine severity level from description."""
        description_lower = description.lower()

        # 'rce' as a whole word: 'resource' holds it too.
        if re.search(r'\brce\b', description_lower) or any(
                word in description_lower for word in ['critical', 'remote code execution', 'arbitrary code']):
            return 'CRITICAL'
        elif any(word in description_lower for word in ['high', 'sql injection', 'xss', 'csrf']):
            return 'HIGH'
        elif any(word in description_lower for word in ['medium', 'moderate', 'denial of service', 'dos']):
            return 'MEDIUM'
        else:
            return 'LOW'
    
    def _determine_update_type(self, current, latest):
        """Determine if update is MAJOR, MINOR, or PATCH."""
        try:
            current_ver = pkg_version.parse(current)
            latest_ver = pkg_version.parse(latest)
            
            current_parts = str(current_ver).split('.')
            latest_parts = str(latest_ver).split('.')
            
            if current_parts[0] != latest_parts[0]:
                return 'MAJOR'
            elif len(current_parts) > 1 and len(latest_parts) > 1 and current_parts[1] != latest_parts[1]:
                return 'MINOR'
            else:
                return 'PATCH'
        except:
            return 'UNKNOWN'
    
    def _get_severity_style(self, severity):
        """Get appropriate style for severity level."""
        if severity == 'CRITICAL':
            return self.style.ERROR
        elif severity == 'HIGH':
            return self.style.WARNING
        elif severity == 'MEDIUM':
            return self.style.HTTP_INFO
        else:
            return self.style.SUCCESS

