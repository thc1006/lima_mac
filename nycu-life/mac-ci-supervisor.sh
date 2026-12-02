#!/bin/bash
# nycu-life macOS CI supervisor — per-job ephemeral CoW clone from a clean golden.
#
# Model (the review's "每 job 全新 clone"): the golden `macos-ci` is Xcode-only, clean,
# STOPPED. Per queued nycu-life-macos job: CoW-clone the golden (instant, ~0 disk),
# boot the clone, run ONE job via a JIT (just-in-time, auto-removing) runner, then
# DESTROY the clone. No persistent runner identity or signing secrets in the golden.
#
# Admission control: pause while a human uses the Mac, or when disk is low.
# Reconcile: leftover VM ownership is unknown; hold admission for operator review.
#
# Requires on the host (chmod 600):
#   ~/ci/.gh_token   fine-grained PAT for nycu-life/super-app: Actions:read + Administration:read/write
#   ~/ci/.kc_pw      the Mac login password (to unlock the host login keychain for vz HostKey);
#                    optional if auto-login already keeps the keychain unlocked.
set -u
export PATH=/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin

GOLDEN="${GOLDEN:-macos-ci}"
REPO="${REPO:-nycu-life/super-app}"
LABEL="${LABEL:-nycu-life-macos}"
TOKEN_FILE="${TOKEN_FILE:-$HOME/ci/.gh_token}"
KC_PW_FILE="${KC_PW_FILE:-$HOME/ci/.kc_pw}"
KEYCHAIN="$HOME/Library/Keychains/login.keychain-db"
SUPERVISOR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POLL="${POLL:-15}"
MIN_FREE_GB="${MIN_FREE_GB:-15}"
IDLE_SECS="${IDLE_SECS:-300}"
DRAIN_FILE="${DRAIN_FILE:-$HOME/ci/maintenance.drain}"
LIFECYCLE_HOLD=0
ACTIVE_WATCH_DIR=""
ACTIVE_WATCH_PID=""
ACTIVE_WATCH_ID=""
DISK_PROBE_STATE=unknown

log() { echo "$(date '+%H:%M:%S') $*"; }
gh_api() { GH_TOKEN="$(cat "$TOKEN_FILE")" gh api "$@"; }
draining() { [ -e "$DRAIN_FILE" ] || [ -L "$DRAIN_FILE" ]; }


hold_admission() {
  LIFECYCLE_HOLD=1
  log "[admission] lifecycle HOLD — $*; current job is not stopped"
}

