#!/usr/bin/env bash
set -euo pipefail

if [[ "$#" -ne 3 || ! "$3" =~ ^[0-9a-f]{64}$ ]]; then
  echo 'Usage: sudo bash deploy/app2/verify-pilot.sh PILOT_STAGE CODEX_BINARY CODEX_SHA256' >&2
  exit 2
fi
test "$(id -u)" = 0
stage=$(realpath -e -- "$1")
[[ "$stage" =~ ^/srv/proboxai/image-editor-pilot-[0-9]+\.[0-9]+\.[0-9]+\.[A-Za-z0-9]{8}$ ]]
test -f "$stage/runtime-verified"
source_dir="$stage/source"
test -f "$source_dir/.codex-plugin/plugin.json"

wrapper=/usr/local/bin/proboxai
codex=$(realpath -e -- "$2")
printf '%s  %s\n' "$3" "$codex" | sha256sum -c -
test -x "$wrapper"
test -x "$codex"

umask 022
canary=$(mktemp -d "$stage/cli-canary.XXXXXXXX")
chmod 0755 "$canary"
install -d -m 0700 -o proboxai "$canary/home" "$canary/codex-home" "$canary/project"

marketplace="$canary/marketplace"
mkdir "$marketplace"
cp -R "$source_dir/.agents" "$source_dir/.codex-plugin" "$source_dir/skills" "$marketplace/"
launcher="$canary/launch-image-editor"
cat > "$launcher" <<LAUNCHER
#!/bin/sh
exec /usr/bin/bwrap --unshare-all --die-with-parent --new-session --clearenv \\
  --ro-bind '$stage/runtime' / --dev /dev --proc /proc --tmpfs /tmp \\
  --bind '$canary/project' /workspace \\
  --setenv PATH /opt/image-editor/.venv/bin:/usr/local/bin:/usr/bin:/bin \\
  --setenv HOME /tmp --setenv PYTHONDONTWRITEBYTECODE 1 \\
  --setenv IMAGE_EDITOR_PSD_BACKEND portable --chdir /workspace \\
  /opt/image-editor/.venv/bin/image-editor-mcp --managed-workspace /workspace
LAUNCHER
chmod 0755 "$launcher"

python3 - "$launcher" "$marketplace/.mcp.json" <<'PY'
import json
import sys

with open(sys.argv[2], "w") as output:
    json.dump({
        "mcpServers": {
            "image-editor": {"command": sys.argv[1], "cwd": ".", "tool_timeout_sec": 130}
        }
    }, output)
PY

as_pilot() {
  runuser -u proboxai -- env -i PATH=/usr/local/bin:/usr/bin:/bin \
    HOME="$canary/home" CODEX_HOME="$canary/codex-home" \
    PROBOXAI_CODEX_BIN="$codex" "$@"
}
as_pilot "$wrapper" --version
printf '[features]\nplugins = true\n' | as_pilot tee "$canary/codex-home/config.toml" >/dev/null
as_pilot "$wrapper" plugin marketplace add "$marketplace"
as_pilot "$wrapper" plugin add image-editor@image-editor-local
echo 'PILOT_CLI_INSTALL=passed'
as_pilot python3 "$source_dir/deploy/app2/verify-codex.py" "$wrapper" "$canary/project"
echo "PILOT_CLI_CANARY=$canary"
