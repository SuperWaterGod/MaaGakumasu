"""按流派评价当前画面，只返回一个可执行目标。"""

import re
import json
import math
from collections import Counter

from .selection import direct_actions
from .battle_items import _item_effect, _project_item, _item_affinity, _turn_item_advantage, available_battle_items
from .item_effects import COMPARISONS, _evaluate, _condition
from .item_effects import effect_statements as _statements
from .battle_styles import STANCE_COST, growth_value, change_stance

CARD_ROLES = {"style_play", "extend", "item_sequence", "recovery", "extra_score", "extra_impression", "cycle", "engine", "multiply", "threshold", "sustain",
              "output", "impression_score", "profitable_conversion", "impression", "direct_score", "economy", "drive", "guard", "support",
              "extra_drive", "persistent_score", "score_boost", "exchange", "free_setup", "register_effect", "active_guard_setup", "peak_conversion"}
HAND_TESTS = {"can_hold", "need_good", "perfect_window", "enter_strength", "enter_preservation", "charge_window", "weak", "conversion", "active_conversion", "active", "upgradable", "needs_drive", "sustained_drive", "unlock_drive", "needs_extra_use"}
LIMITS = {"min_turns", "max_turns", "min_impression", "min_genki", "max_genki", "min_stamina", "max_stamina",
          "min_multiplier", "min_peak_percent", "min_useful_cards", "remaining_card_uses"}
def load_battle_rules(path):
    config = json.loads(path.read_bytes())
    if config["version"] != 2:
        raise ValueError("无法读取此版本的战斗规则")
    effects = set()
    for profile in config["profiles"]:
        if "style" in profile:
            style = profile["style"]
            if style not in {"focus", "good", "drive", "strength", "preservation", "charge"}:
                raise ValueError(f"未知战斗打法 {style}")
            group = config["style_groups"][profile["group"]]
            common = config["style_groups"]["common"]
            profile["rules"] = [*group["rules"], *common["rules"]]
            profile["drink_effects"] = {**common["drink_effects"], **group["drink_effects"]}
        if profile["effect"] in effects or not set(profile["drink_layouts"]) <= set(profile["layouts"]) <= {"lesson", "exam"}:
            raise ValueError("重复的推荐效果或未知布局")
        effects.add(profile["effect"])
        roles = {"use_drink": set(profile["drink_effects"].values()) | {"item_boost"}, "play_card": CARD_ROLES}
        ids = set()
        for rule in profile["rules"]:
            if rule["role"] == "profitable_conversion":
                reserve = profile.get("future_conversion_percent")
                if type(reserve) is not int or reserve < 0:
                    raise ValueError("比较成长和转分需要配置后续转分预留倍率")
            if (rule["id"] in ids or not rule["reason"] or rule["role"] not in roles.get(rule["action"], ())
                    or rule.keys() - {"id", "action", "role", "reason", "hand", "next_card", "once_per_battle"} - LIMITS
                    or "once_per_battle" in rule and (rule["action"] != "use_drink" or type(rule["once_per_battle"]) is not bool)
                    or ("hand" in rule and rule["hand"] not in HAND_TESTS)
                    or ("next_card" in rule and (rule["action"] != "use_drink" or rule["next_card"] not in {"active_conversion", "drive_score", "direct_score", "repeatable_score", "adds_guard", "uses_guard"}))
                    or any(type(rule[k]) is not int or rule[k] < 0 for k in rule.keys() & LIMITS)
                    or rule.get("max_turns", float("inf")) < rule.get("min_turns", 1)):
                raise ValueError(f"无效战斗规则 {rule}")
            ids.add(rule["id"])
    return config


def choose_profile(config, song_id, effect, scenario, difficulty):
    """流派决定规则，已核实的歌曲身份只用于检索初始道具。"""
    levels = {"初": ("REGULAR", "PRO", "MASTER"), "NIA": ("PRO", "MASTER"), "HIF": ("预选拔", "本战")}
    if difficulty not in levels.get(scenario, ()):
        return None
    return next(({**p, "idol_id": song_id, "scenario": scenario}
                 for p in config["profiles"] if p["effect"] == effect), None)


