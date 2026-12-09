#!/usr/bin/env python3
"""
Monitor sieci domowej (router z dwoma laczami WAN) - bez logowania do routera.

Wszystko liczone z perspektywy klienta w LAN (Twojego Maca): ping, traceroute,
curl. Router nie ma wlaczonego SSH/API/telnet i celowo nie logujemy sie tez
przez REST/WebFig - zero hasel, zero kont na routerze.

Monitor pokazuje trzy rzeczy naraz i warto je rozroznic:
  internet  - czy w ogole mam internet (idzie laczem aktywnym)
  FIBER     - stan swiatlowodu, niezaleznie od tego czy nim plynie ruch
  LTE       - stan lacza zapasowego, j.w.
Ostatnie dwa dzialaja dzieki trasom sondujacym /32 na routerze, ktore
przypinaja te adresy do konkretnego modemu (patrz plany/FAILOVER.md).
100% straty na FIBER przy 0% na internet = poprawny failover, nie awaria.

W petli, gdy wykryje spadek wydajnosci (strata pakietow albo czas odpowiedzi
kilkukrotnie ponad mediane), sam odpala pelny traceroute z etykietami
poziomow sieci - widac wtedy, czy sypie sie LAN, modem, dostawca, czy dalszy
internet. Wylaczysz to przez --bez-diagnozy.

Petla loguje pomiary do logs/siec-RRRR-MM-DD.csv (minutowa agregacja).
Po kilku dniach `./monitor-siec.py raport` odpowiada na pytanie KTO WINIEN:
brama LAN i cele w internecie sa mierzone w tej samej chwili, wiec da sie
rozstrzygnac, czy sypie sie odcinek Ty<->router (WiFi), czy wszystko powyzej
routera (dostawca).

Pod wykresami jest podsumowanie za ostatnie 10 minut i ostatnia godzine -
wykres pokazuje tylko ~30 ostatnich sekund, wiec sam nie odpowiada na
pytanie, czy tak jest od dawna, czy to chwilowy skok. W podsumowaniu
najwazniejsza jest kolumna "szczyt": srednia wygladza skoki, a to wlasnie
one najbardziej psuja odczucia z uzytkowania.

Monitor czyta tez liczniki bajtow wlasnego interfejsu, zeby odroznic "siec
padla" od "sam wysycam lacze". WiFi jest medium wspoldzielonym - wlasne
pobieranie plikow podnosi ping wszystkiemu, lacznie z ta pomiarowka, i bez
tej korekty raport liczylby wlasne transfery jako awarie WiFi. Widac tylko
ruch TEGO komputera; obciazenie z innych urzadzen pozostaje niewidoczne.

Uzycie:
  ./monitor-siec.py                  petla z zakladkami (1-5 przelacza, q konczy)
  ./monitor-siec.py --once           jedno odczytanie i wyjscie
  ./monitor-siec.py --interval 3     zmiana odstepu (sekundy)
  ./monitor-siec.py --bez-diagnozy   petla bez automatycznego traceroute
  ./monitor-siec.py --bez-logu       petla bez zapisu do logs/
  ./monitor-siec.py raport           podsumowanie z logow: co sie sypie i kiedy
  ./monitor-siec.py raport --dni 3   raport z krotszego okresu
  ./monitor-siec.py trasa            jednorazowo: ktorym laczem idzie ruch
  ./monitor-siec.py diagnoza         pelny traceroute z opisem poziomow
  ./monitor-siec.py legenda          co znacza stany SWIETNE/NIEROWNE/...
  ./monitor-siec.py procesy          co na tym komputerze zzera siec (macOS)
  ./monitor-siec.py predkosc         jednorazowy test przepustowosci (~25MB)
  ./monitor-siec.py info             predkosc/duplex lokalnego interfejsu
"""

import argparse
import csv
import datetime
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from statistics import mean, median, pstdev

# Adresy mozna nadpisac zmiennymi srodowiskowymi (opcje dodatku HA):
#   SIEC_GATEWAY, SIEC_WAN1_MODEM, SIEC_WAN2_MODEM,
#   SIEC_TARGET_INTERNET, SIEC_TARGET_WAN1, SIEC_TARGET_WAN2
GATEWAY = os.environ.get("SIEC_GATEWAY") or "192.168.1.1"
FIBER_GW = os.environ.get("SIEC_WAN1_MODEM") or "192.168.100.1"   # modem/ONT swiatlowodu (WAN1)
LTE_GW = os.environ.get("SIEC_WAN2_MODEM") or "192.168.0.1"       # modem LTE (WAN2)
TARGET_INTERNET = os.environ.get("SIEC_TARGET_INTERNET") or "1.1.1.1"
TARGET_WAN1 = os.environ.get("SIEC_TARGET_WAN1") or "8.8.8.8"
TARGET_WAN2 = os.environ.get("SIEC_TARGET_WAN2") or "8.8.4.4"

# Cele pingowania. Kolejnosc = kolejnosc wyswietlania.
#
# Rozroznienie jest istotne i nieoczywiste:
#   - "internet" to adres BEZ trasy /32 na routerze, wiec idzie tym laczem,
#     ktore akurat jest aktywne. Mowi "czy mam internet", nie mowi "ktoredy".
#   - "sciezka FIBER" / "sciezka LTE" to adresy SOND failovera, przypiete na
#     routerze trasami /32 do konkretnego modemu (patrz plany/FAILOVER.md).
#     Ping do nich ZAWSZE idzie przez to jedno lacze, nawet gdy jest martwe -
#     dzieki temu widac stan kazdego lacza osobno, niezaleznie od tego,
#     ktorym aktualnie plynie ruch.
#
# Dlatego 100% straty na "sciezka FIBER" przy 0% na "internet" NIE jest
# awaria - to poprawny odczyt "swiatlowod lezy, ruch idzie przez LTE".
# (etykieta wyswietlana, adres do pingowania, komunikat gdy brak odpowiedzi)
TARGETS = [
    ("internet (trasa aktywna)", TARGET_INTERNET, "brak internetu na OBU laczach"),
    ("sciezka FIBER (" + TARGET_WAN1 + ")", TARGET_WAN1, "swiatlowod nieaktywny"),
    ("sciezka LTE (" + TARGET_WAN2 + ")", TARGET_WAN2, "LTE nieaktywne"),
]

# Bez spacji na poczatku - inaczej pomiary rowne minimum renderuja sie jako
# pustka i wykres wyglada na dziurawy, choc dane sa kompletne.
BLOCKS = "▁▂▃▄▅▆▇█"
RESET = "\033[0m"
COLORS = {
    "green": "\033[32m", "yellow": "\033[33m", "red": "\033[31m",
    "cyan": "\033[36m", "bold": "\033[1m", "dim": "\033[2m",
}

PING_TIME_RE = re.compile(r"time[=<]([\d.]+)\s*ms")
PING_LOSS_RE = re.compile(r"([\d.]+)%\s*packet loss")

# Progi oceny slownej. Tabela objasnien: ./monitor-siec.py legenda
PROG_SWIETNA = 30       # ms - ponizej tego lacze jest bardzo szybkie
PROG_DOBRA = 80         # ms
PROG_PRZECIETNA = 150   # ms
PROG_JITTER = 20        # ms - rozrzut czasow; powyzej lacze jest nierowne
PROG_DUZE_STRATY = 20   # %

# (symbol, slowo, kolor, kiedy, co to znaczy w praktyce)
LEGENDA = [
    ("●", "ŚWIETNE",     "green",  f"< {PROG_SWIETNA}ms, bez strat",
     "idealne do gier i rozmow wideo"),
    ("●", "DOBRE",       "green",  f"{PROG_SWIETNA}-{PROG_DOBRA}ms, bez strat",
     "wszystko dziala plynnie, roznicy nie widac"),
    ("◐", "PRZECIĘTNE",  "yellow", f"{PROG_DOBRA}-{PROG_PRZECIETNA}ms",
     "zauwazalne w grach i rozmowach, strony OK"),
    ("◐", "WOLNE",       "yellow", f"> {PROG_PRZECIETNA}ms",
     "strony laduja sie opieszale, rozmowy z opoznieniem"),
    ("◐", "NIERÓWNE",    "yellow", f"jitter > {PROG_JITTER}ms",
     "czasy SKACZA; sredni ping moze byc dobry, ale rwie stream i rozmowy"),
    ("◐", "STRATY",      "yellow", f"1-{PROG_DUZE_STRATY - 1}% pakietow ginie",
     "objawia sie zacinaniem i powtarzaniem zadan"),
    ("○", "DUŻE STRATY", "red",    f">= {PROG_DUZE_STRATY}% ginie",
     "lacze praktycznie nieuzywalne"),
    ("○", "PADŁO",       "red",    "100% strat",
     "brak odpowiedzi - cel nieosiagalny ta trasa"),
]


POTWIERDZENIA_PADU = 2      # ile odczytow pod rzad musi zawiesc, zeby uznac pad


