import ast
import json
import sys
import zipfile
from email.message import Message
from io import StringIO
from os import chmod, geteuid, makedirs, symlink, walk
from os.path import isdir, join
from runpy import run_path
from subprocess import run
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipIf
from unittest.mock import patch

from packaging.markers import default_environment
from packaging.tags import parse_tag

from proviso import _container_metadata, _container_probe
from proviso._container_metadata import (
    EXIT_BUILD_FAILED,
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_USAGE,
    build,
    from_message,
    make_ignore,
    pip_version,
    read_report,
    read_wheel,
)

SCRIPTS = (_container_probe, _container_metadata)


def source(module):
    with open(module.__file__) as fh:
        return fh.read()


class TestScripts(TestCase):
    def test_python_37_syntax(self):
        """Both scripts run in images as old as Python 3.7."""
        for module in SCRIPTS:
            with self.subTest(module=module.__name__):
                tree = ast.parse(source(module), feature_version=(3, 7))
                for node in ast.walk(tree):
                    # Neither of these is in 3.7, feature_version doesn't
                    # catch every newer construct
                    self.assertNotIsInstance(node, ast.NamedExpr)
                    self.assertNotIsInstance(node, ast.Match)
                    if isinstance(node, ast.arguments):
                        self.assertEqual([], node.posonlyargs)
                    if isinstance(node, ast.With):
                        # Parenthesized context managers are 3.9+
                        self.assertLessEqual(len(node.items), 1)

    def test_self_contained(self):
        """Only the standard library and pip are imported, never proviso."""
        allowed = set(sys.stdlib_module_names) | {'pip'}
        for module in SCRIPTS:
            with self.subTest(module=module.__name__):
                tree = ast.parse(source(module))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        self.assertEqual(0, node.level)
                        names = [node.module]
                    else:
                        continue
                    for name in names:
                        self.assertIn(name.partition('.')[0], allowed)


