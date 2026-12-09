#!/usr/bin/env python3
"""siec2mqtt -- widok „na żywo” z monitor-siec.py jako encje Home Assistant.

Most między monitorem sieci (ping / traceroute z perspektywy klienta w LAN --
tu: hosta Home Assistant) a brokerem MQTT, zbudowany jak kursy2mqtt i
hoymiles2mqtt. Router nie jest odpytywany -- zero haseł, zero kont.

Co liczy (dokładnie tymi samymi funkcjami, co terminal -- `monitor_siec.py`
jest kopią `monitor-siec.py`):

* brama LAN + cele z TARGETS (internet / ścieżka FIBER / ścieżka LTE):
  ping (średnia z 3 pakietów), jitter, strata, średnia strata z ostatnich
  40 odczytów, ocena słowna `ocen_lacze` (ŚWIETNE / DOBRE / PRZECIĘTNE / WOLNE /
  NIERÓWNE / STRATY / DUŻE STRATY / PADŁO) z potwierdzaniem padu;
* podsumowanie okien 10 min / 1 h (średnia, szczyt, strata) -- publikowane
  co minutę, jak agregacja Loggera;
* aktywne łącze (traceroute -m 4: SWIATLOWOD / LTE / nieokreslone / brak);
* automatyczna diagnoza trasy przy pogorszeniu (`ocen_pogorszenie` +
  `diagnoza_trasy`), z cooldownem -- jako tekst bez kodów ANSI.

Tematy: `<base>/state` (JSON, retain), `<base>/availability`; discovery na
`homeassistant/{sensor,binary_sensor}/<device_id>/<klucz>/config`.

`--once` = jeden cykl, JSON na stdout, bez brokera.
"""

import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from statistics import mean, pstdev

VERSION = "1.1.0"
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import monitor_siec as M  # noqa: E402

log = logging.getLogger("siec2mqtt")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Cele: klucz discovery, etykieta, host, komunikat gdy pad.
CELE = [("brama", "brama LAN", M.GATEWAY, "router nie odpowiada")] + [
    (klucz, label.split(" (")[0], host, note)
    for klucz, (label, host, note) in zip(("internet", "fiber", "lte"), M.TARGETS)
]
OKNA = [("10min", 600, "10 min"), ("1h", 3600, "1 h")]

# Kolor stanu -> kolor kafelka HA
KOLOR_HA = {"green": "green", "yellow": "amber", "red": "red", "dim": "grey"}


# --------------------------------------------------------------------------- #
# Konfiguracja
# --------------------------------------------------------------------------- #

def env(name, default=None, cast=str):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    if cast is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return default


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="monitor-siec.py -> MQTT z HA discovery.")
    ap.add_argument("--interval", type=float, default=env("POLL_INTERVAL", 15.0, float),
                    help="co ile sekund pingować (terminal: 5; w HA 15 oszczędza rekorder)")
    ap.add_argument("--okna-co", type=float, default=env("WINDOWS_EVERY", 60.0, float),
                    help="co ile sekund publikować podsumowanie 10 min / 1 h")
    ap.add_argument("--trasa-co", type=float, default=env("ROUTE_EVERY", 60.0, float),
                    help="co ile sekund sprawdzać aktywne łącze (0 = wyłącz)")
    ap.add_argument("--bez-diagnozy", dest="diagnoza", action="store_false",
                    default=not env("NO_DIAGNOSIS", False, bool),
                    help="bez automatycznego traceroute przy pogorszeniu")
    ap.add_argument("--mqtt-host", default=env("MQTT_HOST", "core-mosquitto"))
    ap.add_argument("--mqtt-port", type=int, default=env("MQTT_PORT", 1883, int))
    ap.add_argument("--mqtt-user", default=env("MQTT_USER"))
    ap.add_argument("--mqtt-password", default=env("MQTT_PASSWORD"))
    ap.add_argument("--base-topic", default=env("MQTT_BASE_TOPIC", "siec"))
    ap.add_argument("--discovery-prefix", default=env("DISCOVERY_PREFIX", "homeassistant"))
    ap.add_argument("--device-id", default=env("DEVICE_ID", "siec"))
    ap.add_argument("--device-name", default=env("DEVICE_NAME", "Monitor sieci"))
    ap.add_argument("--log-level", default=env("LOG_LEVEL", "info"))
    ap.add_argument("--once", action="store_true")
    return ap.parse_args(argv)


