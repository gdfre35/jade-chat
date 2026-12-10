#!/usr/bin/env python3
"""
Agregador de sondas do chat do Project Jade.

Cada PC com o jogo roda um relay em "modo contribuidor" e publica snapshots
assinados em `<base>/contrib/<id>`. O agregador:

  * assina esses topicos (nos dois brokers publicos);
  * confere a assinatura RSA de cada contribuidor cadastrado;
  * junta as mensagens, removendo duplicatas vistas por mais de uma sonda;
  * recalcula os ranks (Exalted, bosses e PvP) a partir das mensagens unicas;
  * publica UM snapshot assinado no topico que o site ja usa (`<base>/state`)
    e o historico completo em `<base>/state/history`.

Assim o site continua funcionando mesmo quando um dos PCs desliga: qualquer
sonda online alimenta o agregador. O site nao precisa de nenhuma alteracao.

Uso:
    ./agregador.py                          # roda o agregador
    ./agregador.py --print-key              # mostra a chave publica do agregador
    ./agregador.py --add-key casa <chave>   # cadastra a chave de um contribuidor
    ./agregador.py --list-keys              # lista contribuidores cadastrados
    ./agregador.py --once --seconds 5       # processa o retido, publica e sai

Variaveis de ambiente:
    JADE_AGG_DIR               pasta de dados (padrao: ~/.jade-chat/agregador)
    JADE_AGG_TOPIC             topico do site (padrao: o topico publico)
    JADE_AGG_CONTRIB_PREFIX    prefixo dos contribuidores (padrao: <base>/contrib)
    JADE_AGG_KEY               chave privada do agregador (padrao: $DIR/agregador-key.pem)
    JADE_AGG_CONTRIBUTORS      arquivo de chaves publicas (padrao: $DIR/contributors.json)
    JADE_AGG_DEDUPE_MS         janela para considerar duas mensagens iguais (padrao: 10000)
    JADE_AGG_OFFLINE_MS        tempo sem sinal para considerar um contribuidor offline
    JADE_AGG_HISTORY_MAX       maximo de mensagens no historico (padrao: 10000)
    JADE_AGG_HISTORY_BYTES     teto do pacote comprimido (padrao: 850000)
    JADE_AGG_DEBUG             1 = log detalhado
"""

from __future__ import annotations

import argparse
import base64
import bisect
import gzip
import hashlib
import heapq
import json
import os
import re
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# relay.py calcula os caminhos ao ser importado; apontamos para a pasta do
# agregador antes do import para o log e os arquivos nao se misturarem.
AGG_DIR = os.environ.get("JADE_AGG_DIR") or os.path.join(
    os.path.expanduser("~"), ".jade-chat", "agregador"
)
os.makedirs(AGG_DIR, exist_ok=True)
os.environ.setdefault("JADE_CHAT_DIR", AGG_DIR)

import relay  # noqa: E402  (precisa vir depois de ajustar o ambiente)

KEY_PATH = os.environ.get("JADE_AGG_KEY") or os.path.join(AGG_DIR, "agregador-key.pem")
relay.KEY_PATH = KEY_PATH
relay.LOG_PATH = os.path.join(AGG_DIR, "agregador.log")
relay.DEBUG = os.environ.get("JADE_AGG_DEBUG", "0") == "1"

MERGED_PATH = os.path.join(AGG_DIR, "mensagens.jsonl")
EXALTED_PATH = os.path.join(AGG_DIR, "exalted.json")
BOSSES_PATH = os.path.join(AGG_DIR, "bosses.json")
PVP_PATH = os.path.join(AGG_DIR, "pvp.json")
STATE_PATH = os.path.join(AGG_DIR, "estado.json")
KEYS_PATH = os.environ.get("JADE_AGG_CONTRIBUTORS") or os.path.join(
    AGG_DIR, "contributors.json"
)
KEYS_CACHE_DIR = os.path.join(AGG_DIR, "chaves")
ROTATE_BYTES = 8 * 1024 * 1024

OUT_TOPIC = (os.environ.get("JADE_AGG_TOPIC") or relay.DEFAULT_TOPIC).strip().strip("/")
BASE_TOPIC = OUT_TOPIC[:-6] if OUT_TOPIC.endswith("/state") else OUT_TOPIC
CONTRIB_PREFIX = (
    os.environ.get("JADE_AGG_CONTRIB_PREFIX") or (BASE_TOPIC + "/contrib")
).strip().strip("/")
HISTORY_TOPIC = OUT_TOPIC + "/history"

