"""Uurprijzen voor stroom, van de openbare prijzenlijst van EnergyZero.

Dit is het enige onderdeel dat internet nodig heeft. Er gaat alleen een datum mee, geen gegevens
over jou of je verbruik. De lijst bevat de kale beursprijs; btw, inkoopvergoeding en
energiebelasting komen uit de instellingen.
"""
import json
import os
import ssl
import urllib.error
import urllib.request
from calendar import isleap, monthrange
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

ADRES = "https://public.api.energyzero.nl/public/v1/prices"
CERTIFICATEN = ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem", "/etc/pki/tls/certs/ca-bundle.crt")


OPBRENGST = ("geladen", "ontladen", "geteld", "geladen_bekend", "laadkosten", "bespaard", "kosten")


class PrijsFout(Exception):
    pass


def _context():
    ctx = ssl.create_default_context()
    if not ctx.cert_store_stats()["x509_ca"]:  # Python op een NAS vindt de lijst met certificaten niet altijd zelf
        for pad in CERTIFICATEN:
            if os.path.exists(pad):
                ctx.load_verify_locations(pad)
                break
    return ctx


def _ts(tekst):
    d = datetime.strptime(tekst[:19], "%Y-%m-%dT%H:%M:%S")
    rest = tekst[19:].lstrip(".0123456789")
    if rest not in ("", "Z", "+00:00"):
        raise ValueError("onbekende tijdzone")
    return int(d.replace(tzinfo=timezone.utc).timestamp())


def ontleed(antwoord):
    """Geeft {begin van het uur: kale prijs in euro per kWh}; kwartieren worden gemiddeld."""
    uren = {}
    for rij in antwoord.get("base") or []:
        ts, prijs = _ts(rij["start"]), float(rij["price"]["value"])
        if not -5 < prijs < 10:
            raise ValueError("onwaarschijnlijke prijs")
        uren.setdefault(ts // 3600 * 3600, []).append(prijs)
    return {ts: sum(p) / len(p) for ts, p in uren.items()}


def haal(dag):
    """Prijzen van één dag (date). Een leeg antwoord betekent dat ze nog niet bekend zijn."""
    vraag = urllib.request.Request(ADRES + "?" + urlencode({
        "energyType": "ENERGY_TYPE_ELECTRICITY", "date": dag.strftime("%d-%m-%Y"), "interval": "INTERVAL_HOUR"}),
        headers={"Accept": "application/json", "User-Agent": "Batterijdashboard"})
    try:
        with urllib.request.urlopen(vraag, timeout=20, context=_context()) as a:
            return ontleed(json.loads(a.read(2000000)))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        raise PrijsFout("De stroomprijzen konden niet worden opgehaald (code %d)." % e.code)
    except (OSError, ssl.SSLError) as e:
        raise PrijsFout("De stroomprijzen konden niet worden opgehaald. Heeft de NAS internet? (%s)" % getattr(e, "reason", e))
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PrijsFout("De prijzenlijst had een onverwachte vorm.")


def van_jaar(bedragen, jaar):
    """Bedrag van dit jaar, of van het laatste jaar dat bekend is."""
    jaren = sorted(bedragen)
    return bedragen[max([j for j in jaren if j <= str(jaar)] or jaren[:1])]


def belasting(cfg, ts):
    return van_jaar(cfg["belasting"], datetime.fromtimestamp(ts).year)


def leveringsprijs(cfg, kaal):
    return kaal * (1 + cfg["btw_pct"] / 100.0) + cfg["inkoop"]


def totaalprijs(cfg, ts, kaal):
    return leveringsprijs(cfg, kaal) + belasting(cfg, ts)


def rekening(cfg, uren, van, tot):
    """Kosten met de opbouw van NextEnergy. uren: [(ts, afname, teruglevering, kale prijs)]; van en tot: de dagen met vaste kosten."""
    levering = sum(kwh * leveringsprijs(cfg, kaal) for _, kwh, _, kaal in uren)
    energiebelasting = sum(kwh * belasting(cfg, ts) for ts, kwh, _, _ in uren)
    # Tot en met 2026 wordt teruglevering op de jaarafrekening gesaldeerd. Daarna krijg je de beursprijs van dat uur.
    terug = sum(kwh * kaal for ts, _, kwh, kaal in uren if datetime.fromtimestamp(ts).year >= 2027)
    vast = vaste_kosten(cfg, van, tot)
    return {"kwh": round(sum(kwh for _, kwh, _, _ in uren), 3), "levering": round(levering, 4), "belasting": round(energiebelasting, 4),
            "teruglevering": round(terug, 4), "vast": round(vast, 4),
            "totaal": round(levering + energiebelasting - terug + vast, 4)}


def opbrengst(cfg, uren, rendement, voorraad=(0.0, 0.0), verlies=None):
    """Wat de batterij opbrengt door goedkoop te laden en duur te ontladen.

    uren: [(ts, geladen, ontladen, afname, teruglevering, kale prijs of None)] op volgorde.
    voorraad: (kWh in de batterij die er weer uit kan, wat die heeft gekost).
    Ontladen stroom telt tegen de gemiddelde kostprijs van de voorraad, dus het
    laadverlies zit erin. Stroom waarvan de kostprijs onbekend is telt niet mee.
    verlies: {ts: (kWh ontladen, kWh laden)} dat bij het omzetten verloren gaat. Laden kost dat extra, en ontladen levert het minder op.
    Geeft ({dag: bedragen en kWh}, nieuwe voorraad).
    """
    verlies = verlies or {}
    dagen, (kwh, waarde) = {}, voorraad
    for ts, op, af, afname, terug, kaal in uren:
        moment = datetime.fromtimestamp(ts)
        d = dagen.setdefault(moment.strftime("%Y-%m-%d"), dict.fromkeys(OPBRENGST, 0.0))
        d["geladen"] += op
        d["ontladen"] += af
        weg_af, weg_op = verlies.get(ts, (0.0, 0.0))
        if kaal is not None:
            koop = totaalprijs(cfg, ts, kaal)
            # Met salderen is teruggeleverde stroom evenveel waard als gekochte, daarna alleen de beursprijs.
            verkoop = koop if moment.year < 2027 else kaal
            erin = op + (weg_op if op > 0 else 0)
            van_net = min(erin, afname)
            kosten = van_net * koop + (erin - van_net) * verkoop
            d["laadkosten"] += kosten
            d["geladen_bekend"] += op
            kwh, waarde = kwh + op * rendement, waarde + kosten
        uit = min(af, kwh)
        deel = waarde * uit / kwh if kwh > 0 else 0.0
        kwh, waarde = kwh - uit, waarde - deel
        if kaal is not None:
            aangekomen = uit * (1 - min(1.0, weg_af / af)) if af > 0 else 0.0
            naar_net = min(aangekomen, terug)
            d["geteld"] += uit
            d["bespaard"] += (aangekomen - naar_net) * koop + naar_net * verkoop
            d["kosten"] += deel
    return dagen, (kwh, waarde)


def vaste_kosten(cfg, van, tot):
    """Leveringskosten en netbeheer min de belastingkorting, over hele dagen; vaak onder nul."""
    dag, som = date.fromtimestamp(van), 0.0
    while dag < date.fromtimestamp(tot):
        som += cfg["levering_maand"] / monthrange(dag.year, dag.month)[1]
        som += (cfg["netbeheer_jaar"] - van_jaar(cfg["vermindering"], dag.year)) / (366 if isleap(dag.year) else 365)
        dag += timedelta(days=1)
    return som
