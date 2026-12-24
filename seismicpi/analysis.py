"""Parametri e classificazione degli eventi.

I parametri si accumulano campione per campione durante l'evento (EventAccumulator): a fine
evento non serve rielaborare la forma d'onda, cosa che sul Pi Zero bloccherebbe l'acquisizione.

Un MEMS da 2-3 mg di rumore mostra "picchi" di 6-10 mg anche a sensore fermo: presi così com'è,
diventerebbero intensità III. I picchi si misurano perciò in una banda limitata e da ognuno si
sottrae in quadratura il contributo del rumore misurato subito prima dell'evento. Verificato con
terremoti sintetici sommati al rumore vero di una stazione: errore mediano entro il 10% da 5 mg.

La classificazione è euristica, basata su durata, frequenza dominante e rapporto H/V: separa
bene gli urti domestici dai segnali sismici, ma la conferma vera arriva dai cataloghi INGV/EMSC.
"""
from __future__ import annotations

import math

from . import dsp

CLASSES = {
    "impulso": "Impulso locale (urto, porta, oggetto caduto)",
    "rumore_locale": "Rumore locale (passi, traffico, elettrodomestici)",
    "possibile_sisma": "Possibile terremoto",
    "sisma_confermato": "Terremoto confermato da catalogo",
    "manuale": "Registrazione manuale",
    "test": "Evento di prova",
    "sconosciuto": "Non classificato",
}

LABELS = {
    "terremoto": "Terremoto",
    "passi": "Passi / persone",
    "porta": "Porta / urto",
    "traffico": "Traffico / mezzi pesanti",
    "elettrodomestico": "Elettrodomestico",
    "vento": "Vento / temporale",
    "lavori": "Lavori / cantiere",
    "animale": "Animale domestico",
    "prova": "Prova / test",
    "falso": "Falso allarme",
    "altro": "Altro",
}


PEAK_K = 2.5        # quanto rumore (in RMS del modulo 3D) si toglie in quadratura dal picco
PEAK_K_AXIS = 3.0   # lo stesso per un asse solo
WIN_K = 1.7         # energia di una finestra rispetto al rumore perché conti come segnale
FLOOR_K = 3.7       # massimo che il solo rumore raggiunge in qualche minuto: sotto, non c'è segnale


def denoise(peak: float, noise: float, k: float = PEAK_K) -> float:
    """Picco ripulito dal rumore: radice di picco² − (k·rumore)², mai negativo."""
    return math.sqrt(max(0.0, peak * peak - (k * noise) ** 2))


