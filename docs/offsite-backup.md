# Offsite backup to Cloudflare R2

The daily backup (`scripts/backup-postgres.sh`, 02:30 server time) keeps 3 dumps on the VPS.
When `secrets/offsite_backup.env` exists it also runs `scripts/offsite-backup.sh`, which:

1. encrypts the new dump with [age](https://age-encryption.org) using the public key in
   `secrets/backup_age_recipients.txt`,
2. uploads `<dump>.age` and its `.sha256` to `r2:<bucket>/<prefix>/`,
3. checks the uploaded size,
4. deletes remote copies older than `OFFSITE_RETENTION_DAYS` (default 7).

Only the public key lives on the server. The private key stays with the owner, offline.
**If the private key is lost, the offsite backups cannot be decrypted.**

If the upload fails, the local backup is kept and Telegram receives a failure alert.
The success alert says whether the offsite copy was uploaded.

## One-time setup

### 1. Create the age key pair (on your own computer, not the server)

```powershell
winget install FiloSottile.age
age-keygen -o hongha-datahub-backup.key
```

The command prints `Public key: age1...`. Store `hongha-datahub-backup.key` in a password
manager and on an offline USB drive. Do not copy it to the VPS.

### 2. Create the R2 bucket and token (Cloudflare dashboard)

1. R2 Object Storage > Create bucket, for example `hongha-datahub-backups`.
2. R2 Object Storage > Manage API tokens > Create API token:
   permission **Object Read & Write**, applied to **that bucket only**.
3. Note the Access Key ID, Secret Access Key and the account ID shown on the R2 page.
4. Optional second safety net: bucket Settings > Object lifecycle rules > delete objects after 8 days.

### 3. Configure the server

```bash
sudo apt install -y age rclone
cd /opt/pancake-data-hub
git pull --ff-only
cp secrets/offsite_backup.example.env secrets/offsite_backup.env
chmod 600 secrets/offsite_backup.env
nano secrets/offsite_backup.env            # fill in the R2 values
echo 'age1...your public key...' > secrets/backup_age_recipients.txt
sh scripts/backup-postgres.sh              # run once now to test
```

The last command should end with `Offsite copy: uploaded`.

## Restore from R2

1. Download `pancake-data-hub-<timestamp>.dump.age` from the bucket (Cloudflare dashboard).
2. Decrypt on your computer:
   ```powershell
   age --decrypt -i hongha-datahub-backup.key -o pancake-data-hub.dump pancake-data-hub-<timestamp>.dump.age
   ```
3. Copy the `.dump` to the server and run
   `RESTORE_CONFIRM=RESTORE scripts/restore-postgres.sh /absolute/path/to/pancake-data-hub.dump`.
