import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.notify_backup import backup_alert_message

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/offsite-backup.sh"
SH = shutil.which("sh")

pytestmark = pytest.mark.skipif(SH is None, reason="POSIX sh is required")

AGE_STUB = """#!/bin/sh
# age --encrypt --recipients-file F --output OUT IN
echo "age $*" >> "$STUB_LOG"
out=$5
in=$6
{ printf 'ENCRYPTED:'; cat "$in"; } > "$out"
"""

RCLONE_STUB = r"""#!/bin/sh
echo "rclone $*" >> "$STUB_LOG"
[ -n "${RCLONE_CONFIG_R2_SECRET_ACCESS_KEY:-}" ] || { echo "missing credentials" >&2; exit 1; }
command=$1
shift
remote_path() {
  printf '%s/%s' "$FAKE_REMOTE" "${1#r2:}"
}
args=""
skip_next=0
for argument in "$@"; do
  if [ "$skip_next" -eq 1 ]; then
    skip_next=0
    continue
  fi
  case "$argument" in
    --format|--include|--min-age|--retries|--low-level-retries|--stats) skip_next=1 ;;
    --*) ;;
    *) args="$args $argument" ;;
  esac
done
set -- $args
case "$command" in
  copyto)
    target=$(remote_path "$2")
    mkdir -p "$(dirname "$target")"
    cp "$1" "$target"
    ;;
  lsf)
    target=$(remote_path "$1")
    if [ -f "$target" ]; then
      wc -c < "$target" | tr -d ' '
    else
      ls "$target" | grep -v sha256 || true
    fi
    ;;
  delete) ;;
esac
"""


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


@pytest.fixture
def workspace(tmp_path: Path) -> dict[str, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "age", AGE_STUB)
    _write_executable(bin_dir / "rclone", RCLONE_STUB)
    backup = tmp_path / "pancake-data-hub-20261217T023000Z.dump"
    backup.write_bytes(b"PGDMP fake dump")
    config = tmp_path / "offsite_backup.env"
    config.write_text(
        "R2_ACCOUNT_ID=0123456789abcdef0123456789abcdef\r\n"
        "R2_ACCESS_KEY_ID=key-id\r\n"
        "R2_SECRET_ACCESS_KEY=secret\r\n"
        "R2_BUCKET=hongha-datahub-backups\r\n"
        "OFFSITE_RETENTION_DAYS=7\r\n",
        encoding="utf-8",
    )
    recipients = tmp_path / "recipients.txt"
    recipients.write_text("# public key\nage1examplepublickey\n", encoding="utf-8")
    remote = tmp_path / "remote"
    remote.mkdir()
    return {
        "root": tmp_path,
        "bin": bin_dir,
        "backup": backup,
        "config": config,
        "recipients": recipients,
        "remote": remote,
        "log": tmp_path / "calls.log",
    }


def _run(workspace: dict[str, Path]) -> subprocess.CompletedProcess[str]:
    environment = {
        **os.environ,
        "PATH": f"{workspace['bin']}{os.pathsep}{os.environ['PATH']}",
        "OFFSITE_CONFIG_FILE": str(workspace["config"]),
        "AGE_RECIPIENTS_FILE": str(workspace["recipients"]),
        "FAKE_REMOTE": str(workspace["remote"]),
        "STUB_LOG": str(workspace["log"]),
    }
    return subprocess.run(
        [SH, str(SCRIPT), str(workspace["backup"])],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        cwd=workspace["root"],
        timeout=60,
    )


def test_uploads_encrypted_copy_verifies_size_and_prunes_old_copies(workspace) -> None:
    result = _run(workspace)

    assert result.returncode == 0, result.stderr
    uploaded = (
        workspace["remote"]
        / "hongha-datahub-backups/pancake-data-hub/pancake-data-hub-20261217T023000Z.dump.age"
    )
    assert uploaded.read_bytes() == b"ENCRYPTED:PGDMP fake dump"
    assert uploaded.with_name(uploaded.name + ".sha256").is_file()
    assert not workspace["backup"].with_name(workspace["backup"].name + ".age").exists()
    assert workspace["backup"].is_file()
    calls = workspace["log"].read_text(encoding="utf-8")
    assert "age --encrypt --recipients-file" in calls
    assert "rclone delete" in calls
    assert "--min-age 7d" in calls
    assert "Offsite backup uploaded" in result.stdout


def test_settings_file_is_parsed_not_executed(workspace) -> None:
    marker = workspace["root"] / "pwned"
    workspace["config"].write_text(
        workspace["config"].read_text(encoding="utf-8").replace(
            "R2_SECRET_ACCESS_KEY=secret", f"R2_SECRET_ACCESS_KEY=$(touch {marker.as_posix()})"
        ),
        encoding="utf-8",
    )

    _run(workspace)

    assert not marker.exists()


def test_unknown_setting_is_rejected(workspace) -> None:
    with workspace["config"].open("a", encoding="utf-8") as handle:
        handle.write("PATH=/tmp\n")

    result = _run(workspace)

    assert result.returncode == 2
    assert "Unknown setting" in result.stderr
    assert not workspace["log"].exists()


def test_private_age_key_on_server_is_refused(workspace) -> None:
    workspace["recipients"].write_text(
        "age1examplepublickey\nAGE-SECRET-KEY-1EXAMPLE\n", encoding="utf-8"
    )

    result = _run(workspace)

    assert result.returncode == 2
    assert "private key" in result.stderr
    assert not workspace["log"].exists()


def test_daily_backup_uploads_only_after_local_backup_is_final() -> None:
    script = (ROOT / "scripts/backup-postgres.sh").read_text(encoding="utf-8")

    assert script.index("backup_ready=1") < script.index('"$SCRIPT_DIR/offsite-backup.sh"')
    assert 'if [ -f "$OFFSITE_CONFIG_FILE" ]; then' in script
    assert '--offsite "$offsite_status"' in script


def test_offsite_secrets_are_not_committed() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")

    assert "secrets/*.env" in gitignore
    assert "!secrets/*.example.env" in gitignore


def test_backup_alert_warns_when_offsite_copy_is_missing() -> None:
    uploaded = backup_alert_message(status="success", detail="x.dump", offsite="uploaded")
    missing = backup_alert_message(status="success", detail="x.dump", offsite="not-configured")

    assert "Cloudflare R2" in uploaded
    assert "Chưa cấu hình backup ngoài VPS" in missing
