"""Fail when the Python requirement files contradict each other.

Each set resolves on its own in dependency-compat.yml, but nothing there compares
one file with another: raise a security floor in requirements.txt, forget the lock
file, and both still resolve while the lock keeps the vulnerable version. Every
exact pin must satisfy what every other file asks of that package. The lock files
are not compared with each other: they describe separate environments.

Reads the files only (no network, no install):  python .github/scripts/check_requirement_files.py
"""
import re
import sys
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2] / 'password_manager'

# (package, file with the pin, the bound it breaks): why the disagreement is accepted.
# Only that bound: a new floor the same pin breaks still fails. An entry that no longer
# matches anything fails the check, so it cannot outlive its reason.
_SCIPY = 'the cap needs numpy<2.3, the lock is on 2.3.5; nothing installs the lock files'
_SETUPTOOLS = 'the <81 ceiling is for the SBOM step only, see requirements-constraints.txt'
ACCEPTED = {
    ('scipy', 'requirements-lock.txt', '<1.14.0'): _SCIPY,
    ('scipy', 'ml_dark_web/requirements-lock.txt', '<1.14.0'): _SCIPY,
    ('setuptools', 'requirements-lock.txt', '<81'): _SETUPTOOLS,
    ('setuptools', 'ml_dark_web/requirements-lock.txt', '<81'): _SETUPTOOLS,
}


def requirements(path):
    for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        line = re.split(r'(?:^|\s)#', line, maxsplit=1)[0].strip()
        if not line or line.startswith('-'):
            continue
        try:
            req = Requirement(line)
        except InvalidRequirement as error:
            sys.exit(f'{path.name}:{number}: cannot read {line!r}: {error}')
        # Only what applies to the image and CI: Linux, Python 3.12.
        if req.marker and not req.marker.evaluate(
                {'sys_platform': 'linux', 'platform_system': 'Linux', 'os_name': 'posix',
                 'platform_machine': 'x86_64', 'python_version': '3.12',
                 'python_full_version': '3.12.0', 'extra': ''}):
            continue
        yield number, req


def exact_pin(req):
    pins = [s.version for s in req.specifier if s.operator == '==' and not s.version.endswith('.*')]
    return Version(pins[0]) if pins else None


def conflicts(files):
    """((package, pinned file, bound), message) for each bound in another file a pin breaks."""
    by_package = {}
    for path in files:
        name = path.relative_to(ROOT).as_posix()
        for number, req in requirements(path):
            by_package.setdefault(canonicalize_name(req.name), []).append((name, number, req))
    for package, entries in sorted(by_package.items()):
        for name, number, req in entries:
            pin = exact_pin(req)
            if pin is None:
                continue
            for other, other_number, wanted in entries:
                if other == name or (name.endswith('-lock.txt') and other.endswith('-lock.txt')):
                    continue
                for bound in wanted.specifier:
                    if not bound.contains(pin, prereleases=True):
                        yield (package, name, str(bound)), (
                            f'{package}: {name}:{number} pins {pin}, but '
                            f'{other}:{other_number} asks for {bound}')


def main():
    files = sorted(ROOT.glob('requirements*.txt')) + sorted(
        (ROOT / 'ml_dark_web').glob('requirements*.txt'))
    found, used = [], set()
    for key, message in conflicts(files):
        if key in ACCEPTED:
            used.add(key)
            print(f'accepted: {message} ({ACCEPTED[key]})')
        else:
            found.append(message)
    found += [f'ACCEPTED entry {key} no longer applies: remove it' for key in sorted(ACCEPTED.keys() - used)]
    for message in found:
        print(f'::error::{message}')
    print(f'{len(files)} requirement files compared, {len(found)} problem(s).')
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
