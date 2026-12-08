"""已持有 P 道具的时点、次数及可由当前观测核实的联动。"""

import re
import math
from functools import lru_cache
from collections import Counter

from .selection import direct_actions, stage_item_effect
from .item_effects import GAIN_BUFFS, SCORE_BUFFS, _number, _evaluate, _condition, item_opportunities
from .item_effects import effect_statements as _statements
from .battle_styles import STANCE_COST

CARD_PHASES = {
    "at:cardUsed", "at:cardUsed[active]", "at:cardUsed[mental]", "at:activeCardUsed", "at:mentalCardUsed",
    "at:afterCardUsed", "at:afterCardUsed[active]", "at:afterCardUsed[mental]", "at:afterActiveCardUsed",
    "at:stanceChanged", "at:staminaDecreased", "at:buffCostConsumed", "at:concentrationIncreased", "at:motivationIncreased",
    "at:fullPowerChargeIncreased", "at:goodConditionTurnsIncreased", "at:goodImpressionTurnsIncreased",
}
TURN_PHASES = {"at:startOfStage", "at:afterStartOfStage", "at:startOfTurn", "at:afterStartOfTurn", "at:everyTurn", "at:endOfTurn", "at:turn"}


def _item_affinity(items, identity, face, before, after, facts):
    """只比较已持有道具的可见触发条件，不将未知的触发次数折算成得分。"""
    tags = {"isDirectEffect": True}
    if after.get("attribute"):
        tags.update({key: after["attribute"] == value for key, value in
                     (("isVocalTurn", "Vo"), ("isDanceTurn", "Da"), ("isVisualTurn", "Vi"))})
    direct = direct_actions(face.get("actions", ""))
    for key in ("goodConditionTurns", "concentration", "motivation", "fullPowerCharge", "perfectConditionTurns"):
        tags[f"cardHasEffect({key})"] = bool(re.search(rf"\b{key}\+=", direct))
    for stance in ("preservation", "strength"):
        tags[f"cardHasEffect({stance})"] = bool(re.search(rf"setStance\({stance}2?\)", direct))

    tags["cardHasEffect(goodImpressionTurns)"] = facts["goodImpressionTurns"] > 0
    tags["cardHasEffect(genki)"] = facts["genki"] > 0
    tags["cardHasEffect(fixedStamina)"] = "fixedStamina+=" in direct_actions(face.get("actions", ""))
    kind = identity.get("type") or face.get("type")
    phases = {"afterCardUsed", "cardUsed"}
    if kind in ("mental", "active"):
        phases.add("after" + kind.capitalize() + "CardUsed")
        phases.update({f"afterCardUsed[{kind}]", f"cardUsed[{kind}]", f"{kind}CardUsed"})
    if facts["goodImpressionTurns"] > 0:
        phases.add("goodImpressionTurnsIncreased")
    for key in ("concentration", "goodConditionTurns", "fullPowerCharge"):
        if facts[key] > 0:
            phases.add(key + "Increased")
    if facts["motivation"] > 0:
        phases.add("motivationIncreased")
    if any(word in face.get("cost", "") for word in ("motivation-=", "goodImpressionTurns-=")):
        phases.add("buffCostConsumed")
    if before.get("stance") and after.get("stance") and before["stance"].rstrip("2") != after["stance"].rstrip("2"):
        phases.add("stanceChanged")
    if before.get("stamina") is not None and after.get("stamina") is not None and before["stamina"] > after["stamina"]:
        phases.add("staminaDecreased")
    base_id = identity.get("base_source_id")
    if base_id is None and identity.get("upgraded", face.get("upgraded")) is False:
        base_id = identity.get("source_id", face.get("id"))
    before = {**before, "usedCardBaseId": base_id}
    after = {**after, "usedCardBaseId": base_id, "prevStance": before.get("stance")}
    for key in ("goodImpressionTurns", "goodConditionTurns", "concentration", "motivation", "fullPowerCharge"):
        if before.get(key) is not None and after.get(key) is not None:
            after[key + "Delta"] = after[key] - before[key]
    matches = 0
    for phase, terms in items:
        if variant := re.fullmatch(r"(afterCardUsed|cardUsed)\[baseId\((\d+)\)\]", phase):
            if base_id != int(variant[2]):
                continue
            phase = variant[1]
        if phase in ("endOfTurn", "startOfTurn", "afterStartOfTurn", "everyTurn", "turn"):
            # 仅作铺垫比较：出牌后新跨过可见门槛，不预支下一回合的分数或出牌次数。
            if phase == "endOfTurn" or before["turnsRemaining"] > 1:
                if terms and not all(_condition(t, before) for t in terms) and all(_condition(t, after) for t in terms):
                    matches += 1
            continue
        if phase not in phases:
            continue
        # 缺少卡组计数、属性、固有牌版本或道具内部计数的条件保持未知。
        snapshot = before if phase in ("cardUsed", "cardUsed[mental]", "cardUsed[active]", "activeCardUsed", "mentalCardUsed") else after
        if all(tags.get(term, False) or _condition(term, snapshot) for term in terms):
            matches += 1
    return matches


