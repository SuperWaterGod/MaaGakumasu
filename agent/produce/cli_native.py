"""规则 91 原生会话与观测抽牌。仅在启用试镜模型时加载配套绑定和动态库。"""

import os
import sys
import json
import ctypes as C
import importlib.util
from pathlib import Path
from functools import lru_cache
from collections import Counter

from .resources import file_hash
from .cli_battle import BattleSession, BattleConflict, card_tier, opening_loadout
from .onnx_effects import hand_operations
from .onnx_runtime import VERSION, master_directory


def check_assets(directory):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    if manifest["revision"] != VERSION["cli_revision"] or manifest["master"] != VERSION["cli_master"]:
        raise BattleConflict("GakumasCLI 组件与当前版本不一致")
    files = manifest["files"]
    for name in ("uiobs.py", "GakumasCLI/__init__.py", "GakumasCLI/native/layout.py", manifest["library"], "tables/IdolCard.jsonl"):
        if name not in files:
            raise BattleConflict(f"考试核心缺少 {name}")
    for name, digest in files.items():
        path = (directory / name).resolve()
        if Path(name).drive or ".." in Path(name).parts or not path.is_relative_to(directory.resolve()) or file_hash(path) != digest:
            raise BattleConflict(f"考试核心文件校验失败：{name}")
    return directory / manifest["library"]


def _load_module(name, path):
    if name in sys.modules:
        module = sys.modules[name]
        if Path(module.__file__).resolve() != path.resolve():
            raise BattleConflict(f"已加载其他版本的 {name}，请重启客户端")
        return module
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


@lru_cache(maxsize=1)
def load_engine(directory):
    """只使用按同一清单发布的原生库、Python 绑定和转换后的考试表。"""
    dll = check_assets(directory)
    _load_module("GakumasCLI", directory / "GakumasCLI/__init__.py")
    from GakumasCLI.native import layout, native_session
    from GakumasCLI.scenario.exam_session import Master

    previous = os.environ.get("GKMS_NATIVE_LIB")
    try:
        os.environ["GKMS_NATIVE_LIB"] = str(dll.resolve())
        lib = native_session._lib().lib
    finally:
        if previous is None:
            os.environ.pop("GKMS_NATIVE_LIB", None)
        else:
            os.environ["GKMS_NATIVE_LIB"] = previous
    if (Path(lib._name).resolve() != dll.resolve() or layout.LAYOUT_VERSION != 27 or lib.gk_exam_rules_version() != 91
            or lib.gk_state_size() != C.sizeof(layout.GkmsState)):
        raise BattleConflict("考试核心布局或规则不兼容")
    for name in ("lab_open_mode", "lab_set_draws", "lab_consumed", "lab_observed_counts", "lab_draw_tiers", "lab_observed_trigger"):
        getattr(lib, name)
    return Master.load(directory / "tables"), _load_module("gkms_uiobs", directory / "uiobs.py")


def seed_hand(view, frame):
    pool = view.deck.hand + view.deck.deck
    hand = []
    for (key, _), support in zip(frame.hand, frame.support, strict=True):
        card = next((c for c in pool if c["number"] == len(hand) + 1), None)
        if not card or card["produce_card_id"] != key:
            raise BattleConflict("起手实体与编成不符")
        pool.remove(card)
        if support:
            card["support_upgrade_ids"] = [None] * int(support)
            view.deck.refresh_card(card)
        hand.append(card)
    view.deck.hand = hand
    view.deck.deck = pool


