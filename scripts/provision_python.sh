#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: provision_python.sh JOB_ROOT" >&2
  exit 2
fi

JOB_ROOT="$1"
RUNTIME_DIR="$JOB_ROOT/runtime"
PYTHON_ROOT="$RUNTIME_DIR/python-base"
mkdir -p "$RUNTIME_DIR"

test_pip_venv() {
  local resolved="$1" probe_dir probe_python
  "$resolved" -c 'import sys; assert sys.version_info >= (3,10)' >/dev/null 2>&1 || return 1
  probe_dir=$(mktemp -d "${TMPDIR:-/tmp}/aae-python-probe.XXXXXX") || return 1
  if "$resolved" -m venv "$probe_dir/venv" >/dev/null 2>&1; then
    probe_python="$probe_dir/venv/bin/python"
    if [[ -x "$probe_python" ]] && "$probe_python" -m pip --version >/dev/null 2>&1; then
      rm -rf -- "$probe_dir"
      return 0
    fi
  fi
  rm -rf -- "$probe_dir"
  return 1
}

compatible_python() {
  local candidate resolved
  for candidate in python3 python; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if resolved=$("$candidate" -c 'import sys; assert sys.version_info >= (3,10); print(sys.executable)' 2>/dev/null); then
        # Importing venv is not sufficient on distributions that split the
        # ensurepip payload into a separate package (for example Debian's
        # python3-venv). Prove that this interpreter can create the pip-enabled
        # environment bootstrap.py will need before accepting it.
        if test_pip_venv "$resolved"; then
          printf '%s\n' "$resolved"
          return 0
        fi
      fi
    fi
  done
  return 1
}

if [[ "${AAE_IGNORE_SYSTEM_PYTHON:-0}" != "1" ]] && PYTHON=$(compatible_python); then
  printf '%s\n' "$PYTHON"
  exit 0
fi

REINSTALL_PYTHON=0
CACHED_PYTHON="$PYTHON_ROOT/current/bin/python3"
if [[ -e "$CACHED_PYTHON" || -L "$CACHED_PYTHON" ]]; then
  if [[ -x "$CACHED_PYTHON" ]] && test_pip_venv "$CACHED_PYTHON"; then
    printf '%s\n' "$CACHED_PYTHON"
    exit 0
  fi
  REINSTALL_PYTHON=1
fi

download() {
  local url="$1" destination="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -q --fail --location --proto '=https' --proto-redir '=https' \
      --connect-timeout 15 --max-time 120 --max-redirs 8 --max-filesize 134217728 \
      --silent --show-error "$url" --output "$destination"
  elif command -v wget >/dev/null 2>&1; then
    wget --no-config --https-only --timeout=15 --tries=2 --max-redirect=8 -q "$url" -O "$destination"
  else
    echo "A system HTTP client (curl or wget) is required to bootstrap Python." >&2
    return 1
  fi
}

latest_url() {
  if command -v curl >/dev/null 2>&1; then
    curl -q --head --location --proto '=https' --proto-redir '=https' \
      --connect-timeout 15 --max-time 45 --max-redirs 8 --silent --show-error \
      --output /dev/null --write-out '%{url_effective}' \
      "https://github.com/astral-sh/uv/releases/latest"
  else
    wget --no-config --https-only --timeout=15 --tries=2 --server-response --max-redirect=8 -qO /dev/null \
      "https://github.com/astral-sh/uv/releases/latest" 2>&1 |
      awk '/^  Location:/{url=$2} END{gsub(/\r/,"",url); print url}'
  fi
}

case "$(uname -s)" in
  Darwin) OS_TARGET="apple-darwin" ;;
  Linux)
    if ldd --version 2>&1 | grep -qi musl || compgen -G '/lib/ld-musl-*.so.1' >/dev/null; then
      OS_TARGET="unknown-linux-musl"
    else
      OS_TARGET="unknown-linux-gnu"
    fi
    ;;
  *) echo "Unsupported Unix platform: $(uname -s)" >&2; exit 1 ;;
esac

case "$(uname -m)" in
  x86_64|amd64) CPU_TARGET="x86_64" ;;
  arm64|aarch64) CPU_TARGET="aarch64" ;;
  *) echo "Unsupported architecture: $(uname -m)" >&2; exit 1 ;;
