"""从固定上游检出生成培育资源，并发布到 R2；客户端不依赖此维护工具。"""

import os
import re
import sys
import json
import shutil
import hashlib
import zipfile
import argparse
import subprocess
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from sync_skill_cards import read_table, add_upgrades
from sync_skill_cards import build_database as build_skills
from produce.resources import (
    PNG_PATH,
    PROTOCOL,
    STATE_NAME,
    ResourceUpdater,
    file_hash,
    atomic_json,
    validate_pointer,
    validate_catalogs,
    validate_manifest,
)
from sync_reward_items import build_database as build_items
from produce_translations import enrich
from produce_translations import selected_sources as translation_sources

REPOSITORY = "https://github.com/gakumas-tools/gakumas-tools"
TABLES = {"cards": "skill_cards.csv", "drinks": "p_drinks.csv", "p_items": "p_items.csv"}


def selected_sources(source, *, include_images=True):
    source = Path(source).resolve()
    tables = source / "packages/gakumas-data/csv"
    selected = {f"tables/{key}": tables / name for key, name in TABLES.items()}
    selected["LICENSE"] = source / "LICENSE"
    for path in selected.values():
        if not path.is_file():
            raise ValueError(f"上游源文件缺失: {path}")
    if not include_images:
        return selected
    for folder in ("skillCards", "pDrinks", "pItems"):
        directory = source / "packages/gakumas-images/images" / folder / "icons"
        if not directory.is_dir():
            raise ValueError(f"上游目录缺失: {directory}")
        paths = sorted(directory.glob("*.png"))
        if not paths:
            raise ValueError(f"上游图库为空: {directory}")
        for path in paths:
            name = f"images/{folder}/{path.name}"
            if not PNG_PATH.fullmatch(name) or path.is_symlink():
                raise ValueError(f"无效的上游图片: {path}")
            selected[name] = path
    return selected


def source_fingerprint(selected):
    rows = [{"path": name, "sha256": file_hash(path)} for name, path in sorted(selected.items())]
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build(source, output, previous=None, *, game_source=None, translation_source=None, databases_only=False):
    source, output = Path(source).resolve(), Path(output).resolve()
    selected = selected_sources(source, include_images=not databases_only)
    if bool(game_source) != bool(translation_source):
        raise ValueError("游戏原文与插件汉化来源必须同时指定")
    if game_source:
        selected.update(translation_sources(game_source, translation_source))
        selected["builder/resources.py"] = Path(__file__)
    fingerprint = source_fingerprint(selected)
    if previous and previous.get("source_fingerprint") == fingerprint:
        print("所选数据、汉化和原图没有变化，跳过发布")
        return None
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    timestamp = subprocess.check_output(["git", "-C", str(source), "show", "-s", "--format=%cI", "HEAD"], text=True).strip()
    raw = {key: selected[f"tables/{key}"].read_bytes() for key in TABLES}
    skills = build_skills(read_table(raw["cards"]), revision, hashlib.sha256(raw["cards"]).hexdigest())
    items = build_items({key: (read_table(raw[key]), hashlib.sha256(raw[key]).hexdigest()) for key in ("drinks", "p_items")}, revision)
    skills["source"]["path"] = "packages/gakumas-data/csv/" + TABLES["cards"]
    for key in ("drinks", "p_items"):
        items["source"]["tables"][key]["path"] = "packages/gakumas-data/csv/" + TABLES[key]
    translations = None
    if game_source:
        translations = enrich(skills, items, game_source, translation_source)
        add_upgrades(skills, game_source)
        timestamp = max((timestamp, translations["game"]["timestamp"], translations["translation"]["timestamp"]),
                        key=datetime.fromisoformat)
    # 固定为提交时间，使同一来源可以重复生成相同内容。
    skills["source"]["fetched_at"] = items["source"]["fetched_at"] = timestamp
    payload = output / "payload"
    payload.mkdir(parents=True, exist_ok=False)
    atomic_json(payload / "produce_skill_cards.json", skills)
    atomic_json(payload / "produce_reward_items.json", items)
    shutil.copyfile(selected["LICENSE"], payload / "GAKUMAS_DATA_LICENSE.txt")
    rows_by_folder = {"skillCards": skills["cards"], "pDrinks": items["drinks"], "pItems": items["p_items"]}
    if databases_only:
        rows_by_folder = {}
    coverage = {}
    for folder, rows in rows_by_folder.items():
        ids = {row["id"] for row in rows}
        covered = set()
        count = 0
        for name, path in selected.items():
            if not name.startswith(f"images/{folder}/"):
                continue
            identifier = int(path.stem.split("_")[0])
            if identifier not in ids:
                continue
            with Image.open(path) as image:
                if image.format != "PNG" or min(image.size) < 16 or max(image.size) > 4096:
                    raise ValueError(f"无效的 PNG: {name}")
                image.verify()
            with Image.open(path) as image:
                image.load()
            destination = payload / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            covered.add(identifier)
            count += 1
        coverage[folder] = {"records": len(ids), "covered": len(covered), "images": count, "missing_ids": sorted(ids - covered)}
    atomic_json(payload / "produce_resources_source.json", {
        "repository": REPOSITORY, "revision": revision, "source_fingerprint": fingerprint,
        "images_path": "packages/gakumas-images/images/{skillCards,pDrinks,pItems}/icons",
        "image_processing": "原始 PNG，未缩放或重新编码", "license": "GAKUMAS_DATA_LICENSE.txt",
        "coverage": coverage,
        **({"scope": "databases"} if databases_only else {}),
        **({"translations": translations} if translations else {}),
    })
    validate_catalogs(payload)
    files = [{"path": path.relative_to(payload).as_posix(), "size": path.stat().st_size, "sha256": file_hash(path)}
             for path in sorted(payload.rglob("*")) if path.is_file()]
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    version = hashlib.sha256(canonical).hexdigest()
    bundle = output / "full.zip"
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for entry in files:
            info = zipfile.ZipInfo(entry["path"], date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (payload / entry["path"]).read_bytes())
    manifest = {
        "protocol": PROTOCOL, "version": version, "source_revision": revision, "source_fingerprint": fingerprint,
        "published_at": timestamp, "files": files,
        "bundle": {"size": bundle.stat().st_size, "sha256": file_hash(bundle)},
    }
    validate_manifest(manifest)
    atomic_json(output / "manifest.json", manifest)
    if databases_only:
        atomic_json(payload / STATE_NAME, manifest)
    atomic_json(output / "latest.json", {"protocol": PROTOCOL, "version": version,
                                         "manifest_size": (output / "manifest.json").stat().st_size,
                                         "manifest_sha256": file_hash(output / "manifest.json")})
    print(json.dumps({"version": version, "coverage": coverage,
                      **({"translations": translations["coverage"]} if translations else {})}, ensure_ascii=False, indent=2))
    return manifest