def prepare(trial, draws, *, generated=(), conflicts=None):
    n = len(draws)
    api = trial._lib.lab_set_draws
    api.argtypes = [C.c_void_p, C.c_int] + [C.POINTER(C.c_int32)] * 3
    api.restype = C.c_int
    trial._lib.lab_consumed.argtypes = [C.c_void_p]
    trial._lib.lab_consumed.restype = C.c_int
    deck = list(trial.deck.deck)
    recycled = trial.deck.grave + trial.deck.hand
    initial = len(deck)
    ids = []
    levels = []
    markers = []
    tiers = []
    drawn = 0
    for index, (key, visible, marker) in enumerate(draws):
        # 旧手牌只有在洗牌后才可能抽到，不能让旧牌的同名等级挤掉山札中的实体。
        # 生成直接入手，不消耗山札实体，也不提前触发洗牌区匹配。
        pool = () if index in generated else (deck if drawn < initial else recycled)
        matches = [c for c in pool if c["produce_card_id"] == key]
        # 洗牌时支援离手清除，临时强化仍在。先找符合可见等级的实体，再比较原等级。
        observed = visible - int(marker)
        fitting = [c for c in matches if card_tier(c) == observed]
        options = {c["base_upgrade_count"] for c in fitting or matches}
        expected = min(options, key=lambda u: (abs(u - observed), u), default=observed)
        candidates = [c for c in matches if c["base_upgrade_count"] == expected]
        if candidates:
            drawn += 1
            if conflicts is not None and expected != observed:
                conflicts.add(index)
        different = len({card_tier(c) for c in candidates}) > 1
        tiers.append(observed if different and fitting else -1)
        if candidates:
            chosen = next(c for c in (fitting or candidates) if c["base_upgrade_count"] == expected)
            pool.remove(chosen)
            if marker and 1 <= visible - card_tier(chosen) <= 4:
                marker = visible - card_tier(chosen)
        ids.append(trial._round.ctx.sid(key))
        levels.append(expected)
        markers.append(int(marker))
    vec = C.c_int32 * n
    if api(trial._core, n, vec(*ids), vec(*levels), vec(*markers)) != 1:
        raise BattleConflict("不能设置一次性抽牌结果")
    if any(t >= 0 for t in tiers):
        select = trial._lib.lab_draw_tiers
        select.argtypes = [C.c_void_p, C.c_int, C.POINTER(C.c_int32)]
        select.restype = C.c_int
        if select(trial._core, n, vec(*tiers)) != 1:
            raise BattleConflict("不能核对同名牌临时强化")

    def verify():
        if trial._lib.lab_consumed(trial._core) != n:
            raise BattleConflict("实机抽牌与原生抽牌数量不同")

    return verify


def verify(s, frame):
    """只写回同回合已核实的可见字段，保留隐藏计数和未读到的值。"""
    from GakumasCLI.scenario.observe_import import SCHEMA, import_observation

    if s.turn != frame.turn or s.state.unresolved_effects:
        raise BattleConflict("回合变化或存在未解析效果")
    ids = tuple(c["produce_card_id"] for c in s.deck.hand)
    if ids != frame.card_ids:
        if Counter(ids) != Counter(frame.card_ids):
            raise BattleConflict("手牌身份或数量不符")

        def reorder(view):
            cards = [dict(id=c["produce_card_id"], u=c["current_upgrade_count"], c=c.get("customizes"), entity=c)
                     for c in view.deck.hand]
            view.deck.hand = [c["entity"] for c in frame.ordered_hand(cards)]

        s.edit(reorder)

    gauges = {k: v for k, v in frame.gauges.items() if (k != "score" or frame.reliable_score) and getattr(s.state, k) != v}
    statuses = {}
    for key, value in frame.statuses.items():
        if key == "parameter_buff_multiple":
            if getattr(s.state, "parameter_buff_multiple_fresh_turn", None) == frame.turn:
                continue
            until = s.state.parameter_buff_multiple_until_turn
            current = max(0, until - frame.turn + 1) if until is not None else 0
        else:
            current = getattr(s.state, "parameter_buff_remaining" if key == "parameter_buff" else key)
        if value != current:
            statuses[key] = value
    if gauges or statuses:
        import_observation(s, dict(schema=SCHEMA, statuses=statuses, **gauges))
        if any(getattr(s.state, k) != v for k, v in gauges.items()):
            raise BattleConflict("原生会话数值修正失败")
    # 只用清晰的现场读数修正实体，保留原生临时强化来源。不可见的层数不反向扣除。
    updates = {}
    for i, visible in enumerate(frame.visible_levels):
        if not visible:
            continue
        card = s.deck.hand[i]
        key, target = frame.hand[i]
        layers = (frame.confirmed_support and frame.confirmed_support[i]) or len(card["support_upgrade_ids"])
        base = target - layers - card.get("temporary_upgrade_count", 0)
        if (target != card["current_upgrade_count"] or layers != len(card["support_upgrade_ids"])) and (
            (key, target) in s.deck.card_master and (key, base) in s.deck.card_master
        ):
            updates[i] = base, layers
    if updates:
        def apply(view):
            for index, (base, layers) in updates.items():
                card = view.deck.hand[index]
                card["base_upgrade_count"] = base
                card["support_upgrade_ids"] = (card["support_upgrade_ids"] + [None] * layers)[:layers]
                view.deck.refresh_card(card)

        s.edit(apply)


