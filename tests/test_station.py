"""Misure al netto del rumore, orientamento, sensibilità della stazione, cataloghi e vista pubblica."""
import asyncio
import json
import math
import os
import random
import tempfile
import time
import unittest

from test_core import TMP      # imposta le cartelle di prova prima di importare il pacchetto

from seismicpi import acquisition, analysis, catalogs, config, db, dsp, sensitivity, sysinfo

FS = 100.0


def record(signal, seconds, noise=2.0, seed=1, reason="stalta"):
    """Evento registrato da un sensore con rumore bianco `noise` (mg per asse) più signal(t)."""
    rng = random.Random(seed)
    vel = [dsp.Velocity(FS, 0.2) for _ in range(3)]
    meter = dsp.NoiseMeter(30, FS)

    def sample(t):
        c = [rng.gauss(0, noise) + s for s in signal(t)]
        return c, [vel[k](c[k] / 1000) for k in range(3)]
    for _ in range(3000):
        c, v = sample(-1.0)
        meter(*c, *v)
    acc = analysis.EventAccumulator(0.0, reason, FS, meter.acc, meter.vel)
    for i in range(int(seconds * FS)):
        c, v = sample(i / FS)
        acc.add(c, v, math.sqrt(sum(x * x for x in c)), 3.0, i / FS < seconds - 2)
    return acc.result(seconds - 2)


def burst(freq, dur, amp):
    def f(t):
        a = amp * math.sin(math.pi * t / dur) ** 2 * math.sin(2 * math.pi * freq * t) if 0 <= t < dur else 0.0
        return a, a * 0.5, a * 0.4
    return f


def base_config(**over):
    return config.patch(config.DEFAULTS, over)


class TestNoiseCorrection(unittest.TestCase):
    def test_pure_noise_has_no_intensity(self):
        r = record(lambda t: (0.0, 0.0, 0.0), 15, reason="manuale")
        self.assertGreater(r["pga_raw"], 5)              # il picco grezzo c'è, ed è tutto rumore
        self.assertEqual(r["pga"], 0.0)
        self.assertEqual(r["arias"], 0.0)
        self.assertLessEqual(r["mmi"], 1.0)
        self.assertIn("below_noise", r["extra"])

    def test_strong_signal_is_barely_changed(self):
        r = record(burst(3.0, 10.0, 60.0), 14)
        true = 60 * math.sqrt(1 + 0.25 + 0.16)
        self.assertAlmostEqual(r["pga"], true, delta=true * 0.1)
        self.assertNotIn("below_noise", r["extra"])

    def test_noise_meter(self):
        m, rng = dsp.NoiseMeter(10, FS), random.Random(3)
        for _ in range(5000):
            m(rng.gauss(0, 2), rng.gauss(0, 3), rng.gauss(0, 4), 0, 0, 0)
        for got, want in zip(m.acc, (2, 3, 4)):
            self.assertAlmostEqual(got, want, delta=want * 0.1)


class TestClassification(unittest.TestCase):
    def test_noisy_quake_and_knock(self):
        self.assertEqual(record(burst(3.0, 10.0, 20.0), 14)["class"], "possibile_sisma")
        self.assertEqual(record(burst(25.0, 0.5, 60.0), 6)["class"], "impulso")

    def test_long_high_frequency_is_local_noise(self):
        self.assertEqual(record(burst(20.0, 12.0, 30.0), 16)["class"], "rumore_locale")

    def test_duration_ignores_trigger_tail(self):
        r = record(burst(25.0, 0.5, 60.0), 12)           # trigger acceso 10 s, segnale di mezzo secondo
        self.assertEqual(r["duration"], 10)
        self.assertLess(r["extra"]["net_duration"], 2.0)


