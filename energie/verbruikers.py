"""Verbruik per apparaat: schatten uit de sprong in het huisverbruik, vaste tijden en een eerste indeling in groepen."""
import re
from collections import deque
from datetime import datetime, time, timedelta

MARGE = 10        # seconden vlak vóór het schakelen die niet meetellen
INREGELEN = 20    # seconden na het schakelen: meters en batterij lopen dan nog achter
MAX_METINGEN = 15
SAMEN = 60        # stekkers van een set die binnen zoveel seconden schakelen, horen bij dezelfde keer
KLEIN = 15        # onder zoveel watt valt een set weg tussen andere apparaten


def mediaan(w):
    w = sorted(w)
    m = len(w) // 2
    return w[m] if len(w) % 2 else (w[m - 1] + w[m]) / 2.0


def spreiding(w):
    m = mediaan(w)
    return mediaan([abs(x - m) for x in w])


def onrust(w):
    """Gemiddelde afwijking. Anders dan bij spreiding() telt ook mee wat minder dan de helft van de tijd afwijkt."""
    m = mediaan(w)
    return sum(abs(x - m) for x in w) / len(w)


class Schakelmeter:
    """Vergelijkt het huisverbruik vlak voor en vlak na het schakelen van één stekker."""

    def __init__(self, interval=15):
        self.breedte = max(75, 5 * interval)
        self.huis = deque(maxlen=400)  # (ts, watt, telt de zon mee)
        self.wissels = deque(maxlen=200)  # (vorige peiling, peiling, id, aan)
        self.open = []

    def meet(self, ts, watt, met_zon):
        self.huis.append((ts, watt, met_zon))

    def wissel(self, voor, na, id_, aan):
        w = (voor, na, id_, aan)
        self.wissels.append(w)
        self.open.append(w)

    def bezig(self, id_):
        return any(w[2] == id_ for w in self.open)

    def _venster(self, w):
        return w[0] - MARGE - self.breedte, w[1] + INREGELEN + self.breedte

    def klaar(self, nu, sets=None):
        """[(ts, id, watt of None, uitleg als het niet lukte)] voor wissels waarvan de meettijd voorbij is.

        sets: {id van de set: stekkers die samen schakelen}. Schakelt een hele set, dan is dat één meting van het geheel.
        """
        uit, af = [], []
        for w in self.open:
            if w in af:
                continue
            naam, leden = next(((s, set(l)) for s, l in (sets or {}).items() if w[2] in l), (None, set()))
            keer = self._zelfde_keer(w, leden) if naam else [w]
            samen = (min(x[0] for x in keer), max(x[1] for x in keer), w[2], w[3])
            if self._venster(samen)[1] > nu:
                continue
            af += keer
            ids = {x[2] for x in keer}
            if len(ids) == 1:
                uit.append((samen[1], w[2]) + self._bereken(samen, keer))
            elif ids == leden:
                uit.append((samen[1], naam) + self._bereken(samen, keer))
            else:
                uit.append((samen[1], naam, None, "Niet alle stekkers van de set gingen toen om."))
        self.open = [w for w in self.open if w not in af]
        return uit

    def _zelfde_keer(self, w, leden):
        """Alle wissels van deze set in dezelfde richting die bij elkaar horen."""
        keer = []
        for x in sorted(x for x in self.wissels if x[2] in leden and x[3] == w[3]):
            if keer and x[1] - keer[0][1] > SAMEN:
                if w in keer:
                    break
                keer = []
            keer.append(x)
        return keer

    def _bereken(self, w, keer):
        begin, eind = self._venster(w)
        if any(x not in keer and x[1] >= begin and x[0] <= eind for x in self.wissels):
            return None, "Er schakelde kort ervoor of erna nog een stekker."
        voor = [h for h in self.huis if begin <= h[0] <= w[0] - MARGE]
        na = [h for h in self.huis if w[1] + INREGELEN <= h[0] <= eind]
        if len(voor) < 3 or len(na) < 3:
            return None, "Er waren te weinig metingen van het huisverbruik."
        if len({h[2] for h in voor + na}) > 1:
            return None, "De zonnepanelen vielen tijdens het meten weg of kwamen erbij."
        voor, na = [h[1] for h in voor], [h[1] for h in na]
        sprong = (mediaan(na) - mediaan(voor)) * (1 if w[3] else -1)
        if max(onrust(voor), onrust(na)) > max(15, 0.25 * abs(sprong)):
            return None, "Het huisverbruik wisselde te veel om te meten."
        return round(sprong, 1), None


def schatting(metingen):
    """metingen: watt per keer schakelen. Geeft (watt, wisselt het sterk)."""
    if not metingen:
        return None, False
    w = max(0, mediaan(metingen))
    return round(w, 1), len(metingen) >= 3 and spreiding(metingen) > max(10, 0.3 * w)


def set_vermogen(eigen, metingen, leden):
    """(watt van een hele set of None, waar het vandaan komt); leden: het vermogen per stekker, None als dat niet bekend is."""
    gemeten, som = schatting(metingen)[0], sum(leden) if leden and None not in leden else None
    if eigen is not None:
        return eigen, "zelf"
    if gemeten is not None and gemeten >= KLEIN:
        return gemeten, "gemeten"
    if som is not None:
        return som, "stekkers"
    return gemeten, "gemeten"


