"""连接培育会话、首回合详情和原生试镜控制器。"""

import re
import time
from contextlib import contextmanager

from utils import logger

from . import onnx_runtime as rt
from .icons import IDOL_NAMES, UpstreamIcons
from .state import number_field, normalized_image
from .capture import ROOT
from .resources import data_directory
from .cli_battle import BattleFrame, BattlePilot, BattleShadow, BattleConflict
from .cli_native import verify, prepare, configure, bind_items, load_engine
from .settlement import read_hif_exam, read_hif_final, ranking_observation, highlighted_player_row
from .battle_grid import OpeningGrid
from .onnx_panels import ExamPanels


@contextmanager
def _using(capture, context):
    previous = capture.context
    capture.context = context
    try:
        yield
    finally:
        capture.context = previous


def read_selection(capture, context, image, stage):
    """按实际选择页核对 NIA 三维与体力，无法确认时本场沿用流派。"""
    if not stage or not capture.battle_vision:
        return None
    try:
        with _using(capture, context):
            stats, hp = _selection(capture.battle_vision._read_title, normalized_image(image))
            return stage, stats, hp
    except Exception as exc:
        logger.warning(f"试镜选择页未确认：{exc}")
        return None


def _selection(ocr, image):
    stats = {}
    for i, x in enumerate((159, 325, 495), 1):
        roi = [x, 410, 106, 44]
        n = number_field(ocr(image, roi), roi, maximum=2000, minimum_confidence=0.95)["value"]
        if not n:
            raise BattleConflict("选择图属性未确认")
        stats[i] = n

    def health(roi):
        values = set()
        for token in ocr(image, roi):
            match = re.fullmatch(r"(\d+)/(\d+)", token["text"].replace(" ", ""))
            if match and token["confidence"] >= .95:
                current, maximum = map(int, match.groups())
                if 0 <= current <= maximum and maximum > 0:
                    values.add((current, maximum))
        return values

    hp = health([321, 48, 122, 44])
    if not hp:
        # 数字边缘或心形图标影响置信度时，仅复读同帧体力区域，要求两种裁切一致。
        hp = health([325, 50, 113, 40])
        if hp != health([327, 45, 110, 50]):
            raise BattleConflict("选择图体力复核冲突")
    if len(hp) != 1:
        raise BattleConflict("选择图体力未确认")
    return stats, next(iter(hp))[1]


