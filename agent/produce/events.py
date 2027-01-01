"""培育事件动作；流水线注册名称与原行为保持不变。"""

import re
import json
from typing import Any, Dict, List, Optional

from utils import logger
from maa.context import Context
from maa.custom_action import CustomAction
from utils.task_control import wait_running, double_click_running
from maa.agent.agent_server import AgentServer

from .state import produce_observation, read_produce_health, read_produce_attributes
from .capture import produce_onnx_enabled
from .console import format_operation, route_detail_rows
from .sessions import SESSIONS


class ProduceChooseEventBase(CustomAction):
    """
    培育事件选择基类。

    子类需定义以下类属性：
    - SUGGESTION_CONFIG: 老师建议匹配配置
    - EVENT_CONFIG: 事件图片配置
    - RUN_TASK_MAP: 需要执行run_task的事件映射

    可覆盖的钩子方法：
    - _get_preference: 获取属性偏好设置
    - _choose_extra_before_attrs: SP之后、属性课程之前的额外优先事件
    - _choose_extra_after_outing: 外出之后的额外优先事件
    """

    # 子类需覆盖
    SUGGESTION_CONFIG: dict = {}
    EVENT_CONFIG: dict = {}
    RUN_TASK_MAP: dict = {}
    SUGGESTION_ROI: list = [270, 160, 350, 80]
    EVENT_ICON_OFFSET = (0, 0)
    REST_COUNT_ROI = [580, 755, 135, 75]

    # 阈值常量
    CLICK_DELAY = 0.5
    ACTION_DELAY = 3.0
    PREFERENCE_LIST = ["Da", "Vi", "Vo"]
    FIRST_NEAR_FULL_RATIO = 0.85
    ATTR_STOP_RATIO = 0.8
    LOW_HEALTH_RATIO = 0.2
    LOW_HEALTH_VALUE = 8

    def __init__(self):
        super().__init__()
        self.first = "Vi"
        self.second = "Da"

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if context.tasker.stopping:
            return False
        self.health_observation = produce_observation(None, "ProduceRecognitionHealth")
        self.attribute_observations = {}

        preference = self._get_preference(context, argv)
        self.first = preference["first"]
        self.second = preference["second"]
        logger.debug(f"第一属性: {self.first}, 第二属性: {self.second}")

        image = self._get_screenshot(context)
        # 休息确认后旧按钮可能在静止等待期间消失。仅按当前帧的路线按钮决策。
        events = self._get_available_events(context, image)
        if not events and isinstance(self, ProduceChooseNIAEventAuto):
            logger.debug("NIA 路线按钮已消失，交回主流程识别下一画面")
            return True

        suggestion = ""
        if context.get_node_data("ProduceSuggestion").get("enabled", True):
            suggestion = self._get_suggestion(context, image)

        health_data = self._get_health(context, image) or {"current": 34, "max": 34, "ratio": 1.0}
        observed_points = self._get_current_points(context, image)
        points = observed_points or 0
        score = self._get_current_score(context, image) or {"Vo": 0, "Da": 0, "Vi": 0, "max": 1}
        if events:
            context.run_action("ProduceEventPageFocus")

        session = SESSIONS.get(context)
        route = {}
        if events and isinstance(self, ProduceChooseHIFEventAuto):
            exam, days = self._exam_countdown(context, image)
            policy = session["capture"].selection if session else None
            if session and exam:
                session["hif_exam_round"] = session["state"]["hif_exam_round"] = exam
            route = {"days": days, "exam": exam,
                     "sources": policy.conversion_count() if policy and policy.conversion_role else None}
        best_event = self._choose_best_event(suggestion, health_data, points, score, events, **route)
        if not best_event:
            logger.warning("路线选择 - 未识别到可用事件")
            return True
        if best_event["name"] == "rest" and not events:
            # 休息转场中体力可能尚未回满，页面已没有任何路线可选。
            return True

        # 休息前检查：次数用完（检测到"あと0回"）时不可休息，改选其他事件
        if best_event.get("run_task") == "ProduceChooseRest" and not self._is_rest_available(context, image):
            logger.warning("休息次数已用完，改选其他事件")
            best_event = self._choose_best_event(suggestion, health_data, points, score, events, allow_rest=False, **route)
            if not best_event:
                logger.warning("路线选择 - 未识别到可用事件")
                return True

        name = best_event["name"]
        # 老师建议和保底分支也保留实际课程的 SP 标记，不改变选择优先级。
        if name in ("Vo", "Da", "Vi") and any(
            event.get("SP") and event.get(name) == best_event["box"] for event in events
        ):
            name += "_SP"
            best_event["name"] = name
        label = {"Vo": "声乐", "Da": "舞蹈", "Vi": "形象"}.get(name.removesuffix("_SP"), name.removesuffix("_SP"))
        label += " SP课程" if name.endswith("_SP") else ""
        logger.info(format_operation("路线选择 - 选择 " + label, route_detail_rows(
            self.health_observation, self.attribute_observations,
            produce_observation(observed_points, "ProduceRecognitionPoint"), events, best_event,
        )))
        box = best_event["box"]
        logger.debug(f"选择事件: {best_event['name']}, 坐标: ({box[0] + box[2] // 2}, {box[1] + box[3] // 2})")
        if best_event.get("reason"):
            logger.info("路线依据 · {}", best_event["reason"])
        choice_id = None
        if session:
            if produce_onnx_enabled(context):
                SESSIONS.observe_max_stamina(session, self.health_observation.get("value"))
            policy = session["capture"].selection
            if policy:
                policy.attributes = {k: obs["value"]["current"] for k, obs in self.attribute_observations.items() if obs.get("value")}
            choice_id = session["capture"].record(
                "produce_event_choice", image=image, context=context, save_frame=True, candidates=events, selected=best_event,
                teacher_suggestion=suggestion, preference={"first": self.first, "second": self.second},
                policy_inputs_with_fallbacks={"health": health_data, "points": points, "score": score},
                observations={"health": self.health_observation, "attributes": self.attribute_observations,
                              "points": produce_observation(observed_points, "ProduceRecognitionPoint")},
                policy="existing_auto", game_action_confirmed=None,
            )
        result = self._execute_event(context, best_event)
        if session:
            session["capture"].record("produce_event_input_result", decision_id=choice_id,
                                      framework_action_succeeded=result, game_action_confirmed=None)
        if not result:
            logger.warning("路线选择 - 执行失败：" + label)
        return result

    def _get_preference(self, context: Context, argv: CustomAction.RunArg) -> dict:
        """获取偏好设置，默认从argv解析。"""
        try:
            params = json.loads(argv.custom_action_param)
            first = params.get("first") if isinstance(params, dict) else None
            second = params.get("second") if isinstance(params, dict) else None
            return {"first": first if first in self.PREFERENCE_LIST else "Vi", "second": second if second in self.PREFERENCE_LIST else "Da"}
        except (json.JSONDecodeError, AttributeError):
            logger.warning("偏好设置解析失败，使用默认值")
            return {"first": "Vi", "second": "Da"}

    def _is_rest_available(self, context: Context, image) -> bool:
        """检测休息是否可用：休息按钮剩余次数区域出现「あと0回」时不可休息。"""
        reco_detail = context.run_recognition(
            "ProduceRecognitionRestCount",
            image,
            pipeline_override={
                "ProduceRecognitionRestCount": {
                    "recognition": "OCR",
                    "roi": self.REST_COUNT_ROI,
                    "expected": ["あと[0０]回", "剩余[0０]次"],  # 兼容全角/半角 0
                }
            },
        )
        if reco_detail and reco_detail.hit:
            logger.debug("休息次数已用完")
            return False
        return True

    def _choose_best_event(
        self, suggestion: str, health_data: dict, points: int, score: dict, events: list, allow_rest: bool = True
    ) -> Optional[dict]:
        """
        根据获取到的信息从可用事件中选择最佳事件。

        Returns:
            dict: {"name": str, "box": [x, y, w, h], "run_task": str}，None表示无事件可选
        """
        max_score = score.get("max", 1)
        first_ratio = score.get(self.first, 0) / max_score if max_score > 0 else 0
        second_ratio = score.get(self.second, 0) / max_score if max_score > 0 else 0
        is_first_near_full = first_ratio >= self.FIRST_NEAR_FULL_RATIO
        is_first_stopped = first_ratio >= self.ATTR_STOP_RATIO
        is_second_stopped = second_ratio >= self.ATTR_STOP_RATIO

        # 0. 低体力处理
        current_health = health_data["current"] if health_data else 0
        ratio_health = health_data["ratio"] if health_data else 1.0
        if current_health < self.LOW_HEALTH_VALUE or ratio_health < self.LOW_HEALTH_RATIO:
            go_out = self._find_event_by_name(events, "外出")
            if go_out and points >= 100:
                return self._make_event("外出", go_out)
            if allow_rest:
                logger.debug("体力过低，选择休息")
                return {"name": "rest", "box": [0, 0, 0, 0], "run_task": "ProduceChooseRest"}
            # 休息不可用（次数用完），继续走后续优先级

        # 1. 老师建议
        suggestion_attr = self._parse_suggestion(suggestion)
        if suggestion_attr:
            event = self._find_attr_event(events, suggestion_attr)
            if event:
                return self._make_event(suggestion_attr, event)

        # 2. SP（第一属性，仅当属性未达80%时）
        if not is_first_stopped:
            event = self._find_attr_event(events, self.first, need_sp=True)
            if event:
                return self._make_event(f"{self.first}_SP", event)

        # 3. SP（第二属性，仅当属性未达80%时）
        if not is_second_stopped:
            event = self._find_attr_event(events, self.second, need_sp=True)
            if event:
                return self._make_event(f"{self.second}_SP", event)

        # 钩子：SP之后、属性课程之前的额外优先事件（NIA的"营业"）
        extra = self._choose_extra_before_attrs(events)
        if extra:
            return extra

        # 4. 第一属性课程（属性未达80%时）
        if not is_first_stopped:
            event = self._find_attr_event(events, self.first, need_sp=False)
            if event:
                return self._make_event(self.first, event)

        # 5. 第二属性课程（第一属性停止或快满时，且第二属性未达80%）
        if (is_first_stopped or is_first_near_full) and not is_second_stopped:
            event = self._find_attr_event(events, self.second, need_sp=False)
            if event:
                return self._make_event(self.second, event)

        # 6. 交谈/活动（优先交谈，不满足则活动）
        if points >= 100:
            event = self._find_event_by_name(events, "交谈")
            if event:
                return self._make_event("交谈", event)
        event = self._find_event_by_name(events, "活动")
        if event:
            return self._make_event("活动", event)

        # 7. 上课（部分子类无此事件，由EVENT_CONFIG控制）
        event = self._find_event_by_name(events, "上课")
        if event:
            return self._make_event("上课", event)

        # 8. 外出
        event = self._find_event_by_name(events, "外出")
        if event:
            return self._make_event("外出", event)

        # 钩子：外出之后、其他属性SP之前的额外优先事件（NIA的"指导"）
        extra = self._choose_extra_after_outing(events)
        if extra:
            return extra

        # 9. SP（其他属性）
        for attr in ["Vo", "Da", "Vi"]:
            if attr not in [self.first, self.second]:
                event = self._find_attr_event(events, attr, need_sp=True)
                if event:
                    return self._make_event(f"{attr}_SP", event)

        # 保底：从剩余事件中随机选择
        if events:
            fallback = self._find_any_event(events)
            if fallback:
                logger.warning(f"所有优先级未命中，保底选择: {fallback['name']}")
                return fallback

        return None

    def _choose_extra_before_attrs(self, events: list) -> Optional[dict]:
        """钩子：SP之后、属性课程之前的额外优先事件。子类可覆盖。"""
        return None

    def _choose_extra_after_outing(self, events: list) -> Optional[dict]:
        """钩子：外出之后的额外优先事件。子类可覆盖。"""
        return None

    def _execute_event(self, context: Context, event: dict) -> bool:
        """执行事件：双击坐标，等待动画后执行后续任务（如果有）。"""
        run_task = event.get("run_task")
        tasker = context.tasker
        if run_task == "ProduceChooseRest":
            if tasker.stopping:
                return False
            task = context.run_task("ProduceRestEntry")
            return bool(task and task.status.succeeded and not tasker.stopping)
        box = event["box"]

        x = box[0] + box[2] // 2
        y = box[1] + box[3] // 2
        if not double_click_running(tasker, x, y, self.CLICK_DELAY) or not wait_running(tasker, self.ACTION_DELAY):
            return False
        if run_task:
            logger.debug(f"执行任务{run_task}")
            context.run_task(run_task)
        return True

    def _find_attr_event(self, events: list, attr: str, need_sp: bool = False) -> Optional[list]:
        """查找指定属性事件的坐标。need_sp=True时只返回有SP标记的属性事件。"""
        for event in events:
            if attr in event:
                if need_sp and not event.get("SP"):
                    continue
                return event[attr]
        return None

    def _find_event_by_name(self, events: list, event_name: str) -> Optional[list]:
        """从事件列表中查找指定名称事件的坐标。"""
        for event in events:
            for key in event:
                if event_name in key:
                    return event[key]
        return None

    def _find_any_event(self, events: list) -> Optional[dict]:
        """从事件列表中获取任意第一个可用事件。"""
        for event in events:
            for key in event:
                if key not in ["SP"] and isinstance(event[key], list):
                    run_task = self.RUN_TASK_MAP.get(key, "")
                    return self._make_event(key, event[key], run_task=run_task)
        return None

    def _make_event(self, name: str, box: list, run_task: str = "") -> dict:
        """创建事件字典，run_task默认为空时从RUN_TASK_MAP自动获取。"""
        return {"name": name, "box": box, "run_task": run_task or self.RUN_TASK_MAP.get(name, "")}

    def _parse_suggestion(self, suggestion: str) -> Optional[str]:
        """从老师建议中解析属性名称，匹配SUGGESTION_CONFIG中的关键词。"""
        if not suggestion:
            return None
        for attr in ["Vo", "Da", "Vi"]:
            for keyword in self.SUGGESTION_CONFIG[attr].get("keyword", []):
                if keyword in suggestion:
                    return attr
        return None

    @staticmethod
    def _get_screenshot(context: Context):
        """获取屏幕截图"""
        return context.tasker.controller.post_screencap().wait().get()

    def _get_suggestion(self, context: Context, image) -> str:
        """获取建议课程"""
        reco_detail = context.run_recognition(
            "ProduceChooseEventSuggestion",
            image,
            pipeline_override={"ProduceChooseEventSuggestion": {"recognition": "OCR", "roi": self.SUGGESTION_ROI}},
        )

        if not (reco_detail and reco_detail.hit):
            return ""

        suggestion_text = "".join(item.text for item in reco_detail.filtered_results)
        logger.debug(f"老师建议: {suggestion_text}")
        return suggestion_text

    def _get_health(self, context: Context, image) -> Optional[dict]:
        value = read_produce_health(context, image)
        self.health_observation = produce_observation(value, "ProduceRecognitionHealth")
        return value


    @staticmethod
    def _get_current_points(context: Context, image) -> Optional[int]:
        """获取当前积分"""
        reco_detail = context.run_recognition(
            "ProduceRecognitionPoint",
            image,
            pipeline_override={"ProduceRecognitionPoint": {"roi": [320, 90, 130, 54]}},
        )
        if not (reco_detail and reco_detail.hit):
            return None
        try:
            points = int(reco_detail.best_result.text.replace(",", ""))
            logger.debug(f"积分: {points}")
            return points
        except ValueError:
            logger.warning("积分数据解析失败")
            return None

    def _get_current_score(self, context: Context, image) -> Optional[dict]:
        rois = [[150 + i * 150, 668, 136, 80] for i in range(3)]
        value, self.attribute_observations = read_produce_attributes(context, image, rois,
                                                                  current_rois=[[x, 681, 84, 36] for x in (190, 338, 478)])
        return value


    def _get_available_events(self, context: Context, image) -> List[Dict[str, Any]]:
        """逐项识别可用事件，按课程图标的位置检查 SP，兼容不同按钮数量。"""
        available_events = []

        for event_name, event_img in self.EVENT_CONFIG.items():
            reco_detail = context.run_recognition(
                "ProduceRecognitionEvent",
                image,
                pipeline_override={
                    "ProduceRecognitionEvent": {"recognition": "TemplateMatch", "template": event_img, "roi": [0, 880, 720, 220]}
                },
            )
            if reco_detail and reco_detail.hit:
                box = list(reco_detail.best_result.box)
                event = {event_name: box}
                if event_name in ["Da", "Vi", "Vo"]:
                    # 从图标本体还原按钮锚点，徽标范围同时覆盖初/NIA。
                    offset_x, offset_y = self.EVENT_ICON_OFFSET
                    sp_roi = [max(0, box[0] - offset_x - 50), max(0, box[1] - offset_y - 100), 110, 140]
                    event["SP"] = self._get_sp_course(context, image, sp_roi)
                available_events.append(event)

        logger.debug(available_events)
        return available_events

    def _get_sp_course(self, context: Context, image, sp_roi: List[int]) -> bool:
        """获取SP课程选择"""
        reco_detail = context.run_recognition(
            "ProduceChooseEventSp",
            image,
            pipeline_override={"ProduceChooseEventSp": {"recognition": "TemplateMatch", "template": "produce/sp.png", "roi": sp_roi}},
        )
        if reco_detail and reco_detail.hit:
            logger.debug(f"{sp_roi}存在SP课程")
            return True
        return False


