"""Zoekt de batterij en de SolarEdge-omvormer op het eigen netwerk.

Per adres wordt alleen geprobeerd of de Modbus-poort (502, bij SolarEdge ook 1502) opengaat. Apparaten die
antwoorden krijgen één leesvraag naar model en serienummer. Er wordt niets geschreven.
"""
import fcntl
import ipaddress
import socket
import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from . import batterij, zon

WACHTTIJD = 1.5
TEGELIJK = 48
MAX_ADRESSEN = 1024
OVERSLAAN = ("lo", "docker", "br-", "veth", "tun", "tap", "wg", "ppp", "sit", "tailscale")
_slot = threading.Lock()


class ZoekFout(Exception):
    pass


def interfaces():
    """Geeft (eigen adres, netmasker) van elke netwerkaansluiting van de NAS."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, naam in socket.if_nameindex():
            if naam.startswith(OVERSLAAN):
                continue
            vraag = struct.pack("256s", naam.encode()[:15])
            try:
                adres = fcntl.ioctl(s.fileno(), 0x8915, vraag)[20:24]  # SIOCGIFADDR
                masker = fcntl.ioctl(s.fileno(), 0x891B, vraag)[20:24]  # SIOCGIFNETMASK
            except OSError:  # aansluiting zonder IPv4-adres
                continue
            yield socket.inet_ntoa(adres), socket.inet_ntoa(masker)


def bereik(aansluitingen=None):
    """De te doorzoeken netwerken: alleen privé-adressen, en nooit meer dan MAX_ADRESSEN per netwerk."""
    netten = []
    for adres, masker in (interfaces() if aansluitingen is None else aansluitingen):
        ip, net = ipaddress.IPv4Address(adres), ipaddress.IPv4Network((adres, masker), strict=False)
        if not ip.is_private or ip.is_loopback or ip.is_link_local:
            continue
        if net.num_addresses > MAX_ADRESSEN:
            net = ipaddress.IPv4Network((adres, 24), strict=False)
        if net not in netten:
            netten.append(net)
    return netten


def _open(ip, poort):
    try:
        socket.create_connection((ip, poort), WACHTTIJD).close()
        return ip
    except OSError:
        return None


def _herken(ip, poort):
    try:
        info = batterij.lees_identiteit(ip, poort)
    except batterij.BatterijFout:
        info = {}
    return {"ip": ip, "model": info.get("model", ""), "serienummer": info.get("serienummer", ""),
            "herkend": info.get("model", "").upper().startswith("MQ2200")}


def zoek_adressen(adressen, poort=502):
    with ThreadPoolExecutor(TEGELIJK) as pool:
        gevonden = [ip for ip in pool.map(lambda ip: _open(ip, poort), adressen) if ip]
        if not gevonden:  # wifi-apparaten missen de eerste poging soms
            gevonden = [ip for ip in pool.map(lambda ip: _open(ip, poort), adressen) if ip]
        return sorted(pool.map(lambda ip: _herken(ip, poort), gevonden), key=lambda a: not a["herkend"])


def _herken_zon(ip, poort):
    try:
        info = zon.zoek_poort(ip, poorten=(poort,))[1]
    except zon.ZonFout:
        info = {}
    return {"ip": ip, "poort": poort, "model": info.get("model", ""), "serienummer": info.get("serienummer", ""), "herkend": bool(info)}


def zoek_zon_adressen(adressen, poorten=zon.POORTEN):
    """Per adres hooguit één omvormer. Een stil apparaat telt alleen mee op poort 1502, de poort van SolarEdge."""
    uit = {}
    with ThreadPoolExecutor(TEGELIJK) as pool:
        for poort in poorten:
            over = [ip for ip in adressen if not uit.get(ip, {}).get("herkend")]
            openen = {ip for _ in range(2) for ip in pool.map(lambda ip: _open(ip, poort), over) if ip}
            for a in pool.map(lambda ip: _herken_zon(ip, poort), sorted(openen)):
                if a["herkend"] or (poort == poorten[0] and a["ip"] not in uit):
                    uit[a["ip"]] = a
    return sorted(uit.values(), key=lambda a: not a["herkend"])


@contextmanager
def eenmalig():
    if not _slot.acquire(blocking=False):
        raise ZoekFout("Er wordt al gezocht. Wacht even.")
    try:
        yield
    finally:
        _slot.release()


def netwerken():
    netten = bereik()
    if not netten:
        raise ZoekFout("De NAS heeft geen adres op een thuisnetwerk gevonden.")
    return netten


def zoek(poort=502):
    with eenmalig():
        netten = netwerken()
        adressen = [str(ip) for net in netten for ip in net.hosts()]
        return {"netwerken": [str(n) for n in netten], "apparaten": zoek_adressen(adressen, poort)}


def zoek_zon(overslaan=()):
    with eenmalig():
        netten = netwerken()
        adressen = [str(ip) for net in netten for ip in net.hosts() if str(ip) not in overslaan]
        return {"netwerken": [str(n) for n in netten], "apparaten": zoek_zon_adressen(adressen)}
