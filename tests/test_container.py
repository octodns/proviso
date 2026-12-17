import json
import sys
from os import kill
from os.path import exists, join
from signal import SIGINT, SIGKILL
from subprocess import PIPE, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import MagicMock, call, patch

from packaging.markers import default_environment
from packaging.metadata import Metadata
from packaging.requirements import Requirement
from packaging.tags import Tag

from proviso import _container_metadata, _container_probe
from proviso.container import (
    DEFAULT_IMAGE,
    RUN_OPTIONS,
    ContainerError,
    ContainerTarget,
    Engine,
    SdistBuilder,
    _Processes,
    find_engine,
    image_name,
    metadata_argv,
    prepare_target,
    probe,
    probe_argv,
    project_metadata,
    pull_image,
    run_engine,
    sdist_metadata,
    stop_engines,
)

PODMAN = '/usr/bin/podman'
ENGINE = Engine(PODMAN, ('--http-proxy=false',))
IMAGE = 'docker.io/library/python:3.12-slim'
MARKERS = dict(
    default_environment(),
    python_version='3.12',
    python_full_version='3.12.4',
    implementation_version='3.12.4',
)
TAGS = ['cp312-cp312-manylinux_2_36_x86_64', 'py3-none-any']


def source(module):
    with open(module.__file__) as fh:
        return fh.read()


def probe_output(**overrides):
    data = {'python': [3, 12, 4], 'markers': MARKERS, 'tags': TAGS}
    data.update(overrides)
    return json.dumps(data)


def metadata_output(**overrides):
    data = {
        'name': 'Proj-B',
        'version': '0.1',
        'requires_dist': ['six', 'importlib-metadata (<5)'],
        'provides_extra': ['fast'],
        'summary': 'ignored',
    }
    data.update(overrides)
    return json.dumps(data)


class FakeProcess:
    """A Popen stand-in for run_engine and stop_engines."""

    def __init__(
        self,
        communicate=(b'', b''),
        returncode=0,
        exits_on=(SIGINT,),
        lookup_error=False,
        wait_error=None,
    ):
        self._communicate = communicate
        self.returncode = returncode
        self.running = True
        self.exits_on = exits_on
        self.lookup_error = lookup_error
        self.wait_error = wait_error
        self.signals = []
        self.waits = []
        self.stdout = MagicMock()
        self.stderr = MagicMock()

    def communicate(self, timeout=None):
        if callable(self._communicate):
            return self._communicate(timeout)
        if isinstance(self._communicate, BaseException):
            raise self._communicate
        self.running = False
        return self._communicate

    def send_signal(self, signal):
        self.signals.append(signal)
        if self.lookup_error:
            raise ProcessLookupError()
        if signal in self.exits_on or signal == SIGKILL:
            self.running = False

    def poll(self):
        return None if self.running else self.returncode

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_error is not None:
            raise self.wait_error
        if self.running:
            raise TimeoutExpired('podman', timeout)
        return self.returncode