@AgentServer.custom_action("ProduceChooseEventAuto")
class ProduceChooseEventAuto(ProduceChooseEventBase):
    """
    自动选择培育事件。

    选择优先级顺序（从高到低）：
    1. 低体力保护：体力 < 20% 或体力值 < 8时，优先外出恢复体力，其次休息
    2. 老师建议：根据OCR结果匹配Vo/Da/Vi属性关键词
    3. SP课程（第一属性，仅当该属性分数占比 < 80%时）
    4. SP课程（第二属性，仅当该属性分数占比 < 80%时）
    5. 第一属性课程（仅当该属性分数占比 < 80%时）
    6. 第二属性课程（仅当第一属性分数占比 >= 85%时，且第二属性占比 < 80%）
    7. 交谈/活动：优先交谈消耗points商店购物（需points >= 100），不满足则活动获得points
    8. 上课：提升Vo/Da/Vi
    9. 外出：恢复体力
    10. SP课程（非第一/第二属性）
    保底：以上均未命中时，从剩余事件中任选一个
    """

    SUGGESTION_CONFIG = {
        "Vo": {"img": "produce/Vo.png", "keyword": ["ボーカル", "唱歌"]},
        "Da": {"img": "produce/Da.png", "keyword": ["ダンス", "舞蹈"]},
        "Vi": {"img": "produce/Vi.png", "keyword": ["ビジュアル", "视觉"]},
        "体力": {"img": "produce/rest.png", "keyword": ["体力"]},
        "交谈": {"img": "produce/chat.png", "keyword": ["先生に相談して", "咨询"]},
    }

    # 只匹配图标正文，排除渐变底色、边角及事件标签对相关系数的干扰。
    EVENT_ICON_OFFSET = (30, 20)
    EVENT_CONFIG = {
        "Vo": "produce/Vo.png",
        "Da": "produce/Da.png",
        "Vi": "produce/Vi.png",
        "交谈": "produce/chat.png",
        "上课": "produce/lesson.png",
        "活动": "produce/event.png",
        "外出": "produce/go_out.png",
    }

    RUN_TASK_MAP = {
        "交谈": "ProduceShoppingEntry",
    }

    def _get_preference(self, context: Context, argv: CustomAction.RunArg) -> dict:
        preference = context.get_node_data("ProduceChooseNIAEventFlag").get("action", {}).get("param", {}).get("custom_action_param", {})
        if "first" not in preference or "second" not in preference:
            logger.warning("偏好设置解析失败，使用默认值")
        return {"first": preference.get("first", "Vi"), "second": preference.get("second", "Da")}


