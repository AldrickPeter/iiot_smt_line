#!/bin/sh
set -eu

# A named /data volume hides image contents. Seed it on the first boot only.
if [ ! -f /data/settings.js ]; then
  cp /opt/edge-seed/settings.js /data/settings.js
fi
if [ ! -f /data/flows.json ]; then
  cp /opt/edge-seed/flows.json /data/flows.json
fi

exec node-red --userDir /data --flowFile "${FLOWS:-flows.json}"