def verdeel(watt, leden):
    """Het vermogen van een set per stekker, naar verhouding van wat er per stekker bekend is en anders gelijk."""
    bekend = [w for w in leden if w is not None]
    gewicht = [sum(bekend) / len(bekend) if w is None else w for w in leden] if bekend and sum(bekend) > 0 else [1.0] * len(leden)
    return [watt * g / sum(gewicht) for g in gewicht]


# 'kleur' is een vast nummer (0 tot en met 7) en hoort bij de groep, ook als er andere groepen bijkomen of weggaan.
GROEPEN = [{"id": id_, "naam": naam, "kleur": kleur} for kleur, (id_, naam) in enumerate((
    ("netwerk", "Netwerk"), ("verwarming", "Verwarming"), ("koelen", "Koelen"), ("verlichting", "Verlichting"),
    ("muziek", "Muziek en tv"), ("it", "IT-apparatuur"), ("keuken", "Keuken"), ("opwek", "Opwekken/leveren stroom")))]
MAX_GROEPEN = 8

# De eerste die past telt, dus "Muziek keuken" is muziek en "Lamp keuken" is verlichting.
WOORDEN = [(groep, re.compile(woorden)) for groep, woorden in (
    ("koelen", r"koelkast|ijskast|vriezer|vrieskist|koelbox|wijnkast|airco"),
    ("muziek", r"muziek|\btv\b|televisie|radio|speaker|luidspreker|sonos|versterker|soundbar|homepod|chromecast|\bnest\b|playstation|xbox"),
    ("netwerk", r"router|modem|\bnas\b|synology|homebridge|glasvezel|\bkpn\b|ziggo|odido|wifi|wi-fi|antenne|tp-link|netgear|ubiquiti|unifi|netwerk|\bswitch\b"),
    ("it", r"computer|laptop|\bi?mac\b|macbook|\bpc\b|ipad|iphone|telefoon|tablet|printer|monitor|beeldscherm|oplader|\blader\b"),
    ("verlichting", r"lamp|licht|lantaarn|\bspots?\b|\bled\b|kerst"),
    ("opwek", r"zonnepane|solar|omvormer|batterij|accu\b|foxess|nextenergy|enphase|growatt|goodwe"),
    ("verwarming", r"kachel|\bcv\b|ketel\b(?<!waterketel)|pomp|verwarming|boiler|thermostaat|radiator"),
    ("keuken", r"fornuis|kook|koken|inductie|oven|magnetron|vaatwasser|afwas|wasmachine|wasdroger|\bdroger\b|nespresso|senseo|waterkoker|waterketel|koffie|airfryer|afzuig|broodrooster|quooker|keuken"),
    # Een plek zonder apparaat erbij is meestal een lamp.
    ("verlichting", r"^(woonkamer|slaapkamer|badkamer|toilet|wc|gang|hal|overloop|zolder|kelder|garage|schuur|tuin|balkon)$"),
)]


def raad_groep(naam):
    """De groep die bij de naam past, of "" (Overig) als de app de naam niet kent."""
    naam = naam.strip().lower()
    for groep, woorden in WOORDEN:
        if woorden.search(naam):
            return groep
    return ""



DAGEN = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def in_maand(apparaat, maand):
    """'maanden' is [eerste, laatste], beide tellen mee en het mag over de jaarwisseling: [10, 4] is oktober tot en met april."""
    if "maanden" not in apparaat:
        return True
    eerste, laatste = apparaat["maanden"]
    return eerste <= maand <= laatste if eerste <= laatste else maand >= eerste or maand <= laatste


def uren_per_jaar(apparaat):
    return 24 * sum(d for m, d in enumerate(DAGEN, 1) if in_maand(apparaat, m))


def seizoen(apparaat, van, tot):
    """[(begin, eind)] tussen 'van' en 'tot' in de maanden waarin een apparaat wordt gebruikt."""
    if "maanden" not in apparaat:
        return [(van, tot)]
    uit, d = [], datetime.fromtimestamp(van).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while d.timestamp() < tot:
        volgende = datetime(d.year + d.month // 12, d.month % 12 + 1, 1)
        if in_maand(apparaat, d.month):
            uit.append((max(van, d.timestamp()), min(tot, volgende.timestamp())))
        d = volgende
    return uit


def vensters(apparaat, van, tot):
    """[(begin, eind)] waarin een apparaat met vaste tijden aan staat, tussen 'van' en 'tot'. Een tijd over middernacht hoort bij de begindag."""
    begin, eind = (time(*map(int, apparaat[s].split(":"))) for s in ("van", "tot"))
    dag, uit = datetime.fromtimestamp(van).date() - timedelta(days=1), []
    while dag <= datetime.fromtimestamp(tot).date():
        if in_maand(apparaat, dag.month) and apparaat.get("dagen", "alle") in ("alle", "weekend" if dag.weekday() > 4 else "week"):
            a = datetime.combine(dag, begin).timestamp()
            b = datetime.combine(dag + timedelta(days=eind <= begin), eind).timestamp()
            a, b = max(a, van), min(b, tot)
            if a < b:
                uit.append((a, b))
        dag += timedelta(days=1)
    return uit
