#!/usr/bin/env bash
set -euo pipefail

if [[ "$#" -ne 1 || ! "$1" =~ ^[0-9a-f]{40}$ ]]; then
  echo 'Usage: sudo bash deploy/app2/stage-pilot.sh FULL_GIT_COMMIT' >&2
  exit 2
fi
test "$(id -u)" = 0
test "$(uname -m)" = x86_64
getent passwd proboxai >/dev/null
test -x /usr/bin/bwrap
docker info >/dev/null

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)
revision=$(git -C "$repo" rev-parse --verify "$1^{commit}")
version=$(
  git -C "$repo" show "$revision:.codex-plugin/plugin.json" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["version"].partition("+")[0])'
)
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]

umask 022
stage=$(mktemp -d "/srv/proboxai/image-editor-pilot-$version.XXXXXXXX")
echo "PILOT_STAGE=$stage"
echo "PILOT_COMMIT=$revision"
source_dir="$stage/source"
mkdir "$source_dir"
git -C "$repo" archive "$revision" | tar -xf - -C "$source_dir"
printf '%s\n' "$revision" > "$stage/commit"

python_tag=python:3.12-slim-trixie
uv_tag=ghcr.io/astral-sh/uv:0.10.7
docker pull --platform linux/amd64 "$python_tag"
docker pull --platform linux/amd64 "$uv_tag"
python_base=$(docker image inspect --format '{{index .RepoDigests 0}}' "$python_tag")
uv_base=$(docker image inspect --format '{{index .RepoDigests 0}}' "$uv_tag")
image="image-editor-proboxai:$version-${revision:0:12}"
docker build --platform linux/amd64 \
  --build-arg "PYTHON_IMAGE=$python_base" --build-arg "UV_IMAGE=$uv_base" \
  --label "org.opencontainers.image.revision=$revision" \
  -f "$source_dir/deploy/app2/Dockerfile" -t "$image" "$source_dir"
image_id=$(docker image inspect --format '{{.Id}}' "$image")
printf 'PILOT_IMAGE_ID=%s\nPILOT_PYTHON_BASE=%s\nPILOT_UV_BASE=%s\n' \
  "$image_id" "$python_base" "$uv_base" | tee "$stage/image.env"

docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --memory 1536m --cpus 2 \
  --tmpfs /tmp:rw,nosuid,nodev,size=512m,mode=1777 \
  "$image_id" /opt/image-editor/.venv/bin/python /opt/image-editor/scripts/smoke_mcp.py --managed
echo 'PILOT_DOCKER_SMOKE=passed'

container=$(docker create "$image_id")
cleanup_container() { docker rm "$container" >/dev/null || true; }
trap cleanup_container EXIT
mkdir "$stage/runtime"
docker export "$container" | tar -xf - -C "$stage/runtime" --no-same-owner
chmod 0755 "$stage"
runuser -u proboxai -- /usr/bin/bwrap \
  --unshare-all --die-with-parent --new-session --clearenv \
  --ro-bind "$stage/runtime" / --dev /dev --proc /proc --tmpfs /tmp \
  --setenv PATH /opt/image-editor/.venv/bin:/usr/local/bin:/usr/bin:/bin \
  --setenv HOME /tmp --setenv PYTHONDONTWRITEBYTECODE 1 \
  --setenv IMAGE_EDITOR_PSD_BACKEND portable --chdir /workspace \
  /opt/image-editor/.venv/bin/python /opt/image-editor/scripts/smoke_mcp.py --managed
touch "$stage/runtime-verified"
echo 'PILOT_BWRAP_SMOKE=passed'
echo 'PILOT_STATUS=runtime-staged'
