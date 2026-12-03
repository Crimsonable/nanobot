#!/usr/bin/env bash
# Export one required image per archive. Gateway, CU and asset-sync share a runtime.
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
delivery_dir="${1:-"$repo_root/../opencode-delivery"}"
images=(
  agent-container-up:opencode-2.3.2
  agent-opencode:adapter-v1-opencode-2.3.2-bwrap011
)

# Fail before exporting anything if a required image is missing.
for image in "${images[@]}"; do
  docker image inspect "$image" >/dev/null
done

mkdir -p -- "$delivery_dir"
for image in "${images[@]}"; do
  filename="${image%%:*}.tar"
  temporary="$delivery_dir/$filename.tmp"
  docker save -o "$temporary" "$image"
  python3 - "$temporary" "$image" <<'PY'
import json
import sys
import tarfile

with tarfile.open(sys.argv[1], "r:") as archive:
    manifest = json.load(archive.extractfile("manifest.json"))
    if len(manifest) != 1 or manifest[0].get("RepoTags") != [sys.argv[2]]:
        raise SystemExit("Expected exactly one image with the requested tag")
PY
  mv -f -- "$temporary" "$delivery_dir/$filename"
  (cd -- "$delivery_dir" && sha256sum "$filename" > "$filename.sha256")
  printf '%s -> %s\n' "$image" "$delivery_dir/$filename"
done
