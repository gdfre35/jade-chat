#!/usr/bin/env python3
"""
Servidor local do chat do Project Jade.

Le o arquivo NDJSON gravado pela sonda (jade_chat_probe.so) e serve uma
pagina + uma API JSON simples. Nao acessa a internet e nao fala com o
servidor do jogo.

Uso:
    ./servidor.py                 # http://127.0.0.1:8765/
    ./servidor.py --port 9000
    ./servidor.py --demo          # dados de exemplo, sem o jogo
"""

from __future__ import annotations

import argparse
import json
import os
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(BASE, "index.html")

CHAT_DIR = os.environ.get("JADE_CHAT_DIR", os.path.expanduser("~/.jade-chat"))
MSG_PATH = os.environ.get("JADE_CHAT_MESSAGES", os.path.join(CHAT_DIR, "messages.jsonl"))
STATUS_PATH = os.environ.get("JADE_CHAT_STATUS", os.path.join(CHAT_DIR, "status.json"))

DEFAULT_LIMIT = 300
MAX_LIMIT = 2000

_cache_lock = threading.Lock()
_cache = {
    "sig": None,
    "items": [],
    "rot_sig": None,
    "main_off": 0,
}


def _parse_line(raw: bytes | str) -> dict | None:
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _read_jsonl(path: str) -> list[dict]:
    items: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                obj = _parse_line(raw)
                if obj is not None:
                    items.append(obj)
    except (FileNotFoundError, OSError):
        pass
    return items


