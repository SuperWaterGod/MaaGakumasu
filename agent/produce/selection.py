"""培育奖励与持有卡选择。输入是已识别的库 ID，输出档位和简短理由。"""

import re
import json
import unicodedata
from pathlib import Path
from functools import lru_cache
from collections import Counter, defaultdict

from .resources import REWARD_RULES_NAME, data_directory
from .deck_build import DeckOutput, score_terms, direct_actions
from .item_effects import item_opportunities

RESOURCES = {
    "goodConditionTurns": "good", "perfectConditionTurns": "perfect", "concentration": "focus",
    "motivation": "drive", "genki": "guard", "fixedGenki": "guard", "goodImpressionTurns": "impression",
    "fullPowerCharge": "charge", "cardUsesRemaining": "extra", "turnsRemaining": "extend",
    "stamina": "heal", "fixedStamina": "heal",
}
LABELS = dict(good="好调", perfect="绝好调", focus="集中", drive="干劲", guard="元气", impression="好印象",
              charge="全力值", fire="强气", ice="温存", delayed_ice="下回合温存", switch_score="直接切换成长",
              focus_score="集中转分", guard_score="元气转分", impression_score="好印象转分", full_score="全力输出",
              charge_score="累计全力值转分", score="得分", draw="抽牌", extra="追加行动", extend="延长回合", heal="回复体力", hold="保留手牌")
LABELS.update(score_buff="增分", double_effect="重复发动", upgrade_hand="强化手牌", retrieve_intrinsic="抽固有牌",
              exchange_hand="换手", random_ssr="生成强化 SSR")
NO_MATCH = (0, "")


def debug_choice(capture, context, image, operation, choice):
    """临时调试截图。稳定后可移除此函数及调用点，评分和点击均独立。"""
    if capture.save_screenshots:
        capture.record("selection_debug", image=image, context=context, save_frame=True, operation=operation, choice=choice)


@lru_cache(maxsize=1)
def rules():
    path = data_directory(Path(__file__).resolve().parents[2]) / REWARD_RULES_NAME
    return json.loads(path.read_text(encoding="utf-8"))


def stage_item_effect(row):
    """优先使用当前数据库的效果，缺文时按游戏主表 ID 补全。"""
    if row.get("effects"):
        return row["effects"]
    fallback = rules().get("missing_stage_item_effects", {})
    return next((fallback[g["id"]] for g in row.get("game_keys", ()) if g.get("table") == "ProduceItem" and g.get("id") in fallback), "")


def face_roles(row, actions=None):
    if actions is None:
        actions = row.get("actions", "")
    direct = direct_actions(actions)
    roles = {}
    for name, value in re.findall(r"(?<![\w.])(\w+)\+=(\d+(?:\.\d+)?)(?=\s*(?:;|$))", direct):
        if name in RESOURCES:
            roles[RESOURCES[name]] = float(value)
    fixed, _, scales = score_terms(direct)
    if fixed:
        roles["score"] = fixed
    roles.update(scales)
    # 如「思い出し笑い」先加好印象，单凭本牌就满足紧接着的干劲条件。
    own_gate = re.fullmatch(r"(\w+)\+=(\d+);\s*if:\1>=(\d+)\s*\{\s*(\w+)\+=(\d+)\s*\}", actions)
    if own_gate and int(own_gate[2]) >= int(own_gate[3]) and own_gate[4] in RESOURCES:
        roles[RESOURCES[own_gate[4]]] = int(own_gate[5])
    for stance, role in (("strength", "fire"), ("preservation", "ice")):
        if re.search(rf"setStance\({stance}2?\)", direct):
            roles[role] = 1
    focus = re.search(r"concentrationMultiplier=([\d.]+)", direct)
    if focus and "score+=" in direct:
        roles["focus_score"] = float(focus[1])
    full = re.search(r"if:isFullPower\s*\{\s*score\+=(\d+)", actions)
    if full or row.get("conditions") == "if:isFullPower" and "score" in roles:
        roles["full_score"] = int(full[1]) if full else roles["score"]
    if re.search(r"at:turn\s*\{\s*setStance\(preservation2?\)", actions):
        roles["delayed_ice"] = 1
    if re.search(r"at:stanceChanged\s*\{\s*if:isDirectEffect[^{}]*\{\s*target:this\s*\{\s*g\.score", row.get("effects", "")):
        roles["switch_score"] = 1
    for pattern, role in ((r"\bdrawCard\b", "draw"), (r"\bhold(?:Selected|ThisCard)\b", "hold")):
        if re.search(pattern, direct):
            roles[role] = 1
    return roles