watch_state() {
  python3 -I -B - "$1" "$2" "$3" <<'PY'
import fcntl, os, stat, sys, time
from pathlib import Path

folder, expected, operation = sys.argv[1:]
lockname = '.watch-lock'
names = {'done', 'disk-pressure', 'monitor-unknown', 'monitor-finished', lockname}
fd = lockfd = None
def stable(s):
    return (s.st_dev, s.st_ino, s.st_uid, s.st_mode, s.st_nlink, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
def identity(s):
    return '%d:%d:%d' % (s.st_dev, s.st_ino, s.st_uid)
def valid_marker(s, device):
    return stat.S_ISREG(s.st_mode) and s.st_uid == os.geteuid() and s.st_dev == device and s.st_nlink == 1 and stat.S_IMODE(s.st_mode) == 0o600 and s.st_size == 0
try:
    before = os.lstat(folder)
    if not stat.S_ISDIR(before.st_mode) or before.st_uid != os.geteuid() or stat.S_IMODE(before.st_mode) != 0o700 or str(Path(folder).resolve()) != folder:
        raise ValueError('directory')
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
    opened = os.fstat(fd)
    if identity(opened) != identity(before) or opened.st_mode != before.st_mode:
        raise ValueError('directory changed')
    if operation == 'init':
        if os.listdir(fd):
            raise ValueError('not fresh')
        lockfd = os.open(lockname, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
    else:
        directory_id, lock_id = expected.split('|')
        if identity(opened) != directory_id:
            raise ValueError('directory identity')
        lock_before = os.stat(lockname, dir_fd=fd, follow_symlinks=False)
        if not valid_marker(lock_before, opened.st_dev) or identity(lock_before) != lock_id:
            raise ValueError('lock identity')
        lockfd = os.open(lockname, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        if stable(os.fstat(lockfd)) != stable(lock_before):
            raise ValueError('lock changed')
    locked = os.fstat(lockfd)
    if not valid_marker(locked, opened.st_dev):
        raise ValueError('lock marker')
    # Parent and watcher serialize their legitimate marker transitions on this inode.
    lock_deadline = time.monotonic() + 2.0
    while True:
        try:
            fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            remaining = lock_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('state lock')
            time.sleep(min(0.01, remaining))
    if stable(os.fstat(lockfd)) != stable(locked) or stable(os.stat(lockname, dir_fd=fd, follow_symlinks=False)) != stable(locked):
        raise ValueError('lock replaced')
    def snapshot():
        begin = os.fstat(fd)
        entries = set(os.listdir(fd))
        if lockname not in entries or not entries <= names:
            raise ValueError('unexpected entry')
        for name in entries:
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not valid_marker(s, opened.st_dev):
                raise ValueError('marker')
            m = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                if stable(os.fstat(m)) != stable(s) or os.read(m, 1) or stable(os.fstat(m)) != stable(s) or stable(os.stat(name, dir_fd=fd, follow_symlinks=False)) != stable(s):
                    raise ValueError('marker changed')
            finally:
                os.close(m)
        if stable(os.fstat(fd)) != stable(begin) or stable(os.lstat(folder)) != stable(begin):
            raise ValueError('directory changed')
        if identity(begin) != identity(opened) or begin.st_uid != os.geteuid() or stat.S_IMODE(begin.st_mode) != 0o700:
            raise ValueError('directory identity changed')
        if 'monitor-finished' in entries and 'done' not in entries:
            raise ValueError('completion without stop')
        return entries
    entries = snapshot()
    if operation == 'init':
        if entries != {lockname}:
            raise ValueError('not fresh')
        print(identity(opened) + '|' + identity(locked))
    else:
        if operation != 'status':
            if operation not in names or operation == lockname:
                raise ValueError('operation')
            if operation not in entries:
                m = os.open(operation, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
                try:
                    os.fsync(m)
                finally:
                    os.close(m)
            entries = snapshot()
        state = 'unknown' if 'monitor-unknown' in entries else 'pressure' if 'disk-pressure' in entries else 'complete' if 'monitor-finished' in entries else 'done' if 'done' in entries else 'open'
        print(state)
except BaseException:
    print('monitor-state-invalid', file=sys.stderr)
    raise SystemExit(1)
finally:
    if lockfd is not None:
        os.close(lockfd)
    if fd is not None:
        os.close(fd)
PY
}

finish_runtime_watch() {
  [ -n "$ACTIVE_WATCH_DIR" ] || return 0
  [ -n "$ACTIVE_WATCH_ID" ] || return 1
  watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" done >/dev/null
}

runtime_disk_watch() {
  local inst="$1" folder="$2" owner_pid="$3" owner_start="$4" folder_id="$5" current_start monitor_state disk_rc
  while true; do
    monitor_state=$(watch_state "$folder" "$folder_id" status) || return 1
    case "$monitor_state" in
      done) watch_state "$folder" "$folder_id" monitor-finished >/dev/null; return $?;;
      complete) return 0;;
      pressure) return 10;;
      unknown) return 1;;
      open) :;;
      *) return 1;;
    esac
    # Signal zero is an existence check; this monitor never signals a job.
    kill -0 "$owner_pid" 2>/dev/null || return 0
    if ! current_start=$(ps -p "$owner_pid" -o lstart= 2>/dev/null) || [ -z "$current_start" ] || [ "$current_start" != "$owner_start" ]; then
      watch_state "$folder" "$folder_id" monitor-unknown >/dev/null || :
      log "[resource] monitor identity unknown inst=$inst; no VM control"
      return 1
    fi
    host_unhealthy; disk_rc=$?
    if [ "$DISK_PROBE_STATE" != known ] || { [ "$disk_rc" -ne 0 ] && [ "$disk_rc" -ne 1 ]; }; then
      watch_state "$folder" "$folder_id" monitor-unknown >/dev/null || :
      log "[resource] disk probe unknown inst=$inst; preserve running job, hold next admission"
      return 1
    fi
    if [ "$disk_rc" -eq 0 ]; then
      watch_state "$folder" "$folder_id" disk-pressure >/dev/null || return 1
      log "[resource] low or unknown disk during inst=$inst; preserve running job, hold next admission"
      return 10
    fi
    sleep "$POLL" || return 1
  done
}

