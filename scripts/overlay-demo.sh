#!/usr/bin/env bash
# End-to-end demo of the temporary overlay layer (default: off).
#
# Scenario: a road is rerouted at short notice.  The duty operator blanks the
# closed tile and publishes a temporary summary for another, then compacts the
# overlay.  A base tile for the blanked cell is published *after* that merge;
# the merged blank must still hide it.  Disabling the overlay reveals the base.
#
# Usage:  ./scripts/overlay-demo.sh [base_url]   (default http://localhost:8000)
# Intended for a fresh data volume (segment ids are read back dynamically).
set -euo pipefail

BASE="${1:-http://localhost:8000}"
pp() { python3 -m json.tool; }
get() { curl -s -w '\nHTTP %{http_code}\n' "$BASE$1"; }

echo "== 0. health =="
curl -s "$BASE/health" | pp

echo "== 1. overlay switch is off by default =="
curl -s "$BASE/overlay" | pp

echo "== 2. base map: publish 4/1/1 and nothing yet for 4/2/2 =="
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 4, "x": 1, "y": 1, "summary": {"file": "4-1-1.pbf", "sha256": "base-111"}}
  ]}' | pp
echo "-- 4/2/2 before any base publish:"
get /tiles/4/2/2

echo "== 3. prepare overlay: temporary summary for 4/1/1, blank for 4/2/2 =="
echo "   (overlay segment 1)"
curl -s -X POST "$BASE/overlay/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 4, "x": 1, "y": 1, "summary": {"file": "4-1-1.detour.pbf", "sha256": "tmp-111"}}
  ],
  "source": "road-reroute"}' | pp
echo "   (overlay segment 2)"
curl -s -X POST "$BASE/overlay/tiles/blank" -H 'content-type: application/json' -d '{
  "tiles": [{"z": 4, "x": 2, "y": 2}], "reason": "road closed"}' | pp

echo "== 4. overlay still off -> queries read the latest base map only =="
get /tiles/4/1/1
get /tiles/4/2/2

echo "== 5. enable the overlay (persisted, no segment rewritten) =="
curl -s -X PUT "$BASE/overlay" -H 'content-type: application/json' -d '{"enabled": true}' | pp
echo "-- 4/1/1 -> temporary summary;  4/2/2 -> 404 blanked"
get /tiles/4/1/1
get /tiles/4/2/2

echo "== 6. merge the two overlay segments =="
read -r OVL_FIRST OVL_LAST < <(curl -s "$BASE/segments?layer=overlay" \
  | python3 -c 'import sys,json; s=json.load(sys.stdin); print(s[-2]["id"], s[-1]["id"])')
curl -s -X POST "$BASE/merges" -H 'content-type: application/json' -d "{
  \"layer\": \"overlay\", \"first_segment_id\": $OVL_FIRST, \"last_segment_id\": $OVL_LAST}" | pp

echo "== 7. AFTER the overlay merge, base publishes 4/2/2 (late bottom-map tile) =="
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 4, "x": 2, "y": 2, "summary": {"file": "4-2-2.pbf", "sha256": "base-222"}}
  ]}' | pp

echo "== 8. the merged overlay blank still covers the late base tile =="
get /tiles/4/2/2
echo "-- and 4/1/1 still answers from the merged overlay:"
get /tiles/4/1/1

echo "== 9. segment lists per layer =="
echo "-- base:";    curl -s "$BASE/segments?layer=base" | pp
echo "-- overlay:"; curl -s "$BASE/segments?layer=overlay" | pp

echo "== 10. disable the overlay -> 4/2/2 now shows the late base summary =="
curl -s -X PUT "$BASE/overlay" -H 'content-type: application/json' -d '{"enabled": false}' | pp
get /tiles/4/2/2
echo "-- 4/1/1 falls back to the base summary too:"
get /tiles/4/1/1

echo "== 11. overlay state after disabling =="
curl -s "$BASE/overlay" | pp
