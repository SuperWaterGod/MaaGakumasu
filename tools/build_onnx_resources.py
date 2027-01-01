"""在目标平台组装、离线自检并发布 ONNX 独立包。"""

import os
import sys
import json
import shutil
import zipfile
import argparse
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'agent'))

from produce import onnx_distribution as dist
from produce import onnx_runtime as rt
from produce.resources import file_hash, atomic_json
from build_produce_resources import Publisher, mirror_output, release_number


def build(assets, packages, output):
    from importlib.metadata import distributions

    from produce.cli_native import check_assets

    versions = {item.name.lower(): item.version for item in distributions(path=[str(packages)])}
    if versions.get("onnxruntime") != rt.RUNTIME_VERSION:
        raise ValueError("未找到匹配的 CPU 运行库")
    payload = output / "payload"
    payload.mkdir(parents=True)
    for name, source in rt.policy_assets(assets):
        path = payload / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)
    cli = assets / "data/gkms-cli"
    check_assets(cli)
    for name in (*json.loads((cli / "manifest.json").read_bytes())["files"], "manifest.json"):
        path = payload / "gkms-cli" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cli / name, path)
    shutil.copytree(packages, payload / "packages", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    dist.self_test(payload, lambda: None)
    files = []
    bundle = output / "full.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for path in sorted(payload.rglob("*")):
            if path.is_file():
                name = path.relative_to(payload).as_posix()
                files.append({"path": name, "size": path.stat().st_size, "sha256": file_hash(path)})
                info = zipfile.ZipInfo(name)
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, path.read_bytes())
    atomic_json(output / "manifest.json", {"prefix": dist.prefix(), "release_version": os.environ["RESOURCE_VERSION"],
                                          "files": files, "bundle": {"size": bundle.stat().st_size, "sha256": file_hash(bundle)}})


def publish(output, sync):
    publisher = Publisher()
    prefix = dist.prefix()
    latest = publisher.get_json(f"{prefix}/latest.json")
    key = os.environ["ONNX_PUBLIC_KEY"].strip()
    package = output / "full.zip"
    path = output / "manifest.json"
    if sync:
        output.mkdir(parents=True, exist_ok=True)
        digest = latest["manifest_sha256"]
        if not dist.SHA256.fullmatch(digest):
            raise ValueError("无效的发布指针")
        for file in (path, package):
            publisher.client.download_file(publisher.bucket, f"{prefix}/releases/{digest}/{file.name}", str(file))
        if path.stat().st_size != latest["manifest_size"] or file_hash(path) != digest:
            raise ValueError("补发清单摘要不符")
        signature = latest["signature"]
    else:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(os.environ["ONNX_SIGNING_KEY"]))
        signature = private.sign(path.read_bytes()).hex()
    manifest = dist.verify(path.read_bytes(), signature, key)
    release = manifest["release_version"]
    if sync and latest["release_version"] != release:
        raise ValueError("补发版本与签名清单不一致")
    if package.stat().st_size != manifest["bundle"]["size"] or file_hash(package) != manifest["bundle"]["sha256"]:
        raise ValueError("推理整包摘要不符")
    if not sync:
        if latest and release_number(release) <= release_number(latest["release_version"]):
            raise ValueError("拒绝覆盖较新发布")
        digest = file_hash(path)
        entries = {row["sha256"]: row["path"] for row in manifest["files"]}

        def upload(entry):
            sha, name = entry
            publisher.verified_upload(f"onnx/v1/objects/{sha}", output / "payload" / name)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(upload, entries.items()))
        for file in (package, path):
            publisher.verified_upload(f"{prefix}/releases/{digest}/{file.name}", file)
        atomic_json(output / "latest.json", {"manifest_size": path.stat().st_size, "manifest_sha256": digest, "signature": signature,
                                             "release_version": release})
        publisher.verified_upload(f"{prefix}/latest.json", output / "latest.json", immutable=False)
    mirror_output(release, {**manifest, "version": digest})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "publish", "sync"))
    parser.add_argument("--assets", type=Path, default=Path("assets"))
    parser.add_argument("--packages", type=Path, default=Path("runtime-packages"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not Path(dist.__file__).with_name("onnx_version.json").is_file():
        parser.error("当前分支缺少 ONNX 版本锁，请在包含推理组件的分支运行")
    if args.action == "build":
        # 构建时继承终端，让 Windows CI 保留 CLI 和模型子进程的异常堆栈。
        rt.FLAGS = 0
        build(args.assets, args.packages, args.output)
    else:
        publish(args.output, args.action == "sync")
