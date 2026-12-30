"""Tests met een nagemaakte P1-meter en batterij. Uitvoeren: python3 -m unittest discover -s tests"""
import json
import os
import shutil
import socket
import socketserver
import sqlite3
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["TZ"] = "Europe/Amsterdam"
time.tzset()

from energie import VERSIE, aandacht, batterij, beheer, beurten, bijwerken, homebridge, homewizard, jaren, kern, omzet, opslag, p1zoeker, prijzen, server, verbruikers, zelf, zoeker, zon  # noqa: E402



def _geen_internet(*_, **__):
    raise prijzen.PrijsFout("geen internet in de tests")


prijzen_haal_echt, prijzen.haal = prijzen.haal, _geen_internet

V1 = {"active_power_w": -543, "total_power_import_kwh": 13779.338, "total_power_export_kwh": 12.5,
      "external": [{"type": "water_meter", "value": 123.4, "unit": "m3"},
                   {"type": "gas_meter", "value": 2569.646, "unit": "m3"}]}
V2 = {"power_w": 250, "energy_import_t1_kwh": 10830.511, "energy_import_t2_kwh": 2948.827,
      "energy_export_t1_kwh": 1285.951, "energy_export_t2_kwh": 2876.51}


def in_draad(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class NepP1(BaseHTTPRequestHandler):
    knop = False

    def log_message(self, *_):
        pass

    def antwoord(self, status, d):
        b = json.dumps(d).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/api/v1/data":
            return self.antwoord(200, V1)
        ok = self.headers.get("Authorization") == "Bearer ABC" and self.headers.get("X-Api-Version") == "2"
        self.antwoord(200 if ok else 401, V2 if ok else {})

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if NepP1.knop:
            return self.antwoord(200, {"token": "ABC"})
        self.antwoord(403, {"error": "user:creation-not-enabled"})


def registers():
    r = {}

    def zet(adres, *woorden):
        for i, w in enumerate(woorden):
            r[adres + i] = w & 0xFFFF

    def lang(adres, v):
        zet(adres, v >> 16, v)

    def tekst(adres, t, n):
        zet(adres, *struct.unpack(">%dH" % n, t.encode().ljust(n * 2, b"\0")))
    zet(30000, *[0] * 32)
    tekst(30000, "MQ2200-M-AC", 16)
    tekst(30016, "NEP0000000000001", 16)
    zet(37003, 0x107)
    zet(37032, 1)
    zet(37609, *[0] * 25)
    zet(37611, -35, 12)
    zet(37624, 98)
    zet(37617, 312, 298, 3310, 3288)
    zet(37632, 205)
    zet(37635, 211)
    zet(39123, 2305)
    zet(39063, 1 << 2, 0, 0, 0, 1 << 8, 1 << 5, 1 << 10)
    zet(39225, *[0] * 14)
    lang(39237, -550)
    zet(39423, 67)
    zet(39605, *[0] * 28)
    lang(39613, 4200)
    lang(39617, 150000)
    zet(38801, 1, *[0] * 14)
    lang(38802, 2314)
    lang(39168, 1234)
    lang(39605, 70000)  # 700,00 kWh past niet in 16 bits
    lang(39609, 12345)
    zet(49203, 1)
    return r


class NepBatterij(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            kop = self.request.recv(12, 0x100)  # MSG_WAITALL
            if len(kop) < 12:
                return
            nr, _, _, unit, fc, adres, n = struct.unpack(">HHHBBHH", kop)
            self.server.functies.add(fc)
            regs = self.server.regs
            if all(a in regs for a in range(adres, adres + n)):
                pdu = struct.pack(">BB%dH" % n, 3, n * 2, *[regs[a] for a in range(adres, adres + n)])
            else:
                pdu = b"\x83\x02"
            bericht = struct.pack(">HHHB", nr, 0, len(pdu) + 1, unit) + pdu
            self.request.sendall(bericht[:5])  # in stukken, zoals op een echt netwerk
            self.request.sendall(bericht[5:])


def nep_batterij():
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), NepBatterij)
    srv.daemon_threads = True
    srv.regs, srv.functies = registers(), set()
    return in_draad(srv)


def zonregisters():
    r = {40000 + i: 0 for i in range(120)}

    def zet(adres, *woorden):
        r.update({adres + i: w & 0xFFFF for i, w in enumerate(woorden)})
    zet(40000, 0x5375, 0x6E53, 1, 65)
    for adres, t, n in ((40004, "SolarEdge", 16), (40020, "SE4000H", 16), (40044, "0004.0018", 8), (40052, "NEP00001", 16)):
        zet(adres, *struct.unpack(">%dH" % n, t.encode().ljust(n * 2, b"\0")))
    zet(40069, 101, 50)
    zet(40083, 21534, -1)
    zet(40093, 10000123 >> 16, 10000123, 0)
    zet(40103, 4125)
    zet(40106, -2, 4)
    return r


def nep_omvormer():
    srv = nep_batterij()
    srv.regs = zonregisters()
    return srv


class ZonTest(unittest.TestCase):
    def test_lezen(self):
        srv = nep_omvormer()
        poort = srv.server_address[1]
        info = zon.lees_identiteit("127.0.0.1", poort)
        self.assertEqual((info["model"], info["serienummer"]), ("SE4000H", "NEP00001"))
        self.assertEqual(zon.lees("127.0.0.1", poort),
                         {"vermogen_w": 2153, "opwek_kwh": 10000.123, "temperatuur": 41.25, "status": "Levert stroom", "storing": False})
        self.assertEqual(srv.functies, {3})  # nooit schrijven

    def test_nacht_en_storing(self):
        srv = nep_omvormer()
        srv.regs.update({40083: 0x8000, 40084: 0x8000, 40103: 0x8000, 40107: 2, 40093: 0, 40094: 0})
        d = zon.lees("127.0.0.1", srv.server_address[1])
        self.assertEqual((d["vermogen_w"], d["opwek_kwh"], d["temperatuur"], d["status"]), (0, None, None, "Slaapstand"))
        srv.regs[40107] = 4
        with self.assertRaises(zon.ZonFout):
            zon.lees("127.0.0.1", srv.server_address[1])
        srv.regs.update({40083: -5, 40084: 0, 40107: 7})
        srv.regs[40083] &= 0xFFFF
        d = zon.lees("127.0.0.1", srv.server_address[1])
        self.assertEqual((d["vermogen_w"], d["storing"]), (0, True))

    def test_zoeken_kent_batterij_niet_als_omvormer(self):
        omv, accu = nep_omvormer(), nep_batterij()
        p = (omv.server_address[1], accu.server_address[1])
        gevonden = zoeker.zoek_zon_adressen(["127.0.0.1"], p)
        self.assertEqual([(a["model"], a["herkend"], a["poort"]) for a in gevonden], [("SE4000H", True, p[0])])
        with self.assertRaisesRegex(zon.ZonFout, "geen SolarEdge"):
            zon.zoek_poort("127.0.0.1", poorten=p[1:])
        self.assertEqual(zoeker.zoek_zon_adressen(["127.0.0.1"], (1, p[1])), [])
        with self.assertRaisesRegex(zon.ZonFout, "Modbus TCP"):
            zon.zoek_poort("127.0.0.1", poorten=(1,), pauze=0)


def prijsantwoord(begin, n, stap=3600, prijs=lambda i: 0.01 * i):
    def t(ts):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    return {"base": [{"start": t(begin + i * stap), "end": t(begin + (i + 1) * stap), "price": {"value": str(prijs(i))}} for i in range(n)]}


class PrijsTest(unittest.TestCase):
    CFG = {"btw_pct": 21, "inkoop": 0.02, "belasting": {"2026": 0.11, "2027": 0.10}, "levering_maand": 6.0,
           "netbeheer_jaar": 450.0, "vermindering": {"2026": 600.0, "2027": 610.0}}  # verzonnen bedragen

    def test_ontleden(self):
        d0 = int(datetime(2026, 12, 27).timestamp())
        uren = prijzen.ontleed(json.loads(json.dumps(prijsantwoord(d0, 24))))
        self.assertEqual((len(uren), uren[d0 + 4 * 3600]), (24, 0.04))
        kwartier = prijzen.ontleed(prijsantwoord(d0, 8, 900, lambda i: [0.1, 0.2, 0.3, 0.4][i % 4]))
        self.assertEqual({k: round(v, 5) for k, v in kwartier.items()}, {d0: 0.25, d0 + 3600: 0.25})
        self.assertEqual(prijzen.ontleed({}), {})

    def test_opbouw_en_jaarwisseling(self):
        oud, nieuw = (int(datetime(j, m, 1).timestamp()) for j, m in ((2026, 12), (2027, 1)))
        self.assertAlmostEqual(prijzen.totaalprijs(self.CFG, oud, 0.1), 0.121 + 0.02 + 0.11)
        self.assertAlmostEqual(prijzen.totaalprijs(self.CFG, nieuw, 0.1), 0.121 + 0.02 + 0.10)
        self.assertEqual(prijzen.van_jaar(self.CFG["belasting"], 2030), 0.10)

    def test_vaste_kosten(self):
        def vast(*dagen):
            return prijzen.vaste_kosten(self.CFG, *(datetime(*d).timestamp() for d in dagen))
        self.assertAlmostEqual(vast((2026, 1, 1), (2027, 1, 1)), 6.0 * 12 + 450.0 - 600.0)
        self.assertAlmostEqual(vast((2026, 12, 26), (2026, 12, 27)), 6.0 / 31 - 150 / 365)
        self.assertAlmostEqual(vast((2027, 1, 1), (2027, 2, 1)), 6.0 + 31 * (450.0 - 610.0) / 365)

    def test_teruglevering_telt_pas_vanaf_2027(self):
        for jaar, bedrag in ((2026, 0), (2027, 0.27)):
            ts = int(datetime(jaar, 12, 31, 12).timestamp())
            uren = [(ts, 0, 3, 0.10), (ts + 3600, 0, 1, -0.03)]  # bij een prijs onder nul betaal je voor terugleveren
            r = prijzen.rekening(self.CFG, uren, ts, ts)
            self.assertAlmostEqual(r["teruglevering"], bedrag)
            self.assertAlmostEqual(r["totaal"], -bedrag)

    def test_opbrengst_batterij(self):
        def reken(jaar, *uren):
            ts = int(datetime(jaar, 12, 27).timestamp())
            dagen, over = prijzen.opbrengst(self.CFG, [(ts + u[0] * 3600,) + u[1:] for u in uren], 0.8)
            return dagen["%d-12-27" % jaar], over

        def prijs(kaal, bel=0.11):
            return kaal * 1.21 + 0.02 + bel

        # Alleen laden: nog geen opbrengst, wel voorraad. 5 kWh erin geeft 4 kWh eruit.
        d, (kwh, waarde) = reken(2026, (2, 5, 0, 6, 0, 0.05))
        self.assertEqual((d["bespaard"], d["kosten"], round(kwh, 6)), (0, 0, 4))
        self.assertAlmostEqual(waarde, 5 * prijs(0.05))
        # De helft weer ontladen in een duur uur; het verlies zit in de kosten.
        d, (kwh, waarde) = reken(2026, (2, 5, 0, 6, 0, 0.05), (18, 0, 2, 0, 0, 0.2))
        self.assertAlmostEqual(d["bespaard"], 2 * prijs(0.2))
        self.assertAlmostEqual(d["kosten"], 2.5 * prijs(0.05))
        self.assertAlmostEqual(kwh, 2)
        # Vanaf 2027 kost laden met zon, en levert ontladen naar het net, alleen de beursprijs.
        d, _ = reken(2027, (12, 5, 0, 2, 0, 0.05), (18, 0, 4, 0, 1, 0.2))
        self.assertAlmostEqual(d["kosten"], 2 * prijs(0.05, 0.10) + 3 * 0.05)
        self.assertAlmostEqual(d["bespaard"], 3 * prijs(0.2, 0.10) + 0.2)
        # Wat er al in zat of zonder prijs is geladen telt niet mee.
        d, (kwh, _) = reken(2026, (1, 5, 0, 5, 0, None), (18, 0, 3, 0, 0, 0.2))
        self.assertEqual((d["geladen"], d["ontladen"], d["geteld"], d["bespaard"], kwh), (5, 3, 0, 0, 0))

    def test_opbrengst_in_totalen(self):
        with tempfile.TemporaryDirectory() as m:
            k = kern.Kern(m)
            k.cfg["simulatie"], k.opslag = False, opslag.Opslag(":memory:")
            k.cfg["prijs"].update(kern.VOORBEELDCONTRACT)
            k.p1 = k.accu = k.zon = kern.Bron()
            k.minuten, k.standen = {}, {}
            nu = datetime.now()
            d0 = int((nu.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)).timestamp())
            gisteren = datetime.fromtimestamp(d0).strftime("%Y-%m-%d")
            u = 3600
            self.assertIsNone(k.totalen("dag", gisteren)["opbrengst"])
            # Gisteren van 2 tot 3 uur 4 kWh geladen, van 18 tot 19 uur 2 kWh ontladen.
            k.opslag.bewaar([], [(d0 + a * u, n, 0, None, g, o, None) for a, n, g, o in
                                 ((0, 0, 100, 86), (2, 0, 100, 86), (3, 4, 104, 86), (18, 4, 104, 86), (19, 4, 104, 88))])
            self.assertIsNone(k.totalen("dag", gisteren)["opbrengst"])
            k.opslag.bewaar_prijzen({d0 + i * u: 0.2 if i == 18 else 0.05 for i in range(24)})
            r = k.totalen("dag", gisteren)["opbrengst"]
            self.assertEqual((r["vanaf"], r["rendement"], r["dag"]["geladen"], r["dag"]["geteld"]), (d0, 0.85, 4, 2))
            self.assertEqual(round(r["voorraad_kwh"], 2), 1.4)
            self.assertGreater(r["dag"]["bespaard"], r["dag"]["kosten"])
            for soort in ("week", "maand", "kwartaal", "jaar"):  # hetzelfde bedrag, waar je ook kijkt
                self.assertEqual(k.totalen(soort, gisteren)["opbrengst"][soort]["bespaard"], r["dag"]["bespaard"])
            self.assertIsNone(k.totalen("dag", "2020-01-01")["opbrengst"]["jaar"])
            k.opslag.sluit()

    def test_rekening_telt_op(self):
        dag = int(datetime(2026, 12, 26).timestamp())
        r = prijzen.rekening(self.CFG, [(dag, 10, 1.5, 0.10)], dag, dag + 86400)
        self.assertEqual([round(r[k], 2) for k in ("levering", "belasting", "vast", "totaal")], [1.41, 1.10, -0.22, 2.29])

    def test_fouten(self):
        def fout(e):
            def f(*_, **__):
                raise e
            return f
        echt = prijzen.urllib.request.urlopen
        try:
            prijzen.urllib.request.urlopen = fout(urllib.error.HTTPError("x", 404, "", {}, None))
            self.assertEqual(prijzen_haal_echt(datetime(2026, 12, 28)), {})
            for e in (urllib.error.HTTPError("x", 500, "", {}, None), urllib.error.URLError("weg"), socket.timeout()):
                prijzen.urllib.request.urlopen = fout(e)
                with self.assertRaises(prijzen.PrijsFout):
                    prijzen_haal_echt(datetime(2026, 12, 28))
        finally:
            prijzen.urllib.request.urlopen = echt

    def test_kosten(self):
        o = opslag.Opslag(":memory:")
        d0 = int(datetime(2026, 12, 27).timestamp())
        o.bewaar([], [(d0 + i * 1800, i, 0, None, None, None) for i in range(7)])  # 2 kWh per uur, drie uur lang
        self.assertEqual(o.net_met_prijs(d0, d0 + 86400, None), ([], True))
        o.bewaar_prijzen({d0: 0.1, d0 + 3600: 0.2, d0 + 7200: -0.05})
        self.assertEqual(o.net_met_prijs(d0, d0 + 86400, None), ([(d0, 2, 0, 0.1), (d0 + 3600, 2, 0, 0.2), (d0 + 7200, 2, 0, -0.05)], False))


