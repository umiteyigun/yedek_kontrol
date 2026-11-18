#!/bin/bash
set -euo pipefail

# release-updater flock mirasi — fd 9 veya baska fd ile lock tutulursa cron sonsuza skip
exec 9>&- 2>/dev/null || true
_rel_lock=/var/run/yedek-release-update.lock
if [[ -e "$_rel_lock" || -e /run/yedek-release-update.lock ]]; then
  for fd in /proc/$$/fd/*; do
    [[ -e "$fd" ]] || continue
    tgt="$(readlink "$fd" 2>/dev/null || true)"
    if [[ "$tgt" == *yedek-release-update.lock* ]]; then
      eval "exec ${fd##*/}>&-" 2>/dev/null || true
    fi
  done
fi

TRIGGER="/yedek/config/backup.trigger"
WATCH_LOG="/yedek/orayedek/backup-watcher.log"
ACTIVE_TIP=""

# shellcheck source=backup-lock-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/backup-lock-lib.sh"
LOCK="$LOCK_DEFAULT"
FTP_STATE="/yedek/config/ftp-upload.state"
FTP_HELPER="/yedek/config/ftp-put.py"
STATUS_DEFAULT="/yedek/orayedek/.backup-status.json"

_wlog() {
  echo "$(date -Iseconds) $*" >>"$WATCH_LOG" 2>/dev/null || true
}

_ftp_py() {
  if command -v python3 >/dev/null 2>&1; then
    echo python3
  elif command -v python >/dev/null 2>&1; then
    echo python
  else
    return 1
  fi
}

_resolve_status_file_for_tip() {
  local tip="${1:-}"
  local sf dir
  if [[ -n "$tip" ]]; then
    backup_parse_tip "$tip"
    dir="$(backup_instance_dir "$BACKUP_INSTANCE_ID")"
    sf="${dir}/.backup-status.json"
    if [[ -f "$sf" ]]; then
      printf '%s\n' "$sf"
      return 0
    fi
  fi
  _resolve_status_file
}

_resolve_status_file() {
  local sf="$STATUS_DEFAULT"
  local py iid dir
  py="$(_ftp_py)" || { printf '%s\n' "$sf"; return 0; }
  [[ -f "$STATUS_DEFAULT" ]] || { printf '%s\n' "$sf"; return 0; }
  iid="$("$py" -c "
import json
try:
 d=json.load(open('$STATUS_DEFAULT'))
 print(d.get('instance_id') or '')
except Exception:
 print('')
" 2>/dev/null || true)"
  if [[ -n "${iid:-}" && -f "/yedek/config/instances/${iid}.sh" ]]; then
    dir="$(grep -m1 '^directorydizini=' "/yedek/config/instances/${iid}.sh" | cut -d= -f2- | tr -d "'\"")"
    dir="${dir%/}"
    if [[ -n "$dir" && -f "${dir}/.backup-status.json" ]]; then
      sf="${dir}/.backup-status.json"
    fi
  fi
  printf '%s\n' "$sf"
}

_status_field() {
  local sf="$1" key="$2"
  local py
  py="$(_ftp_py)" || return 1
  "$py" - "$sf" "$key" <<'PY'
from __future__ import print_function
import json, sys
path, key = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path))
except Exception:
    print("")
    sys.exit(0)
print(d.get(key) or "")
PY
}

_status_age_sec() {
  local sf="$1"
  local py
  py="$(_ftp_py)" || return 1
  "$py" - "$sf" <<'PY'
from __future__ import print_function
import json, sys
from datetime import datetime
path = sys.argv[1]
try:
    d = json.load(open(path))
except Exception:
    print(-1)
    sys.exit(0)
raw = d.get("stage_started_at") or d.get("started_at") or ""
raw = str(raw).strip().replace("Z", "")
# strip timezone offset for simple parse
if len(raw) > 19 and (raw[19] == "+" or raw[19] == "-"):
    raw = raw[:19]
try:
    started = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S")
except Exception:
    print(-1)
    sys.exit(0)
print(int((datetime.now() - started).total_seconds()))
PY
}