def _turn_item_advantage(automatic, before, after, identity, face):
    """比较回合边界的道具机会。未知剩余触发次数只用于同档比较，不计入卡牌即时得分。"""
    advantage = 0
    for variants in automatic.values():
        phase = _item_effect(variants[0])[0]
        if phase in ("at:startOfStage", "at:afterStartOfStage"):
            continue
        end = phase == "at:endOfTurn"
        if not end and before["turnsRemaining"] <= 1:
            continue
        benefits = []
        for state in (before, after):
            projected = {**state, "style": after.get("style")}
            for field in ("concentrationMultiplier", "goodConditionTurnsMultiplier", "motivationMultiplier"):
                projected.pop(field, None)
            if not end:
                projected["turnsRemaining"] -= 1
                for key in ("goodConditionTurns", "perfectConditionTurns", "goodImpressionTurns"):
                    if projected.get(key) is not None:
                        projected[key] = max(0, projected[key] - 1)
                # 下一回合的属性及姿态可能切换，涉及这些条件时不复用当前读数。
                projected.pop("attribute", None)
                projected.pop("stance", None)
            result, possible = _project_item(variants, identity, face, projected, projected)
            if result is None and possible:
                break
            bonus = result[1] if result else Counter()
            benefits.append(bonus["score"] + bonus["cardUsesRemaining"] + bonus["support"]
                            + sum(bonus[k] for k in ("goodImpressionTurns", "goodConditionTurns", "perfectConditionTurns",
                                                     "genki", "concentration", "motivation", "fullPowerCharge", "fixedStamina")))
        if len(benefits) == 2:
            advantage += benefits[1] - benefits[0]
    return advantage


