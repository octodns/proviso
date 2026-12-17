#
#
#

"""Probe target Pythons and build metadata in containers.

Each target Python runs in a container from an official ``python`` image,
using docker or podman. The probe reports the interpreter's marker
environment and wheel tags; a metadata build runs the build backend of the
project, or of a dependency's sdist, under that interpreter. Index access,
credentials and the HTTP cache stay on the host. Everything a container
returns is treated as untrusted input.
"""

import json
from logging import getLogger
from os.path import abspath
from shutil import which
from signal import SIGINT, SIGKILL
from subprocess import PIPE, Popen, TimeoutExpired
from threading import Lock
from time import monotonic

from packaging.markers import default_environment
from packaging.metadata import Metadata
from packaging.utils import canonicalize_name

from proviso import _container_metadata, _container_probe
from proviso.environment import TargetEnvironment
from proviso.series import PythonSeries

log = getLogger('proviso.container')

# Fully qualified, so podman doesn't apply its short-name policy
DEFAULT_IMAGE = 'docker.io/library/python:{version}-slim'
# Tried when DEFAULT_IMAGE can't be pulled for an X.Y target, for
# pre-release Pythons
DEFAULT_RC_IMAGE = 'docker.io/library/python:{version}-rc-slim'

# Tried in this order when no engine is given
ENGINES = ('docker', 'podman')
# How long to wait for an engine's pre-flight `version` and `run --help`
# answers, in seconds
PREFLIGHT_TIMEOUT = 60

# How long stop_engines waits, in seconds, in all, for the engine processes
# it interrupted to exit before it kills them. An engine client stops its
# container when it gets SIGINT, a killed one leaves the container running
INTERRUPT_GRACE = 2
# How often, in seconds, run_engine checks whether its process was stopped
# while it waits for the process's output, see run_engine
POLL_INTERVAL = 0.5

# Options shared by every run, the container gets no privileges
RUN_OPTIONS = (
    '--rm',
    '--pull=never',
    '--read-only',
    '--user',
    '65534:65534',
    '--cap-drop',
    'ALL',
    '--security-opt',
    'no-new-privileges',
)

# A metadata build's whole environment, besides what the image sets. Nothing
# comes from the host's: podman would copy the host's proxy variables, so
# they're cut with --http-proxy=false, see Engine. Docker's CLI still adds the
# proxies in its ~/.docker/config.json, which proviso can't turn off
BUILD_ENVIRONMENT = (
    'HOME=/tmp',
    'PIP_NO_CACHE_DIR=1',
    'PIP_DISABLE_PIP_VERSION_CHECK=1',
    'PIP_NO_INPUT=1',
    'PYTHONDONTWRITEBYTECODE=1',
)

# Where the project, or sdist, is mounted in the build container
SOURCE_MOUNT = '/src'
# The build's writable space. Docker's default is noexec, which stops pip's
# build environment loading a compiled build requirement, such as Cython, or
# running an installed one, such as ninja
TMPFS = '/tmp:rw,exec,nosuid,nodev'

# The in-container scripts' exit statuses, see _container_probe and
# _container_metadata. 1 is the engine's
EXIT_OK = 0
EXIT_SCRIPT_FAILED = 3
EXIT_SCRIPT_ERROR = 4
# The engine's own: it, or the image, failed before the command ran
EXIT_ENGINE = 125
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127


class ContainerError(Exception):
    """An engine, image, probe or build failure, with a message for users."""


def _module_source(module):
    with open(module.__file__) as fh:
        return fh.read()


class _Processes:
    """The engine processes running now, see run_engine and stop_engines."""

    def __init__(self):
        self.lock = Lock()
        self.live = set()
        # Set by stop_engines, for the life of the process
        self.stopping = False


_processes = _Processes()


