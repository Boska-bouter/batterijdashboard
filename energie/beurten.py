"""Zoekt in het huisverbruik van een nacht naar beurten van de vaatwasser en de wasmachine.

Allebei verwarmen ze eerst een tijd water met ongeveer 2000 W en draaien daarna nog zeker een half uur door met
een klein vermogen. Juist dat doordraaien ontbreekt bij een fornuis of waterkoker.
"""
import re
from datetime import datetime, time, timedelta

BEGIN, EIND = time(23), time(8)
HEET = (1100, 4800)  # watt boven het nachtverbruik
DRAAIT = 25          # watt boven het nachtverbruik, bijna een half uur lang; een koelkast slaat tussendoor af
LAAT = time(5, 30)   # wat later begint kan ook iets anders zijn: eerst vragen
GENOEG = 0.9         # deel van de minuten dat minstens gemeten moet zijn


def soort_van(naam):
    naam = naam.lower()
    return "vaat" if re.search(r"vaat|afwas", naam) else "was" if "was" in naam else None


def nacht(dag):
    """(begin, eind) van de nacht die op deze datum eindigt."""
    return (int(datetime.combine(dag - timedelta(days=1), BEGIN).timestamp()), int(datetime.combine(dag, EIND).timestamp()))


def in_nacht(van, tot):
    """Of een tijdvenster ("HH:MM") helemaal in de nacht valt (True), er helemaal buiten (False), of er half in (None)."""
    a, b = (((int(t[:2]) + 1) * 60 + int(t[3:])) % 1440 for t in (van, tot))  # minuten na 23:00
    b = b or 1440
    return True if a < b <= 540 else False if 540 <= a < b else None


def nacht_van(ts):
    """De datum waarop de nacht van dit moment eindigt."""
    d = datetime.fromtimestamp(ts)
    return d.date() + timedelta(days=d.time() >= BEGIN)