def ocen_lacze(loss, times, pod_rzad=99):
    """Zwraca (symbol, slowo, kolor). Kolejnosc warunkow = priorytet:
    straty przed opoznieniem, jitter przed srednia (bo sredni ping moze
    wygladac dobrze przy mocno skaczacych czasach).

    pod_rzad = ile razy Z RZEDU cel nie odpowiedzial. Pojedynczy nieudany
    odczyt NIE jest jeszcze awaria - bywa skutkiem chwilowego zaciecia WiFi
    albo uspienia karty, a nie realnej utraty lacza. Domyslne 99 jest po to,
    zeby wywolania bez tego argumentu zachowywaly sie jak dawniej.
    """
    if loss >= 100:
        if pod_rzad < POTWIERDZENIA_PADU:
            return "◐", f"BRAK ODPOWIEDZI ({pod_rzad}/{POTWIERDZENIA_PADU})", "yellow"
        return "○", "PADŁO", "red"
    if loss >= PROG_DUZE_STRATY:
        return "○", "DUŻE STRATY", "red"
    if loss > 0:
        return "◐", "STRATY", "yellow"
    if not times:
        return "○", "BRAK DANYCH", "dim"
    if len(times) > 1 and pstdev(times) > PROG_JITTER:
        return "◐", "NIERÓWNE", "yellow"
    sredni = mean(times)
    if sredni < PROG_SWIETNA:
        return "●", "ŚWIETNE", "green"
    if sredni < PROG_DOBRA:
        return "●", "DOBRE", "green"
    if sredni < PROG_PRZECIETNA:
        return "◐", "PRZECIĘTNE", "yellow"
    return "◐", "WOLNE", "yellow"


def legenda_linie():
    linie = [c("Jak czytac stany lacza", "bold"),
             c("Pierwszy pasujacy warunek wygrywa - straty sa wazniejsze niz", "dim"),
             c("opoznienie, a jitter wazniejszy niz sredni czas odpowiedzi.", "dim"),
             ""]
    for symbol, slowo, kolor, kiedy, znaczenie in LEGENDA:
        linie.append(f"  {c(symbol, kolor)} {c(f'{slowo:<12}', kolor)} "
                     f"{c(f'{kiedy:<26}', 'dim')} {znaczenie}")
    linie += ["",
              c("jitter = rozrzut czasow odpowiedzi w jednej serii pingow.", "dim"),
              c("Niski ping ze skokami bywa gorszy niz stabilny wyzszy ping -", "dim"),
              c("dlatego NIERÓWNE ma pierwszenstwo przed ocena samej sredniej.", "dim")]
    return linie


def pokaz_legende():
    print("\n".join(legenda_linie()))


def c(text, color):
    # Pusty kolor = bez kolorowania. Pozwala pisac c(x, kolor_wyliczony),
    # gdzie "brak wyroznienia" jest jedna z mozliwosci.
    if not color:
        return str(text)
    return f"{COLORS[color]}{text}{RESET}"


def szerokosc(domyslna=96):
    """Szerokosc terminala, ograniczona do rozsadnego zakresu."""
    try:
        return max(64, min(shutil.get_terminal_size().columns, 120))
    except Exception:
        return domyslna


def sparkline(values, width=40):
    vals = list(values)[-width:]
    if not vals:
        return " " * width
    lo, hi = min(vals), max(vals)
    span = hi - lo or 1
    return "".join(BLOCKS[int((v - lo) / span * (len(BLOCKS) - 1))] for v in vals)


# Powyzej tego progu wlasny transfer jest juz na tyle duzy, ze sam z siebie
# psuje opoznienia w WiFi - medium jest wspoldzielone, wiec wysycenie go
# wlasnym pobieraniem podnosi ping wszystkiemu innemu.
#
# 20 Mb/s, nie 5: kilka Mb/s to zwykle tlo (stream wideo, synchronizacja
# chmury, aktualizacje) i oznaczanie tego jako "sam wysycasz lacze" bylo
# falszywym alarmem. Realne wysycenie w tej sieci wygladalo jak 91 Mb/s
# przy kopiowaniu przez SMB.
PROG_OBCIAZENIE_MBPS = 20.0


def domyslny_interfejs():
    """Nazwa interfejsu domyslnej trasy (en0, eth0...). None gdy nie ustalono."""
    try:
        if platform.system() == "Darwin":
            out = subprocess.run(["route", "-n", "get", "default"],
                                 capture_output=True, text=True, timeout=5).stdout
            for l in out.splitlines():
                if "interface:" in l:
                    return l.split()[-1]
        else:
            out = subprocess.run(["ip", "route", "show", "default"],
                                 capture_output=True, text=True, timeout=5).stdout
            czesci = out.split()
            if "dev" in czesci:
                return czesci[czesci.index("dev") + 1]
    except (subprocess.TimeoutExpired, FileNotFoundError, IndexError, ValueError):
        pass
    return None


def licznik_bajtow(iface):
    """(rx_bytes, tx_bytes) z licznikow interfejsu. None gdy niedostepne."""
    if not iface:
        return None
    if platform.system() == "Darwin":
        try:
            out = subprocess.run(["netstat", "-ibn"], capture_output=True,
                                 text=True, timeout=5).stdout
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None
        for l in out.splitlines():
            p = l.split()
            # Liczniki sa w wierszu <Link#N>; wiersze inet/inet6 powtarzaja
            # te same wartosci, wiec bierzemy tylko ten pierwszy.
            if len(p) >= 10 and p[0] == iface and p[2].startswith("<Link"):
                try:
                    return int(p[6]), int(p[9])
                except ValueError:
                    return None
    else:
        baza = pathlib.Path(f"/sys/class/net/{iface}/statistics")
        try:
            return (int((baza / "rx_bytes").read_text()),
                    int((baza / "tx_bytes").read_text()))
        except (OSError, ValueError):
            return None
    return None


def _czysta_nazwa(nazwa):
    """nettop podaje "Nazwa.PID" - odcinamy numer procesu."""
    if "." in nazwa:
        trzon, _, ogon = nazwa.rpartition(".")
        if ogon.isdigit() and trzon:
            return trzon
    return nazwa


def top_procesy(limit=6):
    """Procesy generujace ruch: (lista, komunikat_bledu).

    Lista to [(nazwa, rx_mbps, tx_mbps)] albo None, gdy pomiar sie nie udal -
    wtedy drugi element mowi dlaczego. Blad wraca z funkcji zamiast siedziec
    w zmiennej globalnej, bo nettop wolaja teraz dwa miejsca naraz (watek w
    tle dla widoku na zywo i zakladka na zadanie).

    macOS ma do tego nettop. Bierzemy DWIE probki i liczymy roznice, bo
    wartosci sa narastajace - pojedyncza probka pokazalaby sume od startu
    procesu, co przy dlugo dzialajacej przegladarce nie mowi nic o TERAZ.
    Domyslny odstep probek nettop to 1s, wiec roznica jest wprost w bajtach
    na sekunde.
    """
    if platform.system() != "Darwin":
        return None, "nettop jest dostepny tylko na macOS"
    try:
        res = subprocess.run(
            ["nettop", "-P", "-L", "2", "-x", "-n", "-J", "bytes_in,bytes_out"],
            capture_output=True, text=True, timeout=12)
    except subprocess.TimeoutExpired:
        return None, "nettop nie odpowiedzial w 12 s"
    except FileNotFoundError:
        return None, "brak polecenia nettop"

    # Format zweryfikowany na macOS (Mac mini, 2026-09-14):
    #   ,bytes_in,bytes_out,        <- naglowek, zaczyna KAZDA probke
    #   launchd.1,0,0,              <- nazwa.PID w PIERWSZYM polu
    #   Spotify.8893,4526803,69641,
    # Nie ma osobnego wiersza ze znacznikiem czasu - granica miedzy probkami
    # jest wlasnie powtorzony naglowek (pusta nazwa w pierwszym polu).
    probki, biezaca = [], {}
    for linia in res.stdout.splitlines():
        pola = [p.strip() for p in linia.split(",")]
        if len(pola) < 3:
            continue
        if not pola[0]:                      # naglowek = poczatek nowej probki
            if biezaca:
                probki.append(biezaca)
            biezaca = {}
            continue
        try:
            biezaca[pola[0]] = (int(pola[1]), int(pola[2]))
        except ValueError:
            continue
    if biezaca:
        probki.append(biezaca)
    if len(probki) < 2:
        # Zapamietujemy surowe wyjscie - bez niego nie da sie ustalic, czy to
        # inny format, brak uprawnien, czy polecenie w ogole nie wystartowalo.
        blad = (res.stderr or "").strip()
        podglad = " | ".join(res.stdout.splitlines()[:3]) or "(puste wyjscie)"
        return None, (f"nettop zwrocil {len(probki)} probek zamiast 2. "
                      f"stderr: {blad or '(puste)'}. stdout: {podglad}")

    pierwsza, ostatnia = probki[-2], probki[-1]
    wynik = []
    for nazwa, (rx2, tx2) in ostatnia.items():
        rx1, tx1 = pierwsza.get(nazwa, (rx2, tx2))
        drx, dtx = max(0, rx2 - rx1), max(0, tx2 - tx1)
        if drx + dtx > 0:
            wynik.append((_czysta_nazwa(nazwa), drx * 8 / 1e6, dtx * 8 / 1e6))
    wynik.sort(key=lambda x: -(x[1] + x[2]))
    return wynik[:limit], ""