def _start(argv):
    """Start an engine process and add it to _processes.

    Started under the lock, so stop_engines can't miss a process that's
    starting. Raises ContainerError once the engines are stopping.
    """
    with _processes.lock:
        if _processes.stopping:
            raise ContainerError('Interrupted')
        try:
            process = Popen(argv, stdout=PIPE, stderr=PIPE)
        except OSError as e:
            raise ContainerError(f'Unable to run {argv[0]}: {e}') from None
        _processes.live.add(process)
    return process


def _signal(process, signal):
    try:
        process.send_signal(signal)
    except ProcessLookupError:
        # It's already gone
        pass


def run_engine(argv, timeout=None):
    """Run an engine command, return (exit status, stdout, stderr).

    Every engine invocation goes through here, from any thread, and is
    tracked so stop_engines can stop it. The engine inherits the host
    environment, it may need DOCKER_HOST, XDG_RUNTIME_DIR and the like; only
    the containers are kept clean. Output is decoded leniently since it may
    come from a container.

    The output is read in POLL_INTERVAL chunks. Once stop_engines has stopped
    the process, its output isn't waited for: something it started, such as
    the engine client under a wrapper script, may still hold the pipes.
    """
    process = _start(argv)
    deadline = None if timeout is None else monotonic() + timeout
    try:
        while True:
            wait = POLL_INTERVAL
            if deadline is not None:
                wait = min(wait, max(deadline - monotonic(), 0))
            try:
                stdout, stderr = process.communicate(timeout=wait)
                break
            except TimeoutExpired:
                pass
            if _processes.stopping and process.poll() is not None:
                raise ContainerError('Interrupted')
            if deadline is not None and monotonic() >= deadline:
                _signal(process, SIGKILL)
                process.wait()
                raise ContainerError(
                    f'{argv[0]} {argv[1]} didn\'t finish within {timeout} '
                    'seconds'
                )
    except KeyboardInterrupt:
        stop_engines()
        raise
    except ContainerError:
        # The process has exited or been killed, see above
        raise
    except BaseException:
        _signal(process, SIGKILL)
        process.wait()
        raise
    finally:
        with _processes.lock:
            _processes.live.discard(process)
        process.stdout.close()
        process.stderr.close()
    return (
        process.returncode,
        stdout.decode('utf-8', errors='replace'),
        stderr.decode('utf-8', errors='replace'),
    )


def stop_engines():
    """Stop every running engine process and refuse to start more.

    Each gets SIGINT, which makes an engine client stop its container, then
    up to INTERRUPT_GRACE seconds, in all, to exit. Any still running after
    that, or when the wait is interrupted, is killed.
    """
    with _processes.lock:
        _processes.stopping = True
        processes = list(_processes.live)
    for process in processes:
        _signal(process, SIGINT)
    deadline = monotonic() + INTERRUPT_GRACE
    try:
        for process in processes:
            try:
                process.wait(timeout=max(deadline - monotonic(), 0))
            except TimeoutExpired:
                pass
    finally:
        for process in processes:
            if process.poll() is None:
                _signal(process, SIGKILL)


def _with_output(message, stderr):
    stderr = stderr.strip()
    if not stderr:
        return message
    return f'''{message}

captured stderr:
--------------------------------------------------------------------------------
{stderr}
--------------------------------------------------------------------------------'''


class Engine:
    """A container engine: its executable and the options every run gets."""

    def __init__(self, path, run_options=()):
        self.path = path
        self.run_options = tuple(run_options)

    def __str__(self):
        return self.path

    def __repr__(self):
        return f'Engine({self.path!r}, {self.run_options!r})'

    def run_argv(self, *args):
        """Return the argv of a run with RUN_OPTIONS, the engine's, and args."""
        return [self.path, 'run', *RUN_OPTIONS, *self.run_options, *args]


