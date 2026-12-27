"""Stopt een exemplaar van deze app dat nog uit dezelfde map draait.

Dit vertrouwt niet op een pid-bestand: dat verdwijnt als iemand de map verwijdert en
opnieuw uitpakt terwijl de app nog draait. Linux houdt zelf bij welke processen er zijn.
"""
import os
import signal
import sys
import time


def _is_app(pid, map_):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            args = f.read().split(b"\0")
        werkmap = os.readlink("/proc/%d/cwd" % pid)
    except OSError:  # bestaat niet meer, of is van een andere gebruiker
        return False
    if werkmap.endswith(" (deleted)"):
        werkmap = werkmap[:-len(" (deleted)")]
    return b"python" in args[0] and args[1:3] == [b"-m", b"energie"] and werkmap == map_


def oude_exemplaren(map_):
    return [int(p) for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid() and _is_app(int(p), map_)]


def _wacht_op_einde(pids, map_, duur):
    eind = time.time() + duur
    while time.time() < eind:
        pids = [p for p in pids if _is_app(p, map_)]
        if not pids:
            break
        time.sleep(0.3)
    return pids


def stop_oude(map_, geduld=45):
    """Vraag oude exemplaren netjes te stoppen; pas na 'geduld' seconden hard."""
    over = oude_exemplaren(map_)
    for sein, duur in ((signal.SIGTERM, geduld), (signal.SIGKILL, 5)):
        for pid in over:
            try:
                os.kill(pid, sein)
            except OSError:
                pass
        over = _wacht_op_einde(over, map_, duur)
    return over


if __name__ == "__main__":
    from .bijwerken import werk_bij
    if sys.argv[1:] != ["stop"]:
        melding = werk_bij(os.getcwd(), set())[1]
        if melding:
            print(melding)
    sys.exit(1 if stop_oude(os.getcwd()) else 0)
