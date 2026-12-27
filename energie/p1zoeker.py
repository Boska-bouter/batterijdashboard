"""Zoekt een P1-dongle op het eigen netwerk en kijkt of die lokaal gegevens geeft.

Alleen leesacties: verbinden, een webpagina of bekend meetadres opvragen en luisteren.
Er worden geen wachtwoorden geprobeerd en geen instellingen gewijzigd.
"""
import html
import http.client
import json
import re
import socket
import ssl
import struct
import time
from concurrent.futures import ThreadPoolExecutor

from . import zoeker

WEBPOORTEN = (80, 8080, 81, 443)
STROOMPOORTEN = (23, 2001, 3333, 8088, 8899)  # hier geven dongles soms de ruwe metertekst door
OVERIG = (502, 1883, 6053)
MEETPADEN = (("/api", "HomeWizard"), ("/api/v1/data", "HomeWizard-meetgegevens"),
             ("/api/v2/sm/actual", "DSMR-logger"), ("/api/v1/sm/actual", "DSMR-logger"))
TELEGRAM = re.compile(rb"[01]-0:[12]\.[78]\.\d|0-0:96\.")
MEETVELD = re.compile(rb"active_power_w|total_power_import|power_delivered|energy_delivered|HWE-P1", re.I)
NAAMHINT = re.compile(r"next.?energy|\bp1\b|p1[-_ ]?(dongle|meter|reader)|dsmr|slimme.?meter|smart.?meter|fox.?ess", re.I)


def _macs():
    """Adressen die op het lokale netwerk hebben geantwoord, volgens Linux zelf."""
    uit = {}
    try:
        with open("/proc/net/arp") as f:
            for regel in f.readlines()[1:]:
                d = regel.split()
                if len(d) >= 4 and int(d[2], 16) & 2 and d[3] != "00:00:00:00:00:00":
                    uit[d[0]] = d[3].lower()
    except OSError:
        pass
    return uit


def _poort(doel, wacht=1.0):
    """Geeft (open, leeft): een geweigerde verbinding betekent dat er wel een apparaat is."""
    try:
        socket.create_connection(doel, wacht).close()
        return True, True
    except ConnectionRefusedError:
        return False, True
    except OSError:
        return False, False


def _haal(ip, poort, pad):
    ctx = None
    if poort == 443:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # apparaten thuis hebben een eigen certificaat
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    soort = http.client.HTTPSConnection if ctx else http.client.HTTPConnection
    conn = soort(ip, poort, timeout=3, **({"context": ctx} if ctx else {}))
    try:
        conn.request("GET", pad, headers={"Accept": "*/*"})
        a = conn.getresponse()
        return a.status, a.getheader("Server") or "", a.read(20000)
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def _web(ip, poort):
    uit = {"titel": "", "data": []}
    a = _haal(ip, poort, "/")
    if a is None:
        return uit
    m = re.search(rb"<title[^>]*>(.*?)</title>", a[2], re.I | re.S)
    titel = html.unescape(m.group(1).decode("utf-8", "replace")).strip() if m else ""
    uit["titel"] = " ".join((titel or a[1]).split())[:60]
    for pad, naam in MEETPADEN:
        a = _haal(ip, poort, pad)
        if a and a[0] == 200 and MEETVELD.search(a[2]):
            try:
                json.loads(a[2])
            except ValueError:
                continue
            uit["data"].append("%s op %s" % (naam, pad))
        elif a and a[0] == 403 and pad == "/api/v1/data":
            uit["data"].append("HomeWizard, lokale API staat uit")
    return uit


def _luister(ip, poort, duur=11):
    """Luister zonder iets te sturen; een slimme meter meldt zich elke 1 of 10 seconden."""
    eind, buf = time.time() + duur, b""
    try:
        with socket.create_connection((ip, poort), 2) as s:
            while time.time() < eind and len(buf) < 20000:
                s.settimeout(max(0.1, eind - time.time()))
                deel = s.recv(4096)
                if not deel:
                    break
                buf += deel
                if TELEGRAM.search(buf):
                    return "P1-telegram op poort %d" % poort
    except OSError:
        pass
    return None


