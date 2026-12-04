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
if source.count(old_pin) != 1 or source.count(log) != 1:
    sys.exit("STOP: the reviewed backend rollout template changed.")
rollout.write_text(source.replace(old_pin, new_pin).replace(
    log, 'echo "Verified Image Editor commit $editor_revision in worker $image"'
), encoding="utf-8")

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