@lru_cache(maxsize=512)
def _item_effect(text):
    """解析可逐项核算的用牌前后效果，保留原始触发时点。"""
    steps = _statements(text)
    if len(steps) != 1 or steps[0][0] not in TURN_PHASES | CARD_PHASES:
        return None
    phase, body = steps[0]
    limit = next((int(c[6:]) for c, _ in body if re.fullmatch(r"limit:\d+", c)), None)
    actions = [(c, b) for c, b in body if not re.fullmatch(r"(?:limit|group):\d+", c)]
    condition = ""
    if len(actions) == 1 and actions[0][0].startswith("if:"):
        condition, actions = actions[0][0][3:], actions[0][1]
        limit = next((int(c[6:]) for c, _ in actions if re.fullmatch(r"limit:\d+", c)), limit)
        actions = [(c, b) for c, b in actions if not re.fullmatch(r"limit:\d+", c)]
    # 延迟登记和目标卡改造单独参与用途判断，不写入当前卡或同手下一张卡。
    actions = [(c, b) for c, b in actions if not (b and c.startswith(("at:", "target:")))]
    scalar = (r"(?:goodImpressionTurns|genki|fixedGenki|fixedStamina|motivation|cardUsesRemaining|score|concentration|goodConditionTurns|"
              r"perfectConditionTurns|fullPowerCharge|enthusiasm|halfCostTurns|costReduction|nullifyCostCards|nullifyCostActiveCards|"
              r"motivationMultiplier|turnsRemaining|nullifyGenkiTurns|doubleBuffCostTurns)")
    operand = rf"(?:{scalar}|stamina|maxStamina|cardsUsed|cumulativeFullPowerCharge|[0-9]+(?:\.[0-9]+)?)"
    commands = r"(?:drawCard(?:\(\d+\))?|upgradeHand|upgradeRandomCardInHand|setScoreBuff\([\d.]+(?:,\s*\d+)?\)|setStance\((?:strength2?|preservation2?)\))"
    assignment = rf"(?:cost-={operand}|{scalar}(?:\+=|-=|\*=|/=|=){operand}(?:[+*]{operand})*)"
    predicate = rf"(?:parentPhase==processCost|stance==(?:strength2?|preservation2?)|cardHasEffect\(\w+\)|isDirectEffect|isStrength|isPreservation|isFullPower|isVocalTurn|isDanceTurn|isVisualTurn|(?:{scalar}|stamina|heldCards|cumulativeFullPowerCharge|usedCardBaseId|goodConditionTurnsDelta|goodImpressionTurnsDelta)(?:>=|<=|==|>|<){operand}(?:\*{operand})?)"
    condition = condition.replace("countCards[held]", "heldCards")
    predicate = rf"(?:{predicate}|cardSourceType==pIdol|countCards\[hand & baseId\(\d+\)\]>=1)"
    buffs = "|".join((*GAIN_BUFFS, *SCORE_BUFFS, "setEnthusiasmBonus", "setGoodImpressionTurnsEffectBuff", "setGoodImpressionTurnsTimesBuff"))
    commands = rf"(?:{commands}|(?:{buffs})\([\d.]+(?:,\s*\d+)?\))"
    if (not actions or any(b or not re.fullmatch(rf"(?:{assignment}|{commands})", c) for c, b in actions)
            or any(not re.fullmatch(predicate, term) for term in _terms(condition) if term)):
        return None
    return phase, condition, actions, limit


def _terms(condition):
    """筛选器内的交集属于同一个条件。"""
    return re.split(r" & (?![^\[\]]*\])", condition)


@lru_cache(maxsize=512)
def _event_group(text):
    return next((int(c[6:]) for c, _ in _statements(text)[0][1] if re.fullmatch(r"group:\d+", c)), 0)