@AgentServer.custom_action("ProduceChooseNIAEventAuto")
class ProduceChooseNIAEventAuto(ProduceChooseEventBase):
    """
    自动选择NIA培育事件。

    选择优先级顺序（从高到低）：
    1. 低体力保护：体力 < 20% 或体力值 < 8时，优先外出恢复体力，其次休息
    2. 老师建议：根据OCR结果匹配Vo/Da/Vi属性关键词
    3. SP课程（第一属性，仅当该属性分数占比 < 80%时）
    4. SP课程（第二属性，仅当该属性分数占比 < 80%时）
    5. 营业：获得score
    6. 第一属性课程（仅当该属性分数占比 < 80%时）
    7. 第二属性课程（仅当第一属性分数占比 >= 85%时，且第二属性占比 < 80%）
    8. 交谈/活动：优先交谈消耗points商店购物（需points >= 100），不满足则活动获得points
    9. 外出：恢复体力
    10. 指导
    11. SP课程（非第一/第二属性）
    保底：以上均未命中时，从剩余事件中任选一个
    """

    SUGGESTION_CONFIG = {
        "Vo": {"img": "produce/NIA/Vo.png", "keyword": ["ボーカル", "唱歌"]},
        "Da": {"img": "produce/NIA/Da.png", "keyword": ["ダンス", "舞蹈"]},
        "Vi": {"img": "produce/NIA/Vi.png", "keyword": ["ビジュアル", "视觉"]},
        "体力": {"img": "produce/rest.png", "keyword": ["体力"]},
        "指导": {"img": "produce/NIA/guide.png", "keyword": ["特别指導", "特别指导"]},
        "交谈": {"img": "produce/NIA/chat.png", "keyword": ["相談", "咨询"]},
    }

    EVENT_CONFIG = {
        "Vo": "produce/NIA/Vo.png",
        "Da": "produce/NIA/Da.png",
        "Vi": "produce/NIA/Vi.png",
        "交谈": "produce/NIA/chat.png",
        "活动": "produce/NIA/activity.png",
        "指导": "produce/NIA/guide.png",
        "外出": "produce/NIA/go_out.png",
        "工作": "produce/NIA/work.png",
    }

    RUN_TASK_MAP = {
        "交谈": "ProduceShoppingEntry",
        "指导": "ProduceGuideEntry",
        "工作": "ProduceWorkEntry",
    }

    def _choose_extra_before_attrs(self, events: list) -> Optional[dict]:
        """营业：获得score"""
        event = self._find_event_by_name(events, "工作")
        if event:
            return self._make_event("工作", event)
        return None

    def _choose_extra_after_outing(self, events: list) -> Optional[dict]:
        """指导（点击后需执行任务）"""
        event = self._find_event_by_name(events, "指导")
        if event:
            return self._make_event("指导", event)
        return None


