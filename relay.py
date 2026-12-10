#!/usr/bin/env python3
"""
Relay publico do chat do Project Jade.

Le o arquivo NDJSON gravado pela sonda (jade_chat_probe.so), monta um
snapshot das ultimas mensagens e publica num topico MQTT publico. O site
se conecta no mesmo topico por WebSocket, verifica a assinatura RSA e
mostra o chat para qualquer visitante.

O relay NAO envia nada ao servidor do jogo. So publica o que o cliente
ja recebeu.

Uso:
    ./relay.py                 # publica continuamente
    ./relay.py --once          # publica um snapshot e sai
    ./relay.py --print-key     # mostra a chave publica (para colar no site)

Variaveis de ambiente:
    JADE_CHAT_DIR          pasta de dados (padrao: ~/.jade-chat)
    JADE_CHAT_MESSAGES     arquivo de mensagens
    JADE_CHAT_STATUS       arquivo de status
    JADE_CHAT_KEY          chave privada RSA (padrao: $DIR/relay-key.pem)
    JADE_CHAT_TOPIC        topico MQTT (padrao: o tópico publico do site)
    JADE_CHAT_RELAY_DEBUG  1 = log detalhado
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import signal
import socket
import ssl
import struct
import subprocess
import sys
import time
from collections import deque

# Topico publico usado pelo site. Nao e segredo: qualquer um pode ler.
DEFAULT_TOPIC = "jade/chat/f68d2b5dfe9b91346a90cf29/state"

# Brokers publicos (TLS). O site tenta os dois por WebSocket.
BROKERS = (
    ("broker.hivemq.com", 8883),
    ("broker.emqx.io", 8883),
)

CHAT_DIR = os.environ.get("JADE_CHAT_DIR", os.path.expanduser("~/.jade-chat"))
MSG_PATH = os.environ.get("JADE_CHAT_MESSAGES", os.path.join(CHAT_DIR, "messages.jsonl"))
STATUS_PATH = os.environ.get("JADE_CHAT_STATUS", os.path.join(CHAT_DIR, "status.json"))
KEY_PATH = os.environ.get("JADE_CHAT_KEY", os.path.join(CHAT_DIR, "relay-key.pem"))
LOG_PATH = os.path.join(CHAT_DIR, "relay.log")
EXALTED_PATH = os.environ.get("JADE_CHAT_EXALTED", os.path.join(CHAT_DIR, "exalted.json"))
BOSSES_PATH = os.environ.get("JADE_CHAT_BOSSES", os.path.join(CHAT_DIR, "bosses.json"))
PVP_PATH = os.environ.get("JADE_CHAT_PVP", os.path.join(CHAT_DIR, "pvp.json"))
TOPIC = os.environ.get("JADE_CHAT_TOPIC", DEFAULT_TOPIC)

MAX_MESSAGES = 300          # mensagens no snapshot ao vivo (rapido, sem compressao)
MAX_TEXT = 2000             # corta textos gigantes para o snapshot nao explodir
MAX_EXALTED_ITEMS = 500     # historico local de drops Exalted
EXALTED_IN_PAYLOAD = 40     # drops enviados no snapshot
MAX_BOSSES = 200            # bosses distintos guardados localmente
MAX_KILLERS_PER_BOSS = 200  # assassinos guardados por boss localmente
MAX_BOSS_EVENTS = 1000      # mortes recentes usadas para nao contar duas vezes
BOSSES_IN_PAYLOAD = 80      # bosses enviados no snapshot
KILLERS_IN_PAYLOAD = 20     # assassinos por boss enviados no snapshot
MAX_PVP_PLAYERS = 300       # jogadores guardados no rank PvP local
MAX_PVP_VICTIMS = 200       # vitimas guardadas por jogador localmente
MAX_PVP_EVENTS = 2000       # kills PvP recentes usadas para nao contar duas vezes
PVP_IN_PAYLOAD = 100        # jogadores enviados no snapshot
PVP_VICTIMS_IN_PAYLOAD = 30 # vitimas por jogador enviadas no snapshot

# Historico completo: publicado num topico separado, comprimido com gzip e
# assinado. O site so baixa esse topico quando quer carregar o historico.
MAX_HISTORY_MESSAGES = int(os.environ.get("JADE_CHAT_HISTORY_MAX", "10000"))
MAX_HISTORY_BYTES = int(os.environ.get("JADE_CHAT_HISTORY_BYTES", "850000"))
HISTORY_PUBLISH_MS = 60000      # republica o historico alterado a cada 1 min
HISTORY_MIN_MS = 2000           # ... mas nao mais de uma vez a cada 2 s
HISTORY_PUBLISH_EVERY = 150     # publica antes se acumular 150 mensagens novas
HISTORY_HEARTBEAT_MS = 600000   # republica sem mudancas a cada 10 min
MIN_PUBLISH_MS = 1500       # no maximo um snapshot a cada 1,5 s
HEARTBEAT_MS = 60000        # republica mesmo sem novidades
FRESH_MS = 5000             # status.json atualizado nos ultimos 5 s = jogo aberto
KEEPALIVE_S = 30
DEBUG = os.environ.get("JADE_CHAT_RELAY_DEBUG", "0") == "1"

# Mensagens de sistema pessoais (do personagem logado) que nao devem aparecer
# no site. Comparadas sem tags de cor, sem prefixo de canal, sem diferenciar
# maiusculas e ignorando o ponto final.
HIDDEN_SYSTEM_MESSAGES = (
    "help me, my child",
    "it's raiiiining gifts!",
    "for this year... you are the gift",
    "returned to the spawn point",
    "skill target is out of range",
    "you cannot use /stuck while in combat, dead, or changing scenes",
    "you need a gift key in your inventory",
    "this gift reward belongs to its opener",
)
HIDDEN_ONLINE_POINTS_RE = re.compile(r"^you got \d+ online points?$")
SENDER_PREFIX_RE = re.compile(r"^[^:\n]{1,30}:\s")
HIDDEN_CHANNEL_RE = re.compile(
    r"^[\[(](?:global|party|whisper|sistema|system|servidor|server)[\])]\s*",
    re.IGNORECASE,
)


def is_hidden_system_message(text) -> bool:
    """True para mensagens de sistema pessoais que nao devem ir para o site."""
    if not isinstance(text, str) or not text:
        return False
    clean = TAG_RE.sub("", text)
    clean = HIDDEN_CHANNEL_RE.sub("", clean)
    clean = clean.replace("\u2019", "'").replace("\u00a0", " ")
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return False
    # "Nick: texto" foi digitado por jogador; nunca filtra.
    if SENDER_PREFIX_RE.match(clean):
        return False
    lowered = clean.lower().rstrip(".")
    if lowered in HIDDEN_SYSTEM_MESSAGES:
        return True
    return bool(HIDDEN_ONLINE_POINTS_RE.match(lowered))


def log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1024 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def debug(msg: str) -> None:
    if DEBUG:
        log("debug: " + msg)


# ---------------------------------------------------------------------------
# Leitura incremental do NDJSON
# ---------------------------------------------------------------------------

class MessageStore:
    """Mantem as ultimas mensagens, lendo so o que foi acrescentado."""

    def __init__(self, path: str, limit: int):
        self.path = path
        self.bak = path + ".1"
        self.limit = limit
        self.items: deque[dict] = deque(maxlen=limit)
        self.offsets = {self.bak: 0, self.path: 0}
        self.revision = 0
        self.added_total = 0
        self._load_all()

    def _parse(self, raw: bytes) -> dict | None:
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(obj, dict):
            return None
        return obj

    def _load_all(self) -> None:
        self.items.clear()
        for path in (self.bak, self.path):
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
            except (FileNotFoundError, OSError):
                data = b""
            for raw in data.splitlines():
                obj = self._parse(raw)
                if obj is not None:
                    self.items.append(obj)
                    self.added_total += 1
            self.offsets[path] = len(data)
        self.revision += 1

    def _read_new(self, path: str) -> int:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        offset = self.offsets.get(path, 0)
        if size < offset:
            self._load_all()
            return 1
        if size == offset:
            return 0
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except OSError:
            return 0
        cut = data.rfind(b"\n")
        if cut < 0:
            return 0
        chunk = data[: cut + 1]
        added = 0
        for raw in chunk.splitlines():
            obj = self._parse(raw)
            if obj is not None:
                self.items.append(obj)
                added += 1
        self.offsets[path] = offset + len(chunk)
        if added:
            self.revision += 1
            self.added_total += added
        return added

    def poll(self) -> bool:
        before = self.revision
        # Se o .1 mudou de tamanho, pode ter havido rotacao: recarrega tudo.
        try:
            bak_size = os.path.getsize(self.bak)
        except OSError:
            bak_size = 0
        if bak_size != self.offsets.get(self.bak, 0):
            self._load_all()
            return self.revision != before
        self._read_new(self.path)
        return self.revision != before

    def snapshot(self) -> list[dict]:
        out: list[dict] = []
        for obj in self.items:
            if obj.get("type") == "session":
                who = obj.get("player")
                if isinstance(who, str) and who.strip():
                    out.append({"t": obj.get("t"), "s": obj.get("s"), "type": "session", "player": who[:128]})
                continue
            text = obj.get("text")
            if not isinstance(text, str) or not text:
                continue
            if is_hidden_system_message(text):
                continue
            if len(text) > MAX_TEXT:
                text = text[: MAX_TEXT - 1] + "\u2026"
            out.append({
                "t": obj.get("t"),
                "s": obj.get("s"),
                "h": obj.get("h", 0),
                "text": text,
            })
        return out


# ---------------------------------------------------------------------------
# Status do jogo
# ---------------------------------------------------------------------------

def read_status(now_ms: int) -> dict:
    status: dict = {}
    try:
        with open(STATUS_PATH, "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            status = data
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        status = {}

    updated = status.get("updated")
    age = None
    fresh = False
    if isinstance(updated, (int, float)) and updated > 0:
        age = max(0, int(now_ms - updated))
        fresh = age < FRESH_MS

    return {
        "fresh": fresh,
        "age_ms": age,
        "updated": updated if isinstance(updated, (int, float)) else None,
        "player": status.get("player") or "",
        "lines": status.get("lines") or 0,
        "probe": status.get("probe") or "",
    }


# ---------------------------------------------------------------------------
# Assinatura RSA (openssl)
# ---------------------------------------------------------------------------

def ensure_key() -> str:
    os.makedirs(os.path.dirname(KEY_PATH) or ".", exist_ok=True)
    if not os.path.exists(KEY_PATH):
        log("chave nao encontrada, gerando " + KEY_PATH)
        subprocess.run(
            ["openssl", "genrsa", "-out", KEY_PATH, "2048"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            os.chmod(KEY_PATH, 0o600)
        except OSError:
            pass
        log("ATENCAO: chave nova. Atualize RELAY_PUB no site com a chave abaixo:")
        log(public_key_b64())
    return KEY_PATH


def public_key_b64() -> str:
    p = subprocess.run(
        ["openssl", "rsa", "-in", KEY_PATH, "-pubout", "-outform", "DER"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return base64.b64encode(p.stdout).decode("ascii")


def sign(data: bytes) -> str:
    p = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", KEY_PATH],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if p.returncode != 0:
        raise RuntimeError("openssl falhou: " + p.stderr.decode("utf-8", "replace"))
    return base64.b64encode(p.stdout).decode("ascii")


# ---------------------------------------------------------------------------
# MQTT 3.1.1 minimo (CONNECT + PUBLISH QoS 0), sem dependencias
# ---------------------------------------------------------------------------

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n:
            b |= 0x80
        out.append(b)
        if not n:
            return bytes(out)


def _mstr(s: str) -> bytes:
    b = s.encode("utf-8")
    if len(b) > 65535:
        raise ValueError("string MQTT grande demais")
    return struct.pack("!H", len(b)) + b


class MqttBroker:
    """Publica snapshots num broker MQTT publico via TLS."""

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.sock: ssl.SSLSocket | None = None
        self.last_ping = 0.0
        self.last_try = 0.0
        self.retry_ms = 0
        self.ok = False

    def _connect(self) -> None:
        ctx = ssl.create_default_context()
        raw = socket.create_connection((self.host, self.port), timeout=6)
        sock = ctx.wrap_socket(raw, server_hostname=self.host)
        sock.settimeout(8)
        client_id = "jade-relay-" + base64.b16encode(os.urandom(6)).decode("ascii").lower()
        vh = _mstr("MQTT") + bytes([4, 0x02]) + struct.pack("!H", KEEPALIVE_S * 2)
        body = vh + _mstr(client_id)
        sock.sendall(bytes([0x10]) + _varint(len(body)) + body)
        header = sock.recv(1)
        if header != b"\x20":
            raise OSError("CONNACK inesperado")
        mult, length = 1, 0
        while True:
            b = sock.recv(1)
            if not b:
                raise OSError("broker fechou")
            length += (b[0] & 127) * mult
            mult *= 128
            if not b[0] & 128:
                break
        data = b""
        while len(data) < length:
            part = sock.recv(length - len(data))
            if not part:
                raise OSError("broker fechou")
            data += part
        if len(data) < 2 or data[1] != 0:
            raise OSError("CONNACK recusado: " + repr(data))
        self.sock = sock
        self.last_ping = time.monotonic()
        self.ok = True
        log(f"conectado em {self.host}:{self.port}")

    def _drop(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.ok = False

    def tick(self) -> None:
        if self.sock is None:
            return
        now = time.monotonic()
        if now - self.last_ping < KEEPALIVE_S:
            return
        try:
            self.sock.sendall(b"\xc0\x00")  # PINGREQ
            self.last_ping = now
        except OSError:
            self._drop()

    def publish(self, payload: bytes, retain: bool = True, topic: str | None = None) -> bool:
        now = time.monotonic()
        if self.sock is None:
            if now - self.last_try < self.retry_ms / 1000.0:
                return False
            self.last_try = now
            try:
                self._connect()
                self.retry_ms = 0
            except Exception as exc:  # noqa: BLE001
                self.retry_ms = min(60000, max(5000, self.retry_ms * 2 or 5000))
                if DEBUG:
                    log(f"falha {self.host}: {type(exc).__name__}: {exc}")
                self._drop()
                return False
        body = _mstr(topic or TOPIC) + payload
        packet = bytes([0x30 | (1 if retain else 0)]) + _varint(len(body)) + body
        try:
            self.sock.sendall(packet)  # type: ignore[union-attr]
            self.last_ping = now
            return True
        except OSError as exc:
            if DEBUG:
                log(f"envio falhou {self.host}: {exc}")
            self._drop()
            return False

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.sendall(b"\xe0\x00")  # DISCONNECT
            except OSError:
                pass
        self._drop()


# ---------------------------------------------------------------------------
# Drops Exalted anunciados no chat
# ---------------------------------------------------------------------------

# O jogo anuncia no chat global: "nick got the Exalted Gloves".
# Guardamos o histórico em exalted.json para o contador não depender da janela
# de mensagens que ainda está no snapshot.
EXALTED_RE = re.compile(r"^(?P<nick>.+?)\s+got the\s+(?P<item>.+)$", re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]{0,240}>")


def parse_exalted(text, ts):
    """Extrai {t, nick, item} de uma linha de chat, ou None."""
    if not isinstance(text, str) or not text:
        return None
    clean = TAG_RE.sub("", text)
    clean = re.sub(r"\s+", " ", clean).strip()
    match = EXALTED_RE.match(clean)
    if not match:
        return None
    item = match.group("item").strip()
    if "exalted" not in item.lower():
        return None
    nick = match.group("nick").strip()
    if not nick or len(nick) > 64:
        return None
    # "Fulano: pep got the ..." é mensagem digitada por jogador, não o anúncio.
    if ":" in nick:
        return None
    when = int(ts) if isinstance(ts, (int, float)) else int(time.time() * 1000)
    return {"t": when, "nick": nick[:64], "item": item[:160]}


class ExaltedTracker:
    """Contador persistente de drops Exalted vistos no chat."""

    def __init__(self, path: str, limit: int):
        self.path = path
        self.limit = limit
        self.count = 0
        self.items: list[dict] = []      # mais recente primeiro
        self.seen: set[str] = set()
        self.dirty = False
        self._load()

    def _key(self, drop: dict) -> str:
        return f"{drop['t']}|{drop['nick']}|{drop['item']}"

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            return
        loaded = []
        for obj in raw_items:
            if not isinstance(obj, dict):
                continue
            nick = obj.get("nick")
            item = obj.get("item")
            if not isinstance(nick, str) or not isinstance(item, str) or not nick or not item:
                continue
            when = obj.get("t")
            when = int(when) if isinstance(when, (int, float)) else 0
            drop = {"t": when, "nick": nick[:64], "item": item[:160]}
            key = self._key(drop)
            if key in self.seen:
                continue
            self.seen.add(key)
            loaded.append(drop)
        loaded.sort(key=lambda d: d["t"], reverse=True)
        self.items = loaded[: self.limit]
        count = data.get("count")
        self.count = int(count) if isinstance(count, (int, float)) and count >= len(loaded) else len(loaded)

    def observe(self, obj: dict) -> bool:
        if not isinstance(obj, dict) or obj.get("type") == "session":
            return False
        drop = parse_exalted(obj.get("text"), obj.get("t"))
        if drop is None:
            return False
        key = self._key(drop)
        if key in self.seen:
            return False
        self.seen.add(key)
        self.items.insert(0, drop)
        if len(self.items) > self.limit:
            del self.items[self.limit:]
        self.count += 1
        self.dirty = True
        log(f"Exalted: {drop['nick']} pegou {drop['item']}")
        return True

    def observe_all(self, objects) -> bool:
        changed = False
        for obj in objects:
            if self.observe(obj):
                changed = True
        return changed

    def save(self) -> None:
        if not self.dirty:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"count": self.count, "items": self.items}, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as exc:
            debug(f"nao consegui salvar {self.path}: {exc}")

    def payload(self) -> dict:
        return {"count": self.count, "items": self.items[:EXALTED_IN_PAYLOAD]}


# ---------------------------------------------------------------------------
# Mortes de bosses anunciadas no chat
# ---------------------------------------------------------------------------

# O jogo anuncia: "Albern, the Last Flag has been defeated by Vazio".
# O rank fica em bosses.json para sobreviver a reinicios do relay.
BOSS_RE = re.compile(
    r"^(?P<boss>.+?)\s+(?:has been|was)\s+defeated by\s+(?P<nick>.+?)$",
    re.IGNORECASE,
)
CHANNEL_RE = re.compile(
    r"^[\[(](?:global|party|whisper|sistema|system|servidor|server)[\])]\s*",
    re.IGNORECASE,
)


def parse_boss_kill(text, ts):
    """Extrai {t, boss, nick} de um anuncio de morte de boss, ou None."""
    if not isinstance(text, str) or not text:
        return None
    clean = TAG_RE.sub("", text)
    clean = CHANNEL_RE.sub("", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    match = BOSS_RE.match(clean)
    if not match:
        return None
    boss = match.group("boss").strip()
    nick = match.group("nick").strip()
    if not boss or len(boss) > 80 or not nick or len(nick) > 64:
        return None
    # "Fulano: Boss has been defeated by ..." e jogador digitando, nao o anuncio.
    if ":" in boss or ":" in nick:
        return None
    when = int(ts) if isinstance(ts, (int, float)) else int(time.time() * 1000)
    return {"t": when, "boss": boss[:80], "nick": nick[:64]}


class BossTracker:
    """Rank persistente de mortes de bosses vistas no chat."""

    def __init__(self, path: str, max_bosses: int, max_killers: int):
        self.path = path
        self.max_bosses = max_bosses
        self.max_killers = max_killers
        self.total = 0
        self.bosses: dict[str, dict] = {}
        self.events: list[dict] = []     # mortes recentes, para deduplicar
        self.seen: set[str] = set()
        self.dirty = False
        self._load()

    def _key(self, kill: dict) -> str:
        return f"{kill['t']}|{kill['boss']}|{kill['nick']}"

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return

        raw_events = data.get("events")
        if isinstance(raw_events, list):
            for obj in raw_events[-MAX_BOSS_EVENTS:]:
                if not isinstance(obj, dict):
                    continue
                boss = obj.get("boss")
                nick = obj.get("nick")
                if not isinstance(boss, str) or not isinstance(nick, str):
                    continue
                if not boss or not nick:
                    continue
                when = obj.get("t")
                when = int(when) if isinstance(when, (int, float)) else 0
                kill = {"t": when, "boss": boss[:80], "nick": nick[:64]}
                key = self._key(kill)
                if key in self.seen:
                    continue
                self.seen.add(key)
                self.events.append(kill)

        raw_bosses = data.get("bosses")
        if isinstance(raw_bosses, list):
            for obj in raw_bosses:
                if not isinstance(obj, dict):
                    continue
                name = obj.get("name")
                if not isinstance(name, str) or not name:
                    continue
                name = name[:80]
                rec = self.bosses.get(name)
                if rec is None:
                    rec = {"name": name, "kills": 0, "last": 0, "last_nick": "", "killers": {}}
                    self.bosses[name] = rec
                kills = obj.get("kills")
                if isinstance(kills, (int, float)) and kills > 0:
                    rec["kills"] = max(rec["kills"], int(kills))
                last = obj.get("last")
                if isinstance(last, (int, float)) and last >= rec["last"]:
                    rec["last"] = int(last)
                    last_nick = obj.get("last_nick")
                    if isinstance(last_nick, str) and last_nick:
                        rec["last_nick"] = last_nick[:64]
                killers = obj.get("killers")
                if isinstance(killers, list):
                    for k in killers:
                        if not isinstance(k, dict):
                            continue
                        nick = k.get("nick")
                        n = k.get("kills")
                        if not isinstance(nick, str) or not nick:
                            continue
                        if not isinstance(n, (int, float)) or n <= 0:
                            continue
                        rec["killers"][nick[:64]] = rec["killers"].get(nick[:64], 0) + int(n)

        total = data.get("kills")
        self.total = int(total) if isinstance(total, (int, float)) and total >= 0 else sum(
            rec["kills"] for rec in self.bosses.values()
        )
        self._trim()

    def _trim(self) -> None:
        for rec in self.bosses.values():
            if len(rec["killers"]) > self.max_killers:
                top = sorted(rec["killers"].items(), key=lambda kv: (-kv[1], kv[0].casefold()))
                rec["killers"] = dict(top[: self.max_killers])
        if len(self.bosses) > self.max_bosses:
            order = sorted(
                self.bosses.values(),
                key=lambda r: (-r["kills"], -r["last"], r["name"].casefold()),
            )
            self.bosses = {rec["name"]: rec for rec in order[: self.max_bosses]}

    def observe(self, obj: dict) -> bool:
        if not isinstance(obj, dict) or obj.get("type") == "session":
            return False
        kill = parse_boss_kill(obj.get("text"), obj.get("t"))
        if kill is None:
            return False
        key = self._key(kill)
        if key in self.seen:
            return False
        self.seen.add(key)
        self.events.append(kill)
        if len(self.events) > MAX_BOSS_EVENTS:
            del self.events[: len(self.events) - MAX_BOSS_EVENTS]

        rec = self.bosses.get(kill["boss"])
        if rec is None:
            rec = {"name": kill["boss"], "kills": 0, "last": 0, "last_nick": "", "killers": {}}
            self.bosses[kill["boss"]] = rec
        rec["kills"] += 1
        nick = kill["nick"]
        rec["killers"][nick] = rec["killers"].get(nick, 0) + 1
        if kill["t"] >= rec["last"]:
            rec["last"] = kill["t"]
            rec["last_nick"] = nick
        self.total += 1
        self.dirty = True
        self._trim()
        log(f"Boss: {nick} matou {kill['boss']} (total {self.total})")
        return True

    def observe_all(self, objects) -> bool:
        changed = False
        for obj in objects:
            if self.observe(obj):
                changed = True
        return changed

    def _killers(self, rec: dict, limit: int) -> list[dict]:
        order = sorted(rec["killers"].items(), key=lambda kv: (-kv[1], kv[0].casefold()))
        return [{"nick": nick, "kills": kills} for nick, kills in order[:limit]]

    def _dump(self) -> dict:
        bosses = []
        for rec in sorted(
            self.bosses.values(),
            key=lambda r: (-r["kills"], -r["last"], r["name"].casefold()),
        ):
            bosses.append({
                "name": rec["name"],
                "kills": rec["kills"],
                "last": rec["last"],
                "last_nick": rec["last_nick"],
                "killers": self._killers(rec, self.max_killers),
            })
        return {"kills": self.total, "events": self.events[-MAX_BOSS_EVENTS:], "bosses": bosses}

    def save(self) -> None:
        if not self.dirty:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._dump(), fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as exc:
            debug(f"nao consegui salvar {self.path}: {exc}")

    def payload(self) -> dict:
        items = []
        for rec in self.bosses.values():
            items.append({
                "name": rec["name"],
                "kills": rec["kills"],
                "last": rec["last"],
                "last_nick": rec["last_nick"],
                "killers": self._killers(rec, KILLERS_IN_PAYLOAD),
            })
        items.sort(key=lambda b: (-b["kills"], -b["last"], b["name"].casefold()))
        return {"kills": self.total, "bosses": items[:BOSSES_IN_PAYLOAD]}


# ---------------------------------------------------------------------------
# Kills PvP anunciadas no chat
# ---------------------------------------------------------------------------

# O chat anuncia PvP como: "Marisleya defeated acescrystal".
# Nao confundir com boss: "Boss has been defeated by Nick".
PVP_RE = re.compile(r"^(?P<killer>.+?)\s+defeated\s+(?P<victim>.+?)$", re.IGNORECASE)


def parse_pvp_kill(text, ts):
    """Extrai {t, killer, victim} de um anuncio de PvP, ou None."""
    if not isinstance(text, str) or not text:
        return None
    clean = TAG_RE.sub("", text)
    clean = CHANNEL_RE.sub("", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return None
    # Boss usa "has been/was defeated by ...".
    if re.search(r"\b(?:has been|was)\s+defeated\s+by\b", clean, re.IGNORECASE):
        return None
    # Mensagem normal de jogador: "nick: ..."
    # (o killer nao pode conter ':', mas checamos o texto bruto tambem)
    raw_clean = TAG_RE.sub("", text)
    raw_clean = re.sub(r"\s+", " ", raw_clean).strip()
    if ":" in raw_clean.split(" defeated ")[0]:
        # Ex.: "Fulano: X defeated Y" (digitado)
        pass
    match = PVP_RE.match(clean)
    if not match:
        return None
    killer = match.group("killer").strip().rstrip(".! ")
    victim = match.group("victim").strip().rstrip(".! ")
    if not killer or not victim or len(killer) > 64 or len(victim) > 64:
        return None
    if ":" in killer or ":" in victim:
        return None
    if killer.casefold() == victim.casefold():
        return None
    # Evita capturar frases longas/ambíguas.
    if len(killer.split()) > 4 or len(victim.split()) > 4:
        return None
    if " defeated " in killer.lower() or " defeated " in victim.lower():
        return None
    when = int(ts) if isinstance(ts, (int, float)) else int(time.time() * 1000)
    return {"t": when, "killer": killer[:64], "victim": victim[:64]}


class PvpTracker:
    """Rank persistente de kills PvP vistas no chat."""

    def __init__(self, path: str, max_players: int, max_victims: int):
        self.path = path
        self.max_players = max_players
        self.max_victims = max_victims
        self.total = 0
        self.players: dict[str, dict] = {}
        self.events: list[dict] = []
        self.seen: set[str] = set()
        self.dirty = False
        self._load()

    def _key(self, kill: dict) -> str:
        return f"{kill['t']}|{kill['killer']}|{kill['victim']}"

    def _ensure(self, nick: str) -> dict:
        rec = self.players.get(nick)
        if rec is None:
            rec = {"name": nick, "kills": 0, "last": 0, "last_victim": "", "victims": {}}
            self.players[nick] = rec
        return rec

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return

        raw_events = data.get("events")
        if isinstance(raw_events, list):
            for obj in raw_events[-MAX_PVP_EVENTS:]:
                if not isinstance(obj, dict):
                    continue
                killer = obj.get("killer")
                victim = obj.get("victim")
                if not isinstance(killer, str) or not isinstance(victim, str) or not killer or not victim:
                    continue
                when = obj.get("t")
                when = int(when) if isinstance(when, (int, float)) else 0
                kill = {"t": when, "killer": killer[:64], "victim": victim[:64]}
                key = self._key(kill)
                if key in self.seen:
                    continue
                self.seen.add(key)
                self.events.append(kill)

        raw_players = data.get("players")
        if isinstance(raw_players, list):
            for obj in raw_players:
                if not isinstance(obj, dict):
                    continue
                name = obj.get("name")
                if not isinstance(name, str) or not name:
                    continue
                rec = self._ensure(name[:64])
                kills = obj.get("kills")
                if isinstance(kills, (int, float)) and kills > 0:
                    rec["kills"] = max(rec["kills"], int(kills))
                last = obj.get("last")
                if isinstance(last, (int, float)) and last >= rec["last"]:
                    rec["last"] = int(last)
                    lv = obj.get("last_victim")
                    if isinstance(lv, str) and lv:
                        rec["last_victim"] = lv[:64]
                victims = obj.get("victims")
                if isinstance(victims, list):
                    for v in victims:
                        if not isinstance(v, dict):
                            continue
                        nick = v.get("nick")
                        n = v.get("kills")
                        if not isinstance(nick, str) or not nick:
                            continue
                        if not isinstance(n, (int, float)) or n <= 0:
                            continue
                        nick = nick[:64]
                        rec["victims"][nick] = rec["victims"].get(nick, 0) + int(n)

        total = data.get("kills")
        self.total = int(total) if isinstance(total, (int, float)) and total >= 0 else sum(
            rec["kills"] for rec in self.players.values()
        )
        self._trim()

    def _trim(self) -> None:
        for rec in self.players.values():
            if len(rec["victims"]) > self.max_victims:
                top = sorted(rec["victims"].items(), key=lambda kv: (-kv[1], kv[0].casefold()))
                rec["victims"] = dict(top[: self.max_victims])
        if len(self.players) > self.max_players:
            order = sorted(
                self.players.values(),
                key=lambda r: (-r["kills"], -r["last"], r["name"].casefold()),
            )
            self.players = {rec["name"]: rec for rec in order[: self.max_players]}

    def observe(self, obj: dict) -> bool:
        if not isinstance(obj, dict) or obj.get("type") == "session":
            return False
        kill = parse_pvp_kill(obj.get("text"), obj.get("t"))
        if kill is None:
            return False
        key = self._key(kill)
        if key in self.seen:
            return False
        self.seen.add(key)
        self.events.append(kill)
        if len(self.events) > MAX_PVP_EVENTS:
            del self.events[: len(self.events) - MAX_PVP_EVENTS]

        rec = self._ensure(kill["killer"])
        rec["kills"] += 1
        victim = kill["victim"]
        rec["victims"][victim] = rec["victims"].get(victim, 0) + 1
        if kill["t"] >= rec["last"]:
            rec["last"] = kill["t"]
            rec["last_victim"] = victim
        self.total += 1
        self.dirty = True
        self._trim()
        log(f"PvP: {kill['killer']} matou {victim} (total {self.total})")
        return True

    def observe_all(self, objects) -> bool:
        changed = False
        for obj in objects:
            if self.observe(obj):
                changed = True
        return changed

    def _victims(self, rec: dict, limit: int) -> list[dict]:
        order = sorted(rec["victims"].items(), key=lambda kv: (-kv[1], kv[0].casefold()))
        return [{"nick": nick, "kills": kills} for nick, kills in order[:limit]]

    def _dump(self) -> dict:
        players = []
        for rec in sorted(
            self.players.values(),
            key=lambda r: (-r["kills"], -r["last"], r["name"].casefold()),
        ):
            players.append({
                "name": rec["name"],
                "kills": rec["kills"],
                "last": rec["last"],
                "last_victim": rec["last_victim"],
                "victims": self._victims(rec, self.max_victims),
            })
        return {"kills": self.total, "events": self.events[-MAX_PVP_EVENTS:], "players": players}

    def save(self) -> None:
        if not self.dirty:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._dump(), fh, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as exc:
            debug(f"nao consegui salvar {self.path}: {exc}")

    def payload(self) -> dict:
        items = []
        for rec in self.players.values():
            items.append({
                "name": rec["name"],
                "kills": rec["kills"],
                "last": rec["last"],
                "last_victim": rec["last_victim"],
                "victims": self._victims(rec, PVP_VICTIMS_IN_PAYLOAD),
            })
        items.sort(key=lambda r: (-r["kills"], -r["last"], r["name"].casefold()))
        return {"kills": self.total, "players": items[:PVP_IN_PAYLOAD]}


# ---------------------------------------------------------------------------
# Montagem do snapshot
# ---------------------------------------------------------------------------

class Relay:
    def __init__(self, topic: str):
        self.topic = topic
        self.history_topic = topic.rstrip("/") + "/history"
        self.store = MessageStore(MSG_PATH, MAX_MESSAGES)
        self.history = MessageStore(MSG_PATH, MAX_HISTORY_MESSAGES)
        self.exalted = ExaltedTracker(EXALTED_PATH, MAX_EXALTED_ITEMS)
        self.exalted.observe_all(self.store.items)
        self.exalted.save()
        self.bosses = BossTracker(BOSSES_PATH, MAX_BOSSES, MAX_KILLERS_PER_BOSS)
        self.bosses.observe_all(self.store.items)
        self.bosses.save()
        self.pvp = PvpTracker(PVP_PATH, MAX_PVP_PLAYERS, MAX_PVP_VICTIMS)
        self.pvp.observe_all(self.store.items)
        self.pvp.save()
        self.brokers = [MqttBroker(h, p) for h, p in BROKERS]
        self.last_ts = 0
        self.last_publish = 0.0
        self.last_revision = -1
        self.last_status_sig = None
        self.last_history_publish = 0.0
        self.history_published_total = 0
        self.history_last_count = 0
        self.history_last_size = 0
        self.history_last_ts = 0

    def _status_sig(self, status: dict) -> tuple:
        return (bool(status.get("fresh")), status.get("player") or "")

    def build(self) -> bytes:
        now = int(time.time() * 1000)
        # ts sempre crescente, mesmo se o relogio voltar.
        now = max(now, self.last_ts + 1)
        self.last_ts = now
        obj = {
            "v": 1,
            "ts": now,
            "status": read_status(now),
            "exalted": self.exalted.payload(),
            "bosses": self.bosses.payload(),
            "pvp": self.pvp.payload(),
            "history": {
                "ts": self.history_last_ts,
                "count": self.history_last_count,
                "size": self.history_last_size,
                "max": MAX_HISTORY_MESSAGES,
            },
            "msgs": self.store.snapshot(),
        }
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sig = sign(payload)
        return sig.encode("ascii") + b"\n" + payload

    def build_history(self) -> tuple[bytes, int, int]:
        """Monta o historico completo, comprimido e assinado.

        Se o pacote comprimido passar do limite do broker, descarta as
        mensagens mais antigas ate caber. O site recebe sempre o maior
        historico que o broker publico aceita.
        """
        now = int(time.time() * 1000)
        msgs = self.history.snapshot()
        while True:
            obj = {"v": 1, "kind": "history", "ts": now, "msgs": msgs}
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            packed = gzip.compress(raw, 6, mtime=0)
            if len(packed) <= MAX_HISTORY_BYTES or len(msgs) <= 1:
                break
            # Corta 10% das mais antigas e tenta de novo.
            drop = max(1, len(msgs) // 10)
            msgs = msgs[drop:]
        sig = sign(packed)
        return sig.encode("ascii") + b"\n" + packed, len(msgs), len(packed)

    def publish_history(self) -> None:
        payload, count, size = self.build_history()
        results = [b.publish(payload, retain=True, topic=self.history_topic) for b in self.brokers]
        self.last_history_publish = time.monotonic()
        self.history_published_total = self.history.added_total
        self.history_last_count = count
        self.history_last_size = size
        self.history_last_ts = int(time.time() * 1000)
        log(
            f"historico {count} msgs, {size} bytes comprimidos, "
            f"topico {self.history_topic}, brokers={results}"
        )

    def publish_once(self) -> None:
        payload = self.build()
        results = [b.publish(payload, retain=True) for b in self.brokers]
        ok = any(results)
        self.exalted.save()
        self.bosses.save()
        self.pvp.save()
        self.last_publish = time.monotonic()
        self.last_revision = self.store.revision
        self.last_status_sig = self._status_sig(read_status(int(time.time() * 1000)))
        if DEBUG or not ok:
            log(f"snapshot {len(payload)} bytes, msgs={len(self.store.items)}, brokers={results}")

    def run(self) -> None:
        log(f"relay publico no topico {self.topic}")
        log(f"brokers: {', '.join(h for h, _ in BROKERS)}")
        log(f"mensagens: {MSG_PATH}")
        log(f"chave: {KEY_PATH} (publica: {public_key_b64()[:24]}...)")
        log(f"historico completo em {self.history_topic}")
        self.publish_once()
        self.publish_history()
        try:
            while True:
                time.sleep(1.0)
                for broker in self.brokers:
                    broker.tick()
                changed = self.store.poll()
                history_changed = self.history.poll()
                exalted_changed = self.exalted.observe_all(self.store.items)
                bosses_changed = self.bosses.observe_all(self.store.items)
                pvp_changed = self.pvp.observe_all(self.store.items)
                now = time.monotonic()
                status_sig = self._status_sig(read_status(int(time.time() * 1000)))
                due_change = (changed or exalted_changed or bosses_changed or pvp_changed) and (now - self.last_publish) * 1000 >= MIN_PUBLISH_MS
                due_heartbeat = (now - self.last_publish) * 1000 >= HEARTBEAT_MS
                due_status = status_sig != self.last_status_sig
                if due_change or due_heartbeat or due_status:
                    self.publish_once()

                since_history = self.history.added_total - self.history_published_total
                elapsed_history = (now - self.last_history_publish) * 1000
                history_due = False
                if history_changed or since_history > 0:
                    if elapsed_history >= HISTORY_HEARTBEAT_MS:
                        history_due = True
                    elif since_history >= HISTORY_PUBLISH_EVERY and elapsed_history >= HISTORY_MIN_MS:
                        history_due = True
                    elif history_changed and elapsed_history >= HISTORY_PUBLISH_MS:
                        history_due = True
                elif elapsed_history >= HISTORY_HEARTBEAT_MS:
                    history_due = True
                if history_due:
                    self.publish_history()
        except KeyboardInterrupt:
            pass
        finally:
            if self.history.added_total > self.history_published_total:
                try:
                    self.publish_history()
                except Exception as exc:  # noqa: BLE001
                    debug(f"falha ao publicar historico final: {exc}")
            for broker in self.brokers:
                broker.close()
            log("relay encerrado")


def main() -> None:
    global TOPIC
    parser = argparse.ArgumentParser(description="Relay publico do chat do Project Jade")
    parser.add_argument("--topic", default=TOPIC, help="topico MQTT (padrao: o do site)")
    parser.add_argument("--once", action="store_true", help="publica um snapshot e sai")
    parser.add_argument("--print-key", action="store_true", help="mostra a chave publica RSA em base64")
    args = parser.parse_args()

    topico = args.topic.strip().strip("/")
    if not topico:
        print("topico vazio", file=sys.stderr)
        return 1
    TOPIC = topico

    if args.print_key:
        if not os.path.exists(KEY_PATH):
            print("chave nao existe: " + KEY_PATH, file=sys.stderr)
            return 1
        print(public_key_b64())
        return 0

    ensure_key()
    try:
        os.chmod(KEY_PATH, 0o600)
    except OSError:
        pass

    relay = Relay(topico)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    if args.once:
        relay.publish_once()
        relay.publish_history()
        delivered = any(b.ok for b in relay.brokers)
        for broker in relay.brokers:
            broker.close()
        return 0 if delivered else 1
    relay.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
