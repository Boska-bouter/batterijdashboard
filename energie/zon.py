"""SolarEdge-omvormer via Modbus TCP, volgens de technische notitie 'SunSpec Implementation' van SolarEdge.

Ook hier alleen functiecode 3 (registers lezen): de app kan de omvormer niet instellen.
De omvormer staat maar één verbinding tegelijk toe. Daarom wordt elke meting kort
geopend en meteen weer gesloten.
"""
import time

from .batterij import BatterijFout, RegisterFout, Verbinding, _s16, _tekst, _u32

POORTEN = (1502, 502)  # 1502 op modellen met SetApp, 502 op modellen met een schermpje
STATUS = {1: "Uit", 2: "Slaapstand", 3: "Start op", 4: "Levert stroom", 5: "Levert begrensd",
          6: "Schakelt uit", 7: "Storing", 8: "Stand-by"}
SUNSPEC = (0x5375, 0x6E53)  # 'SunS'


class ZonFout(BatterijFout):
    pass


def _verbind(ip, poort, unit):
    return Verbinding(ip, poort, unit, naam="omvormer")


def _waarde(ruw, schaal):
    """Pas de SunSpec-schaalfactor toe; 0x8000 en 0xFFFF betekenen 'niet beschikbaar'."""
    schaal = _s16(schaal)
    return None if ruw is None or not -10 <= schaal <= 10 else round(ruw * 10.0 ** schaal, 4)


def _getal(w):
    return None if w == 0x8000 else _s16(w)


def lees_identiteit(ip, poort, unit=1):
    with _verbind(ip, poort, unit) as v:
        try:
            w = v.lees(40000, 69)
            if tuple(w[:2]) != SUNSPEC:
                raise ZonFout("Dit apparaat is geen SolarEdge-omvormer.")
            soort = v.lees(40069, 1)[0]
        except RegisterFout:
            raise ZonFout("Dit apparaat is geen SolarEdge-omvormer.")
    info = {"merk": _tekst(w[4:20]), "model": _tekst(w[20:36]), "firmware": _tekst(w[44:52]), "serienummer": _tekst(w[52:68])}
    if "solaredge" not in info["merk"].lower() or soort not in (101, 102, 103):
        raise ZonFout("Dit apparaat is geen SolarEdge-omvormer.")
    return info


def zoek_poort(ip, unit=1, poorten=POORTEN, pogingen=3, pauze=1.5):
    """Geeft (poort, identiteit). Probeert het vaker, want de omvormer laat maar één verbinding toe."""
    fout = None
    for poging in range(pogingen):
        for poort in poorten:
            try:
                return poort, lees_identiteit(ip, poort, unit)
            except ZonFout:
                raise
            except BatterijFout as e:
                fout = fout or e
        if poging < pogingen - 1:
            time.sleep(pauze)
    raise ZonFout("De omvormer op %s antwoordt niet. Staat Modbus TCP aan? De omvormer kan ook maar met één "
                  "programma tegelijk praten. (%s)" % (ip, fout))


def lees(ip, poort=1502, unit=1):
    with _verbind(ip, poort, unit) as v:
        w = v.lees(40069, 40)
    if w[0] not in (101, 102, 103):
        raise ZonFout("Onbegrijpelijk antwoord van de omvormer")
    status = w[38]
    vermogen = _waarde(_getal(w[14]), w[15])
    if vermogen is None:
        if status not in (1, 2):
            raise ZonFout("De omvormer geeft nu geen vermogen door")
        vermogen = 0
    # Een teller van 0 komt voor tijdens het opstarten en zou later een enorme sprong geven.
    teller = _waarde(_u32(w, 24) or None, w[26])
    temperatuur = _waarde(_getal(w[34]), w[37])
    return {"vermogen_w": max(0, round(vermogen)), "opwek_kwh": None if teller is None else round(teller / 1000.0, 3),
            "temperatuur": temperatuur if temperatuur and -40 <= temperatuur <= 120 else None,
            "status": STATUS.get(status), "storing": status == 7}
