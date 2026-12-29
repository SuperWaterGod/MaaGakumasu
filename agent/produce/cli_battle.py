"""初、NIA 与 HIF 试镜观测、增量会话与单场执行控制。不注册动作或加载原生库。"""

import time
from itertools import permutations
from collections import Counter
from dataclasses import replace, dataclass

from .catalog import normalize_name, unique_card_prefix
from .onnx_effects import hand_operations
from .onnx_runtime import master_directory, validate_prediction

_STEPS = {1: 16, 2: 17, 3: 18}
_BUFFS = {
    "goodConditionTurns": "parameter_buff",
    "concentration": "lesson_buff",
    "perfectConditionTurns": "parameter_buff_multiple",
    "motivation": "aggressive",
    "goodImpressionTurns": "review",
}


class BattleConflict(ValueError):
    """观测不足或与当前会话冲突，本次建议无效。"""


class HistoryConflict(BattleConflict):
    """原生会话与已确认的实体记录不符，需要从同场断点重建。"""


def _single_key(rows, catalog_id, table):
    row = rows.get(catalog_id) or {}
    keys = [key for key in row.get("game_keys", ()) if key["table"] == table]
    if len(keys) != 1:
        raise BattleConflict(f"无法唯一绑定 {table} 记录 {catalog_id}")
    return keys[0]


def card_tier(card):
    """离手只清除支援强化，保留实体上的临时强化。"""
    return card["current_upgrade_count"] - len(card.get("support_upgrade_ids") or ())


def _names(row):
    return (normalize_name(n).rstrip("+") for n in (row.get("name"), row.get("name_zh_cn"), *row.get("aliases", ())) if n)


def _unique_prefix(rows, levels, prefix, key):
    matches = {k["id"] for row in rows.values() for k in row.get("game_keys", ())
               if k["table"] == "ProduceCard" and k["id"] in levels and any(name.startswith(prefix) for name in _names(row))}
    return matches == {key["id"]}


def _overlap_key(card, rows, levels=None):
    """优先使用完整名称或唯一前缀，只有文字不足时才核对插画。"""
    identity = card["identity"]
    if (identity.get("unknown_reason") in ("upgrade_not_visible_in_overlap", "inconsistent_upgrade_visibility", "extra_upgrade_markers")
            and (identity.get("name_similarity") == 1 or unique_card_prefix(identity))):
        return _single_key(rows, identity.get("database_card_id"), "ProduceCard")
    art = card.get("hand_art") or {}
    if (not art and levels and card.get("overlap_pixels") and card.get("title_roi")
            and identity.get("unknown_reason") == "low_confidence_or_ambiguous_name"):
        # 遮挡边沿可能只露出末字的一部分。只在本场实体中核对其余完整前缀，并要求首选候选一致。
        candidates = identity.get("candidates") or []
        x, _, width, _ = card["title_roi"]
        for token in card.get("ocr_results", ()):
            left, _, span, _ = token["box"]
            title = normalize_name(token["text"]).rstrip("+")
            if not candidates or len(title) < 4 or token["confidence"] < .8 or abs(left + span - x - width) > 4:
                continue
            if not normalize_name(candidates[0]["name"]).startswith(title[:-1]):
                continue
            best = _single_key(rows, candidates[0]["card_id"], "ProduceCard")
            if _unique_prefix(rows, levels, title[:-1], best):
                return best
    if (not card.get("overlap_pixels") or art.get("similarity", 0) < .70 or art.get("margin", 0) < .10
            or identity.get("unknown_reason") not in ("upgrade_not_visible_in_overlap", "low_confidence_or_ambiguous_name",
                                                     "shared_visible_prefix")):
        raise BattleConflict("手牌缺少可靠的卡图与标题证据")
    key = _single_key(rows, art.get("catalog_id"), "ProduceCard")
    prior = identity.get("database_card_id")
    if prior and _single_key(rows, prior, "ProduceCard")["id"] != key["id"]:
        raise BattleConflict("卡图与可见卡名冲突")
    names = tuple(_names(rows[art["catalog_id"]]))
    for token in card.get("ocr_results", ()):
        title = normalize_name(token["text"]).rstrip("+")
        confidence = token["confidence"]
        if confidence >= .85 and len(title) >= 4 and any(n.startswith(title[:4]) for n in names):
            return key
        if not levels or len(title) < 3:
            continue
        # 标题末端遮挡时只看可核实的前缀。更短的前缀须同时满足强卡图、库首选和场内唯一。
        if confidence >= .85 or (confidence >= .80 and len(title) >= 4 and art["margin"] >= .15):
            if _unique_prefix(rows, levels, title[:3], key):
                return key
        candidates = identity.get("candidates") or []
        if (len(title) >= 4 and .75 <= confidence < .95 and art["similarity"] >= .90 and art["margin"] >= .15 and candidates
                and _single_key(rows, candidates[0]["card_id"], "ProduceCard")["id"] == key["id"]
                and _unique_prefix(rows, levels, title[:2], key)):
            return key
    raise BattleConflict("重叠手牌标题未能核对卡图")