def _card_roles(identity, state_values, profile, item_thresholds, item_triggers=(), items=None):
    if identity.get("status") != "matched" or not identity.get("card_id"):
        return None
    face = identity.get("effective_effect_dsl") or identity.get("reference_effect_dsl")
    if not face:
        return None
    values = state_values.copy()
    facts = Counter()
    if profile.get("style"):
        values["style"] = profile["style"]
        # 卡面临时倍率限本牌；不能沿用上一步试算的倍率。
        for key in ("concentrationMultiplier", "goodConditionTurnsMultiplier", "motivationMultiplier", "enthusiasmMultiplier"):
            values.pop(key, None)
    cost = face.get("cost", "")
    # HIF 体力为零仍能出免费牌，或用元气全额抵消普通费用。不能透支体力。
    stamina_floor = 0 if profile.get("scenario") == "HIF" and values.get("stamina") == 0 else 1
    actions = direct_actions(face.get("actions", ""))
    base_id = identity.get("base_source_id")
    if base_id is None and identity.get("upgraded", face.get("upgraded")) is False:
        base_id = identity.get("source_id", face.get("id"))
    visible_ids = Counter(values.get("visible_hand_ids", {}))
    if base_id in visible_ids:
        visible_ids[base_id] -= 1
    values["visible_hand_ids"] = {} if "exchangeHand" in actions else visible_ids
    if re.search(r"\b(?:useSelectedFree|moveSelectedToHand|holdSelected)\[", actions):
        # 本次选择需要二级选牌，留给已有推荐流程。
        return {}
    gate = re.fullmatch(r"(?:@usable )?if:(\w+)(>=|<=|==)(\d+)", face.get("conditions", ""))
    if gate and values.get(gate[1]) is not None and not COMPARISONS[gate[2]](values[gate[1]], int(gate[3])):
        return {}
    buff_costs = Counter()
    for name, n in re.findall(r"(\w+)-=(\d+)", cost):
        amount = int(n)
        if name in ("cost", "stamina"):
            factor = (.5 if values.get("halfCostTurns") else 1) * (2 if values.get("doubleCostTurns") else 1)
            if values.get("style") and (name == "cost" or values.get("stance") != "leisure"):
                factor *= STANCE_COST.get(values.get("stance"), 1)
            free_cost = "nullifyCostCards" if values.get("nullifyCostCards") else "nullifyCostActiveCards"
            free = values.get(free_cost) and (free_cost == "nullifyCostCards" or identity.get("type", face.get("type")) == "active")
            amount = 0 if free else math.ceil(amount * factor)
            if free:
                values[free_cost] -= 1
            if values.get("style"):
                amount = 0 if free else max(0, amount - (values.get("costReduction") or 0) + (values.get("costIncrease") or 0))
        elif name in ("concentration", "goodConditionTurns", "motivation", "fullPowerCharge", "goodImpressionTurns"):
            amount *= 2 if values.get("doubleBuffCostTurns") else 1
            buff_costs[name] += amount
        if name == "cost" and amount and stamina_floor == 0 and values.get("genki") is None:
            return {}
        if name == "cost" and values.get("genki") is not None:
            absorbed = min(values["genki"], amount)
            values["genki"] -= absorbed
            amount -= absorbed
            name = "stamina"
        if values.get(name) is not None:
            values[name] -= amount
            if values[name] < (stamina_floor if name == "stamina" else 0):
                return {}
    condition = face.get("conditions", "").removeprefix("if:")
    if values.get("style") and state_values.get("stance") is not None and condition in ("isFullPower", "isStrength", "isPreservation", "stance!=none"):
        if not _condition(condition, state_values):
            return {}
    spent = []
    item_bonus = Counter()
    def apply_items(phases, snapshot):
        for key, variants in (items or {}).items():
            phase, _, _, limit = _item_effect(variants[0])
            if phase not in phases:
                continue
            result, possible = _project_item(variants, identity, face, values, snapshot)
            if possible:
                spent.append(key)
            # 同一张牌可多次增加资源。限次道具预留每次可能发动的机会，
            # 数值比较只采用第一次的保守收益，避免重复使用仅剩的一次。
            if result is not None and (limit is None or spent.count(key) == 1):
                after, bonus = result
                values.update(after)
                item_bonus.update(bonus)

    def card_changed(field, delta):
        if field == "stance":
            apply_items({"at:stanceChanged"}, {**values, "prevStance": delta, "isDirectEffect": True})
        elif field in {"concentration", "motivation", "fullPowerCharge", "goodConditionTurns", "goodImpressionTurns"}:
            apply_items({"at:" + field + "Increased"}, {**values, field + "Delta": delta, "isDirectEffect": True})

    if values.get("stamina") is not None and values["stamina"] < state_values["stamina"]:
        apply_items({"at:staminaDecreased"}, {**values, "isDirectEffect": True, "parentPhase": "processCost"})
    apply_items({"at:cardUsed", "at:cardUsed[active]", "at:cardUsed[mental]"}, state_values)
    apply_items({"at:activeCardUsed", "at:mentalCardUsed"}, state_values)
    _evaluate(_statements(face.get("actions", "")), values, facts, card_changed if items else None)
    if values.get("style"):
        for field in ("concentration", "goodConditionTurns", "motivation", "fullPowerCharge"):
            facts[field] -= buff_costs[field]
    growth_cost = buff_costs["goodImpressionTurns"]
    card_conversion = facts["conversion"]
    card_score = facts["score"]
    # 先结算卡牌的回复，再结算出牌后发动的道具。
    if values.get("stamina") is not None and facts["fixedStamina"]:
        values["stamina"] += math.ceil(facts["fixedStamina"])
        if values.get("maxStamina") is not None:
            values["stamina"] = min(values["stamina"], values["maxStamina"])
    if values.get("genki") is not None:
        values["genki"] = max(0, values["genki"] + facts["fixedGenki"])
    after_card = values.copy()
    if re.search(r"(?:motivation|goodImpressionTurns|goodConditionTurns|concentration)-=", cost):
        apply_items({"at:buffCostConsumed"}, state_values)
    apply_items({"at:afterCardUsed", "at:afterCardUsed[active]", "at:afterCardUsed[mental]"}, after_card)
    apply_items({"at:afterActiveCardUsed"}, after_card)
    facts.update(item_bonus)
    projected = any(v > 0 for v in item_bonus.values())
    if profile.get("style") and values.get("stance") == "strength2" and values.get("stamina") is not None:
        values["stamina"] -= 1
    if (spent or profile.get("style")) and values.get("stamina") is not None and values["stamina"] < stamina_floor:
        return {}
    growth = facts["goodImpressionTurns"] - growth_cost
    has_extra = facts["cardUsesRemaining"] > 0
    score = facts["score"]
    heal = facts["fixedStamina"] + facts["stamina"]
    guard = facts["genki"] + facts["fixedGenki"]
    impression = state_values.get("goodImpressionTurns")
    roles = {"impression": growth, "direct_score": score, "impression_score": facts["conversion"], "extra_score": facts["conversion"] if has_extra else 0,
             "single_use": face.get("limit") == 1, "peak_conversion": facts["conversion"],
             "returns_use": has_extra, "drive_score": facts["drive_score"],
             "active": identity.get("type", face.get("type")) == "active", "active_guard_setup": facts["active_guard_setup"],
             "extra_impression": growth if has_extra else 0, "multiply": facts["multiply"], "engine": facts["engine"],
             "extend": facts["turnsRemaining"] if has_extra or item_bonus["turnsRemaining"] > 0 else 0,
             "cycle": facts["support"] if has_extra and "exchangeHand" not in actions else 0,
             "drive": facts["motivation"], "guard": guard + facts["future_guard"], "sustain": heal + guard, "support": facts["support"],
             "economy": facts["halfCostTurns"] + facts["costReduction"] + facts["nullifyCostCards"],
             "output": score + facts["passive_score"] + growth * min(state_values["turnsRemaining"], 2),
             "extra_drive": facts["motivation"] if has_extra else 0,
             "persistent_score": facts["persistent_score"], "score_boost": facts["score_buff"],
             "free_setup": int(has_extra and not growth_cost and not facts["support"] and
                               (facts["costReduction"] or facts["nullifyDebuff"] or facts["halfCostTurns"] or guard > 0)),
             # 正文登记的后续效果会随这张牌一同生效。只作低优先级铺垫，不预测随机牌或内部计数。
             "register_effect": int(has_extra and not growth_cost and any(cmd.startswith("at:") for cmd, _ in _statements(face.get("actions", "")))),
             "exchange": int("exchangeHand" in actions), "changes_hand": "exchangeHand" in actions or "upgradeHand" in actions,
             "after": values, "item_uses": spent, "item_gain": projected}
    if profile.get("style"):
        roles["uses_guard"] = facts["uses_guard"]
        roles["adds_guard"] = facts["genki"] > 0
        roles["style_play"] = growth_value(profile["style"], state_values, values, facts, roles)
        if state_values.get("hif_final_drive") and state_values["turnsRemaining"] == 1:
            # 末回合好印象仍会结算。没有元气转分牌时也可利用返还行动的叠层牌。
            roles["style_play"] += growth * state_values.get("relativeMultiplier", 1)
        if roles["style_play"] > 0 and identity.get("upgraded", face.get("upgraded")) is False:
            roles["upgradable"] = 1
    if impression is not None and any(impression < threshold <= impression + growth for threshold in item_thresholds):
        roles["threshold"] = growth
    if roles["output"] > 0 and (identity.get("upgraded") is False or face.get("upgraded") is False):
        roles["upgradable"] = 1
    if roles["active"] and identity.get("rarity", face.get("rarity")) in ("N", "R", "SR", "SSR"):
        roles["repeatable_score"] = card_score
        if card_conversion:
            roles["active_conversion"] = 1
    if item_triggers:
        roles["affinity"] = _item_affinity(item_triggers, identity, face, state_values, values, facts)
    return roles


