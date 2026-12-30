"""连接培育会话、现场详情和原生试镜控制器。"""

import json
import time
import uuid
from contextlib import contextmanager
from collections import Counter

from utils import logger
from utils.image_io import read_image

from . import exam_vision as ev
from . import onnx_runtime as rt
from .icons import IDOL_NAMES, UpstreamIcons
from .state import normalized_image
from .capture import ROOT
from .resources import data_directory
from .cli_battle import BattleFrame, BattlePilot, BattleShadow, BattleConflict
from .cli_native import verify, prepare, configure, load_engine
from .battle_grid import OpeningGrid
from .onnx_panels import ExamPanels, page_shift
from .cli_progress import ExamProgress
from .onnx_effects import master_rows, audition_enchants


@contextmanager
def _using(capture, context):
    previous = capture.context
    capture.context = context
    try:
        yield
    finally:
        capture.context = previous


def read_selection(capture, context, image, stage):
    """按实际选择页核对 NIA 三维与体力。"""
    if not stage or not capture.battle_vision:
        return None
    try:
        stats, hp = ev.selection(normalized_image(image))
        if hp and all(stats.values()):
            return stage, stats, hp
    except Exception as exc:
        logger.warning(f"试镜选择页未确认：{exc}")
        return None


def _last_record(session, *, nia):
    """仅查同一培育的历史片段。缺图或记录不完整时不向前借用其他轮次的数据。"""
    if not session.get("resumed"):
        return None
    state = session["state"]
    root = session["path"].parent.resolve()
    retry = False
    lowered = 0
    for segment in reversed(state["segments"]):
        folder = (root.parent / segment["relative_path"]).resolve()
        if folder.parent != root:
            return None
        events = folder / "events.jsonl"
        if not events.is_file():
            continue
        for line in reversed(events.read_bytes().splitlines()):
            event = json.loads(line)
            if nia:
                if event.get("session_id") != state["session_id"]:
                    return None
                if not retry and not state.get("onnx_exam") and event.get("kind") in ("decision_before", "input_issued"):
                    return None
                if event.get("node") == "ProduceNIAFailedRetryConfirm" and event.get("framework_action_succeeded"):
                    retry = True
                if event.get("node") == "ProduceNIAFailedRetryLastChallenge" and event.get("framework_action_succeeded"):
                    if not retry:
                        return None
                    lowered += 1
                if event.get("kind") != "option_choice" or event.get("title") != "试镜选择":
                    continue
            elif event.get("kind") != "produce_event_choice":
                continue
            if retry and not state.get("onnx_exam"):
                session["legacy_retry"] = lowered
            return (folder, event) if event["session_id"] == state["session_id"] else None
    return None


def _resume_selection(session, context):
    """优先使用同一场选档记录。重试可复用三维与体力上限，档位另行核对。"""
    state, capture = session["state"], session["capture"]
    stage, number = capture.audition_index, capture.audition_number
    if not stage or not number:
        return None
    if state.get("onnx_selection"):
        saved = state["onnx_selection"]
        if (saved["stage"], saved["number"]) != (stage, number):
            return None
        if len(saved["stats"]) == 3 and all(type(n) is int and n > 0 for n in [*saved["stats"], saved["hp"]]):
            return stage, dict(enumerate(saved["stats"], 1)), saved["hp"]
        return None
    try:
        if record := _last_record(session, nia=True):
            folder, event = record
            thresholds = sorted(map(int, event["observations"]["试镜门槛"].split("-")))
            initial = thresholds.index(event["target_threshold"]) + 1
            if "legacy_retry" in session:
                # 旧版可能已把前几次降档写入当前档位，仅扣除尚未计入的部分。
                session["legacy_retry"] -= initial - number
            if initial < number or (initial != number and "legacy_retry" not in session):
                return None
            path = (folder / event["frame"]["path"]).resolve()
            if path.parent == folder / "frames" and path.is_file():
                return read_selection(capture, context, read_image(path), stage)
    except (KeyError, ValueError, TypeError, OSError) as exc:
        logger.warning(f"ONNX 旧选档记录无法读取：{exc}")
    return None


