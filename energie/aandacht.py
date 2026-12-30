"""Aandachtspunten: wat de gebruiker moet weten omdat er iets niet klopt. Hier staan de regels, kern.py levert de cijfers.

Over een batterij die stilstaat of op een duur uur laadt komt nooit een melding: NextEnergy bepaalt dat.
"""
import math
from datetime import datetime, timezone

from .verbruikers import mediaan

NACHTEN = 14            # zoveel gemeten nachten zijn er nodig om te weten wat normaal is
METER_STIL = 120        # seconden zonder meting
STEKKERS_STIL = 600
ZON_STIL = 1800
BREEDTE, LENGTE = 52.1, 5.3  # midden van Nederland


def zonnetijd(ts):
    """(zonsopkomst, zonsondergang) in Unix-tijd van de dag van 'ts', op een paar minuten nauwkeurig."""
    d = datetime.fromtimestamp(ts, timezone.utc)
    middernacht = d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hoek = 2 * math.pi * (d.timetuple().tm_yday - 81) / 365.0
    helling = math.radians(23.45) * math.sin(hoek)
    vereffening = 9.87 * math.sin(2 * hoek) - 7.53 * math.cos(hoek) - 1.5 * math.sin(hoek)  # minuten
    half = math.degrees(math.acos((math.sin(math.radians(-0.83)) - math.sin(math.radians(BREEDTE)) * math.sin(helling))
                                  / (math.cos(math.radians(BREEDTE)) * math.cos(helling)))) / 15 * 3600
    midden = middernacht + 43200 - LENGTE * 240 - vereffening * 60
    return midden - half, midden + half


def overdag(ts):
    """Hoort de omvormer nu te antwoorden? Vlak na zonsopkomst en vlak voor zonsondergang kan het nog te donker zijn."""
    op, onder = zonnetijd(ts)
    return op + 5400 < ts < onder - 5400


def nacht(watt, normaal_gekozen=0):
    """watt: gemiddeld huisverbruik per nacht, de laatste eerst en None waar niet is gemeten.

    Geeft (watt van de laatste nacht, normaal) als die nacht duidelijk hoger is, anders None.
    """
    eerder = [w for w in watt[1:] if w is not None][:NACHTEN]
    if not watt or watt[0] is None or len(eerder) < NACHTEN:
        return None
    normaal = mediaan(eerder)
    grens = max(normaal, normaal_gekozen)
    return (watt[0], normaal) if watt[0] >= 1.3 * grens and watt[0] >= grens + 40 else None


def tijdstip(ts, nu):
    d, n = datetime.fromtimestamp(ts), datetime.fromtimestamp(nu)
    uur = "om %d:%02d uur" % (d.hour, d.minute)
    dagen = (n.date() - d.date()).days
    return uur if dagen == 0 else "gisteren " + uur if dagen == 1 else "op %d-%d-%d " % (d.day, d.month, d.year) + uur


def laatste_meting(ts, nu):
    return "De laatste meting was %s." % tijdstip(ts, nu) if ts else "Sinds de app is gestart, is er nog geen meting binnengekomen."
