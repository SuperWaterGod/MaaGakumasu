"""培育资源和推理组件共用的 Mirror 酱下载与差分包校验。"""

import os
import re
import json
import shutil
import zipfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from .resources import SHA256, MAX_TOTAL, MAX_MANIFEST, UpdateCancelled, file_hash

ENDPOINT = "https://mirrorchyan.com/api/resources/MaaGakumasu-resource/latest"
RELEASE = re.compile(r"v[0-9]+[.][0-9]+[.][0-9]+")


def _changes(archive, old, new):
    """删除范围始终由本地和目标清单推导，绝不直接执行归档内的删除指令。"""
    info = archive.getinfo("changes.json")
    if info.file_size > MAX_MANIFEST:
        raise ValueError("增量清单过大")
    changes = json.loads(archive.read(info))
    expected = {
        "deleted": old.keys() - new.keys(),
        "added": new.keys() - old.keys(),
        "modified": {name for name in old.keys() & new.keys() if old[name]["sha256"] != new[name]["sha256"]},
    }
    for key, names in expected.items():
        entries = changes.get(key, [])
        if not isinstance(entries, list) or len(entries) != len(names) or set(entries) != names:
            raise ValueError("差分清单与本地版本不匹配")
    return expected["added"] | expected["modified"]


def extract_verified(archive, stage, files, old, check_stop):
    expected = set(files) if old is None else _changes(archive, old, files)
    seen = set()
    for info in archive.infolist():
        check_stop()
        name = info.filename
        if name in seen or (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError("压缩包存在重复条目或链接")
        seen.add(name)
        if old is not None and name == "changes.json":
            continue
        if info.is_dir() and any(path.startswith(name) for path in files):
            continue
        if name not in expected or info.file_size != files[name]["size"]:
            raise ValueError("压缩包条目与清单不符")
        target = stage / name
        if not target.resolve().is_relative_to(stage.resolve()):
            raise ValueError("压缩包路径越界")
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("xb") as destination:
            shutil.copyfileobj(source, destination)
        if file_hash(target) != files[name]["sha256"]:
            raise ValueError("文件校验失败")
    if not expected.issubset(seen):
        raise ValueError("压缩包缺少文件")
    return expected


def stage_update(updater, stage, release, manifest, previous, changed, *, system="", arch=""):
    """仅将已校验的差异文件交给调用方，失败时让原有 CF 流程接管。"""
    if updater.source != "mirror":
        return False
    cdk = updater.mirror_cdk
    if not cdk:
        updater.log("未配置 Mirror 酱订阅码，改用 CF")
        return False
    if not isinstance(cdk, str) or not re.fullmatch(r"[A-Za-z0-9]{24}", cdk):
        updater.log("Mirror 酱订阅码格式不正确，改用 CF")
        return False
    if not release or not RELEASE.fullmatch(release):
        updater.log("当前资源尚无 Mirror 酱发布号，改用 CF")
        return False
    current = (previous or {}).get("release_version", "")
    if not isinstance(current, str) or not RELEASE.fullmatch(current) or current == release:
        current = ""
    query = urllib.parse.urlencode(dict(os=system, arch=arch, current_version=current, cdk=cdk))
    updater.check_stop()
    try:
        request = urllib.request.Request(f"{ENDPOINT}?{query}", headers={"User-Agent": "MaaGakumasu-resources/1"})
        with urllib.request.urlopen(request, timeout=updater.timeout) as response:
            result = json.loads(response.read(MAX_MANIFEST))
        if result["code"] != 0 or result["data"]["version_name"] != release:
            updater.log("Mirror 酱不可用或版本尚未同步，改用 CF")
            return False
        data = result["data"]
        kind, size, digest = data["update_type"], data["filesize"], data["sha256"].lower()
        if kind not in ("incremental", "full") or (kind == "incremental" and not current):
            raise ValueError("不支持的更新类型")
        if type(size) is not int or not 0 < size <= MAX_TOTAL or not SHA256.fullmatch(digest):
            raise ValueError("下载信息无效")
        if kind == "full" and (manifest["bundle"]["size"] != size or manifest["bundle"]["sha256"] != digest):
            raise ValueError("完整包与目标清单不匹配")
        url = data["url"]
        if urllib.parse.urlsplit(url).scheme != "https":
            raise ValueError("下载链接无效")
        files = {row["path"]: row for row in manifest["files"]}
        old = {row["path"]: row for row in previous["files"]} if kind == "incremental" else None
        stage.parent.mkdir(parents=True, exist_ok=True)
        needed = size + sum(row["size"] for name, row in files.items() if old is None or name in changed)
        if shutil.disk_usage(stage.parent).free < needed + 32 * 1024**2:
            raise OSError("暂存空间不足")
        updater.log(f"Mirror 酱下载{'增量包' if old is not None else '完整包'} {release}，{size / 1024**2:.1f} MiB")
        with tempfile.TemporaryDirectory(dir=stage.parent) as temp:
            package = Path(temp) / "download.zip"
            extracted = Path(temp) / "files"
            with urllib.request.urlopen(url, timeout=updater.timeout) as source, package.open("xb") as destination:
                while chunk := source.read(256 * 1024):
                    updater.check_stop()
                    if destination.tell() + len(chunk) > size:
                        raise ValueError("下载大小超过声明值")
                    destination.write(chunk)
            if package.stat().st_size != size or file_hash(package) != digest:
                raise ValueError("压缩包校验失败")
            with zipfile.ZipFile(package) as archive:
                ready = extract_verified(archive, extracted, files, old, updater.check_stop)
            if not set(changed).issubset(ready):
                raise ValueError("增量包不足以修复本地文件")
            for name in changed:
                target = stage / name
                if not target.resolve().is_relative_to(stage.resolve()):
                    raise ValueError("暂存路径越界")
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(extracted / name, target)
        return True
    except UpdateCancelled:
        raise
    except Exception:
        # 请求异常可能包含 CDK 或签名链接，不输出原始异常。
        updater.check_stop()
        updater.log("Mirror 酱下载或校验失败，改用 CF")
        return False
