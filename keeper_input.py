#!/usr/bin/env python3
"""Injeta teclas/mouse no X11 (XWayland/Wine) para o keeper do Project Jade.

Uso:
    python3 keeper_input.py status
    python3 keeper_input.py enter
    python3 keeper_input.py login

Comandos:
    status  Mostra a janela do jogo encontrada.
    enter   Foca a janela do jogo e envia Enter.
    login   Faz tentativa de login (usuario/senha via env).

Env (login):
    JADE_LOGIN_USER  usuario da conta
    JADE_LOGIN_PASS  senha (obrigatoria para digitar senha)
    JADE_LOGIN_MODE  gentle|full|auto (padrao: auto)

Retorna 0 em sucesso, 1 em falha.
"""
from __future__ import annotations

import os
import sys
import time

from Xlib import display, X, XK
from Xlib.protocol.event import ClientMessage


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _win_name(w) -> str:
    try:
        n = w.get_wm_name()
        if isinstance(n, bytes):
            n = n.decode("utf-8", "replace")
        return n or ""
    except Exception:
        return ""


def _connect():
    dpy_name = os.environ.get("DISPLAY") or ":0"
    return display.Display(dpy_name)


def find_game_window(d):
    root = d.screen().root
    prop = root.get_full_property(int(d.intern_atom("_NET_CLIENT_LIST")), 0)
    if prop is None or prop.value is None:
        return None
    best = None
    best_len = -1
    for wid in [int(x) for x in prop.value]:
        try:
            w = d.create_resource_object("window", wid)
            n = _win_name(w)
        except Exception:
            continue
        if "project jade" in n.lower() and len(n) > best_len:
            best = wid
            best_len = len(n)
    return best


def focus_window(d, wid: int) -> bool:
    try:
        root = d.screen().root
        cm = ClientMessage()
        cm.type = 33  # _NET_ACTIVE_WINDOW
        cm.format = 32
        cm.data.l = [int(wid)]
        ev = cm.create(d, window=root)
        d.send_event(root, ev, False)
        d.sync()
        time.sleep(0.08)
    except Exception:
        pass
    try:
        w = d.create_resource_object("window", wid)
        d.set_input_focus(w, 2, 0)
        d.sync()
        time.sleep(0.08)
        return True
    except Exception:
        return False


def _fake(d, ev_type: int, detail: int) -> None:
    d.xtest_fake_input(int(ev_type), int(detail))
    d.sync()


def key_tap(d, keycode: int, hold: float = 0.03) -> None:
    _fake(d, X.KeyPress, keycode)
    time.sleep(hold)
    _fake(d, X.KeyRelease, keycode)
    time.sleep(0.02)


def key_with_shift(d, keycode: int, shifted: bool, hold: float = 0.03) -> None:
    shift = int(d.keysym_to_keycode(XK.XK_Shift_L))
    if shifted:
        _fake(d, X.KeyPress, shift)
        time.sleep(0.01)
    key_tap(d, keycode, hold)
    if shifted:
        _fake(d, X.KeyRelease, shift)
        time.sleep(0.01)


def char_to_key(d, ch: str):
    ks = int(XK.string_to_keysym(ch))
    if ks <= 0:
        ks = ord(ch)
    codes = list(d.keysym_to_keycodes(ks))
    if not codes:
        return None
    # Prefer level 0, then level 1.
    for kc, level in codes:
        if level in (0, 2):
            return int(kc), False
    kc, level = codes[0]
    return int(kc), level in (1, 3)


def type_text(d, text: str) -> int:
    sent = 0
    for ch in text:
        if ch == "\n":
            k = int(d.keysym_to_keycode(XK.XK_Return))
            key_tap(d, k)
            sent += 1
            continue
        if ch == "\t":
            k = int(d.keysym_to_keycode(XK.XK_Tab))
            key_tap(d, k)
            sent += 1
            continue
        mapped = char_to_key(d, ch)
        if not mapped:
            _log(f"keeper_input: sem mapeamento para caractere {repr(ch)}")
            continue
        kc, shifted = mapped
        key_with_shift(d, kc, shifted, hold=0.02)
        sent += 1
        time.sleep(0.015)
    return sent


def click_center(d, wid: int) -> bool:
    try:
        w = d.create_resource_object("window", wid)
        g = w.get_geometry()
        x = max(10, int(g.width * 0.5))
        y = max(10, int(g.height * 0.62))
        root = d.screen().root
        # move + click
        d.xtest_fake_input(X.MotionNotify, 0, root=root, x=x, y=y)
        d.sync()
        time.sleep(0.05)
        _fake(d, X.ButtonPress, 1)
        time.sleep(0.04)
        _fake(d, X.ButtonRelease, 1)
        d.sync()
        time.sleep(0.05)
        return True
    except Exception:
        return False


def cmd_status() -> int:
    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        print("window=None")
        return 1
    w = d.create_resource_object("window", wid)
    print(f"window={hex(wid)} name={_win_name(w)!r}")
    return 0


