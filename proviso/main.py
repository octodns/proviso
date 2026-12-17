import re
from argparse import ArgumentParser, ArgumentTypeError
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address, ip_network
from itertools import combinations
from logging import DEBUG, ERROR, INFO, WARNING, basicConfig, getLogger
from os import getcwd, getenv
from os.path import abspath, dirname, expanduser, isdir, join
from sqlite3 import Error as SqliteError
from sys import argv, exit
from urllib.parse import urlsplit

import httpx2
from build import BuildBackendException
from packaging.metadata import InvalidMetadata
from packaging.utils import canonicalize_name
from resolvelib import ResolutionImpossible, ResolutionTooDeep

from proviso.builder import Builder, static_project_metadata
from proviso.container import (
    DEFAULT_IMAGE,
    ContainerError,
    find_engine,
    prepare_target,
    stop_engines,
)
from proviso.python import Python
from proviso.resolver import (
    MetadataUnavailableError,
    Resolver,
    UnsupportedRequirementError,
    is_exact_pin,
    is_self_reference,
    make_identifier,
    redact_requirement,
)
from proviso.series import PythonSeries
from proviso.utils import (
    CachingClient,
    RedactingFilter,
    default_cache_db_path,
    redact_urls,
)

log = getLogger('proviso')

DEFAULT_INDEX_URL = 'https://pypi.org/simple/'

# The local addresses unearth accepts an http index on, along with localhost
LOOPBACK_V4 = ip_network('127.0.0.0/8')

# A URL's scheme, as redact_urls finds it
URL_SCHEME = re.compile(r'[a-zA-Z][a-zA-Z0-9+.-]*://')
# What follows the scheme up to the end of the authority
URL_AUTHORITY_END = re.compile(r'[^/?#]*')

# The most target Pythons whose containers are prepared at once
MAX_PARALLEL_TARGETS = 8

INSECURE_INDEX_URL = 'it must use https, or http only for localhost'
INVALID_INDEX_URL = "it isn't a valid URL, check its host and port"

LEVELS = {
    'DEBUG': DEBUG,
    'INFO': INFO,
    'WARNING': WARNING,
    'ERROR': ERROR,
    'debug': DEBUG,
    'info': INFO,
    'warning': WARNING,
    'error': ERROR,
}


def build_project_metadata(directory):
    """Build project metadata and handle exceptions."""
    builder = Builder(directory)
    try:
        return builder.metadata
    except BuildBackendException as e:
        cpe = e.exception
        log.error(f'''Failed to build project.

captured stdout:
--------------------------------------------------------------------------------
{cpe.output.decode('utf-8')}
--------------------------------------------------------------------------------
captured stderr:
--------------------------------------------------------------------------------
{cpe.stderr.decode('utf-8')}
--------------------------------------------------------------------------------
''')
        exit(1)


def static_metadata(args, directory):
    """Return the project's static metadata from pyproject.toml, or None.

    None when --build-project is given or the project has to be built, see
    static_project_metadata.
    """
    if args.build_project:
        return None
    metadata = static_project_metadata(directory)
    if metadata is not None:
        log.info(
            'Using the static metadata in pyproject.toml, the project is not '
            'built'
        )
    return metadata


def project_version(metadata):
    """Return the project's version, or None when it isn't known.

    Static metadata has no version when pyproject.toml declares it dynamic.
    """
    try:
        return metadata.version
    except InvalidMetadata:
        return None


def format_and_print_metadata(metadata, extras, python_versions):
    """Format and print project metadata."""
    version = project_version(metadata)
    if version is None:
        version = '(dynamic version)'
    log.info(
        f'Project: {metadata.name} {version}, '
        f'extras: {", ".join(extras)}, '
        f'python_versions: {", ".join(python_versions)}'
    )


def non_negative_int(value):
    """argparse type for an option that takes zero or more days."""
    try:
        number = int(value)
    except ValueError:
        raise ArgumentTypeError(f'invalid int value: {value!r}') from None
    if number < 0:
        raise ArgumentTypeError(f'must be 0 or greater, got {number}')
    return number


