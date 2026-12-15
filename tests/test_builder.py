import sys
from email.message import Message
from importlib.util import module_from_spec, spec_from_file_location
from os.path import join
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest import TestCase
from unittest.mock import MagicMock, mock_open, patch

from build import BuildBackendException
from packaging.metadata import InvalidMetadata, Metadata
from packaging.requirements import Requirement
from packaging.version import Version

from proviso import builder
from proviso.builder import (
    Builder,
    _runner,
    build_failure_reason,
    build_sdist_metadata,
    sdist_pkg_info_metadata,
    static_project_metadata,
)


class TestRunner(TestCase):
    def test_runner_basic_command(self):
        """Test that _runner executes a basic command."""
        cmd = ['echo', 'test']

        with patch('proviso.builder.run') as mock_run:
            _runner(cmd)

            # Verify run was called with correct arguments
            mock_run.assert_called_once()
            call_args = mock_run.call_args

            self.assertEqual(cmd, call_args[0][0])
            self.assertIsNone(call_args[1]['cwd'])
            self.assertTrue(call_args[1]['capture_output'])
            self.assertTrue(call_args[1]['check'])

    def test_runner_with_cwd(self):
        """Test that _runner passes cwd correctly."""
        cmd = ['echo', 'test']
        cwd = '/some/directory'

        with patch('proviso.builder.run') as mock_run:
            _runner(cmd, cwd=cwd)

            call_args = mock_run.call_args
            self.assertEqual(cwd, call_args[1]['cwd'])

    def test_runner_with_extra_environ(self):
        """Test that _runner merges extra environment variables."""
        cmd = ['echo', 'test']
        extra_environ = {
            'TEST_VAR': 'test_value',
            'ANOTHER_VAR': 'another_value',
        }

        with patch('proviso.builder.run') as mock_run:
            with patch('proviso.builder.environ', {'EXISTING': 'value'}):
                _runner(cmd, extra_environ=extra_environ)

                call_args = mock_run.call_args
                env = call_args[1]['env']

                # Should have both existing and new variables
                self.assertEqual('value', env['EXISTING'])
                self.assertEqual('test_value', env['TEST_VAR'])
                self.assertEqual('another_value', env['ANOTHER_VAR'])

    def test_runner_preserves_existing_environ(self):
        """Test that _runner preserves existing environment variables."""
        cmd = ['echo', 'test']

        with patch('proviso.builder.run') as mock_run:
            with patch(
                'proviso.builder.environ', {'VAR1': 'val1', 'VAR2': 'val2'}
            ):
                _runner(cmd)

                call_args = mock_run.call_args
                env = call_args[1]['env']

                # Should preserve existing environment
                self.assertEqual('val1', env['VAR1'])
                self.assertEqual('val2', env['VAR2'])

    def test_runner_withholds_index_urls(self):
        """Test that _runner doesn't pass index URLs, which may hold
        credentials, to the build backend."""
        environment = {
            'PROVISO_INDEX_URL': 'https://user:token@example.com/simple/',
            'PROVISO_EXTRA_INDEX_URL': 'https://user:token@example.net/simple/',
            'PATH': '/usr/bin',
        }

        with patch('proviso.builder.run') as mock_run:
            with patch('proviso.builder.environ', environment):
                _runner(['echo', 'test'], extra_environ={'EXTRA': 'x'})

                env = mock_run.call_args[1]['env']

                self.assertNotIn('PROVISO_INDEX_URL', env)
                self.assertNotIn('PROVISO_EXTRA_INDEX_URL', env)
                self.assertEqual('/usr/bin', env['PATH'])
                self.assertEqual('x', env['EXTRA'])
        # The process's own environment isn't modified
        self.assertIn('PROVISO_INDEX_URL', environment)
        self.assertIn('PROVISO_EXTRA_INDEX_URL', environment)


