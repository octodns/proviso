import json
from argparse import ArgumentTypeError
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from io import StringIO
from os.path import join
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, PropertyMock
from unittest.mock import call as mock_call
from unittest.mock import patch

import httpx2
from build import BuildBackendException
from packaging.markers import default_environment
from packaging.metadata import Metadata
from packaging.requirements import Requirement
from packaging.version import Version
from resolvelib import (
    AbstractProvider,
    BaseReporter,
    ResolutionImpossible,
    ResolutionTooDeep,
)
from resolvelib import Resolver as ResolveLibResolver
from resolvelib.structs import RequirementInformation

from proviso import _container_metadata, _container_probe
from proviso.container import (
    DEFAULT_IMAGE,
    ContainerError,
    ContainerTarget,
    Engine,
    SdistBuilder,
)
from proviso.environment import TargetEnvironment
from proviso.main import (
    _map_in_order,
    build_project_metadata,
    cache_db_setting,
    container_targets,
    find_requirements,
    format_and_print_metadata,
    image_template,
    index_urls_setting,
    non_negative_int,
    parse_and_validate_args,
    parse_args,
    resolve_and_write,
    select_extras,
    write_requirements_to_file,
)
from proviso.resolver import (
    Candidate,
    MetadataUnavailableError,
    Resolver,
    UnsupportedRequirementError,
)

PYPI = 'https://pypi.org/simple/'


class TestBuildProjectMetadata(TestCase):
    def test_successful_build(self):
        """Test successful metadata build."""
        directory = '/path/to/project'
        mock_metadata = MagicMock()
        mock_metadata.name = 'test-package'

        with patch('proviso.main.Builder') as mock_builder_class:
            mock_builder_instance = MagicMock()
            mock_builder_instance.metadata = mock_metadata
            mock_builder_class.return_value = mock_builder_instance

            result = build_project_metadata(directory)

            # Verify Builder was instantiated correctly
            mock_builder_class.assert_called_once_with(directory)

            # Verify metadata was returned
            self.assertEqual(mock_metadata, result)

    def test_build_backend_exception(self):
        """Test that BuildBackendException causes exit."""
        directory = '/path/to/project'

        # Create a mock CalledProcessError
        mock_cpe = CalledProcessError(1, ['cmd'])
        mock_cpe.output = b'stdout output'
        mock_cpe.stderr = b'stderr output'

        # Create BuildBackendException with the CalledProcessError
        mock_exception = BuildBackendException(mock_cpe)

        with patch('proviso.main.Builder') as mock_builder_class:
            mock_builder_instance = MagicMock()
            mock_builder_instance.metadata
            type(mock_builder_instance).metadata = property(
                lambda self: (_ for _ in ()).throw(mock_exception)
            )
            mock_builder_class.return_value = mock_builder_instance

            with patch('proviso.main.exit') as mock_exit:
                with patch('proviso.main.log') as mock_log:
                    build_project_metadata(directory)

                    # Verify error was logged
                    mock_log.error.assert_called_once()
                    error_msg = mock_log.error.call_args[0][0]
                    self.assertIn('Failed to build project', error_msg)
                    self.assertIn('stdout output', error_msg)
                    self.assertIn('stderr output', error_msg)

                    # Verify exit was called with code 1
                    mock_exit.assert_called_once_with(1)


class TestSelectExtras(TestCase):
    def select(self, extras, provides_extra):
        args = SimpleNamespace(extras=extras)
        with (
            patch('proviso.main.exit', side_effect=SystemExit) as mock_exit,
            patch('proviso.main.log') as mock_log,
        ):
            try:
                return select_extras(args, provides_extra), mock_log
            except SystemExit:
                mock_exit.assert_called_once_with(1)
                return None, mock_log

    def test_canonical_names(self):
        """Requested extras match by canonical name, which is returned."""
        result, _ = self.select('Foo_Bar, test', ['foo-bar', 'test'])
        self.assertEqual({'foo-bar', 'test'}, result)
        # Against a non-normalized extra too
        result, _ = self.select('foo-bar', ['Foo_Bar'])
        self.assertEqual({'foo-bar'}, result)

    def test_invalid(self):
        result, mock_log = self.select('Foo_Bar,Nope', ['foo-bar'])
        self.assertIsNone(result)
        mock_log.error.assert_called_once_with(
            'Invalid extras requested: Nope. Available extras: foo-bar'
        )


class TestFormatAndPrintMetadata(TestCase):
    def test_formats_and_logs_metadata(self):
        """Test that metadata is formatted and logged."""
        mock_metadata = MagicMock()
        mock_metadata.name = 'my-package'
        mock_metadata.version = '1.0.0'
        extras = ['dev', 'test']
        python_versions = ['3.9', '3.10', '3.11']

        with patch('proviso.main.log') as mock_log:
            format_and_print_metadata(mock_metadata, extras, python_versions)

            # Verify log.info was called
            mock_log.info.assert_called_once()
            log_msg = mock_log.info.call_args[0][0]

            # Verify message contains expected information
            self.assertIn('my-package', log_msg)
            self.assertIn('1.0.0', log_msg)
            self.assertIn('dev, test', log_msg)
            self.assertIn('3.9, 3.10, 3.11', log_msg)

    def test_dynamic_version(self):
        """Static metadata has no version when it's dynamic."""
        metadata = Metadata.from_raw({'name': 'my-package'}, validate=False)
        with patch('proviso.main.log') as mock_log:
            format_and_print_metadata(metadata, [], ['3.12'])
        mock_log.info.assert_called_once_with(
            'Project: my-package (dynamic version), extras: , '
            'python_versions: 3.12'
        )


