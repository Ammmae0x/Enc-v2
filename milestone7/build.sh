#!/usr/bin/env bash
# Only ship tracked fixture dependencies to the local builder.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp/context/milestone7" "$tmp/config"
git archive HEAD v3 milestone2/src milestone2/Cargo.toml milestone1/contracts.json milestone3/{settings,routes,projections}.json milestone4/{policies.json,worker.py} milestone5/plans.json bot/web bot/utils/{engine_adapters,nsfw_visual_worker,filehost_extractors,pornhub_extractor}.py | tar -x -C "$tmp/context"
cp milestone7/Dockerfile "$tmp/context/milestone7/"
DOCKER_CONFIG="$tmp/config" docker build --platform linux/amd64 -t enc-v3:qualification -f "$tmp/context/milestone7/Dockerfile" "$tmp/context"
