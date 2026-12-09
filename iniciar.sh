#!/usr/bin/env bash
# Sobe o servidor local do chat, inicia o relay publico e abre a pagina.
#
#   ./iniciar.sh              # usa ~/.jade-chat
#   ./iniciar.sh --demo       # mensagens de exemplo, sem o jogo
#   ./iniciar.sh --port 9000
#   ./iniciar.sh --sem-relay  # nao publica no relay publico
set -euo pipefail

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PORT="${JADE_CHAT_PORT:-8765}"
URL="http://127.0.0.1:$PORT/"

ARGS=()
RELAY=1
for a in "$@"; do
    case "$a" in
        --sem-relay|--no-relay) RELAY=0 ;;
        *) ARGS+=("$a") ;;
    esac
done

python3 "$BASE/servidor.py" --port "$PORT" "${ARGS[@]}" &
PID=$!
cleanup() { kill "$PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

# Espera o servidor responder antes de abrir o navegador.
for _ in $(seq 1 40); do
    if command -v curl >/dev/null 2>&1 && curl -fsS "$URL/api/health" >/dev/null 2>&1; then
        break
    fi
    sleep 0.1
done

if [ "$RELAY" = 1 ]; then
    if ! "$BASE/relay.sh" start; then
        echo "aviso: o relay publico nao iniciou; o chat local continua funcionando." >&2
    fi
fi

echo
echo "Chat do Project Jade: $URL"
if [ "$RELAY" = 1 ]; then
    echo "Relay publico ativo. Para parar: ./relay.sh stop"
fi
echo "(Ctrl+C encerra o servidor local)"
echo

if command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$URL" >/dev/null 2>&1 || true
elif command -v sensible-browser >/dev/null 2>&1; then
    sensible-browser "$URL" >/dev/null 2>&1 || true
fi

wait "$PID"
