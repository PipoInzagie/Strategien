# TV-MT Bridge: TradingView → MetaTrader 5 (selbst gehostet)

Eigene Verbindung zwischen TradingView und MetaTrader 5, ohne PineConnector-Abo.

```
TradingView-Alarm ──Webhook (HTTPS)──► Bridge-Server ◄──Abfrage jede Sekunde── EA in MT5 ──► Broker
                                       (Python, SQLite)
```

Der EA holt die Signale beim Server ab. Dadurch muss MetaTrader **nicht** aus dem Internet erreichbar sein.
Das Nachrichtenformat entspricht der PineConnector-Syntax. Die Strategie `pineconnector/PineConnector_Strategy_Template.pine`
funktioniert ohne Änderung. Statt der Lizenz-ID trägst du dein eigenes Secret ein.

## Dateien

| Datei | Zweck |
|---|---|
| `server/tv_bridge_server.py` | Webhook-Server, nur Python-Standardbibliothek |
| `mt5/TVBridge_EA.mq5` | Expert Advisor für MetaTrader 5 |

## 1. Server einrichten

TradingView sendet Webhooks **nur an Port 80 oder 443**. Du brauchst also einen Rechner mit öffentlicher IP.
Am einfachsten ist ein Windows-VPS, auf dem auch MT5 läuft.

```bash
# Secret erzeugen (nur Buchstaben, Ziffern, - und _ ; min. 12 Zeichen)
python3 -c "import secrets; print(secrets.token_urlsafe(24))"

# Server starten (HTTP auf Port 80)
python3 tv_bridge_server.py --secret DEIN_SECRET --port 80 --tv-ips-only
```

- `--tv-ips-only` nimmt Webhooks nur von den offiziellen TradingView-IPs an (empfohlen).
- Signale und Ergebnisse liegen in `tv_bridge.db`. Ansehen kannst du sie unter `http://SERVER/log?key=DEIN_SECRET`.

**HTTPS (empfohlen):** Mit einer Domain kannst du [Caddy](https://caddyserver.com) davorschalten. Caddy holt das Zertifikat automatisch:

```
# Caddyfile
deine-domain.de {
    reverse_proxy 127.0.0.1:8080
}
```
```bash
python3 tv_bridge_server.py --secret DEIN_SECRET --host 127.0.0.1 --port 8080 --tv-ips-only --trust-proxy
```

**Dauerbetrieb:**
- Linux: als systemd-Dienst
- Windows: Aufgabenplanung „Beim Start“ oder NSSM

## 2. EA in MetaTrader 5

1. `TVBridge_EA.mq5` nach `Datei → Dateiordner öffnen → MQL5/Experts` kopieren und im MetaEditor kompilieren (F7).
2. **Extras → Optionen → Expert Advisors**:
   - „Algorithmischen Handel erlauben“ aktivieren
   - „WebRequest für folgende URLs erlauben“ → deine Server-URL eintragen (z.B. `https://deine-domain.de`)
3. Den EA auf **einen beliebigen** Chart ziehen. Er handelt alle Symbole aus den Signalen.
4. Inputs:
   - `Server-URL` und `Secret` (identisch mit dem Server)
   - `Bedeutung von risk=`: feste Lots **oder** % vom Kontostand (dann muss das Signal `sl=` enthalten)
   - `max. Lots` und `max. Positionen` als Sicherheitsgrenzen
   - Symbol-Präfix/Suffix bzw. Mapping, z.B. `US30=DJ30,GER40=DE40`
   - `Signale älter als X Sek. verwerfen` (Standard 60), damit nach einem Ausfall keine alten Orders ausgeführt werden

## 3. TradingView-Alarm

- Strategie auf den Chart legen und als Lizenz-ID **dein Secret** eintragen.
- Alarm-Nachricht: `{{strategy.order.alert_message}}`
- Webhook-URL: `https://deine-domain.de/webhook` (bzw. `http://IP/webhook`)

Für eigene Indikatoren ohne Strategie kannst du die Nachricht direkt eintragen, z.B.:
```
DEIN_SECRET,buy,EURUSD,risk=0.1,sl=20,tp=40
```

## Unterstützte Befehle und Parameter

| Befehl | Wirkung |
|---|---|
| `buy` / `sell` | Position eröffnen |
| `closelong` / `closeshort` / `closeall` | Positionen des Symbols schließen (nur eigene Magic Number) |
| `closeshortbuy` / `closelongsell` | Gegenposition schließen, dann eröffnen (Umkehr) |
| `closelongbuy` / `closeshortsell` | gleiche Richtung schließen und neu eröffnen |

| Parameter | Bedeutung |
|---|---|
| `risk` | Lots oder % Risiko (EA-Einstellung) |
| `sl`, `tp` | Abstand in Pips |
| `betrigger`, `beoffset` | Break-Even ab X Pips Gewinn, SL auf Einstieg + Offset |
| `trailtrig`, `traildist`, `trailstep` | Trailing-Stop ab X Pips, Abstand, Mindestschritt |
| `spread` | Order nur, wenn Spread ≤ X Pips |
| `comment` | Order-Kommentar (max. 31 Zeichen) |

## Sicherheit und Verhalten

- Das Secret schützt Webhook, Abfrage und Log. Halte es geheim. Im Log wird es durch `***` ersetzt.
- Jedes Signal wird **höchstens einmal** ausgeliefert. Bei einem Netzwerkfehler nach der Abholung wird es eher ausgelassen als doppelt gehandelt.
- Break-Even- und Trailing-Daten liegen in MT5-GlobalVariables und überstehen einen Terminal-Neustart.
- Pip-Größe: bei 5- und 3-stelligen Kursen gilt 10 Points als 1 Pip, sonst 1 Point. Sie muss zur Pip-Größe im Pine-Script passen, besonders bei Indizes und Gold. Notfalls auf beiden Seiten manuell setzen.

## Testen

```bash
python3 tv_bridge_server.py --secret Test_Secret_123 --port 8080
curl -X POST http://127.0.0.1:8080/webhook -d 'Test_Secret_123,buy,EURUSD,risk=0.01,sl=20,tp=40'
curl "http://127.0.0.1:8080/poll?key=Test_Secret_123"
```

Danach mit EA auf einem **Demo-Konto** prüfen, bevor echtes Geld im Spiel ist.