def restore(view, frame, extra, sources, master):
    from GakumasCLI.native import layout

    if view.deck.hand or view.deck.grave or view.g.st.play_count:
        raise BattleConflict("观测导入前发生了原生抽牌或出牌")
    seed_hand(view, frame)
    st = view.g.st
    # 原生编号沿用编成顺序，按编号回填，避免同名牌互相复制成长。
    for card in view.deck.hand + view.deck.deck:
        source = sources[card["number"] - 1]
        if source["id"] != card["produce_card_id"]:
            raise BattleConflict("原生编号与编成不符")
        if not source.get("g"):
            continue
        entity = view.g.cards[card["_slot"]]
        ids = [view._session._round.ctx.sid(g) for g in source["g"] if g in master.grow_effects]
        ids = [sid for sid in ids if sid >= 0][:len(entity.grows)]
        if ids:
            entity.has_grows, entity.n_grows = 1, len(ids)
            entity.grows[:len(ids)] = ids
    st.n_turn_start_hand_numbers = len(view.deck.hand)
    for i, card in enumerate(view.deck.hand):
        layout._cardno_pack(card["number"], st.turn_start_hand_numbers[i], None, "opening")
    st.playable_add_stock = st.turn_playable_adds = extra
    st.playable_add_passing = int(extra > 0)
    st.turn_playable_start = st.playable = 1 + extra
    st.parameter_buff_passing_turn_start = int(st.parameter_buff_remaining > 0)
    st.review_turn_start = st.review
    st.addition_block = st.block


def _restore_queues(view, details):
    """按现场的剩余回合和次数恢复预约、费用变更和重复出牌效果。"""
    st = view.g.st
    ctx = view._session._round.ctx
    for search, cost, remaining in details.get("costs", ()):
        if remaining <= 0 or st.n_play_card_cost_changes >= len(st.play_card_cost_changes):
            raise BattleConflict("费用变更次数或条目数无效")
        change = st.play_card_cost_changes[st.n_play_card_cost_changes]
        change.search_id, change.value, change.remaining = ctx.sid(search), cost, remaining
        st.n_play_card_cost_changes += 1
    for search, extra, remaining, duration in details.get("pcount", ()):
        if min(extra, remaining, duration) <= 0 or st.n_effect_play_count_buffs >= len(st.effect_play_count_buffs):
            raise BattleConflict("重复出牌效果次数或期限无效")
        buff = st.effect_play_count_buffs[st.n_effect_play_count_buffs]
        buff.search_id, buff.repeat_count, buff.remaining_uses = ctx.sid(search), extra, remaining
        buff.until_turn = st.turn + duration - 1
        st.n_effect_play_count_buffs += 1
    for delay, effect_id, end in details.get("timers", ()):
        if type(delay) is not int or delay < 0 or end not in (0, 1) or (not delay and not end):
            raise BattleConflict("预约效果缺少有效的触发时点")
        queue = st.end_turn_timer_queue if end else st.effect_timer_queue
        queue.n = max(0, queue.n)
        due = st.turn + delay
        i = next((i for i in range(queue.n) if queue.turn[i] == due), queue.n)
        if i >= len(queue.turn) or queue.nids[i] >= len(queue.ids[i]):
            raise BattleConflict("预约效果超出原生队列容量")
        queue.n = max(queue.n, i + 1)
        queue.turn[i] = due
        queue.ids[i][queue.nids[i]] = ctx.sid(effect_id)
        queue.nids[i] += 1