def cache_db_setting(cache_db, no_cache):
    """Return the HTTP cache database to use and whether it was requested.

    --no-cache comes first, then --cache-db, then PROVISO_CACHE_DB, then the
    per-user default. An empty --cache-db or PROVISO_CACHE_DB turns the
    persistent cache off. Returns a path of None for an in-memory cache.
    """
    if no_cache:
        return None, False
    if cache_db is None:
        cache_db = getenv('PROVISO_CACHE_DB')
    if cache_db is not None:
        return expanduser(cache_db) or None, True
    try:
        return default_cache_db_path(), False
    except RuntimeError as e:
        # Path.home() raises when there's no home directory
        log.warning(
            'unable to find the per-user cache directory, caching in memory '
            f'instead: {e}'
        )
        return None, False


def _url_scheme(url):
    """Return a URL's scheme with its ://, or None if it doesn't have one."""
    match = URL_SCHEME.match(url)
    return match.group(0) if match else None


def _shown_url(url):
    """Return a URL for a message, with anything that may be credentials
    redacted.

    Only for a URL with a scheme, see _url_scheme. If it has an @ anywhere,
    everything between the scheme and the last @ is redacted, so it's safe
    however malformed the URL is.
    """
    if '@' not in url:
        return url
    return f'{_url_scheme(url)}***@{url.rpartition("@")[2]}'


def _index_url_problem(url):
    """Return why an index URL with a scheme can't be used, or None.

    It must be https, or http to the local host, since unearth silently skips
    an index with any other origin, see CachingClient.iter_secure_origins.
    urlsplit and httpx2 must also agree on its host, so the host checked here
    is the one requested.
    """
    scheme = _url_scheme(url)
    if scheme.lower() not in ('https://', 'http://'):
        return INSECURE_INDEX_URL
    after_scheme = url[len(scheme) :]
    authority = URL_AUTHORITY_END.match(after_scheme).group(0)
    if '@' in after_scheme[len(authority) :]:
        # Usually credentials with an unencoded /, ? or #, which end the
        # authority, so they can't be told from the rest of the URL
        return (
            'it has an @ after the host, percent-encode an @ in its path or '
            'query as %40, and any /, ?, # and @ in its credentials, e.g. / '
            'as %2F'
        )
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port
        parsed = httpx2.URL(url)
    except (ValueError, httpx2.InvalidURL):
        return INVALID_INDEX_URL
    if host not in (parsed.host, parsed.raw_host.decode()):
        return INVALID_INDEX_URL
    if parts.scheme == 'http' and not _local_host(host):
        return INSECURE_INDEX_URL
    return None


def _local_host(host):
    """Return whether host is localhost, 127.0.0.0/8 or ::1."""
    if host == 'localhost':
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address in LOOPBACK_V4 or address == ip_address('::1')


