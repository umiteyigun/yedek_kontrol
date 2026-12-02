import hashlib
import json
import logging
import shlex
import subprocess
from pathlib import Path

from app.config.models import InstanceSettings, YedekSettings

logger = logging.getLogger(__name__)

TEMPLATE_DIR = Path(__file__).parent / "templates"


def _render_template(name: str, settings: YedekSettings) -> str:
    content = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
    values = settings.model_dump()
    for key in (
        "schemas",
        "guid_key",
        "yedek_kodu",
        "hastane",
        "kurumkodu",
        "directory",
        "directorydizini",
        "oracle_sid",
    ):
        values[key] = getattr(settings, key, "")
    for key, value in values.items():
        if key == "instances":
            continue
        content = content.replace("{{ " + key + " }}", str(value))
    return content


def _render_instance_shell(inst: InstanceSettings, settings: YedekSettings) -> str:
    directorydizini = inst.effective_directorydizini(settings.yedek_dir)
    ftp_ip, ftp_user, ftp_pass = inst.effective_ftp(settings)
    ftp2_ip, ftp2_user, ftp2_pass = inst.effective_ftp2(settings)
    lines = [
        f'# Instance: {inst.id} ({inst.display_name()}) - otomatik uretildi',
        f'INSTANCE_ID={shlex.quote(inst.id)}',
        f'label={shlex.quote(inst.label)}',
        f'backup_prefix={shlex.quote(inst.backup_file_prefix())}',
        f'ORACLE_SID={shlex.quote(inst.oracle_sid)}',
        "# ORACLE_HOME: oratab SID eslesmesi, sonra disk (db / db_1)",
        'if [[ -z "${ORACLE_HOME:-}" && -n "$ORACLE_SID" && -f /etc/oratab ]]; then',
        '  ORACLE_HOME="$(awk -F: -v sid="$ORACLE_SID" \'tolower($1)==tolower(sid) && $0 !~ /^#/ { print $2; exit }\' /etc/oratab)"',
        "fi",
        'if [[ -z "${ORACLE_HOME:-}" || ! -x "${ORACLE_HOME}/bin/expdp" ]]; then',
        '  ORACLE_HOME="$(ls -d /u01/app/oracle/product/*/db 2>/dev/null || ls -d /u01/app/oracle/product/*/db_1 2>/dev/null | head -1)"',
        "fi",
        "export ORACLE_HOME",
        'export PATH="$ORACLE_HOME/bin:$PATH"',
        f'hastane={shlex.quote(inst.hastane)}',
        f'il={shlex.quote(inst.il)}',
        f'schemas={shlex.quote(inst.schemas)}',
        f'kurumkodu={shlex.quote(inst.kurumkodu)}',
        f'directory={shlex.quote(inst.directory)}',
        f'directorydizini={shlex.quote(directorydizini)}',
        f'hostname={shlex.quote(settings.hostname)}',
        f'yedek_kodu={shlex.quote(inst.yedek_kodu)}',
        f'guid_key={shlex.quote(inst.guid_key)}',
        f'localftpip={shlex.quote(ftp_ip)}',
        f"localftpuser={shlex.quote(ftp_user)}",
        f"localftppass={shlex.quote(ftp_pass)}",
        f'localftpdir={shlex.quote(inst.localftpdir or "/")}',
        f'ftp_upload_enabled={1 if inst.ftp_upload_enabled else 0}',
        f'localftpip2={shlex.quote(ftp2_ip)}',
        f"localftpuser2={shlex.quote(ftp2_user)}",
        f"localftppass2={shlex.quote(ftp2_pass)}",
        f'localftpdir2={shlex.quote(inst.localftpdir2 or "/")}',
        f'ftp2_upload_enabled={1 if inst.ftp2_upload_enabled else 0}',
        f'mail_notify={1 if settings.mail_notify else 0}',
        f"backup_protect_mode={shlex.quote(inst.backup_protect_mode)}",
        f"backup_protect_pass={shlex.quote(inst.backup_protect_pass)}",
        f'backup_split_enabled={1 if inst.backup_split_enabled else 0}',
        f"backup_split_size_mb={inst.backup_split_size_mb}",
        f'rman_enabled={1 if inst.rman_enabled else 0}',
        f"rman_dest={shlex.quote(inst.effective_rman_dest())}",
        f'rman_archivelog_backup={1 if inst.rman_archivelog_backup else 0}',
        f"rman_retention_days={inst.rman_retention_days}",
        f"rman_channels={inst.rman_channels}",
        f'rman_compression={1 if inst.rman_compression else 0}',
        "",
    ]
    return "\n".join(lines)


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _compose_service_names_for_volumes() -> list[str]:
    """Legacy 'core' + hub/host-agent service adi (yedek-2-yedek-core vb.)."""
    names = ["core", "yedek-core"]
    try:
        proc = subprocess.run(
            [
                "docker",
                "inspect",
                "yedek-core",
                "--format",
                '{{index .Config.Labels "com.docker.compose.service"}}',
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        svc = (proc.stdout or "").strip()
        if svc and svc not in names:
            names.insert(0, svc)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return names


def _render_docker_volumes_override(settings: YedekSettings) -> str | None:
    """ /yedek disi yedek dizinleri icin compose override uretir. """
    extra = settings.docker_extra_bind_mounts()
    if not extra:
        return None
    lines = ["services:"]
    vol_lines = [f"      - {host}:{container}" for host, container in extra]
    for svc in _compose_service_names_for_volumes():
        lines.append(f"  {svc}:")
        lines.append("    volumes:")
        lines.extend(vol_lines)
    return "\n".join(lines) + "\n"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class ConfigApplier:
    """Host scriptlerini aninda yazar; container restart gerekmez."""

    def __init__(
        self,
        host_output_dir: Path,
        generated_dir: Path,
    ) -> None:
        self.host_output_dir = host_output_dir
        self.generated_dir = generated_dir

    def apply(self, settings: YedekSettings) -> list[str]:
        written: list[str] = []
        self.generated_dir.mkdir(parents=True, exist_ok=True)
        self.host_output_dir.mkdir(parents=True, exist_ok=True)

        files = {
            "yedekconfig.sh": _render_template("yedekconfig.sh.tpl", settings),
            "yedek-params.sh": _render_template("yedek-params.sh.tpl", settings),
        }

        for filename, content in files.items():
            host_path = self.host_output_dir / filename
            _write_executable(host_path, content)
            written.append(str(host_path))
            audit_path = self.generated_dir / filename
            audit_path.write_text(content, encoding="utf-8")

        instances_dir = self.host_output_dir / "instances"
        audit_instances_dir = self.generated_dir / "instances"
        instances_dir.mkdir(parents=True, exist_ok=True)
        audit_instances_dir.mkdir(parents=True, exist_ok=True)

        enabled_ids: list[str] = []
        instances_payload: list[dict] = []
        for inst in settings.instances:
            inst_shell = _render_instance_shell(inst, settings)
            inst_path = instances_dir / f"{inst.id}.sh"
            _write_executable(inst_path, inst_shell)
            written.append(str(inst_path))
            (audit_instances_dir / f"{inst.id}.sh").write_text(inst_shell, encoding="utf-8")

            payload = inst.model_dump()
            payload["directorydizini"] = inst.effective_directorydizini(settings.yedek_dir)
            payload["display_name"] = inst.display_name()
            instances_payload.append(payload)
            if inst.enabled:
                enabled_ids.append(inst.id)

        list_content = "\n".join(enabled_ids) + ("\n" if enabled_ids else "")
        for base in (self.host_output_dir, self.generated_dir):
            list_path = base / "instances.list"
            list_path.write_text(list_content, encoding="utf-8")
            written.append(str(list_path))

        instances_json = {
            "oracle_ver": settings.oracle_ver,
            "hostname": settings.hostname,
            "yedek_dir": settings.yedek_dir,
            "core_port": settings.core_port,
            "instances": instances_payload,
        }
        for base in (self.host_output_dir, self.generated_dir):
            json_path = base / "instances.json"
            json_path.write_text(json.dumps(instances_json, ensure_ascii=False, indent=2), encoding="utf-8")
            written.append(str(json_path))

        schedule_json = {
            "timezone": settings.server_timezone or "Europe/Istanbul",
            "instances": {
                inst.id: {
                    "enabled": inst.enabled,
                    "oracle_sid": inst.oracle_sid,
                    "display_name": inst.display_name(),
                    "rules": [rule.model_dump() for rule in inst.schedules],
                    "rman_enabled": inst.rman_enabled,
                    "rman_dest": inst.effective_rman_dest(),
                    "rman_rules": [rule.model_dump() for rule in inst.rman_schedules],
                }
                for inst in settings.instances
            },
        }
        disk_guard_json = {
            "yedek_dir": settings.yedek_dir,
            "instance_dirs": {
                inst.id: inst.effective_directorydizini(settings.yedek_dir)
                for inst in settings.instances
            },
            "max_usage_pct": settings.backup_disk_max_pct,
            "min_free_gb": settings.backup_disk_min_free_gb,
            "reserve_gb": settings.backup_disk_reserve_gb,
            "margin_pct": settings.backup_size_margin_pct,
            "estimate_gunluk_gb": 3.0,
            "estimate_haftalik_gb": 10.0,
            "estimate_rman_full_gb": 25.0,
            "estimate_rman_incr_gb": 5.0,
            "weekly_size_factor": 1.35,
        }
        for base in (self.host_output_dir, self.generated_dir):
            schedule_path = base / "schedule.json"
            schedule_path.write_text(
                json.dumps(schedule_json, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            written.append(str(schedule_path))
            guard_path = base / "disk-guard.json"
            guard_path.write_text(
                json.dumps(disk_guard_json, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            written.append(str(guard_path))

        backup_dirs_json = {
            "yedek_dir": settings.yedek_dir,
            "unique_dirs": settings.unique_backup_dirs(),
            "instances": {
                inst.id: {
                    "oracle_sid": inst.oracle_sid,
                    "directorydizini": inst.effective_directorydizini(settings.yedek_dir),
                }
                for inst in settings.instances
            },
        }
        for base in (self.host_output_dir, self.generated_dir):
            dirs_path = base / "backup-dirs.json"
            _write_json(dirs_path, backup_dirs_json)
            written.append(str(dirs_path))

        volumes_override = _render_docker_volumes_override(settings)
        volumes_path = self.host_output_dir / "docker-compose.volumes.yml"
        volumes_changed = False
        if volumes_override:
            if not volumes_path.exists() or volumes_path.read_text(encoding="utf-8") != volumes_override:
                volumes_changed = True
            volumes_path.write_text(volumes_override, encoding="utf-8")
            written.append(str(volumes_path))
            (self.generated_dir / "docker-compose.volumes.yml").write_text(
                volumes_override, encoding="utf-8"
            )
        elif volumes_path.exists():
            volumes_changed = True
            volumes_path.unlink(missing_ok=True)
            (self.generated_dir / "docker-compose.volumes.yml").unlink(missing_ok=True)

        dirs_fp = hashlib.sha256(
            json.dumps(backup_dirs_json, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        dirs_fp_path = self.host_output_dir / "backup-dirs.fp"
        prev_dirs_fp = dirs_fp_path.read_text(encoding="utf-8").strip() if dirs_fp_path.exists() else ""
        dirs_fp_path.write_text(dirs_fp + "\n", encoding="utf-8")
        (self.generated_dir / "backup-dirs.fp").write_text(dirs_fp + "\n", encoding="utf-8")
        if volumes_changed or (prev_dirs_fp and prev_dirs_fp != dirs_fp):
            recreate_flag = self.host_output_dir / "compose-recreate.requested"
            recreate_flag.write_text(
                "backup_dirs_or_volumes_changed\n",
                encoding="utf-8",
            )
            written.append(str(recreate_flag))

        stale = {path.stem for path in instances_dir.glob("*.sh")} - {inst.id for inst in settings.instances}
        for stale_id in stale:
            (instances_dir / f"{stale_id}.sh").unlink(missing_ok=True)
            (audit_instances_dir / f"{stale_id}.sh").unlink(missing_ok=True)

        logger.info(
            "Host config uygulandi: %s instance(s) [%s]",
            len(settings.instances),
            ", ".join(enabled_ids) or "-",
        )
        return written