def procesy_linie(limit=12, migawka=None):
    """Tabela ruchu per proces.

    migawka=None      - pobiera swieza probke (blokuje ~1 s; tryb na zadanie).
    migawka=(procesy, blad, wiek) - renderuje gotowy odczyt z watku w tle.
    Widok na zywo korzysta z tej drugiej sciezki, bo nie moze co cykl czekac
    sekundy na nettop - rozjechalby sie rytm pingow.
    """
    if migawka is None:
        procesy, blad = top_procesy(limit=limit)
        wiek = 0.0
    else:
        procesy, blad, wiek = migawka
        procesy = procesy[:limit] if procesy is not None else None

    if procesy is None:
        linie = [c("Nie udalo sie odczytac ruchu per proces.", "red")]
        if blad:
            linie.append(c(f"  {blad}", "dim"))
        if platform.system() != "Darwin":
            linie.append(c("  Na Linuksie odpowiednikiem nettop jest nethogs albo iftop.", "dim"))
        else:
            linie += [c("  Wklej wynik tego polecenia, zeby dostroic parser:", "dim"),
                      c("    nettop -P -L 2 -x -n -J bytes_in,bytes_out | head -20", "dim")]
        return linie
    if not procesy:
        return [c("Zaden proces nie generowal ruchu w probce (1 sekunda).", "dim"),
                c("Przy sporadycznym ruchu powtorz - probka moze trafic w cisze.", "dim")]

    wiek_opis = "probka 1 s" if wiek < 1.5 else f"probka sprzed {wiek:.0f} s"
    linie = [c(f"Ruch sieciowy wg procesu ({wiek_opis})", "bold"),
             c(f"  {'proces':<28}{'pobiera':>12}{'wysyla':>12}", "dim")]
    for nazwa, rx, tx in procesy:
        kolor = "yellow" if rx + tx > PROG_OBCIAZENIE_MBPS else ""
        linie.append(f"  {nazwa[:27]:<28}{c(f'{rx:9.2f} Mb/s', kolor)}{tx:9.2f} Mb/s")
    linie.append(c(f"  {'razem (widoczne procesy)':<28}"
                   f"{sum(p[1] for p in procesy):9.2f} Mb/s"
                   f"{sum(p[2] for p in procesy):9.2f} Mb/s", "dim"))
    return linie


class MonitorProcesow:
    """Probkuje nettop obok petli pomiarowej, w watku w tle.

    Jedna probka nettop to sekunda czekania plus narzut na start procesu.
    Wolane synchronicznie co cykl wydluzaloby odstep miedzy pingami i zaklamalo
    wlasny pomiar, dlatego widok na zywo czyta tylko ostatni gotowy odczyt.
    Gdy jeszcze zadnego nie ma, migawka() zwraca None i sekcja sie nie rysuje.
    """

    def __init__(self, limit=6, odstep=2.0):
        self.limit = limit
        self.odstep = odstep
        self.dostepny = platform.system() == "Darwin"
        self._stan = None               # (procesy, blad, timestamp)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._watek = None

    def start(self):
        if self.dostepny and self._watek is None:
            self._watek = threading.Thread(target=self._petla, daemon=True)
            self._watek.start()
        return self

    def _petla(self):
        while not self._stop.is_set():
            procesy, blad = top_procesy(limit=self.limit)
            with self._lock:
                self._stan = (procesy, blad, time.time())
            self._stop.wait(self.odstep)

    def stop(self):
        self._stop.set()

    def migawka(self):
        """(procesy, blad, wiek_w_sekundach) albo None przed pierwsza probka."""
        with self._lock:
            if self._stan is None:
                return None
            procesy, blad, ts = self._stan
        return procesy, blad, time.time() - ts


def pokaz_procesy():
    print("\n".join(procesy_linie()))


class Przeplyw:
    """Biezacy transfer TEGO komputera, liczony z przyrostu licznikow.

    Sluzy do odrozniania "siec padla" od "sam ja wysycam" - bez tego
    wlasne pobieranie plikow wyglada w raporcie jak awaria WiFi.
    """

    def __init__(self):
        self.iface = domyslny_interfejs()
        self.poprzedni = licznik_bajtow(self.iface)
        self.czas = time.time()
        self.rx_mbps = 0.0
        self.tx_mbps = 0.0
        self.szczyt = 0.0       # maksimum od ostatniego zrzutu do logu

    @property
    def dostepny(self):
        return self.poprzedni is not None

    def aktualizuj(self):
        teraz = licznik_bajtow(self.iface)
        czas = time.time()
        if teraz and self.poprzedni and czas > self.czas:
            dt = czas - self.czas
            self.rx_mbps = max(0.0, (teraz[0] - self.poprzedni[0]) * 8 / 1e6 / dt)
            self.tx_mbps = max(0.0, (teraz[1] - self.poprzedni[1]) * 8 / 1e6 / dt)
            self.szczyt = max(self.szczyt, self.rx_mbps + self.tx_mbps)
        self.poprzedni, self.czas = teraz, czas
        return self.rx_mbps, self.tx_mbps

    @property
    def obciazony(self):
        return self.rx_mbps + self.tx_mbps > PROG_OBCIAZENIE_MBPS

    def zrzuc_szczyt(self):
        s, self.szczyt = self.szczyt, 0.0
        return s


def ping_host(host, count=3):
    """Zwraca (lista_czasow_ms, strata_procent). Dziala z ping macOS i Linuksa.

    Ograniczamy czekanie SAMEMU poleceniu ping (-W), zamiast ucinac je z
    zewnatrz limitem subprocess. Wczesniej limit 6s bywal przekraczany przez
    w pelni sprawne lacze - ping -c 3 wysyla pakiety co sekunde i na ostatnia
    odpowiedz czeka domyslnie nawet 10s. Ucinanie z zewnatrz dawalo wtedy
    falszywe 100% straty, czyli "PADLO" na dzialajacej sieci.

    UWAGA na roznice platform: -W to milisekundy na macOS, a sekundy na Linuksie.
    """
    czekanie = "2000" if platform.system() == "Darwin" else "2"
    warianty = [["ping", "-c", str(count), "-W", czekanie, host],
                ["ping", "-c", str(count), host]]   # zapas, gdyby -W nie przeszlo
    for i, cmd in enumerate(warianty):
        try:
            # Limit subprocess jest juz tylko bezpiecznikiem na wypadek zawieszenia
            # samego polecenia - normalnie ping konczy sie wczesniej dzieki -W.
            res = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=count * 2 + 6)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return [], 100.0
        times = [float(t) for t in PING_TIME_RE.findall(res.stdout)]
        if times or i == len(warianty) - 1:
            loss_match = PING_LOSS_RE.search(res.stdout)
            loss = (float(loss_match.group(1)) if loss_match
                    else (100.0 if not times else 0.0))
            return times, loss
        # Zero odpowiedzi i cos na stderr = najpewniej nieznana flaga, nie awaria
        # sieci. Probujemy jeszcze raz bez -W, zanim uznamy cel za nieosiagalny.
        if not res.stderr.strip():
            return [], 100.0
    return [], 100.0


LABEL_W = 26


def fmt_target(label, times, loss, hist, down_note=""):
    hist["loss"].append(loss)
    if times:
        hist["lat"].extend(times)
    # Licznik kolejnych nieudanych odczytow - podstawa potwierdzania padu.
    hist["pod_rzad"] = hist.get("pod_rzad", 0) + 1 if loss >= 100 else 0
    avg_loss = mean(hist["loss"]) if hist["loss"] else 0.0
    if loss >= 100:
        color = "red" if hist["pod_rzad"] >= POTWIERDZENIA_PADU else "yellow"
    elif loss > 0:
        color = "yellow"
    else:
        color = "green"
    if times:
        cur = mean(times)
        jitter = pstdev(times) if len(times) > 1 else 0.0
        lat_txt = f"cur={cur:5.1f}ms  jitter={jitter:4.1f}ms"
    else:
        lat_txt = "brak odpowiedzi"
    symbol, slowo, kolor_stanu = ocen_lacze(loss, times, hist["pod_rzad"])
    # Dopelnienie MUSI byc przed kolorowaniem - kody ANSI licza sie do dlugosci
    # stringa, wiec f"{c(x):<26}" dawaloby rozjechane kolumny.
    head = f"{c(symbol, kolor_stanu)} {c(f'{label:<{LABEL_W}}', 'bold')}"
    strata = (f"strata={c(f'{loss:5.1f}%', color)} "
              f"{c(f'(śr.{avg_loss:5.1f}%)', 'dim')}")
    if hist["lat"]:
        second = c(sparkline(hist["lat"]), color)
    else:
        second = c(down_note, "dim") if down_note else ""
    return (f"{head} {strata}  {lat_txt}  {c(slowo, kolor_stanu)}"
            f"\n{'':{LABEL_W + 2}} {second}")


TRACE_HOP_RE = re.compile(r"^\s*(\d+)\s+(.*)$")
IPV4_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
TRACE_MS_RE = re.compile(r"([\d.]+)\s*ms")
PRYWATNY_172_RE = re.compile(r"^172\.(1[6-9]|2\d|3[01])\.")


def czy_prywatny(addr):
    return (addr.startswith(("10.", "192.168.", "127.", "169.254."))
            or bool(PRYWATNY_172_RE.match(addr)))