def _hand_card(card, rows, levels, estimates=None, *, known_ids=None):
    identity = card.get("identity") or {}
    support = int(bool(card.get("support_upgrade")))
    matched = identity.get("status") == "matched"
    extra = identity.get("effect_resolution") == "catalog_extra_upgrade" or identity.get("unknown_reason") == "extra_upgrade_markers"
    if matched:
        key = _single_key(rows, identity.get("card_id") or identity.get("database_card_id"), "ProduceCard")
    else:
        key = _overlap_key(card, rows, levels if levels is not None else known_ids)

    # 身份只有一个来源，等级则可由标题、已知实体或库版本估计。支援不计入永久等级。
    name, base = key["id"], key["upgradeCount"]
    possible = (levels or {}).get(name, ())
    estimate = (estimates or {}).get(name)
    if estimate not in possible:
        estimate = min(possible, key=lambda u: (abs(u - base), u), default=base)
    plus = identity.get("observed_plus_count")
    if extra and type(plus) is int and 0 <= plus <= base + 4:
        if not support:
            return (name, plus), 0
        layers = card.get("support_title_layers", 0)
        if not card.get("overlap_pixels") and (identity.get("ocr_confidence") or 0) >= .95:
            if 1 <= layers <= 4 and 0 <= plus - layers <= base:
                return (name, plus), layers
            if 1 <= plus - estimate <= 4 and (len(possible) == 1 or plus == estimate + 1):
                return (name, plus), plus - estimate
    if not matched or extra:
        return (name, estimate + support), support
    if card.get("support_edge") and possible == {base - 1}:
        support = 1
    return (name, base), min(support, base)