def _project_item(variants, identity, face, values, condition_values):
    """未知强化时取各可能版本的保守收益；次数只在可能触发时预留。"""
    outcomes = []
    kind = identity.get("type") or face.get("type")
    condition_values = dict(condition_values)
    base_id = identity.get("base_source_id")
    if base_id is None and identity.get("upgraded", face.get("upgraded")) is False:
        base_id = identity.get("source_id", face.get("id"))
    condition_values["usedCardBaseId"] = base_id
    for text in variants:
        phase, condition, steps, _ = _item_effect(text)
        required_kind = next((k for k in ("active", "mental") if k in phase.lower()), None)
        if required_kind and kind != required_kind:
            return None, kind is None
        for term in _terms(condition):
            if term.startswith("cardHasEffect("):
                field = term.removeprefix("cardHasEffect(")[:-1]
                effect = rf"setStance\({field}2?\)" if field in ("strength", "preservation") else rf"\b{re.escape(field)}\+="
                actions = face.get("actions", "")
                if not re.search(effect, direct_actions(actions)):
                    return None, bool(re.search(effect, actions))
            elif term:
                if match := re.fullmatch(r"countCards\[hand & baseId\((\d+)\)\]>=1", term):
                    if not condition_values.get("visible_hand_ids", {}).get(int(match[1])):
                        return None, True
                    continue
                if term == "cardSourceType==pIdol":
                    source = identity.get("source_type") or face.get("sourceType")
                    if source != "pIdol":
                        return None, source is None
                    continue
                if term == "isDirectEffect":
                    if not condition_values.get(term):
                        return None, False
                    continue
                if term in ("isVocalTurn", "isDanceTurn", "isVisualTurn"):
                    actual = condition_values.get("attribute")
                    if actual != {"isVocalTurn": "Vo", "isDanceTurn": "Da", "isVisualTurn": "Vi"}[term]:
                        return None, actual is None
                    continue
                if term.startswith(("stance==", "parentPhase==")):
                    field, expected = term.split("==")
                    if condition_values.get(field) != expected:
                        return None, condition_values.get(field) is None
                    continue
                field = "stance" if term.startswith("is") else re.split(r"[<>=]", term, maxsplit=1)[0]
                if condition_values.get(field) is None:
                    return None, True
                operands = re.split(r">=|<=|==|>|<", term, maxsplit=1)
                if len(operands) == 2 and _number(operands[1], condition_values) is None:
                    return None, True
                if not _condition(term, condition_values):
                    return None, False
        after = values.copy()
        multipliers = {k: after.pop(k) for k in ("motivationMultiplier", "concentrationMultiplier", "enthusiasmMultiplier",
                                                  "goodConditionTurnsMultiplier") if k in after}
        bonus = Counter()
        for cmd, _ in steps:
            if "=" not in cmd:
                if cmd.startswith("setStance(") and not after.get("stance"):
                    return None, True
                _evaluate([(cmd, [])], after, bonus)
                continue
            expr = cmd.split("=", 1)[1]
            if cmd.startswith("cost-="):
                cost = _number(expr, after)
                if cost is None or after.get("genki") is None or after.get("stamina") is None:
                    return None, True
                factor = STANCE_COST.get(after.get("stance"), 1)
                factor *= (.5 if after.get("halfCostTurns") else 1) * (2 if after.get("doubleCostTurns") else 1)
                cost = max(0, math.ceil(cost * factor) - (after.get("costReduction") or 0) + (after.get("costIncrease") or 0))
                guard = min(after["genki"], cost)
                after["genki"] -= guard
                bonus["genki"] -= guard
                bonus["fixedStamina"] -= cost - guard
                continue
            if _number(expr, after) is None:
                # 未读到元气时仍可核算原有好印象的保底转分，不虚构额外层数。
                if re.fullmatch(r"(?:score|goodImpressionTurns)\+=genki(?:\*[\d.]+)?", cmd):
                    continue
                return None, True
            _evaluate([(cmd, [])], after, bonus)
            if cmd.startswith("fixedGenki+=") and after.get("genki") is not None:
                after["genki"] += _number(expr, after)
            if cmd.startswith("goodImpressionTurns") and after.get("goodImpressionTurns") is not None:
                rounded = math.ceil(round(after["goodImpressionTurns"], 2))
                bonus["goodImpressionTurns"] += rounded - after["goodImpressionTurns"]
                after["goodImpressionTurns"] = rounded
        if after.get("stamina") is not None:
            after["stamina"] += bonus["fixedStamina"]
            if after.get("maxStamina") is not None:
                after["stamina"] = min(after["stamina"], after["maxStamina"])
        after.pop("motivationMultiplier", None)
        after.update(multipliers)
        outcomes.append((after, bonus))
    def conservative(outcome):
        after, bonus = outcome
        return (after.get("stamina") is None or after["stamina"] > 0, bonus["score"], bonus["goodImpressionTurns"],
                bonus["cardUsesRemaining"], bonus["fullPowerCharge"], bonus["concentration"], bonus["motivation"],
                bonus["goodConditionTurns"], bonus["fixedStamina"], bonus["genki"])
    return min(outcomes, key=conservative), True