def traceroute(target="1.1.1.1", max_hops=12, probes=2, wait=1):
    """Zwraca (hopy, blad). Hop = {"nr", "addr" (moze byc None), "times" [ms]}.

    probes=2 zamiast 1: pojedyncza zgubiona sonda ICMP nie robi juz z hopa
    "martwego". wait=1 zamiast domyslnych 5s skraca najgorszy przypadek.
    """
    tr = shutil.which("traceroute")
    if not tr:
        return [], "traceroute niedostepne w systemie"
    limit = max_hops * probes * wait + 5
    try:
        res = subprocess.run(
            [tr, "-n", "-m", str(max_hops), "-q", str(probes), "-w", str(wait), target],
            capture_output=True, text=True, timeout=limit,
        )
    except subprocess.TimeoutExpired:
        return [], f"traceroute przekroczyl {limit}s"
    except FileNotFoundError:
        return [], "traceroute niedostepne w systemie"
    hopy = []
    for line in res.stdout.splitlines():
        m = TRACE_HOP_RE.match(line)
        if not m:
            continue                      # naglowek "traceroute to ..."
        reszta = m.group(2)
        adresy = IPV4_RE.findall(reszta)
        czasy = [float(t) for t in TRACE_MS_RE.findall(reszta)]
        hopy.append({"nr": int(m.group(1)), "addr": adresy[0] if adresy else None,
                     "times": czasy})
    return hopy, None


def opisz_hop(hop):
    """Zwraca (etykieta, kolor) - na ktorym poziomie sieci jestesmy."""
    addr = hop["addr"]
    if addr is None:
        return "brak odpowiedzi", "dim"
    if addr == GATEWAY:
        return "router (LAN)", "green"
    if addr == FIBER_GW:
        return "modem SWIATLOWODOWY", "cyan"
    if addr == LTE_GW:
        return "modem LTE", "yellow"
    if czy_prywatny(addr):
        # Adres prywatny ZA modemem to infrastruktura dostawcy, nie problem.
        # Operatorzy rutynowo adresuja swoj sprzet wewnetrzny z RFC1918 albo
        # CGNAT - te urzadzenia nie musza byc osiagalne z internetu.
        return "wewnetrzna siec dostawcy", "cyan"
    if hop["nr"] <= 4:
        return "dostawca (ISP)", "cyan"
    return "internet", "cyan"


def ocen_hop(hop, delta, etykieta):
    """Slowna ocena pojedynczego hopa. Zwraca (tekst, kolor).

    Progi zaleza od tego, GDZIE w trasie jestesmy - 20ms na wlasnym routerze
    to awaria, a 20ms na hopie w internecie to bardzo dobry wynik.
    """
    czas = min(hop["times"])
    if "LAN" in etykieta:                       # wlasny router
        if czas < 5:
            return "ok", "green"
        if czas < 20:
            return "wolno jak na LAN (norma <5ms)", "yellow"
        return "ZLE - sprawdz WiFi albo kabel", "red"
    if "modem" in etykieta:
        if czas < 15:
            return "ok", "green"
        return "modem odpowiada wolno", "yellow"
    # Dalsze hopy oceniamy po tym, ILE DOLOZYLY - wartosc bezwzgledna rosnie
    # naturalnie z odlegloscia i sama w sobie nic nie mowi.
    if delta is None:
        return "", ""
    if delta < 10:
        return "ok", "green"
    if delta < 30:
        return "lekki narzut", "dim"
    if delta < 80:
        return "zauwazalny narzut", "yellow"
    return "duzy narzut", "red"


def wykryj_wan(hopy):
    """Ktorym laczem idzie ruch - na podstawie bram w sciezce."""
    adresy = [h["addr"] for h in hopy]
    if FIBER_GW in adresy:
        return c("SWIATLOWOD", "green")
    if LTE_GW in adresy:
        return c("LTE", "yellow")
    if any(a and not czy_prywatny(a) for a in adresy):
        # Ruch wychodzi w swiat, ale zaden modem sie nie ujawnil - czeste,
        # bo wiele CPE nie wysyla ICMP Time Exceeded i jest niewidocznych.
        return c("nieokreslone (modem nie odpowiada na traceroute)", "dim")
    return c("brak sciezki do internetu", "red")


def sprawdz_trase(target="1.1.1.1", quiet=False):
    """Szybkie sprawdzenie, ktorym laczem idzie ruch."""
    hopy, blad = traceroute(target, max_hops=4, probes=2)
    status = c(blad, "red") if blad else wykryj_wan(hopy)
    if not quiet:
        print(f"Traceroute do {target}: {status}")
    return status


def diagnoza_trasy(target="1.1.1.1", powod=""):
    """Pelny traceroute z etykietami poziomow i wskazaniem, gdzie rosnie czas.

    Zwraca liste linii gotowych do wyswietlenia.
    """
    hopy, blad = traceroute(target, max_hops=12, probes=2)
    naglowek = c(f"── diagnoza trasy do {target} ", "bold")
    if powod:
        naglowek += c(f"({powod}) ", "yellow")
    naglowek += c(time.strftime("%H:%M:%S"), "dim")
    if blad:
        return [naglowek, f"  {c(blad, 'red')}"]
    if not hopy:
        return [naglowek, f"  {c('brak odpowiedzi z traceroute', 'red')}"]

    odpowiadajace = [h for h in hopy if h["times"]]

    # Szukamy przyrostu, ktory SIE UTRZYMUJE na kolejnych hopach.
    #
    # Kluczowa rzecz przy czytaniu traceroute: routery posrednie traktuja ICMP
    # niskim priorytetem - odpowiadanie na sondy to robota dla ich procesora
    # kontrolnego, wiec robia to "kiedy maja czas". Pojedynczy hop z wysokim
    # czasem, po ktorym nastepne wracaja do normy, mowi o obciazeniu TAMTEGO
    # routera, a nie o Twoim ruchu - ten przelatuje przez niego sprzetowo.
    # Prawdziwe waskie gardlo podnosi czasy WSZYSTKICH hopow za soba, bo
    # opoznienie kumuluje sie wzdluz trasy.
    skok_nr, skok_delta, skok_trwaly = None, 0.0, False
    for i in range(1, len(odpowiadajace)):
        przed = min(odpowiadajace[i - 1]["times"])
        teraz = min(odpowiadajace[i]["times"])
        delta = teraz - przed
        if delta <= skok_delta:
            continue
        dalsze = [min(h["times"]) for h in odpowiadajace[i + 1:]]
        # Trwaly = mediana dalszych hopow zostaje blisko podwyzszonego poziomu.
        trwaly = bool(dalsze) and median(dalsze) >= przed + delta * 0.5
        skok_nr, skok_delta, skok_trwaly = odpowiadajace[i]["nr"], delta, trwaly

    istotny = skok_nr is not None and skok_delta >= 20

    linie = [naglowek]
    linie.append(c("  Kolumna \"dolozyl\" mowi, ile opoznienia dodal TEN hop wzgledem", "dim"))
    linie.append(c("  poprzedniego - to wazniejsze niz sama wartosc czasu.", "dim"))
    linie.append("")
    linie.append(c(f"  {'#':>2}  {'adres':<16}{'czas':>8} {'dolozyl':>9}  "
                   f"{'poziom':<26} ocena", "dim"))

    poprzedni = None
    for h in hopy:
        etykieta, kolor = opisz_hop(h)
        adres = h["addr"] or "*"
        if h["times"]:
            biezacy = min(h["times"])
            czas = f"{biezacy:6.1f}ms"
            delta = None if poprzedni is None else biezacy - poprzedni
            dolozyl = f"{'--':>9}" if delta is None else f"{delta:+7.1f}ms"
            ocena, kolor_oceny = ocen_hop(h, delta, etykieta)
            poprzedni = biezacy
        else:
            czas, dolozyl = f"{'--':>8}", f"{'--':>9}"
            ocena, kolor_oceny = "ten router nie odpowiada na sondy - zwykle nieszkodliwe", "dim"
        znacznik = ""
        if istotny and h["nr"] == skok_nr:
            znacznik = (c("  ← TU", "red") if skok_trwaly else c("  (chwilowe)", "dim"))
        linie.append(f"  {h['nr']:>2}  {adres:<16}{czas} {dolozyl}  "
                     f"{c(f'{etykieta:<26}', kolor)}{c(ocena, kolor_oceny)}{znacznik}")

    linie.append("")
    if odpowiadajace:
        calosc = min(odpowiadajace[-1]["times"])
        if calosc < 50:
            werdykt, kolor_w = f"Lacznie do celu {calosc:.0f}ms - to dobry wynik.", "green"
        elif calosc < 120:
            werdykt, kolor_w = f"Lacznie do celu {calosc:.0f}ms - akceptowalnie.", "yellow"
        else:
            werdykt, kolor_w = f"Lacznie do celu {calosc:.0f}ms - duzo.", "red"
        linie.append(f"  {c(werdykt, kolor_w)}  ścieżką: {wykryj_wan(hopy)}")
    else:
        linie.append(f"  ścieżką: {wykryj_wan(hopy)}")

    # Pierwszy hop to wlasny router - jesli TU jest zle, reszta trasy tylko
    # dziedziczy problem i nie ma sensu szukac winnego dalej.
    if odpowiadajace and odpowiadajace[0]["nr"] == 1 and min(odpowiadajace[0]["times"]) > 20:
        linie.append(c(f"  UWAGA: pierwszy hop (wlasny router) ma {min(odpowiadajace[0]['times']):.0f}ms.", "red"))
        linie.append(c("  Po kablu powinno byc ponizej 1ms. Problem jest MIEDZY Toba a routerem", "dim"))
        linie.append(c("  (WiFi, wysycone lacze), a cala dalsza trasa tylko to dziedziczy.", "dim"))
    elif istotny and skok_trwaly:
        linie.append(c(f"  Przyrost opoznienia na hopie {skok_nr} (+{skok_delta:.0f}ms) UTRZYMUJE SIE dalej.", "yellow"))
        linie.append(c("  To wyglada na realne waskie gardlo - problem zaczyna sie w tym miejscu.", "dim"))
    elif istotny:
        linie.append(c(f"  Hop {skok_nr} pokazuje +{skok_delta:.0f}ms, ale dalsze hopy wracaja do normy.", "dim"))
        linie.append(c("  To NIE jest waskie gardlo - ten router po prostu wolno odpowiada na", "dim"))
        linie.append(c("  ICMP. Twoj ruch przelatuje przez niego bez tego opoznienia.", "dim"))

    if any(h["addr"] is None for h in hopy):
        linie.append(c("  Gwiazdki nie musza oznaczac awarii: wiele modemow i routerow ISP", "dim"))
        linie.append(c("  celowo nie odpowiada na ICMP Time Exceeded, wiec sa niewidoczne.", "dim"))
        linie.append(c("  Niepokojace jest dopiero, gdy NIE MA zadnego hopa z internetu.", "dim"))
    return linie