def cmd_enter() -> int:
    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        _log("keeper_input: janela do jogo nao encontrada")
        return 1
    focus_window(d, wid)
    k = int(d.keysym_to_keycode(XK.XK_Return))
    key_tap(d, k)
    return 0


def click_point(d, wid: int, rx: float, ry: float) -> bool:
    """Clica num ponto relativo da janela (0.0..1.0)."""
    try:
        w = d.create_resource_object("window", wid)
        g = w.get_geometry()
        x = max(10, min(int(g.width * rx), int(g.width) - 10))
        y = max(10, min(int(g.height * ry), int(g.height) - 10))
        root = d.screen().root
        d.xtest_fake_input(X.MotionNotify, 0, root=root, x=x, y=y)
        d.sync()
        time.sleep(0.05)
        _fake(d, X.ButtonPress, 1)
        time.sleep(0.04)
        _fake(d, X.ButtonRelease, 1)
        d.sync()
        time.sleep(0.05)
        return True
    except Exception:
        return False


def _select_character(d, wid: int) -> None:
    """Tenta selecionar personagem apos login (tela de selecao)."""
    focus_window(d, wid)
    time.sleep(0.5)

    # O personagem fica na esquerda da tela: clicar nele primeiro.
    for ry in (0.50, 0.45, 0.55, 0.40, 0.60):
        click_point(d, wid, 0.22, ry)
        time.sleep(0.35)
        click_point(d, wid, 0.28, ry)
        time.sleep(0.25)

    # Confirmar entrada (botao/Enter).
    key_tap(d, int(d.keysym_to_keycode(XK.XK_Return)), 0.04)
    time.sleep(0.8)
    click_point(d, wid, 0.50, 0.78)
    time.sleep(0.3)
    key_tap(d, int(d.keysym_to_keycode(XK.XK_Return)), 0.04)
    time.sleep(0.6)
    key_tap(d, int(d.keysym_to_keycode(XK.XK_Return)), 0.04)


def _gentle_login(d, wid: int) -> None:
    # Tenta destravar dialogs comuns sem digitar senha.
    focus_window(d, wid)
    for _ in range(2):
        key_tap(d, int(d.keysym_to_keycode(XK.XK_Escape)), 0.03)
        time.sleep(0.2)
    click_center(d, wid)
    time.sleep(0.3)
    key_tap(d, int(d.keysym_to_keycode(XK.XK_Return)), 0.04)
    time.sleep(0.4)
    # Se ja estiver na selecao de personagem, tenta entrar.
    _select_character(d, wid)


def _full_login(d, wid: int, user: str, password: str) -> bool:
    focus_window(d, wid)
    click_center(d, wid)
    time.sleep(0.4)

    # Limpa e digita usuario.
    key_tap(d, int(d.keysym_to_keycode(XK.XK_Tab)), 0.03)  # garante foco em campo
    time.sleep(0.1)
    # Seleciona tudo no campo atual e substitui pelo usuario.
    ctrl = int(d.keysym_to_keycode(XK.XK_Control_L))
    akey = int(d.keysym_to_keycode(XK.XK_a))
    _fake(d, X.KeyPress, ctrl)
    time.sleep(0.02)
    key_tap(d, akey, 0.02)
    _fake(d, X.KeyRelease, ctrl)
    time.sleep(0.05)
    typed = type_text(d, user)
    time.sleep(0.2)

    # Vai para senha.
    key_tap(d, int(d.keysym_to_keycode(XK.XK_Tab)), 0.03)
    time.sleep(0.2)
    _fake(d, X.KeyPress, ctrl)
    time.sleep(0.02)
    key_tap(d, akey, 0.02)
    _fake(d, X.KeyRelease, ctrl)
    time.sleep(0.05)
    typed += type_text(d, password)
    time.sleep(0.2)

    key_tap(d, int(d.keysym_to_keycode(XK.XK_Return)), 0.04)
    time.sleep(2.0)
    # Apos login, normalmente vem a selecao de personagem.
    _select_character(d, wid)
    return typed > 0


def cmd_login() -> int:
    user = os.environ.get("JADE_LOGIN_USER", "")
    password = os.environ.get("JADE_LOGIN_PASS", "")
    mode = os.environ.get("JADE_LOGIN_MODE", "auto").strip().lower()

    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        _log("keeper_input: janela do jogo nao encontrada")
        return 1

    if mode in ("gentle", "auto"):
        _log("keeper_input: tentativa gentil (Enter/Esc)")
        _gentle_login(d, wid)

    if mode == "full" or (mode == "auto" and password):
        # Pequena pausa para o jogo reagir a tentativa gentil.
        if mode == "auto":
            time.sleep(2.0)
        _log("keeper_input: tentativa de login com credenciais configuradas")
        if not password:
            _log("keeper_input: JADE_LOGIN_PASS vazio; modo full indisponivel")
            return 1
        ok = _full_login(d, wid, user, password)
        return 0 if ok else 1

    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("uso: keeper_input.py {status|enter|login}", file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "status":
        return cmd_status()
    if cmd == "enter":
        return cmd_enter()
    if cmd == "login":
        return cmd_login()
    print("comando desconhecido", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