def _restore_effects(view, counters, timed, details):
    """同步剩余次数与限时效果。只操作已安装且唯一的触发器。"""
    from GakumasCLI.native import layout

    st = view.g.st
    ctx = view._session._round.ctx
    _restore_queues(view, details)
    for sid, (left, turns) in counters.items():
        matches = [st.tes[i] for i in range(st.n_tes) if st.tes[i].enchant_id == sid]
        if len(matches) != 1:
            raise BattleConflict("无法唯一定位现场触发器")
        effect = matches[0]
        if turns > 0:
            effect.remaining_turns = turns
        if left >= 0:
            if effect.limit_count < left:
                raise BattleConflict("触发器剩余次数超过上限")
            effect.spent_total = effect.limit_count - left
            totals = st.trigger_effect_spent_totals
            for i in range(totals.n):
                if totals.key[i] == sid:
                    totals.val[i] = effect.spent_total
                    break
            else:
                if totals.n >= len(totals.key):
                    raise BattleConflict("触发次数表已满")
                totals.key[totals.n], totals.val[totals.n] = sid, effect.spent_total
                totals.n += 1
    layers = {}
    gains = st.timed_gain_layers
    for key, value, duration in timed:
        until = st.turn + duration - 1 if duration > 0 else -1
        if key in _PERMANENT_MULTIPLIER_EXPIRY:
            group = layers.setdefault(key, [])
            expiry = until if duration > 0 else _PERMANENT_MULTIPLIER_EXPIRY[key]
            row = [float(value), expiry, 0]
            if key == "lesson_parameter_multiple":
                # 同期限的合并值共用原生状态编号，后续新层沿用相同分组。
                status = next((layer[3] for layer in group if layer[1] == expiry), None)
                if status is None:
                    st.has__lpm_status_seq = 1
                    st._lpm_status_seq += 1
                    status = st._lpm_status_seq
                row.extend([status, round(value * 1000)])
            group.append(row)
            continue
        if key in _GAINS:
            name = key.replace("_gain_", "_additive_")
            sid = ctx.sid(name)
            i = next((j for j in range(gains.n) if gains.name[j] == sid), gains.n)
            if sid < 0 or i >= len(gains.name) or gains.nl[i] >= len(gains.value[i]):
                raise BattleConflict(f"无法导入限时增益 {key}")
            gains.name[i] = sid
            gains.n = max(i + 1, gains.n)
            j = gains.nl[i]
            gains.expire[i][j] = until if duration > 0 else layout.NONE_I64
            amount = float(value) if key.endswith("_multiple") else int(value)
            layout._num_pack(amount, gains.value[i][j])
            gains.nl[i] += 1
            setattr(st, name, getattr(st, name) + amount)
            continue
        if key != "panic":
            setattr(st, key, int(value))
        if duration > 0:
            setattr(st, key + "_until_turn", until)
    for key, group in layers.items():
        layout._pack_tuple_list(group, getattr(st, key + "_layers"), key)
        if key == "lesson_parameter_multiple":
            st.lesson_parameter_multiple_until_turn = max(row[1] for row in group)
        setattr(st, key, C.c_float(1 + sum(row[0] for row in group)).value)


# 面板以 -1 表示永久。原生按绝对回合清理倍率层，得分层用 INT_MAX32，集中和好印象层用浮点无穷。
_PERMANENT_MULTIPLIER_EXPIRY = {
    "lesson_parameter_multiple": 2**31 - 1,
    "lesson_buff_multiple": float("inf"),
    "review_multiple": float("inf"),
}
_GAINS = {
    "lesson_buff_gain_multiple",
    "parameter_buff_gain_multiple",
    "aggressive_gain_multiple",
    "review_gain_multiple",
    "lesson_buff_gain_fix",
    "parameter_buff_gain_fix",
    "aggressive_gain_fix",
}


