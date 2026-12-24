"""Che cosa può sentire davvero la stazione: scuotimento atteso, soglia di scatto, magnitudo minima
rilevabile per distanza e diagnosi della «stazione sorda».

Lo scuotimento atteso viene dalla legge di attenuazione italiana ITA10 (Bindi et al. 2011, PGA
orizzontale su roccia, coefficienti della Tabella 5). È tarata per M 4,1-6,9 entro 200 km: fuori da
lì è un'estrapolazione e vale come ordine di grandezza. La dispersione naturale è comunque un
fattore 2 in più o in meno (sigma 0,337 in log10), e il terreno sotto casa può aggiungerne un altro.
"""
from __future__ import annotations

import math
import time

SIGMA_LOG10 = 0.337
MATCH_SIGMA = 2.5            # scarto massimo fra picco osservato e atteso per confermare un evento
REF_DISTANCES = (10, 30, 50, 100, 200)
MAG_MAX = 7.5                # oltre, la legge non ha senso: si dichiara "non rilevabile"

DEAF_DAYS = 7
DEAF_MIN_MINUTES = 3 * 1440  # servono almeno 3 giorni di dati per dire che la casa è "muta"
DEAF_PEAK_RATIO = 5.5        # il solo rumore del sensore non supera ~5 volte il suo RMS in due mesi


def expected_pga_mg(mag: float, dist_km: float, depth_km: float | None = None) -> float:
    """PGA orizzontale mediana attesa (mg), ITA10 su roccia. Per i terremoti profondi la distanza
    di riferimento della legge (10,3 km) viene sostituita dalla profondità vera."""
    r = math.hypot(dist_km, max(10.322, depth_km or 0.0))
    fm = -0.262 * (mag - 6.75) - 0.0707 * (mag - 6.75) ** 2 if mag <= 6.75 else 0.0
    lg = 3.672 + (-1.940 + 0.413 * (mag - 5)) * math.log10(r) - 1.34e-4 * (r - 1) + fm
    return 10 ** lg / 0.980665


def min_magnitude(dist_km: float, threshold_mg: float) -> float | None:
    """Magnitudo più piccola il cui scuotimento mediano supera la soglia; None se nessuna."""
    m = 1.0
    while m <= MAG_MAX + 1e-9:
        if expected_pga_mg(m, dist_km) >= threshold_mg:
            return round(m, 1)
        m += 0.1
    return None


def trigger_threshold_mg(trig: dict, noise_mg: float) -> float:
    """PGA orizzontale che fa scattare il trigger una volta su due, dato il rumore RMS nella banda
    di trigger. Il rapporto fra picco ed energia media dentro la finestra STA cresce con la finestra:
    i coefficienti vengono da scosse sintetiche sommate al rumore vero di una stazione."""
    crest = 1.5 + 0.85 * trig["sta_s"]
    sta = math.sqrt(max(trig["on_ratio"] - 1.0, 0.05)) * noise_mg
    thr = crest * max(sta, trig["min_sta_mg"])
    if trig["pga_threshold_mg"] > 0:
        thr = min(thr, trig["pga_threshold_mg"])
    return thr


def detectable(mag, dist_km, depth_km=None, threshold_mg: float = 4.0, sigmas: float = 0.0) -> bool:
    """True se lo scuotimento atteso, aumentato di `sigmas` deviazioni, arriva alla soglia."""
    if mag is None or dist_km is None:
        return False
    return expected_pga_mg(mag, dist_km, depth_km) * 10 ** (sigmas * SIGMA_LOG10) >= threshold_mg


def plausible_match(pga_mg, mag, dist_km, depth_km=None) -> bool:
    """Il picco misurato è compatibile con quel terremoto? Vale solo il limite superiore: una scossa
    non può essere molto più forte dell'atteso; più debole sì (terreno, edificio, rumore tolto)."""
    if mag is None or dist_km is None:
        return False
    limit = expected_pga_mg(mag, dist_km, depth_km) * 10 ** (MATCH_SIGMA * SIGMA_LOG10)
    return limit >= max(pga_mg or 0.0, 0.5)


def report(cfg: dict, status: dict | None) -> dict | None:
    """Riepilogo per dashboard, API e Telegram; None finché il rumore non è stato misurato."""
    noise = (status or {}).get("noise_band_mg")
    if not noise:
        return None
    thr = trigger_threshold_mg(cfg["trigger"], noise)
    return {"noise_mg": round(noise, 3), "threshold_mg": round(thr, 2),
            "min_mag": [[d, min_magnitude(d, thr)] for d in REF_DISTANCES]}


def deafness(con, now: float | None = None) -> dict:
    """Cerca nelle statistiche al minuto degli ultimi giorni un qualsiasi segno di vita (un passo,
    una porta). Se non c'è, il sensore sta registrando solo il proprio rumore: o la stazione è in un
    posto davvero isolato, o il box non è accoppiato al pavimento.

    state: ok | deaf | flat (segnale quasi nullo, sensore bloccato) | unknown (pochi dati)"""
    now = now or time.time()
    t1 = now - DEAF_DAYS * 86400
    n, avg = con.execute("SELECT COUNT(*), AVG(rms_v) FROM stats_minute WHERE t > ? AND rms_v IS NOT NULL",
                         (t1,)).fetchone()
    out = {"state": "unknown", "minutes": n, "days": DEAF_DAYS, "loud_minutes": None, "max_ratio": None}
    if n < DEAF_MIN_MINUTES:
        return out
    if avg < 0.3:
        return {**out, "state": "flat"}
    # riferimento: il quarto più silenzioso dei minuti, che gli eventi non toccano
    ref = con.execute("SELECT rms_v FROM stats_minute WHERE t > ? AND rms_v IS NOT NULL ORDER BY rms_v "
                      "LIMIT 1 OFFSET ?", (t1, n // 4)).fetchone()[0]
    loud, top = con.execute("SELECT SUM(peak_v > ?), MAX(peak_v) FROM stats_minute WHERE t > ?",
                            (DEAF_PEAK_RATIO * ref, t1)).fetchone()
    out.update(loud_minutes=loud or 0, max_ratio=round((top or 0) / ref, 2) if ref else None,
               state="ok" if loud else "deaf")
    return out


def summary_line(rep: dict | None) -> str:
    """Una riga leggibile per Telegram: «scatta da ~3,5 mg · minimo M4.1 a 10 km, …»."""
    if not rep:
        return "in attesa della misura del rumore"
    parts = [f"M{m:.1f} a {d} km" if m is not None else f"nulla a {d} km" for d, m in rep["min_mag"] if d in (10, 50, 100)]
    return f"scatta da ~{rep['threshold_mg']:.1f} mg · minimo {', '.join(parts)}"
