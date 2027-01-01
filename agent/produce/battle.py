"""培育出牌动作；流水线注册名称与原行为保持不变。"""

import time
from collections import Counter

from utils import logger
from maa.context import Context
from maa.custom_action import CustomAction
from utils.task_control import wait_running, click_running
from maa.agent.agent_server import AgentServer

from .state import selected_card
from .capture import DecisionCapture, produce_fast_mode, produce_onnx_enabled, produce_onnx_fallback, produce_battle_rules_enabled
from .sessions import SESSIONS
from .battle_policy import possible_item_uses, choose_battle_action, choose_retrieved_card


def card_candidates(results, y_min=840, y_max=1000):
    """检测置信度只表示识别可靠程度；被过滤的框仍保留为证据。"""
    return [
        {
            "candidate_id": f"detection_{index}",
            "box": [int(value) for value in result.box],
            "label": result.label,
            "detector_confidence": float(result.score),
            "in_hand_region": y_min <= result.box[1] <= y_max,
            "available": result.label in ("cards", "suggestions") and y_min <= result.box[1] <= y_max,
            "card_id": None,
        }
        for index, result in enumerate(results)
    ]


@AgentServer.custom_action("ProduceCardsAuto")
class ProduceCardsAuto(CustomAction):
    """
    自动识别根据系统提示出牌
    15秒未检测到提示牌，则打出最高分的牌
    识别不到体力退出函数
    处理是否打出该牌的弹窗
    """

    # 阈值常量
    CLICK_DELAY = 0.3
    TIME_OUT = 15.0
    # 可由离线验收入口注入；正常任务按本场设置建立独立会话。
    model_factory = None
    _onnx = False

    # 卡牌Y轴位置边界（超出范围视为识别异常，不点击）
    CARD_Y_MIN = 840
    CARD_Y_MAX = 1000

    def __init__(self):
        super().__init__()
        self.start_time = time.time()
        self._capture = None
        self._context = None
        self._active_decision = None
        self._pending_after = None
        self._battle_id = None
        self._last_wait_image = None
        self._wait_ready = False
        self._model_choice = None
        self._in_trial = False
        self._frame_observed_at_ns = None
        self._read_ahead_enabled = False
        self._profile = None
        self._hif_final = False
        self._last_drink_window = None
        self._failed_drink_window = None
        self._extra_drink_turn = None
        self._used_drink_rules = set()
        self._spent_item_uses = Counter()
        self._untracked_card_uses = None
        self._wait_for_recommendation = False
        self._retried_policy = False
        self._rules_without_profile = False
        self._peak_multiplier = 0
        self._policy_notice = None

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        entry = getattr(argv, "node_name", None)
        fast = entry != "IdolRoadAuto" and produce_fast_mode(context)
        self._onnx = entry != "IdolRoadAuto" and produce_onnx_enabled(context)
        self._context = context
        self._read_ahead_enabled = not fast and entry != "IdolRoadAuto"
        session = None if fast else SESSIONS.get(context)
        if self._onnx and not session:
            context.tasker.post_stop()
            logger.error("ONNX 缺少完整培育会话，已停止以避免误操作")
            return False
        self._capture = None
        if not fast:
            self._capture = session["capture"] if session else DecisionCapture.from_config({
                "mode": "agent_actions", "action": "ProduceCardsAuto", "entry": entry,
                "coverage": "single_action_invocation", "policy": "existing_auto", "game_action_confirmation": "unknown",
            }, console=logger.info, context=context)
        self._profile = self._capture.battle_profile if session and entry != "IdolRoadAuto" else None
        final_round = 2 if session and session["state"]["bindings"].get("difficulty") == "本战" else 3
        self._hif_final = bool(session and session.get("hif_exam_round", session["state"].get("hif_exam_round")) == final_round)
        self._rules_without_profile = bool(not self._profile and session and entry != "IdolRoadAuto" and produce_battle_rules_enabled(context))
        self._peak_multiplier = 0
        self._last_drink_window = None
        self._failed_drink_window = None
        self._used_drink_rules.clear()
        self._spent_item_uses.clear()
        self._untracked_card_uses = 0 if session and (session.get("fresh_game_started_in_segment") or session.get("battle_exit_seen")) else None
        self._extra_drink_turn = None
        notice = None
        if self._profile:
            self._read_ahead_enabled = False
            policy = "ONNX 试镜 · 其他场次使用流派策略" if self._onnx else "流派策略"
            notice = f"[color:DeepSkyBlue]战斗规则－{policy}「{self._profile['effect']}」[/color]"
        elif self._rules_without_profile:
            notice = "[color:orange]战斗规则未匹配，本场优先游戏推荐，保留饮料[/color]"
        elif session and entry != "IdolRoadAuto":
            notice = "[color:DeepSkyBlue]战斗规则未启用，本场使用游戏推荐、单张及超时兜底出牌[/color]"
        if notice:
            context.run_action("ProduceResourceWarning", pipeline_override={
                "ProduceResourceWarning": {"focus": {"Node.ActionNode.Succeeded": notice}},
            })
        self._battle_id = self._record("battle_invocation_start", node=getattr(argv, "node_name", None))
        reason = "action_returned"
        try:
            return self._run(context, argv)
        except Exception:
            reason = "action_exception"
            raise
        finally:
            self._flush_decision()
            self._record("battle_invocation_end", reason=reason, task_stopping=context.tasker.stopping)
            if self._capture and not session:
                self._capture.close("task_stopping" if context.tasker.stopping else reason)
            self._capture = None
            self._context = None
            self._active_decision = None
            self._battle_id = None
            self._read_ahead_enabled = False

    def _record(self, kind, image=None, **data):
        if self._capture:
            return self._capture.record(kind, image=image, context=self._context, battle_id=self._battle_id, **data)
        return None

    def _prepare_battle(self, image, results):
        """推荐出现前读取稳定手牌与 Buff，完成后必须重新截图判断点击。"""
        if not self._read_ahead_enabled or not self._capture:
            return False
        suggestions, _, cards, _, _ = self._get_card_info(results)
        if suggestions:
            return False
        candidates = card_candidates(results) if cards > 1 else []
        return self._capture.prepare_battle(
            image, candidates, context=self._context, battle_id=self._battle_id,
            frame_observed_at_ns=self._frame_observed_at_ns,
        )

    def _begin_decision(self, kind, image, results=(), *, rule_id=None, **data):
        if not self._capture:
            return
        self._active_decision = None
        try:
            if rule_id == "gkmsuinet" and self._model_choice:
                data["policy_choice"] = self._model_choice
            self._active_decision = self._record(
                "decision_before", image, save_frame=True, operation=kind, candidates=card_candidates(results),
                source="gkmsuinet" if rule_id == "gkmsuinet" else "battle_rules" if rule_id else "existing_auto",
                frame_observed_at_ns=self._frame_observed_at_ns,
                **({"rule_id": rule_id} if rule_id else {}), **data,
            )
            self._flush_decision(self._active_decision)
        except Exception as exc:
            logger.warning(f"采集候选失败，继续原任务: {exc}")

    def _finish_decision(self, wait_result, *, selection_click_seconds=None, framework_action_succeeded=None):
        self._pending_after = {
            "decision_id": self._active_decision, "wait_until_playable": wait_result,
            "game_action_confirmed": None, "selection_click_seconds": selection_click_seconds,
            "observation_phase": "next_decision_before",
        }
        if framework_action_succeeded is not None:
            self._pending_after["framework_action_succeeded"] = framework_action_succeeded
        self._active_decision = None

    def _flush_decision(self, frame_reference=None):
        if self._pending_after:
            self._record(
                "decision_after", frame_reference=frame_reference, **self._pending_after,
            )
            self._pending_after = None

    def _log_battle_exit(self, context):
        self._flush_decision()
        logger.info("战斗－退出出牌（未检测到体力标志）")

    def _run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        self._wait_until_playable(context)
        if context.tasker.stopping:
            return True
        if getattr(argv, "node_name", None) == "IdolRoadAuto" or (
            self._profile is None and (produce_fast_mode(context) or not produce_battle_rules_enabled(context))
        ):
            self._use_opening_drinks(context)
        else:
            self._record("battle_entry")
        self._reset_window()
        if (self.model_factory or self._onnx) and getattr(argv, "node_name", None) != "IdolRoadAuto":
            try:
                outcome = self._model_loop(context) if self._profile or self._onnx else None
            finally:
                self._in_trial = False
                if self._onnx and self._capture and self._capture.battle_vision:
                    self._capture.battle_vision.hand_icons = None
            if outcome is None and getattr(self.model_factory, "pause_on_conflict", False) is True:
                logger.warning("试镜模型－实验暂停，保留当前画面，不交回流派")
                outcome = False
            if outcome in ("game", "rules"):
                if context.tasker.stopping:
                    return True
                try:
                    outcome = None if self._switch_policy(context, outcome) else False
                except Exception as exc:
                    logger.warning(f"ONNX 兜底切换失败：{exc}")
                    outcome = False
            if outcome is not None:
                if outcome is False and not context.tasker.stopping:
                    # 避免外层流水线重新命中出牌节点，在动作回调内不等待自身停止。
                    logger.warning("试镜模型－停止任务以避免重复操作")
                    context.tasker.post_stop()
                return outcome
            self._reset_window()
        if (session := SESSIONS.get(context)) and session["state"].get("onnx_exam"):
            if self._onnx and session["state"]["onnx_exam"].get("attempt"):
                logger.warning("ONNX 同场断点尚未核对，停止以避免重复输入")
                context.tasker.post_stop()
                return False
            session["state"].pop("onnx_exam")
            SESSIONS.persist(session)
        return self._play_loop(context)

    def _switch_policy(self, context, fallback):
        """仅本场切换。复核期间只截图，不点击弹窗或重发模型动作。"""
        session = SESSIONS.get(context)
        if not session or session.get("manual_audition"):
            return False
        for _ in range(2):
            if not wait_running(context.tasker, self.CLICK_DELAY):
                return False
            image = context.tasker.controller.post_screencap().wait().get()
            ready = context.run_recognition("ProduceRecognitionSkipRound", image) if image is not None else None
            if not (ready and ready.hit and self._is_playing_card(context, image)):
                logger.warning("ONNX 兜底－未确认可出牌画面，保留现场")
                return False
        if context.tasker.stopping:
            return False
        if session["state"].pop("onnx_exam", None):
            SESSIONS.persist(session)
        self._flush_decision()
        self._record("onnx_fallback", strategy=fallback)
        policy = "游戏推荐" if fallback == "game" else "流派策略"
        logger.warning(f"ONNX 失效，本场改用{policy}")
        if fallback == "game":
            self._profile = None
            self._rules_without_profile = False
            self._read_ahead_enabled = True
            self._use_opening_drinks(context)
        return True

    def _model_loop(self, context):
        """None 表示非接管场次，game / rules 表示本场交接策略，False 必须停止。"""
        pilot = None

        def failure():
            if pilot is not None and pilot.pending is not None:
                return False
            if not self._onnx:
                return None
            session = SESSIONS.get(context)
            if pilot is None and session and (session["state"].get("onnx_exam") or {}).get("attempt"):
                return False
            fallback = produce_onnx_fallback(context)
            return False if fallback == "stop" else fallback

        try:
            if self.model_factory:
                trial = self.model_factory(context)
            else:
                from .cli_live import create_trial

                trial = create_trial(context, SESSIONS.get(context), self._last_wait_image)
            if trial is None:
                return None
            pilot, read, result_seen = trial
            self._in_trial = True
            self._wait_ready = False

            def finish():
                pilot.finish()
                if self._onnx and pilot.reason != "战斗结束":
                    logger.warning(f"ONNX 结算回执未通过：{pilot.reason}")
                    return False
                if session := SESSIONS.get(context):
                    session["battle_exit_seen"] = True
                    if session["state"].pop("onnx_exam", None):
                        SESSIONS.persist(session)
                self._log_battle_exit(context)
                return True

            waiting_result = False
            deadline = time.monotonic() + self.TIME_OUT
            while not context.tasker.stopping:
                if time.monotonic() >= deadline:
                    # 退场动画可能恰好在最后一次轮询后结束。只接受新截图的结算证据。
                    if pilot.pending and result_seen(context.tasker.controller.post_screencap().wait().get()):
                        return finish()
                    logger.warning(f"试镜模型－{pilot.wait_reason}，等待超时")
                    return failure()
                # 等待结束时已确认的画面只作一次首样，第二样仍须独立截图。
                sampled = time.monotonic()
                if self._wait_ready and 0 <= time.time_ns() - self._frame_observed_at_ns <= 500_000_000:
                    image = self._last_wait_image
                else:
                    image = context.tasker.controller.post_screencap().wait().get()
                    self._frame_observed_at_ns = time.time_ns()
                    ready = context.run_recognition("ProduceRecognitionSkipRound", image) if image is not None else None
                    if not ready or not ready.hit:
                        image = None
                self._wait_ready = False
                if image is None:
                    if not self._wait_until_playable(context):
                        if context.tasker.stopping:
                            return True
                        if result_seen(self._last_wait_image):
                            return finish()
                        # 连续两帧退出战斗后跳过末回合动画。只延长一次，点击不算动作回执。
                        if pilot.pending and len(pilot.shadow.frame.remaining) == 1:
                            if not waiting_result:
                                waiting_result = True
                                deadline = time.monotonic() + self.TIME_OUT
                            if self._last_wait_image is not None and not context.tasker.stopping and time.monotonic() < deadline:
                                context.run_action("Click_1")
                    continue
                detail = context.run_recognition("ProduceRecognitionCards", image)
                results = detail.all_results if detail and detail.hit else ()
                candidates = card_candidates(results)
                observed = read(image, candidates)

                def send(kind, target):
                    if kind == "retry_card":
                        x, y, w, h = target["box"]
                        if not click_running(context.tasker, x + w // 2, y + h // 2):
                            raise InterruptedError("原动作补点失败")
                        logger.info("ONNX 原手牌仍可用，补点一次并等待原动作回执")
                        return
                    current = None
                    if self._capture:
                        current = self._capture.read_battle(image, candidates, context=context, current=observed)
                    self._model_choice = pilot.policy_choice
                    try:
                        return self._send_model_action(context, image, results, current or observed, kind, target)
                    finally:
                        self._model_choice = None

                opening = pilot.build is not None
                outcome = pilot.feed(observed, send)
                if outcome == "sent" or (opening and pilot.build is None):
                    waiting_result = False
                    deadline = time.monotonic() + self.TIME_OUT
                if outcome in ("rules", "blocked"):
                    logger.warning(f"试镜模型－{pilot.reason}")
                    return failure() if self._onnx or outcome == "rules" else False
                delay = self.CLICK_DELAY - (time.monotonic() - sampled)
                if outcome == "wait" and delay > 0 and not wait_running(context.tasker, delay):
                    return True
            return True
        except Exception as exc:
            logger.warning(f"试镜模型－{exc}")
            return failure()

    def _send_model_action(self, context, image, results, observed, kind, target):
        """复用正式出牌及弹窗处理，回传饮料选牌结果。"""
        if context.tasker.stopping:
            raise InterruptedError("任务已停止")
        reason = "GKMSUINet"
        if kind == "play_card":
            uses = possible_item_uses(self._profile, observed, target)
            self._play_a_card(context, target["box"], image, results, reason, rule_id="gkmsuinet", item_uses=uses)
        elif kind == "use_drink_task":
            turns = observed["battle_state"]["fields"]["turns_remaining"]["value"]
            self._last_drink_window = turns, tuple((b["slot"], b["identity"]["catalog_id"]) for b in observed["drinks"])
            effect = (target["identity"].get("reference_effect_dsl") or {}).get("actions")
            role = self._profile["drink_effects"].get(effect)
            choice = {"reason": reason, "rule_id": "gkmsuinet"}
            if self._use_drink(context, image, results, choice, target, observed, model_role=role):
                if role:
                    self._used_drink_rules.add(role)
                if role == "extra":
                    self._extra_drink_turn = turns
                return observed.get("selected_card")
        elif kind == "end":
            self._begin_decision("skip_round", image, results, reason=reason, rule_id="gkmsuinet")
            context.run_task("ProduceRecognitionSkipRound")
            self._finish_decision(self._wait_until_playable(context))
            self._reset_window()
        else:
            raise ValueError("模型操作类型无效")

    def _use_opening_drinks(self, context):
        """开局按瓶数连续使用第一格的饮料。"""
        image = context.tasker.controller.post_screencap().wait().get()
        if context.tasker.stopping:
            return True
        self._frame_observed_at_ns = time.time_ns()
        reco_detail = context.run_recognition("ProduceCheckDrinkButton", image)
        hit_count = len(reco_detail.filtered_results) if reco_detail else 0
        self._record("battle_entry", drink_detections=hit_count)
        logger.info(f"识别到{hit_count}瓶饮料")
        for _ in range(hit_count):
            self._begin_decision("use_drink_task", image, reason="existing_use_all_drinks", drink_slot=1)
            if context.tasker.stopping:
                return True
            task = context.run_task("ProduceUseDrink")
            if not (task and task.status.succeeded) and not context.tasker.stopping:
                task = self._retry_drink(context, image)
            playable = self._wait_until_playable(context, 2)
            self._finish_decision(playable, framework_action_succeeded=bool(task and task.status.succeeded))
            image = self._last_wait_image

    def _play_loop(self, context):
        while True:
            # 处理手动终止任务
            if context.tasker.stopping:
                logger.info("任务中断")
                return True

            # 截图
            image = context.tasker.controller.post_screencap().wait().get()
            self._frame_observed_at_ns = time.time_ns()

            # 通过检测体力槽判断是否处于出牌场景
            if not self._is_playing_card(context, image):
                # 动画可能暂时遮住体力标志，复用等待逻辑复核，恢复后重新截图。
                if self._wait_until_playable(context):
                    continue
                if context.tasker.stopping:
                    return True
                self._record("battle_exit_observation", reason="health_flag_not_detected")
                if (self._profile or self._onnx) and (session := SESSIONS.get(context)):
                    session["battle_exit_seen"] = True
                self._log_battle_exit(context)
                break

            # 识别手牌
            reco_detail = context.run_recognition("ProduceRecognitionCards", image)
            results = reco_detail.all_results if reco_detail and reco_detail.hit else ()
            timed_out = time.time() - self.start_time >= self.TIME_OUT
            if self._profile and not self._wait_for_recommendation:
                if timed_out:
                    self._notice_policy("决策超时，本次优先游戏推荐，无推荐时按超时兜底出牌")
                    self._wait_for_recommendation = True
                elif self._try_policy_action(context, image, results):
                    continue
            if reco_detail and reco_detail.hit:

                # 获取卡牌信息
                suggestions, useless, cards, suggestions_box, best_box = self._get_card_info(results)
                # print(f"卡片数量:{suggestions}/{cards}/{useless}")

                if self._prepare_battle(image, results):
                    continue

                # 有推荐牌时，打出推荐牌
                if suggestions > 0:
                    if suggestions_box[1] < self.CARD_Y_MIN or suggestions_box[1] > self.CARD_Y_MAX:
                        time.sleep(self.CLICK_DELAY)
                        continue
                    self._play_a_card(context, suggestions_box, image, results, "game_recommendation")
                # 流派策略回退后，在同一窗口内优先等推荐牌。
                elif cards == 1 and (timed_out or not self._wait_for_recommendation):
                    if best_box[1] < self.CARD_Y_MIN or best_box[1] > self.CARD_Y_MAX:
                        time.sleep(self.CLICK_DELAY)
                        continue
                    if not wait_running(context.tasker, 1):  # 防止点击过早导致只命中一次
                        return True
                    self._play_a_card(context, best_box, image, results, "only_available_card")
                # 没有可用牌时，先判断是否处于出牌场景，确认处于出牌场景后，再跳过回合
                elif useless > 0 and suggestions == 0 and cards == 0:
                    self._begin_decision("skip_round", image, results, reason="no_available_cards")
                    if not (self._capture and self._capture.merged_console_enabled):
                        logger.warning("战斗 - 无可用牌，跳过回合")
                    if context.tasker.stopping:
                        return True
                    context.run_task("ProduceRecognitionSkipRound")
                    playable = self._wait_until_playable(context)
                    self._finish_decision(playable)
                    self._reset_window()
                elif timed_out and self.CARD_Y_MIN <= best_box[1] <= self.CARD_Y_MAX:
                    logger.warning("检测超时" + (f"｜{self._policy_notice}" if self._profile and self._policy_notice else ""))
                    self._play_a_card(context, best_box, image, results, "timeout_detector_confidence")

            else:
                self._prepare_battle(image, ())
                reco_detail = context.run_recognition("ProduceRecognitionNoCards", image)
                if reco_detail and reco_detail.hit:
                    self._begin_decision("skip_round", image, reason="no_cards_ocr")
                    if not (self._capture and self._capture.merged_console_enabled):
                        logger.info("战斗 - 无手牌，跳过回合")
                    if context.tasker.stopping:
                        return True
                    context.run_task("ProduceRecognitionSkipRound")
                    playable = self._wait_until_playable(context)
                    self._finish_decision(playable)
                    self._reset_window()

            if not wait_running(context.tasker, self.CLICK_DELAY):
                return True
        return True

    def _notice_policy(self, message):
        if self._policy_notice != message:
            logger.info(f"战斗规则－{message}")
            self._policy_notice = message

    def _try_policy_action(self, context, image, results):
        """同一可操作画面只执行一个规则动作，返回后重新截图。"""
        ready = context.run_recognition("ProduceRecognitionSkipRound", image)
        if not (ready and ready.hit):
            self._notice_policy("等待可操作画面")
            if results:
                wait_running(context.tasker, self.CLICK_DELAY)
            return bool(results)
        observed = self._capture.read_battle(image, card_candidates(results), context=context) or {}
        state = observed.get("battle_state") or {}
        drinks = observed.get("drinks") or []
        turns = (state.get("fields") or {}).get("turns_remaining", {}).get("value")
        multiplier = (state.get("fields") or {}).get("attribute_multiplier_percent", {}).get("value")
        if state.get("hud_present") and type(multiplier) is int and multiplier > 0:
            self._peak_multiplier = max(self._peak_multiplier, multiplier)
            observed["peak_attribute_multiplier_percent"] = self._peak_multiplier
        window = (turns, tuple((b["slot"], (b.get("identity") or {}).get("catalog_id")) for b in drinks))
        observed["used_drink_rules"] = sorted(self._used_drink_rules)
        if self._hif_final:
            observed["hif_last_round"] = True
        observed.update(spent_item_uses=dict(self._spent_item_uses), untracked_card_uses=self._untracked_card_uses)
        # 瓶位和回合均未变化时，避免确认失败或动画延迟导致连续点同一瓶。
        choice = choose_battle_action(self._profile, {**observed, "drinks": [] if window == self._last_drink_window else drinks,
                                                      "extra_drink_used": turns is not None and turns == self._extra_drink_turn})
        action = choice["action"]
        if context.tasker.stopping:
            return True
        if action == "fallback":
            # 发牌动画中可能先出现跳过按钮，再出现完整牌名。仅在本次出牌窗口内补读一次。
            if self._profile.get("scenario") == "HIF" and not self._retried_policy and time.time() - self.start_time < self.TIME_OUT:
                self._retried_policy = True
                wait_running(context.tasker, self.CLICK_DELAY)
                return True
            self._notice_policy(f"{choice['reason']}，本次优先游戏推荐")
            self._wait_for_recommendation = True
            return True
        if action == "play_card":
            target = next(c for c in observed["cards"] if c["candidate_id"] == choice["candidate_id"])
        else:
            target = next(b for b in drinks if b["slot"] == choice["slot"])
        if not self._policy_target_current(context, image, state, target):
            self._notice_policy("回合、可操作状态或所选目标已变化，重新识别")
            wait_running(context.tasker, self.CLICK_DELAY)
            return True
        if context.tasker.stopping:
            return True
        if action == "play_card":
            self._play_a_card(context, target["box"], image, results, choice["reason"], rule_id=choice["rule_id"],
                              item_uses=choice.get("possible_item_uses", ()))
        else:
            self._last_drink_window = window
            effect = target["identity"]["reference_effect_dsl"]["actions"]
            if self._use_drink(context, image, results, choice, target, observed):
                self._used_drink_rules.add(choice["rule_id"])
                if self._profile["drink_effects"][effect] == "extra":
                    self._extra_drink_turn = turns
            elif self._failed_drink_window != window and all(identity for _, identity in window[1]):
                # 下一次独立决策须重新核验回合及瓶位，同一画面只补试一次。
                self._failed_drink_window = window
                self._last_drink_window = None
        return True

    def _policy_target_current(self, context, image, state, target):
        """核对新截图中的回合、瓶位或可用手牌，避免点击已经更换的目标。"""
        current = context.tasker.controller.post_screencap().wait().get()
        if current is None or current.shape != image.shape:
            return False
        ready = context.run_recognition("ProduceRecognitionSkipRound", current)
        if not (ready and ready.hit):
            return False
        if target is not None and "slot" not in target:
            detail = context.run_recognition("ProduceRecognitionCards", current)
            card = selected_card(card_candidates(detail.all_results), target["box"]) if detail and detail.hit else None
            if not card or not card["available"]:
                return False
        return ready if self._capture.verify_battle_target(current, state, target, context=context) else False

    def _use_drink(self, context, image, results, choice, bottle, observation=None, *, model_role=None):
        """选择当前瓶位，确认弹窗后结束这次操作。"""
        self._begin_decision("use_drink_task", image, results, reason=choice["reason"], rule_id=choice["rule_id"], drink_slot=bottle["slot"])
        x, y, w, h = bottle["box"]
        target = [x + w // 2, y + h // 2, 1, 1]
        if context.tasker.stopping:
            return
        task = context.run_task("ProduceUseDrink", pipeline_override={"ProduceUseDrink": {"action": {"param": {"target": target}}}})
        succeeded = bool(task and task.status.succeeded)
        if not succeeded and not context.tasker.stopping:
            popup = context.tasker.controller.post_screencap().wait().get()
            confirm = context.run_recognition("ProduceUseDrinkConfirm", popup) if popup is not None else None
            if confirm and confirm.hit and not context.tasker.stopping:
                task = context.run_task("ProduceUseDrinkConfirm")
                succeeded = bool(task and task.status.succeeded)
        name = bottle["identity"].get("display_name") or bottle["identity"]["database_name"]
        if not succeeded and not context.tasker.stopping:
            logger.warning(f"饮料－第{bottle['slot']}格 {name} 使用未确认")
        elif succeeded:
            logger.info(f"战斗 - 第{bottle['slot']}格使用饮料[{name}]｜{choice['reason']}")
        role = model_role or choice["rule_id"]
        selection_role = role if succeeded and role in ("hold_card", "retrieve_card") else None
        playable = (self._wait_until_playable(context, 2, drink_selection=selection_role, observation=observation)
                    if selection_role else self._wait_until_playable(context, 2))
        self._finish_decision(playable, framework_action_succeeded=succeeded)
        self._reset_window()
        return succeeded

    def _retry_drink(self, context: Context, before):
        tasker = context.tasker
        image = tasker.controller.post_screencap().wait().get()
        if image is None or tasker.stopping:
            return
        confirm = context.run_recognition("ProduceUseDrinkConfirm", image)
        if confirm and confirm.hit and not tasker.stopping:
            return context.run_task("ProduceUseDrinkConfirm")
        if before is None or not self._is_playing_card(context, image):
            return
        previous = context.run_recognition("ProduceCheckDrinkButton", before)
        current = context.run_recognition("ProduceCheckDrinkButton", image)
        if (previous and current and current.hit
                and len(previous.filtered_results) == len(current.filtered_results)
                and any(x <= 62 < x + w for x, _, w, _ in (result.box for result in current.filtered_results))
                and not tasker.stopping):
            logger.debug("饮料－确认框未出现且瓶数不变，补点第一格")
            return context.run_task("ProduceUseDrink")

    def _reset_window(self):
        """重置出牌计时窗口"""
        self.start_time = time.time()
        self._wait_for_recommendation = self._rules_without_profile
        self._retried_policy = False
        self._policy_notice = None

    @classmethod
    def _get_card_info(cls, results: list):
        """
        从手牌区域内的识别结果中获取卡牌信息，忽略场景中的误检

        Args:
            results (list): 识别结果列表

        Returns:
            suggestions (int): 建议牌数量
            useless (int): 无用牌数量
            cards (int): 可用牌数量
            suggestions_box (list): 建议牌区域，格式为[x, y, w, h]（x、y为区域左上角的坐标）
            best_box (list): 可用牌区域，格式为[x, y, w, h]（x、y为区域左上角的坐标）
        """
        label_counts = Counter()
        suggestions_box = [0, 0, 1, 1]
        best_box = [0, 0, 1, 1]
        best_score = 0
        suggestions_score = 0
        for result in results:
            # 先过滤再计数/选牌。越界推荐牌不能阻止有效普通牌的超时兜底，
            # 越界高分普通牌也不能覆盖手牌区域内的候选。
            if not cls.CARD_Y_MIN <= result.box[1] <= cls.CARD_Y_MAX:
                continue
            label_counts[result.label] += 1
            if result.label == "suggestions" and result.score > suggestions_score:
                suggestions_score = result.score
                suggestions_box = result.box
            if result.label == "cards":
                # 选出识别分数最高分的卡牌，避免错误
                if result.score > best_score:
                    best_score = result.score
                    best_box = result.box
        suggestions = label_counts["suggestions"]
        useless = label_counts["useless"]
        cards = label_counts["cards"]
        return suggestions, useless, cards, suggestions_box, best_box

    def _play_a_card(
        self, context: Context, box: list, image=None, results=(), reason="unspecified", *, rule_id=None, item_uses=None,
    ) -> bool:
        """
        出牌并处理移动卡牌界面

        Args:
            context: maa的Context类
            box: 点击范围，格式为[x, y, w, h]（x、y为点击范围左上角的坐标）

        Returns:
            bool: 如果执行没有问题，返回True；否则返回False。
        """

        tasker = context.tasker
        if tasker.stopping:
            return False
        if self._profile and not rule_id and self._untracked_card_uses is not None:
            observed = self._capture.read_battle(image, card_candidates(results), context=context) or {}
            observed.update(spent_item_uses=dict(self._spent_item_uses), untracked_card_uses=self._untracked_card_uses)
            target = next((c for c in observed.get("cards", ()) if c.get("box") == list(box)), None)
            item_uses = possible_item_uses(self._profile, observed, target)
        self._begin_decision("play_card", image, results, selected_box=list(box), reason=reason, rule_id=rule_id)
        point = [box[0] + box[2] // 2, box[1] + box[3] // 2]
        for index in (1, 2):
            if not click_running(tasker, *point):
                return False
            if index == 1 and self._profile:
                # 输入已发出，但画面无法证明道具一定发动。按可能消耗的上限记一次。
                if item_uses is not None:
                    self._spent_item_uses.update(item_uses)
                elif self._untracked_card_uses is not None:
                    self._untracked_card_uses += 1
            self._record("input_issued", decision_id=self._active_decision, click_index=index, point=point)
            if index == 1 and not wait_running(tasker, self.CLICK_DELAY):
                return False
        elapsed = time.time() - self.start_time
        logger.debug(f"出牌选择窗口至第二次点击：{elapsed:.2f} 秒")
        action_name = {"game_recommendation": "推荐出牌", "only_available_card": "单张出牌",
                       "timeout_detector_confidence": "超时出牌"}.get(reason, "出牌")
        if not (self._capture and self._capture.merged_console_enabled):
            logger.info(f"战斗 - {action_name} {elapsed:.2f}秒")

        # 等待回到可出牌状态后，重置计时
        if not wait_running(tasker, 1):
            return False
        # 模型可能在同回合紧接着出牌或用瓶，沿用用瓶流程的连续可操作确认。
        playable = self._wait_until_playable(context, 2 if rule_id == "gkmsuinet" else 1)
        self._finish_decision(playable, selection_click_seconds=elapsed)
        self._reset_window()

        return True

    def _drink_selection_panel(self, context, image, role, selected, observation=None):
        """只在刚用选牌饮料时识别弹窗，选择和确认分两帧执行。"""
        from maa.pipeline import JOCR, JRecognitionType

        words = ("保留",) if role == "hold_card" else ("移動", "移动", "移動する", "移至手牌", "手札に移動")
        title = context.run_recognition("ProduceRecognitionChooseMoveCards", image)
        model = self._model_choice is not None
        if not model and not (title and title.hit):
            title = context.run_recognition_direct(JRecognitionType.OCR, JOCR(roi=[0, 90, 720, 310], expected=list(words)), image)
        confirm = context.run_recognition("ProduceMoveCards", image)
        if not model and not (confirm and confirm.hit):
            confirm = context.run_recognition_direct(JRecognitionType.OCR, JOCR(
                roi=[120, 1100, 480, 180], expected=[f"^{word}$" for word in words]), image)
        if selected == "confirmed":
            return "confirmed" if title and title.hit else None
        if selected and confirm and confirm.hit:
            x, y, w, h = confirm.box
            if not click_running(context.tasker, x + w // 2, y + h // 2):
                return selected
            self._record("confirmation_task", decision_id=self._active_decision, task="drink_card_selection")
            return "confirmed"
        if not (title and title.hit):
            return None
        if selected:
            return True
        capture = self._capture
        reader = capture.reward_reader if capture else None
        candidates = reader.icons.scan(image, "move_cards", allow_unverified_variant=True) if reader and reader.icons else []
        choice = None
        if candidates and capture.selection:
            if role == "retrieve_card" and observation and self._profile:
                choice = choose_retrieved_card(candidates, capture.selection, self._profile, observation)
            if not choice:
                choice = capture.selection.choose(candidates, "battle_select")
        self._record("move_cards_screen", image=image, save_frame=True, decision_id=self._active_decision,
                     operation="move_cards", card_operation=role)
        choice = choice or (candidates[0] if candidates else {})
        box = choice.get("box")
        if model and not box:
            return False
        point = [box[0] + box[2] // 2, box[1] + box[3] // 2] if box else [140, 450]
        if not click_running(context.tasker, *point):
            return False
        if model and role == "hold_card" and observation is not None and capture.selection:
            # 版本未确认时只传身份，回执再按可选牌区消歧。
            cid = choice.get("catalog_id")
            ids = [cid] if cid else capture.selection.skill_versions.get(choice.get("base_name"), ())
            keys = {(k["id"], k["upgradeCount"] if cid else None)
                    for i in ids for k in capture.selection.rows[i]["game_keys"] if k["table"] == "ProduceCard"}
            if len(keys) == 1:
                observation["selected_card"] = keys.pop()
        self._record("move_cards_input", decision_id=self._active_decision, point=point, click_index=1)
        return True

    def _handle_move_cards(self, context: Context, image=None) -> bool:
        """
        一种处理移动卡片界面的笨方法

        Args:
            context: maa的Context类
            image: 截图

        Returns:
            bool: 如果出现了移动卡牌界面并处理成功，返回True；
                如果没有出现移动卡牌界面或处理过程出现问题，返回False。
        """
        tasker = context.tasker
        if tasker.stopping:
            return False
        if image is None:
            image = context.tasker.controller.post_screencap().wait().get()

        reco_detail = context.run_recognition("ProduceRecognitionChooseMoveCards", image)
        if reco_detail and reco_detail.hit:
            operation = None
            if self._capture:
                for kind, template in (("copy", "produce/copy_icon.png"), ("move", "produce/move_icon.png")):
                    detail = context.run_recognition("ProduceRecognitionMoveCards", image, pipeline_override={
                        "ProduceRecognitionMoveCards": {"recognition": {"param": {"template": [template]}}},
                    })
                    if detail and detail.hit:
                        operation = kind
                        break
            label = {"copy": "复制", "move": "移动"}.get(operation, "移动／复制")
            logger.info(f"战斗 - {label}选牌")
            self._record("move_cards_screen", image=image, save_frame=True, decision_id=self._active_decision,
                         operation="move_cards", card_operation=operation)
            y = 450
            while y < 1100:
                # 沿用固定卡槽顺序选牌，不根据日志识别结果改变选牌策略。
                for x in [140, 285]:
                    for index in (1, 2):
                        if not click_running(tasker, x, y):
                            return False
                        self._record("move_cards_input", decision_id=self._active_decision, point=[x, y], click_index=index)
                        if not wait_running(tasker, .2):
                            return False
                image = context.tasker.controller.post_screencap().wait().get()
                reco_detail = context.run_recognition("ProduceRecognitionChooseMoveCards", image)
                if reco_detail and not reco_detail.hit:
                    self._record("move_cards_selection_observation", decision_id=self._active_decision)
                    if tasker.stopping:
                        return False
                    result = context.run_task("ProduceMoveCards")
                    if result and result.status.succeeded:
                        logger.info(f"战斗 - 已点击{label}确认")
                    else:
                        logger.warning(f"战斗 - {label}确认未完成")
                    return True
                else:
                    y = y + 100
                # 检测任务中止的情况，防止卡死，检测成功时返回False
                if context.tasker.stopping:
                    return False
        return False

    @staticmethod
    def _is_playing_card(context: Context, image=None) -> bool:
        """
        判断是否处于出牌场景

        Args:
            context: maa的Context类
            image: 截图

        Returns:
            bool: 如果处于出牌场景，返回True；否则返回False。
        """
        if image is None:
            image = context.tasker.controller.post_screencap().wait().get()

        reco_detail = context.run_recognition("ProduceRecognitionHealthFlag", image)
        if reco_detail and reco_detail.hit:
            return True
        # 调试示例：识别移动卡牌页面。
        # 检查识别是否命中。
        # 命中时返回成功。
        return False

    def _wait_until_playable(self, context: Context, confirmation_count=1, *, drink_selection=None, observation=None):
        """
        等待直到处于可出牌状态

        Args:
            context: maa的Context类
            confirmation_count：重复核对的次数，用来应对识别对象一闪而过的假True情况（主要存在于喝饮料的时候）

        Returns:
            bool: 处于出牌场景时，返回True；不处于出牌场景时，返回False
        """
        self._wait_ready = False
        count_playable = 0
        count_exit = 0
        read_ahead_done = False
        selected = None
        deadline = time.monotonic() + self.TIME_OUT
        while not context.tasker.stopping:
            image = context.tasker.controller.post_screencap().wait().get()
            self._last_wait_image = image
            self._frame_observed_at_ns = time.time_ns()

            if drink_selection and image is not None:
                panel = self._drink_selection_panel(context, image, drink_selection, selected, observation)
                if panel is not None:
                    selected = panel
                    count_playable = count_exit = 0
                    if time.monotonic() >= deadline or not wait_running(context.tasker, self.CLICK_DELAY):
                        return False
                    continue

            # 通过跳过回合按钮检测是否处于可出牌状态
            reco_detail = context.run_recognition("ProduceRecognitionSkipRound", image)
            if reco_detail and reco_detail.hit:
                count_playable += 1
                if count_playable >= confirmation_count:
                    self._wait_ready = True
                    return True
            else:
                count_playable = 0

            # 检测血条是否存在，如连续n次检查不到血条，则认为已退出出牌场景
            # 如果识别时间太长，2次就够了，主要避免CLEAR效果遮住血条的情况
            # 如果识别时间太短，导致提前出函数，CLEAR转PERFECT的那一回合出牌计时会差很远。如果出现这种情况，就设置为3次
            reco_detail = context.run_recognition("ProduceRecognitionHealthFlag", image)
            if not (reco_detail and reco_detail.hit):
                count_exit += 1
                if count_exit >= 2:
                    return False
            else:
                count_exit = 0

            # 体力标志消失时先复核退场，避免通用按钮抢先翻过试镜排名页。
            reco_detail = None if self._in_trial and count_exit else context.run_recognition("ProduceButton", image)
            handled = False
            if reco_detail and reco_detail.hit:
                self._record("confirmation_task", decision_id=self._active_decision, task="ProduceButton")
                if context.tasker.stopping:
                    return False
                context.run_task("ProduceButton")
                handled = True

            # 处理移动卡片界面
            if self._handle_move_cards(context, image):
                count_playable = 0
                count_exit = 0
                handled = True

            if handled:
                read_ahead_done = False
            elif not read_ahead_done and count_exit == 0 and self._read_ahead_enabled and self._capture:
                detail = context.run_recognition("ProduceRecognitionCards", image)
                if detail and detail.hit:
                    read_ahead_done = self._prepare_battle(image, detail.all_results)
                else:
                    self._prepare_battle(image, ())

            if not wait_running(context.tasker, 1):
                return False
        return False