def _mid(lijst):
    return sorted(lijst)[len(lijst) // 2]


def _blokken(x, basis):
    """[[eerste, laatste + 1]] waarin zwaar wordt verwarmd; een hapering van hooguit twee minuten telt niet als einde."""
    uit = []
    for m, w in enumerate(x):
        if w > basis + HEET[0]:
            if uit and m - uit[-1][1] <= 2:
                uit[-1][1] = m + 1
            else:
                uit.append([m, m + 1])
    return uit


def zoek(watt, van, tot, negeer=()):
    """watt: {begin van de minuut: huisverbruik}. negeer: [(begin, eind)] waarin iets anders vaak veel stroom gebruikt.

    Geeft None als er te weinig is gemeten, en anders [{"van", "tot", "kwh", "blokken", "uren", "laat"}].
    blokken: [[minuten na het begin, aantal minuten, watt]] van het verwarmen; uren: {begin van het uur: kWh}.
    """
    tijden = list(range(van, tot, 60))
    if sum(t in watt for t in tijden) < GENOEG * len(tijden):
        return None
    x, vorige = [], _mid(list(watt.values()))
    for t in tijden:
        vorige = watt.get(t, vorige)
        x.append(vorige)
    basis = sorted(x)[len(x) * 15 // 100]
    heet, anders = [], []
    for a, b in _blokken(x, basis):
        w = [v - basis for v in (x[a + 1:b - 1] if b - a > 3 else x[a:b])]
        sprongen = sum(abs(p - q) > 0.25 * _mid(w) for p, q in zip(w, w[1:]))
        genegeerd = any(p <= tijden[a] < q for p, q in negeer)
        (anders if b - a < 5 or _mid(w) > HEET[1] or sprongen > 0.15 * len(w) or genegeerd else heet).append((a, b, _mid(w)))
    if not heet:
        return []
    # Het gewone nachtverbruik, met de koelkast gemiddeld erin, uit de tijd dat er zeker niets draait.
    vrij = [m for m in range(len(x)) if not any(a - 20 <= m < b + 170 for a, b, _ in heet) and x[m] < basis + 300]
    if len(vrij) >= 60:  # de middelste van alle uren, zodat lampen in de avond en de ochtend niet meedoen
        stil = _mid([sum(x[m] for m in vrij[i:i + 60]) / 60 for i in range(0, len(vrij) - 59, 5)])
    else:
        stil = sum(sorted(x)[:len(x) * 2 // 5]) / (len(x) * 2 // 5)
    for a, b, _ in anders:
        x[a:b] = [stil] * (b - a)
    koud = [stil if any(a <= m < b for a, b, _ in heet) else v for m, v in enumerate(x)]

    def draait(m, eerste, laatste):
        """Of het rond minuut m doordraait; alleen de minuten van eerste tot laatste tellen."""
        deel = sorted(koud[max(eerste, m - 15):min(laatste, m + 16)])
        return bool(deel) and deel[len(deel) // 5] > basis + DRAAIT

    groepen = []
    for blok in heet:
        if groepen:
            einde = groepen[-1][-1][1]
            tussen = [draait(m, einde, blok[0]) for m in range(einde, blok[0])]
            if len(tussen) <= 150 and sum(tussen) >= 0.7 * len(tussen):
                groepen[-1].append(blok)
                continue
        groepen.append([blok])
    uit = []
    for i, g in enumerate(groepen):
        grens = groepen[i + 1][0][0] if i + 1 < len(groepen) else len(x)
        begin, eind, m = g[0][0], g[-1][1], g[-1][1]
        while begin > (uit[-1]["_eind"] if uit else 0) and g[0][0] - begin < 15 and x[begin - 1] > stil + 30:
            begin -= 1
        while m < min(grens, g[-1][1] + 170) and m - eind < 12:
            if draait(m, g[-1][1], grens):
                eind = m + 1
            m += 1
        door = eind - g[0][1] - sum(b - a for a, b, _ in g[1:])
        kwh, uren = 0, {}
        for m in range(begin, eind):
            e = (x[m] - stil) / 60000
            kwh += e
            uur = tijden[m] // 3600 * 3600
            uren[uur] = uren.get(uur, 0) + e
        laat = LAAT <= datetime.fromtimestamp(tijden[g[0][0]]).time() < EIND
        # In de ochtend gaan er lampen en apparaten aan die aan blijven; dat is geen beurt die nog doordraait.
        if door < 25 or not 0.2 <= kwh <= 5 or laat and eind > len(x) - 10:
            continue
        uren = {u: max(0, e) for u, e in uren.items()}
        som = sum(uren.values())
        uit.append({"van": tijden[begin], "tot": tijden[0] + eind * 60, "kwh": round(kwh, 3), "_eind": eind,
                    "blokken": [[a - begin, b - a, round(w)] for a, b, w in g],
                    "uren": {u: round(e * kwh / som, 4) for u, e in uren.items()},
                    "laat": laat})
    for b in uit:
        del b["_eind"]
    return uit


def _kenmerk(b):
    """Waaraan een beurt te herkennen is, zo geschaald dat een verschil van 1 duidelijk is."""
    lang = sum(n for _, n, _ in b["blokken"])
    return (lang / 10.0, max(w for _, _, w in b["blokken"]) / 150.0, b["kwh"] / 0.3, (b["tot"] - b["van"]) / 2700.0)


def _afstand(a, b):
    return sum((p - q) ** 2 for p, q in zip(_kenmerk(a), _kenmerk(b))) ** 0.5


def deel_toe(beurten, apparaten):
    """Zet bij elke beurt "apparaten": de ids waar hij bij hoort, of None als de app het niet weet.

    apparaten: {id: naam}. Een keuze van de gebruiker ("gekozen", een lijst ids) gaat voor en is een voorbeeld voor de rest.
    """
    soorten = {}
    for id_, naam in apparaten.items():
        soorten.setdefault(soort_van(naam), []).append(id_)
    voorbeelden = [b for b in beurten if b.get("gekozen") and len(b["gekozen"]) == 1 and b["gekozen"][0] in apparaten]

    def gok(b):
        if b["laat"]:
            return None
        dichtbij = {}
        for v in voorbeelden:
            if len(v["blokken"]) != len(b["blokken"]):
                continue  # een keer of twee keer verwarmen is het duidelijkste verschil tussen de twee
            id_, d = v["gekozen"][0], _afstand(b, v)
            dichtbij[id_] = min(d, dichtbij.get(id_, d))
        if dichtbij:
            volgorde = sorted(dichtbij, key=dichtbij.get)
            if dichtbij[volgorde[0]] < 1.5 and (len(volgorde) < 2 or dichtbij[volgorde[1]] > 1.5 * dichtbij[volgorde[0]]):
                return [volgorde[0]]
        blok = b["blokken"]
        watts = [w for _, _, w in blok]
        if len(blok) > 2 or max(watts) > 2900 or len(blok) == 2 and max(watts) > 1.15 * min(watts):
            return sorted(apparaten) if len(apparaten) == 2 and len(blok) > 1 else None
        past = soorten.get("was" if len(blok) == 1 else "vaat", [])
        return past if len(past) == 1 else None

    for b in beurten:
        gekozen = b.get("gekozen")
        geldig = gekozen is not None and all(i in apparaten for i in gekozen)
        b["apparaten"] = gekozen if geldig else gok(b)
        b["zeker"] = geldig
    return beurten