def _compare_conversion(hand, turns, multiplier, peak, reserve_percent):
    """比较占用最后一次行动的牌。手牌将弃置，当前输出按本回合倍率，新增层数保留未来转分价值。"""
    paid = [roles for _, roles, _ in hand if roles and not roles.get("returns_use")]
    growth = max((r.get("impression", 0) for r in paid), default=0)
    if growth <= 0:
        return
    weight = multiplier + peak * (turns - 1) * (1 + reserve_percent / 100)

    def value(roles):
        return roles.get("direct_score", 0) * multiplier + roles.get("impression", 0) * weight

    best_growth = max(value(r) for r in paid if r.get("impression", 0) == growth)
    reusable_output = any(r.get("impression_score") and not r.get("single_use") and value(r) > best_growth for r in paid)
    for roles in paid:
        if roles.get("single_use") and value(roles) < best_growth:
            roles["peak_conversion"] = 0
        if roles.get("direct_score", 0) > 0 and value(roles) > best_growth:
            advantage = value(roles) - best_growth
            if reusable_output and roles.get("single_use"):
                advantage -= roles["direct_score"] * (peak - multiplier)
            roles["profitable_conversion"] = advantage


def _compare_item_sequences(hand, identities, profile, items, observation, turns):
    """仅展开当前手里的一张后续牌。未知抽牌与换手在重新截图后处理。"""
    if not any(r.get("item_gain") for _, r, _ in hand):
        return
    spent = observation.get("spent_item_uses", {})
    def value(r):
        return r.get("direct_score", 0) + r.get("impression", 0) * turns + r.get("persistent_score", 0)

    options = []
    for key, roles, _ in hand:
        after = roles.get("after")
        if not after or (after.get("stamina") is not None and after["stamina"] <= 0):
            continue
        points = value(roles)
        linked = roles["item_gain"]
        uses = observation["battle_state"].get("card_uses_remaining")
        if (roles["returns_use"] or (uses is not None and uses > 1)) and not roles["changes_hand"]:
            remaining = available_battle_items({**observation, "battle_items": items, "spent_item_uses": Counter(spent) + Counter(roles["item_uses"])})
            continuations = []
            for other, _, _ in hand:
                if key != other:
                    tail = _card_roles(identities[other], after, profile, (), items=remaining)
                    if tail and (tail["after"].get("stamina") is None or tail["after"]["stamina"] > 0):
                        continuations.append((value(tail), tail["item_gain"]))
            gain, uses_item = max(continuations, default=(0, False))
            points += gain
            linked |= uses_item
        options.append((points, linked, roles))
    best = max((p for p, _, _ in options), default=0)
    for points, linked, roles in options:
        if linked and points == best and points > 0:
            roles["item_sequence"] = points


