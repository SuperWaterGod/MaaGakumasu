"""解析战斗效果，并保留条件和作用对象，用于培育期间的道具选择。"""

import re
import operator
from functools import lru_cache

from .battle_styles import hit_score, change_stance


@lru_cache(maxsize=2048)
def effect_statements(text):
    """保留 DSL 语句顺序和块边界，避免把未来触发或目标牌改造当成本次效果。"""
    root = []
    stack = [root]
    for part in re.findall(r"[^;{}]+[{}]?|[{}]", text):
        part = part.strip()
        if not part:
            continue
        opening, closing = part.endswith("{"), part.endswith("}")
        command = re.sub(r"^@\w+\s+", "", part.rstrip("{}").strip())
        body = []
        if command:
            stack[-1].append((command, body))
        if opening:
            stack.append(body)
        if closing and len(stack) > 1:
            stack.pop()
    return root


# 动作用途用于领取与购买排序。效果量和触发次数须等到战斗时按画面核对。
ITEM_ACTION_ROLES = {
    "goodConditionTurns": "good", "setGoodConditionTurnsBuff": "good", "perfectConditionTurns": "perfect",
    "concentration": "focus", "setConcentrationBuff": "focus", "setConcentrationEffectBuff": "focus_score",
    "motivation": "drive", "setMotivationBuff": "drive", "motivationMultiplier": "drive",
    "genki": "guard", "fixedGenki": "guard", "g.genki": "guard",
    "goodImpressionTurns": "impression", "setGoodImpressionTurnsBuff": "impression",
    "setGoodImpressionTurnsEffectBuff": "impression_score", "setGoodImpressionTurnsTimesBuff": "impression_score",
    "score": "score", "g.score": "score", "g.scoreTimes": "score", "setScoreBuff": "score_buff",
    "setStrengthEffectBuff": "fire", "setFullPowerEffectBuff": "full_score",
    "fullPowerCharge": "charge", "g.fullPowerCharge": "charge", "setFullPowerChargeBuff": "charge",
    "setEnthusiasmBonus": "switch_score", "setEnthusiasmBuff": "switch_score",
    "drawCard": "draw", "addCardToHand": "draw", "moveRandomToHand": "draw",
    "moveRandomToTopOfDeck": "draw", "addCardToTopOfDeck": "draw", "holdCard": "hold",
    "upgradeRandomCardInHand": "upgrade_hand", "upgradeHand": "upgrade_hand",
    "turnsRemaining": "extend", "cardUsesRemaining": "extra", "fixedStamina": "heal",
    "halfCostTurns": "economy", "costReduction": "economy", "nullifyCostActiveCards": "economy",
    "doubleCardEffectCards": "double_effect", "prideTurns": "score_buff", "nullifyDebuff": "protection",
    "addRandomBasicCardToDeckAtRandom": "fill_basic", "removeRandom": "thin", "g.cost": "economy", "g.typedCost": "economy",
}


@lru_cache(maxsize=1024)
def item_opportunities(text):
    """逐条保留触发路径，把按元气等资源计分和普通计分区分开。"""
    result = []
    def visit(steps, path):
        for command, body in steps:
            if body:
                visit(body, (*path, command))
                continue
            role = None
            if command.startswith("setStance("):
                role = "fire" if "strength" in command else "ice"
            elif cmd := re.fullmatch(r"([\w.]+)(\+=|-=|\*=|=|\(|\[|$)(.*)", command):
                name, op, expr = cmd.groups()
                if op == "-=":
                    continue
                role = ITEM_ACTION_ROLES.get(name)
                if name == "score":
                    role = {"genki": "guard_score", "goodImpressionTurns": "impression_score",
                            "cumulativeFullPowerCharge": "charge_score"}.get(expr.split("*")[0], role)
                if name == "g.score" and "target:effect(fullPower)" in path:
                    role = "full_score"
            if role and (path, role) not in result:
                result.append((path, role))
    visit(effect_statements(text), ())
    return tuple(result)