def index_urls_setting(index_url, extra_index_urls):
    """Return the package index URLs to use, in search order.

    That's the extra indexes in the order given, then the base index.
    --index-url takes precedence over PROVISO_INDEX_URL, which defaults to
    PyPI, and --extra-index-url over PROVISO_EXTRA_INDEX_URL, which is split
    on whitespace. An empty PROVISO_INDEX_URL is the same as unset, and an
    empty --extra-index-url is ignored, so it can override
    PROVISO_EXTRA_INDEX_URL with no extra indexes. A URL given more than once
    is kept where it first appears. Logs an error and exits for a URL that
    can't be used, see _index_url_problem.
    """
    # (url, source, 1-based position in a source of several URLs)
    if extra_index_urls is not None:
        extras = [
            (url, '--extra-index-url', i)
            for i, url in enumerate(extra_index_urls, 1)
            if url
        ]
    else:
        extras = [
            (url, 'PROVISO_EXTRA_INDEX_URL', i)
            for i, url in enumerate(
                (getenv('PROVISO_EXTRA_INDEX_URL') or '').split(), 1
            )
        ]
    if index_url is not None:
        base = (index_url, '--index-url', None)
    elif (getenv('PROVISO_INDEX_URL') or '').strip():
        base = (getenv('PROVISO_INDEX_URL').strip(), 'PROVISO_INDEX_URL', None)
    else:
        base = (DEFAULT_INDEX_URL, None, None)
    entries = extras + [base]

    # Checked for every URL first, so a piece of a URL that
    # PROVISO_EXTRA_INDEX_URL split on its whitespace is reported, rather
    # than the URL's start, which is shown
    for url, source, position in entries:
        if not _url_scheme(url):
            # Never shown, it may be anything, e.g. part of a password
            where = f'entry {position} of {source}' if position else source
            message = f"Invalid package index URL: {where} isn't a URL"
            if source == 'PROVISO_EXTRA_INDEX_URL':
                message += (
                    f', {source} is split on whitespace, so percent-encode '
                    'any whitespace in a URL as %20'
                )
            log.error(message)
            exit(1)

    for url, source, position in entries:
        if any(c.isspace() for c in url):
            problem = 'it must not contain whitespace, percent-encode it as %20'
        else:
            problem = _index_url_problem(url)
        if problem:
            if source.startswith('--'):
                # Already on the command line, so shown, redacted
                where = f'{_shown_url(url)} from {source}'
            else:
                # Never shown, a split PROVISO_EXTRA_INDEX_URL can leave any
                # piece of a URL, credentials included, looking like one
                where = f'entry {position} of {source}' if position else source
            log.error(f'Invalid package index URL {where}: {problem}')
            exit(1)

    index_urls = list(dict.fromkeys(url for url, _, _ in entries))
    shown = ', '.join(_shown_url(url) for url in index_urls)
    log.info(f'Package indexes, in search order: {shown}')
    return index_urls


def _http_error_detail(error):
    """Describe an httpx2 transport or status error without the URL.

    Any URL in a transport error's text has its credentials redacted.
    """
    if isinstance(error, httpx2.HTTPStatusError):
        response = error.response
        return f'HTTP {response.status_code} {response.reason_phrase}'
    return redact_urls(str(error)) or type(error).__name__


def _http_error_message(error):
    """Describe an httpx2 transport or status error, naming the URL if known.

    The URL's credentials, if any, are redacted.
    """
    detail = _http_error_detail(error)
    try:
        return f'{redact_urls(str(error.request.url))}: {detail}'
    except RuntimeError:
        # the request was never attached to the error
        return detail


def _resolution_error_message(error, python_version, cooldown=False):
    """Return the one error message that describes a resolution failure."""
    prefix = f'Unable to resolve dependencies for Python {python_version}'
    if isinstance(error, ResolutionImpossible):
        # resolvelib records one cause per rejected release of the parent, so
        # the number of causes says nothing about whether anything conflicts
        causes = [
            (
                str(cause.requirement),
                (
                    f'{make_identifier(cause.parent.name, cause.parent.extras)}'
                    f'=={cause.parent.version}'
                    if cause.parent is not None
                    else 'the project'
                ),
            )
            for cause in error.causes
        ]
        if len({requirement for requirement, _ in causes}) == 1:
            # one requirement nothing satisfies, not a conflict
            parents = list(dict.fromkeys(parent for _, parent in causes))
            shown = ', '.join(parents[:3])
            if len(parents) > 3:
                shown = f'{shown} and {len(parents) - 3} more'
            # the cooldown exempts a version a project requirement pins
            # exactly, so it can't be why no version of that matched
            exempt = any(
                cause.parent is None
                and any(is_exact_pin(s) for s in cause.requirement.specifier)
                for cause in error.causes
            )
            hint = (
                '; releases inside the --cooldown-days window are excluded'
                if cooldown and not exempt
                else ''
            )
            return (
                f'{prefix}: no version of {error.causes[0].requirement.name} '
                f'satisfies {causes[0][0]} (from {shown}){hint}'
            )
        conflicts = '\n'.join(
            f'  {requirement} (from {parent})'
            for requirement, parent in dict.fromkeys(causes)
        )
        return f'{prefix}, these requirements conflict:\n{conflicts}'
    if isinstance(error, ResolutionTooDeep):
        return (
            f'{prefix}: gave up after the limit of {error.round_count} '
            'resolution rounds'
        )
    if isinstance(error, httpx2.HTTPError):
        return f'{prefix}: request failed: {_http_error_message(error)}'
    return f'{prefix}: {error}'


