#!/usr/bin/env bash
# Mantem o Project Jade aberto com a sonda de chat ativa.
#
# O que faz:
# - garante o relay publico rodando;
# - antes de abrir o jogo, roda "jade update" (atualiza se houver versao nova);
# - abre o jogo com a sonda de chat (igual ao jogar-com-chat.sh);
# - se o jogo fechar/cair, atualiza (se preciso) e abre de novo;
# - se o jogo ficar sem sessao logada por muito tempo, tenta login automatico.
#
# Uso:
#   ./manter-jogo-aberto.sh
#
# Configuracao (variaveis de ambiente ou ~/.jade-chat/keeper.env):
#   JADE_LAUNCHER             caminho do launcher (padrao: /home/pc/Downloads/jade-linux/jade)
#   JADE_LOGIN_USER           usuario da conta
#   JADE_LOGIN_PASS           senha da conta
#   JADE_KEEPER_UPDATE_MIN    minutos entre checagens de update com jogo aberto (padrao: 10)
#   JADE_KEEPER_LOGIN_AFTER_S segundos sem status "fresh" para tentar login (padrao: 150)
#   JADE_LOGIN_MINIMIZE       auto|always|never: minimiza a janela de novo apos
#                             o login, se ela estava minimizada (padrao: auto)
#   JADE_LOGIN_WAIT_S         segundos aguardando a sonda confirmar a sessao (padrao: 60)
#   JADE_KEEPER_RESTART_S     espera antes de reabrir apos fechar (padrao: 15)
#   JADE_KEEPER_LOG           arquivo de log
#
# O arquivo ~/.jade-chat/keeper.env, se existir, e carregado no inicio.
# Proteja-o: chmod 600 ~/.jade-chat/keeper.env
set -u

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CHAT_DIR="${JADE_CHAT_DIR:-$HOME/.jade-chat}"
MSG="${JADE_CHAT_MESSAGES:-$CHAT_DIR/messages.jsonl}"
STATUS="${JADE_CHAT_STATUS:-$CHAT_DIR/status.json}"
LAUNCHER="${JADE_LAUNCHER:-/home/pc/Downloads/jade-linux/jade}"
LOG="${JADE_KEEPER_LOG:-$CHAT_DIR/keeper.log}"
INPUT_HELPER="$BASE/keeper_input.py"
PROBE_SRC="$BASE/sonda/jade_chat_probe.so"

# Credenciais (podem ser sobrescritas por keeper.env ou ambiente).
JADE_LOGIN_USER="${JADE_LOGIN_USER:-}"
JADE_LOGIN_PASS="${JADE_LOGIN_PASS:-}"
UPDATE_MIN="${JADE_KEEPER_UPDATE_MIN:-10}"
LOGIN_AFTER_S="${JADE_KEEPER_LOGIN_AFTER_S:-150}"
RESTART_S="${JADE_KEEPER_RESTART_S:-15}"
STOP=0

mkdir -p "$CHAT_DIR"
if [ -f "$CHAT_DIR/keeper.env" ]; then
    # shellcheck disable=SC1090
    . "$CHAT_DIR/keeper.env"
fi

log() {
    local line
    line="$(date '+%Y-%m-%d %H:%M:%S') [keeper] $*"
    printf '%s\n' "$line"
    printf '%s\n' "$line" >>"$LOG" 2>/dev/null || true
}

on_stop() {
    STOP=1
    log "sinal recebido, encerrando keeper (o jogo/relay continuam como estiverem)"
}
trap on_stop INT TERM

game_running() {
    pgrep -f '^Project Jade MMO\.exe' >/dev/null 2>&1
}

relay_start() {
    if [ -x "$BASE/relay.sh" ]; then
        "$BASE/relay.sh" start >>"$LOG" 2>&1 || true
    fi
}

status_age_s() {
    python3 - "$STATUS" <<'PY'
import json, os, sys, time
p = sys.argv[1]
try:
    d = json.load(open(p, encoding='utf-8'))
    ts = float(d.get('updated') or 0) / 1000.0
    if ts <= 0:
        print(999999)
    else:
        print(int(max(0, time.time() - ts)))
except Exception:
    print(999999)
PY
}

status_fresh() {
    python3 - "$STATUS" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding='utf-8'))
    print('1' if d.get('fresh') and d.get('player') else '0')
except Exception:
    print('0')
PY
}