@dataclass(frozen=True)
class BattleFrame:
    """一次稳定观测的可见信息。实体和瓶位只对本帧有效。"""

    turn: int
    hand: tuple
    support: tuple
    candidates: tuple
    available: tuple
    drinks: tuple
    slots: tuple
    gauges: dict
    statuses: dict
    remaining: tuple = ()
    exchanges: tuple = ()
    visible_levels: tuple = ()
    drink_exchanges: tuple = ()
    confirmed_support: tuple = ()
    obscured: tuple = ()
    reliable_score: bool = False
    drink_moves: tuple = ()
    extra_turn_badge: bool | None = None

    @classmethod
    def read(cls, observed, rows, *, previous=None, levels=None, estimates=None, exam=None):
        state = observed["battle_state"]
        ring = state.get("turn_ring") or {}
        # 色环缺失时只接受原回合或下一回合。剩余数须与既有日程及属性或唯一倍率同时吻合。
        if not ring and previous:
            fields = state["fields"]
            left = fields.get("turns_remaining") or {}
            label = fields.get("attribute") or {}
            rate = fields.get("attribute_multiplier_percent") or {}
            count = left.get("value")
            if (left.get("status") == "observed" and (left.get("confidence") or 0) >= .95 and type(count) is int
                    and 0 < count <= len(previous.remaining) <= count + 1):
                expected = previous.remaining[-count]
                attr = {"Vo": 1, "Da": 2, "Vi": 3}.get(label.get("value"))
                if not label.get("value") and exam and rate.get("status") == "observed" and (rate.get("confidence") or 0) >= .95:
                    matches = [i for i, v in enumerate(exam["permil"], 1) if v == (rate.get("value") or 0) * 10]
                    attr = matches[0] if len(matches) == 1 else None
                elif label.get("status") != "observed" or (label.get("confidence") or 0) < .95:
                    attr = None
                if attr == expected:
                    ring = {"turn": previous.turn + len(previous.remaining) - count, "remaining_types": previous.remaining[-count:]}
        if state.get("layout") != "exam" or not state.get("hud_present") or not ring.get("turn"):
            raise BattleConflict("无法确认试镜画面和回合")
        cards = sorted((c for c in observed["cards"] if c.get("in_hand_region")), key=lambda c: c["box"][0])
        candidates = tuple(c["candidate_id"] for c in cards)
        if not cards and (previous is None or not observed.get("empty_hand_evidence")):
            raise BattleConflict("无法确认完整手牌")
        if not all(candidates) or len(set(candidates)) != len(cards) or any(type(c.get("available")) is not bool for c in cards):
            raise BattleConflict("无法确认完整手牌")
        if not isinstance(observed.get("drinks"), list) or observed.get("drinks_error"):
            raise BattleConflict("饮料栏未确认")
        bottles = sorted(observed["drinks"], key=lambda b: b["slot"])
        slots = tuple(b["slot"] for b in bottles)
        if len(set(slots)) != len(slots) or any(type(i) is not int or not 1 <= i <= 4 for i in slots):
            raise BattleConflict("饮料瓶位无效")
        drinks = tuple(_single_key(rows, (b.get("identity") or {}).get("catalog_id"), "ProduceDrink")["id"] for b in bottles)
        swaps, _, moves = hand_operations(master_directory())
        drink_exchanges = tuple(key in swaps for key in drinks)
        drink_moves = tuple(moves.get(key) for key in drinks)
        gauges = {}
        for source, target in (("score", "score"), ("genki", "block"), ("stamina", "stamina")):
            value = state["fields"].get(source, {}).get("value")
            if type(value) is int and value >= 0:
                gauges[target] = value
        statuses = {}
        for buff in state.get("buffs", ()):
            name, value = _BUFFS.get(buff["key"]), buff.get("value")
            if name and buff.get("status") == "observed" and type(value) is int and value >= 0:
                if name in statuses and statuses[name] != value:
                    raise BattleConflict(f"同一状态有多个数值 {name}")
                statuses[name] = value
        known_ids = observed.get("panel_card_ids") or (observed.get("exam_history") or {}).get("cards")
        resolved = [_hand_card(c, rows, levels, estimates, known_ids=known_ids) for c in cards]
        exchanges = tuple(key in swaps for key, _ in resolved)
        visible, confirmed = [], []
        for card, ((_, level), layers) in zip(cards, resolved, strict=True):
            identity = card["identity"]
            clear = (identity.get("ocr_confidence") or 0) >= .95
            # 只有无遮挡标题、蓝色加号和支援图标相互印证时，才允许补齐原生实体的支援层数。
            verified = (clear and not card.get("overlap_pixels") and bool(card.get("support_upgrade"))
                        and identity.get("name_similarity") == 1 and identity.get("observed_plus_count") == level
                        and layers > 0 and card.get("support_title_layers") == layers)
            confirmed.append(layers if verified else 0)
            visible.append(verified or (clear and identity.get("status") == "matched" and not card.get("overlap_pixels")
                                        and level >= layers and identity.get("observed_plus_count") == level))
        return cls(ring["turn"], tuple(pair for pair, _ in resolved), tuple(n for _, n in resolved), candidates,
                   tuple(c["available"] for c in cards), drinks, slots, gauges, statuses, tuple(ring.get("remaining_types", ())),
                   exchanges, tuple(visible), drink_exchanges, tuple(confirmed),
                   tuple(bool(c.get("overlap_pixels")) for c in cards),
                   (state["fields"].get("score", {}).get("confidence") or 0) >= .95 and "score" in gauges, drink_moves,
                   state.get("extra_turn_badge"))

    def ordered_hand(self, entries, *observations):
        """按身份绑定起手。等级只用于排列同名副本，不能否决已确认的身份。"""
        if len(entries) > 5 or Counter(c["id"] for c in entries) != Counter(self.card_ids):
            raise BattleConflict("牌区和手牌身份不一致")

        def distance(order):
            clear = estimated = support = 0
            for i, card in enumerate(order):
                for frame in (self, *observations):
                    delta = abs(card["u"] - frame.hand[i][1])
                    if frame.visible_levels and frame.visible_levels[i]:
                        clear += delta
                    else:
                        estimated += delta
                if "support_base_u" in card:
                    support += abs(card["support_base_u"] - (self.hand[i][1] - self.support[i]))
            return clear, estimated, support

        orders = [order for order in permutations(entries) if tuple(c["id"] for c in order) == self.card_ids]
        best = min(orders, key=distance)
        mods = [c.get("c") for c in best]
        if any([c.get("c") for c in order] != mods and distance(order) == distance(best) for order in orders):
            raise BattleConflict("同名手牌改造无法唯一绑定")
        return best

    def opening_hand(self, current, piles):
        """按身份分配详情页的显示等级，保留画面槽位。详情列表顺序可能与手牌相反。"""
        if (current.turn, current.card_ids, current.drinks, current.slots) != (self.turn, self.card_ids, self.drinks, self.slots):
            raise BattleConflict("详情关闭后手牌或饮料已变化")
        hand, support, visible, confirmed = [], [], [], []
        for i, card in enumerate(self.ordered_hand(piles["hand"], current)):
            source = next((f for f in (current, self) if f.visible_levels[i]), None)
            level = source.hand[i][1] if source else card["u"]
            layers = source.confirmed_support[i] if source else 0
            marker = layers or max(self.support[i], current.support[i])
            hand.append((card["id"], level))
            support.append(min(level, marker, 4))
            visible.append(source is not None)
            confirmed.append(layers)
        return replace(self, hand=tuple(hand), support=tuple(support), visible_levels=tuple(visible), confirmed_support=tuple(confirmed))

    def retained_indices(self, turn, action):
        """只在同回合且没有整手交换时沿用原槽位的实体。"""
        if turn != self.turn:
            return []
        retained = list(range(len(self.hand)))
        if action and action[0] == "play":
            if self.exchanges and self.exchanges[action[1]]:
                return []
            retained.pop(action[1])
        elif action and action[0] == "drink" and self.drink_exchanges and self.drink_exchanges[action[1]]:
            return []
        return retained

    def with_history(self, previous, action, deck):
        """先按动作定位留手，再给同名抽牌逐张分配候选。只修改本帧估计。"""
        retained = previous.retained_indices(self.turn, action)
        hand, support, visible = list(self.hand), list(self.support), list(self.visible_levels)
        for i, old in enumerate(retained):
            if old >= len(deck.hand):
                raise HistoryConflict("断点留手实体缺失")
            entity = deck.hand[old]
            if i >= len(hand) or hand[i][0] != entity["produce_card_id"]:
                # 输入尚未生效的过渡帧，交给回执检查判断是否继续等待。
                return self
            level = entity["current_upgrade_count"]
            layers = len(entity.get("support_upgrade_ids") or ())
            if not visible[i]:
                hand[i] = (hand[i][0], level)
                support[i] = layers

        # 洗牌清除离手支援，保留本场临时强化。先给清晰的同名牌留出匹配实体。
        start = len(retained)
        for pool in (list(deck.deck), list(deck.grave) + [c for j, c in enumerate(deck.hand) if j not in retained]):
            stop = min(len(hand), start + len(pool))
            for i in sorted(range(start, stop), key=lambda j: not visible[j]):
                key, level = hand[i]
                options = [(card_tier(c), j)
                           for j, c in enumerate(pool) if c["produce_card_id"] == key]
                if not options:
                    continue
                base, j = min(options, key=lambda pair: abs(pair[0] - (level - support[i])))
                pool.pop(j)
                if not visible[i]:
                    hand[i] = (key, base + support[i])
            start = stop
            if start >= len(hand):
                break
        return replace(self, hand=tuple(hand), support=tuple(support), visible_levels=tuple(visible))

    def drawn_after(self, previous, action, hold=()):
        """从已确认动作与后图提取普通抽牌。选牌、换牌、保留和额外生成需单独核对。"""
        if self.turn not in (previous.turn, previous.turn + 1):
            raise BattleConflict("回合跨度不支持普通抽牌对账")
        retained = previous.retained_indices(self.turn, action)
        # 原手牌顺序应保留，饮料或技能允许强化，不能把消失的旧牌解释为新抽牌。
        if len(retained) > len(self.hand):
            raise BattleConflict("后图手牌数量不足")
        for index, old in enumerate(retained):
            if previous.hand[old][0] != self.hand[index][0]:
                raise BattleConflict("旧手牌发生移动，无法确定抽牌来源")
        # 定向移入由原生效果从山札或弃牌区选取，不能再占用普通抽牌队列。推进后仍核对完整手牌。
        if action[0] == "drink" and previous.drink_moves and previous.drink_moves[action[1]]:
            return ()
        end = len(self.hand)
        # 跨回合时，原生保留区回手的实体排在新抽牌之后。仍由推进后的完整手牌核验。
        if hold and self.turn != previous.turn and self.card_ids[-len(hold):] == tuple(c["produce_card_id"] for c in hold):
            end -= len(hold)
        return tuple((*self.hand[i], self.support[i]) for i in range(len(retained), end))

    def model_input(self, snapshot, *, fresh_multiple=False):
        """按实机顺序核对会话，合法候选取当前画面与原生规则的交集。"""
        if snapshot["v"] != "uiobs.v2" or snapshot["exam"]["turn"] != self.turn:
            raise BattleConflict("模型输入版本或回合不一致")
        if tuple(c["id"] for c in snapshot["hand"]) != self.card_ids:
            raise BattleConflict("手牌身份或顺序与会话不一致")
        if tuple(snapshot["drinks"]) != self.drinks:
            raise BattleConflict("饮料与会话不一致")
        if self.gauges.get("stamina", 0) > snapshot["num"]["max_stamina"]:
            raise BattleConflict("实读体力超过本场上限")
        # 清晰的等级可用于模型视图。看不到加号时沿用模拟值，不扩展合法动作。
        hand = [dict(c, p=int(bool(c["p"]) and ok), u=self.hand[i][1] if self.visible_levels and self.visible_levels[i] else c["u"])
                for i, (c, ok) in enumerate(zip(snapshot["hand"], self.available, strict=True))]
        allowed = {("play", i) for i, card in enumerate(hand) if card["p"]}
        allowed.update(("drink", i) for i in range(len(self.slots)))
        allowed.add(("end",))
        legal = [a for a in snapshot["legal"] if tuple(a) in allowed]
        if not legal:
            raise BattleConflict("没有可绑定的合法动作")
        status = []
        for kind, value, turns in snapshot["status"]:
            if kind == "full_power_point_add":
                value, turns = 0, -1
            elif kind == "parameter_buff_multiple" and fresh_multiple and turns > 0:
                # 回合中途首次获得绝好调时，原生截止回合包含当前回合，画面只显示后续回合。
                turns -= 1
            status.append([kind, value, turns])
        return dict(snapshot, hand=hand, legal=legal, status=status)

    @property
    def card_ids(self):
        return tuple(key for key, _ in self.hand)

    def bind(self, request, prediction):
        if self.model_input(request)["legal"] != request["legal"]:
            raise BattleConflict("当前帧的合法动作已变化")
        validate_prediction(request, prediction)
        action = prediction["action"]
        if action[0] == "play":
            return "play_card", self.candidates[action[1]]
        if action[0] == "drink":
            return "use_drink_task", self.slots[action[1]]
        return "end", None


