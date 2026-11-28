//+------------------------------------------------------------------+
//|                                                 TVBridge_EA.mq5  |
//|  TradingView -> MetaTrader 5 Bridge                              |
//|                                                                  |
//|  Holt Signale vom eigenen Bridge-Server (tv_bridge_server.py)    |
//|  und führt sie aus. Nachrichtenformat kompatibel zur             |
//|  PineConnector-Syntax: secret,befehl,symbol,risk=..,sl=..,tp=..  |
//|                                                                  |
//|  WICHTIG: Extras > Optionen > Expert Advisors >                  |
//|  "WebRequest für folgende URLs erlauben" -> Server-URL eintragen |
//+------------------------------------------------------------------+
#property copyright "TV Bridge"
#property version   "1.00"
#property strict

#include <Trade\Trade.mqh>

enum ENUM_VOLUME_MODE
  {
   VOL_LOTS = 0,          // risk = feste Lots
   VOL_RISK_PERCENT = 1   // risk = % vom Kontostand (braucht sl)
  };

//--- Verbindung
input group "Verbindung"
input string InpServerURL     = "https://deine-domain.de"; // Server-URL (ohne / am Ende)
input string InpSecret        = "";                        // Secret (gleich wie im Server & Pine)
input int    InpPollMs        = 1000;                      // Abfrage-Intervall (ms)
input int    InpTimeoutMs     = 3000;                      // HTTP-Timeout (ms)
input int    InpMaxSignalAge  = 60;                        // Signale älter als X Sek. verwerfen

//--- Handel
input group "Handel"
input ulong            InpMagic        = 20261128;          // Magic Number
input ENUM_VOLUME_MODE InpVolumeMode   = VOL_LOTS;          // Bedeutung von risk=
input double           InpDefaultRisk  = 0.01;              // risk, falls nicht im Signal
input double           InpMaxLots      = 1.0;               // max. Lots pro Order (Sicherheit)
input int              InpMaxPositions = 5;                 // max. offene Positionen (alle Symbole)
input int              InpSlippagePts  = 20;                // max. Slippage (Points)
input double           InpPipOverride  = 0.0;               // Pip-Größe (0 = auto)

//--- Symbole
input group "Symbole"
input string InpSymbolPrefix  = "";     // Präfix (z.B. "m.")
input string InpSymbolSuffix  = "";     // Suffix (z.B. ".r")
input string InpSymbolMap     = "";     // Mapping, z.B. "US30=DJ30,GER40=DE40,XAUUSD=GOLD"
input string InpAllowed       = "";     // Erlaubte Symbole (Komma-Liste, leer = alle)

CTrade   trade;
string   g_mapFrom[];
string   g_mapTo[];
string   g_allowed[];
datetime g_lastCleanup = 0;
int      g_errors = 0;

//+------------------------------------------------------------------+
int OnInit()
  {
   if(StringLen(InpSecret) < 12)
     {
      Alert("TVBridge: Secret fehlt oder ist zu kurz (min. 12 Zeichen)");
      return(INIT_PARAMETERS_INCORRECT);
     }
   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(InpSlippagePts);
   trade.SetAsyncMode(false);

   ParseSymbolMap();
   ParseAllowed();

   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED))
      Print("TVBridge: WARNUNG - Algo-Trading im Terminal ist deaktiviert!");

   EventSetMillisecondTimer(MathMax(250, InpPollMs));
   Print("TVBridge gestartet. Server: ", InpServerURL);
   return(INIT_SUCCEEDED);
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
  }

void OnTick() { ManagePositions(); }

void OnTimer()
  {
   PollServer();
   ManagePositions();
   if(TimeCurrent() - g_lastCleanup > 60)
     {
      CleanupGlobals();
      g_lastCleanup = TimeCurrent();
     }
  }