# 这些增幅只在同一可见回合的试算中传递。下一次实际操作重新读取 HUD。
GAIN_BUFFS = {"setConcentrationBuff": "concentration", "setMotivationBuff": "motivation", "setFullPowerChargeBuff": "fullPowerCharge",
              "setGoodConditionTurnsBuff": "goodConditionTurns", "setEnthusiasmBuff": "enthusiasm", "setGoodImpressionTurnsBuff": "goodImpressionTurns"}
SCORE_BUFFS = {"setScoreBuff": "scoreBuffPercent", "setScoreDebuff": "scoreDebuffPercent",
               "setConcentrationEffectBuff": "concentrationEffectBuffPercent", "setStrengthEffectBuff": "strengthEffectBuffPercent",
               "setFullPowerEffectBuff": "fullPowerEffectBuffPercent"}


COMPARISONS = {">=": operator.ge, "<=": operator.le, "==": operator.eq, ">": operator.gt, "<": operator.lt}


def _number(expr, values):
    """只读取当前已知的标量及数据库中的简单加乘式。"""
    total = 0
    for term in expr.split("+"):
        product = 1
        for factor in term.split("*"):
            factor = factor.strip()
            value = float(factor) if re.fullmatch(r"\d+(?:\.\d+)?", factor) else values.get(factor)
            if not isinstance(value, (int, float)):
                return None
            product *= value
        total += product
    return total


def _condition(expr, values):
    for clause in expr.split("&"):
        clause = clause.strip()
        if stance_test := re.fullmatch(r"(prevStance|stance)(==|!=)(none|strength2?|preservation2?|leisure|fullPower)", clause):
            stance = values.get(stance_test[1])
            if stance is None or (stance == stance_test[3]) != (stance_test[2] == "=="):
                return False
            continue
        if clause in ("isVocalTurn", "isDanceTurn", "isVisualTurn"):
            if values.get("attribute") != {"isVocalTurn": "Vo", "isDanceTurn": "Da", "isVisualTurn": "Vi"}[clause]:
                return False
            continue
        if clause in ("isStrength", "isPreservation", "isFullPower", "!isPreservation", "!isStrength", "!isFullPower", "stance!=none"):
            stance = values.get("stance")
            if stance is None:
                return False
            checks = {"isStrength": stance.startswith("strength"), "isPreservation": stance.startswith("preservation") or stance == "leisure",
                      "isFullPower": stance == "fullPower", "stance!=none": stance != "none"}
            if checks[clause.lstrip("!")] == clause.startswith("!"):
                return False
            continue
        match = re.fullmatch(r"(\w+)\s*(>=|<=|==|>|<)\s*([\w.*]+)", clause.strip())
        if not match:
            return False
        left, right = values.get(match[1]), _number(match[3], values)
        if left is None or right is None or not COMPARISONS[match[2]](left, right):
            return False
    return True