_cred_for_server() {
  # Sets FTP_USER FTP_PASS FTP_DIR from yedekconfig matching server IP
  local server="$1"
  FTP_USER=""
  FTP_PASS=""
  FTP_DIR="/"
  [[ -f /yedek/config/yedekconfig.sh ]] || return 1
  # shellcheck source=/dev/null
  source /yedek/config/yedekconfig.sh
  if [[ "${localftpip:-}" == "$server" ]]; then
    FTP_USER="${localftpuser:-}"
    FTP_PASS="${localftppass:-}"
    FTP_DIR="${localftpdir:-/}"
    return 0
  fi
  if [[ "${localftpip2:-}" == "$server" ]]; then
    FTP_USER="${localftpuser2:-}"
    FTP_PASS="${localftppass2:-}"
    FTP_DIR="${localftpdir2:-/}"
    return 0
  fi
  return 1
}

_kill_ftp_procs() {
  # Best-effort: hanging classic ftp and ftp-put helpers
  pkill -f '/usr/bin/ftp |^ftp |[[:space:]]ftp -' 2>/dev/null || true
  pkill -f 'ftp-put\.py' 2>/dev/null || true
  sleep 1
  pkill -9 -f 'ftp-put\.py' 2>/dev/null || true
  pkill -9 -f '/usr/bin/ftp |^ftp ' 2>/dev/null || true
}

