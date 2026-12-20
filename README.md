# V46 Bot — Escáner de todas las monedas → Telegram + BingX

Lee velas cerradas de **todas las monedas USDT** de Binance (WebSocket) o BingX, calcula estructura (rupturas, retests,
reacciones), liquidez (barridos), divergencias RSI, cruces de medias/MACD/DMI y una **confluencia 0–100**, y avisa por
**Telegram**. Opcionalmente opera en **BingX** (paper trading integrado).

> ⚠️ Software, no asesoramiento financiero. Sin backtest. Empieza en `TRADING_ENABLED=false`, luego `DRY_RUN=true`, luego demo VST y solo después dinero real con poco riesgo.

## Por qué NO llegaban señales (causa real)
Desde el **23-04-2026 Binance retiró las URLs antiguas del WebSocket de futuros** (`/stream`, `/ws`). Esas rutas aún aceptan la conexión (en los logs sale «WebSocket Binance conectado») pero **ya no envían ninguna vela**, así que el bot quedaba vivo y mudo. Ahora las velas se leen de `wss://fstream.binance.com/market/stream`. Además hay un **vigilante**: si un WebSocket conecta pero no entrega datos en 45 s, lo reinicia y, si persiste, pasa a sondeo REST de Binance y avisa por Telegram.
Al arrancar, el bot también comprueba Telegram (`TELEGRAM OK` o el motivo exacto en los logs) y cada 5 min escribe una línea `ESTADO ...` en los logs de Railway.

## Filtros de calidad y medición de resultados (nuevo)
Con 516 monedas en 3m, el Sniper puede lanzar decenas de señales en una hora, casi todas del mismo lado. Ahora:
- **SL mínimo** (`MIN_SL_PCT=0.40`): no envía señales con stop muy corto; las comisiones se comerían el beneficio. Cada señal indica el coste ida/vuelta en R.
- **Mejores por vela** (`MAX_SIGNALS_PER_BAR=4`, `MAX_SIDE_PER_BAR=3`): agrupa las señales de cada vela de 3m y envía solo las de mayor puntuación (desempate por volumen relativo).
- **Filtro de mercado** (`MARKET_FILTER=btc`): no abre LONG con BTC bajista (sesgo 15m) ni SHORT con BTC alcista.
- **Tope por lado** (`MAX_SAME_SIDE_OPEN=2`): como máximo 2 posiciones abiertas del mismo lado.
- **Volumen mínimo** `MIN_QUOTE_VOLUME=20000000` (antes 3 M): fuera las monedas más ilíquidas.
- **`/stats`**: el bot sigue virtualmente **todas** las señales (enviadas y filtradas) hasta TP1/TP2/SL/BE o caducidad y muestra acierto y R neto medio de comisiones, por lado y por disparador. Las filtradas se miden igual para comprobar si cada filtro ayuda. Se guarda en el volumen de Railway (`v46_stats.json`) y también aparece en el "bot vivo".
- Si en Railway tienes `SNIPER_MIN_SCORE=89` (o similar), revisa que sea lo que quieres: el valor por defecto es 70.

## Estrategia SNIPER 3m (por defecto)
`STRATEGY=sniper` porta a Python el indicador **V46 SNIPER 3m LITE**: sesgo 15m (EMA20/50), EMA 9/20, disparadores (rebote en EMA, barrido, reacción en soporte/resistencia, ruptura con volumen, micro-barrido, VWAP, divergencia RSI en las últimas 3 velas), puntuación ≥ 70, ADX ≥ 18, volumen relativo y presión compradora real (taker-buy de Binance), anti-persecución, SL estructural (0,8–2,5 ATR), TP1 1,5R (cierra 50% y SL a break-even) y TP2 3R.
Cada señal llega a Telegram con entrada/SL/TP1/TP2. Comandos extra: `/why [MONEDA]` (qué filtro bloquea), `/test`. Cada `HEARTBEAT_MIN` minutos manda un "bot vivo" con los motivos que más bloquean señales.
**En Railway debes poner `TIMEFRAME=3m` y `HISTORY_BARS=600`** (si la variable antigua dice 15m, manda sobre el valor por defecto).

