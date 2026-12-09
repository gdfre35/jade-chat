#!/usr/bin/env bash
# Abre o Project Jade com a sonda de chat ativa.
#
#   ./jogar-com-chat.sh                  # abre o jogo com a sonda
#   ./jogar-com-chat.sh --attach         # jogo ja aberto: injeta a sonda
#
# A sonda apenas LE o historico de chat que o cliente ja tem na memoria.
set -euo pipefail

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER="${JADE_LAUNCHER:-/home/pc/Downloads/jade-linux/jade}"
INJ="${JADE_INJECTOR:-$HOME/Downloads/jade-mod-som/jade-bosses/injetar_linux}"
CHAT_DIR="${JADE_CHAT_DIR:-$HOME/.jade-chat}"
MSG="${JADE_CHAT_MESSAGES:-$CHAT_DIR/messages.jsonl}"

# Publica as mensagens no relay publico enquanto o jogo estiver aberto.
if [ -x "$BASE/../relay.sh" ] && [ "${JADE_CHAT_SEM_RELAY:-0}" != "1" ]; then
    "$BASE/../relay.sh" start >/dev/null 2>&1 || true
fi

if [ ! -x "$BASE/jade_chat_probe.so" ]; then
    "$BASE/build.sh"
fi

# LD_PRELOAD separa por ':' e espaço; o caminho deste projeto tem espaço.
# Copiamos a sonda para um caminho sem espaços antes de carregar.
mkdir -p "$CHAT_DIR" "$(dirname "$MSG")"
SAFE_LIB="$CHAT_DIR/jade_chat_probe.so"
cp -f "$BASE/jade_chat_probe.so" "$SAFE_LIB"
chmod 755 "$SAFE_LIB"

MODE="play"
ARGS=()
for a in "$@"; do
    case "$a" in
        --attach) MODE="attach" ;;
        *) ARGS+=("$a") ;;
    esac
done

if [ "$MODE" = "attach" ]; then
    if [ ! -x "$INJ" ]; then
        echo "Injetor nao encontrado: $INJ" >&2
        echo "Use ./jogar-com-chat.sh (com o jogo fechado) ou defina JADE_INJECTOR." >&2
        exit 1
    fi
    "$INJ" --lib "$SAFE_LIB" --state "$MSG"
    echo "Sonda injetada. Mensagens: $MSG"
    exit 0
fi

if [ ! -x "$LAUNCHER" ]; then
    echo "Launcher do Project Jade nao encontrado: $LAUNCHER" >&2
    echo "Defina JADE_LAUNCHER=/caminho/do/jade e tente de novo." >&2
    exit 1
fi

# Abrir uma segunda copia com o jogo ja rodando pode derrubar a primeira.
if pgrep -f '^Project Jade MMO\.exe' >/dev/null 2>&1; then
    echo "O jogo ja esta aberto; nao vou abrir outra copia." >&2
    echo "Para anexar a sonda no jogo aberto: $0 --attach" >&2
    exit 1
fi

export JADE_CHAT_MESSAGES="$MSG"
export JADE_LD_PRELOAD="$SAFE_LIB${JADE_LD_PRELOAD:+:$JADE_LD_PRELOAD}"

echo "Abrindo Project Jade com a sonda de chat..."
echo "  sonda:     $SAFE_LIB"
echo "  mensagens: $MSG"

"$LAUNCHER" play "${ARGS[@]}"
