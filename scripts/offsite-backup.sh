#!/bin/sh
# Encrypt one PostgreSQL backup with age, upload it to Cloudflare R2, and prune
# remote copies older than OFFSITE_RETENTION_DAYS. Only the age public key is on
# this server, so neither R2 nor a stolen copy of the bucket can read the dump.
set -eu

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 /path/to/pancake-data-hub-<timestamp>.dump" >&2
  exit 2
fi

BACKUP_FILE=$1
if [ ! -f "$BACKUP_FILE" ] || [ ! -s "$BACKUP_FILE" ]; then
  echo "Backup file is missing or empty: $BACKUP_FILE" >&2
  exit 2
fi

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
OFFSITE_CONFIG_FILE=${OFFSITE_CONFIG_FILE:-$PROJECT_DIR/secrets/offsite_backup.env}
AGE_RECIPIENTS_FILE=${AGE_RECIPIENTS_FILE:-$PROJECT_DIR/secrets/backup_age_recipients.txt}

R2_ACCOUNT_ID=
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
R2_BUCKET=
OFFSITE_PREFIX=pancake-data-hub
OFFSITE_RETENTION_DAYS=7

if [ ! -f "$OFFSITE_CONFIG_FILE" ]; then
  echo "Missing offsite backup settings: $OFFSITE_CONFIG_FILE" >&2
  exit 2
fi

# Parse KEY=value lines instead of sourcing the file, so it can never run code.
while IFS= read -r line || [ -n "$line" ]; do
  line=$(printf '%s' "$line" | tr -d '\r')
  case "$line" in
    ''|'#'*) continue ;;
    *=*) ;;
    *)
      echo "Invalid line in $OFFSITE_CONFIG_FILE (expected KEY=value)." >&2
      exit 2
      ;;
  esac
  key=${line%%=*}
  value=${line#*=}
  case "$key" in
    R2_ACCOUNT_ID) R2_ACCOUNT_ID=$value ;;
    R2_ACCESS_KEY_ID) R2_ACCESS_KEY_ID=$value ;;
    R2_SECRET_ACCESS_KEY) R2_SECRET_ACCESS_KEY=$value ;;
    R2_BUCKET) R2_BUCKET=$value ;;
    OFFSITE_PREFIX) OFFSITE_PREFIX=$value ;;
    OFFSITE_RETENTION_DAYS) OFFSITE_RETENTION_DAYS=$value ;;
    *)
      echo "Unknown setting in $OFFSITE_CONFIG_FILE: $key" >&2
      exit 2
      ;;
  esac
done < "$OFFSITE_CONFIG_FILE"

for value_name in R2_ACCOUNT_ID R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY R2_BUCKET; do
  eval "value=\${$value_name}"
  if [ -z "$value" ]; then
    echo "$value_name is empty in $OFFSITE_CONFIG_FILE." >&2
    exit 2
  fi
done

case "$R2_ACCOUNT_ID" in
  *[!0-9a-f]*)
    echo "R2_ACCOUNT_ID must be the 32-character hex Cloudflare account ID." >&2
    exit 2
    ;;
esac
case "$R2_BUCKET" in
  *[!a-z0-9-]*)
    echo "R2_BUCKET may contain only lowercase letters, digits and hyphens." >&2
    exit 2
    ;;
esac
case "$OFFSITE_PREFIX" in
  ''|/*|*/|*..*|*[!A-Za-z0-9._/-]*)
    echo "OFFSITE_PREFIX must be a relative folder name such as pancake-data-hub." >&2
    exit 2
    ;;
esac
case "$OFFSITE_RETENTION_DAYS" in
  ''|*[!0-9]*)
    echo "OFFSITE_RETENTION_DAYS must be a positive integer." >&2
    exit 2
    ;;
esac
if [ "$OFFSITE_RETENTION_DAYS" -lt 1 ]; then
  echo "OFFSITE_RETENTION_DAYS must be at least 1." >&2
  exit 2
fi

if ! grep -q '^age1' "$AGE_RECIPIENTS_FILE" 2>/dev/null; then
  echo "No age public key (age1...) found in $AGE_RECIPIENTS_FILE." >&2
  exit 2
fi
if grep -q 'AGE-SECRET-KEY' "$AGE_RECIPIENTS_FILE"; then
  echo "$AGE_RECIPIENTS_FILE contains a private key. Keep only the public key on the server." >&2
  exit 2
fi

for command_name in age rclone sha256sum; do
  if ! command -v "$command_name" >/dev/null 2>&1; then
    echo "Required command is not installed: $command_name (sudo apt install age rclone)" >&2
    exit 2
  fi
done

backup_name=$(basename "$BACKUP_FILE")
encrypted_file="$BACKUP_FILE.age"
checksum_file="$encrypted_file.sha256"

cleanup() {
  rm -f -- "$encrypted_file" "$checksum_file"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

umask 077
age --encrypt --recipients-file "$AGE_RECIPIENTS_FILE" --output "$encrypted_file" "$BACKUP_FILE"
(cd "$(dirname "$encrypted_file")" && sha256sum "$backup_name.age" > "$backup_name.age.sha256")

RCLONE_CONFIG_R2_TYPE=s3
RCLONE_CONFIG_R2_PROVIDER=Cloudflare
RCLONE_CONFIG_R2_ACCESS_KEY_ID=$R2_ACCESS_KEY_ID
RCLONE_CONFIG_R2_SECRET_ACCESS_KEY=$R2_SECRET_ACCESS_KEY
RCLONE_CONFIG_R2_ENDPOINT=https://$R2_ACCOUNT_ID.r2.cloudflarestorage.com
RCLONE_CONFIG_R2_REGION=auto
RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
export RCLONE_CONFIG_R2_TYPE RCLONE_CONFIG_R2_PROVIDER RCLONE_CONFIG_R2_ACCESS_KEY_ID \
  RCLONE_CONFIG_R2_SECRET_ACCESS_KEY RCLONE_CONFIG_R2_ENDPOINT RCLONE_CONFIG_R2_REGION \
  RCLONE_CONFIG_R2_NO_CHECK_BUCKET

remote_dir="r2:$R2_BUCKET/$OFFSITE_PREFIX"
rclone_flags="--retries 3 --low-level-retries 10 --stats 0"

# shellcheck disable=SC2086
rclone copyto $rclone_flags "$encrypted_file" "$remote_dir/$backup_name.age"
# shellcheck disable=SC2086
rclone copyto $rclone_flags "$checksum_file" "$remote_dir/$backup_name.age.sha256"

local_size=$(wc -c < "$encrypted_file" | tr -d ' ')
remote_size=$(rclone lsf --format s "$remote_dir/$backup_name.age" | tr -d ' \r\n')
if [ "$remote_size" != "$local_size" ]; then
  echo "Uploaded size ($remote_size) does not match the local file ($local_size)." >&2
  exit 1
fi

# The copy just uploaded is younger than the cutoff, so pruning never removes it.
# shellcheck disable=SC2086
rclone delete $rclone_flags \
  --min-age "${OFFSITE_RETENTION_DAYS}d" \
  --include 'pancake-data-hub-*.dump.age' \
  --include 'pancake-data-hub-*.dump.age.sha256' \
  "$remote_dir"

remote_count=$(rclone lsf --include 'pancake-data-hub-*.dump.age' "$remote_dir" | wc -l | tr -d ' ')
echo "Offsite backup uploaded: $remote_dir/$backup_name.age ($local_size bytes)"
echo "Offsite backups retained: $remote_count (older than $OFFSITE_RETENTION_DAYS days are deleted)"