def test_predkosci():
    print("Pobieram ~25MB testowych z Cloudflare...")
    curl = shutil.which("curl")
    if not curl:
        print(c("curl niedostepne w systemie", "red"))
        return
    try:
        res = subprocess.run(
            [curl, "-s", "-o", os.devnull, "-w", "%{time_total} %{speed_download}",
             "https://speed.cloudflare.com/__down?bytes=25000000"],
            capture_output=True, text=True, timeout=30,
        )
        czas_s, bps = res.stdout.split()
        czas_s, bps = float(czas_s), float(bps)
    except (ValueError, subprocess.TimeoutExpired):
        print(c("test nieudany - sprawdz polaczenie z internetem", "red"))
        return
    mbps = bps * 8 / 1_000_000
    if mbps >= 100:
        ocena = c("bardzo dobra", "green")
    elif mbps >= 20:
        ocena = c("przyzwoita", "yellow")
    else:
        ocena = c("wolna", "red")
    print(f"Czas: {czas_s:.1f}s   Predkosc: {mbps:.1f} Mb/s   Ocena: {ocena}")


def pokaz_interfejs():
    system = platform.system()
    if system == "Darwin":
        try:
            out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
            iface = next((l.split()[-1] for l in out.splitlines() if "interface:" in l), None)
        except Exception:
            iface = None
        print(f"Domyslny interfejs: {iface or 'nieznany'}")
        if iface:
            info = subprocess.run(["ifconfig", iface], capture_output=True, text=True).stdout
            for line in info.splitlines():
                if "media:" in line or "status:" in line:
                    print(line.strip())
    else:
        try:
            out = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout
            iface = out.split()[4] if out else None
        except Exception:
            iface = None
        print(f"Domyslny interfejs: {iface or 'nieznany'}")
        if iface and shutil.which("ethtool"):
            info = subprocess.run(["ethtool", iface], capture_output=True, text=True).stdout
            for line in info.splitlines():
                if any(k in line for k in ("Speed", "Duplex", "Link detected")):
                    print(line.strip())


# Okna podsumowania pod wykresami. Wykres pokazuje ostatnie ~30s, wiec sam
# w sobie nie odpowiada na pytanie "czy tak jest od dawna, czy to chwilowy skok".
OKNA = [(600, "ostatnie 10 min"), (3600, "ostatnia godzina")]


class OknoCzasowe:
    """Rolujace okno pomiarow ze znacznikami czasu, do podsumowan."""

    def __init__(self, maxlen=4000):
        # (czas, strata_proc, sredni_ms|None, max_ms|None)
        self.probki = deque(maxlen=maxlen)

    def dodaj(self, loss, times):
        self.probki.append((time.time(), loss,
                            mean(times) if times else None,
                            max(times) if times else None))

    def podsumuj(self, sekundy):
        granica = time.time() - sekundy
        wybrane = [p for p in self.probki if p[0] >= granica]
        if not wybrane:
            return None
        czasy = [p[2] for p in wybrane if p[2] is not None]
        szczyty = [p[3] for p in wybrane if p[3] is not None]
        return {
            "probek": len(wybrane),
            "sr": mean(czasy) if czasy else None,
            "max": max(szczyty) if szczyty else None,
            "strata": mean([p[1] for p in wybrane]),
            "zakres": time.time() - wybrane[0][0],
        }


def podsumowanie_okien(okna, etykiety):
    """Tabela: srednia / szczyt / strata w kazdym oknie czasowym.

    Szczyt jest tu wazniejszy niz srednia - to on ujawnia skoki, ktore
    srednia wygladza, a ktore najbardziej psuja odczucia z uzytkowania.
    """
    linie = [c("── Podsumowanie " + "─" * 56, "bold")]
    naglowek = f"  {'cel':<20}"
    for _, nazwa in OKNA:
        naglowek += f"{nazwa:^28}"
    linie.append(c(naglowek, "dim"))
    linie.append(c(f"  {'':<20}" + f"{'sr':>8}{'szczyt':>9}{'strata':>9}  " * len(OKNA), "dim"))

    for host, etykieta in etykiety:
        wiersz = f"  {c(f'{etykieta:<20}', 'bold')}"
        for sekundy, _ in OKNA:
            s = okna[host].podsumuj(sekundy)
            if s is None:
                wiersz += c(f"{'brak danych':^28}", "dim")
                continue
            sr = f"{s['sr']:8.1f}" if s["sr"] is not None else f"{'--':>8}"
            szczyt = f"{s['max']:9.1f}" if s["max"] is not None else f"{'--':>9}"
            kolor = ("red" if s["strata"] >= 20 else
                     "yellow" if s["strata"] > 0 else "green")
            # Dopelnienie przed kolorowaniem - kody ANSI licza sie do dlugosci.
            wiersz += sr + szczyt + c(f"{s['strata']:8.1f}%", kolor) + "  "
        linie.append(wiersz)

    # Ile danych faktycznie mamy - istotne zaraz po starcie, gdy okno godzinne
    # jest wypelnione w kilku procentach i jego "srednia" nic nie znaczy.
    dowolne = next(iter(okna.values()))
    najdluzsze = dowolne.podsumuj(OKNA[-1][0])
    if najdluzsze and najdluzsze["zakres"] < OKNA[-1][0] * 0.9:
        minuty = najdluzsze["zakres"] / 60
        linie.append(c(f"  Monitor dziala dopiero {minuty:.0f} min - okno godzinne"
                       f" jeszcze niepelne.", "dim"))
    return linie


def nowe_historie():
    return {host: {"lat": deque(maxlen=40), "loss": deque(maxlen=40)}
            for host in [GATEWAY] + [t[1] for t in TARGETS]}


# Progi wyzwalajace automatyczna diagnoze trasy.
SKOK_KROTNOSC = 3.0      # ile razy ponad mediane, zeby uznac za spadek wydajnosci
SKOK_MINIMUM_MS = 40.0   # ...ale nie mniej niz tyle ms roznicy (chroni przed
                         # falszywymi alarmami przy bardzo niskich bazowych czasach)
DIAGNOZA_COOLDOWN = 120  # sekundy - zeby nie odpalac traceroute co cykl


def ocen_pogorszenie(host_label, times, loss, hist):
    """Czy to wyglada na spadek wydajnosci? Zwraca powod albo None."""
    if loss >= 100:
        return f"{host_label}: brak odpowiedzi"
    if loss > 0:
        return f"{host_label}: strata {loss:.0f}%"
    if not times:
        return None
    historia = list(hist["lat"])
    if len(historia) < 10:          # za malo danych na sensowna baze
        return None
    baza = median(historia)
    biezacy = mean(times)
    prog = max(baza * SKOK_KROTNOSC, baza + SKOK_MINIMUM_MS)
    if biezacy > prog:
        return f"{host_label}: {biezacy:.0f}ms wobec {baza:.0f}ms bazowych"
    return None


# ---------------------------------------------------------------------------
# Logowanie do CSV i raport wielodniowy
# ---------------------------------------------------------------------------
# Zapisujemy ZAGREGOWANE minuty, nie surowe pingi: przy interwale 2s i czterech
# celach surowy zapis to ~170 tys. wierszy i ~10 MB na dobe. Minutowa agregacja
# daje ~5,8 tys. wierszy (~350 KB/dobe), co w zupelnosci wystarcza do analizy
# wielodniowej, a pliki zostaja czytelne w arkuszu.
LOG_DIR = pathlib.Path(__file__).resolve().parent / "logs"
LOG_OKRES = 60                  # sekundy - co ile zrzucac zagregowany wiersz
LOG_NAGLOWEK = ["czas", "cel", "probek", "strata_proc", "sr_ms", "min_ms", "max_ms",
                "jitter_ms", "wlasny_mbps"]