def _opening_permils(state, panel, verified_rate=None):
    """详情倍率可能粘连属性图标。仅当同回合 HUD 与日程一致时剔除多出的前缀数字。"""
    if len(panel) != 3 or any(type(v) is not int or v <= 0 for v in panel):
        raise BattleConflict("试镜倍率不完整")
    result = dict(enumerate(panel, 1))
    fields = state["fields"]
    label = fields.get("attribute") or {}
    rate = fields.get("attribute_multiplier_percent") or {}
    if label.get("status") != "observed" or rate.get("status") != "observed":
        return result
    index = {"Vo": 1, "Da": 2, "Vi": 3}.get(label.get("value"))
    if index != state["turn_ring"]["remaining_types"][0]:
        raise BattleConflict("开场属性与日程不一致")
    percent = rate.get("value")
    if type(percent) is not int or percent <= 0:
        raise BattleConflict("开场倍率无效")
    hud = percent * 10
    if result[index] != hud and result[index] != verified_rate:
        confidence = min(rate.get("confidence") or 0, label.get("confidence") or 0)
        if str(result[index])[1:] != str(hud) or confidence < .95:
            raise BattleConflict("开场详情与主画面倍率冲突")
        result[index] = hud
    return result


def opening_loadout(observed, details, rows, *, audition_number, parameters, allow_grid=False, frame=None):
    """按现场牌区建立试镜编成，已用牌记录不重复加入牌组。"""
    if frame is None:
        frame = BattleFrame.read(observed, rows)
        frame = frame.opening_hand(frame, details["piles"])
    ring = observed["battle_state"]["turn_ring"]
    idol = observed["idol_card"]
    stage = details["audition_index"]
    produce = details["produce"]
    if produce not in {"produce-001", "produce-002", "produce-003", "produce-004", "produce-005", "produce-007", "produce-008"}:
        raise BattleConflict("未知的试镜剧本")
    if produce not in {"produce-004", "produce-005", "produce-007"} and stage == 2:
        raise BattleConflict("当前剧本没有第二次中间试镜")
    if produce in {"produce-007", "produce-008"} and audition_number != 1:
        raise BattleConflict("HIF 不支持切换试镜档位")
    if (
        stage not in _STEPS
        or idol["planType"] not in ("ProducePlanType_Plan1", "ProducePlanType_Plan2", "ProducePlanType_Plan3")
        or frame.turn < 1
        or details["turn"] != frame.turn
        or len(frame.remaining) + frame.turn - 1 != ring["limit"]
        or tuple(ring["remaining_types"]) != frame.remaining
    ):
        raise BattleConflict("当前编成、回合或剩余日程无法核对")
    piles = details["piles"]
    if frame.turn != 1 or details["played"] or details.get("play_count") or any(piles[z] for z in ("lost", "hold", "grave")):
        raise BattleConflict("只允许从未操作的新场建立初始会话")
    def entity(card, base):
        grid = allow_grid and card.get("source") == "grid"
        if grid and "c" not in card and ("g" not in card or isinstance(card["g"], list)):
            return dict(produce_card_id=card["id"], current_upgrade_count=base)
        mods = card.get("c")
        if not isinstance(mods, list) or not isinstance(card.get("g", []), list):
            raise BattleConflict("缺少牌区成长或改造记录")
        custom = []
        for pair in mods:
            if (
                not isinstance(pair, (tuple, list))
                or len(pair) != 2
                or not isinstance(pair[0], str)
                or type(pair[1]) is not int
                or pair[1] <= 0
                or any(m["id"] == pair[0] for m in custom)
            ):
                raise BattleConflict("改造记录无效")
            custom.append(dict(id=pair[0], customize_count=pair[1]))
        return dict(produce_card_id=card["id"], current_upgrade_count=base, customizes=custom)

    cards = [entity(c, level - layers) for c, (_, level), layers in
             zip(frame.ordered_hand(piles["hand"]), frame.hand, frame.support, strict=True)]
    cards.extend(entity(c, c["u"]) for c in piles["deck"])
    min_stamina = 0 if produce in {"produce-007", "produce-008"} else 1
    if (
        type(audition_number) is not int
        or audition_number < 1
        or set(parameters) != {1, 2, 3}
        or any(type(v) is not int or v < 0 for v in parameters.values())
        or "stamina" not in frame.gauges
        or not min_stamina <= frame.gauges["stamina"] <= observed["max_stamina"]
    ):
        raise BattleConflict("试镜档位、属性、倍率或体力未核实")
    if not cards or not ring["remaining_types"] or any(t not in (1, 2, 3) for t in ring["remaining_types"]):
        raise BattleConflict("牌组或审查日程不完整")
    items = [_single_key(rows, key, "ProduceItem")["id"] for key in details["item_inventory"]["catalog_ids"]]
    return {
        "schema": "gkms.exam_loadout.v1",
        "produce_id": produce,
        "step_type": _STEPS[stage],
        "audition_number": audition_number,
        "idol_card_id": idol["idolCardId"],
        "parameters": parameters,
        "score_bonus_permils": _opening_permils(observed["battle_state"], details["permil"], details.get("verified_rate")),
        "starting_stamina": frame.gauges["stamina"],
        "max_stamina": observed["max_stamina"],
        "drink_ids": list(frame.drinks),
        "produce_item_ids": items,
        "deck_cards": cards,
    }


