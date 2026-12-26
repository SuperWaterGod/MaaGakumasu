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
from .cli_battle import BattleSession, BattleConflict, opening_loadout
from .onnx_runtime import VERSION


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
    for (key, level), support in zip(frame.hand, frame.support, strict=True):
        candidates = [c for c in pool if c["produce_card_id"] == key and c["current_upgrade_count"] == level - int(support)]
        if not candidates:
            raise ValueError((key, level, support))
        card = candidates[0]
        pool.remove(card)
        if support:
            card["support_upgrade_ids"] = [None] * int(support)
            view.deck.refresh_card(card)
        hand.append(card)
    view.deck.hand = hand
    view.deck.deck = pool


def prepare(trial, draws):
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
    for index, (key, visible, marker) in enumerate(draws):
        # 旧手牌只有在洗牌后才可能抽到，不能让旧牌的同名等级挤掉山札中的实体。
        pool = deck if index < initial else recycled
        matches = [c for c in pool if c["produce_card_id"] == key]
        # 洗牌时支援离手清除，临时强化仍在。先找符合可见等级的实体，再比较原等级。
        def tier(card):
            return card["current_upgrade_count"] - len(card.get("support_upgrade_ids") or ())

        observed = visible - int(marker)
        fitting = [c for c in matches if tier(c) == observed]
        options = {c["base_upgrade_count"] for c in fitting or matches}
        expected = observed
        if options and expected not in options:
            if len(options) != 1:
                raise ValueError((key, visible, marker, options))
            expected = min(options)
        candidates = [c for c in matches if c["base_upgrade_count"] == expected]
        different = len({tier(c) for c in candidates}) > 1
        tiers.append(observed if different and fitting else -1)
        if candidates:
            chosen = next(c for c in (fitting or candidates) if c["base_upgrade_count"] == expected)
            pool.remove(chosen)
            if marker and 1 <= visible - tier(chosen) <= 4:
                marker = visible - tier(chosen)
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
    """核对实体与顺序后，只补全有直接证据的支援层数。"""
    if tuple(c["produce_card_id"] for c in s.deck.hand) != frame.card_ids or s.state.unresolved_effects:
        raise BattleConflict("手牌实体顺序变化或存在未解析效果")
    if not any(frame.confirmed_support):
        return
    updates = {}
    for i, layers in enumerate(frame.confirmed_support):
        if not layers:
            continue
        card = s.deck.hand[i]
        key, target = frame.hand[i]
        missing = layers - len(card["support_upgrade_ids"])
        current = card["current_upgrade_count"]
        if (0 < missing <= layers <= 4 and target == current + missing
                and all((key, n) in (s.deck.card_master or {}) for n in range(current + 1, target + 1))):
            updates[i] = missing
    if updates:
        def apply(view):
            for index, count in updates.items():
                card = view.deck.hand[index]
                card["support_upgrade_ids"].extend([None] * count)
                view.deck.refresh_card(card)

        s.edit(apply)


def restore(view, frame, extra):
    from GakumasCLI.native import layout

    if view.deck.hand or view.deck.grave or view.g.st.play_count:
        raise BattleConflict("观测导入前发生了原生抽牌或出牌")
    seed_hand(view, frame)
    st = view.g.st
    st.n_turn_start_hand_numbers = len(view.deck.hand)
    for i, card in enumerate(view.deck.hand):
        layout._cardno_pack(card["number"], st.turn_start_hand_numbers[i], None, "opening")
    st.playable_add_stock = st.turn_playable_adds = extra
    st.playable_add_passing = int(extra > 0)
    st.turn_playable_start = st.playable = 1 + extra
    st.parameter_buff_passing_turn_start = int(st.parameter_buff_remaining > 0)
    st.review_turn_start = st.review
    st.addition_block = st.block


