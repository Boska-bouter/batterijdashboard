"""Leest via de webpagina van Homebridge (Homebridge UI) welke stekkers aan of uit staan.

Dit bestand kent alleen aanmelden en de lijst met accessoires opvragen. De app kan dus niets
schakelen. Homebridge geeft die lijst alleen als bij de instellingen van de Homebridge UI de
"insecure mode" (accessoires bedienen) aanstaat.
"""
import hashlib
import http.client
import json

TIMEOUT = 15
SOORTEN = {"Outlet": "stopcontact", "Switch": "schakelaar"}


class HomebridgeFout(Exception):
    pass


class AanmeldFout(HomebridgeFout):
    """Naam of wachtwoord klopt niet. Niet blijven proberen: na tien keer blokkeert Homebridge het account even."""


class Homebridge:
    def __init__(self, cfg):
        self.ip, self.poort = cfg["ip"], cfg["poort"]
        self.gebruiker, self.wachtwoord = cfg["gebruiker"], cfg["wachtwoord"]
        self.token = None

    def _verzoek(self, methode, pad, body=None):
        conn = http.client.HTTPConnection(self.ip, self.poort, timeout=TIMEOUT)
        kop = {"Accept": "application/json"}
        if body is not None:
            body, kop["Content-Type"] = json.dumps(body), "application/json"
        if self.token:
            kop["Authorization"] = "Bearer " + self.token
        try:
            conn.request(methode, pad, body, kop)
            antwoord = conn.getresponse()
            status, ruw = antwoord.status, antwoord.read(20000000)
        except (OSError, http.client.HTTPException) as e:
            raise HomebridgeFout("Homebridge is niet bereikbaar op %s:%s (%s)" % (self.ip, self.poort, e))
        finally:
            conn.close()
        try:
            return status, json.loads(ruw)
        except ValueError:
            return status, None

    def _meld_aan(self):
        self.token = None
        if self.gebruiker:
            status, d = self._verzoek("POST", "/api/auth/login", {"username": self.gebruiker, "password": self.wachtwoord})
        else:
            status, d = self._verzoek("POST", "/api/auth/noauth", {})
        if status == 412:
            raise AanmeldFout("Dit Homebridge-account vraagt een extra code (2FA). Maak in Homebridge een aparte gebruiker zonder 2FA.")
        if status == 429:
            raise AanmeldFout("Homebridge blokkeert het aanmelden na te veel pogingen. Wacht vijf minuten en koppel opnieuw.")
        if status in (400, 401, 403):
            raise AanmeldFout("De gebruikersnaam of het wachtwoord van Homebridge klopt niet." if self.gebruiker else
                              "Homebridge vraagt een gebruikersnaam en wachtwoord.")
        if status not in (200, 201) or not isinstance(d, dict) or not d.get("access_token"):
            raise HomebridgeFout("Op %s:%s antwoordt iets, maar dat lijkt niet de Homebridge UI (HTTP %s)." % (self.ip, self.poort, status))
        self.token = d["access_token"]

    def stekkers(self):
        """[{"id", "naam", "aan", "type", "geen_stekker"}]; aan is None als Homebridge de stand niet weet."""
        if not self.token:
            self._meld_aan()
        status, d = self._verzoek("GET", "/api/accessories")
        if status == 401:  # de aanmelding verloopt na een paar uur
            self._meld_aan()
            status, d = self._verzoek("GET", "/api/accessories")
        if status == 400:
            raise HomebridgeFout("Homebridge geeft de stekkers nog niet door. Zet in de instellingen van de Homebridge UI "
                                 "het bedienen van accessoires (insecure mode) aan en herstart Homebridge.")
        if status != 200 or not isinstance(d, list):
            raise HomebridgeFout("Homebridge gaf geen lijst met accessoires (HTTP %s)." % status)
        return ontleed(d)


def _geen_stekker(model, naam):
    """Waarom een schakelaar zeker geen stekker is, of None. Bij twijfel None: een echte stekker mag niet verdwijnen.

    De Tuya-koppelingen zetten bij een scene het model op "scene" (SceneAccessory en getSceneList in
    @homebridge-plugins/homebridge-tuya en @0x5e/homebridge-tuya-platform). "switch_inching" is daar de
    instelling waarmee een stekker zichzelf na een tijdje uitzet.
    """
    if model.strip().lower() == "scene":
        return "scene"
    return "instelling" if naam.strip().lower() == "switch_inching" else None


def ontleed(diensten):
    uit = []
    for s in diensten:
        if not isinstance(s, dict) or s.get("type") not in SOORTEN:
            continue
        stand = [c.get("value") for c in s.get("serviceCharacteristics") or [] if c.get("type") == "On"]
        if not stand:
            continue
        info = s.get("accessoryInformation") or {}
        naam, apparaat = str(s.get("serviceName") or "").strip(), str(info.get("Name") or "").strip()
        geen_stekker = _geen_stekker(str(info.get("Model") or ""), naam)
        if apparaat and naam and apparaat.lower() not in naam.lower():  # stekkerdoos: "Stopcontact 1" zegt te weinig
            naam = apparaat + ", " + naam
        # Niet het uniqueId van Homebridge: dat werd bij een update van de Homebridge UI anders berekend.
        sleutel = "%s|%s|%s" % ((s.get("instance") or {}).get("username"), s.get("aid"), s.get("iid"))
        uit.append({"id": hashlib.sha256(sleutel.encode("utf-8")).hexdigest()[:16], "naam": naam or apparaat or "Stekker",
                    "aan": None if stand[0] is None else bool(stand[0]),
                    "type": SOORTEN[s["type"]], "geen_stekker": geen_stekker})
    return uit
