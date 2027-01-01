"""构建与 ONNX 试镜配套的 GakumasCLI 观测核心、绑定和 master。"""

import sys
import json
import shutil
import hashlib
import tarfile
import argparse
import tempfile
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = json.loads((ROOT / "agent/produce/onnx_version.json").read_bytes())
TABLES = """
ExamSetting IdolCard MemoryAbility ProduceCard ProduceCardCustomize
ProduceCardGrowEffect ProduceCardPool ProduceCardRandomPool ProduceCardSearch ProduceCardStatusEnchant
ProduceDrink ProduceDrinkEffect ProduceEffect ProduceExamBattleConfig ProduceExamBattleNpcGroup
ProduceExamBattleScoreConfig ProduceExamEffect ProduceExamGimmickEffectGroup ProduceExamStatusEnchant ProduceExamTrigger
ProduceItem ProduceItemEffect ProduceSkill ProduceStepAuditionDifficulty ProduceStepLesson
ProduceStepLessonLevel ProduceTrigger Setting SupportCard
""".split()
PATCH = Path(__file__).with_name("gakumas_observed.patch")


def extract(temp, name, url, expected, source):
    path = (source or temp) / f"{name}.tar.gz"
    if not source:
        subprocess.run(["curl", "-fsSL", "--retry", "3", "--retry-all-errors", "-o", str(path), url], check=True)
    with path.open("rb") as fp:
        if hashlib.file_digest(fp, "sha256").hexdigest() != expected:
            raise ValueError(f"{name} 归档摘要不符")
    dest = temp / name
    with tarfile.open(path) as archive:
        archive.extractall(dest, filter="data")
    root, = dest.iterdir()
    return root


def build_data(output, source):
    with tempfile.TemporaryDirectory() as tmp:
        temp = Path(tmp)
        base = "https://codeload.github.com/"
        wheel = extract(temp, "wheel", base + "yuzeis/GKMSMainWheel/tar.gz/" + VERSION["cli_revision"],
                        VERSION["cli_archive_sha256"], source)
        data = extract(temp, "data", base + "vertesan/gakumasu-diff/tar.gz/" + VERSION["cli_master"],
                       VERSION["cli_master_sha256"], source)
        sys.path.insert(0, str(wheel))
        from GakumasCLI.tools.master_bootstrap import build, load_schema

        schema = load_schema()
        schema["tables"] = {key: schema["tables"][key] for key in TABLES}
        _, counts = build(data, output / "tables", schema)
        if set(counts) != set(TABLES) or not all(counts.values()):
            raise ValueError("考试 master 不完整")
        shutil.copytree(wheel / "GakumasCLI", output / "GakumasCLI", dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(wheel / "GKMSUINet/uinet/uiobs.py", output / "uiobs.py")
        shutil.copyfile(wheel / "LICENSE", output / "LICENSE")
        shutil.copyfile(PATCH, output / PATCH.name)
        shutil.copyfile(__file__, output / Path(__file__).name)
        shutil.copyfile(ROOT / "agent/produce/onnx_version.json", output / "onnx_version.json")


def build_native(output, target, compiler):
    # 每个平台在独立目录应用补丁，保留原版源码、补丁与构建说明。
    with tempfile.TemporaryDirectory() as tmp:
        native = Path(tmp)
        for f in (output / "GakumasCLI/native").iterdir():
            if f.suffix in (".h", ".cpp"):
                shutil.copyfile(f, native / f.name)
        # Windows 检出可能自动转为 CRLF，上游归档中的原生源码始终为 LF。
        patch = PATCH.read_bytes().replace(b"\r\n", b"\n")
        if patch != (output / PATCH.name).read_bytes().replace(b"\r\n", b"\n"):
            raise ValueError("原生补丁与公共构建产物不匹配")
        subprocess.run(["git", "apply", "--whitespace=error", "-"], input=patch, cwd=native, check=True)
        ext = "dll" if "windows" in target else "dylib" if "macos" in target else "so"
        lib = output / f"observed.{ext}"
        if target == "aarch64-windows-msvc":
            # 由 ARM64 开发者命令行提供编译器，链接时拒绝其他架构的目标文件。
            cmd = ["cl.exe", "/nologo", "/utf-8", "/std:c++17", "/EHsc", "/O2", "/fp:precise", "/MT", "/LD",
                   "api.cpp", "/link", "/MACHINE:ARM64", f"/OUT:{lib.name}"]
        else:
            zig = [compiler] if compiler else [sys.executable, "-m", "ziglang"]
            cmd = [*zig, "c++", "-target", target, "-std=c++17", "-O2", "-ffp-contract=off", "-shared", "api.cpp", "-o", str(native / lib.name)]
        subprocess.run(cmd, cwd=native, check=True)
        shutil.copyfile(native / lib.name, lib)
    files = {}
    roots = {"GakumasCLI", "tables", lib.name, "LICENSE", "uiobs.py", PATCH.name, Path(__file__).name, "onnx_version.json"}
    for path in sorted(output.rglob("*")):
        if path.relative_to(output).parts[0] not in roots:
            continue
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            with path.open("rb") as fp:
                files[path.relative_to(output).as_posix()] = hashlib.file_digest(fp, "sha256").hexdigest()
    info = {"revision": VERSION["cli_revision"], "master": VERSION["cli_master"], "target": target, "library": lib.name, "files": files}
    (output / "manifest.json").write_text(json.dumps(info, indent=2), encoding="utf8")
    print(f"GakumasCLI {target} 观测核心构建完成，共 {len(files)} 个文件")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "assets")
    parser.add_argument("--source", type=Path, help="离线归档目录，包含 wheel.tar.gz 和 data.tar.gz")
    parser.add_argument("--target", help="Zig 目标三元组，或在 MSVC ARM64 开发者命令行使用 aarch64-windows-msvc")
    parser.add_argument("--zig", help="使用指定的 Zig 0.13.0 可执行文件")
    parser.add_argument("--native-only", action="store_true")
    args = parser.parse_args()
    dest = args.output.resolve() / "data/gkms-cli"
    if not args.native_only:
        build_data(dest, args.source)
    elif not args.target:
        parser.error("--native-only 需要 --target")
    if args.target:
        build_native(dest, args.target, args.zig)