def bez_ansi(text):
    return ANSI_RE.sub("", text)


def _r(v, d=1):
    return None if v is None else round(v, d)


# --------------------------------------------------------------------------- #
# Pomiar -> stan
# --------------------------------------------------------------------------- #

class Monitor:
    """Trzyma historie jak `petla()` w monitor-siec.py i buduje JSON stanu."""

    def __init__(self, args):
        self.a = args
        self.hist = M.nowe_historie()
        self.okna = {host: M.OknoCzasowe() for _, _, host, _ in CELE}
        self.okna_json = {}
        self.okna_ts = 0.0
        self.trasa = None
        self.trasa_ts = 0.0
        self.diagnoza = None
        self.diagnoza_ts = 0.0
        self.pool = ThreadPoolExecutor(max_workers=len(CELE))

    # -- pojedynczy cel --------------------------------------------------
    def _cel(self, klucz, label, host, note, times, loss):
        h = self.hist[host]
        self.okna[host].dodaj(loss, times)
        h["loss"].append(loss)
        if times:
            h["lat"].extend(times)
        h["pod_rzad"] = h.get("pod_rzad", 0) + 1 if loss >= 100 else 0
        symbol, slowo, kolor = M.ocen_lacze(loss, times, h["pod_rzad"])
        return {
            "label": label, "host": host,
            "ping": _r(mean(times)) if times else None,
            "min": _r(min(times)) if times else None,
            "max": _r(max(times)) if times else None,
            "jitter": _r(pstdev(times)) if len(times) > 1 else (0.0 if times else None),
            "strata": _r(loss),
            "strata_sr": _r(mean(h["loss"])) if h["loss"] else None,
            "stan": slowo, "symbol": symbol, "kolor": KOLOR_HA.get(kolor, "grey"),
            "pod_rzad": h["pod_rzad"],
            "ok": h["pod_rzad"] < M.POTWIERDZENIA_PADU,
            "uwaga": note if loss >= 100 else None,
            "probek": len(times),
        }

    def _okna(self):
        out = {}
        for klucz, _, host, _ in CELE:
            out[klucz] = {}
            for okno, sek, _ in OKNA:
                s = self.okna[host].podsumuj(sek)
                out[klucz][okno] = {
                    "sr": _r(s["sr"]) if s and s["sr"] is not None else None,
                    "szczyt": _r(s["max"]) if s and s["max"] is not None else None,
                    "strata": _r(s["strata"]) if s else None,
                    "probek": s["probek"] if s else 0,
                    "pelne": bool(s) and s["zakres"] >= sek * 0.9,
                }
        return out

    def _aktywne_lacze(self):
        hopy, blad = M.traceroute(M.TARGET_INTERNET, max_hops=4, probes=2)
        if blad:
            return {"lacze": "blad", "opis": blad}
        adresy = [h["addr"] for h in hopy]
        if M.FIBER_GW in adresy:
            return {"lacze": "SWIATLOWOD", "opis": "ruch idzie swiatlowodem"}
        if M.LTE_GW in adresy:
            return {"lacze": "LTE", "opis": "ruch idzie przez LTE"}
        if any(a and not M.czy_prywatny(a) for a in adresy):
            return {"lacze": "nieokreslone", "opis": "modem nie odpowiada na traceroute"}
        return {"lacze": "brak", "opis": "brak sciezki do internetu"}

    # -- cykl ---------------------------------------------------------------
    def cykl(self):
        now = time.time()
        wyniki = list(self.pool.map(lambda c: M.ping_host(c[2]), CELE))
        cele = {}
        powod = None
        for (klucz, label, host, note), (times, loss) in zip(CELE, wyniki):
            # ocena PRZED dopisaniem do historii -- jak w petla()
            if klucz == "internet":
                powod = M.ocen_pogorszenie(label, times, loss, self.hist[host])
            cele[klucz] = self._cel(klucz, label, host, note, times, loss)

        if not self.okna_json or now - self.okna_ts >= self.a.okna_co:
            self.okna_json, self.okna_ts = self._okna(), now

        if self.a.trasa_co and (self.trasa is None or now - self.trasa_ts >= self.a.trasa_co):
            try:
                self.trasa = self._aktywne_lacze()
            except Exception as exc:  # noqa: BLE001
                self.trasa = {"lacze": "blad", "opis": str(exc)}
            self.trasa_ts = now

        if powod and self.a.diagnoza and now - self.diagnoza_ts >= M.DIAGNOZA_COOLDOWN:
            log.info("pogorszenie: %s -- diagnozuję trasę", powod)
            try:
                linie = [bez_ansi(l) for l in M.diagnoza_trasy(powod=powod)]
            except Exception as exc:  # noqa: BLE001
                linie = [f"diagnoza nieudana: {exc}"]
            self.diagnoza = {"czas": datetime.now().astimezone().isoformat(timespec="seconds"),
                             "powod": powod, "tekst": "\n".join(linie)}
            self.diagnoza_ts = now

        d = self.diagnoza or {}
        return {
            "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
            "version": VERSION, "interval": self.a.interval,
            "host": socket.gethostname(),
            "cele": cele,
            "okna": self.okna_json,
            "aktywne_lacze": (self.trasa or {}).get("lacze"),
            "aktywne_lacze_opis": (self.trasa or {}).get("opis"),
            "pogorszenie": powod,
            "diagnoza_czas": d.get("czas"), "diagnoza_powod": d.get("powod"),
            "diagnoza": d.get("tekst"),
            "wszystko_ok": all(c["ok"] for c in cele.values()),
        }


