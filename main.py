"""V46 Bot: escáner de todas las monedas -> Telegram (+ BingX opcional)."""
import asyncio
import logging
import time

import aiohttp
import numpy as np

import config
import engine
import signals
import sniper
from bingx import BingX
from feeds import Feed
from notify import Notifier
from tracker import Tracker, cost_r
from trader import Trader

log = logging.getLogger("v46")


async def main():
    cfg = config.load()
    logging.basicConfig(level=getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = aiohttp.TCPConnector(limit=60, ttl_dns_cache=300)
    async with aiohttp.ClientSession(connector=conn) as session:
        feed = Feed(cfg, session)
        notify = Notifier(cfg, session)
        bx = BingX(cfg, session)
        trader = Trader(cfg, notify, bx, feed)
        tracker = Tracker(cfg)
        pending, bias_cache = {}, {}
        selected = engine.selected_events(cfg.alert_selection, cfg.long_triggers, cfg.short_triggers)

        asyncio.create_task(notify.run_sender())
        store, mem, scores = {}, {}, {}
        queue = asyncio.Queue()
        stats = {"bars": 0, "last": 0.0, "start": time.time(), "signals": 0, "errors": 0}
        blocks = {}   # motivo -> nº de veces que impidió una señal (diagnóstico /why)
        last_sig = {}

        log.info("Obteniendo lista de monedas…")
        syms = await feed.universe()
        if cfg.trading_enabled:
            await feed.load_contracts()
        log.info("Universo: %d símbolos (%s)", len(syms), feed.source)
        if not syms:
            raise SystemExit("No hay símbolos. Baja MIN_QUOTE_VOLUME o revisa SYMBOLS.")
        log.info("Descargando histórico…")
        store.update(await feed.warmup(syms))
        syms = [s for s in syms if s in store]
        for s in syms:
            mem[s] = {}
        log.info("Listo: %d símbolos con histórico (fuente %s)", len(syms), feed.source)

        keep = cfg.history_bars + 100

        def get_last(s):
            a = store.get(s)
            return a[-1, 0] if a is not None and len(a) else 0.0

        async def on_candle(sym, row):
            arr = store.get(sym)
            if arr is None:
                return
            last = arr[-1, 0]
            if row[0] <= last:
                return
            if row[0] > last + cfg.bar_ms:  # hueco: rellenar por REST
                try:
                    need = int((row[0] - last) / cfg.bar_ms) + 2
                    for r in await feed.recent(sym, min(need, 300)):
                        if r[0] > store[sym][-1, 0] and r[0] < row[0]:
                            store[sym] = np.vstack((store[sym], r))
                except Exception as e:  # noqa
                    log.debug("relleno %s: %s", sym, e)
            store[sym] = np.vstack((store[sym], row))[-keep:]
            queue.put_nowait(sym)

        async def process(sym):
            arr = store[sym]
            stats["bars"] += 1
            stats["last"] = time.time()
            if stats["bars"] == 1:
                log.info("Primera vela cerrada recibida (%s). El flujo de datos funciona.", sym)
            await trader.on_bar(sym, arr[-1])
            if cfg.strategy == "sniper":
                tracker.on_bar(sym, arr[-1])
                r = sniper.evaluate(arr, cfg, mem[sym])
                if not r:
                    return
                scores[sym] = r
                if r["side"]:
                    bias = signals.market_bias(store, cfg, bias_cache)
                    why = signals.filter_reason(r, cfg, bias)
                    if why:  # se sigue virtualmente para saber si el filtro ayuda
                        blocks[why[1]] = blocks.get(why[1], 0) + 1
                        tracker.add(sym, r, "f:" + why[0])
                        return
                    pending.setdefault(r["t"], {"t0": time.time(), "items": []})["items"].append((sym, r))
                else:  # primer bloqueo del lado con disparador reciente (o del de mayor puntuación)
                    if r["long_trig"] or r["short_trig"] or max(r["long_score"], r["short_score"]) >= 60:
                        if r["long_trig"] and not r["short_trig"]:
                            long = True
                        elif r["short_trig"] and not r["long_trig"]:
                            long = False
                        else:
                            long = r["long_score"] >= r["short_score"]
                        for b in (r["block_long"] if long else r["block_short"]):
                            blocks[b] = blocks.get(b, 0) + 1
                return
            res = engine.analyze(arr, cfg.params, mem[sym], cfg.bar_ms)
            if not res:
                return
            scores[sym] = res
            side = engine.decide(res["events"], res, cfg)
            shown = [e for e in res["events"] if e[0] in selected]
            if shown:
                notify.send(engine.format_alert(sym, cfg.timeframe, shown, res, side))
            if side:
                stats["signals"] += 1
                await trader.on_signal(sym, side, res["close"], res["atr"], res["t"], res)

        async def flush(items):
            kept, dropped = signals.select_batch(items, cfg.max_signals_bar, cfg.max_side_bar)
            for sym, r in dropped:
                blocks["límite por vela"] = blocks.get("límite por vela", 0) + 1
                tracker.add(sym, r, "f:limite_vela")
            bias = signals.market_bias(store, cfg, bias_cache)
            for sym, r in kept:
                stats["signals"] += 1
                last_sig[sym] = time.time()
                log.info("SEÑAL %s %s entrada %.6g SL %.6g TP1 %.6g puntuación %.0f (%s)", r["side"], sym,
                         r["entry"], r["sl"], r["tp1"], r["score"], r["trigger"])
                extra = (f"\nCoste comisiones ida/vuelta ≈ {cost_r(r['entry'], r['risk'], tracker.per_side):.2f}R"
                         f" · BTC {bias or 'N/D'}")
                notify.send(sniper.format_signal(sym, cfg.timeframe, r) + extra)
                tracker.add(sym, r, "enviada")
                await trader.on_signal(sym, r["side"], r["entry"], r["atr"], r["t"], r,
                                       plan=(r["sl"], r["tp1"], r["tp2"]))

        async def flusher():
            """Agrupa las señales de una misma vela y envía solo las mejores."""
            while True:
                await asyncio.sleep(1)
                now = time.time()
                for t in list(pending):
                    age = now - pending[t]["t0"]
                    if (age >= cfg.batch_wait and queue.empty()) or age >= 30:
                        items = pending.pop(t)["items"]
                        try:
                            await flush(items)
                        except Exception:
                            stats["errors"] += 1
                            log.exception("error enviando señales")

        async def worker():
            while True:
                sym = await queue.get()
                try:
                    await process(sym)
                except Exception:
                    stats["errors"] += 1
                    log.exception("error procesando %s", sym)
                await asyncio.sleep(0)  # cede el bucle: mantiene vivos WebSocket y Telegram

        def blocks_text():
            if not blocks:
                return "sin datos aún"
            return ", ".join(f"{k} ×{v}" for k, v in sorted(blocks.items(), key=lambda kv: -kv[1])[:6])

        async def heartbeat():
            prev, since_tg = 0, 0.0
            while True:
                await asyncio.sleep(300)
                since_tg += 5
                idle = (time.time() - stats["last"]) / 60 if stats["last"] else (time.time() - stats["start"]) / 60
                mute = idle > 3 * cfg.bar_ms / 60000
                log.info("ESTADO datos=%s msgs=%d velas=%d (+%d) señales=%d errores=%d sin_velas=%.1f min bloqueos: %s",
                         feed.mode, feed.msgs, stats["bars"], stats["bars"] - prev, stats["signals"], stats["errors"],
                         idle, blocks_text())
                if mute:
                    log.error("NO LLEGAN VELAS desde hace %.0f min. Revisa región de Railway / endpoint de Binance.", idle)
                if cfg.heartbeat_min > 0 and since_tg >= cfg.heartbeat_min:
                    since_tg = 0
                    warn = f"\n⚠️ Sin velas nuevas hace {idle:.0f} min: revisa los logs de Railway." if mute else ""
                    notify.send(f"💓 Bot vivo · {cfg.timeframe} · {len(syms)} monedas · datos {feed.mode}\n"
                                f"Velas procesadas +{stats['bars'] - prev} · señales totales {stats['signals']} · "
                                f"errores {stats['errors']}\n"
                                f"{tracker.summary_line()}\n"
                                f"Lo que más bloquea: {blocks_text()}{warn}")
                prev = stats["bars"]
                tracker.save(force=True)

        async def on_switch(n, kind="bingx"):
            if kind == "rest":
                notify.send("⚠️ El WebSocket de Binance no entrega velas. Uso sondeo REST de Binance "
                            f"({n} monedas): las señales llegan unos segundos después del cierre de vela.")
            else:
                notify.send(f"⚠️ Binance bloquea la región de este servidor. Uso BingX por sondeo ({n} monedas). "
                            "Para WebSocket, cambia la región de Railway a Europa o Singapur.")

        async def on_command(chat, text):
            cmd = text.split()[0].split("@")[0].lower()
            if cfg.tg_chat and chat != cfg.tg_chat:
                return "No autorizado." if cmd == "/start" else None
            if cmd == "/start":
                return (f"Tu chat_id es {chat}. " + ("" if cfg.tg_chat else "Ponlo en TELEGRAM_CHAT_ID y reinicia.")
                        + "\nComandos: /status /stats /positions /top /why [MONEDA] /test /pause /resume")
            if cmd == "/status":
                up = (time.time() - stats["start"]) / 3600
                return (f"Monedas: {len(syms)} · TF {cfg.timeframe} · Fuente {feed.source} · datos {feed.mode} "
                        f"({feed.msgs} msgs WS)\n"
                        f"Velas procesadas: {stats['bars']} · activo {up:.1f} h\n"
                        f"Trading: {'ON' if cfg.trading_enabled else 'OFF'} · "
                        f"{'REAL' if trader.live else 'PAPER/DRY'} · {'PAUSADO' if trader.paused else 'activo'}\n"
                        f"Estrategia: {cfg.strategy} · señales {stats['signals']} · errores {stats['errors']}\n"
                        f"Paper: equity {trader.equity:.2f} · abiertas {len(trader.paper)} · "
                        f"W/L {trader.stats['wins']}/{trader.stats['losses']} · PnL {trader.stats['pnl']:+.2f}")
            if cmd == "/stats":
                return tracker.stats_text() if cfg.strategy == "sniper" else "Estadísticas solo con STRATEGY=sniper."
            if cmd == "/positions":
                return trader.positions_text()
            if cmd == "/pause":
                trader.paused = True
                return "⏸ Operativa pausada (las alertas siguen)."
            if cmd == "/resume":
                trader.paused = False
                return "▶️ Operativa reanudada."
            if cmd == "/test":
                return "✅ Telegram funciona. El bot está recibiendo velas." if stats["bars"] else "✅ Telegram funciona, pero aún no llegó ninguna vela cerrada."
            if cmd == "/why":
                parts = text.split()
                if len(parts) > 1 and cfg.strategy == "sniper":
                    sym = parts[1].upper().replace("-", "")
                    if not sym.endswith("USDT"):
                        sym += "USDT"
                    return sniper.why_text(sym, scores[sym]) if sym in scores else f"Sin datos de {sym}."
                return "Motivos que más bloquean señales:\n" + blocks_text()
            if cmd == "/top" and cfg.strategy == "sniper":
                if not scores:
                    return "Aún sin datos."
                lg = sorted(scores.items(), key=lambda kv: -kv[1]["long_score"])[:8]
                sh = sorted(scores.items(), key=lambda kv: -kv[1]["short_score"])[:8]
                return ("🟢 Mayor puntuación LONG:\n" + ", ".join(f"{k} {r['long_score']:.0f}" for k, r in lg)
                        + "\n\n🔴 Mayor puntuación SHORT:\n" + ", ".join(f"{k} {r['short_score']:.0f}" for k, r in sh))
            if cmd == "/top":
                if not scores:
                    return "Aún sin datos."
                srt = sorted(scores.items(), key=lambda kv: kv[1]["confluence"])
                bear = ", ".join(f"{s} {r['confluence']:.0f}" for s, r in srt[:8])
                bull = ", ".join(f"{s} {r['confluence']:.0f}" for s, r in srt[::-1][:8])
                return f"🟢 Mayor confluencia:\n{bull}\n\n🔴 Menor confluencia:\n{bear}"
            return None

        await notify.check()
        if cfg.startup_message:
            notify.send(f"✅ V46 Bot iniciado\nMonedas: {len(syms)} ({feed.source}"
                        f"{' ' + cfg.binance_market if feed.source == 'binance' else ''}) · TF {cfg.timeframe}\n"
                        f"Estrategia: {cfg.strategy}"
                        f"{' (sesgo ' + cfg.sniper.get('htf', '15m') + ')' if cfg.strategy == 'sniper' else ''}"
                        f"{' · filtros: SL≥' + format(cfg.min_sl_pct, 'g') + '%, máx ' + str(cfg.max_signals_bar) + ' señales/vela, mercado ' + cfg.market_filter if cfg.strategy == 'sniper' else ''}"
                        f" · Alertas: {'solo señales' if cfg.strategy == 'sniper' else cfg.alert_selection} · Trading: "
                        f"{'REAL' if trader.live else ('PAPER' if cfg.trading_enabled else 'OFF')}")

        async with asyncio.TaskGroup() as tg:
            tg.create_task(worker())
            tg.create_task(flusher())
            tg.create_task(heartbeat())
            tg.create_task(notify.run_commands(on_command))
            tg.create_task(feed.stream(syms, on_candle, get_last, on_switch))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