def find_requirements(
    requirements,
    python_versions,
    session=None,
    exclude_newer_than=None,
    allow_prereleases=False,
    extras=(),
    build_sdists=False,
    project_name=None,
    index_urls=None,
    keyring=False,
    environments=None,
    sdist_builders=None,
):
    """Resolve the requirements for each target Python.

    requirements is either one list of requirements for every target, or a
    dict with each target's own list, keyed by its Python version.
    environments is an optional dict of each target's TargetEnvironment, and
    sdist_builders of each target's sdist builder, keyed the same way, see
    Resolver.resolve.
    """

    if isinstance(requirements, dict):
        per_target = requirements
        if not any(per_target.values()):
            return {}
        everything = list(
            dict.fromkeys(r for rs in per_target.values() for r in rs)
        )
    else:
        if not requirements:
            return {}
        per_target = None
        everything = requirements

    # Direct references aren't supported. Check every requirement, whatever
    # its marker, so the result doesn't depend on the target Pythons. One on
    # the project itself is a self-reference, it's never resolved and its URL
    # is ignored, see filter_requirements
    direct = [
        redact_requirement(r)
        for r in everything
        if r.url is not None and not is_self_reference(r, project_name)
    ]
    if direct:
        log.error(
            'The project requires direct references, which proviso does not '
            f'support: {", ".join(direct)}'
        )
        exit(1)

    def shown(requirements):
        # A self-reference can still have a URL, which is redacted
        return ', '.join(
            str(r) if r.url is None else redact_requirement(r)
            for r in requirements
        )

    if per_target is None:
        log.info(f'Requirements: {shown(requirements)}')

    # Create one resolver instance (shared session across all Python versions)
    resolver = Resolver(index_urls=index_urls, session=session, keyring=keyring)

    # Collect versions: versions[package][version] = [python_versions]
    versions = defaultdict(lambda: defaultdict(list))

    # Resolve for each Python version
    for python_version in python_versions:
        log.info(f'Resolving dependencies for Python {python_version}')

        target_requirements = requirements
        if per_target is not None:
            target_requirements = per_target[python_version]
            log.info(
                f'Requirements for Python {python_version}: '
                f'{shown(target_requirements)}'
            )
        # Only passed when given, the resolver's default is the running
        # interpreter's environment
        kwargs = {}
        if environments is not None:
            kwargs['environment'] = environments[python_version]
        if sdist_builders is not None:
            kwargs['sdist_builder'] = sdist_builders[python_version]

        try:
            resolved = resolver.resolve(
                target_requirements,
                python_version=python_version,
                exclude_newer_than=exclude_newer_than,
                allow_prereleases=allow_prereleases,
                extras=extras,
                build_sdists=build_sdists,
                project_name=project_name,
                **kwargs,
            )
        except (
            MetadataUnavailableError,
            ResolutionImpossible,
            ResolutionTooDeep,
            UnsupportedRequirementError,
            httpx2.HTTPError,
        ) as e:
            log.error(
                _resolution_error_message(
                    e, python_version, cooldown=exclude_newer_than is not None
                )
            )
            exit(1)

        log.info(
            f'Resolved {len(resolved)} dependencies for Python {python_version}'
        )

        # Accumulate into versions dict
        for name, info in resolved.items():
            versions[name][info['version']].append(python_version)

    return versions


def write_requirements_to_file(
    versions, python_versions, filename, header=None
):
    """Write resolved requirements to file."""
    series = {v: PythonSeries(v) for v in python_versions}
    with open(filename, 'w') as fh:  # Changed to 'w' mode for writing
        if header:
            fh.write(header)
            if not header.endswith('\n'):
                fh.write('\n')

        fh.write('x-python-version-not-supported; ')
        fh.write(
            ' and '.join(series[v].guard_marker() for v in python_versions)
        )
        fh.write('\n')

        for pkg, vers in sorted(versions.items()):
            for ver, pythons in vers.items():
                # same pkg ver for all pythons
                fh.write(pkg)
                fh.write('==')
                fh.write(ver)
                if pythons != python_versions:
                    fh.write('; ')
                    fh.write(
                        ' or '.join(series[p].match_marker() for p in pythons)
                    )
                fh.write('\n')


