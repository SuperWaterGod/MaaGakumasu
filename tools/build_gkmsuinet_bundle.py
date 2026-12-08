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
from produce.onnx_runtime import MODEL, VERSION, MASTER_REV, POLICY_REV, POLICY_DATA, NATIVE_EXAMS, POLICY_MODEL, policy_assets

POLICY_FILES = VERSION["policy_files"]
TABLES = VERSION["master_tables_sha256"]
CRITERIA_TABLES = VERSION["criteria_tables_sha256"]
EXAM_RULES_TABLE = VERSION["exam_rules"]["table"]
EXAM_RULES_SHA256 = VERSION["exam_rules"]["sha256"]
CARD_STATUS_TABLE = VERSION["card_status"]["table"]
CARD_STATUS_SHA256 = VERSION["card_status"]["sha256"]


def build_exam_rules(source, stage):
    """按原生试镜效果组保存回合条件、优先级和 master 效果引用。"""
    import yaml
    from gkms_uinet.master import _plain

    path = source / (EXAM_RULES_TABLE + ".yaml")
    if sha256(path) != EXAM_RULES_SHA256:
        raise ValueError(f"{path.name} SHA-256 不符")
    effects = {json.loads(line)["decoded"]["id"] for line in (stage / "master/ProduceExamEffect.jsonl").read_text(encoding="utf8").splitlines()}
    result = {}
    fields = ("priority", "startTurn", "fieldStatusType", "fieldStatusValue",
              "fieldStatusCheckType", "fieldStatusProduceCardSearchId", "produceExamEffectId")
    prefixes = tuple(f"p_exam_gimmick-produce_{native}-" for native in set(NATIVE_EXAMS.values()))
    for raw in yaml.load(path.read_bytes(), Loader=yaml.CSafeLoader):
        row = _plain(raw)
        if not row["id"].startswith(prefixes):
            continue
        if row["produceExamEffectId"] not in effects:
            raise ValueError(f"阶段效果缺少 master 引用：{row['produceExamEffectId']}")
        result.setdefault(row["id"], []).append({key: row[key] for key in fields if key in row})
    for rules in result.values():
        rules.sort(key=lambda rule: (rule["startTurn"], rule["priority"]))
        if len({(rule["startTurn"], rule["priority"]) for rule in rules}) != len(rules):
            raise ValueError("试镜规则的时点与优先级不唯一")
    (stage / "exam_rules.json").write_bytes(json.dumps(result, sort_keys=True, separators=(",", ":")).encode())


def build_card_growth_triggers(source, stage):
    """保留实际卡牌触发绑定，用于核对日志中合并显示的成长。"""
    import yaml

    path = source / (CARD_STATUS_TABLE + ".yaml")
    if sha256(path) != CARD_STATUS_SHA256:
        raise ValueError(f"{path.name} SHA-256 不符")
    rows = yaml.load(path.read_bytes(), Loader=yaml.CSafeLoader)
    result = {row["id"]: [row["produceExamTriggerId"], row["produceCardGrowEffectIds"]] for row in rows
              if row.get("produceExamTriggerId") and row.get("produceCardGrowEffectIds")}
    (stage / "card_growth_triggers.json").write_bytes(json.dumps(result, sort_keys=True, separators=(",", ":")).encode())


def build_criteria(source, stage):
    """按原生剧本、偶像审查组、试镜阶段与实际档位提取三属性基准。"""
    import yaml

    tables = {}
    for name, expected in CRITERIA_TABLES.items():
        path = source / (name + ".yaml")
        if sha256(path) != expected:
            raise ValueError(f"{path.name} SHA-256 不符")
        tables[name] = yaml.load(path.read_bytes(), Loader=yaml.CSafeLoader)
    configs = {r["id"]: [r[k] for k in ("vocal", "dance", "visual")] for r in tables["ProduceExamBattleConfig"]}
    criteria = {}
    for row in tables["ProduceStepAuditionDifficulty"]:
        key = "/".join((row["id"], row["produceId"], row["stepType"], str(row["number"])))
        value = configs[row["produceExamBattleConfigId"]]
        if criteria.setdefault(key, value) != value:
            raise ValueError(f"试镜基准不唯一：{key}")
    (stage / "exam_criteria.json").write_bytes(json.dumps(criteria, sort_keys=True, separators=(",", ":")).encode())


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
        build_criteria(source, stage)
        build_card_growth_triggers(source, stage)
        build_exam_rules(source, stage)
        sources = {"policy": "https://github.com/yuzeis/GKMSUINet/tree/" + POLICY_REV,
                   "master": "https://github.com/vertesan/gakumasu-diff/tree/" + MASTER_REV, "master_tables_sha256": TABLES, "criteria_tables_sha256": CRITERIA_TABLES,
                   "card_status_sha256": {CARD_STATUS_TABLE: CARD_STATUS_SHA256},
                   "exam_rules_sha256": {EXAM_RULES_TABLE: EXAM_RULES_SHA256}}
        (stage / "sources.json").write_bytes(json.dumps(sources, indent=2).encode())
        files = {}
        for path in stage.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                name = path.relative_to(stage).as_posix()
                files[name] = sha256(path)
        manifest = json.dumps(files, sort_keys=True, indent=2).encode()
        digest = hashlib.sha256(manifest).hexdigest()
        if digest != VERSION["manifest_sha256"]:
            raise ValueError(f"生成清单 SHA-256 不符：{digest}")
        for name in files:
            dest = output / MODEL if name == POLICY_MODEL else output / POLICY_DATA / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(stage / name, dest)
        (output / POLICY_DATA / "files.json").write_bytes(manifest)
        print(f"已校验 {len(list(policy_assets(output)))} 个推理资源文件")


def write_row(dst, lines, normalize):
    import yaml

    row = yaml.load("".join(lines), Loader=yaml.CSafeLoader)[0]
    dst.write(json.dumps({"decoded": normalize(row)}, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="按上游路径保存的推理文件和九张模型表、两张审查基准表、卡牌成长触发表及试镜规则表 YAML 所在目录")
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
            for table in (*TABLES, *CRITERIA_TABLES, CARD_STATUS_TABLE, EXAM_RULES_TABLE):
                urls[f"{table}.yaml"] = f"https://raw.githubusercontent.com/vertesan/gakumasu-diff/{MASTER_REV}/{table}.yaml"
            for name, url in urls.items():
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(["curl", "--fail", "--location", "--retry", "3", "--output", str(source / name), url], check=True)
            build(source, args.output)
