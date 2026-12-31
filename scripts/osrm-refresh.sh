#!/bin/bash
# Refresh the self-hosted OSRM Buffalo extract and rebuild its data.
# Usage: scripts/osrm-refresh.sh [container-name]   (default ward-osrm2)
# Rebuilds data in /home/agent/osrm-data, then (re)starts the serving
# container on 127.0.0.1:5000. Run as the operator; needs docker + osmium.
set -euo pipefail
DATA=/home/agent/osrm-data
NAME="${1:-ward-osrm2}"
BBOX="-79.05,42.65,-78.65,42.98"   # Buffalo clip (lon_min,lat_min,lon_max,lat_max)
mkdir -p "$DATA"
cd "$DATA"
curl -sL -o new-york-latest.osm.pbf \
  https://download.geofabrik.de/north-america/us/new-york/new-york-latest.osm.pbf
osmium extract -b "$BBOX" --set-bounds -o buffalo.osm.pbf new-york-latest.osm.pbf
# NOTE: default algorithm (CH). Do NOT pass --algorithm mld: this
# osrm-backend build writes CH data (.hsgr); --algorithm mld fails at
# startup with "Could not find any metrics for MLD".
docker run --rm -v "$DATA:/data" osrm/osrm-backend:latest \
  osrm-extract -p /usr/local/share/osrm/profiles/car.lua /data/buffalo.osm.pbf
docker run --rm -v "$DATA:/data" osrm/osrm-backend:latest \
  osrm-partition /data/buffalo.osm
docker run --rm -v "$DATA:/data" osrm/osrm-backend:latest \
  osrm-contract /data/buffalo.osm
# If a container with this name already exists, remove it first
# (docker rm -f "$NAME") — restart policy is --restart unless-stopped.
docker run -d --name "$NAME" --restart unless-stopped \
  -p 127.0.0.1:5000:5000 -v "$DATA:/data" osrm/osrm-backend:latest \
  osrm-routed /data/buffalo.osm
sleep 3
curl -s 'http://127.0.0.1:5000/route/v1/driving/-78.878,42.886;-78.865,42.874?overview=false' | head -c 200; echo
curl -s 'http://127.0.0.1:5000/table/v1/driving/-78.878,42.886;-78.865,42.874?annotations=distance,duration' | head -c 200; echo