def select_extras(args, provides_extra):
    """Return the extras to include, all of provides_extra by default.

    Requested extras are matched by their canonical names, which are
    returned. Logs an error and exits when --extras names one that isn't
    provided.
    """
    if args.extras is None:
        return provides_extra or []
    requested = set(e.strip() for e in args.extras.split(',') if e.strip())
    # Validate that requested extras exist
    available_extras = set(provides_extra or [])
    available = {canonicalize_name(e) for e in available_extras}
    invalid_extras = {
        e for e in requested if canonicalize_name(e) not in available
    }
    if invalid_extras:
        log.error(
            f"Invalid extras requested: {', '.join(sorted(invalid_extras))}. "
            f"Available extras: {', '.join(sorted(available_extras)) if available_extras else 'none'}"
        )
        exit(1)
    return {canonicalize_name(e) for e in requested}


def select_python_versions(args, session=None):
    """Return the target Python versions, the active ones by default.

    Logs an error and exits when one isn't valid or two overlap.
    """
    if args.python_versions is None:
        # If no python versions specified, use active versions from endoflife.date
        python = Python(session=session)
        try:
            python_versions = [release['cycle'] for release in python.active]
        except httpx2.HTTPError as e:
            log.error(
                'Unable to look up the active Python versions from '
                f'{Python.API_URL}: {_http_error_detail(e)}'
            )
            exit(1)
            python_versions = []
    else:
        python_versions = [
            v.strip() for v in args.python_versions.split(',') if v.strip()
        ]

    series = []
    for v in python_versions:
        try:
            series.append((v, PythonSeries(v)))
        except ValueError:
            log.error(f'Invalid Python version {v!r}, expected X, X.Y or X.Y.Z')
            exit(1)
            break

    # Each release may be covered by only one target, otherwise the output
    # would pin a package twice for the same interpreter
    for (a, sa), (b, sb) in combinations(series, 2):
        if sa.overlaps(sb):
            log.error(
                f'Python versions {a} and {b} overlap; each release may be covered by only one target'
            )
            exit(1)
            break

    return python_versions


def output_settings(args):
    """Return the project directory, output path and header.

    The directory has ~ expanded. A filename without a directory goes in the
    project directory. The header has [command line] replaced.
    """
    # Expand user path (e.g., ~ -> /home/username)
    directory = expanduser(args.directory)

    # Determine output path: if filename has a directory component, use as-is;
    # otherwise place it in the project directory
    filename = args.filename
    if dirname(filename):
        output_path = expanduser(filename)
    else:
        output_path = join(directory, filename)

    # Build the header, without the credentials of any URL on the command line
    command_line = redact_urls(' '.join(argv))
    if args.header is None:
        # Default header
        header = f'# DO NOT EDIT THIS FILE DIRECTLY - use {command_line}\n'
    else:
        # User-provided header, replace [command line] placeholder
        header = args.header.replace('[command line]', command_line)
        if header and not header.endswith('\n'):
            header += '\n'

    return {
        'directory': directory,
        'output_path': output_path,
        'header': header,
    }


def parse_and_validate_args(metadata, args, session=None):
    """Parse and validate command line arguments.

    Args:
        metadata: Project metadata
        args: Parsed command line arguments
        session: Optional cached HTTP client for API requests

    Returns a dict with parsed values:
    - directory: expanded directory path
    - extras: set of extras to include
    - python_versions: list of Python versions
    - output_path: full path for output file
    - header: header string to write to file
    """
    extras = select_extras(args, metadata.provides_extra)
    python_versions = select_python_versions(args, session=session)
    return {
        'extras': extras,
        'python_versions': python_versions,
        **output_settings(args),
    }


