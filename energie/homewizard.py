"""HomeWizard P1-meter via de lokale API.

v2 (aanbevolen): HTTPS met een token, dat je krijgt door op de knop te drukken.
v1 (ouder): HTTP zonder token; "Lokale API" moet aanstaan in de HomeWizard-app.
"""
import hashlib
import http.client
import json
import ssl

TIMEOUT = 5


class P1Fout(Exception):
    pass


class KnopNietIngedrukt(P1Fout):
    pass


def _verzoek_v2(ip, methode, pad, token=None, body=None, vingerafdruk=None):
    """Doe een v2-verzoek. Geeft (status, json, vingerafdruk van het certificaat).

    De meter heeft een eigen certificaat op serienummer, niet op IP-adres. Daarom
    onthouden we bij het koppelen de vingerafdruk en controleren die voortaan
    voordat het token wordt verstuurd.
    """
    host, _, poort = ip.partition(":")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(host, int(poort or 443), timeout=TIMEOUT, context=ctx)
    try:
        conn.connect()
        gezien = hashlib.sha256(conn.sock.getpeercert(True)).hexdigest()
        if vingerafdruk and gezien != vingerafdruk:
            raise P1Fout("Het certificaat van de P1-meter is veranderd. Koppel de meter opnieuw.")
        headers = {"X-Api-Version": "2"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body)
            headers["Content-Type"] = "application/json"
        conn.request(methode, pad, data, headers)
        antwoord = conn.getresponse()
        return antwoord.status, _json(antwoord.read()), gezien
    except (OSError, http.client.HTTPException) as e:
        raise P1Fout("P1-meter niet bereikbaar op %s (%s)" % (ip, e))
    finally:
        conn.close()


def _json(ruw):
    try:
        return json.loads(ruw)
    except ValueError:
        return {}


def koppel_v2(ip):
    status, data, vinger = _verzoek_v2(ip, "POST", "/api/user", body={"name": "local/batterijdashboard"})
    if status == 403:
        raise KnopNietIngedrukt("Druk nu op de knop van de P1-meter.")
    if status != 200 or not data.get("token"):
        raise P1Fout("Koppelen mislukt (HTTP %s). Update de meter in de HomeWizard-app of kies de oude API." % status)
    return data["token"], vinger


def lees(cfg):
    """Lees de meter en geef één vast formaat terug, los van de API-versie."""
    if cfg["api"] == "v2":
        status, d, _ = _verzoek_v2(cfg["ip"], "GET", "/api/measurement", cfg.get("token"),
                                   vingerafdruk=cfg.get("vingerafdruk"))
        if status == 401:
            raise P1Fout("De P1-meter weigert het token. Koppel de meter opnieuw.")
        if status != 200:
            raise P1Fout("P1-meter gaf HTTP %s" % status)
        return vertaal_v2(d)
    host, _, poort = cfg["ip"].partition(":")
    conn = http.client.HTTPConnection(host, int(poort or 80), timeout=TIMEOUT)
    try:
        conn.request("GET", "/api/v1/data")
        antwoord = conn.getresponse()
        status, d = antwoord.status, _json(antwoord.read())
    except (OSError, http.client.HTTPException) as e:
        raise P1Fout("P1-meter niet bereikbaar op %s (%s)" % (cfg["ip"], e))
    finally:
        conn.close()
    if status == 403:
        raise P1Fout("Zet 'Lokale API' aan in de HomeWizard-app (Instellingen, Meters, je meter).")
    if status != 200:
        raise P1Fout("P1-meter gaf HTTP %s" % status)
    return vertaal_v1(d)


def _som(d, sjabloon):
    delen = [d[sjabloon % i] for i in range(1, 5) if d.get(sjabloon % i) is not None]
    return round(sum(delen), 3) if delen else None


def _gas(d):
    for ext in d.get("external") or []:
        if ext.get("type") == "gas_meter" and ext.get("value") is not None:
            return ext["value"]
    return d.get("total_gas_m3")


def _resultaat(net_w, afname, levering, gas):
    if net_w is None and afname is None:
        raise P1Fout("De P1-meter antwoordt, maar geeft nog geen meterstanden door.")
    return {"net_w": net_w, "afname_kwh": afname, "levering_kwh": levering, "gas_m3": gas}


def vertaal_v1(d):
    afname, levering = d.get("total_power_import_kwh"), d.get("total_power_export_kwh")
    return _resultaat(
        d.get("active_power_w"),
        afname if afname is not None else _som(d, "total_power_import_t%d_kwh"),
        levering if levering is not None else _som(d, "total_power_export_t%d_kwh"),
        _gas(d))


def vertaal_v2(d):
    afname, levering = d.get("energy_import_kwh"), d.get("energy_export_kwh")
    return _resultaat(
        d.get("power_w"),
        afname if afname is not None else _som(d, "energy_import_t%d_kwh"),
        levering if levering is not None else _som(d, "energy_export_t%d_kwh"),
        _gas(d))