def configure(engine, rows, o, frame, d, number, stats):
    """从首个可操作画面导入已结算的开局，不重复洗牌、触发和抽牌。"""
    from GakumasCLI.native import native_session
    from GakumasCLI.scenario.exam_loadout import build_produce_exam_session
    from GakumasCLI.scenario.observe_import import SCHEMA, import_observation

    master, uiobs = engine
    doc = opening_loadout(o, d, rows, audition_number=number, parameters=stats, allow_grid=d.get("piles_source") == "grid")
    if any(d.get(k) for k in ("timers", "costs", "pcount", "unresolved_effects")) or (d.get("stance") or [None, 0]) != [None, 0]:
        raise BattleConflict("存在未导入的期限、姿态、费用或计数")
    extra = d["additional_uses"]
    if type(extra) != int or not 0 <= extra <= 15 or not {"score", "block", "stamina"} <= frame.gauges.keys():
        raise BattleConflict("开场行动数或 HUD 未确认")
    if any(
        v.get("status") == "observed" and v.get("key") == "additionalCardUses" and v.get("value") != extra for v in o["battle_state"]["buffs"]
    ):
        raise BattleConflict("额外行动与主画面不一致")
    statuses = {}
    for key, value, duration in d["status"]:
        if key not in ("lesson_buff", "parameter_buff", "parameter_buff_multiple", "aggressive", "review") or key in statuses:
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
    import_observation(s, dict(schema=SCHEMA, statuses=statuses, **frame.gauges))
    s.edit(restore, frame, extra)
    consumed = {t["enchant_id"]: t["spent_total"] for t in s.state.trigger_effect_states}
    for entry in d["item_inventory"].get("entries", ()):
        remaining = entry.get("remaining")
        if remaining is None:
            continue
        (item,) = [k["id"] for k in rows[entry["catalog_id"]]["game_keys"] if k["table"] == "ProduceItem"]
        limits = master.item_enchant_limits([item])
        counters = [limit - consumed[key] for key, limit in limits.items() if key in consumed and limit > 0]
        if counters != [remaining]:
            raise BattleConflict("开场道具次数与已识别余量冲突")
    add = s._lib.lab_observed_trigger
    add.argtypes = [C.c_void_p, C.c_int32]
    add.restype = C.c_int
    for key, limit, duration in d["ench"]:
        sid = s._round.ctx.sid(key)
        if sid < 0 or (limit, duration) != (-1, -1) or add(s._core, sid):
            raise BattleConflict(f"无法安装观测触发器 {key}")
    s._dirty()
    verify(s, frame)
    expected = Counter((c["id"], c["u"]) for c in d["piles"]["deck"])
    if Counter((c["produce_card_id"], c["current_upgrade_count"]) for c in s.deck.deck) != expected:
        raise BattleConflict("导入后山札实体变化")
    if s.state.playable != extra + 1 or s.state.block != frame.gauges["block"] or s.turn != 1:
        raise BattleConflict("导入后行动数、元气或回合变化")
    battle = ObservedSession(s, uiobs.exam_context(s, meta, doc), uiobs.from_session)
    battle.removers = {
        k["id"]
        for row in rows.values()
        if "removeRandom[" in (row.get("actions") or "")
        for k in row.get("game_keys", ())
        if k["table"] == "ProduceCard"
    }
    return battle


@lru_cache(maxsize=1)
def _research_effects(tables):
    """跨期同名道具只有在触发条件、次数、期限和效果引用都一致时才可合并。"""
    def records(name):
        with (tables / f"{name}.jsonl").open("rb") as stream:
            for line in stream:
                yield json.loads(line)["decoded"]

    enchants = {row["id"]: {k: v for k, v in row.items() if k not in ("id", "produceDescriptions")}
                for row in records("ProduceExamStatusEnchant")}
    effects = {}
    for row in records("ProduceItemEffect"):
        enchant = enchants.get(row.get("produceExamStatusEnchantId"))
        if enchant:
            effects[row["id"]] = {**row, "id": None, "produceExamStatusEnchantId": enchant}
    return effects


def bind_items(panel, rows, tables):
    """活动道具在正式库可能没有条目，按当前 master 的同名正文查唯一版本。"""
    from .catalog import normalize_name
    from .onnx_effects import effect_text

    items = {}
    for line in (tables / "ProduceItem.jsonl").read_bytes().splitlines():
        row = json.loads(line)["decoded"]
        if row.get("isResearch") and row.get("name"):
            items.setdefault(normalize_name(row["name"]), []).append(row)

    def canonical(text):
        return normalize_name(effect_text(text).replace("試験・ステージ", "レッスン"))

    def resolve(titles, tile):
        names = {normalize_name(t["text"]) for t in titles if t["confidence"] >= 0.9}
        keys = names & items.keys()
        if not keys:
            return None
        (name,) = keys
        lines = panel.ocr(tile, [90, 0, tile.shape[1] - 92, len(tile)])
        body = [canonical(t["text"]) for t in lines if t["confidence"] >= 0.8 and normalize_name(t["text"]) != name]
        hits = []
        for row in items[name]:
            desc = canonical("".join(x.get("text", "") for x in row.get("produceDescriptions", [])))
            if desc and all(v in desc for v in body) and sum(len(v) for v in set(body)) >= 0.90 * len(desc):
                hits.append(row)
        if len(hits) > 1:
            effects = _research_effects(tables)

            def signature(row):
                ids = row.get("produceItemEffectIds")
                if not ids or row.get("skills") != [{"produceItemEffectId": key} for key in ids] or not all(k in effects for k in ids):
                    return row["id"]
                return row.get("planType"), row.get("effectGroupIds"), [effects[k] for k in ids]

            if all(signature(row) == signature(hits[0]) for row in hits[1:]):
                hits = [min(hits, key=lambda row: row["id"])]
        if len(hits) != 1:
            raise BattleConflict(f"活动道具正文未唯一确认 {name} {body}")
        key = "master/" + hits[0]["id"]
        rows[key] = dict(name=name, game_keys=[dict(id=hits[0]["id"], table="ProduceItem")])
        return key

    panel.item_resolver = resolve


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
            b = BattleSession(session, self.exam, self.snapshot)
            b.revision = self.revision
            b.played = self.played.copy()
            b.record_input(revision, before, action)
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
        if self.alternate is None and after and action[0] == "play" and before.hand[action[1]][0] in self.removers and other is None:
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
