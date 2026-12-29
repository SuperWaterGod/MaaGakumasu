"""永久牌组的输出评估。只比较构筑收益，不推演战斗动作。"""

import re
from functools import lru_cache
from collections import Counter
from dataclasses import dataclass

# 只有正文直接给分的段参与保底估计。条件、预约、成长和生成牌由流派规则单独评价。
_SCALES = {
    "genki": "guard_score",
    "goodImpressionTurns": "impression_score",
    "cumulativeFullPowerCharge": "charge_score",
    "goodConditionTurns": "good_score",
    "motivation": "drive_score",
    "consumedGenki": "spent_guard_score",
    "stamina": "stamina_score",
    "cardsUsed": "plays_score",
}
_TARGET_USES = 6
_TARGET_REPEATABLE = 2


def direct_actions(text):
    """移除条件、目标和未来时点的块，只保留当前层的语句。"""
    while "{" in text:
        stripped = re.sub(r"[^;{}]*\{[^{}]*\}", "", text)
        if stripped == text:
            return ""
        text = stripped
    return text


@lru_cache(maxsize=4096)
def score_terms(direct):
    """解析加法和倍率，保留每段固定分与资源系数，未知表达式不截取前缀。"""
    fixed = hits = 0
    scales = Counter()
    for statement in direct.split(";"):
        if not statement.strip().startswith("score+="):
            continue
        terms = Counter()
        for term in statement.split("+=", 1)[1].split("+"):
            term = term.strip()
            if term.isdecimal():
                terms["fixed"] += int(term)
                continue
            match = re.fullmatch(r"(\w+|countCards\[[^\]]+\])(?:\*(\d+(?:\.\d+)?))?", term)
            if not match:
                break
            role = "removed_score" if match[1].startswith("countCards[") else _SCALES.get(match[1])
            if not role:
                break
            terms[role] += float(match[2] or 1)
        else:
            hits += 1
            fixed += terms.pop("fixed", 0)
            scales.update(terms)
    return fixed, hits, tuple(scales.items())


@dataclass(frozen=True)
class Output:
    strength: int
    repeatable: bool


def card_output(row, direct, roles):
    """用固定分、段数和流派转分潜力比较卡面。权重是选牌档位，不是预计实机分数。"""
    fixed, hits, scales = score_terms(direct)
    if not hits:
        return None
    # 多段可重复享受集中或成长，资源项按系数分档，避免把未来资源当成已有分数。
    scaling = sum(min(12, round(6 * factor)) for _, factor in scales)
    strength = fixed + 5 * (hits - 1) + scaling
    if roles.keys() & {"switch_score", "focus_score"}:
        strength += 8
    return Output(strength, not row.get("limit"))


class DeckOutput:
    """同名未知版本采用保守下限。付费购买、奖励选择和移除共用相同的缺口。"""

    def __init__(self, policy):
        self.policy = policy
        self.cards = {}
        for versions in policy.skill_versions.values():
            for key in versions:
                row = policy.rows[key]
                output = card_output(row, direct_actions(row.get("actions", "")), policy.roles[key])
                if output:
                    self.cards[key] = output

    def coverage(self):
        """每张可循环牌预留两次使用机会。凑足两个循环来源、约六次直接打分后降低补牌优先级。"""
        policy = self.policy
        uses = repeatable = peak = 0
        for candidate, count in policy.holdings():
            key = candidate.get("catalog_id")
            versions = [key] if key else policy.skill_versions.get(candidate["base_name"], ())
            if not versions or not all(v in self.cards and policy.usable(v) for v in versions):
                continue
            cycles = all(self.cards[v].repeatable for v in versions)
            peak = max(peak, min(self.cards[v].strength for v in versions))
            repeatable += count * cycles
            uses += count * (1 + cycles)
        return uses, repeatable, peak

    def protects(self, key):
        output = self.cards.get(key)
        if not output:
            return False
        uses, repeatable, _ = self.coverage()
        return uses - (1 + output.repeatable) < _TARGET_USES or (output.repeatable and repeatable <= _TARGET_REPEATABLE)

    def removal_cost(self, versions):
        """即使超过保留量，同档也优先舍弃不影响输出或只能用一次的副本。"""
        return max(
            (min(15, card.strength) + 10 * card.repeatable for key in versions if (card := self.cards.get(key))),
            default=0,
        )

    def acquisition(self, key, operation):
        policy = self.policy
        output = self.cards.get(key)
        # 理性保留原有的元气、好印象转分和生成牌目标，普通固定分不能代替它们。
        if not output or not policy.effect.startswith(("感性", "非凡", "冰火")):
            return 0, ""
        uses, repeatable, peak = self.coverage()
        need_cycle = output.repeatable and repeatable < _TARGET_REPEATABLE and operation != "upgrade_result"
        shortage = uses < _TARGET_USES and operation != "upgrade_result"
        # 普通弱输出不因缺牌就压过核心资源。高单次输出在循环成型后仍有价值。
        grade = 30 + min(32, output.strength)
        if shortage or need_cycle:
            grade += 16
        elif operation != "upgrade_result":
            grade += min(16, max(0, output.strength - peak))
        if need_cycle:
            grade += min(24, 3 * output.strength)
        if operation == "receive" and policy.at_copy_target(key):
            grade = min(grade, 45 if need_cycle else 25)
        reason = "补可循环输出" if need_cycle else "补直接输出"
        return min(grade, 86), f"{reason}（已确认循环来源 {repeatable} 张）"
