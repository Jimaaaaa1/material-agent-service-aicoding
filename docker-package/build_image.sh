#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

IMAGE_NAME="${IMAGE_NAME:-material-agent-service}"
VERSION="${VERSION:-}"
TAG="${TAG:-}"
DOCKERFILE="${DOCKERFILE:-docker-package/Dockerfile}"
PLATFORM="${PLATFORM:-}"
NO_CACHE=0
PUSH=0
LOAD=0
SMOKE_TEST=0
SAVE_TAR=""
ENV_FILE=""
SMOKE_CID=""

usage() {
  cat <<'USAGE'
Usage:
  docker-package/build_image.sh [options]

Options:
  -t, --tag TAG              Image tag, default: material-agent-service:<pyproject version>
      --image-name NAME      Image name used when --tag is not set
  -f, --file Dockerfile      Dockerfile path, default: docker-package/Dockerfile
      --platform PLATFORM    Build platform, for example linux/amd64
      --no-cache            Disable Docker build cache
      --load                Pass --load to docker buildx build
      --push                Push image after build
      --save PATH           Save the built image to a tar file with docker save
      --env-file PATH       Env file used by --smoke-test
      --smoke-test          Start the image and check /health/live
  -h, --help                Show this help

Examples:
  docker-package/build_image.sh
  docker-package/build_image.sh -t registry.example.com/material-agent-service:0.6.0 --push
  docker-package/build_image.sh --platform linux/amd64 --save material-agent-service.tar
  docker-package/build_image.sh --smoke-test --env-file .env
USAGE
}

read_version() {
  python - <<'PY'
from pathlib import Path
import re

text = Path("pyproject.toml").read_text(encoding="utf-8")
match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
print(match.group(1) if match else "latest")
PY
}

log() {
  printf '[build-image] %s\n' "$*"
}

warn() {
  printf '[build-image][warn] %s\n' "$*" >&2
}

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    printf 'missing required command: %s\n' "$1" >&2
    exit 1
  fi
}

check_context() {
  if [[ ! -f "$DOCKERFILE" ]]; then
    printf 'Dockerfile not found: %s\n' "$DOCKERFILE" >&2
    exit 1
  fi
  if [[ ! -f requirements.txt || ! -f pyproject.toml || ! -d material_agent ]]; then
    printf 'run this script from the material-agent-service project root\n' >&2
    exit 1
  fi
}

check_runtime_mode() {
  local env_path="${ENV_FILE:-.env}"
  if [[ -f "$env_path" ]] && grep -Eq '^[[:space:]]*MATERIAL_TOOL_BACKEND[[:space:]]*=[[:space:]]*local[[:space:]]*$' "$env_path"; then
    warn "MATERIAL_TOOL_BACKEND=local detected in $env_path."
    warn "This image intentionally packages only the agent service. It does not include material_ai_project, CUDA, torch, flash-attn, FAISS, or local model files."
    warn "Use MATERIAL_TOOL_BACKEND=http for the lean deployment, or build the RAG/model service as a separate GPU image."
  fi

  if grep -Eiq '(^|[<=>[:space:]])(torch|flash-attn|flash_attn|faiss|transformers|vllm)([<=>[:space:]]|$)' requirements.txt pyproject.toml; then
    warn "Deep-learning dependencies were found in project dependency files. Verify that the Docker base image matches your CUDA/PyTorch requirements."
  else
    log "No torch/flash-attn/CUDA runtime dependency found in project manifests; using lean Python service image."
  fi
}

build_image() {
  local builder_args=(build -f "$DOCKERFILE" -t "$TAG")
  local push_after_build=0

  if docker buildx version >/dev/null 2>&1; then
    builder_args=(buildx build -f "$DOCKERFILE" -t "$TAG")
    [[ -n "$PLATFORM" ]] && builder_args+=(--platform "$PLATFORM")
    [[ "$NO_CACHE" -eq 1 ]] && builder_args+=(--no-cache)
    if [[ "$PUSH" -eq 1 && "$LOAD" -eq 0 && -z "$SAVE_TAR" && "$SMOKE_TEST" -eq 0 ]]; then
      builder_args+=(--push)
    else
      builder_args+=(--load)
      [[ "$PUSH" -eq 1 ]] && push_after_build=1
    fi
  else
    [[ -n "$PLATFORM" ]] && warn "docker buildx is unavailable; ignoring --platform=$PLATFORM"
    [[ "$NO_CACHE" -eq 1 ]] && builder_args+=(--no-cache)
    [[ "$PUSH" -eq 1 ]] && push_after_build=1
  fi

  builder_args+=(.)
  log "Building $TAG"
  docker "${builder_args[@]}"

  if [[ "$push_after_build" -eq 1 ]]; then
    log "Pushing $TAG"
    docker push "$TAG"
  fi

  if [[ -n "$SAVE_TAR" ]]; then
    log "Saving image to $SAVE_TAR"
    docker save -o "$SAVE_TAR" "$TAG"
  fi
}

smoke_test() {
  local run_args=(run -d --rm)
  if [[ -n "$ENV_FILE" ]]; then
    if [[ ! -f "$ENV_FILE" ]]; then
      printf 'env file not found: %s\n' "$ENV_FILE" >&2
      exit 1
    fi
    run_args+=(--env-file "$ENV_FILE")
  fi

  run_args+=(
    -e APP_ENV=development
    -e AGENT_DEPLOYMENT_MODE=local
    -e AGENT_BASE_URL=http://127.0.0.1:8001/v1
    -e MATERIAL_TOOL_BACKEND=http
    -e MATERIAL_API_BASE_URL=http://127.0.0.1:8080
    "$TAG"
  )

  log "Starting smoke-test container"
  SMOKE_CID="$(docker "${run_args[@]}")"
  trap '[[ -n "${SMOKE_CID:-}" ]] && docker rm -f "$SMOKE_CID" >/dev/null 2>&1 || true' EXIT

  local ok=0
  for _ in $(seq 1 30); do
    if docker exec "$SMOKE_CID" python - <<'PY' >/dev/null 2>&1
import urllib.request
urllib.request.urlopen("http://127.0.0.1:8090/health/live", timeout=2).read()
PY
    then
      ok=1
      break
    fi
    sleep 1
  done

  if [[ "$ok" -ne 1 ]]; then
    docker logs "$SMOKE_CID" >&2 || true
    printf 'smoke test failed\n' >&2
    exit 1
  fi

  log "Smoke test passed"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -t|--tag)
      TAG="$2"
      shift 2
      ;;
    --image-name)
      IMAGE_NAME="$2"
      shift 2
      ;;
    -f|--file)
      DOCKERFILE="$2"
      shift 2
      ;;
    --platform)
      PLATFORM="$2"
      shift 2
      ;;
    --no-cache)
      NO_CACHE=1
      shift
      ;;
    --load)
      LOAD=1
      shift
      ;;
    --push)
      PUSH=1
      shift
      ;;
    --save)
      SAVE_TAR="$2"
      shift 2
      ;;
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    --smoke-test)
      SMOKE_TEST=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'unknown option: %s\n' "$1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

require_cmd docker
require_cmd python
check_context

if [[ -z "$VERSION" ]]; then
  VERSION="$(read_version)"
fi
if [[ -z "$TAG" ]]; then
  TAG="${IMAGE_NAME}:${VERSION}"
fi

check_runtime_mode
build_image

if [[ "$SMOKE_TEST" -eq 1 ]]; then
  smoke_test
fi

log "Done: $TAG"