DEDUPE_MS = int(os.environ.get("JADE_AGG_DEDUPE_MS", "15000"))
OFFLINE_MS = int(os.environ.get("JADE_AGG_OFFLINE_MS", "150000")) / 1000.0
MAX_HISTORY_MESSAGES = int(
    os.environ.get("JADE_AGG_HISTORY_MAX", str(relay.MAX_HISTORY_MESSAGES))
)
MAX_HISTORY_BYTES = int(
    os.environ.get("JADE_AGG_HISTORY_BYTES", str(relay.MAX_HISTORY_BYTES))
)
MAX_CONTRIB_BYTES = 4 * 1024 * 1024
MAX_CONTRIB_MESSAGES = 40000
MAX_MQTT_PACKET = 16 * 1024 * 1024

MIN_PUBLISH_S = relay.MIN_PUBLISH_MS / 1000.0
HEARTBEAT_S = relay.HEARTBEAT_MS / 1000.0
HISTORY_PUBLISH_S = relay.HISTORY_PUBLISH_MS / 1000.0
HISTORY_MIN_S = relay.HISTORY_MIN_MS / 1000.0
HISTORY_PUBLISH_EVERY = relay.HISTORY_PUBLISH_EVERY
HISTORY_HEARTBEAT_S = relay.HISTORY_HEARTBEAT_MS / 1000.0

CONTRIB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
TAG_RE = relay.TAG_RE


# ---------------------------------------------------------------------------
# Texto e junção de mensagens
# ---------------------------------------------------------------------------

def text_key(text: str) -> str:
    """Normaliza o texto para comparar mensagens vistas por sondas diferentes."""
    clean = TAG_RE.sub("", text)
    clean = clean.replace("\u00a0", " ").replace("\u2019", "'")
    return re.sub(r"\s+", " ", clean).strip()


class MergedStore:
    """Mensagens canônicas (uma por evento) em ordem de horário.

    A mesma mensagem recebida de duas sondas é guardada uma única vez. O
    horário da primeira sonda que a viu é mantido para sempre, para o site
    reconhecer a mensagem como a mesma ao mesclar snapshot e histórico.
    """

    def __init__(self, path: str, limit: int, dedupe_ms: int):
        self.path = path
        self.bak = path + ".1"
        self.limit = limit
        self.dedupe_ms = max(0, dedupe_ms)
        self.items: list[dict] = []
        self.text_index: dict[str, list[int]] = {}
        self.session_seen: set[tuple[str, int]] = set()
        self.added_total = 0
        self.dirty = False
        self._load()

    # -- identidade ---------------------------------------------------------

    @staticmethod
    def _when(obj: dict) -> int:
        t = obj.get("t")
        return int(t) if isinstance(t, (int, float)) else 0

    def _is_duplicate(self, key: str, when: int) -> bool:
        values = self.text_index.get(key)
        if not values:
            return False
        lo = bisect.bisect_left(values, when - self.dedupe_ms)
        return lo < len(values) and values[lo] <= when + self.dedupe_ms

    def _canonical(self, obj: dict) -> dict | None:
        when = self._when(obj)
        if obj.get("type") == "session":
            player = obj.get("player")
            if not isinstance(player, str) or not player.strip():
                return None
            player = player.strip()[:128]
            ident = (player, when)
            if ident in self.session_seen:
                return None
            self.session_seen.add(ident)
            return {"t": when, "s": 0, "type": "session", "player": player}

        text = obj.get("text")
        if not isinstance(text, str) or not text:
            return None
        if relay.is_hidden_system_message(text):
            return None
        if len(text) > relay.MAX_TEXT:
            text = text[: relay.MAX_TEXT - 1] + "\u2026"
        key = text_key(text)
        if not key or self._is_duplicate(key, when):
            return None
        values = self.text_index.setdefault(key, [])
        bisect.insort(values, when)
        s = obj.get("s")
        s = int(s) if isinstance(s, (int, float)) and s >= 0 else 0
        return {"t": when, "s": s, "text": text}

    # -- persistencia -------------------------------------------------------

    def _append(self, msg: dict) -> None:
        try:
            if os.path.getsize(self.path) > ROTATE_BYTES:
                os.replace(self.path, self.bak)
        except OSError:
            pass
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError as exc:
            relay.debug(f"agregador: nao consegui salvar mensagem: {exc}")

    def _load(self) -> None:
        raw: list[dict] = []
        for path in (self.bak, self.path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(obj, dict):
                            raw.append(obj)
            except OSError:
                pass
        raw.sort(key=self._when)
        for obj in raw:
            msg = self._canonical(obj)
            if msg is not None:
                self.items.append(msg)
        self.items.sort(key=self._when)
        self._trim()
        self.added_total = len(self.items)

    def _trim(self) -> None:
        overflow = len(self.items) - self.limit
        if overflow <= 0:
            return
        removed = self.items[:overflow]
        del self.items[:overflow]
        for msg in removed:
            if msg.get("type") == "session":
                continue
            key = text_key(msg.get("text", ""))
            values = self.text_index.get(key)
            if not values:
                continue
            pos = bisect.bisect_left(values, msg["t"])
            if pos < len(values) and values[pos] == msg["t"]:
                values.pop(pos)
            else:
                try:
                    values.remove(msg["t"])
                except ValueError:
                    pass
            if not values:
                self.text_index.pop(key, None)

    def _commit(self, pending: list[dict], persist: bool) -> list[dict]:
        if not pending:
            return []
        pending.sort(key=self._when)
        if not self.items or pending[0]["t"] >= self.items[-1]["t"]:
            self.items.extend(pending)
        else:
            self.items = list(heapq.merge(self.items, pending, key=self._when))
        self.added_total += len(pending)
        self.dirty = True
        if persist:
            for msg in pending:
                self._append(msg)
        self._trim()
        return pending

    def ingest_many(self, objects) -> list[dict]:
        pending = []
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            msg = self._canonical(obj)
            if msg is not None:
                pending.append(msg)
        return self._commit(pending, persist=True)

    def snapshot(self, count: int) -> list[dict]:
        if count <= 0:
            return []
        return [dict(msg) for msg in self.items[-count:]]


# ---------------------------------------------------------------------------
# Chaves publicas dos contribuidores
# ---------------------------------------------------------------------------

class KeysFile:
    """Le contributors.json e recarrega sozinho quando o arquivo muda."""

    def __init__(self, path: str):
        self.path = path
        self.keys: dict[str, str] = {}
        self._mtime = -1

    def _reload_if_needed(self) -> None:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            if self.keys:
                self.keys = {}
            self._mtime = -1
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict) and isinstance(data.get("contributors"), dict):
            data = data["contributors"]
        if not isinstance(data, dict):
            return
        self.keys = {
            str(name): str(key).strip()
            for name, key in data.items()
            if isinstance(name, str) and isinstance(key, str) and key.strip()
        }

    def get(self, contrib_id: str) -> str | None:
        self._reload_if_needed()
        return self.keys.get(contrib_id)

    def all(self) -> dict[str, str]:
        self._reload_if_needed()
        return dict(self.keys)