//+------------------------------------------------------------------+
//| HTTP                                                             |
//+------------------------------------------------------------------+
int Http(const string method, const string url, const string body, string &response)
  {
   char data[];
   char result[];
   string headers = "Content-Type: text/plain\r\n";
   string resHeaders;
   if(StringLen(body) > 0)
      StringToCharArray(body, data, 0, StringLen(body), CP_UTF8);
   ResetLastError();
   int code = WebRequest(method, url, headers, InpTimeoutMs, data, result, resHeaders);
   if(code == -1)
     {
      int err = GetLastError();
      if(g_errors % 60 == 0)
         Print("TVBridge: WebRequest-Fehler ", err,
               (err == 4014 ? " -> URL unter Extras > Optionen > Expert Advisors erlauben!" : ""));
      g_errors++;
      return(-1);
     }
   g_errors = 0;
   response = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   return(code);
  }

void PollServer()
  {
   string resp;
   int code = Http("GET", InpServerURL + "/poll?key=" + InpSecret, "", resp);
   if(code != 200)
     {
      if(code > 0 && g_errors == 0) Print("TVBridge: Poll HTTP ", code, " ", resp);
      return;
     }
   StringTrimLeft(resp);
   StringTrimRight(resp);
   if(StringLen(resp) == 0) return;

   string lines[];
   int n = StringSplit(resp, '\n', lines);
   for(int i = 0; i < n; i++)
     {
      string line = lines[i];
      StringTrimLeft(line);
      StringTrimRight(line);
      if(StringLen(line) > 0)
         HandleLine(line);
     }
  }

void Ack(const string id, bool ok, const string msg)
  {
   string resp;
   Http("POST", InpServerURL + "/ack?key=" + InpSecret + "&id=" + id + "&ok=" + (ok ? "1" : "0"), msg, resp);
   Print("TVBridge #", id, (ok ? " OK: " : " FEHLER: "), msg);
  }

//+------------------------------------------------------------------+
//| Signal-Verarbeitung                                              |
//| Zeile: id|unixzeit|befehl|symbol|k=v;k=v                         |
//+------------------------------------------------------------------+
string GetParam(const string params, const string key, const string def)
  {
   string kv[];
   int n = StringSplit(params, ';', kv);
   for(int i = 0; i < n; i++)
     {
      int p = StringFind(kv[i], "=");
      if(p <= 0) continue;
      if(StringSubstr(kv[i], 0, p) == key)
         return(StringSubstr(kv[i], p + 1));
     }
   return(def);
  }

double GetParamD(const string params, const string key, double def)
  {
   string v = GetParam(params, key, "");
   if(v == "") return(def);
   return(StringToDouble(v));
  }

void HandleLine(const string line)
  {
   string f[];
   if(StringSplit(line, '|', f) < 4)
     {
      Print("TVBridge: ungültige Zeile: ", line);
      return;
     }
   string id     = f[0];
   long   created = StringToInteger(f[1]);
   string cmd    = f[2];
   string tvSym  = f[3];
   string params = (ArraySize(f) > 4 ? f[4] : "");

   long age = (long)TimeGMT() - created;
   if(InpMaxSignalAge > 0 && age > InpMaxSignalAge)
     {
      Ack(id, false, "verworfen: Signal " + IntegerToString(age) + "s alt");
      return;
     }

   if(!IsAllowed(tvSym))
     {
      Ack(id, false, "Symbol nicht erlaubt: " + tvSym);
      return;
     }

   string sym = MapSymbol(tvSym);
   if(!SymbolSelect(sym, true))
     {
      Ack(id, false, "Symbol nicht gefunden: " + sym);
      return;
     }

   string msg = "";
   bool ok = true;

   // Kombinierte Befehle: close<long|short><buy|sell>
   bool closeLong  = (cmd == "closelong"  || cmd == "closeall" || cmd == "closelongsell" || cmd == "closelongbuy");
   bool closeShort = (cmd == "closeshort" || cmd == "closeall" || cmd == "closeshortbuy" || cmd == "closeshortsell");
   bool openBuy    = (cmd == "buy"  || cmd == "closeshortbuy" || cmd == "closelongbuy");
   bool openSell   = (cmd == "sell" || cmd == "closelongsell" || cmd == "closeshortsell");

   if(closeLong)
     {
      int c = ClosePositions(sym, POSITION_TYPE_BUY);
      msg += "closed long:" + IntegerToString(c) + " ";
     }
   if(closeShort)
     {
      int c = ClosePositions(sym, POSITION_TYPE_SELL);
      msg += "closed short:" + IntegerToString(c) + " ";
     }
   if(openBuy || openSell)
     {
      string r;
      ok = OpenPosition(sym, openBuy, params, r);
      msg += r;
     }
   if(!closeLong && !closeShort && !openBuy && !openSell)
     {
      ok = false;
      msg = "unbekannter Befehl " + cmd;
     }
   Ack(id, ok, msg);
  }

