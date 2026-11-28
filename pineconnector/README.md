# PineConnector Algo-Trading Template

Pine Script v6 Strategie, die TradingView-Signale über **PineConnector** automatisch an **MetaTrader 4/5** schickt.

```
TradingView-Strategie ──Alarm/Webhook──► PineConnector ──► EA in MT4/MT5 ──► Broker
```

## Setup

1. **Pine-Editor**: `PineConnector_Strategy_Template.pine` einfügen, speichern, auf den Chart legen.
2. **Einstellungen → Inputs**:
   - `Lizenz-ID`: deine PineConnector License ID
   - `MetaTrader-Symbol`: nur nötig, wenn dein Broker anders heißt (z.B. `EURUSD.r`, `GER40`, `XAUUSD.m`)
   - `Risk / Volumen`: Bedeutung hängt von der EA-Einstellung *Volume Type* ab (Lots, % Balance …)
   - `Pip-Größe`: bei Forex automatisch. Bei Indizes/Gold/Krypto **manuell prüfen**, damit SL/TP im MT stimmen.
3. **Alarm erstellen** (Uhr-Symbol):
   - Bedingung: `PineConnector Algo Template` → *Order fills only* (bzw. Standard)
   - Nachricht: `{{strategy.order.alert_message}}`
   - Benachrichtigungen → Webhook-URL: `https://webhook.pineconnector.com`
   - Ablauf: „Unbegrenzt“ (sofern dein Plan das erlaubt)
4. **MetaTrader**: PineConnector-EA auf **einen** Chart ziehen, gleiche Lizenz-ID, *Algo Trading* aktivieren.
5. Zuerst auf einem **Demo-Konto** testen.

## Gesendete Nachrichten

| Ereignis | Beispiel |
|---|---|
| Long-Einstieg | `6012345,closeshortbuy,EURUSD,risk=1,sl=18.5,tp=37,betrigger=18.5,beoffset=0,comment="PCAlgo"` |
| Short-Einstieg | `6012345,closelongsell,EURUSD,risk=1,sl=18.5,tp=37,...` |
| Exit-Signal / Session-Ende | `6012345,closelong,EURUSD` |

- SL/TP werden in **Pips** mitgeschickt und laufen im MT beim Broker, deshalb senden die `strategy.exit`-Orders keinen Alarm.
- `reverseMode` (Standard an) schließt die Gegenposition und eröffnet im selben Befehl die neue.
- Optional: Break-Even (`betrigger`), Trailing-Stop (`trailtrig/traildist/trailstep`), Spread-Filter (`spread`).

## Eigene Strategie einsetzen

Ersetze im Abschnitt `SIGNAL-LOGIK` nur `longSignal`, `shortSignal` (und optional `exitLong`/`exitShort`).
Order-Handling, Alarm-Nachrichten, Risiko und Filter bleiben gleich.

## Hinweise

- Die EMA-Cross-Logik ist **nur ein Beispiel**. Backtest EURUSD 1h, 2023–2026, Standardwerte: −0,55 %, Profit Factor 0,85, 279 Trades. Das ist **keine profitable Strategie**.
- Signale werden erst bei Kerzenschluss ausgelöst (`barstate.isconfirmed`) → kein Repainting.
- Prüfe die PineConnector-Doku für deine EA-Version: Syntax und Parameter können sich ändern.
- Algo-Trading birgt Verlustrisiko. Erst Demo, dann mit kleinem Risiko live.

## Ohne PineConnector-Abo

Unter `bridge/` liegt eine selbst gehostete Alternative: Python-Webhook-Server und MT5-EA.
Diese Strategie funktioniert damit unverändert. Statt der Lizenz-ID trägst du dein Bridge-Secret ein,
und die Webhook-URL ist die deines eigenen Servers. Details: `bridge/README.md`.
