"""Welk deel van het huisverbruik van de eigen zonnepanelen komt, rechtstreeks of later uit de batterij."""


def eigen(rijen, rendement, voorraad=(0.0, 0.0)):
    """rijen: [(ts, afname, teruglevering, opwek, geladen, ontladen)] in kWh, op volgorde en per kwartier.

    voorraad: (kWh in de batterij die er weer uit kan, het deel daarvan uit zonnestroom).
    Netstroom die in de batterij is gezet telt niet als eigen stroom, en stroom die er al in zat
    toen het meten begon ook niet. Geeft ({begin van het uur: [huisverbruik, eigen]}, nieuwe voorraad).
    """
    uren, (kwh, zon) = {}, voorraad
    for ts, afname, terug, opwek, op, af in rijen:
        huis = max(0.0, afname - terug + opwek + af - op)
        # Teruglevering is eerst zonnestroom die over is; wat er dan nog bij komt, komt uit de batterij.
        zon_weg = min(terug, opwek)
        zon_in = min(op - min(op, afname), opwek - zon_weg)
        kwh, zon = kwh + op * rendement, zon + zon_in * rendement
        uit = min(af, kwh)
        zon_uit = zon * uit / kwh if kwh > 0 else 0.0
        kwh, zon = kwh - uit, zon - zon_uit
        naar_huis = max(0.0, 1 - (terug - zon_weg) / af) if af > 0 else 0.0
        u = uren.setdefault(ts // 3600 * 3600, [0.0, 0.0])
        u[0] += huis
        u[1] += min(huis, opwek - zon_weg - zon_in + zon_uit * naar_huis)
    return uren, (kwh, zon)