class Publisher:
    """R2 的写入仅在 Actions 使用；先上传不可变文件，最后切换指针。"""

    def __init__(self):
        import boto3

        self.bucket = os.environ["R2_BUCKET"]
        self.client = boto3.client("s3", endpoint_url=f"https://{os.environ['CLOUDFLARE_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                                   aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                                   region_name="auto")

    def get_json(self, key):
        from botocore.exceptions import ClientError

        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
            try:
                value = json.loads(response["Body"].read())
                if not isinstance(value, dict):
                    raise ValueError(f"R2 元数据不是 JSON 对象：{key}")
                return value
            finally:
                response["Body"].close()
        except ClientError as exc:
            if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
                return None
            raise

    def latest_pointer(self):
        """只有 R2 对象不存在才按首次发布处理，损坏的指针不能绕过版本检查。"""
        latest = self.get_json("v1/latest.json")
        if latest is None:
            return None
        validate_pointer(latest)
        if "release_version" in latest:
            release_number(latest["release_version"])
        return latest

    def verified_upload(self, key, path, *, immutable=True):
        from botocore.exceptions import ClientError

        path = Path(path)
        digest = file_hash(path)
        if immutable:
            try:
                head = self.client.head_object(Bucket=self.bucket, Key=key)
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in {"404", "NoSuchKey", "NotFound"}:
                    raise
            else:
                if head["ContentLength"] != path.stat().st_size or head.get("Metadata", {}).get("sha256") != digest:
                    raise ValueError(f"已存在的不可变对象不一致: {key}")
                return
        content_type = "application/json" if key.endswith(".json") else "application/zip" if key.endswith(".zip") else "application/octet-stream"
        self.client.upload_file(str(path), self.bucket, key, ExtraArgs={
            "ContentType": content_type, "Metadata": {"sha256": digest},
            "CacheControl": "public, max-age=31536000, immutable" if immutable else "no-cache",
        })
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        try:
            actual = hashlib.sha256()
            for block in response["Body"].iter_chunks(chunk_size=1024 * 1024):
                actual.update(block)
            if actual.hexdigest() != digest:
                raise ValueError(f"R2 上传后哈希不符: {key}")
        finally:
            response["Body"].close()

    def publish(self, output, manifest):
        output = Path(output)
        version = manifest["version"]
        # 同时复用内容寻址对象，避免每个版本重复上传全部图标。
        def upload(entry):
            self.verified_upload(f"v1/objects/{entry['sha256']}", output / "payload" / entry["path"])

        entries = list({entry["sha256"]: entry for entry in manifest["files"]}.values())
        total = len(entries)
        with ThreadPoolExecutor(max_workers=8) as pool:
            for count, _ in enumerate(pool.map(upload, entries), 1):
                if count % 100 == 0 or count == total:
                    print(f"R2 对象上传与校验：{count}/{total}", flush=True)
        print("全部独立文件已就绪，开始发布整包和清单", flush=True)
        self.verified_upload(f"v1/releases/{version}/full.zip", output / "full.zip")
        self.verified_upload(f"v1/releases/{version}/manifest.json", output / "manifest.json")
        self.activate(output, manifest)
        self.prune(version)

    def activate(self, output, manifest):
        pointer = validate_pointer(json.loads((output / "latest.json").read_bytes()))
        release = os.environ["RESOURCE_VERSION"]
        current = self.latest_pointer() or {}
        if release_number(release) <= release_number(current.get("release_version", "v0.0.0")):
            raise ValueError("发布版本未递增，请新建工作流运行；仅补发时使用 sync_mirror")
        pointer["release_version"] = release
        atomic_json(output / "latest.json", pointer)
        self.verified_upload("v1/latest.json", output / "latest.json", immutable=False)

    def restore(self, version, output, *, sync=False, prepare=False):
        """补发复用当前版本；回退与旧版初始化在完整校验后切换发布指针。"""
        if not re.fullmatch("[0-9a-f]{64}", version):
            raise ValueError("无效的资源版本")
        prefix = f"v1/releases/{version}"
        output.mkdir(parents=True, exist_ok=True)
        path = output / "manifest.json"
        self.client.download_file(self.bucket, f"{prefix}/manifest.json", str(path))
        manifest = validate_manifest(json.loads(path.read_bytes()))
        if manifest["version"] != version:
            raise ValueError("回退清单版本不一致")
        pointer = {"protocol": PROTOCOL, "version": version, "manifest_size": path.stat().st_size, "manifest_sha256": file_hash(path)}
        current = self.latest_pointer() or {}
        if sync and any(current.get(key) != value for key, value in pointer.items()):
            raise ValueError("当前发布指针与资源清单不一致")
        bundle = output / "full.zip"
        self.client.download_file(self.bucket, f"{prefix}/full.zip", str(bundle))
        if bundle.stat().st_size != manifest["bundle"]["size"] or file_hash(bundle) != manifest["bundle"]["sha256"]:
            raise ValueError("历史资源包大小或 SHA256 不符")
        if sync and current.get("release_version"):
            mirror_output(current["release_version"], manifest)
            return
        atomic_json(output / "latest.json", pointer)
        if not prepare:
            self.activate_history(output, manifest)
        mirror_output(os.environ["RESOURCE_VERSION"], manifest)

    def activate_history(self, output, manifest):
        for row in manifest["files"]:
            self.client.head_object(Bucket=self.bucket, Key=f"v1/objects/{row['sha256']}")
        self.activate(output, manifest)

    def publish_prepared(self, output, *, history):
        manifest = validate_manifest(json.loads((output / "manifest.json").read_bytes()))
        pointer = validate_pointer(json.loads((output / "latest.json").read_bytes()))
        if (pointer["manifest_size"] != (output / "manifest.json").stat().st_size
                or pointer["manifest_sha256"] != file_hash(output / "manifest.json") or pointer["version"] != manifest["version"]):
            raise ValueError("发布指针与构建清单不一致")
        current = self.latest_pointer() or {}
        release = os.environ["RESOURCE_VERSION"]
        if current.get("release_version") == release and current["version"] == manifest["version"]:
            print("R2 已发布该版本，跳过重复写入")
            if not history:
                self.prune(manifest["version"])
            return
        if release_number(release) <= release_number(current.get("release_version", "v0.0.0")):
            raise ValueError("不能重试过期的 R2 发布")
        if history:
            self.activate_history(output, manifest)
            return
        bundle = output / "full.zip"
        if file_hash(bundle) != manifest["bundle"]["sha256"]:
            raise ValueError("构建整包 SHA256 不符")
        ResourceUpdater(output).unpack(bundle, output / "payload", manifest)
        self.publish(output, manifest)

    def prune(self, current):
        objects = []
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix="v1/"):
            objects.extend(page.get("Contents", []))
        releases = sorted((row for row in objects if row["Key"].startswith("v1/releases/") and row["Key"].endswith("/manifest.json")),
                          key=lambda row: row["LastModified"], reverse=True)
        kept = {f"v1/releases/{current}/manifest.json", *(row["Key"] for row in releases[:14])}
        if len(kept) > 14:
            kept.remove(next(row["Key"] for row in reversed(releases) if row["Key"] in kept and f"/{current}/" not in row["Key"]))
        versions, hashes = set(), set()
        for key in kept:
            manifest = validate_manifest(self.get_json(key))
            versions.add(manifest["version"])
            hashes.update(row["sha256"] for row in manifest["files"])
        stale = [row["Key"] for row in objects if (
            row["Key"].startswith("v1/releases/") and row["Key"].split("/")[2] not in versions
            or row["Key"].startswith("v1/objects/") and row["Key"].split("/")[-1] not in hashes)]
        for start in range(0, len(stale), 1000):
            self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": [{"Key": key} for key in stale[start:start + 1000]]})