//+------------------------------------------------------------------+
//| Handel                                                           |
//+------------------------------------------------------------------+
double PipSize(const string sym)
  {
   if(InpPipOverride > 0) return(InpPipOverride);
   double pt = SymbolInfoDouble(sym, SYMBOL_POINT);
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   if(digits == 5 || digits == 3) return(pt * 10.0);
   return(pt);
  }

double NormalizeLots(const string sym, double lots)
  {
   double step = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   double vmin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   if(step <= 0) step = 0.01;
   lots = MathFloor(lots / step + 1e-9) * step;
   lots = MathMin(lots, MathMin(vmax, InpMaxLots));
   if(lots < vmin) return(0.0);
   int volDigits = (int)MathMax(0, MathCeil(-MathLog10(step)));
   return(NormalizeDouble(lots, volDigits));
  }

double CalcLots(const string sym, double risk, double slPips)
  {
   if(InpVolumeMode == VOL_LOTS)
      return(NormalizeLots(sym, risk));

   // Risiko in % vom Kontostand
   if(slPips <= 0)
      return(-1.0);  // ohne SL nicht berechenbar
   double tickSize  = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
   double tickValue = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tickValue <= 0) tickValue = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
   if(tickSize <= 0 || tickValue <= 0) return(-1.0);
   double lossPerLot = (slPips * PipSize(sym) / tickSize) * tickValue;
   double riskMoney  = AccountInfoDouble(ACCOUNT_BALANCE) * risk / 100.0;
   return(NormalizeLots(sym, riskMoney / lossPerLot));
  }

int CountMyPositions()
  {
   int c = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t > 0 && PositionGetInteger(POSITION_MAGIC) == (long)InpMagic) c++;
     }
   return(c);
  }

