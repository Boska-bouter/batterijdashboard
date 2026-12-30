"""Leest periodiek de meters uit, houdt de laatste waarden bij en bewaart ze."""
import bisect
import copy
import json
import logging
import os
import threading
import time
import uuid
from datetime import date, datetime, timedelta

from . import VERSIE, aandacht, batterij, beurten, homebridge, homewizard, jaren, omzet, prijzen, zelf, zon
from .opslag import KWARTIER, TELLERS, UUR, Opslag, grenzen
from .simulatie import DETAILS, Simulatie, uurprijs
from .verbruikers import (GROEPEN, KLEIN, MAX_GROEPEN, MAX_METINGEN, Schakelmeter, raad_groep, schatting, seizoen, set_vermogen,
                          uren_per_jaar, vensters, verdeel)

log = logging.getLogger("energie")

STANDAARD = {
    "poort": 8585,
    "simulatie": True,
    "p1": {"ip": "", "api": "v2", "token": "", "vingerafdruk": "", "interval": 5},
    # Sinds wanneer de tellers van de slimme meter en de gasmeter lopen; leeg als dat niet bekend is.
    "meters": {"sinds": ""},
    # Totalen van energierekeningen: {"van", "tot", "afname", "levering", "gas"}; stroom in kWh, gas in m³; 'tot' telt zelf niet meer mee.
    "rekeningen": [],
    # teken: "auto", "plus_is_laden" of "plus_is_ontladen"
    "batterij": {"ip": "", "poort": 502, "interval": 15, "teken": "auto", "net_teken": "auto"},
    "zon": {"ip": "", "poort": 1502, "unit": 1, "serienummer": "", "interval": 15,
            "geen": False, "aantal": None, "wp": None,  # geen: dit huis heeft geen zonnepanelen
            "vooraf": {}},  # opwek van vóór het koppelen, bijvoorbeeld {"2026-12": 40.0, "2026": 1800.0}
    # Alles in euro en inclusief btw; inkoop en belasting per kWh, vermindering per jaar. None: nog in te vullen.
    # Belasting en vermindering zijn landelijk (eerste schijf); die van 2027 waren in december 2026 nog voorlopig.
    "prijs": {"aan": True, "btw_pct": 21, "inkoop": None, "belasting": {"2026": 0.1108, "2027": 0.1065},
              "levering_maand": None, "netbeheer_jaar": None, "vermindering": {"2026": 628.96, "2027": 628.69}},
    # Alleen om te lezen welke stekkers aan staan. Zonder gebruiker: Homebridge zonder aanmelden.
    "homebridge": {"ip": "", "poort": 8581, "gebruiker": "", "wachtwoord": "", "interval": 10, "vanaf": None},
    # stekkers: {id: {"naam", "watt", "meetellen"}}; hand: {id: {"naam", "watt", "uren"} of {"naam", "kwh_jaar"}}
    # of hand: {"naam", "keer", "per": "dag"/"week", "kwh_beurt", "van", "tot", eventueel "van2", "tot2", "nacht": zelf beurten herkennen}
    # sets: {id: {"naam", "groep", "watt", "stekkers": [id]}} van stekkers die altijd samen schakelen en als geheel worden gemeten.
    "verbruikers": {"stekkers": {}, "hand": {}, "sets": {}, "groepen": GROEPEN},
    # Slijtage per ontladen kWh = prijs / (cycli x capaciteit). De capaciteit is de hoogste die de batterij zelf heeft gemeld.
    "slijtage": {"prijs": None, "cycli": None, "capaciteit": None},
    # stil: {aandachtspunt: tot wanneer het niet wordt gemeld}; nacht: verbruik dat de gebruiker normaal noemt.
    "aandacht": {"stil": {}, "nacht": None},
    "opslaan_elke_minuten": 5,
}
# Alleen voor de gesimuleerde data, zolang er geen eigen contract is ingevuld.
VOORBEELDCONTRACT = {"inkoop": 0.02, "levering_maand": 6.0, "netbeheer_jaar": 450.0}


MAX_VOORAF = 92 * 86400  # zo lang mogen nieuwe meters er al hangen vóór de eerste meting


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


def _tijdvensters(h):
    """Een apparaat met een tweede tijdvenster als twee apparaten met elk één venster."""
    return [h] + ([dict(h, van=h["van2"], tot=h["tot2"])] if "van2" in h else [])