_finish_status() {
  local sf="$1" state="$2" reason="$3"
  if [[ -x /yedek/config/backup-status-lib.sh ]]; then
    BACKUP_STATUS_FILE="$sf" \
      /yedek/config/backup-status-lib.sh finish --state "$state" --exit-code "$([[ "$state" == done ]] && echo 0 || echo 1)" 2>/dev/null || true
    BACKUP_STATUS_FILE="$sf" \
      /yedek/config/backup-status-lib.sh reason "$reason" 2>/dev/null || true
  else
    local py
    py="$(_ftp_py)" || return 0
    "$py" - "$sf" "$state" "$reason" <<'PY'
from __future__ import print_function
import json, sys, os
from datetime import datetime
path, state, reason = sys.argv[1:4]
try:
    d = json.load(open(path))
except Exception:
    d = {}
d["state"] = state
d["exit_code"] = 0 if state == "done" else 1
d["reason"] = reason
d["updated_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
tmp = path + ".tmp"
with open(tmp, "w") as fh:
    json.dump(d, fh)
os.rename(tmp, path)
PY
  fi
}

reclaim_stale_ftp_lock() {
  # Returns 0 if lock was reclaimed (caller may proceed), 1 if still busy.
  [[ -f "$LOCK" || -f "$LOCK_DEFAULT" ]] || return 0

  if backup_work_active; then
    return 1
  fi

  local sf stage age state
  if [[ -n "$ACTIVE_TIP" ]]; then
    sf="$(_resolve_status_file_for_tip "$ACTIVE_TIP")"
  else
    sf="$(_resolve_status_file)"
  fi
  state="$(_status_field "$sf" state 2>/dev/null || true)"
  stage="$(_status_field "$sf" stage 2>/dev/null || true)"
  age="$(_status_age_sec "$sf" 2>/dev/null || echo -1)"

  # Also treat very old lock mtime as stale even without status
  local lock_age=0
  local lf la
  for lf in "$LOCK" "$LOCK_DEFAULT"; do
    [[ -f "$lf" ]] || continue
    la=$(( $(date +%s) - $(stat -c %Y "$lf" 2>/dev/null || echo 0) ))
    [[ "$la" -gt "$lock_age" ]] && lock_age="$la"
  done

  local is_ftp_stage=0
  if [[ "${stage:-}" == "ftp_upload" ]]; then
    is_ftp_stage=1
  fi
  # Active ftp-put state implies FTP stage even if status stale
  if [[ -f "$FTP_STATE" ]]; then
    is_ftp_stage=1
  fi

  if [[ "$is_ftp_stage" != "1" ]]; then
    return 1
  fi

  local stale_age="$age"
  if [[ "$stale_age" -lt 0 ]] 2>/dev/null; then
    stale_age="$lock_age"
  fi
  # Use the larger of status age / lock age
  if [[ "$lock_age" -gt "$stale_age" ]]; then
    stale_age="$lock_age"
  fi

  if [[ "$stale_age" -lt "$FTP_STALE_SEC" ]]; then
    return 1
  fi

  _wlog "stale FTP reclaim: age=${stale_age}s threshold=${FTP_STALE_SEC}s stage=${stage} status=${sf}"

  local local_path="" remote_name="" server="" user="" remote_dir="/" local_size=0
  local py match=0
  py="$(_ftp_py)" || true

  if [[ -f "$FTP_STATE" && -n "$py" ]]; then
    eval "$("$py" - "$FTP_STATE" <<'PY'
from __future__ import print_function
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
def q(v):
    return "'" + str(v).replace("'", "'\"'\"'") + "'"
print("local_path=%s" % q(d.get("local_path", "")))
print("remote_name=%s" % q(d.get("remote_name", "")))
print("server=%s" % q(d.get("server", "")))
print("user=%s" % q(d.get("user", "")))
print("remote_dir=%s" % q(d.get("remote_dir", "/")))
print("local_size=%s" % int(d.get("local_size") or 0))
PY
)"
  fi

  if [[ -n "${local_path:-}" && -f "$local_path" && -n "${server:-}" && -f "$FTP_HELPER" && -n "$py" ]]; then
    if _cred_for_server "$server"; then
      set +e
      "$py" "$FTP_HELPER" \
        --host "$server" \
        --user "$FTP_USER" \
        --password "$FTP_PASS" \
        --local "$local_path" \
        --remote "$remote_name" \
        --remote-dir "${FTP_DIR:-$remote_dir}" \
        --verify-only \
        --log /yedek/config/ftp-upload.log
      local vrc=$?
      set -e
      [[ "$vrc" -eq 0 ]] && match=1
    fi
  fi

  _kill_ftp_procs
  # Also stop orphaned yedek.sh under the lock if still running FTP stage
  pkill -f '/usr/bin/yedek\.sh' 2>/dev/null || true

  if [[ "$match" -eq 1 ]]; then
    _finish_status "$sf" done "stale FTP reclaim: remote SIZE matched (Ftp=1)"
    _wlog "stale FTP reclaim: SIZE match -> done, lock cleared"
  elif backup_local_artifact_complete "$sf"; then
    _finish_status "$sf" done "stale FTP reclaim: local backup complete (Ftp verify inconclusive)"
    _wlog "stale FTP reclaim: local artifact ok -> done, lock cleared"
  else
    _finish_status "$sf" failed "stale FTP reclaim: timeout/incomplete (Ftp=0)"
    _wlog "stale FTP reclaim: no SIZE match -> failed, lock cleared"
  fi

  if [[ -n "$ACTIVE_TIP" ]]; then
    backup_remove_locks_for_tip "$ACTIVE_TIP"
  else
    rm -f "$LOCK" "$LOCK_DEFAULT" 2>/dev/null || true
  fi
  rm -f "$FTP_STATE" 2>/dev/null || true
  return 0
}