class P1Test(unittest.TestCase):
    def test_v1(self):
        srv = in_draad(HTTPServer(("127.0.0.1", 0), NepP1))
        m = homewizard.lees({"api": "v1", "ip": "127.0.0.1:%d" % srv.server_port})
        self.assertEqual(m, {"net_w": -543, "afname_kwh": 13779.338, "levering_kwh": 12.5, "gas_m3": 2569.646})

    def test_v2_koppelen_en_certificaat(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=p1", "-days", "2",
                            "-keyout", d + "/k", "-out", d + "/c"], check=True, stderr=subprocess.DEVNULL)
            srv = HTTPServer(("127.0.0.1", 0), NepP1)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(d + "/c", d + "/k")
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        in_draad(srv)
        ip = "127.0.0.1:%d" % srv.server_port
        NepP1.knop = False
        with self.assertRaises(homewizard.KnopNietIngedrukt):
            homewizard.koppel_v2(ip)
        NepP1.knop = True
        token, vinger = homewizard.koppel_v2(ip)
        cfg = {"api": "v2", "ip": ip, "token": token, "vingerafdruk": vinger}
        self.assertEqual(homewizard.lees(cfg),
                         {"net_w": 250, "afname_kwh": 13779.338, "levering_kwh": 4162.461, "gas_m3": None})
        with self.assertRaisesRegex(homewizard.P1Fout, "certificaat"):
            homewizard.lees(dict(cfg, vingerafdruk="0" * 64))
        with self.assertRaisesRegex(homewizard.P1Fout, "token"):
            homewizard.lees(dict(cfg, token="fout"))

    def test_onbereikbaar(self):
        with self.assertRaisesRegex(homewizard.P1Fout, "niet bereikbaar"):
            homewizard.lees({"api": "v1", "ip": "127.0.0.1:1"})


class BatterijTest(unittest.TestCase):
    def test_lezen(self):
        srv = nep_batterij()
        info = batterij.lees_identiteit("127.0.0.1", srv.server_address[1])
        self.assertEqual(info, {"model": "MQ2200-M-AC", "serienummer": "NEP0000000000001",
                                "bms_versie": "1.0.7", "modules": 1})
        m = batterij.lees("127.0.0.1", srv.server_address[1])
        self.assertEqual((m["vermogen_ruw"], m["soc"], m["geladen_kwh"], m["ontladen_kwh"]), (-550, 67, 700.0, 123.45))
        self.assertEqual((m["temperatuur"], m["conditie"], m["capaciteit_kwh"], m["resterend_kwh"]), (-3.5, 98, 2.05, 0.25))
        self.assertEqual((m["status"], m["werkmodus"]), ("In bedrijf", "Eigen verbruik"))
        self.assertEqual(m["storingen"], ["Afwijkende netspanning", "Verbinding met het BMS weg",
                                          "Onbekende melding 2.5"])
        self.assertEqual(srv.functies, {3})  # er wordt uitsluitend gelezen

    def test_details(self):
        srv = nep_batterij()
        d = batterij.samenvatting(batterij.lees_details("127.0.0.1", srv.server_address[1]))
        self.assertEqual((d["cel_verschil_mv"], d["temperatuur_verschil"], d["capaciteit_pct"]), (22, 1.4, 97))
        self.assertEqual((d["spanning"], d["modules"], d["cycli"]), ([231.4], 1, 60))
        self.assertEqual(d["rendement"], 18)  # (123,45 + 2,05 x 12%) / 700
        self.assertEqual(srv.functies, {3})

    def test_details_met_ontbrekende_en_onzinnige_registers(self):
        srv = nep_batterij()
        for r in (37635, 37032, 38801):
            del srv.regs[r]
        srv.regs.update({37619: 0, 37620: 65535})
        srv.regs.update({39605: 0, 39606: 500})  # pas 5 kWh geladen
        d = batterij.samenvatting(batterij.lees_details("127.0.0.1", srv.server_address[1]))
        self.assertEqual(d["spanning"], [230.5])  # dan de spanning die de batterij zelf meet
        for sleutel in ("rendement", "ontwerp_kwh", "capaciteit_pct", "modules", "cel_verschil_mv"):
            self.assertNotIn(sleutel, d)
        self.assertEqual(batterij.samenvatting({}), {"spanning": []})

    def test_geen_meter_bij_batterij(self):
        srv = nep_batterij()
        srv.regs.update({38801: 0, 39168: 0, 39169: 0})
        self.assertNotIn("net_ruw", batterij.lees("127.0.0.1", srv.server_address[1]))

    def test_ontbrekend_blok(self):
        srv = nep_batterij()
        del srv.regs[49203]
        self.assertNotIn("werkmodus", batterij.lees("127.0.0.1", srv.server_address[1]))

    def test_richting(self):
        def loop(ruw, laden):
            t = kern.Tekenbepaler("auto")
            for i in range(6):
                stand = 5 + i * 0.01
                t.verwerk({"vermogen_ruw": ruw, "geladen_kwh": stand if laden else 5,
                           "ontladen_kwh": 5 if laden else stand})
            return t.bevestigd, t.teken
        self.assertEqual(loop(600, True), (True, 1))
        self.assertEqual(loop(-600, False), (True, 1))
        self.assertEqual(loop(-600, True), (True, -1))
        self.assertEqual(loop(600, False), (True, -1))
        self.assertEqual(loop(0, True)[0], False)