class TestBuilder(TestCase):
    def test_init_sets_directory(self):
        """Test that Builder.__init__ sets the directory."""
        directory = '/path/to/project'
        builder = Builder(directory)

        self.assertEqual(directory, builder.directory)

    def test_metadata_builds_and_parses(self):
        """Test that metadata property builds and parses project metadata."""
        directory = '/path/to/project'
        builder = Builder(directory)

        # Sample METADATA content
        metadata_content = """Metadata-Version: 2.1
Name: test-package
Version: 1.0.0
Summary: A test package
Author: Test Author
Author-email: test@example.com
Requires-Dist: requests>=2.0.0
Requires-Dist: pytest>=7.0.0; extra == "dev"
Provides-Extra: dev
"""

        # Mock the temporary directory and file operations
        mock_tmpdir = '/tmp/test_tmpdir'
        metadata_path = '/tmp/metadata_path'

        with patch('proviso.builder.TemporaryDirectory') as mock_tempdir:
            # Setup TemporaryDirectory context manager
            mock_tempdir_cm = MagicMock()
            mock_tempdir_cm.__enter__.return_value = mock_tmpdir
            mock_tempdir.return_value = mock_tempdir_cm

            with patch(
                'proviso.builder.ProjectBuilder'
            ) as mock_project_builder:
                # Setup ProjectBuilder mock
                mock_pb_instance = MagicMock()
                mock_pb_instance.metadata_path.return_value = metadata_path
                mock_project_builder.return_value = mock_pb_instance

                with patch(
                    'builtins.open', mock_open(read_data=metadata_content)
                ):
                    metadata = builder.metadata

                    # Verify ProjectBuilder was instantiated correctly
                    mock_project_builder.assert_called_once_with(
                        directory, runner=_runner
                    )

                    # Verify metadata_path was called with tmpdir
                    mock_pb_instance.metadata_path.assert_called_once_with(
                        mock_tmpdir
                    )

                    # Verify metadata was parsed correctly
                    self.assertIsInstance(metadata, Metadata)
                    self.assertEqual('test-package', metadata.name)
                    self.assertEqual('1.0.0', str(metadata.version))
                    self.assertEqual('A test package', metadata.summary)

    def test_metadata_cached(self):
        """Test that metadata property is cached."""
        directory = '/path/to/project'
        builder = Builder(directory)

        metadata_content = """Metadata-Version: 2.1
Name: test-package
Version: 1.0.0
"""

        mock_tmpdir = '/tmp/test_tmpdir'
        metadata_path = '/tmp/metadata_path'

        with patch('proviso.builder.TemporaryDirectory') as mock_tempdir:
            mock_tempdir_cm = MagicMock()
            mock_tempdir_cm.__enter__.return_value = mock_tmpdir
            mock_tempdir.return_value = mock_tempdir_cm

            with patch(
                'proviso.builder.ProjectBuilder'
            ) as mock_project_builder:
                mock_pb_instance = MagicMock()
                mock_pb_instance.metadata_path.return_value = metadata_path
                mock_project_builder.return_value = mock_pb_instance

                with patch(
                    'builtins.open', mock_open(read_data=metadata_content)
                ):
                    # First access
                    metadata1 = builder.metadata

                    # Second access
                    metadata2 = builder.metadata

                    # ProjectBuilder should only be called once due to caching
                    mock_project_builder.assert_called_once()

                    # Both should return same object
                    self.assertIs(metadata1, metadata2)

    def test_metadata_with_complex_dependencies(self):
        """Test metadata parsing with complex dependency specifications."""
        directory = '/path/to/project'
        builder = Builder(directory)

        metadata_content = """Metadata-Version: 2.1
Name: complex-package
Version: 2.5.3
Requires-Dist: requests>=2.0.0,<3.0.0
Requires-Dist: numpy>=1.20.0; python_version>='3.8'
Requires-Dist: pytest>=7.0.0; extra == "test"
Requires-Dist: black>=22.0.0; extra == "dev"
Requires-Dist: mypy>=0.950; extra == "dev"
Provides-Extra: test
Provides-Extra: dev
"""

        mock_tmpdir = '/tmp/test_tmpdir'
        metadata_path = '/tmp/metadata_path'

        with patch('proviso.builder.TemporaryDirectory') as mock_tempdir:
            mock_tempdir_cm = MagicMock()
            mock_tempdir_cm.__enter__.return_value = mock_tmpdir
            mock_tempdir.return_value = mock_tempdir_cm

            with patch(
                'proviso.builder.ProjectBuilder'
            ) as mock_project_builder:
                mock_pb_instance = MagicMock()
                mock_pb_instance.metadata_path.return_value = metadata_path
                mock_project_builder.return_value = mock_pb_instance

                with patch(
                    'builtins.open', mock_open(read_data=metadata_content)
                ):
                    metadata = builder.metadata

                    # Verify complex metadata was parsed
                    self.assertEqual('complex-package', metadata.name)
                    self.assertEqual('2.5.3', str(metadata.version))

                    # Verify dependencies
                    self.assertIsNotNone(metadata.requires_dist)
                    dep_names = [
                        str(d)
                        .split(';')[0]
                        .split('>=')[0]
                        .split('<')[0]
                        .strip()
                        for d in metadata.requires_dist
                    ]
                    self.assertIn('requests', dep_names)
                    self.assertIn('numpy', dep_names)
                    self.assertIn('pytest', dep_names)

                    # Verify extras
                    self.assertIn('test', metadata.provides_extra)
                    self.assertIn('dev', metadata.provides_extra)

    def test_metadata_opens_correct_file(self):
        """Test that metadata opens the METADATA file in the correct location."""
        directory = '/path/to/project'
        builder = Builder(directory)

        metadata_content = """Metadata-Version: 2.1
Name: test-package
Version: 1.0.0
"""

        mock_tmpdir = '/tmp/test_tmpdir'
        metadata_path = '/tmp/metadata_path'

        with patch('proviso.builder.TemporaryDirectory') as mock_tempdir:
            mock_tempdir_cm = MagicMock()
            mock_tempdir_cm.__enter__.return_value = mock_tmpdir
            mock_tempdir.return_value = mock_tempdir_cm

            with patch(
                'proviso.builder.ProjectBuilder'
            ) as mock_project_builder:
                mock_pb_instance = MagicMock()
                mock_pb_instance.metadata_path.return_value = metadata_path
                mock_project_builder.return_value = mock_pb_instance

                with patch(
                    'builtins.open', mock_open(read_data=metadata_content)
                ) as mock_file:
                    with patch(
                        'proviso.builder.join',
                        return_value='/expected/path/METADATA',
                    ) as mock_join:
                        builder.metadata

                        # Verify join was called with correct arguments
                        mock_join.assert_called_once_with(
                            metadata_path, 'METADATA'
                        )

                        # Verify file was opened at the joined path
                        mock_file.assert_called_once_with(
                            '/expected/path/METADATA'
                        )


