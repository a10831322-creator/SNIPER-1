"""Filtros de calidad y selección por vela (lógica pura, probada en smoke_test)."""
from config import TF_MS
import sniper


def market_bias(store, cfg, cache):
    """Sesgo de BTC (u otra moneda líder) en la temporalidad superior. None si no hay datos."""
    arr = store.get(cfg.market_symbol)
    if arr is None or len(arr) < 150:
        return None
    key = float(arr[-1, 0])
    if cache.get("t") == key:
        return cache.get("v")
    ms = TF_MS.get(cfg.sniper.get("htf", "15m"), 900_000)
    if ms <= cfg.bar_ms:
        ms = cfg.bar_ms * 5
    v = sniper._htf_bias(arr[:, 0], arr[:, 4], ms)
    cache["t"], cache["v"] = key, v
    return v


def filter_reason(r, cfg, bias):
    """Devuelve (clave, etiqueta) si la señal debe filtrarse, o None."""
    pct = r["risk"] / r["entry"] * 100
    if pct < cfg.min_sl_pct:
        return "sl_corto", f"SL<{cfg.min_sl_pct:g}%"
    if cfg.market_filter == "btc" and bias:
        if (bias == "BAJISTA" and r["side"] == "LONG") or (bias == "ALCISTA" and r["side"] == "SHORT"):
            return "contra_btc", "contra BTC"
    return None


def select_batch(items, max_total, max_side):
    """items: [(sym, r)] de la misma vela. Devuelve (enviadas, descartadas) ordenadas por calidad."""
    def key(it):
        rv = it[1].get("rvol")
        return (-it[1]["score"], -(rv if rv == rv and rv is not None else 0.0))
    kept, dropped, per = [], [], {"LONG": 0, "SHORT": 0}
    for it in sorted(items, key=key):
        side = it[1]["side"]
        if len(kept) >= max_total or per[side] >= max_side:
            dropped.append(it)
        else:
            kept.append(it)
            per[side] += 1
    return kept, dropped
