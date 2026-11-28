#!/usr/bin/env python3
"""
TV-MT Bridge Server
===================
Empfängt TradingView-Webhook-Alarme und stellt sie dem MetaTrader-EA
(TVBridge_EA.mq5) zur Abholung bereit.

    TradingView --POST /webhook--> Server (SQLite-Queue) <--GET /poll-- MT5-EA

Nur Python-Standardbibliothek, keine Abhängigkeiten.

Nachrichtenformat (kompatibel zur PineConnector-Syntax):
    <SECRET>,<befehl>,<symbol>[,param=wert,...]
    z.B.  meinGeheimnis,buy,EURUSD,risk=1,sl=20,tp=40,comment="PCAlgo"

Start:
    python3 tv_bridge_server.py --secret meinGeheimnis --port 80

Konfiguration auch per Umgebungsvariablen:
    BRIDGE_SECRET, BRIDGE_HOST, BRIDGE_PORT, BRIDGE_DB, BRIDGE_TV_IPS_ONLY=1
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# Offizielle Absender-IPs der TradingView-Webhooks
TRADINGVIEW_IPS = {"52.89.214.238", "34.212.75.30", "54.218.53.128", "52.32.178.7"}

VALID_COMMANDS = {
    "buy", "sell",
    "closelong", "closeshort", "closeall",
    "closelongsell", "closeshortbuy",
    "closelongbuy", "closeshortsell",
}

MAX_BODY = 4096
log = logging.getLogger("tvbridge")


# --------------------------------------------------------------------- Parsing
def split_fields(msg: str) -> list[str]:
    """Trennt an Kommas, respektiert "Anführungszeichen" (für comment=...)."""
    fields, cur, quoted = [], [], False
    for ch in msg:
        if ch == '"':
            quoted = not quoted
            continue
        if ch == "," and not quoted:
            fields.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    fields.append("".join(cur).strip())
    return fields


def parse_signal(raw: str, secret: str) -> dict:
    """Prüft und zerlegt eine Alarm-Nachricht. Wirft ValueError bei Fehlern."""
    raw = raw.strip()
    if not raw:
        raise ValueError("leere Nachricht")
    # Mehrzeilige Alarme: nur erste Zeile verwenden
    raw = raw.splitlines()[0].strip()
    f = split_fields(raw)
    if len(f) < 3:
        raise ValueError("zu wenige Felder (erwartet: secret,befehl,symbol)")
    if f[0] != secret:
        raise PermissionError("falsches Secret")
    cmd = f[1].lower()
    if cmd not in VALID_COMMANDS:
        raise ValueError(f"unbekannter Befehl: {cmd}")
    symbol = f[2]
    if not symbol:
        raise ValueError("Symbol fehlt")
    params: dict[str, str] = {}
    for p in f[3:]:
        if not p:
            continue
        if "=" not in p:
            raise ValueError(f"ungültiger Parameter: {p}")
        k, v = p.split("=", 1)
        params[k.strip().lower()] = v.strip()
    for k in ("risk", "sl", "tp", "betrigger", "beoffset", "trailtrig", "traildist", "trailstep", "spread"):
        if k in params:
            float(params[k])  # ValueError bei Unsinn
    return {"cmd": cmd, "symbol": symbol, "params": params}


def to_ea_line(sig_id: int, created: float, sig: dict) -> str:
    """Einfaches Zeilenformat für den EA: id|zeit|befehl|symbol|k=v;k=v"""
    params = ";".join(f"{k}={v.replace(';', ' ').replace('|', ' ')}" for k, v in sig["params"].items())
    return f"{sig_id}|{int(created)}|{sig['cmd']}|{sig['symbol']}|{params}"


# --------------------------------------------------------------------- Storage
class Store:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created REAL NOT NULL,
                raw TEXT NOT NULL,
                parsed TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',   -- pending|delivered|done|error
                delivered REAL,
                result TEXT
            )"""
        )
        self.db.commit()

    def add(self, raw: str, sig: dict) -> int:
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO signals (created, raw, parsed) VALUES (?,?,?)",
                (time.time(), raw, json.dumps(sig)),
            )
            self.db.commit()
            return cur.lastrowid

    def take_pending(self, limit: int = 20) -> list[tuple[int, float, dict]]:
        """At-most-once: Signale werden beim Abholen als 'delivered' markiert,
        damit eine Order nie doppelt ausgeführt wird."""
        with self.lock:
            rows = self.db.execute(
                "SELECT id, created, parsed FROM signals WHERE status='pending' ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
            now = time.time()
            for r in rows:
                self.db.execute("UPDATE signals SET status='delivered', delivered=? WHERE id=?", (now, r[0]))
            self.db.commit()
        return [(r[0], r[1], json.loads(r[2])) for r in rows]

    def ack(self, sig_id: int, ok: bool, result: str) -> None:
        with self.lock:
            self.db.execute(
                "UPDATE signals SET status=?, result=? WHERE id=?",
                ("done" if ok else "error", result[:500], sig_id),
            )
            self.db.commit()

    def recent(self, n: int = 50) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, created, raw, status, result FROM signals ORDER BY id DESC LIMIT ?", (n,)
            ).fetchall()
        return [
            {"id": r[0], "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r[1])),
             "raw": r[2], "status": r[3], "result": r[4]}
            for r in rows
        ]