status_summary() {
    python3 - "$STATUS" <<'PY'
import json, sys, time
p = sys.argv[1]
try:
    d = json.load(open(p, encoding='utf-8'))
    age = int(max(0, time.time() - float(d.get('updated') or 0)/1000.0))
    fresh = bool(d.get('fresh'))
    player = d.get('player') or ''
    print(f"fresh={fresh} age={age}s player={player!r}")
except Exception:
    print('sem-status')
PY
}

ensure_probe() {
    if [ ! -x "$PROBE_SRC" ]; then
        log "sonda nao encontrada; compilando..."
        (cd "$BASE/sonda" && ./build.sh) >>"$LOG" 2>&1 || {
            log "ERRO: falha ao compilar a sonda"
            return 1
        }
    fi
    mkdir -p "$CHAT_DIR" "$(dirname "$MSG")"
    cp -f "$PROBE_SRC" "$CHAT_DIR/jade_chat_probe.so"
    chmod 755 "$CHAT_DIR/jade_chat_probe.so"
    return 0
}

run_update() {
    if [ ! -x "$LAUNCHER" ]; then
        log "launcher nao encontrado: $LAUNCHER"
        return 1
    fi
    log "verificando/instalando atualizacao do jogo..."
    # "jade update" e idempotente: baixa so quando ha versao nova.
    if "$LAUNCHER" update >>"$LOG" 2>&1; then
        log "verificacao de update concluida"
        return 0
    fi
    log "AVISO: update retornou erro (veja $LOG); vou tentar abrir mesmo assim"
    return 1
}

check_update_available() {
    if [ ! -x "$LAUNCHER" ]; then
        return 1
    fi
    local out
    out="$("$LAUNCHER" update --check 2>&1 || true)"
    printf '%s\n' "$out" >>"$LOG"
    if printf '%s' "$out" | grep -qi "Atualizacao disponivel"; then
        log "update disponivel detectado: $(printf '%s' "$out" | grep -i 'Disponivel\|Atual:' | head -2 | tr '\n' ' ')"
        return 0
    fi
    return 1
}

launch_game() {
    if [ ! -x "$LAUNCHER" ]; then
        log "ERRO: launcher nao encontrado: $LAUNCHER"
        return 1
    fi
    ensure_probe || return 1
    relay_start

    if game_running; then
        log "jogo ja esta aberto; nao vou abrir outra copia"
        return 0
    fi

    export JADE_CHAT_MESSAGES="$MSG"
    export JADE_CHAT_STATUS="$STATUS"
    local probe="$CHAT_DIR/jade_chat_probe.so"
    case ":${JADE_LD_PRELOAD:-}:" in
        *":$probe:"*) ;;
        *) export JADE_LD_PRELOAD="$probe${JADE_LD_PRELOAD:+:$JADE_LD_PRELOAD}" ;;
    esac

    log "abrindo Project Jade com a sonda de chat..."
    "$LAUNCHER" play >>"$LOG" 2>&1 &
    GAME_PID=$!
    log "launcher iniciado (pid $GAME_PID)"
    return 0
}

attempt_login() {
    local mode="$1"
    if [ ! -f "$INPUT_HELPER" ]; then
        log "helper de input nao encontrado: $INPUT_HELPER"
        return 1
    fi
    if [ "$(status_fresh)" = "1" ]; then
        log "login ignorado: status ja esta fresco"
        return 0
    fi
    if ! game_running; then
        log "login ignorado: jogo nao esta rodando"
        return 1
    fi
    log "tentando login automatico (modo=$mode, $(status_summary))"
    # O helper restaura a janela se estiver minimizada e, apos entrar no
    # personagem, minimiza de novo (JADE_LOGIN_MINIMIZE=auto).
    DISPLAY="${DISPLAY:-:0}" \
    JADE_LOGIN_USER="$JADE_LOGIN_USER" \
    JADE_LOGIN_PASS="$JADE_LOGIN_PASS" \
    JADE_LOGIN_MODE="$mode" \
    JADE_LOGIN_MINIMIZE="${JADE_LOGIN_MINIMIZE:-auto}" \
    JADE_LOGIN_WAIT_S="${JADE_LOGIN_WAIT_S:-60}" \
    JADE_CHAT_STATUS="$STATUS" \
    python3 "$INPUT_HELPER" login >>"$LOG" 2>&1 || {
        log "helper de login retornou erro"
        return 1
    }
    log "login concluido (helper retornou sucesso)"
    return 0
}