bool OpenPosition(const string sym, bool isBuy, const string params, string &res)
  {
   if(CountMyPositions() >= InpMaxPositions)
     {
      res = "max. Positionen erreicht";
      return(false);
     }

   double pip    = PipSize(sym);
   double risk   = GetParamD(params, "risk", InpDefaultRisk);
   double slPips = GetParamD(params, "sl", 0);
   double tpPips = GetParamD(params, "tp", 0);
   double maxSpr = GetParamD(params, "spread", 0);
   string cmt    = GetParam(params, "comment", "TVBridge");
   if(StringLen(cmt) > 31) cmt = StringSubstr(cmt, 0, 31);

   MqlTick tick;
   if(!SymbolInfoTick(sym, tick))
     {
      res = "kein Tick für " + sym;
      return(false);
     }

   if(maxSpr > 0)
     {
      double sprPips = (tick.ask - tick.bid) / pip;
      if(sprPips > maxSpr)
        {
         res = StringFormat("Spread %.1f > %.1f Pips", sprPips, maxSpr);
         return(false);
        }
     }

   double lots = CalcLots(sym, risk, slPips);
   if(lots < 0)
     {
      res = "Lot-Berechnung unmöglich (sl fehlt?)";
      return(false);
     }
   if(lots == 0)
     {
      res = "Lots unter Mindestvolumen";
      return(false);
     }

   int    digits   = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double point    = SymbolInfoDouble(sym, SYMBOL_POINT);
   double minDist  = (double)SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL) * point;
   double price    = isBuy ? tick.ask : tick.bid;
   double sl = 0, tp = 0;
   if(slPips > 0)
     {
      double d = MathMax(slPips * pip, minDist);
      sl = NormalizeDouble(isBuy ? price - d : price + d, digits);
     }
   if(tpPips > 0)
     {
      double d = MathMax(tpPips * pip, minDist);
      tp = NormalizeDouble(isBuy ? price + d : price - d, digits);
     }

   trade.SetTypeFillingBySymbol(sym);
   bool sent = isBuy ? trade.Buy(lots, sym, 0, sl, tp, cmt)
                     : trade.Sell(lots, sym, 0, sl, tp, cmt);
   uint rc = trade.ResultRetcode();
   if(!sent || (rc != TRADE_RETCODE_DONE && rc != TRADE_RETCODE_PLACED && rc != TRADE_RETCODE_DONE_PARTIAL))
     {
      res = StringFormat("Order abgelehnt: %u %s", rc, trade.ResultRetcodeDescription());
      return(false);
     }

   // Positions-Ticket ermitteln und BE/Trailing-Parameter speichern
   ulong posTicket = 0;
   ulong deal = trade.ResultDeal();
   if(deal > 0 && HistoryDealSelect(deal))
      posTicket = (ulong)HistoryDealGetInteger(deal, DEAL_POSITION_ID);
   if(posTicket == 0) posTicket = trade.ResultOrder();

   StoreManageParams(posTicket,
                     GetParamD(params, "betrigger", 0), GetParamD(params, "beoffset", 0),
                     GetParamD(params, "trailtrig", 0), GetParamD(params, "traildist", 0),
                     GetParamD(params, "trailstep", 0));

   res = StringFormat("%s %.2f %s @ %s SL %s TP %s (#%I64u)",
                      isBuy ? "BUY" : "SELL", lots, sym,
                      DoubleToString(trade.ResultPrice(), digits),
                      DoubleToString(sl, digits), DoubleToString(tp, digits), posTicket);
   return(true);
  }

int ClosePositions(const string sym, ENUM_POSITION_TYPE type)
  {
   int closed = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) != sym) continue;
      if(PositionGetInteger(POSITION_MAGIC) != (long)InpMagic) continue;
      if((ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE) != type) continue;
      if(trade.PositionClose(t))
         closed++;
      else
         Print("TVBridge: Schließen fehlgeschlagen #", t, " ", trade.ResultRetcodeDescription());
     }
   return(closed);
  }

//+------------------------------------------------------------------+
//| Break-Even & Trailing (Parameter in GlobalVariables, überleben   |
//| einen Neustart des Terminals)                                    |
//+------------------------------------------------------------------+
string GvName(ulong ticket, const string key)
  {
   return(StringFormat("TVB_%I64u_%I64u_%s", InpMagic, ticket, key));
  }

void StoreManageParams(ulong ticket, double bt, double bo, double tt, double td, double ts)
  {
   if(ticket == 0) return;
   if(bt > 0) { GlobalVariableSet(GvName(ticket, "bt"), bt); GlobalVariableSet(GvName(ticket, "bo"), bo); }
   if(tt > 0 && td > 0)
     {
      GlobalVariableSet(GvName(ticket, "tt"), tt);
      GlobalVariableSet(GvName(ticket, "td"), td);
      GlobalVariableSet(GvName(ticket, "ts"), ts);
     }
  }

double Gv(ulong ticket, const string key)
  {
   string n = GvName(ticket, key);
   if(!GlobalVariableCheck(n)) return(0);
   return(GlobalVariableGet(n));
  }

