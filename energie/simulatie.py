"""Verzonnen, maar plausibele meterdata: huis met of zonder zonnepanelen en één MQ2200-M-AC."""
import math
import random
from datetime import datetime

CAPACITEIT = 2.11  # kWh volgens het datablad
MAX_W = 800
MIN_SOC = 10
DETAILS = {"capaciteit_kwh": 2.05, "ontwerp_kwh": CAPACITEIT, "conditie": 99, "cel_max_mv": 3312, "cel_min_mv": 3305,
           "temperatuur_max": 22.5, "temperatuur_min": 21.0, "spanning_meter": [231.4], "modules": 1,
           "net_afname_kwh": 1500.0, "net_levering_kwh": 900.0, "bms_versie": "1.0.7"}


class Simulatie:
    def __init__(self, start_ts, panelen=True):
        self.panelen = panelen
        self.ts = start_ts
        self.kwh = CAPACITEIT * 0.4
        self.tellers = {"afname_kwh": 5000.0, "levering_kwh": 3000.0, "gas_m3": 1500.0,
                        "geladen_kwh": 300.0, "ontladen_kwh": 258.0, "opwek_kwh": 10000.0}
        self.net = self.batterij = self.zonw = 0.0

    def stap(self, ts):
        """Ga naar tijdstip ts en werk vermogens en tellers bij."""
        uren = max(0, ts - self.ts) / 3600.0
        self.ts = ts
        nu = datetime.fromtimestamp(ts)
        uur = nu.hour + nu.minute / 60.0
        dag = random.Random(nu.toordinal())
        bewolking, druk = dag.uniform(0.15, 1), dag.uniform(0.8, 1.25)
        blok = random.Random(ts // 600)

        seizoen = math.cos((nu.timetuple().tm_yday - 172) / 365.0 * 2 * math.pi)  # 1 = juni, -1 = december
        halve_dag = 6.1 + 2.1 * seizoen
        hoek = (uur - 13) / halve_dag
        zon = 0.0
        if self.panelen and abs(hoek) < 1:
            zon = 3600 * (0.6 + 0.35 * seizoen) * math.cos(hoek * math.pi / 2) ** 1.4 * bewolking * blok.uniform(0.75, 1)

        huis = 170 + 60 * blok.random()
        huis += druk * (420 * _piek(uur, 7.6, 0.8) + 260 * _piek(uur, 12.6, 0.8) + 950 * _piek(uur, 18.4, 1.3)
                        + 330 * _piek(uur, 21, 1.6))
        if blok.random() < 0.07 and 8 < uur < 22:
            huis += 1400

        netto = huis - zon
        ruimte, voorraad = CAPACITEIT - self.kwh, self.kwh - CAPACITEIT * MIN_SOC / 100
        self.batterij = 0.0  # + is laden
        if 2 <= uur < 5 and ruimte > 0.01:  # goedkoop laden in de nacht, ontladen als stroom duur is
            self.batterij = MAX_W
        elif netto < -40 and ruimte > 0.01:
            self.batterij = min(-netto, MAX_W)
        elif netto > 40 and voorraad > 0.01 and (7 <= uur < 9 or 17 <= uur < 23):
            self.batterij = -min(netto, MAX_W)
        if uren:
            self.batterij = max(-voorraad / uren * 900, min(self.batterij, ruimte / uren * 1000 / 0.94))
        self.net = netto + self.batterij
        self.zonw = zon

        energie = self.batterij * uren / 1000
        self.kwh += energie * 0.94 if energie > 0 else energie / 0.94
        self.tellers["geladen_kwh"] += max(energie, 0)
        self.tellers["ontladen_kwh"] += max(-energie, 0)
        self.tellers["afname_kwh"] += max(self.net, 0) * uren / 1000
        self.tellers["levering_kwh"] += max(-self.net, 0) * uren / 1000
        self.tellers["opwek_kwh"] += zon * uren / 1000
        koud = max(0, 0.45 - seizoen)
        self.tellers["gas_m3"] += uren * (0.012 + 0.10 * koud * _piek(uur, 7.5, 1.2) + 0.22 * _piek(uur, 7.2, 0.5))

    @property
    def soc(self):
        return max(0, min(100, round(self.kwh / CAPACITEIT * 100)))

    def p1(self):
        t = self.tellers
        return {"net_w": round(self.net), "afname_kwh": round(t["afname_kwh"], 3),
                "levering_kwh": round(t["levering_kwh"], 3), "gas_m3": round(t["gas_m3"], 3)}

    def accu(self):
        t = self.tellers
        return {"vermogen_w": round(self.batterij), "soc": self.soc, "geladen_kwh": round(t["geladen_kwh"], 2),
                "ontladen_kwh": round(t["ontladen_kwh"], 2), "temperatuur": 21.5, "conditie": 99,
                "capaciteit_kwh": CAPACITEIT, "resterend_kwh": round(self.kwh, 2), "status": "In bedrijf", "storingen": []}

    def zon(self):
        return {"vermogen_w": round(self.zonw), "opwek_kwh": round(self.tellers["opwek_kwh"], 3), "temperatuur": 31.0,
                "status": "Levert stroom" if self.zonw >= 1 else "Slaapstand", "storing": False}

    def geschiedenis(self, opslag, tot, stop):
        """Vul de opslag vanaf de starttijd tot 'tot' in stappen van vijf minuten. False als het is afgebroken."""
        vermogens, standen = [], []
        for ts in range(self.ts // 300 * 300, tot, 300):
            if stop.is_set():
                return False
            self.stap(ts)
            vermogens.append((ts, self.net, self.batterij, self.soc, self.zonw if self.panelen else None))
            if ts % 900 == 0:
                p, b = self.p1(), self.accu()
                standen.append((ts, p["afname_kwh"], p["levering_kwh"], p["gas_m3"],
                                b["geladen_kwh"], b["ontladen_kwh"], self.zon()["opwek_kwh"] if self.panelen else None))
        opslag.bewaar(vermogens, standen)
        return True


def _piek(uur, midden, breedte):
    return math.exp(-((uur - midden) / breedte) ** 2)


def uurprijs(ts):
    """Verzonnen kale beursprijs in euro per kWh, met goedkope nachten en dure avonden."""
    nu = datetime.fromtimestamp(ts)
    basis = random.Random(nu.toordinal()).uniform(0.03, 0.08)
    return basis + 0.03 * _piek(nu.hour, 8, 2) + 0.055 * _piek(nu.hour, 18.5, 2.5) - 0.02 * _piek(nu.hour, 4, 3)
