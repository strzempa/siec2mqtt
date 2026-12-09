#!/usr/bin/env python3
"""Generuje dashboard Lovelace odwzorowujący widok „na żywo” z monitor-siec.py.

Pisze dashboard_siec.yaml: układ „sections”, wbudowane karty HA. Identyfikatory
encji liczy tak, jak nadaje je Home Assistant 2025+ (slug nazwy urządzenia +
slug nazwy encji, np. `sensor.monitor_sieci_brama_lan_ping`) -- nazwy encji
bierze z tej samej funkcji, która je publikuje (siec2mqtt.Bridge.sensor_configs).

    python3 make_dashboard.py [--device-name "Monitor sieci"] [--entity-style object]

Wklej w HA: Ustawienia -> Panele -> Dodaj panel -> „Nowy panel od zera”
-> ⋮ -> Edytor kodu -> wklej -> Zapisz. Tylko biblioteka standardowa.
"""

import argparse
import json
import os
import re
import sys
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "siec2mqtt"))

_PL = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")


def ha_slug(text):
    text = re.sub(r"[^A-Za-z0-9]+", "_", text.translate(_PL)).strip("_").lower()
    return text or "unknown"


class _Args:
    def __init__(self, dev, name):
        self.device_id, self.device_name = dev, name
        self.base_topic, self.discovery_prefix = "siec", "homeassistant"
        self.mqtt_user = self.mqtt_password = None
        self.mqtt_host, self.mqtt_port = "x", 1883


def entity_map(dev, device_name, style):
    with mock.patch.dict(sys.modules, {"paho": mock.MagicMock(), "paho.mqtt": mock.MagicMock(),
                                       "paho.mqtt.client": mock.MagicMock()}):
        import siec2mqtt
        configs = siec2mqtt.Bridge(_Args(dev, device_name)).sensor_configs()
    ids, taken = {}, set()
    for komponent, key, cfg in configs:
        if style == "object":
            eid = f"{komponent}.{dev}_{key}"
        else:
            base = f"{komponent}.{ha_slug(device_name)}_{ha_slug(cfg['name'])}"
            eid, n = base, 2
            while eid in taken:
                eid, n = f"{base}_{n}", n + 1
        taken.add(eid)
        ids[key] = eid
    return ids


E = {}


def ent(key):
    return E[key]


# Encje integracji MikroTik Extended (odczytane z HA 2026-09-21). Zmień tu,
# jeśli przemianujesz urządzenia w HA. --no-router pomija tę kolumnę.
ROUTER = {
    "fiber_link": "binary_sensor.mikrotik_router_port_sfp_sfpplus1_connection",
    "fiber_ip": "sensor.mikrotik_router_port_sfp_sfpplus1_ip_address",
    "fiber_port": "switch.mikrotik_router_port_sfp_sfpplus1_port",
    "fiber_netwatch": "binary_sensor.mikrotik_router_netwatch_wan1_monitor_fiber_netwatch",
    "lte_link": "binary_sensor.mikrotik_router_port_ether8_connection",
    "lte_ip": "sensor.mikrotik_router_port_ether8_ip_address",
    "lte_port": "switch.mikrotik_router_port_ether8_port",
    "lan_link": "binary_sensor.mikrotik_router_port_bridge_connection",
    "cpu": "sensor.mikrotik_router_core_cpu_load",
    "temp": "sensor.mikrotik_router_core_cpu_temperature",
    "mem": "sensor.mikrotik_router_core_memory_usage",
    "uptime": "sensor.mikrotik_router_core_uptime",
    "dhcp": "sensor.mikrotik_router_core_dhcp_leases",
    "wired": "sensor.mikrotik_router_core_wired_clients",
    "wireless": "sensor.mikrotik_router_core_wireless_clients",
}
WITH_ROUTER = True


# --------------------------------------------------------------------------- #
# Minimalny emiter YAML
# --------------------------------------------------------------------------- #

