"""Opslag in SQLite.

vermogen: gemiddeld vermogen en laadniveau per minuut, voor de daggrafiek.
stand:    de tellerstanden aan het begin van elk kwartier. Dag-, maand- en
          jaartotalen zijn verschillen tussen tellerstanden, dus ze blijven
          kloppen als de NAS een tijd uit stond.
"""
import json
import sqlite3
import threading
from datetime import datetime, timedelta

TELLERS = ("afname_kwh", "levering_kwh", "gas_m3", "geladen_kwh", "ontladen_kwh", "opwek_kwh")
NETTELLERS = TELLERS[:3]
KWARTIER = 900
UUR = 3600


class Opslag:
    def __init__(self, pad):
        self.slot = threading.RLock()
        self.db = sqlite3.connect(pad, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS vermogen(ts INTEGER PRIMARY KEY, net_w REAL, batterij_w REAL, soc REAL);
            CREATE TABLE IF NOT EXISTS stand(ts INTEGER PRIMARY KEY, afname_kwh REAL, levering_kwh REAL,
                                             gas_m3 REAL, geladen_kwh REAL, ontladen_kwh REAL);
            CREATE TABLE IF NOT EXISTS netbron(ts INTEGER PRIMARY KEY, bron TEXT);
            CREATE TABLE IF NOT EXISTS zonbron(ts INTEGER PRIMARY KEY, bron TEXT);
            CREATE TABLE IF NOT EXISTS zonvermogen(ts INTEGER PRIMARY KEY, zon_w REAL);
            CREATE TABLE IF NOT EXISTS prijs(ts INTEGER PRIMARY KEY, kaal REAL);
            CREATE TABLE IF NOT EXISTS stekker_aan(uur INTEGER, stekker TEXT, seconden REAL, PRIMARY KEY(uur, stekker));
            CREATE TABLE IF NOT EXISTS stekker_meting(ts INTEGER, stekker TEXT, watt REAL, PRIMARY KEY(ts, stekker));
            CREATE TABLE IF NOT EXISTS huiskant(ts INTEGER PRIMARY KEY, watt REAL);
            CREATE TABLE IF NOT EXISTS nacht(dag TEXT PRIMARY KEY, gemeten INTEGER);
            CREATE TABLE IF NOT EXISTS beurt(begin INTEGER PRIMARY KEY, dag TEXT, gegevens TEXT, gekozen TEXT);
        """)
        # Bestanden van vóór versie 1.4.0 hebben deze kolom nog niet.
        if "opwek_kwh" not in [r[1] for r in self.db.execute("PRAGMA table_info(stand)")]:
            with self.db:
                self.db.execute("ALTER TABLE stand ADD COLUMN opwek_kwh REAL")

    def sluit(self):
        with self.slot:
            self.db.commit()
            self.db.close()

    def bewaar(self, vermogens, standen):
        """vermogens: [(ts, net, batterij, soc, zon)]; standen: [(ts, teller...)]."""
        with self.slot, self.db:
            self.db.executemany("INSERT OR REPLACE INTO vermogen VALUES(?,?,?,?)", [r[:4] for r in vermogens])
            self.db.executemany("INSERT OR REPLACE INTO zonvermogen VALUES(?,?)",
                                [(r[0], r[4]) for r in vermogens if len(r) > 4 and r[4] is not None])
            # Eén rij per kwartier. Een teller die later in het kwartier alsnog
            # binnenkomt vult alleen het lege veld; de eerste stand blijft staan.
            for rij in standen:
                self.db.execute("INSERT OR IGNORE INTO stand(ts) VALUES(?)", rij[:1])
                self.db.execute(
                    "UPDATE stand SET %s WHERE ts=?" % ",".join("%s=COALESCE(%s,?)" % (t, t) for t in TELLERS),
                    (tuple(rij[1:]) + (None,) * len(TELLERS))[:len(TELLERS)] + (rij[0],))

    def meld_netbron(self, ts, bron):
        """Onthoud waar de nettellers vandaan komen. Tellers van twee bronnen zijn niet vergelijkbaar."""
        self._meld_bron("netbron", ts, bron)

    def meld_zonbron(self, ts, bron):
        self._meld_bron("zonbron", ts, bron)

    def _meld_bron(self, tabel, ts, bron):
        with self.slot, self.db:
            vorige = self.db.execute("SELECT bron FROM %s ORDER BY ts DESC LIMIT 1" % tabel).fetchone()
            if vorige is None or vorige[0] != bron:
                self.db.execute("INSERT OR REPLACE INTO %s VALUES(?,?)" % tabel, (int(ts), bron))

    def _wissels(self, tabel):
        with self.slot:
            return [r[0] for r in self.db.execute("SELECT ts FROM %s ORDER BY ts LIMIT -1 OFFSET 1" % tabel)]

    def eerste_dag(self):
        with self.slot:
            ts = self.db.execute("SELECT min(ts) FROM stand").fetchone()[0]
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None

    def verloop(self, dag, stap=300):
        """Vermogen en laadniveau van één dag, gemiddeld per 'stap' seconden."""
        van, tot = grenzen("dag", dag)[0], grenzen("dag", dag)[-1]
        with self.slot:
            rijen = self.db.execute(
                "SELECT ts/?*?, avg(net_w), avg(batterij_w), avg(soc), avg(zon_w) FROM vermogen LEFT JOIN zonvermogen USING(ts) "
                "WHERE ts>=? AND ts<? GROUP BY 1 ORDER BY 1", (stap, stap, van, tot)).fetchall()
        return {"van": van, "tot": tot, "stap": stap,
                "punten": [[r[0]] + [None if x is None else round(x) for x in r[1:]] for r in rijen]}

    def totalen(self, soort, dag, laatste=None):
        """Verbruik per vakje (uur, dag of maand) plus het totaal over de periode.

        laatste: optioneel (ts, {teller: stand}) met de actuele standen, zodat
        vandaag tot op dit moment meetelt.
        """
        randen = grenzen(soort, dag)
        van, tot = randen[0], randen[-1]
        blok = KWARTIER if soort == "dag" else UUR
        uit, onderbroken = self._tel(randen, blok, laatste)
        # Huisverbruik klopt alleen over de tijd dat ook de zonnepanelen zijn gemeten.
        with self.slot:
            zon_vanaf = self.db.execute("SELECT min(ts) FROM stand WHERE opwek_kwh IS NOT NULL").fetchone()[0]
            accu = self.db.execute("SELECT 1 FROM stand WHERE geladen_kwh IS NOT NULL LIMIT 1").fetchone() is not None
        samen = []
        if zon_vanaf is not None and zon_vanaf < tot:
            samen = uit if zon_vanaf <= van else self._tel([max(r, zon_vanaf) for r in randen], blok, laatste)[0]
        huis = [_huis(w, accu) for w in samen] or [None] * len(uit)
        vakjes = []
        for i, waarden in enumerate(uit):
            rij = {"ts": randen[i], "geschat": onderbroken[i], "huis_kwh": None if huis[i] is None else round(max(0, huis[i]), 3)}
            rij.update({t: None if v is None else round(v, 3) for t, v in waarden.items()})
            vakjes.append(rij)
        som = {t: _som([w[t] for w in uit]) for t in TELLERS}
        som["huis_kwh"] = _som(huis)
        opwek, levering = _som([w["opwek_kwh"] for w in samen]), _som([w["levering_kwh"] for w in samen])
        som["zelf_kwh"] = None if opwek is None or levering is None else round(max(0, opwek - levering), 3)
        som["zelf_pct"] = round(som["zelf_kwh"] / opwek * 100) if opwek and som["zelf_kwh"] is not None else None
        return {"soort": soort, "van": van, "tot": tot, "vakjes": vakjes, "totaal": som,
                "zon_vanaf": zon_vanaf if zon_vanaf is not None and van < zon_vanaf < tot else None}

    def bewaar_prijzen(self, uren):
        with self.slot, self.db:
            self.db.executemany("INSERT OR REPLACE INTO prijs VALUES(?,?)", uren.items())

    def prijzen(self, van, tot):
        """{begin van het uur: kale prijs} van 'van' tot 'tot'."""
        with self.slot:
            return dict(self.db.execute("SELECT ts, kaal FROM prijs WHERE ts>=? AND ts<? ORDER BY ts", (van, tot)).fetchall())

    def net_met_prijs(self, van, tot, laatste):
        """Stroom van en naar het net per uur: ([(begin van het uur, afname, teruglevering, kale prijs)], of er uren zonder prijs waren)."""
        bekend = self.prijzen(van, tot)
        uren = list(range(van, tot, UUR)) + [tot]
        net = self._tel(uren, KWARTIER, laatste, ("afname_kwh", "levering_kwh"))[0]
        gemeten = [(ts, w["afname_kwh"], w["levering_kwh"] or 0) for ts, w in zip(uren, net) if w["afname_kwh"] is not None]
        return ([(ts, af, terug, bekend[ts]) for ts, af, terug in gemeten if ts in bekend],
                any(af + terug > 0 and ts not in bekend for ts, af, terug in gemeten))

    def batterij_met_prijs(self, van, tot, laatste):
        """Per uur waarin de batterij is gemeten: (begin van het uur, geladen, ontladen, afname, teruglevering, kale prijs of None)."""
        bekend = self.prijzen(van, tot)
        uren = list(range(van, tot, UUR)) + [tot]
        tellers = ("geladen_kwh", "ontladen_kwh", "afname_kwh", "levering_kwh")
        return [(ts,) + tuple(w[t] or 0 for t in tellers) + (bekend.get(ts),)
                for ts, w in zip(uren, self._tel(uren, KWARTIER, laatste, tellers)[0]) if w["geladen_kwh"] is not None]

    def bewaar_aan(self, tijden):
        """tijden: {(begin van het uur, stekker): seconden aan}, opgeteld bij wat er al stond."""
        with self.slot, self.db:
            for (uur, stekker), sec in tijden.items():
                self.db.execute("INSERT OR IGNORE INTO stekker_aan VALUES(?,?,0)", (uur, stekker))
                self.db.execute("UPDATE stekker_aan SET seconden=min(3600, seconden+?) WHERE uur=? AND stekker=?", (sec, uur, stekker))

    def aan_per_uur(self, van, tot):
        """{stekker: {begin van het uur: seconden aan}}"""
        uit = {}
        with self.slot:
            for uur, stekker, sec in self.db.execute("SELECT * FROM stekker_aan WHERE uur>=? AND uur<?", (van // UUR * UUR, tot)):
                uit.setdefault(stekker, {})[uur] = sec
        return uit

    def bewaar_meting(self, ts, stekker, watt):
        with self.slot, self.db:
            self.db.execute("INSERT OR REPLACE INTO stekker_meting VALUES(?,?,?)", (int(ts), stekker, watt))

    def metingen(self, hooguit):
        """{stekker: [watt]} met per stekker de laatste metingen, de nieuwste eerst."""
        uit = {}
        with self.slot:
            for stekker, watt in self.db.execute("SELECT stekker, watt FROM stekker_meting ORDER BY ts DESC"):
                lijst = uit.setdefault(stekker, [])
                if len(lijst) < hooguit:
                    lijst.append(watt)
        return uit

    def wis_stekker(self, stekker):
        with self.slot, self.db:
            self.db.execute("DELETE FROM stekker_aan WHERE stekker=?", (stekker,))
            self.db.execute("DELETE FROM stekker_meting WHERE stekker=?", (stekker,))

    def bewaar_huiskant(self, rijen):
        """rijen: [(begin van de minuut, vermogen van de batterij aan de kant van het huis)]"""
        with self.slot, self.db:
            self.db.executemany("INSERT OR REPLACE INTO huiskant VALUES(?,?)", rijen)

    def batterijminuten(self, van):
        """[(begin van de minuut, net, batterij, zon of None, huiskant of None)] op volgorde."""
        with self.slot:
            return self.db.execute("SELECT ts, net_w, batterij_w, zon_w, watt FROM vermogen LEFT JOIN zonvermogen USING(ts) LEFT JOIN huiskant USING(ts) "
                                   "WHERE ts>=? AND net_w IS NOT NULL AND batterij_w IS NOT NULL ORDER BY ts", (van,)).fetchall()

    def batterij_per_uur(self, van, rust):
        """{begin van het uur: (minuten gemeten, minuten ontladen, watt ontladen opgeteld, minuten laden, watt laden opgeteld)}"""
        with self.slot:
            rijen = self.db.execute("SELECT ts/3600*3600, count(*), sum(batterij_w<=-?), sum(CASE WHEN batterij_w<=-? THEN -batterij_w ELSE 0 END), "
                                    "sum(batterij_w>=?), sum(CASE WHEN batterij_w>=? THEN batterij_w ELSE 0 END) "
                                    "FROM vermogen WHERE ts>=? AND batterij_w IS NOT NULL GROUP BY 1", (rust, rust, rust, rust, van)).fetchall()
        return {r[0]: r[1:] for r in rijen}

    def batterijtellers(self, van, tot):
        """{begin van het uur: (ontladen, geladen)} in kWh, voor uren met een stand aan het begin en aan het eind."""
        with self.slot:
            standen = {ts: (af, op) for ts, af, op in self.db.execute(
                "SELECT ts, ontladen_kwh, geladen_kwh FROM stand WHERE ts%3600=0 AND ts>=? AND ts<=? AND ontladen_kwh IS NOT NULL AND geladen_kwh IS NOT NULL", (van, tot))}
        return {ts: (standen[ts + UUR][0] - s[0], standen[ts + UUR][1] - s[1]) for ts, s in standen.items() if ts + UUR in standen}

    def huis_per_minuut(self, van, tot, met_accu):
        """{begin van de minuut: huisverbruik in watt}. Zonder cijfer van de omvormer, zoals in het donker, telt de zon als nul."""
        with self.slot:
            rijen = self.db.execute("SELECT ts, net_w, batterij_w, zon_w FROM vermogen LEFT JOIN zonvermogen USING(ts) "
                                    "WHERE ts>=? AND ts<? AND net_w IS NOT NULL", (van, tot)).fetchall()
        return {ts: net - (accu or 0) + (zon or 0) for ts, net, accu, zon in rijen if accu is not None or not met_accu}

    def eerste_minuut(self):
        with self.slot:
            return self.db.execute("SELECT min(ts) FROM vermogen").fetchone()[0]

    def nachten(self):
        """{datum: of er genoeg is gemeten} van de nachten waarin al naar beurten is gezocht."""
        with self.slot:
            return {dag: bool(g) for dag, g in self.db.execute("SELECT dag, gemeten FROM nacht")}

    def bewaar_nacht(self, dag, beurten):
        """beurten: None als er te weinig is gemeten. Wat de gebruiker eerder koos, blijft staan bij de beurt op dezelfde tijd."""
        with self.slot, self.db:
            keuzes = [(json.loads(g), gekozen) for g, gekozen in self.db.execute("SELECT gegevens, gekozen FROM beurt WHERE dag=? AND gekozen IS NOT NULL", (dag,))]
            self.db.execute("DELETE FROM beurt WHERE dag=?", (dag,))
            for b in beurten or []:
                gekozen = next((k for oud, k in keuzes if oud["van"] < b["tot"] and b["van"] < oud["tot"]), None)
                self.db.execute("INSERT OR REPLACE INTO beurt VALUES(?,?,?,?)", (b["van"], dag, json.dumps(b), gekozen))
            self.db.execute("INSERT OR REPLACE INTO nacht VALUES(?,?)", (dag, int(beurten is not None)))

    def beurten(self):
        """Alle gevonden beurten, de oudste eerst, met "gekozen": de ids die de gebruiker koos, of None."""
        with self.slot:
            rijen = self.db.execute("SELECT gegevens, gekozen FROM beurt ORDER BY begin").fetchall()
        return [dict(json.loads(g), gekozen=None if k is None else json.loads(k)) for g, k in rijen]

    def kies_beurt(self, begin, gekozen):
        with self.slot, self.db:
            return self.db.execute("UPDATE beurt SET gekozen=? WHERE begin=?", (json.dumps(gekozen), begin)).rowcount > 0

    def huis_vanaf(self, geen_zon=False):
        """Vanaf wanneer het volledige huisverbruik bekend is; None zolang er zonnepanelen zijn die niet zijn gekoppeld."""
        with self.slot:
            net, op = self.db.execute("SELECT (SELECT min(ts) FROM stand WHERE afname_kwh IS NOT NULL), "
                                      "(SELECT min(ts) FROM stand WHERE opwek_kwh IS NOT NULL)").fetchone()
        if geen_zon:
            return net
        return None if net is None or op is None else max(net, op)

    def laatste_opwek(self):
        """Laatst bekende tellerstand van de omvormer. In het donker geeft die zelf vaak geen antwoord."""
        with self.slot:
            rij = self.db.execute("SELECT opwek_kwh FROM stand WHERE opwek_kwh IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
        return rij and rij[0]

    def laatste_zonmeting(self):
        with self.slot:
            return self.db.execute("SELECT max(ts) FROM stand WHERE opwek_kwh IS NOT NULL").fetchone()[0]

    def zon_vanaf(self):
        with self.slot:
            return self.db.execute("SELECT min(ts) FROM stand WHERE opwek_kwh IS NOT NULL").fetchone()[0]

    def opwek_tussen(self, van, tot):
        """(aantal kwartieren met een antwoord van de omvormer, wat de teller in die tijd opliep)"""
        with self.slot:
            return self.db.execute("SELECT count(*), max(opwek_kwh)-min(opwek_kwh) FROM stand WHERE opwek_kwh IS NOT NULL AND ts>=? AND ts<?", (van, tot)).fetchone()

    def gemeten(self, van, tot):
        """Zijn de netmeters in minstens driekwart van deze tijd ook echt uitgelezen?"""
        with self.slot:
            n = self.db.execute("SELECT count(*) FROM stand WHERE afname_kwh IS NOT NULL AND ts>=? AND ts<?", (van, tot)).fetchone()[0]
        return n >= 0.75 * (tot - van) / KWARTIER

    def per_kwartier(self, van, tot, laatste):
        """[(ts, afname, teruglevering, opwek, geladen, ontladen)] van de kwartieren waarin alles is gemeten."""
        randen = list(range(van, tot, KWARTIER)) + [tot]
        tellers = ("afname_kwh", "levering_kwh", "opwek_kwh", "geladen_kwh", "ontladen_kwh")
        with self.slot:
            accu = self.db.execute("SELECT 1 FROM stand WHERE geladen_kwh IS NOT NULL LIMIT 1").fetchone() is not None
        nodig = tellers if accu else tellers[:3]
        return [(ts,) + tuple(w[t] or 0.0 for t in tellers) for ts, w in zip(randen, self._tel(randen, KWARTIER, laatste, tellers)[0])
                if all(w[t] is not None for t in nodig)]

    def eerste_meterstand(self):
        """Tijd van de eerste echte meterstand, of None als er geen P1-meter is gekoppeld."""
        with self.slot:
            rij = self.db.execute("SELECT ts, bron FROM netbron ORDER BY ts DESC LIMIT 1").fetchone()
            if not rij or rij[1] != "p1":
                return None
            return self.db.execute("SELECT min(ts) FROM stand WHERE afname_kwh IS NOT NULL AND ts>=?", (rij[0],)).fetchone()[0]

    def stand_op(self, teller, ts, nul, laatste):
        """Stand van een meter op tijd ts, zo nodig evenredig tussen twee metingen in. Op tijd 'nul' stond de meter op 0; None als dat niet bekend is."""
        if nul is not None and ts <= nul:
            return 0
        with self.slot:
            # Standen van vóór de laatste wissel van bron zijn tellers van een ander apparaat.
            begin = max(nul or 0, self.db.execute("SELECT max(ts) FROM netbron").fetchone()[0] or 0)
            vraag = "SELECT ts, {t} FROM stand WHERE {t} IS NOT NULL AND ts>=? AND ts{v}? ORDER BY ts {r} LIMIT 1"
            voor = self.db.execute(vraag.format(t=teller, v="<=", r="DESC"), (begin, ts)).fetchone()
            na = self.db.execute(vraag.format(t=teller, v=">", r="ASC"), (begin, ts)).fetchone()
        if na is None and laatste and laatste[1].get(teller) is not None:
            na = (laatste[0], laatste[1][teller])
        if na is None:
            return voor and voor[1]
        if voor is None and nul is None:
            return None
        (t0, v0), (t1, v1) = voor or (nul, 0), na
        return v1 if ts >= t1 else v0 + (v1 - v0) * (ts - t0) / (t1 - t0)

    def huis_per_vak(self, randen, laatste, geen_zon=False):
        """(huisverbruik in kWh tussen elke twee tijden, None waar het niet is gemeten; opwek, geladen en ontladen over de hele tijd)"""
        with self.slot:
            accu = self.db.execute("SELECT 1 FROM stand WHERE geladen_kwh IS NOT NULL LIMIT 1").fetchone() is not None
        vakken = self._tel(randen, KWARTIER, laatste)[0]
        kwh = [_huis(dict(w, opwek_kwh=0) if geen_zon else w, accu) for w in vakken]
        return [None if k is None else max(0, k) for k in kwh], {t: _som([w[t] for w in vakken]) for t in ("opwek_kwh", "geladen_kwh", "ontladen_kwh")}

    def prijsstand(self, tot):
        """(eerste uur met een prijs, aantal prijzen vóór 'tot')"""
        with self.slot:
            return self.db.execute("SELECT min(ts), count(*) FROM prijs WHERE ts<?", (tot,)).fetchone()

    def eerste_batterijstand(self):
        with self.slot:
            return self.db.execute("SELECT min(ts) FROM stand WHERE geladen_kwh IS NOT NULL").fetchone()[0]

    def _tel(self, randen, blok, laatste, tellers=TELLERS):
        """Verschil per teller per vakje, plus per vakje of de verdeling een schatting is."""
        van, tot = randen[0], randen[-1]
        uit = [dict.fromkeys(tellers) for _ in randen[:-1]]
        onderbroken = [False] * len(uit)
        wissels = dict.fromkeys(NETTELLERS, self._wissels("netbron"))
        wissels["opwek_kwh"] = self._wissels("zonbron")
        for teller in tellers:
            with self.slot:
                # Per blok de eerste stand, plus de laatste vóór en de eerste na de periode.
                rijen = self.db.execute(
                    "SELECT min(ts), {t} FROM stand WHERE ts>=? AND ts<=? AND {t} IS NOT NULL "
                    "GROUP BY ts/{b} ORDER BY 1".format(t=teller, b=blok), (van, tot)).fetchall()
                voor = self.db.execute(
                    "SELECT ts, {t} FROM stand WHERE ts<? AND {t} IS NOT NULL ORDER BY ts DESC LIMIT 1".format(t=teller),
                    (van,)).fetchall()
                na = self.db.execute(
                    "SELECT ts, {t} FROM stand WHERE ts>? AND {t} IS NOT NULL ORDER BY ts LIMIT 1".format(t=teller),
                    (tot,)).fetchall()
            rijen = voor + rijen + na
            if laatste and laatste[1].get(teller) is not None and (not rijen or laatste[0] > rijen[-1][0]):
                rijen.append((laatste[0], laatste[1][teller]))
            self._verdeel(rijen, randen, teller, uit, onderbroken, wissels.get(teller, []))
        return uit, onderbroken

    @staticmethod
    def _verdeel(rijen, randen, teller, uit, onderbroken, wissels):
        """Verdeel elk verschil tussen twee standen naar rato van tijd over de vakjes."""
        i = 0
        for (t0, v0), (t1, v1) in zip(rijen, rijen[1:]):
            verschil = v1 - v0
            # Teller teruggezet, meter vervangen of andere bron
            if verschil < 0 or any(t0 <= w < t1 for w in wissels):
                continue
            while i < len(uit) and randen[i + 1] <= t0:
                i += 1
            j = i
            while j < len(uit) and randen[j] < t1:
                overlap = min(t1, randen[j + 1]) - max(t0, randen[j])
                if overlap > 0:
                    uit[j][teller] = (uit[j][teller] or 0) + verschil * overlap / (t1 - t0)
                    # Een gat over een vakgrens heen: de verdeling is dan een schatting.
                    if t1 - t0 > 2 * UUR and verschil > 0 and (t0 < randen[j] or t1 > randen[j + 1]):
                        onderbroken[j] = True
                j += 1


def _som(waarden):
    delen = [w for w in waarden if w is not None]
    return round(sum(delen), 3) if delen else None


def _huis(w, accu):
    """Alles wat het huis in ging, min wat er weer uit ging."""
    nodig = ["afname_kwh", "levering_kwh", "opwek_kwh"] + (["geladen_kwh", "ontladen_kwh"] if accu else [])
    if any(w[t] is None for t in nodig):
        return None
    return w["afname_kwh"] - w["levering_kwh"] + w["opwek_kwh"] + (w["ontladen_kwh"] or 0) - (w["geladen_kwh"] or 0)


def grenzen(soort, dag):
    """Lokale tijdgrenzen (Unix-tijd) van de vakjes; houdt rekening met zomertijd."""
    d = datetime.strptime(dag, "%Y-%m-%d")
    if soort == "dag":
        van, tot = _ts(d), _ts(d + timedelta(days=1))
        return list(range(van, tot, UUR)) + [tot]
    if soort == "week":
        d -= timedelta(days=d.weekday())
        return [_ts(d + timedelta(days=n)) for n in range(8)]
    if soort == "maand":
        d = d.replace(day=1)
        eind = _volgende_maand(d)
        return [_ts(d + timedelta(days=n)) for n in range((eind - d).days + 1)]
    if soort == "kwartaal":  # per week van maandag tot en met zondag; de eerste en laatste kunnen korter zijn
        van = tot = datetime(d.year, d.month - (d.month - 1) % 3, 1)
        for _ in range(3):
            tot = _volgende_maand(tot)
        maandag = van + timedelta(days=7 - van.weekday())
        return [_ts(van)] + [_ts(maandag + timedelta(days=n)) for n in range(0, (tot - maandag).days, 7)] + [_ts(tot)]
    if soort == "jaar":
        return [_ts(datetime(d.year, m, 1)) for m in range(1, 13)] + [_ts(datetime(d.year + 1, 1, 1))]
    raise ValueError("onbekende periode")


def _volgende_maand(d):
    return datetime(d.year + d.month // 12, d.month % 12 + 1, 1)


def _ts(d):
    return int(d.timestamp())