def _restore_sources(session, build, names):
    """从相同编成的独立开局只取面板已确认的来源，保留间接预约和同回合效果顺序。"""
    reference = build(1)
    state = reference.state
    counts = Counter(names)
    fields = []
    if counts["timers"]:
        if session.state.effect_timer_queue or session.state.end_turn_timer_queue:
            raise BattleConflict("预约队列已有其他来源")
        if len(state.effect_timer_queue) + len(state.end_turn_timer_queue) != counts["timers"]:
            raise BattleConflict("预约组数与本场编成不符")
        fields.extend(("effect_timer_queue", "end_turn_timer_queue"))
    if counts["lesson_parameter_multiple_down"]:
        if len(state.lesson_parameter_multiple_down_layers) != counts["lesson_parameter_multiple_down"] or (
            set(state.debuff_since) != {"lesson_parameter_multiple_down"} or session.state.debuff_since
        ):
            raise BattleConflict("开场减益来源无法唯一绑定")
        fields.extend(("lesson_parameter_multiple_down", "lesson_parameter_multiple_down_layers", "debuff_since", "_debuff_seq"))

    def install(view):
        src = reference._export().st
        for key in fields:
            setattr(view.g.st, key, getattr(src, key))

    alternate = build(2).state
    if any(getattr(alternate, k) != getattr(state, k) for k in fields):
        raise BattleConflict("开场来源受随机结果影响")
    session.edit(install)
    if any(getattr(session.state, k) != getattr(state, k) for k in fields):
        raise BattleConflict("原生开场效果回读不一致")