def _run_options(candidate, path):
    """Return the run options the engine at path needs, see Engine.

    podman copies the host's proxy variables into every container unless
    it's given --http-proxy=false, which docker rejects. Whether the engine
    takes it is read from its own `run --help`, since `docker` may be
    podman's shim and a --docker-command any wrapper. Raises ContainerError
    when that fails, rather than guess.
    """
    status, stdout, stderr = run_engine(
        [path, 'run', '--help'], timeout=PREFLIGHT_TIMEOUT
    )
    if status != 0:
        detail = stderr.strip() or 'no error output'
        raise ContainerError(
            f'`{candidate} run --help` exited {status}: {detail}'
        )
    if '--http-proxy' in stdout:
        return ('--http-proxy=false',)
    return ()


def find_engine(command=None):
    """Return the Engine to use.

    That's command when it's given, otherwise the first of ENGINES. Either
    way it must be on the PATH and answer `version`, docker can be installed
    with its daemon out of reach, and `run --help`, see _run_options. Raises
    ContainerError saying what was tried when none works.
    """
    candidates = (command,) if command else ENGINES
    problems = []
    for candidate in candidates:
        path = which(candidate)
        if path is None:
            problems.append(f'{candidate}: not found')
            continue
        try:
            status, _, stderr = run_engine(
                [path, 'version'], timeout=PREFLIGHT_TIMEOUT
            )
        except ContainerError as e:
            problems.append(f'{candidate}: {e}')
            continue
        if status != 0:
            detail = stderr.strip() or 'no error output'
            problems.append(
                f'{candidate}: `{candidate} version` exited {status}: {detail}'
            )
            continue
        try:
            return Engine(path, _run_options(candidate, path))
        except ContainerError as e:
            problems.append(f'{candidate}: {e}')
    tried = '\n'.join(f'  {problem}' for problem in problems)
    raise ContainerError(f'No usable container engine found:\n{tried}')


def image_name(template, version):
    """Return the image for a target, {version} in template replaced."""
    return template.replace('{version}', version)


def pull_image(engine, template, version):
    """Pull the image for a target Python and return its name.

    When the pull fails but the image is already present, a warning is
    logged and the local image is used. With DEFAULT_IMAGE and an X.Y target,
    DEFAULT_RC_IMAGE is tried next, the same way, when the final release's
    image can neither be pulled nor found locally.
    """
    templates = [template]
    if template == DEFAULT_IMAGE and len(PythonSeries(version).release) == 2:
        templates.append(DEFAULT_RC_IMAGE)
    failures = []
    for candidate in templates:
        image = image_name(candidate, version)
        log.info(f'Pulling {image}')
        status, _, stderr = run_engine([engine.path, 'pull', image])
        if status == 0:
            return image
        if image_present(engine, image):
            lines = stderr.strip().splitlines()
            detail = f': {lines[-1]}' if lines else ''
            log.warning(
                f'Unable to pull {image}, exit status {status}{detail}; '
                'using the local image'
            )
            return image
        failures.append(
            _with_output(
                f'Unable to pull {image}, exit status {status}', stderr
            )
        )
    raise ContainerError('\n'.join(failures))


def image_present(engine, image):
    """Return whether image is present locally."""
    status, _, _ = run_engine([engine.path, 'image', 'inspect', image])
    return status == 0


def _run_script(argv, what, script_failed):
    """Run a container, return its stdout or raise ContainerError.

    what names the run in messages, script_failed describes the script's
    own failure, see EXIT_SCRIPT_FAILED.
    """
    status, stdout, stderr = run_engine(argv)
    if status == EXIT_OK:
        return stdout
    if status == EXIT_SCRIPT_FAILED:
        message = script_failed
    elif status == EXIT_SCRIPT_ERROR:
        message = f'{what} failed with an internal error'
    elif status == EXIT_ENGINE:
        message = (
            f'{what} failed: the container engine or image reported an error'
        )
    elif status in (EXIT_NOT_EXECUTABLE, EXIT_NOT_FOUND):
        message = (
            f"{what} failed: the image can't run python, exit status {status}"
        )
    else:
        message = f'{what} failed: the container engine exited {status}'
    raise ContainerError(_with_output(message, stderr))


