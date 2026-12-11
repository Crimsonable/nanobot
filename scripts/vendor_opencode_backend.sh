#!/usr/bin/env bash
# Connected Linux x86_64 build host: Python 3.12, npm, curl.
set -euo pipefail
cd "$(dirname "$0")/.."
sdk_wheel=vendor/zhicheng_sdk-0.14.5-py3-none-any.whl
if [[ ! -f "$sdk_wheel" ]]; then
  printf 'Missing required SDK wheel: %s\n' "$sdk_wheel" >&2
  exit 1
fi
mkdir -p vendor/wheels
bash scripts/vendor_bubblewrap.sh
curl --fail --location --output vendor/opencode.tar.gz \
  https://github.com/anomalyco/opencode/releases/download/v2.3.2/opencode-linux-x64.tar.gz
echo '563b5d663637226b6e3bb4bb6803281bc39b0d2cd88db06d674b6420aab009b0  vendor/opencode.tar.gz' | sha256sum -c -
tar xzf vendor/opencode.tar.gz -C vendor
(cd vendor && sha256sum opencode > opencode.sha256)
(cd vendor && sha256sum -c opencode.sha256)
chmod 0555 vendor/opencode
python3 -m pip download --require-hashes --only-binary=:all: --find-links vendor -r requirements-backend.lock -d vendor/wheels
python3 -m pip download --require-hashes --only-binary=:all: -r requirements-toolchain.lock -d vendor/wheels
# Some python-office dependencies publish only source distributions.
office_wheels=$(mktemp -d vendor/office-wheels.XXXXXX)
python3 -m pip wheel --require-hashes --no-deps -r requirements-office.lock -w "$office_wheels"
(cd "$office_wheels" && sha256sum ./*.whl > SHA256SUMS)
mkdir -p vendor/office-wheels
cp "$office_wheels"/*.whl "$office_wheels/SHA256SUMS" vendor/office-wheels/
rm -r -- "$office_wheels"
(
  cd opencode_plugin
  npm ci
  npm run build
)
echo 'Dependencies ready for base images. Install vendor/opencode into the shared server opencode directory.'
echo 'Copy source including opencode_plugin/package.json and opencode_plugin/dist into the server source directory.'
