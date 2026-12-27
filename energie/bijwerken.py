"""Werkt de app bij vanuit een zip die in de map van de app, of de map erboven, is gezet.

Zo hoeft niemand bestanden te overschrijven: zip uploaden is genoeg. Wie een zip in die mappen
kan zetten, kan de app zelf ook vervangen; dit geeft dus geen extra rechten. De map data blijft
altijd ongemoeid en een zip die niet klopt wordt overgeslagen voordat er iets verandert.
"""
import fcntl
import logging
import os
import re
import shutil
import subprocess
import sys
import zipfile

log = logging.getLogger("energie")
NAAM = "batterijdashboard"
VERPLICHT = ("start.sh", "energie/__init__.py", "energie/__main__.py", "energie/web/index.html")
MAX_BYTES = 20000000


class BijwerkFout(Exception):
    pass


def _basis(z):
    """De map in de zip. GitHub zet er zelf een versie of branch achter, zoals batterijdashboard-main/."""
    basis = (z.namelist() or [""])[0].split("/")[0] + "/"
    if not re.match(NAAM + r"[\w.-]*/$", basis, re.I):
        raise KeyError(basis)
    return basis


def versiegetal(tekst):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", tekst or "")
    return tuple(map(int, m.groups())) if m else (0, 0, 0)


def _versie_in_map(map_):
    try:
        with open(os.path.join(map_, "energie", "__init__.py"), encoding="utf-8") as f:
            return versiegetal(f.read())
    except OSError:
        return (0, 0, 0)


def _bekijk(map_):
    """Geeft ([(pad, versie)], [opmerking]) voor de map van de app en de map erboven."""
    zips, opmerkingen = [], []
    for plek in (map_, os.path.dirname(map_)):
        try:
            namen = sorted(os.listdir(plek))
        except OSError as e:
            opmerkingen.append("De map %s kan niet worden gelezen (%s)." % (plek, e.strerror))
            continue
        for naam in namen:
            pad = os.path.join(plek, naam)
            if not naam.lower().startswith(NAAM):
                continue
            if plek == map_ and os.path.isfile(os.path.join(pad, "energie", "__init__.py")):
                opmerkingen.append("De uitgepakte map %s staat op de verkeerde plek en wordt niet gebruikt." % naam)
            if not naam.lower().endswith(".zip"):
                continue
            try:
                with zipfile.ZipFile(pad) as z:
                    zips.append((pad, versiegetal(z.read(_basis(z) + "energie/__init__.py").decode("utf-8"))))
            except PermissionError:
                opmerkingen.append("%s: de app mag dit bestand niet lezen." % naam)
            except KeyError:
                opmerkingen.append("%s: hier zit de app niet in." % naam)
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
                opmerkingen.append("%s: niet leesbaar. De upload is nog bezig of het bestand is beschadigd." % naam)
    return zips, opmerkingen


def nieuwste_zip(map_, overslaan=()):
    """Geeft (pad, versie) van de nieuwste zip die nieuwer is dan de app, anders None."""
    huidig = _versie_in_map(map_)
    kan = [z for z in _bekijk(map_)[0] if z[1] > huidig and kenmerk(z[0]) not in overslaan]
    return max(kan, key=lambda z: z[1]) if kan else None


def toestand(map_, mislukt=()):
    """Vertelt in gewone taal wat er bij het zoeken naar een nieuwe versie is gevonden."""
    zips, opmerkingen = _bekijk(map_)
    huidig = _versie_in_map(map_)
    for pad, versie in zips:
        if kenmerk(pad) in mislukt:
            uitleg = "installeren lukte niet"
        elif versie > huidig:
            uitleg = "wordt zo geïnstalleerd"
        else:
            uitleg = "niet nieuwer dan de app"
        opmerkingen.append("%s: versie %d.%d.%d, %s." % ((os.path.basename(pad),) + versie + (uitleg,)))
    return "Gezocht in %s en de map erboven. %s" % (map_, " ".join(opmerkingen) or "Geen zip van de app gevonden.")


