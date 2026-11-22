#!/bin/sh
set -eu
mkdir -p /tmp/home /tmp/home/config /tmp/home/data /tmp/home/cache /tmp/home/state /tmp/home/codex /tmp/home/dotnet
exec "$@"
