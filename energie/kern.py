"""Leest periodiek de meters uit, houdt de laatste waarden bij en bewaart ze."""
import copy
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta

from . import VERSIE, batterij, homewizard, prijzen, zon
from .opslag import KWARTIER, TELLERS, UUR, Opslag, grenzen
from .simulatie import DETAILS, Simulatie, uurprijs

log = logging.getLogger("energie")

STANDAARD = {
    "poort": 8585,
    "simulatie": True,
    "p1": {"ip": "", "api": "v2", "token": "", "vingerafdruk": "", "interval": 5},
    # teken: "auto", "plus_is_laden" of "plus_is_ontladen"
    "batterij": {"ip": "", "poort": 502, "interval": 15, "teken": "auto", "net_teken": "auto"},
    "zon": {"ip": "", "poort": 1502, "unit": 1, "serienummer": "", "interval": 15,
            "geen": False, "aantal": None, "wp": None,  # geen: dit huis heeft geen zonnepanelen
            "vooraf": {}},  # opwek van vóór het koppelen, bijvoorbeeld {"2026-12": 40.0, "2026": 1800.0}
    # Alles in euro en inclusief btw; inkoop en belasting per kWh, vermindering per jaar. None: nog in te vullen.
    # Belasting en vermindering zijn landelijk (eerste schijf); die van 2027 waren in december 2026 nog voorlopig.
    "prijs": {"aan": True, "btw_pct": 21, "inkoop": None, "belasting": {"2026": 0.1108, "2027": 0.1065},
              "levering_maand": None, "netbeheer_jaar": None, "vermindering": {"2026": 628.96, "2027": 628.69}},
    "opslaan_elke_minuten": 5,
}
# Alleen voor de gesimuleerde data, zolang er geen eigen contract is ingevuld.
VOORBEELDCONTRACT = {"inkoop": 0.02, "levering_maand": 6.0, "netbeheer_jaar": 450.0}


def laad_config(pad):
    cfg = copy.deepcopy(STANDAARD)
    if os.path.exists(pad):
        with open(pad, encoding="utf-8") as f:
            for sleutel, waarde in json.load(f).items():
                if isinstance(cfg.get(sleutel), dict):
                    cfg[sleutel].update(waarde)
                else:
                    cfg[sleutel] = waarde
    return cfg


def bewaar_config(pad, cfg):
    tijdelijk = pad + ".nieuw"
    fd = os.open(tijdelijk, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # bevat het token
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tijdelijk, pad)


class Bron:
    """Laatste meting van één apparaat."""

    def __init__(self):
        self.data, self.ts, self.fout = None, 0, None

    def gelukt(self, data, ts):
        if self.fout:
            log.info("Verbinding hersteld")
        self.data, self.ts, self.fout = data, ts, None

    def mislukt(self, fout):
        if str(fout) != self.fout:
            log.warning("%s", fout)
        self.fout = str(fout)


class Tekenbepaler:
    """Bepaalt of een positief batterijvermogen laden of ontladen betekent.

    Het FoxESS-protocol noemt plus 'ontladen', de Home Assistant-koppeling voor
    deze batterij noemt plus 'laden'. De laad- en ontlaadtellers zijn eenduidig,
    dus die geven de doorslag. Tot die tijd geldt het FoxESS-protocol: plus = ontladen,
    en voor het net plus = teruglevering.
    """

    def __init__(self, instelling):
        self.vast = instelling in ("plus_is_laden", "plus_is_ontladen")
        self.teken = 1 if instelling == "plus_is_laden" else -1
        self.bevestigd = self.vast
        self.vorige, self.tekens = None, set()

    def verwerk(self, meting):
        """Geeft True als de richting nu voor het eerst is bevestigd."""
        if self.bevestigd:
            return False
        ruw, tellers = meting["vermogen_ruw"], (meting["geladen_kwh"], meting["ontladen_kwh"])
        self.tekens.add(0 if abs(ruw) < 50 else 1 if ruw > 0 else -1)
        if self.vorige is None:
            self.vorige, self.tekens = tellers, set()
            return False
        op, af = tellers[0] - self.vorige[0], tellers[1] - self.vorige[1]
        if op < 0.015 and af < 0.015:
            if op or af:
                return False
            if len(self.tekens) > 1:  # richting wisselde zonder tellerstap: opnieuw beginnen
                self.vorige, self.tekens = tellers, set()
            return False
        eenduidig = (op > 0) != (af > 0) and len(self.tekens) == 1 and 0 not in self.tekens
        if eenduidig:
            self.teken = next(iter(self.tekens)) * (1 if op > 0 else -1)
            self.bevestigd = True
        self.vorige, self.tekens = tellers, set()
        return self.bevestigd


