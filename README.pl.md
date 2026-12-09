🇬🇧 [English](README.md) | 🇵🇱 **Polski**

# siec2mqtt — monitor sieci z dwoma łączami dla Home Assistant

Dodatek Home Assistant, który obserwuje domową sieć z **dwoma łączami internetu** (np. światłowód + zapasowe LTE) z wnętrza LAN i publikuje wszystko do **MQTT z auto-discovery**: ping do bramy, do „internetu” i osobno każdą ścieżką WAN, ocenę jakości łącza, którym łączem idzie teraz ruch oraz automatyczną diagnozę trasy (traceroute), gdy robi się gorzej.

**Bez logowania do routera, bez haseł i kont** — dodatek tylko pinguje i robi traceroute z hosta Home Assistant (`host_network: true`), więc widzi sieć tak jak urządzenie podłączone kablem, 24/7.

## Instalacja

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fstrzempa%2Fsiec2mqtt)

1. **Ustawienia → Dodatki → Sklep z dodatkami → ⋮ → Repozytoria** → dodaj `https://github.com/strzempa/siec2mqtt`.
2. Zainstaluj **Monitor sieci to MQTT** i uruchom. Potrzebny jest dodatek **Mosquitto broker** (albo ustaw `mqtt_override`).
3. Ustaw adresy w opcjach dodatku (niżej). W logu pojawi się „opublikowano discovery dla 54 encji”, potem tylko zmiany stanu, np. `brama LAN: ŚWIETNE  internet: DOBRE  sciezka FIBER: PADŁO  sciezka LTE: DOBRE | lacze: LTE`.

## Jak to działa

| Cel | Domyślnie | Znaczenie |
|---|---|---|
| `gateway` | 192.168.1.1 | router w LAN — po kablu powinien odpowiadać w < 1 ms |
| `target_internet` | 1.1.1.1 | adres **bez** przypiętej trasy — idzie aktywnym łączem („czy mam internet?”) |
| `target_wan1` | 8.8.8.8 | **sonda przypięta na routerze trasą /32 do WAN1** (światłowód) |
| `target_wan2` | 8.8.4.4 | **sonda przypięta trasą /32 do WAN2** (LTE) |
| `wan1_modem` / `wan2_modem` | 192.168.100.1 / 192.168.0.1 | adresy modemów widoczne jako hopy w traceroute — po nich poznajemy aktywne łącze |

Sondy per łącze mają sens tylko wtedy, gdy router wysyła je jednym konkretnym WAN-em (typowy failover na trasach rekurencyjnych, np. w MikroTiku: `/ip route add dst-address=8.8.8.8/32 gateway=<brama WAN1>`). Wtedy **100 % straty na WAN1 przy 0 % na „internecie” to nie błąd monitora**, tylko poprawny odczyt „światłowód leży, ruch idzie przez LTE”.

Ocena łącza (`stan`): ŚWIETNE / DOBRE / PRZECIĘTNE / WOLNE / NIERÓWNE / STRATY / DUŻE STRATY / PADŁO („padło” dopiero po 2 nieudanych odczytach pod rząd).

## Opcje

| Opcja | Domyślnie | |
|---|---|---|
| `interval` | 15 s | ping wszystkich celów (4 cele × ~6 wartości — 15 s oszczędza bazę rekordera) |
| `windows_every` | 60 s | publikacja statystyk 10 min / 1 h |
| `route_every` | 60 s | krótki traceroute (`-m 4`) → aktywne łącze; 0 wyłącza |
| `auto_diagnosis` | true | pełny traceroute z oceną hopów przy pogorszeniu (cooldown 120 s) |
| adresy | jak wyżej | `gateway`, `wan1_modem`, `wan2_modem`, `target_internet`, `target_wan1`, `target_wan2` |
| `device_name`, `base_topic` | Monitor sieci, siec | urządzenie i temat MQTT |

## Encje (54)

Dla każdego celu (`brama LAN`, `internet`, `sciezka FIBER`, `sciezka LTE`): `ping` (ms; atrybuty min, max, jitter, strata, stan, kolor…), `jitter`, `strata`, `strata srednia`, `stan`, `dostepny` (binary_sensor connectivity) oraz `srednia / szczyt / strata` dla 10 min i 1 h.
Wspólne: `Aktywne lacze` (SWIATLOWOD / LTE / nieokreslone / brak), `Pogorszenie`, `Ostatnia diagnoza` (pełny traceroute w atrybutach), `Wszystko OK`, `Ostatnia aktualizacja`, `Host pomiarowy`.
Przykładowe ID: `sensor.monitor_sieci_brama_lan_ping`, `binary_sensor.monitor_sieci_internet_dostepny`, `sensor.monitor_sieci_aktywne_lacze`.

## Dashboard i pakiet (opcjonalnie)

W [`home-assistant/`](home-assistant) jest gotowy dashboard (`dashboard_siec.yaml`) i pakiet (`siec_package.yaml`) generowane przez `make_dashboard.py`. Łączą dodatek z integracją **MikroTik Extended** (HACS): link na portach, Netwatch, CPU/RAM, werdykt „kto winien” dla każdego łącza (włókno/ONT, dostawca czy trasa sondy) i powiadomienia o failoverze. Popraw mapę encji `ROUTER` na górze `make_dashboard.py` i uruchom `python3 make_dashboard.py` (`--no-router` = bez części routera).

## Testy

`python3 siec2mqtt/test_siec2mqtt.py` — bez sieci i brokera.

## Support

siec2mqtt jest darmowy i bez reklam. Jeśli pomógł Ci zobaczyć, co naprawdę dzieje się z Twoimi łączami, możesz postawić mi kawę:

[![Buy me a coffee on Ko-fi](https://img.shields.io/badge/Ko--fi-Buy%20me%20a%20coffee-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/strzempa)
[![Sponsor on GitHub](https://img.shields.io/badge/GitHub%20Sponsors-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/strzempa)

## Licencja

MIT — zobacz [LICENSE](LICENSE).
