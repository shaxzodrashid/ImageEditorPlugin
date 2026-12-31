#!/usr/bin/env bash
# Run from the pinned ImageEditorPlugin checkout on app2. No API/CLI release switch.
set -Eeuo pipefail
umask 077
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
fail() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 && $# == 1 && $1 =~ ^[a-f0-9]{40}$ ]] || fail "Expected root and the full Image Editor v0.11.0 commit."
editor=$1
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
backend=d0b0e32947173a9d78fe2605098559b8f55e246b
state=/srv/proboxai/deploy
envfile=/etc/proboxai/proboxai.env
unit=proboxai.service
home=$(getent passwd proboxai | cut -d: -f6)
socket=unix:///run/user/$(id -u proboxai)/docker.sock
api() { runuser -u proboxai -- env HOME="$home" PATH="$PATH" GIT_TERMINAL_PROMPT=0 "$@"; }
backend_git() { api git -C /srv/proboxai/api "$@"; }
editor_git() { git -C "$source_dir" "$@"; }
engine() { api env -i HOME="$home" PATH="$PATH" DOCKER_HOST="$socket" docker "$@"; }
envs=(--env-file="$envfile" --env-file=/etc/proboxai/database.env --env-file=/etc/proboxai/minio.env
      --env-file=/etc/proboxai/anthropic.env --env-file=/etc/proboxai/telegram.env)
runtime() { api env -i HOME="$home" PATH="$PATH" /usr/local/bin/node "${envs[@]}" "$@"; }
setting() { runtime -p "process.env.$1 || ''"; }

cd /
mountpoint -q /srv/proboxai || fail "Missing service volume."
exec 9>/run/lock/proboxai-codex-overnight.lock
flock -n 9 || fail "CLI rollout in progress."
exec 8>/run/lock/proboxai-app2-cutover.lock
flock -n 8 || fail "App2 cutover in progress."
exec 7<"$state/deploy.lock"
flock -n 7 || fail "Service deployment in progress."
active=$(readlink -e "$state/current")
[[ $active == "$state/releases/"* && $(cat "$active/.deployment-commit") == "$backend" ]] ||
  fail "Expected the active ProboxAI v0.24.0 commit $backend."
cd "$active"
bundle=$(readlink -e .codex-runtime)
[[ -x $bundle/bin/codex && -f $envfile && ! -L $envfile ]] || fail "Check the CLI bundle and environment file."

# Fetch both tags on app2. Use only the verified objects, never working-tree build inputs.
check_tag() {
  local git_cmd=$1 project=$2 tag="refs/tags/$3" revision=$4
  case "$("$git_cmd" remote get-url origin)" in
    "https://github.com/shaxzodrashid/$project"|"https://github.com/shaxzodrashid/$project.git"|\
    "git@github.com:shaxzodrashid/$project.git"|"ssh://git@github.com/shaxzodrashid/$project.git") ;;
    *) fail "Unexpected GitHub origin for $project." ;;
  esac
  "$git_cmd" fetch --quiet --no-tags origin "$tag:$tag"
  [[ $("$git_cmd" cat-file -t "$tag") == tag && $("$git_cmd" rev-parse "$tag^{commit}") == "$revision" ]] ||
    fail "GitHub pin mismatch for $project $tag."
}
check_tag editor_git ImageEditorPlugin v0.11.0 "$editor"
check_tag backend_git ProboxAIManagements v0.24.0 "$backend"
for script in inspect-employee-rollout.mjs verify-media-inputs.mjs; do
  backend_git show "$backend:scripts/$script" | cmp -s - "scripts/$script" || fail "Unexpected deployed $script."
done

old=$(setting PROBOXAI_PLUGIN_IMAGE)
employee=$(setting PROBOXAI_EMPLOYEE_IMAGE_WORKER)
fonts=$(setting PROBOXAI_IMAGE_EDITOR_GOOGLE_FONTS)
[[ $old =~ ^sha256:[a-f0-9]{64}$ && ( -z $employee || $employee == "$old" ) &&
   $(setting PROBOXAI_PLUGIN_DOCKER_HOST) == "$socket" ]] || fail "Unexpected worker pins or Docker socket."