def _boosting_drink(drinks, profile, values, items, identity, automatic):
    """只提前用能提高下一张牌联动得分的瓶。饮料生效后再读手牌。"""
    best_gain, slot = 0, None
    metric = "style_play" if profile.get("style") else "direct_score"
    baseline = _card_roles(identity, values, profile, (), items=items)
    without = _card_roles(identity, values, profile, ())
    if not baseline:
        return None
    # 回合被动的剩余次数在 HUD 不可见；只有不限次的被动可单独构成消耗饮料的理由。
    repeatable = {k: v for k, v in automatic.items() if v and _item_effect(v[0]) and _item_effect(v[0])[3] is None}
    card_face = identity.get("effective_effect_dsl") or identity.get("reference_effect_dsl") or {}
    for bottle in drinks:
        face = bottle.get("identity") or {}
        actions = (face.get("reference_effect_dsl") or {}).get("actions", "")
        if (not face.get("catalog_id") or bottle.get("slot") not in (1, 2, 3, 4) or actions not in profile["drink_effects"]
                or not re.fullmatch(r"(?:(?:genki|motivation|goodImpressionTurns|concentration|goodConditionTurns|perfectConditionTurns)\+=\d+(?:; genki\+=\d+)?|setStance\((?:strength2?|preservation)\); (?:fullPowerCharge|halfCostTurns)\+=\d+)", actions)):
            continue
        after = values.copy()
        if profile.get("style"):
            after["style"] = profile["style"]
        if "setStance" in actions and after.get("stance") in (None, "fullPower"):
            continue
        _evaluate(_statements(actions), after, Counter())
        boosted = _card_roles(identity, after, profile, (), items=items)
        if not boosted:
            continue
        passive = _turn_item_advantage(repeatable, baseline["after"], boosted["after"], identity, card_face) if repeatable else 0
        if not boosted["item_gain"] and passive <= 0:
            continue
        # 只比较当前牌的即时估值，不带入手牌排序时附加的后续牌价值。
        gain = boosted[metric] - baseline[metric] + passive
        alone = _card_roles(identity, after, profile, ())
        if alone and without and gain <= alone[metric] - without[metric]:
            continue
        if gain > best_gain:
            best_gain, slot = gain, bottle["slot"]
    return slot