class TestFindRequirements(TestCase):
    def test_empty_requirements(self):
        """Test with empty requirements list."""
        result = find_requirements([], ['3.9', '3.10'])

        self.assertEqual({}, result)

    def test_passes_index_urls(self):
        """The index URLs, in order, and the session go to the Resolver."""
        session = MagicMock()
        index_urls = ['https://private.example.com/simple/', PYPI]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.return_value = {}
            find_requirements(
                [Requirement('a')],
                ['3.12'],
                session=session,
                index_urls=index_urls,
            )
        mock_resolver_class.assert_called_once_with(
            index_urls=index_urls, session=session, keyring=False
        )

    def test_default_index_urls(self):
        """Without index URLs the Resolver uses its default, PyPI."""
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.return_value = {}
            find_requirements([Requirement('a')], ['3.12'])
        mock_resolver_class.assert_called_once_with(
            index_urls=None, session=None, keyring=False
        )

    def test_resolves_for_multiple_python_versions(self):
        """Test that requirements are resolved for each Python version."""
        requirements = [Requirement('requests>=2.0.0')]
        python_versions = ['3.9', '3.10']

        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_instance = MagicMock()
            # Return different versions for different Python versions
            mock_resolver_instance.resolve.side_effect = [
                {'requests': {'version': '2.28.0', 'extras': []}},
                {'requests': {'version': '2.28.0', 'extras': []}},
            ]
            mock_resolver_class.return_value = mock_resolver_instance

            with patch('proviso.main.log'):
                result = find_requirements(requirements, python_versions)

                # Verify resolver was called twice (once per Python version)
                self.assertEqual(2, mock_resolver_instance.resolve.call_count)

                # Verify result structure
                self.assertIn('requests', result)
                self.assertIn('2.28.0', result['requests'])
                self.assertEqual(['3.9', '3.10'], result['requests']['2.28.0'])

    def test_different_versions_per_python(self):
        """Test when different Python versions resolve to different package versions."""
        requirements = [Requirement('package>=1.0.0')]
        python_versions = ['3.9', '3.10']

        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_instance = MagicMock()
            mock_resolver_instance.resolve.side_effect = [
                {'package': {'version': '1.0.0', 'extras': []}},
                {'package': {'version': '1.1.0', 'extras': []}},
            ]
            mock_resolver_class.return_value = mock_resolver_instance

            with patch('proviso.main.log'):
                result = find_requirements(requirements, python_versions)

                # Should have both versions in result
                self.assertIn('package', result)
                self.assertIn('1.0.0', result['package'])
                self.assertIn('1.1.0', result['package'])
                self.assertEqual(['3.9'], result['package']['1.0.0'])
                self.assertEqual(['3.10'], result['package']['1.1.0'])

    def test_with_exclude_newer_than(self):
        """Test that exclude_newer_than is passed to resolver."""
        requirements = [Requirement('requests>=2.0.0')]
        python_versions = ['3.9']
        exclude_newer_than = datetime(2024, 1, 1, tzinfo=timezone.utc)

        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_instance = MagicMock()
            mock_resolver_instance.resolve.return_value = {
                'requests': {'version': '2.28.0', 'extras': []}
            }
            mock_resolver_class.return_value = mock_resolver_instance

            with patch('proviso.main.log'):
                find_requirements(
                    requirements,
                    python_versions,
                    exclude_newer_than=exclude_newer_than,
                )

                # Verify resolver.resolve was called with exclude_newer_than
                mock_resolver_instance.resolve.assert_called_once()
                call_kwargs = mock_resolver_instance.resolve.call_args[1]
                self.assertEqual(
                    exclude_newer_than, call_kwargs['exclude_newer_than']
                )

    def test_find_requirements_passes_allow_prereleases(self):
        """allow_prereleases defaults to False and is passed to the resolver."""
        requirements = [Requirement('requests>=2.0.0')]
        for kwargs, expected in (
            ({}, False),
            ({'allow_prereleases': True}, True),
        ):
            with patch('proviso.main.Resolver') as mock_resolver_class:
                mock_resolver = mock_resolver_class.return_value
                mock_resolver.resolve.return_value = {}
                with patch('proviso.main.log'):
                    find_requirements(requirements, ['3.9'], **kwargs)
                self.assertEqual(
                    expected,
                    mock_resolver.resolve.call_args.kwargs['allow_prereleases'],
                )

    def test_find_requirements_passes_build_sdists(self):
        """build_sdists defaults to False and is passed to the resolver."""
        requirements = [Requirement('requests>=2.0.0')]
        for kwargs, expected in (({}, False), ({'build_sdists': True}, True)):
            with patch('proviso.main.Resolver') as mock_resolver_class:
                mock_resolver = mock_resolver_class.return_value
                mock_resolver.resolve.return_value = {}
                with patch('proviso.main.log'):
                    find_requirements(requirements, ['3.9'], **kwargs)
                self.assertEqual(
                    expected,
                    mock_resolver.resolve.call_args.kwargs['build_sdists'],
                )
                # The resolver's own builder, on the host
                self.assertNotIn(
                    'sdist_builder', mock_resolver.resolve.call_args.kwargs
                )

    def test_find_requirements_passes_keyring(self):
        """keyring defaults to False and is passed to the resolver."""
        requirements = [Requirement('requests>=2.0.0')]
        for kwargs, expected in (({}, False), ({'keyring': True}, True)):
            with patch('proviso.main.Resolver') as mock_resolver_class:
                mock_resolver_class.return_value.resolve.return_value = {}
                with patch('proviso.main.log'):
                    find_requirements(requirements, ['3.9'], **kwargs)
                self.assertEqual(
                    expected, mock_resolver_class.call_args.kwargs['keyring']
                )

    def test_find_requirements_metadata_unavailable(self):
        """A MetadataUnavailableError is logged as one error and exits 1."""
        requirements = [Requirement('requests>=2.0.0')]
        error = MetadataUnavailableError(
            'foo', Version('1.0'), 'pass --build-sdists to allow that'
        )
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.side_effect = error
            with patch('proviso.main.exit', side_effect=SystemExit(1)) as ex:
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(requirements, ['3.9'])
        ex.assert_called_once_with(1)
        mock_log.error.assert_called_once()
        message = mock_log.error.call_args[0][0]
        self.assertIn('foo==1.0', message)
        self.assertIn('pass --build-sdists to allow that', message)
        self.assertIn('3.9', message)

    def _resolve_failure(self, error):
        requirements = [Requirement('requests>=2.0.0')]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.side_effect = error
            with patch('proviso.main.exit', side_effect=SystemExit(1)) as ex:
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(requirements, ['3.9'])
        ex.assert_called_once_with(1)
        mock_log.error.assert_called_once()
        return mock_log.error.call_args[0][0]

    def test_find_requirements_resolution_impossible(self):
        """Conflicting requirements are listed one per line with sources."""
        bar = Candidate('bar', Version('1.0'))
        error = ResolutionImpossible(
            [
                RequirementInformation(Requirement('foo>=2'), bar),
                RequirementInformation(Requirement('foo<2'), None),
            ]
        )
        message = self._resolve_failure(error)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9, these '
            'requirements conflict:\n'
            '  foo>=2 (from bar==1.0)\n'
            '  foo<2 (from the project)',
            message,
        )

    def test_find_requirements_resolution_too_deep(self):
        """Hitting the round limit is one line naming Python and the limit."""
        message = self._resolve_failure(ResolutionTooDeep(200000))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: gave up after '
            'the limit of 200000 resolution rounds',
            message,
        )

    def test_find_requirements_http_error_with_request(self):
        """A transport error names the URL and the underlying error."""
        request = httpx2.Request('GET', 'https://pypi.org/simple/foo/')
        error = httpx2.ConnectTimeout('timed out', request=request)
        message = self._resolve_failure(error)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: request failed: '
            'https://pypi.org/simple/foo/: timed out',
            message,
        )

    def test_find_requirements_http_error_redacts_credentials(self):
        """Credentials in the URL or the error's text are redacted."""
        request = httpx2.Request(
            'GET', 'https://user:token@private.example/simple/foo/'
        )
        error = httpx2.ConnectError(
            'failed to reach https://user:token@private.example/simple/foo/',
            request=request,
        )
        message = self._resolve_failure(error)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: request failed: '
            'https://***@private.example/simple/foo/: failed to reach '
            'https://***@private.example/simple/foo/',
            message,
        )

    def test_find_requirements_http_status_error(self):
        """An error status is one line with the URL, status and reason."""
        request = httpx2.Request('GET', 'https://pypi.org/x/metadata')
        with self.assertRaises(httpx2.HTTPStatusError) as caught:
            httpx2.Response(503, request=request).raise_for_status()
        message = self._resolve_failure(caught.exception)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: request failed: '
            'https://pypi.org/x/metadata: HTTP 503 Service Unavailable',
            message,
        )

    def test_find_requirements_no_matching_version(self):
        """A lone cause says no version matched rather than a conflict."""
        error = ResolutionImpossible(
            [RequirementInformation(Requirement('nosuchpkg'), None)]
        )
        message = self._resolve_failure(error)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'nosuchpkg satisfies nosuchpkg (from the project)',
            message,
        )

    def test_find_requirements_no_matching_version_cooldown(self):
        """The cooldown hint is added only when a cooldown is active."""
        bar = Candidate('bar', Version('1.0'), extras=['x'])
        error = ResolutionImpossible(
            [RequirementInformation(Requirement('foo>=2'), bar)]
        )
        requirements = [Requirement('requests>=2.0.0')]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.side_effect = error
            with patch('proviso.main.exit', side_effect=SystemExit(1)):
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(
                            requirements,
                            ['3.9'],
                            exclude_newer_than=datetime(
                                2026, 1, 1, tzinfo=timezone.utc
                            ),
                        )
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'foo satisfies foo>=2 (from bar[x]==1.0); releases inside the '
            '--cooldown-days window are excluded',
            mock_log.error.call_args[0][0],
        )

    def _causes(self, *pairs):
        return ResolutionImpossible(
            [
                RequirementInformation(
                    Requirement(requirement),
                    None if parent is None else Candidate('a', Version(parent)),
                )
                for requirement, parent in pairs
            ]
        )

    def _resolve_failure_cooldown(self, error):
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.side_effect = error
            with patch('proviso.main.exit', side_effect=SystemExit(1)):
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(
                            [Requirement('a')],
                            ['3.9'],
                            exclude_newer_than=datetime(
                                2026, 1, 1, tzinfo=timezone.utc
                            ),
                        )
        return mock_log.error.call_args[0][0]

    def test_find_requirements_same_requirement_many_parents(self):
        """One requirement from several parent releases is not a conflict."""
        error = self._causes(('missing', '2.0'), ('missing', '1.0'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==2.0, a==1.0)',
            self._resolve_failure(error),
        )

    def test_find_requirements_same_requirement_many_parents_cooldown(self):
        """The cooldown hint follows the merged parent list."""
        error = self._causes(('missing', '2.0'), ('missing', '1.0'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==2.0, a==1.0); releases '
            'inside the --cooldown-days window are excluded',
            self._resolve_failure_cooldown(error),
        )

    def test_find_requirements_cooldown_hint_exact_project_pin(self):
        """No hint when the project pins the requirement exactly."""
        for requirement in ('qux==9.9', 'qux===9.9', 'qux[x]==9.9'):
            error = self._causes((requirement, None))
            self.assertEqual(
                'Unable to resolve dependencies for Python 3.9: no version '
                f'of qux satisfies {requirement} (from the project)',
                self._resolve_failure_cooldown(error),
            )

    def test_find_requirements_cooldown_hint_inexact_project_spec(self):
        """The hint stays for a project specifier that isn't an exact pin."""
        for requirement in ('qux==9.*', 'qux>=1.1'):
            error = self._causes((requirement, None))
            self.assertEqual(
                'Unable to resolve dependencies for Python 3.9: no version '
                f'of qux satisfies {requirement} (from the project); '
                'releases inside the --cooldown-days window are excluded',
                self._resolve_failure_cooldown(error),
            )

    def test_find_requirements_cooldown_hint_exact_dependency_pin(self):
        """A dependency's exact pin isn't exempt, so the hint stays."""
        error = self._causes(('qux==9.9', '1.0'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'qux satisfies qux==9.9 (from a==1.0); releases inside the '
            '--cooldown-days window are excluded',
            self._resolve_failure_cooldown(error),
        )

    def test_find_requirements_cooldown_hint_project_and_dependency(self):
        """No hint when the project also pins the requirement exactly."""
        error = self._causes(('qux==9.9', '1.0'), ('qux==9.9', None))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'qux satisfies qux==9.9 (from a==1.0, the project)',
            self._resolve_failure_cooldown(error),
        )

    def test_find_requirements_same_requirement_parent_cap(self):
        """Only the first three parents are shown, then a count."""
        error = self._causes(
            *[('missing', f'{v}.0') for v in (10, 9, 8, 7, 6, 5, 4, 3, 2, 1)]
        )
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==10.0, a==9.0, a==8.0 and 7 '
            'more)',
            self._resolve_failure(error),
        )
        error = self._causes(*[('missing', f'{v}.0') for v in (4, 3, 2, 1)])
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==4.0, a==3.0, a==2.0 and 1 '
            'more)',
            self._resolve_failure(error),
        )

    def test_find_requirements_same_requirement_three_parents(self):
        """Exactly three parents are all shown with no suffix."""
        error = self._causes(*[('missing', f'{v}.0') for v in (3, 2, 1)])
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==3.0, a==2.0, a==1.0)',
            self._resolve_failure(error),
        )

    def test_find_requirements_same_requirement_project_and_parent(self):
        """The project counts as a parent like any other."""
        error = self._causes(('missing', None), ('missing', '1.0'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from the project, a==1.0)',
            self._resolve_failure(error),
        )

    def test_find_requirements_same_requirement_duplicate_parents(self):
        """A parent that repeats is listed once."""
        error = self._causes(('missing', '1.0'), ('missing', '1.0'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==1.0)',
            self._resolve_failure(error),
        )

    def test_find_requirements_different_requirements_same_package(self):
        """Different requirements on one package still conflict."""
        error = self._causes(('foo>=2', '2.0'), ('foo<2', '1.0'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9, these '
            'requirements conflict:\n'
            '  foo>=2 (from a==2.0)\n'
            '  foo<2 (from a==1.0)',
            self._resolve_failure(error),
        )

    def test_find_requirements_conflict_duplicate_lines(self):
        """Exact duplicate conflict lines are collapsed, keeping order."""
        error = self._causes(
            ('foo>=2', '1.0'),
            ('foo<2', None),
            ('foo>=2', '1.0'),
            ('foo<2', None),
        )
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9, these '
            'requirements conflict:\n'
            '  foo>=2 (from a==1.0)\n'
            '  foo<2 (from the project)',
            self._resolve_failure(error),
        )

    def test_find_requirements_real_resolvelib_causes(self):
        """resolvelib records one cause per rejected parent release."""
        index = {'a': {'2.0': ['missing'], '1.0': ['missing']}, 'missing': {}}

        class Provider(AbstractProvider):
            def identify(self, requirement_or_candidate):
                return requirement_or_candidate.name

            def get_preference(self, identifier, *args, **kwargs):
                return identifier

            def find_matches(self, identifier, requirements, incompatibilities):
                bad = {c.version for c in incompatibilities[identifier]}
                return [
                    Candidate(identifier, Version(v))
                    for v in sorted(
                        index[identifier], key=Version, reverse=True
                    )
                    if Version(v) not in bad
                    and all(
                        r.specifier.contains(v)
                        for r in requirements[identifier]
                    )
                ]

            def is_satisfied_by(self, requirement, candidate):
                return requirement.specifier.contains(candidate.version)

            def get_dependencies(self, candidate):
                return [
                    Requirement(r)
                    for r in index[candidate.name][str(candidate.version)]
                ]

        with self.assertRaises(ResolutionImpossible) as caught:
            ResolveLibResolver(Provider(), BaseReporter()).resolve(
                [Requirement('a')]
            )
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: no version of '
            'missing satisfies missing (from a==2.0, a==1.0)',
            self._resolve_failure(caught.exception),
        )

    def test_find_requirements_conflict_extras_parent(self):
        """A parent with extras is named with them."""
        b = Candidate('b', Version('1.0'), extras=['x'])
        error = ResolutionImpossible(
            [
                RequirementInformation(Requirement('b==1.0'), b),
                RequirementInformation(Requirement('b<1'), None),
            ]
        )
        message = self._resolve_failure(error)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9, these '
            'requirements conflict:\n'
            '  b==1.0 (from b[x]==1.0)\n'
            '  b<1 (from the project)',
            message,
        )

    def test_find_requirements_http_error_without_request(self):
        """An error with no request attached still reports the error."""
        message = self._resolve_failure(httpx2.ReadError('connection reset'))
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: request failed: '
            'connection reset',
            message,
        )

    def test_find_requirements_http_error_without_text(self):
        """An error with an empty message reports its type."""
        message = self._resolve_failure(httpx2.ReadTimeout(''))
        self.assertIn('ReadTimeout', message)

    def test_find_requirements_unknown_error_propagates(self):
        """Other exceptions are not handled."""
        requirements = [Requirement('requests>=2.0.0')]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver_class.return_value.resolve.side_effect = KeyError('x')
            with patch('proviso.main.exit') as ex:
                with self.assertRaises(KeyError):
                    find_requirements(requirements, ['3.9'])
        ex.assert_not_called()

    def test_find_requirements_unsupported_requirement(self):
        """A dependency's direct reference is one line naming its source."""
        error = UnsupportedRequirementError(
            Requirement('bar @ https://user:token@example.com/bar-1.0.whl'),
            'foo',
            Version('1.0'),
        )
        message = self._resolve_failure(error)
        self.assertEqual(
            'Unable to resolve dependencies for Python 3.9: foo==1.0 '
            'requires a direct reference, which proviso does not support: '
            'bar @ https://example.com/bar-1.0.whl',
            message,
        )

    def test_find_requirements_project_direct_references(self):
        """Every project direct reference is listed, whatever its marker."""
        requirements = [
            Requirement('requests>=2.0.0'),
            Requirement(
                'foo @ https://user:token@example.com/foo-1.0.whl ; '
                'python_version < "3.0"'
            ),
            Requirement(
                'bar[x] @ git+https://example.com/bar.git ; extra == "dev"'
            ),
        ]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            with patch('proviso.main.exit', side_effect=SystemExit(1)) as ex:
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(requirements, ['3.9', '3.10'])
        ex.assert_called_once_with(1)
        mock_log.error.assert_called_once_with(
            'The project requires direct references, which proviso does not '
            'support: foo @ https://example.com/foo-1.0.whl ; '
            'python_version < "3.0", bar[x] @ git+https://example.com/bar.git '
            '; extra == "dev"'
        )
        # Credentials are never logged
        for call in mock_log.method_calls:
            self.assertNotIn('token', str(call))
        # Nothing is resolved
        mock_resolver_class.assert_not_called()

    def test_find_requirements_project_direct_reference_redaction(self):
        """Unparseable URLs and URL secrets are never logged."""
        urls = (
            'https://u:SECRET@[::1/x.whl',
            'https://u:SECRET@[notip]/x.whl',
            'https://u:SECRET@host]/x.whl',
            'https://u:SECRET@[::1]x/x.whl',
            'https://example.com/x.whl?token=SECRET',
            'https://example.com/x.whl?X-Amz-Credential=SECRET&X-Amz-Signature=SECRET',
            'https://example.com/x.whl#token=SECRET',
            'https://example.com/x.whl#sha256=SECRET',
        )
        for url in urls:
            requirements = [
                Requirement(f'foo[a] @ {url} ; python_version > "3"')
            ]
            with patch('proviso.main.Resolver'):
                with patch(
                    'proviso.main.exit', side_effect=SystemExit(1)
                ) as ex:
                    with patch('proviso.main.log') as mock_log:
                        with self.assertRaises(SystemExit):
                            find_requirements(requirements, ['3.9'])
            ex.assert_called_once_with(1)
            message = mock_log.error.call_args.args[0]
            self.assertNotIn('SECRET', message)
            self.assertNotIn('Amz', message)
            self.assertTrue(
                message.startswith(
                    'The project requires direct references, which proviso '
                    'does not support: foo[a] @ '
                )
            )
            self.assertTrue(message.endswith(' ; python_version > "3"'))

    def test_find_requirements_without_direct_references_resolves(self):
        """Ordinary requirements are resolved as before."""
        requirements = [Requirement('requests>=2.0.0')]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            mock_resolver = mock_resolver_class.return_value
            mock_resolver.resolve.return_value = {
                'requests': {'version': '2.28.0', 'extras': []}
            }
            with patch('proviso.main.exit') as ex:
                with patch('proviso.main.log') as mock_log:
                    result = find_requirements(requirements, ['3.9'])
        ex.assert_not_called()
        mock_log.error.assert_not_called()
        self.assertEqual({'2.28.0': ['3.9']}, result['requests'])

    def test_find_requirements_passes_project_name(self):
        """project_name defaults to None and is passed to the resolver."""
        requirements = [Requirement('requests>=2.0.0')]
        for kwargs, expected in (
            ({}, None),
            ({'project_name': 'mypkg'}, 'mypkg'),
        ):
            with patch('proviso.main.Resolver') as mock_resolver_class:
                mock_resolver = mock_resolver_class.return_value
                mock_resolver.resolve.return_value = {}
                with patch('proviso.main.log'):
                    find_requirements(requirements, ['3.9'], **kwargs)
                self.assertEqual(
                    expected,
                    mock_resolver.resolve.call_args.kwargs['project_name'],
                )

    def _resolve_self_reference(self, requirements, **kwargs):
        """Run find_requirements with the real Resolver up to resolvelib.

        resolvelib resolves each requirement it's passed to version 1.0.
        Returns the result, the requirements passed to resolvelib and the
        mocked log.
        """
        passed = []

        def resolve(requirements, max_rounds):
            passed.extend(requirements)
            result = MagicMock()
            result.mapping = {
                r.name: Candidate(r.name, Version('1.0')) for r in requirements
            }
            return result

        with patch('proviso.resolver.PyPIProvider'):
            with patch('proviso.resolver.ResolveLibResolver') as rl:
                rl.return_value.resolve.side_effect = resolve
                with patch('proviso.main.exit') as ex:
                    with patch('proviso.main.log') as mock_log:
                        result = find_requirements(
                            requirements,
                            ['3.12'],
                            session=MagicMock(),
                            extras=['dev'],
                            **kwargs,
                        )
        ex.assert_not_called()
        mock_log.error.assert_not_called()
        return result, passed, mock_log

    SELF_REFERENCE = (
        'a',
        'pytest ; extra == "test"',
        'black ; extra == "lint"',
        'ipython ; extra == "dev"',
    )

    def test_find_requirements_self_reference_direct_reference(self):
        """A direct reference to the project itself is a self-reference."""
        for name, written in (
            ('mypkg', 'mypkg'),
            ('My_Pkg', 'my-pkg'),
            ('my-pkg', 'My.Pkg'),
        ):
            requirements = [
                Requirement(r)
                for r in (
                    *self.SELF_REFERENCE,
                    f'{written}[test] @ file:///src/mypkg ; extra == "dev"',
                )
            ]
            result, passed, _ = self._resolve_self_reference(
                requirements, project_name=name
            )
            # The test extra is selected, the project isn't resolved
            self.assertEqual(
                ['a', 'pytest', 'ipython'], [r.name for r in passed]
            )
            self.assertEqual(['a', 'ipython', 'pytest'], sorted(result))

    def test_find_requirements_self_reference_redaction(self):
        """A self-reference's URL is never logged unredacted."""
        requirements = [
            Requirement(r)
            for r in (
                *self.SELF_REFERENCE,
                'mypkg[test] @ https://user:SECRET@example.com/mypkg.whl'
                '?token=SECRET#sha256=SECRET ; extra == "dev"',
            )
        ]
        _, passed, mock_log = self._resolve_self_reference(
            requirements, project_name='mypkg'
        )
        self.assertEqual(['a', 'pytest', 'ipython'], [r.name for r in passed])
        for call in mock_log.method_calls:
            self.assertNotIn('SECRET', str(call))
            self.assertNotIn('user', str(call))
        mock_log.info.assert_any_call(
            'Requirements: a, pytest; extra == "test", black; extra == "lint", '
            'ipython; extra == "dev", mypkg[test] @ '
            'https://example.com/mypkg.whl ; extra == "dev"'
        )

    def test_find_requirements_self_reference_other_direct_reference(self):
        """Other direct references are still rejected, and only they're listed."""
        requirements = [
            Requirement('mypkg[test] @ file:///src/mypkg ; extra == "dev"'),
            Requirement('pytest ; extra == "test"'),
            Requirement('other @ https://user:token@example.com/other.whl'),
        ]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            with patch('proviso.main.exit', side_effect=SystemExit(1)) as ex:
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(
                            requirements,
                            ['3.12'],
                            extras=['dev'],
                            project_name='mypkg',
                        )
        ex.assert_called_once_with(1)
        mock_log.error.assert_called_once_with(
            'The project requires direct references, which proviso does not '
            'support: other @ https://example.com/other.whl'
        )
        mock_resolver_class.assert_not_called()

    def test_find_requirements_self_reference_without_project_name(self):
        """Without a project_name a self-reference is rejected as before."""
        requirements = [
            Requirement('mypkg[test] @ file:///src/mypkg ; extra == "dev"'),
            Requirement('pytest ; extra == "test"'),
        ]
        with patch('proviso.main.Resolver') as mock_resolver_class:
            with patch('proviso.main.exit', side_effect=SystemExit(1)) as ex:
                with patch('proviso.main.log') as mock_log:
                    with self.assertRaises(SystemExit):
                        find_requirements(
                            requirements, ['3.12'], extras=['dev']
                        )
        ex.assert_called_once_with(1)
        mock_log.error.assert_called_once_with(
            'The project requires direct references, which proviso does not '
            'support: mypkg[test] @ file:///src/mypkg ; extra == "dev"'
        )
        mock_resolver_class.assert_not_called()

    def test_find_requirements_passes_extras(self):
        """extras defaults to empty and is passed to the resolver."""
        requirements = [Requirement('requests>=2.0.0')]
        for kwargs, expected in (({}, ()), ({'extras': ['dev']}, ['dev'])):
            with patch('proviso.main.Resolver') as mock_resolver_class:
                mock_resolver = mock_resolver_class.return_value
                mock_resolver.resolve.return_value = {}
                with patch('proviso.main.log'):
                    find_requirements(requirements, ['3.9'], **kwargs)
                self.assertEqual(
                    expected, mock_resolver.resolve.call_args.kwargs['extras']
                )


