"""FoxESS MQ2200-M-AC (NextEnergy plug-in batterij) via Modbus TCP.

Dit bestand kent alleen functiecode 3 (registers lezen). De app kan de batterij
dus niet aansturen. Registers: FoxESS Modbus Protocol V1.05 en
github.com/wimb0/home-assistant-nextenergy-battery-modbus (MIT, zie LICENTIES-DERDEN.md).
"""
import socket
import struct

TIMEOUT = 5
HUISKANT = (39248, 39134)  # vermogen van de omvormer op fase R en in totaal, in watt

WERKMODUS = {1: "Eigen verbruik", 2: "Voorrang teruglevering", 3: "Back-up", 4: "Pieken afvlakken",
             5: "Energiecentrale", 6: "Geforceerd laden", 7: "Geforceerd ontladen"}
ALARMEN = (
    {0: "Ingangsspanning te hoog", 1: "DC-vlamboog", 2: "String omgekeerd aangesloten", 7: "Netspanning weggevallen",
     8: "Afwijkende netspanning", 11: "Afwijkende netfrequentie", 14: "Te hoge uitgangsstroom",
     15: "Te veel gelijkstroom in de uitgang"},
    {0: "Afwijkende lekstroom", 1: "Aardingsprobleem", 2: "Te lage isolatieweerstand", 3: "Temperatuur te hoog",
     9: "Probleem met de energieopslag", 10: "Eilandbedrijf", 14: "Overbelasting zonder net"},
    {3: "Ventilatorprobleem", 4: "Batterij omgekeerd aangesloten", 9: "Verbinding met de meter weg",
     10: "Verbinding met het BMS weg"},
)


class BatterijFout(Exception):
    pass


class RegisterFout(BatterijFout):
    """De batterij antwoordt, maar kent dit registerblok niet."""


class Verbinding:
    def __init__(self, ip, poort=502, unit=1, naam="batterij"):
        self.unit, self.volgnr, self.naam = unit, 0, naam
        try:
            self.sock = socket.create_connection((ip, poort), TIMEOUT)
        except OSError as e:
            raise BatterijFout("%s niet bereikbaar op %s:%s (%s)" % (naam.capitalize(), ip, poort, e))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.sock.close()

    def _ontvang(self, n):
        buf = b""
        while len(buf) < n:
            deel = self.sock.recv(n - len(buf))
            if not deel:
                raise BatterijFout("De %s verbrak de verbinding" % self.naam)
            buf += deel
        return buf

    def lees(self, adres, aantal):
        """Lees registers; geeft een lijst met 16-bits woorden."""
        self.volgnr = (self.volgnr + 1) & 0xFFFF
        try:
            self.sock.sendall(struct.pack(">HHHBBHH", self.volgnr, 0, 6, self.unit, 3, adres, aantal))
            volgnr, _, lengte, _ = struct.unpack(">HHHB", self._ontvang(7))
            if not 3 <= lengte <= 260:
                raise BatterijFout("Onbegrijpelijk antwoord van de %s" % self.naam)
            pdu = self._ontvang(lengte - 1)
        except OSError as e:
            raise BatterijFout("Geen antwoord van de %s (%s)" % (self.naam, e))
        if volgnr != self.volgnr:
            raise BatterijFout("Antwoord van de %s hoort bij een ander verzoek" % self.naam)
        if pdu[0] == 0x83:
            raise RegisterFout("Register %d niet beschikbaar (code %d)" % (adres, pdu[1]))
        if pdu[0] != 3 or pdu[1] != aantal * 2 or len(pdu) != 2 + aantal * 2:
            raise BatterijFout("Onvolledig antwoord voor register %d" % adres)
        return list(struct.unpack(">%dH" % aantal, pdu[2:]))


def _s16(w):
    return w - 0x10000 if w & 0x8000 else w


def _u32(w, i):
    return (w[i] << 16) | w[i + 1]


def _s32(w, i):
    v = _u32(w, i)
    return v - 0x100000000 if v & 0x80000000 else v


def _tekst(w):
    ruw = struct.pack(">%dH" % len(w), *w)
    return ruw.split(b"\0")[0].decode("ascii", "replace").strip()


def _versie(w):
    return "%d.%d.%d" % ((w >> 8) & 15, (w >> 4) & 15, w & 15)