def _read_jsonl_from(path: str, offset: int) -> tuple[list[dict], int]:
    """Le apenas linhas completas a partir de offset. Devolve (itens, novo offset)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
    except (FileNotFoundError, OSError):
        return [], offset
    cut = data.rfind(b"\n")
    if cut < 0:
        return [], offset
    chunk = data[: cut + 1]
    items: list[dict] = []
    for raw in chunk.splitlines():
        if not raw.strip():
            continue
        obj = _parse_line(raw)
        if obj is not None:
            items.append(obj)
    return items, offset + len(chunk)


def _file_sig(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (path, st.st_size, st.st_mtime_ns)
    except OSError:
        return (path, 0, 0)


def load_items() -> list[dict]:
    """Le .1 (rotacionado) + o arquivo atual.

    No caso comum (arquivo so cresce) le apenas o trecho novo. Se o arquivo
    rotacionou ou diminuiu, recarrega tudo e reatribui os IDs.
    """
    rot_sig = _file_sig(MSG_PATH + ".1")
    main_sig = _file_sig(MSG_PATH)

    with _cache_lock:
        need_full = (
            _cache["sig"] is None
            or rot_sig != _cache["rot_sig"]
            or main_sig[1] < _cache["main_off"]
        )
        if need_full:
            items: list[dict] = []
            for path in (MSG_PATH + ".1", MSG_PATH):
                items.extend(_read_jsonl(path))
            for i, obj in enumerate(items):
                obj["id"] = i + 1
            _cache["items"] = items
            _cache["rot_sig"] = rot_sig
            _cache["main_off"] = main_sig[1]
            _cache["sig"] = (rot_sig, main_sig)
            return items

        if main_sig[1] > _cache["main_off"]:
            new_items, new_off = _read_jsonl_from(MSG_PATH, _cache["main_off"])
            n = len(_cache["items"])
            for obj in new_items:
                n += 1
                obj["id"] = n
                _cache["items"].append(obj)
            _cache["main_off"] = new_off
            _cache["sig"] = (rot_sig, main_sig)

        return _cache["items"]


def load_status() -> dict:
    try:
        with open(STATUS_PATH, "r", encoding="utf-8", errors="replace") as fh:
            status = json.load(fh)
        if not isinstance(status, dict):
            status = {}
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        status = {}

    now = time.time() * 1000.0
    updated = status.get("updated")
    if isinstance(updated, (int, float)) and updated > 0:
        age = max(0, int(now - updated))
        status["age_ms"] = age
        # A sonda grava a cada ~200 ms; 4 s sem atualizar = jogo fechado.
        status["fresh"] = age < 4000
    else:
        status["age_ms"] = None
        status["fresh"] = False
    status.setdefault("ok", False)
    status.setdefault("player", "")
    return status


class Handler(BaseHTTPRequestHandler):
    server_version = "JadeChat/1.0"

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: dict, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            try:
                with open(INDEX, "rb") as fh:
                    body = fh.read()
            except OSError:
                self._send(500, b"index.html nao encontrado", "text/plain; charset=utf-8")
                return
            self._send(200, body, "text/html; charset=utf-8")
            return

        if path == "/api/messages":
            try:
                since = int(query.get("since", ["0"])[0])
            except ValueError:
                since = 0
            try:
                limit = int(query.get("limit", [str(DEFAULT_LIMIT)])[0])
            except ValueError:
                limit = DEFAULT_LIMIT
            limit = max(1, min(MAX_LIMIT, limit))

            items = load_items()
            last = items[-1]["id"] if items else 0
            reset = False

            if since <= 0:
                window = items[-limit:]
            elif since > last:
                # Arquivo rotacionado/reiniciado: recarrega a janela final.
                reset = True
                window = items[-limit:]
            else:
                window = [o for o in items if o["id"] > since][-limit:]

            self._json({
                "ok": True,
                "now": int(time.time() * 1000),
                "since": since,
                "last": last,
                "reset": reset,
                "messages": window,
                "status": load_status(),
            })
            return

        if path == "/api/status":
            items = load_items()
            last = items[-1]["id"] if items else 0
            self._json({"ok": True, "status": load_status(), "last": last})
            return

        if path == "/api/health":
            self._json({"ok": True, "messages": len(load_items())})
            return

        self._send(404, b"nao encontrado", "text/plain; charset=utf-8")

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)


def _demo_payload() -> dict:
    now = int(time.time() * 1000)
    return {
        "t": now,
        "s": 1,
        "h": 0,
        "text": random.choice([
            "[Global] Parker: alguem sabe onde dropa o Infested Bear?",
            "[Global] Anjek: Ironhold Outskirts, perto da ponte",
            "[Party] BieNoia: vou puxar o boss, espera",
            "[Global] Vazio: vendo Skeleton remnant, 210 cada",
            "[Whisper] CoroteAzul -> voce: chega mais no sewers",
            "Voce recebeu 1 Online Point.",
            "[Global] Gutts: bom drop!",
        ]),
    }


def start_demo_writer(interval: float = 2.5) -> None:
    os.makedirs(os.path.dirname(MSG_PATH), exist_ok=True)
    if not os.path.exists(MSG_PATH):
        now = int(time.time() * 1000)
        seed = [
            {"t": now - 60000, "s": 1, "type": "session", "player": "Demo"},
            {"t": now - 55000, "s": 1, "h": 1, "text": "[Global] Parker: bom dia, pessoal"},
            {"t": now - 50000, "s": 1, "h": 1, "text": "[Global] Anjek: alguem para o sewers?"},
            {"t": now - 45000, "s": 1, "h": 1, "text": "[Party] BieNoia: to indo"},
            {"t": now - 40000, "s": 1, "h": 1, "text": "[Global] Vazio: vendo Slime remnant, 75 cada"},
            {"t": now - 35000, "s": 1, "h": 1, "text": "Voce recebeu 1 Online Point."},
        ]
        with open(MSG_PATH, "w", encoding="utf-8") as fh:
            for obj in seed:
                fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

    status = {
        "ok": True,
        "fresh": True,
        "updated": int(time.time() * 1000),
        "version": 1,
        "lines": 6,
        "player": "Demo",
        "probe": "jade-chat-demo",
    }
    with open(STATUS_PATH, "w", encoding="utf-8") as fh:
        json.dump(status, fh, ensure_ascii=False)

    def loop() -> None:
        tick = 0
        while True:
            time.sleep(1.0)
            tick += 1
            try:
                if tick % 3 == 0:
                    obj = _demo_payload()
                    with open(MSG_PATH, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
                # Mantem o status fresco mesmo entre mensagens.
                status["updated"] = int(time.time() * 1000)
                status["lines"] = 6
                with open(STATUS_PATH, "w", encoding="utf-8") as fh:
                    json.dump(status, fh, ensure_ascii=False)
            except OSError:
                return

    threading.Thread(target=loop, daemon=True).start()


def main() -> None:
    global CHAT_DIR, MSG_PATH, STATUS_PATH

    parser = argparse.ArgumentParser(description="Servidor local do chat do Project Jade")
    parser.add_argument("--host", default="127.0.0.1", help="endereco de escuta (padrao: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("JADE_CHAT_PORT", "8765")))
    parser.add_argument("--demo", action="store_true", help="gera mensagens de exemplo, sem o jogo")
    parser.add_argument("--verbose", action="store_true", help="mostra cada requisicao no terminal")
    args = parser.parse_args()

    if args.demo:
        CHAT_DIR = os.path.expanduser("~/.jade-chat-demo")
        MSG_PATH = os.path.join(CHAT_DIR, "messages.jsonl")
        STATUS_PATH = os.path.join(CHAT_DIR, "status.json")
        os.makedirs(CHAT_DIR, exist_ok=True)
        start_demo_writer()
    else:
        os.makedirs(os.path.dirname(MSG_PATH) or ".", exist_ok=True)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    httpd.verbose = args.verbose  # type: ignore[attr-defined]

    print(f"Chat do Project Jade em http://{args.host}:{args.port}/")
    print(f"  mensagens: {MSG_PATH}")
    print(f"  status:    {STATUS_PATH}")
    if args.demo:
        print("  modo demo: mensagens de exemplo sendo geradas")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nfechando...")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