def _dnsnaam(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return ""


def _lees_naam(b, i, diep=0):
    delen = []
    while i < len(b) and b[i]:
        if b[i] & 0xC0 == 0xC0:
            if diep > 10 or i + 1 >= len(b):
                raise ValueError
            delen.append(_lees_naam(b, (b[i] & 0x3F) << 8 | b[i + 1], diep + 1)[0])
            return ".".join(delen), i + 2
        delen.append(b[i + 1:i + 1 + b[i]].decode("utf-8", "replace"))
        i += 1 + b[i]
    return ".".join(delen), i + 1


def _mdns_namen(b):
    """Namen en diensten uit één mDNS-antwoord."""
    vragen, rest = struct.unpack(">H", b[4:6])[0], sum(struct.unpack(">3H", b[6:12]))
    i, namen = 12, []
    for _ in range(vragen):
        i = _lees_naam(b, i)[1] + 4
    for _ in range(rest):
        naam, i = _lees_naam(b, i)
        soort, _, _, lengte = struct.unpack(">HHIH", b[i:i + 10])
        i += 10
        if soort == 12:
            namen.append(_lees_naam(b, i)[0])
        elif soort in (1, 33):
            namen.append(naam)
        i += lengte
    return namen


def _mdns(duur=3):
    """Vraag apparaten zich te melden via Bonjour/mDNS. Geeft {ip: {namen}}."""
    uit = {}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
            for naam in ("_services._dns-sd._udp.local", "_http._tcp.local", "_hwenergy._tcp.local",
                         "_homewizard._tcp.local"):
                q = b"".join(bytes([len(d)]) + d.encode() for d in naam.split(".")) + b"\0"
                s.sendto(struct.pack(">6H", 0, 0, 1, 0, 0, 0) + q + struct.pack(">HH", 12, 0x8001), ("224.0.0.251", 5353))
            eind = time.time() + duur
            while time.time() < eind:
                s.settimeout(max(0.05, eind - time.time()))
                b, (ip, _) = s.recvfrom(9000)
                try:
                    uit.setdefault(ip, set()).update(_mdns_namen(b))
                except (ValueError, struct.error, IndexError):
                    pass
    except OSError:
        pass
    return uit


def _mooie_naam(dns, mdns):
    if dns and not re.match(r"^[\d.-]+$", dns):
        return dns
    kort = [n for n in mdns if not n.startswith("_")]
    return min(kort, key=len) if kort else ""


def onderzoek(adressen, web=WEBPOORTEN, stroom=STROOMPOORTEN, batterij_ip=""):
    """Zoek levende apparaten tussen de adressen en beschrijf elk apparaat."""
    with ThreadPoolExecutor(96) as pool:
        mdns = pool.submit(_mdns)
        levend = {ip for ip, (_, leeft) in zip(adressen, pool.map(lambda ip: _poort((ip, web[0]), 1.5), adressen)) if leeft}
        macs = _macs()
        levend = sorted(levend | (set(macs) & set(adressen)), key=lambda ip: tuple(map(int, ip.split("."))))
        doelen = [(ip, p) for ip in levend for p in web + stroom + OVERIG]
        poorten = {ip: [] for ip in levend}
        for (ip, p), (is_open, _) in zip(doelen, pool.map(_poort, doelen)):
            if is_open:
                poorten[ip].append(p)
        namen = {ip: pool.submit(_dnsnaam, ip) for ip in levend}
        webs = {(ip, p): pool.submit(_web, ip, p) for ip in levend for p in poorten[ip] if p in web}
        stromen = {(ip, p): pool.submit(_luister, ip, p) for ip in levend for p in poorten[ip] if p in stroom}
        bonjour = mdns.result()
        uit = []
        for ip in levend:
            w = [webs[k].result() for k in webs if k[0] == ip]
            data = [d for x in w for d in x["data"]] + [r for k, f in stromen.items() if k[0] == ip for r in [f.result()] if r]
            bon = bonjour.get(ip, set())
            naam = _mooie_naam(namen[ip].result(), bon)
            titel = next((x["titel"] for x in w if x["titel"]), "")
            if ip == batterij_ip:
                kans, reden = "overig", "Je batterij"
            elif data:
                kans, reden = "gevonden", "; ".join(sorted(set(data)))
            elif NAAMHINT.search(" ".join([naam, titel] + sorted(bon))):
                kans, reden = "mogelijk", "Naam past bij een meter"
            else:
                kans, reden = "overig", ""
            uit.append({"ip": ip, "naam": naam[:60], "mac": macs.get(ip, ""), "poorten": poorten[ip],
                        "webpagina": titel, "kans": kans, "reden": reden,
                        "homewizard": any(d.startswith("HomeWizard") for d in data)})
    volgorde = ("gevonden", "mogelijk", "overig")
    return sorted(uit, key=lambda a: volgorde.index(a["kans"]))


def zoek(batterij_ip=""):
    with zoeker.eenmalig():
        netten = zoeker.netwerken()
        eigen = {adres for adres, _ in zoeker.interfaces()}
        adressen = [str(ip) for net in netten for ip in net.hosts() if str(ip) not in eigen]
        return {"netwerken": [str(n) for n in netten], "apparaten": onderzoek(adressen, batterij_ip=batterij_ip)}