def release_number(value):
    if not isinstance(value, str) or not re.fullmatch(r"v[0-9]+[.][0-9]+[.][0-9]+", value):
        raise ValueError("无效的发布版本")
    return tuple(map(int, value[1:].split(".")))


def mirror_output(release, manifest):
    release_number(release)
    print(f"准备同步 Mirror 酱：{release}，内容版本 {manifest['version']}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            print(f"release={release}", file=stream)
            print(f"digest={manifest['bundle']['sha256']}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--game-source", type=Path, help="固定提交的 gakumasu-diff 检出目录")
    parser.add_argument("--translation-source", type=Path, help="固定提交的 GakumasTranslationData 检出目录")
    parser.add_argument("--databases-only", action="store_true", help="生成安装包内置数据库及校验清单")
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true")
    mode.add_argument("--prepare", action="store_true", help="准备双渠道共用产物，不写入 R2")
    mode.add_argument("--publish-prepared", choices=("history", "build"), help="发布已准备的产物到 R2")
    parser.add_argument("--rollback", help="将最新版指针回退到保留版本")
    parser.add_argument("--sync-mirror", action="store_true", help="按当前 R2 发布指针补发整包")
    args = parser.parse_args()
    if args.publish_prepared:
        Publisher().publish_prepared(args.output, history=args.publish_prepared == "history")
        return
    publishing = args.publish or args.prepare
    if args.sync_mirror and (not publishing or args.rollback or args.source or args.databases_only):
        parser.error("补发需要 --publish 或 --prepare")
    if bool(args.game_source) != bool(args.translation_source):
        parser.error("--game-source 和 --translation-source 必须同时指定")
    if args.databases_only and (publishing or args.rollback):
        parser.error("--databases-only 用于客户端打包，不能用于发布或回退")
    if args.rollback or args.sync_mirror:
        if not publishing:
            parser.error("--rollback 需要 --publish 或 --prepare")
        publisher = Publisher()
        latest = publisher.latest_pointer() if args.sync_mirror else None
        if args.sync_mirror and latest is None:
            parser.error("R2 尚无可补发的资源版本")
        version = args.rollback or latest["version"]
        publisher.restore(version, args.output, sync=args.sync_mirror, prepare=args.prepare)
        return
    if not args.source:
        parser.error("构建需要 --source")
    previous = None
    if publishing:
        from botocore.exceptions import ClientError, BotoCoreError

        # 普通构建只用 R2 判断是否需要跳过，读取失败仍可独立分发整包。
        try:
            publisher = Publisher()
            latest = publisher.latest_pointer()
            if latest:
                candidate = validate_manifest(publisher.get_json(f"v1/releases/{latest['version']}/manifest.json"))
                if candidate["version"] != latest["version"]:
                    raise ValueError("R2 版本与旧清单不一致")
                previous = candidate
        except (BotoCoreError, ClientError, OSError, ValueError, KeyError) as error:
            if not args.prepare:
                raise
            print(f"::warning::无法读取 R2 旧清单（{type(error).__name__}），继续完整构建")
    manifest = build(args.source, args.output, previous, game_source=args.game_source, translation_source=args.translation_source,
                     databases_only=args.databases_only)
    if manifest and publishing:
        if previous and previous["version"] == manifest["version"]:
            print("资源内容未变化，跳过发布；如需同步请使用 sync_mirror")
            return
        if args.publish:
            publisher.publish(args.output, manifest)
        mirror_output(os.environ["RESOURCE_VERSION"], manifest)


if __name__ == "__main__":
    main()
