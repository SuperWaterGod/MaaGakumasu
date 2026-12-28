"""培育选项动作；流水线注册名称与原行为保持不变。"""

import json
import random
import unicodedata
from typing import Any, Dict, List, Optional

import numpy as np
from utils import logger
from maa.context import Context
from maa.custom_action import CustomAction
from utils.task_control import wait_running, click_running, double_click_running
from maa.agent.agent_server import AgentServer

from .icons import drink_scroll
from .state import PRODUCE_FRAME_SIZE, scale_box, normalized_image, produce_observation, read_produce_health, read_produce_attributes
from .capture import produce_fast_mode, produce_onnx_enabled
from .console import log_operation
from .rewards import rgb_image, orange_mask
from .sessions import SESSIONS
from .selection import debug_choice, choose_hif_item


@AgentServer.custom_action("ProduceChooseWorkAuto")
class ProduceChooseWorkAuto(CustomAction):
    """
    处理选择工作类型的窗口

    选择逻辑：
    - 体力 > 10 时：选择会扣除体力对应的工作（health_position 指定的位置）
      - 单个位置 [2] 或 [3]：选择对应的工作
      - 无位置或多位置 [2,3]：随机选择
    - 体力 <= 10 时：选择不扣除体力对应的工作
      - [2] → 选择第三个（位置3不扣体力）
      - [3] → 选择第二个（位置2不扣体力）
      - 其他情况 → 选择第一个
    """

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        first_roi = [100, 760]
        second_roi = [100, 880]
        third_roi = [100, 1000]
        image = context.tasker.controller.post_screencap().wait().get()
        health_data = self._get_health(context, image)
        current = health_data["current"] if health_data else 0

        health_position = self._get_health_position(context, image)

        if current > 10:
            if health_position and len(health_position) == 1:
                box = second_roi if health_position[0] == 2 else third_roi
            else:
                box = random.choice([first_roi, second_roi, third_roi])
        else:
            if health_position == [2]:
                box = third_roi
            elif health_position == [3]:
                box = second_roi
            else:
                box = first_roi
        clicked = click_running(context.tasker, *box)
        record_option(context, "工作选择", f"点击第{[first_roi, second_roi, third_roi].index(box) + 1}项", image,
                      {"health": self.health_observation}, {"health": current}, actual_point=box,
                      framework_action_succeeded=clicked)
        return not context.tasker.stopping

    def _get_health(self, context: Context, image) -> Optional[dict]:
        value = read_produce_health(context, image)
        self.health_observation = produce_observation(value, "ProduceRecognitionHealth")
        return value


    @staticmethod
    def _get_health_position(context: Context, image) -> Optional[list]:
        """
        获取扣除体力的图标位置

        Returns:
            None: 未检测到扣体力图标
            [2]: 第二个位置扣体力
            [3]: 第三个位置扣体力
            [2,3]: 第二和第三个位置都扣体力
        """
        reco_detail = context.run_recognition(
            "ProduceRecognitionHealthFlag",
            image,
            pipeline_override={"ProduceRecognitionHealthFlag": {"roi": [370, 830, 320, 290]}},
        )
        if reco_detail.hit:
            position = []
            for result in reco_detail.filtered_results:
                health_box_y = result.box[1]
                if health_box_y > 970:
                    position.append(3)
                else:
                    position.append(2)
            return position
        return None