# --------------------------------------------------------------------------- #
# MQTT
# --------------------------------------------------------------------------- #

class Bridge:
    def __init__(self, args):
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            sys.exit("brak biblioteki paho-mqtt: pip install paho-mqtt")
        self.mqtt = mqtt
        self.a = args
        self.state_topic = f"{args.base_topic}/state"
        self.avail_topic = f"{args.base_topic}/availability"
        self.ha_status_topic = f"{args.discovery_prefix}/status"
        self.device_info = {"identifiers": [args.device_id], "name": args.device_name,
                            "manufacturer": "mikrotik/monitor-siec.py",
                            "model": "ping z LAN · widok na żywo", "sw_version": VERSION}
        self.origin = {"name": "siec2mqtt", "sw_version": VERSION}
        self.stop = threading.Event()
        self.client = self._make_client()

    def _make_client(self):
        mqtt = self.mqtt
        cid = f"siec2mqtt-{socket.gethostname()}"
        if hasattr(mqtt, "CallbackAPIVersion"):
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, clean_session=True)
        else:
            client = mqtt.Client(client_id=cid, clean_session=True)
        if self.a.mqtt_user:
            client.username_pw_set(self.a.mqtt_user, self.a.mqtt_password or None)
        client.will_set(self.avail_topic, "offline", qos=1, retain=True)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        return client

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        ok = (reason_code == 0) if isinstance(reason_code, int) else not reason_code.is_failure
        if not ok:
            log.error("broker odrzucił połączenie: %s", reason_code)
            return
        log.info("połączono z brokerem %s:%d", self.a.mqtt_host, self.a.mqtt_port)
        client.subscribe(self.ha_status_topic)
        self.publish_discovery()

    def _on_disconnect(self, client, userdata, *rest):
        log.warning("rozłączono z brokerem -- paho będzie ponawiać w tle")

    def _on_message(self, client, userdata, msg):
        if msg.topic == self.ha_status_topic and msg.payload.decode(errors="ignore") == "online":
            log.info("Home Assistant wystartował -- ponawiam discovery")
            self.publish_discovery()

    def connect(self):
        while not self.stop.is_set():
            try:
                self.client.connect(self.a.mqtt_host, self.a.mqtt_port, keepalive=60)
                self.client.loop_start()
                return
            except (OSError, ValueError) as exc:
                log.error("nie mogę połączyć się z brokerem %s:%d (%s) -- ponawiam za 10 s",
                          self.a.mqtt_host, self.a.mqtt_port, exc)
                self.stop.wait(10)

    # -- discovery ---------------------------------------------------------
    def sensor_configs(self):
        """Lista (komponent, klucz, config). Wspólna dla discovery i make_dashboard."""
        ms = {"unit_of_measurement": "ms", "state_class": "measurement",
              "suggested_display_precision": 1}
        pct = {"unit_of_measurement": "%", "state_class": "measurement",
               "suggested_display_precision": 1}
        out = []
        for klucz, label, host, _ in CELE:
            b = f"value_json.cele.{klucz}"
            out += [
                ("sensor", f"{klucz}_ping", {"name": f"{label} ping", "icon": "mdi:timer-outline",
                                              "value_template": f"{{{{ {b}.ping }}}}", **ms,
                                              "json_attributes_topic": self.state_topic,
                                              "json_attributes_template": f"{{{{ {b} | tojson }}}}"}),
                ("sensor", f"{klucz}_jitter", {"name": f"{label} jitter", "icon": "mdi:chart-bell-curve",
                                                "value_template": f"{{{{ {b}.jitter }}}}", **ms}),
                ("sensor", f"{klucz}_strata", {"name": f"{label} strata", "icon": "mdi:package-variant-remove",
                                                "value_template": f"{{{{ {b}.strata }}}}", **pct}),
                ("sensor", f"{klucz}_strata_sr", {"name": f"{label} strata srednia",
                                                   "icon": "mdi:package-variant-remove",
                                                   "value_template": f"{{{{ {b}.strata_sr }}}}", **pct}),
                ("sensor", f"{klucz}_stan", {"name": f"{label} stan", "icon": "mdi:check-network-outline",
                                              "value_template": f"{{{{ {b}.stan }}}}",
                                              "json_attributes_topic": self.state_topic,
                                              "json_attributes_template":
                                                  f"{{{{ {{'symbol': {b}.symbol, 'kolor': {b}.kolor, "
                                                  f"'uwaga': {b}.uwaga, 'pod_rzad': {b}.pod_rzad}} | tojson }}}}"}),
                ("binary_sensor", f"{klucz}_dostepny", {"name": f"{label} dostepny",
                                                         "device_class": "connectivity",
                                                         "value_template": f"{{{{ 'ON' if {b}.ok else 'OFF' }}}}"}),
            ]
            for okno, _, human in OKNA:
                ob = f"value_json.okna.{klucz}['{okno}']"
                out += [
                    ("sensor", f"{klucz}_sr_{okno}", {"name": f"{label} srednia {human}", "icon": "mdi:sigma",
                                                       "value_template": f"{{{{ {ob}.sr }}}}", **ms}),
                    ("sensor", f"{klucz}_szczyt_{okno}", {"name": f"{label} szczyt {human}",
                                                           "icon": "mdi:chart-line-variant",
                                                           "value_template": f"{{{{ {ob}.szczyt }}}}", **ms}),
                    ("sensor", f"{klucz}_strata_{okno}", {"name": f"{label} strata {human}",
                                                           "icon": "mdi:package-variant-remove",
                                                           "value_template": f"{{{{ {ob}.strata }}}}", **pct}),
                ]
        out += [
            ("sensor", "aktywne_lacze", {"name": "Aktywne lacze", "icon": "mdi:lan-connect",
                                         "value_template": "{{ value_json.aktywne_lacze }}",
                                         "json_attributes_topic": self.state_topic,
                                         "json_attributes_template":
                                             "{{ {'opis': value_json.aktywne_lacze_opis} | tojson }}"}),
            ("sensor", "pogorszenie", {"name": "Pogorszenie", "icon": "mdi:alert-circle-outline",
                                       "value_template": "{{ value_json.pogorszenie if value_json.pogorszenie else 'brak' }}"}),
            ("sensor", "diagnoza", {"name": "Ostatnia diagnoza", "icon": "mdi:map-marker-path",
                                    "device_class": "timestamp",
                                    "value_template": "{{ value_json.diagnoza_czas }}",
                                    "json_attributes_topic": self.state_topic,
                                    "json_attributes_template":
                                        "{{ {'powod': value_json.diagnoza_powod, 'tekst': value_json.diagnoza} | tojson }}"}),
            ("binary_sensor", "wszystko_ok", {"name": "Wszystko OK", "device_class": "connectivity",
                                              "value_template": "{{ 'ON' if value_json.wszystko_ok else 'OFF' }}"}),
            ("sensor", "last_update", {"name": "Ostatnia aktualizacja", "device_class": "timestamp",
                                       "entity_category": "diagnostic",
                                       "value_template": "{{ value_json.updated }}"}),
            ("sensor", "host", {"name": "Host pomiarowy", "entity_category": "diagnostic",
                                "icon": "mdi:server-network", "value_template": "{{ value_json.host }}"}),
        ]
        return out

    def publish_discovery(self):
        configs = self.sensor_configs()
        for komponent, klucz, cfg in configs:
            cfg = dict(cfg)
            cfg.update({
                "state_topic": self.state_topic,
                "unique_id": f"{self.a.device_id}_{klucz}",
                "object_id": f"{self.a.device_id}_{klucz}",
                "availability_topic": self.avail_topic,
                "device": self.device_info, "origin": self.origin,
            })
            topic = f"{self.a.discovery_prefix}/{komponent}/{self.a.device_id}/{klucz}/config"
            self.client.publish(topic, json.dumps(cfg, ensure_ascii=False), qos=1, retain=True)
        log.info("opublikowano discovery dla %d encji", len(configs))

    def publish(self, state):
        self.client.publish(self.state_topic, json.dumps(state, ensure_ascii=False), qos=0, retain=True)
        self.client.publish(self.avail_topic, "online", qos=1, retain=True)

    def close(self):
        self.stop.set()
        try:
            self.client.publish(self.avail_topic, "offline", qos=1, retain=True).wait_for_publish(2)
            self.client.disconnect()
            self.client.loop_stop()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Pętla
# --------------------------------------------------------------------------- #

def run(args):
    monitor = Monitor(args)
    bridge = Bridge(args)
    stop = bridge.stop

    def on_signal(signum, frame):
        log.info("sygnał %s -- kończę", signum)
        stop.set()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    bridge.connect()
    log.info("cele: %s; ping co %.0f s", ", ".join(f"{l} ({h})" for _, l, h, _ in CELE), args.interval)
    ostatni_stan = None
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                state = monitor.cykl()
                bridge.publish(state)
                skrot = "  ".join(f"{c['label']}: {c['stan']}" for c in state["cele"].values())
                if skrot != ostatni_stan:
                    log.info("%s | lacze: %s", skrot, state["aktywne_lacze"])
                    ostatni_stan = skrot
            except Exception as exc:  # noqa: BLE001
                log.exception("cykl nieudany: %s", exc)
            stop.wait(max(1.0, args.interval - (time.monotonic() - started)))
    finally:
        bridge.close()


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    if args.once:
        print(json.dumps(Monitor(args).cykl(), ensure_ascii=False, indent=2))
    else:
        run(args)


if __name__ == "__main__":
    main()
