#!/usr/bin/env bash
# Save Adzuna API keys where only your user can read them, then test them.
# The key is typed here (hidden) and never shown or put in the project folder.
#
# Usage: bash scripts/adzuna-setup.sh

set -euo pipefail

DIR="$HOME/.config/jobwatch"
FILE="$DIR/adzuna.json"

mkdir -p "$DIR"
chmod 700 "$DIR"

if [ -f "$FILE" ]; then
  read -r -p "Keys already saved. Replace them? (y/N) " ans
  [ "$ans" = "y" ] || [ "$ans" = "Y" ] || { echo "Kept the existing keys."; exit 0; }
fi

read -r -p "Adzuna App ID: " app_id
read -r -s -p "Adzuna App Key (hidden as you type): " app_key
echo

if [ -z "$app_id" ] || [ -z "$app_key" ]; then
  echo "Both are needed. Nothing saved."
  exit 1
fi

# Write with restrictive permissions from the start
umask 077
APP_ID="$app_id" APP_KEY="$app_key" python3 -c '
import json, os, sys
json.dump({"app_id": os.environ["APP_ID"], "app_key": os.environ["APP_KEY"]}, open(sys.argv[1], "w"))
' "$FILE"
chmod 600 "$FILE"
echo "Saved to $FILE (readable only by you)."

echo "Testing with one search..."
python3 -c '
import json, os, ssl, sys, urllib.error, urllib.request, urllib.parse
c = json.load(open(sys.argv[1]))
ctx = ssl.create_default_context()
if ctx.cert_store_stats().get("x509_ca", 0) == 0 and os.path.exists("/etc/ssl/cert.pem"):
    ctx.load_verify_locations(cafile="/etc/ssl/cert.pem")
q = urllib.parse.urlencode({"app_id": c["app_id"], "app_key": c["app_key"], "what_phrase": "lab automation", "results_per_page": 1})
try:
    with urllib.request.urlopen("https://api.adzuna.com/v1/api/jobs/gb/search/1?" + q, timeout=30, context=ctx) as r:
        print("Works:", json.load(r).get("count"), "UK adverts mention \"lab automation\" right now.")
except urllib.error.HTTPError as e:
    print("Test failed: HTTP", e.code, "- check the App ID and Key on your Adzuna dashboard.")
    sys.exit(1)
' "$FILE"