class TestParseAndValidateArgs(TestCase):
    def test_default_extras(self):
        """Test that extras default to all available extras."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = ['dev', 'test', 'docs']

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9,3.10'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertEqual(['dev', 'test', 'docs'], result['extras'])

    def test_default_extras_when_none(self):
        """Test that extras default to empty list when provides_extra is None."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = None

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9,3.10'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertEqual([], result['extras'])

    def test_custom_extras(self):
        """Test parsing custom extras from command line."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = ['dev', 'test', 'docs']

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = 'dev,test'
        mock_args.python_versions = '3.9,3.10'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertEqual({'dev', 'test'}, result['extras'])

    def test_invalid_extras_exits(self):
        """Test that invalid extras cause exit."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = ['dev', 'test']

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = 'dev,invalid'
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.exit') as mock_exit:
            with patch('proviso.main.log') as mock_log:
                parse_and_validate_args(mock_metadata, mock_args)

                mock_log.error.assert_called_once()
                error_msg = mock_log.error.call_args[0][0]
                self.assertIn('invalid', error_msg)
                mock_exit.assert_called_once_with(1)

    def _parse_versions(self, python_versions):
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = python_versions
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.exit') as mock_exit:
            with patch('proviso.main.log') as mock_log:
                with patch('proviso.main.argv', ['proviso']):
                    result = parse_and_validate_args(mock_metadata, mock_args)
        return result, mock_log, mock_exit

    def test_overlapping_python_versions_exit(self):
        """Test that overlapping targets are rejected."""
        for versions, a, b in (
            ('3.12,3.12.5', '3.12', '3.12.5'),
            ('3.12.5,3.12', '3.12.5', '3.12'),
            ('3,3.12', '3', '3.12'),
            ('3,3.12.5', '3', '3.12.5'),
            ('3.11,3.12,3.12', '3.12', '3.12'),
            ('3.12,3.12.0', '3.12', '3.12.0'),
        ):
            _, mock_log, mock_exit = self._parse_versions(versions)
            mock_log.error.assert_called_once_with(
                f'Python versions {a} and {b} overlap; each release may be '
                'covered by only one target'
            )
            mock_exit.assert_called_once_with(1)

    def test_non_overlapping_python_versions(self):
        """Test that targets that don't overlap are accepted."""
        for versions in ('3.11,3.12.5', '2,3.12', '3.12,3.13', '3.12.4,3.12.5'):
            result, mock_log, mock_exit = self._parse_versions(versions)
            mock_log.error.assert_not_called()
            mock_exit.assert_not_called()
            self.assertEqual(versions.split(','), result['python_versions'])

    def test_invalid_python_version_exits(self):
        """An invalid target is one error naming it, single or among others."""
        for versions, bad in (
            ('3.12,3.13rc1', '3.13rc1'),
            ('3.13rc1', '3.13rc1'),
            ('3.12.5.1', '3.12.5.1'),
            ('abc', 'abc'),
        ):
            _, mock_log, mock_exit = self._parse_versions(versions)
            mock_log.error.assert_called_once_with(
                f'Invalid Python version {bad!r}, expected X, X.Y or X.Y.Z'
            )
            mock_exit.assert_called_once_with(1)

    def test_extras_requested_without_any_available(self):
        """--extras on a project with no extras reports none available."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = None

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = 'dev'
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None

        with patch('proviso.main.exit') as mock_exit:
            with patch('proviso.main.log') as mock_log:
                with patch('proviso.main.argv', ['proviso']):
                    parse_and_validate_args(mock_metadata, mock_args)

        mock_log.error.assert_called_once_with(
            'Invalid extras requested: dev. Available extras: none'
        )
        mock_exit.assert_called_once_with(1)

    def _default_versions_failure(self, error):
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = None
        mock_args.filename = 'requirements.txt'
        mock_args.header = None

        with patch('proviso.main.Python') as mock_python_class:
            mock_python_class.API_URL = 'https://endoflife.date/api/python.json'
            type(mock_python_class.return_value).active = PropertyMock(
                side_effect=error
            )
            with patch('proviso.main.exit') as mock_exit:
                with patch('proviso.main.log') as mock_log:
                    with patch('proviso.main.argv', ['proviso']):
                        parse_and_validate_args(mock_metadata, mock_args)
        mock_exit.assert_called_once_with(1)
        mock_log.error.assert_called_once()
        return mock_log.error.call_args[0][0]

    def test_default_python_versions_http_error(self):
        """A failed endoflife.date lookup is one error naming the URL."""
        request = httpx2.Request(
            'GET', 'https://endoflife.date/api/python.json'
        )
        message = self._default_versions_failure(
            httpx2.ConnectError('name resolution failed', request=request)
        )
        self.assertEqual(
            'Unable to look up the active Python versions from '
            'https://endoflife.date/api/python.json: name resolution failed',
            message,
        )

    def test_default_python_versions_http_status_error(self):
        """An error status from endoflife.date names the URL once."""
        request = httpx2.Request(
            'GET', 'https://endoflife.date/api/python.json'
        )
        with self.assertRaises(httpx2.HTTPStatusError) as caught:
            httpx2.Response(503, request=request).raise_for_status()
        message = self._default_versions_failure(caught.exception)
        self.assertEqual(
            'Unable to look up the active Python versions from '
            'https://endoflife.date/api/python.json: '
            'HTTP 503 Service Unavailable',
            message,
        )

    def test_default_python_versions_http_error_without_request(self):
        """The URL is still named when the error has no request."""
        message = self._default_versions_failure(httpx2.ReadTimeout('slow'))
        self.assertEqual(
            'Unable to look up the active Python versions from '
            'https://endoflife.date/api/python.json: slow',
            message,
        )

    def test_default_python_versions(self):
        """Test that Python versions default to active versions."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = None
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.Python') as mock_python_class:
            mock_python = MagicMock()
            mock_python.active = [
                {'cycle': '3.9'},
                {'cycle': '3.10'},
                {'cycle': '3.11'},
            ]
            mock_python_class.return_value = mock_python

            with patch('proviso.main.argv', ['proviso']):
                result = parse_and_validate_args(mock_metadata, mock_args)

            self.assertEqual(['3.9', '3.10', '3.11'], result['python_versions'])

    def test_custom_python_versions(self):
        """Test parsing custom Python versions."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.8,3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertEqual(['3.8', '3.9'], result['python_versions'])

    def test_directory_expansion(self):
        """Test that ~ is expanded in directory path."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '~/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.expanduser') as mock_expanduser:
            mock_expanduser.return_value = '/home/user/project'

            with patch('proviso.main.argv', ['proviso']):
                result = parse_and_validate_args(mock_metadata, mock_args)

            # Verify expanduser was called for directory
            mock_expanduser.assert_called_with('~/project')
            self.assertEqual('/home/user/project', result['directory'])

    def test_filename_without_directory(self):
        """Test that filename without directory is placed in project directory."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertEqual(
            '/path/to/project/requirements.txt', result['output_path']
        )

    def test_filename_with_directory(self):
        """Test that filename with directory is used as-is."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = '/tmp/requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertEqual('/tmp/requirements.txt', result['output_path'])

    def test_default_header(self):
        """Test default header generation."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = None
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso', '--directory', '/foo']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        expected = (
            '# DO NOT EDIT THIS FILE DIRECTLY - use proviso --directory /foo\n'
        )
        self.assertEqual(expected, result['header'])

    def test_custom_header_with_placeholder(self):
        """Test custom header with [command line] placeholder."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = '# Custom header [command line]'
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso', '--header', 'test']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        expected = '# Custom header proviso --header test\n'
        self.assertEqual(expected, result['header'])

    def test_header_redacts_credentials(self):
        """URL credentials on the command line don't reach the header."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.cache_db = None

        argv = [
            'proviso',
            '--index-url=https://user:token@private.example/simple/',
            '--extra-index-url',
            'http://token@other.example:8080/simple',
            '--cache-db',
            'cache.db',
        ]
        command_line = (
            'proviso --index-url=https://***@private.example/simple/ '
            '--extra-index-url http://***@other.example:8080/simple '
            '--cache-db cache.db'
        )
        for header, expected in (
            (None, f'# DO NOT EDIT THIS FILE DIRECTLY - use {command_line}\n'),
            ('# [command line]', f'# {command_line}\n'),
        ):
            mock_args.header = header
            with patch('proviso.main.argv', argv):
                with patch('proviso.main.getenv', return_value=None):
                    result = parse_and_validate_args(mock_metadata, mock_args)
            self.assertEqual(expected, result['header'])
            self.assertNotIn('token', result['header'])

    def test_custom_header_no_trailing_newline(self):
        """Test that custom header gets newline added."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = '# Custom header'
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        self.assertTrue(result['header'].endswith('\n'))

    def test_empty_custom_header(self):
        """Test that empty custom header is handled."""
        mock_metadata = MagicMock()
        mock_metadata.provides_extra = []

        mock_args = MagicMock()
        mock_args.directory = '/path/to/project'
        mock_args.extras = None
        mock_args.python_versions = '3.9'
        mock_args.filename = 'requirements.txt'
        mock_args.header = ''
        mock_args.cache_db = None

        with patch('proviso.main.argv', ['proviso']):
            with patch('proviso.main.getenv', return_value=None):
                result = parse_and_validate_args(mock_metadata, mock_args)

        # Empty header should remain empty
        self.assertEqual('', result['header'])


