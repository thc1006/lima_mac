import os
import contextlib
import io
import fcntl
import base64
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock
import sys
import types
import time


SOURCE = Path(os.environ.get(
    'SUPERVISOR_TEST_SOURCE',
    str(Path(__file__).resolve().parents[1] / 'nycu-life/mac-ci-supervisor.sh'),
))
TEST_JIT_RESPONSE = json.dumps({'encoded_jit_config': base64.b64encode(json.dumps({'runner.cfg': base64.b64encode(b'fake test identity').decode()}).encode()).decode()})


@contextlib.contextmanager
def canonical_tempdir(**kwargs):
    with tempfile.TemporaryDirectory(**kwargs) as temporary:
        yield str(Path(temporary).resolve())


def functions(text):
    result = {}
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        match = re.match(r'^([a-z_]+)\(\) \{', line)
        if not match:
            continue
        end = i
        if not line.rstrip().endswith('}'):
            end = next(j for j in range(i + 1, len(lines)) if lines[j].rstrip() == '}')
        result[match.group(1)] = ''.join(lines[i:end + 1])
    return result


class LifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text()
        cls.functions = functions(cls.source)

    def run_case(self, body, overrides='', **env):
        with canonical_tempdir(prefix='supervisor-fake-') as folder:
            root = Path(folder)
            script = '''set -u
ROOT="$CI_ROOT"
EVENTS="$ROOT/events"
: > "$EVENTS"
SUPERVISOR_DIR="$ROOT"
GOLDEN=macos-ci
REPO=nycu-life/super-app
LABEL=nycu-life-macos
DRAIN_FILE="$ROOT/drain"
MIN_FREE_GB=15
POLL=0
LIFECYCLE_HOLD=0
ACTIVE_WATCH_DIR=""
ACTIVE_WATCH_PID=""
ACTIVE_WATCH_ID=""
DISK_PROBE_STATE=unknown
''' + '\n'.join(self.functions.values()) + '''
log() { printf 'log %s\n' "$*" >> "$EVENTS"; }
date() { printf '%s\n' 20261203000000; }
unlock_keychain() { printf 'unlock\n' >> "$EVENTS"; return 0; }
gh_api() { printf 'jit\n' >> "$EVENTS"; printf '%s' "${TEST_JIT-$CI_TEST_DEFAULT_JIT}"; return "${TEST_JIT_RC-0}"; }
limactl() {
  printf 'lima %s\n' "$*" >> "$EVENTS"
  case "$1" in
    list) printf '%s\n' "${TEST_LIST-}"; return "${TEST_LIST_RC-0}";;
    clone) return "${TEST_CLONE_RC-0}";;
    start) return "${TEST_START_RC-0}";;
    shell) printf 'fake runner log\n'; return "${TEST_RUNNER_RC-0}";;
    stop) return "${TEST_STOP_RC-0}";;
    delete) return "${TEST_DELETE_RC-0}";;
    *) return 99;;
  esac
}
sed() { /bin/cat; return "${TEST_WRITER_RC-0}"; }
host_unhealthy() {
  DISK_PROBE_STATE=known
  local n=0
  [ ! -f "$ROOT/health_reads" ] || read -r n < "$ROOT/health_reads"
  n=$((n + 1)); printf '%s\n' "$n" > "$ROOT/health_reads"
  printf 'health %s\n' "$n" >> "$EVENTS"
  [ "$n" -ge "${TEST_UNHEALTHY_AT-999}" ]
}
draining() {
  local n=0
  [ ! -f "$ROOT/drain_reads" ] || read -r n < "$ROOT/drain_reads"
  n=$((n + 1)); printf '%s\n' "$n" > "$ROOT/drain_reads"
  [ "$n" -ge "${TEST_DRAIN_AT-999}" ]
}
start_runtime_watch() {
  printf 'watch-start\n' >> "$EVENTS"
  ACTIVE_WATCH_DIR="$ROOT/watch"
  mkdir -m 700 "$ACTIVE_WATCH_DIR"
  ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init) || return 1
  ACTIVE_WATCH_PID=fake-monitor
  return "${TEST_WATCH_RC-0}"
}
wait() {
  if [ "$1" = fake-monitor ]; then
    watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" monitor-finished >/dev/null
    return $?
  fi
  builtin wait "$@"
}
''' + overrides + '\n' + body + '''
printf 'hold=%s\n' "$LIFECYCLE_HOLD"
'''
            script_file = root / 'only-extracted-functions-and-fakes.sh'
            script_file.write_text(script)
            result = subprocess.run(
                ['/bin/bash', str(script_file)],
                env=dict(os.environ, CI_ROOT=folder, CI_TEST_DEFAULT_JIT=TEST_JIT_RESPONSE, **{k: str(v) for k, v in env.items()}),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            fields = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            if 'watch_path' in fields:
                fields['watch_mode'] = oct(Path(fields.pop('watch_path')).stat().st_mode & 0o777)[2:]
            return fields, (root / 'events').read_text(), result.stderr

    def provision(self, **env):
        return self.run_case('provision_and_run; printf "rc=%s\\n" "$?"', **env)

    def test_syntax(self):
        result = subprocess.run(['/bin/bash', '-n', str(SOURCE)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_startup_existing_vm_is_preserved(self):
        values, trace, _ = self.run_case('reconcile', TEST_LIST='macos-ci\nmacos-job-existing')
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('lima stop', trace)
        self.assertNotIn('lima delete', trace)

    def test_startup_inventory_failure_is_hold(self):
        values, trace, _ = self.run_case('reconcile', TEST_LIST_RC=255)
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('lima stop', trace)

    def test_clean_startup_is_not_hold(self):
        values, _, _ = self.run_case('reconcile', TEST_LIST='macos-ci\nprotected-control')
        self.assertEqual(values['hold'], '0')

    def test_low_disk_before_clone(self):
        values, trace, _ = self.provision(TEST_UNHEALTHY_AT=1)
        self.assertEqual(values['rc'], '0')
        self.assertNotIn('lima clone', trace)

    def test_drain_before_clone(self):
        _, trace, _ = self.provision(TEST_DRAIN_AT=1)
        self.assertNotIn('lima clone', trace)

    def test_low_disk_after_boot_has_no_jit(self):
        values, trace, _ = self.provision(TEST_UNHEALTHY_AT=2)
        self.assertEqual(values['rc'], '1')
        self.assertIn('lima start', trace)
        self.assertIn('lima stop', trace)
        self.assertIn('lima delete', trace)
        self.assertNotIn('\njit\n', '\n' + trace)
        self.assertNotIn('lima shell', trace)

    def test_drain_after_boot_has_no_jit(self):
        _, trace, _ = self.provision(TEST_DRAIN_AT=2)
        self.assertIn('lima start', trace)
        self.assertNotIn('\njit\n', '\n' + trace)

    def test_prejit_cleanup_failure_holds(self):
        values, _, _ = self.provision(TEST_UNHEALTHY_AT=2, TEST_DELETE_RC=9)
        self.assertEqual(values['hold'], '1')

    def test_partial_clone_failure_holds_without_deletion(self):
        values, trace, _ = self.provision(TEST_CLONE_RC=8)
        self.assertEqual((values['rc'], values['hold']), ('1', '1'))
        self.assertNotIn('lima delete', trace)
        self.assertNotIn('lima start', trace)

    def test_start_failure_delete_failure_holds(self):
        values, _, _ = self.provision(TEST_START_RC=1, TEST_DELETE_RC=9)
        self.assertEqual(values['hold'], '1')

    def test_empty_jit_never_launches_runner(self):
        values, trace, _ = self.provision(TEST_JIT='')
        self.assertEqual(values['rc'], '1')
        self.assertNotIn('lima shell', trace)
        self.assertIn('lima delete', trace)

    def test_empty_jit_cleanup_failure_holds(self):
        values, _, _ = self.provision(TEST_JIT='', TEST_STOP_RC=9)
        self.assertEqual(values['hold'], '1')

    def test_main_JIT_validation_rejects_malformed_configs(self):
        def encoded(value):
            return base64.b64encode(json.dumps(value).encode()).decode()
        invalid = [
            '', 'not json', 'null', '[]', '{}',
            json.dumps({'encoded_jit_config': 1}),
            json.dumps({'encoded_jit_config': 'not base64!'}),
            json.dumps({'encoded_jit_config': encoded({})}),
            json.dumps({'encoded_jit_config': encoded([])}),
            json.dumps({'encoded_jit_config': encoded({'runner.cfg': 1})}),
            json.dumps({'encoded_jit_config': encoded({'runner.cfg': 'not base64!'})}),
            json.dumps({'encoded_jit_config': encoded({'runner.cfg': 'Zg==='})}),
        ]
        for response in invalid:
            with self.subTest(response=response):
                values, trace, _ = self.provision(TEST_JIT=response)
                self.assertEqual(values['rc'], '1')
                self.assertNotIn('lima shell', trace)
                self.assertIn('lima delete', trace)
                if response:
                    self.assertNotIn(response, trace)

    def test_main_JIT_API_failure_cannot_hide_behind_valid_JSON(self):
        values, trace, _ = self.provision(TEST_JIT_RC=1)
        self.assertEqual(values['rc'], '1')
        self.assertNotIn('lima shell', trace)
        self.assertIn('lima delete', trace)

    def test_monitor_preparation_failure_never_launches_runner(self):
        values, trace, _ = self.provision(TEST_WATCH_RC=1)
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('lima shell', trace)
        self.assertIn('lima delete', trace)

    def test_ssh_unknown_preserves_vm_and_holds(self):
        values, trace, _ = self.provision(TEST_RUNNER_RC=255)
        self.assertEqual((values['rc'], values['hold']), ('255', '1'))
        self.assertNotIn('lima stop', trace)
        self.assertNotIn('lima delete', trace)
        self.assertEqual(trace.count('lima shell'), 1)

    def test_runner_failure_preserves_vm_and_holds(self):
        values, trace, _ = self.provision(TEST_RUNNER_RC=1)
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('lima stop', trace)

    def test_known_terminal_success_cleans_owned_vm(self):
        values, trace, _ = self.provision()
        self.assertEqual((values['rc'], values['hold']), ('0', '0'))
        self.assertEqual(trace.count('lima shell'), 1)
        self.assertEqual(trace.count('lima stop'), 1)
        self.assertEqual(trace.count('lima delete'), 1)

    def test_writer_failure_is_not_hidden_by_runner_success(self):
        values, trace, _ = self.provision(TEST_WRITER_RC=7)
        self.assertEqual((values['rc'], values['hold']), ('7', '1'))
        self.assertIn('runner', trace)
        self.assertIn('lima delete', trace)

    def test_stop_failure_latches(self):
        values, _, _ = self.provision(TEST_STOP_RC=9)
        self.assertEqual((values['rc'], values['hold']), ('9', '1'))

    def test_delete_failure_latches(self):
        values, _, _ = self.provision(TEST_DELETE_RC=8)
        self.assertEqual((values['rc'], values['hold']), ('1', '1'))

    def monitor(self, setup='', **env):
        override = '''
kill() { [ "$1" = -0 ] || return 99; printf 'existence-only\n' >> "$EVENTS"; return 0; }
ps() { printf '%s\n' "${TEST_PS_IDENTITY-original owner}"; return "${TEST_PS_RC-0}"; }
'''
        body = '''mkdir -m 700 "$ROOT/watch"
WATCH_ID=$(watch_state "$ROOT/watch" '' init)
''' + setup + '''
runtime_disk_watch fake "$ROOT/watch" 123 'original owner' "$WATCH_ID"; printf 'monitor_rc=%s\n' "$?"
printf 'pressure=%s\n' "$([ -f "$ROOT/watch/disk-pressure" ] && echo 1 || echo 0)"
printf 'unknown=%s\n' "$([ -f "$ROOT/watch/monitor-unknown" ] && echo 1 || echo 0)"
'''
        return self.run_case(body, override, **env)

    def test_running_pressure_monitor_is_readonly(self):
        values, trace, _ = self.monitor(TEST_UNHEALTHY_AT=1)
        self.assertEqual((values['monitor_rc'], values['pressure']), ('10', '1'))
        self.assertNotIn('lima ', trace)
        self.assertIn('existence-only', trace)

    def test_unknown_monitor_identity_is_failure(self):
        values, trace, _ = self.monitor(TEST_PS_RC=1)
        self.assertEqual((values['monitor_rc'], values['unknown']), ('1', '1'))
        self.assertNotIn('lima ', trace)

    def test_reused_pid_start_identity_is_failure(self):
        values, trace, _ = self.monitor(TEST_PS_IDENTITY='different owner')
        self.assertEqual((values['monitor_rc'], values['unknown']), ('1', '1'))
        self.assertNotIn('health ', trace)

    def test_healthy_monitor_finishes_without_control(self):
        values, trace, _ = self.monitor('sleep() { watch_state "$ROOT/watch" "$WATCH_ID" done >/dev/null; }')
        self.assertEqual((values['monitor_rc'], values['pressure']), ('0', '0'))
        self.assertNotIn('lima ', trace)

    def test_monitor_marker_write_failure_is_failure(self):
        values, _, _ = self.monitor('mkdir "$ROOT/watch/disk-pressure"', TEST_UNHEALTHY_AT=1)
        self.assertEqual(values['monitor_rc'], '1')

    def test_monitor_done_symlink_is_failure(self):
        values, _, _ = self.monitor('ln -s "$ROOT/missing" "$ROOT/watch/done"')
        self.assertEqual(values['monitor_rc'], '1')

    def test_collect_pressure_latches_without_vm_control(self):
        body = '''ACTIVE_WATCH_DIR="$ROOT/watch"
mkdir -m 700 "$ACTIVE_WATCH_DIR"
ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init)
watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" disk-pressure >/dev/null
collect_runtime_watch
'''
        values, trace, _ = self.run_case(body)
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('lima ', trace)

    def corrupt_collect(self, corruption):
        body = '''ACTIVE_WATCH_DIR="$ROOT/watch"
mkdir -m 700 "$ACTIVE_WATCH_DIR"
ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init)
''' + corruption + '''
collect_runtime_watch; printf 'collect_rc=%s\n' "$?"
'''
        return self.run_case(body)

    def test_dangling_pressure_and_unknown_are_hold(self):
        for name in ['disk-pressure', 'monitor-unknown']:
            with self.subTest(marker=name):
                values, trace, _ = self.corrupt_collect('ln -s "$ROOT/missing" "$ACTIVE_WATCH_DIR/' + name + '"')
                self.assertEqual(values['hold'], '1')
                self.assertNotIn('lima ', trace)

    def test_corrupt_done_is_hold(self):
        for corruption in [
            'printf corrupt > "$ACTIVE_WATCH_DIR/done"; chmod 600 "$ACTIVE_WATCH_DIR/done"',
            ': > "$ACTIVE_WATCH_DIR/done"; chmod 644 "$ACTIVE_WATCH_DIR/done"',
            'mkdir "$ACTIVE_WATCH_DIR/done"',
            ': > "$ROOT/external"; chmod 600 "$ROOT/external"; ln "$ROOT/external" "$ACTIVE_WATCH_DIR/done"',
        ]:
            with self.subTest(corruption=corruption):
                values, trace, _ = self.corrupt_collect(corruption)
                self.assertEqual(values['hold'], '1')
                self.assertNotIn('lima ', trace)

    def test_replaced_directory_or_symlink_is_hold(self):
        for replacement in ['mkdir -m 700 "$ACTIVE_WATCH_DIR"', 'ln -s "$ROOT/other" "$ACTIVE_WATCH_DIR"']:
            corruption = 'mv "$ACTIVE_WATCH_DIR" "$ROOT/original"; mkdir -m 700 "$ROOT/other"; ' + replacement
            values, trace, _ = self.corrupt_collect(corruption)
            self.assertEqual(values['hold'], '1')
            self.assertNotIn('lima ', trace)

    def test_successful_wait_without_completion_record_holds(self):
        body = '''ACTIVE_WATCH_DIR="$ROOT/watch"
mkdir -m 700 "$ACTIVE_WATCH_DIR"
ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init)
ACTIVE_WATCH_PID=fake-monitor
wait() { return 0; }
collect_runtime_watch
'''
        values, trace, _ = self.run_case(body)
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('lima ', trace)

    def test_real_monitor_completion_records_are_private_and_empty(self):
        body = '''ACTIVE_WATCH_DIR="$ROOT/watch"
mkdir -m 700 "$ACTIVE_WATCH_DIR"
ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init)
watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" done >/dev/null
runtime_disk_watch fake "$ACTIVE_WATCH_DIR" 123 unused "$ACTIVE_WATCH_ID"
printf 'state=%s\n' "$(watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" status)"
collect_runtime_watch
'''
        values, trace, _ = self.run_case(body)
        self.assertEqual((values['state'], values['hold']), ('complete', '0'))
        self.assertNotIn('lima ', trace)

    def helper_python(self):
        return self.functions['watch_state'].split("<<'PY'\n", 1)[1].rsplit('\nPY\n', 1)[0]

    def helper_init(self, folder):
        result = subprocess.run([sys.executable, '-I', '-B', '-c', self.helper_python(), str(folder), '', 'init'], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_foreign_directory_owner_rejected_before_open(self):
        code = compile(self.helper_python(), '<exact-watch-state-helper>', 'exec')
        with canonical_tempdir() as folder:
            s = os.lstat(folder)
            fake = types.SimpleNamespace(st_mode=s.st_mode, st_uid=os.geteuid() + 1)
            with mock.patch.object(sys, 'argv', ['-', folder, '', 'init']), mock.patch('os.lstat', return_value=fake), mock.patch('os.open') as opened, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stopped:
                    exec(code, {})
                self.assertEqual(stopped.exception.code, 1)
                opened.assert_not_called()

    def test_directory_swap_at_marker_creation_is_dirfd_anchored(self):
        code = compile(self.helper_python(), '<exact-watch-state-helper>', 'exec')
        for use_symlink in [False, True]:
            with self.subTest(symlink=use_symlink), canonical_tempdir() as root:
                folder = Path(root) / 'watch'; folder.mkdir(mode=0o700)
                other = Path(root) / 'other'; other.mkdir(mode=0o700)
                saved = Path(root) / 'saved'
                identity = self.helper_init(folder)
                real_open = os.open
                def swap(name, flags, *args, **kwargs):
                    if name == 'done' and flags & os.O_CREAT:
                        folder.rename(saved)
                        if use_symlink:
                            folder.symlink_to(other, target_is_directory=True)
                        else:
                            folder.mkdir(mode=0o700)
                    return real_open(name, flags, *args, **kwargs)
                with mock.patch.object(sys, 'argv', ['-', str(folder), identity, 'done']), mock.patch('os.open', side_effect=swap), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as stopped:
                        exec(code, {})
                    self.assertEqual(stopped.exception.code, 1)
                self.assertTrue((saved / 'done').is_file())
                self.assertFalse((other / 'done').exists())
                self.assertFalse((folder / 'done').exists())

    def test_foreign_marker_owner_is_hold(self):
        code = compile(self.helper_python(), '<exact-watch-state-helper>', 'exec')
        with canonical_tempdir() as root:
            folder = Path(root) / 'watch'; folder.mkdir(mode=0o700)
            identity = self.helper_init(folder)
            marker = folder / 'done'; marker.touch(mode=0o600)
            real_stat = os.stat
            def foreign(name, *args, **kwargs):
                v = real_stat(name, *args, **kwargs)
                if name == 'done' and 'dir_fd' in kwargs:
                    return types.SimpleNamespace(st_mode=v.st_mode, st_uid=os.geteuid() + 1)
                return v
            with mock.patch.object(sys, 'argv', ['-', str(folder), identity, 'status']), mock.patch('os.stat', side_effect=foreign), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as stopped:
                    exec(code, {})
                self.assertEqual(stopped.exception.code, 1)

    def test_real_subprocess_marker_transitions_are_serialized(self):
        helper = self.helper_python()
        paused = '''import os,sys,time
from pathlib import Path
folder, identity, operation, ready, release = sys.argv[1:]
sys.argv = ['-', folder, identity, operation]
original_listdir = os.listdir
seen = False
def gated_listdir(fd):
    global seen
    values = original_listdir(fd)
    if not seen:
        seen = True
        Path(ready).write_text('inside snapshot')
        deadline = time.monotonic() + 3
        while not Path(release).exists():
            if time.monotonic() >= deadline: raise TimeoutError('fixture release')
            time.sleep(.005)
    return values
os.listdir = gated_listdir
exec(HELPER, {})
'''.replace('HELPER', repr(helper))
        entered = '''import os,sys
from pathlib import Path
folder, identity, operation, ready = sys.argv[1:]
sys.argv = ['-', folder, identity, operation]
original_open = os.open
def announced_open(name, flags, *args, **kwargs):
    if name == '.watch-lock': Path(ready).write_text('before lock')
    return original_open(name, flags, *args, **kwargs)
os.open = announced_open
exec(HELPER, {})
'''.replace('HELPER', repr(helper))
        with canonical_tempdir() as root:
            folder = Path(root) / 'watch'; folder.mkdir(mode=0o700)
            identity = self.helper_init(folder)
            for number, operation, prior, following in [(1, 'done', 'open', 'done'), (2, 'monitor-finished', 'done', 'complete')]:
                ready = Path(root) / ('ready%d' % number)
                release = Path(root) / ('release%d' % number)
                writer_ready = Path(root) / ('writer%d' % number)
                first = subprocess.Popen([sys.executable, '-I', '-B', '-c', paused, str(folder), identity, 'status', str(ready), str(release)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                second = None
                try:
                    deadline = time.monotonic() + 2
                    while not ready.exists():
                        self.assertIsNone(first.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.005)
                    second = subprocess.Popen([sys.executable, '-I', '-B', '-c', entered, str(folder), identity, operation, str(writer_ready)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    while not writer_ready.exists():
                        self.assertIsNone(second.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.005)
                    time.sleep(.03)
                    self.assertIsNone(second.poll(), 'writer must wait while reader holds same lock inode')
                    release.write_text('continue')
                    out1, err1 = first.communicate(timeout=4)
                    out2, err2 = second.communicate(timeout=4)
                    self.assertEqual((first.returncode, out1.strip()), (0, prior), err1)
                    self.assertEqual((second.returncode, out2.strip()), (0, following), err2)
                finally:
                    release.touch(exist_ok=True)
                    first.communicate(timeout=4)
                    if second is not None:
                        second.communicate(timeout=4)

    def test_lock_wait_has_single_two_second_deadline(self):
        with canonical_tempdir() as root:
            folder = Path(root) / 'watch'; folder.mkdir(mode=0o700)
            identity = self.helper_init(folder)
            fd = os.open(folder / '.watch-lock', os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                start = time.monotonic()
                result = subprocess.run([sys.executable, '-I', '-B', '-c', self.helper_python(), str(folder), identity, 'status'], capture_output=True, text=True, timeout=4)
                elapsed = time.monotonic() - start
                self.assertEqual(result.returncode, 1)
                self.assertGreaterEqual(elapsed, 1.9)
                self.assertLess(elapsed, 3.5)
            finally:
                os.close(fd)

    def test_child_crash_releases_lock_without_external_signal(self):
        with canonical_tempdir() as root:
            folder = Path(root) / 'watch'; folder.mkdir(mode=0o700)
            identity = self.helper_init(folder)
            child = subprocess.run([sys.executable, '-I', '-B', '-c', 'import fcntl,os,sys; f=os.open(sys.argv[1],os.O_RDWR); fcntl.flock(f,fcntl.LOCK_EX); os._exit(7)', str(folder / '.watch-lock')], capture_output=True, timeout=3)
            self.assertEqual(child.returncode, 7)
            result = subprocess.run([sys.executable, '-I', '-B', '-c', self.helper_python(), str(folder), identity, 'status'], capture_output=True, text=True, timeout=3)
            self.assertEqual((result.returncode, result.stdout.strip()), (0, 'open'), result.stderr)

    def test_healthy_job_pressure_recovers_and_allows_next_job(self):
        overrides = '''
host_unhealthy() {
  DISK_PROBE_STATE=known
  local n=0
  [ ! -f "$ROOT/health_count" ] || read -r n < "$ROOT/health_count"
  n=$((n + 1)); printf '%s\n' "$n" > "$ROOT/health_count"
  case "$n" in
    3|7) printf 'disk 8GiB\n' >> "$EVENTS"; return 0;;
    *) printf 'disk 22GiB\n' >> "$EVENTS"; return 1;;
  esac
}
start_runtime_watch() {
  ACTIVE_WATCH_DIR=$(mktemp -d "$ROOT/watch.XXXXXX")
  ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init) || return 1
  host_unhealthy || return 99
  watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" disk-pressure >/dev/null || return 1
  ACTIVE_WATCH_PID=fake-pressure
}
wait() { [ "$1" = fake-pressure ] && return 10; builtin wait "$@"; }
'''
        body = '''provision_and_run; printf 'first_rc=%s\n' "$?"
if [ "$LIFECYCLE_HOLD" -eq 0 ]; then provision_and_run; printf 'second_rc=%s\n' "$?"; fi
'''
        values, trace, _ = self.run_case(body, overrides)
        self.assertEqual((values['first_rc'], values['second_rc'], values['hold']), ('0', '0', '0'))
        self.assertEqual(trace.count('lima shell'), 2)
        self.assertEqual(trace.count('disk 8GiB'), 2)
        self.assertEqual(trace.count('runtime pressure resolved'), 2)

    def test_unknown_hold_never_auto_clears_after_fresh_disk_recovers(self):
        body = '''provision_and_run; printf 'initial_rc=%s\n' "$?"
host_unhealthy() { return 1; }
collect_runtime_watch 0 0
'''
        values, trace, _ = self.run_case(body, TEST_RUNNER_RC=255)
        self.assertEqual((values['initial_rc'], values['hold']), ('255', '1'))
        self.assertNotIn('lima stop', trace)
        self.assertNotIn('lima delete', trace)

    def test_original_disk_probe_unknown_is_not_recoverable_pressure(self):
        setup = self.functions['host_unhealthy'] + '''
df() { return 1; }
'''
        values, trace, _ = self.monitor(setup)
        self.assertEqual((values['monitor_rc'], values['unknown'], values['pressure']), ('1', '1', '0'))
        self.assertNotIn('lima ', trace)

    def test_runtime_pressure_requires_all_four_terminal_successes(self):
        overrides = '''
start_runtime_watch() {
  ACTIVE_WATCH_DIR=$(mktemp -d "$ROOT/watch.XXXXXX")
  ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init) || return 1
  watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" disk-pressure >/dev/null || return 1
  ACTIVE_WATCH_PID=fake-pressure
}
wait() { [ "$1" = fake-pressure ] && return 10; builtin wait "$@"; }
'''
        for failure in [{'TEST_WRITER_RC': 7}, {'TEST_STOP_RC': 9}, {'TEST_DELETE_RC': 8}]:
            with self.subTest(failure=failure):
                values, trace, _ = self.run_case('provision_and_run; printf "rc=%s\\n" "$?"', overrides, **failure)
                self.assertEqual(values['hold'], '1')
                self.assertNotIn('runtime pressure resolved', trace)

    def test_monitor_unknown_stays_hold_even_with_terminal_success_and_healthy_disk(self):
        overrides = '''
start_runtime_watch() {
  ACTIVE_WATCH_DIR=$(mktemp -d "$ROOT/watch.XXXXXX")
  ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init) || return 1
  watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" monitor-unknown >/dev/null || return 1
  ACTIVE_WATCH_PID=fake-unknown
}
wait() { [ "$1" = fake-unknown ] && return 1; builtin wait "$@"; }
'''
        values, trace, _ = self.run_case('provision_and_run; printf "rc=%s\\n" "$?"', overrides)
        self.assertEqual((values['rc'], values['hold']), ('1', '1'))
        self.assertNotIn('runtime pressure resolved', trace)

    def test_unknown_wins_over_pressure_even_with_rc10_and_healthy_disk(self):
        overrides = '''
wait() { return 10; }
host_unhealthy() { DISK_PROBE_STATE=known; printf 'unexpected fresh probe\n' >> "$EVENTS"; return 1; }
'''
        body = '''ACTIVE_WATCH_DIR="$ROOT/watch"
mkdir -m 700 "$ACTIVE_WATCH_DIR"
ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init)
watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" disk-pressure >/dev/null
watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" monitor-unknown >/dev/null
printf 'state=%s\n' "$(watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" status)"
ACTIVE_WATCH_PID=fake-monitor
collect_runtime_watch 0 0 0 0
'''
        values, trace, _ = self.run_case(body, overrides)
        self.assertEqual((values['state'], values['hold']), ('unknown', '1'))
        self.assertNotIn('runtime pressure resolved', trace)
        self.assertNotIn('unexpected fresh probe', trace)

    def test_symlink_temporary_base_is_canonicalized(self):
        with canonical_tempdir() as root:
            real = Path(root) / 'real'; real.mkdir(mode=0o700)
            link = Path(root) / 'linked'; link.symlink_to(real, target_is_directory=True)
            with canonical_tempdir(dir=link) as folder:
                self.assertEqual(str(Path(folder).resolve()), folder)
                self.assertFalse(folder.startswith(str(link)))
                identity = self.helper_init(Path(folder))
                result = subprocess.run([sys.executable, '-I', '-B', '-c', self.helper_python(), folder, identity, 'status'], capture_output=True, text=True, timeout=3)
                self.assertEqual((result.returncode, result.stdout.strip()), (0, 'open'), result.stderr)

    def test_first_finish_failure_latches_even_if_second_succeeds(self):
        original_finish = self.functions['finish_runtime_watch'].replace('finish_runtime_watch()', 'original_finish_runtime_watch()', 1)
        overrides = original_finish + '''
finish_runtime_watch() {
  local n=0
  [ ! -f "$ROOT/finish_count" ] || read -r n < "$ROOT/finish_count"
  n=$((n + 1)); printf '%s\n' "$n" > "$ROOT/finish_count"
  [ "$n" -ne 1 ] || return 1
  original_finish_runtime_watch
}
'''
        values, trace, _ = self.run_case('provision_and_run; printf "rc=%s\\n" "$?"', overrides)
        self.assertEqual((values['rc'], values['hold']), ('1', '1'))
        self.assertIn('lima stop', trace)
        self.assertIn('lima delete', trace)
        self.assertIn('initial monitor completion state unknown', trace)

    def test_prior_hold_cannot_resolve_runtime_pressure(self):
        body = '''ACTIVE_WATCH_DIR="$ROOT/watch"
mkdir -m 700 "$ACTIVE_WATCH_DIR"
ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init)
watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" disk-pressure >/dev/null
ACTIVE_WATCH_PID=fake-monitor
LIFECYCLE_HOLD=1
wait() { return 10; }
collect_runtime_watch 0 0 0 0
'''
        values, trace, _ = self.run_case(body)
        self.assertEqual(values['hold'], '1')
        self.assertNotIn('runtime pressure resolved', trace)

    def test_collect_marker_failure_returns_without_waiting(self):
        body = '''ACTIVE_WATCH_DIR="$ROOT/missing"
ACTIVE_WATCH_PID=999999
collect_runtime_watch; printf 'collect_rc=%s\n' "$?"
'''
        values, trace, _ = self.run_case(body)
        self.assertEqual((values['hold'], values['collect_rc']), ('1', '1'))
        self.assertNotIn('lima ', trace)

    def test_actual_monitor_lifecycle_modes_and_latch(self):
        override = self.functions['start_runtime_watch'] + '''
ps() { printf 'original owner\n'; }
'''
        body = '''start_runtime_watch fake
printf 'watch_path=%s\n' "$ACTIVE_WATCH_DIR"
wait "$ACTIVE_WATCH_PID"; ACTIVE_WATCH_PID=''
collect_runtime_watch
'''
        values, trace, _ = self.run_case(body, override, TEST_UNHEALTHY_AT=1)
        self.assertEqual((values['hold'], values['watch_mode']), ('1', '700'))
        self.assertNotIn('lima ', trace)

    def test_original_disk_parser_still_fails_closed(self):
        original = self.functions['host_unhealthy'] + '''
df() { printf '%s\n' "$TEST_DF"; return "${TEST_DF_RC-0}"; }
'''
        header = 'Filesystem 1G-blocks Used Available Capacity iused ifree %iused Mounted on'
        for report, rc, expected in [
            (header + '\n/dev/disk3 460 400 14 90% 100 900 10% /', 0, '0'),
            (header + '\n/dev/disk3 460 400 15 90% 100 900 10% /', 0, '1'),
            (header + '\n/dev/disk3 460 400 23 90% 100 900 10% /', 0, '1'),
            ('invalid header\n/dev/disk3 460 400 23 90% 100 900 10% /', 0, '0'),
            (header + '\n/dev/disk3 460 400 23 90% 100 900 10% /', 1, '0'),
        ]:
            with self.subTest(report=report, rc=rc):
                values, _, _ = self.run_case('host_unhealthy; printf "probe_rc=%s\\n" "$?"', original, TEST_DF=report, TEST_DF_RC=rc)
                self.assertEqual(values['probe_rc'], expected)

    def test_original_queue_does_not_match_empty_results(self):
        original = self.functions['queued_macos_job'] + '''
gh_api() {
  case "$1" in
    *'actions/runs?per_page='*) printf '777\n';;
    *jobs) printf '%s' "${TEST_QUEUED-}";;
    *) return 99;;
  esac
}
'''
        values, _, _ = self.run_case('queued_macos_job; printf "queue_rc=%s\\n" "$?"', original)
        self.assertEqual(values['queue_rc'], '1')
        values, _, _ = self.run_case('queued_macos_job; printf "queue_rc=%s\\n" "$?"', original, TEST_QUEUED='real queued job')
        self.assertEqual(values['queue_rc'], '0')


if __name__ == '__main__':
    unittest.main()