reclaim_stale_orphan_lock() {
  # Kilit var ama gercek is yok: hayalet yedek.sh, done/failed sonrasi kilit, yanlis lock path.
  local tip="${ACTIVE_TIP:-}"
  local lock_paths=()
  local lf la any=0 lock_age=0

  if [[ -n "$tip" ]]; then
    while IFS= read -r lf; do
      lock_paths+=("$lf")
    done < <(backup_lock_paths_for_tip "$tip")
  else
    lock_paths=("$LOCK_DEFAULT")
    while IFS= read -r lf; do
      [[ "$lf" == "$LOCK_DEFAULT" ]] && continue
      lock_paths+=("$lf")
    done < <(find /yedek /u01/app/oracle -name '.backup-running' 2>/dev/null || true)
  fi

  for lf in "${lock_paths[@]}"; do
    [[ -f "$lf" ]] || continue
    any=1
    la="$(backup_lock_age_sec "$lf" || echo 0)"
    [[ "$la" -gt "$lock_age" ]] && lock_age="$la"
  done
  [[ "$any" -eq 1 ]] || return 1

  if backup_work_active; then
    return 1
  fi

  local sf state stage age stale_age
  if [[ -n "$tip" ]]; then
    sf="$(_resolve_status_file_for_tip "$tip")"
  else
    sf="$(_resolve_status_file)"
  fi
  state="$(_status_field "$sf" state 2>/dev/null || true)"
  stage="$(_status_field "$sf" stage 2>/dev/null || true)"
  age="$(_status_age_sec "$sf" 2>/dev/null || echo -1)"

  if [[ "$state" == "done" || "$state" == "failed" || "$state" == "skipped" ]]; then
    _wlog "orphan lock reclaim: lock after terminal state=${state}"
    backup_kill_orphan_yedek_procs
    if [[ -n "$tip" ]]; then
      backup_remove_locks_for_tip "$tip"
    else
      backup_remove_all_known_locks
    fi
    rm -f /yedek/config/ftp-upload.state 2>/dev/null || true
    return 0
  fi

  if [[ "${stage:-}" == "ftp_upload" || "${stage:-}" == "notifying" ]]; then
    return 1
  fi

  stale_age="$lock_age"
  if [[ "$age" -gt "$stale_age" ]] 2>/dev/null; then
    stale_age="$age"
  fi
  if [[ "$stale_age" -lt "$LOCK_ORPHAN_SEC" ]]; then
    return 1
  fi

  _wlog "orphan lock reclaim: age=${stale_age}s state=${state} stage=${stage} tip=${tip:-?}"

  if backup_local_artifact_complete "$sf"; then
    _finish_status "$sf" done "orphan lock reclaim: local backup complete"
  elif [[ "$state" == "running" ]]; then
    _finish_status "$sf" failed "orphan lock reclaim: no active process"
  fi

  backup_kill_orphan_yedek_procs
  if [[ -n "$tip" ]]; then
    backup_remove_locks_for_tip "$tip"
  else
    backup_remove_all_known_locks
  fi
  rm -f /yedek/config/ftp-upload.state 2>/dev/null || true
  return 0
}

_idle_lock_sweep() {
  ACTIVE_TIP=""
  local lf
  for lf in "$LOCK_DEFAULT" $(find /yedek /u01/app/oracle -name '.backup-running' 2>/dev/null || true); do
    [[ -f "$lf" ]] || continue
    LOCK="$lf"
    reclaim_stale_ftp_lock || reclaim_stale_orphan_lock || true
  done
  reclaim_stale_notify_lock || true
}