def _spreid(delen, punten, prijs, gemiddeld, begin, eind, kwh):
    """Verdeel kWh gelijk over een stuk tijd en tel het op bij 'delen'; alleen wat binnen de punten valt telt. Geeft de kosten."""
    bedrag, per_s, t, stop = 0, kwh / float(eind - begin), max(begin, punten[0]), min(eind, punten[-1])
    while t < stop:
        i, uur = bisect.bisect_right(punten, t) - 1, int(t // UUR * UUR)
        tot = min(stop, uur + UUR, punten[i + 1])
        delen[i] += per_s * (tot - t)
        bedrag += per_s * (tot - t) * prijs.get(uur, gemiddeld or 0)
        t = tot
    return bedrag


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
        self.zelf_cache = (None, None)
        self.wacht_cache = (None, None)
        self.ronde = None
        self.bijwerkfout = None
        self.bijwerkstatus = "De app is net gestart en kijkt over een halve minuut of er een nieuwe versie klaarstaat."
        self.opslag = None
        self.stekkertijd = {}
        self.omzet, self.omzet_uren = {}, {}  # verlies bij omzetten per richting, en het batterijgebruik per uur

    # --- starten en stoppen -------------------------------------------------

    def start(self):
        with self.slot:
            sim = self.cfg["simulatie"]
            self.p1, self.accu, self.zon = Bron(), Bron(), Bron()
            self.teken = Tekenbepaler(self.cfg["batterij"]["teken"])
            self.netteken = Tekenbepaler(self.cfg["batterij"]["net_teken"])
            self.minuten, self.standen, self.laatste_opslag = {}, {}, time.time()
            self.begonnen = time.time()
            self.schakelmeter = Schakelmeter(self.cfg["batterij"]["interval"] if self.cfg["batterij"]["ip"] else self.cfg["p1"]["interval"])
            self.stekkers, self.stekkeruitleg = Bron(), {}
            self.homebridge = None
            self.bezig = sim
            self.huiskant, self.huiskant_proef = None, 0  # register van de batterij, en vanaf wanneer het zoeken ernaar zin heeft
            if sim:
                self.omzet, self.omzet_uren = {}, {}
            self.prijsfout = None
            # Aparte bestanden: verzonnen data komt nooit bij echte metingen terecht.
            self.opslag = Opslag(os.path.join(self.datamap, "simulatie.db" if sim else "energie.db"))
            self.ronde = threading.Event()
            taken = [self._simuleer] if sim else [self._lees_p1, self._lees_batterij, self._lees_zon, self._haal_prijzen,
                                                      self._lees_stekkers, self._volg_nachten, self._volg_omzet]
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
                    data = batterij.lees(cfg["ip"], cfg["poort"], self.huiskant)
                    if self.huiskant is None and abs(data["vermogen_ruw"]) >= omzet.AAN and time.time() >= self.huiskant_proef:
                        self.huiskant = batterij.proef_huiskant(cfg["ip"], cfg["poort"], data["vermogen_ruw"])
                        self.huiskant_proef = time.time() + 6 * UUR
                        log.info("Vermogen van de batterij aan de kant van het huis: %s", "register %d" % self.huiskant if self.huiskant else "niet gevonden")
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
            kant = data.pop("huiskant_ruw", None)
            if kant is False:
                self.huiskant = None
            elif kant is not None:
                data["huiskant_w"] = 0 if abs(data["vermogen_w"]) < omzet.RUST else kant if data["vermogen_w"] > 0 else -kant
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

    def _lees_stekkers(self, ronde):
        """Loopt altijd mee, zodat koppelen de andere meters niet hoeft te onderbreken."""
        def doe():
            with self.slot:
                cfg = dict(self.cfg["homebridge"])
                if not cfg["ip"]:
                    self.homebridge = None
                    return
                if self.homebridge is None:
                    self.homebridge = homebridge.Homebridge(cfg)
                    self.stekkers = Bron()
                verbinding = self.homebridge
                if isinstance(self.stekkers.fout, homebridge.AanmeldFout):
                    return  # pas weer na opnieuw koppelen
            try:
                lijst = verbinding.stekkers()
            except homebridge.HomebridgeFout as e:
                with self.slot:
                    if verbinding is self.homebridge:
                        self.stekkers.mislukt(e)
                        if isinstance(e, homebridge.AanmeldFout):
                            self.stekkers.fout = e
                return
            with self.slot:
                if verbinding is self.homebridge:
                    self._verwerk_stekkers(lijst, time.time())
        self._herhaal(ronde, self.cfg["homebridge"]["interval"], doe)

    def _telt_mee(self, stekker):
        """De keuze van de gebruiker gaat voor; anders telt alles mee wat niet zeker een scene of instelling is."""
        eigen = self.cfg["verbruikers"]["stekkers"].get(stekker["id"], {})
        if eigen.get("meetellen") is not None:
            return eigen["meetellen"]
        return not stekker.get("geen_stekker")

    def _verwerk_stekkers(self, lijst, nu):
        vorige = {s["id"]: s["aan"] for s in self.stekkers.data or []}
        toen, gat = self.stekkers.ts, nu - self.stekkers.ts
        # Na een onderbreking is niet bekend wanneer er is geschakeld: dan niets tellen of meten.
        if vorige and gat <= max(60, 3 * self.cfg["homebridge"]["interval"]):
            for s in lijst:
                was = vorige.get(s["id"])
                if was:
                    sleutel = (int(toen) // UUR * UUR, s["id"])
                    self.stekkertijd[sleutel] = self.stekkertijd.get(sleutel, 0) + gat
                if was is not None and s["aan"] is not None and was != s["aan"] and (
                        self._telt_mee(s) or s.get("type") == "stopcontact"):
                    # Een scene die schakelt verbruikt zelf niets. Een echt stopcontact dat niet meetelt verstoort de meting wel.
                    self.schakelmeter.wissel(toen, nu, s["id"], s["aan"])
                    self.stekkeruitleg.pop(s["id"], None)
        self.stekkers.gelukt(lijst, nu)
        for ts, id_, watt, uitleg in self.schakelmeter.klaar(nu, {"set:" + i: s["stekkers"] for i, s in self.cfg["verbruikers"]["sets"].items()}):
            if watt is None:
                self.stekkeruitleg[id_] = "Laatste keer schakelen niet gemeten. " + uitleg
            else:
                self.opslag.bewaar_meting(ts, id_, watt)
                self.stekkeruitleg.pop(id_, None)

    def _huis_nu(self, nu):
        """(huisverbruik in watt van dit moment, of de panelen zijn meegeteld), alleen met verse cijfers. Anders None."""
        def vers(bron, naam):
            return bron.data is not None and nu - bron.ts <= max(20, 1.5 * self.cfg[naam]["interval"])
        via = "p1" if self.cfg["p1"]["ip"] else "batterij"
        if not vers(self.p1, via) or self.p1.data["net_w"] is None:
            return None
        watt = self.p1.data["net_w"]
        if self.cfg["batterij"]["ip"]:
            if not vers(self.accu, "batterij"):
                return None
            watt -= self.accu.data["vermogen_w"]
        met_zon = vers(self.zon, "zon")  # in het donker geeft de omvormer vaak geen antwoord
        return watt + (self.zon.data["vermogen_w"] if met_zon else 0), met_zon

    def _meet_huis(self, nu):
        """Voor het schatten per stekker."""
        huis = self._huis_nu(nu)
        if huis:
            self.schakelmeter.meet(nu, *huis)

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
            minuut = self.minuten.setdefault(int(nu) // 60 * 60, {"net": [], "accu": [], "soc": [], "zon": [], "kant": []})
            if p1:
                self.p1.gelukt(p1, nu)
                self.opslag.meld_netbron(nu, p1.get("bron", "p1"))
                if p1["net_w"] is not None:
                    minuut["net"].append(p1["net_w"])
            if accu:
                self.accu.gelukt(accu, nu)
                self._onthoud_capaciteit(accu.get("capaciteit_kwh"))
                minuut["accu"].append(accu["vermogen_w"])
                minuut["soc"].append(accu["soc"])
                if accu.get("huiskant_w") is not None:
                    minuut["kant"].append(accu["huiskant_w"])
            if zonnig:
                self.zon.gelukt(zonnig, nu)
                self.opslag.meld_zonbron(nu, self.cfg["zon"]["serienummer"])
                minuut["zon"].append(zonnig["vermogen_w"])
            if accu or (p1 and not self.cfg["batterij"]["ip"]):
                self._meet_huis(nu)
            stand = self.standen.setdefault(int(nu) // KWARTIER * KWARTIER, {})
            for bron in (p1, accu, zonnig):
                for t in TELLERS:
                    if bron and bron.get(t) is not None:
                        stand.setdefault(t, bron[t])
            if nu - self.laatste_opslag >= self.cfg["opslaan_elke_minuten"] * 60:
                self._schrijf()

    def _onthoud_capaciteit(self, kwh):
        """De hoogste stand is die van een nieuwe batterij; zo verandert de slijtage per kWh niet als de batterij ouder wordt."""
        cfg = self.cfg["slijtage"]
        if kwh and not self.cfg["simulatie"] and 0.5 <= kwh <= 100 and kwh >= (cfg["capaciteit"] or 0) + 0.05:
            cfg["capaciteit"] = kwh
            bewaar_config(self.config_pad, self.cfg)

    def _schrijf(self, alles=False):
        """Schrijf in één keer weg, zodat de schijven niet elke paar seconden werk krijgen."""
        nu = time.time()
        huidig = None if alles else int(nu) // 60 * 60  # de lopende minuut is nog niet compleet
        klaar = [ts for ts in self.minuten if ts != huidig]
        vermogens = [(ts, _gem(m["net"]), _gem(m["accu"]), _gem(m["soc"]), _gem(m["zon"]))
                     for ts, m in ((ts, self.minuten[ts]) for ts in klaar)]
        self.opslag.bewaar(vermogens, [(ts,) + tuple(s.get(t) for t in TELLERS) for ts, s in self.standen.items()])
        # Alleen als elke meting van die minuut er een heeft; anders zijn de twee kanten niet te vergelijken.
        self.opslag.bewaar_huiskant([(ts, _gem(m["kant"])) for ts, m in ((ts, self.minuten[ts]) for ts in klaar) if m["kant"] and len(m["kant"]) == len(m["accu"])])
        self.opslag.bewaar_aan(self.stekkertijd)
        self.stekkertijd = {}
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
            uit["p1"]["sinds"] = None if self.cfg["simulatie"] else self.cfg["meters"]["sinds"] or None
            uit["p1"]["richting_bevestigd"] = not via or self.netteken.bevestigd
            uit["batterij"]["richting_bevestigd"] = self.cfg["simulatie"] or self.teken.bevestigd
            uit["stekkers"] = {"ingesteld": bool(self.cfg["homebridge"]["ip"]), "ts": int(self.stekkers.ts)}
            uit["aandacht"] = []
            if not self.cfg["simulatie"]:
                try:
                    if uit["zon"]["ingesteld"] and not uit["zon"]["ts"]:
                        uit["zon"]["ts"] = self.opslag.laatste_zonmeting() or 0
                    uit["aandacht"] = self._aandacht(nu, uit["zon"]["ts"])
                except Exception:  # een waarschuwing mag de cijfers zelf nooit in de weg zitten
                    log.exception("Onverwachte fout bij de aandachtspunten")
            return uit

    # --- aandachtspunten ------------------------------------------------------

    def _aandacht(self, nu, zon_ts):
        """[{"id", "titel", "tekst", ...}] van wat er nu niet klopt en niet is weggedrukt."""
        cfg, uit = self.cfg, []

        def meld(id_, titel, *tekst, **meer):
            if cfg["aandacht"]["stil"].get(id_, 0) <= nu:
                uit.append(dict(meer, id=id_, titel=titel, tekst=[t for t in tekst if t]))

        def stil(bron, na):
            return nu - max(bron.ts, self.begonnen) > na
        batterij_stil = bool(cfg["batterij"]["ip"]) and stil(self.accu, max(aandacht.METER_STIL, 5 * cfg["batterij"]["interval"]))
        if cfg["p1"]["ip"] and stil(self.p1, max(aandacht.METER_STIL, 5 * cfg["p1"]["interval"])):
            meld("p1", "De P1-meter geeft geen nieuwe cijfers", aandacht.laatste_meting(self.p1.ts, nu), self.p1.fout)
        if batterij_stil:
            meld("batterij", "De batterij geeft geen nieuwe cijfers", aandacht.laatste_meting(self.accu.ts, nu), self.accu.fout)
        if cfg["zon"]["ip"] and aandacht.overdag(nu) and nu - max(zon_ts, self.begonnen) > aandacht.ZON_STIL:
            meld("zon", "De zonnepanelen geven geen nieuwe cijfers", aandacht.laatste_meting(zon_ts, nu),
                 "Overdag hoort er steeds een nieuwe meting te komen. Kijk of de omvormer aanstaat en of het netwerk werkt.")
        if cfg["homebridge"]["ip"] and (isinstance(self.stekkers.fout, homebridge.AanmeldFout) or stil(self.stekkers, aandacht.STEKKERS_STIL)):
            meld("stekkers", "Homebridge geeft de stekkers niet door", aandacht.laatste_meting(self.stekkers.ts, nu),
                 str(self.stekkers.fout or ""), "Zolang dit duurt, telt het verbruik van je stekkers niet mee.")
        if self.zon.data and self.zon.data.get("storing") and nu - self.zon.ts < aandacht.ZON_STIL:
            meld("storing-zon", "De omvormer van je zonnepanelen meldt een storing", "Kijk op het scherm van de omvormer of in de app van SolarEdge wat er aan de hand is.")
        if self.accu.data and self.accu.data.get("storingen") and not batterij_stil:
            tekst = ", ".join(self.accu.data["storingen"])
            meld("storing-batterij " + tekst, "De batterij meldt een storing", "De batterij geeft door: %s." % tekst)
        for punt in self._wacht(nu)["punten"]:
            meld(punt["id"], punt["titel"], *punt["tekst"], **{k: w for k, w in punt.items() if k not in ("id", "titel", "tekst")})
        return uit

    def _wacht(self, nu):
        """De controles die in de geschiedenis kijken. Eens per uur, en zodra de nacht voorbij is, is vaak genoeg."""
        nacht = self.cfg["aandacht"]["nacht"]
        sleutel = (self.opslag, int(nu + 2400) // UUR, json.dumps(nacht))
        if self.wacht_cache[0] != sleutel:
            self._schrijf()
            uit = {"punten": []}
            for controle in (self._nachtverbruik, self._dag_zonder_zon, self._zon_vorig_jaar):
                controle(datetime.fromtimestamp(nu), uit)
            self.wacht_cache = (sleutel, uit)
        return self.wacht_cache[1]

    def _nachtverbruik(self, nu, uit):
        """Gemiddeld huisverbruik van 2:00 tot 5:00 uur, vergeleken met de nachten ervoor."""
        geen_zon = self.cfg["zon"]["geen"]
        begin = self.opslag.huis_vanaf(geen_zon)
        if begin is None:
            uit["nachten"] = None
            return
        laatst = nu.date() if nu.hour * 60 + nu.minute >= 315 else nu.date() - timedelta(days=1)
        nachten, laatste, los = [], self._laatste(), {}
        if self._nachtapparaten():
            # Een beurt van de vaatwasser of wasmachine is niet vreemd. Die is pas bekend als er in de hele nacht is gezocht.
            gezocht, gevonden = self._beurten()
            if str(laatst) not in gezocht:
                laatst -= timedelta(days=1)
            for b in gevonden:
                if b["apparaten"] != []:
                    los.update({int(u): los.get(int(u), 0) + kwh for u, kwh in b["uren"].items()})
        for n in range(22):
            d = datetime.combine(laatst - timedelta(days=n), datetime.min.time())
            nachten.append((int(d.replace(hour=2).timestamp()), int(d.replace(hour=5).timestamp())))
        watt = []
        for van, tot in nachten:
            kwh = self.opslag.huis_per_vak([van, tot], laatste, geen_zon)[0][0] if van >= begin and self.opslag.gemeten(van, tot) else None
            zonder = sum(los.get(u, 0) for u in range(van, tot, UUR))
            watt.append(None if kwh is None else max(0, kwh - zonder) * 3600000.0 / (tot - van))
        uit["nachten"] = len([w for w in watt if w is not None])
        eigen = self.cfg["aandacht"]["nacht"]
        eigen = eigen["watt"] if eigen and eigen["dag"] >= str(laatst - timedelta(days=21)) else 0
        hoog = aandacht.nacht(watt, eigen)
        if not hoog:
            return
        punt = {"id": "nacht %s" % laatst, "titel": "Vannacht meer verbruik dan normaal", "normaal": True, "tekst": [
            "Tussen 2:00 en 5:00 uur gebruikte je huis gemiddeld %d W. Normaal is dat ongeveer %d W, gemeten over de laatste %d nachten."
            % (round(hoog[0]), round(hoog[1]), aandacht.NACHTEN)], "watt": round(hoog[0], 1)}
        if laatst < nu.date():
            punt["titel"] = "Vorige nacht meer verbruik dan normaal"
        if any(u in los for u in range(*nachten[0], UUR)):
            punt["tekst"].append("De beurten van de vaatwasser en de wasmachine zijn hier niet meegeteld.")
        else:
            punt.update(self._nachtgroep(nachten, watt, hoog[0] - hoog[1]))
        uit["punten"].append(punt)

    def _nachtgroep(self, nachten, watt, extra):
        """Welke groep het verschil verklaart, als dat voor minstens de helft uit één groep komt."""
        vanaf = (self.cfg["homebridge"]["vanaf"] or 0) if self.cfg["homebridge"]["ip"] else 0
        eerder = [n for n, w in zip(nachten[1:], watt[1:]) if w is not None and n[0] >= vanaf][:7]
        if not eerder or nachten[0][0] < vanaf:
            return {}
        _, nu, apparaten = self._per_groep(*nachten[0])
        toen = [self._per_groep(*n) for n in eerder]
        uren = (nachten[0][1] - nachten[0][0]) / 3600000.0
        stijging = {g: (k - sum(t[1][g] for t in toen) / len(toen)) / uren for g, k in nu.items()}
        groep = max(stijging, key=stijging.get)
        if stijging[groep] < 0.5 * extra:
            return {}
        if not groep:
            return {"groep": "", "groepnaam": "Overig", "erbij": "Dat verklaart de app nog niet: de apparaten in je lijst gebruikten ongeveer evenveel als anders."}
        uit = {"groep": groep, "groepnaam": next(g["naam"] for g in self.cfg["verbruikers"]["groepen"] if g["id"] == groep)}
        # Een stekker die nu de hele nacht aan stond en anders meestal niet.
        def aan(lijst, id_):
            return sum(a["uren_aan"] for a in lijst if a["id"] == id_) / 3.0
        lang = [a for a in apparaten if a["soort"] == "stekker" and a["groep"] == groep and a["meetellen"] and a["watt"]
                and aan(apparaten, a["id"]) > 0.9 and sum(aan(t[2], a["id"]) for t in toen) / len(toen) < 0.5]
        if lang:
            uit["erbij"] = "%s stond de hele nacht aan." % max(lang, key=lambda a: a["watt"])["naam"]
        return uit

    def _dag_zonder_zon(self, nu, uit):
        """Gisteren gaf de omvormer wel antwoord, maar geen stroom."""
        if not self.cfg["zon"]["ip"]:
            return
        van, tot = (grenzen("dag", str(nu.date() - timedelta(days=1)))[i] for i in (0, -1))
        op, onder = aandacht.zonnetijd((van + tot) // 2)
        aantal, opwek = self.opslag.opwek_tussen(int(op), int(onder))
        if aantal >= 8 and opwek is not None and opwek < 0.05:
            uit["punten"].append({"id": "geen-zon %s" % (nu.date() - timedelta(days=1)), "titel": "De zonnepanelen leverden gisteren niets", "tekst": [
                "De omvormer gaf wel antwoord, maar er kwam de hele dag geen stroom uit.",
                "Bij sneeuw of heel donker weer kan dat. Gebeurt het vaker, kijk dan of de groep van de zonnepanelen in de meterkast aanstaat en of de omvormer een melding geeft."]})

    def _zon_vorig_jaar(self, nu, uit):
        """De vorige maand vergeleken met dezelfde maand een jaar eerder, als beide helemaal zijn gemeten."""
        begin = self.opslag.zon_vanaf() if self.cfg["zon"]["ip"] else None
        if begin is None:
            return
        b = datetime.fromtimestamp(begin)
        eerste = b if b == datetime(b.year, b.month, 1) else datetime(b.year + b.month // 12, b.month % 12 + 1, 1)
        uit["zonjaar"] = "%04d-%02d-01" % (eerste.year + 1 + eerste.month // 12, eerste.month % 12 + 1)
        if str(nu.date()) < uit["zonjaar"]:
            return
        maand = nu.date().replace(day=1) - timedelta(days=1)
        laatste, kwh = self._laatste(), []
        for jaar in (maand.year, maand.year - 1):
            randen = grenzen("maand", "%04d-%02d-01" % (jaar, maand.month))
            kwh.append(self.opslag.totalen("maand", "%04d-%02d-01" % (jaar, maand.month), laatste)["totaal"]["opwek_kwh"] if randen[0] >= begin else None)
        if None not in kwh and kwh[1] >= 10 and kwh[0] < 0.6 * kwh[1]:
            uit["punten"].append({"id": "zon-jaar %s" % str(maand)[:7], "titel": "De zonnepanelen leverden minder dan vorig jaar", "tekst": [
                "Vorige maand leverden ze %d kWh. In dezelfde maand een jaar eerder was dat %d kWh." % (round(kwh[0]), round(kwh[1])),
                "Een deel daarvan is het weer. Kijk of er schaduw of vuil op de panelen is gekomen en of alle panelen nog meedoen."]})

    def druk_weg(self, id_, normaal):
        """Een dag niet melden, of het verbruik van deze nacht normaal noemen."""
        with self.slot:
            nu, cfg = time.time(), self.cfg["aandacht"]
            punt = next((p for p in self._aandacht(nu, self.zon.ts or self.opslag.laatste_zonmeting() or 0) if p["id"] == id_), None)
            if punt is None:
                return {}  # het is intussen al opgelost
            if normaal and punt.get("normaal"):
                cfg["nacht"] = {"watt": punt["watt"], "dag": datetime.fromtimestamp(nu).strftime("%Y-%m-%d")}
            cfg["stil"] = dict({k: t for k, t in cfg["stil"].items() if t > nu}, **{id_: int(nu) + 86400})
            bewaar_config(self.config_pad, self.cfg)
        return {}

    def _bewaking(self):
        """Voor het instelscherm: hoe ver de controles zijn die eerst een tijd moeten meten."""
        if self.cfg["simulatie"]:
            return None
        nu = time.time()
        w, vandaag = self._wacht(nu), datetime.fromtimestamp(nu).date()
        n = w.get("nachten")
        over = None if n is None else max(0, aandacht.NACHTEN + 1 - n)
        zonjaar = w.get("zonjaar")
        return {"zon": bool(self.cfg["zon"]["ip"]), "nachten": aandacht.NACHTEN,
                "nacht_vanaf": None if n is None else str(vandaag + timedelta(days=over)) if over else "",
                "zonjaar_vanaf": None if not zonjaar else zonjaar if zonjaar > str(vandaag) else ""}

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
        return {"ingesteld": True, "details": batterij.samenvatting(ruw), "omzet": self._omzetbeeld()}

    def _laatste(self):
        """(tijd, {teller: stand}) van dit moment, of None."""
        standen, ts = {}, 0
        for bron in (self.p1, self.accu, self.zon):
            if bron.data:
                standen.update({t: bron.data[t] for t in TELLERS if bron.data.get(t) is not None})
                ts = max(ts, int(bron.ts))
        return (ts, standen) if standen else None

    # --- verbruikers ----------------------------------------------------------

    def verbruikers(self, soort):
        """Verbruik per apparaat nu en in de lopende dag, week, maand of het jaar, naast het gemeten huisverbruik."""
        with self.slot:
            hb, eigen = self.cfg["homebridge"], self.cfg["verbruikers"]
            nu = int(time.time())
            uit = {"simulatie": self.cfg["simulatie"], "homebridge": {
                "gekoppeld": bool(hb["ip"]), "ip": hb["ip"], "poort": hb["poort"], "gebruiker": hb["gebruiker"],
                "fout": str(self.stekkers.fout) if self.stekkers.fout else None, "gelezen": bool(self.stekkers.data)}}
            randen = grenzen(soort, datetime.fromtimestamp(nu).strftime("%Y-%m-%d"))
            if self.cfg["simulatie"]:
                return uit
            self._schrijf()
            # Alles telt over dezelfde tijd, anders is het deel van het huisverbruik niet te vergelijken.
            geen_zon = self.cfg["zon"]["geen"]
            huis_vanaf = self.opslag.huis_vanaf(geen_zon)
            van = min(nu - 1, max([randen[0]] + [t for t in (huis_vanaf, hb["vanaf"] if hb["ip"] else None) if t]))
            # De vakjes van de grafiek die al bezig zijn: alleen de tijd tussen 'van' en 'nu'.
            punten = [van] + [r for r in randen if van < r < nu] + [nu]
            huis, stromen = self.opslag.huis_per_vak(punten, self._laatste(), geen_zon) if huis_vanaf else ([None] * (len(punten) - 1), {})
            contract = self._contract()
            prijs = {ts: prijzen.totaalprijs(contract, ts, k) for ts, k in self.opslag.prijzen(van // UUR * UUR, nu).items()} if contract else {}
            gemiddeld = sum(prijs.values()) / len(prijs) if prijs else None
            apparaten = self._apparaten(punten, prijs, gemiddeld)
            huis_nu, bekend = self._huis_nu(nu), [k for k in huis if k is not None]
            uit.update(van=van, later=van > randen[0], huis_kwh=round(sum(bekend), 3) if bekend else None, apparaten=apparaten,
                       groepen=eigen["groepen"], vakjes=self._vakjes(randen, punten, huis), nu=nu, stromen=stromen,
                       beurten=self._beurtenlijst(nu), huis_w=None if huis_nu is None else round(max(0, huis_nu[0])), volledig=bool(huis_nu and (huis_nu[1] or geen_zon)), eigen_pct=self._eigen_pct(van, nu + 1, self._laatste()))
            return uit

    def _apparaten(self, punten, prijs, gemiddeld):
        """Alle apparaten met hun verbruik tussen de punten en de groep waar ze bij horen."""
        eigen = self.cfg["verbruikers"]
        apparaten = self._stekkerlijst(punten, prijs, gemiddeld) if self.cfg["homebridge"]["ip"] else []
        nachten, gevonden = self._beurten() if self._nachtapparaten() else ({}, [])
        apparaten += [self._beurtapparaat(id_, h, punten, prijs, gemiddeld, nachten, gevonden) if "keer" in h else
                      self._handapparaat(id_, h, punten, prijs, gemiddeld) for id_, h in eigen["hand"].items()]
        groepen = [g["id"] for g in eigen["groepen"]]
        in_set = {id_: s for s in eigen["sets"].values() for id_ in s["stekkers"]}
        for a in apparaten:
            keuze = a["groep"] if a["soort"] == "set" else in_set[a["id"]]["groep"] if a["id"] in in_set else eigen["hand" if a["soort"] == "hand" else "stekkers"].get(a["id"], {}).get("groep")
            groep = raad_groep(a["naam"]) if keuze is None else keuze
            a["groep"] = groep if groep in groepen else ""
        verlies = self._omzetregel(punten, prijs, gemiddeld)
        return apparaten + ([dict(verlies, groep="opwek" if "opwek" in groepen else "")] if verlies else [])

    def _per_groep(self, van, tot):
        """(huisverbruik of None, {groep: kWh}, apparaten) tussen twee tijden; "" is Overig, met alles wat niet is toegewezen."""
        huis = self.opslag.huis_per_vak([van, tot], self._laatste(), self.cfg["zon"]["geen"])[0][0]
        apparaten = self._apparaten([van, tot], {}, None)
        per = dict.fromkeys([g["id"] for g in self.cfg["verbruikers"]["groepen"]] + [""], 0.0)
        for a in apparaten:
            if a.get("meetellen", True) and not a.get("set"):
                per[a["groep"]] += sum(a["delen"] or [])
        if huis is not None:
            per[""] += huis - sum(per.values())
        return huis, per, apparaten

    def vergelijk(self, soort, met):
        """De lopende dag, week, maand of het jaar naast een eerdere, allebei geteld tot hetzelfde moment."""
        with self.slot:
            if self.cfg["simulatie"]:
                return {"kan": False, "vanaf": None}
            nu = datetime.fromtimestamp(int(time.time()))
            van, toen_van, toen_tot = _eerder(soort, met, nu)
            hb, huis_vanaf = self.cfg["homebridge"], self.opslag.huis_vanaf(self.cfg["zon"]["geen"])
            uit = {"soort": soort, "met": met, "nu": int(nu.timestamp()), "toen": [toen_van, toen_tot], "kan": False, "vanaf": None}
            if huis_vanaf is None:
                return uit
            begin = max(huis_vanaf, (hb["vanaf"] or 0) if hb["ip"] else 0)
            if toen_van < begin:
                dag = next((nu + timedelta(days=n) for n in range(1, 800) if _eerder(soort, met, nu + timedelta(days=n))[1] >= begin), None)
                return dict(uit, gemeten_sinds=begin, vanaf=dag and dag.strftime("%Y-%m-%d"))
            self._schrijf()
            (huis, per, _), (huis_toen, per_toen, _) = self._per_groep(van, uit["nu"]), self._per_groep(toen_van, toen_tot)
            if huis is None or huis_toen is None:
                return uit
            return dict(uit, kan=True, huis=[round(huis, 4), round(huis_toen, 4)], groepen={g: [round(per[g], 4), round(per_toen[g], 4)] for g in per})

    @staticmethod
    def _vakjes(randen, punten, huis):
        """Alle vakjes van de grafiek; 'deel' wijst naar de cijfers per apparaat en is None waar nog niets is geteld."""
        deel = {bisect.bisect_right(randen, p) - 1: i for i, p in enumerate(punten[:-1])}
        return [{"ts": ts, "deel": deel.get(i), "huis_kwh": round(huis[deel[i]], 4) if i in deel and huis[deel[i]] is not None else None}
                for i, ts in enumerate(randen[:-1])]

    @staticmethod
    def _handapparaat(id_, h, punten, prijs, gemiddeld):
        """Vaste tijden tellen alleen in die uren; de rest is gelijk over de dag verdeeld."""
        nu, delen, kosten = punten[-1], [0.0] * (len(punten) - 1), None
        if "van" in h:
            bedrag = 0
            stukken = vensters(h, punten[0], nu)
            for begin, eind in stukken:
                while begin < eind:
                    i = bisect.bisect_right(punten, begin) - 1
                    uur = int(begin // UUR * UUR)
                    tot = min(eind, uur + UUR, punten[i + 1])
                    kwh = h["watt"] * (tot - begin) / 3600000.0
                    delen[i] += kwh
                    bedrag += kwh * prijs.get(uur, gemiddeld or 0)
                    begin = tot
            nu_w, spreiden = h["watt"] if vensters(h, nu, nu + 1) else 0, False
            kosten = None if gemiddeld is None else bedrag
        else:
            # Het verbruik per jaar valt helemaal in de maanden waarin het apparaat wordt gebruikt.
            watt = h["kwh_jaar"] * 1000.0 / uren_per_jaar(h) if "kwh_jaar" in h else h["watt"] * h["uren"] / 24.0
            stukken = seizoen(h, punten[0], nu)
            nu_w = watt if seizoen(h, nu, nu + 1) else 0
            spreiden = "kwh_jaar" in h or h["uren"] < 24
            delen = [watt * sum(max(0, min(b, t) - max(a, v)) for v, t in stukken) / 3600000.0 for a, b in zip(punten, punten[1:])]
            kosten = None if gemiddeld is None else sum(delen) * gemiddeld
        return dict(h, id=id_, soort="hand", kwh=round(sum(delen), 3), delen=[round(d, 4) for d in delen], nu_w=round(nu_w, 1), gemiddeld=spreiden,
                    kosten=None if kosten is None else round(kosten, 4))

    # --- verlies bij omzetten -----------------------------------------------------

    def _volg_omzet(self, ronde):
        """Vergelijk een paar keer per dag de batterij met de P1-meter, met alle minuten van de laatste vier maanden."""
        if not self.cfg["batterij"]["ip"]:
            return

        def doe():
            with self.slot:
                self._schrijf()
                opslag = self.opslag
            uit = omzet.bepaal(opslag.batterijminuten(int(time.time()) - 120 * 86400))
            uren = opslag.batterij_per_uur(0, omzet.RUST)
            tellers = opslag.batterijtellers(0, int(time.time()))
            for i, richting in enumerate(omzet.RICHTINGEN):
                r = uit[richting]
                if r["model"]:
                    mee = [(tellers[u][i], w[2 + 2 * i] / 60000.0, self._uurverlies(r["model"], w, i)) for u, w in uren.items() if w[0] == 60 and u in tellers]
                    r["cellen"] = omzet.tellers_van_cellen(mee, r["model"], richting)
            with self.slot:
                self.omzet, self.omzet_uren = uit, uren
        self._herhaal(ronde, 6 * UUR, doe)

    @staticmethod
    def _uurverlies(model, uur, i):
        """kWh verlies in één uur uit batterij_per_uur; i is 0 voor ontladen en 1 voor laden."""
        return (model[0] * uur[1 + 2 * i] + model[1] * uur[2 + 2 * i]) / 60000.0

    def _omzetverlies(self):
        """{begin van het uur: (kWh bij ontladen, kWh bij laden)}. Alleen wat ook echt in het gemeten huisverbruik zit."""
        modellen = [r["model"] if r.get("cellen") else None for r in (self.omzet.get(n, {}) for n in omzet.RICHTINGEN)]
        if not any(modellen):
            return {}
        vanaf = max(self.omzet_uren, default=0)
        self.omzet_uren.update(self.opslag.batterij_per_uur(vanaf, omzet.RUST))
        return {u: tuple(self._uurverlies(m, w, i) if m else 0.0 for i, m in enumerate(modellen)) for u, w in self.omzet_uren.items()}

    def _omzet_nu(self):
        """(watt aan de kant van de cellen, watt aan de kant van het huis) van dit moment; het tweede is None zolang het verlies niet bekend is."""
        if self.accu.data is None or time.time() - self.accu.ts > max(30, 3 * self.cfg["batterij"]["interval"]):
            return None, None
        w = self.accu.data["vermogen_w"]
        model = self.omzet.get("laden" if w > 0 else "ontladen", {}).get("model")
        weg = omzet.verlies(model, w) if model else 0 if abs(w) < omzet.RUST else None
        return w, None if weg is None else w + weg

    def _omzetregel(self, punten, prijs, gemiddeld):
        """Het verlies als apparaat in de lijst, of None zolang er niets over bekend is."""
        if not any(r.get("model") for r in self.omzet.values()):
            return None
        delen, bedrag = [0.0] * (len(punten) - 1), 0
        for uur, kwh in self._omzetverlies().items():
            if uur + UUR > punten[0] and uur < punten[-1] and sum(kwh):
                bedrag += _spreid(delen, punten, prijs, gemiddeld, uur, min(uur + UUR, max(uur + 60, time.time())), sum(kwh))
        cellen, huis = self._omzet_nu()
        return {"id": "omzetverlies", "soort": "verlies", "naam": "Omzetverlies batterij", "meetellen": True,
                "kwh": round(sum(delen), 3) if any(r.get("cellen") for r in self.omzet.values()) else None,
                "delen": [round(d, 4) for d in delen], "kosten": None if gemiddeld is None else round(bedrag, 4),
                "nu_w": None if huis is None else round(huis - cellen, 1), "cellen_w": cellen, "huis_w": huis}

    def _omzetbeeld(self):
        """Voor de pagina Batterijdetails."""
        with self.slot:
            if self.cfg["simulatie"] or not self.omzet:
                return None
            cellen, huis = self._omzet_nu()
            return dict({n: {k: r.get(k) for k in ("keren", "bron", "marge", "pct")} for n, r in self.omzet.items()}, nodig=omzet.NODIG, cellen_w=cellen, huis_w=huis)

    # --- beurten ----------------------------------------------------------------

    def _nachtapparaten(self):
        return {i: h["naam"] for i, h in self.cfg["verbruikers"]["hand"].items() if h.get("nacht")}

    def _volg_nachten(self, ronde):
        def doe():
            with self.slot:
                self._zoek_beurten()
        self._herhaal(ronde, 600, doe)

    def _zoek_beurten(self, opnieuw=False):
        """Zoek in elke nacht die voorbij is één keer naar beurten. opnieuw: ook in nachten die al zijn bekeken."""
        begin = self.opslag.eerste_minuut()
        if not self._nachtapparaten() or begin is None or self.cfg["simulatie"]:
            return
        self._schrijf()
        nu, bekend = time.time(), {} if opnieuw else self.opslag.nachten()
        dag = max(beurten.nacht_van(begin), datetime.fromtimestamp(nu).date() - timedelta(days=60))
        # Een fornuis of waterkoker op vaste tijden verwarmt ook flink, maar is geen beurt.
        andere = [h for h in self.cfg["verbruikers"]["hand"].values() if "van" in h and not h.get("nacht") and ("keer" in h or h["watt"] >= 500)]
        while beurten.nacht(dag)[1] + 120 <= nu:
            if str(dag) not in bekend:
                van, tot = beurten.nacht(dag)
                watt = self.opslag.huis_per_minuut(van, tot, bool(self.cfg["batterij"]["ip"]))
                self.opslag.bewaar_nacht(str(dag), beurten.zoek(watt, van, tot, [v for h in andere for deel in _tijdvensters(h) for v in vensters(deel, van, tot)]))
            dag += timedelta(days=1)

    def _beurten(self):
        """({datum: gemeten}, beurten met de apparaten waar ze bij horen)"""
        return self.opslag.nachten(), beurten.deel_toe(self.opslag.beurten(), self._nachtapparaten())

    def _beurtenlijst(self, nu):
        """De beurten van de laatste zestig dagen, de nieuwste eerst."""
        if not self._nachtapparaten():
            return []
        return [{"id": b["van"], "tot": b["tot"], "kwh": b["kwh"], "apparaten": b["apparaten"], "zeker": b["zeker"]}
                for b in reversed(self._beurten()[1]) if b["van"] > nu - 60 * 86400]

    def kies_beurt(self, begin, gekozen):
        """gekozen: de ids van een of twee apparaten, of leeg als het iets anders was."""
        with self.slot:
            if not set(gekozen) <= set(self._nachtapparaten()) or not self.opslag.kies_beurt(begin, sorted(set(gekozen))):
                raise KeyError(begin)
        return {}

    def _beurtapparaat(self, id_, h, punten, prijs, gemiddeld, nachten, gevonden):
        """Het ingevulde aantal beurten, gelijk verdeeld over de gekozen uren. In een gemeten nacht telt alleen wat er is herkend."""
        nu, delen, bedrag, keren, geschat = punten[-1], [0.0] * (len(punten) - 1), 0, 0, False
        per_dag, tijden = h["keer"] / (7.0 if h["per"] == "week" else 1.0), _tijdvensters(h)
        lang = [((int(v["tot"][:2]) - int(v["van"][:2])) * 60 + int(v["tot"][3:]) - int(v["van"][3:])) % 1440 or 1440 for v in tijden]

        def tel(begin, eind, kwh):
            nonlocal bedrag
            bedrag += _spreid(delen, punten, prijs, gemiddeld, begin, eind, kwh)
        # Beurten in de nacht worden herkend; overdag telt alleen wat er dan van het ingevulde aantal nog over is.
        nachts = [bool(h.get("nacht")) and beurten.in_nacht(v["van"], v["tot"]) for v in tijden]
        deel_nacht = sum(m for m, n in zip(lang, nachts) if n) / float(sum(lang))
        per_nacht = {}
        for b in gevonden if h.get("nacht") else []:
            if id_ in (b["apparaten"] or []):
                dag = str(beurten.nacht_van(b["van"]))
                per_nacht[dag] = per_nacht.get(dag, 0) + 1

        def over(dag):
            """Beurten per dag die overdag nog verwacht worden, na de zeven nachten tot en met deze datum."""
            week = [str(dag - timedelta(days=n)) for n in range(7)]
            return max(0, per_dag - sum(per_nacht.get(d, 0) if nachten.get(d) else per_dag * deel_nacht for d in week) / 7.0)
        for v, m, nacht in zip(tijden, lang, nachts):
            for a, b in vensters(v, punten[0], nu):
                if nacht and nachten.get(str(beurten.nacht_van(a))):
                    continue
                if h.get("nacht") and not nacht:
                    keer = over(datetime.fromtimestamp(a).date()) * m / float(sum(l for l, n in zip(lang, nachts) if not n))
                else:
                    keer = per_dag * m / float(sum(lang))
                tel(a, b, keer * h["kwh_beurt"] * (b - a) / (m * 60.0))
                geschat = True
        if h.get("nacht"):
            hand = self.cfg["verbruikers"]["hand"]
            for b in gevonden:
                if id_ in (b["apparaten"] or []) and b["tot"] > punten[0]:
                    som = sum(hand[i]["kwh_beurt"] for i in b["apparaten"])
                    deel = h["kwh_beurt"] / som if som else 1.0 / len(b["apparaten"])
                    keren += 1
                    for uur, kwh in b["uren"].items():
                        tel(int(uur), int(uur) + UUR, kwh * deel)
        return dict(h, id=id_, soort="hand", kwh=round(sum(delen), 3), delen=[round(d, 4) for d in delen], nu_w=None, gemiddeld=False,
                    herkend=keren, geschat=geschat, kosten=None if gemiddeld is None else round(bedrag, 4))

    def _stekkerlijst(self, punten, prijs, gemiddeld):
        van, nu = punten[0], punten[-1]
        aan, metingen, lijst = self.opslag.aan_per_uur(van, nu), self.opslag.metingen(MAX_METINGEN), []
        tijden, sets = {}, self.cfg["verbruikers"]["sets"]
        in_set = {id_: i for i, s in sets.items() for id_ in s["stekkers"]}
        vers = nu - self.stekkers.ts < max(60, 3 * self.cfg["homebridge"]["interval"])
        for s in self.stekkers.data or []:
            eigen = self.cfg["verbruikers"]["stekkers"].get(s["id"], {})
            gemeten, wisselt = schatting(metingen.get(s["id"], []))
            watt = eigen["watt"] if eigen.get("watt") is not None else gemeten
            uren = aan.get(s["id"], {})
            if nu < time.time() - 60:  # een tijd in het verleden: van het laatste uur telt alleen het deel tot 'nu'
                uren = {u: sec * min(1, (nu - u) / float(UUR)) for u, sec in uren.items()}
            tijden[s["id"]] = uren
            kwh, delen, kosten = self._tel_uren([(watt, uren)], punten, prijs, gemiddeld)
            nu_w = (watt if s["aan"] else 0) if watt is not None and vers and s["aan"] is not None else None
            lijst.append({"id": s["id"], "soort": "stekker", "stekker": s["naam"], "naam": eigen.get("naam") or s["naam"],
                          "aan": s["aan"] if vers else None, "watt": watt, "eigen_watt": eigen.get("watt"), "gemeten_watt": gemeten,
                          "keren": len(metingen.get(s["id"], [])), "wisselt": wisselt, "uren_aan": round(sum(uren.values()) / 3600.0, 2),
                          "kwh": kwh, "kosten": kosten, "delen": delen, "nu_w": nu_w, "meetellen": self._telt_mee(s), "set": in_set.get(s["id"]),
                          "type": s.get("type"), "geen_stekker": s.get("geen_stekker"),
                          "bezig": self.schakelmeter.bezig(s["id"]), "uitleg": self.stekkeruitleg.get(s["id"])})
        per_id = {a["id"]: a for a in lijst}
        return lijst + [self._setregel(i, s, per_id, tijden, metingen.get("set:" + i, []), punten, prijs, gemiddeld) for i, s in sets.items()]

    @staticmethod
    def _tel_uren(stukken, punten, prijs, gemiddeld):
        """(kWh, kWh per vak, kosten) van [(watt, {begin van het uur: seconden aan})]; None als het vermogen niet bekend is."""
        if any(watt is None for watt, _ in stukken):
            return None, None, None
        delen, kwh, kosten = [0.0] * (len(punten) - 1), 0.0, 0.0
        for watt, uren in stukken:
            for u, sec in uren.items():
                k = watt * sec / 3600000.0
                delen[max(0, bisect.bisect_right(punten, u) - 1)] += k
                kwh += k
                kosten += k * prijs.get(u, gemiddeld or 0)
        return round(kwh, 3), [round(d, 4) for d in delen], None if gemiddeld is None else round(kosten, 4)

    def _setregel(self, id_, s, per_id, tijden, metingen, punten, prijs, gemiddeld):
        """Een set als één apparaat. De stekkers zelf houden hun eigen regel, met 'set' erin, en tellen niet apart mee."""
        leden = [per_id.get(i, {}) for i in s["stekkers"]]
        bekend = [a.get("watt") for a in leden]
        watt, bron = set_vermogen(s.get("watt"), metingen, bekend)
        deel = [None] * len(leden) if watt is None else verdeel(watt, bekend)
        kwh, delen, kosten = self._tel_uren([(w, tijden.get(i, {})) for w, i in zip(deel, s["stekkers"])], punten, prijs, gemiddeld)
        aan = [a.get("aan") for a in leden]
        gemeten, wisselt = schatting(metingen)
        return {"id": "set:" + id_, "soort": "set", "naam": s["naam"], "groep": s["groep"], "meetellen": True, "stekkers": s["stekkers"],
                "aan": None if None in aan else any(aan), "aantal_aan": None if None in aan else sum(aan), "watt": watt, "bron": bron,
                "eigen_watt": s.get("watt"), "gemeten_watt": gemeten, "som_watt": None if None in bekend else round(sum(bekend), 1),
                "klein": gemeten is not None and gemeten < KLEIN, "wisselt": wisselt, "keren": len(metingen), "kwh": kwh, "delen": delen, "kosten": kosten,
                "nu_w": None if watt is None or None in aan else round(sum(w for w, a in zip(deel, aan) if a), 1),
                "bezig": any(a.get("bezig") for a in leden), "uitleg": self.stekkeruitleg.get("set:" + id_)}

    def koppel_homebridge(self, gegevens):
        """gegevens None: ontkoppelen. Anders eerst proberen en pas bewaren als het lukt."""
        if self.cfg["simulatie"]:
            raise homebridge.HomebridgeFout("Zet eerst bij Instellingen de gesimuleerde data uit.")
        aantal = 0
        if gegevens:
            aantal = len(homebridge.Homebridge(gegevens).stekkers())
        with self.slot:
            cfg = self.cfg["homebridge"]
            if gegevens:
                cfg.update(gegevens, vanaf=cfg["vanaf"] or int(time.time()))
            else:
                cfg.update(ip="", gebruiker="", wachtwoord="", vanaf=None)
            self.homebridge = None
            self.stekkers = Bron()
            bewaar_config(self.config_pad, self.cfg)
        return {"aantal": aantal}

    def bewaar_verbruiker(self, soort, id_, gegevens):
        with self.slot:
            groep = self.cfg["verbruikers"]["hand" if soort == "hand" else "stekkers"]
            if soort == "hand":
                id_ = id_ if id_ in groep else uuid.uuid4().hex[:16]
            elif id_ not in [s["id"] for s in self.stekkers.data or []]:
                raise KeyError(id_)
            if gegevens.get("nacht") and len(set(self._nachtapparaten()) - {id_}) > 1:
                raise ValueError("De app kan in de nacht hooguit twee apparaten uit elkaar houden.")
            groep[id_] = gegevens if soort == "hand" else dict(groep.get(id_, {}), **gegevens)
            bewaar_config(self.config_pad, self.cfg)
            if soort == "hand":
                self._zoek_beurten(opnieuw=True)
        return {"id": id_}

    def bewaar_set(self, id_, gegevens):
        """gegevens: {"naam", "groep", "watt", "stekkers"}. Een stekker hoort bij hooguit één set."""
        with self.slot:
            sets = self.cfg["verbruikers"]["sets"]
            telt = {s["id"] for s in self.stekkers.data or [] if self._telt_mee(s)}
            bezet = {i for n, s in sets.items() if n != id_ for i in s["stekkers"]}
            if not set(gegevens["stekkers"]) <= telt - bezet:
                raise ValueError("Een van deze stekkers hoort al bij een andere set of telt niet meer mee. Open het scherm opnieuw.")
            if id_ not in sets:
                id_ = uuid.uuid4().hex[:16]
            elif set(sets[id_]["stekkers"]) != set(gegevens["stekkers"]):
                self._vergeet_set(id_)  # een ander geheel heeft een ander vermogen
            sets[id_] = gegevens
            bewaar_config(self.config_pad, self.cfg)
        return {"id": id_}

    def _vergeet_set(self, id_):
        self.opslag.wis_stekker("set:" + id_)
        self.stekkeruitleg.pop("set:" + id_, None)

    def kies_stekkers(self, keuze):
        """keuze: {id: telt mee}. Alleen stekkers die nu in Homebridge staan."""
        with self.slot:
            groep = self.cfg["verbruikers"]["stekkers"]
            for s in self.stekkers.data or []:
                if s["id"] in keuze:
                    groep[s["id"]] = dict(groep.get(s["id"], {}), meetellen=keuze[s["id"]])
            sets = self.cfg["verbruikers"]["sets"]
            for id_, s in list(sets.items()):  # wat niet meer meetelt, gaat ook uit de set
                over = [i for i in s["stekkers"] if keuze.get(i) is not False]
                if len(over) < len(s["stekkers"]):
                    self._vergeet_set(id_)
                    s["stekkers"] = over
                    if len(over) < 2:
                        del sets[id_]
            bewaar_config(self.config_pad, self.cfg)
        return {}

    def deel_in(self, groepen, indeling):
        """groepen: [{id, naam}] in volgorde, een nieuwe groep heeft een onbekend id. indeling: {id van het apparaat: id van de groep of ""}."""
        with self.slot:
            eigen = self.cfg["verbruikers"]
            oud, nieuw, ids = {g["id"]: g for g in eigen["groepen"]}, [], {"": ""}
            bezet = {oud[g["id"]]["kleur"] for g in groepen if g["id"] in oud}
            for g in groepen:
                if g["id"] in oud:
                    ids[g["id"]], kleur = g["id"], oud[g["id"]]["kleur"]
                else:
                    ids[g["id"]], kleur = uuid.uuid4().hex[:16], min(set(range(MAX_GROEPEN)) - bezet)
                    bezet.add(kleur)
                nieuw.append({"id": ids[g["id"]], "naam": g["naam"], "kleur": kleur})
            stekkers = {s["id"] for s in self.stekkers.data or []}
            for id_, groep in indeling.items():
                if id_ in eigen["hand"]:
                    eigen["hand"][id_]["groep"] = ids.get(groep, "")
                elif id_.startswith("set:") and id_[4:] in eigen["sets"]:
                    eigen["sets"][id_[4:]]["groep"] = ids.get(groep, "")
                elif id_ in stekkers:
                    eigen["stekkers"][id_] = dict(eigen["stekkers"].get(id_, {}), groep=ids.get(groep, ""))
            eigen["groepen"] = nieuw
            bewaar_config(self.config_pad, self.cfg)
        return {}

    def wis_verbruiker(self, soort, id_):
        """Een apparaat dat met de hand is toegevoegd verdwijnt; van een stekker verdwijnen alleen de metingen."""
        with self.slot:
            if soort == "hand":
                self.cfg["verbruikers"]["hand"].pop(id_, None)
                bewaar_config(self.config_pad, self.cfg)
                self._zoek_beurten(opnieuw=True)
            elif soort == "set":
                if self.cfg["verbruikers"]["sets"].pop(id_, None):
                    self._vergeet_set(id_)
                    bewaar_config(self.config_pad, self.cfg)
            else:
                self._schrijf()
                self.opslag.wis_stekker(id_)
                self.schakelmeter.open = [w for w in self.schakelmeter.open if w[2] != id_]
                self.stekkeruitleg.pop(id_, None)
        return {}

    def totalen(self, soort, dag):
        with self.slot:
            self._schrijf()
            laatste = self._laatste()
            uit = self.opslag.totalen(soort, dag, laatste)
            uit["kosten"] = self._kosten(uit["van"], uit["tot"], laatste) if self._contract() else None
            uit["opbrengst"] = self._opbrengst(dag, laatste) if self._contract() else None
            uit["totaal"]["eigen_pct"] = self._eigen_pct(uit["van"], uit["tot"], laatste)
            return uit if self.cfg["simulatie"] else self._vul_opwek_aan(uit)

    @staticmethod
    def _rendement(laatste):
        """(rendement van de batterij, of het is gemeten)"""
        op, af = ((laatste[1].get(t) if laatste else None) or 0 for t in ("geladen_kwh", "ontladen_kwh"))
        # De batterij telt zelf al sinds de installatie; met weinig kWh zegt de verhouding nog niets.
        gemeten = op >= 80 and 0.6 <= af / op <= 1
        return round(af / op, 2) if gemeten else 0.85, gemeten

    def _eigen_pct(self, van, tot, laatste):
        """Welk deel van het huisverbruik tussen 'van' en 'tot' van de eigen zonnepanelen kwam, in procenten; None als dat niet is gemeten."""
        begin = None if self.cfg["zon"]["geen"] else self.opslag.huis_vanaf()
        if begin is None or tot <= begin:
            return None
        begin = max(begin, self.opslag.eerste_batterijstand() or 0) // KWARTIER * KWARTIER
        vandaag, morgen = (grenzen("dag", datetime.fromtimestamp(time.time()).strftime("%Y-%m-%d"))[i] for i in (0, -1))
        rendement = self._rendement(laatste)[0]
        sleutel = (self.opslag, vandaag, begin, rendement)
        if self.zelf_cache[0] != sleutel:
            rijen = self.opslag.per_kwartier(begin, vandaag, laatste) if begin < vandaag else []
            self.zelf_cache = (sleutel, zelf.eigen(rijen, rendement))
        uren, voorraad = self.zelf_cache[1]
        if tot > vandaag:
            uren = {**uren, **zelf.eigen(self.opslag.per_kwartier(max(begin, vandaag), morgen, laatste), rendement, voorraad)[0]}
        mee = [w for u, w in uren.items() if u + UUR > van and u < tot]
        huis = sum(w[0] for w in mee)
        return round(sum(w[1] for w in mee) / huis * 100) if huis >= 0.05 else None

    def _slijtage(self):
        """Euro per ontladen kWh, of None zolang prijs, laadcycli of capaciteit niet bekend zijn."""
        cfg = self.cfg["slijtage"]
        kwh = (self.accu.data or {}).get("capaciteit_kwh") if self.cfg["simulatie"] else cfg["capaciteit"]
        kwh = kwh and int(kwh * 10 + 0.5) / 10.0  # reken met de capaciteit die in beeld staat, dan klopt de som
        per = round(cfg["prijs"] / (cfg["cycli"] * kwh), 3) if cfg["prijs"] and cfg["cycli"] and kwh else None
        return dict(cfg, capaciteit=kwh, per_kwh=per)

    def zet_slijtage(self, prijs, cycli):
        with self.slot:
            self.cfg["slijtage"].update(prijs=prijs, cycli=cycli)
            bewaar_config(self.config_pad, self.cfg)
            return self._slijtage()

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
        rendement, gemeten = self._rendement(laatste)
        verlies = self._omzetverlies()
        # Alles tot vandaag verandert bijna nooit: eens per uur opnieuw rekenen is genoeg.
        sleutel = (self.opslag, vandaag, nu // UUR, begin, aantal, rendement, json.dumps(self._contract(), sort_keys=True), str([r.get("model") for r in self.omzet.values()]))
        if self.opbrengst_cache[0] != sleutel:
            uren = self.opslag.batterij_met_prijs(begin, vandaag, laatste) if begin < vandaag else []
            self.opbrengst_cache = (sleutel, prijzen.opbrengst(self._contract(), uren, rendement, verlies=verlies))
        oud, voorraad = self.opbrengst_cache[1]
        uren = self.opslag.batterij_met_prijs(max(begin, vandaag), morgen, laatste)
        nieuw, (kwh, waarde) = prijzen.opbrengst(self._contract(), uren, rendement, voorraad, verlies)
        dagen = dict(oud, **nieuw)
        uit = {"vanaf": begin, "rendement": rendement, "rendement_gemeten": gemeten, "voorraad_kwh": round(kwh, 3), "voorraad_kosten": round(waarde, 4),
               "slijtage": self._slijtage(), "omzet": {n: r["pct"] for n, r in self.omzet.items() if r.get("cellen")} or None}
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
        """Opwek van deze maand, dit jaar en in totaal. De omvormer zelf kent alleen een totaal sinds de installatie."""
        vandaag = datetime.now().strftime("%Y-%m-%d")
        uit = {}
        for soort in ("maand", "jaar"):
            t = self.totalen(soort, vandaag)
            # 'onvolledig': de zonnepanelen zijn pas tijdens deze periode gekoppeld.
            uit[soort] = {"kwh": t["totaal"]["opwek_kwh"], "vanaf": t["zon_vanaf"], "onvolledig": t["zon_vanaf"] is not None,
                          "aangevuld": t.get("opwek_aangevuld", False)}
        uit["totaal"] = self.opslag.laatste_opwek()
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

    def zet_meterdatum(self, sinds):
        with self.slot:
            self.cfg["meters"]["sinds"] = sinds
            bewaar_config(self.config_pad, self.cfg)
        return {}

    def _meterstand(self, laatste):
        """(vanaf welke dag de meterstanden tellen, functie die geeft wat er tot een datum is geteld); (None, None) zonder P1-meter.

        Hangen de meters er pas kort, dan telt alles vanaf de plaatsing, want toen stonden ze op 0. Bij oudere meters is
        niet bekend hoe het verbruik van vóór het koppelen over de jaren is verdeeld: dan telt de eerste hele dag met metingen.
        """
        eerste = self.opslag.eerste_meterstand()
        if self.cfg["simulatie"] or eerste is None:
            return None, None
        vandaag, sinds = date.today(), self.cfg["meters"]["sinds"]
        nieuw = bool(sinds) and eerste - grenzen("dag", sinds)[0] <= MAX_VOORAF
        begin = date.fromisoformat(sinds) if nieuw else datetime.fromtimestamp(eerste).date() + timedelta(days=1)
        if begin > vandaag:
            return None, None
        nul = grenzen("dag", begin.isoformat())[0]

        def lees(d):
            ts = int(time.time()) if d >= vandaag and d != begin else grenzen("dag", d.isoformat())[0]
            return [self.opslag.stand_op(t, ts, nul if nieuw else None, laatste) for t in ("afname_kwh", "levering_kwh", "gas_m3")]
        basis = [0, 0, 0] if nieuw else lees(begin)

        def stand(d):
            return [None if s is None or b is None else s - b for s, b in zip(lees(d), basis)]
        return begin, stand

    def eerdere_jaren(self):
        """Verbruik per kalenderjaar uit de ingevulde rekeningen en de meterstanden."""
        with self.slot:
            self._schrijf()
            sinds, stand = self._meterstand(self._laatste())
            return jaren.overzicht(self.cfg["rekeningen"], sinds, stand, date.today())

    def zet_rekening(self, oud, nieuw):
        """oud: begindatum van de rekening die verandert of verdwijnt, of None; nieuw: de rekening, of None om te wissen."""
        with self.slot:
            rest = [r for r in self.cfg["rekeningen"] if r["van"] != oud]
            if oud is not None and len(rest) == len(self.cfg["rekeningen"]):
                raise ValueError("Deze rekening staat niet meer in de lijst.")
            if nieuw:
                for r in rest:
                    if nieuw["van"] < r["tot"] and r["van"] < nieuw["tot"]:
                        raise ValueError("Deze periode overlapt met de rekening van %s tot %s." % (_nl(r["van"]), _nl(r["tot"])))
                self._schrijf()
                sinds, stand = self._meterstand(self._laatste())
                if sinds and nieuw["van"] < sinds.isoformat() < nieuw["tot"]:
                    geteld = stand(date.fromisoformat(nieuw["tot"]))
                    if any(g is not None and g > nieuw[s] + 1 for g, s in zip(geteld, jaren.SOORTEN)):
                        raise ValueError("Je meters telden in deze periode al meer dan er op deze rekening staat. Kijk de getallen en de datums na.")
                rest.append(nieuw)
            self.cfg["rekeningen"] = sorted(rest, key=lambda r: r["van"])
            bewaar_config(self.config_pad, self.cfg)
        return {}

    def instellingen(self):
        """Voor het instelscherm; het token gaat nooit naar de browser."""
        with self.slot:
            p1, b = self.cfg["p1"], self.cfg["batterij"]
            return {"versie": VERSIE, "bijwerkstatus": self.bijwerkstatus, "simulatie": self.cfg["simulatie"],
                    "p1": {"ip": p1["ip"], "api": p1["api"], "gekoppeld": bool(p1["ip"])},
                    "bewaking": self._bewaking(), "slijtage": self._slijtage(), "meters": self.cfg["meters"],
                    "batterij": {"ip": b["ip"]}, "zon": {k: self.cfg["zon"][k] for k in ("ip", "geen", "aantal", "wp")},
                    "prijs": {k: self.cfg["prijs"][k] for k in self.cfg["prijs"] if k != "btw_pct"}}


def _nl(datum):
    j, m, d = datum.split("-")
    return "%d-%d-%s" % (int(d), int(m), j)


def _eerder(soort, met, nu):
    """(begin van de lopende periode, begin van de eerdere, hetzelfde moment in de eerdere); nu is een datetime."""
    begin = nu.replace(hour=0, minute=0, second=0, microsecond=0)
    if soort in ("dag", "week"):
        if soort == "week":
            begin -= timedelta(days=begin.weekday())
        dagen = timedelta(days=1 if (soort, met) == ("dag", "gisteren") else 7)
        toen, moment = begin - dagen, nu - dagen
    elif soort in ("maand", "jaar"):
        begin = begin.replace(day=1, month=begin.month if soort == "maand" else 1)
        toen = (begin - timedelta(days=1)).replace(day=1, month=(begin - timedelta(days=1)).month if soort == "maand" else 1)
        try:
            moment = nu.replace(year=toen.year, month=toen.month if soort == "maand" else nu.month)
        except ValueError:  # de 31e bestaat niet in elke maand, 29 februari niet in elk jaar
            moment = begin if soort == "maand" else nu.replace(year=toen.year, month=3, day=1, hour=0, minute=0, second=0)
    else:
        raise ValueError("onbekende periode")
    return tuple(int(d.timestamp()) for d in (begin, toen, moment))


def _sleutel(soort, ts):
    return datetime.fromtimestamp(ts).strftime({"maand": "%Y-%m", "jaar": "%Y"}.get(soort, "geen"))


def _gem(waarden):
    return sum(waarden) / len(waarden) if waarden else None
