#!/usr/bin/env python3
"""Injeta teclas/mouse no X11 (XWayland/Wine) para o keeper do Project Jade.

Uso:
    python3 keeper_input.py status
    python3 keeper_input.py enter
    python3 keeper_input.py login
    python3 keeper_input.py restore
    python3 keeper_input.py minimize

Comandos:
    status    Mostra a janela do jogo encontrada (e se esta minimizada).
    enter     Restaura/foca a janela, envia Enter e minimiza de volta se
              ela estava minimizada.
    login     Restaura/foca a janela, faz login, seleciona o personagem,
              entra no jogo e minimiza de volta se ela estava minimizada.
    restore   Restaura e foca a janela do jogo.
    minimize  Minimiza a janela do jogo.

Env (login):
    JADE_LOGIN_USER      usuario da conta
    JADE_LOGIN_PASS      senha (obrigatoria para digitar senha)
    JADE_LOGIN_MODE      gentle|full|auto (padrao: auto)
    JADE_LOGIN_WAIT_S    segundos aguardando a sessao confirmar (padrao: 60)
    JADE_LOGIN_MINIMIZE  auto|always|never (padrao: auto = volta a minimizar
                         se a janela estava minimizada antes do login)
    JADE_CHAT_STATUS     caminho do status.json da sonda

Retorna 0 em sucesso, 1 em falha.
"""
from __future__ import annotations

import json
import os
import sys
import time

from Xlib import display, X, XK
from Xlib.protocol.event import ClientMessage

# Valores ICCCM de WM_STATE / WM_CHANGE_STATE.
NORMAL_STATE = 1
ICONIC_STATE = 3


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


def _atom(d, name: str) -> int:
    return int(d.intern_atom(name))


def _prop_atoms(d, w, name: str) -> list[int]:
    try:
        p = w.get_full_property(_atom(d, name), 0)
        if p is None or p.value is None:
            return []
        return [int(x) for x in p.value]
    except Exception:
        return []


def window_state(d, wid: int) -> dict:
    """Estado atual da janela (visivel, minimizada/icone, escondida)."""
    try:
        w = d.create_resource_object("window", wid)
        attrs = w.get_attributes()
    except Exception:
        return {"viewable": False, "map_state": 0, "hidden": True,
                "minimized_state": True, "states": []}

    states = _prop_atoms(d, w, "_NET_WM_STATE")
    names = []
    for a in states:
        try:
            names.append(d.get_atom_name(a))
        except Exception:
            pass

    wm_state = None
    try:
        p = w.get_full_property(_atom(d, "WM_STATE"), 0)
        if p is not None and len(p.value) >= 1:
            wm_state = int(p.value[0])
    except Exception:
        pass

    return {
        "viewable": attrs.map_state == X.IsViewable,
        "map_state": int(attrs.map_state),
        "hidden": "_NET_WM_STATE_HIDDEN" in names,
        "minimized_state": wm_state == ICONIC_STATE,
        "states": names,
    }


def is_minimized(d, wid: int) -> bool:
    st = window_state(d, wid)
    return (not st["viewable"]) or st["hidden"] or st["minimized_state"]


def _send_client_message(d, wid: int, client_type: str, values: list[int]) -> None:
    """Envia um ClientMessage (formato 32) para o WM via janela raiz."""
    w = d.create_resource_object("window", wid)
    root = d.screen().root
    data = (list(values) + [0, 0, 0, 0, 0])[:5]
    ev = ClientMessage(
        window=w,
        client_type=_atom(d, client_type),
        format=32,
        data=(32, data),
    )
    root.send_event(
        ev,
        event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask,
    )
    d.flush()


def restore_window(d, wid: int, timeout: float = 4.0) -> bool:
    """Tira a janela do minimizado e espera ela ficar visivel de novo."""
    try:
        w = d.create_resource_object("window", wid)
    except Exception:
        return False

    if not is_minimized(d, wid):
        return True

    # ICCCM: mapear uma janela icone a deiconifica. _NET_ACTIVE_WINDOW
    # (fonte 2 = "pager") faz o WM restaurar/focar sem focus-stealing.
    for _ in range(4):
        try:
            w.map()
            d.sync()
        except Exception:
            pass
        try:
            _send_client_message(d, wid, "WM_CHANGE_STATE",
                                 [NORMAL_STATE, 0, 0, 0, 0])
            _send_client_message(d, wid, "_NET_ACTIVE_WINDOW",
                                 [2, X.CurrentTime, 0, 0, 0])
            w.configure(stack_mode=X.Above)
            d.sync()
        except Exception:
            pass

        deadline = time.time() + max(0.4, timeout / 4.0)
        while time.time() < deadline:
            time.sleep(0.15)
            if not is_minimized(d, wid):
                return True
    return not is_minimized(d, wid)