wait_with_checks() {
    local seconds="$1"
    local i=0
    while [ "$i" -lt "$seconds" ]; do
        [ "$STOP" = "1" ] && return 1
        sleep 1
        i=$((i + 1))
    done
    return 0
}

log "=== keeper iniciado ==="
log "launcher=$LAUNCHER"
log "mensagens=$MSG"
log "status=$STATUS"
log "usuario=$JADE_LOGIN_USER (senha configurada: $([ -n "$JADE_LOGIN_PASS" ] && echo sim || echo nao))"
log "update a cada ${UPDATE_MIN}min | login apos ${LOGIN_AFTER_S}s sem status fresh | reinicio em ${RESTART_S}s"

LAST_UPDATE_CHECK=0
LAST_LOGIN_ATTEMPT=0
LAST_LAUNCH=0
GAME_PID=""

# Se o jogo ja esta aberto quando o keeper inicia, nao tenta login imediatamente.
if game_running; then
    LAST_LAUNCH=$(date +%s)
    log "jogo ja estava aberto ao iniciar o keeper"
fi

while [ "$STOP" != "1" ]; do
    relay_start

    NOW=$(date +%s)

    if ! game_running; then
        # Jogo fechou ou ainda nao abriu.
        if [ -n "$GAME_PID" ]; then
            log "jogo encerrou (launcher pid $GAME_PID). $(status_summary)"
            GAME_PID=""
        fi

        # Atualiza antes de reabrir (tambem cobre o caso de update pendente).
        run_update || true
        LAST_UPDATE_CHECK=$NOW

        [ "$STOP" = "1" ] && break
        log "aguardando ${RESTART_S}s antes de reabrir..."
        wait_with_checks "$RESTART_S" || break
        [ "$STOP" = "1" ] && break

        launch_game || {
            log "falha ao abrir o jogo; tentando de novo em ${RESTART_S}s"
            wait_with_checks "$RESTART_S" || break
            continue
        }
        LAST_LAUNCH=$NOW
        LAST_LOGIN_ATTEMPT=0

        # Espera a janela/processo aparecer.
        wait_with_checks 20 || break
    fi

    # Jogo rodando: checa update periodicamente (nao interrompe sessao ativa).
    if [ $((NOW - LAST_UPDATE_CHECK)) -ge $((UPDATE_MIN * 60)) ]; then
        if check_update_available; then
            log "ha update disponivel; ele sera aplicado quando o jogo fechar/reiniciar"
        fi
        LAST_UPDATE_CHECK=$NOW
    fi

    # Login automatico: so quando o status nao esta fresco por tempo suficiente.
    if game_running; then
        FRESH="$(status_fresh)"
        AGE="$(status_age_s)"
        SINCE_LAUNCH=$((NOW - LAST_LAUNCH))
        SINCE_LOGIN=$((NOW - LAST_LOGIN_ATTEMPT))

        if [ "$FRESH" = "1" ]; then
            LAST_LOGIN_ATTEMPT=0
        else
            # Da um tempo apos o lancamento para carregar/login manual.
            if [ "$SINCE_LAUNCH" -ge "$LOGIN_AFTER_S" ] && [ "$SINCE_LOGIN" -ge 90 ]; then
                # Primeiro tenta Enter/Esc (seguro para senha lembrada/dialogo).
                # Se a senha estiver configurada, o modo auto tambem faz o full.
                attempt_login "auto" || true
                LAST_LOGIN_ATTEMPT=$NOW

                # Confirma depois de um tempo.
                wait_with_checks 25 || break
                if game_running && [ "$(status_fresh)" != "1" ]; then
                    log "ainda sem sessao apos tentativa de login ($(status_summary))"
                    # Uma tentativa extra gentil (dialogo de reconexao/desconexao).
                    if [ $(( $(date +%s) - LAST_LOGIN_ATTEMPT )) -ge 60 ]; then
                        attempt_login "gentle" || true
                        LAST_LOGIN_ATTEMPT=$(date +%s)
                    fi
                else
                    log "sessao detectada apos login ($(status_summary))"
                fi
            else
                # Log leve de diagnostico ocasional.
                if [ $((NOW % 60)) -lt 5 ]; then
                    log "jogo aberto, aguardando sessao ($(status_summary), launch+${SINCE_LAUNCH}s)"
                fi
            fi
        fi
    fi

    wait_with_checks 10 || break
done

log "=== keeper encerrado ==="