@AgentServer.custom_action("ProduceChooseHIFEventAuto")
class ProduceChooseHIFEventAuto(ProduceChooseEventAuto):
    """HIF 按考试倒计时、持牌和余额规划路线，保留低体力与老师建议优先级。"""

    EVENT_ICON_OFFSET = (39, 36)
    EVENT_CONFIG = {
        "Vo": "produce/HIF/Vo.png",
        "Da": "produce/HIF/Da.png",
        "Vi": "produce/HIF/Vi.png",
        "交谈": "produce/NIA/chat.png",
        "活动": "produce/NIA/activity.png",
        "外出": "produce/NIA/go_out.png",
        "指导": "produce/NIA/guide.png",
    }
    RUN_TASK_MAP = {"交谈": "ProduceShoppingEntry", "指导": "ProduceGuideEntry"}

    def _get_preference(self, context, argv):
        identity = SESSIONS.final_idols.get(context.get_task_job().job_id)
        if identity is None:
            return super()._get_preference(context, argv)
        return {"first": identity.get("first", "Vi"), "second": identity.get("second", "Da")}

    def _get_available_events(self, context, image):
        events = super()._get_available_events(context, image)
        if not events:
            # 授课共用一个图标，只有同时核实三列时才能按左中右推断属性。
            detail = context.run_recognition("ProduceRecognitionEvent", image, pipeline_override={
                "ProduceRecognitionEvent": {"recognition": "TemplateMatch", "template": "produce/lesson.png", "roi": [0, 880, 720, 220]}
            })
            if detail and detail.hit:
                boxes = sorted(list(result.box) for result in detail.filtered_results)
                if len(boxes) == 3:
                    events = [{name: box} for name, box in zip(("Vo", "Da", "Vi"), boxes)]
                else:
                    events = [{"上课": boxes[0]}]
        return events

    def _is_rest_available(self, context, image):
        rest = context.run_recognition("ProduceChooseRest", image)
        return bool(rest and rest.hit)

    @staticmethod
    def _exam_countdown(context, image):
        detail = context.run_recognition("ProduceRecognitionPoint", image, pipeline_override={
            "ProduceRecognitionPoint": {"roi": [32, 25, 162, 117], "expected": ".+"},
        })
        exam = days = None
        for result in detail.filtered_results if detail and detail.hit else ():
            text = "".join(result.text.split())
            if match := re.search(r"(?:試験|考试|試驗|考試)([123])", text):
                exam = int(match[1])
            if match := re.fullmatch(r"([1-6])[日天]", text):
                days = int(match[1])
        if days is None and (exam or (context.get_node_data("ProduceChooseScenario") or {}).get("attach", {}).get("hif_stage") == "本战"):
            number = context.run_recognition("ProduceRecognitionPoint", image, pipeline_override={
                "ProduceRecognitionPoint": {"roi": [75, 79, 38, 50], "expected": "^[1-6]$", "only_rec": True},
            })
            if number and number.hit and number.best_result.score >= .9:
                days = int(number.best_result.text)
        return exam, days

    def _choose_best_event(self, suggestion, health_data, points, score, events, allow_rest=True, *,
                           days=None, exam=None, sources=None):
        # 定制页目前只能退出，只有没有其他路线时才进入特别指导。
        choices = [event for event in events if "指导" not in event] or events
        available = {name: box for event in choices for name, box in event.items() if name != "SP"}
        default_choice = super()._choose_best_event

        def select(name, reason):
            return {**self._make_event(name, available[name]), "reason": reason, "exam": exam, "days": days, "sources": sources}

        low = health_data and (health_data["current"] < self.LOW_HEALTH_VALUE or health_data["ratio"] < self.LOW_HEALTH_RATIO)
        if (low and (allow_rest or ("外出" in available and points >= 100))) or self._parse_suggestion(suggestion) in available:
            return default_choice(suggestion, health_data, points, score, choices, allow_rest)
        if "交谈" in available and not available.keys() & set(self.PREFERENCE_LIST):
            if days == 1 and 70 <= points < 100:
                return select("交谈", f"考前剩余 {points} P，尝试购买折扣商品")
            if points >= 100:
                if sources is not None and sources < 2:
                    return select("交谈", f"持有 {points} P，进店补转分牌")
                if sources is not None and days != 1 and "活动" in available:
                    return select("活动", "已有两种转分来源，优先领取活动奖励")
                return select("交谈", f"持有 {points} P，进店购买或调整牌组")
            if "活动" in available:
                return select("活动", "优先领取活动奖励并积攒 P 点")
            if "外出" in available:
                return select("外出", "进店预算不足，外出恢复体力")
            if allow_rest and health_data and health_data["ratio"] < 1 and set(available) == {"交谈"}:
                return {"name": "rest", "box": [0, 0, 0, 0], "run_task": "ProduceChooseRest",
                        "reason": "余额不足且没有活动或外出，休息恢复体力"}

        # 只调整普通主属性课程，保持原有 SP 顺序和属性上限判断。
        original = default_choice(suggestion, health_data, points, score, choices, allow_rest)
        if not original or original["name"] != self.first or self._find_attr_event(choices, self.first, need_sp=True):
            return original
        if self.first == self.second or not all(0 < score.get(k, 0) <= score.get("max", 0) for k in self.PREFERENCE_LIST):
            return original
        main = score[self.first]
        third = next(k for k in self.PREFERENCE_LIST if k not in (self.first, self.second))
        for name, ratio in ((self.second, 2), (third, 4)):
            if name in available and main - score[name] >= 500 and main > score[name] * ratio:
                return select(name, f"主属性 {main}，补足 {name}（{score[name]}）")
        return original