def _map_in_order(fn, items, workers, interrupt=None):
    """Call fn with each of items in a pool of workers threads.

    Returns the results in items' order. The first failure, in items' order,
    is raised once the running calls finish, and calls not started yet are
    cancelled. On a KeyboardInterrupt, in this thread or a worker, interrupt
    is called, when given, before it's re-raised. That includes one while
    waiting for the running calls to finish, after a failure or another
    KeyboardInterrupt.
    """
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = [executor.submit(fn, item) for item in items]
        return [future.result() for future in futures]
    except KeyboardInterrupt:
        if interrupt is not None:
            interrupt()
        raise
    finally:
        try:
            executor.shutdown(wait=True, cancel_futures=True)
        except KeyboardInterrupt:
            # Not retried, the interpreter joins the workers as it exits.
            # Once interrupt has stopped their engine processes they return
            # within run_engine's POLL_INTERVAL
            if interrupt is not None:
                interrupt()
            raise


def container_targets(args, directory, python_versions, metadata=None):
    """Run each target Python's containers, see proviso.container.

    Returns a dict of ContainerTargets keyed by Python version. Logs an error
    and exits when the project directory doesn't exist, a target can't run in
    a container, a container fails, or the targets don't agree on the
    project's name. Given the project's metadata, every target uses it and
    the project isn't built, see prepare_target.
    """
    # Checked before any engine runs, docker's -v would create it
    if not isdir(directory):
        log.error(
            f"The project directory {directory} doesn't exist or isn't a "
            'directory'
        )
        exit(1)
    if not python_versions:
        log.error('No Python versions to target')
        exit(1)
    for version in python_versions:
        if len(PythonSeries(version).release) == 1:
            log.error(
                f'Python version {version} is a whole major series, which '
                "--docker can't run as one image; use X.Y or X.Y.Z"
            )
            exit(1)

    try:
        engine = find_engine(args.docker_command)
        log.info(f'Container engine: {engine}')
        # Prepared in parallel, a Ctrl-C stops the running containers
        prepared = _map_in_order(
            lambda version: prepare_target(
                engine, args.docker_image, version, directory, metadata=metadata
            ),
            python_versions,
            min(len(python_versions), MAX_PARALLEL_TARGETS),
            stop_engines,
        )
        targets = dict(zip(python_versions, prepared))
    except ContainerError as e:
        log.error(str(e))
        exit(1)

    names = {target.name for target in targets.values()}
    if len(names) > 1:
        shown = ', '.join(
            f'{version}: {target.metadata.name}'
            for version, target in targets.items()
        )
        log.error(f'The project name differs between Python versions: {shown}')
        exit(1)

    return targets


