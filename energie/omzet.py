"""Hoeveel stroom er verloren gaat als de omvormer van de batterij gelijkstroom omzet in wisselstroom, en andersom.

Het vermogen dat de batterij doorgeeft is dat van de cellen. Op het moment dat de batterij vanuit rust start of weer
stopt, verspringt de P1-meter met wat er echt in huis aankomt of eruit gaat. Het verschil is het verlies.
"""
RUST = 15        # watt; daaronder staat de batterij stil
AAN = 100        # watt; pas daarboven zegt een sprong iets
NODIG = 20       # zoveel sprongen per richting zijn er nodig
VAST_VANAF = 80  # pas met zoveel sprongen is een vast deel van een percentage te onderscheiden
NAUWKEURIG = 10  # watt; anders lijken de metingen nog te weinig op elkaar
RICHTINGEN = ("ontladen", "laden")


def _mid(lijst):
    s = sorted(lijst)
    n = len(s)
    return (s[n // 2] + s[(n - 1) // 2]) / 2.0


def sprongen(rijen):
    """rijen: [(begin van de minuut, net, batterij, zon of None, huiskant of None)] op volgorde; laden is boven nul.

    Geeft {richting: [(vermogen volgens de batterij, verlies)]}, allebei in watt.
    """
    uit = {r: [] for r in RICHTINGEN}

    def venster(i):
        """Drie minuten achter elkaar in rust of in bedrijf: (batterij, net plus zon, zon, onrust), anders None."""
        deel = rijen[i:i + 3]
        if i < 0 or len(deel) < 3 or deel[2][0] - deel[0][0] != 120 or len({r[3] is None for r in deel}) > 1:
            return None
        watt = [r[2] for r in deel]
        if not (all(abs(w) < RUST for w in watt) or all(w >= AAN for w in watt) or all(w <= -AAN for w in watt)):
            return None
        rest = [r[1] + (r[3] or 0) - r[2] for r in deel]
        return (sum(watt) / 3.0, sum(r[1] + (r[3] or 0) for r in deel) / 3.0, None if deel[0][3] is None else sum(r[3] for r in deel) / 3.0,
                max(rest) - min(rest))

    i = 0
    while i < len(rijen) - 3:
        # Zoek de laatste rustige drie minuten vóór een overgang en de eerste daarna; er mogen hooguit vier minuten tussen zitten.
        a = venster(i)
        if a is None or (abs(rijen[i + 3][2]) < RUST) == (abs(a[0]) < RUST) and rijen[i + 3][0] - rijen[i + 2][0] == 60 and (
                abs(a[0]) < RUST or rijen[i + 3][2] * a[0] > 0 and abs(rijen[i + 3][2]) >= AAN):
            i += 1
            continue
        for j in range(i + 3, i + 8):
            b = venster(j)
            if b and (abs(a[0]) < RUST) != (abs(b[0]) < RUST) and rijen[j][0] - rijen[i + 2][0] <= 300:
                aan, sprong = (b[0], b[1] - a[1]) if abs(a[0]) < RUST else (a[0], a[1] - b[1])
                zon_gelijk = (a[2] is None) == (b[2] is None) and abs((a[2] or 0) - (b[2] or 0)) <= 30
                if zon_gelijk and max(a[3], b[3]) <= 80:
                    # Laden: er gaat meer het huis uit dan er in de cellen komt. Ontladen: er komt minder aan dan de cellen geven.
                    verlies = sprong - aan
                    if abs(verlies) <= 0.4 * abs(aan) + 20:  # anders ging er tegelijk iets groots aan of uit
                        uit["laden" if aan > 0 else "ontladen"].append((abs(aan), verlies))
                break
        i += 1
    return uit


def _lijn(punten):
    """(vast deel, deel per watt) volgens Theil-Sen, dat zich niet door uitschieters laat meeslepen."""
    if len(punten) > 200:
        punten = punten[::len(punten) // 200 + 1]
    hellingen = [(q[1] - p[1]) / (q[0] - p[0]) for i, p in enumerate(punten) for q in punten[i + 1:] if abs(q[0] - p[0]) > 50]
    if len(hellingen) >= 50:
        k = _mid(hellingen)
        a = _mid([v - k * w for w, v in punten])
        if k >= 0 and a >= 0:
            return a, k
    return 0.0, max(0.0, _mid([v for _, v in punten]) / _mid([w for w, _ in punten]))


def verlies(model, watt):
    """Verlies in watt bij een vermogen van de cellen."""
    watt = abs(watt)
    return 0.0 if watt < RUST else min(model[0] + model[1] * watt, 0.5 * watt)


def bepaal(rijen):
    """{richting: {"keren", "model", "bron", "marge", "pct"}}. model en bron zijn None zolang het niet zeker genoeg is."""
    uit, gevonden = {}, sprongen(rijen)
    for richting, teken in zip(RICHTINGEN, (-1, 1)):
        punten = gevonden[richting]
        r = uit[richting] = {"keren": len(punten), "model": None, "bron": None, "marge": None, "pct": None}
        if len(punten) < NODIG:
            continue
        # Wat de batterij zelf aan de huiskant meet is veel preciezer dan de sprongen, maar moet er wel mee kloppen.
        kant = [(abs(b), (abs(h) - abs(b)) * teken) for _, _, b, _, h in rijen if h is not None and b * teken >= AAN]
        keuzes = [("huiskant", _lijn(kant))] if len(kant) >= 60 else []
        keuzes.append(("sprongen", _lijn(punten) if len(punten) >= VAST_VANAF else
                       (0.0, max(0.0, _mid([v for _, v in punten]) / _mid([w for w, _ in punten])))))
        for bron, model in keuzes:
            rest = [v - verlies(model, w) for w, v in punten]
            midden = _mid(rest)
            marge = 2 * 1.86 * _mid([abs(x - midden) for x in rest]) / len(rest) ** 0.5
            if marge <= NAUWKEURIG and (bron == "sprongen" or abs(midden) <= max(6, marge)):
                watt = _mid([w for w, _ in punten])
                r.update(model=model, bron=bron, marge=max(1, round(marge)), pct=round(100 * verlies(model, watt) / watt, 1))
                break
    return uit


def tellers_van_cellen(uren, model, richting):
    """Tellen de kWh-tellers van de batterij aan de kant van de cellen (True) of van het huis (False)? None: nog te weinig geteld.

    uren: [(kWh volgens de teller, kWh uit de minuten, verlies in kWh)].
    """
    teller, cellen, weg = (sum(u[i] for u in uren) for i in range(3))
    if cellen < 2:
        return None
    huis = cellen - weg if richting == "ontladen" else cellen + weg
    return abs(teller - cellen) <= abs(teller - huis)