[[ $(engine info --format '{{json .SecurityOptions}}') == *name=rootless* ]] || fail "Expected rootless Docker."
verify_service() {
  local pid
  systemctl is-active --quiet "$unit" || fail "API is not running."
  pid=$(systemctl show -p MainPID --value "$unit")
  [[ $pid =~ ^[1-9][0-9]*$ && $(readlink -e "/proc/$pid/cwd") == "$active" &&
     $(readlink -e "$state/current") == "$active" && $(cat .deployment-commit) == "$backend" &&
     $(readlink -e .codex-runtime) == "$bundle" ]] || fail "API or CLI selection changed."
  python3 -I - "$pid" "$1" "${employee:+$1}" "$socket" "$fonts" <<'PY'
from pathlib import Path
import sys
pid, *values = sys.argv[1:]
env = dict(line.split(b"=", 1) for line in Path("/proc", pid, "environ").read_bytes().split(b"\0") if b"=" in line)
keys = ["PROBOXAI_PLUGIN_IMAGE", "PROBOXAI_EMPLOYEE_IMAGE_WORKER",
        "PROBOXAI_PLUGIN_DOCKER_HOST", "PROBOXAI_IMAGE_EDITOR_GOOGLE_FONTS"]
for key, expected in zip(keys, values):
    if env.get(key.encode(), b"") != expected.encode():
        sys.exit("Running API differs from " + key)
if env.get(b"PROBOXAI_EMPLOYEE_LANE", b"both") != b"both" or env.get(b"PROBOXAI_EMPLOYEE_WORKER") == b"off":
    sys.exit("Coordinate separate employee services first.")
PY
}
health() {
  curl -q -fsS --retry 15 --retry-delay 2 --retry-connrefused --connect-timeout 5 --max-time 10 \
    "$1/api/v1/health/ready" | python3 -Ic '
import json, sys
h = json.load(sys.stdin)
if h["service"] != "proboxai" or h["status"] != "ok" or any(h["dependencies"][k] != "ok" for k in ("postgres", "minio")):
    sys.exit("API is not ready")'
}
verify_service "$old"
runtime scripts/inspect-employee-rollout.mjs ready
local_url=http://127.0.0.1:3000
health "$local_url"