class ZoekerTest(unittest.TestCase):
    def test_vindt_batterij_en_ander_apparaat(self):
        nep = nep_batterij()
        poort = nep.server_address[1]
        ander = socketserver.ThreadingTCPServer(("127.0.0.3", poort), NepBatterij)
        ander.daemon_threads, ander.regs, ander.functies = True, {}, set()
        in_draad(ander)
        gevonden = zoeker.zoek_adressen(["127.0.0.3", "127.0.0.2", "127.0.0.1"], poort)
        self.assertEqual([(a["ip"], a["herkend"]) for a in gevonden], [("127.0.0.1", True), ("127.0.0.3", False)])
        self.assertEqual(gevonden[0]["serienummer"], "NEP0000000000001")
        self.assertEqual(nep.functies | ander.functies, {3})

    def test_p1_zoeken(self):
        ontvangen = []

        class Telegram(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.sendall(b"/ISK5 test\r\n1-0:1.7.0(00.193*kW)\r\n")
                try:
                    ontvangen.append(self.request.recv(100))
                except ConnectionResetError:
                    ontvangen.append(b"")
        web = in_draad(HTTPServer(("127.0.0.5", 0), NepP1))
        stroom = in_draad(socketserver.ThreadingTCPServer(("127.0.0.6", 0), Telegram))
        a = p1zoeker.onderzoek(["127.0.0.5", "127.0.0.6", "127.0.0.7"], (web.server_port,), (stroom.server_address[1],))
        per_ip = {x["ip"]: x for x in a}
        self.assertEqual(per_ip["127.0.0.5"]["reden"], "HomeWizard-meetgegevens op /api/v1/data")
        self.assertTrue(per_ip["127.0.0.5"]["homewizard"])
        self.assertIn("P1-telegram", per_ip["127.0.0.6"]["reden"])
        self.assertEqual(per_ip["127.0.0.7"]["kans"], "overig")
        time.sleep(0.2)
        self.assertEqual(ontvangen[-1:], [b""])  # er is alleen geluisterd

    def test_mdns(self):
        kop = struct.pack(">6H", 0, 0x8400, 0, 1, 0, 0)
        antwoord = kop + b"\x05_http\x04_tcp\x05local\0" + struct.pack(">HHIH", 12, 1, 10, 8) + b"\x05meter\xc0\x0c"
        self.assertEqual(p1zoeker._mdns_namen(antwoord), ["meter._http._tcp.local"])
        with self.assertRaises(ValueError):  # verwijzing naar zichzelf mag niet blijven hangen
            p1zoeker._mdns_namen(kop + b"\xc0\x0c" + b"\0" * 10)

    def test_bereik_blijft_thuis(self):
        self.assertEqual([str(n) for n in zoeker.bereik([
            ("192.168.1.20", "255.255.255.0"), ("192.168.1.21", "255.255.255.0"),  # zelfde netwerk, twee kabels
            ("10.0.5.9", "255.0.0.0"), ("8.8.8.8", "255.255.255.0"), ("127.0.0.1", "255.0.0.0"),
            ("169.254.3.4", "255.255.0.0")])], ["192.168.1.0/24", "10.0.5.0/24"])


class BijwerkTest(unittest.TestCase):
    """Bijwerken moet lukken, ook als de map is verwijderd terwijl de app nog draait."""

    def setUp(self):
        self.basis = os.path.realpath(tempfile.mkdtemp())
        self.map = os.path.join(self.basis, "energie dashboard")  # spatie in het pad
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.poort = s.getsockname()[1]
        self.processen = []

    def tearDown(self):
        for p in self.processen:
            if p.poll() is None:
                p.kill()
            p.wait()
        shutil.rmtree(self.basis)

    def zet_neer(self, versie):
        bron = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        os.makedirs(os.path.join(self.map, "data"), exist_ok=True)
        shutil.copy(os.path.join(bron, "start.sh"), self.map)
        doel = os.path.join(self.map, "energie")
        shutil.rmtree(doel, ignore_errors=True)
        shutil.copytree(os.path.join(bron, "energie"), doel, ignore=shutil.ignore_patterns("__pycache__"))
        with open(os.path.join(doel, "__init__.py"), "w") as f:
            f.write('VERSIE = "%s"\n' % versie)
        with open(os.path.join(self.map, "data", "config.json"), "w") as f:
            json.dump({"poort": self.poort, "simulatie": False}, f)

    def start(self):
        self.processen.append(subprocess.Popen(["sh", os.path.join(self.map, "start.sh")], cwd="/",
                                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def wacht_op(self, versie):
        gezien = None
        for _ in range(100):
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/api/live" % self.poort, timeout=2) as a:
                    gezien = json.loads(a.read())["versie"]
            except (OSError, ValueError):
                gezien = None
            if gezien == versie:
                return
            time.sleep(0.1)
        self.fail("verwachtte %s, zag %s" % (versie, gezien))

    def test_overschrijven(self):
        self.zet_neer("1")
        self.start()
        self.wacht_op("1")
        self.zet_neer("2")
        self.start()
        self.wacht_op("2")
        self.assertIsNotNone(self.processen[0].wait(5))

    def test_map_verwijderd_en_opnieuw_uitgepakt(self):
        self.zet_neer("1")
        self.start()
        self.wacht_op("1")
        shutil.rmtree(self.map)
        self.zet_neer("2")
        self.start()
        self.wacht_op("2")
        self.assertIsNotNone(self.processen[0].wait(5))

    def test_laat_andere_map_met_rust(self):
        self.zet_neer("1")
        self.start()
        self.wacht_op("1")
        self.assertEqual(beheer.oude_exemplaren(self.basis), [])
        self.assertEqual(len(beheer.oude_exemplaren(self.map)), 1)

    def maak_zip(self, versie, naam="batterijdashboard-nieuw.zip", extra=()):
        bron = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pad = os.path.join(self.map, naam)
        with zipfile.ZipFile(pad + ".deel", "w") as z:
            z.write(os.path.join(bron, "start.sh"), "batterijdashboard/start.sh")
            for map_, _, namen in os.walk(os.path.join(bron, "energie")):
                for n in namen:
                    rel = os.path.relpath(os.path.join(map_, n), bron)
                    if "__pycache__" not in rel and rel != os.path.join("energie", "__init__.py"):
                        z.write(os.path.join(bron, rel), "batterijdashboard/" + rel)
            z.writestr("batterijdashboard/energie/__init__.py", 'VERSIE = "%s"\n' % versie)
            for n, inhoud in extra:
                z.writestr(n, inhoud)
        os.replace(pad + ".deel", pad)
        return pad

    def test_zip_bij_starten(self):
        self.zet_neer("1.0.0")
        with open(os.path.join(self.map, "data", "metingen"), "w") as f:
            f.write("blijft")
        self.maak_zip("1.0.9", "batterijdashboard-a.zip")
        self.maak_zip("1.0.10", "batterijdashboard-b 2.zip")
        self.start()
        self.wacht_op("1.0.10")
        with open(os.path.join(self.map, "data", "metingen")) as f:
            self.assertEqual(f.read(), "blijft")

    def test_zip_terwijl_app_draait(self):
        self.zet_neer("1.0.0")
        hoofd = os.path.join(self.map, "energie", "__main__.py")
        with open(hoofd) as f:
            code = f.read()
        with open(hoofd, "w") as f:
            f.write(code.replace("herstart.wait(30)", "herstart.wait(0.5)"))  # sneller testen
        self.start()
        self.wacht_op("1.0.0")
        self.maak_zip("1.1.0")
        self.wacht_op("1.1.0")
        self.assertIsNone(self.processen[0].poll())  # zelfde proces, dus de taak in DSM loopt door

    def versneld(self, versie):
        self.zet_neer(versie)
        hoofd = os.path.join(self.map, "energie", "__main__.py")
        with open(hoofd) as f:
            code = f.read()
        with open(hoofd, "w") as f:
            f.write(code.replace("herstart.wait(30)", "herstart.wait(0.5)"))

    def test_zip_in_de_map_erboven(self):
        self.versneld("1.0.0")
        self.start()
        self.wacht_op("1.0.0")
        self.maak_zip("1.1.0", os.path.join("..", "Batterijdashboard-1.1.0 2.ZIP"))
        self.wacht_op("1.1.0")

    def test_zip_van_github(self):
        """GitHub zet een versie of branch achter de mapnaam en doet er meer bestanden in."""
        self.zet_neer("1.0.0")
        pad = self.maak_zip("1.1.0")
        with zipfile.ZipFile(pad) as oud, zipfile.ZipFile(pad + "2", "w") as z:
            z.writestr("batterijdashboard-main/", "")
            z.writestr("batterijdashboard-main/README.md", "uitleg")
            for n in oud.namelist():
                z.writestr(n.replace("batterijdashboard/", "batterijdashboard-main/", 1), oud.read(n))
        os.replace(pad + "2", os.path.join(self.map, "batterijdashboard-main.zip"))
        os.remove(pad)
        self.assertEqual(bijwerken.werk_bij(self.map, set()), ("1.1.0", None))
        self.assertEqual(bijwerken._versie_in_map(self.map), (1, 1, 0))
        self.assertTrue(os.path.exists(os.path.join(self.map, "README.md")))

    def test_bestanden_vervangen_terwijl_app_draait(self):
        self.versneld("1.0.0")
        self.start()
        self.wacht_op("1.0.0")
        with open(os.path.join(self.map, "energie", "__init__.py"), "w") as f:
            f.write('VERSIE = "1.2.0"\n')
        self.wacht_op("1.2.0")
        self.assertIsNone(self.processen[0].poll())

    def test_geen_schrijfrechten_wordt_gemeld(self):
        self.zet_neer("1.0.0")
        self.maak_zip("1.1.0")
        os.mkdir(os.path.join(self.map, ".bijwerkslot"))  # openen mislukt, ook als root
        mislukt = set()
        with self.assertLogs("energie", "ERROR"):
            self.assertIn("lukte niet", bijwerken.werk_bij(self.map, mislukt)[1])
        self.assertEqual(bijwerken.werk_bij(self.map, mislukt), (None, None))
        self.assertIn("installeren lukte niet", bijwerken.toestand(self.map, mislukt))

    def test_toestand_legt_uit(self):
        self.zet_neer("1.0.0")
        self.assertIn("Geen zip", bijwerken.toestand(self.map))
        self.maak_zip("0.9.0")
        with open(os.path.join(self.map, "batterijdashboard-half.zip"), "wb") as f:
            f.write(b"PK")
        os.makedirs(os.path.join(self.map, "batterijdashboard", "energie"))
        open(os.path.join(self.map, "batterijdashboard", "energie", "__init__.py"), "w").close()
        t = bijwerken.toestand(self.map)
        for stuk in ("versie 0.9.0, niet nieuwer", "half.zip: niet leesbaar", "verkeerde plek"):
            self.assertIn(stuk, t)

    def test_verkeerde_zips_veranderen_niets(self):
        self.zet_neer("2.0.0")
        self.maak_zip("1.9.9", "batterijdashboard-oud.zip")
        with open(os.path.join(self.map, "batterijdashboard-half.zip"), "wb") as f:
            f.write(b"PK\3\4 upload nog bezig")
        self.assertEqual(bijwerken.werk_bij(self.map, set()), (None, None))
        for extra in ([("batterijdashboard/../../weg.txt", "x")], [("batterijdashboard/data/config.json", "{}")],
                      [("batterijdashboard/energie/extra.py", "x"), ("elders/x", "x")]):
            pad = self.maak_zip("3.0.0", extra=extra)
            mislukt = set()
            self.assertIn("onverwacht bestand", bijwerken.werk_bij(self.map, mislukt)[1])
            self.assertEqual(bijwerken.werk_bij(self.map, mislukt), (None, None))  # niet blijven proberen
            os.remove(pad)
        self.maak_zip("3.0.0", extra=[("batterijdashboard/energie/kern.py", "dit is geen python")])
        with self.assertLogs("energie", "ERROR"):
            self.assertIn("start niet", bijwerken.werk_bij(self.map, set())[1])
        self.assertEqual(bijwerken._versie_in_map(self.map), (2, 0, 0))
        self.assertFalse(os.path.exists(os.path.join(self.map, ".nieuw")))

    def test_pagina_en_server_hebben_dezelfde_versie(self):
        with open(server.WEB, encoding="utf-8") as f:
            pagina = f.read()
        self.assertIn('const PAGINA="%s"' % VERSIE, pagina)
        # De vorige versie zet deze pagina ter plekke neer en rekent op deze vorm (losAf in index.html).
        self.assertTrue(pagina.rstrip().endswith("</html>"))
        self.assertEqual((pagina.count("<script>"), pagina.count("<style>")), (1, 1))
        self.assertIn("<script>\n(()=>{", pagina)


class OpslagTest(unittest.TestCase):
    def setUp(self):
        self.o = opslag.Opslag(":memory:")

    def stand(self, t, afname):
        ts = int(datetime.strptime(t, "%Y-%m-%d %H:%M").timestamp())
        self.o.bewaar([], [(ts, afname, None, None, None, None)])

    def test_dag_en_maand(self):
        self.stand("2026-12-01 00:00", 100)
        self.stand("2026-12-01 01:00", 101)
        self.stand("2026-12-01 02:00", 103)
        d = self.o.totalen("dag", "2026-12-01")
        self.assertEqual([v["afname_kwh"] for v in d["vakjes"][:3]], [1, 2, None])
        self.assertIsNone(d["totaal"]["gas_m3"])
        self.assertEqual(self.o.totalen("maand", "2026-12-20")["totaal"]["afname_kwh"], 3)

    def test_gat_wordt_verdeeld_en_gemarkeerd(self):
        self.stand("2026-12-01 12:00", 100)
        self.stand("2026-12-03 12:00", 148)
        d = self.o.totalen("maand", "2026-12-01")
        self.assertEqual([v["afname_kwh"] for v in d["vakjes"][:4]], [12, 24, 12, None])
        self.assertEqual([v["geschat"] for v in d["vakjes"][:4]], [True, True, True, False])
        self.assertEqual(d["totaal"]["afname_kwh"], 48)
        # Ook midden in het gat, als er op de dag zelf geen stand is
        self.assertEqual(self.o.totalen("dag", "2026-12-02")["totaal"]["afname_kwh"], 24)

    def test_meter_vervangen(self):
        for t, v in (("00:00", 9000), ("01:00", 9001), ("02:00", 5), ("03:00", 6)):
            self.stand("2026-12-01 " + t, v)
        self.assertEqual(self.o.totalen("dag", "2026-12-01")["totaal"]["afname_kwh"], 2)

    def test_huisverbruik_en_eigen_gebruik(self):
        # De zonnepanelen komen er pas om 02:00 bij; wat daarvoor van het net kwam telt niet mee.
        def ts(t):
            return int(datetime.strptime("2026-12-01 " + t, "%Y-%m-%d %H:%M").timestamp())
        self.o.bewaar([], [(ts("00:00"), 100, 50, None, 10, 5), (ts("01:00"), 104, 50, None, 10, 5),
                           (ts("02:00"), 105, 50, None, 10, 5, 900), (ts("03:00"), 105.5, 51, None, 11, 5, 904),
                           (ts("04:00"), 106, 51, None, 11, 5.5, 904)])
        d = self.o.totalen("dag", "2026-12-01")
        self.assertEqual([v["huis_kwh"] for v in d["vakjes"][:5]], [None, None, 2.5, 1.0, None])
        self.assertEqual((d["totaal"]["afname_kwh"], d["totaal"]["huis_kwh"], d["totaal"]["zelf_kwh"], d["totaal"]["zelf_pct"]),
                         (6, 3.5, 3, 75))
        self.assertEqual(d["zon_vanaf"], ts("02:00"))
        m = self.o.totalen("maand", "2026-12-01")
        self.assertEqual((m["totaal"]["huis_kwh"], m["vakjes"][0]["huis_kwh"]), (3.5, 3.5))

    def test_oude_database_wordt_uitgebreid(self):
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(d + "/e.db")
            db.executescript("""CREATE TABLE vermogen(ts INTEGER PRIMARY KEY, net_w REAL, batterij_w REAL, soc REAL);
                CREATE TABLE stand(ts INTEGER PRIMARY KEY, afname_kwh REAL, levering_kwh REAL, gas_m3 REAL, geladen_kwh REAL, ontladen_kwh REAL);
                INSERT INTO vermogen VALUES(1796079600, 100, 5, 50); INSERT INTO stand VALUES(1796079600, 1, 2, 3, 4, 5);""")
            db.close()
            for _ in range(2):
                o = opslag.Opslag(d + "/e.db")
                o.bewaar([(1796079660, 200, 5, 50, 700)], [(1796080500, 2, 2, 3, 4, 5, 10)])
                dag = datetime.fromtimestamp(1796079600).strftime("%Y-%m-%d")
                self.assertEqual(o.verloop(dag)["punten"][0][1:], [150, 5, 50, 700])
                self.assertEqual(o.totalen("dag", dag)["totaal"]["afname_kwh"], 1)
                o.sluit()

    def test_andere_netbron_geeft_geen_sprong(self):
        def ts(t):
            return int(datetime.strptime("2026-12-01 " + t, "%Y-%m-%d %H:%M").timestamp())
        self.o.meld_netbron(ts("00:00"), "batterij")
        self.stand("2026-12-01 00:00", 40)
        self.stand("2026-12-01 01:00", 41)
        self.o.meld_netbron(ts("01:20"), "p1")
        self.o.meld_netbron(ts("01:25"), "p1")
        self.stand("2026-12-01 02:00", 12000)
        self.stand("2026-12-01 03:00", 12002)
        self.assertEqual(self.o.totalen("dag", "2026-12-01")["totaal"]["afname_kwh"], 3)

    def test_eerste_stand_van_kwartier_blijft(self):
        self.o.bewaar([], [(900, 5, None, None, None, None)])
        self.o.bewaar([], [(900, 6, None, None, 7, None)])
        self.assertEqual(self.o.db.execute("SELECT afname_kwh, geladen_kwh FROM stand").fetchall(), [(5, 7)])

    def test_zomertijd(self):
        self.assertEqual(len(opslag.grenzen("dag", "2026-03-29")) - 1, 23)
        self.assertEqual(len(opslag.grenzen("dag", "2026-10-25")) - 1, 25)
        self.assertEqual(len(opslag.grenzen("maand", "2026-02-10")) - 1, 28)
        self.assertEqual(len(opslag.grenzen("jaar", "2026-02-10")) - 1, 12)

    def test_kwartaal(self):
        for dag, van, tot in (("2026-02-10", (2026, 1, 1), (2026, 4, 1)), ("2026-06-30", (2026, 4, 1), (2026, 7, 1)),
                              ("2026-07-01", (2026, 7, 1), (2026, 10, 1)), ("2026-12-27", (2026, 10, 1), (2027, 1, 1)),
                              ("2029-01-01", (2029, 1, 1), (2029, 4, 1))):
            r = [datetime.fromtimestamp(t) for t in opslag.grenzen("kwartaal", dag)]
            self.assertEqual((r[0], r[-1]), (datetime(*van), datetime(*tot)))
            self.assertTrue(all(a < b and (b - a).days <= 7 for a, b in zip(r, r[1:])))
            self.assertTrue(all(t.weekday() == 0 and t.hour == 0 for t in r[1:-1]))


def huisnacht(dag, *stukken, basis=100):
    """Een verzonnen nacht: een koelkast op de achtergrond en [(minuut na 23:00, [watt per minuut])] erbovenop."""
    van, tot = beurten.nacht(dag)
    watt = {van + 60 * m: basis + (60 if m % 48 < 17 else 0) + m % 3 for m in range((tot - van) // 60)}
    for begin, reeks in stukken:
        for m, w in enumerate(reeks):
            watt[van + 60 * (begin + m)] += w
    return watt


WAS = [2000] * 15 + [120, 180, 90] * 25 + [350] * 8
VAAT = [70] * 10 + [1900] * 11 + [70] * 80 + [1900] * 10
KETEL = [2300] * 7


def batterijminuten(begin, blokken, pct=0.05, huis=200, kant=None):
    """[(minuten, watt)] achter elkaar; in huis komt 'pct' minder aan en bij laden gaat er 'pct' meer uit."""
    uit, ts = [], begin
    for minuten, w in blokken:
        for _ in range(minuten):
            echt = w + abs(w) * pct
            uit.append((ts, huis + echt + (ts // 60) % 3, w, None, None if kant is None else kant(w, echt)))
            ts += 60
    return uit


BLOKKEN = [(30, 0), (20, -450), (30, 0), (20, 700), (30, 0), (25, -250), (30, 0), (30, 1000)] * 6


class OmzetTest(unittest.TestCase):
    def test_sprongen_geven_het_verlies(self):
        uit = omzet.bepaal(batterijminuten(0, BLOKKEN))
        for r in uit.values():
            self.assertEqual((r["bron"], r["pct"]), ("sprongen", 5.0))
            self.assertGreaterEqual(r["keren"], 20)
        self.assertAlmostEqual(omzet.verlies(uit["laden"]["model"], 450), 22.5, delta=0.5)
        self.assertEqual(omzet.verlies(uit["laden"]["model"], 10), 0)

    def test_eerst_genoeg_metingen_die_op_elkaar_lijken(self):
        r = omzet.bepaal(batterijminuten(0, BLOKKEN[:16]))["ontladen"]
        self.assertEqual((r["keren"] < 20, r["model"], r["pct"]), (True, None, None))
        # Bij elke overgang gaat er ook iets anders aan of uit: dan zegt het gemiddelde nog niets.
        rijen, i = batterijminuten(0, BLOKKEN), 0
        for n, rij in enumerate(rijen):
            i += n > 0 and (rij[2] != 0) != (rijen[n - 1][2] != 0)
            rijen[n] = (rij[0], rij[1] + (0, 70, -40, 95, 20, -80, 50)[i % 7]) + rij[2:]
        self.assertIsNone(omzet.bepaal(rijen)["ontladen"]["model"])

    def test_huiskant_alleen_als_die_klopt_met_de_meter(self):
        goed = omzet.bepaal(batterijminuten(0, BLOKKEN, kant=lambda w, echt: echt))
        fout = omzet.bepaal(batterijminuten(0, BLOKKEN, kant=lambda w, echt: w))
        self.assertEqual([goed[r]["bron"] for r in omzet.RICHTINGEN], ["huiskant"] * 2)
        self.assertEqual([fout[r]["bron"] for r in omzet.RICHTINGEN], ["sprongen"] * 2)
        self.assertEqual(goed["ontladen"]["pct"], fout["ontladen"]["pct"])

    def test_gat_in_de_metingen_is_geen_sprong(self):
        rijen = [r for r in batterijminuten(0, [(30, 0), (30, -450)]) if not 25 <= r[0] / 60 < 35]
        self.assertEqual(omzet.sprongen(rijen)["ontladen"], [])

    def test_kant_van_de_tellers(self):
        t = omzet.tellers_van_cellen
        self.assertEqual([t([(k, 10, 0.5)], None, "ontladen") for k in (10.1, 9.6)], [True, False])
        self.assertEqual([t([(k, 10, 0.5)], None, "laden") for k in (10.1, 10.6)], [True, False])
        self.assertIsNone(t([(1.5, 1.5, 0.08)], None, "laden"))

    def test_opbrengst_met_verlies(self):
        cfg = dict(kern.STANDAARD["prijs"], btw_pct=0, inkoop=0, belasting={"2026": 0})
        u = int(datetime(2026, 12, 1).timestamp())
        uren = [(u, 1, 0, 2, 0, 0.1), (u + 3600, 0, 0.8, 0, 0, 0.3)]
        zonder = prijzen.opbrengst(cfg, uren, 0.8)[0]["2026-12-01"]
        met = prijzen.opbrengst(cfg, uren, 0.8, verlies={u: (0, 0.05), u + 3600: (0.04, 0)})[0]["2026-12-01"]
        self.assertAlmostEqual(zonder["bespaard"] - zonder["kosten"], 0.24 - 0.1)
        self.assertAlmostEqual(met["bespaard"], 0.76 * 0.3)
        self.assertAlmostEqual(met["kosten"], 1.05 * 0.1)
        self.assertEqual(met["ontladen"], 0.8)

    def test_register_aan_de_huiskant(self):
        srv = nep_batterij()
        poort = srv.server_address[1]
        try:
            self.assertIsNone(batterij.proef_huiskant("127.0.0.1", poort, -550))
            self.assertNotIn("huiskant_ruw", batterij.lees("127.0.0.1", poort))
            srv.regs.update({39248: 0, 39249: 0, 39134: 0, 39135: 527})  # fase R blijft leeg
            self.assertEqual(batterij.proef_huiskant("127.0.0.1", poort, -550), 39134)
            uit = batterij.lees("127.0.0.1", poort, 39134)
            self.assertEqual((uit["huiskant_ruw"], uit["vermogen_ruw"]), (527, -550))
            del srv.regs[39134]
            uit = batterij.lees("127.0.0.1", poort, 39134)
            self.assertEqual((uit["huiskant_ruw"], uit["vermogen_ruw"]), (False, -550))
        finally:
            srv.shutdown()
            srv.server_close()


class BeurtenTest(unittest.TestCase):
    DAG = date(2026, 12, 20)

    def zoek(self, *stukken, negeer=()):
        van, tot = beurten.nacht(self.DAG)
        return beurten.zoek(huisnacht(self.DAG, *stukken), van, tot, negeer)

    def soorten(self, *stukken, **kw):
        return [b["apparaten"] for b in beurten.deel_toe(self.zoek(*stukken, **kw), {"v": "Vaatwasser", "w": "Wasmachine"})]

    def test_was_en_vaatwasser(self):
        for reeks, id_ in ((WAS, "w"), (VAAT, "v")):
            self.assertEqual(self.soorten((90, reeks)), [[id_]])
            b, = self.zoek((90, reeks))
            self.assertAlmostEqual(b["kwh"], sum(reeks) / 60000, delta=0.06)
            self.assertAlmostEqual(sum(b["uren"].values()), b["kwh"], 2)

    def test_na_elkaar_zijn_twee_beurten(self):
        self.assertEqual(self.soorten((20, WAS), (240, VAAT)), [["w"], ["v"]])

    def test_door_elkaar_is_allebei(self):
        b, = self.zoek((60, WAS), (100, VAAT))
        self.assertAlmostEqual(b["kwh"], sum(WAS + VAAT) / 60000, delta=0.1)

    def test_fornuis_en_lampen_in_de_ochtend_zijn_geen_beurt(self):
        self.assertEqual(self.zoek(), [])
        self.assertEqual(self.zoek((20, [2000] * 4)), [])  # waterkoker
        self.assertEqual(self.zoek((455, KETEL), (450, [110] * 90)), [])  # waterkoker, terwijl de lampen aan blijven
        self.assertEqual(self.zoek((455, KETEL), (490, KETEL), (450, [110] * 90)), [])
        self.assertEqual(self.soorten((90, WAS), (455, KETEL), (450, [110] * 90)), [["w"]])

    def test_laat_in_de_ochtend_vraagt_de_app_het(self):
        self.assertEqual(self.soorten((400, WAS)), [None])
        van = beurten.nacht(self.DAG)[0]
        self.assertEqual(self.soorten((400, WAS), negeer=[(van + 390 * 60, van + 480 * 60)]), [])

    def test_te_weinig_gemeten(self):
        van, tot = beurten.nacht(self.DAG)
        self.assertEqual(beurten.zoek({t: w for t, w in huisnacht(self.DAG).items() if t % 1200}, van, tot), [])
        self.assertIsNone(beurten.zoek(dict(list(huisnacht(self.DAG).items())[:400]), van, tot))

    def test_leert_van_een_keuze(self):
        een = [dict(self.zoek((90, WAS))[0], van=n, gekozen=None) for n in range(3)]
        een[0]["gekozen"] = ["v"]
        namen = {"v": "Vaatwasser", "w": "Wasmachine"}
        self.assertEqual([b["apparaten"] for b in beurten.deel_toe(een, namen)], [["v"]] * 3)
        # Eén keuze voor een wasbeurt maakt van de vaatwasser geen wasmachine.
        twee = [dict(self.zoek((90, r))[0], van=n, gekozen=g) for n, (r, g) in enumerate(((WAS, ["w"]), (VAAT, None)))]
        self.assertEqual(beurten.deel_toe(twee, namen)[1]["apparaten"], ["v"])
        een[0]["gekozen"] = []
        self.assertEqual([b["apparaten"] for b in beurten.deel_toe(een, namen)], [[], ["w"], ["w"]])

    def test_onbekende_naam_vraagt_de_app(self):
        self.assertEqual(beurten.deel_toe(self.zoek((90, WAS)), {"x": "Bosch"})[0]["apparaten"], None)


class AppTest(unittest.TestCase):
    def setUp(self):
        self.map = tempfile.mkdtemp()
        self.kern = kern.Kern(self.map)
        self.kern.start()
        self.srv = in_draad(server.maak_server(self.kern, 0, "127.0.0.1"))
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.kern.sluit()
        shutil.rmtree(self.map)

    def vraag(self, pad, body=None, **kop):
        kop.setdefault("Content-Type", "application/json")
        r = urllib.request.Request(self.url + pad, None if body is None else json.dumps(body).encode(), kop)
        try:
            with urllib.request.urlopen(r) as a:
                return a.status, json.loads(a.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_ipad_mag_de_pagina_bewaren_maar_de_cijfers_niet(self):
        for pad, bewaar in (("/", "private, max-age=2592000"), ("/api/live", "no-store")):
            with urllib.request.urlopen(self.url + pad) as a:
                self.assertEqual(a.headers["Cache-Control"], bewaar)

    def wacht(self, klaar):
        for _ in range(300):
            d = self.vraag("/api/live")[1]
            if klaar(d):
                return d
            time.sleep(0.1)
        self.fail("duurde te lang")

    def test_simulatie_klopt_onderling(self):
        self.wacht(lambda d: not d["bezig"] and d["p1"]["data"])
        vandaag = datetime.now().strftime("%Y-%m-%d")
        jaar = self.vraag("/api/totalen?soort=jaar&dag=" + vandaag)[1]
        maand = self.vraag("/api/totalen?soort=maand&dag=" + vandaag)[1]
        m = datetime.now().month - 1
        for t in opslag.TELLERS:
            self.assertAlmostEqual(jaar["vakjes"][m][t], maand["totaal"][t], delta=0.1)
        self.assertTrue(self.vraag("/api/verloop?dag=" + vandaag)[1]["punten"])

    def test_foute_verzoeken(self):
        self.assertEqual(self.vraag("/api/totalen?soort=eeuw&dag=2026-01-01")[0], 400)
        self.assertEqual(self.vraag("/api/verloop")[0], 400)
        self.assertEqual(self.vraag("/api/koppel/batterij", {"ip": "8.8.8.8"})[0], 400)
        self.assertEqual(self.vraag("/api/simulatie", {"aan": False}, Origin="http://elders.example")[0], 403)
        self.assertEqual(self.vraag("/api/simulatie", {"aan": False}, **{"Content-Type": "text/plain"})[0], 403)
        self.assertEqual(self.vraag("/../data/config.json")[0], 404)
        for soort in ("batterij", "p1", "zon"):
            self.assertEqual(self.vraag("/api/zoek/" + soort, {}, Origin="http://elders.example")[0], 403)

    def test_echte_batterij_koppelen(self):
        nep = nep_batterij()
        self.kern.cfg["batterij"]["poort"] = nep.server_address[1]
        self.assertEqual(self.vraag("/api/koppel/batterij", {"ip": "127.0.0.1"})[0], 200)
        d = self.wacht(lambda d: d["batterij"]["data"])
        self.assertEqual((d["simulatie"], d["batterij"]["data"]["vermogen_w"]), (False, 550))
        self.assertFalse(d["batterij"]["richting_bevestigd"])
        # Zonder P1-meter komt het netvermogen uit de batterij
        self.assertTrue(d["p1"]["via_batterij"])
        self.assertEqual((d["p1"]["data"]["net_w"], d["p1"]["data"]["afname_kwh"], d["p1"]["data"]["levering_kwh"]),
                         (-1234, 1500.0, 42.0))
        self.assertFalse(d["p1"]["richting_bevestigd"])
        s, d2 = self.vraag("/api/batterij")
        self.assertEqual((s, d2["ingesteld"], d2["details"]["cel_max_mv"]), (200, True, 3310))
        # Simulatiedata mag niet in de echte database staan
        self.assertTrue(os.path.exists(os.path.join(self.map, "energie.db")))
        self.assertIn(d["eerste_dag"], (None, datetime.now().strftime("%Y-%m-%d")))

    def test_omvormer_koppelen(self):
        accu, omv = nep_batterij(), nep_omvormer()
        self.kern.cfg["batterij"]["poort"] = accu.server_address[1]
        self.assertEqual(self.vraag("/api/koppel/batterij", {"ip": "127.0.0.1"})[0], 200)
        self.assertFalse(self.vraag("/api/live")[1]["zon"]["ingesteld"])
        oud, zon.zoek_poort.__defaults__ = zon.zoek_poort.__defaults__, (1, (omv.server_address[1],), 1, 0)
        try:
            self.assertEqual(self.vraag("/api/koppel/zon", {"ip": "127.0.0.1"})[1]["info"]["model"], "SE4000H")
        finally:
            zon.zoek_poort.__defaults__ = oud
        d = self.wacht(lambda d: d["zon"]["data"] and d["batterij"]["data"])
        self.assertEqual(d["zon"]["data"]["vermogen_w"], 2153)
        self.assertEqual((self.kern.cfg["zon"]["serienummer"], self.kern.cfg["batterij"]["ip"]), ("NEP00001", "127.0.0.1"))
        self.assertEqual(self.vraag("/api/koppel/zon", {"ip": "8.8.8.8"})[0], 400)

    def test_opwek_deze_maand_en_dit_jaar(self):
        k = self.kern
        k.wijzig({"simulatie": False})

        def ts(t):
            return int(datetime.strptime(t, "%Y-%m-%d %H:%M").timestamp())
        echt_dt, echt_tijd, klok = kern.datetime, kern.time.time, ["2026-12-27 12:00"]

        class NepDatetime(datetime):
            @classmethod
            def now(cls):
                return datetime.strptime(klok[0], "%Y-%m-%d %H:%M")
        kern.datetime, kern.time.time = NepDatetime, lambda: ts(klok[0])
        try:
            k.opslag.bewaar([], [(ts("2026-12-27 10:00"), None, None, None, None, None, 5000),
                                 (ts("2026-12-27 12:00"), None, None, None, None, None, 5000.3)])
            z = self.vraag("/api/zon")[1]
            self.assertEqual((z["maand"]["kwh"], z["maand"]["onvolledig"], z["maand"]["aangevuld"], z["totaal"]), (0.3, True, False, 5000.3))
            self.assertEqual(self.vraag("/api/zon/beginstand", {"maand": 1800, "jaar": 42.5})[0], 400)
            self.assertEqual(self.vraag("/api/zon/beginstand", {"maand": "x"})[0], 400)
            for _ in range(2):  # nog een keer invullen telt niet dubbel
                z = self.vraag("/api/zon/beginstand", {"maand": 42.5, "jaar": 1800})[1]
                self.assertEqual((z["maand"]["kwh"], z["jaar"]["kwh"], z["jaar"]["aangevuld"]), (42.5, 1800, True))
            k.opslag.bewaar([], [(ts("2027-01-01 00:00"), None, None, None, None, None, 5002.3),
                                 (ts("2027-01-02 12:00"), None, None, None, None, None, 5003.3)])
            klok[0] = "2026-12-31 23:59"
            self.assertAlmostEqual(self.vraag("/api/zon")[1]["maand"]["kwh"], 44.5, places=2)
            klok[0] = "2027-01-02 12:00"  # nieuw jaar: vanzelf opnieuw vanaf nul
            z = self.vraag("/api/zon")[1]
            self.assertEqual([(z[s]["kwh"], z[s]["onvolledig"]) for s in ("maand", "jaar")], [(1, False), (1, False)])
            oud = self.vraag("/api/totalen?soort=jaar&dag=2026-12-31")[1]
            self.assertAlmostEqual(oud["totaal"]["opwek_kwh"], 1802, places=2)
            self.assertAlmostEqual(oud["vakjes"][11]["opwek_kwh"], 44.5, places=2)
            kwartaal = self.vraag("/api/totalen?soort=kwartaal&dag=2026-12-31")[1]  # alleen december is ingevuld
            self.assertAlmostEqual(kwartaal["totaal"]["opwek_kwh"], 44.5, places=2)
            self.assertEqual(kwartaal["opwek_vanaf"], ts("2026-12-01 00:00"))
        finally:
            kern.datetime, kern.time.time = echt_dt, echt_tijd
        self.assertEqual(kern.laad_config(k.config_pad)["zon"]["vooraf"], {"2026-12": 42.2, "2026": 1799.7})

    def test_prijzen_ophalen_en_instellen(self):
        nu = datetime.now()
        d0 = int(datetime(nu.year, nu.month, nu.day).timestamp())
        gevraagd, echt = [], prijzen.haal

        self.assertTrue(self.vraag("/api/prijzen?dag=" + time.strftime("%Y-%m-%d"))[1]["uren"] or self.kern.bezig)  # de simulatie heeft een voorbeeldcontract

        def nep(dag):
            gevraagd.append(str(dag))
            b = int(datetime(dag.year, dag.month, dag.day).timestamp())
            return prijzen.ontleed(prijsantwoord(b, 24, prijs=lambda i: 0.1))
        prijzen.haal = nep
        try:
            self.vraag("/api/simulatie", {"aan": False})
            dag = time.strftime("%Y-%m-%d")
            # Zonder eigen contract geen prijs of kosten, wel een melding. De beursprijs wordt al opgehaald.
            self.assertTrue(self.vraag("/api/live")[1]["contract_invullen"])
            self.assertEqual(self.vraag("/api/prijzen?dag=" + dag)[1]["uren"], [])
            t = self.vraag("/api/totalen?soort=dag&dag=" + dag)[1]
            self.assertEqual((t["kosten"], t["opbrengst"]), (None, None))
            jaar = str(nu.year)
            goed = {"inkoop": 0.02, "belasting": {jaar: 0.1}, "levering_maand": 6, "netbeheer_jaar": 480, "vermindering": {jaar: 600}}
            self.assertEqual(self.vraag("/api/prijs", goed)[0], 200)
            self.assertFalse(self.vraag("/api/live")[1]["contract_invullen"])
            for _ in range(50):
                p = self.vraag("/api/prijzen?dag=" + dag)[1]
                if p["uren"]:
                    break
                time.sleep(0.1)
        finally:
            prijzen.haal = echt
        self.assertEqual((len(p["uren"]), p["uren"][0][0], p["fout"]), (24, d0, None))
        self.assertEqual(p["nu"], p["uren"][0][1])
        _, totaal, levering, kaal = p["uren"][0]
        self.assertAlmostEqual(levering, kaal * 1.21 + goed["inkoop"], 4)
        self.assertAlmostEqual(totaal - levering, goed["belasting"][jaar], 4)
        self.assertIn(dag, gevraagd)
        for fout in ({"inkoop": 21}, {"belasting": {"x": 0.1}}, {"belasting": 1}, {"levering_maand": None}, {"netbeheer_jaar": True}):
            self.assertEqual(self.vraag("/api/prijs", dict(goed, **fout))[0], 400)
        self.assertEqual(self.vraag("/api/prijs", goed)[0], 200)
        self.assertAlmostEqual(self.vraag("/api/prijzen?dag=" + dag)[1]["nu"], 0.241)
        self.assertEqual(kern.laad_config(self.kern.config_pad)["prijs"]["belasting"][jaar], 0.1)

    def test_zonder_zonnepanelen(self):
        for fout in ({}, {"heeft": 1}, {"heeft": True, "aantal": 2.5}, {"heeft": True, "wp": 0}):
            self.assertEqual(self.vraag("/api/zon/panelen", fout)[0], 400)
        self.assertEqual(self.vraag("/api/zon/panelen", {"heeft": True, "aantal": 10, "wp": 400})[0], 200)
        z = self.vraag("/api/live")[1]["zon"]
        self.assertEqual((z["aantal"], z["wp"], z["geen"], z["ingesteld"]), (10, 400, False, True))
        self.assertEqual(self.vraag("/api/zon/panelen", {"heeft": False})[1]["zon"]["geen"], True)
        z = self.wacht(lambda d: not d["bezig"] and d["p1"]["data"])["zon"]
        self.assertEqual((z["geen"], z["ingesteld"], z["data"]), (True, False, None))
        t = self.vraag("/api/totalen?soort=maand&dag=" + datetime.now().strftime("%Y-%m-%d"))[1]["totaal"]
        self.assertIsNone(t["opwek_kwh"])
        self.assertGreater(t["afname_kwh"], 0)

    def test_token_blijft_op_de_nas(self):
        self.kern.cfg["p1"].update(token="GEHEIM", ip="127.0.0.1")
        self.assertNotIn("GEHEIM", json.dumps(self.vraag("/api/instellingen")[1]))
        kern.bewaar_config(self.kern.config_pad, self.kern.cfg)
        self.assertEqual(os.stat(self.kern.config_pad).st_mode & 0o777, 0o600)

    def test_logboek_van_de_pagina(self):
        self.assertEqual(self.vraag("/api/instellingen")[1]["opgehaald"], [])
        urllib.request.urlopen(self.url + "/", timeout=5).read()
        self.assertAlmostEqual(self.vraag("/api/instellingen")[1]["opgehaald"][0], time.time(), delta=5)

    def test_slijtage_en_aandacht_invoer(self):
        for fout in ({"prijs": 2000, "cycli": None}, {"prijs": "2000", "cycli": 5000}, {"prijs": 0, "cycli": 5000}, {"prijs": True, "cycli": 5000}):
            self.assertEqual(self.vraag("/api/slijtage", fout)[0], 400)
        self.assertEqual(self.vraag("/api/slijtage", {"prijs": 2500, "cycli": 5000})[1]["prijs"], 2500)
        self.assertEqual(self.vraag("/api/slijtage", {"prijs": None, "cycli": None})[1]["per_kwh"], None)
        self.assertEqual(self.vraag("/api/aandacht", {"id": 3})[0], 400)
        self.assertEqual(self.vraag("/api/aandacht", {"id": "bestaat niet"})[0], 200)
        self.assertEqual(self.vraag("/api/live")[1]["aandacht"], [])  # nooit bij verzonnen cijfers
        self.kern.wijzig({"simulatie": False})
        self.assertEqual(self.vraag("/api/vergelijk?soort=eeuw")[0], 400)
        self.assertFalse(self.vraag("/api/vergelijk?soort=dag&met=gisteren")[1]["kan"])

    def test_rekeningen(self):
        nep = self.kern
        nep.wijzig({"simulatie": False})
        self.assertEqual(self.vraag("/api/jaren")[1], {"jaren": [], "rijen": [], "sinds": None})  # iedereen begint met een lege lijst
        self.assertEqual(self.vraag("/api/rekening", REKENINGEN[0])[0], 200)
        goed = {"van": "2020-04-01", "tot": "2021-04-01", "afname": 1500, "levering": 1300.5, "gas": 0}
        for fout in ({"van": "2020-02-30"}, {"van": None}, {"tot": "2020-04-01"}, {"tot": "2999-01-01"}, {"van": "2018-01-01"}, {"tot": "2021-04-02"},
                     {"afname": True}, {"levering": -1}, {"gas": None}, {"oud": 5}, {"oud": "2001-01-01"}, {"wis": True}):
            self.assertEqual(self.vraag("/api/rekening", dict(goed, **fout))[0], 400, fout)
        self.assertEqual(self.vraag("/api/rekening", goed)[0], 200)
        self.assertEqual(self.vraag("/api/rekening", dict(goed, oud="2020-04-01", afname=1600))[0], 200)
        lijst = kern.laad_config(nep.config_pad)["rekeningen"]
        self.assertEqual((len(lijst), lijst[0]["afname"], lijst[0]["van"]), (2, 1600, "2020-04-01"))
        self.assertEqual(self.vraag("/api/rekening", {"oud": "2020-04-01", "wis": True})[0], 200)
        self.assertEqual(nep.cfg["rekeningen"], [REKENINGEN[0]])

    def test_datum_van_de_meters(self):
        self.assertIsNone(self.vraag("/api/live")[1]["p1"]["sinds"])  # niet bij verzonnen cijfers
        self.kern.wijzig({"simulatie": False})
        self.assertEqual(self.vraag("/api/live")[1]["p1"]["sinds"], None)
        for fout in (None, 5, "15-6-2024", "2026-02-30", "2026-1-1", "2999-01-01"):
            self.assertEqual(self.vraag("/api/meters", {"sinds": fout})[0], 400)
        for goed in ("2025-03-01", ""):
            self.assertEqual(self.vraag("/api/meters", {"sinds": goed})[0], 200)
            self.assertEqual(self.vraag("/api/live")[1]["p1"]["sinds"], goed or None)
            self.assertEqual(self.vraag("/api/instellingen")[1]["meters"], {"sinds": goed})
            self.assertEqual(kern.laad_config(self.kern.config_pad)["meters"], {"sinds": goed})
        self.assertEqual(kern.STANDAARD["meters"], {"sinds": ""})

    def koppel_nep_homebridge(self, **extra):
        nep = nep_homebridge()
        self.addCleanup(nep.server_close)
        self.addCleanup(nep.shutdown)
        self.kern.wijzig({"simulatie": False})
        body = {"ip": "127.0.0.1", "poort": nep.server_address[1], "gebruiker": "lezer", "wachtwoord": "GEHEIM"}
        return nep, self.vraag("/api/koppel/homebridge", dict(body, **extra))

    def test_homebridge_koppelen(self):
        self.assertEqual(self.vraag("/api/koppel/homebridge", {"ip": "8.8.8.8", "poort": 1, "gebruiker": "a", "wachtwoord": "b"})[0], 400)
        nep, (status, d) = self.koppel_nep_homebridge(wachtwoord="fout")
        self.assertEqual(status, 502)
        self.assertIn("wachtwoord", d["fout"])
        self.assertEqual(self.kern.cfg["homebridge"]["ip"], "")
        status, d = self.vraag("/api/koppel/homebridge", {"ip": "127.0.0.1", "poort": nep.server_address[1], "gebruiker": "lezer", "wachtwoord": "GEHEIM"})
        self.assertEqual((status, d["aantal"]), (200, 3))
        with self.kern.slot:
            self.kern._verwerk_stekkers(homebridge.Homebridge(self.kern.cfg["homebridge"]).stekkers(), time.time())
        alles = self.vraag("/api/verbruikers?soort=dag")[1]
        self.assertNotIn("GEHEIM", json.dumps([alles, self.vraag("/api/instellingen")[1], self.vraag("/api/live")[1]]))
        self.assertEqual([(a["naam"], a["aan"]) for a in alles["apparaten"]], [("Tv", True), ("Stekkerdoos, Stopcontact 1", False), ("Lader", None)])
        self.assertEqual([a["groep"] for a in alles["apparaten"]], ["muziek", "", "it"])
        # Een naam en vermogen per stekker, zonder dat er iets naar Homebridge gaat.
        tv = alles["apparaten"][0]["id"]
        self.assertEqual(self.vraag("/api/verbruiker/bewaar", {"soort": "stekker", "id": tv, "naam": "Televisie", "watt": 80})[0], 200)
        self.assertEqual(self.vraag("/api/verbruiker/bewaar", {"soort": "stekker", "id": "bestaat niet", "naam": "x"})[0], 400)
        a = self.vraag("/api/verbruikers?soort=dag")[1]["apparaten"][0]
        self.assertEqual((a["naam"], a["stekker"], a["watt"]), ("Televisie", "Tv", 80))
        self.assertTrue(all(m == "GET" or p.startswith("/api/auth/") for m, p in nep.verzoeken))
        self.assertEqual(self.vraag("/api/koppel/homebridge", {"los": True})[0], 200)
        self.assertEqual(kern.laad_config(self.kern.config_pad)["homebridge"]["wachtwoord"], "")

    def test_apparaat_met_de_hand(self):
        self.kern.wijzig({"simulatie": False, "prijs": kern.VOORBEELDCONTRACT})
        nu, begin = int(time.time()), int(time.time()) // 900 * 900 - 86400
        # Een etmaal waarin het huis 4 kWh van het net, 2 kWh van de zon en niets uit een batterij gebruikte.
        self.kern.opslag.bewaar([], [(begin, 100, 10, None, None, None, 50), (begin + 86400, 104, 10, None, None, None, 52)])
        self.kern.opslag.bewaar_prijzen({ts: 0.1 for ts in range(begin // 3600 * 3600, nu + 3600, 3600)})
        for goed in ({"naam": "Router", "watt": 10, "uren": 24}, {"naam": "Pomp", "watt": 60, "uren": 6}, {"naam": "Vriezer", "kwh_jaar": 175.2}):
            self.assertEqual(self.vraag("/api/verbruiker/bewaar", dict(goed, soort="hand"))[0], 200)
        for fout in ({"naam": " ", "watt": 1, "uren": 1}, {"naam": "x"}, {"naam": "x", "watt": -1, "uren": 1}, {"naam": "x", "watt": 1, "uren": 25},
                     {"naam": "x", "kwh_jaar": True}, {"naam": "x", "watt": float("nan"), "uren": 1}):
            self.assertEqual(self.vraag("/api/verbruiker/bewaar", dict(fout, soort="hand"))[0], 400)
        self.assertEqual(self.vraag("/api/verbruikers?soort=eeuw")[0], 400)
        d = self.vraag("/api/verbruikers?soort=jaar")[1]
        uren = (d["huis_kwh"] is not None) and (time.time() - d["van"]) / 3600
        for a, watt in zip(d["apparaten"], (10, 15, 20)):
            self.assertAlmostEqual(a["kwh"], watt * uren / 1000, delta=0.002)
            self.assertAlmostEqual(a["kosten"], a["kwh"] * prijzen.totaalprijs(self.kern._contract(), nu, 0.1), delta=0.002)
        self.assertEqual(kern.laad_config(self.kern.config_pad)["verbruikers"]["hand"][d["apparaten"][0]["id"]]["naam"], "Router")
        self.vraag("/api/verbruiker/wis", {"soort": "hand", "id": d["apparaten"][0]["id"]})
        self.assertEqual([a["naam"] for a in self.vraag("/api/verbruikers?soort=dag")[1]["apparaten"]], ["Pomp", "Vriezer"])

    def test_verbruikers_zonder_zonnepanelen(self):
        """Zonder panelen is het huisverbruik al volledig bekend; met niet-gekoppelde panelen niet."""
        self.kern.wijzig({"simulatie": False})
        begin = int(time.time()) // 900 * 900 - 86400
        self.kern.opslag.bewaar([], [(begin, 100, 10, None, None, None, None), (begin + 86400, 104, 11, None, None, None, None)])
        self.assertIsNone(self.vraag("/api/verbruikers?soort=jaar")[1]["huis_kwh"])
        self.vraag("/api/zon/panelen", {"heeft": False})
        with self.kern.slot:
            self.kern.cfg["p1"]["ip"] = "127.0.0.1"
            self.kern.p1.gelukt({"net_w": 250, "afname_kwh": None, "levering_kwh": None, "gas_m3": None}, time.time())
            d = self.kern.verbruikers("jaar")
        self.assertEqual((d["huis_w"], d["volledig"]), (250, True))
        self.assertGreater(d["huis_kwh"], 0)

    def test_vaste_tijden(self):
        """Koken van 17:30 tot 18:30 telt alleen in die twee uren mee, en bij Nu alleen tussen die tijden."""
        self.kern.wijzig({"simulatie": False, "prijs": kern.VOORBEELDCONTRACT})
        for fout in ({"van": "17:30"}, {"van": "17:30", "tot": "24:00"}, {"van": "17:30", "tot": "17:30"}, {"van": 5, "tot": 6}, {"van": "17:30", "tot": "18:30", "dagen": "nooit"}):
            self.assertEqual(self.vraag("/api/verbruiker/bewaar", dict(fout, soort="hand", naam="Koken", watt=1000))[0], 400)
        self.assertEqual(self.vraag("/api/verbruiker/bewaar", {"soort": "hand", "naam": "Koken", "watt": 1000, "van": "17:30", "tot": "18:30"})[0], 200)
        dag = opslag.grenzen("dag", "2026-12-28")
        nu = [dag[0] + 20 * 3600]
        kern.time = type("Klok", (), {"time": staticmethod(lambda: nu[0]), "sleep": time.sleep})
        self.addCleanup(setattr, kern, "time", time)
        with self.kern.slot:
            self.kern.opslag.bewaar([], [(dag[0], 100, 10, None, None, None, 50), (nu[0], 102, 10, None, None, None, 52)])
            self.kern.opslag.bewaar_prijzen({ts: 0.3 if ts == dag[17] else 0.1 for ts in dag[:-1]})
            d = self.kern.verbruikers("dag")
            a = d["apparaten"][0]
            self.assertEqual({i: k for i, k in enumerate(a["delen"]) if k}, {17: 0.5, 18: 0.5})
            self.assertAlmostEqual(a["kosten"], 0.5 * prijzen.totaalprijs(self.kern._contract(), nu[0], 0.3) + 0.5 * prijzen.totaalprijs(self.kern._contract(), nu[0], 0.1), 3)
            self.assertEqual((a["kwh"], a["nu_w"], a["groep"], d["huis_kwh"]), (1, 0, "keuken", 4))
            self.assertEqual(d["stromen"], {"opwek_kwh": 2, "geladen_kwh": None, "ontladen_kwh": None})
            self.assertEqual(([v["deel"] for v in d["vakjes"]], d["vakjes"][3]["huis_kwh"]), (list(range(20)) + [None] * 4, 0.2))
            self.assertEqual(sum(k > 0 for k in self.kern.verbruikers("jaar")["apparaten"][0]["delen"]), 1)
            nu[0] = dag[18]
            self.assertEqual(self.kern.verbruikers("dag")["apparaten"][0]["nu_w"], 1000)

    def test_vensters(self):
        van, _, tot = opslag.grenzen("week", "2026-12-28")[:3]  # maandag en dinsdag
        def uren(**h):
            return [((a - van) / 3600, (b - van) / 3600) for a, b in verbruikers.vensters(h, van, tot)]
        self.assertEqual(uren(van="22:00", tot="01:00"), [(0, 1), (22, 25), (46, 48)])  # over middernacht, ook die van zondag
        self.assertEqual(uren(van="22:00", tot="01:00", dagen="weekend"), [(0, 1)])
        self.assertEqual(uren(van="22:00", tot="00:00", dagen="week"), [(22, 24), (46, 48)])
        # De nacht waarin de klok een uur vooruit gaat duurt van 01:00 tot 04:00 twee uur.
        a, b = opslag.grenzen("dag", "2026-03-29")[0::23]
        self.assertEqual([y - x for x, y in verbruikers.vensters({"van": "01:00", "tot": "04:00"}, a, b)], [7200])

    def test_maanden(self):
        """Een cv-pomp draait van oktober tot en met april: in de zomer telt die niet mee en de kWh per jaar vallen in het seizoen."""
        self.kern.wijzig({"simulatie": False})
        basis = {"soort": "hand", "naam": "Cv-pomp"}
        for fout in ([10], [0, 4], [10, 13], ["10", 4], [True, 4], "10-4"):
            self.assertEqual(self.vraag("/api/verbruiker/bewaar", dict(basis, kwh_jaar=200, maanden=fout))[0], 400)
        for goed in ({"kwh_jaar": 200}, {"watt": 24, "uren": 12}, {"watt": 100, "van": "22:00", "tot": "02:00"}):
            self.assertEqual(self.vraag("/api/verbruiker/bewaar", dict(basis, maanden=[10, 4], **goed))[0], 200)
        jaar = opslag.grenzen("jaar", "2026-12-28")
        nu = [jaar[12] - 1]
        kern.time = type("Klok", (), {"time": staticmethod(lambda: nu[0]), "sleep": time.sleep})
        self.addCleanup(setattr, kern, "time", time)

        def lees(soort):
            with self.kern.slot:
                return self.kern.verbruikers(soort)["apparaten"]
        self.kern.opslag.bewaar([], [(jaar[0], 100, 10, None, None, None, 50), (jaar[12], 1100, 10, None, None, None, 52)])
        label, uren, tijden = lees("jaar")
        self.assertAlmostEqual(label["kwh"], 200, 1)
        self.assertEqual([round(d) for d in label["delen"]], [29, 26, 29, 28, 0, 0, 0, 0, 0, 29, 28, 29])
        self.assertEqual([i + 1 for i, d in enumerate(uren["delen"]) if d], [1, 2, 3, 4, 10, 11, 12])
        # De nacht van 30 april hoort bij april, ook na middernacht.
        self.assertEqual([round(d, 1) for d in tijden["delen"][3:10]], [12, 0.2, 0, 0, 0, 0, 12.2])
        self.assertEqual([round(a["nu_w"], 1) for a in (label, uren)], [39.3, 12])
        nu[0] = jaar[6] + 86400
        self.assertEqual([(a["nu_w"], a["kwh"]) for a in lees("dag")], [(0, 0)] * 3)
        self.assertTrue(verbruikers.in_maand({"maanden": [12, 1]}, 1) and verbruikers.in_maand({"maanden": [6, 8]}, 7))
        self.assertFalse(verbruikers.in_maand({"maanden": [12, 1]}, 2) or verbruikers.in_maand({"maanden": [6, 8]}, 9))

    def test_groepen(self):
        self.kern.wijzig({"simulatie": False})
        for naam in ("Muziek keuken", "Router", "Apparaat"):
            self.vraag("/api/verbruiker/bewaar", {"soort": "hand", "naam": naam, "watt": 10, "uren": 24})

        def nu():
            d = self.vraag("/api/verbruikers?soort=dag")[1]
            namen = {g["id"]: g["naam"] for g in d["groepen"]}
            return d, {a["naam"]: namen.get(a["groep"], "") for a in d["apparaten"]}
        d, wat = nu()
        self.assertEqual([g["naam"] for g in d["groepen"]], ["Netwerk", "Verwarming", "Koelen", "Verlichting", "Muziek en tv", "IT-apparatuur", "Keuken", "Opwekken/leveren stroom"])
        self.assertEqual(wat, {"Muziek keuken": "Muziek en tv", "Router": "Netwerk", "Apparaat": ""})
        apparaat = d["apparaten"][2]["id"]
        groepen = [{"id": g["id"], "naam": g["naam"]} for g in d["groepen"] if g["id"] != "netwerk"]
        groepen[0]["naam"] = "Warmte"
        self.assertEqual(self.vraag("/api/verbruiker/indelen", {"groepen": groepen + [{"id": "nieuw1", "naam": "Schuur"}], "indeling": {apparaat: "nieuw1"}})[0], 200)
        d, wat = nu()
        self.assertEqual(wat, {"Muziek keuken": "Muziek en tv", "Router": "", "Apparaat": "Schuur"})
        kleuren = {g["naam"]: g["kleur"] for g in d["groepen"]}
        self.assertEqual((kleuren["Warmte"], kleuren["Keuken"], kleuren["Schuur"]), (1, 6, 0))  # kleuren van bestaande groepen blijven
        self.assertEqual(kern.laad_config(self.kern.config_pad)["verbruikers"]["groepen"], d["groepen"])
        self.assertEqual([g["naam"] for g in kern.STANDAARD["verbruikers"]["groepen"]][0], "Netwerk")
        g = {"id": "a", "naam": "A"}
        for fout in ({"groepen": [g, {"id": "b", "naam": "a"}], "indeling": {}}, {"groepen": [{"id": "a", "naam": "Overig"}], "indeling": {}},
                     {"groepen": [{"id": "a", "naam": " "}], "indeling": {}}, {"groepen": [g], "indeling": {apparaat: 1}}, {"groepen": "x", "indeling": {}},
                     {"groepen": [{"id": str(i), "naam": str(i)} for i in range(9)], "indeling": {}}):
            self.assertEqual(self.vraag("/api/verbruiker/indelen", fout)[0], 400)
        self.assertEqual(self.vraag("/api/verbruiker/bewaar", {"soort": "hand", "naam": "x", "watt": 1, "uren": 1, "groep": "weg"})[0], 400)

    def test_stekker_meten_en_tellen(self):
        """Hele keten: de batterij vangt de tv op, toch komt er 100 W uit."""
        self.kern.wijzig({"simulatie": False})
        self.kern.cfg["batterij"]["ip"] = "127.0.0.1"
        self.kern.cfg["homebridge"].update(ip="127.0.0.1", vanaf=1)
        echt, t0 = kern.time.time, int(time.time()) // 3600 * 3600 - 7200
        nu = [t0]
        kern.time = type("Klok", (), {"time": staticmethod(lambda: nu[0]), "sleep": time.sleep})
        self.addCleanup(setattr, kern, "time", time)
        k = self.kern
        with k.slot:
            k.p1.ts = k.accu.ts = 0
            for stap in range(0, 1200, 5):
                nu[0], aan = t0 + stap, stap >= 300 and stap < 900
                if stap % 15 == 0:
                    accu = {"vermogen_w": -400 - (100 if aan else 0), "soc": 50, "geladen_kwh": 1, "ontladen_kwh": 1}
                    k._verwerk(p1={"net_w": 0, "afname_kwh": None, "levering_kwh": None, "gas_m3": None}, accu=accu)
                if stap % 10 == 0:
                    k._verwerk_stekkers([{"id": "tv", "naam": "Tv", "aan": aan}], nu[0])
            d = k.verbruikers("jaar")
            a = d["apparaten"][0]
        self.assertEqual((d["huis_w"], d["volledig"], a["nu_w"], round(sum(a["delen"]), 3)), (400, False, 0, a["kwh"]))
        self.assertEqual((a["gemeten_watt"], a["keren"], a["wisselt"]), (100, 2, False))
        self.assertAlmostEqual(a["uren_aan"], 600 / 3600, 2)
        self.assertAlmostEqual(a["kwh"], 100 * 600 / 3600 / 1000, 3)
        with k.slot:
            k.wis_verbruiker("stekker", "tv")
            self.assertEqual(k.verbruikers("jaar")["apparaten"][0]["keren"], 0)
            # Na een onderbreking telt de tussentijd niet mee en wordt er niets gemeten.
            k._verwerk_stekkers([{"id": "tv", "naam": "Tv", "aan": True}], nu[0] + 5000)
            self.assertEqual((k.stekkertijd, k.schakelmeter.open), ({}, []))

    def test_beurten(self):
        self.kern.wijzig({"simulatie": False})
        k = self.kern
        vandaag = datetime.now().date()
        dagen = [vandaag - timedelta(days=n) for n in (3, 2, 1)]
        rijen = []
        for dag, stuk in zip(dagen, ((90, WAS), (90, VAAT), None)):
            watt = huisnacht(dag, *([stuk] if stuk else []))
            rijen += [(ts, w, None, None, None) for i, (ts, w) in enumerate(watt.items()) if stuk or i < 300]
        k.opslag.bewaar(rijen, [])

        def bewaar(naam="Wasmachine", **anders):
            return self.vraag("/api/verbruiker/bewaar", dict({"soort": "hand", "id": "", "naam": naam, "keer": 7, "per": "week", "kwh_beurt": 0.7,
                                                              "van": "23:00", "tot": "07:00", "nacht": True}, **anders))
        for fout in ({"keer": "2"}, {"per": "maand"}, {"kwh_beurt": -1}, {"van": "22:00"}, {"tot": "08:01"}, {"van": "09:00", "tot": "11:00"}, {"nacht": 1}):
            self.assertEqual(bewaar(**fout)[0], 400, fout)
        w, v = bewaar()[1]["id"], bewaar("Vaatwasser", kwh_beurt=0.9)[1]["id"]
        self.assertIn("hooguit twee", bewaar("Droger")[1]["fout"])
        self.assertEqual({d: k.opslag.nachten().get(str(d)) for d in dagen}, dict(zip(dagen, (True, True, False))))

        def tel():
            van = beurten.nacht(dagen[0])[0]
            with k.slot:
                return {a["id"]: (a["herkend"], a["geschat"], a["kwh"]) for a in k._apparaten([van, beurten.nacht(dagen[2])[1]], {}, None)}
        t = tel()
        # Twee gemeten nachten met samen één beurt per apparaat; alleen de nacht zonder metingen telt met het ingevulde aantal.
        self.assertEqual((t[w][:2], t[v][:2]), ((1, True), (1, True)))
        self.assertAlmostEqual(t[w][2], sum(WAS) / 60000 + 0.7, delta=0.08)
        self.assertAlmostEqual(t[v][2], sum(VAAT) / 60000 + 0.9, delta=0.08)
        b = self.vraag("/api/verbruikers?soort=week")[1]["beurten"]
        self.assertEqual([x["apparaten"] for x in b], [[v], [w]])
        # Een keuze blijft staan, ook als de nachten opnieuw worden bekeken.
        self.assertEqual(self.vraag("/api/verbruiker/beurt", {"id": b[0]["id"], "apparaten": [w, v]})[0], 200)
        self.assertEqual(self.vraag("/api/verbruiker/beurt", {"id": b[0]["id"], "apparaten": ["x"]})[0], 400)
        self.assertEqual(self.vraag("/api/verbruiker/beurt", {"id": 5, "apparaten": [w]})[0], 400)
        bewaar(id=w, naam="Wasmachine boven")
        t2 = tel()
        self.assertEqual((t2[w][0], t2[v][0]), (2, 1))
        self.assertAlmostEqual(t2[w][2] + t2[v][2], t[w][2] + t[v][2], 2)
        self.vraag("/api/verbruiker/beurt", {"id": b[0]["id"], "apparaten": []})
        self.assertEqual(tel()[v][0], 0)
        # Zonder herkennen telt het ingevulde aantal: drie nachten.
        bewaar(id=w, nacht=False)
        self.assertEqual(tel()[w], (0, True, 2.1))

    def test_omzetverlies(self):
        self.kern.wijzig({"simulatie": False})
        k, ronde = self.kern, threading.Event()
        begin = int(datetime.combine(datetime.now().date() - timedelta(days=3), datetime.min.time()).timestamp())
        rijen = batterijminuten(begin, BLOKKEN * 2)
        standen, op, af = [], 100.0, 90.0
        for ts, _, w, _, _ in rijen:
            if ts % 900 == 0:
                standen.append((ts, None, None, None, op, af))
            op, af = op + max(0, w) / 60000, af + max(0, -w) / 60000
        with k.slot:
            k.opslag.bewaar([r[:3] + (50, None) for r in rijen], standen)
            k.cfg["batterij"]["ip"] = "127.0.0.1"
            k._herhaal = lambda ronde, interval, doe: doe()
            k._volg_omzet(ronde)
            eind = rijen[-1][0] + 60
            regel = next(a for a in k._apparaten([begin, begin + 86400, eind], {}, 0.25) if a["soort"] == "verlies")
            k.accu.gelukt({"vermogen_w": -400}, time.time())
            nu = next(a for a in k._apparaten([begin, eind], {}, 0.25) if a["soort"] == "verlies")
            beeld = k._omzetbeeld()
        k.cfg["batterij"]["ip"] = ""
        self.assertAlmostEqual(regel["kwh"], sum(abs(r[2]) for r in rijen) * 0.05 / 60000, 2)
        self.assertAlmostEqual(sum(regel["delen"]), regel["kwh"], 2)
        self.assertEqual((regel["groep"], nu["nu_w"], nu["cellen_w"], nu["huis_w"]), ("opwek", 20, -400, -380))
        self.assertEqual((beeld["ontladen"]["pct"], beeld["laden"]["pct"], beeld["nodig"]), (5.0, 5.0, 20))

    def test_omzetverlies_nog_niet_bekend(self):
        self.kern.wijzig({"simulatie": False})
        with self.kern.slot:
            self.kern.omzet = omzet.bepaal([])
            self.assertEqual(self.kern._apparaten([1, 2], {}, None), [])
            self.assertEqual(self.kern._omzetverlies(), {})
            self.assertEqual(self.kern._omzetbeeld()["laden"]["keren"], 0)

    def test_twee_tijdvensters(self):
        self.kern.wijzig({"simulatie": False})
        k = self.kern

        def bewaar(**anders):
            return self.vraag("/api/verbruiker/bewaar", dict({"soort": "hand", "id": "", "naam": "Wasmachine", "keer": 7, "per": "week", "kwh_beurt": 1,
                                                              "van": "03:00", "tot": "07:00", "van2": "12:00", "tot2": "16:00", "nacht": False}, **anders))
        for fout in ({"van2": "06:00"}, {"van2": "12:00", "tot2": "12:00"}, {"tot2": None}, {"van2": "01:00", "tot2": "04:00"},
                     {"nacht": True, "van2": "07:30"}, {"nacht": True, "van": "09:00", "tot": "11:00"}):
            self.assertEqual(bewaar(**fout)[0], 400, fout)
        id_ = bewaar()[1]["id"]
        begin = int(datetime(2026, 12, 1).timestamp())
        dag = [begin, begin + 9 * 3600, begin + 86400]
        with k.slot:
            self.assertEqual(k._apparaten(dag, {}, None)[0]["delen"], [0.5, 0.5])
        bewaar(id=id_, nacht=True)
        with k.slot:
            self.assertEqual([round(d, 3) for d in k._apparaten(dag, {}, None)[0]["delen"]], [0.5, 0.5])  # nog geen nacht gemeten
            nacht_ = date(2026, 12, 1)
            for n in range(7):  # zeven gemeten nachten met samen drie beurten: van de zeven per week blijven er vier over voor overdag
                d = nacht_ - timedelta(days=n)
                van = beurten.nacht(d)[0] + 5 * 3600
                b = {"van": van, "tot": van + 7200, "kwh": 0.8, "blokken": [[0, 15, 2000]], "laat": False, "uren": {van: 0.8}}
                k.opslag.bewaar_nacht(str(d), [b] if n in (0, 2, 4) else [])
            self.assertEqual([round(d, 3) for d in k._apparaten(dag, {}, None)[0]["delen"]], [0.8, round(4 / 7, 3)])

    def test_beurten_per_dag(self):
        self.kern.wijzig({"simulatie": False})
        id_ = self.vraag("/api/verbruiker/bewaar", {"soort": "hand", "id": "", "naam": "Koffiezetter", "keer": 14, "per": "week", "kwh_beurt": 0.05,
                                                    "van": "08:00", "tot": "18:00", "nacht": False})[1]["id"]
        begin = int(datetime(2026, 12, 1).timestamp())
        with self.kern.slot:
            a = next(a for a in self.kern._apparaten([begin, begin + 7 * 86400], {}, 0.25) if a["id"] == id_)
            half = self.kern._apparaten([begin, begin + 46800], {}, 0.25)[0]
        self.assertEqual((a["kwh"], a["kosten"], a["nu_w"], a["groep"]), (0.7, 0.175, None, "keuken"))
        self.assertAlmostEqual(half["kwh"], 0.7 / 7 / 2, 3)

    def test_set_meten(self):
        """Hele keten: drie lampen die na elkaar binnenkomen, geven één meting van de set."""
        self.kern.wijzig({"simulatie": False})
        k, t0 = self.kern, int(time.time()) // 3600 * 3600 - 7200
        k.cfg["batterij"]["ip"] = "127.0.0.1"
        k.cfg["homebridge"].update(ip="127.0.0.1", vanaf=1)
        k.cfg["verbruikers"]["sets"]["x"] = {"naam": "Lampen", "groep": "verlichting", "watt": None, "stekkers": ["a", "b", "c"]}
        nu = [t0]
        kern.time = type("Klok", (), {"time": staticmethod(lambda: nu[0]), "sleep": time.sleep})
        self.addCleanup(setattr, kern, "time", time)
        with k.slot:
            k.p1.ts = k.accu.ts = 0
            for stap in range(0, 1200, 5):
                nu[0] = t0 + stap
                aan = {i: 300 + d <= stap < 900 + d for i, d in (("a", 0), ("b", 10), ("c", 25))}
                if stap % 15 == 0:
                    k._verwerk(p1={"net_w": 200 + 30 * sum(aan.values()), "afname_kwh": None, "levering_kwh": None, "gas_m3": None},
                               accu={"vermogen_w": 0, "soc": 50, "geladen_kwh": 1, "ontladen_kwh": 1})
                if stap % 10 == 0:
                    k._verwerk_stekkers([{"id": i, "naam": i, "aan": a} for i, a in aan.items()], nu[0])
            self.assertEqual(k.opslag.metingen(9), {"set:x": [90, 90]})
            s = next(a for a in k.verbruikers("jaar")["apparaten"] if a["soort"] == "set")
        self.assertEqual((s["watt"], s["keren"], s["nu_w"]), (90, 2, 0))
        self.assertAlmostEqual(s["kwh"], 90 * 600 / 3600000, 3)

    def test_set(self):
        """Een set telt één keer, ook als maar een deel aan staat."""
        self.kern.wijzig({"simulatie": False})
        k, u = self.kern, int(time.time()) // 3600 * 3600 - 3600
        k.cfg["homebridge"]["vanaf"] = 1
        with k.slot:
            k.homebridge = None
            k.cfg["homebridge"]["ip"] = ""
            lijst = [{"id": i, "naam": n, "aan": i != "c"} for i, n in (("a", "Kast"), ("b", "Hal"), ("c", "Gang"), ("d", "Tv"))]
            k.stekkers.gelukt(lijst, time.time())
            k.opslag.bewaar_aan({(u, "a"): 3600, (u, "b"): 3600})

        def bewaar(**extra):
            return self.vraag("/api/verbruiker/set", dict({"naam": "Lampen", "groep": "verlichting", "watt": None, "stekkers": ["a", "b", "c"]}, **extra))

        def regels():
            with k.slot:
                k.cfg["homebridge"]["ip"], k.stekkers.ts = "127.0.0.1", time.time()
                try:
                    return {a["id"]: a for a in k._apparaten([u, u + 3600], {}, 0.25)}, k._per_groep(u, u + 3600)[1]
                finally:
                    k.cfg["homebridge"]["ip"] = ""
        for fout in ({"stekkers": ["a"]}, {"stekkers": ["a", "a"]}, {"stekkers": ["a", "zz"]}, {"naam": " "}, {"groep": "weg"}, {"watt": -1}):
            self.assertEqual(bewaar(**fout)[0], 400, fout)
        id_ = bewaar()[1]["id"]
        self.assertEqual(bewaar(naam="Dubbel", stekkers=["c", "d"])[0], 400)  # c zit al in een set
        self.assertEqual(regels()[0]["set:" + id_]["watt"], None)
        for ts, w in ((1, 90), (2, 90)):
            k.opslag.bewaar_meting(ts, "set:" + id_, w)
        r, per = regels()
        s = r["set:" + id_]
        self.assertEqual((s["watt"], s["bron"], s["nu_w"], s["kwh"], s["aantal_aan"], s["kosten"]), (90, "gemeten", 60, 0.06, 2, 0.015))
        self.assertEqual((r["a"]["set"], r["d"]["set"], r["a"]["groep"]), (id_, None, "verlichting"))
        self.assertAlmostEqual(per["verlichting"], 0.06)  # de losse stekkers tellen niet nog een keer mee
        k.bewaar_verbruiker("stekker", "a", {"naam": "Kast", "watt": 40})
        for i in "bc":
            k.bewaar_verbruiker("stekker", i, {"naam": i, "watt": 10})
        r, per = regels()
        self.assertEqual(r["set:" + id_]["nu_w"], 75)  # 90 W verdeeld als 60, 15 en 15
        self.assertAlmostEqual(per["verlichting"], 0.075)
        self.assertEqual(bewaar(id=id_, watt=30)[1]["id"], id_)
        self.assertEqual(regels()[0]["set:" + id_]["keren"], 2)  # dezelfde stekkers: de metingen blijven
        bewaar(id=id_, stekkers=["a", "b"])
        self.assertEqual(regels()[0]["set:" + id_]["keren"], 0)
        self.vraag("/api/verbruiker/indelen", {"groepen": [{"id": "keuken", "naam": "Keuken"}], "indeling": {"set:" + id_: "keuken"}})
        self.assertEqual(regels()[0]["set:" + id_]["groep"], "keuken")
        self.assertIn(id_, kern.laad_config(k.config_pad)["verbruikers"]["sets"])
        self.vraag("/api/verbruiker/kies", {"keuze": {"a": False}})  # met één stekker over is het geen set meer
        self.assertEqual(k.cfg["verbruikers"]["sets"], {})
        self.vraag("/api/verbruiker/kies", {"keuze": {"a": True}})
        id_ = bewaar(groep="")[1]["id"]
        self.assertEqual(self.vraag("/api/verbruiker/wis", {"soort": "set", "id": id_})[0], 200)
        self.assertNotIn("set:" + id_, regels()[0])

    def test_scenes_tellen_niet_mee(self):
        nep, _ = self.koppel_nep_homebridge()
        nep.lijst = [(1, "Outlet", "Tv", "Tv", True), (2, "Switch", "Alles uit", "Alles uit", False, "scene"), (3, "Switch", "Scene lamp", "Scene lamp", False),
                     (4, "Outlet", "switch_inching", "Tv", False), (5, "Switch", "Ventilator", "Ventilator", False)]
        k = self.kern
        with k.slot:
            k._verwerk_stekkers(homebridge.Homebridge(k.cfg["homebridge"]).stekkers(), time.time())
            lijst = k.stekkers.data

        def telt():
            return [a["naam"] for a in self.vraag("/api/verbruikers?soort=dag")[1]["apparaten"] if a["meetellen"]]
        # Alleen het model telt: een echte stekker die toevallig "Scene lamp" heet, blijft staan.
        self.assertEqual(telt(), ["Tv", "Scene lamp", "Ventilator"])
        tv, scene, lamp, _, ventilator = [s["id"] for s in lijst]
        self.vraag("/api/verbruiker/bewaar", {"soort": "stekker", "id": scene, "naam": "Uitknop"})  # alleen een naam geven zet hem niet aan
        self.assertEqual(telt(), ["Tv", "Scene lamp", "Ventilator"])
        self.assertEqual(self.vraag("/api/verbruiker/kies", {"keuze": {lamp: "ja"}})[0], 400)
        self.assertEqual(self.vraag("/api/verbruiker/kies", {"keuze": {lamp: False, tv: False}})[0], 200)
        self.assertEqual(telt(), ["Ventilator"])
        self.vraag("/api/verbruiker/bewaar", {"soort": "stekker", "id": lamp, "naam": "Lamp"})  # hernoemen bewaart de keuze
        self.assertEqual(telt(), ["Ventilator"])
        # Scenes en uitgevinkte schakelaars verstoren geen meting, een uitgevinkt stopcontact wel.
        with k.slot:
            k.schakelmeter.open = []
            k._verwerk_stekkers([dict(s, aan=not s["aan"]) for s in lijst if s["geen_stekker"] != "instelling"], k.stekkers.ts + 10)
            self.assertEqual({w[2] for w in k.schakelmeter.open}, {tv, ventilator})
        self.vraag("/api/verbruiker/kies", {"keuze": {scene: True}})
        self.assertIn("Uitknop", telt())


class NepHomebridge(BaseHTTPRequestHandler):
    """Vorm van de antwoorden volgens homebridge-config-ui-x 5.31."""

    def log_message(self, *_):
        pass

    def antwoord(self, status, d):
        self.server.verzoeken.append((self.command, self.path))
        NepP1.antwoord(self, status, d)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/auth/noauth":
            return self.antwoord(401, {"statusCode": 401})
        if body != {"username": "lezer", "password": "GEHEIM"}:
            return self.antwoord(403, {"statusCode": 403})
        self.server.token = "T%d" % len(self.server.verzoeken)
        self.antwoord(201, {"access_token": self.server.token, "token_type": "Bearer", "expires_in": 28800})

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer %s" % self.server.token:
            return self.antwoord(401, {"statusCode": 401})
        if self.server.dicht:
            return self.antwoord(400, {"message": "Homebridge must be running in insecure mode to access accessories."})

        def dienst(aid, soort, naam, apparaat, aan, model="stekker-x1"):
            return {"aid": aid, "iid": 10, "type": soort, "serviceName": naam, "uniqueId": "u%d" % aid, "instance": {"username": "0E:AA"},
                    "accessoryInformation": {"Name": apparaat, "Model": model}, "values": {}, "serviceCharacteristics": [{"type": "On", "value": aan}]}
        standaard = [(1, "Outlet", "Tv", "Tv", True), (2, "Outlet", "Stopcontact 1", "Stekkerdoos", 0),
                     (3, "Switch", "Lader", "Lader", None), (4, "Lightbulb", "Lamp", "Lamp", True)]
        self.antwoord(200, [dienst(*d) for d in self.server.lijst or standaard] + [{"type": "Outlet", "serviceCharacteristics": []}])


def nep_homebridge():
    srv = HTTPServer(("127.0.0.1", 0), NepHomebridge)
    srv.verzoeken, srv.token, srv.dicht, srv.lijst = [], None, False, []
    return in_draad(srv)


class HomebridgeTest(unittest.TestCase):
    def setUp(self):
        self.srv = nep_homebridge()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def maak(self, **extra):
        return homebridge.Homebridge(dict({"ip": "127.0.0.1", "poort": self.srv.server_address[1], "gebruiker": "lezer", "wachtwoord": "GEHEIM"}, **extra))

    def test_opnieuw_aanmelden_als_de_aanmelding_verloopt(self):
        h = self.maak()
        eerst = h.stekkers()
        self.srv.token = "verlopen"
        self.assertEqual(h.stekkers(), eerst)
        self.assertEqual(len([p for m, p in self.srv.verzoeken if m == "POST"]), 2)

    def test_uitleg_bij_fouten(self):
        with self.assertRaises(homebridge.AanmeldFout):
            self.maak(gebruiker="", wachtwoord="").stekkers()
        self.srv.dicht = True
        with self.assertRaisesRegex(homebridge.HomebridgeFout, "insecure mode"):
            self.maak().stekkers()
        with self.assertRaisesRegex(homebridge.HomebridgeFout, "niet bereikbaar"):
            self.maak(poort=1).stekkers()


class SchakelmeterTest(unittest.TestCase):
    def meet(self, huis, wissels=((300, "a", True),), zon=lambda t: True):
        m = verbruikers.Schakelmeter(15)
        for t in range(0, 600, 5):
            if t % 15 == 0:
                m.meet(t, huis(t), zon(t))
            for w in wissels:
                if w[0] == t:
                    m.wissel(t - 10, t, w[1], w[2])
        return m.klaar(600)

    def test_aan_en_uit(self):
        self.assertEqual(self.meet(lambda t: 200 + (60 if t >= 295 else 0))[0][2:], (60, None))
        self.assertEqual(self.meet(lambda t: 200 + (60 if t < 295 else 0), ((300, "a", False),))[0][2:], (60, None))

    def test_onbruikbare_metingen(self):
        self.assertIn("nog een stekker", self.meet(lambda t: 200, ((300, "a", True), (350, "b", True)))[0][3])
        self.assertIn("wisselde", self.meet(lambda t: 200 + (t // 15 % 2) * 300)[0][3])
        self.assertIn("zonnepanelen", self.meet(lambda t: 200, zon=lambda t: t < 340)[0][3])
        self.assertIn("te weinig", self.meet(lambda t: 200, ((20, "a", True),))[0][3])

    def test_schatting(self):
        self.assertEqual(verbruikers.schatting([]), (None, False))
        self.assertEqual(verbruikers.schatting([60, 62, 1500]), (62, False))  # één uitschieter telt niet
        self.assertEqual(verbruikers.schatting([-4]), (0, False))
        self.assertTrue(verbruikers.schatting([20, 100, 200])[1])


class SetTest(unittest.TestCase):
    SETS = {"set:x": ["a", "b", "c"]}

    def meter(self, wissels, sprongen):
        """wissels: [(ts, stekker, aan)]; sprongen: {ts: watt erbij}"""
        m = verbruikers.Schakelmeter(15)
        for ts in range(0, 900, 15):
            m.meet(ts, 200 + sum(w for t, w in sprongen.items() if t <= ts), True)
        for ts, id_, aan in wissels:
            m.wissel(ts - 10, ts, id_, aan)
        return m

    def test_hele_set_is_een_meting(self):
        m = self.meter([(300, "a", True), (320, "b", True), (350, "c", True)], {295: 30, 315: 30, 345: 24})
        self.assertEqual(m.klaar(400, self.SETS), [])  # de laatste stekker is net om: nog wachten
        self.assertEqual(len(m.open), 3)
        self.assertEqual(m.klaar(600, self.SETS), [(350, "set:x", 84, None)])
        self.assertEqual((m.open, m.klaar(900, self.SETS)), ([], []))

    def test_uitgaan(self):
        m = self.meter([(300, "a", False), (300, "b", False), (300, "c", False)], {295: -84})
        self.assertEqual(m.klaar(600, self.SETS), [(300, "set:x", 84, None)])

    def test_niet_de_hele_set(self):
        m = self.meter([(300, "a", True), (300, "b", True)], {295: 60})
        ((_, id_, watt, uitleg),) = m.klaar(600, self.SETS)
        self.assertEqual((id_, watt), ("set:x", None))
        self.assertIn("Niet alle stekkers", uitleg)
        # Eén stekker alleen blijft een gewone meting van die stekker.
        m = self.meter([(300, "a", True)], {295: 30})
        self.assertEqual(m.klaar(600, self.SETS), [(300, "a", 30, None)])

    def test_iets_anders_erdoorheen(self):
        for anders in ((330, "tv", True), (330, "b", False)):
            m = self.meter([(300, "a", True), (300, "b", True), (300, "c", True), anders], {295: 84, 325: 60})
            self.assertTrue(all(w is None for _, i, w, _ in m.klaar(900, self.SETS) if i == "set:x"))
        # Buiten een set verstoren stekkers elkaar zoals voorheen.
        m = self.meter([(300, "a", True), (300, "b", True)], {295: 60})
        self.assertEqual([w for _, _, w, _ in m.klaar(600)], [None, None])

    def test_vermogen_en_verdeling(self):
        v = verbruikers.set_vermogen
        self.assertEqual(v(70, [84], [30, 30]), (70, "zelf"))
        self.assertEqual(v(None, [84, 80, 88], [30, 30]), (84, "gemeten"))
        self.assertEqual(v(None, [8], [3, 3, 3]), (9, "stekkers"))
        self.assertEqual(v(None, [], [3, None]), (None, "gemeten"))
        self.assertEqual(verbruikers.verdeel(84, [None, None]), [42, 42])
        self.assertEqual(verbruikers.verdeel(90, [10, 20, None]), [20, 40, 30])
        self.assertEqual(verbruikers.verdeel(90, [0, 0]), [45, 45])


class ZelfTest(unittest.TestCase):
    def test_eigen_stroom(self):
        """Zon telt direct en via de batterij; netstroom uit de batterij niet."""
        u = 1798416000
        uren, voorraad = zelf.eigen([
            (u, 0, 1, 3, 1, 0),            # 3 zon: 1 naar het net, 1 in de batterij, 1 in huis
            (u + 3600, 1.5, 0, 0, 1, 0),   # 1 van het net in de batterij, 0,5 in huis
            (u + 7200, 0, 0, 0, 0, 0.8),   # uit de batterij: half zon, half net
            (u + 10800, 0, 0.2, 0, 0, 0.4),  # de helft gaat naar het net
            (u + 14400, 0, 0, 0, 0, 2)], 0.8)  # meer dan de voorraad: de rest is onbekend en telt niet mee
        self.assertEqual([[round(x, 3) for x in uren[u + n * 3600]] for n in range(5)], [[1, 1], [0.5, 0], [0.8, 0.4], [0.2, 0.1], [2, 0.2]])
        self.assertAlmostEqual(voorraad[0], 0)

    def test_eerder(self):
        def f(soort, met, *nu):
            return [datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") for t in kern._eerder(soort, met, datetime(*nu))]
        self.assertEqual(f("dag", "gisteren", 2027, 1, 1, 14, 35), ["2027-01-01 00:00", "2026-12-31 00:00", "2026-12-31 14:35"])
        self.assertEqual(f("dag", "week", 2027, 1, 1, 14, 35)[2], "2026-12-25 14:35")
        self.assertEqual(f("week", "", 2026, 12, 31, 9, 0), ["2026-12-28 00:00", "2026-12-21 00:00", "2026-12-24 09:00"])
        self.assertEqual(f("maand", "", 2027, 1, 5, 9, 0), ["2027-01-01 00:00", "2026-12-01 00:00", "2026-12-05 09:00"])
        self.assertEqual(f("maand", "", 2027, 3, 31, 9, 0), ["2027-03-01 00:00", "2027-02-01 00:00", "2027-03-01 00:00"])
        self.assertEqual(f("jaar", "", 2028, 2, 29, 9, 0), ["2028-01-01 00:00", "2027-01-01 00:00", "2027-03-01 00:00"])
        with self.assertRaises(ValueError):
            kern._eerder("kwartaal", "", datetime(2027, 1, 1))


class AandachtTest(unittest.TestCase):
    NU = datetime(2027, 1, 20, 12, 0).timestamp()

    def setUp(self):
        self.map = tempfile.mkdtemp()
        self.k = k = kern.Kern(self.map)
        k.cfg["simulatie"] = False
        k.start()
        k.pauzeer()  # alleen de cijfers uit deze test
        self.nu = self.NU
        kern.time = type("Klok", (), {"time": staticmethod(lambda: self.nu), "sleep": time.sleep})
        k.begonnen = self.NU - 86400

    def tearDown(self):
        kern.time = time
        self.k.opslag.sluit()
        shutil.rmtree(self.map)

    def vul(self, dagen, extra=lambda d: 0, zon=lambda d: 0.1):
        """Per kwartier standen: 100 W, plus 'extra' watt van 0 tot 6 uur; 'zon' kWh per uur van 9 tot 16 uur."""
        rijen, af, op = [], 100.0, 1000.0
        ts = int((datetime(2027, 1, 20) - timedelta(days=dagen)).timestamp())
        while ts <= self.NU:
            rijen.append((ts, af, 0.0, None, None, None, op))
            d = datetime.fromtimestamp(ts)
            af += (100 + (extra(d.date()) if d.hour < 6 else 0)) / 4000.0
            op += zon(d.date()) / 4 if 9 <= d.hour < 16 else 0
            ts += 900
        self.k.opslag.bewaar([], rijen)

    def ids(self):
        return [p["id"] for p in self.k.live()["aandacht"]]

    def test_nacht(self):
        k = self.k
        k.cfg["homebridge"].update(ip="127.0.0.1", vanaf=1)
        k.stekkers.gelukt([{"id": "tv", "naam": "Tv", "aan": True}], self.NU)
        k.cfg["verbruikers"]["stekkers"]["tv"] = {"watt": 60}
        laatst = datetime(2027, 1, 20).date()
        self.vul(20, lambda d: 60 if d == laatst else 0)
        begin = int(datetime(2027, 1, 20).timestamp())
        k.opslag.bewaar_aan({(begin + u * 3600, "tv"): 3600 for u in range(6)})
        (punt,) = k.live()["aandacht"]
        self.assertIn("gemiddeld 160 W. Normaal is dat ongeveer 100 W", punt["tekst"][0])
        self.assertEqual((punt["groepnaam"], punt["erbij"]), ("Muziek en tv", "Tv stond de hele nacht aan."))
        k.druk_weg(punt["id"], True)
        self.assertEqual(self.ids(), [])
        k.cfg["aandacht"]["stil"] = {}  # ook zonder het wegdrukken blijft 160 W nu normaal
        self.assertEqual(self.ids(), [])
        self.assertEqual(kern.laad_config(k.config_pad)["aandacht"]["nacht"]["watt"], 160)

    def test_nacht_met_de_was_is_niet_vreemd(self):
        k, laatst = self.k, datetime(2027, 1, 20).date()
        self.vul(20, lambda d: 100 if d == laatst else 0)  # 0,1 kWh per uur meer
        self.assertEqual(self.ids(), ["nacht 2027-01-20"])
        k.cfg["verbruikers"]["hand"]["w"] = {"naam": "Wasmachine", "keer": 3, "per": "week", "kwh_beurt": .7, "van": "23:00", "tot": "07:00", "nacht": True}
        van, u = beurten.nacht(laatst)[0], int(datetime(2027, 1, 20).timestamp())
        beurt = {"van": van + 7200, "tot": van + 14400, "kwh": .6, "blokken": [[0, 15, 2000]], "laat": False, "uren": {u + n * 3600: .1 for n in range(6)}}
        for beurten_, verwacht in ((None, ["nacht 2027-01-20"]), ([beurt], [])):
            k.wacht_cache = (None, None)
            k.opslag.bewaar_nacht(str(laatst), beurten_)
            self.assertEqual(self.ids(), verwacht)

    def test_nacht_heeft_eerst_genoeg_nachten_nodig(self):
        laatst = datetime(2027, 1, 20).date()
        self.vul(12, lambda d: 60 if d == laatst else 0)
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.k._bewaking()["nacht_vanaf"], "2027-01-22")  # 13 nachten gemeten, 15 nodig

    def test_nacht_zonder_metingen_telt_niet(self):
        self.vul(20)
        with self.k.opslag.db as db:
            db.execute("DELETE FROM stand WHERE ts>=? AND ts<?", (datetime(2027, 1, 20, 1).timestamp(), datetime(2027, 1, 20, 6).timestamp()))
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.k.wacht_cache[1]["nachten"], 20)

    def test_meters(self):
        k = self.k
        self.vul(2)
        k.cfg["p1"]["ip"] = k.cfg["batterij"]["ip"] = k.cfg["zon"]["ip"] = "127.0.0.1"
        k.p1.gelukt({"net_w": 100, "afname_kwh": 1, "levering_kwh": 0, "gas_m3": None}, self.NU - 30)
        k.accu.gelukt({"vermogen_w": 0, "soc": 50, "geladen_kwh": 1, "ontladen_kwh": 1}, self.NU - 30)
        k.zon.gelukt({"vermogen_w": 100, "opwek_kwh": 1001}, self.NU - 30)
        self.assertEqual(self.ids(), [])
        k.p1.mislukt("De meter antwoordt niet.")
        self.assertEqual(self.ids(), [])  # één gemiste meting is nog niets
        k.p1.ts, k.zon.ts = self.NU - 600, self.NU - 3600
        punten = k.live()["aandacht"]
        self.assertEqual([p["id"] for p in punten], ["p1", "zon"])
        self.assertEqual(punten[0]["tekst"], ["De laatste meting was om 11:50 uur.", "De meter antwoordt niet."])
        k.druk_weg("zon", False)
        self.assertEqual(self.ids(), ["p1"])
        k.cfg["aandacht"]["stil"] = {}
        self.nu = datetime(2027, 1, 20, 20, 0).timestamp()  # in het donker zwijgt de omvormer altijd
        k.p1.ts = k.accu.ts = self.nu
        self.assertEqual(self.ids(), [])
        k.accu.data["storingen"] = ["Te warm"]
        self.assertEqual(self.ids(), ["storing-batterij Te warm"])

    def test_dag_zonder_zon(self):
        self.k.cfg["zon"]["ip"] = "127.0.0.1"
        gisteren = datetime(2027, 1, 19).date()
        self.vul(3, zon=lambda d: 0 if d == gisteren else 0.1)
        self.assertEqual(self.ids(), ["geen-zon 2027-01-19"])

    def test_zon_tegen_vorig_jaar(self):
        self.k.cfg["zon"]["ip"] = "127.0.0.1"
        self.vul(450, zon=lambda d: 0.4 if d.year < 2026 else 0.1)
        self.assertEqual(self.ids(), ["zon-jaar 2026-12"])
        self.assertEqual(self.k._bewaking()["zonjaar_vanaf"], "")

    def test_zonder_zonnepanelen(self):
        """Nachtverbruik en vergelijken werken ook in een huis zonder panelen; eigen stroom is er dan niet."""
        k, laatst = self.k, datetime(2027, 1, 20).date()
        self.vul(20, lambda d: 60 if d == laatst else 0)
        with k.opslag.db as db:
            db.execute("UPDATE stand SET opwek_kwh=NULL")
        self.assertEqual(self.ids(), [])  # panelen die niet zijn gekoppeld: het huisverbruik is niet bekend
        self.assertFalse(k.vergelijk("dag", "gisteren")["kan"])
        k.wacht_cache = (None, None)
        k.cfg["zon"]["geen"] = True
        self.assertEqual(self.ids(), ["nacht 2027-01-20"])
        r = k.vergelijk("dag", "gisteren")
        self.assertTrue(r["kan"])
        self.assertAlmostEqual(r["huis"][0] - r["huis"][1], 0.36, 2)
        self.assertIsNone(k.verbruikers("dag")["eigen_pct"])
        self.assertIsNone(k._bewaking()["zonjaar_vanaf"])

    def test_zonnetijd(self):
        for dag, op, onder in ((datetime(2026, 12, 21), "08:45", "16:30"), (datetime(2027, 6, 21), "05:20", "22:03")):
            for gevonden, echt in zip(aandacht.zonnetijd(dag.replace(hour=12).timestamp()), (op, onder)):
                u, m = map(int, echt.split(":"))
                self.assertLess(abs(gevonden - dag.replace(hour=u, minute=m).timestamp()), 720)

    def test_vergelijken(self):
        k = self.k
        self.vul(3, lambda d: 40 if d.day == 20 else 0)
        k.bewaar_verbruiker("hand", "", {"naam": "Router", "watt": 10, "uren": 24})
        r = k.vergelijk("dag", "gisteren")
        self.assertTrue(r["kan"])
        self.assertEqual(r["groepen"]["netwerk"], [0.12, 0.12])
        self.assertAlmostEqual(r["huis"][0] - r["huis"][1], 0.24, 2)
        self.assertAlmostEqual(sum(g[0] for g in r["groepen"].values()), r["huis"][0], 3)
        r = k.vergelijk("dag", "week")
        self.assertEqual((r["kan"], r["vanaf"]), (False, "2027-01-24"))
        # Van een stekker telt in het lopende uur van gisteren alleen het deel tot dezelfde tijd.
        self.nu += 1800
        k.cfg["homebridge"].update(ip="127.0.0.1", vanaf=1)
        k.stekkers.gelukt([{"id": "tv", "naam": "Tv", "aan": True}], self.nu)
        k.cfg["verbruikers"]["stekkers"]["tv"] = {"watt": 100}
        k.opslag.bewaar_aan({(int(self.NU) - 86400, "tv"): 3600, (int(self.NU), "tv"): 1800})
        self.assertEqual(k.vergelijk("dag", "gisteren")["groepen"]["muziek"], [0.05, 0.05])

    def test_slijtage(self):
        k = self.k
        self.assertEqual(kern.STANDAARD["slijtage"], {"prijs": None, "cycli": None, "capaciteit": None})  # begint leeg
        self.assertIsNone(k._slijtage()["per_kwh"])
        k.zet_slijtage(1560, 5000)
        self.assertIsNone(k._slijtage()["per_kwh"])
        for kwh in (5.15, 5.0, 5.18):  # een lagere stand of een klein verschil verandert niets
            k._verwerk(accu={"vermogen_w": 0, "soc": 50, "geladen_kwh": 1, "ontladen_kwh": 1, "capaciteit_kwh": kwh})
        self.assertEqual((k._slijtage()["capaciteit"], k._slijtage()["per_kwh"]), (5.2, 0.06))
        self.assertEqual(kern.laad_config(k.config_pad)["slijtage"]["capaciteit"], 5.15)
        self.assertIsNone(k.zet_slijtage(None, None)["per_kwh"])


REKENINGEN = [{"van": "2021-04-01", "tot": "2022-04-01", "afname": 2000, "levering": 1000, "gas": 800},  # verzonnen
              {"van": "2022-04-01", "tot": "2023-04-01", "afname": 2200, "levering": 1100, "gas": 900},
              {"van": "2023-04-01", "tot": "2024-04-01", "afname": 2100, "levering": 1200, "gas": 700}]


class EerdereJarenTest(unittest.TestCase):
    R, SINDS = REKENINGEN, date(2024, 6, 1)

    @staticmethod
    def stand(d):  # 5 kWh, 2 kWh en 1 m³ per dag sinds de meters er zijn
        n = (d - date(2024, 6, 1)).days
        return [5 * n, 2 * n, n]

    def test_kalenderjaren(self):
        d = jaren.overzicht(self.R, self.SINDS, self.stand, date(2024, 7, 1))
        j = {x["jaar"]: x for x in d["jaren"]}
        for jaar, onder, boven in ((2022, (2000, 1000, 800), (2200, 1100, 900)), (2023, (2100, 1100, 700), (2200, 1200, 900))):
            self.assertTrue(j[jaar]["geschat"])
            for w, a, b in zip(j[jaar]["waarden"], onder, boven):
                self.assertTrue(a <= w <= b, (jaar, w))
        self.assertEqual(j[2021]["afgeleid"], {"van": "2021-01-01", "tot": "2021-04-01", "jaren": [2022, 2023, 2024]})
        self.assertEqual((j[2024]["waarden"], j[2024]["wacht"]), (None, "2025-04-01"))  # april en mei zijn nog niet bekend
        self.assertEqual([(r["soort"], r["dagen"]) for r in d["rijen"]],
                         [("rekening", 365), ("rekening", 365), ("rekening", 366), ("gat", 61), ("meters", 30)])

    def test_jaarafrekening_over_de_meters_heen(self):
        extra = {"van": "2024-04-01", "tot": "2025-04-01", "afname": 2020, "levering": 1108, "gas": 404}  # 304 dagen met meters
        stukken = jaren._stukken(self.R + [extra], self.SINDS, self.stand)
        self.assertEqual(stukken[-1], (date(2024, 4, 1), self.SINDS, [500, 500, 100]))
        # Pas later ingevuld geeft hetzelfde: het gaat om de einddatum van de rekening, niet om vandaag.
        a, b = (jaren.overzicht(self.R + [extra], self.SINDS, self.stand, d)["jaren"] for d in (date(2025, 4, 3), date(2025, 9, 1)))
        self.assertEqual(a[3], b[3])
        self.assertIsNotNone(a[3]["waarden"])
        self.assertEqual((a[4]["waarden"], a[4]["geschat"], a[4]["tot_nu"]), ([460, 184, 92], False, True))

    def test_totaal_blijft_gelijk(self):
        d = jaren.overzicht([dict(self.R[0], van="2021-01-01", tot="2022-01-01")], None, None, date(2022, 1, 1))
        self.assertEqual((d["jaren"][0]["waarden"], d["jaren"][0]["geschat"]), ([2000, 1000, 800], False))

    def test_kier_en_gat(self):
        r = [dict(self.R[0], tot="2022-03-31"), self.R[1]]
        self.assertEqual([x["soort"] for x in jaren.overzicht(r, None, None, date(2023, 4, 1))["rijen"]], ["rekening"] * 2)
        d = jaren.overzicht([self.R[0], self.R[2]], None, None, date(2024, 4, 1))
        self.assertEqual([x["waarden"] is None for x in d["jaren"]], [False, True, True, False])
        self.assertEqual(d["jaren"][1]["wacht"], "")
        self.assertEqual(jaren.overzicht([], None, None, date(2024, 4, 1)), {"jaren": [], "rijen": [], "sinds": None})

    def maak_opslag(self):
        map_ = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, map_)
        o = opslag.Opslag(os.path.join(map_, "t.db"))
        self.addCleanup(o.sluit)
        return o

    def test_meterstand(self):
        o = self.maak_opslag()
        o.meld_netbron(900, "batterij")
        o.bewaar([], [(900, 5000)])
        self.assertIsNone(o.eerste_meterstand())
        o.meld_netbron(1000, "p1")
        o.bewaar([], [(1800, 10), (2700, 20)])
        self.assertEqual(o.eerste_meterstand(), 1800)
        for ts, goed in ((0, 0), (900, 5), (1800, 10), (2250, 15), (3600, 30), (9000, 30)):
            self.assertEqual(o.stand_op("afname_kwh", ts, 0, (3600, {"afname_kwh": 30})), goed, ts)
        self.assertEqual(o.stand_op("afname_kwh", 9000, 0, None), 20)
        self.assertIsNone(o.stand_op("gas_m3", 9000, 0, None))
        self.assertIsNone(o.stand_op("afname_kwh", 1700, None, None))

    def test_oude_en_nieuwe_meters(self):
        """Een meter die er al jaren hangt telt pas vanaf het koppelen; anders zou de app oude jaren verzinnen."""
        k = kern.Kern.__new__(kern.Kern)
        k.opslag, k.cfg = self.maak_opslag(), {"simulatie": False, "meters": {"sinds": ""}}
        eerste = opslag.grenzen("dag", str(date.today() - timedelta(days=10)))[0] + 43200
        k.opslag.meld_netbron(eerste, "p1")
        k.opslag.bewaar([], [(eerste + 86400 * i, 5000 + 10 * i, 3000, 900 + i) for i in range(10)])
        laatste = (int(time.time()), {"afname_kwh": 5200, "levering_kwh": 3000, "gas_m3": 950})
        for sinds in ("", "2015-03-01"):
            k.cfg["meters"]["sinds"] = sinds
            begin, stand = k._meterstand(laatste)
            self.assertEqual((begin, stand(begin)), (date.today() - timedelta(days=9), [0, 0, 0]))
            self.assertAlmostEqual(stand(begin + timedelta(days=3))[0], 30, delta=0.5)
            self.assertAlmostEqual(stand(date.today())[0], 195, delta=0.5)
        k.cfg["meters"]["sinds"] = str(date.today() - timedelta(days=40))
        begin, stand = k._meterstand(laatste)
        self.assertEqual((str(begin), stand(date.today())), (k.cfg["meters"]["sinds"], [5200, 3000, 950]))