def start_goed(map_):
    """Controleert of de versie in deze map te starten is. Geeft een foutmelding of None."""
    proef = subprocess.run([sys.executable, "-B", "-c", "import energie.__main__"], cwd=map_, timeout=60,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if proef.returncode:
        return proef.stderr.decode("utf-8", "replace").strip()[-200:] or "onbekende fout"
    return None


def handmatig_vervangen(map_, draait):
    """Staat er in de map al een nieuwere, werkende versie dan de versie die nu draait?"""
    if _versie_in_map(map_) <= versiegetal(draait) or start_goed(map_):
        return False
    # Oude vertaalde bestanden weg, anders kan Python na de herstart toch de oude versie laden.
    shutil.rmtree(os.path.join(map_, "energie", "__pycache__"), ignore_errors=True)
    return True


def kenmerk(pad):
    try:
        s = os.stat(pad)
    except OSError:  # net verwijderd
        return pad, 0, 0
    return pad, s.st_mtime, s.st_size


def _pak_uit(pad, doel):
    with zipfile.ZipFile(pad) as z:
        if z.testzip():
            raise BijwerkFout("de zip is beschadigd")
        if sum(i.file_size for i in z.infolist()) > MAX_BYTES:
            raise BijwerkFout("de zip is te groot")
        basis = _basis(z)
        namen = [n for n in z.namelist() if not n.endswith("/")]
        for naam in namen:
            delen = naam.split("/")
            if not naam.startswith(basis) or ".." in delen or "\\" in naam or delen[1] == "data":
                raise BijwerkFout("de zip bevat een onverwacht bestand")
        if any(basis + v not in namen for v in VERPLICHT):
            raise BijwerkFout("de zip is niet compleet")
        for naam in namen:
            uit = os.path.join(doel, *naam.split("/")[1:])
            os.makedirs(os.path.dirname(uit), exist_ok=True)
            with open(uit, "wb") as f:
                f.write(z.read(naam))


def installeer(map_, pad):
    """Zet de versie uit de zip klaar, controleer of die start en wissel dan pas om."""
    nieuw, oud = os.path.join(map_, ".nieuw"), os.path.join(map_, ".vorige")
    try:
        shutil.rmtree(nieuw, ignore_errors=True)
        _pak_uit(pad, nieuw)
        fout = start_goed(nieuw)
        if fout:
            raise BijwerkFout("de nieuwe versie start niet: " + fout)
        shutil.rmtree(oud, ignore_errors=True)
        os.rename(os.path.join(map_, "energie"), oud)
        try:
            os.rename(os.path.join(nieuw, "energie"), os.path.join(map_, "energie"))
        except OSError:
            os.rename(oud, os.path.join(map_, "energie"))
            raise
        for naam in os.listdir(nieuw):
            van, naar = os.path.join(nieuw, naam), os.path.join(map_, naam)
            if os.path.isdir(van):
                shutil.rmtree(naar, ignore_errors=True)
            os.replace(van, naar)  # vervangt start.sh in één keer, ook als dat nu wordt uitgevoerd
    except (OSError, zipfile.BadZipFile, subprocess.SubprocessError) as e:
        raise BijwerkFout(str(e))
    finally:
        shutil.rmtree(nieuw, ignore_errors=True)


def werk_bij(map_, mislukt):
    """Installeer een nieuwere zip als die er is. Geeft (versie, foutmelding); mislukt onthoudt slechte zips."""
    gevonden = nieuwste_zip(map_, mislukt)
    if not gevonden:
        return None, None
    try:
        with open(os.path.join(map_, ".bijwerkslot"), "w") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)  # de draaiende app en de taak kunnen dit tegelijk proberen
            return _werk_bij(map_, mislukt)
    except Exception as e:  # bijvoorbeeld geen schrijfrechten in de map
        mislukt.add(kenmerk(gevonden[0]))
        melding = "Bijwerken met %s lukte niet: %s" % (os.path.basename(gevonden[0]), e)
        log.error(melding)
        return None, melding


def _werk_bij(map_, mislukt):
    gevonden = nieuwste_zip(map_, mislukt)
    if not gevonden:
        return None, None
    pad, versie = gevonden[0], "%d.%d.%d" % gevonden[1]
    teken = kenmerk(pad)
    try:
        installeer(map_, pad)
    except BijwerkFout as e:
        mislukt.add(teken)
        melding = "Bijwerken met %s lukte niet: %s" % (os.path.basename(pad), e)
        log.error(melding)
        return None, melding
    log.info("Bijgewerkt naar versie %s", versie)
    return versie, None