class TestWriteRequirementsToFile(TestCase):
    def test_write_simple_requirements(self):
        """Test writing simple requirements without version markers."""
        versions = {
            'package-a': {'1.0.0': ['3.9', '3.10', '3.11']},
            'package-b': {'2.0.0': ['3.9', '3.10', '3.11']},
        }
        python_versions = ['3.9', '3.10', '3.11']

        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(versions, python_versions, output_file)

            with open(output_file) as fh:
                content = fh.read()

            expected = "x-python-version-not-supported; python_version!='3.9' and python_version!='3.10' and python_version!='3.11'\npackage-a==1.0.0\npackage-b==2.0.0\n"
            self.assertEqual(expected, content)

    def test_write_with_version_markers(self):
        """Test writing requirements with Python version markers."""
        versions = {
            'package-a': {'1.0.0': ['3.9', '3.10']},
            'package-b': {'2.0.0': ['3.11']},
        }
        python_versions = ['3.9', '3.10', '3.11']

        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(versions, python_versions, output_file)

            with open(output_file) as fh:
                content = fh.read()

            # package-a should have version markers
            self.assertIn(
                "package-a==1.0.0; python_version=='3.9' or python_version=='3.10'",
                content,
            )
            # package-b should have version marker
            self.assertIn("package-b==2.0.0; python_version=='3.11'", content)

    def test_write_with_header(self):
        """Test writing requirements with a header."""
        versions = {'package-a': {'1.0.0': ['3.9', '3.10', '3.11']}}
        python_versions = ['3.9', '3.10', '3.11']
        header = '# This is a test header\n'

        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(
                versions, python_versions, output_file, header=header
            )

            with open(output_file) as fh:
                content = fh.read()

            expected = "# This is a test header\nx-python-version-not-supported; python_version!='3.9' and python_version!='3.10' and python_version!='3.11'\npackage-a==1.0.0\n"
            self.assertEqual(expected, content)

    def test_write_with_header_no_trailing_newline(self):
        """Test that headers without trailing newlines get one added."""
        versions = {'package-a': {'1.0.0': ['3.9', '3.10', '3.11']}}
        python_versions = ['3.9', '3.10', '3.11']
        header = '# This is a test header'

        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(
                versions, python_versions, output_file, header=header
            )

            with open(output_file) as fh:
                content = fh.read()

            expected = "# This is a test header\nx-python-version-not-supported; python_version!='3.9' and python_version!='3.10' and python_version!='3.11'\npackage-a==1.0.0\n"
            self.assertEqual(expected, content)

    def test_sorted_output(self):
        """Test that packages are written in sorted order."""
        versions = {
            'zebra': {'1.0.0': ['3.9', '3.10', '3.11']},
            'aardvark': {'1.0.0': ['3.9', '3.10', '3.11']},
            'monkey': {'1.0.0': ['3.9', '3.10', '3.11']},
        }
        python_versions = ['3.9', '3.10', '3.11']

        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(versions, python_versions, output_file)

            with open(output_file) as fh:
                lines = fh.readlines()

            # Verify sorted order (skip first line which is x-python-version-not-supported marker)
            self.assertEqual('aardvark==1.0.0\n', lines[1])
            self.assertEqual('monkey==1.0.0\n', lines[2])
            self.assertEqual('zebra==1.0.0\n', lines[3])

    def test_multiple_versions_same_package(self):
        """Test package with different versions for different Python versions."""
        versions = {'package': {'1.0.0': ['3.9'], '1.1.0': ['3.10', '3.11']}}
        python_versions = ['3.9', '3.10', '3.11']

        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(versions, python_versions, output_file)

            with open(output_file) as fh:
                content = fh.read()

            # Should have both versions with appropriate markers
            self.assertIn("package==1.0.0; python_version=='3.9'", content)
            self.assertIn(
                "package==1.1.0; python_version=='3.10' or python_version=='3.11'",
                content,
            )

    def _write(self, versions, python_versions):
        with TemporaryDirectory() as tmpdir:
            output_file = join(tmpdir, 'requirements.txt')
            write_requirements_to_file(versions, python_versions, output_file)
            with open(output_file) as fh:
                return fh.read()

    def _selected(self, content, full_version):
        """Return the lines of content whose marker is true for a Python."""
        env = {
            'python_version': '.'.join(full_version.split('.')[:2]),
            'python_full_version': full_version,
        }
        requirements = [Requirement(line) for line in content.splitlines()]
        return [
            f'{r.name}{r.specifier}'
            for r in requirements
            if r.marker is None or r.marker.evaluate(env)
        ]

    def test_write_patch_versions(self):
        versions = {
            'a': {'1.0': ['3.12.4', '3.12.5']},
            'b': {'1.0': ['3.12.4'], '2.0': ['3.12.5']},
        }
        content = self._write(versions, ['3.12.4', '3.12.5'])
        self.assertEqual(
            "x-python-version-not-supported; python_full_version!='3.12.4' and python_full_version!='3.12.5'\n"
            'a==1.0\n'
            "b==1.0; python_full_version=='3.12.4'\n"
            "b==2.0; python_full_version=='3.12.5'\n",
            content,
        )
        self.assertEqual(
            ['a==1.0', 'b==1.0'], self._selected(content, '3.12.4')
        )
        self.assertEqual(
            ['a==1.0', 'b==2.0'], self._selected(content, '3.12.5')
        )
        self.assertEqual(
            ['x-python-version-not-supported', 'a==1.0'],
            self._selected(content, '3.12.6'),
        )

    def test_write_major_versions(self):
        versions = {'a': {'1.0': ['2'], '2.0': ['3']}}
        content = self._write(versions, ['2', '3'])
        self.assertEqual(
            "x-python-version-not-supported; (python_version<'2' or python_version>='3') and (python_version<'3' or python_version>='4')\n"
            "a==1.0; python_version>='2' and python_version<'3'\n"
            "a==2.0; python_version>='3' and python_version<'4'\n",
            content,
        )
        self.assertEqual(['a==1.0'], self._selected(content, '2.7.18'))
        self.assertEqual(['a==2.0'], self._selected(content, '3.0.0'))
        self.assertEqual(['a==2.0'], self._selected(content, '3.14.1'))
        self.assertEqual(
            ['x-python-version-not-supported'], self._selected(content, '4.0.0')
        )
        self.assertEqual(
            ['x-python-version-not-supported'], self._selected(content, '1.6.1')
        )

    def test_write_mixed_versions(self):
        versions = {
            'a': {'1.0': ['2', '3.12.5'], '2.0': ['3.11']},
            'b': {'1.0': ['2', '3.11', '3.12.5']},
        }
        content = self._write(versions, ['2', '3.11', '3.12.5'])
        self.assertEqual(
            "x-python-version-not-supported; (python_version<'2' or python_version>='3') and python_version!='3.11' and python_full_version!='3.12.5'\n"
            "a==1.0; python_version>='2' and python_version<'3' or python_full_version=='3.12.5'\n"
            "a==2.0; python_version=='3.11'\n"
            'b==1.0\n',
            content,
        )
        self.assertEqual(
            ['a==1.0', 'b==1.0'], self._selected(content, '2.7.18')
        )
        self.assertEqual(
            ['a==2.0', 'b==1.0'], self._selected(content, '3.11.4')
        )
        self.assertEqual(
            ['a==1.0', 'b==1.0'], self._selected(content, '3.12.5')
        )
        for full_version in ('3.12.4', '3.13.0', '1.6.1'):
            self.assertEqual(
                ['x-python-version-not-supported', 'b==1.0'],
                self._selected(content, full_version),
            )


