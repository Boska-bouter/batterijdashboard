"""Webserver voor het dashboard. Bedoeld voor het thuisnetwerk, niet voor internet."""
import ipaddress
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import batterij, homewizard, p1zoeker, zoeker, zon

log = logging.getLogger("energie")
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")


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
            except (homewizard.P1Fout, batterij.BatterijFout, zoeker.ZoekFout) as e:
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
                # De iPad mag de pagina bewaren. Dan opent de app ook als de NAS of de wifi nog wakker wordt;
                # is er een nieuwere versie, dan haalt de pagina die zelf op.
                with open(WEB, "rb") as f:
                    return self._stuur(200, f.read(), "text/html; charset=utf-8", "private, max-age=2592000")
            routes = {
                "/api/live": kern.live,
                "/api/instellingen": kern.instellingen,
                "/api/batterij": kern.details,
                "/api/zon": kern.zonoverzicht,
                "/api/prijzen": lambda: kern.prijslijst(q["dag"]),
                "/api/verloop": lambda: kern.verloop(q["dag"]),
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
                if not 0 <= lengte <= 10000:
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
                      "/api/simulatie": self._simulatie}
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
            kern.wijzig({"batterij": {"ip": ip, "teken": "auto", "net_teken": "auto"}, "simulatie": False})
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

        def _simulatie(self, body):
            kern.wijzig({"simulatie": body.get("aan") is True})
            return kern.instellingen()

    return ThreadingHTTPServer((host, poort), Handler)