def resolve_and_write(args, session, index_urls):
    """Get the project's metadata, resolve it and write the requirements.

    The metadata is read from pyproject.toml when it's static, see
    static_metadata. Otherwise, with --docker, each target Python's metadata
    comes from its containers, see container_targets, and without it the
    project is built on the host. The environment comes from each target's
    container with --docker, otherwise it's the running interpreter's.
    """
    if args.docker:
        # The targets come first, each has its own metadata
        python_versions = select_python_versions(args, session=session)
        settings = output_settings(args)
        directory = abspath(settings['directory'])
        targets = container_targets(
            args,
            directory,
            python_versions,
            metadata=static_metadata(args, directory),
        )
        metadata = targets[python_versions[0]].metadata
        provides_extra = sorted(
            {
                extra
                for target in targets.values()
                for extra in target.metadata.provides_extra or []
            }
        )
        extras = select_extras(args, provides_extra)
        parsed = {
            'extras': extras,
            'python_versions': python_versions,
            **settings,
        }
        format_and_print_metadata(metadata, extras, python_versions)
        if (
            len({str(project_version(t.metadata)) for t in targets.values()})
            > 1
        ):
            shown = ', '.join(
                f'{version}: {project_version(target.metadata)}'
                for version, target in targets.items()
            )
            log.info(f'The project version differs by Python: {shown}')
        requirements = {
            version: target.metadata.requires_dist or []
            for version, target in targets.items()
        }
        environments = {
            version: target.environment for version, target in targets.items()
        }
        sdist_builders = {
            version: target.sdist_builder for version, target in targets.items()
        }
    else:
        metadata = static_metadata(args, args.directory)
        if metadata is None:
            metadata = build_project_metadata(args.directory)

        # Parse and validate arguments
        parsed = parse_and_validate_args(metadata, args, session=session)

        format_and_print_metadata(
            metadata, parsed['extras'], parsed['python_versions']
        )

        requirements = metadata.requires_dist or []
        environments = None
        sdist_builders = None

    # Calculate exclude_newer_than if cooldown is enabled
    exclude_newer_than = None
    if args.cooldown_days > 0:
        exclude_newer_than = datetime.now(timezone.utc) - timedelta(
            days=args.cooldown_days
        )
        log.info(
            f'Dependency cooldown: excluding packages uploaded after {exclude_newer_than.isoformat()}'
        )

    versions = find_requirements(
        requirements,
        python_versions=parsed['python_versions'],
        session=session,
        exclude_newer_than=exclude_newer_than,
        allow_prereleases=args.pre,
        extras=parsed['extras'],
        build_sdists=args.build_sdists,
        project_name=metadata.name,
        index_urls=index_urls,
        keyring=args.keyring,
        environments=environments,
        sdist_builders=sdist_builders,
    )

    write_requirements_to_file(
        versions,
        parsed['python_versions'],
        parsed['output_path'],
        header=parsed['header'],
    )


def image_template(value):
    """argparse type for --docker-image, which must contain {version}."""
    if '{version}' not in value:
        raise ArgumentTypeError(
            f'must contain {{version}}, e.g. {DEFAULT_IMAGE}, got {value!r}'
        )
    return value