class TestOrientation(unittest.TestCase):
    def acq(self, deg):
        a = acquisition.Acquisition()
        a.cfg = base_config(station={"north_offset_deg": deg})
        a._setup_processing()
        return a

    def test_rotation_to_north(self):
        self.assertIsNone(self.acq(0).rot)
        self.assertIsNone(self.acq(360).rot)
        # box girato di 90° in senso orario: il suo asse N guarda a est, il suo asse E guarda a sud
        a = self.acq(90)
        self.assertEqual(a._orient((0, 1000, 16384)), (1000, 0, 16384))
        self.assertEqual(a._orient((1000, 0, 16384)), (0, -1000, 16384))
        e, n, _ = self.acq(30)._orient((0, 1000, 0))
        self.assertAlmostEqual(math.degrees(math.atan2(e, n)), 30, delta=0.1)

    def test_archive_is_rotated_and_survives_full_scale(self):
        a = self.acq(90)
        a.cfg = base_config(station={"north_offset_deg": 90}, sensor={"axis_map": {"E": "-x", "N": "-y", "Z": "+z"}})
        a._setup_processing()
        a.sensor = type("Sensor", (), {"lsb_per_g": 16384})()
        a.server = type("Server", (), {"broadcast": lambda self, m: None})()
        samples = [(0, 0, 16384), (300, -700, 16384), (-32768, -32768, -32768), (32767, 32767, 32767)]
        a._process(samples, False, 1_800_000_000.0)
        self.assertEqual(list(a.block[3]), [v for s in samples for v in a._orient(s)])

    def test_right_handed(self):
        self.assertTrue(config.right_handed({"E": "+x", "N": "+y", "Z": "+z"}))
        self.assertFalse(config.right_handed({"E": "+y", "N": "+x", "Z": "+z"}))
        self.assertTrue(config.right_handed({"E": "+y", "N": "+x", "Z": "-z"}))

    def test_tilt(self):
        self.assertAlmostEqual(dsp.tilt_deg(0.0, 0.5, math.sqrt(0.75)), 30, places=6)


class TestConfigUpgrade(unittest.TestCase):
    def old(self):
        c = json.loads(json.dumps(config.DEFAULTS))
        del c["schema"]
        c["trigger"].update(sta_s=0.6, lta_s=30.0, on_ratio=4.0, off_ratio=1.6)
        c["processing"].update(trigger_highpass_hz=1.0, trigger_lowpass_hz=20.0)
        c["storage"]["helicorder_retention_days"] = 60
        return c

    def test_untouched_values_move_to_new_defaults(self):
        c = config.upgrade(self.old())
        self.assertEqual(c["trigger"], config.DEFAULTS["trigger"])
        self.assertEqual(c["processing"], config.DEFAULTS["processing"])
        self.assertEqual(c["storage"]["helicorder_retention_days"], 365)
        self.assertEqual(c["schema"], config.SCHEMA)

    def test_customised_group_is_left_alone(self):
        o = self.old()
        o["trigger"]["on_ratio"] = 5.0
        c = config.upgrade(o)
        self.assertEqual((c["trigger"]["sta_s"], c["trigger"]["on_ratio"]), (0.6, 5.0))
        self.assertEqual(c["processing"]["trigger_lowpass_hz"], 20.0)
        self.assertEqual(c["storage"]["helicorder_retention_days"], 365)

    def test_runs_once(self):
        o = self.old()
        o["schema"] = config.SCHEMA                      # valori vecchi scelti di proposito dopo l'aggiornamento
        self.assertEqual(config.upgrade(o), o)