def lees_identiteit(ip, poort=502):
    with Verbinding(ip, poort) as v:
        w = v.lees(30000, 32)
        info = {"model": _tekst(w[:16]), "serienummer": _tekst(w[16:])}
        try:
            info["bms_versie"] = _versie(v.lees(37003, 1)[0])
            info["modules"] = v.lees(37032, 1)[0]
        except RegisterFout:
            pass
        return info


def proef_huiskant(ip, poort, watt):
    """Het register met het vermogen aan de kant van het huis, of None. Niet elk model vult het; het moet lijken op het celvermogen.

    Elk register krijgt een eigen verbinding, want sommige apparaten zwijgen bij een onbekend register.
    """
    for adres in HUISKANT:
        try:
            with Verbinding(ip, poort) as v:
                if 0.7 * abs(watt) <= abs(_s32(v.lees(adres, 2), 0)) <= 1.3 * abs(watt):
                    return adres
        except BatterijFout:
            pass
    return None


def lees(ip, poort=502, huiskant=None):
    """Lees de actuele waarden. 'vermogen_ruw' heeft nog het teken van de batterij zelf.

    huiskant: register uit proef_huiskant. Het vermogen daar komt zonder teken in 'huiskant_ruw', of False als dat mislukt."""
    with Verbinding(ip, poort) as v:
        # Verplicht: zonder deze blokken is er niets zinnigs te tonen.
        w = v.lees(39225, 14)
        uit = {"vermogen_ruw": _s32(w, 12)}
        w = v.lees(39605, 28)
        uit["geladen_kwh"] = _u32(w, 0) / 100.0
        uit["ontladen_kwh"] = _u32(w, 4) / 100.0
        # Tellers van de meter die de batterij volgt, niet de meterstanden zelf.
        uit["net_levering_kwh"] = _u32(w, 8) / 100.0
        uit["net_afname_kwh"] = _u32(w, 12) / 100.0
        uit["soc"] = v.lees(39423, 1)[0]
        # Aanvullend: oudere firmware kent mogelijk niet alles.
        for blok in (_bms, _omvormer, _modus, _net):
            try:
                uit.update(blok(v))
            except RegisterFout:
                pass
        if huiskant:
            try:  # als laatste, dan gaat er bij een fout niets anders verloren
                uit["huiskant_ruw"] = abs(_s32(v.lees(huiskant, 2), 0))
            except BatterijFout:
                uit["huiskant_ruw"] = False
        return uit


def _bms(v):
    w = v.lees(37609, 25)
    # Register 37632 heet 'Remain Energy', maar bevat bij nieuwere BMS-firmware de totale
    # bruikbare capaciteit.
    soc, capaciteit = w[3], w[23] / 100.0
    return {"temperatuur": _s16(w[2]) / 10.0, "conditie": w[15], "capaciteit_kwh": capaciteit,
            "resterend_kwh": round(capaciteit * soc / 100.0, 2)}


def _omvormer(v):
    w = v.lees(39063, 7)
    storingen = [tekst for woord, tabel in zip(w[4:7], ALARMEN) for bit, tekst in sorted(tabel.items())
                 if woord >> bit & 1]
    # Onbekende bits niet verzwijgen
    for nr, (woord, tabel) in enumerate(zip(w[4:7], ALARMEN), 1):
        rest = [b for b in range(16) if woord >> b & 1 and b not in tabel]
        storingen += ["Onbekende melding %d.%d" % (nr, b) for b in rest]
    status = "Storing" if w[0] >> 6 & 1 else "In bedrijf" if w[0] >> 2 & 1 else "Stand-by" if w[0] & 1 else None
    return {"status": status, "storingen": storingen}


def _net(v):
    """Het netvermogen dat de batterij van haar eigen meter (de P1-dongle) krijgt."""
    verbonden = v.lees(38801, 15)[0] == 1
    net = _s32(v.lees(39168, 2), 0)
    return {"net_ruw": net} if verbonden or net else {}


def _modus(v):
    return {"werkmodus": WERKMODUS.get(v.lees(49203, 1)[0])}


# --- details, alleen gelezen als iemand de pagina Batterijdetails opent -------