start_runtime_watch() {
  local inst="$1" owner_start
  owner_start=$(ps -p "$$" -o lstart= 2>/dev/null) || return 1
  [ -n "$owner_start" ] || return 1
  ACTIVE_WATCH_DIR=$(mktemp -d "$SUPERVISOR_DIR/.lifecycle-$inst.XXXXXX") || return 1
  chmod 700 "$ACTIVE_WATCH_DIR" || return 1
  ACTIVE_WATCH_ID=$(watch_state "$ACTIVE_WATCH_DIR" '' init) || return 1
  runtime_disk_watch "$inst" "$ACTIVE_WATCH_DIR" "$$" "$owner_start" "$ACTIVE_WATCH_ID" &
  ACTIVE_WATCH_PID=$!
}

collect_runtime_watch() {
  local watch_rc=0 monitor_state disk_rc
  if ! finish_runtime_watch; then
    hold_admission "monitor stop marker unknown; no further admission"
    return 1
  fi
  if [ -n "$ACTIVE_WATCH_PID" ]; then
    wait "$ACTIVE_WATCH_PID" || watch_rc=$?
  fi
  monitor_state=$(watch_state "$ACTIVE_WATCH_DIR" "$ACTIVE_WATCH_ID" status) || monitor_state=invalid
  if [ "$watch_rc" -eq 10 ] && [ "$monitor_state" = pressure ]; then
    # The disk threshold reserves boot headroom; a completed job may release its COW growth.
    if [ "$LIFECYCLE_HOLD" -eq 0 ] && [ "${1:-}" = 0 ] && [ "${2:-}" = 0 ] && [ "${3:-}" = 0 ] && [ "${4:-}" = 0 ]; then
      host_unhealthy; disk_rc=$?
      if [ "$disk_rc" -eq 1 ] && [ "$DISK_PROBE_STATE" = known ]; then
        log "[resource] runtime pressure resolved after known job completion, cleanup and fresh admission disk check"
      else
        hold_admission "runtime pressure unresolved or fresh disk state unknown"
      fi
    else
      hold_admission "runtime pressure unresolved or terminal cleanup/disk state unknown"
    fi
  elif [ "$watch_rc" -ne 0 ] || [ "$monitor_state" != complete ]; then
    hold_admission "unknown monitoring state"
  fi
  ACTIVE_WATCH_DIR=""
  ACTIVE_WATCH_PID=""
  ACTIVE_WATCH_ID=""
}

human_active() {
  # "using the Mac" = recent physical HID input (keyboard/mouse). A logged-in-but-idle GUI
  # session does NOT count — we actually want a login present (keychain/sim), just not someone
  # actively typing. Only recent input (idle < IDLE_SECS) pauses CI admission.
  local idle
  idle=$(ioreg -c IOHIDSystem 2>/dev/null | awk -F= '/HIDIdleTime/{print int($2/1000000000); exit}')
  [ -n "$idle" ] && [ "$idle" -lt "$IDLE_SECS" ] || return 1
  # Ignore a low idle reading in the first IDLE_SECS after boot: right after auto-login the HID
  # idle counter reads ~uptime, which would otherwise falsely pause CI for ~5 min after a reboot.
  local now boot
  now=$(date +%s); boot=$(sysctl -n kern.boottime 2>/dev/null | awk '{print $4}' | tr -d ',')  # field 4 = boot epoch sec
  [ -n "$boot" ] && [ $((now - boot)) -gt "$IDLE_SECS" ]
}
host_unhealthy() {
  DISK_PROBE_STATE=unknown
  local report g
  case "$MIN_FREE_GB" in
    ''|*[!0-9]*) log "[admission] invalid disk threshold — pause"; return 0;;
  esac
  if [ "${#MIN_FREE_GB}" -gt 9 ]; then
    log "[admission] invalid disk threshold — pause"; return 0
  fi
  # Check df itself before parsing: a pipeline can hide its failure. Keep -g
  # alone; macOS -P selects 512-byte blocks even when combined with -g.
  if ! report=$(LC_ALL=C df -g / 2>/dev/null); then
    log "[admission] disk probe FAILED — pause"; return 0
  fi
  if ! g=$(printf '%s\n' "$report" | awk '
    NR == 1 { valid = ($1 == "Filesystem" && $2 == "1G-blocks" && $4 == "Available"); next }
    NR == 2 {
      if (NF != 9 || $9 != "/" || $4 !~ /^[0-9]+$/ || length($4) > 9) valid = 0
      available = $4
    }
    END { if (NR != 2 || !valid || available == "") exit 1; print available }
  '); then
    log "[admission] disk probe invalid — pause"; return 0
  fi
  DISK_PROBE_STATE=known
  [ "$g" -lt "$MIN_FREE_GB" ]
}
unlock_keychain() {
  [ -f "$KC_PW_FILE" ] || return 1
  python3 "$SUPERVISOR_DIR/unlock-keychain.py" "$KC_PW_FILE" "$KEYCHAIN"; local rc=$?
  [ "$rc" = 0 ] || log "[unlock] FAILED rc=$rc"
  return $rc
}

