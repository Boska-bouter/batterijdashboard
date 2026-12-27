#!/bin/sh
# Start (of herstart) het batterijdashboard. Bedoeld voor de Taakplanner van DSM.
cd "$(dirname "$0")" && cd "$(pwd -P)" || exit 1
mkdir -p data

for p in /var/packages/Python3.*/target/usr/bin/python3.* python3.13 python3.12 python3.11 python3.10 python3.9 python3.8 python3; do
    case "$p" in *config) continue ;; esac
    if command -v "$p" >/dev/null 2>&1 &&
       "$p" -c 'import sys, sqlite3, ssl; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
        PY="$p"
        break
    fi
done
if [ -z "$PY" ]; then
    echo "Geen Python 3.8 of nieuwer gevonden. Installeer Python via Package Center." | tee -a data/energie.log
    exit 1
fi

# Stop eerst een exemplaar dat nog uit deze map draait, ook als de map intussen is vervangen.
# Staat er een nieuwere zip in de map, dan wordt die eerst geïnstalleerd.
"$PY" -m energie.beheer "$1" || echo "Een ouder exemplaar wil niet stoppen. Herstart de NAS." | tee -a data/energie.log
[ "$1" = "stop" ] && exit 0
exec "$PY" -m energie