@AgentServer.custom_action("ProduceChooseOptionsAuto")
class ProduceChooseOptionsAuto(CustomAction):
    """
    处理选择选项的窗口

    根据当前得分自动选择属性选项：
    1. 获取第一、第二、第三属性的当前分数
    2. THIRD_ATTR_PROBABILITY 概率选择第三属性，剩余概率选择第二属性
    3. 同一目标属性有多行时随机选择。HIF 全无属性外出仍选择最下行
    4. 若目标选项不可用，按优先级 fallback：null > 第二属性 > 第三属性 > 随机
    """

    OPTIONS_CONFIG = {
        "Vo": "produce/choose_Vo.png",
        "Da": "produce/choose_Da.png",
        "Vi": "produce/choose_Vi.png",
        "null": "produce/choose_null.png",
    }
    CLICK_DELAY = 0.5
    THIRD_ATTR_PROBABILITY = 0.6  # 选择第三属性的概率，剩余概率选择第二属性

    def __init__(self):
        super().__init__()
        self.first = "Vi"
        self.second = "Da"

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        """
        执行自动选择选项

        Returns:
            bool: 选择成功返回 True，否则返回 False
        """
        preference = (
            context.get_node_data("ProduceChooseNIAEventFlag")
            .get("action", {})
            .get("param", {})
            .get("custom_action_param", {"first": "Vo", "second": "Vi"})
        )
        self.first = preference["first"]
        self.second = preference["second"]
        image = context.tasker.controller.post_screencap().wait().get()
        score = self._get_current_score(context, image) or {"Vo": 0, "Da": 0, "Vi": 0, "max": 1}
        options = self._get_available_options(context, image)

        # 计算选择
        first_score = score.get(self.first, 0)
        second_score = score.get(self.second, 0)
        # 计算第三属性（Vo、Da、Vi 中非 first/second 的那个）
        all_attrs = ["Vo", "Da", "Vi"]
        third = next(attr for attr in all_attrs if attr != self.first and attr != self.second)
        third_score = score.get(third, 0)
        logger.debug(f"第一属性 {self.first}={first_score}, 第二属性 {self.second}={second_score}, 第三属性 {third}={third_score}")

        # 外出的多行按钮共用无属性模板，每次进入都从本帧的实际命中行中重选。
        target_box = None
        trouble = []
        hif = (context.get_node_data("ProduceChooseScenario") or {}).get("attach", {}).get("hif_stage") in {"预选拔", "本战"}
        if options and all("null" in option for option in options):
            choice = "null"
            if hif:
                # HIF 外出的上方选项可能因点数不足而变灰。
                target_box = max(options, key=lambda option: option[choice][1])[choice]
            else:
                target_box = random.choice(options)[choice]
        elif options:
            preferred = third if random.random() < self.THIRD_ATTR_PROBABILITY else self.second
            for choice in (preferred, "null", self.second, third, self.first):
                boxes = [option[choice] for option in options if choice in option]
                if boxes:
                    if hif and len(boxes) > 1 and choice != "null":
                        trouble = self._trouble_rows(context, image, boxes)
                    target_box = random.choice([box for box in boxes if box not in trouble] or boxes)
                    break

        # 执行双击
        if target_box:
            # box 格式为 [x, y, w, h]，计算中心点
            center_x = target_box[0] + target_box[2] // 2
            center_y = target_box[1] + target_box[3] // 2
            tasker = context.tasker
            if not click_running(tasker, center_x, center_y) or not wait_running(tasker, self.CLICK_DELAY):
                return False
            # 满体力弹窗会挡住原选项，此时第二次输入应落在弹窗的确认按钮上。
            after_click = tasker.controller.post_screencap().wait().get()
            if tasker.stopping:
                return False
            confirm = context.run_recognition("ProduceStaminaFullPopup", after_click) if after_click is not None else None
            if confirm and confirm.hit:
                if tasker.stopping:
                    return False
                action = context.run_action("ProduceStaminaFullPopup", box=confirm.box)
                if not action or not action.success:
                    return False
            elif not click_running(tasker, center_x, center_y):
                return False
            record_option(context, "属性选择", f"点击 {'无属性选项' if choice == 'null' else {'Vo': '声乐', 'Da': '舞蹈', 'Vi': '形象'}.get(choice, choice)}", image, {"attributes": self.attribute_observations},
                          {"first": first_score, "second": second_score, "third": third_score, "trouble_boxes": trouble},
                          actual_point=[center_x, center_y], candidates=options)
        else:
            logger.warning("没有可用选项，无法选择")
            return True  # 没有选项可选时默认返回True，避免卡死在这里
        return True

    def _get_current_score(self, context: Context, image) -> Optional[dict]:
        rois = [[70 + i * 230, 430, 136, 80] for i in range(3)]
        first = context.run_recognition("ProduceRecognitionScore", image,
                                       pipeline_override={"ProduceRecognitionScore": {"roi": rois[0]}})
        if not (first and first.hit):
            rois = [[150 + i * 150, 325, 136, 80] for i in range(3)]
        value, self.attribute_observations = read_produce_attributes(context, image, rois)
        return value


    def _get_available_options(self, context: Context, image) -> List[Dict[str, Any]]:
        """按按钮中心纵坐标合并重叠命中。属性图标优先于通用底板。"""
        hits = []
        for option_name, option_img in self.OPTIONS_CONFIG.items():
            reco_detail = context.run_recognition(
                "ProduceRecognitionWorkOptions",
                image,
                pipeline_override={"ProduceRecognitionWorkOptions": {"template": option_img, "focus": None}},
            )
            if reco_detail and reco_detail.hit:
                hits.extend((option_name, result.score, list(result.box)) for result in reco_detail.filtered_results)
        if (context.get_node_data("ProduceChooseScenario") or {}).get("attach", {}).get("hif_stage") in {"预选拔", "本战"}:
            hits.extend(self._hif_attribute_rows(image))
        rows = []
        for name, _, box in sorted(hits, key=lambda hit: (hit[0] != "null", hit[1]), reverse=True):
            center = box[1] + box[3] // 2
            if not any(abs(center - y) < box[3] // 2 for y, _ in rows):
                rows.append((center, {name: box}))
        return [option for _, option in sorted(rows)]

    @staticmethod
    def _trouble_rows(context, image, boxes):
        """只排除明确标注追加障碍牌的行，角标位于按钮右上角。"""
        detail = context.run_recognition("ProduceRecognitionPoint", image, pipeline_override={
            "ProduceRecognitionPoint": {"roi": [435, 630, 240, 270], "expected": ["トラブル追加", "追加障碍", "追加障礙"]},
        })
        if not detail or not detail.hit:
            return []
        return [box for box in boxes if any(abs(r.box[1] + r.box[3] // 2 - box[1]) < 25 for r in detail.filtered_results)]

    @staticmethod
    def _hif_attribute_rows(image):
        """奖励角标会遮挡模板。按连续底边定位，要求左侧图标与底边同色。"""
        if image.shape[:2] != (1280, 720):
            return
        b, g, r = image[640:960, 200:500].astype(np.int16).transpose(2, 0, 1)
        edges = {"Vo": (r > 230) & (b - g > 30) & (r - b > 40),
                 "Vi": (r > 230) & (g - b > 50) & (r - g > 25),
                 "Da": (b > 230) & (b - g > 25) & (g - r > 25)}
        for name, edge in edges.items():
            bounds = np.flatnonzero(np.diff(edge.mean(axis=1) > .9, prepend=False, append=False))
            for start, end in bounds.reshape(-1, 2):
                top = int(640 + end - 79)
                if not 2 <= end - start <= 8 or not 640 <= top <= 880:
                    continue
                blue, green, red = image[top+20:top+60, 74:105].astype(np.int16).transpose(2, 0, 1)
                icon = {"Vo": (red - blue > 65) & (blue - green > 40),
                        "Vi": (red - green > 35) & (green - blue > 80),
                        "Da": (blue - green > 50) & (green - red > 40)}[name]
                if icon.sum() >= 35:
                    yield name, 1.0, [53, top, 614, 80]

@AgentServer.custom_action("ProduceChooseMirrorAuto")
class ProduceChooseMirrorAuto(CustomAction):
    """
    自动选择试镜挑战难度

    根据当前投票数在对应试镜的阈值列表中选择满足条件的最高难度：
    - 获取当前投票数和试镜各门槛分数及坐标
    - 选取满足 vote >= threshold 的最高门槛
    - 根据降档配置先跳过指定档数，再检测锁定，锁定则继续降档
    - 降档至 threshold=0 或找到未锁定选项为止
    """

    CLICK_DELAY = 0.5

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        image = context.tasker.controller.post_screencap().wait().get()
        vote = self._get_current_vote(context, image) or 1
        mirror = self._get_current_mirror(context, image)
        lowering_difficulty = self._get_lowering_difficulty(context, argv)

        # 门槛分数降序排列
        thresholds = sorted((int(k) for k in mirror.keys()), reverse=True)

        # 找到满足当前投票的最高门槛索引
        start_idx = 0
        for i, threshold in enumerate(thresholds):
            if vote >= threshold:
                start_idx = i
                break

        # 先降指定档数，再检查锁定，锁定则继续降档直至成功或为0档
        target_threshold = 0
        x = y = 0
        start = min(start_idx + lowering_difficulty, len(thresholds) - 1)
        for i in range(start, len(thresholds)):
            target_threshold = thresholds[i]
            target_box = mirror[str(target_threshold)]
            x = target_box[0] + target_box[2] // 2
            y = target_box[1] + target_box[3] // 2

            if target_threshold == 0:
                break
            if not self._check_lock(context, image, target_box):
                break

            logger.debug(f"分数 {target_threshold:,} 已锁定，继续降档")

        # 在点击前判断当前是第几镜，若启用 focus 则点击后进入手动接管
        attach = (context.get_node_data("ProduceMirrorFlag") or {}).get("attach", {})
        onnx = produce_onnx_enabled(context)
        need_index = onnx or any(attach.get(f"focus_{i}") for i in range(1, 4))
        mirror_idx = self._mirror_index(context, image) if need_index else 0
        selected = None
        if onnx and (session := SESSIONS.get(context)):
            from .cli_live import read_selection

            selected = read_selection(session["capture"], context, image, mirror_idx)

        logger.debug(f"当前投票: {vote:,}, 目标分数: {target_threshold:,}, 点击坐标: ({x}, {y - 20})")
        if not double_click_running(context.tasker, x, y - 20, self.CLICK_DELAY):
            return False
        if onnx and (session := SESSIONS.get(context)):
            number = sorted(thresholds).index(target_threshold) + 1
            session["capture"].audition_index = mirror_idx
            session["capture"].audition_number = number
            session["state"].update(audition_index=mirror_idx, audition_number=number)
            session["state"].pop("onnx_exam", None)
            session["state"].pop("nia_retry", None)
            session["manual_audition"] = bool(attach.get(f"focus_{mirror_idx}"))
            session["onnx_selection"] = selected
            session["state"]["onnx_selection"] = (
                {"stage": mirror_idx, "number": number, "stats": [selected[1][i] for i in (1, 2, 3)], "hp": selected[2]} if selected else None
            )
            SESSIONS.persist(session)
        record_option(context, "试镜选择", f"点击门槛 {target_threshold:,}", image,
                      {"vote": produce_observation(vote, "ProduceRecognitionVote"),
                       "试镜门槛": "-".join(str(value) for value in sorted(thresholds))}, {},
                      actual_point=[x, y - 20], target_threshold=target_threshold)

        if not attach.get(f"focus_{mirror_idx}") or context.tasker.stopping:
            return not context.tasker.stopping

        logger.debug(f"进入手动接管模式（第{mirror_idx}镜），由原生 focus 显示弹窗")
        context.run_action(
            "ProduceMirrorFocus",
            pipeline_override={
                "ProduceMirrorFocus": {
                    "focus": {
                        "Node.ActionNode.Succeeded": {
                            "content": f"[color:orange]已暂停自动培育进入手动接管状态（第{mirror_idx}镜）[/color]\n"
                            '退出手动接管请点击下方"确定"按钮',
                            "display": ["log", "modal", "notification"],
                        }
                    }
                }
            },
        )

        return True

    @staticmethod
    def _mirror_index(context: Context, image) -> int:
        """通过当前试镜的选项模板识别镜号。"""
        for i in range(1, 4):
            reco_detail = context.run_recognition(
                f"ProduceMirrorFlag_{i}",
                image,
                pipeline_override={
                    f"ProduceMirrorFlag_{i}": {
                        "recognition": "TemplateMatch",
                        "roi": [12, 630, 696, 530],
                        "template": f"produce/NIA/mirror_{i}.png",
                        "threshold": 0.9,
                    }
                },
            )
            if reco_detail and reco_detail.hit:
                return i
        return 0

    @staticmethod
    def _check_lock(context: Context, image, target_box) -> bool:
        """检查目标分数附近是否有锁定图标"""
        roi = [
            target_box[0] + 330,
            target_box[1] - 80,
            100,
            100,
        ]
        reco_detail = context.run_recognition(
            "ProduceRecognitionLock",
            image,
            pipeline_override={
                "ProduceRecognitionLock": {
                    "recognition": "TemplateMatch",
                    "roi": roi,
                    "template": "produce/lock.png",
                    "green_mask": True,
                }
            },
        )
        return reco_detail is not None and reco_detail.hit

    @staticmethod
    def _get_lowering_difficulty(context: Context, argv) -> int:
        """检查是否启动降档"""
        params = json.loads(argv.custom_action_param)
        lowering_level = params.get("level") if isinstance(params, dict) else None
        if not lowering_level:
            return 0
        else:
            logger.debug(f"检测到启动降档，降低{lowering_level}档")
            return int(lowering_level)

    @staticmethod
    def _get_current_mirror(context: Context, image):
        """获取当前试镜"""
        mirror = {"0": [360, 1050, 1, 1]}
        reco_detail = context.run_recognition("ProduceRecognitionMirror", image)
        if reco_detail and reco_detail.hit:
            for result in reco_detail.filtered_results:
                box = result.box
                text = "".join(filter(lambda c: c.isdigit(), result.text.replace(",", "")))
                mirror[text] = [box[0], box[1], box[2], box[3]]
        mirror = dict(sorted(mirror.items(), key=lambda x: int(x[0])))
        logger.debug(f"当前试镜门槛分数: {list(mirror.keys())}")
        return mirror

    @staticmethod
    def _get_current_vote(context: Context, image) -> Optional[int]:
        """获取当前投票"""
        reco_detail = context.run_recognition("ProduceRecognitionVote", image)
        if reco_detail and reco_detail.hit:
            try:
                vote = int(reco_detail.best_result.text.replace(",", ""))
                return vote
            except ValueError:
                logger.warning("投票数据解析失败")
                return None

@AgentServer.custom_action("ProduceKeepDrinkAuto")
class ProduceKeepDrinkAuto(CustomAction):
    """
    处理保留饮料的窗口
    原本是在ProduceButton节点直接按保留按钮处理
    但是需要处理只有2瓶饮料时，一次性获得2瓶饮料时不会自动勾选3瓶的特殊情况
    所以转为独立处理
    """

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        try:
            return self._keep(context)
        except OSError as exc:
            logger.error(f"饮料保留－控制器操作失败，无法确认勾选或提交：{exc}")
            return False

    def _keep(self, context):
        tasker = context.tasker
        if tasker.stopping:
            return False
        image = context.tasker.controller.post_screencap().wait().get()
        session = SESSIONS.get(context)
        capture = session["capture"] if session else None
        icons = capture.reward_reader.icons if capture and capture.reward_reader else None
        if capture and capture.selection and icons and "drink" in icons.available_kinds:
            handled = self.keep_by_rule(context, capture, image)
            if handled is not None:
                return handled
            if tasker.stopping:
                return False
            image = context.tasker.controller.post_screencap().wait().get()
        logger.info("饮料保留－默认 · 沿用勾选并补足空位")
        reco_detail = context.run_recognition("ProduceRecognitionUncheckedMark", image)
        if reco_detail and reco_detail.hit:
            for result in reco_detail.filtered_results:
                x, y, width, height = result.box
                if not click_running(tasker, x + width // 2, y + height // 2) or not wait_running(tasker, .1):
                    return False
        if tasker.stopping:
            return False
        result = context.run_task("ProduceDrinkNoButton")
        return bool(result and result.status.succeeded)

    @staticmethod
    def keep_by_rule(context, capture, image):
        """先读全候选再改勾选。同名饮料按滚动列表中的位置区分。"""
        tasker = context.tasker
        if tasker.stopping:
            return False

        def input_point(x, y):
            return scale_box((x, y, 0, 0), PRODUCE_FRAME_SIZE, image.shape[1::-1])[:2]

        def scroll(to_bottom):
            if image is None or tasker.stopping:
                return None
            start, end = (975, 365) if to_bottom else (365, 975)
            if not tasker.controller.post_swipe(*input_point(430, start), *input_point(430, end), duration=350).wait().succeeded:
                return None
            if not wait_running(tasker, .25):
                return None
            return tasker.controller.post_screencap().wait().get()

        def read(frame):
            try:
                analysis_image = normalized_image(frame)
            except ValueError:
                return None, False, False
            top, bottom, offset, first, last = drink_scroll(analysis_image)
            rows = capture.reward_reader.icons.drink_rows(analysis_image, top, bottom)
            return [(y + offset, key, checked, y) for y, key, checked in rows], first, last

        rows, first, last = read(image)
        if rows is None:
            return None
        if not first:
            image = scroll(False)
            rows, first, last = read(image)
        debug_choice(capture, context, image, "keep_drink", None)
        if not rows or not first:
            return None
        bottles = list(rows)
        at_bottom = False
        if not last:
            image = scroll(True)
            rows, _, last = read(image)
            if rows is None:
                return None
            at_bottom = True
            # 核验两页重叠的实体行，避免滚动动画或缺页造成错位。
            overlap = [(a, b) for a in bottles for b in rows if abs(a[0] - b[0]) <= 12]
            if not last or not overlap or any(a[1:3] != b[1:3] for a, b in overlap):
                scroll(False)
                return None
            bottles.extend(b for b in rows if all(abs(b[0] - a[0]) > 12 for a, _ in overlap))
        policy = capture.selection
        keep, reason = policy.keep_drinks(bottles)
        if not keep:
            if at_bottom:
                scroll(False)
            return None
        debug_choice(capture, context, image, "keep_drink", [b[1] for b in keep])

        def visible(bottle):
            return next((b for b in (rows or []) if abs(b[0] - bottle[0]) <= 12 and b[1] == bottle[1]), None)

        # 先腾出栏位，再补勾。每次点击前复读行身份和勾选状态。
        for desired in (False, True):
            for bottle in bottles:
                if tasker.stopping:
                    return False
                if bottle[2] == desired or (bottle in keep) != desired:
                    continue
                match = visible(bottle)
                if match is None:
                    at_bottom = not at_bottom
                    image = scroll(at_bottom)
                    rows, _, _ = read(image)
                    match = visible(bottle)
                if match is None:
                    return None
                if match[2] != desired:
                    if not click_running(tasker, *input_point(627, match[3])) or not wait_running(tasker, .12):
                        return False if tasker.stopping else None
                    image = tasker.controller.post_screencap().wait().get()
                    rows, _, _ = read(image)
                    updated = visible(bottle)
                    if not updated or updated[2] != desired:
                        return None
        button = context.run_recognition("ProduceDrinkNoButton", image)
        if not button or not button.hit:
            return None
        names = "、".join(policy.catalog.display_name(bottle[1]) for bottle in keep)
        logger.info(f"饮料保留－自动 · {names}（{reason}）")
        return not tasker.stopping and context.run_action("ProduceDrinkNoButton", box=button.box).success



@AgentServer.custom_action("ProduceHIFItemAuto")
class ProduceHIFItemAuto(CustomAction):
    """预览三个大图标，只选择候选。实际领取和执行由对应流水线按钮完成。"""

    CENTERS = (144, 360, 576)

    @staticmethod
    def _name(context, image, node):
        result = context.run_recognition(node, image)
        if not result or not result.hit:
            return ""
        text = "".join(entry.text for entry in result.filtered_results)
        return unicodedata.normalize("NFKC", text).replace(" ", "")

    @staticmethod
    def _selected(image, x, upgrade):
        # 只看选中框的左右上角，避开相邻候选的边框及道具本身。
        y = 771 if upgrade else 745
        band = orange_mask(rgb_image(image[y - 12:y + 14]))
        return band[:, x - 101:x - 72].sum() >= 100 and band[:, x + 72:x + 101].sum() >= 100

    def _preview(self, context, index, upgrade):
        tasker = context.tasker
        x = self.CENTERS[index]
        for attempt in range(10):
            if attempt in (0, 5) and not click_running(tasker, x, 888 if upgrade else 864):
                return None
            if not wait_running(tasker, 0.25):
                return None
            image = tasker.controller.post_screencap().wait().get()
            if image is None or tasker.stopping:
                return None
            image = normalized_image(image)
            if self._selected(image, x, upgrade):
                return image
        return None

    def run(self, context, argv):
        upgrade = json.loads(argv.custom_action_param)["upgrade"]
        node = "ProduceHIFUpgradeName" if upgrade else "ProduceHIFItemName"
        current = ""
        candidates = []
        for index in range(len(self.CENTERS)):
            image = self._preview(context, index, upgrade)
            if image is None:
                logger.warning("HIF 道具－未确认候选高亮，停止选择")
                return False
            if upgrade and not current:
                current = self._name(context, image, "ProduceHIFCurrentName")
            candidates.append(self._name(context, image, node))

        fast = produce_fast_mode(context)
        session = None if fast else SESSIONS.get(context)
        policy = session["capture"].selection if session else None
        decision = policy.choose_hif_item(current, candidates, upgrade) if policy else None
        if decision:
            selected, reason = decision
        else:
            selected = choose_hif_item(current, candidates)
            reason = "精简模式固定偏好" if fast else "未确认流派或道具分支，使用固定偏好"
        if selected != len(candidates) - 1:
            image = self._preview(context, selected, upgrade)
            if image is None:
                return False
        name = candidates[selected] or f"第 {selected + 1} 项（名称未识别）"
        if not fast:
            logger.info(f"HIF 道具－{name} · {reason}")
        record_option(context, "HIF 道具", f"选择 {name}", image, {}, {"current": current, "upgrade": upgrade},
                      policy="hif_profile" if decision else "hif_default", reason=reason,
                      candidates=[{label or f"第 {i + 1} 项（名称未识别）": [x - 96, 771 if upgrade else 745, 192, 192]}
                                  for i, (x, label) in enumerate(zip(self.CENTERS, candidates))],
                      selected_index=selected, actual_point=[self.CENTERS[selected], 888 if upgrade else 864])
        return True


def record_option(context, event, action, image, observations, policy_inputs, *, policy="existing_auto", **details):
    """记录已有选项动作，不改变控制流和返回值。"""
    log_operation(event, action, observations)
    session = SESSIONS.get(context)
    if session:
        session["capture"].record("option_choice", image=image, context=context, save_frame=True, title=event, action=action,
                                  observations=observations, policy_inputs_with_fallbacks=policy_inputs,
                                  policy=policy, game_action_confirmed=None, **details)
