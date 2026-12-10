#!/usr/bin/env bash
# Controla o agregador de sondas do chat em segundo plano.
#
#   ./agregador.sh start [opcoes]   # inicia (se ainda nao estiver rodando)
#   ./agregador.sh stop             # encerra
#   ./agregador.sh status           # mostra o estado
#   ./agregador.sh run [opcoes]     # roda em primeiro plano (log no terminal)
#
# O agregador assina os topicos dos contribuidores, confere as assinaturas,
# remove duplicatas e publica um unico snapshot assinado no topico do site.
set -euo pipefail

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
AGG_DIR="${JADE_AGG_DIR:-$HOME/.jade-chat/agregador}"
PIDFILE="$AGG_DIR/agregador.pid"
OUTFILE="$AGG_DIR/agregador.out"

alive() {
    [ -f "$PIDFILE" ] || return 1
    local pid
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null | grep -q "agregador.py"
}

case "${1:-start}" in
    start)
        shift || true
        mkdir -p "$AGG_DIR"
        if alive; then
            echo "agregador ja rodando (pid $(cat "$PIDFILE"))"
            exit 0
        fi
        rm -f "$PIDFILE"
        nohup python3 "$BASE/agregador.py" "$@" >>"$OUTFILE" 2>&1 &
        pid=$!
        echo "$pid" >"$PIDFILE"
        sleep 1
        if kill -0 "$pid" 2>/dev/null; then
            echo "agregador iniciado (pid $pid)"
            echo "  log: $AGG_DIR/agregador.log"
        else
            echo "agregador nao iniciou; veja $OUTFILE" >&2
            tail -n 20 "$OUTFILE" >&2 || true
            exit 1
        fi
        ;;
    stop)
        if alive; then
            kill "$(cat "$PIDFILE")" 2>/dev/null || true
            rm -f "$PIDFILE"
            echo "agregador encerrado"
        else
            rm -f "$PIDFILE"
            echo "agregador nao estava rodando"
        fi
        ;;
    status)
        if alive; then
            echo "agregador rodando (pid $(cat "$PIDFILE"))"
            echo "  log: $AGG_DIR/agregador.log"
        else
            echo "agregador parado"
            exit 1
        fi
        ;;
    run)
        shift || true
        exec python3 "$BASE/agregador.py" "$@"
        ;;
    *)
        echo "uso: $0 {start|stop|status|run} [opcoes do agregador.py]" >&2
        exit 2
        ;;
esac
