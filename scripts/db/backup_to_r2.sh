#!/usr/bin/env bash
# Off-provider database backup: pg_dump -> encrypt -> Cloudflare R2.
#
# Complements PlanetScale's own backups (same provider) with a copy we
# control. Run nightly by .github/workflows/db-backup-to-r2.yml, or by hand.
#
# Env:
#   DATABASE_URL            read-only role recommended (cyberx_readonly)
#   BACKUP_PASSPHRASE       required; AES-256 (openssl, PBKDF2) — the dump holds personal data
#   R2_ACCOUNT_ID, R2_BACKUP_ACCESS_KEY_ID, R2_BACKUP_SECRET_ACCESS_KEY
#                           an R2 API token scoped to the backup bucket ONLY (Object Read & Write)
#   R2_BACKUP_BUCKET        e.g. cyberx-db-backups (separate from the app's file bucket)
#   BACKUP_ENV              staging | production (key prefix)
#   BACKUP_LABEL            optional, e.g. "pre-event-2027" (otherwise "nightly")
#
# Retention is an R2 lifecycle rule on the bucket (e.g. delete nightly/ after
# 35 days); labelled snapshots live under snapshots/ and are kept until deleted
# by hand. Restore: download, `openssl enc -d ...`, then pg_restore
# (docs/CLOUDFLARE_MIGRATION.md, "Restore runbook").
set -euo pipefail

for v in DATABASE_URL BACKUP_PASSPHRASE R2_ACCOUNT_ID R2_BACKUP_ACCESS_KEY_ID R2_BACKUP_SECRET_ACCESS_KEY R2_BACKUP_BUCKET BACKUP_ENV; do
  [ -n "${!v:-}" ] || { echo "error: $v is not set" >&2; exit 2; }
done

label="${BACKUP_LABEL:-nightly}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
if [ "$label" = "nightly" ]; then
  key="$BACKUP_ENV/nightly/$(date -u +%Y/%m)/cyberx-$BACKUP_ENV-$stamp.dump.enc"
else
  key="$BACKUP_ENV/snapshots/cyberx-$BACKUP_ENV-$label-$stamp.dump.enc"
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
chmod 700 "$tmp"

url="${DATABASE_URL/postgresql+asyncpg:/postgresql:}"
echo "== pg_dump ($BACKUP_ENV, $label)"
pg_dump "$url" --format=custom --compress=6 --schema=public --no-owner --no-privileges --file="$tmp/db.dump"
pg_restore --list "$tmp/db.dump" > /dev/null   # sanity: archive is readable
size=$(wc -c < "$tmp/db.dump")
[ "$size" -gt 10000 ] || { echo "error: dump is suspiciously small ($size bytes)" >&2; exit 3; }

echo "== encrypt"
openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt \
  -in "$tmp/db.dump" -out "$tmp/db.dump.enc" -pass env:BACKUP_PASSPHRASE
sha=$(sha256sum "$tmp/db.dump.enc" | cut -d' ' -f1)

echo "== upload s3://$R2_BACKUP_BUCKET/$key ($size bytes before encryption)"
AWS_ACCESS_KEY_ID="$R2_BACKUP_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$R2_BACKUP_SECRET_ACCESS_KEY" \
AWS_DEFAULT_REGION=auto \
  aws s3 cp "$tmp/db.dump.enc" "s3://$R2_BACKUP_BUCKET/$key" \
    --endpoint-url "https://$R2_ACCOUNT_ID.r2.cloudflarestorage.com" \
    --metadata "sha256=$sha,label=$label" --only-show-errors

echo "backup ok: $key sha256=$sha"
