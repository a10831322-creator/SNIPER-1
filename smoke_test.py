"""Prueba offline con datos sintéticos: python smoke_test.py"""
import asyncio
import time

import numpy as np

import config
import engine
import signals
import sniper
from tracker import Tracker, cost_r
from trader import Trader


class N:
    def __init__(self): self.msgs = []
    def send(self, t, chat=None): self.msgs.append(t)


def synth(n=900, seed=1, bar=180_000):
    r = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(r.normal(0, 0.0025, n) + 0.0006 * np.sin(np.arange(n) / 40)))
    o = np.concatenate(([c[0]], c[:-1]))
    h = np.maximum(o, c) * (1 + r.uniform(0, 0.0025, n))
    l = np.minimum(o, c) * (1 - r.uniform(0, 0.0025, n))
    v = r.uniform(100, 1000, n) * (1 + 2 * (r.random(n) > 0.9))
    tb = v * np.clip(0.5 + 0.35 * np.sign(c - o) * r.random(n) + r.normal(0, 0.1, n), 0, 1)
    t = 1_700_000_000_000 + np.arange(n) * bar
    return np.column_stack((t, o, h, l, c, v, tb))


async def run():
    cfg = config.load()
    cfg.timeframe = "3m"
    cfg.trading_enabled, cfg.dry_run = True, True
    tr = Trader(cfg, N(), None, None)
    tr.path = "/tmp/v46_test_state.json"; tr.paper = {}
    sigs, nl, ns, dt, calls = 0, 0, 0, 0.0, 0
    blockers = {}
    for seed in range(1, 31):
        a = synth(seed=seed)
        mem = {}
        for end in range(600, 900):
            t0 = time.perf_counter()
            r = sniper.evaluate(a[:end], cfg, mem)
            dt += time.perf_counter() - t0; calls += 1
            assert r is not None
            await tr.on_bar(f"S{seed}", a[end - 1])
            if r["side"]:
                sigs += 1
                nl += r["side"] == "LONG"; ns += r["side"] == "SHORT"
                assert r["sl"] < r["entry"] < r["tp1"] < r["tp2"] if r["side"] == "LONG" else r["sl"] > r["entry"] > r["tp1"] > r["tp2"]
                await tr.on_signal(f"S{seed}", r["side"], r["entry"], r["atr"], r["t"], r, plan=(r["sl"], r["tp1"], r["tp2"]))
                last = (f"S{seed}", r)
            elif r["long_trig"] or r["short_trig"]:
                for b in (r["block_long"] if r["long_trig"] else r["block_short"]):
                    blockers[b] = blockers.get(b, 0) + 1
    print(f"Sniper: {calls} evaluaciones, {dt / calls * 1000:.1f} ms/eval")
    print(f"Señales con parámetros por defecto: {sigs} (LONG {nl} / SHORT {ns}) en 30 series x 300 velas")
    print("Bloqueos con disparador:", dict(sorted(blockers.items(), key=lambda kv: -kv[1])[:6]))
    print("Paper:", tr.stats, "equity", round(tr.equity, 2), "abiertas", len(tr.paper))
    if sigs:
        print(sniper.format_signal(*last[:1], "3m", last[1]))
        print(sniper.why_text(last[0], last[1]))
    assert sigs > 0, "ninguna señal en datos sintéticos"

    # relajado: debe haber más señales
    cfg.sniper = {"min_score": 55, "require_htf": False, "min_adx": 0}
    n2 = 0
    for seed in range(1, 11):
        a = synth(seed=seed); mem = {}
        for end in range(600, 900):
            n2 += bool(sniper.evaluate(a[:end], cfg, mem)["side"])
    print("Señales con filtros relajados:", n2)


    # ---------- Tracker: resultados exactos ----------
    cfg.tp1_pct, cfg.fee_pct, cfg.slip_pct, cfg.track_max_bars = 50, 0.05, 0.02, 5
    tk = Tracker(cfg, path="/tmp/v46_stats_test.json"); tk.agg = {}; tk.open = {}; tk.recent = []
    base = dict(side="LONG", entry=100.0, sl=99.0, tp1=101.5, tp2=103.0, t=1000.0, score=90, trigger="X", risk=1.0)
    def bar(t, hi, lo, cl): return [t, 100, hi, lo, cl, 1, 0]
    tk.add("A", base, "enviada"); tk.on_bar("A", bar(2000, 100.5, 98.9, 99.5))            # SL
    tk.add("B", base, "enviada"); tk.on_bar("B", bar(2000, 101.6, 100.2, 101)); tk.on_bar("B", bar(3000, 103.2, 101, 103))  # TP1 -> TP2
    tk.add("C", base, "enviada"); tk.on_bar("C", bar(2000, 101.6, 100.2, 101)); tk.on_bar("C", bar(3000, 101, 99.9, 100))   # TP1 -> BE
    tk.add("D", dict(base, side="SHORT", sl=101.0, tp1=98.5, tp2=97.0), "f:contra_btc")
    tk.on_bar("D", bar(2000, 99.9, 98.4, 99)); tk.on_bar("D", bar(3000, 99.5, 96.9, 97))                                    # SHORT TP1 -> TP2
    for i in range(5): tk.on_bar("A2", bar(4000 + i, 1, 1, 1))
    tk.add("E", base, "enviada")
    for i in range(5): tk.on_bar("E", bar(2000 + i, 100.8, 99.6, 100.4))                                                     # caduca
    c = tk.agg["enviada|ALL"]
    cr = cost_r(100, 1, 0.07)
    assert c["n"] == 4 and c["sl"] == 1 and c["tp2"] == 1 and c["be"] == 1 and c["exp"] == 1, c
    assert abs(c["rg"] - (-1 + (0.75 + 1.5) + 0.75 + 0.4)) < 1e-9, c["rg"]           # SL, TP2, BE, caducada +0.4R
    assert abs(c["rn"] - (c["rg"] - 4 * cr)) < 1e-9
    assert tk.agg["f:contra_btc|ALL"]["tp2"] == 1
    assert "ENVIADAS: 4" in tk.stats_text() and "contra_btc" in tk.stats_text()
    tk.save(force=True)
    tk2 = Tracker(cfg, path="/tmp/v46_stats_test.json"); assert tk2.agg["enviada|ALL"]["n"] == 4
    print("Tracker OK:", tk.summary_line())

    # ---------- Filtros y selección por vela ----------
    cfg.min_sl_pct, cfg.market_filter = 0.40, "btc"
    mk = lambda side, risk, score, rv=2.0: dict(side=side, entry=100.0, risk=risk, score=score, rvol=rv)
    assert signals.filter_reason(mk("LONG", 0.2, 90), cfg, None)[0] == "sl_corto"
    assert signals.filter_reason(mk("LONG", 0.5, 90), cfg, "BAJISTA")[0] == "contra_btc"
    assert signals.filter_reason(mk("SHORT", 0.5, 90), cfg, "ALCISTA")[0] == "contra_btc"
    assert signals.filter_reason(mk("SHORT", 0.5, 90), cfg, "BAJISTA") is None
    assert signals.filter_reason(mk("LONG", 0.5, 90), cfg, None) is None
    items = [(f"S{i}", mk("SHORT", 0.5, 90 - i)) for i in range(6)] + [("L1", mk("LONG", 0.5, 80))]
    kept, dropped = signals.select_batch(items, 4, 3)
    assert [k[0] for k in kept] == ["S0", "S1", "S2", "L1"] and len(dropped) == 3, kept
    print("Filtros OK")

    # ---------- Tope por lado en el trader ----------
    cfg.max_same_side, cfg.max_open, cfg.cooldown_bars = 2, 10, 0
    tr2 = Trader(cfg, N(), None, None); tr2.path = "/tmp/v46_t2.json"; tr2.paper = {}
    for i in range(4):
        await tr2.on_signal(f"Z{i}", "SHORT", 100.0, 1.0, 1_700_000_000_000 + i, {}, plan=(100.6, 99.1, 98.2))
    await tr2.on_signal("ZL", "LONG", 100.0, 1.0, 1_700_000_000_000, {}, plan=(99.4, 100.9, 101.8))
    assert sum(p["side"] == "SHORT" for p in tr2.paper.values()) == 2 and "ZL" in tr2.paper
    print("Tope por lado OK")

    # ---------- Pipeline completo (como main.py, sin red) ----------
    cfg.max_same_side, cfg.cooldown_bars = 2, 8
    cfg.sniper = {"min_score": 60}
    cfg.max_signals_bar, cfg.max_side_bar = 2, 2
    store = {"BTCUSDT": synth(seed=99)}
    for i in range(12): store[f"C{i}USDT"] = synth(seed=100 + i)
    tk3 = Tracker(cfg, path="/tmp/v46_stats_test3.json"); tk3.agg = {}; tk3.open = {}
    mems = {k: {} for k in store}; cache = {}; sent = filt = 0
    for end in range(600, 900):
        batch = []
        for k, a in store.items():
            tk3.on_bar(k, a[end - 1])
            r = sniper.evaluate(a[:end], cfg, mems[k])
            if r and r["side"]:
                cache.clear()
                why = signals.filter_reason(r, cfg, signals.market_bias({q: v[:end] for q, v in store.items()}, cfg, cache))
                if why:
                    tk3.add(k, r, "f:" + why[0]); filt += 1
                else:
                    batch.append((k, r))
        kept, dropped = signals.select_batch(batch, cfg.max_signals_bar, cfg.max_side_bar)
        assert len(kept) <= 2
        for k, r in dropped: tk3.add(k, r, "f:limite_vela")
        for k, r in kept: tk3.add(k, r, "enviada"); sent += 1
    print(f"Pipeline: {sent} enviadas, {filt} filtradas, {sum(c['n'] for c in tk3.agg.values())} resueltas")
    print(tk3.stats_text())

    # motor V46 antiguo sigue funcionando con 7 columnas
    mem = {}
    res = engine.analyze(synth()[:700], cfg.params, mem, cfg.bar_ms)
    assert res is not None
    # compatibilidad con 6 columnas
    assert sniper.evaluate(synth()[:700, :6], cfg, {}) is not None
    print("OK")

asyncio.run(run())