def _parse_json_object(stdout, what):
    try:
        data = json.loads(stdout)
    except ValueError:
        raise ContainerError(f'{what} printed invalid JSON') from None
    if not isinstance(data, dict):
        raise ContainerError(f'{what} printed JSON that isn\'t an object')
    return data


# The most unreadable paths a warning names
MAX_UNREADABLE_SHOWN = 10


def _is_str_list(value):
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def probe_argv(engine, image):
    """Return the probe's command line, no mounts and no network."""
    return engine.run_argv(
        '--network',
        'none',
        image,
        'python',
        '-I',
        '-c',
        _module_source(_container_probe),
    )


def probe(engine, image, version):
    """Probe a target's interpreter in image.

    Returns its (major, minor, micro) and its TargetEnvironment. The
    interpreter must belong to the target series version.
    """
    what = f'Probing {image}'
    stdout = _run_script(
        probe_argv(engine, image),
        what,
        f"{what} failed: pip's vendored packaging can't be imported",
    )
    data = _parse_json_object(stdout, what)

    python = data.get('python')
    if not (
        isinstance(python, list)
        and len(python) == 3
        and all(type(part) is int for part in python)
    ):
        raise ContainerError(f'{what} returned an invalid Python version')
    release = tuple(python)
    full_version = '.'.join(map(str, release))
    if not PythonSeries(version).contains(release):
        raise ContainerError(
            f'{image} runs Python {full_version}, which isn\'t Python '
            f'{version}'
        )

    markers = data.get('markers')
    if not isinstance(markers, dict) or not all(
        isinstance(v, str) for v in markers.values()
    ):
        raise ContainerError(f'{what} returned an invalid marker environment')
    missing = sorted(set(default_environment()) - set(markers))
    if missing:
        raise ContainerError(
            f'{what} returned a marker environment without '
            f'{", ".join(missing)}'
        )

    tags = data.get('tags')
    if not _is_str_list(tags) or not tags:
        raise ContainerError(f'{what} returned invalid wheel tags')
    try:
        environment = TargetEnvironment(markers, tags)
    except ValueError:
        raise ContainerError(f'{what} returned invalid wheel tags') from None

    return release, environment


def metadata_argv(engine, image, directory):
    """Return a metadata build's command line.

    The project, or unpacked sdist, directory is mounted read-only. The
    container gets the default network, pip fetches the build requirements,
    but nothing from the host's environment: no index URLs, credentials or
    proxy variables, see BUILD_ENVIRONMENT. So a build that needs a proxy
    can't fetch its build requirements, except through the proxies in
    Docker's ~/.docker/config.json, which its CLI adds. :Z or :z would
    relabel the user's directory, so SELinux separation is disabled for this
    container instead. The tmpfs allows exec, see TMPFS.
    """
    directory = abspath(directory)
    if ':' in directory or ',' in directory:
        raise ContainerError(
            f"The directory {directory} can't be mounted into a container, "
            'its path contains a : or ,'
        )
    environment = []
    for value in BUILD_ENVIRONMENT:
        environment.extend(('-e', value))
    return engine.run_argv(
        '--tmpfs',
        TMPFS,
        '--security-opt',
        'label=disable',
        *environment,
        '-v',
        f'{directory}:{SOURCE_MOUNT}:ro',
        image,
        'python',
        '-I',
        '-c',
        _module_source(_container_metadata),
        SOURCE_MOUNT,
    )