reclaim_stale_notify_lock() {
  # Bildirim asamasinda takilan status — kilit olmasa da temizlenir
  # (process olmus, lock silinmis, Hub'da sonsuza "Bildirim" kalmasin).
  # Status cogunlukla instance dizinindedir; STATUS_DEFAULT bos olabilir.
  local sf stage age state lock_age=0 stale_age cand dir st
  sf=""
  if [[ -n "${ACTIVE_TIP:-}" ]]; then
    sf="$(_resolve_status_file_for_tip "$ACTIVE_TIP")"
  fi
  if [[ -z "$sf" || ! -f "$sf" ]]; then
    sf="$(_resolve_status_file)"
  fi
  if [[ ! -f "$sf" ]]; then
    for cand in /yedek/config/instances/*.sh; do
      [[ -f "$cand" ]] || continue
      dir="$(grep -m1 '^directorydizini=' "$cand" | cut -d= -f2- | tr -d "'\"" || true)"
      dir="${dir%/}"
      [[ -n "$dir" && -f "${dir}/.backup-status.json" ]] || continue
      st="$(_status_field "${dir}/.backup-status.json" stage 2>/dev/null || true)"
      if [[ "$st" == "notifying" ]]; then
        sf="${dir}/.backup-status.json"
        break
      fi
    done
  fi
  [[ -f "$sf" ]] || return 1
  state="$(_status_field "$sf" state 2>/dev/null || true)"
  stage="$(_status_field "$sf" stage 2>/dev/null || true)"
  age="$(_status_age_sec "$sf" 2>/dev/null || echo -1)"

  if [[ "${state:-}" != "running" || "${stage:-}" != "notifying" ]]; then
    return 1
  fi

  if [[ -f "$LOCK" ]]; then
    lock_age=$(( $(date +%s) - $(stat -c %Y "$LOCK" 2>/dev/null || echo 0) ))
  fi

  stale_age="$age"
  if [[ "$stale_age" -lt 0 ]] 2>/dev/null; then
    stale_age="$lock_age"
  fi
  if [[ "$lock_age" -gt "$stale_age" ]]; then
    stale_age="$lock_age"
  fi

  if [[ "$stale_age" -lt "$NOTIFY_STALE_SEC" ]]; then
    return 1
  fi

  _wlog "stale notify reclaim: age=${stale_age}s threshold=${NOTIFY_STALE_SEC}s status=${sf} lock=$([[ -f $LOCK ]] && echo yes || echo no)"

  pkill -f '/usr/bin/yedek\.sh' 2>/dev/null || true
  pkill -f 'disk-report\.sh' 2>/dev/null || true

  _finish_status "$sf" done "stale notify reclaim: local backup ok, API notify stuck/timeout"
  rm -f "$LOCK" "$(dirname "$sf")/.backup-running" 2>/dev/null || true
  if [[ -n "${ACTIVE_TIP:-}" ]]; then
    backup_remove_locks_for_tip "$ACTIVE_TIP" || true
  fi
  _wlog "stale notify reclaim: done, lock cleared"
  return 0
}

while true; do
  if [ -f "$TRIGGER" ]; then
    TIP="$(tr -d '[:space:]' <"$TRIGGER")"
    rm -f "$TRIGGER"
    ACTIVE_TIP="$TIP"
    LOCK="$(backup_lock_for_tip "$TIP")"
    # Kilit olmasa bile stale notifying status'u temizle
    reclaim_stale_notify_lock || true
    blocked=0
    while IFS= read -r lf; do
      [[ -f "$lf" ]] && blocked=1
    done < <(backup_lock_paths_for_tip "$TIP")
    if [[ "$blocked" -eq 1 ]]; then
      if reclaim_stale_ftp_lock || reclaim_stale_notify_lock || reclaim_stale_orphan_lock; then
        _wlog "stale lock reclaimed; continuing tip=$TIP"
      else
        if backup_work_active; then
          _wlog "atlandi: zaten calisiyor (aktif is)"
        else
          _wlog "atlandi: kilit var ama reclaim edilemedi tip=$TIP"
        fi
        sleep 2
        continue
      fi
    fi
    touch "$LOCK"
    touch "$LOCK_DEFAULT" 2>/dev/null || true
    _wlog "baslatiliyor tip=$TIP"
    RAW_TIP="$TIP"
    if [[ "$RAW_TIP" == *:* ]]; then
      RAW_TIP="${RAW_TIP%%:*}"
    fi
    if [[ "$RAW_TIP" == RMAN_* ]]; then
      RUNNER="/yedek/config/run-rman.sh"
    else
      RUNNER="/yedek/config/run-backup.sh"
    fi
    "$RUNNER" "$TIP" || true
    backup_remove_locks_for_tip "$TIP"
    ACTIVE_TIP=""
  else
    _idle_lock_sweep
  fi
  sleep 2
done