class OpeningPanels(ExamPanels):
    """仅复用面板操作、滚动与图像定位，建档不读取说明文字。"""

    def __init__(self, context, vision):
        super().__init__(context)
        self.deadline = time.monotonic() + 120
        self.last = None
        self.vision = vision

    def read_turn(self):
        image = self.tap(60, 90)
        rates = ev.turn_rates(image)
        turn = ev.number(image, 100, 130, 17, 36, 17, dark=True)
        if not all(rates):
            raise BattleConflict("回合面板倍率未确认")
        self.close_detail(lambda frame: ev.turn_rates(frame) == rates)
        return dict(turn=turn, permil=[rate*10 for rate in rates])

    def read_piles(self, grid):
        image = grid.view(self, self.tap(557, 1200), "grid")
        try:
            piles = grid.read(self, image, page_shift)
            if not piles:
                raise BattleConflict(grid.reason)
            return piles
        finally:
            if not self.tasker.stopping:
                self.close_detail(self.pile_view_button)

    def close_detail(self, visible):
        """仅在连续两帧仍显示原面板时重试关闭一次。"""
        if visible(self.tap(360, 1160)) and visible(self.shot()):
            self.tap(360, 1160)

    def item_rows(self, sheet):
        entries = []
        for tile in ev.tiles(sheet):
            key = ev.item_art(self.vision.hand_icons, tile)
            if not key and self.vision.drink_reader:
                key = self.vision.drink_reader.catalog.exact_title(ev.panel_title(tile, self.vision._read_title), "p_item")
            if not key:
                raise BattleConflict("本场道具图标或强化版本不唯一")
            remaining = ev.number(tile, 72, 22, 16, 18, 12)
            entries.append(dict(catalog_id=key, remaining=remaining))
        keys = [e["catalog_id"] for e in entries]
        if not keys or len(set(keys)) != len(keys):
            raise BattleConflict("道具列表为空或重复")
        return dict(entries=entries, catalog_ids=keys)

    def shot(self):
        if self.tasker.stopping or time.monotonic() > self.deadline:
            raise InterruptedError("试镜建档已停止或超时")
        self.last = super().shot()
        return self.last

    def opening(self, observed, frame, scenario, level, stage, number, rows, catalog, fresh, prior=()):
        state = observed["battle_state"]
        idol = observed["idol_card"]
        if not {"stamina", "block"} <= frame.gauges.keys():
            raise BattleConflict("无法核对试镜体力或元气")
        if not fresh or frame.turn != 1 or frame.gauges.get("score") != 0:
            raise BattleConflict("仅接管确认的新开场或同场断点，请手动完成当前试镜")

        def check():
            if self.last is None or not self.vision.verify_battle_target(self.last, state, None, None):
                raise BattleConflict("详情关闭后未确认原回合")

        self.shot()
        check()
        details = self.read_turn()
        check()
        if details["turn"] != frame.turn:
            raise BattleConflict("回合详情与主画面不一致")
        produce = "produce-" + rt.NATIVE_EXAMS[scenario, level]
        tables = rt.cli_directory(self.vision.hand_icons.directory) / "tables"
        if not stage:
            configs = {r["id"] for r in master_rows(tables,"ProduceExamBattleConfig") if r.get("turn")==len(frame.remaining)}
            stages = {r["stepType"]["number"]-15 for r in master_rows(tables,"ProduceStepAuditionDifficulty")
                      if r["produceId"]==produce and r["id"]==idol.get("produceStepAuditionDifficultyId")
                      and r["number"]==number and r.get("produceExamBattleConfigId") in configs}
            if len(stages)!=1:
                raise BattleConflict("无法按本场回合数唯一确认考试轮次")
            stage = stages.pop()
        details.update(produce=produce, audition_index=stage, played=[])
        prefix = rt.exam_gimmick_prefix(idol, scenario, level, stage, number)
        prefix = audition_enchants(tables, rt.master_directory(), idol, prefix, frame.turn)
        details.update(self.read_panel(44, 261, lambda sheet: ev.opening_status(sheet, prefix, rt.master_directory(), self.vision)))
        check()
        grid = OpeningGrid(self.vision.hand_icons, rows, frame.hand, frame.support, prior)
        piles = self.read_piles(grid)
        details.update(piles_source="grid", piles=piles)
        check()
        details["item_inventory"] = self.read_panel(666, 276, self.item_rows)
        check()

        observed_after = self.vision.analyze(self.last, catalog)
        observed_after["panel_card_ids"] = [c["id"] for c in piles["hand"]]
        current = BattleFrame.read(observed_after, rows)
        resolved = frame.opening_hand(current, piles)
        if resolved.hand != frame.hand or resolved.support != frame.support or not all(frame.visible_levels):
            logger.debug(f"试镜强化核对：开窗 {frame.hand}，关窗 {current.hand}，采用 {resolved.hand}，支援 {resolved.support}")
        if scenario == "NIA":
            # 选档后至再挑战之间基础牌组不变。临时支援只作用于本次起手。
            cards = [[c["id"], c["u"]] for c in piles["deck"]]
            cards.extend([key, level - layers] for (key, level), layers in zip(resolved.hand, resolved.support, strict=True))
            details["base_cards"] = sorted(cards)
            if prior and Counter(k for k, _ in cards) != Counter(k for k, _ in prior):
                raise BattleConflict("再挑战基础牌组与本阶段建档不符")
        return details, resolved