class TestCacheDbSetting(TestCase):
    def setting(self, cache_db=None, no_cache=False, environ=None):
        environ = {
            'HOME': '/home/u',
            'XDG_CACHE_HOME': '/xdg',
            **(environ or {}),
        }
        with patch.dict('os.environ', environ, clear=True):
            return cache_db_setting(cache_db, no_cache)

    def test_default(self):
        """Without options the per-user cache is used, best effort."""
        self.assertEqual(('/xdg/proviso/http-cache.db', False), self.setting())

    def test_cache_db(self):
        """--cache-db is used over PROVISO_CACHE_DB, and is required."""
        self.assertEqual(
            ('/tmp/c.db', True),
            self.setting('/tmp/c.db', environ={'PROVISO_CACHE_DB': '/e.db'}),
        )
        self.assertEqual(('/home/u/c.db', True), self.setting('~/c.db'))

    def test_environment(self):
        """PROVISO_CACHE_DB is used over the default, and is required."""
        self.assertEqual(
            ('/home/u/e.db', True),
            self.setting(environ={'PROVISO_CACHE_DB': '~/e.db'}),
        )

    def test_empty_turns_persistent_cache_off(self):
        """An empty --cache-db or PROVISO_CACHE_DB means in-memory."""
        self.assertEqual((None, True), self.setting(''))
        self.assertEqual(
            (None, True), self.setting(environ={'PROVISO_CACHE_DB': ''})
        )

    def test_no_cache(self):
        """--no-cache means in-memory, whatever PROVISO_CACHE_DB says."""
        self.assertEqual((None, False), self.setting(no_cache=True))
        self.assertEqual(
            (None, False),
            self.setting(no_cache=True, environ={'PROVISO_CACHE_DB': '/e.db'}),
        )

    def test_no_home_directory(self):
        """Without a home directory the cache is in-memory, with a warning."""
        with (
            patch(
                'proviso.main.default_cache_db_path',
                side_effect=RuntimeError('Could not determine home directory'),
            ),
            self.assertLogs('proviso', level='WARNING') as logs,
        ):
            self.assertEqual((None, False), self.setting())
        self.assertIn('caching in memory instead', logs.output[0])
        self.assertIn('Could not determine home directory', logs.output[0])


class TestIndexUrlsSetting(TestCase):
    PRIVATE = 'https://private.example.com/simple/'
    OTHER = 'https://other.example.com/simple/'
    MIRROR = 'https://mirror.example.com/simple/'

    def setting(self, index_url=None, extra_index_urls=None, environ=None):
        with (
            patch.dict('os.environ', environ or {}, clear=True),
            patch('proviso.main.exit', side_effect=SystemExit(1)),
        ):
            return index_urls_setting(index_url, extra_index_urls)

    def error(self, index_url=None, extra_index_urls=None, environ=None):
        """Return the error logged for settings that are rejected."""
        with (
            self.assertLogs('proviso', level='ERROR') as logs,
            self.assertRaises(SystemExit),
        ):
            self.setting(index_url, extra_index_urls, environ)
        self.assertEqual(1, len(logs.output))
        return logs.output[0]

    def test_default(self):
        """Without options or environment variables only PyPI is used."""
        self.assertEqual([PYPI], self.setting())
        # The same as the Resolver's default
        self.assertEqual([PYPI], Resolver(session=MagicMock()).index_urls)
        # An empty environment variable is the same as unset
        self.assertEqual(
            [PYPI],
            self.setting(
                environ={
                    'PROVISO_INDEX_URL': ' ',
                    'PROVISO_EXTRA_INDEX_URL': '',
                }
            ),
        )

    def test_index_url(self):
        """--index-url replaces PyPI, and PROVISO_INDEX_URL."""
        self.assertEqual([self.PRIVATE], self.setting(self.PRIVATE))
        self.assertEqual(
            [self.PRIVATE],
            self.setting(
                self.PRIVATE, environ={'PROVISO_INDEX_URL': self.MIRROR}
            ),
        )

    def test_index_url_environment(self):
        """PROVISO_INDEX_URL replaces PyPI."""
        self.assertEqual(
            [self.PRIVATE],
            self.setting(environ={'PROVISO_INDEX_URL': f' {self.PRIVATE}\n'}),
        )

    def test_extra_index_urls(self):
        """The extra indexes come first, in order, then the base index."""
        self.assertEqual(
            [self.PRIVATE, self.OTHER, PYPI],
            self.setting(extra_index_urls=[self.PRIVATE, self.OTHER]),
        )
        self.assertEqual(
            [self.OTHER, self.PRIVATE, self.MIRROR],
            self.setting(self.MIRROR, [self.OTHER, self.PRIVATE]),
        )

    def test_extra_index_urls_environment(self):
        """PROVISO_EXTRA_INDEX_URL is split on any whitespace."""
        environ = {
            'PROVISO_EXTRA_INDEX_URL': f'\n {self.PRIVATE}\t {self.OTHER} \n'
        }
        self.assertEqual(
            [self.PRIVATE, self.OTHER, PYPI], self.setting(environ=environ)
        )

    def test_command_line_overrides_each_environment_variable(self):
        """Each option overrides its own environment variable only."""
        environ = {
            'PROVISO_INDEX_URL': self.MIRROR,
            'PROVISO_EXTRA_INDEX_URL': self.OTHER,
        }
        self.assertEqual(
            [self.PRIVATE, self.MIRROR],
            self.setting(extra_index_urls=[self.PRIVATE], environ=environ),
        )
        self.assertEqual(
            [self.OTHER, self.PRIVATE],
            self.setting(self.PRIVATE, environ=environ),
        )
        self.assertEqual(
            [self.OTHER, self.MIRROR], self.setting(environ=environ)
        )

    def test_duplicates_dropped(self):
        """A URL given more than once is kept where it first appears."""
        self.assertEqual(
            [self.PRIVATE, PYPI, self.OTHER],
            self.setting(
                self.OTHER, [self.PRIVATE, PYPI, self.PRIVATE, self.OTHER]
            ),
        )
        self.assertEqual(
            [PYPI],
            self.setting(environ={'PROVISO_EXTRA_INDEX_URL': f'{PYPI} {PYPI}'}),
        )

    def test_local_http(self):
        """http is allowed for localhost, 127.0.0.0/8 and ::1."""
        urls = [
            'http://localhost/simple/',
            'http://LocalHost:8080/simple/',
            'http://127.0.0.1:3141/root/pypi/+simple/',
            'http://127.1.2.3/simple/',
            'http://[::1]:8080/simple/',
            'https://10.0.0.1/simple/',
        ]
        self.assertEqual(urls + [PYPI], self.setting(extra_index_urls=urls))

    def test_invalid_urls(self):
        """Anything but https, or http to the local host, is an error."""
        for url in (
            'http://example.com/simple/',
            'http://10.0.0.1/simple/',
            'http://[::2]/simple/',
            'http://[::ffff:127.0.0.1]/simple/',
            'http://localhost.example.com/simple/',
            'file:///srv/simple/',
            'ftp://example.com/simple/',
        ):
            output = self.error(url)
            self.assertIn(
                f'Invalid package index URL {url} from --index-url: it must '
                'use https, or http only for localhost',
                output,
            )

    def test_malformed_urls(self):
        """A URL without a host, or with a bad port, is an error."""
        for url in (
            'https:///simple/',
            'https://[::1/simple/',
            'https://host:99999/simple/',
            'https://host:abc/simple/',
            'https://host:-1/simple/',
            # urlsplit and httpx2 don't agree on the host
            'https://ho^st/simple/',
        ):
            output = self.error(url)
            self.assertIn(
                f'Invalid package index URL {url} from --index-url: it '
                "isn't a valid URL, check its host and port",
                output,
            )

    def test_not_urls(self):
        """A value without a scheme is an error that doesn't show it."""
        for url in ('example.com/simple/', '/srv/simple/', '', ' '):
            self.assertEqual(
                "ERROR:proviso:Invalid package index URL: --index-url isn't "
                'a URL',
                self.error(url),
            )
        self.assertEqual(
            "ERROR:proviso:Invalid package index URL: PROVISO_INDEX_URL isn't "
            'a URL',
            self.error(environ={'PROVISO_INDEX_URL': 'example.com'}),
        )
        self.assertEqual(
            'ERROR:proviso:Invalid package index URL: entry 2 of '
            "--extra-index-url isn't a URL",
            self.error(extra_index_urls=[self.PRIVATE, 's3cret']),
        )

    def test_not_url_split_from_environment(self):
        """A URL split on whitespace in PROVISO_EXTRA_INDEX_URL shows none
        of its pieces."""
        output = self.error(
            environ={
                'PROVISO_EXTRA_INDEX_URL': (
                    'https://u:aaa SECRETMID ccc@private.example.com/simple/'
                )
            }
        )
        self.assertEqual(
            'ERROR:proviso:Invalid package index URL: entry 2 of '
            "PROVISO_EXTRA_INDEX_URL isn't a URL, PROVISO_EXTRA_INDEX_URL is "
            'split on whitespace, so percent-encode any whitespace in a URL '
            'as %20',
            output,
        )
        for secret in ('aaa', 'SECRETMID', 'ccc'):
            self.assertNotIn(secret, output)

    def test_invalid_url_sources(self):
        """The error names the option or environment variable."""
        bad = 'http://example.com/simple/'
        self.assertIn(
            'from --extra-index-url', self.error(None, [self.PRIVATE, bad])
        )
        # A value from an environment variable is never shown
        output = self.error(environ={'PROVISO_INDEX_URL': bad})
        self.assertIn('Invalid package index URL PROVISO_INDEX_URL: ', output)
        self.assertNotIn('example.com', output)
        output = self.error(
            environ={'PROVISO_EXTRA_INDEX_URL': f'{PYPI} {bad}'}
        )
        self.assertIn(
            'Invalid package index URL entry 2 of PROVISO_EXTRA_INDEX_URL: ',
            output,
        )
        self.assertNotIn('example.com', output)

    def test_split_environment_value_never_shown(self):
        """Every piece of a URL split on its whitespace has a scheme."""
        output = self.error(
            environ={
                'PROVISO_EXTRA_INDEX_URL': (
                    'https://u:aaa https://bbb@private.example.com/simple/'
                )
            }
        )
        self.assertIn('entry 1 of PROVISO_EXTRA_INDEX_URL', output)
        self.assertNotIn('aaa', output)
        self.assertNotIn('bbb', output)

    def test_invalid_url_redacted(self):
        """The error shows only the scheme and what follows the last @."""
        for url, shown in (
            (
                'http://user:s3cret@example.com/simple/',
                'http://***@example.com/simple/',
            ),
            (
                'https://user:s3cret@host:abc/simple/',
                'https://***@host:abc/simple/',
            ),
            ('ftp://s3cret@example.com', 'ftp://***@example.com'),
        ):
            output = self.error(extra_index_urls=[url])
            self.assertNotIn('s3cret', output)
            self.assertIn(f'Invalid package index URL {shown} from', output)

    def test_whitespace_rejected(self):
        """A URL with whitespace is an error, its credentials redacted."""
        for url in (
            'https://user:to ken@private.example.com/simple/',
            'https://user:to\tken@private.example.com/simple/',
            # redact_urls would only redact up to the first @
            'https://u:p@x y:s3cret@private.example.com/simple/',
        ):
            output = self.error(index_url=url)
            for secret in ('ken', 's3cret', 'x y'):
                self.assertNotIn(secret, output)
            self.assertEqual(
                'ERROR:proviso:Invalid package index URL '
                'https://***@private.example.com/simple/ from --index-url: it '
                'must not contain whitespace, percent-encode it as %20',
                output,
            )

    def test_unencoded_credentials_rejected(self):
        """Credentials with an unencoded /, ? or # are an error, and never
        logged."""
        for url in (
            'https://__token__:abc/defSECRET@private.example.com/simple/',
            'https://__token__:123/456SECRET@private.example.com/simple/',
            'https://__token__:abc?defSECRET@private.example.com/simple/',
            'https://__token__:123?456SECRET@private.example.com/simple/',
            'https://__token__:abc#defSECRET@private.example.com/simple/',
            'https://__token__:123#456SECRET@private.example.com/simple/',
            'https://SE/CRET@private.example.com/simple/',
            'https://SE?CRET@private.example.com/simple/',
            'https://SE#CRET@private.example.com/simple/',
        ):
            with (
                self.assertLogs(level='DEBUG') as logs,
                self.assertRaises(SystemExit),
            ):
                self.setting(extra_index_urls=[url])
            self.assertEqual(
                [
                    'ERROR:proviso:Invalid package index URL '
                    'https://***@private.example.com/simple/ from '
                    '--extra-index-url: it has an @ after the host, '
                    'percent-encode an @ in its path or query as %40, and '
                    'any /, ?, # and @ in its credentials, e.g. / as %2F'
                ],
                logs.output,
            )
            for secret in ('SECRET', 'SE', 'CRET', 'abc', '123', '456'):
                self.assertNotIn(secret, logs.output[0])

    def test_encoded_credentials(self):
        """Credentials with percent-encoded characters are fine."""
        url = 'https://u%40x:a%2Fb%40c%20d%3F%23@private.example.com/simple/'
        with self.assertLogs(level='DEBUG') as logs:
            self.assertEqual([url, PYPI], self.setting(extra_index_urls=[url]))
        self.assertEqual(
            [
                'INFO:proviso:Package indexes, in search order: '
                f'https://***@private.example.com/simple/, {PYPI}'
            ],
            logs.output,
        )
        # Including a host that's only the same once IDNA encoded
        for url in (
            'https://xn--bcher-kva.example/simple/',
            'https://Bücher.example/simple/',
        ):
            self.assertEqual([url], self.setting(url))

    def test_empty_extra_index_url_ignored(self):
        """An empty --extra-index-url is ignored, and overrides
        PROVISO_EXTRA_INDEX_URL."""
        self.assertEqual(
            [PYPI],
            self.setting(
                extra_index_urls=[''],
                environ={'PROVISO_EXTRA_INDEX_URL': self.PRIVATE},
            ),
        )
        self.assertEqual(
            [self.OTHER, PYPI],
            self.setting(extra_index_urls=['', self.OTHER, '']),
        )
        # Positions still count it
        self.assertIn(
            'entry 3 of --extra-index-url',
            self.error(extra_index_urls=['', self.OTHER, 'nope']),
        )

    def test_logs_indexes_redacted(self):
        """The indexes are logged at INFO in search order, redacted."""
        with self.assertLogs('proviso', level='INFO') as logs:
            self.setting(
                'https://user:s3cret@private.example.com/simple/',
                [self.OTHER],
                environ={
                    'PROVISO_EXTRA_INDEX_URL': (
                        'https://__token__:s3cret@mirror.example.com/simple/'
                    )
                },
            )
        self.assertEqual(
            [
                'INFO:proviso:Package indexes, in search order: '
                f'{self.OTHER}, https://***@private.example.com/simple/'
            ],
            logs.output,
        )
        with self.assertLogs('proviso', level='INFO') as logs:
            self.setting(
                environ={
                    'PROVISO_EXTRA_INDEX_URL': (
                        'https://__token__:s3cret@mirror.example.com/simple/'
                    )
                }
            )
        self.assertEqual(
            [
                'INFO:proviso:Package indexes, in search order: '
                f'https://***@mirror.example.com/simple/, {PYPI}'
            ],
            logs.output,
        )