class TestProbeScript(TestCase):
    def probe(self):
        stdout = StringIO()
        stderr = StringIO()
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr):
            status = _container_probe.main()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_probe(self):
        status, stdout, _ = self.probe()
        self.assertEqual(0, status)
        data = json.loads(stdout)
        self.assertEqual(list(sys.version_info[:3]), data['python'])
        self.assertEqual(set(default_environment()), set(data['markers']))
        self.assertTrue(data['tags'])
        # Each is exactly one tag
        for tag in data['tags']:
            self.assertEqual(1, len(parse_tag(tag)))

    def test_no_vendored_packaging(self):
        with patch.dict(sys.modules, {'pip._vendor.packaging': None}):
            status, stdout, stderr = self.probe()
        self.assertEqual(3, status)
        self.assertEqual('', stdout)
        self.assertIn("unable to import pip's vendored packaging", stderr)

    def test_internal_error(self):
        with patch.object(
            _container_probe, 'probe', side_effect=RuntimeError('boom')
        ):
            status, _, stderr = self.probe()
        self.assertEqual(4, status)
        self.assertEqual('probe failed: RuntimeError: boom\n', stderr)

    def test_runs_as_main(self):
        stdout = StringIO()
        with patch('sys.stdout', stdout):
            with self.assertRaises(SystemExit) as ctx:
                run_path(_container_probe.__file__, run_name='__main__')
        self.assertEqual(0, ctx.exception.code)
        self.assertIn('python', json.loads(stdout.getvalue()))

    def test_runs_isolated_from_source(self):
        """As the engine runs it, python -I -c with the module's source."""
        result = run(
            [sys.executable, '-I', '-c', source(_container_probe)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(list(sys.version_info[:3]), data['python'])


def write_wheel(directory, name='proj-0.1-py3-none-any.whl', metadata=None):
    path = join(directory, name)
    with zipfile.ZipFile(path, 'w') as zf:
        if metadata is not None:
            zf.writestr('proj-0.1.dist-info/METADATA', metadata)
        zf.writestr('proj/__init__.py', '')
    return path


WHEEL_METADATA = '''Metadata-Version: 2.1
Name: proj
Version: 0.1
Requires-Dist: six
Requires-Dist: importlib-metadata (<5)
Provides-Extra: fast

A description that isn't a header.
'''


class TestMetadataScript(TestCase):
    def test_ignore(self):
        with TemporaryDirectory() as tmpdir:
            makedirs(join(tmpdir, 'venv'))
            with open(join(tmpdir, 'venv', 'pyvenv.cfg'), 'w'):
                pass
            for name in ('.tox', 'src', '.git'):
                makedirs(join(tmpdir, name))
            with open(join(tmpdir, 'a.py'), 'w'):
                pass
            names = ['venv', '.tox', 'src', '.git', '__pycache__', 'a.py']
            skipped = []
            self.assertEqual(
                ['venv', '.tox', '__pycache__'],
                make_ignore(tmpdir, skipped)(tmpdir, names),
            )
            self.assertEqual([], skipped)

    @skipIf(geteuid() == 0, 'root can read anything')
    def test_ignore_unreadable(self):
        with TemporaryDirectory() as tmpdir:
            makedirs(join(tmpdir, 'sub', 'locked'))
            makedirs(join(tmpdir, 'sub', 'open'))
            makedirs(join(tmpdir, 'sub', 'listed'))
            for name in ('ok.py', 'sub/.x.swp', 'sub/locked/f'):
                with open(join(tmpdir, name), 'w'):
                    pass
            symlink('missing', join(tmpdir, 'sub', 'dangling'))
            chmod(join(tmpdir, 'sub', '.x.swp'), 0)
            chmod(join(tmpdir, 'sub', 'locked'), 0)
            # Readable, but its entries can't be reached
            chmod(join(tmpdir, 'sub', 'listed'), 0o400)
            try:
                sub = join(tmpdir, 'sub')
                skipped = []
                ignore = make_ignore(tmpdir, skipped)
                self.assertEqual(
                    ['.x.swp', 'locked', 'listed'],
                    ignore(
                        sub, ['.x.swp', 'locked', 'listed', 'open', 'dangling']
                    ),
                )
                self.assertEqual([], ignore(tmpdir, ['ok.py']))
                self.assertEqual(
                    ['sub/.x.swp', 'sub/listed', 'sub/locked'], sorted(skipped)
                )
            finally:
                chmod(join(tmpdir, 'sub', 'locked'), 0o700)
                chmod(join(tmpdir, 'sub', 'listed'), 0o700)

    def test_pip_version(self):
        for version, expected in (
            ('23.0.1', (23, 0)),
            ('22.2', (22, 2)),
            ('25.1b1', (25, 1)),
        ):
            with self.subTest(version=version):
                pip = SimpleNamespace(__version__=version)
                with patch.dict(sys.modules, {'pip': pip}):
                    self.assertEqual(expected, pip_version())
        with patch.dict(sys.modules, {'pip': SimpleNamespace(__version__='x')}):
            with self.assertRaises(ValueError):
                pip_version()

    def test_from_message(self):
        message = Message()
        message['Name'] = 'proj'
        message['Requires-Dist'] = 'a'
        message['Requires-Dist'] = 'b'
        message['Provides-Extra'] = 'fast'
        self.assertEqual(
            {
                'name': 'proj',
                'requires_dist': ['a', 'b'],
                'provides_extra': ['fast'],
            },
            from_message(message),
        )

    def test_read_report(self):
        with TemporaryDirectory() as tmpdir:
            path = join(tmpdir, 'report.json')
            metadata = {'name': 'proj', 'version': '0.1'}
            with open(path, 'w') as fh:
                json.dump({'install': [{'metadata': metadata}]}, fh)
            self.assertEqual(metadata, read_report(path))
            with open(path, 'w') as fh:
                json.dump({'install': []}, fh)
            with self.assertRaises(ValueError) as ctx:
                read_report(path)
            self.assertEqual(
                'expected one project in the report, got 0', str(ctx.exception)
            )

    def test_read_wheel(self):
        with TemporaryDirectory() as tmpdir:
            write_wheel(tmpdir, metadata=WHEEL_METADATA)
            self.assertEqual(
                {
                    'metadata_version': '2.1',
                    'name': 'proj',
                    'version': '0.1',
                    'requires_dist': ['six', 'importlib-metadata (<5)'],
                    'provides_extra': ['fast'],
                },
                read_wheel(tmpdir),
            )

    def test_read_wheel_problems(self):
        with TemporaryDirectory() as tmpdir:
            with self.assertRaises(ValueError) as ctx:
                read_wheel(tmpdir)
            self.assertEqual('expected one wheel, got 0', str(ctx.exception))
            write_wheel(tmpdir)
            with self.assertRaises(ValueError) as ctx:
                read_wheel(tmpdir)
            self.assertEqual(
                'expected one .dist-info/METADATA, got 0', str(ctx.exception)
            )
            write_wheel(tmpdir, name='other-1-py3-none-any.whl')
            with self.assertRaises(ValueError) as ctx:
                read_wheel(tmpdir)
            self.assertEqual('expected one wheel, got 2', str(ctx.exception))

    def build(self, version, call):
        stderr = StringIO()
        with TemporaryDirectory() as work:
            with (
                patch.object(
                    _container_metadata, 'pip_version', return_value=version
                ),
                patch.object(
                    _container_metadata.subprocess, 'call', side_effect=call
                ) as mock_call,
                patch('sys.stderr', stderr),
            ):
                result = build('/tmp/x/src', work)
            # pip's output goes to stderr, stdout carries the result
            self.assertIs(stderr, mock_call.call_args.kwargs['stdout'])
            return result, mock_call, work

    def test_build_with_report(self):
        metadata = {'name': 'proj', 'version': '0.1'}

        def call(cmd, stdout):
            with open(cmd[cmd.index('--report') + 1], 'w') as fh:
                json.dump({'install': [{'metadata': metadata}]}, fh)
            return 0

        result, mock_call, work = self.build((22, 2), call)
        self.assertEqual(metadata, result)
        mock_call.assert_called_once()
        self.assertEqual(
            [
                sys.executable,
                '-m',
                'pip',
                'install',
                '--dry-run',
                '--no-deps',
                '--ignore-installed',
                # proviso doesn't check it on the host either
                '--ignore-requires-python',
                '--report',
                join(work, 'report.json'),
                '/tmp/x/src',
            ],
            mock_call.call_args.args[0],
        )

    def test_build_with_wheel(self):
        def call(cmd, stdout):
            directory = cmd[cmd.index('--wheel-dir') + 1]
            makedirs(directory)
            write_wheel(directory, metadata=WHEEL_METADATA)
            return 0

        result, mock_call, work = self.build((22, 1), call)
        self.assertEqual('proj', result['name'])
        self.assertEqual(
            [
                sys.executable,
                '-m',
                'pip',
                'wheel',
                '--no-deps',
                '--ignore-requires-python',
                '--wheel-dir',
                join(work, 'wheels'),
                '/tmp/x/src',
            ],
            mock_call.call_args.args[0],
        )

    def test_build_failed(self):
        for version in ((22, 2), (21, 0)):
            with self.subTest(version=version):
                result, _, _ = self.build(version, lambda cmd, stdout: 1)
                self.assertIsNone(result)

    def main(self, argv, build_result=None):
        stdout = StringIO()
        stderr = StringIO()
        copies = []

        def fake_build(source, work):
            copies.append(source)
            self.assertTrue(isdir(join(source, 'pkg')))
            self.assertFalse(isdir(join(source, '.tox')))
            return build_result

        with (
            patch.object(_container_metadata, 'build', side_effect=fake_build),
            patch('sys.stdout', stdout),
            patch('sys.stderr', stderr),
        ):
            status = _container_metadata.run(argv)
        return status, stdout.getvalue(), stderr.getvalue(), copies

    def test_main(self):
        with TemporaryDirectory() as src:
            makedirs(join(src, 'pkg'))
            makedirs(join(src, '.tox'))
            status, stdout, _, copies = self.main(
                ['-c', src], build_result={'name': 'proj'}
            )
        self.assertEqual(EXIT_OK, status)
        self.assertEqual({'name': 'proj', 'unreadable': []}, json.loads(stdout))
        # Built from a copy, not the source
        self.assertNotEqual(src, copies[0])

    @skipIf(geteuid() == 0, 'root can read anything')
    def test_main_unreadable(self):
        copied = {}

        def fake_build(source, work):
            for _, dirs, files in walk(source):
                copied.setdefault('dirs', []).extend(dirs)
                copied.setdefault('files', []).extend(files)
            return {'name': 'proj'}

        with TemporaryDirectory() as src:
            makedirs(join(src, 'pkg'))
            makedirs(join(src, 'config', 'private'))
            for name in ('pkg/a.py', 'config/.ips.yaml.swp', '.env'):
                with open(join(src, name), 'w'):
                    pass
            with open(join(src, 'config', 'private', 'k'), 'w'):
                pass
            chmod(join(src, 'config', '.ips.yaml.swp'), 0)
            chmod(join(src, '.env'), 0)
            chmod(join(src, 'config', 'private'), 0)
            stdout = StringIO()
            try:
                with (
                    patch.object(
                        _container_metadata, 'build', side_effect=fake_build
                    ),
                    patch('sys.stdout', stdout),
                ):
                    status = _container_metadata.run(['-c', src])
            finally:
                chmod(join(src, 'config', 'private'), 0o700)
        self.assertEqual(EXIT_OK, status)
        self.assertEqual(
            {
                'name': 'proj',
                'unreadable': [
                    '.env',
                    'config/.ips.yaml.swp',
                    'config/private',
                ],
            },
            json.loads(stdout.getvalue()),
        )
        self.assertEqual(['a.py'], copied['files'])
        self.assertEqual(['config', 'pkg'], sorted(copied['dirs']))

    @skipIf(geteuid() == 0, 'root can read anything')
    def test_main_unreadable_build_file(self):
        for name in ('pyproject.toml', 'setup.cfg', 'setup.py'):
            with self.subTest(name=name), TemporaryDirectory() as src:
                makedirs(join(src, 'pkg'))
                for path in (name, join('pkg', 'setup.py'), '.env'):
                    with open(join(src, path), 'w'):
                        pass
                chmod(join(src, name), 0)
                chmod(join(src, '.env'), 0)
                status, stdout, stderr, copies = self.main(
                    ['-c', src], build_result={'name': 'proj'}
                )
                self.assertEqual(EXIT_BUILD_FAILED, status)
                self.assertEqual('', stdout)
                self.assertEqual(
                    f"The container's user can't read {name}, which the "
                    'build needs; make it readable by others\n',
                    stderr,
                )
                # Never built
                self.assertEqual([], copies)

    @skipIf(geteuid() == 0, 'root can read anything')
    def test_main_unreadable_nested_build_file(self):
        # Only the top-level files define the project
        with TemporaryDirectory() as src:
            makedirs(join(src, 'pkg'))
            with open(join(src, 'pkg', 'setup.py'), 'w'):
                pass
            chmod(join(src, 'pkg', 'setup.py'), 0)
            status, stdout, _, _ = self.main(
                ['-c', src], build_result={'name': 'proj'}
            )
        self.assertEqual(EXIT_OK, status)
        self.assertEqual(
            {'name': 'proj', 'unreadable': ['pkg/setup.py']}, json.loads(stdout)
        )

    def test_main_build_failed(self):
        with TemporaryDirectory() as src:
            makedirs(join(src, 'pkg'))
            status, stdout, _, _ = self.main(['-c', src])
        self.assertEqual(EXIT_BUILD_FAILED, status)
        self.assertEqual('', stdout)

    def test_main_usage(self):
        status, stdout, stderr, _ = self.main(['-c'])
        self.assertEqual(EXIT_USAGE, status)
        self.assertEqual('usage: -c DIRECTORY\n', stderr)

    def test_main_internal_error(self):
        with TemporaryDirectory() as tmpdir:
            missing = join(tmpdir, 'missing')
            status, stdout, stderr, _ = self.main(['-c', missing])
        self.assertEqual(EXIT_INTERNAL, status)
        self.assertEqual('', stdout)
        self.assertTrue(stderr.startswith('metadata build failed: '))

    def test_runs_as_main(self):
        stderr = StringIO()
        with patch('sys.argv', ['-c']), patch('sys.stderr', stderr):
            with self.assertRaises(SystemExit) as ctx:
                run_path(_container_metadata.__file__, run_name='__main__')
        self.assertEqual(EXIT_USAGE, ctx.exception.code)
