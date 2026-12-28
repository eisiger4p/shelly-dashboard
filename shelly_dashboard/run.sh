#!/bin/sh
# Add-on-Startskript: liest die Konfigurationsoptionen aus /data/options.json
set -e

if [ -f /data/options.json ]; then
    eval "$(python3 - <<'EOF'
import json
o = json.load(open("/data/options.json"))
print('export SHELLY_PORT="%s"' % o.get("port", 8090))
print('export SHELLY_SUBNET="%s"' % o.get("subnet", "192.168.179"))
EOF
)"
fi

# Skript-Quelle: liegt eine aktuelle Kopie in /config, wird diese bevorzugt
# gestartet (Live-Updates ohne Add-on-Neubau/Upload). Fehlt sie, greift
# automatisch die mit dem Image gelieferte Kopie unter /app.
SCRIPT=/app/shelly_dashboard.py
if [ -f /config/shelly_dashboard.py ]; then
    echo "[shelly] benutze Skript aus /config/shelly_dashboard.py"
    SCRIPT=/config/shelly_dashboard.py
else
    echo "[shelly] benutze mitgeliefertes Skript /app/shelly_dashboard.py"
fi

exec python3 -u "$SCRIPT"