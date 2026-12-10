#!/usr/bin/env bash
# Controla o relay publico do chat em segundo plano.
#
#   ./relay.sh start    # inicia (se ainda nao estiver rodando)
#   ./relay.sh stop     # encerra
#   ./relay.sh status   # mostra o estado
#   ./relay.sh run      # roda em primeiro plano (log no terminal)
#
# O relay le ~/.jade-chat/messages.jsonl e publica um snapshot assinado
# num topico MQTT publico. Nao precisa de conta nem de dependencias.
set -euo pipefail

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CHAT_DIR="${JADE_CHAT_DIR:-$HOME/.jade-chat}"

# Modo contribuidor (opcional): ~/.jade-chat/relay.env com JADE_CHAT_TOPIC e
# JADE_CHAT_KEY. Assim keeper/autostart/jogar-com-chat tambem contribuem.
ENVFILE="${JADE_RELAY_ENV:-$CHAT_DIR/relay.env}"
if [ -f "$ENVFILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENVFILE"
    set +a
fi
CHAT_DIR="${JADE_CHAT_DIR:-$CHAT_DIR}"
PIDFILE="$CHAT_DIR/relay.pid"
LOGFILE="$CHAT_DIR/relay.log"

alive() {
    [ -f "$PIDFILE" ] || return 1
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    # Depois de reiniciar o PC o PID pode ser reaproveitado por outro processo.
    # Confirma que ele ainda e o relay.py antes de considerar o relay vivo.
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q "relay.py"
}

case "${1:-start}" in
    start)
        mkdir -p "$CHAT_DIR"
        if alive; then
            echo "relay ja rodando (pid $(cat "$PIDFILE"))"
            exit 0
        fi
        rm -f "$PIDFILE"
        nohup python3 "$BASE/relay.py" >>"$CHAT_DIR/relay.out" 2>&1 &
        pid=$!
        echo "$pid" >"$PIDFILE"
        sleep 1
        if kill -0 "$pid" 2>/dev/null; then
            echo "relay iniciado (pid $pid)"
            echo "  log: $LOGFILE"
        else
            echo "relay nao iniciou; veja $LOGFILE" >&2
            exit 1
        fi
        ;;
    stop)
        if alive; then
            kill "$(cat "$PIDFILE")" 2>/dev/null || true
            rm -f "$PIDFILE"
            echo "relay encerrado"
        else
            rm -f "$PIDFILE"
            echo "relay nao estava rodando"
        fi
        ;;
    status)
        if alive; then
            echo "relay rodando (pid $(cat "$PIDFILE"))"
            echo "  log: $LOGFILE"
        else
            echo "relay parado"
            exit 1
        fi
        ;;
    run)
        exec python3 "$BASE/relay.py"
        ;;
    *)
        echo "uso: $0 {start|stop|status|run}" >&2
        exit 2
        ;;
esac