def _binnen(waarde, laag, hoog):
    """None voor waarden die niet kunnen kloppen, zoals 0 of 65535 bij een leeg register."""
    return waarde if laag <= waarde <= hoog else None


def _d_cellen(v):
    w = v.lees(37609, 25)
    return {"temperatuur_max": _binnen(_s16(w[8]) / 10.0, -40, 100), "temperatuur_min": _binnen(_s16(w[9]) / 10.0, -40, 100),
            "cel_max_mv": _binnen(w[10], 1500, 4500), "cel_min_mv": _binnen(w[11], 1500, 4500),
            "soc": _binnen(w[3], 0, 100), "conditie": _binnen(w[15], 1, 100), "capaciteit_kwh": _binnen(w[23] / 100.0, 0.5, 100)}


def _d_ontwerp(v):
    return {"ontwerp_kwh": _binnen(v.lees(37635, 1)[0] / 100.0, 0.5, 100)}


def _d_tellers(v):
    w = v.lees(39605, 28)
    return {"geladen_kwh": _u32(w, 0) / 100.0, "ontladen_kwh": _u32(w, 4) / 100.0,
            "net_levering_kwh": _u32(w, 8) / 100.0, "net_afname_kwh": _u32(w, 12) / 100.0}


def _d_spanning_meter(v):
    w = v.lees(38801, 15)
    return {"spanning_meter": [_binnen(_s32(w, i) / 10.0, 100, 300) for i in (1, 3, 5)]}


def _d_spanning(v):
    return {"spanning_batterij": _binnen(v.lees(39123, 1)[0] / 10.0, 100, 300)}


def _d_modules(v):
    return {"modules": _binnen(v.lees(37032, 1)[0], 1, 32)}  # 0 is volgens het protocol ongeldig


def _d_versie(v):
    return {"bms_versie": _versie(v.lees(37003, 1)[0])}


def lees_details(ip, poort=502):
    """Lees elk blok apart; wat de batterij niet doorgeeft ontbreekt gewoon in het antwoord."""
    uit, gemist, v = {}, 0, Verbinding(ip, poort)
    try:
        for blok in (_d_tellers, _d_cellen, _d_ontwerp, _d_spanning_meter, _d_spanning, _d_modules, _d_versie):
            try:
                uit.update(blok(v))
            except RegisterFout:
                continue
            except BatterijFout:
                # Sommige apparaten zwijgen bij een onbekend register. Begin dan een schone verbinding.
                gemist += 1
                if gemist == 3 or not uit:
                    raise
                v.sock.close()
                v = Verbinding(ip, poort)
    finally:
        v.sock.close()
    return {k: w for k, w in uit.items() if w is not None}


def samenvatting(d):
    """Voeg afgeleide cijfers toe: rendement, cycli, slijtage en spreiding tussen cellen."""
    d = dict(d)
    cap = d.get("capaciteit_kwh")
    laden, ontladen = d.get("geladen_kwh"), d.get("ontladen_kwh")
    if cap and laden is not None and ontladen is not None:
        d["cycli"] = round(ontladen / cap)
        # Wat nu nog in de batterij zit vertekent het rendement. Pas na tien volle
        # ladingen is die fout hooguit ongeveer tien procentpunt; corrigeer er ook voor.
        d["rendement_vanaf_kwh"] = round(10 * cap)
        if laden >= 10 * cap:
            over = cap * d.get("soc", 0) / 100.0
            d["rendement"] = _binnen(round((ontladen + over) / laden * 100), 1, 100)
    if cap and d.get("ontwerp_kwh"):
        d["capaciteit_pct"] = _binnen(round(cap / d["ontwerp_kwh"] * 100), 20, 110)
    if d.get("cel_max_mv") and d.get("cel_min_mv"):
        d["cel_verschil_mv"] = d["cel_max_mv"] - d["cel_min_mv"]
    if d.get("temperatuur_max") is not None and d.get("temperatuur_min") is not None:
        d["temperatuur_verschil"] = round(d["temperatuur_max"] - d["temperatuur_min"], 1)
    fasen = [s for s in d.pop("spanning_meter", []) if s is not None]
    d["spanning"] = fasen or [s for s in [d.pop("spanning_batterij", None)] if s is not None]
    d.pop("spanning_batterij", None)
    return d
