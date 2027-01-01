import os
import sys
import json
import shutil
from pathlib import Path

script_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(script_dir)

working_dir = Path(__file__).parent.parent
sys.path.insert(0, str(working_dir / "agent"))

from produce.resources import (
    DATABASES,
    STATE_NAME,
    BATTLE_RULES_NAME,
    REWARD_RULES_NAME,
    files_valid,
    validate_catalogs,
    validate_manifest,
)
from produce.cli_native import check_assets
from produce.onnx_runtime import POLICY_DATA, policy_assets

install_path = working_dir / Path("install")
external_onnx = os.getenv("ONNX_EXTERNAL") == "true"
version = len(sys.argv) > 1 and sys.argv[1] or "v0.0.1"
platform_tag = len(sys.argv) > 2 and sys.argv[2] or ""
maafw_version = len(sys.argv) > 3 and sys.argv[3] or None


def install_deps(platform: str):
    """安装 MaaFramework 依赖到对应架构路径

    Args:
        platform: 平台标签，如 win-x64, linux-arm64, osx-arm64
    """
    if not platform:
        raise ValueError("platform_tag is required")

    print(f"Installing MaaFramework dependencies for platform: {platform}")

    # 完整复制目标平台的 SDK，覆盖 MFA 自带的同名库。
    sdk = working_dir / "deps" / "bin"
    native = install_path / "runtimes" / platform / "native"
    shutil.copytree(sdk, native, dirs_exist_ok=True)

    # 复制 MaaAgentBinary
    shutil.copytree(
        working_dir / "deps" / "share" / "MaaAgentBinary",
        install_path / "MaaAgentBinary",
        dirs_exist_ok=True,
    )

    print(f"MaaFramework dependencies installed to runtimes/{platform}/native")


def install_resource():
    shutil.copytree(
        working_dir / "assets" / "resource",
        install_path / "resource",
        ignore=shutil.ignore_patterns("gkms_uinet*.onnx") if external_onnx else None,
        dirs_exist_ok=True,
    )
    shutil.copytree(
        working_dir / "assets" / "tasks",
        install_path / "tasks",
        dirs_exist_ok=True,
    )
    shutil.copy2(
        working_dir / "assets" / "interface.json",
        install_path,
    )

    # Copy lang folder for MFAAvalonia i18n support
    lang_src = working_dir / "assets" / "lang"
    if lang_src.exists():
        shutil.copytree(
            lang_src,
            install_path / "lang",
            dirs_exist_ok=True,
        )
        print("Copied lang folder for i18n support")

    # 配置直接随包发布；初始数据库独立存放，首次启动后交给更新服务维护。
    data_src = working_dir / "assets" / "data"
    data_dst = install_path / "data"
    data_dst.mkdir(parents=True, exist_ok=True)
    for name in ("idols_cards.json", "battle_buff_templates.json", REWARD_RULES_NAME, BATTLE_RULES_NAME):
        shutil.copy2(data_src / name, data_dst / name)
    if not external_onnx:
        for _, path in policy_assets(working_dir / "assets"):
            dest = install_path / path.relative_to(working_dir / "assets")
            if path.is_relative_to(data_src):
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
        shutil.copy2(working_dir / "assets" / POLICY_DATA / "files.json", install_path / POLICY_DATA / "files.json")
        # 只复制 CLI 清单内的源码、绑定、当前平台动态库和考试表，验收安装目录里的实际文件。
        cli = data_src / "gkms-cli"
        check_assets(cli)
        for name in (*json.loads((cli / "manifest.json").read_bytes())["files"], "manifest.json"):
            dest = data_dst / "gkms-cli" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cli / name, dest)
        check_assets(data_dst / "gkms-cli")
        list(policy_assets(install_path))
    bundled = data_src / "bundled"
    manifest = validate_manifest(json.loads((bundled / STATE_NAME).read_text(encoding="utf-8")))
    if {entry["path"] for entry in manifest["files"]} != DATABASES or not files_valid(bundled, manifest):
        raise ValueError("内置数据库不完整，请先通过 build_produce_resources.py --databases-only 生成")
    validate_catalogs(bundled)
    bundled_dst = data_dst / "bundled"
    bundled_dst.mkdir(parents=True, exist_ok=True)
    for name in (*sorted(DATABASES), STATE_NAME):
        shutil.copy2(bundled / name, bundled_dst / name)
    print("Copied bundled configurations and initial databases")

    with open(install_path / "interface.json", "r", encoding="utf-8") as f:
        interface = json.load(f)

    interface["version"] = version

    with open(install_path / "interface.json", "w", encoding="utf-8") as f:
        json.dump(interface, f, ensure_ascii=False, indent=4)


def install_chores(maafw_version=None):
    for file in ["README.md", "LICENSE", "logo.ico"]:
        shutil.copy2(
            working_dir / file,
            install_path,
        )

    if maafw_version:
        # 发布构建时固定 maafw 版本，使其与打包的 MaaFramework natives 严格一致
        with open(working_dir / "requirements.txt", encoding="utf-8") as src, open(
            install_path / "requirements.txt", "w", encoding="utf-8", newline="\n"
        ) as dst:
            for line in src:
                stripped = line.strip()
                if stripped == "maafw" or stripped.startswith("maafw=="):
                    dst.write(f"maafw=={maafw_version}\n")
                else:
                    dst.write(line)
    else:
        shutil.copy2(
            working_dir / "requirements.txt",
            install_path,
        )
    shutil.copytree(
        working_dir / "docs",
        install_path / "docs",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("*.yaml"),
    )

    # 复制默认配置模板，MFAAvalonia 首次启动时会自动将其转换为 config.json
    config_dir = install_path / "config"
    config_dir.mkdir(exist_ok=True)
    shutil.copy2(
        working_dir / "config.template.json",
        config_dir / "config.template.json",
    )


def install_agent():
    shutil.copytree(
        working_dir / "agent",
        install_path / "agent",
        ignore=shutil.ignore_patterns("onnx_public_key.txt", "__pycache__"),
        dirs_exist_ok=True,
    )

    with open(install_path / "interface.json", "r", encoding="utf-8") as f:
        interface = json.load(f)

    if external_onnx:
        key = os.environ["ONNX_PUBLIC_KEY"].strip()
        if len(bytes.fromhex(key)) != 32:
            raise ValueError("ONNX 验签公钥长度无效")
        (install_path / "agent/produce/onnx_public_key.txt").write_text(key, encoding="ascii")
        with (install_path / "requirements.txt").open("a", encoding="utf-8") as requirements:
            requirements.write("\ncryptography>=44\n")
    # 跨平台打包时按客户端目标选择解释器。
    executables = {"win": r"./python/python.exe", "osx": "./python/bin/python3", "linux": "python3"}
    interface["agent"]["child_exec"] = executables[platform_tag.split("-", 1)[0]]

    interface["agent"]["child_args"] = ["-u", r"./agent/main.py"]

    with open(install_path / "interface.json", "w", encoding="utf-8") as f:
        json.dump(interface, f, ensure_ascii=False, indent=4)


if __name__ == "__main__":
    install_deps(platform_tag)
    install_resource()
    install_chores(maafw_version)
    install_agent()

    print(f"Install to {install_path} successfully.")