def intrinsic_battle_items(rows, idol_id):
    if idol_id is None:
        return ()
    matches = {key: row for key, row in rows.items() if key.startswith("p_item_") and row.get("sourceType") == "pIdol"
               and row.get("pIdolId") == idol_id}
    return tuple(matches) if len({row["name"].rstrip("+") for row in matches.values()}) == 1 else ()


@lru_cache(maxsize=512)
def _event_blocks(text):
    """同一道具的多个顶层事件分别记账，保留块内的分号和嵌套语句。"""
    depth = start = 0
    blocks = []
    for i, char in enumerate(text):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                blocks.append(text[start:i + 1].lstrip("; "))
                start = i + 1
    return tuple(blocks) if not depth and not text[start:].strip("; ") else (text,)


def battle_item_conditions(selection, intrinsic_items=(), *, battle_inventory=None):
    """编译道具规则；试镜显式传入本场库存，不读取培育奖励账本。"""
    thresholds = set()
    triggers = set()
    groups = {}
    unsupported = {}
    confirmed = set(selection.owned) if battle_inventory is None else set(battle_inventory)
    for key in sorted(set(intrinsic_items) | confirmed):
        row = selection.rows.get(key, {})
        if not key.startswith("p_item_") or row.get("mode") != "stage":
            continue
        family = row.get("name", key).rstrip("+")
        groups.setdefault(family, []).append((key, stage_item_effect(row)))
    items = {}
    automatic = {}
    for family, candidates in groups.items():
        observed = [text for key, text in candidates if key in confirmed]
        variants = sorted(set(observed or [text for _, text in candidates]))
        if not variants or any(not text.strip() for text in variants):
            unsupported[family] = variants
            continue
        blocks = [_event_blocks(v) for v in variants]
        if len({len(block) for block in blocks}) != 1:
            unsupported[family] = variants
            continue
        for i, group in enumerate(zip(*blocks)):
            key = family if len(blocks[0]) == 1 else f"{family}#{i + 1}"
            compiled = [_item_effect(v) for v in group]
            if all(compiled) and len({(c[0], c[1], c[3]) for c in compiled}) == 1:
                target = automatic if compiled[0][0] in TURN_PHASES else items
                target[key] = list(group)
            elif any(group):
                unsupported[key] = list(group)
    for variants in (*automatic.values(), *unsupported.values()):
        # 不确定强化层数时，只保留每个可能版本都具备的同一触发机会。
        common = set.intersection(*(set(item_opportunities(text)) for text in variants))
        for path, role in common:
            if not path or not path[0].startswith("at:"):
                continue
            phase = path[0][3:]
            terms = []
            for step in path[1:]:
                if step.startswith("at:"):
                    # 这里只判断能否登记延迟效果，实际执行后再读画面。
                    break
                if step.startswith("if:"):
                    terms.extend(_terms(step[3:]))
            if role == "fill_basic":
                continue
            triggers.add((phase, tuple(terms)))
            if phase == "endOfTurn" and len(terms) == 1 and role in ("impression", "impression_score"):
                threshold = re.fullmatch(r"goodImpressionTurns>=(\d+)", terms[0])
                if threshold:
                    thresholds.add(int(threshold[1]))
    return {"item_impression_thresholds": sorted(thresholds), "item_card_triggers": sorted(triggers),
            "battle_items": items, "automatic_item_effects": automatic, "unmodeled_item_effects": unsupported}


def available_battle_items(observation):
    """次数表示本场已可能消耗的上限，未知出牌也占用一次限次机会。"""
    spent = observation.get("spent_item_uses", {})
    unknown = observation.get("untracked_card_uses", 0)
    items = {}
    for key, variants in observation.get("battle_items", {}).items():
        effect = _item_effect(variants[0]) if variants else None
        if effect and (effect[3] is None or (unknown is not None and spent.get(key, 0) + unknown < effect[3])):
            items[key] = variants
    return dict(sorted(items.items(), key=lambda entry: _event_group(entry[1][0])))
