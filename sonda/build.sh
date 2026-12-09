#!/usr/bin/env bash
# Compila a sonda de chat (Linux/Wine).
set -euo pipefail
BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$BASE"

GCC="${CC:-gcc}"

echo "==> sonda: jade_chat_probe.so"
"$GCC" -shared -fPIC -O2 -Wall -Wextra -pthread -o jade_chat_probe.so \
    jade_chat_probe.c -ldl

echo "ok"