def minimize_window(d, wid: int, timeout: float = 2.5) -> bool:
    """Minimiza (icone) a janela do jogo."""
    try:
        w = d.create_resource_object("window", wid)
    except Exception:
        return False

    if is_minimized(d, wid):
        return True

    try:
        _send_client_message(d, wid, "WM_CHANGE_STATE",
                             [ICONIC_STATE, 0, 0, 0, 0])
        d.sync()
    except Exception:
        pass

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.15)
        if is_minimized(d, wid):
            return True

    # Fallback: se o WM ignorou o pedido de icone, desmapeia a janela
    # (o restore_window mapeia de volta).
    try:
        w.unmap()
        d.sync()
    except Exception:
        return False

    deadline = time.time() + 1.0
    while time.time() < deadline:
        time.sleep(0.1)
        if is_minimized(d, wid):
            return True
    return False


def focus_window(d, wid: int) -> bool:
    """Restaura (se preciso) e foca a janela do jogo."""
    restore_window(d, wid)
    try:
        _send_client_message(d, wid, "_NET_ACTIVE_WINDOW",
                             [2, X.CurrentTime, 0, 0, 0])
        w = d.create_resource_object("window", wid)
        d.set_input_focus(w, X.RevertToParent, X.CurrentTime)
        w.configure(stack_mode=X.Above)
        d.sync()
        time.sleep(0.1)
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


def _abs_point(d, w, x: int, y: int) -> tuple[int, int]:
    """Converte um ponto relativo a janela para coordenadas da tela."""
    try:
        r = d.screen().root.translate_coords(w, max(0, int(x)), max(0, int(y)))
        return int(r.x), int(r.y)
    except Exception:
        try:
            g = w.get_geometry()
            return int(g.x + x), int(g.y + y)
        except Exception:
            return int(x), int(y)


def _click_at(d, wid: int, x: int, y: int) -> bool:
    try:
        w = d.create_resource_object("window", wid)
        ax, ay = _abs_point(d, w, x, y)
        root = d.screen().root
        d.xtest_fake_input(X.MotionNotify, 0, root=root, x=ax, y=ay)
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


def click_center(d, wid: int) -> bool:
    try:
        w = d.create_resource_object("window", wid)
        g = w.get_geometry()
        x = max(10, int(g.width * 0.5))
        y = max(10, int(g.height * 0.62))
        return _click_at(d, wid, x, y)
    except Exception:
        return False


def cmd_status() -> int:
    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        print("window=None")
        return 1
    w = d.create_resource_object("window", wid)
    st = window_state(d, wid)
    print(
        f"window={hex(wid)} name={_win_name(w)!r} "
        f"viewable={st['viewable']} minimized={is_minimized(d, wid)} "
        f"states={st['states']}"
    )
    return 0


def cmd_enter() -> int:
    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        _log("keeper_input: janela do jogo nao encontrada")
        return 1
    was_min = is_minimized(d, wid)
    if was_min and not restore_window(d, wid):
        _log("keeper_input: nao consegui restaurar a janela")
        return 1
    focus_window(d, wid)
    time.sleep(0.5)
    k = int(d.keysym_to_keycode(XK.XK_Return))
    key_tap(d, k)
    if was_min:
        time.sleep(0.5)
        minimize_window(d, wid)
    return 0


def click_point(d, wid: int, rx: float, ry: float) -> bool:
    """Clica num ponto relativo da janela (0.0..1.0), em coordenadas da tela."""
    try:
        w = d.create_resource_object("window", wid)
        g = w.get_geometry()
        x = max(10, min(int(g.width * rx), int(g.width) - 10))
        y = max(10, min(int(g.height * ry), int(g.height) - 10))
        return _click_at(d, wid, x, y)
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


def _status_path() -> str:
    return (
        os.environ.get("JADE_CHAT_STATUS")
        or os.path.join(os.path.expanduser("~"), ".jade-chat", "status.json")
    )