def song_identity(data, idol, song):
    """按实际偶像定位歌曲；完整标题后的皮肤附加文案不参与卡片身份。"""
    def key(value):
        return "".join(unicodedata.normalize("NFKC", value or "").split())

    matches = []
    decorated = []
    if idol and song:
        observed = "".join(char for char in key(song) if char.isalnum())
        for rarity, singers in rules()["song_index"].items():
            for row in data.get(rarity, []):
                if key(idol) not in (key(row.get("偶像名称")), key(row.get("偶像中文"))):
                    continue
                pid = singers.get(key(row["偶像名称"]), {}).get(key(row["歌曲名称"]))
                names = (key(row["歌曲名称"]), key(row.get("歌曲中文")))
                if key(song) in names:
                    matches.append((pid, row))
                    continue
                # 选卡 OCR 可包含标题后方的皮肤名。仅接受完整标题前缀，按最长标题消除包含关系。
                titles = ["".join(char for char in name if char.isalnum()) for name in names if name]
                lengths = [len(title) for title in titles if title and observed.startswith(title)]
                if lengths:
                    decorated.append((max(lengths), pid, row))
    if matches:
        return matches[0] if len(matches) == 1 else (None, {})
    if decorated:
        longest = max(length for length, _, _ in decorated)
        matches = [(pid, row) for length, pid, row in decorated if length == longest]
    return matches[0] if len(matches) == 1 else (None, {})


# ProduceCustomizeItem 同名动物的触发条件随颜色变化。按颜色和父形态核对，不能只看动物名。
HIF_BRANCHES = {
    "赤": {"くま": "课程", "人形": "商店", "ロボ": "差し入れ", "もじゃ": "外出"},
    "緑": {"インコ": "课程", "うさぎ": "商店", "くま": "差し入れ", "人形": "外出"},
    "黄": {"ロボ": "课程", "もじゃ": "商店", "インコ": "差し入れ", "うさぎ": "外出"},
}
HIF_UPGRADES = {
    "课程": {"花": "自选饮料", "リボン": "换牌", "羽": "高稀有度选牌"},
    "商店": {"花": "饮料折扣", "リボン": "强化折扣", "メダル": "删牌折扣", "羽": "购卡折扣"},
    "差し入れ": {"花": "换牌", "リボン": "高稀有度选牌", "メダル": "全牌组换牌", "羽": "强化选牌"},
    "外出": {"花": "换牌", "リボン": "复制", "メダル": "强化", "羽": "删牌"},
}


def hif_item_options(current, upgrade):
    """按父形态生成本次可选名称。仅用于比较面板候选，不推断未出现的选项。"""
    if not upgrade:
        return {"ポーチ(赤)": "回复体力", "ポーチ(緑)": "P 点", "ポーチ(黄)": "饮料"}
    match = re.fullmatch(r"(.+)\(([赤緑黄])\)", current)
    if not match:
        return {}
    shape, color = match.groups()
    branches = HIF_BRANCHES[color]
    if shape == "ポーチ":
        return {f"{animal}({color})": action for animal, action in branches.items()}
    if shape not in branches:
        return {}
    return {prefix + current: benefit for prefix, benefit in HIF_UPGRADES[branches[shape]].items()}


def choose_hif_item(current, candidates):
    """精简模式与无法确定流派或候选时的固定偏好。"""
    if not current:
        preferred = ("ポーチ(赤)", "痛包(红)", "痛包(紅)")
    elif current.startswith(("ポーチ", "痛包")):
        preferred = ("くま(", "熊(")
    else:
        preferred = ("羽くま(", "羽熊(")
    return next((i for i, name in enumerate(candidates) if name.startswith(preferred)), 0)