queued_macos_job() {
  # Must scan all NON-completed runs, not just status=queued: in a multi-job run the
  # Linux jobs make the run "in_progress" while the iOS job is still "queued" waiting
  # for our label. Looking only at queued runs would miss (and strand) those iOS jobs.
  # Capture the jq output and match only when NON-EMPTY. `... | head -1 && return 0` is wrong:
  # head always exits 0, so it returns "found" for the first in-progress run even when NO
  # nycu-life-macos job is queued there -> provisions a phantom clone that idles forever.
  local rid out
  for rid in $(gh_api "repos/$REPO/actions/runs?per_page=40" \
                 --jq '.workflow_runs[]|select(.status!="completed")|.id' 2>/dev/null); do
    out=$(gh_api "repos/$REPO/actions/runs/$rid/jobs" \
            --jq ".jobs[]|select(.status==\"queued\")|select((.labels//[])|index(\"$LABEL\"))|.name" 2>/dev/null | head -1)
    [ -n "$out" ] && { echo "$out"; return 0; }
  done
  return 1
}

reconcile() {
  local names inst
  if ! names=$(limactl list --format '{{.Name}}' 2>/dev/null); then
    hold_admission "instance inventory unknown"
    return 1
  fi
  while IFS= read -r inst; do
    case "$inst" in
      macos-job-*) hold_admission "existing VM requires positive ownership reconciliation: $inst";;
    esac
  done <<< "$names"
}