class TestSensitivity(unittest.TestCase):
    def test_expected_shaking(self):
        e = sensitivity.expected_pga_mg
        self.assertGreater(e(5, 10), e(4, 10))
        self.assertGreater(e(5, 10), e(5, 50))
        self.assertGreater(e(5, 0, 10), e(5, 0, 200))    # a parità di epicentro, più profondo = più debole
        self.assertTrue(50 < e(5.5, 10) < 300)           # ordine di grandezza osservato in Italia

    def test_detectable(self):
        self.assertTrue(sensitivity.detectable(4.5, 10))
        self.assertFalse(sensitivity.detectable(3.0, 500))
        self.assertFalse(sensitivity.detectable(None, 10))

    def test_min_magnitude_grows_with_distance_and_threshold(self):
        m = [sensitivity.min_magnitude(d, 4.0) for d in sensitivity.REF_DISTANCES]
        self.assertEqual(m, sorted(m))
        self.assertGreater(sensitivity.min_magnitude(30, 10.0), sensitivity.min_magnitude(30, 4.0))
        self.assertIsNone(sensitivity.min_magnitude(200, 1e5))

    def test_plausible_match(self):
        self.assertTrue(sensitivity.plausible_match(20, 4.5, 15))
        self.assertFalse(sensitivity.plausible_match(20, 3.0, 200))   # un passo durante un M3 lontano

    def test_report(self):
        self.assertIsNone(sensitivity.report(config.DEFAULTS, None))
        r = sensitivity.report(config.DEFAULTS, {"noise_band_mg": 1.5})
        self.assertGreater(r["threshold_mg"], 1.5)
        self.assertIn("scatta da", sensitivity.summary_line(r))

    def test_deafness(self):
        con, now = fresh_db(), 1_800_000_000.0

        def fill(minutes, rms, peak):
            con.execute("DELETE FROM stats_minute")
            with db.transaction(con):
                con.executemany("INSERT INTO stats_minute(t, rms_v, peak_v) VALUES (?,?,?)",
                                [(int(now) - 60 * (i + 1), rms, peak) for i in range(minutes)])
            return lambda: sensitivity.deafness(con, now)["state"]
        self.assertEqual(fill(1000, 4.0, 16.0)(), "unknown")
        self.assertEqual(fill(5000, 0.05, 0.2)(), "flat")
        state = fill(5000, 4.0, 16.0)
        self.assertEqual(state(), "deaf")
        con.execute("UPDATE stats_minute SET peak_v = 40 WHERE t = ?", (int(now) - 600,))     # un passo
        self.assertEqual(state(), "ok")


def fresh_db():
    return db.connect(os.path.join(tempfile.mkdtemp(dir=TMP), "t.db"))


def quake(id_, t=1_800_000_000.0, lat=42.0, lon=13.0, mag=3.0, source="ingv"):
    e = {"id": f"{source}:{id_}", "source": source, "t_origin": t, "lat": lat, "lon": lon, "depth_km": 10.0,
         "mag": mag, "mag_type": "ML", "place": "prova"}
    return catalogs.enrich(e, 42.0, 13.1)