def bonus_score(tokens):
    """排名页已消失时，奖励标题和同排三项得分可独立确认试镜结束。"""
    reliable = [t for t in tokens if t.get("confidence", 0) >= .9]
    if not any(t["text"] == "オーディションボーナス" and 140 < t["box"][1] < 300 for t in reliable):
        return None
    points = sorted((t["box"][0], t["box"][1], int(m[1].replace(",", ""))) for t in reliable
                    if 800 < t["box"][1] < 940 and (m := re.fullmatch(r"(\d+|\d{1,3}(?:,\d{3})+)\s*Pt", t["text"])))
    if len(points) == 3 and all(x // 240 == i and abs(y - points[0][1]) < 20 for i, (x, y, _) in enumerate(points)):
        return sum(p[2] for p in points)


class OpeningPanels(ExamPanels):
    """每次尝试只读一次详情，切换面板前核验是否已返回原回合。"""

    def __init__(self, context, vision, rows, tables):
        super().__init__(context, vision._read_title, rows, rt.master_directory())
        self.deadline = time.monotonic() + 120
        self.last = None
        self.vision = vision
        bind_items(self, rows, tables)

    def shot(self):
        if self.tasker.stopping or time.monotonic() > self.deadline:
            raise InterruptedError("试镜建档已停止或超时")
        self.last = super().shot()
        return self.last

    def opening(self, observed, frame, scenario, level, stage, number, rows, catalog, fresh):
        state = observed["battle_state"]
        idol = observed["idol_card"]
        if frame.turn != 1 or frame.gauges.get("score") != 0:
            raise BattleConflict("只接管零分首回合")

        def check():
            if self.last is None or not self.vision.verify_battle_target(self.last, state, None, None):
                raise BattleConflict("详情关闭后未确认原回合")

        self.shot()
        check()
        details = self.read_turn()
        check()
        if not details or details["turn"] != 1:
            raise BattleConflict("无法确认首回合详情")
        actual = details.get("audition_index")
        if actual and stage and actual != stage:
            raise BattleConflict("考试轮次与选择页不一致")
        stage = actual or stage
        if not stage:
            raise BattleConflict("无法核对考试轮次")
        produce = "produce-" + rt.NATIVE_EXAMS[scenario, level]
        played = [] if fresh else self.read_played(1)
        if played != []:
            raise BattleConflict(self.played_failure or "战斗日志显示本回合已操作")
        if not fresh:
            check()
        details.update(produce=produce, audition_index=stage, played=played)
        prefix = rt.exam_gimmick_prefix(idol, scenario, level, stage, number)
        details.update(self.read_effects(state, rt.master_directory(), prefix, idol_plan=idol["planType"]))
        check()
        if details.get("status") is None:
            raise BattleConflict(f"开场效果未确认：{details.get('unresolved_effects')}")
        grid = OpeningGrid(self.vision.hand_icons, rows, frame.hand, frame.support)
        piles = self.read_piles(rt.master_directory(), opening_grid=grid)
        check()
        if not piles or not piles.get("hand"):
            raise BattleConflict(f"牌区读取失败：{self.pile_failure}")
        details["piles"] = piles
        details["piles_source"] = "grid" if piles["hand"][0].get("source") == "grid" else "detail"
        details["item_inventory"] = self.read_items()
        check()
        current = BattleFrame.read(self.vision.analyze(self.last, catalog), rows)
        if (current.turn, current.hand, current.drinks, current.support) != (frame.turn, frame.hand, frame.drinks, frame.support):
            raise BattleConflict("详情关闭后手牌或饮料已变化")
        return details


def create_trial(context, session, image):
    """只在未发输入、未打开详情时允许不支持的场次返回流派。"""
    capture = session["capture"]
    vision = capture.battle_vision
    selection = capture.selection
    idol = capture._idol_card
    if not vision or not selection or not idol or not idol.get("idolCardId") or not capture.skill_catalog:
        logger.warning("ONNX 未确认偶像或数据库，本场使用流派策略")
        return None
    if idol.get("planType") not in ("ProducePlanType_Plan1", "ProducePlanType_Plan2"):
        logger.info("ONNX 暂未接管非凡，本场使用流派策略")
        return None
    state = session["state"]
    bindings = state["bindings"]
    scenario = bindings["scenario"]
    level = bindings["difficulty"]
    if isinstance(level, list):
        level = level[0] if len(level) == 1 else None
    if (scenario, level) not in rt.NATIVE_EXAMS or image is None:
        return None
    with _using(capture, context):
        hud = vision.state_reader.read(normalized_image(image), stability_only=True)
    if hud.get("layout") != "exam" or not hud.get("hud_present"):
        return None
    if (hud.get("turn_ring") or {}).get("turn", 1) != 1:
        return None
    if scenario == "NIA":
        selected = session.get("onnx_selection")
        number = capture.audition_number
        if not selected or not number or capture.audition_index != selected[0]:
            return None
        stage, stats, hp = selected
    else:
        number = 1
        hp = capture.observed_max_stamina
        stats = {i: selection.attributes.get(name) for i, name in enumerate(("Vo", "Da", "Vi"), 1)}
        stage = None
        if scenario == "HIF":
            stage = session.get("hif_exam_round") or state.get("hif_exam_round")
            if level == "本战":
                stage = 3 if state.get("hif_final_outcome") == "intermediate" or stage == 2 else 1
    if not hp or not all(type(v) is int and v >= 0 for v in stats.values()):
        logger.warning("ONNX 缺少体力上限或三维，本场使用流派策略")
        return None
    data = data_directory(ROOT)
    engine = load_engine(data / "gkms-cli")
    name = idol["偶像名称"].replace(" ", "")
    vision.hand_icons = UpstreamIcons(data, IDOL_NAMES.index(name) + 1 if name in IDOL_NAMES else None)
    rows = dict(selection.rows)
    shadow = BattleShadow(rows, rt.decide, verify, prepare)

    def build(observed, frame):
        with _using(capture, context):
            panel = OpeningPanels(context, vision, rows, data / "gkms-cli/tables")
            fresh = session.get("fresh_game_started_in_segment") or session.get("battle_exit_seen")
            details = panel.opening(observed, frame, scenario, level, stage, number, rows, capture.skill_catalog, fresh)
        battle = configure(engine, rows, observed, frame, details, number, stats)
        logger.info(f"ONNX 已接管 {scenario} {level} · 第 {details['audition_index']} 阶段 · {details['piles_source']}")
        return battle

    pilot = BattlePilot(shadow, build)

    def read(image, candidates):
        with _using(capture, context):
            obs = vision.analyze(image, capture.skill_catalog, candidates, stability_only=pilot.needs_first_sample)
        obs.update(idol_card=idol, max_stamina=hp)
        return obs

    def result_seen(image):
        if image is None:
            return False
        with _using(capture, context):
            array = normalized_image(image)
            tokens = vision._read_title(array, [0, 0, 720, 1280])
        if scenario == "HIF":
            if level == "本战":
                result = read_hif_final(tokens)
                return bool(result and result[0]["round"] == (2 if stage == 3 else 1))
            result = read_hif_exam(tokens, highlighted_player_row(array))
            return bool(result and (not stage or result[0]["round"] == stage))
        return bool(ranking_observation(tokens) or bonus_score(tokens) is not None)

    return pilot, read, result_seen
