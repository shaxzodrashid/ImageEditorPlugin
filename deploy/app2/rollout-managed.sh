#!/usr/bin/env bash
set -euo pipefail
umask 077

fail() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
[[ $(id -u) == 0 ]] || fail 'Run in the app2 root Bash console.'
[[ $# == 1 && $1 =~ ^[a-f0-9]{40}$ ]] || fail 'Supply the full Image Editor commit SHA.'
editor_revision=$1
api_repo=/srv/proboxai/api
api_revision=c3f7cf04244e3a17efb9024bd421b6c7e0e7fc7b
api_tag=refs/tags/v0.4.13
api_git() { runuser -u proboxai -- git -C "$api_repo" "$@"; }

[[ $(cat /srv/proboxai/deploy/current/.deployment-commit) == "$api_revision" ]] ||
  fail 'This worker rollout requires the active ProboxAI v0.4.13 release.'
api_git fetch origin tag v0.4.13
[[ $(api_git cat-file -t "$api_tag") == tag &&
   $(api_git rev-parse "$api_tag^{commit}") == "$api_revision" ]] ||
  fail 'The backend tag does not match the reviewed rollout.'

kit=$(mktemp -d /var/tmp/proboxai-image-editor-rollout.XXXXXXXX)
trap 'rm -rf -- "$kit"' EXIT
chmod 0755 "$kit"
api_git archive "$api_revision" deploy.sh deploy/app2-release-0.4.13.sh deploy/psd-worker.Dockerfile |
  tar -xf - -C "$kit"
chmod 0755 "$kit/deploy"
chmod 0555 "$kit/deploy.sh"

python3 - "$kit/deploy/app2-release-0.4.13.sh" "$kit/deploy/psd-worker.Dockerfile" <<'PY'
from pathlib import Path
import sys

rollout, recipe = map(Path, sys.argv[1:])
source = rollout.read_text(encoding="utf-8")
old_pin = '''editor_git fetch origin tag v0.9.3
[[ $(editor_git cat-file -t refs/tags/v0.9.3) == tag &&
   $(editor_git rev-parse 'refs/tags/v0.9.3^{commit}') == "$editor_revision" ]] ||
  fail 'The Image Editor tag does not match the expected source commit.'
'''
new_pin = '''editor_git fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
[[ $(editor_git rev-parse --verify "$editor_revision^{commit}") == "$editor_revision" ]] &&
  editor_git merge-base --is-ancestor "$editor_revision" refs/remotes/origin/main ||
  fail 'The supplied Image Editor commit is absent from the published main history.'
'''
log = 'echo "Verified Image Editor v0.9.3 worker: $image"'
old_version = '''version() {
  curl -fsS --max-time 30 "$1/api/v1/docs-json" |
    python3 -Ic 'import json,sys; print(json.load(sys.stdin)["info"]["version"])'
}
'''
openapi_check = '''read_openapi() {
  local url=$1 expected=${2:-} endpoint=loopback timeout=30 attempts=1 attempt response
  if [[ $url == "$host" ]]; then
    endpoint=public
    timeout=180
    attempts=3
  fi
  response="$work/openapi-$endpoint.json"
  for ((attempt = 1; attempt <= attempts; attempt++)); do
    if curl -fsS --compressed --connect-timeout 10 --max-time "$timeout" --max-filesize 4194304 \\
        --output "$response" "$url/api/v1/docs-json" &&
       python3 -I - "$response" "$expected" <<'OPENAPI_JSON'
import json, sys

try:
    with open(sys.argv[1], encoding="utf-8") as response:
        document = json.load(response)
    version = document["info"]["version"]
    paths = document["paths"]
    if not isinstance(version, str) or not isinstance(paths, dict):
        raise ValueError("invalid OpenAPI version or paths")
except (OSError, KeyError, TypeError, ValueError):
    sys.exit("OpenAPI response could not be read as a complete document.")

expected = sys.argv[2]
if expected:
    if version != expected or sum("/files/layer-inspection" in path for path in paths) != 2:
        sys.exit("OpenAPI version or PSD inspection routes differ from the expected release.")
else:
    print(version)
OPENAPI_JSON
    then
      return 0
    fi
    if (( attempt < attempts )); then
      printf 'OpenAPI check at %s failed (attempt %s/%s). Retrying.\\n' \\
        "$url" "$attempt" "$attempts" >&2
      sleep 2
    fi
  done
  printf 'STOP: OpenAPI verification failed at %s after %s attempt(s).\\n' "$url" "$attempts" >&2
  return 1
}
version() { read_openapi "$1"; }
'''
old_routes = '''  curl -fsS --max-time 30 "$base_url/api/v1/docs-json" |
    python3 -Ic 'import json,sys; d=json.load(sys.stdin); assert d["info"]["version"]=="0.4.13"; assert sum("/files/layer-inspection" in p for p in d["paths"])==2'
'''
for original, replacement in (
    (old_pin, new_pin),
    (log, 'echo "Verified Image Editor commit $editor_revision in worker $image"'),
    (old_version, openapi_check),
    (old_routes, '  read_openapi "$base_url" 0.4.13\n'),
):
    if source.count(original) != 1:
        sys.exit("STOP: the reviewed backend rollout template changed.")
    source = source.replace(original, replacement, 1)
rollout.write_text(source, encoding="utf-8")

dockerfile = recipe.read_text(encoding="utf-8")
worker_runtime = "COPY --from=editor /opt/image-editor/.venv /opt/image-editor/.venv\n"
if dockerfile.count(worker_runtime) != 1:
    sys.exit("STOP: the reviewed worker recipe changed.")
marketplace = "/opt/probox/marketplaces/image-editor/skills"
skills = "".join(
    "COPY --from=editor /tmp/image-editor-source/skills/{0} {1}/{0}\n".format(name, marketplace)
    for name in ("image-edit", "image-deliver")
)
recipe.write_text(dockerfile.replace(worker_runtime, worker_runtime + skills), encoding="utf-8")
PY

bash -n "$kit/deploy/app2-release-0.4.13.sh"
bash "$kit/deploy/app2-release-0.4.13.sh" "$api_revision" "$editor_revision"
