"""Vista pubblica: che cosa riceve chi apre la dashboard senza accesso (web.public_readonly).

Due regole. Si servono solo le rotte elencate qui, quindi un endpoint nuovo è privato finché non lo
si aggiunge; e da ogni risposta spariscono i dati che identificano la casa o le persone: posizione
esatta, rete, indirizzi, chat Telegram, seriali, note scritte a mano.

La posizione pubblica è arrotondata a 0,1° (circa 10 km). Distanza, azimut e arrivi P/S dei
terremoti si ricalcolano da lì: con quelli esatti basterebbero tre eventi per triangolare la casa.
"""
from __future__ import annotations

from .. import catalogs

COORD_DECIMALS = 1

ROUTES = {
    "/ws", "/api/status", "/api/config", "/api/meta",
    "/api/events", "/api/events/{id}", "/api/events/{id}/waveform", "/api/events/{id}/export.{fmt}",
    "/api/events/{id}/image.png", "/api/waveform", "/api/export/raw.{fmt}", "/api/export/events.csv",
    "/api/heli", "/api/heli/days", "/api/heli/marks",
    "/api/stats/minute", "/api/stats/noise_profile", "/api/stats/events", "/api/catalog",
}

CONFIG = {
    "station": ("name", "network", "code", "location", "timezone"),
    "sensor": ("driver", "sample_rate", "range_g", "dlpf"),
    "storage": ("raw_mode", "raw_ram_hours", "raw_retention_days"),
    "catalogs": ("sources", "radius_km", "min_mag"),
    "web": ("units", "time_display", "theme", "helicorder", "public_readonly"),
    "processing": None,             # None = sezione intera
    "trigger": None,
}
EVENT_PRIVATE = ("notes", "notified", "file_size", "cat_dist")
EVENT_EXTRA = ("why", "auto_class", "sensor", "net_duration", "below_noise")


def allowed(request) -> bool:
    res = request.match_info.route.resource
    return request.method == "GET" and res is not None and res.canonical in ROUTES


def coords(cfg) -> tuple:
    st = cfg["station"]
    if st["latitude"] is None or st["longitude"] is None:
        return None, None
    return round(st["latitude"], COORD_DECIMALS), round(st["longitude"], COORD_DECIMALS)


def config_view(cfg: dict) -> dict:
    out = {s: dict(cfg[s]) if keys is None else {k: cfg[s][k] for k in keys} for s, keys in CONFIG.items()}
    lat, lon = coords(cfg)
    out["station"].update(latitude=lat, longitude=lon, approximate=True)
    return out


def acq_view(acq: dict | None) -> dict | None:
    if not acq:
        return acq
    out = dict(acq)
    out["sensor"] = {k: v for k, v in (acq.get("sensor") or {}).items() if k in ("chip", "fs", "range_g", "dlpf_hz")}
    if out.get("sensor_error"):
        out["sensor_error"] = "sensore non disponibile"
    return out


def event_view(e: dict) -> dict:
    out = {k: v for k, v in e.items() if k not in EVENT_PRIVATE}
    if isinstance(out.get("extra"), dict):
        out["extra"] = {k: v for k, v in out["extra"].items() if k in EVENT_EXTRA}
    else:
        out.pop("extra", None)              # riga grezza del database: JSON non filtrato
    return out


def catalog_view(c: dict, cfg: dict) -> dict:
    return catalogs.enrich({k: v for k, v in c.items() if k not in ("notified", "fetched")}, *coords(cfg))


def status_view(st: dict) -> dict:
    s, cat = st["system"], st["catalog"]
    last = st["last_event"]
    return {**{k: st[k] for k in ("now", "version", "admin", "acq_connected", "events_24h", "max_pga_24h",
                                  "sensitivity", "health")},
            "acq": acq_view(st["acq"]), "last_event": event_view(last) if last else None,
            "system": {k: s[k] for k in ("cpu_temp", "disk_pct", "uptime")},
            "network": {"mode": (st["network"] or {}).get("mode")}, "alerts": {},
            "catalog": {"t": cat["t"], "fetched": cat["fetched"], "errors": []} if cat else None}


def ws_view(msg: dict) -> dict | None:
    """Messaggio WebSocket per i visitatori; None = non si manda (i testi delle allerte contengono
    distanza dalla stazione, nome della rete Wi-Fi e altri dettagli)."""
    t = msg.get("t")
    if t == "alert":
        return None
    if t == "status":
        return acq_view(msg)
    if t == "sensor":
        return {"t": t, "ok": msg.get("ok")}
    if t == "event" and msg.get("event"):
        return {**msg, "event": event_view(msg["event"])}
    return msg
