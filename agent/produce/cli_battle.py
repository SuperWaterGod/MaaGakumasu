"""初、NIA 与 HIF 试镜观测、增量会话与单场执行控制。不注册动作或加载原生库。"""

import time
import unicodedata
from collections import Counter
from dataclasses import dataclass

from .catalog import normalize_name, unique_card_prefix
from .onnx_runtime import validate_prediction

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


def _single_key(rows, catalog_id, table):
    row = rows.get(catalog_id) or {}
    keys = [key for key in row.get("game_keys", ()) if key["table"] == table]
    if len(keys) != 1:
        raise BattleConflict(f"无法唯一绑定 {table} 记录 {catalog_id}")
    return keys[0]


def _art_prefix(text, mode):
    """仅在卡图复核时折叠形近字，保留查库原文。"""
    if mode == "short":
        return text[:3]
    if mode == "glyph":
        return text[:4].replace("夕", "タ").replace("一", "ー")
    # 卡牌重叠时，第四字的浊点或半浊点容易被相邻卡片遮挡。
    last = unicodedata.normalize("NFD", text[3:4]).rstrip("\u3099\u309a")
    return text[:3] + last


def _overlap_key(card, rows, levels=None):
    """优先使用完整名称或唯一前缀，只有文字不足时才核对插画。"""
    identity = card["identity"]
    if (identity.get("unknown_reason") in ("upgrade_not_visible_in_overlap", "inconsistent_upgrade_visibility", "extra_upgrade_markers")
            and (identity.get("name_similarity") == 1 or unique_card_prefix(identity))):
        return _single_key(rows, identity.get("database_card_id"), "ProduceCard")
    art = card.get("hand_art") or {}
    if (not card.get("overlap_pixels") or art.get("similarity", 0) < .70 or art.get("margin", 0) < .10
            or identity.get("unknown_reason") not in ("upgrade_not_visible_in_overlap", "low_confidence_or_ambiguous_name",
                                                     "shared_visible_prefix")):
        raise BattleConflict("手牌缺少可靠的卡图与标题证据")
    key = _single_key(rows, art.get("catalog_id"), "ProduceCard")
    prior = identity.get("database_card_id")
    if prior and _single_key(rows, prior, "ProduceCard")["id"] != key["id"]:
        raise BattleConflict("卡图与可见卡名冲突")
    row = rows[art["catalog_id"]]
    names = [normalize_name(n).rstrip("+") for n in (row.get("name"), row.get("name_zh_cn"), *row.get("aliases", ())) if n]
    for token in card.get("ocr_results", ()):
        title = normalize_name(token["text"]).rstrip("+")
        if token["confidence"] >= .85 and len(title) >= 4 and any(len(n) >= 4 and title[:4] == n[:4] for n in names):
            return key
        # 短前缀或形近字还须与本场可抽取的唯一身份和插画同时吻合。
        if not levels or len(title) < 3:
            continue
        exact = any(n.startswith(title[:3]) for n in names)
        if exact and token["confidence"] >= .85:
            mode = "short"
        elif len(title) >= 4 and exact and token["confidence"] >= .80 and art["margin"] >= .15:
            mode = "kana"
        elif len(title) >= 4 and token["confidence"] >= .75 and art["similarity"] >= .90 and art["margin"] >= .15:
            mode = "glyph"
        else:
            continue
        prefix = _art_prefix(title, mode)
        if not any(_art_prefix(n, mode) == prefix for n in names):
            continue
        matches = {k["id"] for candidate in rows.values() for k in candidate.get("game_keys", ())
                   if k["table"] == "ProduceCard" and k["id"] in levels
                   and any(_art_prefix(normalize_name(n), mode) == prefix for n in
                           (candidate.get("name"), candidate.get("name_zh_cn"), *candidate.get("aliases", ())) if n)}
        if matches == {key["id"]}:
            return key
    raise BattleConflict("重叠手牌标题未能核对卡图")