def _build_metadata(engine, image, directory, what, failed, strings, lists):
    """Build directory's metadata in image, return a Metadata.

    Only the fields named in strings, which must be non-empty, and lists are
    carried over, parsed leniently. what names the build in messages, failed
    describes the build's own failure.
    """
    stdout = _run_script(metadata_argv(engine, image, directory), what, failed)
    data = _parse_json_object(stdout, what)

    raw = {}
    for key in strings:
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise ContainerError(f'{what} returned an invalid {key}')
        raw[key] = value
    for key in lists:
        value = data.get(key, [])
        if not _is_str_list(value):
            raise ContainerError(f'{what} returned an invalid {key}')
        raw[key] = value

    unreadable = data.get('unreadable', [])
    if not _is_str_list(unreadable):
        raise ContainerError(f'{what} returned an invalid unreadable')
    if unreadable:
        # repr, so a name can't put a line break or escape code in the log
        shown = ', '.join(repr(p) for p in unreadable[:MAX_UNREADABLE_SHOWN])
        more = len(unreadable) - MAX_UNREADABLE_SHOWN
        if more > 0:
            shown = f'{shown}, and {more} more'
        log.warning(
            f'{len(unreadable)} path(s) in the project were left out of the '
            f'build in {image} because its user can\'t read them: {shown}. '
            "The build may fail or differ if it needs them, so make them "
            'readable by others if it does.'
        )

    metadata = Metadata.from_raw(raw, validate=False)
    try:
        # Parsed on first access, so do it here where errors are reported
        for key in (*strings, *lists):
            getattr(metadata, key)
    except ValueError as e:
        raise ContainerError(f'{what} returned invalid metadata: {e}') from None
    return metadata


def project_metadata(engine, image, directory):
    """Build the project's metadata in image, return a Metadata.

    Only what proviso uses is carried over: name, version, Requires-Dist and
    Provides-Extra, parsed leniently.
    """
    return _build_metadata(
        engine,
        image,
        directory,
        f'Building the project metadata in {image}',
        f'Failed to build project in {image}.',
        ('name', 'version'),
        ('requires_dist', 'provides_extra'),
    )


def sdist_metadata(engine, image, directory):
    """Build an unpacked sdist's metadata in image, return a Metadata.

    Only Requires-Dist is carried over, parsed leniently. directory must be
    readable by the container's user, see RUN_OPTIONS.
    """
    log.info(f'Building the sdist in {image}')
    return _build_metadata(
        engine,
        image,
        directory,
        f'Building the sdist metadata in {image}',
        f'Failed to build the sdist in {image}.',
        (),
        ('requires_dist',),
    )


class SdistBuilder:
    """Builds unpacked sdists in one target's image, see sdist_metadata.

    Called with an sdist's directory, for Resolver.resolve's sdist_builder.
    """

    def __init__(self, engine, image):
        self.engine = engine
        self.image = image

    def __call__(self, directory):
        return sdist_metadata(self.engine, self.image, directory)


class ContainerTarget:
    """What a target Python's container reported."""

    def __init__(
        self, version, image, release, environment, metadata, sdist_builder=None
    ):
        self.version = version
        self.image = image
        self.release = release
        self.environment = environment
        self.metadata = metadata
        # Builds sdists in this target's image, see SdistBuilder
        self.sdist_builder = sdist_builder

    @property
    def full_version(self):
        return '.'.join(map(str, self.release))

    @property
    def name(self):
        return canonicalize_name(self.metadata.name)


def prepare_target(engine, template, version, directory, metadata=None):
    """Pull, probe and build the project metadata for one target Python.

    Given the project's metadata, e.g. read statically from pyproject.toml,
    the target uses it and the project isn't built.
    """
    image = pull_image(engine, template, version)
    log.info(f'Python {version}: using {engine} with {image}')
    release, environment = probe(engine, image, version)
    full_version = '.'.join(map(str, release))
    log.info(f'Python {version}: {image} runs Python {full_version}')
    if metadata is None:
        log.info(f'Python {version}: building the project metadata in {image}')
        metadata = project_metadata(engine, image, directory)
    return ContainerTarget(
        version,
        image,
        release,
        environment,
        metadata,
        sdist_builder=SdistBuilder(engine, image),
    )
