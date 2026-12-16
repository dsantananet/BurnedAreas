#!/usr/bin/env bash
# Upload only into a separately approved private folder; publish batch receipt last.
set -euo pipefail
umask 077
: "${DRIVE_ROOT:?Dedicated private Drive folder is required}"
: "${RAW_TOKEN:?Drive OAuth token is required}"
: "${DRIVE_CLIENT:?Drive OAuth client is required}"
: "${DRIVE_CLIENT_SECRET:?Drive OAuth secret is required}"
[[ "$DRIVE_ROOT" =~ ^[A-Za-z0-9_-]{16,128}$ ]]
[[ "$GITHUB_RUN_ID" =~ ^[1-9][0-9]{0,19}$ ]]
[[ "$GITHUB_RUN_ATTEMPT" =~ ^[1-9][0-9]{0,5}$ ]]
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
export RASTER_RCLONE_CONFIG="$tmp/rclone.conf"
export RASTER_TARGET_DESCRIPTOR="$tmp/target"
python - <<'PY'
import json
import os
from pathlib import Path
p = Path("raster_stage/batch.json")
j = json.loads(p.read_text())
if j["authorizes_storage"] is not True or not j["state"] in {
    "one_batch_complete","all_planned_tiles_complete","empty_source_candidate_queue_coverage_unknown"}:
    raise SystemExit("Batch is not authorised for private storage")
if not j["plan_sha256"].isalnum() or len(j["plan_sha256"]) != 64:
    raise SystemExit("Invalid plan hash")
token = os.environ["RAW_TOKEN"].strip()
if token.lower().startswith("token"):
    token = token.split("=", 1)[-1].strip()
if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
    token = token[1:-1]
try:
    oauth = json.loads(token)
except (TypeError, ValueError):
    raise SystemExit("Invalid pre-configured Drive OAuth JSON") from None
if not isinstance(oauth,dict) or not oauth.get("refresh_token"):
    raise SystemExit("Drive OAuth refresh token is unavailable")
client, secret = os.environ["DRIVE_CLIENT"], os.environ["DRIVE_CLIENT_SECRET"]
if any(x in (client+secret) for x in ("\r","\n")):
    raise SystemExit("Invalid OAuth configuration")
cfg = Path(os.environ["RASTER_RCLONE_CONFIG"])
cfg.write_text("[raster]\n" + "type = drive\n"
               f"client_id = {client}\nclient_secret = {secret}\n"
               "scope = drive\n"
               f"token = {json.dumps(oauth,separators=(',',':'))}\n"
               f"root_folder_id = {os.environ['DRIVE_ROOT']}\n")
cfg.chmod(0o600)
base = f"piloto-historico-{j['source_run_id']}/{j['plan_sha256']}/batch-{j['batch_index']:04d}"
Path(os.environ["RASTER_TARGET_DESCRIPTOR"]).write_text(base)
PY
# Use existing spec version; check vendor checksum before executing.
version=1.75.1
base="rclone-v${version}-linux-amd64"
url="https://downloads.rclone.org/v$version"
echo 'Checking pinned Rclone distribution'
curl -fsSLo "$tmp/$base.zip" "$url/$base.zip"
(
 cd "$tmp"
 printf '%s  %s\n' '982b5aa772841168f8e380f139e9e787b2a105403e32b94da8676a0e1c0a13ab' "$base.zip" | sha256sum -c -
 unzip -q "$base.zip"
)
echo 'Checking private Drive access'
r="$tmp/$base/rclone"
dest="raster:$(cat "$RASTER_TARGET_DESCRIPTOR")"
"$r" --config "$RASTER_RCLONE_CONFIG" lsf raster: --max-depth 1 >/dev/null
echo "Private destination available"
# Immutable attempt folders isolate rerun partial writes from previous checkpointed data.
dest="$dest/run-$GITHUB_RUN_ID-attempt-$GITHUB_RUN_ATTEMPT"
"$r" --config "$RASTER_RCLONE_CONFIG" copy raster_stage "$dest" --immutable --exclude '/batch.json' --transfers 2 --retries 2
"$r" --config "$RASTER_RCLONE_CONFIG" check raster_stage "$dest" --one-way --exclude '/batch.json' --checkers 2
"$r" --config "$RASTER_RCLONE_CONFIG" copyto raster_stage/batch.json "$dest/batch.json" --immutable --retries 2
"$r" --config "$RASTER_RCLONE_CONFIG" check raster_stage "$dest" --one-way --checkers 2
