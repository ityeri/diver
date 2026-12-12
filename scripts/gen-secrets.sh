#!/usr/bin/env bash
mkdir -p ./gen/
sops -d secrets.sops.yaml > ./gen/secrets.yaml
