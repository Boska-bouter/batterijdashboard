"""Webserver voor het dashboard. Bedoeld voor het thuisnetwerk, niet voor internet."""
import ipaddress
import json
import logging
import math
import os
import re
import time
from collections import deque
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import batterij, beurten, homebridge, homewizard, p1zoeker, zoeker, zon
from .verbruikers import MAX_GROEPEN

log = logging.getLogger("energie")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")


def _overlap(van, tot, van2, tot2):
    """Of twee tijdvensters op een dag elkaar raken; ze mogen over middernacht lopen."""
    a, b, c, d = (int(t[:2]) * 60 + int(t[3:]) for t in (van, tot, van2, tot2))
    return (c - a) % 1440 < ((b - a) % 1440 or 1440) or (a - c) % 1440 < ((d - c) % 1440 or 1440)


class Ongeldig(Exception):
    pass


def _ip(tekst):
    """Alleen een adres op het eigen netwerk; de app hoort nergens anders heen te gaan."""
    try:
        adres = ipaddress.IPv4Address((tekst or "").strip())
    except ValueError:
        raise Ongeldig("Vul een IP-adres in, bijvoorbeeld 192.168.1.50.")
    if not adres.is_private:
        raise Ongeldig("Dit is geen adres op je thuisnetwerk.")
    return str(adres)