def _evaluate(steps, values, facts, on_change=None):
    for command, body in steps:
        if body:
            if command.startswith("if:") and _condition(command[3:], values):
                _evaluate(body, values, facts, on_change)
            elif command.startswith("at:"):
                _future(command[3:], body, values, facts)
            continue
        change = re.fullmatch(r"(\w+)(\+=|-=|\*=|/=|=)(.+)", command)
        if change:
            name, op, expr = change.groups()
            amount = _number(expr, values)
            if amount is None:
                # 即使基数缺失，也可确认“按好印象转分”这一用途。
                if name == "score" and expr.startswith("goodImpressionTurns"):
                    facts["conversion"] = 1
                base = re.fullmatch(r"(\d+)\+cardsUsed\*\d+", expr)
                if values.get("style") and op == "+=" and name == "score":
                    floor = re.fullmatch(r"(\d+)\+(?:cardsUsed|cumulativeFullPowerCharge)(?:\*\d+)?", expr)
                    if floor:
                        facts[name] += hit_score(int(floor[1]), values)
                elif op == "+=" and base:
                    facts[name] += int(base[1])
                values[name] = None
                continue
            if name == "score" and op == "+=" and values.get("style"):
                amount = hit_score(amount, values)
                facts["uses_guard"] |= int("genki" in expr)
            previous = values.get(name)
            if op == "=":
                values[name] = amount
                if previous is not None:
                    facts[name] += amount - previous
                    if on_change and amount > previous:
                        on_change(name, amount - previous)
                continue
            if op in ("*=", "/="):
                if previous is None or (op == "/=" and not amount):
                    continue
                amount = int(previous * amount if op == "*=" else previous / amount) - previous
                if name == "goodImpressionTurns":
                    facts["multiply"] += amount
            elif op == "-=":
                amount = -amount
            elif name == "genki":
                if values.get("nullifyGenkiTurns"):
                    continue
                amount += (values.get("motivation") or 0) * values.get("motivationMultiplier", 1)
                if values.get("uneaseTurns"):
                    amount *= .67
            if op == "+=" and amount > 0:
                if name == "enthusiasm":
                    amount += values.get("enthusiasmBonus", 0)
                amount *= 1 + values.get("gain_buffs", {}).get(name, 0)
            facts[name] += amount
            if name == "score" and expr.startswith("goodImpressionTurns"):
                facts["conversion"] += max(1, amount)
            if name == "score" and op == "+=" and re.fullmatch(r"motivation(?:\*[\d.]+)?", expr) and amount > 0:
                facts["drive_score"] = 1
            if previous is not None:
                values[name] = max(0, previous + amount)
            elif values.get("style") and op == "+=" and amount > 0 and name in (
                "concentration", "goodConditionTurns", "perfectConditionTurns", "motivation", "enthusiasm", "fullPowerCharge",
                "nullifyCostActiveCards", "nullifyCostCards", "costReduction", "halfCostTurns", "nullifyGenkiTurns", "doubleBuffCostTurns"
            ):
                # 状态读数缺失时，本牌自身增加的非负层数仍是可证实的下界。
                values[name] = amount
            if on_change and amount > 0:
                on_change(name, amount)
        elif values.get("style") and (stance := re.fullmatch(r"setStance\((strength2?|preservation2?)\)", command)):
            previous_stance = values.get("stance")
            change_stance(stance[1], values, facts)
            current = values.get("stance")
            if on_change and previous_stance and current and current.rstrip("2") != previous_stance.rstrip("2"):
                on_change("stance", previous_stance)
        elif command == "holdThisCard":
            facts["hold"] = 1
        elif command.startswith(("drawCard", "exchangeHand", "upgradeHand", "upgradeRandomCardInHand", "moveRandomToHand", "addRandomUpgraded")):
            facts["support"] += 1
        elif match := re.fullmatch(r"setGoodImpressionTurns(Buff|EffectBuff|TimesBuff)\(([\d.]+)(?:,\s*(\d+))?\)", command):
            duration = min(values["turnsRemaining"], int(match[3]) if match[3] else values["turnsRemaining"])
            factor = float(match[2])
            if match[1] == "Buff":
                facts["engine"] += factor * duration
                buffs = values.get("gain_buffs", {})
                values["gain_buffs"] = {**buffs, "goodImpressionTurns": buffs.get("goodImpressionTurns", 0) + factor}
            elif values.get("goodImpressionTurns"):
                # 回合末效果倍率和发动次数只作用于回合末，不乘到卡牌主动转分上。
                passive = values["goodImpressionTurns"] * factor
                facts["engine"] += passive * duration
                facts["passive_score"] += passive * min(duration, 2)
        elif buff := re.fullmatch(r"(set\w+)\(([\d.]+)(?:,\s*\d+)?\)", command):
            name, amount = buff[1], float(buff[2])
            if field := SCORE_BUFFS.get(name):
                values[field] = (values.get(field) or 0) + 100 * amount
                if name == "setScoreBuff":
                    facts["score_buff"] += 1
            elif field := GAIN_BUFFS.get(name):
                existing = values.get("gain_buffs", {})
                values["gain_buffs"] = {**existing, field: existing.get(field, 0) + amount}
            elif name == "setEnthusiasmBonus":
                values["enthusiasmBonus"] = values.get("enthusiasmBonus", 0) + amount