provision_and_run() {
  local id inst jit runner_rc writer_rc stop_rc delete_rc
  local -a pipeline_rc
  id=$(date +%Y%m%d%H%M%S)
  inst="macos-job-$id"
  # Recheck after the GitHub lookup: maintenance may have begun during polling.
  if draining; then log "[admission] drain — skip queued job"; return 0; fi
  if host_unhealthy; then log "[admission] low or unknown disk — skip queued job"; return 0; fi
  log "[provision] clone $GOLDEN -> $inst (CoW)"
  limactl clone "$GOLDEN" "$inst" >/dev/null 2>&1 || { log "clone failed"; hold_admission "clone result unknown inst=$inst; preserve partial state"; return 1; }
  unlock_keychain
  limactl start --timeout 90s "$inst" >/dev/null 2>&1 || {
    log "start failed"
    limactl delete -f "$inst" 2>/dev/null; delete_rc=$?
    [ "$delete_rc" -eq 0 ] || { log "[cleanup] delete FAILED inst=$inst rc=$delete_rc"; hold_admission "start-failure cleanup failed inst=$inst"; }
    return 1
  }
  # Boot/COW growth may consume the original admission headroom. No runner exists yet.
  if draining || host_unhealthy; then
    log "[admission] drain/low/unknown disk after boot; no JIT runner started"
    limactl stop -f "$inst" 2>/dev/null; stop_rc=$?
    limactl delete -f "$inst" 2>/dev/null; delete_rc=$?
    [ "$stop_rc" -eq 0 ] && [ "$delete_rc" -eq 0 ] || hold_admission "unregistered clone cleanup failed inst=$inst"
    return 1
  fi
  # A failed API request or malformed config must never reach run.sh. Keep the
  # opaque credential-bearing response on the pipe, not in logs or argv.
  if ! jit=$(
    set -o pipefail
    gh_api -X POST "repos/$REPO/actions/runners/generate-jitconfig" \
      -f name="$inst" -F runner_group_id=1 -f "labels[]=$LABEL" -f work_folder=_work 2>/dev/null |
      python3 -c '
import base64, json, sys

def decoded(value):
    if type(value) is not str:
        raise ValueError()
    encoded = value.encode("ascii")
    raw = base64.b64decode(encoded, validate=True)
    if base64.b64encode(raw) != encoded:
        raise ValueError()
    return raw

try:
    response = json.load(sys.stdin)
    value = response.get("encoded_jit_config") if type(response) is dict else None
    if type(value) is not str or not value:
        raise ValueError()
    configuration = json.loads(decoded(value).decode("utf-8"))
    if type(configuration) is not dict or not configuration:
        raise ValueError()
    for name, content in configuration.items():
        if type(name) is not str:
            raise ValueError()
        decoded(content)
except (ValueError, TypeError, UnicodeError):
    sys.exit(1)
sys.stdout.write(value)
'
  ); then
    log "jitconfig failed"
    limactl stop -f "$inst" 2>/dev/null; stop_rc=$?
    limactl delete -f "$inst" 2>/dev/null; delete_rc=$?
    [ "$stop_rc" -eq 0 ] || log "[cleanup] stop FAILED inst=$inst rc=$stop_rc"
    [ "$delete_rc" -eq 0 ] || log "[cleanup] delete FAILED inst=$inst rc=$delete_rc"
    [ "$stop_rc" -eq 0 ] && [ "$delete_rc" -eq 0 ] || hold_admission "JIT-failure cleanup failed inst=$inst"
    return 1
  fi
  if ! start_runtime_watch "$inst"; then
    hold_admission "runtime monitor preparation failed before runner launch inst=$inst"
    finish_runtime_watch
    limactl stop -f "$inst" 2>/dev/null
    limactl delete -f "$inst" 2>/dev/null
    return 1
  fi
  log "[run] one job in $inst"
  limactl shell "$inst" -- bash -lc "cd ~/actions-runner && ./run.sh --jitconfig '$jit'" 2>&1 | sed "s/^/  [$inst] /"
  pipeline_rc=("${PIPESTATUS[@]}")
  runner_rc=${pipeline_rc[0]}; writer_rc=${pipeline_rc[1]}
  [ "$runner_rc" -eq 0 ] || log "[run] runner FAILED inst=$inst rc=$runner_rc"
  [ "$writer_rc" -eq 0 ] || log "[run] log writer FAILED inst=$inst rc=$writer_rc"
  if [ "$runner_rc" -ne 0 ]; then
    # A failed SSH/runner command does not prove the guest Worker has stopped.
    hold_admission "runner/transport result unknown inst=$inst rc=$runner_rc; preserve VM"
    return "$runner_rc"
  fi
  if ! finish_runtime_watch; then
    hold_admission "initial monitor completion state unknown"
  fi
  log "[cleanup] destroy $inst"
  limactl stop -f "$inst" 2>/dev/null; stop_rc=$?
  limactl delete -f "$inst" 2>/dev/null; delete_rc=$?
  [ "$stop_rc" -eq 0 ] || log "[cleanup] stop FAILED inst=$inst rc=$stop_rc"
  [ "$delete_rc" -eq 0 ] || log "[cleanup] delete FAILED inst=$inst rc=$delete_rc"
  collect_runtime_watch "$runner_rc" "$writer_rc" "$stop_rc" "$delete_rc"
  if [ "$writer_rc" -ne 0 ] || [ "$stop_rc" -ne 0 ] || [ "$delete_rc" -ne 0 ]; then
    hold_admission "logging or owned terminal-VM cleanup failed inst=$inst"
  fi
  # Retain the first failure in lifecycle order; never admit again after unknown cleanup.
  [ "$runner_rc" -eq 0 ] || return "$runner_rc"
  [ "$writer_rc" -eq 0 ] || return "$writer_rc"
  [ "$stop_rc" -eq 0 ] || return "$stop_rc"
  [ "$LIFECYCLE_HOLD" -eq 0 ] || return 1
  return "$delete_rc"
}

trap finish_runtime_watch EXIT
log "supervisor starting (golden=$GOLDEN repo=$REPO label=$LABEL)"
# A maintenance request survives reboot. Do not reconcile or unlock anything
# until the operator has verified the host and removed the request.
while draining; do log "[admission] drain — startup paused"; sleep "$POLL"; done
reconcile
if unlock_keychain; then log "[startup] keychain unlocked"; fi   # unlock at startup too (reboot), not only per-job
while true; do
  if [ "$LIFECYCLE_HOLD" -ne 0 ]; then log "[admission] lifecycle HOLD — operator review required"; sleep 60; continue; fi
  if draining; then log "[admission] drain — idle"; sleep "$POLL"; continue; fi
  if host_unhealthy; then log "[admission] low or unknown disk — pause"; sleep 60; continue; fi
  if human_active;  then log "[admission] human active — pause"; sleep 60; continue; fi
  if queued_macos_job >/dev/null; then
    if provision_and_run; then :; else
      lifecycle_rc=$?
      log "[lifecycle] FAILED rc=$lifecycle_rc"
      sleep "$POLL"
    fi
  else sleep "$POLL"; fi
done