class TestNonNegativeInt(TestCase):
    def test_accepts_zero_and_positive(self):
        self.assertEqual(0, non_negative_int('0'))
        self.assertEqual(14, non_negative_int('14'))

    def test_rejects_negative(self):
        with self.assertRaises(ArgumentTypeError) as ctx:
            non_negative_int('-1')
        self.assertEqual('must be 0 or greater, got -1', str(ctx.exception))

    def test_rejects_non_integer(self):
        with self.assertRaises(ArgumentTypeError) as ctx:
            non_negative_int('abc')
        self.assertEqual("invalid int value: 'abc'", str(ctx.exception))


def _target(version, release, requires_dist, tags, name='proj', **raw):
    raw = dict(name=name, version='1.0', requires_dist=requires_dist, **raw)
    metadata = Metadata.from_raw(raw, validate=False)
    environment = TargetEnvironment(
        dict(default_environment(), platform_machine=f'm{version}'), tags
    )
    image = f'python:{version}-slim'
    return ContainerTarget(
        version,
        image,
        release,
        environment,
        metadata,
        sdist_builder=SdistBuilder('/usr/bin/podman', image),
    )


class TestParseArgs(TestCase):
    def error(self, args):
        stderr = StringIO()
        with patch('sys.stderr', stderr):
            with self.assertRaises(SystemExit) as ctx:
                parse_args(args)
        self.assertEqual(2, ctx.exception.code)
        return stderr.getvalue()

    def test_defaults(self):
        args = parse_args([])
        self.assertFalse(args.docker)
        self.assertIsNone(args.docker_command)
        self.assertIsNone(args.docker_image)

    def test_docker(self):
        args = parse_args(['--docker'])
        self.assertTrue(args.docker)
        self.assertIsNone(args.docker_command)
        self.assertEqual(DEFAULT_IMAGE, args.docker_image)

    def test_docker_options(self):
        args = parse_args(
            [
                '--docker',
                '--docker-command',
                'podman',
                '--docker-image',
                'example.com/python:{version}',
            ]
        )
        self.assertEqual('podman', args.docker_command)
        self.assertEqual('example.com/python:{version}', args.docker_image)

    def test_docker_options_require_docker(self):
        self.assertIn(
            '--docker-command requires --docker',
            self.error(['--docker-command', 'podman']),
        )
        self.assertIn(
            '--docker-image requires --docker',
            self.error(['--docker-image', 'python:{version}']),
        )

    def test_docker_image_needs_version(self):
        message = self.error(['--docker', '--docker-image', 'python:3.12'])
        self.assertIn(
            'argument --docker-image: must contain {version}', message
        )

    def test_image_template(self):
        self.assertEqual('a:{version}', image_template('a:{version}'))
        with self.assertRaises(ArgumentTypeError):
            image_template('a:latest')

    def test_build_project(self):
        self.assertFalse(parse_args([]).build_project)
        self.assertTrue(parse_args(['--build-project']).build_project)
        self.assertTrue(
            parse_args(['--docker', '--build-project']).build_project
        )

    def test_docker_build_sdists(self):
        args = parse_args(['--docker', '--build-sdists'])
        self.assertTrue(args.docker)
        self.assertTrue(args.build_sdists)
        self.assertTrue(parse_args(['--build-sdists']).build_sdists)


class TestMapInOrder(TestCase):
    def test_results_in_input_order(self):
        """Later items finishing first doesn't change the order."""
        done = {item: Event() for item in range(3)}

        def fn(item):
            # Each waits for the one after it, so they finish in reverse
            if item < 2:
                self.assertTrue(done[item + 1].wait(timeout=10))
            done[item].set()
            return item * 10

        self.assertEqual([0, 10, 20], _map_in_order(fn, range(3), 3))

    def test_first_failure_in_input_order(self):
        """Item 0 fails after item 1 has, its error is the one raised."""
        failed = Event()

        def fn(item):
            if item == 0:
                self.assertTrue(failed.wait(timeout=10))
                raise ValueError('first')
            failed.set()
            raise ValueError('second')

        with self.assertRaises(ValueError) as ctx:
            _map_in_order(fn, [0, 1], 2)
        self.assertEqual('first', str(ctx.exception))

    def test_failure_cancels_pending(self):
        called = []
        cancelled = Event()

        class Executor(ThreadPoolExecutor):
            def shutdown(self, wait=True, *, cancel_futures=False):
                # Cancel, then let the running call finish
                super().shutdown(wait=False, cancel_futures=cancel_futures)
                cancelled.set()
                super().shutdown(wait=wait)

        def fn(item):
            called.append(item)
            if item == 0:
                raise ValueError(item)
            # The worker may start the next item before the failure is seen,
            # it holds the worker until the rest are cancelled
            self.assertTrue(cancelled.wait(timeout=10))

        with (
            patch('proviso.main.ThreadPoolExecutor', Executor),
            self.assertRaises(ValueError),
        ):
            _map_in_order(fn, [0, 1, 2], 1)
        self.assertIn(called, ([0], [0, 1]))

    def test_keyboard_interrupt_while_shutting_down(self):
        """Interrupted waiting for the running calls after a failure."""
        release = Event()
        interrupt = MagicMock(side_effect=release.set)
        executors = []

        class Executor(ThreadPoolExecutor):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                executors.append(self)

            def shutdown(self, wait=True, *, cancel_futures=False):
                if len(executors) == 1:
                    executors.append(None)
                    # Ctrl-C while waiting for item 1, still blocked
                    super().shutdown(wait=False, cancel_futures=cancel_futures)
                    raise KeyboardInterrupt()
                super().shutdown(wait=wait, cancel_futures=cancel_futures)

        def fn(item):
            if item == 0:
                raise ValueError(item)
            # Blocks until interrupt stops it
            self.assertTrue(release.wait(timeout=10))

        try:
            with (
                patch('proviso.main.ThreadPoolExecutor', Executor),
                self.assertRaises(KeyboardInterrupt),
            ):
                _map_in_order(fn, [0, 1], 2, interrupt)
            interrupt.assert_called_once_with()
            self.assertTrue(release.is_set())
        finally:
            release.set()
            executors[0].shutdown(wait=True)

    def test_keyboard_interrupt_while_shutting_down_no_interrupt(self):
        class Executor(ThreadPoolExecutor):
            def shutdown(self, wait=True, *, cancel_futures=False):
                super().shutdown(wait=True, cancel_futures=cancel_futures)
                raise KeyboardInterrupt()

        with (
            patch('proviso.main.ThreadPoolExecutor', Executor),
            self.assertRaises(KeyboardInterrupt),
        ):
            _map_in_order(lambda item: item, [0], 1)

    def test_one_worker(self):
        threads = set()

        def fn(item):
            threads.add(current_thread())
            return -item

        self.assertEqual([-1, -2, -3], _map_in_order(fn, [1, 2, 3], 1))
        self.assertEqual(1, len(threads))
        self.assertNotIn(current_thread(), threads)

    def test_worker_keyboard_interrupt(self):
        interrupt = MagicMock()

        def fn(item):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            _map_in_order(fn, [1], 1, interrupt)
        interrupt.assert_called_once_with()

    def test_waiting_keyboard_interrupt(self):
        """Interrupted while waiting, the running work is stopped."""
        release = Event()
        interrupt = MagicMock(side_effect=release.set)

        def fn(item):
            self.assertTrue(release.wait(timeout=10))
            return item

        with (
            patch.object(Future, 'result', side_effect=KeyboardInterrupt()),
            self.assertRaises(KeyboardInterrupt),
        ):
            _map_in_order(fn, [1, 2], 2, interrupt)
        interrupt.assert_called_once_with()

    def test_keyboard_interrupt_without_interrupt(self):
        def fn(item):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            _map_in_order(fn, [1], 1)