stage=$(mktemp -d /var/tmp/probox-editor.XXXXXXXX)
backup=
cutover=0
install_env() {
  local tmp
  tmp=$(mktemp /etc/proboxai/.editor.XXXXXXXX) || return 1
  cp -p "$backup/previous" "$tmp" && cat "$1" > "$tmp" && mv -Tf "$tmp" "$envfile"
}
finish() {
  local status=$?
  trap - EXIT INT TERM
  rm -rf -- "$stage"
  if (( cutover )); then
    echo "Activation failed. Restoring the previous worker." >&2
    if cmp -s "$backup/candidate" "$envfile"; then
      if ! systemctl stop "$unit" || ! install_env "$backup/previous"; then
        fail "Rollback failed. Check $unit and $backup/previous."
      fi
    fi
    cmp -s "$backup/previous" "$envfile" || fail "Concurrent settings change. Inspect $backup/previous."
    systemctl start "$unit"
    health "$local_url"
    verify_service "$old"
    echo "Restored $old" >&2
  fi
  exit "$status"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
revision() { engine image inspect --format '{{index .Config.Labels "uz.probox.image-editor-revision"}}' "$1"; }
current_editor=$(revision "$old")
candidate=$old
if [[ $current_editor != "$editor" ]]; then
  [[ $current_editor == e67ba74eb13462573ff2f835d7853455e9b6b44a ]] || fail "Unexpected base editor $current_editor."
  # Root owns the context. Only the public source and the pinned recipe enter the build.
  editor_git archive --format=tar "$editor" > "$stage/image-editor.tar"
  backend_git show "$backend:deploy/psd-worker.Dockerfile" > "$stage/Dockerfile"
  chgrp "$(id -g proboxai)" "$stage" "$stage/"*
  chmod 0750 "$stage"
  chmod 0640 "$stage/"*
  digest=$(sha256sum "$stage/image-editor.tar" | cut -d' ' -f1)
  parent="probox-editor-base:${old:7:16}"
  tag="probox-editor:${editor:0:16}-${old:7:16}"
  engine tag "$old" "$parent"
  engine build --build-arg "WORKER_BASE=$parent" --build-arg "EDITOR_ARCHIVE_SHA256=$digest" \
    --build-arg "EDITOR_REVISION=$editor" -t "$tag" "$stage"
  candidate=$(engine image inspect --format '{{.Id}}' "$tag")
fi
[[ $candidate =~ ^sha256:[a-f0-9]{64}$ && $(revision "$candidate") == "$editor" &&
   $(engine image inspect --format '{{.Config.User}}' "$candidate") == node ]] || fail "Unexpected worker image."

# Test the existing mounted marketplace launcher and the exact managed MCP inventory.
offline=(run --rm -i --pull=never --init --network none --read-only --cap-drop=ALL
         --security-opt=no-new-privileges --tmpfs "/tmp:rw,nosuid,nodev,mode=1777"
         --tmpfs "/workspace:rw,nosuid,nodev,mode=1777" --workdir /tmp -e HOME=/tmp
         --entrypoint /opt/image-editor/.venv/bin/python)
engine "${offline[@]}" "$candidate" -I - <<'PY'
import json
from pathlib import Path
import image_editor_plugin
import resvg_py
mcp = json.loads(Path("/opt/probox/marketplaces/image-editor/.mcp.json").read_text())["mcpServers"]["image-editor"]
if (image_editor_plugin.__version__ != "0.11.0" or
        mcp["command"] != "/opt/image-editor/.venv/bin/image-editor-mcp" or
        mcp["args"] != ["--managed-workspace", "/workspace"]):
    raise SystemExit("Unexpected plugin version or managed launcher")
PY
editor_git show "$editor:scripts/smoke_mcp.py" | engine "${offline[@]}" "$candidate" -I - /workspace --managed
if [[ $fonts == true ]]; then
  volume=probox-google-fonts-socket-v1
  engine volume inspect "$volume" >/dev/null
  backend_git show "$backend:deploy/google-fonts/smoke.py" | engine "${offline[@]}" \
    --mount "type=volume,source=$volume,target=/run/image-editor-fonts,readonly,volume-nocopy" \
    "$candidate" -I - --offline
fi
api env -i HOME="$home" PATH="$PATH" PROBOXAI_PLUGIN_IMAGE="$candidate" \
  PROBOXAI_EMPLOYEE_IMAGE_WORKER="${employee:+$candidate}" /usr/local/bin/node "${envs[@]}" scripts/verify-media-inputs.mjs

if [[ $candidate != "$old" ]]; then
  install -d -m 0700 /var/backups/proboxai-rollouts
  backup=$(mktemp -d /var/backups/proboxai-rollouts/editor.XXXXXXXX)
  cp -p "$envfile" "$backup/previous"
  echo "Private settings backup: $backup/previous"
  python3 -I - "$backup" "$old" "$candidate" "$employee" <<'PY'
from pathlib import Path
import re, sys
directory, old, new, employee = sys.argv[1:]
source = Path(directory, "previous")
if source.stat().st_mode & 0o007:
    sys.exit("Service settings must be private")
data = source.read_bytes()
names = ["PROBOXAI_PLUGIN_IMAGE"]
if employee:
    names.append("PROBOXAI_EMPLOYEE_IMAGE_WORKER")
for name in names:
    pattern = rb"(?m)^[ \t]*(?:export[ \t]+)?" + name.encode() + rb"[ \t]*=([^\r\n]*)"
    matches = re.findall(pattern, data)
    if len(matches) != 1 or matches[0].strip().strip(b"\"'") != old.encode():
        sys.exit("Missing, duplicate or inconsistent " + name)
    data = re.sub(pattern, (name + "=" + new).encode(), data)
source.with_name("candidate").write_bytes(data)
PY
  verify_service "$old"
  runtime scripts/inspect-employee-rollout.mjs idle
  cmp -s "$backup/previous" "$envfile" || fail "Concurrent settings change."
  cutover=1
  systemctl stop "$unit"
  if systemctl is-active --quiet "$unit"; then fail "Could not stop the API."; fi
  runtime scripts/inspect-employee-rollout.mjs idle
  cmp -s "$backup/previous" "$envfile" || fail "Concurrent settings change."
  install_env "$backup/candidate"
  [[ $(setting PROBOXAI_PLUGIN_IMAGE) == "$candidate" &&
     $(setting PROBOXAI_EMPLOYEE_IMAGE_WORKER) == "${employee:+$candidate}" ]] || fail "Worker override detected."
  systemctl start "$unit"
fi
health "$local_url"
verify_service "$candidate"
cutover=0
echo "Worker active locally: $candidate. Checking public readiness."
health https://agent.probox.uz
echo "APP2_IMAGE_EDITOR=passed editor=$editor worker=$candidate backend=$backend"
