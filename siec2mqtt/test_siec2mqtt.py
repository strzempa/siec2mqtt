"""Test bez sieci i bez brokera: atrapy ping/traceroute, sprawdzenie stanu i discovery.

    python3 test_siec2mqtt.py
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import monitor_siec as M  # noqa: E402
import siec2mqtt as S  # noqa: E402

PINGI = {
    M.GATEWAY: ([3.1, 4.0, 3.5], 0.0),
    "1.1.1.1": ([18.2, 19.0, 17.5], 0.0),
    "8.8.8.8": ([], 100.0),              # światłowód odpięty -> PADŁO po 2 odczytach
    "8.8.4.4": ([40.0, 95.0, 42.0], 33.0),  # LTE: straty
}


def fake_ping(host, count=3):
    return PINGI[host]


def fake_traceroute(target="1.1.1.1", max_hops=12, probes=2, wait=1):
    return [{"nr": 1, "addr": M.GATEWAY, "times": [1.0, 1.2]},
            {"nr": 2, "addr": M.LTE_GW, "times": [5.0, 6.0]},
            {"nr": 3, "addr": "10.20.30.1", "times": [30.0, 31.0]},
            {"nr": 4, "addr": "1.1.1.1", "times": [40.0, 41.0]}][:max_hops], None


class Args:
    interval = 15.0; okna_co = 60.0; trasa_co = 60.0; diagnoza = True
    mqtt_host = "x"; mqtt_port = 1883; mqtt_user = None; mqtt_password = None
    base_topic = "siec"; discovery_prefix = "homeassistant"
    device_id = "siec"; device_name = "Monitor sieci"


class Siec2MqttTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mock.patch.object(M, "ping_host", side_effect=fake_ping).start()
        mock.patch.object(M, "traceroute", side_effect=fake_traceroute).start()
        cls.mon = S.Monitor(Args())
        cls.s1 = cls.mon.cykl()
        cls.s2 = cls.mon.cykl()

    def test_cele(self):
        c = self.s2["cele"]
        self.assertEqual(set(c), {"brama", "internet", "fiber", "lte"})
        self.assertEqual(c["brama"]["stan"], "ŚWIETNE")
        self.assertAlmostEqual(c["brama"]["ping"], 3.5, places=1)
        self.assertEqual(c["internet"]["stan"], "ŚWIETNE")
        self.assertEqual(self.s1["cele"]["fiber"]["stan"], "BRAK ODPOWIEDZI (1/2)")
        self.assertTrue(self.s1["cele"]["fiber"]["ok"])
        self.assertEqual(c["fiber"]["stan"], "PADŁO")
        self.assertFalse(c["fiber"]["ok"])
        self.assertEqual(c["fiber"]["uwaga"], "swiatlowod nieaktywny")
        self.assertEqual(c["fiber"]["ping"], None)
        self.assertEqual(c["lte"]["stan"], "DUŻE STRATY")
        self.assertEqual(c["lte"]["kolor"], "red")
        self.assertFalse(self.s2["wszystko_ok"])
        json.dumps(self.s2)

    def test_okna_i_trasa(self):
        o = self.s2["okna"]["lte"]["10min"]
        self.assertEqual(o["probek"], 1)          # okna publikowane co 60 s -> z 1. cyklu
        self.assertAlmostEqual(o["strata"], 33.0)
        self.assertAlmostEqual(o["szczyt"], 95.0)
        self.assertFalse(o["pelne"])
        self.assertEqual(self.s2["aktywne_lacze"], "LTE")
        self.assertIsNone(self.s2["pogorszenie"])   # internet bez strat, za mało historii

    def test_diagnoza_przy_pogorszeniu(self):
        mon = S.Monitor(Args())
        with mock.patch.object(M, "ping_host", side_effect=lambda h, count=3:
                               ([20.0, 21.0, 20.5], 10.0) if h == "1.1.1.1" else PINGI[h]):
            st = mon.cykl()
        self.assertEqual(st["pogorszenie"], "internet: strata 10%")
        self.assertIn("diagnoza trasy do 1.1.1.1", st["diagnoza"])
        self.assertNotIn("\x1b", st["diagnoza"])
        self.assertIn("modem LTE", st["diagnoza"])

    def test_discovery(self):
        with mock.patch.dict(sys.modules, {"paho": mock.MagicMock(), "paho.mqtt": mock.MagicMock(),
                                           "paho.mqtt.client": mock.MagicMock()}):
            bridge = S.Bridge(Args())
        configs = bridge.sensor_configs()
        keys = [k for _, k, _ in configs]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(sum(1 for comp, _, _ in configs if comp == "binary_sensor"), 5)
        print(f"\n# encji discovery: {len(keys)}")
        for comp, key, cfg in configs:
            json.dumps(cfg)
            m = re.search(r"value_json\.cele\.(\w+)\.(\w+)", cfg["value_template"])
            if m:
                self.assertIn(m.group(2), self.s2["cele"][m.group(1)], key)
            m = re.search(r"value_json\.okna\.(\w+)\['(\w+)'\]\.(\w+)", cfg["value_template"])
            if m:
                self.assertIn(m.group(3), self.s2["okna"][m.group(1)][m.group(2)], key)
            m = re.fullmatch(r"\{\{ value_json\.(\w+) \}\}", cfg["value_template"])
            if m:
                self.assertIn(m.group(1), self.s2, key)


if __name__ == "__main__":
    unittest.main(verbosity=1)
