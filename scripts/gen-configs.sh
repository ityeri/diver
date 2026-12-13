#!/usr/bin/env bash
set -euo pipefail

ENDPOINT='https://10.0.0.10:6443'
GEN_DIR='./gen'

mkdir -p "$GEN_DIR"

talosctl gen config diver-cluster "$ENDPOINT" \
    --with-secrets "$GEN_DIR/secrets.yaml" \
    --output-types talosconfig \
    --output-dir "$GEN_DIR" \
    --force

talosctl --talosconfig "$GEN_DIR/talosconfig" config endpoint 10.0.0.10

talosctl --talosconfig "$GEN_DIR/talosconfig" kubeconfig -n 10.0.0.10 "$GEN_DIR/kubeconfig"