def _battle_values(observation):
    state = observation.get("battle_state") or {}
    fields = state.get("fields") or {}
    values = {b["key"]: b.get("value") for b in state.get("buffs", []) if b.get("key")}
    values.update({key: (fields.get(key) or {}).get("value") for key in ("genki", "stamina", "score")})
    anomaly = state.get("anomaly") or {}
    stance = (anomaly.get("stance") or {}).get("value") or state.get("stance")
    stage = (anomaly.get("stance_stage") or {}).get("value")
    values.update(stance=stance + "2" if stage == 2 and stance in ("strength", "preservation") else stance,
                  heldCards=(anomaly.get("held_cards_count") or {}).get("value"),
                  fullPowerCharge=(anomaly.get("full_power_charge") or {}).get("value"),
                  nextStance=(anomaly.get("next_stance") or {}).get("value"),
                  nextStanceTurns=(anomaly.get("transition_after_turns") or {}).get("value"))
    multiplier = (fields.get("attribute_multiplier_percent") or {}).get("value")
    peak = observation.get("peak_attribute_multiplier_percent")
    if multiplier and peak:
        values["relativeMultiplier"] = min(1, multiplier / peak)
    values["attribute"] = (fields.get("attribute") or {}).get("value")
    values["maxStamina"] = observation.get("max_stamina")
    turns = (fields.get("turns_remaining") or {}).get("value")
    values["turnsRemaining"] = turns
    values["visible_hand_ids"] = Counter((card.get("identity") or {}).get("base_source_id")
                                        for card in observation.get("cards") or () if card.get("in_hand_region"))
    return values


def _policy_identity(card):
    """牌名已确认但强化不明时，只在出牌估值中使用普通版，保留原始观测。"""
    identity = (card or {}).get("identity") or {}
    if identity.get("status") != "base_match_variant_unresolved":
        return identity
    source = identity.get("base_source_id")
    face = identity.get("base_effect_dsl")
    if identity.get("database_name") == identity.get("base_name") and identity.get("database_name"):
        source = identity.get("source_id")
        face = identity.get("reference_effect_dsl")
    if source is None or not face:
        return identity
    return {**identity, "status": "matched", "card_id": f"skill_card_{source:04d}", "source_id": source,
            "effective_effect_dsl": face, "estimated_base": True}


def choose_retrieved_card(candidates, selection, profile, observation):
    """按黑醋汁生效后的费用和当前回合评估取回的牌；版本不明时取最低收益。"""
    values = _battle_values(observation)
    if not values["turnsRemaining"] or values.get("stamina") is None or values["stamina"] <= 2:
        return None
    values.update(stamina=values["stamina"] - 2, nullifyCostCards=2, doubleCostTurns=1)
    items = available_battle_items(observation)
    best, best_rank = None, (0, 0)
    for candidate in candidates:
        key = candidate.get("catalog_id")
        keys = [key] if key else selection.skill_versions.get(candidate.get("base_name"), ())
        scores = []
        for key in keys:
            row = selection.rows.get(key)
            if not row:
                break
            identity = {"status": "matched", "card_id": key, "reference_effect_dsl": row}
            roles = _card_roles(identity, values, profile, (), items=items)
            if not roles:
                break
            scores.append((roles.get("style_play", 0), int(roles["returns_use"])))
        else:
            rank = min(scores, default=(0, 0))
            if rank > best_rank:
                best, best_rank = candidate, rank
    return best