def configure(engine, rows, o, frame, d, number, stats):
    """从实际可操作画面重建试镜，不重复洗牌、触发和抽牌。"""
    from GakumasCLI.native import native_session
    from GakumasCLI.scenario.exam_loadout import build_produce_exam_session
    from GakumasCLI.scenario.observe_import import SCHEMA, import_observation

    master, uiobs = engine
    doc = opening_loadout(o, d, rows, audition_number=number, parameters=stats, allow_grid=d.get("piles_source") == "grid", frame=frame)
    for spec in doc["deck_cards"]:
        for mod in spec.get("customizes", ()):
            if (mod["id"], mod["customize_count"]) not in master.customizes:
                raise BattleConflict("改造 ID 或次数不在原生表中")
    anomaly = o["idol_card"]["planType"] == "ProducePlanType_Plan3"
    stance = d.get("stance") or [None, 0]
    if d.get("unresolved_effects") or (not anomaly and stance != [None, 0]):
        raise BattleConflict("存在未核实的效果或姿态")
    extra = d["additional_uses"]
    if type(extra) != int or not 0 <= extra <= 15 or not {"score", "block", "stamina"} <= frame.gauges.keys():
        raise BattleConflict("开场行动数或 HUD 未确认")
    if any(
        v.get("status") == "observed" and v.get("key") == "additionalCardUses" and v.get("value") != extra for v in o["battle_state"]["buffs"]
    ):
        raise BattleConflict("额外行动与主画面不一致")
    statuses, timed = {}, []
    if anomaly:
        if not d.get("stance") or not any(key == "full_power_point" for key, *_ in d["status"]):
            raise BattleConflict("未核实非凡指针或全力值")
        statuses.update(stance=stance[0], stance_step=stance[1])
    for key, value, duration in d["status"]:
        if key in _PERMANENT_MULTIPLIER_EXPIRY or key in _GAINS:
            timed.append((key, value, duration))
            continue
        if key == "parameter_buff_multiple" and duration > 0:
            value = duration
            timed.append(("parameter_buff_multiple_per_turn", 1, -1))
        if (
            key
            in (
                "stamina_consumption_down",
                "stamina_consumption_add",
                "block_restriction",
                "stamina_recover_restriction",
                "buff_consumption_add",
                "slump",
                "panic",
            )
            and duration > 0
        ):
            timed.append((key, value, duration))
            continue
        if key in ("anti_debuff", "stamina_consumption_down_fix", "stamina_consumption_add_fix") and duration in (-1, 0):
            timed.append((key, value, duration))
            continue
        if (
            key not in ("lesson_buff", "parameter_buff", "parameter_buff_multiple", "aggressive", "review", "full_power_point")
            or key in statuses
        ):
            raise BattleConflict(f"未支持的初始状态 {key}")
        if duration not in (-1, 0) and (not key.startswith("parameter_buff") or duration != value):
            raise BattleConflict("未支持的状态期限")
        statuses[key] = value
    # 仅当前线程的这次建档跳过开局结算，保留上游默认的完整建局行为。
    mode = native_session._lib().lib.lab_open_mode
    mode.argtypes = [C.c_int]
    mode.restype = None
    mode(1)
    try:
        s, meta = build_produce_exam_session(master, doc, seed=1)
    finally:
        mode(0)
    if meta["unverified"] or meta["unknown_produce_item_ids"]:
        raise BattleConflict("原生编成或布局未核实")
    # 首回合触发条件使用当时的属性，不以开局效果结算后的状态倒推出已触发。
    import_observation(s, dict(schema=SCHEMA, turn=1, turn_parameter_types=list(frame.remaining)))
    counts = s._lib.lab_observed_counts
    counts.argtypes = [C.c_void_p]
    counts.restype = C.c_int
    if counts(s._core):
        raise BattleConflict("开场道具触发计数无法初始化")
    s._dirty()
    counters = {}
    consumed = {t["enchant_id"]: t["spent_total"] for t in s.state.trigger_effect_states}
    for entry in d["item_inventory"].get("entries", ()):
        remaining = entry.get("remaining")
        if remaining is None:
            continue
        (item,) = [k["id"] for k in rows[entry["catalog_id"]]["game_keys"] if k["table"] == "ProduceItem"]
        limits = master.item_enchant_limits([item])
        active = [(key, limit) for key, limit in limits.items() if key in consumed and limit > 0]
        if len(active) != 1:
            raise BattleConflict("无法唯一绑定道具剩余次数")
        key, limit = active[0]
        if limit - consumed[key] != remaining:
            raise BattleConflict("开场道具次数与已识别余量冲突")
    add = s._lib.lab_observed_trigger
    add.argtypes = [C.c_void_p, C.c_int32]
    add.restype = C.c_int
    for key, limit, duration in d["ench"]:
        sid = s._round.ctx.sid(key)
        if sid < 0 or add(s._core, sid):
            raise BattleConflict(f"无法安装观测触发器 {key}")
        if (limit, duration) != (-1, -1):
            if sid in counters and counters[sid][0] != limit:
                raise BattleConflict("道具与效果面板的次数冲突")
            counters[sid] = (limit, duration)
    s._dirty()
    # 原生库仅允许在第一回合安装触发器，安装完成后再定位当前回合，不执行中间动作。
    import_observation(s, dict(schema=SCHEMA, turn=frame.turn, statuses=statuses, **frame.gauges))
    sources = [*frame.ordered_hand(d["piles"]["hand"]), *d["piles"]["deck"]]
    s.edit(restore, frame, extra, sources, master)
    if timed or counters or any(d.get(k) for k in ("timers", "costs", "pcount")):
        s.edit(_restore_effects, counters, timed, d)
        for key, read in (("timers", uiobs.timers), ("costs", uiobs.costs), ("pcount", uiobs.play_counts)):
            if Counter(map(tuple, read(s.state))) != Counter(map(tuple, d.get(key, ()))):
                raise BattleConflict(f"导入后效果队列变化：{key}")
    if d.get("opening_sources"):
        _restore_sources(s, lambda seed: build_produce_exam_session(master, doc, seed=seed)[0], d["opening_sources"])
    verify(s, frame)
    for zone in ("deck", "hand", "grave", "lost", "hold"):
        expected = Counter((c["id"], tuple(sorted(map(tuple, c.get("c", ()))))) for c in d["piles"][zone])
        actual = Counter(
            (
                c["produce_card_id"],
                tuple(sorted((m["id"], m["customize_count"]) for m in c.get("customizes") or ())),
            )
            for c in getattr(s.deck, zone)
        )
        if actual != expected:
            raise BattleConflict(f"导入后牌区实体变化：{zone}")
    if (
        s.state.playable != extra + 1
        or s.turn != frame.turn
        or s.state.turn_play_count != len(d["played"])
        or any(getattr(s.state, k) != v for k, v in frame.gauges.items())
    ):
        raise BattleConflict("导入后行动数、战斗数值或回合变化")
    exam = uiobs.exam_context(s, meta, doc)
    battle = ObservedSession(s, exam, uiobs.from_session)
    battle.played = list(d["played"])
    battle.removers = hand_operations(master_directory())[1]
    return battle