def maak_server(kern, poort, host="0.0.0.0"):
    opgehaald = deque(maxlen=15)  # wanneer de pagina zelf is opgevraagd, voor het logboek bij Instellingen

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, *_):
            pass

        def _stuur(self, status, inhoud, soort="application/json; charset=utf-8", bewaar="no-store"):
            if not isinstance(inhoud, bytes):
                inhoud = json.dumps(inhoud, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", soort)
            self.send_header("Content-Length", str(len(inhoud)))
            self.send_header("Cache-Control", bewaar)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(inhoud)

        def _veilig(self, doe):
            try:
                self._stuur(200, doe())
            except Ongeldig as e:
                self._stuur(400, {"fout": str(e)})
            except homewizard.KnopNietIngedrukt as e:
                self._stuur(409, {"fout": str(e), "knop": True})
            except (homewizard.P1Fout, batterij.BatterijFout, zoeker.ZoekFout, homebridge.HomebridgeFout) as e:
                self._stuur(502, {"fout": str(e)})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                log.exception("Fout bij %s", self.path)
                self._stuur(500, {"fout": "Er ging iets mis. Kijk in data/energie.log."})

        def do_GET(self):
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/":
                opgehaald.append(int(time.time()))
                # De iPad mag de pagina bewaren. Dan opent de app ook als de NAS of de wifi nog wakker wordt;
                # is er een nieuwere versie, dan haalt de pagina die zelf op.
                with open(WEB, "rb") as f:
                    return self._stuur(200, f.read(), "text/html; charset=utf-8", "private, max-age=2592000")
            routes = {
                "/api/live": kern.live,
                "/api/instellingen": lambda: dict(kern.instellingen(), opgehaald=list(opgehaald)),
                "/api/batterij": kern.details,
                "/api/zon": kern.zonoverzicht,
                "/api/jaren": kern.eerdere_jaren,
                "/api/prijzen": lambda: kern.prijslijst(q["dag"]),
                "/api/verloop": lambda: kern.verloop(q["dag"]),
                "/api/verbruikers": lambda: kern.verbruikers(q["soort"]),
                "/api/vergelijk": lambda: kern.vergelijk(q["soort"], q.get("met", "")),
                "/api/totalen": lambda: kern.totalen(q["soort"], q["dag"]),
            }
            if url.path not in routes:
                return self._stuur(404, {"fout": "Niet gevonden"})

            def doe():
                try:
                    return routes[url.path]()
                except (KeyError, ValueError, OverflowError):
                    raise Ongeldig("Onbekende periode of datum.")
            self._veilig(doe)

        def do_POST(self):
            # Een andere website in je browser mag geen instellingen wijzigen.
            herkomst = self.headers.get("Origin")
            if (herkomst and urlparse(herkomst).netloc != self.headers.get("Host")) or \
                    not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self.close_connection = True
                return self._stuur(403, {"fout": "Geweigerd"})
            try:
                lengte = int(self.headers.get("Content-Length") or 0)
                if not 0 <= lengte <= 50000:
                    raise ValueError
                body = json.loads(self.rfile.read(lengte) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self.close_connection = True
                return self._stuur(400, {"fout": "Ongeldig verzoek"})
            routes = {"/api/koppel/p1": self._koppel_p1, "/api/koppel/batterij": self._koppel_batterij,
                      "/api/zoek/batterij": self._zoek_batterij, "/api/zoek/p1": self._zoek_p1,
                      "/api/koppel/zon": self._koppel_zon, "/api/zoek/zon": self._zoek_zon,
                      "/api/zon/beginstand": self._beginstand, "/api/zon/panelen": self._panelen, "/api/prijs": self._zet_prijs,
                      "/api/meters": self._zet_meterdatum,
                      "/api/rekening": self._zet_rekening,
                      "/api/slijtage": self._zet_slijtage, "/api/aandacht": self._druk_weg,
                      "/api/koppel/homebridge": self._koppel_homebridge, "/api/verbruiker/bewaar": self._bewaar_verbruiker,
                      "/api/verbruiker/wis": self._wis_verbruiker, "/api/verbruiker/kies": self._kies_stekkers,
                      "/api/verbruiker/indelen": self._deel_in, "/api/verbruiker/set": self._bewaar_set, "/api/verbruiker/beurt": self._kies_beurt, "/api/simulatie": self._simulatie}
            if self.path not in routes:
                return self._stuur(404, {"fout": "Niet gevonden"})
            self._veilig(lambda: routes[self.path](body))

        def _koppel_p1(self, body):
            cfg = {"ip": _ip(body.get("ip")), "api": "v1" if body.get("api") == "v1" else "v2",
                   "token": "", "vingerafdruk": ""}
            if cfg["api"] == "v2":
                cfg["token"], cfg["vingerafdruk"] = homewizard.koppel_v2(cfg["ip"])
            meting = homewizard.lees(cfg)
            kern.wijzig({"p1": cfg, "simulatie": False})
            return {"meting": meting}

        def _koppel_batterij(self, body):
            ip = _ip(body.get("ip"))
            info = batterij.lees_identiteit(ip, kern.cfg["batterij"]["poort"])
            kern.wijzig({"batterij": {"ip": ip, "teken": "auto", "net_teken": "auto"}, "slijtage": {"capaciteit": None}, "simulatie": False})
            return {"info": info}

        def _zoek_batterij(self, body):
            return zoeker.zoek(kern.cfg["batterij"]["poort"])

        def _koppel_zon(self, body):
            ip = _ip(body.get("ip"))
            with kern.zonslot:  # wacht tot een lopende meting klaar is
                poort, info = zon.zoek_poort(ip, kern.cfg["zon"]["unit"])
            kern.wijzig({"zon": {"ip": ip, "geen": False, "poort": poort, "serienummer": info["serienummer"]}, "simulatie": False})
            return {"info": info}

        def _zet_prijs(self, body):
            def bedrag(v, hoogste):
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= hoogste:
                    raise Ongeldig("Vul bij elk vak een bedrag in euro in, bijvoorbeeld 0,1108.")
                return v

            def per_jaar(v, hoogste):
                if not isinstance(v, dict) or not all(j.isdigit() and len(j) == 4 for j in v):
                    raise Ongeldig("Vul een bedrag per jaar in.")
                return {j: bedrag(w, hoogste) for j, w in v.items()}
            return kern.zet_prijs({
                "inkoop": bedrag(body.get("inkoop"), 1), "belasting": per_jaar(body.get("belasting"), 1),
                "levering_maand": bedrag(body.get("levering_maand"), 1000),
                "netbeheer_jaar": bedrag(body.get("netbeheer_jaar"), 10000),
                "vermindering": per_jaar(body.get("vermindering"), 10000)})

        def _zet_meterdatum(self, body):
            sinds = body.get("sinds")
            try:
                if sinds != "" and (datetime.strptime(sinds, "%Y-%m-%d").strftime("%Y-%m-%d") != sinds or sinds > datetime.now().strftime("%Y-%m-%d")):
                    raise ValueError
            except (TypeError, ValueError):
                raise Ongeldig("Vul een datum in die al is geweest, bijvoorbeeld 15-6-2024.")
            return kern.zet_meterdatum(sinds)

        def _zet_slijtage(self, body):
            prijs, cycli = body.get("prijs"), body.get("cycli")
            if prijs is None and cycli is None:
                return kern.zet_slijtage(None, None)
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (prijs, cycli)) or not 1 <= prijs <= 100000 or not 100 <= cycli <= 100000:
                raise Ongeldig("Vul een prijs in euro en een aantal laadcycli in, bijvoorbeeld 2000 en 5000. Of laat allebei leeg.")
            return kern.zet_slijtage(prijs, int(cycli))

        def _druk_weg(self, body):
            if not isinstance(body.get("id"), str):
                raise Ongeldig("Onbekend aandachtspunt.")
            return kern.druk_weg(body["id"], body.get("normaal") is True)

        def _zet_rekening(self, body):
            oud, wis = body.get("oud"), body.get("wis") is True
            if oud is not None and not isinstance(oud, str) or wis and oud is None:
                raise Ongeldig("Kies een rekening.")
            nieuw = None
            if not wis:
                nieuw = {}
                for s in ("van", "tot"):
                    try:
                        nieuw[s] = datetime.strptime(body.get(s), "%Y-%m-%d").strftime("%Y-%m-%d")
                    except (TypeError, ValueError):
                        raise Ongeldig("Vul bij Van en Tot een datum in, bijvoorbeeld 1-5-2025.")
                van, tot = (date.fromisoformat(nieuw[s]) for s in ("van", "tot"))
                if van >= tot:
                    raise Ongeldig("De einddatum moet na de begindatum liggen.")
                if tot > date.today():
                    raise Ongeldig("Deze periode is nog niet voorbij.")
                if van.year < 2000 or (tot - van).days > 800:
                    raise Ongeldig("Deze periode is te lang. Kijk de datums na.")
                for s in ("afname", "levering", "gas"):
                    v = body.get(s)
                    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1000000:
                        raise Ongeldig("Vul bij stroom en gas een getal in. Staat er niets op de rekening, vul dan 0 in.")
                    nieuw[s] = v
                if len(kern.cfg["rekeningen"]) >= 100:
                    raise Ongeldig("Er staan al 100 rekeningen in de lijst.")
            try:
                return kern.zet_rekening(oud, nieuw)
            except ValueError as e:
                raise Ongeldig(str(e))

        def _beginstand(self, body):
            standen = {s: body[s] for s in ("maand", "jaar") if body.get(s) is not None}
            if not standen or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1000000
                                  for v in standen.values()):
                raise Ongeldig("Vul een getal in, bijvoorbeeld 42,5.")
            if len(standen) == 2 and standen["maand"] > standen["jaar"]:
                raise Ongeldig("Deze maand kan niet hoger zijn dan dit jaar. Kijk of kWh en MWh goed staan.")
            return kern.zet_beginstand(standen)

        def _panelen(self, body):
            def getal(sleutel, hoogste):
                v = body.get(sleutel)
                if v is None:
                    return None
                if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= hoogste:
                    raise Ongeldig("Vul hele getallen in, bijvoorbeeld 10 panelen van 400 Wp.")
                return v
            if not isinstance(body.get("heeft"), bool):
                raise Ongeldig("Kies of je zonnepanelen hebt.")
            nieuw = {"geen": not body["heeft"], "aantal": getal("aantal", 1000), "wp": getal("wp", 2000)}
            if nieuw["geen"]:
                nieuw["ip"] = ""  # dan is er ook geen omvormer meer om uit te lezen
            kern.wijzig({"zon": nieuw})
            return kern.instellingen()

        def _zoek_zon(self, body):
            with kern.zonslot:
                return zoeker.zoek_zon([kern.cfg["batterij"]["ip"]])

        def _zoek_p1(self, body):
            return p1zoeker.zoek(kern.cfg["batterij"]["ip"])

        def _koppel_homebridge(self, body):
            if body.get("los") is True:
                return kern.koppel_homebridge(None)
            poort, naam, geheim = body.get("poort"), body.get("gebruiker"), body.get("wachtwoord")
            if isinstance(poort, bool) or not isinstance(poort, int) or not 1 <= poort <= 65535:
                raise Ongeldig("Vul een poort in, meestal 8581.")
            if not all(isinstance(t, str) and len(t) <= 200 for t in (naam, geheim)):
                raise Ongeldig("Vul een gebruikersnaam en wachtwoord in.")
            # Het wachtwoord moet elke keer mee. Anders kan iemand op je netwerk het bewaarde
            # wachtwoord naar een ander adres laten sturen.
            if naam and not geheim:
                raise Ongeldig("Vul ook het wachtwoord in.")
            return kern.koppel_homebridge({"ip": _ip(body.get("ip")), "poort": poort, "gebruiker": naam.strip(), "wachtwoord": geheim})

        def _bewaar_verbruiker(self, body):
            def getal(sleutel, hoogste, melding):
                v = body.get(sleutel)
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= hoogste:
                    raise Ongeldig(melding)
                return v
            naam, soort = body.get("naam"), body.get("soort")
            if not isinstance(naam, str) or not naam.strip() or len(naam) > 60:
                raise Ongeldig("Vul een naam in van hooguit 60 tekens.")
            uit = {"naam": naam.strip()}
            if body.get("groep") is not None:
                if body["groep"] not in [""] + [g["id"] for g in kern.cfg["verbruikers"]["groepen"]]:
                    raise Ongeldig("Deze groep bestaat niet meer.")
                uit["groep"] = body["groep"]
            if soort == "stekker":
                uit["watt"] = None if body.get("watt") is None else getal("watt", 20000, "Vul het vermogen in watt in, bijvoorbeeld 60.")
            elif soort != "hand":
                raise Ongeldig("Onbekend soort apparaat.")
            elif body.get("kwh_jaar") is not None:
                uit["kwh_jaar"] = getal("kwh_jaar", 100000, "Vul het verbruik per jaar in kWh in, bijvoorbeeld 150.")
            elif body.get("van") is not None or body.get("tot") is not None:
                if body.get("keer") is not None:
                    uit["keer"] = getal("keer", 100, "Vul in hoe vaak het apparaat aan staat, bijvoorbeeld 2.")
                    uit["kwh_beurt"] = getal("kwh_beurt", 50, "Vul in hoeveel kWh een beurt kost, bijvoorbeeld 0,9.")
                    if body.get("per") not in ("dag", "week") or not isinstance(body.get("nacht", False), bool):
                        raise Ongeldig("Kies of het aantal per dag of per week is.")
                    uit.update(per=body["per"], nacht=body.get("nacht", False))
                else:
                    uit["watt"] = getal("watt", 20000, "Vul het vermogen in watt in, bijvoorbeeld 1000.")
                tweede = "keer" in uit and (body.get("van2") is not None or body.get("tot2") is not None)
                for sleutel in ("van", "tot", "van2", "tot2") if tweede else ("van", "tot"):
                    if not isinstance(body.get(sleutel), str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", body[sleutel]):
                        raise Ongeldig("Vul een begintijd en een eindtijd in, bijvoorbeeld 17:30 en 18:30.")
                    uit[sleutel] = body[sleutel]
                if uit["van"] == uit["tot"]:
                    raise Ongeldig("De begintijd en de eindtijd zijn gelijk. Staat het apparaat altijd aan, kies dan 24 uur per dag.")
                if tweede:
                    if uit["van2"] == uit["tot2"]:
                        raise Ongeldig("De begintijd en de eindtijd van het tweede venster zijn gelijk.")
                    if _overlap(uit["van"], uit["tot"], uit["van2"], uit["tot2"]):
                        raise Ongeldig("De twee tijdvensters overlappen elkaar. Kies tijden die los van elkaar staan.")
                if uit.get("nacht"):
                    binnen = [beurten.in_nacht(uit["van"], uit["tot"])] + ([beurten.in_nacht(uit["van2"], uit["tot2"])] if tweede else [])
                    if True not in binnen:
                        raise Ongeldig("Zelf herkennen werkt tussen 23:00 en 8:00. Kies tijden die daarbinnen vallen.")
                    if None in binnen:
                        raise Ongeldig("Zelf herkennen werkt tussen 23:00 en 8:00. Laat elk tijdvenster daar helemaal in of helemaal buiten vallen.")
                if body.get("dagen", "alle") not in ("alle", "week", "weekend"):
                    raise Ongeldig("Kies op welke dagen het apparaat aan staat.")
                if "keer" not in uit:
                    uit["dagen"] = body.get("dagen", "alle")
            else:
                uit["watt"] = getal("watt", 20000, "Vul het vermogen in watt in, bijvoorbeeld 10.")
                uit["uren"] = getal("uren", 24, "Vul in hoeveel uur per dag het apparaat aan staat, van 0 tot 24.")
            if soort == "hand" and body.get("maanden") is not None:
                m = body["maanden"]
                if not isinstance(m, list) or len(m) != 2 or not all(type(x) is int and 1 <= x <= 12 for x in m):
                    raise Ongeldig("Kies een eerste en een laatste maand.")
                uit["maanden"] = m
            try:
                return kern.bewaar_verbruiker(soort, str(body.get("id") or ""), uit)
            except KeyError:
                raise Ongeldig("Deze stekker staat niet meer in Homebridge.")
            except ValueError as e:
                raise Ongeldig(str(e))

        def _kies_beurt(self, body):
            keuze = body.get("apparaten")
            if type(body.get("id")) is not int or not isinstance(keuze, list) or not all(isinstance(i, str) for i in keuze):
                raise Ongeldig("Kies welk apparaat het was.")
            try:
                return kern.kies_beurt(body["id"], keuze)
            except KeyError:
                raise Ongeldig("Deze beurt of dit apparaat is er niet meer. Open het scherm opnieuw.")

        def _bewaar_set(self, body):
            naam, watt, leden = body.get("naam"), body.get("watt"), body.get("stekkers")
            if not isinstance(naam, str) or not naam.strip() or len(naam) > 60:
                raise Ongeldig("Geef de set een naam van hooguit 60 tekens.")
            if body.get("groep") not in [""] + [g["id"] for g in kern.cfg["verbruikers"]["groepen"]]:
                raise Ongeldig("Kies een groep.")
            if watt is not None and (isinstance(watt, bool) or not isinstance(watt, (int, float)) or not math.isfinite(watt) or not 0 <= watt <= 20000):
                raise Ongeldig("Vul het vermogen van de hele set in watt in, bijvoorbeeld 80, of laat het leeg.")
            if not isinstance(leden, list) or not all(isinstance(i, str) for i in leden) or len(set(leden)) < 2:
                raise Ongeldig("Kies minstens twee stekkers die samen schakelen.")
            try:
                return kern.bewaar_set(str(body.get("id") or ""), {"naam": naam.strip(), "groep": body["groep"], "watt": watt, "stekkers": sorted(set(leden))})
            except ValueError as e:
                raise Ongeldig(str(e))

        def _kies_stekkers(self, body):
            keuze = body.get("keuze")
            if not isinstance(keuze, dict) or not all(isinstance(v, bool) for v in keuze.values()):
                raise Ongeldig("Kies welke stekkers meetellen.")
            return kern.kies_stekkers(keuze)

        def _deel_in(self, body):
            groepen, indeling = body.get("groepen"), body.get("indeling")
            if not isinstance(groepen, list) or len(groepen) > MAX_GROEPEN:
                raise Ongeldig("Je kunt hooguit %d groepen maken." % MAX_GROEPEN)
            if not all(isinstance(g, dict) and isinstance(g.get("id"), str) and g["id"] and isinstance(g.get("naam"), str) for g in groepen):
                raise Ongeldig("Onbekende groep.")
            groepen = [{"id": g["id"], "naam": g["naam"].strip()} for g in groepen]
            if any(not g["naam"] or len(g["naam"]) > 30 for g in groepen):
                raise Ongeldig("Geef elke groep een naam van hooguit 30 tekens.")
            if len({g["naam"].lower() for g in groepen} | {"overig"}) <= len(groepen) or len({g["id"] for g in groepen}) < len(groepen):
                raise Ongeldig("Elke groep heeft een eigen naam nodig. Overig bestaat al.")
            if not isinstance(indeling, dict) or not all(isinstance(v, str) for v in indeling.values()):
                raise Ongeldig("Kies per apparaat een groep.")
            return kern.deel_in(groepen, indeling)

        def _wis_verbruiker(self, body):
            if body.get("soort") not in ("hand", "stekker", "set") or not isinstance(body.get("id"), str):
                raise Ongeldig("Onbekend apparaat.")
            return kern.wis_verbruiker(body["soort"], body["id"])

        def _simulatie(self, body):
            kern.wijzig({"simulatie": body.get("aan") is True})
            return kern.instellingen()

    return ThreadingHTTPServer((host, poort), Handler)