def _scalar(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    s = str(value)
    if s == "" or re.search(r"[:#{}\[\],&*?|<>=!%@`'\"]", s) or s.strip() != s \
            or s.lower() in ("yes", "no", "true", "false", "null", "on", "off"):
        return json.dumps(s, ensure_ascii=False)
    return s


def emit(value, indent=0):
    pad = "  " * indent
    lines = []
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines += emit(v, indent + 1)
            elif isinstance(v, str) and "\n" in v:
                lines.append(f"{pad}{k}: |")
                lines += [f"{pad}  {line}" if line else "" for line in v.rstrip("\n").split("\n")]
            elif isinstance(v, (dict, list)):
                lines.append(f"{pad}{k}: {'{}' if isinstance(v, dict) else '[]'}")
            else:
                lines.append(f"{pad}{k}: {_scalar(v)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and item:
                first, *rest = emit(item, indent + 1)
                lines.append(f"{pad}- {first.strip()}")
                lines += rest
            elif isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                lines += emit(item, indent + 1)
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    return lines


# --------------------------------------------------------------------------- #
# Karty
# --------------------------------------------------------------------------- #

KOLORY = {"green": "#3fb950", "amber": "#d29922", "red": "#f85149", "grey": "#8b949e"}
KOLOR_JINJA = "{" + ", ".join(f"'{k}': '{v}'" for k, v in KOLORY.items()) + "}"


def heading(title, badges=None, style="title"):
    card = {"type": "heading", "heading": title, "heading_style": style}
    if badges:
        card["badges"] = badges
    return card


def badge(entity, icon=None, color=None, content=("state",), name=None, visibility=None):
    b = {"type": "entity", "entity": entity, "state_content": list(content)}
    for k, v in (("name", name), ("icon", icon), ("color", color), ("visibility", visibility)):
        if v:
            b[k] = v
    return b


def target_status_card(klucz):
    """Wiersz jak w terminalu: ● brama LAN  strata=0.0% (śr.0.0%)  cur=3.5ms jitter=0.4ms  ŚWIETNE."""
    stan, ping = ent(f"{klucz}_stan"), ent(f"{klucz}_ping")
    return {"type": "markdown", "grid_options": {"columns": "full"}, "content": f"""\
{{% set s = states['{stan}'] %}}{{% set p = states['{ping}'] %}}
{{% set a = s.attributes if s is not none else {{}} %}}{{% set pa = p.attributes if p is not none else {{}} %}}
{{% set kolor = {KOLOR_JINJA}.get(a.kolor | default('grey'), '#8b949e') %}}
{{% set strata = pa.strata if pa.strata is defined and pa.strata is not none else 0 %}}
{{% set skolor = '#f85149' if strata >= 100 else '#d29922' if strata > 0 else '#3fb950' %}}
### <font color="{{{{ kolor }}}}">{{{{ a.symbol | default('○') }}}}</font> <font color="{{{{ kolor }}}}">{{{{ s.state if s is not none else 'brak encji' }}}}</font>
strata=<font color="{{{{ skolor }}}}">**{{{{ '%.1f' | format(strata) }}}}%**</font> <sup>(śr. {{{{ '%.1f' | format(pa.strata_sr | default(0)) }}}}%)</sup>
{{% if pa.ping is defined and pa.ping is not none %}} &nbsp; cur=**{{{{ pa.ping }}}} ms** &nbsp; jitter={{{{ pa.jitter }}}} ms &nbsp; <sup>min {{{{ pa.min }}}} · max {{{{ pa.max }}}}</sup>
{{% else %}} &nbsp; <font color="#8b949e">brak odpowiedzi{{% if a.uwaga %}} — {{{{ a.uwaga }}}}{{% endif %}}</font>{{% endif %}}
"""}


def target_summary_card(klucz):
    """Tabela podsumowania: sr / szczyt / strata w oknach 10 min i 1 h."""
    rows = []
    for okno, human in (("10min", "ostatnie 10 min"), ("1h", "ostatnia godzina")):
        sr, sz, st = ent(f"{klucz}_sr_{okno}"), ent(f"{klucz}_szczyt_{okno}"), ent(f"{klucz}_strata_{okno}")
        rows.append(
            f"| {human} | {{{{ states('{sr}') if states('{sr}') not in ['unknown','unavailable'] else '--' }}}} "
            f"| {{{{ states('{sz}') if states('{sz}') not in ['unknown','unavailable'] else '--' }}}} "
            f"| {{% set v = states('{st}') %}}{{% if v in ['unknown','unavailable'] %}}--{{% else %}}"
            f"<font color=\"{{{{ '#f85149' if v | float >= 20 else '#d29922' if v | float > 0 else '#3fb950' }}}}\">"
            f"{{{{ v }}}}%</font>{{% endif %}} |")
    return {"type": "markdown", "grid_options": {"columns": "full"}, "content":
            "| | śr. ms | szczyt ms | strata |\n|:--|--:|--:|--:|\n" + "\n".join(rows) + "\n"}


def router_cards(klucz):
    """Stan tego samego łącza widziany z routera (MikroTik Extended)."""
    if not WITH_ROUTER:
        return []
    if klucz == "fiber":
        return [
            {"type": "tile", "entity": ROUTER["fiber_link"], "name": "port sfp-sfpplus1 (link)",
             "icon": "mdi:ethernet", "grid_options": {"columns": 8}},
            {"type": "tile", "entity": ROUTER["fiber_netwatch"], "name": "Netwatch WAN1 (router)",
             "icon": "mdi:radar", "grid_options": {"columns": 8}},
            {"type": "tile", "entity": ROUTER["fiber_ip"], "name": "IP na WAN1", "icon": "mdi:ip",
             "grid_options": {"columns": 8}},
            {"type": "tile", "entity": "sensor.siec_werdykt_swiatlowod", "name": "werdykt (LAN + router)",
             "icon": "mdi:gavel", "grid_options": {"columns": "full"}},
        ]
    if klucz == "lte":
        return [
            {"type": "tile", "entity": ROUTER["lte_link"], "name": "port ether8 (link do modemu LTE)",
             "icon": "mdi:ethernet", "grid_options": {"columns": 12}},
            {"type": "tile", "entity": ROUTER["lte_ip"], "name": "IP na WAN2", "icon": "mdi:ip",
             "grid_options": {"columns": 12}},
            {"type": "tile", "entity": "sensor.siec_werdykt_lte", "name": "werdykt (LAN + router)",
             "icon": "mdi:gavel", "grid_options": {"columns": "full"}},
        ]
    if klucz == "brama":
        return [
            {"type": "tile", "entity": ROUTER["lan_link"], "name": "bridge (LAN)", "icon": "mdi:lan",
             "grid_options": {"columns": 6}},
            {"type": "tile", "entity": ROUTER["cpu"], "name": "CPU", "icon": "mdi:speedometer",
             "grid_options": {"columns": 6}},
            {"type": "tile", "entity": ROUTER["mem"], "name": "RAM", "icon": "mdi:memory",
             "grid_options": {"columns": 6}},
            {"type": "tile", "entity": ROUTER["temp"], "name": "temp. CPU", "icon": "mdi:thermometer",
             "grid_options": {"columns": 6}},
        ]
    return []


def target_section(klucz, label, host):
    return {"type": "grid", "column_span": 2, "cards": [
        heading(f"{label}  ·  {host}", style="subtitle",
                badges=[badge(ent(f"{klucz}_dostepny"), content=("state",))]),
        target_status_card(klucz),
        *router_cards(klucz),
        {"type": "sensor", "entity": ent(f"{klucz}_ping"), "name": "ping", "graph": "line",
         "hours_to_show": 1, "detail": 2, "grid_options": {"columns": 12}},
        {"type": "glance", "columns": 2, "show_icon": False, "state_color": False,
         "grid_options": {"columns": 12}, "entities": [
             {"entity": ent(f"{klucz}_ping"), "name": "ping"},
             {"entity": ent(f"{klucz}_jitter"), "name": "jitter"},
             {"entity": ent(f"{klucz}_strata"), "name": "strata"},
             {"entity": ent(f"{klucz}_strata_sr"), "name": "strata śr."}]},
        target_summary_card(klucz),
    ]}


def build(cele):
    sections = [{"type": "grid", "column_span": 4, "cards": [heading(
        "🌐 MONITOR SIECI", badges=[
            badge(ent("aktywne_lacze"), "mdi:lan-connect", "blue", ("name", "state"), name="łącze"),
            badge(ent("wszystko_ok"), "mdi:check-network", "green", ("state",), name="stan"),
            *([badge("binary_sensor.siec_failover_aktywny", "mdi:swap-horizontal", "red", ("name",), name="FAILOVER na LTE",
                     visibility=[{"condition": "state", "entity": "binary_sensor.siec_failover_aktywny", "state": "on"}])]
              if WITH_ROUTER else []),
            badge(ent("pogorszenie"), "mdi:alert-circle-outline", "amber", ("state",),
                  visibility=[{"condition": "state", "entity": ent("pogorszenie"), "state_not": "brak"}]),
            badge(ent("last_update"), "mdi:refresh"),
        ])]}]
    for klucz, label, host, _ in cele:
        sections.append(target_section(klucz, label, host))

    diag = ent("diagnoza")
    sections.append({"type": "grid", "column_span": 4, "cards": [
        heading("── diagnoza trasy", style="subtitle",
                badges=[badge(diag, "mdi:map-marker-path", content=("state",))]),
        {"type": "markdown", "grid_options": {"columns": "full"}, "content": f"""\
{{% set d = states['{diag}'] %}}{{% set a = d.attributes if d is not none else {{}} %}}
{{% if a.tekst is defined and a.tekst %}}
**{{{{ a.powod }}}}**
```
{{{{ a.tekst }}}}
```
{{% else %}}
<font color="#8b949e">Brak diagnozy — odpala się sama przy pogorszeniu (strata albo skok czasu odpowiedzi ponad medianę).</font>
{{% endif %}}
"""},
        {"type": "markdown", "grid_options": {"columns": "full"},
         "content": "<font color=\"#8b949e\">● dobrze &nbsp; ◐ pogorszenie &nbsp; ○ awaria &nbsp;·&nbsp; "
                    "100% straty na ścieżce FIBER przy 0% na internecie = poprawny failover, nie awaria.</font>"},
    ]})
    if WITH_ROUTER:
        sections.append({"type": "grid", "column_span": 2, "cards": [
            heading("Router · MikroTik", style="subtitle",
                    badges=[badge(ROUTER["uptime"], "mdi:clock-outline", content=("state",), name="uptime")]),
            {"type": "glance", "columns": 3, "state_color": False, "grid_options": {"columns": "full"},
             "entities": [
                 {"entity": ROUTER["dhcp"], "name": "DHCP leases"},
                 {"entity": ROUTER["wired"], "name": "po kablu"},
                 {"entity": ROUTER["wireless"], "name": "WiFi"}]},
            {"type": "history-graph", "title": "CPU / RAM (24 h)", "hours_to_show": 24,
             "entities": [{"entity": ROUTER["cpu"], "name": "CPU %"}, {"entity": ROUTER["mem"], "name": "RAM %"}],
             "grid_options": {"columns": "full", "rows": 5}},
        ]})
        # Test awarii z README: wyłączenie portu sfp symuluje zerwanie światłowodu
        # (modem zostaje pod prądem) -- ruch ma sam przejść na LTE i wrócić po włączeniu.
        confirm = {"action": "toggle", "confirmation": {
            "text": "Przełączyć port? Wyłączenie sfp-sfpplus1 = symulacja awarii światłowodu, "
                    "ruch powinien przejść na LTE. Pamiętaj włączyć z powrotem."}}
        sections.append({"type": "grid", "column_span": 2, "cards": [
            heading("Test failoveru (ostrożnie)", style="subtitle"),
            {"type": "tile", "entity": ROUTER["fiber_port"], "name": "port światłowodu sfp-sfpplus1",
             "icon": "mdi:power-plug", "color": "amber", "tap_action": confirm, "icon_tap_action": confirm,
             "grid_options": {"columns": 12}},
            {"type": "tile", "entity": ROUTER["lte_port"], "name": "port LTE ether8",
             "icon": "mdi:power-plug", "color": "amber", "tap_action": confirm, "icon_tap_action": confirm,
             "grid_options": {"columns": 12}},
            {"type": "markdown", "grid_options": {"columns": "full"},
             "content": "<font color=\"#8b949e\">Obserwuj: <b>Aktywne łącze</b> powinno przejść na LTE w ciągu "
                        "kilkunastu sekund, ścieżka FIBER → PADŁO, internet bez zmian. Po włączeniu portu "
                        "trasa ma wrócić na SWIATLOWOD -- jeśli nie wraca, to ten nieprzetestowany scenariusz "
                        "z README (recursive routing).</font>"},
        ]})

    return {"title": "Sieć", "views": [{"title": "na żywo", "path": "siec", "icon": "mdi:lan",
                                        "type": "sections", "max_columns": 4,
                                        "dense_section_placement": True, "sections": sections}]}


# --------------------------------------------------------------------------- #
# Pakiet HA: werdykt „kto winien” + automatyzacje (siec_package.yaml)
# --------------------------------------------------------------------------- #

def build_package():
    """Sensor szablonowy łączący obraz z LAN (siec2mqtt) z obrazem z routera
    (MikroTik Extended) oraz automatyzacje z powiadomieniami."""
    fiber_ok, lte_ok = ent("fiber_dostepny"), ent("lte_dostepny")
    internet_ok, brama_ok = ent("internet_dostepny"), ent("brama_dostepny")
    lacze, pogorszenie, diagnoza = ent("aktywne_lacze"), ent("pogorszenie"), ent("diagnoza")
    R = ROUTER

    # Werdykt dla światłowodu: trzy niezależne odczyty tego samego łącza.
    #   LAN ping 8.8.8.8 (przez WAN1) | link na sfp | Netwatch na routerze
    werdykt_fiber = f"""\
{{% set ping = is_state('{fiber_ok}', 'on') %}}
{{% set link = states('{R['fiber_link']}') %}}
{{% set nw = states('{R['fiber_netwatch']}') %}}
{{% set trasa = states('{lacze}') %}}
{{% if link == 'off' %}}brak linku na sfp -- włókno / ONT / zasilanie modemu
{{% elif link == 'on' and nw == 'off' and not ping %}}link jest, dostawca nie odpowiada -- awaria u operatora
{{% elif link == 'on' and nw == 'on' and not ping %}}router widzi WAN1, LAN nie -- sprawdź trasę sondującą 8.8.8.8
{{% elif ping and trasa == 'LTE' %}}światłowód sprawny, ale ruch nadal przez LTE -- trasa nie wróciła (recursive routing)
{{% elif ping %}}OK
{{% else %}}nieznany ({{{{ link }}}}/{{{{ nw }}}}/{{{{ trasa }}}})
{{% endif %}}"""

    werdykt_lte = f"""\
{{% set ping = is_state('{lte_ok}', 'on') %}}
{{% set link = states('{R['lte_link']}') %}}
{{% if link == 'off' %}}brak linku na ether8 -- kabel do modemu LTE / zasilanie modemu
{{% elif not ping %}}link jest, LTE nie odpowiada -- modem bez zasięgu lub bez sesji
{{% else %}}OK{{% endif %}}"""

    notify = "notify.notify"   # zmień na notify.mobile_app_<telefon>, gdy masz aplikację HA
    return {
        "template": [{
            "sensor": [
                {"name": "Sieć: werdykt światłowód", "unique_id": "siec_werdykt_fiber",
                 "icon": "mdi:fiber-manual-record", "state": werdykt_fiber},
                {"name": "Sieć: werdykt LTE", "unique_id": "siec_werdykt_lte",
                 "icon": "mdi:signal-cellular-3", "state": werdykt_lte},
            ],
            "binary_sensor": [{
                "name": "Sieć: failover aktywny", "unique_id": "siec_failover_aktywny",
                "device_class": "problem",
                "state": f"{{{{ is_state('{lacze}', 'LTE') }}}}",
            }],
        }],
        "automation": [
            {
                "alias": "Sieć: failover -- zmiana aktywnego łącza",
                "id": "siec_failover_zmiana",
                "mode": "queued",
                "triggers": [{"trigger": "state", "entity_id": lacze, "to": None, "for": "00:00:30"}],
                "conditions": [
                    {"condition": "template",
                     "value_template": "{{ trigger.from_state is not none and trigger.from_state.state not in ['unknown','unavailable'] "
                                       "and trigger.to_state.state not in ['unknown','unavailable'] }}"}],
                "actions": [{"action": notify, "data": {
                    "title": "Failover WAN",
                    "message": "Ruch idzie teraz przez {{ trigger.to_state.state }} (było {{ trigger.from_state.state }}). "
                               "Światłowód: {{ states('sensor.siec_werdykt_swiatlowod') }}. "
                               "LTE: {{ states('sensor.siec_werdykt_lte') }}."}}],
            },
            {
                "alias": "Sieć: światłowód leży od 10 minut",
                "id": "siec_fiber_lezy",
                "triggers": [{"trigger": "state", "entity_id": fiber_ok, "to": "off", "for": "00:10:00"}],
                "actions": [{"action": notify, "data": {
                    "title": "Światłowód nie odpowiada",
                    "message": "Od 10 min brak odpowiedzi przez WAN1. Werdykt: {{ states('sensor.siec_werdykt_swiatlowod') }}. "
                               "Internet: {{ 'działa (' ~ states('" + lacze + "') ~ ')' if is_state('" + internet_ok + "', 'on') else 'NIE DZIAŁA' }}."}}],
            },
            {
                "alias": "Sieć: światłowód wrócił",
                "id": "siec_fiber_wrocil",
                "triggers": [{"trigger": "state", "entity_id": fiber_ok, "from": "off", "to": "on", "for": "00:02:00"}],
                "actions": [{"action": notify, "data": {
                    "title": "Światłowód wrócił",
                    "message": "WAN1 odpowiada. Aktywne łącze: {{ states('" + lacze + "') }}"
                               "{{ ' -- trasa NIE wróciła na światłowód!' if is_state('" + lacze + "', 'LTE') else '' }}."}}],
            },
            {
                "alias": "Sieć: brak internetu na obu łączach",
                "id": "siec_brak_internetu",
                "triggers": [{"trigger": "state", "entity_id": internet_ok, "to": "off", "for": "00:02:00"}],
                "conditions": [{"condition": "state", "entity_id": brama_ok, "state": "on"}],
                "actions": [{"action": notify, "data": {
                    "title": "Brak internetu",
                    "message": "Router odpowiada, internet nie -- na obu łączach. Światłowód: "
                               "{{ states('sensor.siec_werdykt_swiatlowod') }}. LTE: {{ states('sensor.siec_werdykt_lte') }}."}}],
            },
            {
                "alias": "Sieć: pogorszenie z diagnozą trasy",
                "id": "siec_pogorszenie",
                "mode": "single",
                "triggers": [{"trigger": "state", "entity_id": diagnoza}],
                "conditions": [
                    {"condition": "template", "value_template": "{{ trigger.to_state.state not in ['unknown','unavailable',''] }}"},
                    {"condition": "state", "entity_id": internet_ok, "state": "on"}],
                "actions": [{"action": notify, "data": {
                    "title": "Sieć: pogorszenie -- {{ state_attr('" + diagnoza + "', 'powod') }}",
                    "message": "{{ state_attr('" + diagnoza + "', 'tekst') }}"}}],
            },
            {
                "alias": "Sieć: router przeciążony",
                "id": "siec_router_cpu",
                "triggers": [{"trigger": "numeric_state", "entity_id": R["cpu"], "above": 85, "for": "00:05:00"},
                             {"trigger": "numeric_state", "entity_id": R["mem"], "above": 90, "for": "00:05:00"}],
                "actions": [{"action": notify, "data": {
                    "title": "Router przeciążony",
                    "message": "CPU {{ states('" + R["cpu"] + "') }} %, RAM {{ states('" + R["mem"] + "') }} %, "
                               "temp {{ states('" + R["temp"] + "') }} °C. Ping bramy: {{ states('" + ent("brama_ping") + "') }} ms."}}],
            },
        ],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--device-id", default="siec")
    ap.add_argument("--device-name", default="Monitor sieci")
    ap.add_argument("--entity-style", choices=("device", "object"), default="device")
    ap.add_argument("--no-router", action="store_true", help="bez kolumny MikroTik Extended")
    args = ap.parse_args()
    global WITH_ROUTER
    WITH_ROUTER = not args.no_router
    E.update(entity_map(args.device_id, args.device_name, args.entity_style))
    import siec2mqtt
    text = ("# Wygenerowane przez make_dashboard.py.\n"
            f"# Encje: {args.entity_style}, urządzenie „{args.device_name}”, np. {E['brama_ping']}\n")
    text += "\n".join(emit(build(siec2mqtt.CELE))) + "\n"
    with open(os.path.join(HERE, "dashboard_siec.yaml"), "w", encoding="utf-8") as f:
        f.write(text)
    print(f"zapisano dashboard_siec.yaml; przykład encji: {E['brama_ping']}")
    if WITH_ROUTER:
        text = ("# Pakiet HA: /config/packages/siec.yaml (wymaga w configuration.yaml:\n"
                "#   homeassistant:\n#     packages: !include_dir_named packages\n"
                "# ). Wygenerowane przez make_dashboard.py. notify.notify -> zmień na swoje notify.mobile_app_*.\n")
        text += "\n".join(emit(build_package())) + "\n"
        with open(os.path.join(HERE, "siec_package.yaml"), "w", encoding="utf-8") as f:
            f.write(text)
        print("zapisano siec_package.yaml")


if __name__ == "__main__":
    main()
