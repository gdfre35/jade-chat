#!/usr/bin/env bash
# Liga este PC como contribuidor do chat do Project Jade.
#
# Em vez de publicar direto no topico do site, esta sonda publica em
#   <base>/contrib/<id>
# e o agregador junta tudo. Assim o site continua no ar mesmo quando um dos
# PCs desliga.
#
# Uso:
#   ./contribuir.sh                 # inicia como contribuidor (id = hostname)
#   ./contribuir.sh start meu-id    # inicia com um id escolhido
#   ./contribuir.sh stop            # encerra
#   ./contribuir.sh status          # mostra o estado
#   ./contribuir.sh run             # roda em primeiro plano
#   ./contribuir.sh key             # mostra a chave publica para cadastrar
#   ./contribuir.sh uninstall       # volta a publicar direto (remove relay.env)
#
# O id vira o nome do contribuidor no agregador. Use letras minusculas,
# numeros, ponto, hifen ou _ (o script ajusta o resto).
set -euo pipefail

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CHAT_DIR="${JADE_CHAT_DIR:-$HOME/.jade-chat}"
ENVFILE="${JADE_RELAY_ENV:-$CHAT_DIR/relay.env}"

# Topico do site (o mesmo que esta no index.html). Daqui sai o prefixo
# <base>/contrib/<id>.
SITE_TOPIC="${JADE_SITE_TOPIC:-jade/chat/f68d2b5dfe9b91346a90cf29/state}"
BASE_TOPIC="${JADE_BASE_TOPIC:-${SITE_TOPIC%/state}}"
BASE_TOPIC="${BASE_TOPIC%/}"

ACTION="start"
ARG_ID=""
case "${1:-}" in
    start|stop|status|run|key|uninstall|direto)
        ACTION="$1"
        ARG_ID="${2:-}"
        ;;
    "")
        ;;
    *)
        ARG_ID="$1"
        ;;
esac

if [ "$ACTION" = "uninstall" ] || [ "$ACTION" = "direto" ]; then
    rm -f "$ENVFILE"
    "$BASE/relay.sh" stop || true
    echo "modo contribuidor desativado ($ENVFILE removido)."
    echo "O relay volta a publicar direto no topico do site quando iniciar."
    exit 0
fi

RAW_ID="${ARG_ID:-${JADE_CONTRIB_ID:-$(hostname -s 2>/dev/null || echo pc)}}"
CONTRIB_ID="$(printf '%s' "$RAW_ID" \
    | tr '[:upper:]' '[:lower:]' \
    | sed 's/[^a-z0-9._-]/-/g' \
    | cut -c1-64)"

export JADE_CHAT_TOPIC="$BASE_TOPIC/contrib/$CONTRIB_ID"
export JADE_CHAT_KEY="${JADE_CHAT_KEY:-$CHAT_DIR/contrib-key.pem}"

if [ "$ACTION" = "key" ]; then
    mkdir -p "$(dirname -- "$JADE_CHAT_KEY")"
    if [ ! -f "$JADE_CHAT_KEY" ]; then
        openssl genrsa -out "$JADE_CHAT_KEY" 2048 2>/dev/null
        chmod 600 "$JADE_CHAT_KEY"
    fi
    echo "contribuidor: $CONTRIB_ID"
    echo "topico: $JADE_CHAT_TOPIC"
    echo "chave: $JADE_CHAT_KEY"
    echo
    echo "Envie esta chave publica para quem administra o agregador:"
    echo "  ./agregador.py --add-key $CONTRIB_ID '<chave abaixo>'"
    echo
    python3 "$BASE/relay.py" --print-key
    exit 0
fi

if [ "$ACTION" = "start" ] || [ "$ACTION" = "run" ]; then
    if [ ! -f "$JADE_CHAT_KEY" ]; then
        mkdir -p "$(dirname -- "$JADE_CHAT_KEY")"
        openssl genrsa -out "$JADE_CHAT_KEY" 2048 2>/dev/null
        chmod 600 "$JADE_CHAT_KEY"
        echo "chave nova criada: $JADE_CHAT_KEY"
        echo "cadastre a chave no agregador: ./contribuir.sh key"
        echo
    fi
    # Grava relay.env para keeper/autostart/jogar-com-chat usarem o mesmo modo.
    mkdir -p "$(dirname -- "$ENVFILE")"
    umask 077
    {
        echo "JADE_CHAT_TOPIC=\"$JADE_CHAT_TOPIC\""
        echo "JADE_CHAT_KEY=\"$JADE_CHAT_KEY\""
    } >"$ENVFILE"
    chmod 600 "$ENVFILE"
    echo "contribuidor: $CONTRIB_ID"
    echo "topico: $JADE_CHAT_TOPIC"
    echo "chave: $JADE_CHAT_KEY"
    echo "config: $ENVFILE (usada pelo keeper e pelo autostart)"
    echo
fi

exec "$BASE/relay.sh" "$ACTION"