def read_keys(path: str) -> dict[str, str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(data, dict) and isinstance(data.get("contributors"), dict):
        data = data["contributors"]
    if not isinstance(data, dict):
        return {}
    return {
        str(name): str(key).strip()
        for name, key in data.items()
        if isinstance(name, str) and isinstance(key, str) and key.strip()
    }


def write_keys(path: str, keys: dict[str, str]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"contributors": keys}, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def normalize_public_key(value: str) -> str:
    """Aceita a chave em uma linha ou com quebras de linha."""
    key = "".join(value.split())
    base64.b64decode(key, validate=True)  # levanta erro se nao for base64
    return key


# ---------------------------------------------------------------------------
# Verificacao RSA (openssl)
# ---------------------------------------------------------------------------

_pem_cache: dict[str, str] = {}
_verify_cache: dict[bytes, tuple[float, bool]] = {}


def _pem_for(public_b64: str) -> str:
    cached = _pem_cache.get(public_b64)
    if cached and os.path.exists(cached):
        return cached
    der = base64.b64decode(public_b64, validate=True)
    digest = hashlib.sha256(der).hexdigest()[:24]
    os.makedirs(KEYS_CACHE_DIR, exist_ok=True)
    path = os.path.join(KEYS_CACHE_DIR, digest + ".pem")
    if not os.path.exists(path):
        body = base64.b64encode(der).decode("ascii")
        lines = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write("-----BEGIN PUBLIC KEY-----\n")
            fh.write(lines)
            fh.write("\n-----END PUBLIC KEY-----\n")
        os.replace(tmp, path)
    _pem_cache[public_b64] = path
    return path


def verify_signature(public_b64: str, sig_b64: bytes, data: bytes) -> bool:
    """Confere RSASSA-PKCS1-v1_5 + SHA-256 usando o openssl."""
    global _verify_cache
    now = time.monotonic()
    cache_key = hashlib.sha256(
        public_b64.encode("ascii", "replace") + b"\0" + sig_b64 + b"\0" + data
    ).digest()
    cached = _verify_cache.get(cache_key)
    if cached and now - cached[0] < 120:
        return cached[1]

    ok = False
    try:
        sig = base64.b64decode(sig_b64, validate=True)
        pem = _pem_for(public_b64)
        fd, sig_path = tempfile.mkstemp(prefix="sig-", dir=AGG_DIR)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(sig)
            proc = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", pem, "-signature", sig_path],
                input=data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            ok = proc.returncode == 0
        finally:
            try:
                os.unlink(sig_path)
            except OSError:
                pass
    except (ValueError, OSError):
        ok = False

    if len(_verify_cache) > 512:
        cutoff = now - 120
        _verify_cache = {
            key: val for key, val in _verify_cache.items() if val[0] >= cutoff
        }
    _verify_cache[cache_key] = (now, ok)
    return ok


def split_signed(payload: bytes) -> tuple[bytes, bytes] | None:
    cut = payload.find(b"\n", 0, 4096)
    if cut <= 0:
        return None
    return payload[:cut].strip(), payload[cut + 1 :]


# ---------------------------------------------------------------------------
# MQTT 3.1.1 minimo: assina e publica na mesma conexao
# ---------------------------------------------------------------------------

class MqttEndpoint:
    def __init__(self, host: str, port: int, filters: list[str]):
        self.host = host
        self.port = port
        self.filters = filters
        self.sock: ssl.SSLSocket | None = None
        self.buf = b""
        self.last_ping = 0.0
        self.last_try = 0.0
        self.retry_s = 0.0
        self.packet_id = 0

    # -- pacotes ------------------------------------------------------------

    def _next_id(self) -> int:
        self.packet_id = self.packet_id % 65535 + 1
        return self.packet_id

    def _extract(self) -> tuple[int, int, bytes] | None:
        if len(self.buf) < 2:
            return None
        mult = 1
        length = 0
        i = 1
        while True:
            if i >= len(self.buf):
                return None
            b = self.buf[i]
            i += 1
            length += (b & 127) * mult
            mult *= 128
            if not b & 128:
                break
            if i > 5:
                raise OSError("pacote MQTT invalido")
            if length > MAX_MQTT_PACKET:
                raise OSError("pacote MQTT grande demais")
        total = i + length
        if len(self.buf) < total:
            return None
        header = self.buf[0]
        body = self.buf[i:total]
        self.buf = self.buf[total:]
        return header >> 4, header & 0x0F, body

    def _read_until(self, deadline: float):
        while True:
            packet = self._extract()
            if packet is not None:
                return packet
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if self.sock is None:
                return None
            if self.sock.pending() == 0:
                ready, _, _ = select.select([self.sock], [], [], remaining)
                if not ready:
                    return None
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("broker fechou a conexao")
            self.buf += chunk

    # -- conexao ------------------------------------------------------------

    def _connect(self) -> None:
        ctx = ssl.create_default_context()
        raw = socket.create_connection((self.host, self.port), timeout=6)
        sock = ctx.wrap_socket(raw, server_hostname=self.host)
        sock.settimeout(8)
        client_id = "jade-agregador-" + base64.b16encode(os.urandom(6)).decode().lower()
        vh = relay._mstr("MQTT") + bytes([4, 0x02]) + struct.pack("!H", relay.KEEPALIVE_S * 2)
        body = vh + relay._mstr(client_id)
        sock.sendall(bytes([0x10]) + relay._varint(len(body)) + body)

        self.sock = sock
        self.buf = b""
        packet = self._read_until(time.monotonic() + 8)
        if packet is None or packet[0] != 2:
            raise OSError("CONNACK inesperado")
        connack = packet[2]
        if len(connack) < 2 or connack[1] != 0:
            raise OSError("CONNACK recusado: " + connack.hex())

        body = struct.pack("!H", self._next_id()) + b"".join(
            relay._mstr(topic) + b"\x00" for topic in self.filters
        )
        if self.filters:
            sock.sendall(bytes([0x82]) + relay._varint(len(body)) + body)
        self.last_ping = time.monotonic()
        relay.log(f"agregador conectado em {self.host}:{self.port}")

    def _drop(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.buf = b""

    # -- publicacao ---------------------------------------------------------

    def publish(self, payload: bytes, topic: str, retain: bool = True) -> bool:
        if self.sock is None:
            return False
        body = relay._mstr(topic) + payload
        packet = bytes([0x30 | (1 if retain else 0)]) + relay._varint(len(body)) + body
        try:
            self.sock.sendall(packet)
            self.last_ping = time.monotonic()
            return True
        except OSError:
            self._drop()
            return False

    # -- leitura ------------------------------------------------------------

    def _parse_publish(self, flags: int, body: bytes) -> tuple[str, bytes] | None:
        if len(body) < 2:
            return None
        topic_len = struct.unpack("!H", body[:2])[0]
        if len(body) < 2 + topic_len:
            return None
        topic = body[2 : 2 + topic_len].decode("utf-8", "replace")
        pos = 2 + topic_len
        qos = (flags >> 1) & 0x03
        if qos > 0:
            if len(body) < pos + 2:
                return None
            packet_id = struct.unpack("!H", body[pos : pos + 2])[0]
            pos += 2
            if qos == 1 and self.sock is not None:
                try:
                    self.sock.sendall(bytes([0x40, 0x02]) + struct.pack("!H", packet_id))
                except OSError:
                    pass
        return topic, body[pos:]

    def service(self, timeout: float = 0.1) -> list[tuple[str, bytes]]:
        events: list[tuple[str, bytes]] = []
        if self.sock is None:
            now = time.monotonic()
            if now - self.last_try < self.retry_s:
                return events
            self.last_try = now
            try:
                self._connect()
                self.retry_s = 0.0
            except Exception as exc:  # noqa: BLE001
                self.retry_s = min(60.0, max(5.0, self.retry_s * 2 or 5.0))
                if relay.DEBUG:
                    relay.log(f"agregador {self.host}: falha {type(exc).__name__}: {exc}")
                self._drop()
                return events

        now = time.monotonic()
        if now - self.last_ping >= relay.KEEPALIVE_S:
            try:
                self.sock.sendall(b"\xc0\x00")  # type: ignore[union-attr]
                self.last_ping = now
            except OSError:
                self._drop()
                return events

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                packet = self._read_until(deadline)
            except OSError:
                self._drop()
                break
            if packet is None:
                break
            kind, flags, body = packet
            if kind == 3:  # PUBLISH
                event = self._parse_publish(flags, body)
                if event is not None:
                    events.append(event)
            if time.monotonic() >= deadline:
                break
        return events

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.sendall(b"\xe0\x00")  # DISCONNECT
            except OSError:
                pass
        self._drop()


# ---------------------------------------------------------------------------
# Agregador
# ---------------------------------------------------------------------------

class Aggregator:
    def __init__(self):
        self.store = MergedStore(MERGED_PATH, MAX_HISTORY_MESSAGES, DEDUPE_MS)
        self.exalted = relay.ExaltedTracker(EXALTED_PATH, relay.MAX_EXALTED_ITEMS)
        self.bosses = relay.BossTracker(
            BOSSES_PATH, relay.MAX_BOSSES, relay.MAX_KILLERS_PER_BOSS
        )
        self.pvp = relay.PvpTracker(
            PVP_PATH, relay.MAX_PVP_PLAYERS, relay.MAX_PVP_VICTIMS
        )
        # Reconstroi os ranks a partir do que ja estava salvo (idempotente).
        for msg in self.store.items:
            if msg.get("type") == "session":
                continue
            self.exalted.observe(msg)
            self.bosses.observe(msg)
            self.pvp.observe(msg)
        self.exalted.save()
        self.bosses.save()
        self.pvp.save()

        self.keys = KeysFile(KEYS_PATH)
        self.contrib: dict[str, dict] = {}
        self.last_player = ""
        self.last_ts = 0
        self.history_count = len(self.store.items)
        self.history_size = 0
        self.history_ts = 0
        self.history_published_total = 0
        self._load_state()

        self.endpoints = [
            MqttEndpoint(
                host,
                port,
                [
                    CONTRIB_PREFIX + "/+",
                    CONTRIB_PREFIX + "/+/history",
                    OUT_TOPIC,
                ],
            )
            for host, port in relay.BROKERS
        ]
        self.messages_dirty = False
        self.ranks_dirty = False
        self.status_dirty = False
        self.history_dirty = False
        self.publish_pending = True
        self._warned: set[str] = set()

    # -- estado -------------------------------------------------------------

    def _load_state(self) -> None:
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        ts = data.get("last_ts")
        if isinstance(ts, (int, float)) and ts > 0:
            self.last_ts = int(ts)
        player = data.get("last_player")
        if isinstance(player, str):
            self.last_player = player[:64]
        hist = data.get("history")
        if isinstance(hist, dict):
            for name in ("count", "size", "ts"):
                value = hist.get(name)
                if isinstance(value, (int, float)) and value >= 0:
                    setattr(self, "history_" + name, int(value))
        published = data.get("history_published_total")
        if isinstance(published, (int, float)) and published >= 0:
            self.history_published_total = min(int(published), self.store.added_total)

    def _save_state(self) -> None:
        data = {
            "last_ts": self.last_ts,
            "last_player": self.last_player,
            "history": {
                "count": self.history_count,
                "size": self.history_size,
                "ts": self.history_ts,
            },
            "history_published_total": self.history_published_total,
        }
        tmp = STATE_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
                fh.write("\n")
            os.replace(tmp, STATE_PATH)
        except OSError as exc:
            relay.debug(f"agregador: nao consegui salvar estado: {exc}")

    # -- status -------------------------------------------------------------

    def _status(self, now_ms: int) -> dict:
        now = time.monotonic()
        online: list[dict] = []
        for state in self.contrib.values():
            if now - state["seen"] <= OFFLINE_MS and state.get("fresh"):
                online.append(state)
        online.sort(key=lambda st: st["seen"], reverse=True)

        names: list[str] = []
        for state in online:
            player = state.get("player") or ""
            if player and player not in names:
                names.append(player)
        if names:
            self.last_player = names[0]
            player = ", ".join(names[:3])
            if len(names) > 3:
                player += f" +{len(names) - 3}"
        else:
            player = self.last_player

        return {
            "ok": True,
            "fresh": bool(online),
            "updated": now_ms,
            "player": player,
            "probe": "agregador",
            "contributors": len(online),
            "msgs": len(self.store.items),
        }

    # -- ingestao -----------------------------------------------------------

    def ingest(self, objects) -> int:
        accepted = self.store.ingest_many(objects)
        if not accepted:
            return 0
        changed_ranks = False
        for msg in accepted:
            if msg.get("type") == "session":
                continue
            if self.exalted.observe(msg):
                changed_ranks = True
            if self.bosses.observe(msg):
                changed_ranks = True
            if self.pvp.observe(msg):
                changed_ranks = True
        self.messages_dirty = True
        self.history_dirty = True
        if changed_ranks:
            self.ranks_dirty = True
        return len(accepted)

    # -- chegada de dados ---------------------------------------------------

    def handle(self, topic: str, payload: bytes) -> None:
        if topic == OUT_TOPIC:
            self._observe_output(payload)
            return
        prefix = CONTRIB_PREFIX + "/"
        if not topic.startswith(prefix):
            return
        rest = topic[len(prefix) :]
        if rest.endswith("/history"):
            kind = "history"
            contrib_id = rest[: -len("/history")]
        else:
            kind = "snapshot"
            contrib_id = rest
        if "/" in contrib_id or not CONTRIB_ID_RE.match(contrib_id):
            return
        if len(payload) > MAX_CONTRIB_BYTES:
            self._warn_once(f"grande:{contrib_id}", f"contribuidor {contrib_id}: pacote grande demais")
            return
        public_key = self.keys.get(contrib_id)
        if not public_key:
            self._warn_once(
                f"sem-chave:{contrib_id}",
                f"contribuidor {contrib_id} sem chave cadastrada (use --add-key)",
            )
            return
        parsed = split_signed(payload)
        if parsed is None:
            return
        sig, data = parsed
        if not verify_signature(public_key, sig, data):
            self._warn_once(
                f"assinatura:{contrib_id}",
                f"contribuidor {contrib_id}: assinatura invalida (ignorado)",
            )
            return
        if data[:2] == b"\x1f\x8b":
            try:
                data = gzip.decompress(data)
            except OSError:
                return
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(obj, dict) or obj.get("v") != 1:
            return
        msgs = obj.get("msgs")
        if not isinstance(msgs, list):
            return
        if kind == "history":
            self._handle_history(contrib_id, msgs)
        else:
            self._handle_snapshot(contrib_id, obj, msgs)

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        relay.log(message)

    def _handle_snapshot(self, contrib_id: str, obj: dict, msgs: list) -> None:
        status = obj.get("status") if isinstance(obj.get("status"), dict) else {}
        fresh = bool(status.get("fresh"))
        # Snapshot retido pode ser antigo (PC desligado): nao marca como online
        # so porque o broker entregou a ultima copia.
        when = obj.get("ts")
        if isinstance(when, (int, float)) and when > 0:
            age_ms = int(time.time() * 1000) - int(when)
            if age_ms > OFFLINE_MS * 1000:
                fresh = False
        player = status.get("player") if isinstance(status.get("player"), str) else ""
        player = player[:64]
        previous = self.contrib.get(contrib_id)
        self.contrib[contrib_id] = {
            "seen": time.monotonic(),
            "fresh": fresh,
            "player": player,
        }
        if previous is None:
            relay.log(f"contribuidor {contrib_id}: conectado ({'jogo aberto' if fresh else 'jogo fechado'})")
        elif previous.get("fresh") != fresh or previous.get("player") != player:
            relay.log(
                f"contribuidor {contrib_id}: "
                f"{'jogo aberto' if fresh else 'jogo fechado'}"
                + (f" ({player})" if player else "")
            )
        if fresh and player:
            self.last_player = player
        if previous is None or previous.get("fresh") != fresh or previous.get("player") != player:
            self.status_dirty = True
        self.ingest(msgs[:MAX_CONTRIB_MESSAGES])

    def _handle_history(self, contrib_id: str, msgs: list) -> None:
        if len(msgs) > MAX_CONTRIB_MESSAGES:
            msgs = msgs[:MAX_CONTRIB_MESSAGES]
        added = self.ingest(msgs)
        if added:
            relay.debug(f"contribuidor {contrib_id}: {added} mensagens novas pelo historico")

    def _observe_output(self, payload: bytes) -> None:
        """Aprende o maior 'ts' ja publicado para o site nunca ignorar o nosso."""
        parsed = split_signed(payload)
        if parsed is None:
            return
        try:
            obj = json.loads(parsed[1])
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        ts = obj.get("ts") if isinstance(obj, dict) else None
        if not isinstance(ts, (int, float)):
            return
        now = int(time.time() * 1000)
        if 0 < ts <= now + 3600000:
            self.last_ts = max(self.last_ts, int(ts))

    # -- publicacao ---------------------------------------------------------

    def build_snapshot(self) -> bytes:
        now = int(time.time() * 1000)
        now = max(now, self.last_ts + 1)
        self.last_ts = now
        obj = {
            "v": 1,
            "ts": now,
            "status": self._status(now),
            "exalted": self.exalted.payload(),
            "bosses": self.bosses.payload(),
            "pvp": self.pvp.payload(),
            "history": {
                "ts": self.history_ts,
                "count": self.history_count,
                "size": self.history_size,
                "max": MAX_HISTORY_MESSAGES,
            },
            "msgs": self.store.snapshot(relay.MAX_MESSAGES),
        }
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        signature = relay.sign(payload)
        return signature.encode("ascii") + b"\n" + payload

    def build_history(self) -> tuple[bytes, int, int]:
        now = int(time.time() * 1000)
        msgs = [dict(msg) for msg in self.store.items]
        while True:
            obj = {"v": 1, "kind": "history", "ts": now, "msgs": msgs}
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            packed = gzip.compress(raw, 6, mtime=0)
            if len(packed) <= MAX_HISTORY_BYTES or len(msgs) <= 1:
                break
            msgs = msgs[max(1, len(msgs) // 10) :]
        signature = relay.sign(packed)
        return signature.encode("ascii") + b"\n" + packed, len(msgs), len(packed)

    def publish_snapshot(self) -> bool:
        payload = self.build_snapshot()
        results = [ep.publish(payload, OUT_TOPIC, retain=True) for ep in self.endpoints]
        ok = any(results)
        if relay.DEBUG or not ok:
            relay.log(
                f"snapshot {len(payload)} bytes, msgs={min(len(self.store.items), relay.MAX_MESSAGES)}, "
                f"online={self._status(int(time.time() * 1000))['contributors']}, brokers={results}"
            )
        self.exalted.save()
        self.bosses.save()
        self.pvp.save()
        self._save_state()
        return ok

    def publish_history(self) -> bool:
        payload, count, size = self.build_history()
        results = [ep.publish(payload, HISTORY_TOPIC, retain=True) for ep in self.endpoints]
        now = int(time.time() * 1000)
        self.history_count = count
        self.history_size = size
        self.history_ts = now
        self.history_published_total = self.store.added_total
        self.history_dirty = False
        relay.log(
            f"historico {count} msgs, {size} bytes comprimidos, "
            f"topico {HISTORY_TOPIC}, brokers={results}"
        )
        self._save_state()
        return any(results)

    # -- laco principal -----------------------------------------------------

    def _online_ids(self) -> tuple[str, ...]:
        now = time.monotonic()
        return tuple(
            sorted(
                contrib_id
                for contrib_id, state in self.contrib.items()
                if now - state["seen"] <= OFFLINE_MS and state.get("fresh")
            )
        )

    def service(self, timeout: float = 0.15) -> None:
        for endpoint in self.endpoints:
            for topic, payload in endpoint.service(timeout / max(1, len(self.endpoints))):
                try:
                    self.handle(topic, payload)
                except Exception as exc:  # noqa: BLE001
                    relay.log(f"agregador: erro ao processar {topic}: {type(exc).__name__}: {exc}")

    def run(self, seconds: float | None = None) -> None:
        relay.log("agregador iniciado")
        relay.log(f"topico do site: {OUT_TOPIC}")
        relay.log(f"historico: {HISTORY_TOPIC}")
        relay.log(f"topicos dos contribuidores: {CONTRIB_PREFIX}/<id>")
        relay.log(f"brokers: {', '.join(h for h, _ in relay.BROKERS)}")
        relay.log(f"chave: {KEY_PATH} (publica: {relay.public_key_b64()[:24]}...)")
        relay.log(f"dados: {AGG_DIR}")
        keys = self.keys.all()
        relay.log(
            f"contribuidores cadastrados: {len(keys)}"
            + (f" ({', '.join(sorted(keys))})" if keys else " (nenhum; use --add-key)")
        )
        if self.store.items:
            relay.log(
                f"historico local: {len(self.store.items)} mensagens, "
                f"{self.exalted.count} Exalted, {self.pvp.total} PvP, {self.bosses.total} bosses"
            )

        started = time.monotonic()
        startup_until = started + (seconds if seconds is not None else 3.0)
        while time.monotonic() < startup_until:
            self.service(0.2)

        self.publish_history()
        ok = self.publish_snapshot()
        last_publish = time.monotonic()
        last_history = last_publish
        last_online = self._online_ids()
        self.messages_dirty = False
        self.ranks_dirty = False
        self.status_dirty = False
        self.publish_pending = not ok

        try:
            while True:
                self.service(0.15)
                now = time.monotonic()
                online = self._online_ids()
                if online != last_online:
                    last_online = online
                    self.status_dirty = True

                due = False
                if self.publish_pending or self.status_dirty:
                    due = True
                elif (self.messages_dirty or self.ranks_dirty) and now - last_publish >= MIN_PUBLISH_S:
                    due = True
                elif now - last_publish >= HEARTBEAT_S:
                    due = True
                if due:
                    ok = self.publish_snapshot()
                    last_publish = now
                    self.publish_pending = not ok
                    self.messages_dirty = False
                    self.ranks_dirty = False
                    self.status_dirty = False

                since_history = self.store.added_total - self.history_published_total
                elapsed_history = now - last_history
                history_due = False
                if since_history > 0:
                    if elapsed_history >= HISTORY_HEARTBEAT_S:
                        history_due = True
                    elif (
                        since_history >= HISTORY_PUBLISH_EVERY
                        and elapsed_history >= HISTORY_MIN_S
                    ):
                        history_due = True
                    elif self.history_dirty and elapsed_history >= HISTORY_PUBLISH_S:
                        history_due = True
                elif elapsed_history >= HISTORY_HEARTBEAT_S:
                    history_due = True
                if history_due:
                    self.publish_history()
                    last_history = now

                if seconds is not None and now - started >= seconds:
                    break
        except KeyboardInterrupt:
            pass
        finally:
            if self.store.added_total > self.history_published_total:
                try:
                    self.publish_history()
                except Exception as exc:  # noqa: BLE001
                    relay.debug(f"agregador: falha ao publicar historico final: {exc}")
            self._save_state()
            self.exalted.save()
            self.bosses.save()
            self.pvp.save()
            for endpoint in self.endpoints:
                endpoint.close()
            relay.log("agregador encerrado")


# ---------------------------------------------------------------------------
# Linha de comando
# ---------------------------------------------------------------------------

def main() -> int:
    global OUT_TOPIC, BASE_TOPIC, CONTRIB_PREFIX, HISTORY_TOPIC, KEY_PATH

    parser = argparse.ArgumentParser(description="Agregador de sondas do chat do Project Jade")
    parser.add_argument("--topic", help="topico do site (padrao: o topico publico)")
    parser.add_argument("--prefix", help="prefixo dos topicos dos contribuidores")
    parser.add_argument("--print-key", action="store_true", help="mostra a chave publica do agregador")
    parser.add_argument("--list-keys", action="store_true", help="lista contribuidores cadastrados")
    parser.add_argument(
        "--add-key",
        nargs="+",
        metavar="ID [CHAVE]",
        help="cadastra a chave publica de um contribuidor (chave via stdin se omitida)",
    )
    parser.add_argument("--once", action="store_true", help="roda por alguns segundos, publica e sai")
    parser.add_argument("--seconds", type=float, default=5.0, help="duracao do --once")
    args = parser.parse_args()

    if args.topic:
        OUT_TOPIC = args.topic.strip().strip("/")
        BASE_TOPIC = OUT_TOPIC[:-6] if OUT_TOPIC.endswith("/state") else OUT_TOPIC
        CONTRIB_PREFIX = (args.prefix or (BASE_TOPIC + "/contrib")).strip().strip("/")
        HISTORY_TOPIC = OUT_TOPIC + "/history"
    elif args.prefix:
        CONTRIB_PREFIX = args.prefix.strip().strip("/")

    if args.list_keys:
        keys = read_keys(KEYS_PATH)
        if not keys:
            print(f"nenhum contribuidor cadastrado em {KEYS_PATH}")
        for name in sorted(keys):
            print(f"{name}: {keys[name][:32]}...")
        return 0

    if args.add_key:
        if len(args.add_key) not in (1, 2):
            print("uso: --add-key ID [CHAVE_PUBLICA_BASE64]", file=sys.stderr)
            return 2
        name = args.add_key[0].strip()
        if not CONTRIB_ID_RE.match(name):
            print("id invalido: use letras, numeros, ponto, hifen ou _", file=sys.stderr)
            return 2
        raw = args.add_key[1] if len(args.add_key) == 2 else sys.stdin.read()
        try:
            key = normalize_public_key(raw)
        except ValueError:
            print("chave publica invalida (esperado base64 DER)", file=sys.stderr)
            return 2
        keys = read_keys(KEYS_PATH)
        keys[name] = key
        write_keys(KEYS_PATH, keys)
        print(f"chave de '{name}' cadastrada em {KEYS_PATH}")
        return 0

    relay.ensure_key()
    try:
        os.chmod(KEY_PATH, 0o600)
    except OSError:
        pass

    if args.print_key:
        print(relay.public_key_b64())
        return 0

    aggregator = Aggregator()
    signal.signal(
        signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt)
    )
    aggregator.run(args.seconds if args.once else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
