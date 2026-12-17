#!/usr/bin/env bash
# KAN-69: build both Spring target services as a multi-platform OCI artifact (no registry push).
#   scripts/build-target-multiarch.sh [output-directory]
# Requires Buildx and a local daemon that can execute linux/amd64 and linux/arm64.
# The provisioner creates and removes a docker-container builder in its isolated client config.
# The result is two OCI image-layout tarballs, each with an index containing BOTH architectures.
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="${1:-.e2e-tmp/KAN-47-multiarch}"
mkdir -p "$OUT"
for app in order inventory; do
  printf '==> %s: linux/amd64,linux/arm64\n' "$app"
  python3 -m liveprobe.application_runner.provision_proofs --build-service "$app" \
    --tag multiarch --oci-output "$OUT/$app.oci.tar"
  python3 scripts/inspect-target-oci.py "$OUT/$app.oci.tar" "$app"
done