void ManagePositions()
  {
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0) continue;
      if(PositionGetInteger(POSITION_MAGIC) != (long)InpMagic) continue;

      double bt = Gv(t, "bt");
      double tt = Gv(t, "tt");
      if(bt <= 0 && tt <= 0) continue;

      string sym    = PositionGetString(POSITION_SYMBOL);
      bool   isBuy  = ((ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY);
      double open   = PositionGetDouble(POSITION_PRICE_OPEN);
      double curSL  = PositionGetDouble(POSITION_SL);
      double curTP  = PositionGetDouble(POSITION_TP);
      double pip    = PipSize(sym);
      int    digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
      double bid    = SymbolInfoDouble(sym, SYMBOL_BID);
      double ask    = SymbolInfoDouble(sym, SYMBOL_ASK);
      double mkt    = isBuy ? bid : ask;
      double profitPips = isBuy ? (bid - open) / pip : (open - ask) / pip;
      double newSL  = curSL;

      // Break-Even
      if(bt > 0 && profitPips >= bt)
        {
         double be = NormalizeDouble(isBuy ? open + Gv(t, "bo") * pip : open - Gv(t, "bo") * pip, digits);
         if(curSL == 0 || (isBuy ? be > newSL : be < newSL))
            newSL = be;
        }

      // Trailing-Stop
      if(tt > 0 && profitPips >= tt)
        {
         double td = Gv(t, "td");
         double ts = MathMax(Gv(t, "ts"), 0.1);
         double tr = NormalizeDouble(isBuy ? mkt - td * pip : mkt + td * pip, digits);
         if(newSL == 0 || (isBuy ? tr >= newSL + ts * pip : tr <= newSL - ts * pip))
            newSL = tr;
        }

      if(newSL != curSL && newSL > 0)
        {
         if(trade.PositionModify(t, newSL, curTP))
           {
            if(bt > 0 && profitPips >= bt)
               GlobalVariableSet(GvName(t, "bt"), -1);  // BE nur einmal
           }
        }
     }
  }

void CleanupGlobals()
  {
   string prefix = StringFormat("TVB_%I64u_", InpMagic);
   for(int i = GlobalVariablesTotal() - 1; i >= 0; i--)
     {
      string n = GlobalVariableName(i);
      if(StringFind(n, prefix) != 0) continue;
      string rest = StringSubstr(n, StringLen(prefix));
      int p = StringFind(rest, "_");
      if(p <= 0) continue;
      ulong ticket = (ulong)StringToInteger(StringSubstr(rest, 0, p));
      if(!PositionSelectByTicket(ticket))
         GlobalVariableDel(n);
     }
  }

//+------------------------------------------------------------------+
//| Symbole                                                          |
//+------------------------------------------------------------------+
void ParseSymbolMap()
  {
   ArrayResize(g_mapFrom, 0);
   ArrayResize(g_mapTo, 0);
   if(StringLen(InpSymbolMap) == 0) return;
   string pairs[];
   int n = StringSplit(InpSymbolMap, ',', pairs);
   for(int i = 0; i < n; i++)
     {
      string kv[];
      if(StringSplit(pairs[i], '=', kv) != 2) continue;
      StringTrimLeft(kv[0]); StringTrimRight(kv[0]);
      StringTrimLeft(kv[1]); StringTrimRight(kv[1]);
      int s = ArraySize(g_mapFrom);
      ArrayResize(g_mapFrom, s + 1);
      ArrayResize(g_mapTo, s + 1);
      g_mapFrom[s] = kv[0];
      g_mapTo[s]   = kv[1];
     }
  }

void ParseAllowed()
  {
   ArrayResize(g_allowed, 0);
   if(StringLen(InpAllowed) == 0) return;
   int n = StringSplit(InpAllowed, ',', g_allowed);
   for(int i = 0; i < n; i++)
     {
      StringTrimLeft(g_allowed[i]);
      StringTrimRight(g_allowed[i]);
     }
  }

bool IsAllowed(const string tvSym)
  {
   if(ArraySize(g_allowed) == 0) return(true);
   for(int i = 0; i < ArraySize(g_allowed); i++)
      if(g_allowed[i] == tvSym) return(true);
   return(false);
  }

string MapSymbol(const string tvSym)
  {
   for(int i = 0; i < ArraySize(g_mapFrom); i++)
      if(g_mapFrom[i] == tvSym) return(g_mapTo[i]);  // Mapping = exakter Broker-Name
   return(InpSymbolPrefix + tvSym + InpSymbolSuffix);
  }
//+------------------------------------------------------------------+