class Kern:
    def __init__(self, datamap):
        self.datamap = datamap
        os.makedirs(datamap, exist_ok=True)
        self.config_pad = os.path.join(datamap, "config.json")
        self.cfg = laad_config(self.config_pad)
        self.slot = threading.RLock()
        self.wijzigslot = threading.Lock()
        self.batterijslot = threading.Lock()  # nooit twee gesprekken tegelijk met de batterij
        self.zonslot = threading.Lock()  # de omvormer staat maar één verbinding toe
        self.details_cache = (0, None, None)
        self.opbrengst_cache = (None, None)
        self.ronde = None
        self.bijwerkfout = None
        self.bijwerkstatus = "De app is net gestart en kijkt over een halve minuut of er een nieuwe versie klaarstaat."
        self.opslag = None

    # --- starten en stoppen -------------------------------------------------

    def start(self):
        with self.slot:
            sim = self.cfg["simulatie"]
            self.p1, self.accu, self.zon = Bron(), Bron(), Bron()
            self.teken = Tekenbepaler(self.cfg["batterij"]["teken"])
            self.netteken = Tekenbepaler(self.cfg["batterij"]["net_teken"])
            self.minuten, self.standen, self.laatste_opslag = {}, {}, time.time()
            self.bezig = sim
            self.prijsfout = None
            # Aparte bestanden: verzonnen data komt nooit bij echte metingen terecht.
            self.opslag = Opslag(os.path.join(self.datamap, "simulatie.db" if sim else "energie.db"))
            self.ronde = threading.Event()
            taken = [self._simuleer] if sim else [self._lees_p1, self._lees_batterij, self._lees_zon, self._haal_prijzen]
            self.draden = [threading.Thread(target=t, args=(self.ronde,), daemon=True) for t in taken]
        for d in self.draden:
            d.start()
        log.info("Gestart met %s", "gesimuleerde data" if sim else "echte meters")

    def pauzeer(self):
        """Stop het uitlezen; de draden moeten het slot nog kunnen krijgen, dus wacht zonder slot."""
        self.ronde.set()
        for d in self.draden:
            d.join(20)

    def sluit(self):
        self.pauzeer()
        with self.slot:
            self._schrijf(alles=True)
            self.opslag.sluit()

    def wijzig(self, wijziging):
        """Pas instellingen toe en herstart het uitlezen."""
        with self.wijzigslot:
            self.pauzeer()
            with self.slot:
                self._schrijf(alles=True)
                self.opslag.sluit()
                for sleutel, waarde in wijziging.items():
                    if isinstance(waarde, dict):
                        self.cfg[sleutel].update(waarde)
                    else:
                        self.cfg[sleutel] = waarde
                bewaar_config(self.config_pad, self.cfg)
                self.start()

    # --- uitlezen -----------------------------------------------------------

    def _herhaal(self, ronde, interval, doe):
        while not ronde.is_set():
            begin = time.time()
            try:
                doe()
            except Exception:  # één rare meting mag het uitlezen nooit stoppen
                log.exception("Onverwachte fout bij het uitlezen")
            ronde.wait(max(1, interval - (time.time() - begin)))

    def _lees_p1(self, ronde):
        cfg = self.cfg["p1"]
        if not cfg["ip"]:
            return

        def doe():
            try:
                data = homewizard.lees(cfg)
            except homewizard.P1Fout as e:
                with self.slot:
                    self.p1.mislukt(e)
                return
            self._verwerk(p1=data)
        self._herhaal(ronde, cfg["interval"], doe)

    def _lees_batterij(self, ronde):
        cfg = self.cfg["batterij"]
        if not cfg["ip"]:
            return

        def doe():
            try:
                with self.batterijslot:
                    data = batterij.lees(cfg["ip"], cfg["poort"])
            except batterij.BatterijFout as e:
                with self.slot:
                    self.accu.mislukt(e)
                return
            if self.teken.verwerk(data):
                richting = "plus_is_laden" if self.teken.teken > 0 else "plus_is_ontladen"
                log.info("Richting batterijvermogen bevestigd: %s", richting)
                self.cfg["batterij"]["teken"] = richting
                bewaar_config(self.config_pad, self.cfg)
            data["vermogen_w"] = data.pop("vermogen_ruw") * self.teken.teken
            self._verwerk(p1=self._net_via_batterij(data), accu=data)
        self._herhaal(ronde, cfg["interval"], doe)

    def _lees_zon(self, ronde):
        cfg = self.cfg["zon"]
        if not cfg["ip"]:
            return

        def doe():
            try:
                with self.zonslot:
                    data = zon.lees(cfg["ip"], cfg["poort"], cfg["unit"])
            except batterij.BatterijFout as e:
                with self.slot:
                    self.zon.mislukt(e)
                return
            self._verwerk(zonnig=data)
        self._herhaal(ronde, cfg["interval"], doe)

    def _net_via_batterij(self, data):
        """Zonder eigen P1-meter: gebruik het netvermogen dat de batterij van haar meter krijgt."""
        ruw = data.pop("net_ruw", None)
        afname, levering = data.pop("net_afname_kwh"), data.pop("net_levering_kwh")
        if ruw is None or self.cfg["p1"]["ip"]:
            return None
        # Zelfde aanpak als bij de batterij: de tellers bepalen of plus afname is.
        if self.netteken.verwerk({"vermogen_ruw": ruw, "geladen_kwh": afname, "ontladen_kwh": levering}):
            richting = "plus_is_laden" if self.netteken.teken > 0 else "plus_is_ontladen"
            log.info("Richting netvermogen bevestigd: %s", "plus is afname" if self.netteken.teken > 0 else "plus is levering")
            self.cfg["batterij"]["net_teken"] = richting
            bewaar_config(self.config_pad, self.cfg)
        tellers = bool(afname or levering)
        return {"net_w": ruw * self.netteken.teken, "afname_kwh": afname if tellers else None,
                "levering_kwh": levering if tellers else None, "gas_m3": None, "bron": "batterij"}

    def _haal_prijzen(self, ronde):
        """Houd de uurprijzen bij van de eerste gemeten dag tot en met morgen."""
        if not self.cfg["prijs"]["aan"]:
            return
        geprobeerd, wachten = set(), 600
        while not ronde.is_set():
            try:
                for dag in self._dagen_zonder_prijs(geprobeerd):
                    if ronde.is_set():
                        return
                    uren = prijzen.haal(dag)
                    self.opslag.bewaar_prijzen(uren)
                    if dag < datetime.now().date():
                        geprobeerd.add(dag)
                self.prijsfout, wachten = None, 600
            except prijzen.PrijsFout as e:
                if self.prijsfout != str(e):
                    log.warning("%s", e)
                self.prijsfout, wachten = str(e), min(3600, wachten * 2)
            except Exception:
                log.exception("Onverwachte fout bij het ophalen van de prijzen")
            ronde.wait(wachten)

    def _dagen_zonder_prijs(self, geprobeerd):
        nu = datetime.now()
        vandaag, eerste = nu.date(), self.opslag.eerste_dag()
        dagen = [vandaag]
        if nu.hour >= 13:  # eerder zijn de prijzen van morgen er niet
            dagen.append(vandaag + timedelta(days=1))
        if eerste:  # hooguit een maand terug, voor de stroomkosten
            dagen += [d for d in (vandaag - timedelta(days=n) for n in range(1, 32)) if str(d) >= eerste]
        uit = []
        for d in dagen:
            uren = grenzen("dag", str(d))
            if d not in geprobeerd and len(self.opslag.prijzen(uren[0], uren[-1])) < len(uren) - 3:
                uit.append(d)
        return uit

    def _contract(self):
        """De bedragen om mee te rekenen, of None als het contract nog niet is ingevuld."""
        cfg = self.cfg["prijs"]
        if self.cfg["simulatie"]:
            cfg = dict(cfg, **{k: v for k, v in VOORBEELDCONTRACT.items() if cfg[k] is None})
        return cfg if cfg["aan"] and all(cfg[k] is not None for k in VOORBEELDCONTRACT) else None

    def prijslijst(self, dag):
        """Prijzen per uur van een dag, de prijs van nu en, als de dag vandaag is, ook die van morgen.

        Elk uur is [begin, totaalprijs, leveringsprijs, kale beursprijs].
        """
        contract = self._contract()

        def lijst(d):
            if not contract:
                return []
            uren = grenzen("dag", d)
            return [[ts] + [round(p, 5) for p in (prijzen.totaalprijs(contract, ts, k), prijzen.leveringsprijs(contract, k), k)]
                    for ts, k in self.opslag.prijzen(uren[0], uren[-1]).items()]
        with self.slot:
            uur, vandaag = int(time.time()) // 3600 * 3600, datetime.now().date()
            uren = lijst(dag)  # eerst: de prijzen kunnen intussen binnenkomen
            nu = [r[1] for r in lijst(str(vandaag)) if r[0] == uur]
            return {"aan": self.cfg["prijs"]["aan"], "uren": uren, "nu": nu[0] if nu else None, "fout": self.prijsfout,
                    "morgen": lijst(str(vandaag + timedelta(days=1))) if dag == str(vandaag) else []}

    def zet_prijs(self, nieuw):
        with self.slot:
            for sleutel, waarde in nieuw.items():
                oud = self.cfg["prijs"][sleutel]
                self.cfg["prijs"][sleutel] = dict(oud, **waarde) if isinstance(oud, dict) else waarde
            bewaar_config(self.config_pad, self.cfg)
        return self.instellingen()

    def _simuleer(self, ronde):
        nu = time.time()
        begin = datetime.fromtimestamp(nu) - timedelta(days=400)
        sim = Simulatie(int(begin.timestamp()), not self.cfg["zon"]["geen"])
        # Elke start een verse, doorlopende geschiedenis
        with self.opslag.slot, self.opslag.db:
            self.opslag.db.execute("DELETE FROM vermogen")
            self.opslag.db.execute("DELETE FROM stand")
            self.opslag.db.execute("DELETE FROM zonvermogen")
        begin_uur = int(begin.timestamp()) // 3600 * 3600
        self.opslag.bewaar_prijzen({ts: uurprijs(ts) for ts in range(begin_uur, int(nu) + 2 * 86400, 3600)})
        if not sim.geschiedenis(self.opslag, int(nu), ronde):
            return
        self.bezig = False

        def doe():
            sim.stap(int(time.time()))
            self._verwerk(p1=sim.p1(), accu=sim.accu(), zonnig=sim.zon() if sim.panelen else None)
        self._herhaal(ronde, 5, doe)

    # --- verwerken en bewaren -----------------------------------------------

    def _verwerk(self, p1=None, accu=None, zonnig=None):
        nu = time.time()
        with self.slot:
            minuut = self.minuten.setdefault(int(nu) // 60 * 60, {"net": [], "accu": [], "soc": [], "zon": []})
            if p1:
                self.p1.gelukt(p1, nu)
                self.opslag.meld_netbron(nu, p1.get("bron", "p1"))
                if p1["net_w"] is not None:
                    minuut["net"].append(p1["net_w"])
            if accu:
                self.accu.gelukt(accu, nu)
                minuut["accu"].append(accu["vermogen_w"])
                minuut["soc"].append(accu["soc"])
            if zonnig:
                self.zon.gelukt(zonnig, nu)
                self.opslag.meld_zonbron(nu, self.cfg["zon"]["serienummer"])
                minuut["zon"].append(zonnig["vermogen_w"])
            stand = self.standen.setdefault(int(nu) // KWARTIER * KWARTIER, {})
            for bron in (p1, accu, zonnig):
                for t in TELLERS:
                    if bron and bron.get(t) is not None:
                        stand.setdefault(t, bron[t])
            if nu - self.laatste_opslag >= self.cfg["opslaan_elke_minuten"] * 60:
                self._schrijf()

    def _schrijf(self, alles=False):
        """Schrijf in één keer weg, zodat de schijven niet elke paar seconden werk krijgen."""
        nu = time.time()
        huidig = None if alles else int(nu) // 60 * 60  # de lopende minuut is nog niet compleet
        klaar = [ts for ts in self.minuten if ts != huidig]
        vermogens = [(ts, _gem(m["net"]), _gem(m["accu"]), _gem(m["soc"]), _gem(m["zon"]))
                     for ts, m in ((ts, self.minuten[ts]) for ts in klaar)]
        self.opslag.bewaar(vermogens, [(ts,) + tuple(s.get(t) for t in TELLERS) for ts, s in self.standen.items()])
        for ts in klaar:
            del self.minuten[ts]
        self.standen = {}
        self.laatste_opslag = nu

    # --- opvragen -----------------------------------------------------------

    def live(self):
        nu = time.time()
        with self.slot:
            uit = {"versie": VERSIE, "bijwerkfout": self.bijwerkfout, "nu": int(nu), "simulatie": self.cfg["simulatie"], "bezig": self.bezig,
                   "eerste_dag": self.opslag.eerste_dag(), "contract_invullen": self.cfg["prijs"]["aan"] and not self._contract()}
            for naam, bron, interval in (("p1", self.p1, self.cfg["p1"]["interval"]),
                                         ("batterij", self.accu, self.cfg["batterij"]["interval"]),
                                         ("zon", self.zon, self.cfg["zon"]["interval"])):
                # Een oude waarde nooit als actueel tonen
                vers = bron.data is not None and nu - bron.ts < max(30, 3 * interval)
                uit[naam] = {"ingesteld": self.cfg["simulatie"] or bool(self.cfg[naam]["ip"]),
                             "data": bron.data if vers else None, "ts": int(bron.ts), "fout": bron.fout}
            zoncfg = self.cfg["zon"]
            uit["zon"].update(geen=zoncfg["geen"], aantal=zoncfg["aantal"], wp=zoncfg["wp"])
            if zoncfg["geen"]:
                uit["zon"]["ingesteld"] = False
            via = not self.cfg["simulatie"] and not self.cfg["p1"]["ip"] and bool(self.p1.data)
            if via:
                uit["p1"]["ingesteld"] = True
                if nu - self.p1.ts < max(30, 3 * self.cfg["batterij"]["interval"]):
                    uit["p1"]["data"] = self.p1.data
            uit["p1"]["via_batterij"] = via
            uit["p1"]["richting_bevestigd"] = not via or self.netteken.bevestigd
            uit["batterij"]["richting_bevestigd"] = self.cfg["simulatie"] or self.teken.bevestigd
            return uit

    def details(self):
        """Extra gegevens van de batterij; hooguit eens per tien seconden echt opgevraagd."""
        with self.slot:
            sim, ip, poort = self.cfg["simulatie"], self.cfg["batterij"]["ip"], self.cfg["batterij"]["poort"]
            accu = self.accu.data
        if sim:
            ruw = dict(DETAILS, **{k: accu[k] for k in ("geladen_kwh", "ontladen_kwh", "soc")}) if accu else {}
            return {"ingesteld": True, "details": batterij.samenvatting(ruw)}
        if not ip:
            return {"ingesteld": False, "details": {}}
        with self.batterijslot:
            ts, van, ruw = self.details_cache
            if van != (ip, poort) or time.time() - ts > 10:
                ruw = batterij.lees_details(ip, poort)
                self.details_cache = (time.time(), (ip, poort), ruw)
        return {"ingesteld": True, "details": batterij.samenvatting(ruw)}

    def totalen(self, soort, dag):
        with self.slot:
            self._schrijf()
            standen, ts = {}, 0
            for bron in (self.p1, self.accu, self.zon):
                if bron.data:
                    standen.update({t: bron.data[t] for t in TELLERS if bron.data.get(t) is not None})
                    ts = max(ts, int(bron.ts))
            laatste = (ts, standen) if standen else None
            uit = self.opslag.totalen(soort, dag, laatste)
            uit["kosten"] = self._kosten(uit["van"], uit["tot"], laatste) if self._contract() else None
            uit["opbrengst"] = self._opbrengst(dag, laatste) if self._contract() else None
            return uit if self.cfg["simulatie"] else self._vul_opwek_aan(uit)

    def _opbrengst(self, dag, laatste):
        """Opbrengst van de batterij over de dag, week, maand, het kwartaal en het jaar rond 'dag', en wat er nu nog in zit."""
        nu = int(time.time())
        vandaag, morgen = (grenzen("dag", datetime.fromtimestamp(nu).strftime("%Y-%m-%d"))[i] for i in (0, -1))
        meting, (prijs, aantal) = self.opslag.eerste_batterijstand(), self.opslag.prijsstand(vandaag)
        if meting is None:
            return None
        if prijs is None:  # de allereerste prijzen zijn die van vandaag
            prijs = self.opslag.prijsstand(morgen)[0]
        if prijs is None:
            return None
        begin = max(meting // UUR * UUR, prijs)
        op, af = ((laatste[1].get(t) if laatste else None) or 0 for t in ("geladen_kwh", "ontladen_kwh"))
        # De batterij telt zelf al sinds de installatie; met weinig kWh zegt de verhouding nog niets.
        gemeten = op >= 80 and 0.6 <= af / op <= 1
        rendement = round(af / op, 2) if gemeten else 0.85
        # Alles tot vandaag verandert bijna nooit: eens per uur opnieuw rekenen is genoeg.
        sleutel = (self.opslag, vandaag, nu // UUR, begin, aantal, rendement, json.dumps(self._contract(), sort_keys=True))
        if self.opbrengst_cache[0] != sleutel:
            uren = self.opslag.batterij_met_prijs(begin, vandaag, laatste) if begin < vandaag else []
            self.opbrengst_cache = (sleutel, prijzen.opbrengst(self._contract(), uren, rendement))
        oud, voorraad = self.opbrengst_cache[1]
        uren = self.opslag.batterij_met_prijs(max(begin, vandaag), morgen, laatste)
        nieuw, (kwh, waarde) = prijzen.opbrengst(self._contract(), uren, rendement, voorraad)
        dagen = dict(oud, **nieuw)
        uit = {"vanaf": begin, "rendement": rendement, "rendement_gemeten": gemeten, "voorraad_kwh": round(kwh, 3), "voorraad_kosten": round(waarde, 4)}
        for soort in ("dag", "week", "maand", "kwartaal", "jaar"):
            randen = grenzen(soort, dag)
            van, tot = (datetime.fromtimestamp(t).strftime("%Y-%m-%d") for t in (randen[0], randen[-1]))
            rijen = [d for datum, d in dagen.items() if van <= datum < tot]
            uit[soort] = dict({k: round(sum(d[k] for d in rijen), 4) for k in prijzen.OPBRENGST}, van=randen[0], tot=randen[-1]) if rijen else None
        return uit

    def _kosten(self, van, tot, laatste):
        uren, onvolledig = self.opslag.net_met_prijs(van, tot, laatste)
        if not uren:
            return None
        # Vaste kosten tellen per dag, vanaf de eerste meting tot en met vandaag.
        eerste = int(datetime.strptime(self.opslag.eerste_dag(), "%Y-%m-%d").timestamp())
        uit = prijzen.rekening(self._contract(), uren, max(van, eerste), min(tot, grenzen("dag", str(datetime.now().date()))[-1]))
        uit.update(onvolledig=onvolledig, vanaf=eerste if eerste > van else None)
        return uit

    def _vul_opwek_aan(self, uit):
        """Tel bij maand en jaar de opwek van vóór het koppelen op, als die is ingevuld."""
        vooraf = self.cfg["zon"]["vooraf"]
        extra = vooraf.get(_sleutel(uit["soort"], uit["van"]))
        if uit["soort"] == "kwartaal":
            begin = datetime.fromtimestamp(uit["van"])
            maanden = [m for m in (datetime(begin.year, begin.month + n, 1).timestamp() for n in range(3)) if _sleutel("maand", m) in vooraf]
            if maanden:
                extra = sum(vooraf[_sleutel("maand", m)] for m in maanden)
                uit["opwek_vanaf"] = int(maanden[0]) if maanden[0] > uit["van"] else None
        uit["opwek_aangevuld"] = extra is not None and uit["totaal"]["opwek_kwh"] is not None
        if uit["opwek_aangevuld"]:
            uit["totaal"]["opwek_kwh"] = round(uit["totaal"]["opwek_kwh"] + extra, 3)
        if uit["soort"] == "jaar":
            for v in uit["vakjes"]:
                extra = vooraf.get(_sleutel("maand", v["ts"]))
                if extra is not None and v["opwek_kwh"] is not None:
                    v["opwek_kwh"] = round(v["opwek_kwh"] + extra, 3)
        return uit

    def zonoverzicht(self):
        """Opwek van deze maand en dit jaar. De omvormer zelf kent alleen een totaal sinds de installatie."""
        vandaag = datetime.now().strftime("%Y-%m-%d")
        uit = {}
        for soort in ("maand", "jaar"):
            t = self.totalen(soort, vandaag)
            # 'onvolledig': de zonnepanelen zijn pas tijdens deze periode gekoppeld.
            uit[soort] = {"kwh": t["totaal"]["opwek_kwh"], "vanaf": t["zon_vanaf"], "onvolledig": t["zon_vanaf"] is not None,
                          "aangevuld": t.get("opwek_aangevuld", False)}
        return uit

    def zet_beginstand(self, standen):
        """standen: {"maand": kWh, "jaar": kWh} volgens de SolarEdge-app, op dit moment."""
        with self.slot:
            oud, nu = self.cfg["zon"]["vooraf"], time.time()
            self.cfg["zon"]["vooraf"] = {}  # meet eerst wat de app zelf al heeft geteld
            nieuw = dict(oud)
            try:
                for soort, kwh in standen.items():
                    t = self.totalen(soort, datetime.fromtimestamp(nu).strftime("%Y-%m-%d"))
                    if t["zon_vanaf"] is not None:
                        nieuw[_sleutel(soort, nu)] = round(max(0, kwh - (t["totaal"]["opwek_kwh"] or 0)), 3)
            finally:
                self.cfg["zon"]["vooraf"] = oud
            self.cfg["zon"]["vooraf"] = nieuw
            bewaar_config(self.config_pad, self.cfg)
        return self.zonoverzicht()

    def verloop(self, dag):
        with self.slot:
            self._schrijf()
            return self.opslag.verloop(dag)

    def instellingen(self):
        """Voor het instelscherm; het token gaat nooit naar de browser."""
        with self.slot:
            p1, b = self.cfg["p1"], self.cfg["batterij"]
            return {"versie": VERSIE, "bijwerkstatus": self.bijwerkstatus, "simulatie": self.cfg["simulatie"],
                    "p1": {"ip": p1["ip"], "api": p1["api"], "gekoppeld": bool(p1["ip"])},
                    "batterij": {"ip": b["ip"]}, "zon": {k: self.cfg["zon"][k] for k in ("ip", "geen", "aantal", "wp")},
                    "prijs": {k: self.cfg["prijs"][k] for k in self.cfg["prijs"] if k != "btw_pct"}}


def _sleutel(soort, ts):
    return datetime.fromtimestamp(ts).strftime({"maand": "%Y-%m", "jaar": "%Y"}.get(soort, "geen"))


def _gem(waarden):
    return sum(waarden) / len(waarden) if waarden else None