class TestContainerTargets(TestCase):
    def targets(
        self,
        python_versions,
        prepared=None,
        engine_error=None,
        isdir=True,
        **kwargs,
    ):
        """prepared maps each version to its target, or the error raised."""
        args = parse_args(['--docker', '--docker-command', 'podman'])

        def prepare(engine, image, version, directory, metadata=None):
            result = prepared[version]
            if isinstance(result, BaseException):
                raise result
            return result

        with (
            patch('proviso.main.isdir', return_value=isdir) as mock_isdir,
            patch(
                'proviso.main.find_engine',
                return_value='/usr/bin/podman',
                side_effect=engine_error,
            ) as mock_find,
            patch(
                'proviso.main.prepare_target', side_effect=prepare
            ) as mock_prepare,
            patch('proviso.main.exit', side_effect=SystemExit) as mock_exit,
            patch('proviso.main.log') as mock_log,
        ):
            try:
                result = container_targets(
                    args, '/proj', python_versions, **kwargs
                )
            except SystemExit:
                mock_exit.assert_called_once_with(1)
                result = None
        mock_isdir.assert_called_once_with('/proj')
        return result, mock_find, mock_prepare, mock_log

    def test_missing_directory(self):
        """Checked before any engine runs, docker's -v would create it."""
        result, mock_find, mock_prepare, mock_log = self.targets(
            ['3.12'], isdir=False
        )
        self.assertIsNone(result)
        mock_log.error.assert_called_once_with(
            "The project directory /proj doesn't exist or isn't a directory"
        )
        mock_find.assert_not_called()
        mock_prepare.assert_not_called()

    def test_targets(self):
        a = _target('3.10', (3, 10, 1), ['a'], ['py3-none-any'])
        b = _target('3.12', (3, 12, 9), ['b'], ['py3-none-any'], name='Proj')
        c = _target('3.11', (3, 11, 2), ['c'], ['py3-none-any'])
        result, mock_find, mock_prepare, _ = self.targets(
            ['3.12', '3.10', '3.11'], {'3.10': a, '3.11': c, '3.12': b}
        )
        self.assertEqual({'3.10': a, '3.11': c, '3.12': b}, result)
        # In the order asked for, whatever order they were prepared in
        self.assertEqual(['3.12', '3.10', '3.11'], list(result))
        mock_find.assert_called_once_with('podman')
        # Prepared in parallel, in no particular order
        self.assertCountEqual(
            [
                mock_call(
                    '/usr/bin/podman',
                    DEFAULT_IMAGE,
                    '3.10',
                    '/proj',
                    metadata=None,
                ),
                mock_call(
                    '/usr/bin/podman',
                    DEFAULT_IMAGE,
                    '3.11',
                    '/proj',
                    metadata=None,
                ),
                mock_call(
                    '/usr/bin/podman',
                    DEFAULT_IMAGE,
                    '3.12',
                    '/proj',
                    metadata=None,
                ),
            ],
            mock_prepare.call_args_list,
        )

    def test_targets_with_metadata(self):
        """Given the project's metadata, every target is prepared with it."""
        metadata = Metadata.from_raw({'name': 'proj'}, validate=False)
        a = _target('3.10', (3, 10, 1), [], ['py3-none-any'])
        b = _target('3.12', (3, 12, 9), [], ['py3-none-any'])
        result, _, mock_prepare, _ = self.targets(
            ['3.10', '3.12'], {'3.10': a, '3.12': b}, metadata=metadata
        )
        self.assertEqual({'3.10': a, '3.12': b}, result)
        self.assertEqual(
            [metadata, metadata],
            [c.kwargs['metadata'] for c in mock_prepare.call_args_list],
        )

    def test_workers(self):
        """One per target, up to MAX_PARALLEL_TARGETS."""
        a = _target('3.10', (3, 10, 1), [], ['py3-none-any'])
        b = _target('3.12', (3, 12, 9), [], ['py3-none-any'])
        for limit, expected in ((8, 2), (1, 1)):
            with (
                self.subTest(limit=limit),
                patch('proviso.main.MAX_PARALLEL_TARGETS', limit),
                patch(
                    'proviso.main.ThreadPoolExecutor', wraps=ThreadPoolExecutor
                ) as mock_executor,
            ):
                result, _, _, _ = self.targets(
                    ['3.10', '3.12'], {'3.10': a, '3.12': b}
                )
                self.assertEqual({'3.10': a, '3.12': b}, result)
                mock_executor.assert_called_once_with(max_workers=expected)

    def test_no_versions(self):
        result, mock_find, _, mock_log = self.targets([])
        self.assertIsNone(result)
        mock_log.error.assert_called_once_with('No Python versions to target')
        mock_find.assert_not_called()

    def test_major_series_rejected(self):
        result, mock_find, _, mock_log = self.targets(['3.12', '3'])
        self.assertIsNone(result)
        self.assertIn(
            'Python version 3 is a whole major series',
            mock_log.error.call_args.args[0],
        )
        mock_find.assert_not_called()

    def test_container_error(self):
        for kwargs in (
            {'engine_error': ContainerError('No usable container engine')},
            {
                'prepared': {
                    '3.12': ContainerError('No usable container engine')
                }
            },
        ):
            with self.subTest(kwargs=kwargs):
                result, _, _, mock_log = self.targets(['3.12'], **kwargs)
                self.assertIsNone(result)
                mock_log.error.assert_called_once_with(
                    'No usable container engine'
                )

    def test_first_error_in_order(self):
        """Only the first failing target's error is logged, in their order."""
        a = _target('3.10', (3, 10, 1), [], ['py3-none-any'])
        result, _, _, mock_log = self.targets(
            ['3.10', '3.11', '3.12'],
            {
                '3.10': a,
                '3.11': ContainerError('3.11 failed'),
                '3.12': ContainerError('3.12 failed'),
            },
        )
        self.assertIsNone(result)
        mock_log.error.assert_called_once_with('3.11 failed')

    def test_keyboard_interrupt_stops_engines(self):
        a = _target('3.10', (3, 10, 1), [], ['py3-none-any'])
        with (
            patch('proviso.main.stop_engines') as mock_stop,
            self.assertRaises(KeyboardInterrupt),
        ):
            self.targets(
                ['3.10', '3.12'], {'3.10': a, '3.12': KeyboardInterrupt()}
            )
        mock_stop.assert_called_once_with()

    def test_name_mismatch(self):
        a = _target('3.10', (3, 10, 1), [], ['py3-none-any'], name='proj')
        b = _target('3.12', (3, 12, 9), [], ['py3-none-any'], name='other')
        result, _, _, mock_log = self.targets(
            ['3.10', '3.12'], {'3.10': a, '3.12': b}
        )
        self.assertIsNone(result)
        mock_log.error.assert_called_once_with(
            'The project name differs between Python versions: 3.10: proj, '
            '3.12: other'
        )


