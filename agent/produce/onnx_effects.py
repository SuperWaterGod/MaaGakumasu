"""将已识别的战斗效果与 GKMSUINet master 字段核对。"""

import json
from functools import lru_cache


@lru_cache(maxsize=16)
def master_rows(directory, table):
    with (directory / f"{table}.jsonl").open(encoding="utf-8") as source:
        return tuple(json.loads(line)["decoded"] for line in source)


@lru_cache(maxsize=1)
def enchant_application(directory):
    definitions = {row["id"]: row for row in master_rows(directory, "ProduceExamStatusEnchant")}
    triggers = {row["id"]: row for row in master_rows(directory, "ProduceExamTrigger")}
    result = {}
    for row in master_rows(directory, "ProduceExamEffect"):
        key = row.get("produceExamStatusEnchantId")
        if row.get("effectType") != 22 or key not in definitions:
            continue
        trigger = definitions[key].get("produceExamTriggerId", "")
        interval = (triggers.get(trigger, {}).get("phaseValues") or [0])[0] if trigger.startswith("e_trigger-exam_play_count_interval-") else 0
        result.setdefault(key, set()).add((row.get("effectCount") or -1, row.get("effectTurn") or -1, interval))
    return result


def audition_enchants(tables, directory, idol, prefix, turn):
    """从偶像卡引用的难度表定位本场应援，同流派可能对应不同触发条件。"""
    if not prefix:
        return ()
    group = prefix.removeprefix("enchant-")
    groups = {row["produceExamGimmickEffectGroupId"] for row in master_rows(tables, "ProduceStepAuditionDifficulty")
              if row["id"] == idol.get("produceStepAuditionDifficultyId")
              and row.get("produceExamGimmickEffectGroupId", "").startswith(group)}
    effects = {row["produceExamEffectId"] for row in master_rows(tables, "ProduceExamGimmickEffectGroup")
               if row["id"] in groups and row.get("startTurn", 1) <= turn}
    return tuple(row["produceExamStatusEnchantId"] for row in master_rows(directory, "ProduceExamEffect")
                 if row["id"] in effects and row.get("produceExamStatusEnchantId"))


def enchant_limits(key, visible_uses, visible_turns, directory):
    limits = enchant_application(directory).get(key, ())
    if len(limits) != 1:
        return None
    total_uses, total_turns, interval = next(iter(limits))

    if interval and (total_uses != -1 or visible_uses is not None and not 0 <= visible_uses <= interval):
        return None
    if not interval and visible_uses is not None and not 0 < visible_uses <= total_uses:
        return None
    if visible_turns is not None and not 0 < visible_turns <= total_turns:
        return None
    remaining_uses = -1 if total_uses == -1 else visible_uses
    remaining_turns = -1 if total_turns == -1 else visible_turns
    if remaining_uses is None or remaining_turns is None:
        return None
    return [key, remaining_uses, remaining_turns, visible_uses if interval else None]


@lru_cache(maxsize=1)
def card_rows(directory):
    return {(row["id"], row.get("upgradeCount", 0)): row for row in master_rows(directory, "ProduceCard")}


@lru_cache(maxsize=1)
def hand_operations(directory):
    """按 master 的换手、移动目的区与选择方式确定留手和随机移除。"""
    effects = {row["id"]: row for row in master_rows(directory, "ProduceExamEffect")}
    links = {row["id"]: row.get("produceExamEffectId") for row in master_rows(directory, "ProduceDrinkEffect")}
    exchanges, removers, moves = set(), set(), {}
    for key, card in card_rows(directory).items():
        for link in card.get("playEffects", ()):
            effect = effects.get(link.get("produceExamEffectId"), {})
            if effect.get("effectType") == 98:
                exchanges.add(key)
            if effect.get("effectType") == 9 and effect.get("movePositionType") == 6 and effect.get("pickRangeType") == 2:
                removers.add(key)
    for drink in master_rows(directory, "ProduceDrink"):
        for link in drink.get("produceDrinkEffectIds", ()):
            effect = effects.get(links.get(link), {})
            if effect.get("effectType") == 98:
                exchanges.add(drink["id"])
            if effect.get("effectType") == 9 and effect.get("movePositionType") == 1:
                moves[drink["id"]] = "moveSelectedToHand" if effect.get("pickRangeType") == 1 else "moveRandomToHand"
            elif effect.get("effectType") == 9 and effect.get("movePositionType") == 7 and effect.get("pickRangeType") == 1:
                moves[drink["id"]] = "moveSelectedToHold"
    return exchanges, removers, moves