# --------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "TVBridge/1.0"
    cfg: dict = {}
    store: Store

    def log_message(self, fmt, *args):  # eigenes Logging
        log.debug("%s %s", self.client_address[0], fmt % args)

    def _reply(self, code: int, body: str, ctype: str = "text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _client_ip(self) -> str:
        # Hinter einem Reverse-Proxy (Caddy/Nginx) die echte IP aus X-Forwarded-For
        if self.cfg.get("trust_proxy"):
            xff = self.headers.get("X-Forwarded-For")
            if xff:
                return xff.split(",")[0].strip()
        return self.client_address[0]

    def _key_ok(self, qs: dict) -> bool:
        return qs.get("key", [""])[0] == self.cfg["secret"]

    # TradingView -> Server
    def do_POST(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)

        if url.path == "/webhook":
            ip = self._client_ip()
            if self.cfg.get("tv_ips_only") and ip not in TRADINGVIEW_IPS:
                log.warning("Webhook von fremder IP abgelehnt: %s", ip)
                return self._reply(403, "forbidden")
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._reply(413, "too large")
            raw = self.rfile.read(length).decode("utf-8", "replace")
            if not raw.strip():
                # z.B. strategy.exit ohne alert_message -> bewusst ignorieren
                return self._reply(200, "ignored (empty)")
            try:
                sig = parse_signal(raw, self.cfg["secret"])
            except PermissionError:
                log.warning("Falsches Secret von %s", ip)
                return self._reply(401, "unauthorized")
            except ValueError as e:
                log.warning("Ungültiges Signal von %s: %s | %r", ip, e, raw[:200])
                return self._reply(400, f"bad signal: {e}")
            sig_id = self.store.add(raw.replace(self.cfg["secret"], "***", 1), sig)
            log.info("Signal #%d: %s %s %s", sig_id, sig["cmd"], sig["symbol"], sig["params"])
            return self._reply(200, f"queued {sig_id}")

        if url.path == "/ack":
            if not self._key_ok(qs):
                return self._reply(401, "unauthorized")
            try:
                sig_id = int(qs.get("id", ["0"])[0])
            except ValueError:
                return self._reply(400, "bad id")
            ok = qs.get("ok", ["1"])[0] == "1"
            length = int(self.headers.get("Content-Length") or 0)
            result = self.rfile.read(min(length, MAX_BODY)).decode("utf-8", "replace") if length else ""
            self.store.ack(sig_id, ok, result)
            (log.info if ok else log.error)("Signal #%d %s: %s", sig_id, "OK" if ok else "FEHLER", result)
            return self._reply(200, "ok")

        return self._reply(404, "not found")

    # EA -> Server
    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)

        if url.path == "/health":
            return self._reply(200, "ok")

        if url.path == "/poll":
            if not self._key_ok(qs):
                return self._reply(401, "unauthorized")
            items = self.store.take_pending()
            lines = [to_ea_line(i, c, s) for i, c, s in items]
            return self._reply(200, "\n".join(lines))

        if url.path == "/log":
            if not self._key_ok(qs):
                return self._reply(401, "unauthorized")
            return self._reply(200, json.dumps(self.store.recent(), indent=2, ensure_ascii=False),
                               "application/json; charset=utf-8")

        return self._reply(404, "not found")


def main():
    ap = argparse.ArgumentParser(description="TradingView -> MetaTrader Bridge Server")
    ap.add_argument("--secret", default=os.environ.get("BRIDGE_SECRET", ""))
    ap.add_argument("--host", default=os.environ.get("BRIDGE_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("BRIDGE_PORT", "80")))
    ap.add_argument("--db", default=os.environ.get("BRIDGE_DB", "tv_bridge.db"))
    ap.add_argument("--tv-ips-only", action="store_true",
                    default=os.environ.get("BRIDGE_TV_IPS_ONLY") == "1",
                    help="Webhooks nur von TradingView-IPs annehmen")
    ap.add_argument("--trust-proxy", action="store_true",
                    help="X-Forwarded-For auswerten (nur hinter eigenem Reverse-Proxy)")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    if len(a.secret) < 12:
        ap.error("Bitte ein Secret mit mindestens 12 Zeichen setzen (--secret oder BRIDGE_SECRET)")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", a.secret):
        ap.error("Secret darf nur Buchstaben, Ziffern, - und _ enthalten")

    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    Handler.cfg = {"secret": a.secret, "tv_ips_only": a.tv_ips_only, "trust_proxy": a.trust_proxy}
    Handler.store = Store(a.db)
    httpd = ThreadingHTTPServer((a.host, a.port), Handler)
    log.info("TV Bridge läuft auf %s:%d (TV-IP-Filter: %s)", a.host, a.port, a.tv_ips_only)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