class TestCatalogStore(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db()

    def ids(self):
        return [r[0] for r in self.con.execute("SELECT id FROM catalog ORDER BY id")]

    def test_revised_id_replaces_old_one(self):
        self.assertEqual(len(catalogs.store(self.con, [quake(1)])), 1)
        self.con.execute("INSERT INTO events(id, t_trigger, t_start, t_end, catalog_id) VALUES (7, 1, 1, 2, 'ingv:1')")
        new = catalogs.store(self.con, [quake(2, t=1_800_000_001.0, lat=42.02, mag=3.2)])
        self.assertEqual(new, [])                        # niente seconda notifica
        self.assertEqual(self.ids(), ["ingv:2"])
        self.assertEqual(self.con.execute("SELECT mag FROM catalog").fetchone()[0], 3.2)
        self.assertEqual(self.con.execute("SELECT catalog_id FROM events").fetchone()[0], "ingv:2")

    def test_distinct_quakes_in_same_answer_are_kept(self):
        catalogs.store(self.con, [quake(1), quake(2, t=1_800_000_002.0)])
        catalogs.store(self.con, [quake(1), quake(2, t=1_800_000_002.0)])
        self.assertEqual(self.ids(), ["ingv:1", "ingv:2"])

    def test_unchanged_quakes_are_not_rewritten(self):
        catalogs.store(self.con, [quake(1), quake(2, t=1_800_005_000.0)])
        before = self.con.total_changes
        catalogs.store(self.con, [quake(1), quake(2, t=1_800_005_000.0)])
        self.assertEqual(self.con.total_changes, before)
        catalogs.store(self.con, [quake(1, mag=3.4), quake(2, t=1_800_005_000.0)])
        self.assertEqual(self.con.total_changes, before + 1)

    def test_dedupe_old_archive(self):
        for ev, fetched in ((quake(1), 10), (quake(2, t=1_800_000_001.0), 20), (quake(3, lat=45.0), 20)):
            f = catalogs.FIELDS
            self.con.execute(f"INSERT INTO catalog(id, source, {', '.join(f)}, fetched) VALUES (?,?,{'?,' * len(f)}?)",
                             [ev["id"], ev["source"], *(ev[k] for k in f), fetched])
        self.con.execute("UPDATE catalog SET local_event = 7 WHERE id = 'ingv:1'")
        self.assertEqual(catalogs.dedupe(self.con), 1)
        self.assertEqual(self.ids(), ["ingv:2", "ingv:3"])        # resta il più recente e il terremoto lontano
        self.assertEqual(self.con.execute("SELECT local_event FROM catalog WHERE id='ingv:2'").fetchone()[0], 7)
        self.assertEqual(catalogs.dedupe(self.con), 0)

    def test_transaction_rolls_back(self):
        with self.assertRaises(ValueError):
            with db.transaction(self.con):
                self.con.execute("INSERT INTO kv VALUES ('a', '1')")
                raise ValueError
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM kv").fetchone()[0], 0)


class TestUndervoltage(unittest.TestCase):
    def test_kernel_alarm_and_unknown(self):
        saved, base = sysinfo.HWMON, tempfile.mkdtemp(dir=TMP)
        try:
            sysinfo.HWMON = base
            self.assertIsNone(sysinfo._hwmon_undervoltage())       # non si sa, che non è «tutto bene»
            d = os.path.join(base, "hwmon0")
            os.makedirs(d)
            for name, text in (("name", "rpi_volt\n"), ("in0_lcrit_alarm", "1\n")):
                with open(os.path.join(d, name), "w") as f:
                    f.write(text)
            self.assertIs(sysinfo._hwmon_undervoltage(), True)
        finally:
            sysinfo.HWMON = saved


# valori inventati, riconoscibili se sfuggono in una risposta
SECRETS = {"lat": 41.87654, "lon": 12.43217, "chat": 987654321, "site": "sotto-la-scala-segreta",
           "note": "nota-segreta-di-casa", "ssid": "rete-segreta", "token": "111:token-segreto"}


class TestPublicView(unittest.TestCase):
    """Un visitatore chiama ogni rotta: niente dati di casa e solo le rotte elencate."""

    def run_client(self, fn):
        from aiohttp.test_utils import TestClient, TestServer

        from seismicpi.web import server

        async def go():
            config.save(base_config(
                station={"latitude": SECRETS["lat"], "longitude": SECRETS["lon"], "site_notes": SECRETS["site"]},
                alerts={"telegram": {"chat_ids": [SECRETS["chat"]], "token": SECRETS["token"]}},
                web={"public_readonly": True, "password_hash": "x"}, network={"ap_ssid": SECRETS["ssid"]}))
            app = server.build_app()
            app.on_startup.clear()                       # niente rete, Telegram o acquisizione
            app.on_cleanup.clear()
            now, con = time.time(), app["db"]
            for t in ("events", "catalog", "sessions"):
                con.execute(f"DELETE FROM {t}")
            ev = catalogs.enrich(quake(1, t=now - 600), SECRETS["lat"], SECRETS["lon"])
            catalogs.store(con, [ev])
            self.exact_km = ev["dist_km"]
            con.execute("INSERT INTO events(id, t_trigger, t_start, t_end, duration, class, pga, notes, catalog_id, extra) "
                        "VALUES (1, ?, ?, ?, 5, 'possibile_sisma', 12, ?, 'ingv:1', ?)",
                        (now - 500, now - 520, now - 480, SECRETS["note"], json.dumps({"why": "x", "wifi": SECRETS["ssid"]})))
            con.execute("INSERT INTO sessions(token, created, expires) VALUES ('t', ?, ?)", (now, now + 600))
            app["acq_status"] = {"t": "status", "sensor_ok": True, "state": "idle", "noise_band_mg": 1.5,
                                 "sensor": {"chip": "MPU-6050", "address": 104}}
            async with TestClient(TestServer(app)) as cl:
                await fn(cl, app, server)
        asyncio.run(go())

    def assertClean(self, text, where):
        for k, v in SECRETS.items():
            self.assertNotIn(str(v), text, f"{where} rivela {k}")
        self.assertNotIn(str(self.exact_km), text, f"{where} rivela la distanza esatta")

    def test_visitor_sees_nothing_private(self):
        from seismicpi.web import public

        async def check(cl, app, server):
            q = {"from": time.time() - 3600, "to": time.time(), "days": 7, "q": "segreta", "hours": 1}
            for route in sorted(public.ROUTES - {"/ws"}):
                for fmt in ("csv", "json", "mseed") if "{fmt}" in route else ("",):
                    for params in (q, {k: v for k, v in q.items() if k != "q"}):
                        path = route.replace("{id}", "1").replace("{fmt}", fmt)
                        r = await cl.get(path, params={k: str(v) for k, v in params.items()})
                        body = (await r.read()).decode("utf-8", "replace")
                        self.assertLess(r.status, 500, f"{path}: {body[:200]}")
                        self.assertNotIn(r.status, (401, 403), path)
                        self.assertClean(body, path)
            r = await (await cl.get("/api/events", params={"q": SECRETS["note"]})).json()
            self.assertEqual(r["total"], 0)              # neppure cercando nelle note si capisce che ci sono
            cfg = await (await cl.get("/api/config")).json()
            self.assertEqual((cfg["station"]["latitude"], cfg["station"]["longitude"]), (41.9, 12.4))
            ws = await cl.ws_connect("/ws")
            self.assertClean(await ws.receive_str(), "/ws")
            await ws.close()
        self.run_client(check)

    def test_everything_else_needs_login(self):
        from seismicpi.web import public

        async def check(cl, app, server):
            n = 0
            for r in app.router.routes():
                path = r.resource.canonical if r.resource else ""
                if not path.startswith("/api/") or r.method == "HEAD" or (r.method, path) in server.PUBLIC:
                    continue
                if r.method == "GET" and path in public.ROUTES:
                    continue
                url = path.replace("{id}", "1").replace("{fmt}", "csv")
                resp = await cl.request(r.method, url)
                self.assertEqual(resp.status, 403, f"{r.method} {path}")
                n += 1
            self.assertGreater(n, 20)
        self.run_client(check)

    def test_admin_still_sees_everything(self):
        async def check(cl, app, server):
            cookies = {server.COOKIE: "t"}
            cfg = await (await cl.get("/api/config", cookies=cookies)).json()
            self.assertEqual(cfg["station"]["latitude"], SECRETS["lat"])
            ev = await (await cl.get("/api/events/1", cookies=cookies)).json()
            self.assertEqual(ev["notes"], SECRETS["note"])
        self.run_client(check)

    def test_calibration_refuses_tilted_sensor(self):
        async def check(cl, app, server):
            saved = []

            class Acq:
                mean = [0.0, 0.5, 0.866]

                async def call(self, cmd, timeout=0, **kw):
                    return {"ok": True, "mean_g": self.mean, "std_mg": [2, 2, 2]}
            app._state["acq"] = Acq()

            async def set_config(c):
                saved.append(c)
            app._state["set_config"] = set_config

            async def calibrate(**body):
                r = await cl.post("/api/sensor/calibrate", json=body, cookies={server.COOKIE: "t"})
                return await r.json()
            r = await calibrate()
            self.assertTrue(r["tilted"] and not r["applied"])
            self.assertEqual(saved, [])
            self.assertTrue((await calibrate(force=True))["applied"])
            Acq.mean = [0.02, -0.01, 1.01]
            self.assertTrue((await calibrate())["applied"])
            self.assertEqual(saved[-1]["sensor"]["offsets_g"]["E"], 0.02)
        self.run_client(check)


if __name__ == "__main__":
    unittest.main()