class SelectionPolicy:
    def __init__(self, catalog, effect, idol_id, scenario):
        self.catalog = catalog
        self.effect = effect
        self.idol_id = idol_id
        self.scenario = scenario
        self.snapshot_matches = catalog.hashes == rules()["catalog_sha256"]
        self.rows = {key: row for key, (_, row) in catalog.ids.items()}
        self.roles = {key: face_roles(row) for key, row in self.rows.items()}
        self.intrinsics = {key for key, row in self.rows.items() if self.snapshot_matches and idol_id and
                           catalog.ids[key][0] == "skill_card" and row.get("pIdolId") == idol_id}
        # 开局没见过牌面时，只采用该歌曲所有可能固有版本共有的费用。
        costs = [dict(self.typed_cost(key)) for key in self.intrinsics]
        self.common_costs = {role: min(cost.get(role, 0) for cost in costs) for role in costs[0]} if costs else {}
        self.owned = set()
        # 永久牌的已确认张数下限。战斗手牌可能临时生成或强化，只用来识别效果。
        self.deck_copies = Counter()
        self.deck_families = Counter()
        self.build = rules().get("deck_builds", {}).get(effect, {})
        order = rules()["card_edits"]["upgrade_rarity_order"]
        self.upgrade_priority = {rarity: len(order) - index for index, rarity in enumerate(order)}
        self.supply = {}
        self.peak_impression = 0
        self.full_power_seen = False
        self.item_triggers = {}
        self.attributes = {}
        self.health = None
        self.upgrades = {}
        self.skill_versions = defaultdict(list)
        families = defaultdict(dict)
        for key, row in self.rows.items():
            if catalog.ids[key][0] == "skill_card":
                self.skill_versions[row["name"].rstrip("+")].append(key)
            for game in row.get("game_keys", []):
                if game["table"] == "ProduceCard":
                    families[game["id"]].setdefault(game.get("upgradeCount", 0), set()).add(key)
        for versions in families.values():
            if len(versions.get(1, ())) == 1:
                for key in versions.get(0, ()):
                    self.upgrades[key] = next(iter(versions[1]))

        self.output = DeckOutput(self)
        # HIF 的转分来源按永久牌统计。生成牌只用于判断母牌的用途，不计入持有张数。
        self.conversion_role = {"理性·干劲": "guard_score", "理性·好印象": "impression_score"}.get(effect) if scenario == "HIF" else None
        self.conversion_cards = set()
        self.conversion_generators = set()
        if self.conversion_role:
            skills = {k: self.rows[k] for versions in self.skill_versions.values() for k in versions}
            # 基础牌和低于一倍的附带转分不占主力名额。生成牌可反复入手，单独评估。
            outputs = {row["id"] for k, row in skills.items() if self.conversion_role in self.roles[k] and "id" in row}
            self.conversion_cards = {k for k, row in skills.items() if row.get("sourceType") != "default"
                                     and self.roles[k].get(self.conversion_role, 0) >= 1}
            for key, row in skills.items():
                if any(int(n) in outputs for n in re.findall(r"addCardToTopOfDeck\((\d+)\)", row.get("actions", ""))):
                    self.conversion_generators.add(key)

    def conversion_count(self):
        """只统计永久牌，同名算一种，未核验版本时要求全版本都符合条件。"""
        sources = self.conversion_cards | self.conversion_generators
        return sum(1 for name, count in self.deck_families.items()
                   if count and self.skill_versions.get(name) and sources.issuperset(self.skill_versions[name]))

    def choose_hif_item(self, current, candidates, upgrade):
        """沿用流派奖励的目标和持有记录，按缺牌、强化、补给需求排列预选拔道具。"""
        goals = rules()["profiles"].get(self.effect)
        if not goals:
            return None
        # 名称 OCR 已做 NFKC。基础形态的汉化别名来自奖励库，未知动物名不猜测。
        aliases = {"痛包(红)": "ポーチ(赤)", "痛包(绿)": "ポーチ(緑)", "痛包(黄)": "ポーチ(黄)"}
        options = hif_item_options(aliases.get(current, current), upgrade)
        candidates = [aliases.get(name, name) for name in candidates]
        choices = {options[name]: i for i, name in enumerate(candidates) if name in options and candidates.count(name) == 1}
        if not choices:
            return None

        core = self.build.get("cards", {})
        needs_upgrade = any(count and key in self.upgrades and core.get(self.rows[key]["name"].rstrip("+"), {}).get("upgrade")
                            for key, count in self.deck_copies.items())
        target = max(goals, key=lambda goal: goal["grade"])["role"]
        if target not in LABELS:
            return None
        # 专门的转分牌缺失时优先增加选牌机会。通用增益流派优先补给，避免把随机饮料当作必得核心牌。
        missing = target.endswith("_score") and not any(
            target in self.roles[key] for key in self.owned if self.catalog.ids[key][0] == "skill_card"
        )
        if target == self.conversion_role:
            missing = not self.conversion_count()
        if needs_upgrade:
            reason = "已有待强化的流派核心牌"
            order = ("P 点", "回复体力", "饮料", "商店", "外出", "课程", "差し入れ",
                     "强化折扣", "强化", "强化选牌", "复制", "自选饮料", "删牌折扣", "删牌")
        elif missing:
            reason = f"尚未识别到{LABELS[target]}牌"
            order = ("P 点", "饮料", "回复体力", "差し入れ", "商店", "课程", "外出",
                     "购卡折扣", "强化选牌", "高稀有度选牌", "全牌组换牌", "换牌", "强化折扣", "强化")
        else:
            reason = f"围绕{LABELS[target]}补充饮料或优化现有牌组"
            order = ("饮料", "P 点", "回复体力", "课程", "商店", "外出", "差し入れ",
                     "自选饮料", "饮料折扣", "复制", "删牌", "删牌折扣", "强化选牌", "高稀有度选牌")
        benefit = next((item for item in order if item in choices), next(iter(choices)))
        return choices[benefit], f"{self.effect} · {reason}，优先{benefit}"

    def observe(self, ids):
        for key in set(ids).intersection(self.rows) - self.owned:
            self.owned.add(key)
            if self.catalog.ids[key][0] == "skill_card" and not self.rows[key].get("conditions") and not self.typed_cost(key):
                for role, amount in self.roles[key].items():
                    self.supply[role] = max(amount, self.supply.get(role, 0))

    def observe_card_list(self, ids, unresolved_names=()):
        # 列表可能只展示可选子集。张数下限只取同屏合计，不能累加跨页、跨强化版本的峰值。
        counts = Counter(key for key in ids if key in self.rows)
        visible = self.family_counts(counts) + Counter(name for name in unresolved_names if name)
        previous = set(self.deck_copies)
        for name, total in visible.items():
            self.deck_families[name] = max(self.deck_families[name], total)
            versions = self.skill_versions.get(name, ())
            for key in versions:
                self.deck_copies[key] = max(self.deck_copies[key], counts[key])
            if sum(self.deck_copies[k] for k in versions) > self.deck_families[name]:
                # 两次观察的版本分布相互冲突，旧版本退回到只知牌名。
                for key in versions:
                    self.deck_copies[key] = counts[key]
        self.deck_copies += Counter()
        stale = previous - self.deck_copies.keys()
        if stale:
            self.refresh_supply(self.owned - stale)
        self.observe(counts)

    def refresh_supply(self, retained):
        self.owned.clear()
        self.supply.clear()
        self.observe(retained)

    def holdings(self):
        """每张永久牌只占一个名额，版本未知的余量按牌名提供给商店和构筑估算。"""
        known = self.family_counts(self.deck_copies)
        for key, count in sorted(self.deck_copies.items()):
            if count:
                yield {"catalog_id": key}, count
        for name, count in (self.deck_families - known).items():
            yield {"base_name": name}, count

    def observe_battle(self, observation):
        self.observe(card["identity"].get("card_id") for card in observation.get("cards") or () if card["identity"]["status"] == "matched")
        state = observation.get("battle_state") or {}
        self.full_power_seen |= state.get("stance") == "fullPower"
        if state.get("hud_present"):
            for buff in state.get("buffs") or ():
                if buff.get("key") == "goodImpressionTurns" and type(buff.get("value")) is int:
                    self.peak_impression = max(self.peak_impression, buff["value"])

    def add_card(self, key):
        self.deck_copies[key] += 1
        self.deck_families[self.rows[key]["name"].rstrip("+")] += 1
        self.observe([key])

    def acquired(self, key, base_name=None):
        """领取核验并离开原奖励页后才登记。饮料的实际保留以满栏界面为准。"""
        if not key and base_name in self.skill_versions:
            self.deck_families[base_name] += 1
            return
        if key not in self.rows or self.catalog.ids[key][0] == "drink":
            return
        if self.catalog.ids[key][0] == "skill_card":
            self.add_card(key)
            if self.snapshot_matches:
                for item in self.item_triggers:
                    event = rules()["p_item_events"][item]
                    if self.acquisition_event(event, key):
                        self.item_triggers[item] += 1
            return
        self.observe([key])
        if self.snapshot_matches and rules()["p_item_events"].get(key, {}).get("event") == "skill_acquired":
            self.item_triggers.setdefault(key, 0)

    def acquisition_event(self, event, key):
        if event["event"] != "skill_acquired" or event.get("fire_interval", 0) or "game_effect_tags" in event:
            return False
        for field, value in event.get("requires", {}).items():
            if field == "scenario" and value == self.scenario:
                continue
            if not field.endswith("_min") or self.attributes.get(field[:-4], -1) < value:
                return False
        tags = event.get("game_effect_tags_any", [])
        return not tags or bool(self.roles[key].keys() & set(tags))

    def forget_card(self, removed, base_name=None, *, preserve_family=False):
        self.peak_impression = 0
        name = self.rows[removed]["name"].rstrip("+") if removed in self.rows else base_name
        if name and not preserve_family:
            self.deck_families[name] = max(0, self.deck_families[name] - 1)
        elif not name and not preserve_family:
            self.deck_families.clear()
        if removed and self.deck_copies[removed] > 1:
            self.deck_copies[removed] -= 1
            return
        if removed or base_name:
            variants = {removed} if removed else set(self.skill_versions[base_name])
            if removed and not self.deck_copies[removed]:
                variants = set(self.skill_versions[name])
            retained = self.owned - variants
            for key in variants:
                self.deck_copies.pop(key, None)
        else:
            self.deck_copies.clear()
            retained = {k for k in self.owned if self.catalog.ids[k][0] == "p_item"}
        self.refresh_supply(retained)

    def typed_cost(self, key):
        return [(RESOURCES[name], int(n)) for name, n in re.findall(r"(\w+)-=(\d+)", self.rows[key].get("cost", ""))
                if name in RESOURCES and name != "stamina"]

    def apply_edit(self, operation, key, base_name):
        if operation == "copy":
            if key in self.rows:
                self.add_card(key)
            elif base_name:
                self.deck_families[base_name] += 1
            return
        if operation == "strengthen" and not key:
            # 强化列表只含可强化的版本。只有一个可能的基础版时才能确定版本迁移。
            possible = [v for v in self.skill_versions.get(base_name, ()) if v in self.upgrades]
            if len(possible) == 1:
                key = possible[0]
        self.forget_card(key, base_name, preserve_family=operation == "strengthen")
        if operation == "strengthen" and (upgraded := self.upgrades.get(key)):
            self.deck_copies[upgraded] += 1
            self.deck_families |= self.family_counts(self.deck_copies)
            self.observe([upgraded])

    def projected_supply(self, role):
        """按确认的永久副本估算整场资源来源；总使用机会封顶，不把临时手牌或条件追加算入预算。"""
        uses = Counter()
        for key, count in self.deck_copies.items():
            row = self.rows.get(key)
            gain = self.roles.get(key, {}).get(role, 0)
            if gain > 0 and row and not row.get("conditions") and not self.typed_cost(key):
                plays = 1 if row.get("limit") else self.build.get("repeatable_plays", 1)
                uses[gain] += count * plays
        remaining = self.build.get("exam_turns", 12)
        supply = 0
        for gain in sorted(uses, reverse=True):
            plays = min(remaining, uses[gain])
            supply += gain * plays
            remaining -= plays
        return supply

    def copy_target(self, name):
        return self.build.get("cards", {}).get(name, {}).get("copies", self.build.get("default_copies", 1))

    def at_copy_target(self, key, base_name=None):
        if key not in self.rows:
            return bool(base_name and self.deck_families[base_name] >= self.copy_target(base_name))
        if self.catalog.ids[key][0] != "skill_card":
            return False
        row = self.rows[key]
        name = row["name"].rstrip("+")
        return self.deck_families[name] >= (1 if row.get("unique") else self.copy_target(name))

    def usable(self, key):
        row = self.rows[key]
        hp_cost = re.fullmatch(r"stamina-=(\d+)", row.get("cost", ""))
        if hp_cost and self.health and self.health["current"] <= int(hp_cost[1]):
            return False
        def reachable(role):
            immediate = self.supply.get(role, 0)
            if role == "drive" and self.build:
                return max(immediate, self.projected_supply(role))
            return immediate

        if any(reachable(role) < cost for role, cost in self.typed_cost(key)):
            return False
        condition = row.get("conditions", "")
        if not condition:
            return True
        if condition in ("if:isFullPower", "if:isStrength", "if:isPreservation", "if:stance!=none"):
            return {"if:isFullPower": self.full_power_seen, "if:isStrength": "fire" in self.supply,
                    "if:isPreservation": "ice" in self.supply, "if:stance!=none": bool(self.supply.keys() & {"fire", "ice"})}[condition]
        threshold = re.fullmatch(r"if:(\w+)>=(\d+)", condition)
        if (threshold and threshold[1] == "goodImpressionTurns" and self.effect == "理性·好印象"
                and self.catalog.ids[key][0] == "skill_card" and self.peak_impression >= int(threshold[2])
                and any(self.roles.get(card, {}).get("impression", 0) > 0 for card in self.deck_copies)):
            return True
        return bool(threshold and reachable(RESOURCES.get(threshold[1])) >= int(threshold[2]))

    def exchange_score(self, key):
        """换牌必须选出一张时，优先舍弃障碍、基础牌及偏离流派的低收益牌。"""
        row = self.rows[key]
        name = row["name"].rstrip("+")
        roles = self.roles[key]
        if (key in self.conversion_generators or name in self.build.get("cards", {})
                or row.get("sourceType") in {"pIdol", "support"} or row.get("rarity") == "SSR"
                or roles.keys() & {"guard_score", "impression_score"}
                or roles.keys() & {"extra", "extend", "draw", "full_score", "charge_score", "focus_score", "switch_score"}):
            return NO_MATCH
        if row.get("sourceType") == "default":
            return (40 if row.get("upgraded") else 45), "优先换出基础牌"
        if row.get("sourceType") != "produce" or row.get("rarity") not in {"R", "SR"}:
            return NO_MATCH
        goals = {goal["role"] for goal in rules()["profiles"].get(self.effect, ())}
        if not goals:
            return NO_MATCH
        value, _ = self.evaluate(key, "receive")
        if roles and not roles.keys() & goals and not value:
            return 35, "换出非本流派的牌"
        if self.deck_families[name] > self.copy_target(name):
            return 30, "换出多余副本"
        return max(1, 20 - value // 5 - (5 if row.get("upgraded") else 0)), "保留核心牌，换出较低收益牌"

    def removal_score(self, key, operation):
        row = self.rows[key]
        if operation == "delete" and self.output.protects(key):
            return NO_MATCH
        if row.get("type") == "trouble" and not row.get("actions") and not row.get("effects"):
            return 82, "移除障碍牌"
        if operation == "exchange":
            return self.exchange_score(key)
        # 同费用或更便宜的纯得分牌已实见，才考虑舍弃基础得分牌。
        if row.get("sourceType") == "default" and set(self.roles[key]) == {"score"}:
            cost = re.fullmatch(r"cost-=(\d+)", row["cost"])
            for held in self.deck_copies:
                other = self.rows[held]
                price = re.fullmatch(r"cost-=(\d+)", other.get("cost", ""))
                if (cost and price and int(price[1]) <= int(cost[1]) and not other["conditions"]
                        and self.roles[held].get("score", 0) > self.roles[key]["score"]):
                    return 48, "已有更省费或同费的高分牌"
        return NO_MATCH

    def upgrade_score(self, key):
        row = self.rows[key]
        upgraded = self.upgrades.get(key)
        if not upgraded or not self.usable(upgraded):
            return NO_MATCH
        after = self.rows[upgraded]
        if all(row.get(field) == after.get(field) for field in ("cost", "conditions", "actions", "effects", "limit", "forceInitialHand")):
            return NO_MATCH
        grade, reason = self.evaluate(upgraded, "upgrade_result")
        if self.build.get("cards", {}).get(row["name"].rstrip("+"), {}).get("upgrade"):
            return max(grade, self.build["core_upgraded_grade"]), "强化流派核心牌"
        return (grade, "强化后" + reason) if grade else (1, "强化可改善卡面效果")

    def evaluate(self, key, operation="receive"):
        if key not in self.rows:
            return NO_MATCH
        row = self.rows[key]
        if operation in {"delete", "exchange"}:
            return self.removal_score(key, operation)
        if operation == "copy" and row.get("unique"):
            return NO_MATCH
        if operation == "strengthen":
            return self.upgrade_score(key)
        if operation in {"buy", "copy"} and self.at_copy_target(key):
            return NO_MATCH
        if not self.usable(key) or (operation not in ("upgrade_result", "battle_select") and row.get("unique") and key in self.owned
                                    and (operation != "buy" or self.catalog.ids[key][0] != "skill_card")):
            return NO_MATCH
        active_roles = set(self.supply)
        if self.full_power_seen:
            active_roles.add("can_enter_full")
        profile = self.effect
        if profile.startswith("非凡") and any("switch_score" in self.roles[k] for k in self.owned) and active_roles & {"fire", "ice"}:
            profile = "冰火"
        offers = self.roles[key]
        ranked = [NO_MATCH]
        kind = self.catalog.ids[key][0]
        if kind == "skill_card" and operation in {"receive", "buy", "copy", "upgrade_result"}:
            ranked.append(self.output.acquisition(key, operation))
        if kind == "drink":
            hp = re.search(r"fixedStamina-=(\d+)", row["actions"])
            if hp and self.health and self.health["current"] <= int(hp[1]):
                return NO_MATCH
            if self.scenario == "HIF":
                # 云端更新后库 ID 可能改变，只按当前库实际效果匹配。付费购买与免费领取分开判断。
                grades = rules().get("hif_drinks", {})
                for scope in (self.effect, self.effect.partition("·")[0], "common"):
                    match = grades.get(scope, {}).get(row["actions"])
                    if match:
                        # 通用低档饮料只参与免费领取和换瓶，保留 P 点购买确定收益。
                        if operation == "buy" and scope == "common" and match[0] < 50:
                            return NO_MATCH
                        return tuple(match)
                if operation == "buy":
                    return NO_MATCH
            case = rules()["drink_cases"].get(key, {}) if self.snapshot_matches else {}
            effect_grades = self.build.get("drink_grades", {})
            for role in case.get("roles", ()):
                if role in effect_grades:
                    ranked.append((effect_grades[role], f"饮料效果·{LABELS[role]}"))
            needs = case.get("requires")
            if needs in {"future_start_turns", "future_end_turns"}:
                offers = dict.fromkeys(case["roles"], 1)
            if "score_buff" in case.get("roles", []) and "score" in active_roles:
                ranked.append((53, "已有得分牌可用饮料增幅"))
            if "extra" in offers and self.owned and active_roles & {"score", "focus_score", "guard_score", "impression_score", "full_score"}:
                ranked.append((55, "追加行动可再打一张输出牌"))
        if kind == "p_item":
            # 只展开已确认时点和可支付的单层条件，其他复杂触发留给专项规则。
            trigger = re.fullmatch(
                r"at:(startOfStage|startOfTurn|endOfTurn|afterStartOfTurn) \{ (?:if:(\w+)>=(\d+) \{ ([^{}]+) \}|([^{}]+?))(?:; limit:\d+)? \}",
                stage_item_effect(row),
            )
            if trigger and (not trigger[2] or self.supply.get(RESOURCES.get(trigger[2]), 0) >= int(trigger[3])):
                offers = face_roles(row, trigger[4] or trigger[5])
        if kind == "drink" and self.health and self.health["current"] < self.health["max"] and offers.get("heal"):
            if operation != "buy" or self.health["current"] <= 8:
                ranked.append((10 if self.health["ratio"] < .4 else 5, "回复已损失的体力"))
        if kind == "skill_card" and operation in {"receive", "buy", "copy"}:
            for item, count in self.item_triggers.items():
                event = rules()["p_item_events"][item]
                if (not event["fire_limit"] or count < event["fire_limit"]) and self.acquisition_event(event, key):
                    ranked.append((72, "领取可触发" + self.catalog.display_name(item)))
        if kind == "p_item" and row.get("mode") == "stage":
            goals = {goal["role"] for goal in rules()["profiles"].get(profile, ())}
            for path, role in item_opportunities(stage_item_effect(row)):
                if role not in goals and role not in {"extra", "score_buff", "economy", "draw", "extend"}:
                    continue
                pile_gate = next((re.fullmatch(r"if:countCards\[deck \| discarded\]>=(\d+)", step) for step in path
                                  if step.startswith("if:countCards[deck | discarded]>=")), None)
                if pile_gate and sum(self.deck_families.values()) < int(pile_gate[1]):
                    continue
                conditional = any(step.startswith(("if:", "target:")) for step in path)
                grade = 22 if conditional else 36
                ranked.append((grade, ("条件触发可补" if conditional else "道具可补") + LABELS.get(role, "降费")))
        if kind == "p_item" and self.snapshot_matches:
            threshold = next((r["when"] for r in rules()["p_item_thresholds"] if r["id"] == key), None)
            if threshold and self.supply.get(threshold["resource"], 0) >= threshold["min"]:
                ranked.append((72, "已有" + LABELS[threshold["resource"]] + "来源，可触发道具"))
            event = rules()["p_item_events"].get(key, {})
            tags = event.get("game_effect_tags_any", [])
            if (event.get("event") == "skill_acquired" and tags and event["requires"] == {"scenario": self.scenario}
                    and any(g["role"] in tags for g in rules()["profiles"].get(profile, []))):
                ranked.append((56, "后续领取本流派卡可增加投票"))
        for goal in rules()["profiles"].get(profile, []):
            role = goal["role"]
            required = goal["requires_owned"]
            if role in offers and (all(self.projected_supply(r) >= n for r, n in required.items()) if isinstance(required, dict)
                                   else set(required) <= active_roles):
                grade = goal["grade"]
                if role in active_roles and operation != "upgrade_result":
                    grade = goal.get("owned_skill_grade", 30) if kind == "skill_card" else 30
                reason = f"补{LABELS[role]}"
                # 好印象牌附带的元气不能压过干劲或主力转分牌，其他联动仍独立评分。
                if (role == "guard" and kind == "skill_card" and self.conversion_role == "guard_score"
                        and operation in {"receive", "buy", "copy"} and offers.keys() & {"impression", "impression_score"}
                        and not offers.keys() & {"drive", "guard_score"}):
                    grade, reason = 25, "好印象牌仅附带元气"
                if kind == "skill_card" and goal.get("target_supply") and operation != "upgrade_result":
                    supply = self.projected_supply(role)
                    if supply < goal["target_supply"]:
                        grade = goal["under_target_grade"]
                        reason += f"（预计供给 {supply:g}/{goal['target_supply']}）"
                ranked.append((grade, f"{profile}·{reason}" if profile != self.effect else reason))
        demands = list(self.common_costs.items())
        for held in self.owned & self.intrinsics:
            demands.extend(self.typed_cost(held))
        for role, cost in demands:
            if role in offers and self.supply.get(role, 0) < cost:
                ranked.append((89, "补固有卡的" + LABELS[role] + "费用"))
        if self.snapshot_matches and self.idol_id:
            ranked.extend(self.song_matches(key, offers, operation))
        if operation in {"buy", "receive"} and (key in self.conversion_cards or key in self.conversion_generators):
            held = self.conversion_count()
            generated = key in self.conversion_generators
            if (held < 2 or generated) and not self.at_copy_target(key):
                grade = 89 if generated else (88 if not held else 79)
                ranked.append((grade, f"补{LABELS[self.conversion_role]}{'生成牌' if generated else '牌'}（已有 {held} 种）"))
        grade, reason = max(ranked, key=lambda match: match[0])
        if kind == "skill_card" and self.build and grade and operation == "receive" and self.at_copy_target(key):
            return min(grade, 25), "同名牌已够，优先补其他缺口"
        if (kind == "skill_card" and grade and operation in {"buy", "receive"} and row.get("upgraded")
                and self.build.get("cards", {}).get(row["name"].rstrip("+"), {}).get("upgrade") and not self.at_copy_target(key)):
            return max(grade, self.build["core_upgraded_grade"]), "补已强化的流派核心牌"
        return grade, reason

    def song_matches(self, key, offers, operation):
        skill = self.catalog.ids[key][0] == "skill_card"
        roles = set(offers)
        for source, tag in (("charge", "charge_card"), ("ice", "preservation_card")):
            if skill and source in roles:
                roles.add(tag)
        facts = {
            "ice_window": "ice" in self.supply, "missing_switch_source": "fire" not in self.supply,
            "can_enter_full": self.full_power_seen, "play_in_full": self.full_power_seen and self.usable(key),
            "cumulative_charge_positive": self.full_power_seen,
            "two_plays_in_full_reachable": self.full_power_seen and "extra" in roles and "score" in self.supply,
            "impression_positive": "impression" in self.supply, "direct_impression_increase": "impression" in self.roles[key],
            "drive_below_6": self.supply.get("drive", 0) < 6, "direct_drive_available": "drive" in self.supply,
            "impression_below_6": self.supply.get("impression", 0) < 6,
            "target_can_score": "score" in roles, "can_play_charge_card": "charge_card" in roles,
            "held_target_usable": "score" in self.supply, "has_future_triggers": skill,
            "cumulative_charge_below_10": not self.full_power_seen and 0 < self.supply.get("charge", 0) < 10,
            "threshold_reachable": self.supply.get("charge", 0) + offers.get("charge", 0) >= 10,
        }
        for rule in rules()["song_rules"]:
            held = self.owned.intersection(rule["held_any"])
            if self.idol_id != rule["pIdolId"] or not held:
                continue
            role = rule["role"]
            required = rule["requires_all"]
            if role == "named_target":
                if key not in rule["candidate_ids"] or operation not in {"receive", "buy", "upgrade_result"}:
                    continue
                facts["missing_target"] = key not in self.owned
                facts["can_retrieve_from_deck_or_discard"] = any(f"id({self.rows[key]['id']})" in self.rows[k].get("actions", "") for k in held)
                reason = "满足固有卡或道具的指定目标"
            else:
                if role not in roles:
                    continue
                source = {"charge_card": "charge", "preservation_card": "ice"}.get(role, role)
                facts["missing_target"] = source not in self.supply
                reason = "补固有联动所需的" + LABELS[source]
            if all(facts[f] for f in required):
                yield rule["grade"], reason

    def evaluate_candidate(self, candidate, operation):
        """牌名确认时按可适用版本的较低档位评估，保留实际版本未知。"""
        key = candidate.get("catalog_id")
        if key:
            return self.evaluate(key, operation)
        versions = self.skill_versions.get(candidate.get("base_name"), ())
        if operation == "strengthen":
            # 普通强化列表供玩家选可强化的牌，只比较基础版的强化收益。
            versions = [key for key in versions if not self.rows[key].get("upgraded")]
        grade, reason = min((self.evaluate(key, operation) for key in versions), default=NO_MATCH, key=lambda score: score[0])
        return (grade, f"{reason}（按牌名）") if grade else NO_MATCH

    def family_counts(self, copies):
        families = Counter()
        for key, count in copies.items():
            name = self.rows[key]["name"].rstrip("+") if key in self.rows else key
            families[name] += count
        return families

    def choose(self, candidates, operation, *, shop_estimate=False):
        """强化先看流派核心，再比较稀有度。删除只为超过目标的副本加分。"""
        # 只有实际打开持牌列表才登记。商店预估、奖励和战斗选牌不改变永久持有量。
        if operation in {"delete", "exchange", "strengthen", "copy"} and not shop_estimate:
            candidates = list(candidates)
            self.observe_card_list((c.get("catalog_id") for c in candidates),
                                   (c.get("base_name") for c in candidates if not c.get("catalog_id")))
        best = None
        best_rank = ()
        for candidate in candidates:
            grade, reason = self.evaluate_candidate(candidate, operation)
            key = candidate.get("catalog_id")
            row = self.rows.get(key, {})
            name = row["name"].rstrip("+") if row else candidate.get("base_name")
            priority = 0
            tie = ()
            if operation == "strengthen" and grade:
                versions = [key] if key else [v for v in self.skill_versions[name] if v in self.upgrades]
                rarity = min((self.rows[v]["rarity"] for v in versions), key=lambda r: self.upgrade_priority.get(r, 0))
                priority = self.upgrade_priority.get(rarity, 0)
                if self.build.get("cards", {}).get(name, {}).get("upgrade"):
                    priority += len(self.upgrade_priority)
                reason = f"{rarity} · {reason}"
            elif operation in {"delete", "exchange"} and name:
                versions = [key] if key in self.rows else self.skill_versions.get(name, ())
                count = self.deck_families[name]
                if (operation == "delete" and count > self.copy_target(name) and versions
                        and not any(self.rows[v].get("unique") or self.output.protects(v) for v in versions)
                        and (not row.get("upgraded") or self.deck_copies[key] > 1)):
                    duplicate_grade = rules()["card_edits"]["duplicate_delete_grade"]
                    if duplicate_grade > grade:
                        grade = duplicate_grade
                        reason = f"同名牌至少 {count} 张，移除一张"
                        tie = (not row.get("upgraded"), count)
                if grade:
                    cost = self.output.removal_cost(versions)
                    if operation == "exchange" and any(self.output.protects(v) for v in versions):
                        # 变换页必须交出一张牌。没有其他可换目标时，保留循环能力更强的牌。
                        priority, grade, tie = -1, 1, (-cost,)
                        reason = "必须变换，优先保留可循环的主力输出"
                    else:
                        grade = max(1, grade - cost)
            if operation == "receive" and self.conversion_role == "guard_score" and key and self.catalog.ids[key][0] == "skill_card":
                roles = self.roles[key]
                tie = (roles.get("guard_score", 0), roles.get("extra", 0), roles.get("drive", 0), roles.get("guard", 0),
                       not roles.keys() & {"impression", "impression_score"})
            rank = (priority, grade, tie, -candidate.get("price", 0), bool(key))
            stronger_conversion = False
            if (rank == best_rank and operation == "receive" and self.effect == "理性·好印象" and key
                    and best.get("catalog_id") and self.catalog.ids[key][0] == self.catalog.ids[best["catalog_id"]][0] == "skill_card"
                    and reason == best["reason"]):
                previous = self.roles[best["catalog_id"]]
                current = self.roles[key]
                # 只比较同样消耗或返还行动的牌。倍率来自无条件正文，不预支随机或条件追加段。
                stronger_conversion = (current.get("extra", 0) == previous.get("extra", 0)
                                       and current.get("impression_score", 0) > previous.get("impression_score", 0) > 0)
            if grade and (rank > best_rank or stronger_conversion):
                best_rank = rank
                best = {**candidate, "grade": grade, "reason": reason}
        return best

    def keep_drinks(self, bottles):
        """满栏先比较效果档位，同档再补不同用途并保留已勾选的实例。"""
        scores = {key: self.evaluate(key, "keep_drink") for key in {b[1] for b in bottles}}
        if len(bottles) <= 3 or not any(grade for grade, _ in scores.values()):
            return [], ""
        remaining = list(bottles)
        keep = []
        covered = set()
        for _ in range(3):
            def priority(bottle):
                grade, reason = scores[bottle[1]]
                return (grade, reason not in covered, bottle[2])
            best = max(remaining, key=priority)
            keep.append(best)
            covered.add(scores[best[1]][1])
            remaining.remove(best)
        return keep, scores[keep[0][1]][1]