class EventAccumulator:
    """noise_mg e noise_vel: rumore RMS per asse prima dell'evento, nella stessa banda dei campioni."""

    def __init__(self, t_trigger: float, reason: str, fs: float, noise_mg=(0.0, 0.0, 0.0),
                 noise_vel=(0.0, 0.0, 0.0)):
        self.t_trigger = t_trigger
        self.noise = tuple(noise_mg)
        self.noise_v = math.sqrt(sum(n * n for n in noise_mg))
        self.noise_vel = tuple(noise_vel)
        # durata del segnale: energia media su finestre di 1 s che avanzano di mezzo secondo
        self.win_n = max(1, int(fs * 0.5))
        self.win_e = 0.0
        self.win_k = 0
        self.wins = []
        self.reason = reason
        self.fs = fs
        self.dt = 1.0 / fs
        self.pga = [0.0, 0.0, 0.0]          # mg per asse
        self.pga_v = 0.0
        self.raw_v = 0.0                    # picco del modulo a banda intera, non corretto
        self.pgv = [0.0, 0.0, 0.0]          # cm/s
        self.peak_ratio = 0.0
        self.arias = 0.0                    # somma a² dt (m²/s³)
        self.cav = 0.0                      # somma |a| dt (g·s)
        # passaggi per lo zero "con isteresi" (trigger di Schmitt): si conta un'oscillazione solo
        # quando il segnale passa da +soglia a −soglia, così il rumore bianco del MEMS non conta
        self.zc = [0, 0, 0]
        self.sign = [0, 0, 0]
        self.thr = [max(1.0, 2.5 * n) for n in noise_mg]
        self.zc_last = [None, None, None]       # campione dell'ultimo passaggio contato
        self.half = [[], [], []]                # semiperiodi (campioni) fra passaggi consecutivi
        self.active_samples = 0
        self.t_detrigger = None
        self.n = 0

    @property
    def detected(self) -> bool:
        """Il trigger ha già dimostrato che c'è un segnale; per le registrazioni manuali invece
        decide il picco: deve superare il massimo raggiungibile dal solo rumore."""
        return self.reason in ("stalta", "pga") or self.pga_v > FLOOR_K * self.noise_v

    def pga_now(self) -> float:
        return denoise(self.pga_v, self.noise_v) if self.detected else 0.0

    def add(self, acc_mg, vel_cms, v_mg, ratio, active: bool, raw_mg: float | None = None):
        self.n += 1
        raw = v_mg if raw_mg is None else raw_mg
        if raw > self.raw_v:
            self.raw_v = raw
        if ratio > self.peak_ratio:
            self.peak_ratio = ratio
        if v_mg > self.pga_v:
            self.pga_v = v_mg
        for i in range(3):
            a = acc_mg[i]
            aa = a if a >= 0 else -a
            if aa > self.pga[i]:
                self.pga[i] = aa
            vv = vel_cms[i] if vel_cms[i] >= 0 else -vel_cms[i]
            if vv > self.pgv[i]:
                self.pgv[i] = vv
            if active:
                th = self.thr[i]
                sg = 1 if a > th else -1 if a < -th else 0
                if sg and sg != self.sign[i]:
                    if self.sign[i]:
                        self.zc[i] += 1
                        if self.zc_last[i] is not None and len(self.half[i]) < 4000:
                            self.half[i].append(self.n - self.zc_last[i])
                        self.zc_last[i] = self.n
                    self.sign[i] = sg
        g = v_mg / 1000.0
        self.arias += (g * dsp.G) ** 2 * self.dt
        self.cav += g * self.dt
        if active:
            self.active_samples += 1
            self.win_e += v_mg * v_mg
            self.win_k += 1
            if self.win_k == self.win_n:
                self.wins.append(self.win_e / self.win_n)
                self.win_e = 0.0
                self.win_k = 0

    def signal_duration(self) -> float:
        """Secondi fra la prima e l'ultima finestra in cui il segnale emerge dal rumore.

        La durata "sopra soglia" non basta a riconoscere un urto: la STA tiene acceso il trigger anche
        dopo che il segnale è finito, tanto più a lungo quanto più era forte."""
        w = self.wins + ([self.win_e / self.win_k] if self.win_k >= self.win_n // 2 else [])
        if not w:
            return self.active_samples * self.dt
        pairs = [(a + b) / 2 for a, b in zip([self.noise_v ** 2] + w, w)]
        thr = max(WIN_K * self.noise_v ** 2, 0.002 * max(pairs))
        on = [i for i, e in enumerate(pairs) if e > thr]
        return max(0.5, (on[-1] - on[0]) * 0.5) if on else 0.0

    def result(self, t_end_active: float) -> dict:
        duration = max(0.0, t_end_active - self.t_trigger)
        ok = self.detected
        pga = [denoise(self.pga[i], self.noise[i], PEAK_K_AXIS) if ok else 0.0 for i in range(3)]
        pgv = [denoise(self.pgv[i], self.noise_vel[i], PEAK_K_AXIS) if ok else 0.0 for i in range(3)]
        pga_v = self.pga_now()
        dom = max(range(3), key=lambda i: (pga[i], self.pga[i]))
        act_s = self.active_samples / self.fs
        # frequenza dominante: mediana dei semiperiodi sopra il rumore nella parte attiva (la mediana
        # non risente delle oscillazioni saltate quando il segnale è debole); se sono troppo pochi si
        # ricava dal rapporto PGA/PGV dell'asse principale (f = a / 2πv per un'onda armonica)
        half = sorted(self.half[dom])
        if len(half) >= 3:
            dom_freq = self.fs / (2 * half[len(half) // 2])
        elif pga[dom] > 0 and pgv[dom] > 1e-6 and act_s > 0.2:
            dom_freq = pga[dom] / 1000 * dsp.GAL_PER_G / (2 * math.pi * pgv[dom])
        else:
            dom_freq = None
        h = max(pga[0], pga[1])
        vert = max(pga[2], self.noise[2])       # Z sotto il rumore: il rapporto è un limite inferiore
        hv = h / vert if vert > 0 and h > 0 else None
        noise_e = self.noise_v ** 2 * self.n * self.dt * (dsp.G / 1000) ** 2
        noise_c = 0.92 * self.noise_v / 1000 * self.n * self.dt         # media del modulo di un rumore 3D
        r = {
            "duration": round(duration, 2), "trigger_reason": self.reason,
            "peak_ratio": round(self.peak_ratio, 2),
            "pga_e": round(pga[0], 3), "pga_n": round(pga[1], 3), "pga_z": round(pga[2], 3),
            "pga": round(pga_v, 3), "pga_raw": round(self.raw_v, 3), "noise_mg": round(self.noise_v, 3),
            "snr": round(self.pga_v / self.noise_v, 2) if self.noise_v > 0 else None,
            "pgv_e": round(pgv[0], 4), "pgv_n": round(pgv[1], 4), "pgv_z": round(pgv[2], 4),
            "pgv": round(max(pgv), 4),
            "arias": round(math.pi / (2 * dsp.G) * max(0.0, self.arias - noise_e), 6) if ok else 0.0,
            "cav": round(max(0.0, self.cav - noise_c), 5) if ok else 0.0,
            "dom_freq": round(dom_freq, 2) if dom_freq else None,
            "dom_axis": "ENZ"[dom],
            "hv_ratio": round(hv, 2) if hv else None,
            "mmi": dsp.mmi_estimate(pga_v / 1000 * dsp.GAL_PER_G, max(pgv)),
            "net_duration": round(min(duration, self.signal_duration()), 2),
        }
        cls, conf, why = classify(r)
        r.update({"class": cls, "confidence": conf})
        extra = r.setdefault("extra", {})
        extra["why"] = why
        extra["net_duration"] = r.pop("net_duration")
        if not ok:
            extra["below_noise"] = round(FLOOR_K * self.noise_v, 2)
        return r


def classify(p: dict) -> tuple[str, float, str]:
    dur = p.get("net_duration", p["duration"]) or 0
    f = p["dom_freq"]
    hv = p["hv_ratio"] or 1
    if p.get("trigger_reason") in ("manuale", "test"):
        return p["trigger_reason"], 1.0, "evento creato a mano"
    if f is None or dur <= 0:
        return "sconosciuto", 0.3, "segnale troppo breve o debole per stimarne frequenza e durata"
    # la frequenza separa meglio della durata: urti e passi eccitano pavimento e box sopra i 12 Hz, i
    # terremoti stanno quasi sempre sotto i 10; una scossa vicina di M3 può durare un secondo appena
    if f > 10:
        if dur < 2.0:
            return "impulso", 0.75, f"breve ({dur:.1f} s) e ad alta frequenza ({f:.0f} Hz)"
        return "rumore_locale", 0.6, f"frequenza dominante alta ({f:.0f} Hz): tipica di sorgenti vicine"
    if f < 0.3:
        return "sconosciuto", 0.3, f"oscillazione molto lenta ({f:.2f} Hz)"
    reasons = [f"durata {dur:.1f} s", f"frequenza {f:.1f} Hz"]
    if dur < 2.5:
        return "possibile_sisma", 0.35, ", ".join(reasons + ["breve: scossa vicina o debole, oppure un colpo sordo"])
    conf = 0.45
    if dur >= 6:
        conf += 0.15
    if hv >= 1.3:
        conf += 0.15
        reasons.append(f"moto prevalente orizzontale (H/V {hv:.1f})")
    if f <= 6:
        conf += 0.1
    return "possibile_sisma", round(min(conf, 0.9), 2), ", ".join(reasons)