class BattleSession:
    """串行处理一场离线战斗。观察、推理和确认分开，历史动作可以与模型建议不同。"""

    def __init__(self, session, exam, snapshot):
        self.session = session
        self.exam = exam
        self.snapshot = snapshot
        self.played = []
        self.revision = 0
        self._pending = None
        self.selection = None

    def observe(self, frame):
        if self._pending is not None or self.session.finished:
            raise BattleConflict("尚有待确认动作或战斗已经结束")
        return self._request(self.session, frame, self.played)

    def _request(self, session, frame, played):
        visible = self.snapshot(session, self.exam, played.copy())
        fresh = getattr(session.state, "parameter_buff_multiple_fresh_turn", None) == frame.turn
        return frame.model_input(visible, fresh_multiple=fresh)

    def record_input(self, revision, frame, action):
        """发送前登记原动作，尚未确认时禁止再次登记或推理。"""
        if revision != self.revision:
            raise BattleConflict("过期的战斗状态")
        request = self.observe(frame)
        if list(action) not in request["legal"]:
            raise BattleConflict("实际动作不在本帧合法集合内")
        card = None
        if action[0] == "play":
            card = {k: v for k, v in request["hand"][action[1]].items() if k != "p"}
        self._pending = tuple(action), card, frame
        self.selection = None

    def _advance(self, after, prepare_draws):
        action, card, before = self._pending
        trial = self.session.clone()
        verify_draws = held = None
        if prepare_draws is not None and after is not None:
            # 只在收到后图后约束当前副本，推理阶段不能看到未来手牌。
            verify_draws = prepare_draws(trial, after.drawn_after(before, action, trial.deck.hold))
            move = before.drink_moves[action[1]] if action[0] == "drink" and before.drink_moves else None
            selected = self.selection
            if move == "moveSelectedToHand" and len(after.hand) == len(before.hand) + 1:
                selected = after.hand[-1][0], after.hand[-1][1] - after.support[-1]
            if move in ("moveSelectedToHand", "moveSelectedToHold"):
                if not selected:
                    raise BattleConflict("未取得饮料选牌结果")
                key, level = selected
                pool = [*trial.deck.deck, *trial.deck.grave]
                matches = [i for i, c in enumerate(pool) if c["produce_card_id"] == key]
                if not matches:
                    raise BattleConflict("饮料选牌实体缺失")
                index = min(matches, key=lambda i: abs(pool[i]["current_upgrade_count"] - level) if level is not None else 0)
                if move == "moveSelectedToHold":
                    held = pool[index]
                trial.step(("select", [index]), observe=False)
        trial.step(action)
        if held and not any(c["produce_card_id"] == held["produce_card_id"] for c in trial.deck.hold):
            raise BattleConflict("原生保留区与选牌结果不符")
        if verify_draws is not None:
            verify_draws()
        return trial, card

    def confirms_empty_extra_turn(self, frame):
        """末格空手牌无法靠换牌判断回合。只用原生副本核对变化，不提交回执。"""
        action, _, before = self._pending
        if action[0] not in ("end", "play") or frame.drinks != before.drinks:
            return False
        keys = ("score", "stamina", "block")
        # 满体力跳过可能不改变任何数值，末次追加回合可由 +N 徽标消失独立确认。
        consumed = (action[0] == "end" and before.extra_turn_badge is True and frame.extra_turn_badge is False
                    and before.turn + 1 == len(self.exam["types"]) + self.session.state.extra_turns)
        if not consumed and not any(k in frame.gauges and k in before.gauges and frame.gauges[k] != before.gauges[k] for k in keys):
            return False
        trial, _ = self._advance(None, None)
        return (
            trial.turn == before.turn + 1 and not trial.finished and not trial.deck.hand
            and all(frame.gauges.get(k) == getattr(trial.state, k) for k in keys)
        )

    def confirm(self, revision, after, reconcile, *, finished=False, prepare_draws=None):
        """独立确认后在副本上推进。复核失败保留原会话与待确认动作，禁止重发输入。"""
        if revision != self.revision or self._pending is None:
            raise BattleConflict("重复或过期的动作回执")
        if finished != (after is None):
            raise BattleConflict("结束回执与后图不符")
        trial, card = self._advance(after, prepare_draws)
        if trial.finished != finished:
            raise BattleConflict("战斗结束状态不一致")
        played = self.played.copy() if trial.turn == self.session.turn else []
        if card and trial.turn == self.session.turn:
            played.append(card)
        if after is not None:
            if trial.turn != after.turn or tuple(trial.drinks) != after.drinks:
                raise BattleConflict("回合或饮料未按预期变化")
            # 试镜累计分数不会倒退，截断的读数不能覆盖上次已确认的分数。
            if after.gauges.get("score", self.session.state.score) < self.session.state.score:
                after = replace(after, reliable_score=False)
            reconcile(trial, after)
            self._request(trial, after, played)
        self.session, self.played = trial, played
        self.revision += 1
        self._pending = None


