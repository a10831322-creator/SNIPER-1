"""Seguimiento virtual de TODAS las señales (enviadas y filtradas) para medir si la estrategia acierta.

Reglas (iguales al paper trading): SL antes que TP si tocan en la misma vela; tras TP1 se cierra
TP1_PCT % y el SL pasa a break-even; el resto va a TP2. Resultado en múltiplos de R, bruto y neto de
comisiones + deslizamiento (FEE_PCT + SLIPPAGE_PCT por lado).
"""
import json
import logging
import os
import time

log = logging.getLogger("tracker")


def cost_r(entry, risk, per_side_pct):
    """Coste de ida y vuelta expresado en R."""
    return 2 * per_side_pct / 100 * entry / risk if risk > 0 else 0.0


def _blank():
    return {"n": 0, "tp1": 0, "tp2": 0, "sl": 0, "be": 0, "exp": 0, "wins": 0, "rg": 0.0, "rn": 0.0}


class Tracker:
    def __init__(self, cfg, path=None):
        self.cfg = cfg
        self.per_side = cfg.fee_pct + cfg.slip_pct
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", ".")
        self.path = path or os.path.join(vol, "v46_stats.json")
        self.open = {}
        self.agg = {}
        self.recent = []
        self._last_save = 0.0
        self._load()

    # ---------- persistencia ----------
    def _load(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.agg, self.open, self.recent = d.get("agg", {}), d.get("open", {}), d.get("recent", [])
            log.info("Estadísticas restauradas: %d señales abiertas, %d categorías", len(self.open), len(self.agg))
        except Exception:
            pass

    def save(self, force=False):
        if not force and time.time() - self._last_save < 15:
            return
        self._last_save = time.time()
        try:
            with open(self.path, "w") as f:
                json.dump({"agg": self.agg, "open": self.open, "recent": self.recent[-50:]}, f)
        except Exception as e:  # noqa
            log.debug("no se pudo guardar estadísticas: %s", e)

    # ---------- alta de señales ----------
    def add(self, sym, r, tag):
        """r: dict de sniper.evaluate con side/entry/sl/tp1/tp2/t/score/trigger/risk."""
        cur = self.open.get(sym)
        if cur and not (cur["tag"] != "enviada" and tag == "enviada"):
            return
        self.open[sym] = {
            "side": r["side"], "entry": r["entry"], "sl": r["sl"], "sl0": r["sl"], "tp1": r["tp1"],
            "tp2": r["tp2"], "t": r["t"], "tag": tag, "score": r.get("score", 0),
            "trigger": r.get("trigger") or "-", "risk": abs(r["entry"] - r["sl"]),
            "bars": 0, "tp1_done": False,
        }

    # ---------- seguimiento ----------
    def on_bar(self, sym, bar):
        s = self.open.get(sym)
        if not s or float(bar[0]) <= s["t"]:
            return
        s["bars"] += 1
        hi, lo, cl = float(bar[2]), float(bar[3]), float(bar[4])
        long = s["side"] == "LONG"
        for _ in range(2):
            sl = s["sl"]
            if (lo <= sl) if long else (hi >= sl):
                self._finish(sym, s, "be" if s["tp1_done"] else "sl")
                return
            if not s["tp1_done"]:
                if (hi >= s["tp1"]) if long else (lo <= s["tp1"]):
                    s["tp1_done"] = True
                    s["sl"] = s["entry"]
                    continue
            elif (hi >= s["tp2"]) if long else (lo <= s["tp2"]):
                self._finish(sym, s, "tp2")
                return
            break
        if s["bars"] >= self.cfg.track_max_bars:
            self._finish(sym, s, "exp", cl)

    def _finish(self, sym, s, res, close=None):
        frac = self.cfg.tp1_pct / 100
        risk = s["risk"]
        sg = 1 if s["side"] == "LONG" else -1
        tp1_r = abs(s["tp1"] - s["entry"]) / risk
        tp2_r = abs(s["tp2"] - s["entry"]) / risk
        if res == "sl":
            rg = -1.0
        elif res == "be":
            rg = frac * tp1_r
        elif res == "tp2":
            rg = frac * tp1_r + (1 - frac) * tp2_r
        else:  # expirada: se cierra al precio de la última vela
            r = (close - s["entry"]) * sg / risk
            rg = frac * tp1_r + (1 - frac) * max(r, 0.0) if s["tp1_done"] else r
        rn = rg - cost_r(s["entry"], risk, self.per_side)
        keys = [f"{s['tag']}|ALL", f"{s['tag']}|{s['side']}"]
        if s["tag"] == "enviada":
            keys.append(f"trig|{s['trigger']}")
        for k in keys:
            c = self.agg.setdefault(k, _blank())
            c["n"] += 1
            c["rg"] += rg
            c["rn"] += rn
            c["wins"] += rn > 0
            if res == "sl":
                c["sl"] += 1
            elif res == "exp":
                c["exp"] += 1
                c["tp1"] += bool(s["tp1_done"])
            else:
                c["tp1"] += 1
                c["be"] += res == "be"
                c["tp2"] += res == "tp2"
        self.recent.append({"sym": sym, "side": s["side"], "tag": s["tag"], "res": res,
                            "rn": round(rn, 2), "trig": s["trigger"]})
        del self.open[sym]
        self.save()

    # ---------- informes ----------
    def _line(self, key, label):
        c = self.agg.get(key)
        if not c or not c["n"]:
            return f"{label}: sin resultados aún"
        n = c["n"]
        pc = lambda x: f"{100 * x / n:.0f}%"  # noqa: E731
        return (f"{label}: {n} · TP1 {pc(c['tp1'])} · TP2 {pc(c['tp2'])} · SL {pc(c['sl'])} · "
                f"BE {pc(c['be'])} · caducadas {pc(c['exp'])} · R neto medio {c['rn'] / n:+.2f} · total {c['rn']:+.1f}R")

    def summary_line(self):
        c = self.agg.get("enviada|ALL")
        opened = sum(1 for s in self.open.values() if s["tag"] == "enviada")
        if not c or not c["n"]:
            return f"Resultados: aún sin señales resueltas ({opened} en seguimiento)"
        n = c["n"]
        return (f"Resultados enviadas: {n} resueltas · TP1 {100 * c['tp1'] / n:.0f}% · SL {100 * c['sl'] / n:.0f}% · "
                f"R neto medio {c['rn'] / n:+.2f} · total {c['rn']:+.1f}R ({opened} abiertas)")

    def stats_text(self):
        out = [f"📊 Resultados de señales (neto de comisiones+deslizamiento ≈ {2 * self.per_side:.2f}% ida y vuelta)",
               self._line("enviada|ALL", "ENVIADAS"),
               "  " + self._line("enviada|LONG", "LONG"),
               "  " + self._line("enviada|SHORT", "SHORT")]
        filt = sorted({k.split("|")[0] for k in self.agg if k.startswith("f:")})
        if filt:
            out.append("\nFILTRADAS (no enviadas, seguidas igualmente):")
            for tag in filt:
                out.append("  " + self._line(f"{tag}|ALL", tag[2:]))
            out.append("Si una filtrada rinde peor que las enviadas, ese filtro ayuda; si rinde mejor, sobra.")
        trig = [(k[5:], c) for k, c in self.agg.items() if k.startswith("trig|") and c["n"] >= 5]
        if trig:
            trig.sort(key=lambda kc: -kc[1]["rn"] / kc[1]["n"])
            out.append("\nPOR DISPARADOR (≥5 señales):")
            for name, c in trig[:8]:
                out.append(f"  {name}: {c['n']} · R neto medio {c['rn'] / c['n']:+.2f} · acierto {100 * c['wins'] / c['n']:.0f}%")
        out.append(f"\nEn seguimiento ahora: {len(self.open)}")
        return "\n".join(out)
