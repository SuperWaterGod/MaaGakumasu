"""按平台下载签名的推理组件，在隔离目录完成校验和自检后切换。"""

import os
import sys
import json
import shutil
import hashlib
import zipfile
import platform
import tempfile
from pathlib import Path

from . import onnx_runtime as rt
from .mirror import RELEASE, stage_update, extract_verified
from .resources import SHA256, MAX_TOTAL, MAX_MANIFEST, file_hash, atomic_json

KEY_FILE = Path(__file__).with_name("onnx_public_key.txt")


def target():
    system = {"win32": "win", "darwin": "macos", "linux": "linux"}.get(sys.platform)
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(platform.machine().lower())
    if not system or not arch or sys.implementation.cache_tag != "cpython-312":
        raise ValueError("当前 ONNX 独立包需要支持的平台及 CPython 3.12")
    return system, arch


def compatibility():
    lock = Path(__file__).with_name("onnx_version.json")
    if not lock.is_file():
        raise ValueError("当前分支缺少 ONNX 版本锁，请选择包含推理组件的分支")
    version = json.loads(lock.read_bytes())
    return hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest()


def prefix():
    system, arch = target()
    return f"onnx/v1/{system}/{arch}/{compatibility()}"


def verify(raw, signature, public_key):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(bytes.fromhex(signature), raw)
    except InvalidSignature as exc:
        raise ValueError("推理组件签名无效") from exc
    manifest = json.loads(raw)
    if manifest["prefix"] != prefix() or not RELEASE.fullmatch(manifest["release_version"]):
        raise ValueError("推理组件与当前平台或客户端不兼容")
    names = set()
    total = 0
    for row in manifest["files"]:
        name = row["path"]
        path = Path(name)
        if (not name or name == "." or name.casefold() in names or path.is_absolute() or path.drive or "\\" in name or ":" in name
                or path.as_posix() != name or ".." in path.parts or name in ("manifest.json", "distribution.json")
                or not SHA256.fullmatch(row["sha256"]) or type(row["size"]) is not int or row["size"] < 0):
            raise ValueError("推理组件清单有无效文件")
        names.add(name.casefold())
        total += row["size"]
    bundle = manifest["bundle"]
    if not 0 < total <= MAX_TOTAL or not 0 < bundle["size"] <= MAX_TOTAL or not SHA256.fullmatch(bundle["sha256"]):
        raise ValueError("推理组件大小或整包摘要无效")
    return manifest


def self_test(bundle, check_stop):
    """在子进程验证 CLI 和双模型，避免将候选动态库加载到当前进程。"""
    script = ("import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
              "from produce.cli_native import load_engine; load_engine(Path(sys.argv[2]))")
    rt.run_install_step([sys.executable, "-B", "-X", "utf8", "-c", script, str(Path(__file__).resolve().parents[1]),
                         str(bundle / "gkms-cli")], check_stop)
    process = rt.start_worker(bundle)
    process.stdin.close()
    status = process.wait()
    process.stdout.close()
    if status:
        raise RuntimeError("ONNX 双模型自检失败")


def install(root, updater):
    system, arch = target()
    key = KEY_FILE.read_text(encoding="ascii").strip()
    base = "/" + prefix()
    latest = updater.read_json(base + "/latest.json")
    digest = latest["manifest_sha256"]
    size = latest["manifest_size"]
    if not SHA256.fullmatch(digest) or not 0 < size <= MAX_MANIFEST:
        raise ValueError("推理组件清单入口无效")
    root.mkdir(parents=True, exist_ok=True)
    previous = None
    try:
        current = rt.active_bundle(root, require_current=True)
        record = json.loads((current / "distribution.json").read_bytes())
        previous = verify(record["raw"].encode(), record["signature"], key)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    with tempfile.TemporaryDirectory(dir=root) as temp:
        work = Path(temp)
        url = f"{base}/releases/{digest}"
        updater.download(url + "/manifest.json", work / "manifest.json", size, digest)
        raw = (work / "manifest.json").read_bytes()
        manifest = verify(raw, latest["signature"], key)
        release = manifest["release_version"]
        if release != latest["release_version"]:
            raise ValueError("推理组件发布版本与签名清单不一致")
        if previous == manifest:
            self_test(current, updater.check_stop)
            updater.log("ONNX 已是最新版本，自检通过")
            return
        if previous and tuple(map(int, release[1:].split("."))) <= tuple(map(int, previous["release_version"][1:].split("."))):
            raise ValueError("拒绝安装旧版或同版本不同内容的推理组件")
        files = {row["path"]: row for row in manifest["files"]}
        old = {row["path"]: row for row in previous["files"]} if previous else {}
        changed = {name for name in files if files[name] != old.get(name)}
        archive = manifest["bundle"]
        required = sum(row["size"] for row in files.values()) + archive["size"]
        if shutil.disk_usage(root).free < required + 32 * 1024**2:
            raise OSError("推理组件暂存空间不足")
        stage = work / "stage"
        stage.mkdir()
        if changed and not stage_update(updater, stage, release, manifest, previous, changed, system=system, arch=arch):
            if previous and len(changed) < 256 and sum(files[k]["size"] for k in changed) < archive["size"]:
                for name in sorted(changed):
                    row = files[name]
                    updater.download(f"/onnx/v1/objects/{row['sha256']}", stage / name, row["size"], row["sha256"], progress=False)
            else:
                # Mirror 暂存交接中断后不能把部分文件混入 CF 整包。
                if any(stage.iterdir()):
                    shutil.rmtree(stage)
                    stage.mkdir()
                updater.download(url + "/full.zip", work / "full.zip", archive["size"], archive["sha256"])
                with zipfile.ZipFile(work / "full.zip") as package:
                    extract_verified(package, stage, files, None, updater.check_stop)
        for name, row in files.items():
            updater.check_stop()
            path = stage / name
            if name not in changed and not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(current / name, path)
            if file_hash(path) != row["sha256"]:
                raise ValueError(f"推理组件校验失败：{name}")
        self_test(stage, updater.check_stop)
        atomic_json(stage / "distribution.json", {"raw": raw.decode(), "signature": latest["signature"]})
        atomic_json(stage / "manifest.json", {"protocol": 1, "release": rt.RELEASE, "files": {k: v["sha256"] for k, v in files.items()}})
        updater.check_stop()
        bundle = root / ("bundle-" + work.name)
        os.rename(stage, bundle)
        atomic_json(root / "active.json", bundle.name)
        updater.log(f"ONNX {release} 已安装，CLI 及双模型自检通过")
        if "GakumasCLI" in sys.modules:
            updater.log("当前进程已加载旧版 GakumasCLI，请重启客户端后使用新组件")
