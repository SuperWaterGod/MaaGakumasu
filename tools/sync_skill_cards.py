"""同步固定版本的学马数据技能卡快照，供离线身份匹配使用。"""

import io
import re
import csv
import json
import hashlib
import argparse
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from datetime import datetime, timezone
from collections import defaultdict

REPOSITORY = "https://github.com/gakumas-tools/gakumas-tools"
GAME_TABLES = ("ProduceCard.yaml", "ProduceExamStatusEnchant.yaml")
GAINS = {
    "block": "genki", "card_play_aggressive": "motivation", "lesson": "score", "review": "goodImpressionTurns",
    "lesson_buff": "concentration", "full_power_point": "fullPowerCharge", "parameter_buff": "goodConditionTurns",
    "stamina_recover_fix": "fixedStamina",
}


def read_effect_rows(path):
    """跳过展示文案，保留所有机制字段，以便逐项比较同一游戏 ID 的强化前后差异。"""
    import yaml

    source = path.read_text(encoding="utf-8-sig")
    source = re.sub(r"(?ms)^  produceDescriptions:.*?(?=^  \w+:|^- id:|\Z)", "", source)
    rows = yaml.load(source, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"游戏效果表为空: {path}")
    return rows


def effect_change(before, after, enchants):
    """仅转换已知、同类型的数值变化。持续效果还需核对触发条件。"""
    enchant = "e_effect-exam_status_enchant-inf-"
    if before.startswith(enchant) and after.startswith(enchant):
        left = enchants.get(before[len(enchant):])
        right = enchants.get(after[len(enchant):])
        if not left or not right or left["produceExamTriggerId"] != right["produceExamTriggerId"]:
            return None
        if len(left["produceExamEffectIds"]) != 1 or len(right["produceExamEffectIds"]) != 1:
            return None
        before, after = left["produceExamEffectIds"][0], right["produceExamEffectIds"][0]

    pattern = r"(e_effect-exam_effect_timer-0001-01-)?e_effect-exam_([a-z_]+)-(\d+)(-01)?"
    old, new = re.fullmatch(pattern, before), re.fullmatch(pattern, after)
    if not old or not new or any(old[i] != new[i] for i in (1, 2, 4)):
        return None
    kind = old[2]
    if kind in ("lesson_depend_block", "lesson_depend_exam_review") and old[4]:
        field = "genki" if kind == "lesson_depend_block" else "goodImpressionTurns"
        return tuple(f"score+={field}*{int(m[3]) / 1000:g}" for m in (old, new))
    if kind in GAINS and bool(old[4]) == (kind == "lesson"):
        return tuple(f"{GAINS[kind]}+={int(m[3])}" for m in (old, new))
    return None


def upgrade_face(card, base, variant, enchants):
    """从一阶强化牌面推导额外强化。条件、移出位置或无法解释的效果变化一律不猜。"""
    allowed = {"upgradeCount", "name", "evaluation", "stamina", "forceStamina", "playEffects"}
    if any(base.get(key) != variant.get(key) for key in (base.keys() | variant.keys()) - allowed):
        return None
    cost = card["cost"]
    for field, operand in (("stamina", "cost"), ("forceStamina", "stamina")):
        if base[field] != variant[field]:
            if cost != f"{operand}-={base[field]}" or type(variant[field]) is not int or variant[field] < 0:
                return None
            cost = f"{operand}-={variant[field]}"
    if len(base["playEffects"]) != len(variant["playEffects"]):
        return None
    actions = card["actions"]
    changes = {}
    for left, right in zip(base["playEffects"], variant["playEffects"]):
        if left == right:
            continue
        if {**left, "produceExamEffectId": right["produceExamEffectId"]} != right:
            return None
        change = effect_change(left["produceExamEffectId"], right["produceExamEffectId"], enchants)
        if not change or change[0] in changes:
            return None
        changes[change[0]] = change[1]
    # 只替换完整且唯一的语句，避免把 +1 替换进 +10，或把新值再次作为旧值替换。
    parts = re.split(r"([;{}\s]+)", actions)
    if any(parts.count(key) != 1 for key in changes):
        return None
    return {"cost": cost, "actions": "".join(changes.get(part, part) for part in parts)}


