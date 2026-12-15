#
# Runs inside a target's container, see proviso.container. Its source is
# passed to ``python -I -c``, so it must be self-contained: the standard
# library and the image's pip only, in syntax that Python 3.7 accepts.
#

"""Print a project's core metadata as one JSON object on stdout.

The only argument is the project's directory, which may be read-only. It's
copied to a temporary directory first, since setuptools writes egg-info into
the source tree. pip then builds the metadata, with all of its output on
stderr. The project's Requires-Python isn't checked, as proviso doesn't check
it on the host either. Exit status: 0 ok, 2 usage, 3 the build failed, 4
internal error. 1 is left to the container engine.
"""

import email.parser
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BUILD_FAILED = 3
EXIT_INTERNAL = 4

# pip install --report, which gives the metadata without a wheel, needs 22.2
REPORT_PIP_VERSION = (22, 2)

# Caches and tool directories that never affect the metadata. .git is kept
# for setuptools-scm and friends, which also need git in the image
SKIP = frozenset(
    (
        '.mypy_cache',
        '.nox',
        '.pytest_cache',
        '.tox',
        '__pycache__',
        'node_modules',
    )
)

# Core metadata fields that may appear more than once, as pip's report has
# them, see PEP 566
MULTIPLE_USE = frozenset(
    (
        'classifier',
        'dynamic',
        'obsoletes_dist',
        'platform',
        'project_url',
        'provides_dist',
        'provides_extra',
        'requires_dist',
        'requires_external',
        'supported_platform',
    )
)


# Top-level files that define the project. Building without one of them can
# succeed and report no dependencies, so an unreadable one is an error.
BUILD_FILES = frozenset(('pyproject.toml', 'setup.cfg', 'setup.py'))


def unreadable(path, directory):
    """Return whether the container's user can't read path.

    Symlinks are copied as links, so they're never unreadable. Directories
    also need to be searchable.
    """
    if os.path.islink(path):
        return False
    mode = os.R_OK
    if directory:
        mode |= os.X_OK
    return not os.access(path, mode)


def make_ignore(root, skipped):
    """Return a copytree ignore: caches, tool directories and virtualenvs.

    Anything the container's user can't read is skipped too, since copytree
    would fail on it. Its path relative to root is appended to skipped.
    """

    def ignore(path, names):
        ignored = []
        for name in names:
            full = os.path.join(path, name)
            if name in SKIP or os.path.isfile(os.path.join(full, 'pyvenv.cfg')):
                ignored.append(name)
            elif unreadable(full, os.path.isdir(full)):
                ignored.append(name)
                skipped.append(os.path.relpath(full, root))
        return ignored

    return ignore


def pip_version():
    """Return the image's pip version as a (major, minor) tuple."""
    import pip

    match = re.match(r'(\d+)\.(\d+)', pip.__version__)
    if not match:
        raise ValueError('unrecognized pip version %r' % pip.__version__)
    return int(match.group(1)), int(match.group(2))


def from_message(message):
    """Return a metadata dict, as pip's report has it, from METADATA."""
    out = {}
    for key in set(k.lower() for k in message.keys()):
        values = message.get_all(key)
        key = key.replace('-', '_')
        out[key] = values if key in MULTIPLE_USE else values[0]
    return out


def read_report(path):
    """Return the project's metadata from a pip install --report file."""
    with open(path) as fh:
        report = json.load(fh)
    install = report['install']
    if len(install) != 1:
        raise ValueError(
            'expected one project in the report, got %d' % len(install)
        )
    return install[0]['metadata']


def read_wheel(directory):
    """Return the metadata of the one wheel in directory."""
    wheels = glob.glob(os.path.join(directory, '*.whl'))
    if len(wheels) != 1:
        raise ValueError('expected one wheel, got %d' % len(wheels))
    with zipfile.ZipFile(wheels[0]) as zf:
        names = [
            n
            for n in zf.namelist()
            if n.count('/') == 1 and n.endswith('.dist-info/METADATA')
        ]
        if len(names) != 1:
            raise ValueError(
                'expected one .dist-info/METADATA, got %d' % len(names)
            )
        text = zf.read(names[0]).decode('utf-8')
    parser = email.parser.Parser()
    return from_message(parser.parsestr(text, headersonly=True))


def build(source, work):
    """Build source's metadata with pip, return it or None if pip failed."""
    pip = [sys.executable, '-m', 'pip']
    if pip_version() >= REPORT_PIP_VERSION:
        report = os.path.join(work, 'report.json')
        cmd = pip + [
            'install',
            '--dry-run',
            '--no-deps',
            '--ignore-installed',
            '--ignore-requires-python',
            '--report',
            report,
            source,
        ]
    else:
        report = None
        wheels = os.path.join(work, 'wheels')
        cmd = pip + [
            'wheel',
            '--no-deps',
            '--ignore-requires-python',
            '--wheel-dir',
            wheels,
            source,
        ]
    # stdout carries the result, so everything pip says goes to stderr
    if subprocess.call(cmd, stdout=sys.stderr) != 0:
        return None
    if report is not None:
        return read_report(report)
    return read_wheel(wheels)


def main(argv):
    if len(argv) != 2:
        sys.stderr.write('usage: %s DIRECTORY\n' % argv[0])
        return EXIT_USAGE
    work = tempfile.mkdtemp()
    source = os.path.join(work, 'src')
    skipped = []
    shutil.copytree(
        argv[1], source, symlinks=True, ignore=make_ignore(argv[1], skipped)
    )
    skipped.sort()
    needed = [name for name in skipped if name in BUILD_FILES]
    if needed:
        sys.stderr.write(
            "The container's user can't read %s, which the build needs; "
            'make it readable by others\n' % ', '.join(needed)
        )
        return EXIT_BUILD_FAILED
    metadata = build(source, work)
    if metadata is None:
        return EXIT_BUILD_FAILED
    metadata['unreadable'] = skipped
    json.dump(metadata, sys.stdout)
    return EXIT_OK


def run(argv):
    try:
        return main(argv)
    except Exception as e:
        sys.stderr.write(
            'metadata build failed: %s: %s\n' % (type(e).__name__, e)
        )
        return EXIT_INTERNAL


if __name__ == '__main__':
    sys.exit(run(sys.argv))