def possible_item_uses(profile, observation, card):
    """推荐或兜底出牌同样记账。无法识别时，所有可能触发的限次道具均保留一次不确定性。"""
    items = available_battle_items(observation)
    values = _battle_values(observation)
    roles = _card_roles(_policy_identity(card), values, profile, (), items=items) if values["turnsRemaining"] else None
    return roles["item_uses"] if roles else None


def choose_battle_action(profile, observation):
    state = observation.get("battle_state") or {}
    fields = state.get("fields") or {}
    values = _battle_values(observation)
    turns = values["turnsRemaining"]
    layout = state.get("layout")
    if not profile or layout not in profile["layouts"] or not state.get("hud_present"):
        return {"action": "fallback", "reason": "战斗界面未确认"}
    if type(turns) is not int or turns < 1:
        return {"action": "fallback", "reason": "剩余回合未读清"}

    final_drive = layout == "exam" and (observation.get("hif_last_round") or observation.get("hif_exam_round") == 3) and profile.get("style") == "drive"
    if final_drive:
        values["hif_final_drive"] = True
    relative = values.get("relativeMultiplier")
    peak_window = final_drive and relative is not None and relative >= .85
    hand = []
    identities = {}
    items = available_battle_items(observation)
    unknown = []
    drive_requirements = []
    visible = [c for c in observation.get("cards") or () if c.get("in_hand_region")]
    for card in visible:
        identity = _policy_identity(card)
        roles = _card_roles(identity, values, profile, observation.get("item_impression_thresholds", []),
                            observation.get("item_card_triggers", []), items)
        face = identity.get("effective_effect_dsl") or identity.get("reference_effect_dsl") or {}
        if roles and observation.get("automatic_item_effects") and not roles["returns_use"]:
            roles["turn_item_advantage"] = _turn_item_advantage(
                observation["automatic_item_effects"], values, roles["after"], identity, face)
        if roles is not None:
            drive_requirements.extend(int(n) for n in re.findall(r"motivation(?:>=|-=)(\d+)", face.get("conditions", "") + ";" + face.get("cost", "")))
        if not card.get("available"):
            continue
        if roles is None or not card.get("candidate_id"):
            position = 1 + sum((other.get("box") or [0])[0] < (card.get("box") or [0])[0] for other in visible)
            unknown.append(identity.get("observed_name") or f"左起第{position}张（未读到牌名）")
        else:
            identities[card["candidate_id"]] = identity
            hand.append((card["candidate_id"], roles, card.get("label") == "suggestions"))

    if profile.get("style"):
        # 尚可行动时只比较本手另一张已识别牌；新抽到的牌在执行后重新识别。
        for key, roles, _ in hand:
            if (peak_window and 2 <= turns <= 3 and roles.get("uses_guard") and not roles.get("returns_use")
                    and values["genki"] is not None and roles["after"].get("genki") is not None):
                # 临近结束时按剩余回合减半预留元气，避免假定此后每回合都能再抽到转分牌。
                loss = max(0, values["genki"] - roles["after"]["genki"])
                roles["style_play"] += loss * (turns - 1) / 2
            if not roles or roles["changes_hand"]:
                continue
            if not roles["returns_use"] and (state.get("card_uses_remaining") or 0) < 2:
                continue
            remaining_items = available_battle_items({**observation, "battle_items": items,
                                                       "spent_item_uses": Counter(observation.get("spent_item_uses", {})) + Counter(roles["item_uses"])})
            followups = (_card_roles(identities[other], roles["after"], profile, (), items=remaining_items)
                         for other, usable, _ in hand if other != key and usable)
            roles["style_play"] += max((max(0, r.get("style_play", 0)) for r in followups if r), default=0)
            if roles["returns_use"] and (roles["style_play"] > 0 or roles["cycle"]):
                roles["style_play"] += .1
    else:
        _compare_item_sequences(hand, identities, profile, items, observation, turns)

    drive = values.get("motivation")
    def productive(roles):
        if profile.get("style"):
            return roles.get("style_play", 0) > 0
        return any(roles.get(key, 0) > 0 for key in ("impression", "impression_score", "engine", "extend", "direct_score", "persistent_score"))
    useful = sum(productive(r) for _, r, _ in hand)
    remaining = state.get("card_uses_remaining")
    # HUD 通常没有总次数。只有手牌可核实、没有可见追加次数标志时才允许按手牌判断。
    needs_extra = remaining == 1 if remaining is not None else not unknown and "additionalCardUses" not in values
    hand_tests = {"weak": bool(visible) and not unknown and not useful,
                  "needs_extra_use": needs_extra and not observation.get("extra_drink_used"),
                  "sustained_drive": bool(drive_requirements or any(r.get("drive_score") for _, r, _ in hand)
                                          or any("+=genki*" in v for variants in items.values() for v in variants)),
                  "needs_drive": drive is not None and any(drive < n for n in drive_requirements),
                  "unlock_drive": drive is not None and any(drive < n <= drive + 3 for n in drive_requirements)}
    stance = values.get("stance")
    charge = values.get("fullPowerCharge")
    good = values.get("goodConditionTurns")
    anomaly = state.get("anomaly") or {}
    held = (anomaly.get("held_cards_count") or {}).get("value")
    capacity = (anomaly.get("held_cards_capacity") or {}).get("value")
    hand_tests.update(can_hold=stance in ("none", "preservation", "strength", "strength2") and
                      held is not None and capacity is not None and held < capacity,
                      need_good=good is None or good <= 1,
                      perfect_window=bool(good and not values.get("perfectConditionTurns")),
                      enter_strength=stance in ("none", "preservation", "preservation2", "leisure"),
                      enter_preservation=turns > 1 and stance in ("none", "strength", "strength2") and
                      (profile.get("style") == "preservation" or charge is not None and 8 <= charge < 10),
                      charge_window=charge is not None and charge < 10 and stance != "fullPower")
    for tag, role in (("conversion", "impression_score"), ("active_conversion", "active_conversion"), ("active", "active"), ("upgradable", "upgradable")):
        hand_tests[tag] = any(r.get(role, 0) > 0 for _, r, _ in hand)
    drinks = []
    for bottle in observation.get("drinks") or ():
        identity = bottle.get("identity") or {}
        role = profile["drink_effects"].get((identity.get("reference_effect_dsl") or {}).get("actions"))
        if layout in profile["drink_layouts"] and role and bottle.get("slot") in (1, 2, 3, 4) and identity.get("catalog_id"):
            drinks.append((bottle["slot"], {role: 1}, False))
    paid_uses = sum(productive(r) and not r.get("returns_use") for _, r, _ in hand)
    multiplier = (fields.get("attribute_multiplier_percent") or {}).get("value")
    peak = observation.get("peak_attribute_multiplier_percent") or multiplier
    if (layout == "exam" and multiplier and multiplier > 0 and profile.get("future_conversion_percent") is not None
            and needs_extra):
        _compare_conversion(hand, turns, multiplier, max(multiplier, peak), profile["future_conversion_percent"])
    limits = {"turns": turns, "genki": values["genki"], "impression": values.get("goodImpressionTurns"), "stamina": values["stamina"],
              "multiplier": multiplier, "peak_percent": multiplier * 100 // peak if multiplier is not None and peak else None, "useful_cards": paid_uses}
    eligible = []
    next_card = None
    next_candidate = None
    for rule in profile["rules"]:
        if peak_window and rule["role"] == "double_active" and rule.get("next_card") == "repeatable_score" and 2 <= turns <= 3:
            rule = {**rule, "max_turns": 3, "reason": "末段高倍率，重复发动不消耗元气的转分牌"}
        if rule.get("once_per_battle") and rule["id"] in observation.get("used_drink_rules", ()):
            continue
        if any(limits[k[4:]] is None or (limits[k[4:]] < n if k.startswith("min_") else limits[k[4:]] > n)
               for k, n in rule.items() if k.startswith(("min_", "max_"))):
            continue
        if rule["role"] == "random_draw" and profile.get("scenario") == "HIF":
            # 末回合还有手牌空间时，先生成再比较。满手或牌名未读清时不消耗青汁。
            if not visible or unknown or len(visible) >= 5:
                continue
            if turns == 1:
                rule = {**rule, "hand": None, "reason": "末回合有空位，先用青汁生成强化 SSR 再比较得分"}
        if rule.get("hand") and not hand_tests[rule["hand"]]:
            continue
        if "remaining_card_uses" in rule and state.get("card_uses_remaining") != rule["remaining_card_uses"]:
            continue
        play = rule["action"] == "play_card"
        role = rule["role"]
        if role == "item_boost":
            if drinks and (items or observation.get("automatic_item_effects")):
                eligible.append((rule, None))
            continue
        matches = [c for c in (hand if play else drinks) if c[1].get(role, 0) > 0]
        if matches:
            preserve_limited = play and layout == "exam" and turns > 1 and role in {"output", "impression_score", "direct_score"}
            target, roles, _ = max(matches, key=lambda c: (c[1][role], c[1].get("turn_item_advantage", 0), c[1].get("affinity", 0),
                                                           preserve_limited and not c[1].get("single_use"), c[2]))
            eligible.append((rule, target))
            if play:
                next_card = roles
                next_candidate = target
                break
    for rule, target in eligible:
        if rule["role"] == "item_boost":
            if not next_card:
                continue
            target = _boosting_drink(observation["drinks"], profile, values, items, identities[next_candidate], observation.get("automatic_item_effects", {}))
            if target is None:
                continue
        if rule["role"] in {"strength_drink", "strength_two", "extend_drink"}:
            if not next_card:
                continue
            after = {**values, "style": profile["style"]}
            if rule["role"] == "extend_drink":
                after["stamina"] -= 2
                after["doubleCostTurns"] = 1
            else:
                change_stance("strength2" if rule["role"] == "strength_two" else "strength", after, Counter())
                if rule["role"] == "strength_two":
                    after["halfCostTurns"] = 1
            plan = _card_roles(identities[next_candidate], after, profile, (), items=items)
            if not plan or rule["role"] != "extend_drink" and plan["direct_score"] <= next_card["direct_score"]:
                continue
        if rule.get("next_card") and (next_card or {}).get(rule["next_card"], 0) <= 0:
            continue
        if final_drive and next_card and rule["action"] == "use_drink":
            if rule["role"] == "double_active" and turns > 1:
                if (not next_card.get("uses_guard") or not values["genki"]
                        or (next_card["after"].get("genki") or 0) < values["genki"]):
                    continue
            if (rule["role"] == "shield_drink" and rule.get("next_card") == "uses_guard"
                    and turns > 2 and relative is not None and not peak_window and (values["stamina"] or 0) > 10):
                continue
        if next_card and rule["action"] == "use_drink" and rule["role"] in {"boost", "double_active"}:
            # 两种饮料都固定扣二体力；按用瓶后的费用复算，避免把计划中的得分牌卡成不可用。
            if values["stamina"] is None:
                continue
            cost_buff = "halfCostTurns" if rule["role"] == "boost" else "doubleCostTurns"
            after_drink = {**values, "stamina": values["stamina"] - 2, "genki": values.get("genki") or 0, cost_buff: 1}
            if not _card_roles(identities[next_candidate], after_drink, profile, (), items=items):
                continue
        if rule["action"] == "use_drink" and rule["role"] == "impression_score" and (next_card or {}).get("extra_impression", 0) > 0:
            # 先打叠层且返还行动的牌。用瓶窗口仍在，操作后重新读数。
            continue
        tracking = {"possible_item_uses": next_card["item_uses"]} if rule["action"] == "play_card" and items and next_card else {}
        reason = rule["reason"]
        if rule["role"] == "style_play":
            reason = f"{profile['effect']}，剩余 {turns} 回合，{reason}"
        if rule["action"] == "play_card" and identities[target].get("estimated_base"):
            reason += f"（{identities[target]['base_name']}，强化未知，按普通版估算）"
        elif rule["action"] == "play_card" and identities[target].get("effect_resolution") == "catalog_extra_upgrade":
            reason += f"（{identities[target]['observed_name']}，按卡库强化牌面估算）"
        return {**tracking, "action": rule["action"], "candidate_id" if rule["action"] == "play_card" else "slot": target,
                "rule_id": rule["id"], "reason": reason}
    if unknown:
        reason = "可用牌的身份或效果未核实：" + "、".join(unknown)
    elif not hand:
        reason = "未检测到可用手牌"
    elif not any(roles for _, roles, _ in hand):
        reason = "可用牌的费用、条件或二次选牌不满足策略要求"
    else:
        reason = "已识别手牌，当前没有命中出牌规则"
    return {"action": "fallback", "reason": reason}
