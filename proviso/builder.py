import re
from contextlib import contextmanager
from functools import cached_property
from logging import getLogger
from os import environ
from os.path import isfile, join
from subprocess import CalledProcessError, run
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from build import ProjectBuilder
from build.util import project_wheel_metadata
from packaging.markers import Marker
from packaging.metadata import Metadata, parse_email
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

try:
    from tomllib import load as toml_load
except ImportError:  # Python 3.10
    from tomli import load as toml_load

log = getLogger('proviso.builder')

# PEP 643: from Metadata-Version 2.2 on, an sdist's PKG-INFO fields are
# reliable unless they're listed in Dynamic.
_RELIABLE_PKG_INFO_VERSION = Version('2.2')

# A valid Provides-Extra value from Metadata-Version 2.3 on, which an
# optional-dependencies key must be once canonicalized
_EXTRA_NAME = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')

# These can hold index credentials, which the build backend has no use for
_WITHHELD_ENVIRON = frozenset(('PROVISO_INDEX_URL', 'PROVISO_EXTRA_INDEX_URL'))


def _runner(cmd, cwd=None, extra_environ=None):
    env = {k: v for k, v in environ.items() if k not in _WITHHELD_ENVIRON}
    if extra_environ is not None:
        env.update(extra_environ)

    run(cmd, cwd=cwd, env=env, capture_output=True, check=True)


@contextmanager
def _withheld_environ():
    """Remove _WITHHELD_ENVIRON from this process's environment until exit.

    build installs the isolated environment's requirements with this
    process's environment, and offers no way to filter it.
    """
    saved = {k: environ.pop(k) for k in _WITHHELD_ENVIRON if k in environ}
    try:
        yield
    finally:
        environ.update(saved)


class Builder:
    def __init__(self, directory):
        self.directory = directory

    @cached_property
    def metadata(self):
        builder = ProjectBuilder(self.directory, runner=_runner)
        with TemporaryDirectory() as tmpdir:
            metadata_path = builder.metadata_path(tmpdir)
            with open(join(metadata_path, 'METADATA')) as f:
                return Metadata.from_email(f.read())


def _is_str_list(value):
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _poetry_dependencies(data):
    """Return whether [tool.poetry] may declare dependencies.

    poetry-core 2 still takes Requires-Dist from [tool.poetry.dependencies]
    and extras from [tool.poetry.extras] when [project] declares none. Any
    dependency other than python, any extra, or a table of the wrong type
    counts.
    """
    tool = data.get('tool', {})
    if not isinstance(tool, dict):
        return True
    poetry = tool.get('poetry', {})
    if not isinstance(poetry, dict):
        return True
    dependencies = poetry.get('dependencies', {})
    extras = poetry.get('extras', {})
    if not isinstance(dependencies, dict) or not isinstance(extras, dict):
        return True
    return bool(extras) or any(k.lower() != 'python' for k in dependencies)


def _static_project(directory):
    """Return pyproject.toml's [project] table if its dependencies are static.

    Returns (project, None), or (None, why not).
    """
    path = join(directory, 'pyproject.toml')
    if not isfile(path):
        return None, 'there is no pyproject.toml'
    try:
        with open(path, 'rb') as f:
            data = toml_load(f)
    except (OSError, ValueError) as e:
        return None, f'pyproject.toml could not be read: {e}'

    project = data.get('project')
    if not isinstance(project, dict):
        return None, 'pyproject.toml has no [project] table'
    name = project.get('name')
    if not isinstance(name, str) or not name:
        return None, '[project] has no name'
    try:
        canonicalize_name(name, validate=True)
    except InvalidName:
        return None, f'[project] name {name!r} is invalid'
    dynamic = project.get('dynamic', [])
    if not _is_str_list(dynamic):
        return None, '[project] dynamic is not a list of strings'
    # A list field may be both static and dynamic, with the backend adding to
    # it (PEP 808), so any mention of one means it has to be built
    for key in ('name', 'dependencies', 'optional-dependencies'):
        if key in dynamic:
            return None, f'[project] {key} is dynamic'
    if not _is_str_list(project.get('dependencies', [])):
        return None, '[project] dependencies is not a list of strings'
    optional = project.get('optional-dependencies', {})
    if not isinstance(optional, dict) or not all(
        _is_str_list(v) for v in optional.values()
    ):
        return None, (
            '[project] optional-dependencies is not a table of lists of '
            'strings'
        )

    # hatchling formats {...} context fields into these strings and
    # pdm-backend expands ${VAR}, either can be inside a marker's quoted value
    if any(
        '{' in r
        for requirements in (
            project.get('dependencies', []),
            *optional.values(),
        )
        for r in requirements
    ):
        return None, (
            '[project] has a dependency with a {, which the build backend may '
            'replace'
        )

    if _poetry_dependencies(data):
        return None, '[tool.poetry] declares dependencies or extras'

    # An older setuptools fills a missing key from setup.py or setup.cfg
    missing = [
        key
        for key in ('dependencies', 'optional-dependencies')
        if key not in project
    ]
    legacy = [
        f for f in ('setup.py', 'setup.cfg') if isfile(join(directory, f))
    ]
    if missing and legacy:
        return None, (
            f'[project] has no {" or ".join(missing)}, which an older '
            f'setuptools takes from {legacy[0]}'
        )

    # Required, static or dynamic, but not both
    if 'version' in project:
        if 'version' in dynamic:
            return None, '[project] version is both static and dynamic'
        version = project['version']
        if not isinstance(version, str):
            return None, '[project] version is not a string'
        try:
            Version(version)
        except InvalidVersion:
            return None, f'[project] version {version!r} is invalid'
    elif 'version' not in dynamic:
        return None, '[project] has no version'

    return project, None