# Progi uznania pomiaru za zly - rozne dla LAN i dla celow w internecie.
# Brama LAN w zdrowej sieci odpowiada ponizej 5ms; 20ms to juz wyraznie zle
# i praktycznie zawsze oznacza WiFi albo wysycone lacze lokalne.
PROG_LAN_ZLY = 20.0
PROG_WAN_ZLY = float(PROG_PRZECIETNA)


class Logger:
    """Zbiera pomiary i co LOG_OKRES sekund dopisuje zagregowany wiersz."""

    def __init__(self, katalog=LOG_DIR, okres=LOG_OKRES):
        self.katalog = pathlib.Path(katalog)
        self.okres = okres
        self.bufor = defaultdict(list)      # cel -> [(loss, times), ...]
        self.ostatni_zrzut = time.time()

    def dodaj(self, cel, loss, times):
        self.bufor[cel].append((loss, list(times)))

    def moze_zrzucic(self):
        return time.time() - self.ostatni_zrzut >= self.okres

    @staticmethod
    def _plik_o_zgodnym_schemacie(plik):
        """Zwraca plik, do ktorego wolno dopisywac.

        Gdy istniejacy plik ma INNY naglowek (bo schemat zmienil sie miedzy
        uruchomieniami), dopisanie do niego cicho psuje dane: wiersze maja
        wiecej pol niz naglowek i czytnik gubi nadmiarowe kolumny. Zamiast
        tego zaczynamy nowy plik z sufiksem.
        """
        if not plik.exists():
            return plik
        try:
            with plik.open(newline="", encoding="utf-8") as f:
                istniejacy = next(csv.reader(f), [])
        except OSError:
            return plik
        if istniejacy == LOG_NAGLOWEK:
            return plik
        for i in range(2, 100):
            kandydat = plik.with_name(f"{plik.stem}-v{i}{plik.suffix}")
            if not kandydat.exists():
                return kandydat
            try:
                with kandydat.open(newline="", encoding="utf-8") as f:
                    if next(csv.reader(f), []) == LOG_NAGLOWEK:
                        return kandydat
            except OSError:
                continue
        return plik

    def zrzuc(self, wlasny_mbps=0.0):
        """Dopisuje zagregowany wiersz na cel. Zwraca liczbe zapisanych wierszy.

        wlasny_mbps to SZCZYT transferu tego komputera w tej minucie - dzieki
        niemu raport odroznia "siec padla" od "sam wysycalem lacze".
        """
        if not self.bufor:
            self.ostatni_zrzut = time.time()
            return 0
        znacznik = datetime.datetime.now().replace(microsecond=0).isoformat()
        plik = self.katalog / f"siec-{time.strftime('%Y-%m-%d')}.csv"
        wiersze = []
        for cel, probki in self.bufor.items():
            czasy = [t for _, ts in probki for t in ts]
            straty = [l for l, _ in probki]
            wiersze.append([
                znacznik, cel, len(probki), round(mean(straty), 1),
                round(mean(czasy), 2) if czasy else "",
                round(min(czasy), 2) if czasy else "",
                round(max(czasy), 2) if czasy else "",
                round(pstdev(czasy), 2) if len(czasy) > 1 else 0.0,
                round(wlasny_mbps, 2),
            ])
        try:
            self.katalog.mkdir(parents=True, exist_ok=True)
            plik = self._plik_o_zgodnym_schemacie(plik)
            nowy = not plik.exists()
            with plik.open("a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if nowy:
                    w.writerow(LOG_NAGLOWEK)
                w.writerows(wiersze)
        except OSError as e:
            # Log jest dodatkiem - jego awaria nie moze zabic monitoringu.
            print(f"\n{c(f'Blad zapisu logu: {e}', 'red')}")
            return 0
        finally:
            self.bufor.clear()
            self.ostatni_zrzut = time.time()
        return len(wiersze)


def wczytaj_logi(dni, katalog=LOG_DIR):
    """Wczytuje wiersze z ostatnich N dni. Zwraca (wiersze, lista_plikow)."""
    katalog = pathlib.Path(katalog)
    if not katalog.is_dir():
        return [], []
    granica = datetime.datetime.now() - datetime.timedelta(days=dni)
    wiersze, pliki = [], []
    for plik in sorted(katalog.glob("siec-*.csv")):
        try:
            with plik.open(newline="", encoding="utf-8") as f:
                lokalne = []
                for i, row in enumerate(csv.reader(f)):
                    if i == 0 or not row:
                        continue
                    # Mapowanie POZYCYJNE, nie po naglowku. Starsze pliki maja
                    # naglowek bez kolumny wlasny_mbps, a nowsze wiersze juz ja
                    # zawieraja - czytanie po naglowku gubiloby te wartosci.
                    r = dict(zip(LOG_NAGLOWEK, row))
                    try:
                        r["_czas"] = datetime.datetime.fromisoformat(r["czas"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    if r["_czas"] >= granica:
                        lokalne.append(r)
        except OSError:
            continue
        if lokalne:
            wiersze.extend(lokalne)
            pliki.append(plik.name)
    return wiersze, pliki


def _liczba(r, pole):
    try:
        return float(r[pole]) if r[pole] != "" else None
    except (KeyError, ValueError):
        return None


def przypisz_wine(minuta):
    """Dla jednej minuty zwraca (kategoria, opis) albo None gdy wszystko OK.

    Sedno raportu: brama LAN i cele w internecie sa mierzone w tej samej
    chwili, wiec mozna rozstrzygnac, gdzie siedzi problem.
      - zla brama LAN        -> odcinek Ty <-> router (WiFi, kabel, wysycenie)
      - brama OK, internet zly -> wszystko powyzej routera (dostawca)
    """
    lan = minuta.get(GATEWAY)
    net = minuta.get("1.1.1.1")
    fiber = minuta.get("8.8.8.8")
    lte = minuta.get("8.8.4.4")

    def zly(r, prog):
        if r is None:
            return False
        strata = _liczba(r, "strata_proc") or 0.0
        sredni = _liczba(r, "sr_ms")
        return strata > 0 or (sredni is not None and sredni > prog)

    lan_zly = zly(lan, PROG_LAN_ZLY)
    net_zly = zly(net, PROG_WAN_ZLY)

    # Wlasny transfer sprawdzamy PRZED reszta: jesli sami wysycalismy lacze,
    # to nie jest awaria sieci i nie ma czego zglaszac dostawcy.
    wlasny = max((_liczba(r, "wlasny_mbps") or 0.0) for r in minuta.values())
    if (lan_zly or net_zly) and wlasny > PROG_OBCIAZENIE_MBPS:
        return "wlasny_transfer", f"wlasny transfer {wlasny:.0f} Mb/s - to nie awaria"

    if lan_zly:
        sredni = _liczba(lan, "sr_ms")
        strata = _liczba(lan, "strata_proc") or 0.0
        szczegol = f"brama LAN {sredni:.0f}ms" if sredni else "brama LAN bez odpowiedzi"
        if strata > 0:
            szczegol += f", strata {strata:.0f}%"
        return "lokalne", szczegol
    if net_zly:
        # Brama LAN zdrowa, a internet nie - problem jest powyzej routera.
        fiber_zly = zly(fiber, PROG_WAN_ZLY)
        lte_zly = zly(lte, PROG_WAN_ZLY)
        if fiber_zly and not lte_zly:
            return "swiatlowod", "fiber zly, LTE zdrowe - problem po stronie swiatlowodu"
        if lte_zly and not fiber_zly:
            return "lte", "LTE zle, fiber zdrowy"
        sredni = _liczba(net, "sr_ms")
        strata = _liczba(net, "strata_proc") or 0.0
        szczegol = f"internet {sredni:.0f}ms" if sredni else "internet bez odpowiedzi"
        if strata > 0:
            szczegol += f", strata {strata:.0f}%"
        return "dostawca", szczegol
    return None


def raport_linie(dni=7, katalog=LOG_DIR):
    L = []
    wiersze, pliki = wczytaj_logi(dni, katalog)
    if not wiersze:
        L.append(c(f"Brak danych w {katalog} z ostatnich {dni} dni.", "red"))
        L.append(c("Uruchom monitor w petli - loguje automatycznie.", "dim"))
        return L

    # Grupujemy po znaczniku czasu: jedna "minuta" = jeden komplet pomiarow.
    minuty = defaultdict(dict)
    for r in wiersze:
        minuty[r["czas"]][r["cel"]] = r
    klucze = sorted(minuty)
    od, do = minuty[klucze[0]], minuty[klucze[-1]]
    od_czas = next(iter(od.values()))["_czas"]
    do_czas = next(iter(do.values()))["_czas"]

    L.append(c("═" * 72, "dim"))
    L.append(c(f"  RAPORT STANU SIECI - ostatnie {dni} dni", "bold"))
    L.append(c("═" * 72, "dim"))
    L.append(f"  Okres:    {od_czas:%Y-%m-%d %H:%M} → {do_czas:%Y-%m-%d %H:%M}")
    L.append(f"  Probek:   {len(klucze)} minut pomiarowych ({len(wiersze)} wierszy)")
    L.append(f"  Pliki:    {', '.join(pliki)}")
    L.append('')

    # --- Statystyki per cel ---
    L.append(c("  Statystyki celow", "bold"))
    L.append(c(f"  {'cel':<26} {'dostepnosc':>11} {'sr':>8} {'p95':>8} {'max':>9}", "dim"))
    etykiety = {GATEWAY: "brama LAN", "1.1.1.1": "internet",
                "8.8.8.8": "sciezka FIBER", "8.8.4.4": "sciezka LTE"}
    for cel, etykieta in etykiety.items():
        proby = [r for r in wiersze if r["cel"] == cel]
        if not proby:
            continue
        czasy = sorted(x for x in (_liczba(r, "sr_ms") for r in proby) if x is not None)
        straty = [(_liczba(r, "strata_proc") or 0.0) for r in proby]
        dostepnosc = 100.0 - mean(straty)
        kolor = "green" if dostepnosc >= 99.5 else ("yellow" if dostepnosc >= 95 else "red")
        if czasy:
            p95 = czasy[min(len(czasy) - 1, int(len(czasy) * 0.95))]
            liczby = f"{mean(czasy):7.1f}ms {p95:7.1f}ms {max(czasy):8.1f}ms"
        else:
            liczby = f"{'--':>9} {'--':>9} {'--':>10}"
        L.append(f"  {etykieta:<26} {c(f'{dostepnosc:10.2f}%', kolor)} {liczby}")
    L.append('')

    # --- Przypisanie winy ---
    incydenty = defaultdict(list)
    for k in klucze:
        wynik = przypisz_wine(minuty[k])
        if wynik:
            incydenty[wynik[0]].append((minuty[k][next(iter(minuty[k]))]["_czas"], wynik[1]))

    # Wlasny transfer NIE jest awaria - nie obniza wskaznika zdrowia sieci.
    wlasne = len(incydenty.get("wlasny_transfer", []))
    zle = sum(len(v) for k, v in incydenty.items() if k != "wlasny_transfer")
    dobre = len(klucze) - zle - wlasne
    L.append(c("  Gdzie siedzi problem", "bold"))
    L.append(f"  Minut bez zastrzezen:  {c(f'{dobre}', 'green')} / {len(klucze) - wlasne}"
             f"  ({100.0 * dobre / max(1, len(klucze) - wlasne):.1f}% czasu, gdy siec byla bezczynna)")
    if wlasne:
        L.append(c(f"  Pominieto {wlasne} min, gdy sam wysycales lacze - to nie awaria.", "dim"))
    if not zle:
        L.append(c("  Zadnych incydentow - siec pracowala stabilnie.", "green"))
        L.append(c("═" * 72, "dim"))
        return L

    nazwy = {
        "wlasny_transfer": ("WLASNY TRANSFER", "dim",
                            "sam wysycales lacze (pobieranie, SMB, backup) - NIE awaria"),
        "lokalne": ("LOKALNE (Ty ↔ router)", "red",
                    "WiFi, kabel albo wysycone lacze u Ciebie - NIE wina dostawcy"),
        "dostawca": ("DOSTAWCA (powyzej routera)", "yellow",
                     "brama LAN zdrowa, a internet nie - problem poza Twoja siecia"),
        "swiatlowod": ("SWIATLOWOD", "yellow",
                       "fiber zly przy zdrowym LTE - konkretnie lacze swiatlowodowe"),
        "lte": ("LTE", "dim", "lacze zapasowe - nie wplywa na ruch gdy fiber dziala"),
    }
    for kat, wpisy in sorted(incydenty.items(), key=lambda x: -len(x[1])):
        etykieta, kolor, opis = nazwy.get(kat, (kat, "dim", ""))
        udzial = 100.0 * len(wpisy) / len(klucze)
        L.append(f"  {c(f'{etykieta:<28}', kolor)} {len(wpisy):>4} min  ({udzial:5.2f}% czasu)")
        L.append(c(f"      {opis}", "dim"))
    L.append('')

    # --- Werdykt ---
    lok = len(incydenty.get("lokalne", []))
    zdal = sum(len(incydenty.get(k, [])) for k in ("dostawca", "swiatlowod"))
    L.append(c("  Werdykt", "bold"))
    if lok and lok >= zdal * 2:
        L.append(c("  Dominuja problemy LOKALNE. Zanim zglosisz cokolwiek dostawcy,", "red"))
        L.append(c("  sprawdz WiFi: wepnij komputer kablem i porownaj raport.", "red"))
    elif zdal and zdal >= lok * 2:
        L.append(c("  Dominuja problemy PO STRONIE DOSTAWCY - brama LAN odpowiadala", "yellow"))
        L.append(c("  prawidlowo, a mimo to internet byl niedostepny lub wolny.", "yellow"))
        L.append(c("  To material do zgloszenia; podaj ponizsze godziny.", "dim"))
    elif lok and zdal:
        L.append(c("  Problemy po OBU stronach - najpierw wyklucz WiFi (kabel),", "yellow"))
        L.append(c("  bo lokalne zaklocenia zaburzaja tez pomiary internetu.", "yellow"))
    L.append('')

    # --- Najgorsze godziny ---
    godziny = defaultdict(int)
    for kat, wpisy in incydenty.items():
        if kat == "wlasny_transfer":    # nie zasmiecamy rozkladu wlasnymi pobraniami
            continue
        for czas, _ in wpisy:
            godziny[czas.hour] += 1
    if godziny:
        L.append(c("  Najgorsze godziny doby (bez wlasnych transferow)", "bold"))
        for h, ile in sorted(godziny.items(), key=lambda x: -x[1])[:5]:
            slupek = "█" * min(40, ile)
            L.append(f"  {h:02d}:00  {c(slupek, 'yellow')} {ile} min")
        L.append('')

    # --- Ostatnie incydenty ---
    wszystkie = sorted((cz, kat, op) for kat, w in incydenty.items() for cz, op in w)
    L.append(c("  Ostatnie incydenty", "bold"))
    for czas, kat, opis in wszystkie[-12:]:
        etykieta, kolor, _ = nazwy.get(kat, (kat, "dim", ""))
        L.append(f"  {czas:%m-%d %H:%M}  {c(f'{kat:<11}', kolor)} {c(opis, 'dim')}")
    if len(wszystkie) > 12:
        L.append(c(f"  ...oraz {len(wszystkie) - 12} wczesniejszych", "dim"))
    L.append(c("═" * 72, "dim"))
    return L


def raport(dni=7, katalog=LOG_DIR):
    print("\n".join(raport_linie(dni, katalog)))


class Klawiatura:
    """Nieblokujace czytanie pojedynczych klawiszy.

    Tryb cbreak, a nie raw - dzieki temu Ctrl+C nadal przerywa program.
    Ustawienia terminala sa bezwzglednie przywracane w __exit__, inaczej
    powloka zostalaby po wyjsciu bez echa i bez obslugi Enter.

    Gdy wejscie nie jest terminalem (potok, cron), klasa po prostu nic nie
    robi i monitor dziala jak dawniej.
    """

    def __init__(self):
        self.aktywna = False
        self.stan = None
        try:
            self.aktywna = sys.stdin.isatty()
        except (ValueError, AttributeError):
            self.aktywna = False

    def __enter__(self):
        if self.aktywna:
            try:
                import termios, tty
                self.stan = termios.tcgetattr(sys.stdin)
                tty.setcbreak(sys.stdin.fileno())
            except Exception:
                self.aktywna, self.stan = False, None
        return self

    def __exit__(self, *_):
        if self.stan is not None:
            try:
                import termios
                termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.stan)
            except Exception:
                pass

    def klawisz(self, czekaj=0.0):
        """Zwraca znak albo None. czekaj=0 -> sprawdza i wraca natychmiast."""
        if not self.aktywna:
            return None
        try:
            import select
            gotowe, _, _ = select.select([sys.stdin], [], [], czekaj)
            return sys.stdin.read(1) if gotowe else None
        except Exception:
            return None


# (klawisz, nazwa, czy tresc jest kosztowna w generowaniu)
ZAKLADKI = [
    ("1", "na żywo", False),
    ("2", "raport", True),
    ("3", "procesy", True),
    ("4", "trasa", True),
    ("5", "legenda", False),
]


def pasek_zakladek(aktywna, szer=100):
    czesci = []
    for klawisz, nazwa, _ in ZAKLADKI:
        if klawisz == aktywna:
            czesci.append(c(f" [{klawisz}] {nazwa} ", "bold"))
        else:
            czesci.append(c(f"  {klawisz}  {nazwa} ", "dim"))
    czesci.append(c("   r odswiez   q wyjscie", "dim"))
    return [c("─" * szer, "dim"), "".join(czesci)]


def rysuj(linie):
    """Przerysowuje ekran w miejscu, bez migania i bez smieci po poprzedniej ramce.

    \033[H  - kursor do lewego gornego rogu (NIE czyscimy ekranu, bo to miga)
    \033[K  - kasuj ogon KAZDEJ linii; bez tego krotsza linia zostawia resztke
              dluzszej poprzedniej (np. "DOBRE" nadpisane na "PRZECIETNE"
              zostawialo "DOBREIETNE")
    \033[J  - na koncu skasuj nadmiar linii, gdy nowa ramka jest krotsza

    Wpisy moga byc wieloliniowe (fmt_target zwraca dwie linie w jednym
    stringu), wiec najpierw je rozplaszczamy - inaczej \033[K trafiloby
    tylko na co druga linie.
    """
    plaskie = []
    for wpis in linie:
        plaskie.extend(str(wpis).split("\n"))
    print("\033[H" + "\033[K\n".join(plaskie) + "\033[K\033[J", end="", flush=True)


def zbuduj_zakladke(klucz, dni=3):
    """Tresc zakladki innej niz 'na zywo'. Generowana na zadanie i cachowana,
    bo raport czyta logi z dysku, a procesy i trasa wolaja zewnetrzne
    narzedzia trwajace kilka sekund."""
    if klucz == "2":
        return raport_linie(dni)
    if klucz == "3":
        return procesy_linie()
    if klucz == "4":
        return diagnoza_trasy(powod="zakladka")
    if klucz == "5":
        return legenda_linie()
    return []


def petla(interval, auto_diagnoza=True, loguj=True):
    print(f"Monitoring co {interval}s.")
    zakladka = "1"
    cache = {}
    kl = Klawiatura().__enter__()
    histories = nowe_historie()
    okna = {host: OknoCzasowe() for host in [GATEWAY] + [t[1] for t in TARGETS]}
    etykiety_okien = [(GATEWAY, "brama LAN")] + [(t[1], t[0].split(" (")[0]) for t in TARGETS]
    logger = Logger() if loguj else None
    przeplyw = Przeplyw()
    procesy_monitor = MonitorProcesow(limit=6).start()
    tick = 0
    zapisano = 0
    diagnoza = []           # ostatnia diagnoza, wyswietlana az do nastepnej
    ostatnia_diagnoza_ts = 0.0
    try:
        while True:
            rx, tx = przeplyw.aktualizuj()
            lines = [c(f"=== Monitor sieci - {time.strftime('%H:%M:%S')} ===", "bold"), ""]
            times, loss = ping_host(GATEWAY)
            okna[GATEWAY].dodaj(loss, times)
            if logger:
                logger.dodaj(GATEWAY, loss, times)
            lines.append(fmt_target("brama-LAN (" + GATEWAY + ")", times, loss, histories[GATEWAY]))
            lines.append("")

            powod = None
            for label, host, note in TARGETS:
                times, loss = ping_host(host)
                okna[host].dodaj(loss, times)
                if logger:
                    logger.dodaj(host, loss, times)
                # Oceniamy PRZED fmt_target, bo ono dopisuje biezacy pomiar do
                # historii - inaczej swiezy skok zawyzalby wlasna baze.
                if powod is None and host == TARGETS[0][1]:
                    powod = ocen_pogorszenie(label, times, loss, histories[host])
                lines.append(fmt_target(label, times, loss, histories[host], note))
                lines.append("")

            if logger and logger.moze_zrzucic():
                zapisano += logger.zrzuc(przeplyw.zrzuc_szczyt())

            lines.extend(podsumowanie_okien(okna, etykiety_okien))
            lines.append("")

            if przeplyw.dostepny:
                kolor_p = "yellow" if przeplyw.obciazony else "dim"
                opis_p = (f"Transfer tego Maca ({przeplyw.iface}): "
                          f"↓{rx:7.2f} Mb/s  ↑{tx:6.2f} Mb/s")
                if przeplyw.obciazony:
                    opis_p += "   ← sam wysycasz lacze, to psuje ping"
                lines.append(c(opis_p, kolor_p))

            # Rozbicie transferu na procesy - to samo, co zakladka 3, tyle ze
            # odswiezane w tle. Sam licznik interfejsu mowi ILE, ta sekcja mowi
            # KTO; przy pogorszeniu to roznica miedzy "lacze padlo" a "Spotify
            # ciagnie aktualizacje".
            mig = procesy_monitor.migawka()
            if mig:
                procesy, blad, _ = mig
                if procesy is None:
                    lines.append(c(f"Ruch wg procesu niedostepny ({blad}) - szczegoly: zakladka 3", "dim"))
                elif not procesy:
                    lines.append(c("Ruch wg procesu: zaden proces nie nadawal w ostatniej probce", "dim"))
                else:
                    lines.append("")
                    lines.extend(procesy_linie(limit=5, migawka=mig))
            lines.append(c("● dobrze   ◐ pogorszenie   ○ awaria"
                           "      objasnienie stanow: zakladka 5", "dim"))
            if logger:
                lines.append(c(f"Log: {LOG_DIR.name}/siec-{time.strftime('%Y-%m-%d')}.csv "
                               f"({zapisano} wierszy w tej sesji)   "
                               f"raport: ./monitor-siec.py raport", "dim"))
            lines.append("")

            # Gdy sami wysycamy lacze, pogorszenie jest oczekiwane i traceroute
            # nic nie wniesie - pokazalby tylko wlasne kolejki. Zamiast tego
            # mowimy wprost, co sie dzieje.
            if powod and przeplyw.obciazony:
                diagnoza = [c("── pogorszenie wyjasnione", "bold"),
                            c(f"  Twoj wlasny transfer to {rx + tx:.0f} Mb/s.", "yellow"),
                            c("  WiFi jest medium wspoldzielonym - wysycajac je wlasnym", "dim"),
                            c("  pobieraniem podnosisz ping wszystkiemu, lacznie z ta pomiarowka.", "dim"),
                            c("  To NIE jest awaria. Zmierz ponownie przy bezczynnej sieci.", "dim")]
            elif auto_diagnoza and powod and time.time() - ostatnia_diagnoza_ts > DIAGNOZA_COOLDOWN:
                rysuj(lines + [c("Wykryto pogorszenie - diagnozuje trase...", "yellow")])
                diagnoza = diagnoza_trasy(powod=powod)
                ostatnia_diagnoza_ts = time.time()

            if diagnoza:
                lines.extend(diagnoza)
                lines.append("")

            tick += 1
            zywe = lines

            # Rysowanie wybranej zakladki. Pomiary lecą dalej w tle niezaleznie
            # od tego, co jest na ekranie - logowanie nie moze sie zatrzymac
            # tylko dlatego, ze ogladasz raport.
            def narysuj():
                if zakladka == "1":
                    tresc = zywe
                else:
                    if cache.get(zakladka) is None:
                        rysuj(zywe[:2] + ["", c("  Generuje...", "yellow")])
                        cache[zakladka] = zbuduj_zakladke(zakladka)
                    tresc = cache[zakladka]
                rysuj(list(tresc) + [""] + pasek_zakladek(zakladka, szerokosc()))

            narysuj()

            # Czekanie z nasluchem klawiszy - reakcja natychmiastowa, zamiast
            # czekac do konca cyklu pomiarowego.
            koniec_czekania = time.time() + interval
            while time.time() < koniec_czekania:
                k = kl.klawisz(min(0.2, max(0.0, koniec_czekania - time.time())))
                if not k:
                    continue
                if k in ("q", "Q"):
                    raise KeyboardInterrupt
                if k in ("r", "R"):
                    cache.clear()
                    narysuj()
                elif any(k == z[0] for z in ZAKLADKI):
                    zakladka = k
                    narysuj()
    except KeyboardInterrupt:
        # Domknij biezaca minute, zeby nie zgubic ostatnich pomiarow.
        if logger:
            zapisano += logger.zrzuc(przeplyw.zrzuc_szczyt())
            print(f"\nZapisano {zapisano} wierszy do {LOG_DIR}/")
        print("Koniec.")
    finally:
        procesy_monitor.stop()
        kl.__exit__()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="petla",
                    choices=["petla", "trasa", "diagnoza", "legenda", "raport",
                             "procesy", "predkosc", "info"])
    ap.add_argument("--interval", type=float, default=2.0, help="odstep petli w sekundach")
    ap.add_argument("--once", action="store_true", help="jedno odczytanie zamiast petli")
    ap.add_argument("--bez-diagnozy", action="store_true",
                    help="nie odpalaj automatycznie traceroute przy pogorszeniu")
    ap.add_argument("--bez-logu", action="store_true",
                    help="nie zapisuj pomiarow do logs/")
    ap.add_argument("--dni", type=int, default=7,
                    help="ile dni wstecz obejmuje raport (domyslnie 7)")
    args = ap.parse_args()

    if args.cmd == "trasa":
        sprawdz_trase()
    elif args.cmd == "diagnoza":
        print("\n".join(diagnoza_trasy(powod="uruchomiona recznie")))
    elif args.cmd == "legenda":
        pokaz_legende()
    elif args.cmd == "raport":
        raport(args.dni)
    elif args.cmd == "procesy":
        pokaz_procesy()
    elif args.cmd == "predkosc":
        test_predkosci()
    elif args.cmd == "info":
        pokaz_interfejs()
    elif args.once:
        histories = nowe_historie()
        times, loss = ping_host(GATEWAY)
        print(fmt_target("brama-LAN (" + GATEWAY + ")", times, loss, histories[GATEWAY]))
        for label, host, note in TARGETS:
            times, loss = ping_host(host)
            print(fmt_target(label, times, loss, histories[host], note))
        sprawdz_trase()
    else:
        petla(args.interval, auto_diagnoza=not args.bez_diagnozy,
              loguj=not args.bez_logu)


if __name__ == "__main__":
    main()