esac

FINAL_URL=$(latest_url)
[[ "$FINAL_URL" == https://github.com/astral-sh/uv/releases/tag/* ]] || {
  echo "Unexpected URL for the latest uv release." >&2
  exit 1
}
TAG=${FINAL_URL##*/}
[[ "$TAG" =~ ^[0-9A-Za-z][0-9A-Za-z._-]*$ && "$TAG" != "latest" ]] || { echo "Could not resolve a safe latest uv release tag." >&2; exit 1; }
ASSET="uv-${CPU_TARGET}-${OS_TARGET}.tar.gz"
BASE="https://github.com/astral-sh/uv/releases/download/${TAG}"
# Keep the download, verification and execution in a newly allocated private
# directory. A cached extraction is not evidence about the current archive.
STAGED=$(mktemp -d "${TMPDIR:-/tmp}/aae-uv-bootstrap.XXXXXX")
cleanup_stage() { rm -rf -- "$STAGED"; }
trap cleanup_stage EXIT
ARCHIVE="$STAGED/$ASSET"
CHECKSUM="$STAGED/$ASSET.sha256"
download "$BASE/$ASSET" "$ARCHIVE"
download "$BASE/$ASSET.sha256" "$CHECKSUM"
[[ $(wc -c < "$ARCHIVE") -le 134217728 && $(wc -c < "$CHECKSUM") -le 4096 ]] || {
  echo "uv archive or checksum exceeds its size limit." >&2
  exit 1
}

EXPECTED=$(awk '{print $1}' "$CHECKSUM")
if command -v shasum >/dev/null 2>&1; then
  ACTUAL=$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')
else
  ACTUAL=$(sha256sum "$ARCHIVE" | awk '{print $1}')
fi
EXPECTED_LOWER=$(printf '%s' "$EXPECTED" | tr 'A-F' 'a-f')
ACTUAL_LOWER=$(printf '%s' "$ACTUAL" | tr 'A-F' 'a-f')
[[ "$EXPECTED_LOWER" =~ ^[0-9a-f]{64}$ && "$ACTUAL_LOWER" == "$EXPECTED_LOWER" ]] || {
  echo "Checksum verification failed for $ASSET" >&2
  exit 1
}

# Read only the expected regular member into a new file. Never create archive
# paths or restore archive links and metadata on the host filesystem.
MEMBER="${ASSET%.tar.gz}/uv"
MEMBER_TYPE=$(tar -tvzf "$ARCHIVE" "$MEMBER")
if [[ "$MEMBER_TYPE" != -* || "$MEMBER_TYPE" == *$'\n'* ]]; then
  echo "Verified uv archive must contain exactly one regular uv executable." >&2
  exit 1
fi
UV="$STAGED/uv"
tar -xOzf "$ARCHIVE" "$MEMBER" > "$UV"
[[ -s "$UV" ]] || { echo "Verified uv archive contains an empty executable." >&2; exit 1; }
chmod 700 "$UV"

mkdir -p "$PYTHON_ROOT"
if [[ "$REINSTALL_PYTHON" == "1" ]]; then
  UV_CACHE_DIR="$RUNTIME_DIR/uv-cache" UV_PYTHON_INSTALL_DIR="$PYTHON_ROOT" \
    "$UV" python install --reinstall 3.12 --install-dir "$PYTHON_ROOT" --no-bin --quiet
else
  UV_CACHE_DIR="$RUNTIME_DIR/uv-cache" UV_PYTHON_INSTALL_DIR="$PYTHON_ROOT" \
    "$UV" python install 3.12 --install-dir "$PYTHON_ROOT" --no-bin --quiet
fi
PYTHON=$(UV_CACHE_DIR="$RUNTIME_DIR/uv-cache" UV_PYTHON_INSTALL_DIR="$PYTHON_ROOT" \
  "$UV" python find --managed-python 3.12 --no-project)
[[ -x "$PYTHON" ]] && test_pip_venv "$PYTHON" || { echo "uv did not provision a usable Python interpreter." >&2; exit 1; }
mkdir -p "$PYTHON_ROOT/current/bin"
ln -sfn "$PYTHON" "$PYTHON_ROOT/current/bin/python3"
printf '%s\n' "$PYTHON"
