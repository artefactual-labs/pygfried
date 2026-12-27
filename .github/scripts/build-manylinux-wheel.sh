#!/usr/bin/env bash
set -euo pipefail

# The manylinux container runs as the host runner's unprivileged user.
cd /tmp
export HOME=/tmp GOPATH=/tmp/gopath GOCACHE=/tmp/go-cache
archive="go${GO_VERSION}.${GO_TARBALL}.tar.gz"
awk -v archive="$archive" '$2 == archive { print; found = 1 } END { if (!found) exit 1 }' \
    /src/.github/go-downloads.sha256 > go-download.sha256
# The image's curl predates --retry-all-errors, so retry partial downloads too.
for attempt in 1 2 3; do
    if curl --fail --silent --show-error --location --proto "=https" --proto-redir "=https" \
        "https://go.dev/dl/${archive}" --output "$archive"; then
        break
    fi
    if (( attempt == 3 )); then
        exit 1
    fi
    sleep "$attempt"
done
sha256sum --check --strict go-download.sha256
tar -xzf "$archive"
export PATH="/tmp/go/bin:$PATH"

# Prefer the image's interpreters. Some variants, including 3.13t, are no
# longer bundled and need a managed interpreter.
if ! uv python find --system "${UV_PYTHON}" >/dev/null 2>&1; then
    uv python install "${UV_PYTHON}"
fi
uv build --wheel --python "${UV_PYTHON}" --out-dir /tmp /dist/*.tar.gz
auditwheel repair /tmp/*.whl --wheel-dir /dist