def _hand_card(card, rows, levels, estimates=None):
    identity = card.get("identity") or {}
    support = int(bool(card.get("support_upgrade")))
    if identity.get("status") == "matched":
        key = _single_key(rows, identity.get("card_id"), "ProduceCard")
        upgrade = key["upgradeCount"]
        if (not support and card.get("support_edge") and upgrade > 0
                and (levels or {}).get(key["id"]) == {upgrade - 1}):
            support = 1
    elif (card.get("support_upgrade") and identity.get("status") == "base_match_variant_unresolved"
          and identity.get("unknown_reason") == "extra_upgrade_markers" and identity.get("name_similarity") == 1):
        key = _single_key(rows, identity.get("database_card_id"), "ProduceCard")
        upgrade = identity.get("observed_plus_count")
        if type(upgrade) is not int:
            raise BattleConflict("支援强化层数不明")
        support = upgrade - key["upgradeCount"]
        possible = (levels or {}).get(key["id"], set())
        # 数据库可能匹配到强化版，但标题加号全部为蓝色时，原牌仍是普通版。
        layers = card.get("support_title_layers", 0)
        if (not card.get("overlap_pixels") and (identity.get("ocr_confidence") or 0) >= .95
                and 1 <= layers <= 4 and 0 <= upgrade - layers <= key["upgradeCount"]
                and (not possible or upgrade - layers in possible)):
            return (key["id"], upgrade), layers
        if support > 1 and (card.get("overlap_pixels") or (identity.get("ocr_confidence") or 0) < .95
                            or (possible != {key["upgradeCount"]} and card.get("support_title_layers") != support) or support > 4):
            # 只看到支援标记时，按已经确认的原等级估计一层，不把多余加号当成新实体。
            if len(possible) != 1:
                raise BattleConflict("多层支援缺少完整标题或唯一原等级")
            support = 1
            upgrade = next(iter(possible)) + support
        if not 1 <= support <= 4:
            raise BattleConflict("支援强化与卡名不符")
    elif levels is not None and (identity.get("status") == "base_match_variant_unresolved" or card.get("hand_art")):
        key = _overlap_key(card, rows, levels)
        possible = levels.get(key["id"], set())
        if len(possible) == 1:
            base = next(iter(possible))
        elif estimates and estimates.get(key["id"]) in possible:
            base = estimates[key["id"]]
        else:
            raise BattleConflict("被遮挡手牌的原等级不唯一")
        upgrade = base + support
    else:
        raise BattleConflict("手牌身份或强化未确认")
    return (key["id"], upgrade), support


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

    @classmethod
    def read(cls, observed, rows, *, previous=None, levels=None, estimates=None):
        state = observed["battle_state"]
        ring = state.get("turn_ring") or {}
        # 最后一个扇区不足以区分相邻总回合数。只在前图日程和当前两项读数互相印证时补齐。
        if not ring and previous and len(previous.remaining) in (1, 2):
            left = state["fields"].get("turns_remaining") or {}
            label = state["fields"].get("attribute") or {}
            if (left.get("value") == 1 and {"Vo": 1, "Da": 2, "Vi": 3}.get(label.get("value")) == previous.remaining[-1]
                    and all(f.get("status") == "observed" and (f.get("confidence") or 0) >= .95 for f in (left, label))):
                ring = {"turn": previous.turn + len(previous.remaining) - 1, "remaining_types": previous.remaining[-1:]}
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
        drink_exchanges = tuple("exchangeHand" in (rows[b["identity"]["catalog_id"]].get("actions") or "").replace(" ", "").split(";")
                                for b in bottles)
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
        resolved = [_hand_card(c, rows, levels, estimates) for c in cards]
        exchanges = []
        for c in cards:
            identity = c.get("identity") or {}
            row = rows.get(identity.get("card_id") or identity.get("database_card_id")) or {}
            exchanges.append("exchangeHand" in (row.get("actions") or "").replace(" ", "").split(";"))
        visible, confirmed = [], []
        for card, ((_, level), layers) in zip(cards, resolved, strict=True):
            identity = card["identity"]
            clear = (identity.get("ocr_confidence") or 0) >= .95
            # 只有无遮挡标题、蓝色加号和支援图标相互印证时，才允许补齐原生实体的支援层数。
            verified = (clear and not card.get("overlap_pixels") and bool(card.get("support_upgrade"))
                        and identity.get("name_similarity") == 1 and identity.get("observed_plus_count") == level
                        and layers > 0 and card.get("support_title_layers") == layers)
            confirmed.append(layers if verified else 0)
            visible.append(verified or (clear and identity.get("status") == "matched"
                                        and (not card.get("overlap_pixels") or bool(identity.get("observed_plus_count")))))
        return cls(ring["turn"], tuple(pair for pair, _ in resolved), tuple(n for _, n in resolved), candidates,
                   tuple(c["available"] for c in cards), drinks, slots, gauges, statuses, tuple(ring.get("remaining_types", ())),
                   tuple(exchanges), tuple(visible), drink_exchanges, tuple(confirmed),
                   tuple(bool(c.get("overlap_pixels")) for c in cards),
                   (state["fields"].get("score", {}).get("confidence") or 0) >= .95 and "score" in gauges)

    def drawn_after(self, previous, action):
        """从已确认动作与后图提取普通抽牌。选牌、换牌、保留和额外生成需单独核对。"""
        if self.turn not in (previous.turn, previous.turn + 1):
            raise BattleConflict("回合跨度不支持普通抽牌对账")
        retained = list(previous.hand)
        if action[0] == "play":
            retained.pop(action[1])
            # 整手交换可能重新抽到同名同级牌，不能按位置把它当作未移动的旧牌。
            if previous.exchanges and previous.exchanges[action[1]]:
                retained.clear()
        elif action[0] == "drink" and previous.drink_exchanges and previous.drink_exchanges[action[1]]:
            retained.clear()
        if self.turn != previous.turn:
            retained.clear()
        # 原手牌顺序应保留，饮料或技能允许强化，不能把消失的旧牌解释为新抽牌。
        if len(retained) > len(self.hand):
            raise BattleConflict("后图手牌数量不足")
        for index, (card_id, _) in enumerate(retained):
            if card_id != self.hand[index][0]:
                raise BattleConflict("旧手牌发生移动，无法确定抽牌来源")
        return tuple((*self.hand[i], self.support[i]) for i in range(len(retained), len(self.hand)))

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
        # 只修正模型可见值。原生会话的触发计数和到期时点交给动作后的对账处理。
        for key, observed in self.statuses.items():
            layers = [s for s in status if s[0] == key]
            if len(layers) > 1:
                continue
            if not observed:
                if layers:
                    status.remove(layers[0])
                continue
            value = 1 if key == "parameter_buff_multiple" else observed
            duration = observed if key in ("parameter_buff", "parameter_buff_multiple") else -1
            if layers:
                layers[0][1:] = [value, duration]
            else:
                status.append([key, value, duration])
        return dict(snapshot, num={**snapshot["num"], **self.gauges}, hand=hand, legal=legal, status=status)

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