class _ObservedBranch(BattleSession):
    """只在原生副本上核对一次已发动作，不重新推理或发送输入。"""

    def _advance(self, after, prepare_draws):
        from GakumasCLI.native.native_session import NativeUnsupported

        if after is None or prepare_draws is not prepare:
            return super()._advance(after, prepare_draws)
        generated = set()
        conflicts = set()
        trial = None

        def bind(session, draws):
            nonlocal trial
            trial = session
            conflicts.clear()
            return prepare(session, draws, generated=generated, conflicts=conflicts)

        while True:
            try:
                return super()._advance(after, bind)
            except NativeUnsupported:
                # 原生按实际效果分别查山札实体和生成候选。只对尚未入手且同名等级冲突的
                # 当前位置改用画面基础等级，每个位置至多尝试一次，仍由原生核验来源和数量。
                index = trial._lib.lab_consumed(trial._core) if trial is not None else -1
                if index not in conflicts or index in generated:
                    raise
                generated.add(index)


class ObservedSession(BattleSession):
    """仅当一次随机移除可能来自两个牌区时保留一份原生副本，不手工搬牌或凭空补牌。"""

    alternate = None
    switches = 0

    def confirm(self, revision, after, reconcile, **kw):
        from GakumasCLI.native.native_session import NativeUnsupported

        if not self._pending or revision != self.revision:
            raise BattleConflict("操作版本错误")
        action, _, before = self._pending

        def branch(session):
            b = _ObservedBranch(session, self.exam, self.snapshot)
            b.revision = self.revision
            b.played = self.played.copy()
            b.record_input(revision, before, action)
            b.selection = self.selection
            b.confirm(revision, after, reconcile, **kw)
            return b.session, b.played

        def zones(session):
            return tuple(
                Counter((c["produce_card_id"], c["current_upgrade_count"]) for c in getattr(session.deck, k)) for k in ("deck", "grave", "lost")
            )

        prior = self.session
        other = None
        if self.alternate is not None:
            try:
                other, other_played = branch(self.alternate)
            except (ValueError, NativeUnsupported):
                pass
        try:
            current, played = branch(prior)
        except (ValueError, NativeUnsupported):
            if other is None:
                raise
            current, played = other, other_played
            other = None
            self.switches += 1
        if self.alternate is None and after and action[0] == "play" and before.hand[action[1]] in self.removers and other is None:
            # 只接受相同移除实体、同样的可见结果，且差别仅为同名同级牌所在的隐藏区域。
            left = zones(current)
            for offset in range(1, 9):
                candidate = prior.clone()
                candidate.deck.rng.state = (prior.deck.rng.state + offset * 0x9E3779B9) & 0xFFFFFFFF
                try:
                    alt, _ = branch(candidate)
                except (ValueError, NativeUnsupported):
                    continue
                right = zones(alt)
                if left[2] != right[2] or left[0] + left[1] != right[0] + right[1]:
                    continue
                if sum((left[0] - right[0]).values()) + sum((right[0] - left[0]).values()) != 1:
                    continue
                if any(getattr(current.state, k) != getattr(alt.state, k) for k in ("stamina", "score", "block", "playable")):
                    continue
                other = alt
                break
        self.session, self.played, self.alternate = current, played, other
        self._pending = None
        self.revision += 1