def _status_info() -> dict:
    try:
        with open(_status_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _status_usable(max_age: float = 120.0) -> bool:
    """A sonda esta viva? (mesmo que ainda sem sessao logada)"""
    d = _status_info()
    try:
        ts = float(d.get("updated") or 0) / 1000.0
    except Exception:
        return False
    return ts > 0 and (time.time() - ts) <= max_age


def _status_fresh(max_age: float = 15.0) -> bool:
    d = _status_info()
    try:
        ts = float(d.get("updated") or 0) / 1000.0
    except Exception:
        return False
    return bool(d.get("fresh")) and bool(d.get("player")) and (
        time.time() - ts
    ) <= max_age


def _wait_fresh(timeout: float) -> bool:
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        if _status_fresh():
            return True
        time.sleep(0.5)
    return False


def cmd_login() -> int:
    user = os.environ.get("JADE_LOGIN_USER", "")
    password = os.environ.get("JADE_LOGIN_PASS", "")
    mode = os.environ.get("JADE_LOGIN_MODE", "auto").strip().lower()
    min_mode = os.environ.get("JADE_LOGIN_MINIMIZE", "auto").strip().lower()
    try:
        wait_s = float(os.environ.get("JADE_LOGIN_WAIT_S", "60"))
    except Exception:
        wait_s = 60.0

    # Seguranca: se a sessao ja esta ativa, nao manda teclas/cliques no jogo.
    if mode in ("auto", "gentle") and _status_fresh():
        _log("keeper_input: sessao ja esta ativa; login ignorado")
        return 0

    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        _log("keeper_input: janela do jogo nao encontrada")
        return 1

    was_min = is_minimized(d, wid)
    if was_min:
        _log("keeper_input: janela minimizada; restaurando para o login")
        if not restore_window(d, wid):
            _log("keeper_input: nao consegui restaurar a janela; abortando")
            return 1
    focus_window(d, wid)
    # Deixa o jogo redesenhar a tela antes dos cliques/teclas.
    time.sleep(0.8)

    probe_ok = _status_usable()

    if mode in ("gentle", "auto"):
        _log("keeper_input: tentativa gentil (Enter/Esc)")
        _gentle_login(d, wid)

    if mode == "full" or (mode == "auto" and password):
        # Pequena pausa para o jogo reagir a tentativa gentil.
        if mode == "auto":
            time.sleep(2.0)
        if not password:
            _log("keeper_input: JADE_LOGIN_PASS vazio; modo full indisponivel")
            result = 1
        else:
            _log("keeper_input: tentativa de login com credenciais configuradas")
            result = 0 if _full_login(d, wid, user, password) else 1
    else:
        result = 0

    # Confirma a sessao (sonda) antes de minimizar de volta.
    if probe_ok:
        confirmed = _wait_fresh(wait_s)
    else:
        # Sem sonda ativa: espera um tempo fixo para o personagem carregar.
        _log("keeper_input: sonda sem status recente; aguardando tempo fixo")
        time.sleep(12.0)
        confirmed = True

    should_min = min_mode == "always" or (min_mode == "auto" and was_min)
    if should_min and confirmed:
        # Deixa a transicao de entrada no mundo terminar antes de minimizar.
        time.sleep(1.5)
        if minimize_window(d, wid):
            _log("keeper_input: login concluido; janela minimizada novamente")
        else:
            _log("keeper_input: aviso: nao consegui minimizar a janela")
    elif should_min:
        _log("keeper_input: sem confirmacao de sessao; mantendo a janela aberta")
        return 1

    return 0 if confirmed and result == 0 else 1


def cmd_restore() -> int:
    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        _log("keeper_input: janela do jogo nao encontrada")
        return 1
    if not restore_window(d, wid):
        _log("keeper_input: nao consegui restaurar a janela")
        return 1
    focus_window(d, wid)
    return 0


def cmd_minimize() -> int:
    d = _connect()
    wid = find_game_window(d)
    if wid is None:
        _log("keeper_input: janela do jogo nao encontrada")
        return 1
    if not minimize_window(d, wid):
        _log("keeper_input: nao consegui minimizar a janela")
        return 1
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(
            "uso: keeper_input.py {status|enter|login|restore|minimize}",
            file=sys.stderr,
        )
        return 2
    cmd = argv[1]
    if cmd == "status":
        return cmd_status()
    if cmd == "enter":
        return cmd_enter()
    if cmd == "login":
        return cmd_login()
    if cmd == "restore":
        return cmd_restore()
    if cmd == "minimize":
        return cmd_minimize()
    print("comando desconhecido", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