def static_project_metadata(directory):
    """Return the Metadata a project's pyproject.toml declares statically.

    That's its name, version, Requires-Dist and Provides-Extra, from a
    [project] table whose name, dependencies and optional-dependencies aren't
    dynamic; a build backend must use them as they are. The version is left
    out when it's dynamic. Returns None, logging why at DEBUG, when the
    project has to be built to learn them or when pyproject.toml is invalid,
    so that the build reports it.
    """
    project, reason = _static_project(directory)
    if project is None:
        log.debug(f'Building the project metadata: {reason}')
        return None

    try:
        requires_dist = [
            str(Requirement(r)) for r in project.get('dependencies', [])
        ]
        provides_extra = []
        for extra, requirements in project.get(
            'optional-dependencies', {}
        ).items():
            canonical = canonicalize_name(extra)
            if not _EXTRA_NAME.match(canonical):
                log.debug(
                    'Building the project metadata: [project] '
                    f'optional-dependencies has an invalid extra {extra!r}'
                )
                return None
            if canonical in provides_extra:
                log.debug(
                    'Building the project metadata: [project] '
                    f'optional-dependencies has the extra {canonical!r} more '
                    'than once'
                )
                return None
            provides_extra.append(canonical)
            for r in requirements:
                requirement = Requirement(r)
                condition = f'extra == "{canonical}"'
                if requirement.marker is not None:
                    condition = f'({requirement.marker}) and {condition}'
                requirement.marker = Marker(condition)
                requires_dist.append(str(requirement))
    except InvalidRequirement as e:
        log.debug(
            'Building the project metadata: [project] has an invalid '
            f'requirement: {e}'
        )
        return None

    raw = {
        'name': project['name'],
        'requires_dist': requires_dist,
        'provides_extra': provides_extra,
    }
    if 'version' in project:
        raw['version'] = project['version']
    return Metadata.from_raw(raw, validate=False)


def wheel_metadata(path, name):
    """Return the Metadata in a wheel's .dist-info/METADATA, or None.

    As pip does, requires exactly one top-level .dist-info directory and that
    it belongs to the named project. Raises if Requires-Dist can't be decoded.
    """
    with ZipFile(path) as zf:
        names = zf.namelist()
        info_dirs = sorted(
            {
                n.partition('/')[0]
                for n in names
                if '/' in n and n.partition('/')[0].endswith('.dist-info')
            }
        )
        if not info_dirs:
            return None
        if len(info_dirs) > 1:
            raise ValueError(
                f'multiple .dist-info directories found: {", ".join(info_dirs)}'
            )
        info_dir = info_dirs[0]
        canonical_name = canonicalize_name(name)
        if not canonicalize_name(info_dir).startswith(canonical_name):
            raise ValueError(
                f'.dist-info directory {info_dir!r} does not start with '
                f'{canonical_name!r}'
            )
        metadata_path = f'{info_dir}/METADATA'
        if metadata_path not in names:
            return None
        data = zf.read(metadata_path)

    raw, unparsed = parse_email(data)
    if 'requires-dist' in unparsed:
        raise ValueError('Requires-Dist could not be decoded')
    return Metadata.from_raw(raw, validate=False)


def sdist_pkg_info_metadata(source_dir):
    """Return the Metadata in an unpacked sdist's PKG-INFO.

    Returns None when there's no PKG-INFO or when its Requires-Dist can't be
    trusted under PEP 643: Metadata-Version is older than 2.2, Requires-Dist
    is listed in Dynamic, or either header can't be decoded.
    """
    path = join(source_dir, 'PKG-INFO')
    if not isfile(path):
        return None
    with open(path, 'rb') as f:
        data = f.read()

    raw, unparsed = parse_email(data)
    # A header with an undecodable value is dropped from raw, so Requires-Dist
    # or Dynamic can't be trusted
    if 'requires-dist' in unparsed or 'dynamic' in unparsed:
        return None
    metadata_version = raw.get('metadata_version', '0')
    dynamic = {d.lower() for d in raw.get('dynamic', [])}
    if (
        Version(metadata_version) < _RELIABLE_PKG_INFO_VERSION
        or 'requires-dist' in dynamic
    ):
        return None

    return Metadata.from_email(data, validate=False)


def build_sdist_metadata(source_dir):
    """Ask an unpacked sdist's build backend for its metadata.

    The backend runs in an isolated build environment, as pip does. Known
    limitation (#53): that environment uses the interpreter running proviso
    rather than the target Python, so a backend that computes dependencies
    from the running interpreter reports them for this one, and the result is
    reused for every target Python.

    The index URL environment variables are withheld from the build, both the
    backend and the install of its requirements.
    """
    with _withheld_environ():
        message = project_wheel_metadata(source_dir, isolated=True)
    # The message can't be reliably serialized back to text (multi-line
    # fields fail to fold), so only carry over what proviso uses.
    raw = {'requires_dist': message.get_all('Requires-Dist') or []}
    return Metadata.from_raw(raw, validate=False)


def build_failure_reason(exception):
    """Describe a build failure, including any captured process output."""
    reason = str(exception) or repr(exception)
    # build wraps subprocess failures in BuildBackendException and
    # FailedProcessError, both of which keep the original in .exception
    cpe = getattr(exception, 'exception', exception)
    if isinstance(cpe, CalledProcessError):
        for label, output in (('stdout', cpe.output), ('stderr', cpe.stderr)):
            if not output:
                continue
            if isinstance(output, bytes):
                output = output.decode('utf-8', errors='replace')
            reason += f'''

captured {label}:
--------------------------------------------------------------------------------
{output}
--------------------------------------------------------------------------------'''
    return reason
