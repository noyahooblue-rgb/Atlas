"""skill-backup / skill-restore：技能目录整包备份与按 SHA-256 核对还原。

- skill-backup：只读遍历技能目录，生成 zip 备份与包含逐文件 SHA-256 及归档 SHA-256 的清单 JSON。
- skill-restore：还原前先校验 zip 整体 SHA-256 与每个成员的 SHA-256、防护 Zip Slip，
  任何哈希不符立即拒绝还原并退出 1。
"""

import hashlib
import json
import os
import zipfile

from .errors import PrecheckError
from .gate_lint import _safe_write_new_file
from .util import to_posix

BACKUP_KIND = "precheck-skill-backup"
BACKUP_VERSION = 1


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def run_skill_backup(skill_dir, output_zip, manifest_path, as_json, out_fn):
    if not os.path.isdir(skill_dir):
        raise PrecheckError("技能目录不存在：%s" % skill_dir)
    if os.path.exists(output_zip):
        raise PrecheckError("备份文件已存在（只允许写新文件）：%s" % output_zip)
    if os.path.exists(manifest_path):
        raise PrecheckError("清单文件已存在（只允许写新文件）：%s" % manifest_path)

    parent = os.path.dirname(os.path.abspath(output_zip))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)

    entries = []
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(skill_dir):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(root, name)
                rel = to_posix(os.path.relpath(full, skill_dir))
                digest = _sha256_file(full)
                size = os.path.getsize(full)
                zf.write(full, arcname=rel)
                entries.append({"path": rel, "size": size, "sha256": digest})

    archive_sha = _sha256_file(output_zip)
    manifest = {
        "kind": BACKUP_KIND,
        "version": BACKUP_VERSION,
        "archive_name": os.path.basename(output_zip),
        "archive_sha256": archive_sha,
        "file_count": len(entries),
        "files": entries,
    }
    _safe_write_new_file(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    payload = {
        "command": "skill-backup",
        "backup_zip": to_posix(output_zip),
        "manifest": to_posix(manifest_path),
        "archive_sha256": archive_sha,
        "file_count": len(entries),
    }
    if as_json:
        out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        out_fn(
            "skill-backup 完成：%s（文件数=%d，归档 sha256=%s）"
            % (output_zip, len(entries), archive_sha[:16])
        )
    return 0


def run_skill_restore(backup_zip, manifest_path, target_dir, as_json, out_fn):
    if not os.path.isfile(backup_zip):
        raise PrecheckError("备份文件不存在：%s" % backup_zip)
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError) as exc:
        raise PrecheckError("无法读取备份清单 %s：%s" % (manifest_path, exc))
    if not isinstance(manifest, dict) or manifest.get("kind") != BACKUP_KIND:
        raise PrecheckError("无效的技能备份清单：%s" % manifest_path)

    errors = []
    actual_archive_sha = _sha256_file(backup_zip)
    expected_archive_sha = str(manifest.get("archive_sha256", "")).lower()
    if actual_archive_sha != expected_archive_sha:
        errors.append(
            "备份归档 SHA-256 不匹配（期望 %s，实际 %s）"
            % (expected_archive_sha[:16], actual_archive_sha[:16])
        )

    expected_map = {e["path"]: e["sha256"].lower() for e in manifest.get("files", [])}
    target_abs = os.path.abspath(target_dir)

    verified_blobs = []
    try:
        with zipfile.ZipFile(backup_zip, "r") as zf:
            names = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename.replace("\\", "/")
                parts = [p for p in rel.split("/") if p]
                if rel.startswith("/") or ".." in parts or ":" in rel:
                    raise PrecheckError("备份包包含非法路径：%s" % info.filename)
                names.append(rel)
                blob = zf.read(info)
                actual_sha = hashlib.sha256(blob).hexdigest()
                if rel not in expected_map:
                    errors.append("备份包存在清单外文件：%s" % rel)
                elif actual_sha != expected_map[rel]:
                    errors.append("文件哈希不匹配：%s" % rel)
                else:
                    verified_blobs.append((parts, blob))
            for exp_rel in expected_map:
                if exp_rel not in names:
                    errors.append("备份包缺失清单内文件：%s" % exp_rel)
    except zipfile.BadZipFile as exc:
        raise PrecheckError("备份 zip 损坏：%s" % exc)

    if errors:
        payload = {"command": "skill-restore", "passed": False, "errors": errors}
        if as_json:
            out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            out_fn("skill-restore 拒绝还原：校验失败\n" + "\n".join("  - %s" % e for e in errors))
        return 1

    os.makedirs(target_abs, exist_ok=True)
    for parts, blob in verified_blobs:
        dest = os.path.abspath(os.path.join(target_abs, *parts))
        if os.path.commonpath([target_abs, dest]) != target_abs:
            raise PrecheckError("还原目标路径越界")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as fh:
            fh.write(blob)

    payload = {
        "command": "skill-restore",
        "passed": True,
        "target": to_posix(target_dir),
        "restored_files": len(verified_blobs),
    }
    if as_json:
        out_fn(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        out_fn("skill-restore 完成：已校验并还原 %d 个文件到 %s" % (len(verified_blobs), target_dir))
    return 0
