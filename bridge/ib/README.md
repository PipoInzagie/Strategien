# TV-IB Bridge: TradingView → Interactive Brokers (Paper-Konto)

```
Pine-Alarm ──Webhook──► tv_ib_bridge.py ──TWS API──► IB Gateway (Paper) ──► IB Demo-Konto
```

Gleiche Alarm-Nachrichten wie bei der MT5-Bridge. Die Pine-Strategie `pineconnector/PineConnector_Strategy_Template.pine` funktioniert unverändert.
**Schutz:** Die Bridge handelt nur auf Paper-Konten (Kontonummer beginnt mit `DU`), solange in der Config nicht `"allow_live": true` steht.

## Schritt 1: IB Paper-Konto und IB Gateway

1. Im IB-Kundenportal **Einstellungen → Konto-Einstellungen → Paper-Trading-Konto** einrichten. Du bekommst einen eigenen Paper-Benutzernamen.
2. **IB Gateway** (stable) von der IB-Webseite installieren. Es ist schlanker als TWS. TWS geht auch.
3. Gateway starten und **„IB API“ + „Paper Trading“** wählen, dann mit dem **Paper-Benutzer** anmelden.
4. Im Gateway unter **Configure → Settings → API → Settings**:
   - „Read-Only API“ **deaktivieren**, sonst sind keine Orders möglich
   - Socket Port: **4002** (Standard für Paper)
   - „Allow connections from localhost only“ aktiviert lassen
5. Optional: Für Aktien und Futures mit echten Kursen die Marktdaten-Abos vom Live-Konto für das Paper-Konto freigeben (im Kundenportal: Marktdaten mit Paper-Konto teilen).

> Das Gateway muss auf **demselben Rechner** laufen wie die Bridge, z.B. ein VPS oder dein PC, der durchläuft.

## Schritt 2: Bridge starten

```bash
pip install ib_async
cd bridge/ib
cp config.example.json config.json      # dann config.json bearbeiten
python3 tv_ib_bridge.py --config config.json
```

In `config.json` musst du mindestens `secret` setzen. Ein Secret erzeugst du so: `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`.

In der Ausgabe sollte stehen: `Verbunden mit IB, Konto DU1234567 (PAPER)`.

Zuerst kannst du ohne IB testen:
```bash
python3 tv_ib_bridge.py --config config.json --dry-run
```

**Erreichbarkeit:** TradingView schickt Webhooks nur an Port 80 oder 443. Der Rechner braucht also eine öffentliche IP oder eine Portweiterleitung im Router. HTTPS mit eigener Domain ist über Caddy möglich, siehe `../README.md`.

## Schritt 3: TradingView-Alarm

- Strategie auf den Chart legen und bei **Lizenz-ID / Secret** dein Secret eintragen.
- Alarm-Nachricht: `{{strategy.order.alert_message}}`
- Webhook-URL: `http://DEINE-IP/webhook` (oder `https://deine-domain.de/webhook`)

Für Indikatoren trägst du die Nachricht direkt ein, z.B.:
```
DEIN_SECRET,buy,AAPL,risk=10,sl=150,tp=300
DEIN_SECRET,closeall,AAPL
```

Ergebnisse siehst du unter `http://DEINE-IP/log?key=DEIN_SECRET` und in `tv_ib_bridge.log`.

## Was bei IB anders ist

| Thema | Verhalten |
|---|---|
| `risk=` | `volume_mode: "qty"` bedeutet Stückzahl oder Kontrakte. `"risk_percent"` bedeutet % vom Kontowert (braucht `sl=`). |
| `sl=` / `tp=` | Abstand in **Ticks** (Aktien 0,01 $, ES 0,25 Punkte). Bei Forex in Pips (0,0001). Das entspricht der Pip-Logik der Pine-Strategie. |
| Ablauf | Market-Order. Nach der Füllung werden SL (Stop) und TP (Limit) als **OCA-Gruppe** gesetzt: Wird eine ausgeführt, storniert IB die andere. Gültig bis Widerruf (GTC). |
| `traildist=` | IB-Trailing-Stop **ab Einstieg**, statt des festen SL. `trailtrig` wird ignoriert. |
| `betrigger` | Break-Even wird **nicht** unterstützt und ignoriert. |
| Schließen | `closelong`/`closeshort`/`closeall` schließen die **gesamte** Position des Kontrakts im Konto und stornieren dessen offene Orders. IB kennt keine Magic Number. |
| Symbole | Aktien (USD, SMART) und Forex-Paare erkennt die Bridge automatisch. **Futures** (`ES1!` usw.) und Nicht-US-Aktien trägst du unter `symbols` ein. Der Frontmonat wird automatisch gewählt. |
| Forex-Menge | In Einheiten der Basiswährung, z.B. `risk=20000` = 20.000 EUR. Unter 20.000 gilt es als Odd Lot mit schlechteren Kursen. |
| Handelszeiten | Market-Orders auf Aktien funktionieren nur während der Handelszeit. Signale außerhalb davon bleiben unausgeführt. |

## Betrieb

- IB Gateway startet sich **täglich** neu und verlangt etwa **einmal pro Woche** eine neue Anmeldung. Die Bridge verbindet sich automatisch neu, sobald das Gateway wieder läuft.
- Signale, die während einer Unterbrechung ankommen und älter als `max_signal_age` (60 s) sind, werden verworfen und nicht nachgeholt.
- `max_qty` und `max_positions` sind Sicherheitsgrenzen gegen Fehlalarme.

## Telegram-Benachrichtigungen (optional)

Die Bridge schickt dir nach jedem Signal das Ergebnis aufs Handy, z.B. `✅ #3 BUY AAPL – BUY 10 AAPL @ 231.45 TP 234.45 SL 229.45`
oder `❌ ... Einstieg nicht gefüllt`. Dein Secret erscheint dabei nie in Telegram.

1. In Telegram **@BotFather** öffnen und `/newbot` senden. Name vergeben, dann den **Token** kopieren (`123456789:AA...`).
2. Deinem neuen Bot eine beliebige Nachricht schicken, z.B. „hallo“.
3. Im Browser öffnen: `https://api.telegram.org/bot<TOKEN>/getUpdates`. Dort steht `"chat":{"id":123456789,...}`. Diese Zahl ist deine **Chat-ID**.
4. In `config.json` eintragen und die Bridge neu starten:
   ```json
   "telegram_token": "123456789:AA...",
   "telegram_chat_id": "123456789",
   ```
Beim Start kommt dann `🔌 TV-IB Bridge verbunden mit Konto DU...`.
