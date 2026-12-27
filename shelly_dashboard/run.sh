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

exec python3 -u /app/shelly_dashboard.py