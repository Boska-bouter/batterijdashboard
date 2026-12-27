import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading
import time

from . import VERSIE, bijwerken
from .kern import Kern
from .server import maak_server


def main():
    hier = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = argparse.ArgumentParser(prog="energie", description="Dashboard voor een plug-in batterij, zonnepanelen en P1-meter")
    p.add_argument("--data", default=os.path.join(hier, "data"), help="map voor instellingen en metingen")
    p.add_argument("--poort", type=int, help="poort van het dashboard")
    a = p.parse_args()
    os.makedirs(a.data, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.handlers.RotatingFileHandler(os.path.join(a.data, "energie.log"), maxBytes=500000,
                                                       backupCount=2, encoding="utf-8")])
    kern = Kern(a.data)
    poort = a.poort or kern.cfg["poort"]
    try:
        server = maak_server(kern, poort)
    except OSError as e:
        logging.error("Poort %s is niet beschikbaar (%s). Draait er nog een oude versie, "
                      "herstart dan de NAS. Is het een ander programma, kies dan een andere 'poort' in data/config.json.", poort, e)
        return 1
    kern.start()

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    herstart, beeindigd = threading.Event(), threading.Event()

    def let_op_nieuwe_versie():
        mislukt, laatste = set(), None
        while not herstart.wait(30):
            try:
                versie, fout = bijwerken.werk_bij(hier, mislukt)
                if fout:
                    kern.bijwerkfout = fout
                if versie or bijwerken.handmatig_vervangen(hier, VERSIE):
                    logging.info("Herstart voor de nieuwe versie")
                    herstart.set()
                    stop()
                    return
                gezien = bijwerken.toestand(hier, mislukt)
            except Exception as e:  # blijven zoeken, wat er ook misgaat
                gezien = "Zoeken naar een nieuwe versie lukt niet: %s" % e
            kern.bijwerkstatus = time.strftime("Laatst gekeken om %H:%M. ") + gezien
            if gezien != laatste:
                logging.info("Bijwerken: %s", gezien)
                laatste = gezien
    threading.Thread(target=let_op_nieuwe_versie, daemon=True).start()

    def einde(*_):
        beeindigd.set()  # echt stoppen gaat voor herstarten
        stop()
    signal.signal(signal.SIGTERM, einde)
    signal.signal(signal.SIGINT, einde)
    logging.info("Batterijdashboard %s (proces %s) op poort %s", VERSIE, os.getpid(), poort)
    server.serve_forever()
    kern.sluit()
    server.server_close()
    logging.info("Netjes gestopt")
    if herstart.is_set() and not beeindigd.is_set():
        logging.shutdown()
        os.chdir(hier)
        os.execv(sys.executable, [sys.executable, "-m", "energie"] + sys.argv[1:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