class BattleShadow:
    """单场旁路。只接收外部动作和后图，不持有设备、点击或重开详情的接口。"""

    def __init__(self, rows, decide, reconcile, prepare_draws):
        self.rows = rows
        self.decide = decide
        self.reconcile = reconcile
        self.prepare_draws = prepare_draws
        self.battle = None
        self.frame = None
        self.reason = None
        self._retries = 0

    def _stop(self, exc):
        self.reason = f"{type(exc).__name__}: {exc}"

    def start(self, frame, build):
        """建档回调最多执行一次。失败后本场不再调用模拟器或模型。"""
        if self.battle is not None or self.reason:
            return None
        try:
            self.frame = frame
            self.battle = build(self.frame)
            return self._suggest()
        except Exception as exc:
            self._stop(exc)

    def align(self, frame):
        """已同步版本按现场顺序校正两个候选会话，随后才允许重新决策。"""
        if self.battle._pending is not None:
            raise BattleConflict("存在未确认的输入")
        if (frame.turn, frame.drinks, frame.slots) != (self.frame.turn, self.frame.drinks, self.frame.slots):
            raise BattleConflict("断点回合或饮料不符")
        self.reconcile(self.battle.session, frame)
        if getattr(self.battle, "alternate", None) is not None:
            try:
                self.reconcile(self.battle.alternate, frame)
            except BattleConflict:
                self.battle.alternate = None
        self.frame = frame

    def _suggest(self):
        request = self.battle.observe(self.frame)
        prediction = self.decide(request)
        target = self.frame.bind(request, prediction)
        return {"revision": self.battle.revision, "action": prediction["action"], "target": target,
                "policy_choice": {"action": prediction["action"], "legal": request["legal"], "probs": prediction["probs"],
                                  "slots": list(self.frame.slots)}}

    def issued(self, revision, action):
        """登记外部实际操作。重复、过期或停止后的通知不改变会话。"""
        if self.reason or not self.battle or self.battle._pending is not None or revision != self.battle.revision:
            return False
        try:
            self.battle.record_input(revision, self.frame, action)
            return True
        except Exception as exc:
            self._stop(exc)
            return False

    def read_next(self, observed):
        """只用本场仍可能回到手牌的实体核对遮挡牌，不修改原生会话。"""
        deck = self.battle.session.deck
        turn = (observed["battle_state"].get("turn_ring") or {}).get("turn")
        # 仅在卡名已核实时估计被遮挡的等级。同回合优先保留手牌，换回合优先山札。
        # 不缩小实际候选集合，估计值不能充当支援强化的唯一原等级证据。
        levels = {}
        estimates = {}
        zones = (deck.hand, deck.deck, deck.grave) if turn == self.frame.turn else (deck.deck, deck.grave, deck.hand)
        for zone in (*zones, deck.hold):
            for card in zone:
                level = card_tier(card)
                key = card["produce_card_id"]
                levels.setdefault(key, set()).add(level)
                estimates.setdefault(key, level)
        frame = BattleFrame.read(observed, self.rows, previous=self.frame, levels=levels, estimates=estimates, exam=self.battle.exam)
        pending = self.battle._pending
        # 追加回合沿用末格色环。先确定候选回合，仍须通过原生抽牌与回合回执核验。
        limit = len(self.battle.exam["types"])
        extra = getattr(self.battle.session.state, "extra_turns", 0)
        left = len(frame.remaining)
        if extra > 1 and self.frame.turn >= limit and (left > 1 or self.frame.turn > limit):
            # 进入追加段后色环从剩余追加数重新倒数，属性沿用末格。不能按原日程倒退或跨过回执。
            turn = limit + extra - left + 1
            if (not 1 <= left <= extra or frame.remaining != (self.battle.exam["types"][-1],) * left
                    or not self.frame.turn <= turn <= self.frame.turn + int(pending is not None)):
                raise BattleConflict("追加回合日程与本场记录不符")
            frame = replace(frame, turn=turn, remaining=frame.remaining[-1:])
        elif frame.turn == limit and self.frame.turn >= limit and left == 1:
            turn = self.frame.turn
            if pending and turn < limit + extra and not frame.hand:
                if self.battle.confirms_empty_extra_turn(frame):
                    turn += 1
            elif pending and turn < limit + extra and frame.card_ids != self.frame.card_ids:
                kept = self.frame.retained_indices(turn, pending[0])
                if pending[0][0] == "end" or (kept and frame.card_ids[:len(kept)] != tuple(self.frame.hand[i][0] for i in kept)):
                    turn += 1
                elif pending[0][0] == "play" and len(self.frame.hand) == 1:
                    # 打完手牌后也可能在原回合补牌。只用副本判断是否换回合，实际抽牌仍由回执核验。
                    trial, _ = self.battle._advance(None, None)
                    if not trial.finished and trial.turn == turn + 1:
                        turn += 1
            frame = replace(frame, turn=turn)
        return frame.with_history(self.frame, pending[0] if pending else None, deck)

    def receipt(self, revision, after, *, finished=False, progress=None):
        """仅由持有独立回执的调用方提交。后图冲突允许一次局部重读。"""
        if self.reason or not self.battle or self.battle._pending is None or revision != self.battle.revision:
            return None
        try:
            if after and (after.turn, after.card_ids, after.drinks) == (self.frame.turn, self.frame.card_ids, self.frame.drinks):
                raise BattleConflict("回合、手牌和饮料均未变化")
            self.battle.confirm(revision, after, self.reconcile, finished=finished, prepare_draws=self.prepare_draws)
        except Exception as exc:
            if isinstance(exc, BattleConflict) and not finished and not self._retries:
                self._retries = 1
                return {"retry": str(exc), "revision": revision}
            self._stop(exc)
            return None
        self.frame = after
        self._retries = 0
        if finished:
            self.reason = "战斗结束"
            return None
        try:
            if progress:
                progress.confirm(self.battle.revision, after)
            return self._suggest()
        except Exception as exc:
            self._stop(exc)


