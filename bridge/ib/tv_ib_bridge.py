#!/usr/bin/env python3
"""
TV-IB Bridge
============
TradingView-Alarm --Webhook--> dieser Server --TWS API--> IB Gateway/TWS --> Interactive Brokers

Gleiches Nachrichtenformat wie die MT5-Bridge / PineConnector:
    <SECRET>,<befehl>,<symbol>[,risk=..,sl=..,tp=..,traildist=..,comment=..]

Start (Paper-Konto, IB Gateway läuft lokal auf Port 4002):
    pip install ib_async
    python3 tv_ib_bridge.py --config config.json

Testmodus ohne IB (zeigt nur, was passieren würde):
    python3 tv_ib_bridge.py --config config.json --dry-run

Sicherheit: Ohne "allow_live": true handelt die Bridge NUR auf Paper-Konten (Kontonummer DU...).
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import logging
import math
import os
import queue
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
from tv_bridge_server import TRADINGVIEW_IPS, parse_signal  # noqa: E402

log = logging.getLogger("tvib")

DEFAULTS = {
    "secret": "",
    "host": "0.0.0.0",
    "port": 80,
    "tv_ips_only": True,
    "trust_proxy": False,
    "ib_host": "127.0.0.1",
    "ib_port": 4002,            # IB Gateway Paper = 4002, TWS Paper = 7497
    "client_id": 17,
    "account": "",              # leer = erstes Konto
    "allow_live": False,        # True nur, wenn du wirklich echtes Geld handeln willst
    "volume_mode": "qty",       # "qty" = risk ist Stückzahl/Kontrakte, "risk_percent" = % vom Konto (braucht sl)
    "default_risk": 1,
    "max_qty": 100,             # Obergrenze pro Order
    "max_positions": 5,
    "max_signal_age": 60,       # Sekunden; ältere Signale (z.B. nach Verbindungsabbruch) verwerfen
    "fill_timeout": 30,
    "outside_rth": False,       # SL/TP auch außerhalb der regulären Handelszeiten
    "allowed_symbols": [],      # leer = alle
    "symbols": {},
    "telegram_token": "",       # Bot-Token von @BotFather (leer = aus)
    "telegram_chat_id": "",     # deine Chat-ID
}

FX = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "SEK", "NOK", "DKK", "HKD", "SGD", "MXN", "PLN", "CZK", "HUF", "ZAR", "TRY", "CNH"}


def load_config(path: str | None) -> dict:
    cfg = dict(DEFAULTS)
    if path:
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    if os.environ.get("BRIDGE_SECRET"):
        cfg["secret"] = os.environ["BRIDGE_SECRET"]
    return cfg


def telegram(cfg: dict, text: str) -> None:
    """Sendet eine Telegram-Nachricht im Hintergrund (blockiert den Handel nie)."""
    token, chat = cfg.get("telegram_token"), cfg.get("telegram_chat_id")
    if not token or not chat:
        return

    def _send():
        import urllib.request
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode(),
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=10).read()
        except Exception as e:  # noqa: BLE001
            log.warning("Telegram-Versand fehlgeschlagen: %s", e)

    threading.Thread(target=_send, daemon=True).start()


def clean_ticker(tv: str) -> str:
    """'NASDAQ:AAPL' -> 'AAPL'"""
    return tv.split(":")[-1].strip().upper()


def default_spec(tv: str) -> dict:
    """Leitet einen Kontrakt aus dem TradingView-Ticker ab, falls nicht in config.symbols."""
    t = clean_ticker(tv)
    if len(t) == 6 and t.isalpha() and t[:3] in FX and t[3:] in FX:
        return {"secType": "CASH", "symbol": t[:3], "currency": t[3:], "exchange": "IDEALPRO"}
    if t.endswith("1!") or t.endswith("2!"):
        raise ValueError(f"Future {tv}: bitte in config.json unter 'symbols' eintragen (Börse/Währung)")
    return {"secType": "STK", "symbol": t, "exchange": "SMART", "currency": "USD"}


# --------------------------------------------------------------------- Ausführung
class Executor:
    """Läuft in einem eigenen Thread mit eigener asyncio-Loop (ib_async-Anforderung)."""

    def __init__(self, cfg: dict, q: "queue.Queue", results: collections.deque, dry_run: bool):
        self.cfg, self.q, self.results, self.dry = cfg, q, results, dry_run
        self.ib = None
        self.account = ""
        self.cache: dict[str, tuple] = {}
        self.warned_be = False

    # ----------------------------------------------------------- Verbindung
    def connect(self) -> bool:
        from ib_async import IB
        if self.ib is None:
            self.ib = IB()
        if self.ib.isConnected():
            return True
        try:
            self.ib.connect(self.cfg["ib_host"], self.cfg["ib_port"], clientId=self.cfg["client_id"], timeout=10)
        except Exception as e:  # noqa: BLE001
            log.error("IB-Verbindung fehlgeschlagen (%s:%s): %s", self.cfg["ib_host"], self.cfg["ib_port"], e)
            return False
        accounts = self.ib.managedAccounts()
        self.account = self.cfg["account"] or (accounts[0] if accounts else "")
        if self.account not in accounts:
            log.error("Konto %s nicht gefunden. Verfügbar: %s", self.account, accounts)
            self.ib.disconnect()
            return False
        is_paper = self.account.startswith(("DU", "DF"))
        if not is_paper and not self.cfg["allow_live"]:
            log.error("Konto %s ist KEIN Paper-Konto. Abbruch (allow_live=false).", self.account)
            self.ib.disconnect()
            sys.exit(2)
        self.cache.clear()
        log.info("Verbunden mit IB, Konto %s (%s)", self.account, "PAPER" if is_paper else "LIVE!")
        telegram(self.cfg, f"🔌 TV-IB Bridge verbunden mit Konto {self.account} ({'PAPER' if is_paper else 'LIVE'})")
        return True

    def run(self):
        asyncio.set_event_loop(asyncio.new_event_loop())
        last_try = 0.0
        while True:
            if not self.dry and not (self.ib and self.ib.isConnected()):
                if time.time() - last_try > 10:
                    last_try = time.time()
                    self.connect()
                time.sleep(0.5)
                continue
            try:
                sig = self.q.get(timeout=0.2) if self.dry else self.q.get_nowait()
            except queue.Empty:
                if not self.dry:
                    self.ib.sleep(0.2)
                continue
            age = time.time() - sig["received"]
            if age > self.cfg["max_signal_age"]:
                self.report(sig, False, f"verworfen: {age:.0f}s alt")
                continue
            try:
                ok, msg = self.handle(sig)
            except Exception as e:  # noqa: BLE001
                log.exception("Fehler bei Signal #%s", sig["id"])
                ok, msg = False, f"Fehler: {e}"
            self.report(sig, ok, msg)

    def report(self, sig, ok, msg):
        (log.info if ok else log.error)("#%s %s %s -> %s", sig["id"], sig["cmd"], sig["symbol"], msg)
        self.results.appendleft({
            "id": sig["id"], "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "signal": f'{sig["cmd"]} {sig["symbol"]} {sig["params"]}', "ok": ok, "result": msg,
        })
        telegram(self.cfg, f'{"✅" if ok else "❌"} #{sig["id"]} {sig["cmd"].upper()} {sig["symbol"]}\n{msg}')

    # ----------------------------------------------------------- Kontrakte
    def resolve(self, tv: str):
        """-> (contract, minTick, multiplier, pip)"""
        if tv in self.cache:
            return self.cache[tv]
        from ib_async import ContFuture, Contract, Future
        spec = dict(self.cfg["symbols"].get(tv) or self.cfg["symbols"].get(clean_ticker(tv)) or default_spec(tv))
        pip_override = spec.pop("pip", None)
        if spec.get("secType") == "CONTFUT":
            # Endlos-Future (z.B. ES1!) -> aktueller Frontmonat
            details = self.ib.reqContractDetails(ContFuture(**{k: v for k, v in spec.items() if k != "secType"}))
            if not details:
                raise ValueError(f"kein Future-Kontrakt für {tv}")
            contract = Future(conId=details[0].contract.conId)
        else:
            contract = Contract(**spec)
        qualified = self.ib.qualifyContracts(contract)
        if not qualified:
            raise ValueError(f"Kontrakt nicht gefunden: {spec}")
        contract = qualified[0]
        details = self.ib.reqContractDetails(contract)
        min_tick = details[0].minTick if details else 0.01
        mult = float(contract.multiplier or 1)
        if pip_override:
            pip = float(pip_override)
        elif contract.secType == "CASH":
            pip = 0.01 if contract.currency == "JPY" else 0.0001
        else:
            pip = min_tick
        self.cache[tv] = (contract, min_tick, mult, pip)
        log.info("Kontrakt %s -> %s %s (%s) tick=%s mult=%s pip=%s", tv, contract.secType,
                 contract.localSymbol, contract.exchange, min_tick, mult, pip)
        return self.cache[tv]

    @staticmethod
    def rnd(price: float, tick: float) -> float:
        return round(round(price / tick) * tick, 10)

    # ----------------------------------------------------------- Signale
    def handle(self, sig) -> tuple[bool, str]:
        cmd = sig["cmd"]
        close_long = cmd in ("closelong", "closeall", "closelongsell", "closelongbuy")
        close_short = cmd in ("closeshort", "closeall", "closeshortbuy", "closeshortsell")
        open_buy = cmd in ("buy", "closeshortbuy", "closelongbuy")
        open_sell = cmd in ("sell", "closelongsell", "closeshortsell")

        allowed = self.cfg["allowed_symbols"]
        if allowed and sig["symbol"] not in allowed and clean_ticker(sig["symbol"]) not in allowed:
            return False, "Symbol nicht erlaubt"

        if self.dry:
            return True, f"[DRY-RUN] close_long={close_long} close_short={close_short} buy={open_buy} sell={open_sell}"

        contract, tick, mult, pip = self.resolve(sig["symbol"])
        msgs = []
        if close_long or close_short:
            msgs.append(self.close(contract, close_long, close_short))
        ok = True
        if open_buy or open_sell:
            ok, m = self.open(sig, contract, tick, mult, pip, open_buy)
            msgs.append(m)
        return ok, " | ".join(msgs)

    def position(self, contract) -> float:
        for p in self.ib.positions(self.account):
            if p.contract.conId == contract.conId:
                return p.position
        return 0.0

    def wait_fill(self, trade) -> bool:
        t0 = time.time()
        while not trade.isDone() and time.time() - t0 < self.cfg["fill_timeout"]:
            self.ib.sleep(0.2)
        return trade.orderStatus.status == "Filled"

    def close(self, contract, close_long: bool, close_short: bool) -> str:
        from ib_async import MarketOrder
        pos = self.position(contract)
        if not ((pos > 0 and close_long) or (pos < 0 and close_short)):
            return "nichts zu schließen"
        # offene SL/TP-Orders dieses Kontrakts stornieren
        for t in self.ib.openTrades():
            if t.contract.conId == contract.conId and t.order.account in ("", self.account):
                self.ib.cancelOrder(t.order)
        self.ib.sleep(0.5)
        trade = self.ib.placeOrder(contract, MarketOrder("SELL" if pos > 0 else "BUY", abs(pos), account=self.account))
        if not self.wait_fill(trade):
            return f"Schließen NICHT gefüllt ({trade.orderStatus.status})"
        self.ib.sleep(0.5)
        return f"{'Long' if pos > 0 else 'Short'} {abs(pos):g} geschlossen @ {trade.orderStatus.avgFillPrice}"

    def net_liq(self) -> float:
        for v in self.ib.accountValues(self.account):
            if v.tag == "NetLiquidation" and v.currency in ("BASE", "USD", "EUR"):
                return float(v.value)
        raise ValueError("NetLiquidation nicht verfügbar")

    def open(self, sig, contract, tick, mult, pip, is_buy) -> tuple[bool, str]:
        from ib_async import LimitOrder, MarketOrder, Order, StopOrder
        p = sig["params"]
        risk = float(p.get("risk", self.cfg["default_risk"]))
        sl = float(p.get("sl", 0))
        tp = float(p.get("tp", 0))
        trail = float(p.get("traildist", 0))
        ref = p.get("comment", "TVBridge")[:40]
        if "betrigger" in p and not self.warned_be:
            log.warning("betrigger (Break-Even) wird bei IB nicht unterstützt und ignoriert")
            self.warned_be = True

        open_pos = [x for x in self.ib.positions(self.account) if x.position != 0]
        if len(open_pos) >= self.cfg["max_positions"]:
            return False, "max. Positionen erreicht"

        if self.cfg["volume_mode"] == "risk_percent":
            if sl <= 0:
                return False, "risk_percent braucht sl="
            qty = math.floor(self.net_liq() * risk / 100 / (sl * pip * mult))
        else:
            qty = risk
        if contract.secType != "CASH":
            qty = math.floor(qty)
        qty = min(qty, self.cfg["max_qty"])
        if qty <= 0:
            return False, "Menge = 0"

        action, exit_action = ("BUY", "SELL") if is_buy else ("SELL", "BUY")
        trade = self.ib.placeOrder(contract, MarketOrder(action, qty, account=self.account, orderRef=ref))
        if not self.wait_fill(trade):
            if not trade.isDone():
                self.ib.cancelOrder(trade.order)
            return False, f"Einstieg nicht gefüllt ({trade.orderStatus.status})"
        fill = trade.orderStatus.avgFillPrice
        sign = 1 if is_buy else -1
        msg = f"{action} {qty:g} {contract.localSymbol} @ {fill}"

        # Schutz-Orders als OCA-Gruppe (eine ausgeführt -> andere storniert)
        oca = f"TVB{sig['id']}_{int(time.time())}"
        common = dict(account=self.account, tif="GTC", ocaGroup=oca, ocaType=1,
                      outsideRth=self.cfg["outside_rth"], orderRef=ref)
        if tp > 0:
            tp_px = self.rnd(fill + sign * tp * pip, tick)
            self.ib.placeOrder(contract, LimitOrder(exit_action, qty, tp_px, **common))
            msg += f" TP {tp_px}"
        if trail > 0:
            o = Order(action=exit_action, totalQuantity=qty, orderType="TRAIL",
                      auxPrice=self.rnd(trail * pip, tick), **common)
            if sl > 0:  # Start-Stop des Trailing = SL
                o.trailStopPrice = self.rnd(fill - sign * sl * pip, tick)
            self.ib.placeOrder(contract, o)
            msg += f" TRAIL {o.auxPrice}"
        elif sl > 0:
            sl_px = self.rnd(fill - sign * sl * pip, tick)
            self.ib.placeOrder(contract, StopOrder(exit_action, qty, sl_px, **common))
            msg += f" SL {sl_px}"
        return True, msg


# --------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "TVIBBridge/1.0"
    cfg: dict = {}
    q: "queue.Queue"
    results: collections.deque
    counter = 0
    lock = threading.Lock()

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    def _reply(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _ip(self):
        if self.cfg["trust_proxy"] and self.headers.get("X-Forwarded-For"):
            return self.headers["X-Forwarded-For"].split(",")[0].strip()
        return self.client_address[0]

    def do_POST(self):
        if urlparse(self.path).path != "/webhook":
            return self._reply(404, "not found")
        ip = self._ip()
        if self.cfg["tv_ips_only"] and ip not in TRADINGVIEW_IPS:
            log.warning("Webhook von fremder IP abgelehnt: %s", ip)
            return self._reply(403, "forbidden")
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        if not raw.strip():
            return self._reply(200, "ignored (empty)")
        try:
            sig = parse_signal(raw, self.cfg["secret"])
        except PermissionError:
            log.warning("Falsches Secret von %s", ip)
            return self._reply(401, "unauthorized")
        except ValueError as e:
            return self._reply(400, f"bad signal: {e}")
        with self.lock:
            Handler.counter += 1
            sig["id"] = Handler.counter
        sig["received"] = time.time()
        self.q.put(sig)
        return self._reply(200, f"queued {sig['id']}")

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/health":
            return self._reply(200, "ok")
        if url.path == "/log":
            if parse_qs(url.query).get("key", [""])[0] != self.cfg["secret"]:
                return self._reply(401, "unauthorized")
            return self._reply(200, json.dumps(list(self.results), indent=2, ensure_ascii=False),
                               "application/json; charset=utf-8")
        return self._reply(404, "not found")


def main():
    ap = argparse.ArgumentParser(description="TradingView -> Interactive Brokers Bridge")
    ap.add_argument("--config", help="Pfad zu config.json")
    ap.add_argument("--dry-run", action="store_true", help="ohne IB-Verbindung, nur loggen")
    ap.add_argument("--port", type=int, help="überschreibt config.port")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()

    cfg = load_config(a.config)
    if a.port:
        cfg["port"] = a.port
    if len(cfg["secret"]) < 12 or not re.fullmatch(r"[A-Za-z0-9_-]+", cfg["secret"]):
        ap.error("secret fehlt/ungültig (min. 12 Zeichen, nur A-Z a-z 0-9 - _)")

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("tv_ib_bridge.log", encoding="utf-8")])
    logging.getLogger("ib_async").setLevel(logging.WARNING)

    q: queue.Queue = queue.Queue()
    results: collections.deque = collections.deque(maxlen=200)
    ex = Executor(cfg, q, results, a.dry_run)
    threading.Thread(target=ex.run, daemon=True, name="ib-executor").start()

    Handler.cfg, Handler.q, Handler.results = cfg, q, results
    httpd = ThreadingHTTPServer((cfg["host"], cfg["port"]), Handler)
    log.info("TV-IB Bridge auf %s:%d %s", cfg["host"], cfg["port"], "(DRY-RUN)" if a.dry_run else "")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