## Por qué fallaba (`No module named v46bot`)
La carpeta `v46bot/` no estaba en el repositorio. Esta versión es **plana**: todos los `.py` están en la raíz y se arranca con `python main.py`. No hay carpetas.

## Subir a GitHub (todos los archivos en la raíz del repo)
1. Descomprime el ZIP y sube **todos** los archivos al repositorio (Add file → Upload files). Sustituye los antiguos.
2. Renombra `_gitignore` → `.gitignore` si quieres (opcional). `_env.example` es solo plantilla.
3. Railway redespliega solo. En **Deploy Logs** debes ver `Universo: N símbolos` y `WebSocket Binance conectado`.

## Variables en Railway
Copia `_env.example` al editor Raw de **Variables** y rellena al menos `TELEGRAM_BOT_TOKEN`. Escribe `/start` a tu bot para obtener el `TELEGRAM_CHAT_ID`, ponlo y reinicia.

**Región:** Settings → Deploy → *Europe West (Amsterdam)* o *Asia Southeast (Singapore)*. Binance Futures da HTTP 451 desde EE. UU.; si pasa, el bot cambia solo a BingX por sondeo (más lento, solo recomendable con TIMEFRAME ≥ 15m).

## Cobertura de monedas
- `SYMBOLS=ALL` (por defecto): todos los perpetuos USDT con volumen 24h ≥ `MIN_QUOTE_VOLUME` (20 M).
- `MIN_QUOTE_VOLUME=0` y `MAX_SYMBOLS=0` = absolutamente todas. `MAX_SYMBOLS=100` limita a las 100 de más volumen.
- Para ahorrar CPU/RAM en Railway, mantén `TIMEFRAME=15m` o superior y un límite de monedas.

## Eventos (18)
Structure: Bullish Breakout, Bearish Breakdown, Bullish/Bearish Retest, Support/Resistance Reaction · Liquidity: Downside/Upside Sweep · Divergence: Bullish/Bearish RSI · Moving Averages: Golden/Death Cross, Price Cross Above/Below EMA200 · MACD: Bullish/Bearish Cross · ADX and DMI: Bullish/Bearish Cross.
`ALERT_SELECTION=Triggers` (por defecto) solo avisa de los eventos que disparan operaciones; `All` avisa de todos (mucho volumen con muchas monedas).

## Estrategia de trading (configurable)
LONG con un evento de `LONG_TRIGGERS` y confluencia ≥ 60; SHORT con `SHORT_TRIGGERS` y confluencia ≤ 40; si hay ambos en la misma vela no opera. Stop = ATR × 1.5, TP = riesgo × 2, tamaño = `RISK_PCT`% del equity / distancia al stop. Si no se puede colocar SL/TP tras abrir, cierra al instante.

## Comandos de Telegram
`/start` `/status` `/stats` `/positions` `/top` `/why [MONEDA]` `/test` `/pause` `/resume`

## Notas honestas
- El código fuente original de `v46bot` no estaba en los archivos recibidos, así que esto es una **reimplementación**: la lógica es equivalente en espíritu pero **no idéntica** al Pine original (18 eventos en lugar de 35; sin Price Meter ni eventos intrabarra "Reached").
- Medias, VWAP y perfil de volumen se calculan sobre el timeframe configurado.
- El estado del paper trading se guarda en el volumen de Railway si existe (`RAILWAY_VOLUME_MOUNT_PATH`), si no se pierde al reiniciar.
- El cliente de BingX sigue su API v2 pública; pruébalo en la demo VST antes de usar dinero real.

## Local
```bash
pip install -r requirements.txt
cp _env.example .env
python main.py
python smoke_test.py   # prueba offline
```