class TestBuildSdistMetadata(TestCase):
    def test_requires_dist(self):
        message = Message()
        message['Name'] = 'foo'
        message['Requires-Dist'] = 'six'
        message['Requires-Dist'] = 'pytest; extra == "test"'
        with patch(
            'proviso.builder.project_wheel_metadata', return_value=message
        ) as mock_metadata:
            metadata = build_sdist_metadata('/src')
        mock_metadata.assert_called_once_with('/src', isolated=True)
        self.assertEqual(
            [Requirement('six'), Requirement('pytest; extra == "test"')],
            metadata.requires_dist,
        )

    def test_no_requires_dist(self):
        with patch(
            'proviso.builder.project_wheel_metadata', return_value=Message()
        ):
            metadata = build_sdist_metadata('/src')
        self.assertEqual([], metadata.requires_dist)

    def test_withholds_index_urls(self):
        fake = {
            'PROVISO_INDEX_URL': 'https://u:p@one/simple',
            'PROVISO_EXTRA_INDEX_URL': 'https://u:p@two/simple',
            'HOME': '/home/user',
        }
        original = dict(fake)
        seen = []

        def project_wheel_metadata(*args, **kwargs):
            seen.append(dict(fake))
            return Message()

        with (
            patch('proviso.builder.environ', fake),
            patch(
                'proviso.builder.project_wheel_metadata',
                side_effect=project_wheel_metadata,
            ),
        ):
            build_sdist_metadata('/src')
        self.assertEqual([{'HOME': '/home/user'}], seen)
        self.assertEqual(original, fake)

    def test_restores_index_urls_on_error(self):
        fake = {
            'PROVISO_INDEX_URL': 'https://u:p@one/simple',
            'PROVISO_EXTRA_INDEX_URL': 'https://u:p@two/simple',
            'HOME': '/home/user',
        }
        original = dict(fake)
        with (
            patch('proviso.builder.environ', fake),
            patch(
                'proviso.builder.project_wheel_metadata',
                side_effect=RuntimeError('boom'),
            ),
        ):
            with self.assertRaises(RuntimeError):
                build_sdist_metadata('/src')
        self.assertEqual(original, fake)

    def test_index_urls_unset(self):
        fake = {'HOME': '/home/user'}
        with (
            patch('proviso.builder.environ', fake),
            patch(
                'proviso.builder.project_wheel_metadata', return_value=Message()
            ),
        ):
            build_sdist_metadata('/src')
        self.assertEqual({'HOME': '/home/user'}, fake)


