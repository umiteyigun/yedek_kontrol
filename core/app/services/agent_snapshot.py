"""Agent icin panel ozet verisi — localhost snapshot API."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config.models import YedekSettings
from app.config.store import ConfigStore
from app.services import backups as backup_service
from app.services import rman_backups as rman_service
from app.services.notifications import NotificationService
from app.services.oracle_probe import instance_runtime_map, list_instance_user_expiry
from app.services.oracle_rman_probe import rman_runtime_map
from app.services.server_info import collect_all_instance_oracle_stats, get_server_info


def _load_release_state(config_dir: Path) -> dict[str, Any]:
    path = config_dir / "release-state.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _is_credible_report(entry: dict[str, Any]) -> bool:
    guid = str(entry.get("GuidKey") or "").strip().lower()
    dosya = str(entry.get("DosyaAdi") or "").strip().lower()
    if guid == "test" or dosya.startswith("test."):
        return False
    raw = str(entry.get("YedekBoyutu", "")).strip()
    if not raw or raw == "-1":
        return False
    try:
        size = int(raw)
    except ValueError:
        return False
    return size >= 102_400


def _last_reports_by_instance(
    config_dir: Path,
    instances: list,
) -> dict[str, dict[str, Any]]:
    """InstanceId -> son YedekBildirimi kaydi (kurumsalapi alanlari)."""
    items = NotificationService(config_dir).recent(limit=500)
    by_inst: dict[str, dict[str, Any]] = {}

    def match_score(entry: dict[str, Any], inst) -> int:
        entry_id = str(entry.get("InstanceId") or "").strip()
        if entry_id and entry_id == inst.id:
            return 100
        if entry_id in {"varsayilan", "default"} and len(instances) == 1:
            return 95
        score = 0
        entry_sid = str(entry.get("OracleSid") or "").strip().lower()
        inst_sid = str(inst.oracle_sid or "").strip().lower()
        if entry_sid and inst_sid and entry_sid == inst_sid:
            score += 50
        entry_kurum = str(entry.get("KurumNo") or "").strip().upper()
        inst_kurum = str(inst.kurumkodu or "").strip().upper()
        if entry_kurum and inst_kurum and entry_kurum == inst_kurum:
            score += 40
        entry_hastane = str(entry.get("Hastane") or "").strip().upper()
        inst_hastane = str(inst.hastane or "").strip().upper()
        if entry_hastane and inst_hastane and entry_hastane == inst_hastane:
            score += 30
        return score

    for entry in items:
        best_id: str | None = None
        best_score = 0
        for inst in instances:
            score = match_score(entry, inst)
            if score > best_score:
                best_score = score
                best_id = inst.id
        if not best_id or best_score < 30:
            continue
        if not _is_credible_report(entry):
            continue
        prev = by_inst.get(best_id)
        if not prev or str(entry.get("received_at", "")) > str(prev.get("received_at", "")):
            by_inst[best_id] = entry
    return by_inst


def _configured_products() -> list[str]:
    chunks: list[str] = []
    env = os.getenv("AGENT_PRODUCTS", "")
    if env.strip():
        chunks.append(env)
    path = Path(os.getenv("AGENT_PRODUCTS_FILE", "/yedek/config/products"))
    try:
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8"))
    except OSError:
        pass
    found: list[str] = []
    for chunk in chunks:
        for line in chunk.splitlines():
            line = line.split("#", 1)[0]
            for piece in line.replace(";", ",").split(","):
                token = piece.strip().lower()
                if token and token not in found:
                    found.append(token)
    return found or ["yedek"]


def collect_agent_snapshot(
    store: ConfigStore,
    yedek_dir: Path,
) -> dict[str, Any]:
    config_dir = getattr(store, "_config_dir", Path("/app/config"))
    settings = store.get()
    runtime_map = instance_runtime_map(settings.model_dump())
    rman_runtime = rman_runtime_map(settings.model_dump())
    oracle_stats_map = collect_all_instance_oracle_stats(settings, runtime_map)
    last_reports = _last_reports_by_instance(
        config_dir,
        settings.instances,
    )
    release_state = _load_release_state(config_dir)

    instances: list[dict[str, Any]] = []
    # Hub/dashboard: sadece aktif (enabled) instance'lar — disabled SID kopyasi sayilmasin
    for inst in settings.enabled_instances:
        runtime = runtime_map.get(inst.id, {})
        rman_rt = rman_runtime.get(inst.id, {})
        dump_items = backup_service.list_backups(settings, inst, limit=1)
        last_dump = None
        if dump_items:
            item = dump_items[0]
            last_dump = {
                "name": item.archive_name,
                "mtime": item.mtime,
                "size_mb": item.size_mb,
            }
        last_rman = None
        if inst.rman_enabled:
            rman_items = rman_service.list_rman_backups(settings, inst, limit=1)
            if rman_items:
                ritem = rman_items[0]
                last_rman = {
                    "run_id": ritem.run_id,
                    "mtime": ritem.mtime,
                    "size_mb": ritem.size_mb,
                    "backup_type": ritem.backup_type,
                    "backup_type_label": ritem.backup_type_label,
                }
        password_expiry: dict[str, Any]
        if bool(runtime.get("oracle_running")):
            password_expiry = list_instance_user_expiry(inst.oracle_sid).as_dict()
        else:
            password_expiry = {
                "ok": False,
                "error": "Oracle kapali",
                "oracle_sid": inst.oracle_sid,
                "users": [],
            }
        ftp1_ip = (inst.localftpip or "").strip()
        ftp2_ip = (inst.localftpip2 or "").strip()
        dest_type = str(getattr(inst, "dest_type", "ftp") or "ftp")
        cifs_path = str(getattr(inst, "cifs_path", "") or "").strip()
        cifs_mounted = False
        if cifs_path:
            try:
                from pathlib import Path as _P

                cifs_mounted = _P(cifs_path).exists()
            except OSError:
                cifs_mounted = False
        instances.append(
            {
                "id": inst.id,
                "label": inst.label or inst.id,
                "hastane": inst.hastane,
                "kurumkodu": inst.kurumkodu,
                "il": inst.il,
                "oracle_sid": inst.oracle_sid,
                "enabled": inst.enabled,
                "rman_enabled": bool(inst.rman_enabled),
                "oracle_running": bool(runtime.get("oracle_running")),
                "oracle_status_label": runtime.get("oracle_status_label", "Kapali"),
                "backup_count": len(backup_service.list_backups(settings, inst, limit=500)),
                "last_dump": last_dump,
                "last_rman": last_rman,
                "log_mode": rman_rt.get("log_mode"),
                "archivelog": rman_rt.get("archivelog"),
                "last_report": last_reports.get(inst.id),
                "password_expiry": password_expiry,
                # Hub yedek-kontrol: FTP/CIFS config ozeti (sifre yok)
                "ftp_upload_enabled": bool(inst.ftp_upload_enabled),
                "ftp2_upload_enabled": bool(inst.ftp2_upload_enabled),
                "ftp_host": ftp1_ip,
                "ftp_dir": inst.localftpdir or "/",
                "ftp_platform": str(getattr(inst, "ftp_platform", "") or ""),
                "ftp2_host": ftp2_ip,
                "ftp2_dir": inst.localftpdir2 or "/",
                "ftp2_platform": str(getattr(inst, "ftp2_platform", "") or ""),
                "ftp_configured": bool(inst.ftp_upload_enabled and ftp1_ip),
                "ftp2_configured": bool(inst.ftp2_upload_enabled and ftp2_ip),
                "dest_type": dest_type,
                "cifs_path": cifs_path,
                "cifs_mounted": cifs_mounted,
                "contact_name": str(getattr(inst, "contact_name", "") or ""),
                "contact_phone": str(getattr(inst, "contact_phone", "") or ""),
                "contact_phone2": str(getattr(inst, "contact_phone2", "") or ""),
            }
        )

    server_info = get_server_info(settings, settings.first_instance(), oracle_stats_map=oracle_stats_map)
    host = {
        "hostname": server_info.get("hostname") or "",
        "cpu_cores": server_info.get("cpu_cores"),
        "load_avg": server_info.get("load_avg"),
        "mem_used_pct": server_info.get("mem_used_pct"),
        "mem_total_mb": server_info.get("mem_total_mb"),
        "mem_used_mb": server_info.get("mem_used_mb"),
        "disk_root_pct": server_info.get("disk_root_pct"),
        "disk_root_free_gb": server_info.get("disk_root_free_gb"),
        "disk_yedek_pct": server_info.get("disk_yedek_pct"),
        "disk_yedek_free_gb": server_info.get("disk_yedek_free_gb"),
    }

    primary = settings.first_instance()
    if primary:
        bs = backup_service.backup_status_for_instance(settings, primary)
    else:
        bs = backup_service.backup_status(yedek_dir)

    return {
        "reported_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "products": _configured_products(),
        "config_version": store.version,
        "instance_count": len(instances),
        "host": host,
        "backup_status": bs,
        "release": release_state,
        "instances": instances,
    }