class BattlePilot:
    """单场控制器。调用方每次传入一次新截图的观测，输入前登记版本，回执前不推理。"""

    def __init__(self, shadow, build, *, progress=None):
        self.shadow = shadow
        self.progress = progress
        self.build = build
        self.suggestion = None
        self.policy_choice = None
        self.reason = None
        self._last = None
        self._closed = None
        self._sample_error = None
        self.rebuild = None
        self._rebuilt = False
        self._retry_at = None

    @property
    def pending(self):
        battle = self.shadow.battle
        return (battle.revision, battle._pending[0]) if battle and battle._pending else None

    @staticmethod
    def _identity(frame):
        return frame.turn, frame.card_ids, frame.drinks, frame.slots

    def _fail(self, reason):
        self.reason = str(reason)
        # 正式接管后即使刚完成回执，也不因持久化或下一次推理失败而切换策略。
        self._closed = "blocked" if self.progress or self.pending is not None else "rules"
        return self._closed

    @property
    def wait_reason(self):
        return self._sample_error or ("上次输入尚未确认" if self.pending else "画面尚未稳定")

    @property
    def needs_first_sample(self):
        return self._last is None

    @staticmethod
    def _has_fixed_fields(observed):
        return observed["battle_state"]["fields"].get("score", {}).get("source") in ("geometry", "template")

    def _sample(self, observed):
        if not observed or observed.get("hand_animating"):
            raise BattleConflict("等待手牌动画")
        cards = sorted((c for c in observed["cards"] if c.get("in_hand_region")), key=lambda c: c["box"][0])
        # 推荐光框会绕中心伸缩，宽高变化是单边位移的两倍。按四条边和点击中心判断稳定。
        boxes = [(x, y, x + w, y + h, x + w / 2, y + h / 2) for x, y, w, h in (c["box"] for c in cards)]
        frame = self.shadow.read_next(observed) if self.shadow.battle else BattleFrame.read(observed, self.shadow.rows)
        if self.progress and self.shadow.battle:
            schedule = self.shadow.battle.exam["types"]
            if frame.turn > len(schedule) and frame.turn > len(schedule) + self.shadow.battle.session.state.extra_turns:
                raise BattleConflict("追加回合未在本场确认")
            if not frame.remaining or tuple(schedule[min(frame.turn, len(schedule)) - 1:]) != frame.remaining:
                raise BattleConflict("当前日程与本场记录不符")
        key = self._identity(frame), frame.available
        previous = self._last
        self._last = key, boxes, frame
        if previous is None or previous[0] != key or observed["battle_state"].get("stability_only"):
            return None
        # 只比较两帧都读到的值。单帧缺失不构成变化，也不从前帧填充本帧。
        if self._has_fixed_fields(observed):
            last = previous[2]
            for a, b in ((last.gauges, frame.gauges), (last.statuses, frame.statuses)):
                if any(a[k] != b[k] for k in a.keys() & b.keys()):
                    return None
        if any(abs(a - b) > limit for x, y in zip(previous[1], boxes, strict=True)
               for a, b, limit in zip(x, y, (16, 16, 16, 16, 12, 12), strict=True)):
            return None
        return frame

    @staticmethod
    def _card_target(observed, frame, index):
        # 检测编号可能随置信度重排，按已复核的画面顺序重新定位。
        target, = [c for c in observed["cards"] if c["candidate_id"] == frame.candidates[index] and c.get("available")]
        return target

    def _retry_card(self, observed, before, frame, index, send):
        """稳定帧出现偏差即取消补点。选牌预览会改变分数，不能用它判断出牌。"""
        stamina = before.gauges.get("stamina")
        if (self._identity(frame) != self._identity(before)
                or frame.available != before.available or not frame.available[index]
                or stamina is None or frame.gauges.get("stamina") != stamina):
            self._retry_at = None
        elif time.monotonic() >= self._retry_at:
            self._retry_at = self._last = None
            send("retry_card", self._card_target(observed, frame, index))

    def _rebuild(self):
        self.rebuild()
        self._rebuilt = True
        self._retry_at = None
        self.suggestion = self._last = None

    def feed(self, observed, send):
        """返回 wait、sent、rules 或 blocked。补点仍等待原动作回执。"""
        if self._closed:
            return self._closed
        try:
            frame = self._sample(observed)
            self._sample_error = None
        except BattleConflict as exc:
            if isinstance(exc, HistoryConflict):
                if not self.rebuild or self._rebuilt:
                    return self._fail(exc)
                try:
                    self._rebuild()
                except Exception as error:
                    return self._fail(error)
            # 短暂漏框和动画只废弃样本；重放历史不能补回缺失的像素。
            self._sample_error = str(exc)
            self._last = None
            return "wait"
        except Exception as exc:
            return self._fail(exc)
        if frame is None:
            return "wait"
        shadow = self.shadow
        try:
            if self.build is not None:
                build, self.build = self.build, None
                self.suggestion = shadow.start(frame, lambda current: build(observed, current))
                if not self.suggestion:
                    return self._fail(shadow.reason)
                # 面板关闭后必须取得新的主画面，禁止使用建档前的坐标。
                self._last = None
                return "wait"
            if self.pending is not None:
                revision, action = self.pending
                before = shadow.frame
                if action[0] == "drink":
                    index = action[1]
                    changed = frame.drinks == before.drinks[:index] + before.drinks[index + 1:]
                elif action[0] == "end":
                    changed = frame.turn > before.turn
                else:
                    changed = frame.turn > before.turn or frame.card_ids != before.card_ids
                if not changed:
                    if self._retry_at is not None:
                        self._retry_card(observed, before, frame, action[1], send)
                    return "wait"
                self._retry_at = None
                started = time.monotonic()
                result = shadow.receipt(revision, frame, progress=self.progress)
                if result and "retry" in result:
                    if self.rebuild and not self._rebuilt:
                        self._rebuild()
                    self._last = None
                    return "wait"
                if not result:
                    return self._fail(shadow.reason)
                self.suggestion = result
                # 本帧已通过连续取样与原生核验，可直接按本帧坐标执行新版本建议。
                if time.monotonic() - started > .5:
                    return "wait"
            previous = shadow.frame
            changed = frame.card_ids != previous.card_ids or frame.available != previous.available
            if not changed:
                changed = any(clear and frame.hand[i] != previous.hand[i] for i, clear in enumerate(frame.visible_levels))
            if self._has_fixed_fields(observed):
                changed |= any(previous.gauges.get(k) != v for k, v in frame.gauges.items())
                changed |= any(previous.statuses.get(k) != v for k, v in frame.statuses.items())
            if changed:
                self.suggestion = None
            if self.suggestion is None:
                # 已同步断点没有待确认输入，可以按本场稳定画面重新核对。
                try:
                    shadow.align(frame)
                except BattleConflict:
                    if not self.rebuild or self._rebuilt:
                        raise
                    self._rebuild()
                    return "wait"
                if self.progress:
                    self.progress.align(shadow.battle.revision, frame)
                self.suggestion = shadow._suggest()
                self._last = None
                return "wait"
            if self._identity(frame) != self._identity(shadow.frame) or frame.available != shadow.frame.available:
                return self._fail("模型决策后手牌、回合或瓶位变化")
            revision, action = self.suggestion["revision"], self.suggestion["action"]
            kind, target = self.suggestion["target"]
            if kind == "play_card":
                target = self._card_target(observed, frame, action[1])
            elif kind == "use_drink_task":
                target, = [b for b in observed["drinks"] if b["slot"] == target]
            elif kind != "end":
                return self._fail("模型操作类型未支持")
            if not shadow.issued(revision, action):
                return self._fail(shadow.reason or "操作版本已失效")
            self._rebuilt = False
            self.policy_choice = self.suggestion.get("policy_choice")
            self.suggestion = self._last = None
            if self.progress:
                self.progress.reserve(revision, action)
            selected = send(kind, target)
            if kind == "use_drink_task":
                shadow.battle.selection = selected
            if self.progress:
                self.progress.sent(shadow.battle.selection)
            if kind == "play_card" and frame.exchanges and not frame.exchanges[action[1]]:
                self._retry_at = time.monotonic() + 3
            return "sent"
        except Exception as exc:
            return self._fail(exc)

    def finish(self):
        """只有独立结算证据可确认末次操作。"""
        if self.pending is not None and not self._closed:
            self.shadow.receipt(self.pending[0], None, finished=True)
            self.reason = self.shadow.reason
        self._closed = "blocked"