class TestSdistPkgInfoMetadata(TestCase):
    def test_missing_metadata_version_is_unreliable(self):
        with TemporaryDirectory() as tmpdir:
            with open(join(tmpdir, 'PKG-INFO'), 'w') as fh:
                fh.write('Name: foo\nVersion: 1.0\nRequires-Dist: six\n')
            self.assertIsNone(sdist_pkg_info_metadata(tmpdir))


class TestBuildFailureReason(TestCase):
    def test_plain_exception(self):
        self.assertEqual('boom', build_failure_reason(ValueError('boom')))

    def test_exception_without_message(self):
        self.assertEqual('ValueError()', build_failure_reason(ValueError()))

    def test_called_process_error_text_output(self):
        error = CalledProcessError(1, ['pip'], output='pip output')
        reason = build_failure_reason(error)
        self.assertIn('captured stdout:', reason)
        self.assertIn('pip output', reason)
        self.assertNotIn('captured stderr:', reason)

    def test_wrapped_called_process_error_bytes_output(self):
        error = CalledProcessError(1, ['python'], stderr=b'bad \xff backend')
        reason = build_failure_reason(
            BuildBackendException(error, 'Backend failed')
        )
        self.assertTrue(reason.startswith('Backend failed'))
        self.assertNotIn('captured stdout:', reason)
        self.assertIn('captured stderr:', reason)
        self.assertIn('bad � backend', reason)


PROJECT = '[project]\nname = "demo"\nversion = "1.0"\n'