class EngineTestCase(TestCase):
    """Gives each test its own registry of engine processes."""

    def setUp(self):
        self.processes = _Processes()
        patcher = patch('proviso.container._processes', self.processes)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestRunEngine(EngineTestCase):
    def run_engine(self, process, argv=('podman', 'version'), timeout=None):
        with patch('proviso.container.Popen', return_value=process) as popen:
            try:
                return run_engine(list(argv), timeout=timeout)
            finally:
                popen.assert_called_once_with(
                    list(argv), stdout=PIPE, stderr=PIPE
                )
                # Never left registered
                self.assertEqual(set(), self.processes.live)
                process.stdout.close.assert_called_once_with()
                process.stderr.close.assert_called_once_with()

    def test_runs_argv_and_decodes(self):
        process = FakeProcess((b'out \xff', b'err'), returncode=3)
        self.assertEqual((3, 'out \ufffd', 'err'), self.run_engine(process))
        self.assertEqual([], process.signals)

    def test_registered_while_running(self):
        seen = []
        process = FakeProcess()

        def communicate(timeout=None):
            seen.append(set(self.processes.live))
            return (b'', b'')

        process.communicate = communicate
        self.run_engine(process)
        self.assertEqual([{process}], seen)

    def test_timeout(self):
        """Read in POLL_INTERVAL chunks until the overall timeout passes."""
        clock = [100.0]
        waits = []

        def communicate(timeout):
            waits.append(timeout)
            clock[0] += timeout
            raise TimeoutExpired(['podman', 'version'], timeout)

        process = FakeProcess(communicate)
        with (
            patch('proviso.container.monotonic', lambda: clock[0]),
            patch('proviso.container.POLL_INTERVAL', 0.5),
            self.assertRaises(ContainerError) as ctx,
        ):
            self.run_engine(process, timeout=60.25)
        self.assertEqual(
            "podman version didn't finish within 60.25 seconds",
            str(ctx.exception),
        )
        self.assertIsNone(ctx.exception.__context__)
        # The last chunk is cut short at the deadline
        self.assertEqual([0.5] * 120 + [0.25], waits)
        self.assertEqual([SIGKILL], process.signals)
        self.assertEqual([None], process.waits)

    def test_finishes_within_timeout(self):
        calls = []

        def communicate(timeout):
            calls.append(timeout)
            if len(calls) < 3:
                raise TimeoutExpired(['podman', 'version'], timeout)
            process.running = False
            return (b'out', b'')

        process = FakeProcess(communicate)
        with patch('proviso.container.POLL_INTERVAL', 0.01):
            self.assertEqual(
                (0, 'out', ''), self.run_engine(process, timeout=60)
            )
        self.assertEqual([0.01] * 3, calls)
        self.assertEqual([], process.signals)

    def test_stopped_while_reading(self):
        """Once stopped and exited, its pipes aren't waited for."""
        calls = []

        def communicate(timeout):
            calls.append(timeout)
            if len(calls) == 1:
                # Stopping, but it hasn't exited yet
                self.processes.stopping = True
            elif len(calls) == 2:
                # It's exited, something it started holds the pipes
                process.running = False
            raise TimeoutExpired(['podman', 'run'], timeout)

        process = FakeProcess(communicate, returncode=-9)
        with (
            patch('proviso.container.POLL_INTERVAL', 0.01),
            self.assertRaises(ContainerError) as ctx,
        ):
            self.run_engine(process, argv=('podman', 'run'))
        self.assertEqual('Interrupted', str(ctx.exception))
        # No timeout, so it'd have waited in POLL_INTERVAL chunks forever
        self.assertEqual([0.01, 0.01], calls)

    def test_real_stopped_with_pipes_held(self):
        """A wrapper's child holds the pipes after the wrapper is killed."""
        with TemporaryDirectory() as tmpdir:
            pid_file = join(tmpdir, 'pid')
            # Ignores SIGINT, so stop_engines kills it, leaving the sleep
            script = (
                'trap "" INT; sleep 30 & echo $! > "$1.tmp"; '
                'mv "$1.tmp" "$1"; wait'
            )
            errors = []

            def run():
                try:
                    run_engine(['sh', '-c', script, 'sh', pid_file])
                except ContainerError as e:
                    errors.append(str(e))

            thread = Thread(target=run)
            with (
                patch('proviso.container.POLL_INTERVAL', 0.05),
                patch('proviso.container.INTERRUPT_GRACE', 0.1),
            ):
                thread.start()
                deadline = monotonic() + 10
                while not exists(pid_file) and monotonic() < deadline:
                    sleep(0.01)
                with open(pid_file) as fh:
                    child = int(fh.read())
                try:
                    start = monotonic()
                    stop_engines()
                    thread.join(timeout=10)
                    elapsed = monotonic() - start
                finally:
                    kill(child, SIGKILL)
                    thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(['Interrupted'], errors)
        self.assertLess(elapsed, 5)
        self.assertEqual(set(), self.processes.live)

    def test_os_error(self):
        with patch(
            'proviso.container.Popen', side_effect=PermissionError('denied')
        ):
            with self.assertRaises(ContainerError) as ctx:
                run_engine(['/x/podman', 'version'])
        self.assertEqual('Unable to run /x/podman: denied', str(ctx.exception))
        self.assertEqual(set(), self.processes.live)

    def test_refused_once_stopping(self):
        self.processes.stopping = True
        with patch('proviso.container.Popen') as popen:
            with self.assertRaises(ContainerError) as ctx:
                run_engine(['podman', 'version'])
        self.assertEqual('Interrupted', str(ctx.exception))
        popen.assert_not_called()

    def test_keyboard_interrupt_stops_engines(self):
        process = FakeProcess(KeyboardInterrupt())
        with patch('proviso.container.stop_engines') as mock_stop:
            with self.assertRaises(KeyboardInterrupt):
                self.run_engine(process)
        mock_stop.assert_called_once_with()

    def test_keyboard_interrupt_really_stops(self):
        """Without mocking stop_engines: it's interrupted, then refused."""
        process = FakeProcess(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.run_engine(process)
        self.assertEqual([SIGINT], process.signals)
        self.assertTrue(self.processes.stopping)

    def test_other_exception_kills(self):
        process = FakeProcess(SystemExit(2))
        with self.assertRaises(SystemExit):
            self.run_engine(process)
        self.assertEqual([SIGKILL], process.signals)
        self.assertEqual([None], process.waits)

    def test_real_process(self):
        self.assertEqual(
            (3, 'out', 'err'),
            run_engine(
                [
                    sys.executable,
                    '-c',
                    'import sys; print("out", end=""); '
                    'print("err", end="", file=sys.stderr); sys.exit(3)',
                ]
            ),
        )
        self.assertEqual(set(), self.processes.live)

    def test_real_timeout(self):
        start = monotonic()
        with self.assertRaises(ContainerError):
            run_engine(
                [sys.executable, '-c', 'import time; time.sleep(30)'],
                timeout=0.2,
            )
        self.assertLess(monotonic() - start, 10)
        self.assertEqual(set(), self.processes.live)


class TestStopEngines(EngineTestCase):
    def stop(self, *processes, grace=0.05):
        self.processes.live.update(processes)
        with patch('proviso.container.INTERRUPT_GRACE', grace):
            stop_engines()
        self.assertTrue(self.processes.stopping)

    def test_nothing_running(self):
        self.stop()

    def test_interrupted_processes_exit(self):
        a = FakeProcess()
        b = FakeProcess()
        self.stop(a, b)
        # SIGINT only, no SIGKILL, they exited within the grace period
        self.assertEqual([SIGINT], a.signals)
        self.assertEqual([SIGINT], b.signals)
        self.assertEqual(1, len(a.waits))
        self.assertEqual(1, len(b.waits))

    def test_stragglers_killed(self):
        exits = FakeProcess()
        straggler = FakeProcess(exits_on=())
        self.stop(exits, straggler)
        self.assertEqual([SIGINT], exits.signals)
        self.assertEqual([SIGINT, SIGKILL], straggler.signals)

    def test_grace_shared(self):
        """The grace period is for all of them, not each."""
        a = FakeProcess(exits_on=())
        b = FakeProcess(exits_on=())
        times = iter((100.0, 100.0, 102.5))
        with patch('proviso.container.monotonic', side_effect=times):
            self.stop(a, b, grace=2)
        # The first waits it all, the second is already past the deadline
        self.assertEqual([0, 2.0], sorted(a.waits + b.waits))
        self.assertEqual([SIGINT, SIGKILL], a.signals)
        self.assertEqual([SIGINT, SIGKILL], b.signals)

    def test_process_lookup_error_ignored(self):
        gone = FakeProcess(lookup_error=True, returncode=-2)
        gone.running = False
        straggler = FakeProcess(exits_on=(), lookup_error=True)
        self.stop(gone, straggler)
        self.assertEqual([SIGINT], gone.signals)
        self.assertEqual([SIGINT, SIGKILL], straggler.signals)

    def test_killed_when_wait_interrupted(self):
        straggler = FakeProcess(exits_on=(), wait_error=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.stop(straggler)
        self.assertEqual([SIGINT, SIGKILL], straggler.signals)

    def test_refuses_new_processes(self):
        self.stop()
        with self.assertRaises(ContainerError):
            run_engine(['podman', 'version'])

    def test_real_processes(self):
        # Exits on SIGINT, the default handler raises KeyboardInterrupt
        exits = Popen(
            [
                sys.executable,
                '-c',
                'import sys, time\n'
                'try:\n'
                '    print("ready", flush=True)\n'
                '    time.sleep(30)\n'
                'except KeyboardInterrupt:\n'
                '    sys.exit(7)\n',
            ],
            stdout=PIPE,
        )
        # Ignores SIGINT, so it's killed
        straggler = Popen(
            [
                sys.executable,
                '-c',
                'import signal, time\n'
                'signal.signal(signal.SIGINT, signal.SIG_IGN)\n'
                'print("ready", flush=True)\n'
                'time.sleep(30)\n',
            ],
            stdout=PIPE,
        )
        try:
            # Wait for both to be ready for the signal
            exits.stdout.readline()
            straggler.stdout.readline()
            start = monotonic()
            self.stop(exits, straggler, grace=0.5)
            self.assertLess(monotonic() - start, 5)
            self.assertEqual(7, exits.wait(timeout=5))
            self.assertEqual(-SIGKILL, straggler.wait(timeout=5))
        finally:
            for process in (exits, straggler):
                process.kill()
                process.wait()
                process.stdout.close()


PODMAN_HELP = """Usage:
  podman run [options] IMAGE [COMMAND [ARG...]]

Options:
      --http-proxy        Set proxy environment variables in the container based on the host proxy vars (default true)
"""
DOCKER_HELP = """Usage:  docker run [OPTIONS] IMAGE [COMMAND] [ARG...]

Options:
      --pull string     Pull image before running ("always", "missing", "never") (default "missing")
"""


class TestEngine(TestCase):
    def test_engine(self):
        engine = Engine('/usr/bin/podman', ['--http-proxy=false'])
        self.assertEqual('/usr/bin/podman', str(engine))
        self.assertEqual(
            "Engine('/usr/bin/podman', ('--http-proxy=false',))", repr(engine)
        )
        self.assertEqual(
            [
                '/usr/bin/podman',
                'run',
                *RUN_OPTIONS,
                '--http-proxy=false',
                'IMAGE',
                'true',
            ],
            engine.run_argv('IMAGE', 'true'),
        )
        self.assertEqual((), Engine('/usr/bin/docker').run_options)


class TestFindEngine(TestCase):
    def find(self, which, results, command=None):
        with patch(
            'proviso.container.which', side_effect=lambda c: which.get(c)
        ):
            with patch(
                'proviso.container.run_engine', side_effect=results
            ) as mock_run:
                try:
                    return find_engine(command), mock_run
                except ContainerError as e:
                    return e, mock_run

    def test_docker(self):
        engine, mock_run = self.find(
            {'docker': '/usr/bin/docker', 'podman': '/usr/bin/podman'},
            [(0, 'ok', ''), (0, DOCKER_HELP, '')],
        )
        self.assertEqual('/usr/bin/docker', engine.path)
        # docker rejects --http-proxy
        self.assertEqual((), engine.run_options)
        self.assertEqual(
            [
                call(['/usr/bin/docker', 'version'], timeout=60),
                call(['/usr/bin/docker', 'run', '--help'], timeout=60),
            ],
            mock_run.call_args_list,
        )

    def test_podman_cuts_host_proxies(self):
        engine, _ = self.find(
            {'podman': '/usr/bin/podman'}, [(0, '', ''), (0, PODMAN_HELP, '')]
        )
        self.assertEqual('/usr/bin/podman', engine.path)
        self.assertEqual(('--http-proxy=false',), engine.run_options)

    def test_podman_docker_shim(self):
        """The option comes from the engine's help, not its name."""
        engine, _ = self.find(
            {'docker': '/usr/bin/docker'}, [(0, '', ''), (0, PODMAN_HELP, '')]
        )
        self.assertEqual('/usr/bin/docker', engine.path)
        self.assertEqual(('--http-proxy=false',), engine.run_options)

    def test_docker_daemon_unreachable_falls_back_to_podman(self):
        engine, mock_run = self.find(
            {'docker': '/usr/bin/docker', 'podman': '/usr/bin/podman'},
            [
                (1, '', 'Cannot connect to the Docker daemon\n'),
                (0, 'ok', ''),
                (0, PODMAN_HELP, ''),
            ],
        )
        self.assertEqual('/usr/bin/podman', engine.path)
        self.assertEqual(
            [
                call(['/usr/bin/docker', 'version'], timeout=60),
                call(['/usr/bin/podman', 'version'], timeout=60),
                call(['/usr/bin/podman', 'run', '--help'], timeout=60),
            ],
            mock_run.call_args_list,
        )

    def test_run_help_fails(self):
        engine, _ = self.find(
            {'docker': '/usr/bin/docker', 'podman': '/usr/bin/podman'},
            [(0, '', ''), (2, '', 'bad'), (0, '', ''), (0, PODMAN_HELP, '')],
        )
        self.assertEqual('/usr/bin/podman', engine.path)
        error, _ = self.find(
            {'docker': '/usr/bin/docker'}, [(0, '', ''), (2, '', '')]
        )
        self.assertEqual(
            'No usable container engine found:\n'
            '  docker: `docker run --help` exited 2: no error output\n'
            '  podman: not found',
            str(error),
        )

    def test_docker_missing(self):
        engine, _ = self.find(
            {'podman': '/usr/bin/podman'}, [(0, '', ''), (0, PODMAN_HELP, '')]
        )
        self.assertEqual('/usr/bin/podman', engine.path)

    def test_none_usable(self):
        error, _ = self.find(
            {'docker': '/usr/bin/docker'},
            [(1, '', 'Cannot connect to the Docker daemon')],
        )
        self.assertIsInstance(error, ContainerError)
        self.assertEqual(
            'No usable container engine found:\n'
            '  docker: `docker version` exited 1: Cannot connect to the '
            'Docker daemon\n'
            '  podman: not found',
            str(error),
        )

    def test_preflight_without_output_or_run_error(self):
        error, _ = self.find(
            {'docker': '/usr/bin/docker', 'podman': '/usr/bin/podman'},
            [(2, '', ''), ContainerError('Unable to run /usr/bin/podman: x')],
        )
        self.assertEqual(
            'No usable container engine found:\n'
            '  docker: `docker version` exited 2: no error output\n'
            '  podman: Unable to run /usr/bin/podman: x',
            str(error),
        )

    def test_explicit_command(self):
        engine, mock_run = self.find(
            {'/opt/sudo-docker': '/opt/sudo-docker', 'docker': '/x'},
            [(0, '', ''), (0, DOCKER_HELP, '')],
            command='/opt/sudo-docker',
        )
        self.assertEqual('/opt/sudo-docker', engine.path)
        self.assertEqual(
            [
                call(['/opt/sudo-docker', 'version'], timeout=60),
                call(['/opt/sudo-docker', 'run', '--help'], timeout=60),
            ],
            mock_run.call_args_list,
        )

    def test_explicit_command_missing(self):
        error, mock_run = self.find(
            {'docker': '/usr/bin/docker'}, [], command='nerdctl'
        )
        self.assertEqual(
            'No usable container engine found:\n  nerdctl: not found',
            str(error),
        )
        mock_run.assert_not_called()


def pull(name):
    return call([PODMAN, 'pull', name])


def inspect(name):
    return call([PODMAN, 'image', 'inspect', name])


class TestPullImage(TestCase):
    def pull(self, results, template=DEFAULT_IMAGE, version='3.12'):
        with (
            patch(
                'proviso.container.run_engine', side_effect=results
            ) as mock_run,
            patch('proviso.container.log') as mock_log,
        ):
            try:
                result = pull_image(ENGINE, template, version)
            except ContainerError as e:
                result = e
        return result, mock_run, mock_log

    def test_image_name(self):
        self.assertEqual(
            'docker.io/library/python:3.12.4-slim',
            image_name(DEFAULT_IMAGE, '3.12.4'),
        )
        # Only {version} is replaced, other braces are left alone
        self.assertEqual('r/{x}:3.12', image_name('r/{x}:{version}', '3.12'))

    def test_default(self):
        image, mock_run, mock_log = self.pull([(0, '', '')])
        self.assertEqual(IMAGE, image)
        self.assertEqual([pull(IMAGE)], mock_run.call_args_list)
        mock_log.warning.assert_not_called()

    def test_pull_fails_local_image(self):
        image, mock_run, mock_log = self.pull(
            [(125, '', 'Trying...\nError: dial tcp: no route\n'), (0, '[]', '')]
        )
        self.assertEqual(IMAGE, image)
        self.assertEqual([pull(IMAGE), inspect(IMAGE)], mock_run.call_args_list)
        mock_log.warning.assert_called_once_with(
            f'Unable to pull {IMAGE}, exit status 125: Error: dial tcp: no '
            'route; using the local image'
        )

    def test_pull_fails_local_image_without_stderr(self):
        _, _, mock_log = self.pull([(1, '', ''), (0, '', '')])
        mock_log.warning.assert_called_once_with(
            f'Unable to pull {IMAGE}, exit status 1; using the local image'
        )

    def test_falls_back_to_rc(self):
        image, mock_run, _ = self.pull(
            [(125, '', 'manifest unknown'), (125, '', ''), (0, '', '')],
            version='3.16',
        )
        self.assertEqual('docker.io/library/python:3.16-rc-slim', image)
        # Pull, then local, for the final release's image, then the rc's
        self.assertEqual(
            [
                pull('docker.io/library/python:3.16-slim'),
                inspect('docker.io/library/python:3.16-slim'),
                pull('docker.io/library/python:3.16-rc-slim'),
            ],
            mock_run.call_args_list,
        )

    def test_falls_back_to_local_rc(self):
        image, mock_run, mock_log = self.pull(
            [(125, '', ''), (125, '', ''), (125, '', ''), (0, '', '')],
            version='3.16',
        )
        self.assertEqual('docker.io/library/python:3.16-rc-slim', image)
        self.assertEqual(
            [
                pull('docker.io/library/python:3.16-slim'),
                inspect('docker.io/library/python:3.16-slim'),
                pull('docker.io/library/python:3.16-rc-slim'),
                inspect('docker.io/library/python:3.16-rc-slim'),
            ],
            mock_run.call_args_list,
        )
        mock_log.warning.assert_called_once()

    def test_both_fail(self):
        error, _, _ = self.pull(
            [
                (125, '', 'manifest unknown'),
                (125, '', ''),
                (125, '', 'not found'),
                (125, '', ''),
            ],
            version='3.99',
        )
        message = str(error)
        self.assertIn(
            'Unable to pull docker.io/library/python:3.99-slim, exit status '
            '125',
            message,
        )
        self.assertIn('manifest unknown', message)
        self.assertIn(
            'Unable to pull docker.io/library/python:3.99-rc-slim, exit '
            'status 125',
            message,
        )
        self.assertIn('not found', message)

    def test_custom_template_no_fallback(self):
        error, mock_run, _ = self.pull(
            [(125, '', ''), (125, '', '')], template='example.com/py:{version}'
        )
        self.assertEqual(
            'Unable to pull example.com/py:3.12, exit status 125', str(error)
        )
        self.assertEqual(
            [pull('example.com/py:3.12'), inspect('example.com/py:3.12')],
            mock_run.call_args_list,
        )

    def test_patch_version_no_fallback(self):
        error, mock_run, _ = self.pull(
            [(125, '', 'nope'), (1, '', '')], version='3.12.99'
        )
        self.assertIn('python:3.12.99-slim', str(error))
        self.assertEqual(2, mock_run.call_count)


class TestProbe(TestCase):
    def probe(self, result, version='3.12'):
        with patch(
            'proviso.container.run_engine', return_value=result
        ) as mock_run:
            try:
                return probe(ENGINE, IMAGE, version), mock_run
            except ContainerError as e:
                return e, mock_run

    def test_argv(self):
        self.assertEqual(
            [
                PODMAN,
                'run',
                '--rm',
                '--pull=never',
                '--read-only',
                '--user',
                '65534:65534',
                '--cap-drop',
                'ALL',
                '--security-opt',
                'no-new-privileges',
                '--http-proxy=false',
                '--network',
                'none',
                IMAGE,
                'python',
                '-I',
                '-c',
                source(_container_probe),
            ],
            probe_argv(ENGINE, IMAGE),
        )

    def test_success(self):
        (release, environment), mock_run = self.probe((0, probe_output(), ''))
        mock_run.assert_called_once_with(probe_argv(ENGINE, IMAGE))
        self.assertEqual((3, 12, 4), release)
        self.assertEqual(MARKERS, environment.markers)
        self.assertEqual(
            (
                Tag('cp312', 'cp312', 'manylinux_2_36_x86_64'),
                Tag('py3', 'none', 'any'),
            ),
            environment.tags,
        )

    def test_exact_version(self):
        (release, _), _ = self.probe((0, probe_output(), ''), version='3.12.4')
        self.assertEqual((3, 12, 4), release)

    def test_series_mismatch(self):
        error, _ = self.probe((0, probe_output(), ''), version='3.11')
        self.assertEqual(
            f"{IMAGE} runs Python 3.12.4, which isn't Python 3.11", str(error)
        )
        error, _ = self.probe((0, probe_output(), ''), version='3.12.5')
        self.assertIsInstance(error, ContainerError)

    def test_exit_statuses(self):
        for status, expected in (
            (3, "pip's vendored packaging can't be imported"),
            (4, 'failed with an internal error'),
            (125, 'the container engine or image reported an error'),
            (126, "the image can't run python, exit status 126"),
            (127, "the image can't run python, exit status 127"),
            (1, 'the container engine exited 1'),
            (2, 'the container engine exited 2'),
            (137, 'the container engine exited 137'),
        ):
            with self.subTest(status=status):
                error, _ = self.probe((status, '', 'some stderr'))
                self.assertIsInstance(error, ContainerError)
                message = str(error)
                self.assertTrue(message.startswith(f'Probing {IMAGE}'))
                self.assertIn(expected, message)
                self.assertIn('captured stderr:', message)
                self.assertIn('some stderr', message)

    def test_exit_status_without_stderr(self):
        error, _ = self.probe((125, '', '  \n'))
        self.assertNotIn('captured stderr', str(error))

    def test_invalid_output(self):
        bad_tags = 'Probing {} returned invalid wheel tags'.format(IMAGE)
        bad_python = 'Probing {} returned an invalid Python version'.format(
            IMAGE
        )
        bad_markers = (
            'Probing {} returned an invalid marker environment'.format(IMAGE)
        )
        for stdout, expected in (
            ('', 'printed invalid JSON'),
            ('{"python": ', 'printed invalid JSON'),
            ('[1, 2]', "printed JSON that isn't an object"),
            (probe_output(python=None), bad_python),
            (probe_output(python=[3, 12]), bad_python),
            (probe_output(python=[3, 12, '4']), bad_python),
            (probe_output(python=[3, 12, True]), bad_python),
            (probe_output(python='3.12.4'), bad_python),
            (probe_output(markers=None), bad_markers),
            (probe_output(markers=['a']), bad_markers),
            (probe_output(markers=dict(MARKERS, os_name=1)), bad_markers),
            (probe_output(tags=None), bad_tags),
            (probe_output(tags=[]), bad_tags),
            (probe_output(tags='py3-none-any'), bad_tags),
            (probe_output(tags=['py3-none-any', 3]), bad_tags),
            (probe_output(tags=['not a tag']), bad_tags),
            # Compressed tags stand for several, a probe never prints them
            (probe_output(tags=['py2.py3-none-any']), bad_tags),
        ):
            with self.subTest(stdout=stdout):
                error, _ = self.probe((0, stdout, ''))
                self.assertIsInstance(error, ContainerError)
                self.assertIn(expected, str(error))

    def test_incomplete_markers(self):
        markers = dict(MARKERS)
        del markers['sys_platform']
        del markers['os_name']
        error, _ = self.probe((0, probe_output(markers=markers), ''))
        self.assertEqual(
            f'Probing {IMAGE} returned a marker environment without '
            'os_name, sys_platform',
            str(error),
        )

    def test_extra_markers_kept(self):
        markers = dict(MARKERS, future_key='x')
        (_, environment), _ = self.probe((0, probe_output(markers=markers), ''))
        self.assertEqual('x', environment.markers['future_key'])


class TestProjectMetadata(TestCase):
    def build(self, result, directory='/home/me/proj'):
        with patch(
            'proviso.container.run_engine', return_value=result
        ) as mock_run:
            try:
                return project_metadata(ENGINE, IMAGE, directory), mock_run
            except ContainerError as e:
                return e, mock_run

    def test_argv(self):
        argv = metadata_argv(ENGINE, IMAGE, '/home/me/proj')
        self.assertEqual(
            [
                PODMAN,
                'run',
                '--rm',
                '--pull=never',
                '--read-only',
                '--user',
                '65534:65534',
                '--cap-drop',
                'ALL',
                '--security-opt',
                'no-new-privileges',
                '--http-proxy=false',
                '--tmpfs',
                # Docker's default is noexec
                '/tmp:rw,exec,nosuid,nodev',
                '--security-opt',
                'label=disable',
                '-e',
                'HOME=/tmp',
                '-e',
                'PIP_NO_CACHE_DIR=1',
                '-e',
                'PIP_DISABLE_PIP_VERSION_CHECK=1',
                '-e',
                'PIP_NO_INPUT=1',
                '-e',
                'PYTHONDONTWRITEBYTECODE=1',
                '-v',
                '/home/me/proj:/src:ro',
                IMAGE,
                'python',
                '-I',
                '-c',
                source(_container_metadata),
                '/src',
            ],
            argv,
        )
        # Default networking, pip fetches the build requirements
        self.assertNotIn('--network', argv)

    def test_argv_docker_engine(self):
        """An engine without --http-proxy gets no such option."""
        docker = Engine('/usr/bin/docker')
        for argv in (
            metadata_argv(docker, IMAGE, '/home/me/proj'),
            probe_argv(docker, IMAGE),
        ):
            self.assertEqual(['/usr/bin/docker', 'run'], argv[:2])
            self.assertFalse(any('proxy' in arg for arg in argv[:-3]))

    def test_argv_environment_is_fixed(self):
        """No -e carries a host value, whatever the host environment."""
        environ = {
            'PROVISO_INDEX_URL': 'https://user:secret@example.com/simple/',
            'PIP_INDEX_URL': 'https://user:secret@example.com/simple/',
            'HOME': '/home/me',
        }
        with patch.dict('os.environ', environ):
            argv = metadata_argv(ENGINE, IMAGE, '/home/me/proj')
        values = [argv[i + 1] for i, arg in enumerate(argv) if arg == '-e']
        # Every -e is NAME=value, never a bare NAME that copies the host's
        self.assertTrue(all('=' in value for value in values))
        self.assertFalse(any('secret' in arg for arg in argv))
        self.assertFalse(any(arg.startswith('--env') for arg in argv))
        self.assertIn('HOME=/tmp', values)

    def test_argv_relative_directory_made_absolute(self):
        with patch('proviso.container.abspath', return_value='/cwd/proj'):
            argv = metadata_argv(ENGINE, IMAGE, 'proj')
        self.assertIn('/cwd/proj:/src:ro', argv)
        argv = metadata_argv(ENGINE, IMAGE, 'proj')
        mount = argv[argv.index('-v') + 1]
        self.assertTrue(mount.startswith('/'))
        self.assertTrue(mount.endswith(':/src:ro'))
        self.assertFalse(any(arg.endswith((':Z', ':z')) for arg in argv))

    def test_argv_unmountable_directory(self):
        for directory in ('/home/me/a:b', '/home/me/a,b'):
            with self.subTest(directory=directory):
                with self.assertRaises(ContainerError) as ctx:
                    metadata_argv(ENGINE, IMAGE, directory)
                self.assertIn("can't be mounted", str(ctx.exception))

    def test_success(self):
        metadata, mock_run = self.build((0, metadata_output(), 'pip says'))
        mock_run.assert_called_once_with(
            metadata_argv(ENGINE, IMAGE, '/home/me/proj')
        )
        self.assertEqual('Proj-B', metadata.name)
        self.assertEqual('0.1', str(metadata.version))
        # Old setuptools' parenthesized specifiers parse
        self.assertEqual(
            [Requirement('six'), Requirement('importlib-metadata<5')],
            metadata.requires_dist,
        )
        self.assertEqual(['fast'], metadata.provides_extra)

    def test_unreadable_warns(self):
        with patch('proviso.container.log') as mock_log:
            metadata, _ = self.build(
                (0, metadata_output(unreadable=['.env', 'a/b.swp']), '')
            )
        self.assertEqual('Proj-B', metadata.name)
        mock_log.warning.assert_called_once()
        message = mock_log.warning.call_args.args[0]
        self.assertIn(
            f"2 path(s) in the project were left out of the build in {IMAGE} "
            "because its user can't read them: '.env', 'a/b.swp'.",
            message,
        )
        self.assertIn('make them readable by others', message)

    def test_unreadable_names_are_escaped(self):
        with patch('proviso.container.log') as mock_log:
            self.build((0, metadata_output(unreadable=['a\nb']), ''))
        message = mock_log.warning.call_args.args[0]
        self.assertIn("'a\\nb'", message)
        self.assertNotIn('\n', message)

    def test_unreadable_warning_is_capped(self):
        paths = [f'f{i:02}' for i in range(13)]
        with patch('proviso.container.log') as mock_log:
            self.build((0, metadata_output(unreadable=paths), ''))
        message = mock_log.warning.call_args.args[0]
        self.assertIn('13 path(s)', message)
        self.assertIn(
            ', '.join(repr(p) for p in paths[:10]) + ', and 3 more.', message
        )
        self.assertNotIn('f10', message)

    def test_readable_does_not_warn(self):
        with patch('proviso.container.log') as mock_log:
            self.build((0, metadata_output(), ''))
            self.build((0, metadata_output(unreadable=[]), ''))
        mock_log.warning.assert_not_called()

    def test_without_requirements_or_extras(self):
        metadata, _ = self.build(
            (0, json.dumps({'name': 'p', 'version': '1'}), '')
        )
        self.assertEqual([], metadata.requires_dist)
        self.assertEqual([], metadata.provides_extra)

    def test_build_failed(self):
        error, _ = self.build((3, '', 'error: subprocess-exited-with-error'))
        message = str(error)
        self.assertTrue(
            message.startswith(f'Failed to build project in {IMAGE}.')
        )
        self.assertIn('error: subprocess-exited-with-error', message)

    def test_other_exit_statuses(self):
        for status, expected in (
            (4, 'failed with an internal error'),
            (125, 'the container engine or image reported an error'),
            (127, "the image can't run python"),
            (1, 'the container engine exited 1'),
        ):
            with self.subTest(status=status):
                error, _ = self.build((status, '', 'details'))
                self.assertIn(
                    f'Building the project metadata in {IMAGE}', str(error)
                )
                self.assertIn(expected, str(error))
                self.assertIn('details', str(error))

    def test_invalid_output(self):
        what = f'Building the project metadata in {IMAGE}'
        for stdout, expected in (
            ('not json', f'{what} printed invalid JSON'),
            ('"str"', f"{what} printed JSON that isn't an object"),
            (metadata_output(name=None), f'{what} returned an invalid name'),
            (metadata_output(name=''), f'{what} returned an invalid name'),
            (metadata_output(version=1), f'{what} returned an invalid version'),
            (
                metadata_output(requires_dist='six'),
                f'{what} returned an invalid requires_dist',
            ),
            (
                metadata_output(provides_extra=[None]),
                f'{what} returned an invalid provides_extra',
            ),
            (
                metadata_output(unreadable='.env'),
                f'{what} returned an invalid unreadable',
            ),
            (
                metadata_output(unreadable=[None]),
                f'{what} returned an invalid unreadable',
            ),
            (
                metadata_output(requires_dist=['six', 'pkg <<5']),
                f"{what} returned invalid metadata: 'pkg <<5' is invalid for "
                "'requires-dist'",
            ),
            (
                metadata_output(name='not a name!'),
                f'{what} returned invalid metadata',
            ),
            (
                metadata_output(version='not a version'),
                f'{what} returned invalid metadata',
            ),
            (
                metadata_output(provides_extra=['bad extra!']),
                f'{what} returned invalid metadata',
            ),
        ):
            with self.subTest(stdout=stdout):
                error, _ = self.build((0, stdout, ''))
                self.assertIsInstance(error, ContainerError)
                self.assertIn(expected, str(error))


class TestSdistMetadata(TestCase):
    DIRECTORY = '/tmp/tmpabc/unpacked'
    WHAT = f'Building the sdist metadata in {IMAGE}'

    def build(self, result):
        with patch(
            'proviso.container.run_engine', return_value=result
        ) as mock_run:
            try:
                return sdist_metadata(ENGINE, IMAGE, self.DIRECTORY), mock_run
            except ContainerError as e:
                return e, mock_run

    def test_argv(self):
        """The same isolated build as the project's, of the sdist."""
        environ = {
            'PIP_INDEX_URL': 'https://user:secret@example.com/simple/',
            'HOME': '/home/me',
        }
        with patch.dict('os.environ', environ):
            _, mock_run = self.build((0, json.dumps({}), ''))
        argv = mock_run.call_args.args[0]
        self.assertEqual(metadata_argv(ENGINE, IMAGE, self.DIRECTORY), argv)
        self.assertEqual([PODMAN, 'run'], argv[:2])
        # The project build's fixes apply to sdists too
        self.assertIn('--http-proxy=false', argv)
        self.assertEqual(
            '/tmp:rw,exec,nosuid,nodev', argv[argv.index('--tmpfs') + 1]
        )
        for option in (
            '--rm',
            '--pull=never',
            '--read-only',
            '--user',
            '--cap-drop',
            'no-new-privileges',
            'label=disable',
        ):
            self.assertIn(option, argv)
        self.assertEqual('65534:65534', argv[argv.index('--user') + 1])
        self.assertEqual(
            f'{self.DIRECTORY}:/src:ro', argv[argv.index('-v') + 1]
        )
        self.assertEqual(
            [IMAGE, 'python', '-I', '-c', source(_container_metadata), '/src'],
            argv[-6:],
        )
        self.assertNotIn('--network', argv)
        self.assertFalse(any(arg.endswith((':Z', ':z')) for arg in argv))
        self.assertFalse(any('secret' in arg for arg in argv))
        self.assertFalse(any('/home/me' in arg for arg in argv))

    def test_success(self):
        metadata, _ = self.build(
            (0, metadata_output(name=None, version=None), 'pip says')
        )
        self.assertEqual(
            [Requirement('six'), Requirement('importlib-metadata<5')],
            metadata.requires_dist,
        )
        # Only Requires-Dist is carried over, no name or version is needed
        self.assertIsNone(metadata.provides_extra)

    def test_without_requirements(self):
        metadata, _ = self.build((0, json.dumps({'name': 'p'}), ''))
        self.assertEqual([], metadata.requires_dist)

    def test_build_failed(self):
        error, _ = self.build((3, '', 'error: subprocess-exited-with-error'))
        message = str(error)
        self.assertTrue(
            message.startswith(f'Failed to build the sdist in {IMAGE}.')
        )
        self.assertIn('captured stderr', message)
        self.assertIn('error: subprocess-exited-with-error', message)

    def test_other_exit_statuses(self):
        for status, expected in (
            (4, 'failed with an internal error'),
            (125, 'the container engine or image reported an error'),
            (126, "the image can't run python"),
            (1, 'the container engine exited 1'),
        ):
            with self.subTest(status=status):
                error, _ = self.build((status, '', 'details'))
                self.assertIsInstance(error, ContainerError)
                self.assertIn(self.WHAT, str(error))
                self.assertIn(expected, str(error))
                self.assertIn('details', str(error))

    def test_invalid_output(self):
        what = self.WHAT
        for stdout, expected in (
            ('not json', f'{what} printed invalid JSON'),
            ('[]', f"{what} printed JSON that isn't an object"),
            (
                json.dumps({'requires_dist': 'six'}),
                f'{what} returned an invalid requires_dist',
            ),
            (
                json.dumps({'requires_dist': ['six', 1]}),
                f'{what} returned an invalid requires_dist',
            ),
            (
                json.dumps({'requires_dist': ['six', 'pkg <<5']}),
                f"{what} returned invalid metadata: 'pkg <<5' is invalid for "
                "'requires-dist'",
            ),
        ):
            with self.subTest(stdout=stdout):
                error, _ = self.build((0, stdout, ''))
                self.assertIsInstance(error, ContainerError)
                self.assertIn(expected, str(error))

    def test_unmountable_directory(self):
        with patch('proviso.container.run_engine') as mock_run:
            with self.assertRaises(ContainerError) as ctx:
                sdist_metadata(ENGINE, IMAGE, '/tmp/a:b/unpacked')
        self.assertIn("can't be mounted", str(ctx.exception))
        mock_run.assert_not_called()

    def test_builder(self):
        builder = SdistBuilder(ENGINE, IMAGE)
        with patch(
            'proviso.container.sdist_metadata', return_value='metadata'
        ) as mock_build:
            self.assertEqual('metadata', builder(self.DIRECTORY))
        mock_build.assert_called_once_with(ENGINE, IMAGE, self.DIRECTORY)


class TestPrepareTarget(TestCase):
    def test_prepare_target(self):
        environment = object()
        metadata = object()
        with (
            patch(
                'proviso.container.pull_image', return_value=IMAGE
            ) as mock_pull,
            patch(
                'proviso.container.probe',
                return_value=((3, 12, 4), environment),
            ) as mock_probe,
            patch(
                'proviso.container.project_metadata', return_value=metadata
            ) as mock_metadata,
            patch('proviso.container.log') as mock_log,
        ):
            target = prepare_target(ENGINE, DEFAULT_IMAGE, '3.12', '/p')
        mock_pull.assert_called_once_with(ENGINE, DEFAULT_IMAGE, '3.12')
        mock_probe.assert_called_once_with(ENGINE, IMAGE, '3.12')
        mock_metadata.assert_called_once_with(ENGINE, IMAGE, '/p')
        self.assertEqual('3.12', target.version)
        self.assertEqual(IMAGE, target.image)
        self.assertEqual((3, 12, 4), target.release)
        self.assertEqual('3.12.4', target.full_version)
        self.assertIs(environment, target.environment)
        self.assertIs(metadata, target.metadata)
        # Sdists are built in the same image
        self.assertIsInstance(target.sdist_builder, SdistBuilder)
        self.assertEqual(ENGINE, target.sdist_builder.engine)
        self.assertEqual(IMAGE, target.sdist_builder.image)
        messages = [c.args[0] for c in mock_log.info.call_args_list]
        self.assertIn(f'Python 3.12: using {ENGINE} with {IMAGE}', messages)
        self.assertIn(f'Python 3.12: {IMAGE} runs Python 3.12.4', messages)
        self.assertIn(
            f'Python 3.12: building the project metadata in {IMAGE}', messages
        )

    def test_target_name_is_canonical(self):
        metadata = Metadata.from_raw(
            {'name': 'Proj_B', 'version': '0.1'}, validate=False
        )
        target = ContainerTarget('3.12', IMAGE, (3, 12, 4), None, metadata)
        self.assertEqual('proj-b', target.name)

    def test_prepare_target_with_metadata(self):
        """Given the project's metadata, the project isn't built."""
        environment = object()
        metadata = object()
        with (
            patch('proviso.container.pull_image', return_value=IMAGE),
            patch(
                'proviso.container.probe',
                return_value=((3, 12, 4), environment),
            ) as mock_probe,
            patch('proviso.container.project_metadata') as mock_metadata,
            patch('proviso.container.log') as mock_log,
        ):
            target = prepare_target(
                ENGINE, DEFAULT_IMAGE, '3.12', '/p', metadata=metadata
            )
        mock_probe.assert_called_once_with(ENGINE, IMAGE, '3.12')
        mock_metadata.assert_not_called()
        self.assertIs(metadata, target.metadata)
        self.assertIs(environment, target.environment)
        self.assertEqual(IMAGE, target.sdist_builder.image)
        messages = [c.args[0] for c in mock_log.info.call_args_list]
        self.assertNotIn(
            f'Python 3.12: building the project metadata in {IMAGE}', messages
        )