class TestResolveAndWrite(TestCase):
    def run_main(
        self, argv, targets=None, metadata=None, resolve=None, pyproject=None
    ):
        """Run resolve_and_write with the containers and index mocked.

        pyproject, when given, is written to the project's pyproject.toml.

        Returns the output and the resolve calls as (python_version,
        requirements, environment).
        """
        calls = []

        def fake_resolve(requirements, python_version, **kwargs):
            calls.append(
                (python_version, requirements, kwargs.get('environment'))
            )
            return resolve(python_version, requirements)

        with TemporaryDirectory() as tmpdir:
            if pyproject is not None:
                with open(join(tmpdir, 'pyproject.toml'), 'w') as fh:
                    fh.write(pyproject)
            output = join(tmpdir, 'requirements.txt')
            args = parse_args(
                argv + ['--directory', tmpdir, '--filename', output]
            )
            with (
                patch(
                    'proviso.main.find_engine', return_value='/usr/bin/podman'
                ) as mock_find,
                patch(
                    'proviso.main.prepare_target',
                    side_effect=lambda engine, image, version, directory, metadata: targets[
                        version
                    ],
                ) as mock_prepare,
                patch(
                    'proviso.main.build_project_metadata', return_value=metadata
                ) as mock_build,
                patch('proviso.main.Resolver') as mock_resolver,
                patch('proviso.main.exit', side_effect=SystemExit) as mock_exit,
                patch('proviso.main.log') as mock_log,
                patch('proviso.main.argv', ['proviso']),
            ):
                mock_resolver.return_value.resolve.side_effect = fake_resolve
                try:
                    resolve_and_write(args, 'session', ['https://idx/simple/'])
                except SystemExit:
                    mock_exit.assert_called_once_with(1)
                    content = None
                else:
                    with open(output) as fh:
                        content = fh.read()
        return SimpleNamespace(
            content=content,
            calls=calls,
            find=mock_find,
            prepare=mock_prepare,
            build=mock_build,
            resolver=mock_resolver,
            log=mock_log,
            directory=tmpdir,
        )

    def docker_targets(self):
        return {
            '3.9': _target(
                '3.9',
                (3, 9, 25),
                ['six', 'importlib-metadata (<5)', 'ujson; extra == "fast"'],
                ['cp39-cp39-manylinux_2_36_x86_64', 'py3-none-any'],
                provides_extra=['fast'],
            ),
            '3.14': _target(
                '3.14',
                (3, 14, 2),
                ['six', 'attrs>=23', 'orjson; extra == "speed"'],
                ['cp314-cp314-manylinux_2_41_x86_64', 'py3-none-any'],
                provides_extra=['speed'],
            ),
        }

    @staticmethod
    def resolve_names(python_version, requirements):
        return {
            r.name: {'version': f'1.{python_version}'} for r in requirements
        }

    def test_docker_each_target_its_own(self):
        targets = self.docker_targets()
        result = self.run_main(
            [
                '--docker',
                '--python-versions',
                '3.9,3.14',
                '--cooldown-days',
                '0',
            ],
            targets=targets,
            resolve=self.resolve_names,
        )
        result.build.assert_not_called()
        result.find.assert_called_once_with(None)
        # Prepared in parallel, in no particular order
        self.assertCountEqual(
            [
                mock_call(
                    '/usr/bin/podman',
                    DEFAULT_IMAGE,
                    '3.9',
                    result.directory,
                    metadata=None,
                ),
                mock_call(
                    '/usr/bin/podman',
                    DEFAULT_IMAGE,
                    '3.14',
                    result.directory,
                    metadata=None,
                ),
            ],
            result.prepare.call_args_list,
        )
        # One resolver, shared by every target
        result.resolver.assert_called_once_with(
            index_urls=['https://idx/simple/'], session='session', keyring=False
        )
        # Each target resolves its own requirements in its own environment
        self.assertEqual(
            [
                (
                    '3.9',
                    targets['3.9'].metadata.requires_dist,
                    targets['3.9'].environment,
                ),
                (
                    '3.14',
                    targets['3.14'].metadata.requires_dist,
                    targets['3.14'].environment,
                ),
            ],
            result.calls,
        )
        self.assertNotEqual(
            targets['3.9'].environment.tags, targets['3.14'].environment.tags
        )
        kwargs = result.resolver.return_value.resolve.call_args.kwargs
        # Every extra of any target, all by default
        self.assertEqual(['fast', 'speed'], kwargs['extras'])
        self.assertEqual('proj', kwargs['project_name'])
        self.assertIsNone(kwargs['exclude_newer_than'])
        self.assertFalse(kwargs['build_sdists'])
        # Each target gets its own sdist builder, used with --build-sdists
        self.assertEqual(
            [targets['3.9'].sdist_builder, targets['3.14'].sdist_builder],
            [
                c.kwargs['sdist_builder']
                for c in result.resolver.return_value.resolve.call_args_list
            ],
        )
        self.assertEqual(
            '''# DO NOT EDIT THIS FILE DIRECTLY - use proviso
x-python-version-not-supported; python_version!='3.9' and python_version!='3.14'
attrs==1.3.14; python_version=='3.14'
importlib-metadata==1.3.9; python_version=='3.9'
orjson==1.3.14; python_version=='3.14'
six==1.3.9; python_version=='3.9'
six==1.3.14; python_version=='3.14'
ujson==1.3.9; python_version=='3.9'
''',
            result.content,
        )
        infos = [c.args[0] for c in result.log.info.call_args_list]
        self.assertIn(
            'Project: proj 1.0, extras: fast, speed, python_versions: 3.9, '
            '3.14',
            infos,
        )
        self.assertIn(
            'Requirements for Python 3.9: six, importlib-metadata<5, '
            'ujson; extra == "fast"',
            infos,
        )

    def test_docker_build_sdists_in_each_target(self):
        targets = self.docker_targets()
        result = self.run_main(
            ['--docker', '--build-sdists', '--python-versions', '3.9,3.14'],
            targets=targets,
            resolve=self.resolve_names,
        )
        self.assertIsNotNone(result.content)
        calls = result.resolver.return_value.resolve.call_args_list
        self.assertEqual(
            [('3.9', True), ('3.14', True)],
            [
                (c.kwargs['python_version'], c.kwargs['build_sdists'])
                for c in calls
            ],
        )
        builders = [c.kwargs['sdist_builder'] for c in calls]
        # Each bound to its own target's engine and image
        self.assertEqual(
            [
                ('/usr/bin/podman', 'python:3.9-slim'),
                ('/usr/bin/podman', 'python:3.14-slim'),
            ],
            [(b.engine, b.image) for b in builders],
        )

    def test_docker_extras_from_any_target(self):
        targets = self.docker_targets()
        result = self.run_main(
            ['--docker', '--python-versions', '3.9,3.14', '--extras', 'speed'],
            targets=targets,
            resolve=self.resolve_names,
        )
        kwargs = result.resolver.return_value.resolve.call_args.kwargs
        self.assertEqual({'speed'}, kwargs['extras'])
        self.assertIsNotNone(kwargs['exclude_newer_than'])

    def test_docker_unknown_extra(self):
        result = self.run_main(
            ['--docker', '--python-versions', '3.9,3.14', '--extras', 'nope'],
            targets=self.docker_targets(),
        )
        self.assertIsNone(result.content)
        self.assertEqual(
            'Invalid extras requested: nope. Available extras: fast, speed',
            result.log.error.call_args.args[0],
        )
        result.resolver.assert_not_called()

    def test_docker_version_differs(self):
        targets = self.docker_targets()
        targets['3.14'].metadata = Metadata.from_raw(
            {'name': 'Proj', 'version': '2.0'}, validate=False
        )
        result = self.run_main(
            ['--docker', '--python-versions', '3.9,3.14'],
            targets=targets,
            resolve=self.resolve_names,
        )
        infos = [c.args[0] for c in result.log.info.call_args_list]
        self.assertIn(
            'The project version differs by Python: 3.9: 1.0, 3.14: 2.0', infos
        )
        # The target without requirements resolves nothing
        self.assertEqual(
            ('3.14', [], targets['3.14'].environment), result.calls[1]
        )

    def test_docker_major_series_rejected(self):
        result = self.run_main(
            ['--docker', '--python-versions', '3'], targets={}
        )
        self.assertIsNone(result.content)
        result.find.assert_not_called()
        result.resolver.assert_not_called()

    def test_without_docker_no_containers(self):
        metadata = Metadata.from_raw(
            {
                'name': 'proj',
                'version': '1.0',
                'requires_dist': ['six'],
                'provides_extra': ['x'],
            },
            validate=False,
        )
        result = self.run_main(
            ['--python-versions', '3.12'],
            metadata=metadata,
            resolve=self.resolve_names,
        )
        result.find.assert_not_called()
        result.prepare.assert_not_called()
        result.build.assert_called_once_with(result.directory)
        self.assertEqual([('3.12', [Requirement('six')], None)], result.calls)
        # No environment or sdist_builder argument at all, the resolver's
        # defaults
        kwargs = result.resolver.return_value.resolve.call_args.kwargs
        self.assertNotIn('environment', kwargs)
        self.assertNotIn('sdist_builder', kwargs)
        self.assertEqual(
            ['x'],
            result.resolver.return_value.resolve.call_args.kwargs['extras'],
        )
        self.assertIn('six==1.3.12\n', result.content)

    STATIC_PYPROJECT = """[project]
name = "Proj"
dynamic = ["version"]
dependencies = ["six", "importlib-metadata (<5)"]

[project.optional-dependencies]
Fast_Mode = ["ujson; python_version < '3.11'"]
"""

    # What a build backend makes of STATIC_PYPROJECT
    BUILT = {
        'name': 'Proj',
        'version': '1.0',
        'requires_dist': [
            'six',
            'importlib-metadata<5',
            'ujson; python_version < "3.11" and extra == "fast-mode"',
        ],
        'provides_extra': ['fast-mode'],
    }

    @staticmethod
    def resolve_applicable(python_version, requirements):
        """Resolve the requirements that apply with every extra."""
        environment = dict(default_environment(), python_version=python_version)
        return {
            r.name: {'version': f'1.{python_version}'}
            for r in requirements
            if r.marker is None
            or r.marker.evaluate(dict(environment, extra='fast-mode'))
        }

    def test_static_metadata(self):
        """A static pyproject.toml is read, not built, with the same result."""
        argv = ['--python-versions', '3.10,3.12', '--cooldown-days', '0']
        static = self.run_main(
            argv,
            pyproject=self.STATIC_PYPROJECT,
            resolve=self.resolve_applicable,
        )
        static.build.assert_not_called()
        infos = [c.args[0] for c in static.log.info.call_args_list]
        self.assertIn(
            'Using the static metadata in pyproject.toml, the project is not '
            'built',
            infos,
        )
        self.assertIn(
            'Project: Proj (dynamic version), extras: fast-mode, '
            'python_versions: 3.10, 3.12',
            infos,
        )
        kwargs = static.resolver.return_value.resolve.call_args.kwargs
        self.assertEqual('Proj', kwargs['project_name'])
        self.assertEqual(['fast-mode'], kwargs['extras'])

        built = self.run_main(
            argv + ['--build-project'],
            pyproject=self.STATIC_PYPROJECT,
            metadata=Metadata.from_raw(self.BUILT, validate=False),
            resolve=self.resolve_applicable,
        )
        built.build.assert_called_once_with(built.directory)
        self.assertEqual(
            """# DO NOT EDIT THIS FILE DIRECTLY - use proviso
x-python-version-not-supported; python_version!='3.10' and python_version!='3.12'
importlib-metadata==1.3.10; python_version=='3.10'
importlib-metadata==1.3.12; python_version=='3.12'
six==1.3.10; python_version=='3.10'
six==1.3.12; python_version=='3.12'
ujson==1.3.10; python_version=='3.10'
""",
            static.content,
        )
        self.assertEqual(static.content, built.content)

    def test_static_metadata_extras_canonical(self):
        """--extras matches a static extra by its canonical name."""
        result = self.run_main(
            ['--python-versions', '3.12', '--extras', 'FAST.mode'],
            pyproject=self.STATIC_PYPROJECT,
            resolve=self.resolve_applicable,
        )
        kwargs = result.resolver.return_value.resolve.call_args.kwargs
        self.assertEqual({'fast-mode'}, kwargs['extras'])

    def test_dynamic_dependencies_built(self):
        """When the dependencies are dynamic the project is built."""
        metadata = Metadata.from_raw(self.BUILT, validate=False)
        result = self.run_main(
            ['--python-versions', '3.12'],
            pyproject='[project]\nname = "Proj"\nversion = "1.0"\n'
            'dynamic = ["dependencies"]\n',
            metadata=metadata,
            resolve=self.resolve_applicable,
        )
        result.build.assert_called_once_with(result.directory)
        infos = [c.args[0] for c in result.log.info.call_args_list]
        self.assertNotIn(
            'Using the static metadata in pyproject.toml, the project is not '
            'built',
            infos,
        )
        self.assertIsNotNone(result.content)

    def test_docker_build_project(self):
        """--build-project builds the project in each target's container."""
        targets = self.docker_targets()
        result = self.run_main(
            ['--docker', '--build-project', '--python-versions', '3.9,3.14'],
            pyproject=self.STATIC_PYPROJECT,
            targets=targets,
            resolve=self.resolve_names,
        )
        self.assertIsNotNone(result.content)
        self.assertEqual(
            [None, None],
            [c.kwargs['metadata'] for c in result.prepare.call_args_list],
        )

    def test_docker_static_metadata(self):
        """With static metadata each target is pulled and probed, the
        project isn't built in it."""
        engine = Engine('/usr/bin/podman')
        runs = []

        def fake_run_engine(argv, timeout=None):
            runs.append(argv)
            if argv[1] == 'pull':
                return 0, '', ''
            if argv[-1] == _container_probe_source:
                version = argv[-5].split(':')[-1].split('-')[0]
                major, minor = map(int, version.split('.'))
                return (
                    0,
                    json.dumps(
                        {
                            'python': [major, minor, 1],
                            'markers': dict(
                                default_environment(),
                                python_version=version,
                                python_full_version=f'{version}.1',
                            ),
                            'tags': ['py3-none-any'],
                        }
                    ),
                    '',
                )
            raise AssertionError(f'unexpected engine run {argv}')

        with open(_container_probe.__file__) as fh:
            _container_probe_source = fh.read()

        calls = []

        def fake_resolve(requirements, python_version, **kwargs):
            calls.append((python_version, requirements))
            return self.resolve_applicable(python_version, requirements)

        with TemporaryDirectory() as tmpdir:
            with open(join(tmpdir, 'pyproject.toml'), 'w') as fh:
                fh.write(self.STATIC_PYPROJECT)
            output = join(tmpdir, 'requirements.txt')
            args = parse_args(
                [
                    '--docker',
                    '--python-versions',
                    '3.10,3.12',
                    '--directory',
                    tmpdir,
                    '--filename',
                    output,
                ]
            )
            with (
                patch('proviso.main.find_engine', return_value=engine),
                patch(
                    'proviso.container.run_engine', side_effect=fake_run_engine
                ),
                patch('proviso.main.build_project_metadata') as mock_build,
                patch('proviso.main.Resolver') as mock_resolver,
                patch('proviso.main.log') as mock_log,
                patch('proviso.main.argv', ['proviso']),
            ):
                mock_resolver.return_value.resolve.side_effect = fake_resolve
                resolve_and_write(args, 'session', ['https://idx/simple/'])
            with open(output) as fh:
                content = fh.read()

        mock_build.assert_not_called()
        # Pulled and probed, nothing else, the metadata script never runs
        with open(_container_metadata.__file__) as fh:
            metadata_source = fh.read()
        self.assertFalse(any(metadata_source in argv for argv in runs))
        # Targets are prepared in parallel, so only the counts are fixed
        self.assertEqual(
            ['pull', 'pull', 'run', 'run'], sorted(argv[1] for argv in runs)
        )
        # Every target resolves the same static requirements
        self.assertEqual(['3.10', '3.12'], [c[0] for c in calls])
        self.assertEqual(calls[0][1], calls[1][1])
        infos = [c.args[0] for c in mock_log.info.call_args_list]
        self.assertIn(
            'Using the static metadata in pyproject.toml, the project is not '
            'built',
            infos,
        )
        self.assertFalse(
            any(i.startswith('The project version differs') for i in infos)
        )
        self.assertIn('ujson==1.3.10; python_version==\'3.10\'\n', content)


class TestFindRequirementsPerTarget(TestCase):
    def test_all_empty(self):
        with patch('proviso.main.Resolver') as mock_resolver:
            self.assertEqual(
                {}, find_requirements({'3.9': [], '3.12': []}, ['3.9', '3.12'])
            )
        mock_resolver.assert_not_called()

    def test_direct_reference_in_any_target(self):
        requirements = {
            '3.9': [Requirement('six')],
            '3.12': [Requirement('pkg @ https://u:secret@example.com/p.whl')],
        }
        with (
            patch('proviso.main.Resolver') as mock_resolver,
            patch('proviso.main.exit', side_effect=SystemExit),
            patch('proviso.main.log') as mock_log,
        ):
            with self.assertRaises(SystemExit):
                find_requirements(requirements, ['3.9', '3.12'])
        message = mock_log.error.call_args.args[0]
        self.assertIn('direct references', message)
        self.assertIn('pkg @ https://example.com/p.whl', message)
        self.assertNotIn('secret', message)
        mock_resolver.assert_not_called()

    def test_sdist_builders_per_target(self):
        builders = {'3.9': object(), '3.12': object()}
        requirements = {'3.9': [Requirement('six')], '3.12': []}
        with patch('proviso.main.Resolver') as mock_resolver:
            mock_resolver.return_value.resolve.return_value = {}
            find_requirements(
                requirements,
                ['3.9', '3.12'],
                build_sdists=True,
                sdist_builders=builders,
            )
        calls = mock_resolver.return_value.resolve.call_args_list
        self.assertEqual(
            [builders['3.9'], builders['3.12']],
            [c.kwargs['sdist_builder'] for c in calls],
        )
        self.assertTrue(all(c.kwargs['build_sdists'] for c in calls))

    def test_self_reference_url_redacted(self):
        requirements = {
            '3.9': [Requirement('proj[x] @ https://u:secret@example.com/p.whl')]
        }
        with (
            patch('proviso.main.Resolver') as mock_resolver,
            patch('proviso.main.log') as mock_log,
        ):
            mock_resolver.return_value.resolve.return_value = {}
            find_requirements(requirements, ['3.9'], project_name='proj')
        infos = ' '.join(c.args[0] for c in mock_log.info.call_args_list)
        self.assertNotIn('secret', infos)
        self.assertIn(
            'Requirements for Python 3.9: proj[x] @ https://example.com/p.whl',
            infos,
        )
