#!/usr/bin/env bash
# Abre o Project Jade com a sonda de chat no login.
# Chamado por ~/.config/autostart/project-jade-chat.desktop.
#
# Usa o keeper (manter-jogo-aberto.sh) quando disponivel: ele cuida do relay,
# update, abertura do jogo, auto-restart e login automatico. Sem o keeper,
# cai no launcher simples (sonda/jogar-com-chat.sh).
#
#   JADE_CHAT_AUTOSTART_DELAY=15 ./autostart.sh   # muda a espera inicial
#   log: ~/.jade-chat/autostart.log
set -u

BASE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
LOG="${JADE_CHAT_AUTOSTART_LOG:-$HOME/.jade-chat/autostart.log}"
DELAY="${JADE_CHAT_AUTOSTART_DELAY:-10}"

mkdir -p "$(dirname "$LOG")"
{
    echo
    echo "=== $(date '+%Y-%m-%d %H:%M:%S') autostart do chat ==="
} >>"$LOG"

# Deixa o painel/compositor e a rede assentarem antes de abrir o jogo.
sleep "$DELAY"

exec >>"$LOG" 2>&1
echo "--- abrindo o Project Jade com a sonda (espera ${DELAY}s) ---"

if [ -x "$BASE/manter-jogo-aberto.sh" ]; then
    echo "--- usando o keeper (relay + update + auto-restart + login) ---"
    "$BASE/manter-jogo-aberto.sh"
    rc=$?
else
    "$BASE/sonda/jogar-com-chat.sh"
    rc=$?
fi

echo "--- keeper/jogo encerrado com codigo $rc em $(date '+%Y-%m-%d %H:%M:%S') ---"

if [ "$rc" -ne 0 ] && command -v notify-send >/dev/null 2>&1; then
    notify-send -a "Project Jade" \
        "Chat: o jogo encerrou com código $rc" \
        "Veja $LOG" 2>/dev/null || true
fi