def parse_args(args=None):
    """Parse and check the command line, args defaults to sys.argv's."""
    parser = ArgumentParser(
        description='Extract project requirements, resolve dependencies, and manage requirements.txt'
    )
    parser.add_argument(
        '--directory',
        default=getcwd(),
        help='Project root directory (default: current directory)',
    )
    parser.add_argument(
        '--extras',
        default=None,
        help='Comma-separated list of extras to include (e.g., "dev,test"). Defaults to all defined extras.',
    )
    parser.add_argument(
        '--python-versions',
        default=None,
        help='Comma-separated list of Python versions (e.g., "3.9,3.10,3.11"). Defaults to currently active versions per endoflife.date.',
    )
    parser.add_argument(
        '--filename',
        default='requirements.txt',
        help='Output filename or path for requirements (default: requirements.txt). If just a filename, will be placed in --directory; if a path, will be used as-is.',
    )
    parser.add_argument(
        '--level',
        default='WARNING',
        choices=sorted(LEVELS.keys()),
        help='Logging level (default: WARNING)',
    )
    parser.add_argument(
        '--header',
        default=None,
        help='Header comment to place at the top of the requirements file. Use the string "[command line]" to insert the actual command that was run. (default: "# DO NOT EDIT THIS FILE DIRECTLY - use [command line]")',
    )
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument(
        '--cache-db',
        default=None,
        help='Path to SQLite database for persistent HTTP caching. If not specified, checks the PROVISO_CACHE_DB environment variable. If neither is set, uses http-cache.db in the per-user cache directory, for example ~/.cache/proviso/. An empty value uses in-memory caching.',
    )
    cache.add_argument(
        '--no-cache',
        action='store_true',
        default=False,
        help='Use in-memory HTTP caching for this run instead of a persistent cache, ignoring PROVISO_CACHE_DB.',
    )
    parser.add_argument(
        '--index-url',
        default=None,
        help=f'Base URL of the package index (PEP 503 simple API) to resolve against, searched after any --extra-index-url. If not specified, checks the PROVISO_INDEX_URL environment variable. Default: {DEFAULT_INDEX_URL}',
    )
    parser.add_argument(
        '--extra-index-url',
        action='append',
        default=None,
        help='URL of a package index to search before --index-url. Repeat for several, searched in the order given. If not specified, checks the PROVISO_EXTRA_INDEX_URL environment variable, a whitespace-separated list. An empty value is ignored, so --extra-index-url "" '
        'means no extra indexes. Each package comes from the first index that has any files for it.',
    )
    parser.add_argument(
        '--keyring',
        action='store_true',
        default=False,
        help='On a 401 from a package index, look up credentials with the keyring package or command, as pip does. Off by default because a keyring backend may prompt or block.',
    )
    parser.add_argument(
        '--cooldown-days',
        type=non_negative_int,
        default=7,
        help='Exclude releases first uploaded within this many days (dependency cooldown). Files added later to an older release are still used, and a version the project pins exactly with == or === is exempt. Default: 7. Use 0 to disable.',
    )
    parser.add_argument(
        '--pre',
        action='store_true',
        default=False,
        help='Include pre-release versions for all packages. By default, pre-releases are only used for a package whose specifier names one (e.g. "foo>=2.0b1").',
    )
    parser.add_argument(
        '--build-sdists',
        action='store_true',
        default=False,
        help="Allow proviso to run a package's build backend to learn its dependencies when neither the index nor the sdist provides usable metadata. This executes the package's build code. The build runs under the Python running proviso, not the target Python, unless you also pass --docker, which runs it in each target Python's container.",
    )
    parser.add_argument(
        '--build-project',
        action='store_true',
        default=False,
        help="Always build the project's metadata with its build backend, even when pyproject.toml declares its dependencies statically. For build backends that don't follow [project], e.g. setuptools before 61. proviso already builds the project when [tool.poetry] declares dependencies or extras.",
    )
    parser.add_argument(
        '--docker',
        action='store_true',
        default=False,
        help='Run each target Python in a container from an official python image, with docker or podman, to learn its marker environment and wheel tags and to build the project\'s metadata, and any sdists that --build-sdists allows. Resolution, index access and credentials stay on the host. See the README.',
    )
    parser.add_argument(
        '--docker-command',
        default=None,
        help='Container engine executable for --docker. Default: the first of docker and podman that is on the PATH and answers "version".',
    )
    parser.add_argument(
        '--docker-image',
        type=image_template,
        default=None,
        help=f'Image for each target Python with --docker, {{version}} is replaced by the target\'s version as given. Default: {DEFAULT_IMAGE}, falling back to its -rc-slim variant for a pre-release Python.',
    )

    parsed = parser.parse_args(args)

    if not parsed.docker:
        for option, value in (
            ('--docker-command', parsed.docker_command),
            ('--docker-image', parsed.docker_image),
        ):
            if value is not None:
                parser.error(f'{option} requires --docker')
    elif parsed.docker_image is None:
        parsed.docker_image = DEFAULT_IMAGE

    return parsed


def main():  # pragma: no cover
    args = parse_args()

    # Configure logging
    basicConfig(
        level=LEVELS.get(args.level, WARNING),
        format='%(asctime)s [%(levelname)-8s] %(message)s',
        datefmt='%Y-%m-%dT%H:%M:%S',
    )
    # Keep index credentials out of every log message, proviso's or not
    for handler in getLogger().handlers:
        handler.addFilter(RedactingFilter())

    # Suppress verbose httpx2 logging unless we're in DEBUG mode
    if args.level != 'DEBUG':
        getLogger('httpx2').setLevel(WARNING)

    index_urls = index_urls_setting(args.index_url, args.extra_index_url)

    cache_db_path, requested = cache_db_setting(args.cache_db, args.no_cache)
    # A cache the user asked for must work, the default one is best effort
    try:
        session = CachingClient(
            cache_db_path=cache_db_path, fall_back_to_memory=not requested
        )
    except (OSError, SqliteError) as e:
        log.error(f'Unable to use the HTTP cache {cache_db_path}: {e}')
        exit(1)

    # Create shared caching client for all HTTP requests
    with session:
        resolve_and_write(args, session, index_urls)


if __name__ == '__main__':  # pragma: no cover
    main()