def _opening_permils(state, panel):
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
    if result[index] != hud:
        confidence = min(rate.get("confidence") or 0, label.get("confidence") or 0)
        if str(result[index])[1:] != str(hud) or confidence < .95:
            raise BattleConflict("开场详情与主画面倍率冲突")
        result[index] = hud
    return result


def opening_loadout(observed, details, rows, *, audition_number, parameters, allow_grid=False):
    """导入已确认的感性、理性首回合编成，保留不同剧本的实际考试阶段。"""
    frame = BattleFrame.read(observed, rows)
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
    if (stage not in _STEPS or idol["planType"] not in ("ProducePlanType_Plan1", "ProducePlanType_Plan2")
            or frame.turn != 1 or details["turn"] != 1 or details["played"] or len(ring["remaining_types"]) != ring["limit"]):
        raise BattleConflict("当前编成或回合超出首次建档范围")
    piles = details["piles"]
    if any(piles[z] for z in ("lost", "hold", "grave")) or Counter((c["id"], c["u"]) for c in piles["hand"]) != Counter(frame.hand):
        raise BattleConflict("首回合牌区和手牌不一致")
    # 同名同级的两张牌可能分别来自原生强化和临时支援，按实体多重集核对。
    # 当前详情页只有显示等级，旧记录还可能带有已核实的原等级。保留同名同级的不同来源。
    hand = [(key, level, level - int(marker)) for (key, level), marker in zip(frame.hand, frame.support, strict=True)]
    known = Counter((c["id"], c["u"], c["support_base_u"]) for c in piles["hand"] if "support_base_u" in c)
    if known - Counter(hand) or any(base < 0 for _, _, base in hand):
        raise BattleConflict("手牌支援标记与初始等级不一致")
    cards = [{"produce_card_id": key, "current_upgrade_count": base} for key, _, base in hand]
    for card in piles["hand"] + piles["deck"]:
        if allow_grid and card.get("source") == "grid" and "g" not in card and "c" not in card:
            continue
        if card.get("g") != [] or card.get("c") != []:
            raise BattleConflict("暂不导入未核实或带成长、改造的卡牌")
    cards.extend({"produce_card_id": card["id"], "current_upgrade_count": card["u"]} for card in piles["deck"])
    min_stamina = 0 if produce in {"produce-007", "produce-008"} else 1
    if (type(audition_number) is not int or audition_number < 1 or set(parameters) != {1, 2, 3}
            or any(type(v) is not int or v < 0 for v in parameters.values())
            or "stamina" not in frame.gauges or not min_stamina <= frame.gauges["stamina"] <= observed["max_stamina"]):
        raise BattleConflict("试镜档位、属性、倍率或体力未核实")
    if not cards or not ring["remaining_types"] or any(t not in (1, 2, 3) for t in ring["remaining_types"]):
        raise BattleConflict("牌组或审查日程不完整")
    items = [_single_key(rows, key, "ProduceItem")["id"] for key in details["item_inventory"]["catalog_ids"]]
    return {
        "schema": "gkms.exam_loadout.v1", "produce_id": produce, "step_type": _STEPS[stage],
        "audition_number": audition_number, "idol_card_id": idol["idolCardId"], "parameters": parameters,
        "score_bonus_permils": _opening_permils(observed["battle_state"], details["permil"]),
        "starting_stamina": frame.gauges["stamina"], "max_stamina": observed["max_stamina"],
        "drink_ids": list(frame.drinks), "produce_item_ids": items, "deck_cards": cards,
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

    def observe(self, frame):
        if self._pending is not None or self.session.finished:
            raise BattleConflict("尚有待确认动作或战斗已经结束")
        return self._request(self.session, frame, self.played)

    def _request(self, session, frame, played):
        visible = self.snapshot(session, self.exam, played.copy())
        fresh = getattr(session.state, "parameter_buff_multiple_fresh_turn", None) == frame.turn
        return frame.model_input(visible, fresh_multiple=fresh)

    def record_input(self, revision, frame, action):
        """只登记已经发出的动作，尚未确认时禁止再次登记或推理。"""
        if revision != self.revision:
            raise BattleConflict("过期的战斗状态")
        request = self.observe(frame)
        if list(action) not in request["legal"]:
            raise BattleConflict("实际动作不在本帧合法集合内")
        card = None
        if action[0] == "play":
            card = {k: v for k, v in request["hand"][action[1]].items() if k != "p"}
        self._pending = tuple(action), card, frame

    def _advance(self, after, prepare_draws, *, support=False):
        action, card, before = self._pending
        trial = self.session.clone()
        if support:
            # 只在独立副本中重演已发出的动作，不能更改原会话或再次发送输入。
            def upgrade(view):
                entity = view.deck.hand[action[1]]
                entity["support_upgrade_ids"].append(None)
                view.deck.refresh_card(entity)

            trial.edit(upgrade)
            card = dict(card, u=trial.deck.hand[action[1]]["current_upgrade_count"])
        verify_draws = None
        if prepare_draws is not None and after is not None:
            # 只在收到后图后约束当前副本，推理阶段不能看到未来手牌。
            verify_draws = prepare_draws(trial, after.drawn_after(before, action))
        trial.step(action)
        if verify_draws is not None:
            verify_draws()
        return trial, card

    def _check_hidden_support(self, trial, after, prepare_draws):
        """遮挡导致强化号不可见时，用实际动作后的分数及好调变化核对一层支援。"""
        action, _, before = self._pending
        if action[0] != "play" or not before.obscured or not before.reliable_score or not after.reliable_score:
            return None
        index = action[1]
        if not before.obscured[index] or before.support[index] or not before.visible_levels or before.visible_levels[index]:
            return None
        score = after.gauges.get("score")
        turns = after.statuses.get("parameter_buff")
        if score is None or turns is None or "parameter_buff" not in before.statuses or "block" not in after.gauges:
            return None
        if (before.gauges.get("score") != self.session.state.score
                or before.statuses["parameter_buff"] != self.session.state.parameter_buff_remaining
                or score < trial.state.score or turns < trial.state.parameter_buff_remaining
                or (score, turns) == (trial.state.score, trial.state.parameter_buff_remaining)):
            return None
        deck = self.session.deck
        entity = deck.hand[index]
        key = entity["produce_card_id"], entity["current_upgrade_count"]
        if entity["support_upgrade_ids"] or key != before.hand[index] or (key[0], key[1] + 1) not in (deck.card_master or {}):
            return None
        try:
            candidate, card = self._advance(after, prepare_draws, support=True)
        except (ValueError, RuntimeError):
            # 推测的强化可能改变抽牌数或触发未支持的效果，保留已成功推进的原分支。
            return None
        state = candidate.state
        if (state.score != score or state.parameter_buff_remaining != turns or candidate.finished
                or ("lesson_buff" in after.statuses and state.lesson_buff != after.statuses["lesson_buff"])
                or candidate.turn != after.turn or tuple(candidate.drinks) != after.drinks
                or tuple(c["produce_card_id"] for c in candidate.deck.hand) != after.card_ids
                or any(getattr(state, k) != v for k, v in after.gauges.items())):
            return None
        return candidate, card

    def confirm(self, revision, after, reconcile, *, finished=False, prepare_draws=None):
        """独立确认后在副本上推进。复核失败保留原会话与待确认动作，禁止重发输入。"""
        if revision != self.revision or self._pending is None:
            raise BattleConflict("重复或过期的动作回执")
        trial, card = self._advance(after, prepare_draws)
        if after is not None and not finished and not trial.finished:
            trial, card = self._check_hidden_support(trial, after, prepare_draws) or (trial, card)
        if trial.finished != finished or finished != (after is None):
            raise BattleConflict("战斗结束状态不一致")
        played = self.played.copy() if trial.turn == self.session.turn else []
        if card and trial.turn == self.session.turn:
            played.append(card)
        if after is not None:
            if trial.turn != after.turn or tuple(trial.drinks) != after.drinks:
                raise BattleConflict("回合或饮料未按预期变化")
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
        self._started = False
        self._waiting = False
        self._retries = 0

    def _stop(self, exc):
        self.reason = f"{type(exc).__name__}: {exc}"

    def start(self, observed, build):
        """建档回调最多执行一次。失败后本场不再调用模拟器或模型。"""
        if self._started:
            return None
        self._started = True
        try:
            self.frame = BattleFrame.read(observed, self.rows)
            self.battle = build(self.frame)
            return self._suggest()
        except Exception as exc:
            self._stop(exc)

    def _suggest(self):
        request = self.battle.observe(self.frame)
        prediction = self.decide(request)
        target = self.frame.bind(request, prediction)
        return {"revision": self.battle.revision, "action": prediction["action"], "target": target,
                "policy_choice": {"action": prediction["action"], "legal": request["legal"], "probs": prediction["probs"],
                                  "slots": list(self.frame.slots)}}

    def issued(self, revision, action):
        """登记外部实际操作。重复、过期或停止后的通知不改变会话。"""
        if self.reason or not self.battle or self._waiting or revision != self.battle.revision:
            return False
        try:
            self.battle.record_input(revision, self.frame, action)
            self._waiting = True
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
        for zone in zones:
            for card in zone:
                level = card["current_upgrade_count"] - len(card.get("support_upgrade_ids") or ())
                key = card["produce_card_id"]
                levels.setdefault(key, set()).add(level)
                estimates.setdefault(key, level)
        return BattleFrame.read(observed, self.rows, previous=self.frame, levels=levels, estimates=estimates)

    def receipt(self, revision, observed, *, finished=False):
        """仅由持有独立回执的调用方提交。后图冲突允许一次局部重读。"""
        if self.reason or not self._waiting or revision != self.battle.revision:
            return None
        try:
            if finished != (observed is None):
                raise BattleConflict("结束回执与后图不符")
            after = None if finished else self.read_next(observed)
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
        self._waiting = False
        self._retries = 0
        if finished:
            self.reason = "战斗结束"
            return None
        try:
            return self._suggest()
        except Exception as exc:
            self._stop(exc)


class BattlePilot:
    """单场控制器。调用方每次传入一次新截图的观测，输入前登记版本，回执前只读。"""

    def __init__(self, shadow, build):
        self.shadow = shadow
        self.build = build
        self.pending = None
        self.suggestion = None
        self.policy_choice = None
        self.reason = None
        self._last = None
        self._reads = 0
        self._closed = False
        self._advanced_reads = 0
        self._sample_error = None

    @staticmethod
    def _identity(frame):
        return frame.turn, frame.card_ids, frame.drinks, frame.slots

    def _fail(self, reason):
        self.reason = str(reason)
        self._closed = True
        # 指令可能已发送但没有独立后图时，不能让规则立即重发同一个操作。
        return "blocked" if self.pending is not None else "rules"

    @property
    def needs_first_sample(self):
        return self._last is None

    def _sample(self, observed):
        if not observed or observed.get("hand_animating"):
            raise BattleConflict("等待手牌动画")
        frame = self.shadow.read_next(observed) if self.shadow.battle else BattleFrame.read(observed, self.shadow.rows)
        boxes = sorted((tuple(c["box"]) for c in observed["cards"] if c.get("in_hand_region")))
        key = self._identity(frame), frame.available
        previous = self._last
        self._last = key, boxes
        if previous is None or previous[0] != key or observed["battle_state"].get("stability_only"):
            return None
        if any(abs(a - b) > 12 for x, y in zip(previous[1], boxes, strict=True) for a, b in zip(x, y, strict=True)):
            return None
        return frame

    def _advanced(self, observed):
        """手牌无法绑定时，用独立的剩余回合读数和完整日程确认已换回合。"""
        if not self.pending or self.pending[1][0] not in ("play", "end") or not observed or observed.get("hand_animating"):
            return False
        state = observed.get("battle_state") or {}
        ring = state.get("turn_ring") or {}
        count = (state.get("fields") or {}).get("turns_remaining") or {}
        before = self.shadow.frame
        return (state.get("layout") == "exam" and state.get("hud_present") and len(before.remaining) > 1
                and ring.get("turn") == before.turn + 1 and tuple(ring.get("remaining_types") or ()) == before.remaining[1:]
                and count.get("status") == "observed" and (count.get("confidence") or 0) >= .95
                and count.get("value") == len(before.remaining) - 1)

    def feed(self, observed, send):
        """返回 wait、sent、rules 或 blocked。只有 sent 路径能够执行一次模型输入。"""
        if self._closed:
            return "blocked" if self.pending is not None else "rules"
        self._reads += 1
        if self._reads > 6:
            return self._fail(self._sample_error or "连续观测未稳定或操作未确认")
        try:
            frame = self._sample(observed)
            self._sample_error = None
        except BattleConflict as exc:
            self._sample_error = str(exc)
            self._last = None
            self._advanced_reads = self._advanced_reads + 1 if self._advanced(observed) else 0
            if self._advanced_reads >= 2:
                self.pending = None
                return self._fail(f"已换回合，手牌仍无法绑定：{exc}")
            return "wait"
        except Exception as exc:
            return self._fail(exc)
        self._advanced_reads = 0
        if frame is None:
            return "wait"
        shadow = self.shadow
        try:
            if self.build is not None:
                build, self.build = self.build, None
                self.suggestion = shadow.start(observed, lambda current: build(observed, current))
                if not self.suggestion:
                    return self._fail(shadow.reason)
                # 面板关闭后必须取得新的主画面，禁止使用建档前的坐标。
                self._reads = 0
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
                    return "wait"
                started = time.monotonic()
                result = shadow.receipt(revision, observed)
                if result and "retry" in result:
                    return "wait"
                self.pending = None
                if not result:
                    return self._fail(shadow.reason)
                self.suggestion = result
                self._reads = 0
                # 本帧已通过连续取样与原生核验，可直接按本帧坐标执行新版本建议。
                if time.monotonic() - started > .5:
                    return "wait"
            if self._identity(frame) != self._identity(shadow.frame) or frame.available != shadow.frame.available:
                return self._fail("模型决策后手牌、回合或瓶位变化")
            revision, action = self.suggestion["revision"], self.suggestion["action"]
            kind, target = self.suggestion["target"]
            if kind == "play_card":
                # 检测结果编号可能随置信度重排，按已复核的画面顺序重新定位。
                current = frame.candidates[action[1]]
                target, = [c for c in observed["cards"] if c["candidate_id"] == current and c.get("available")]
            elif kind == "use_drink_task":
                target, = [b for b in observed["drinks"] if b["slot"] == target]
            elif kind != "end":
                return self._fail("模型操作类型未支持")
            if not shadow.issued(revision, action):
                return self._fail(shadow.reason or "操作版本已失效")
            self.pending = revision, tuple(action)
            self.policy_choice = self.suggestion.get("policy_choice")
            self.suggestion = self._last = None
            self._reads = 0
            send(kind, target)
            return "sent"
        except Exception as exc:
            return self._fail(exc)

    def finish(self):
        """只有独立结算证据可确认末次操作。"""
        if self.pending is not None and not self._closed:
            self.shadow.receipt(self.pending[0], None, finished=True)
            self.reason = self.shadow.reason
        self._closed = True