def create_trial(context, session, image):
    """只在未发输入、未打开详情时允许不支持的场次返回流派。"""
    capture = session["capture"]
    vision = capture.battle_vision
    selection = capture.selection
    idol = capture._idol_card
    if not vision or image is None:
        logger.warning("ONNX 缺少画面或识别器，无法判断场次")
        return None
    with _using(capture, context):
        hud = ev.exam_state(vision.state_reader, normalized_image(image), True)
    if hud.get("layout") != "exam" or not hud.get("hud_present"):
        logger.debug(f"ONNX 未识别到试镜界面，使用流派策略：{hud.get('layout')}")
        return None
    if not capture.battle_profile or not selection or not idol or not idol.get("idolCardId") or not capture.skill_catalog:
        raise BattleConflict("ONNX 未确认试镜编成、偶像或数据库")
    state = session["state"]
    bindings = state["bindings"]
    scenario = bindings["scenario"]
    if idol.get("planType") not in ("ProducePlanType_Plan1", "ProducePlanType_Plan2", "ProducePlanType_Plan3"):
        logger.info("ONNX 暂未接管此编成，本场使用流派策略")
        return None
    level = bindings["difficulty"]
    if isinstance(level, list):
        level = level[0] if len(level) == 1 else None
    if (scenario, level) not in rt.NATIVE_EXAMS:
        logger.warning(f"ONNX 剧本、难度或画面未确认，使用流派策略：{scenario} {level}")
        return None
    retry = False
    prior = ()
    if scenario == "NIA":
        selected = session.get("onnx_selection") or _resume_selection(session, context)
        number = capture.audition_number
        if not selected or not number or capture.audition_index != selected[0]:
            raise BattleConflict("NIA 选档阶段、档位或属性缺失，无法确认本场试镜")
        session["onnx_selection"] = selected
        stage, stats, hp = selected
        if (saved := state.get("onnx_selection")) and saved["stage"] == stage:
            prior = saved.get("base_cards", ())
        lowered = state.get("nia_retry", session.get("legacy_retry"))
        retry = lowered is not None
        if retry:
            if type(lowered) is not int or not 0 <= lowered < number:
                raise BattleConflict("再挑战选档尚未确认")
            number -= lowered
    else:
        number = 1
        hp = capture.observed_max_stamina
        stats = {i: selection.attributes.get(name) for i, name in enumerate(("Vo", "Da", "Vi"), 1)}
        if not any(stats.values()) and (record := _last_record(session, nia=False)):
            obs = record[1]["observations"]
            values = obs["attributes"]
            stats = {i: (values[k].get("value") or {}).get("current") for i, k in enumerate(("Vo", "Da", "Vi"), 1)}
            hp = hp or (obs["health"].get("value") or {}).get("max")
        stage = None
        if scenario == "HIF":
            stage = session.get("hif_exam_round") or state.get("hif_exam_round")
            if level == "本战":
                stage = 3 if state.get("hif_final_outcome") == "intermediate" or stage == 2 else 1
    if not hp or not all(type(v) is int and v >= 0 for v in stats.values()):
        raise BattleConflict("ONNX 缺少体力上限或三维，无法核对试镜编成")
    data = data_directory(ROOT)
    engine = load_engine(rt.cli_directory(data))
    name = idol["偶像名称"].replace(" ", "")
    vision.hand_icons = UpstreamIcons(data, IDOL_NAMES.index(name) + 1 if name in IDOL_NAMES else None)
    rows = dict(selection.rows)
    shadow = BattleShadow(rows, rt.decide, verify, prepare)
    history = state.get("onnx_exam") if session.get("resumed") and not session.get("battle_exit_seen") else None
    if history and (history["number"] != number or (stage and history["stage"] != stage)):
        history = None

    manual = session.get("manual_audition")
    fresh = manual is False or (manual is None and (session.get("fresh_game_started_in_segment") or session.get("battle_exit_seen")))
    if manual is None and (retry or (history and history.get("opening"))):
        fresh = True
    if manual is True or (not (history and history.get("attempt") and "path" in session) and not fresh):
        raise BattleConflict("本场没有可恢复的断点，等待下一场自动接管")

    progress = None
    if "path" in session:
        attempt = (history or {}).get("attempt") or uuid.uuid4().hex
        versions = state["segments"][-1]["metadata"]["version_files"]
        identity = [state["session_id"], attempt, scenario, level, idol["idolCardId"], number, [stats[i] for i in (1, 2, 3)], hp, versions]
        progress = ExamProgress(session["path"].with_name("onnx_exam.json"), identity)

    def setup(observed, frame, details):
        if history and history.get("attempt") and details["audition_index"] != history["stage"]:
            raise BattleConflict("试镜断点与当前场次不一致")
        for key in details["item_inventory"]["catalog_ids"]:
            if key.startswith("master/"):
                rows.setdefault(key, dict(game_keys=[dict(id=key[7:], table="ProduceItem")]))
        return configure(engine, rows, observed, frame, details, number, stats)

    def build(observed, frame):
        from .sessions import SESSIONS

        if progress and fresh and frame.turn == 1 and frame.gauges.get("score") == 0:
            # 开场建档可能在翻页时中断。只保留输入前的现场依据，不创建已执行动作。
            opening = [list(frame.card_ids), list(frame.drinks), list(frame.slots), list(frame.remaining), frame.gauges.get("stamina")]
            if history and history.get("opening") != opening:
                raise BattleConflict("当前手牌、饮料、日程或体力与中断开场不符")
            if retry:
                state.pop("nia_retry", None)
                session.pop("legacy_retry", None)
                state["audition_number"] = capture.audition_number = number
                state["onnx_selection"] = dict(stage=stage, number=number, stats=[stats[i] for i in (1, 2, 3)], hp=hp, base_cards=prior)
                logger.info(f"ONNX 按选档记录恢复 NIA 再挑战 · 第 {stage} 阶段 · 第 {number} 档")
            state["onnx_exam"] = dict(stage=stage, number=number, opening=opening)
            SESSIONS.persist(session)
        with _using(capture, context):
            panel = OpeningPanels(context, vision)
            details, frame = panel.opening(observed, frame, scenario, level, stage, number, rows, capture.skill_catalog, fresh, prior)
        battle = setup(observed, frame, details)
        if progress:
            if scenario == "NIA" and state.get("onnx_selection"):
                state["onnx_selection"]["base_cards"] = details.pop("base_cards")
            progress.open(observed, frame, details)
            state["onnx_exam"] = {"stage": details["audition_index"], "number": number, "attempt": attempt,
                                  "types": battle.exam["types"], "cards": sorted({c["id"] for pile in details["piles"].values() for c in pile})}
            SESSIONS.persist(session)
        shadow.frame = frame
        logger.info(f"ONNX 已接管 {scenario} {level} · 第 {details['audition_index']} 阶段 · 第 {frame.turn} 回合"
                    f" · 本回合已用 {len(details['played'])} 张 · {details['piles_source']}")
        return battle

    pilot = BattlePilot(shadow, build, progress=progress)
    if progress:
        pilot.rebuild = lambda: progress.restore(pilot, setup)
    if progress and history and history.get("attempt"):
        progress.restore(pilot, setup)
        logger.info(f"ONNX 已恢复试镜断点，已确认 {shadow.battle.revision} 次操作，等待现场核对")

    def read(image, candidates):
        with _using(capture, context):
            obs = vision.analyze(image, capture.skill_catalog, candidates, stability_only=pilot.needs_first_sample)
        obs.update(idol_card=idol, max_stamina=hp)
        return obs

    def result_seen(image):
        if image is None:
            return False
        array = normalized_image(image)
        with _using(capture, context):
            return ev.result_panel(
                array, scenario == "HIF" and level == "本战", vision.match_buff_templates if scenario == "NIA" else None,
                hif_selection=scenario == "HIF" and level == "预选拔",
            )

    return pilot, read, result_seen