class TestStaticProjectMetadata(TestCase):
    def metadata(self, pyproject=None, files=()):
        """Write pyproject.toml, when given, and empty files, return the
        result and the mocked log."""
        with TemporaryDirectory() as tmpdir:
            if pyproject is not None:
                if isinstance(pyproject, str):
                    pyproject = pyproject.encode('utf-8')
                with open(join(tmpdir, 'pyproject.toml'), 'wb') as fh:
                    fh.write(pyproject)
            for name in files:
                with open(join(tmpdir, name), 'w') as fh:
                    fh.write('')
            with patch('proviso.builder.log') as mock_log:
                result = static_project_metadata(tmpdir)
        return result, mock_log

    def assertBuilt(self, pyproject, reason, files=()):
        result, mock_log = self.metadata(pyproject, files)
        self.assertIsNone(result)
        mock_log.debug.assert_called_once()
        message = mock_log.debug.call_args.args[0]
        self.assertTrue(
            message.startswith('Building the project metadata: '), message
        )
        self.assertIn(reason, message)

    def assertStatic(self, pyproject, files=()):
        result, mock_log = self.metadata(pyproject, files)
        self.assertIsNotNone(result)
        mock_log.debug.assert_not_called()
        return result

    def test_no_pyproject(self):
        self.assertBuilt(None, 'there is no pyproject.toml')

    def test_unparseable(self):
        self.assertBuilt('[project\n', 'pyproject.toml could not be read')
        # Not UTF-8
        self.assertBuilt(
            b'[project]\nname = "\xff"\n', 'pyproject.toml could not be read'
        )

    def test_unreadable(self):
        with TemporaryDirectory() as tmpdir:
            with open(join(tmpdir, 'pyproject.toml'), 'w') as fh:
                fh.write(PROJECT)
            with (
                patch(
                    'proviso.builder.open', side_effect=PermissionError('no')
                ),
                patch('proviso.builder.log') as mock_log,
            ):
                self.assertIsNone(static_project_metadata(tmpdir))
        self.assertEqual(
            'Building the project metadata: pyproject.toml could not be '
            'read: no',
            mock_log.debug.call_args.args[0],
        )

    def test_no_project_table(self):
        for pyproject in (
            '[build-system]\nrequires = ["setuptools"]\n',
            'project = "demo"\n',
        ):
            with self.subTest(pyproject=pyproject):
                self.assertBuilt(
                    pyproject, 'pyproject.toml has no [project] table'
                )

    def test_name(self):
        for project in (
            '[project]\nversion = "1.0"\n',
            '[project]\nname = ""\nversion = "1.0"\n',
            '[project]\nname = 1\nversion = "1.0"\n',
        ):
            with self.subTest(project=project):
                self.assertBuilt(project, '[project] has no name')
        self.assertBuilt(
            '[project]\nname = "my project"\nversion = "1.0"\n',
            "[project] name 'my project' is invalid",
        )

    def test_dynamic_not_a_list_of_strings(self):
        for dynamic in ('"version"', '[1]'):
            with self.subTest(dynamic=dynamic):
                self.assertBuilt(
                    f'{PROJECT}dynamic = {dynamic}\n',
                    '[project] dynamic is not a list of strings',
                )

    def test_dynamic_keys(self):
        for key in ('name', 'dependencies', 'optional-dependencies'):
            with self.subTest(key=key):
                # Static as well doesn't matter, PEP 808 lets the backend
                # add to a list
                self.assertBuilt(
                    f'{PROJECT}dependencies = []\n'
                    f'optional-dependencies = {{}}\n'
                    f'dynamic = ["{key}"]\n',
                    f'[project] {key} is dynamic',
                )

    def test_dependencies_not_a_list_of_strings(self):
        for dependencies in ('"six"', '["six", 1]'):
            with self.subTest(dependencies=dependencies):
                self.assertBuilt(
                    f'{PROJECT}dependencies = {dependencies}\n',
                    '[project] dependencies is not a list of strings',
                )

    def test_optional_dependencies_not_a_table_of_lists(self):
        for optional in ('["six"]', '{ test = "six" }', '{ test = [1] }'):
            with self.subTest(optional=optional):
                self.assertBuilt(
                    f'{PROJECT}optional-dependencies = {optional}\n',
                    '[project] optional-dependencies is not a table of '
                    'lists of strings',
                )

    def test_placeholders(self):
        """hatchling formats {...} and pdm-backend expands ${VAR}."""
        for requirement in (
            "pkg @ {root:uri}/pkg",
            "six; platform_release == '{env:RELEASE}'",
            "six; platform_release == '${RELEASE}'",
        ):
            quoted = requirement.replace('"', '\\"')
            for project in (
                f'{PROJECT}dependencies = ["{quoted}"]\n',
                f'{PROJECT}dependencies = []\n'
                f'optional-dependencies = {{ test = ["{quoted}"] }}\n',
            ):
                with self.subTest(project=project):
                    self.assertBuilt(
                        project,
                        '[project] has a dependency with a {, which the '
                        'build backend may replace',
                    )

    def test_poetry_dependencies(self):
        """poetry-core 2 takes dependencies and extras from [tool.poetry]
        when [project] declares none."""
        for poetry in (
            '[tool.poetry.dependencies]\nrequests = "^2.0"\n',
            '[tool.poetry.dependencies]\nPython = "^3.10"\nsix = "*"\n',
            '[tool.poetry.extras]\nfast = ["ujson"]\n',
            '[tool]\npoetry = "x"\n',
            '[tool.poetry]\ndependencies = ["requests"]\n',
            '[tool.poetry]\nextras = ["fast"]\n',
        ):
            with self.subTest(poetry=poetry):
                self.assertBuilt(
                    f'{PROJECT}{poetry}',
                    '[tool.poetry] declares dependencies or extras',
                )
        # tool itself of the wrong type
        self.assertBuilt(
            'tool = 1\n[project]\nname = "demo"\nversion = "1.0"\n',
            '[tool.poetry] declares dependencies or extras',
        )
        # Only python, or empty extras, declare nothing
        for poetry in (
            '[tool.poetry.dependencies]\npython = "^3.10"\n',
            '[tool.poetry.extras]\n',
            '[tool.poetry]\nname = "demo"\n',
            '[tool.black]\nline-length = 80\n',
        ):
            with self.subTest(poetry=poetry):
                self.assertStatic(f'{PROJECT}{poetry}')

    def test_missing_keys_with_setup_files(self):
        """An older setuptools takes a missing key from setup.py or
        setup.cfg."""
        for name in ('setup.py', 'setup.cfg'):
            for keys, missing in (
                ('dependencies = []\n', 'optional-dependencies'),
                ('optional-dependencies = {}\n', 'dependencies'),
                ('', 'dependencies or optional-dependencies'),
            ):
                with self.subTest(name=name, keys=keys):
                    self.assertBuilt(
                        f'{PROJECT}{keys}',
                        f'[project] has no {missing}, which an older '
                        f'setuptools takes from {name}',
                        files=(name,),
                    )
        # Both present, the setup files can't add to them
        for name in ('setup.py', 'setup.cfg'):
            with self.subTest(name=name):
                metadata = self.assertStatic(
                    f'{PROJECT}dependencies = ["six"]\n'
                    'optional-dependencies = {}\n',
                    files=(name,),
                )
                self.assertEqual([Requirement('six')], metadata.requires_dist)

    def test_version(self):
        for project, reason in (
            ('[project]\nname = "demo"\n', '[project] has no version'),
            (
                '[project]\nname = "demo"\nversion = 1\n',
                '[project] version is not a string',
            ),
            (
                '[project]\nname = "demo"\nversion = "one"\n',
                "[project] version 'one' is invalid",
            ),
            (
                f'{PROJECT}dynamic = ["version"]\n',
                '[project] version is both static and dynamic',
            ),
        ):
            with self.subTest(project=project):
                self.assertBuilt(project, reason)

    def test_invalid_requirement(self):
        for project in (
            f'{PROJECT}dependencies = ["six >>> 1"]\n',
            f'{PROJECT}optional-dependencies = {{ test = ["six >>> 1"] }}\n',
        ):
            with self.subTest(project=project):
                self.assertBuilt(
                    project, '[project] has an invalid requirement: '
                )

    def test_invalid_extra(self):
        for extra in ('"-test"', '"te.st!"', '""'):
            with self.subTest(extra=extra):
                self.assertBuilt(
                    f'{PROJECT}[project.optional-dependencies]\n'
                    f'{extra} = []\n',
                    '[project] optional-dependencies has an invalid extra',
                )

    def test_clashing_extras(self):
        self.assertBuilt(
            f'{PROJECT}[project.optional-dependencies]\n'
            'Foo_Bar = []\nfoo-bar = []\n',
            "[project] optional-dependencies has the extra 'foo-bar' more "
            'than once',
        )

    def test_static(self):
        metadata = self.assertStatic('''[project]
name = "Demo_Pkg"
version = "1.0"
dependencies = ["six", "importlib-metadata (<5)"]

[project.optional-dependencies]
test = ["pytest", "tomli; python_version < '3.11'"]
Foo_Bar = ["demo-pkg[test]", "attrs>=23"]
''')
        self.assertEqual('Demo_Pkg', metadata.name)
        self.assertEqual(Version('1.0'), metadata.version)
        self.assertEqual(['test', 'foo-bar'], metadata.provides_extra)
        self.assertEqual(
            [
                'six',
                'importlib-metadata<5',
                'pytest; extra == "test"',
                'tomli; python_version < "3.11" and extra == "test"',
                # Self-references are kept, the resolver handles them
                'demo-pkg[test]; extra == "foo-bar"',
                'attrs>=23; extra == "foo-bar"',
            ],
            [str(r) for r in metadata.requires_dist],
        )
        tomli = metadata.requires_dist[3]
        for python_version, extra, expected in (
            ('3.10', 'test', True),
            ('3.10', '', False),
            ('3.10', 'foo-bar', False),
            ('3.11', 'test', False),
        ):
            with self.subTest(python_version=python_version, extra=extra):
                self.assertEqual(
                    expected,
                    tomli.marker.evaluate(
                        {'python_version': python_version, 'extra': extra}
                    ),
                )
        # Matched against a non-normalized extra too
        self.assertTrue(
            metadata.requires_dist[5].marker.evaluate({'extra': 'Foo_Bar'})
        )

    def test_marker_precedence(self):
        """An existing marker is grouped before the extra is added."""
        metadata = self.assertStatic(
            f'{PROJECT}[project.optional-dependencies]\n'
            'win = ["pywin32; os_name == \\"nt\\" or os_name == \\"ce\\""]\n'
        )
        marker = metadata.requires_dist[0].marker
        for os_name in ('nt', 'ce'):
            with self.subTest(os_name=os_name):
                self.assertFalse(
                    marker.evaluate({'os_name': os_name, 'extra': ''})
                )
                self.assertTrue(
                    marker.evaluate({'os_name': os_name, 'extra': 'win'})
                )
        self.assertFalse(marker.evaluate({'os_name': 'posix', 'extra': 'win'}))

    def test_minimal(self):
        """Without dependencies or extras there are none."""
        metadata = self.assertStatic(PROJECT)
        self.assertEqual('demo', metadata.name)
        self.assertEqual([], metadata.requires_dist)
        self.assertEqual([], metadata.provides_extra)

    def test_dynamic_version(self):
        metadata = self.assertStatic(
            '[project]\nname = "demo"\ndynamic = ["version", "readme"]\n'
            'dependencies = ["six"]\n'
        )
        self.assertEqual([Requirement('six')], metadata.requires_dist)
        with self.assertRaises(InvalidMetadata):
            metadata.version


class TestTomlFallback(TestCase):
    def test_tomli_without_tomllib(self):
        """Python 3.10 has no tomllib, tomli is used instead."""
        fake = ModuleType('tomli')
        fake.load = MagicMock(name='load')
        spec = spec_from_file_location(
            'proviso_builder_tomli', builder.__file__
        )
        module = module_from_spec(spec)
        with patch.dict(sys.modules, {'tomllib': None, 'tomli': fake}):
            spec.loader.exec_module(module)
        self.assertIs(fake.load, module.toml_load)
