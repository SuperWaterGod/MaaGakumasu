"""独立推理资源的目标平台、兼容标识和签名清单校验。"""

import sys
import json
import hashlib
import platform
from pathlib import Path

from .mirror import RELEASE
from .resources import SHA256, MAX_TOTAL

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
