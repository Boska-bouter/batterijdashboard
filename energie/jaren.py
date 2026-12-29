"""Rekent het verbruik van energierekeningen om naar kalenderjaren.

Een rekening loopt zelden van januari tot januari. Het totaal van een rekening blijft altijd precies gelijk; alleen de
verdeling over de dagen is een schatting, die rekening houdt met zomer en winter. Vanaf de dag dat de meterstanden
bekend zijn tellen die zelf, ook als een rekening over die dagen heen loopt.
"""
import math
from datetime import date, timedelta

SOORTEN = ("afname", "levering", "gas")
# Aandeel van elke maand in de jaaropbrengst van zonnepanelen in Nederland, ongeveer in procenten.
ZON = (3, 5, 8, 12, 13, 13, 13, 11, 9, 6, 3, 2)
DAGEN = (31, 28.25, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
KIER = 2            # zoveel dagen mag er tussen twee rekeningen zitten; de ene leverancier noemt 31-1, de andere 1-2
MAX_AFGELEID = 92   # hooguit zoveel dagen vóór de eerste rekening leidt de app af uit andere jaren
DAG = timedelta(days=1)


def _gewicht(dag):
    """Hoe zwaar een dag telt voor afname, teruglevering en gas; gemiddeld over een jaar ongeveer 1."""
    zon = ZON[dag.month - 1] / sum(ZON) * 365.25 / DAGEN[dag.month - 1]
    return (1 - 0.55 * (zon - 1),        # in de winter komt er meer van het net
            max(0.01, zon - 0.31),       # het huis gebruikt eerst zelf, dus in de winter blijft er bijna niets over
            1 + 0.25 * math.cos(2 * math.pi * (dag.timetuple().tm_yday - 15) / 365.25))


def _dagen(van, tot):
    while van < tot:
        yield van
        van += DAG


def _min(a, b):
    return None if a is None or b is None else max(0, a - b)


def _stukken(rekeningen, sinds, stand):
    """[(van, tot, waarden)] zonder overlap: het deel dat de meters zelf hebben geteld gaat van de rekening af."""
    uit = []
    rekeningen = sorted(rekeningen, key=lambda r: r["van"])
    for i, r in enumerate(rekeningen):
        van, tot, waarden = date.fromisoformat(r["van"]), date.fromisoformat(r["tot"]), [r[s] for s in SOORTEN]
        if sinds and van >= sinds:
            continue
        if sinds and tot > sinds:
            waarden, tot = [_min(w, m) for w, m in zip(waarden, stand(tot))], sinds
        volgende = date.fromisoformat(rekeningen[i + 1]["van"]) if i + 1 < len(rekeningen) else sinds
        if volgende and timedelta(0) < volgende - tot <= KIER * DAG:
            tot = volgende
        uit.append((van, tot, waarden))
    return uit


def overzicht(rekeningen, sinds, stand, vandaag):
    """Kalenderjaren en de regels voor de tabel.

    sinds: dag vanaf wanneer de meterstanden tellen, of None als die niet meetellen.
    stand(datum): [afname, teruglevering, gas] van sinds tot het begin van die dag, voor vandaag de stand van nu; None waar die ontbreekt.
    """
    stukken = _stukken(rekeningen, sinds, stand)
    per_dag = {}
    for van, tot, waarden in stukken:
        gewichten = {d: _gewicht(d) for d in _dagen(van, tot)}
        som = [sum(g[i] for g in gewichten.values()) for i in range(3)]
        for d, g in gewichten.items():
            per_dag[d] = [None if w is None else w * g[i] / som[i] for i, w in enumerate(waarden)]
    begin = stukken[0][0] if stukken else sinds
    jaren = [_jaar(j, stukken, per_dag, begin, sinds, stand, vandaag) for j in range(begin.year, vandaag.year + 1)] if begin else []
    return {"jaren": jaren, "rijen": _rijen(rekeningen, stukken, sinds, stand, vandaag),
            "sinds": sinds.isoformat() if sinds else None}


def _jaar(jaar, stukken, per_dag, begin, sinds, stand, vandaag):
    van, eind = date(jaar, 1, 1), date(jaar + 1, 1, 1)
    tot = min(eind, vandaag)
    som, uit = [0, 0, 0], {"jaar": jaar, "waarden": None, "tot_nu": jaar == vandaag.year, "geschat": False, "afgeleid": None, "wacht": None}

    def erbij(waarden):
        for i, w in enumerate(waarden):
            som[i] = None if som[i] is None or w is None else som[i] + w

    afgeleid, bronnen = [], set()
    for d in _dagen(van, min(tot, sinds) if sinds else tot):
        waarden = per_dag.get(d)
        if waarden is None and d < begin:
            elders = [e for e in per_dag if (e.month, e.day) == (d.month, d.day)] if len(afgeleid) < MAX_AFGELEID else []
            if elders:
                lijsten = [[per_dag[e][i] for e in elders if per_dag[e][i] is not None] for i in range(3)]
                waarden = [sum(x) / len(x) if x else None for x in lijsten]
                afgeleid.append(d)
                bronnen.update(e.year for e in elders)
        if waarden is None:  # een gat; dat is niet hetzelfde als niets verbruikt
            laatste = max(t for _, t, _ in stukken) if stukken else None
            uit["wacht"] = _jaar_later(laatste).isoformat() if laatste and d >= laatste else ""
            return uit
        erbij(waarden)
    if sinds and tot >= sinds:
        begin_stand = [0, 0, 0] if sinds >= van else stand(van)
        erbij([_min(a, b) for a, b in zip(stand(tot), begin_stand)])
    uit["geschat"] = bool(afgeleid) or any(a < eind and b > van and not (a >= van and b <= eind) for a, b, _ in stukken)
    if afgeleid:
        uit["afgeleid"] = {"van": afgeleid[0].isoformat(), "tot": (afgeleid[-1] + DAG).isoformat(), "jaren": sorted(bronnen)}
    uit["waarden"] = [None if w is None else round(w, -1 if uit["geschat"] and i < 2 else 0) for i, w in enumerate(som)]
    return uit


def _jaar_later(d):
    return date(d.year + 1, d.month, min(d.day, 28) if d.month == 2 else d.day)


def _rijen(rekeningen, stukken, sinds, stand, vandaag):
    """De rekeningen zoals ze zijn ingevuld, met de gaten ertussen en de meterstanden."""
    def rij(soort, van, tot, waarden):
        return {"soort": soort, "van": van.isoformat(), "tot": tot.isoformat(), "dagen": (tot - van).days, "waarden": waarden}
    uit = [rij("rekening", date.fromisoformat(r["van"]), date.fromisoformat(r["tot"]), [r[s] for s in SOORTEN]) for r in rekeningen]
    randen = [(van, tot) for van, tot, _ in stukken] + ([(sinds, vandaag)] if sinds else [])
    uit += [rij("gat", a[1], b[0], [None] * 3) for a, b in zip(randen, randen[1:]) if b[0] > a[1]]
    uit.sort(key=lambda r: r["van"])
    return uit + ([rij("meters", sinds, vandaag, stand(vandaag))] if sinds else [])
