"""用固定提交的 GKMSUINet 推理文件和九张 master 表生成客户端模型和配套数据。"""

import sys
import json
import shutil
import hashlib
import argparse
import tempfile
import subprocess
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from produce.onnx_runtime import MODEL, MASTER_REV, POLICY_REV, POLICY_DATA, policy_assets

POLICY_FILES = {
    "LICENSE": "986d646e8e3ecac94850d86191513e9fdb3c88bc1ddff38b610c938b6f008b80",
    "examples/obs.v2.json": "833570df1fa074ca1f85c1c147ccbd4dc8484f4026a8e44ad04b9047481c6b41",
    "gkms_uinet/__init__.py": "3900d8a9943fb31af0d6c67936132bd5cef296d8956ccb3fcbb6878eb52801c4",
    "gkms_uinet/customize.py": "88d4cc3d5e53dab5b4e880b1e665656951f7358d512bb76f10135d11e0e009cd",
    "gkms_uinet/data/arch.json": "fd4be0b0f60b4c873d889094864e00e7e2043fbfee5b47b7a4c4cd089d0197e2",
    "gkms_uinet/data/enums.json": "2e4d9916d558cacc649e56fd5113f54a3bbcb3a0b3c80e11d975c6460014c44e",
    "gkms_uinet/data/vocab.v2.json": "23d590a07b8f36b0bc8f0b54733415fcce16406a80109bd0e1f351166b0784e6",
    "gkms_uinet/encode.py": "55d03133d7c4d5fa85518381ca429274d1d9428ce57ac0d9af491684aadfd595",
    "gkms_uinet/encode2.py": "6957f104feeaf050e45031aabcc8f6125d67aee11ce9dbc0939ae69b92140d03",
    "gkms_uinet/feat.py": "1bbd4dea95b8fce05826eec04e6d716d537cfa5282b1ba3e1236290b3de34b9d",
    "gkms_uinet/feat2.py": "13568ba852b212d7da0cbac91c72405b96e5fd436e4b459addcf4e3d8e7659ae",
    "gkms_uinet/master.py": "4620292257b5232536502e0e9d6db146b2744da457fbd5c3ca17fa17a4f894fe",
    "gkms_uinet/obs.py": "0189bde812b8159bc2bc9ed036c28e5b10e43cf1fe0ae6911f67b3a4680ccf7c",
    "gkms_uinet/policy.py": "63c56922e3262a0f9fede1a2af4603543d1689d1b473f0b47371ad77a1c9ce63",
    "model/gkms_uinet.onnx": "5895807a112ca6eec82bbe2dd252a27b140add528e1f33db841eef7c92057824"
}
TABLES = {
    "ProduceCard": "efaee4152d7b4d4539db6b8b78fbdc9dedbd95af38f5cd31b51fbeadfc062b9d",
    "ProduceCardCustomize": "a8196a9b074197d77d6ec02f61f465592ff714660129a1da3e11a66f83ebb206",
    "ProduceCardGrowEffect": "ee0e4a9849178664f48d661f321626089dbc1926c7396ad40d60b86a3bbbbdf0",
    "ProduceCardSearch": "f780124a0a6aa04ce1c601a80ddae4b5d35a8deecfa0a8af055e7186a62dae95",
    "ProduceExamEffect": "6a6d1538d1483f22d52c832402ab86253a5ee844674576239c52d9c24acc751c",
    "ProduceExamTrigger": "37d972fe5d63d17e8339921324c51fc42d98772fb4e55c27923ba6373ca50f31",
    "ProduceExamStatusEnchant": "131f67a3953894a70bd3a14c75850d54848c5d6479b7cef4ff8b8f64fd864fef",
    "ProduceDrink": "61f3cb7f6e41e629411e8616301507ca8cdbbe79a5d19392d7b096e8d952b614",
    "ProduceDrinkEffect": "3622a995792bc4e182093c7fe3c58a26137ab38d5ef82bac20c2fb8850d6e589",
}


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def build(source, output):
    with tempfile.TemporaryDirectory() as temp:
        stage = Path(temp)
        for name, expected in POLICY_FILES.items():
            path = source / name
            if sha256(path) != expected:
                raise ValueError(f"{name} SHA-256 不符")
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
        sys.path.insert(0, str(stage))
        from gkms_uinet.master import _plain

        tables = stage / "master"
        tables.mkdir()
        for name, expected in TABLES.items():
            path = source / (name + ".yaml")
            if sha256(path) != expected:
                raise ValueError(f"{path.name} SHA-256 不符")
            with path.open(encoding="utf-8") as src, (tables / (name + ".jsonl")).open("w", encoding="utf-8", newline="\n") as dst:
                lines = []
                for line in src:
                    if line.startswith("- ") and lines:
                        write_row(dst, lines, _plain)
                        lines.clear()
                    lines.append(line)
                if lines:
                    write_row(dst, lines, _plain)
        sources = {"policy": "https://github.com/yuzeis/GKMSUINet/tree/" + POLICY_REV,
                   "master": "https://github.com/vertesan/gakumasu-diff/tree/" + MASTER_REV, "master_tables_sha256": TABLES}
        (stage / "sources.json").write_bytes(json.dumps(sources, indent=2).encode())
        files = {}
        for path in stage.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                name = path.relative_to(stage).as_posix()
                files[name] = sha256(path)
                dest = output / MODEL if name == "model/gkms_uinet.onnx" else output / POLICY_DATA / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
        (output / POLICY_DATA / "files.json").write_bytes(json.dumps(files, sort_keys=True, indent=2).encode())
        print(f"已校验 {len(list(policy_assets(output)))} 个推理资源文件")


def write_row(dst, lines, normalize):
    import yaml

    row = yaml.load("".join(lines), Loader=yaml.CSafeLoader)[0]
    dst.write(json.dumps({"decoded": normalize(row)}, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="按上游路径保存的推理文件和九张 master YAML 所在目录")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parents[1] / "assets")
    parser.add_argument("--ensure", action="store_true", help="复用已通过校验的本地构建产物")
    args = parser.parse_args()
    if args.ensure:
        try:
            list(policy_assets(args.output))
        except ValueError:
            pass
        else:
            sys.exit(0)
    if args.source:
        build(args.source, args.output)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            urls = {name: f"https://raw.githubusercontent.com/yuzeis/GKMSUINet/{POLICY_REV}/{name}" for name in POLICY_FILES}
            for table in TABLES:
                urls[f"{table}.yaml"] = f"https://raw.githubusercontent.com/vertesan/gakumasu-diff/{MASTER_REV}/{table}.yaml"
            for name, url in urls.items():
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["curl", "--fail", "--location", "--retry", "3", "--output", str(source / name), url], check=True)
            build(source, args.output)