def _future(phase, body, values, facts, horizon=None):
    """给持续效果独立的建立牌优先级；不将未来的抽牌和条件得分加入即时收益。"""
    delay = next((int(cmd[6:]) for cmd, _ in body if re.fullmatch(r"delay:\d+", cmd)), 0)
    future = (horizon if horizon is not None else values["turnsRemaining"]) - delay - (horizon is None and phase != "endOfTurn")
    if future <= 0:
        return
    limit = next((int(cmd[6:]) for cmd, _ in body if re.fullmatch(r"limit:\d+", cmd)), future)
    for cmd, nested in body:
        if nested:
            if cmd.startswith("if:") and _condition(cmd[3:], values):
                _future(phase, nested, values, facts, min(limit, future))
            elif values.get("style") == "drive" and phase == "cardUsed" and cmd == "if:cardHasEffect(genki)":
                # 每隔一次元气牌生成牌顶卡。只计建立后续抽牌机会的价值，不预支生成牌得分。
                if any(c == "if:effectCounter%2==1" and any(b.startswith("addCardToTopOfDeck(") for b, _ in children)
                       for c, children in nested):
                    # 沿用成长估值的三回合上限，每个窗口按一张基础输出牌的收益折算。
                    facts["future_setup"] += 9 * min(future, limit, 3)
            elif values.get("style") == "drive" and phase == "genkiIncreased" and (
                trigger := re.fullmatch(r"if:isDirectEffect & genkiDelta>=(\d+)", cmd)
            ):
                # 用触发所需的元气增量估算铺垫价值，不把未来触发记入当回合得分。
                for effect, _ in nested:
                    if effect.startswith("score+=genki*"):
                        gain = _number(effect.split("=")[1], {"genki": int(trigger[1])})
                        facts["future_setup"] += (gain or 0) * min(limit, future, 3)
            elif phase == "cardUsed[active]" and cmd.startswith("if:effectCounter%") and any(c.startswith("genki+=") for c, _ in nested):
                facts["active_guard_setup"] = 1
            elif phase in ("cardUsed", "afterCardUsed") and cmd == "if:cardHasEffect(goodImpressionTurns)" and values.get("goodImpressionTurns"):
                if any(c.startswith("score+=goodImpressionTurns") for c, _ in nested):
                    facts["engine"] += min(limit, future)
            elif (phase == "cardUsed" and future >= 3 and cmd.startswith("if:cardHasEffect(goodImpressionTurns) & ")
                  and _condition(cmd.split(" & ", 1)[1], values)
                  and any(c.startswith("if:effectCounter%") and any(b.startswith("setGoodImpressionTurnsTimesBuff(") for b, _ in children)
                          for c, children in nested)):
                # 只有持续登记的建立牌价值，不假定后续已打足三张牌。
                facts["engine"] += 1
            continue
        if values.get("style") and re.fullmatch(r"(?:concentration|goodConditionTurns|motivation|fullPowerCharge|score)\+=\d+", cmd):
            amount = int(cmd.split("=")[1])
            facts["future_setup"] += min(future, limit, 3) * amount
        if re.fullmatch(r"goodImpressionTurns\+=\d+", cmd):
            facts["engine"] += int(cmd.split("=")[1]) * min(limit, future)
        elif cmd.startswith(("score+=goodImpressionTurns", "goodImpressionTurns*=", "setGoodImpressionTurns")):
            facts["engine"] += min(limit, future)
        elif cmd.startswith(("score+=genki", "score+=motivation")):
            points = _number(cmd.split("=")[1], values)
            if points:
                facts["persistent_score"] += points * min(limit, future)
        elif cmd.startswith(("drawCard", "upgradeHand")):
            facts["support"] += 1
        elif phase in ("turn", "startOfTurn", "endOfTurn") and re.fullmatch(r"genki\+=\d+", cmd):
            facts["future_guard"] += int(cmd.split("=")[1]) * min(limit, future)
