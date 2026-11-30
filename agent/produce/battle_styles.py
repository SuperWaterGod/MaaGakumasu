"""感性、干劲和非凡的战斗估值。即时得分按卡面逐段计算，成长收益用于手牌排序。"""

import math

STANCE_SCORE = {"strength": 2, "strength2": 2.5, "preservation": .5, "preservation2": .25, "fullPower": 3, "leisure": 0}
STANCE_COST = {**STANCE_SCORE, "strength2": 2, "fullPower": 1}


def change_stance(target, values, facts):
    current = values.get("stance")
    if current == "fullPower" or values.get("lockStanceTurns") or current == "leisure" and target.startswith("preservation"):
        return
    family = target.rstrip("2")
    if current and current.rstrip("2") == family:
        target = family + "2"
    elif current in ("preservation", "preservation2", "leisure"):
        facts["cardUsesRemaining"] += 1
        enthusiasm = {"preservation": 5, "preservation2": 8, "leisure": 10}[current]
        values["enthusiasm"] = (values.get("enthusiasm") or 0) + enthusiasm
        if current != "preservation":
            facts["fixedGenki"] += 5
    values["stance"] = target


def hit_score(amount, values):
    if amount <= 0:
        return 0
    focus = (values.get("concentration") or 0) * values.get("concentrationMultiplier", 1)
    focus *= 1 + (values.get("concentrationEffectBuffPercent") or 0) / 100
    points = math.ceil(amount + focus + (values.get("enthusiasm") or 0) * values.get("enthusiasmMultiplier", 1))
    good = values.get("goodConditionTurns") or 0
    if good:
        points *= 1 + (.5 + (.1 * good if values.get("perfectConditionTurns") else 0)) * values.get("goodConditionTurnsMultiplier", 1)
    stance = values.get("stance")
    modifier = STANCE_SCORE.get(stance, 1)
    if stance in ("strength", "strength2"):
        modifier += (values.get("strengthEffectBuffPercent") or 0) / 100
    elif stance == "fullPower":
        modifier += (values.get("fullPowerEffectBuffPercent") or 0) / 100
    points *= modifier
    return math.ceil(points * (1 + (values.get("scoreBuffPercent") or 0) / 100) * max(0, 1 - (values.get("scoreDebuffPercent") or 0) / 100))


def growth_value(style, before, after, facts, roles):
    """以剩余可收益回合为上限，分别估计铺垫、续航及可见输出。"""
    horizon = min(5, before["turnsRemaining"] - 1)
    good = before.get("goodConditionTurns") or 0
    strength = after.get("stance") in ("strength", "strength2")
    guarding = after.get("stance") in ("preservation", "preservation2")
    charge = before.get("fullPowerCharge")
    gained = facts["fullPowerCharge"]
    buildup = 0
    if style in ("good", "focus"):
        # 覆盖已有好调的回合无需再次铺设；绝好调只有在好调期间才能生效。
        coverage = min(max(0, horizon + 1 - good), max(0, facts["goodConditionTurns"]))
        buildup = coverage * (9 if style == "good" else 5)
        buildup += min(good, facts["perfectConditionTurns"], horizon) * (6 + good)
        buildup += facts["concentration"] * horizon * (2 if style == "focus" else 1.25)
    elif style == "drive":
        buildup = facts["motivation"] * horizon * 2 + roles["guard"] * min(horizon, 3) * .9
        if before.get("genki") is not None and after.get("genki") is not None:
            buildup -= max(0, before["genki"] - after["genki"]) * min(horizon, 2)
    else:
        buildup = gained * (5 if style == "charge" else 2)
        if charge is not None and charge < 10 <= charge + gained:
            buildup += 24
        if after.get("stance") != before.get("stance"):
            if strength:
                buildup += 14 if style == "strength" else 6
            elif guarding:
                buildup += 18 if style == "preservation" else 4
        if facts["hold"] and before.get("stance") != "fullPower" and (style == "charge" or charge is not None and charge + gained >= 10):
            buildup += 10
        if before.get("nextStanceTurns") == 1 and before.get("nextStance") == "strength" and guarding:
            buildup += 8
    buildup += roles["economy"] * 2 + roles["score_boost"] * 6 + facts["doubleCardEffectCards"] * 10
    buildup += facts["future_setup"] + roles["persistent_score"]
    score = roles["direct_score"] * before.get("relativeMultiplier", 1)
    value = score + (buildup if horizon else 0) + 20 * roles["extend"]
    if (before.get("stamina") or 100) <= 10 and horizon:
        value += 2 * max(0, roles["sustain"])
    return value