def add_upgrades(database, game_source):
    """把核实过的费用与动作写入对应强化卡。缺少汉化时仍可按唯一日文原名关联。"""
    paths = [Path(game_source) / name for name in GAME_TABLES]
    levels = defaultdict(dict)
    names = defaultdict(set)
    for row in read_effect_rows(paths[0]):
        key, level = row["id"], row["upgradeCount"]
        if level in levels[key]:
            raise ValueError(f"游戏技能卡主键重复: {key} / {level}")
        levels[key][level] = row
        names[row["name"], level].add(key)
    enchants = {row["id"]: row for row in read_effect_rows(paths[1])}
    count = 0
    for card in database["cards"]:
        card.pop("extra_upgrades", None)
        level = int(bool(card.get("upgraded")))
        keys = names.get((card["name"], level), set())
        if len(keys) != 1:
            continue
        key = next(iter(keys))
        link = {"table": "ProduceCard", "id": key, "upgradeCount": level}
        if card.setdefault("game_keys", [link]) != [link] or not level:
            continue
        for n, row in levels[key].items():
            if n > 1 and (face := upgrade_face(card, levels[key][1], row, enchants)):
                card.setdefault("extra_upgrades", {})[str(n)] = face
                count += 1
    database["source"]["extra_upgrades"] = {
        "record_count": count,
        "files": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
    }
    print(f"已生成 {count} 条额外强化牌面")


def read_table(raw):
    """按上游 utils/csv.js 的规则转换布尔值和纯数字，其余字段保留字符串。"""
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("CSV 表头缺失或重复")
    rows = []
    for record in reader:
        if None in record or any(value is None for value in record.values()):
            raise ValueError("CSV 行的字段数与表头不一致")
        rows.append({key: True if value == "TRUE" else False if value == "FALSE"
                     else int(value) if value.isascii() and value.isdecimal() else value for key, value in record.items()})
    return rows


def build_database(rows, revision, raw_sha256):
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected nonempty skill-card list")
    ids = set()
    for row in rows:
        if not isinstance(row.get("id"), int) or not isinstance(row.get("name"), str) or not row["name"]:
            raise ValueError("Invalid card id/name")
        if row["id"] in ids:
            raise ValueError("Duplicate card ID")
        ids.add(row["id"])
    return {
        "schema_version": 1,
        "source": {
            "repository": REPOSITORY,
            "revision": revision,
            "path": "packages/gakumas-data/json/skill_cards.json",
            "raw_sha256": raw_sha256,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "record_count": len(rows),
            "license": "BSD-3-Clause; see GAKUMAS_DATA_LICENSE.txt",
        },
        "cards": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True, help="Full upstream commit SHA")
    parser.add_argument("--game-source", type=Path, help="使用本地 gakumasu-diff 主表，默认下载同一提交的两张游戏表")
    parser.add_argument("--output", type=Path, default=Path("assets/data/produce_skill_cards.json"))
    args = parser.parse_args()
    if len(args.revision) != 40 or any(c not in "0123456789abcdef" for c in args.revision):
        parser.error("revision must be a full lowercase commit SHA")
    prefix = f"https://raw.githubusercontent.com/gakumas-tools/gakumas-tools/{args.revision}/"
    path = "packages/gakumas-data/csv/skill_cards.csv"
    try:
        with urllib.request.urlopen(prefix + path, timeout=30) as response:
            raw = response.read()
        rows = read_table(raw)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        # 兼容仅发布 JSON 的历史提交。
        path = "packages/gakumas-data/json/skill_cards.json"
        with urllib.request.urlopen(prefix + path, timeout=30) as response:
            raw = response.read()
        rows = json.loads(raw)
    database = build_database(rows, args.revision, hashlib.sha256(raw).hexdigest())
    database["source"]["path"] = path
    if args.game_source:
        add_upgrades(database, args.game_source)
    else:
        with urllib.request.urlopen("https://api.github.com/repos/vertesan/gakumasu-diff/commits/main", timeout=30) as response:
            revision = json.load(response)["sha"]
        if not re.fullmatch("[0-9a-f]{40}", revision):
            raise ValueError("游戏主表版本无效")
        with tempfile.TemporaryDirectory() as directory:
            for name in GAME_TABLES:
                url = f"https://raw.githubusercontent.com/vertesan/gakumasu-diff/{revision}/{name}"
                with urllib.request.urlopen(url, timeout=90) as response:
                    (Path(directory) / name).write_bytes(response.read())
            add_upgrades(database, directory)
        database["source"]["extra_upgrades"]["game_revision"] = revision
    with urllib.request.urlopen(prefix + "LICENSE", timeout=30) as response:
        license_text = response.read().decode("utf-8")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    license_path = args.output.parent / "GAKUMAS_DATA_LICENSE.txt"
    license_path.write_text(license_text, encoding="utf-8", newline="\n")
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(database, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    temporary.replace(args.output)
    print(f"Saved {len(database['cards'])} records from {args.revision} to {args.output}")


if __name__ == "__main__":
    main()
