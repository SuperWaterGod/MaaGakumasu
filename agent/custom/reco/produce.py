import os
import re
import json
import time
import unicodedata
from typing import Tuple, Union, Optional
from difflib import SequenceMatcher

import numpy as np
from utils import logger
from maa.define import RectType
from maa.context import Context
from maa.pipeline import JOCR, JRecognitionType
from produce.state import read_produce_health
from produce.rewards import shop_exit_visible
from produce.sessions import SESSIONS, translated_song_title
from produce.selection import debug_choice
from produce.settlement import HIF_FINAL_NODES, read_hif_exam, read_hif_final, highlighted_player_row
from maa.agent.agent_server import AgentServer
from maa.custom_recognition import CustomRecognition


@AgentServer.custom_recognition("ProduceHideNotice")
class ProduceHideNotice(CustomRecognition):
    """只勾选右侧紧邻“不再显示”标签的灰色空框，不替用户决定弹窗选项。"""

    def analyze(self, context, argv):
        image = argv.image
        marks = context.run_recognition("ProduceRecognitionUncheckedMark", image)
        if not marks or not marks.hit:
            return None
        height, width = image.shape[:2]
        for mark in marks.filtered_results:
            x, y, w, h = mark.box
            cx, cy = x + w // 2, y + h // 2
            # 彩色已选框也有白色对勾，额外核对中心区域的灰色底纹。
            patch = image[cy - 10:cy + 10, cx - 10:cx + 10, :3]
            if patch.size == 0 or (np.ptp(patch, axis=2) > 24).mean() > 0.1:
                continue
            left, top = cx + 14, max(0, cy - 32)
            if width - left < 125:
                continue
            roi = [left, top, min(375, width - left), min(64, height - top)]
            text = context.run_recognition_direct(JRecognitionType.OCR, JOCR(roi=roi), image)
            if not text or not text.all_results:
                continue
            for item in text.all_results:
                label = re.sub(r"\s+", "", item.text)
                if item.score < 0.8 or item.box[0] > left + 35 or abs(item.box[1] + item.box[3] / 2 - cy) > 15:
                    continue
                if label in {"次回以降表示しない", "下次起不再显示"}:
                    return [cx - 5, cy - 5, 10, 10]
        return None


@AgentServer.custom_recognition("ProduceHIFPlayerResult")
class ProduceHIFPlayerResult(CustomRecognition):
    """本人可能排在晋级线下任意一行，实时点击必须确认本人日志按钮。"""

    def analyze(self, context, argv):
        detail = context.run_recognition_direct(JRecognitionType.OCR, JOCR(roi=[0, 0, 720, 1280]), argv.image)
        if not detail or not detail.all_results:
            return None
        tokens = [{"text": item.text, "confidence": item.score, "box": list(item.box)} for item in detail.all_results]
        if argv.node_name in HIF_FINAL_NODES:
            result = read_hif_final(tokens)
            expected_outcome = HIF_FINAL_NODES[argv.node_name]
            return result[1] if result and result[0]["outcome"] == expected_outcome else None
        result = read_hif_exam(tokens, highlighted_player_row(argv.image))
        expected = {"ProduceHIFPlayerAbove": "passed", "ProduceHIFPlayerBelow": "failed"}
        if result and result[0]["outcome"] == expected.get(argv.node_name):
            return result[1]
        return None


@AgentServer.custom_recognition("ProduceRuleChoice")
class ProduceRuleChoice(CustomRecognition):
    """命中时返回当前页的点击框；未命中交给原 next 优先级。"""

    def analyze(self, context, argv):
        session = SESSIONS.get(context)
        if not session:
            return None
        capture = session["capture"]
        policy = capture.selection
        if not policy:
            return None
        if argv.node_name == "ProduceHIFChangeTarget":
            icons = capture.reward_reader.icons if capture.reward_reader else None
            if not icons or not policy.effect:
                return None
            # 三选一的换入页。未确认全部候选时保留游戏推荐，不把候选计入持牌。
            candidates = []
            for x in (158, 296, 434):
                box = [x, 837, 128, 128]
                match = icons.lookup(argv.image, box, "skill_card", allow_unverified_variant=True)
                if not match:
                    return None
                candidates.append({**match, "box": box})
            choice = policy.choose(candidates, "receive")
            if not choice:
                return None
            name = choice.get("display_name") or choice["database_name"]
            logger.info(f"HIF 换入 · {name}，{choice['reason']}")
            return choice["box"]
        if argv.node_name == "ProduceRuleShopDone":
            if session.get("shop_rule_active"):
                points = session.get("shop_balance")
                reason = session.get("shop_stop_reason") or (
                    f"规划完成，剩余 {points} P" if points is not None else "余额未读到，结束购买"
                )
                logger.info(f"商店 · {reason}")
                return [0, 0, 1, 1]
            shop = capture.shop
            if not shop or shop["points"]["value"] is None or not shop["candidates"]:
                return None
            points = shop["points"]["value"]
            if all(c["unavailable_reason"] == "sold_out" or (
                c["price"]["value"] is not None and c["price"]["value"] > points
            ) for c in shop["candidates"]):
                return [0, 0, 1, 1]
            return None
        if argv.node_name == "ProduceRuleShopWait":
            if not session.get("shop_rule_active"):
                return None
            return [0, 0, 1, 1]
        if argv.node_name == "ProduceRuleShopLeft":
            # 退出动画首帧可能还带有商店标题。静止后货架已经消失时放行外层流程。
            if session.get("shop_exit_observed") and session.get("shop_shelf_blocked"):
                title = context.run_recognition("ProduceShoppingFlag", argv.image)
                if not (title and title.hit) and not shop_exit_visible(context, argv.image):
                    return [0, 0, 1, 1]
            return None
        if argv.node_name == "ProduceRuleShopBlocked":
            if session.get("shop_rule_active") and (
                session.get("shop_shelf_blocked") or not shop_exit_visible(context, argv.image)
            ):
                return [0, 0, 1, 1]
            return None
        if argv.node_name == "ProduceRuleShopResumeDrinkFull":
            # 饮料满时商品仍被选中，详情会持续盖住货架提示。
            # 用饮料满提示和退出按钮确认已回到可继续规划的货架。
            if not session.get("shop_drinks_full") or not shop_exit_visible(context, argv.image):
                return None
            full = context.run_recognition("ProduceShoppingDrinkFull", argv.image)
            return [0, 0, 1, 1] if full and full.hit else None
        if argv.node_name in {"ProduceRuleShopAgain", "ProduceRuleShopDismiss"}:
            cached = session.pop("shop_shelf_visibility", None)
            clicks = session.get("shop_dismiss_clicks", 0)
            pending = session.get("shop_pending") or {}
            # 买卡可能触发另一张卡的强化。普通弹层最多点四次，仅为已核验的追加强化再留两次。
            limit = 6 if pending.get("operation") == "buy" else 4
            if argv.node_name == "ProduceRuleShopDismiss" and clicks >= limit:
                return None
            if cached and np.array_equal(cached[0], argv.image):
                _, title_visible, exit_visible = cached
            else:
                title = context.run_recognition("ProduceShoppingFlag", argv.image)
                title_visible = bool(title and title.hit)
                exit_visible = shop_exit_visible(context, argv.image)
            if argv.node_name == "ProduceRuleShopAgain":
                if title_visible and exit_visible:
                    return [0, 0, 1, 1]
                # 下一个关闭弹层节点沿用同帧结果。截图变化时重新识别。
                if clicks < limit:
                    session["shop_shelf_visibility"] = (argv.image, title_visible, exit_visible)
                return None
            if title_visible != exit_visible and clicks < 4:
                return [480, 150, 1, 1]
            if title_visible or exit_visible:
                return None
            operation = pending.get("operation")
            if (clicks < 4 and operation == "buy" and "edit_target" in pending
                    and (capture.shop or {}).get("scope") == "hif_interval"):
                # 换牌结果可能在「チェンジ」后折行。只收起成交浮层，回到货架后仍按余额核对。
                receipt = context.run_recognition_direct(JRecognitionType.OCR, JOCR(roi=[40, 930, 640, 141]), argv.image)
                if receipt and receipt.all_results:
                    lines = sorted(receipt.all_results, key=lambda item: item.box[1])
                    text = "".join("".join(item.text.split()) for item in lines if item.score >= .8)
                    if "にチェンジしました" in text or "已变换为" in text:
                        return [480, 150, 1, 1]
            if clicks < 4 and operation == "buy" and pending.get("name"):
                # 成交浮层同时盖住货架提示和退出按钮，下方标题显示刚买的商品名。
                node = "ProduceShopStrengthenedText"
                receipt = context.run_recognition(node, argv.image, pipeline_override={
                    node: {"roi": [75, 842, 570, 60], "expected": [re.escape(pending["name"])]},
                })
                if receipt and receipt.hit:
                    return [480, 150, 1, 1]
            # 只关闭结果，不把被动强化当作付费服务，也不提前确认成交。
            if operation in {"buy", "strengthen", "delete"}:
                node = "ProduceShopStrengthenedText"
                override = {node: {"expected": ["を削除しました", "已[删刪]除"]}} if operation == "delete" else {}
                receipt = context.run_recognition(node, argv.image, pipeline_override=override)
                if receipt and receipt.hit:
                    return [480, 150, 1, 1]
            return None
        if argv.node_name == "ProduceShopByRule":
            choice = self.confirm_shop_step(context, argv.image, session)
            if context.tasker.stopping:
                return None
            if "shop_balance" not in session and capture.shop:
                session["shop_balance"] = capture.shop["points"]["value"]
                policy.health = read_produce_health(context, argv.image)
            if not choice and not session.get("shop_stop_reason"):
                choice = self.shop(session)
            if choice:
                session["shop_choice"] = choice
            elif policy.scenario == "HIF" and not session.get("shop_rule_active"):
                # 货架部分遮挡、价格未知或只剩低收益商品时，不能转去随机点折扣。
                session["shop_rule_active"] = True
                session["shop_stop_reason"] = "货架或余额未核实" if session.get("shop_balance") is None else "没有合适的可购商品或服务"
            elif not session.get("shop_rule_active"):
                reason = "货架或余额未读到" if session.get("shop_balance") is None else "没有命中规则的可购商品或服务"
                logger.info(f"商店－默认 · {reason}")
            debug_choice(capture, context, argv.image, argv.node_name, choice)
        else:
            policy.health = read_produce_health(context, argv.image)
            page = session.get("reward_page")
            if not page:
                return None
            choice = policy.choose(page["candidates"], "receive")
            if choice:
                name = choice.get("display_name") or choice.get("base_name") or policy.catalog.display_name(choice["catalog_id"])
                session["rule_reward"] = {"reason": choice["reason"], "item_name": name}
            elif not page.get("fallback_reason"):
                has_identity = any(candidate.get("catalog_id") or candidate.get("base_name") for candidate in page["candidates"])
                page["fallback_reason"] = "已识别候选未命中流派规则" if has_identity else "候选名称未确认"
            debug_choice(capture, context, argv.image, "receive", choice)
        if choice:
            x, y, w, h = choice["box"]
            return CustomRecognition.AnalyzeResult(box=[x + w // 2, y + h // 2, 1, 1], detail={"reason": choice["reason"]})
        return None

    @staticmethod
    def confirm_shop_step(context, image, session):
        pending = session.get("shop_pending")
        if not pending:
            return
        node = "ProduceRecognitionPoint"
        params = {"expected": r"^[0-9]+(?:,[0-9]{3})*$"}
        interval = (session["capture"].shop or {}).get("scope") == "hif_interval"
        if interval:
            params["roi"] = [320, 80, 130, 60]
        detail = context.run_recognition(node, image, pipeline_override={node: params})
        if context.tasker.stopping:
            return
        result = detail.best_result if detail and detail.hit else None
        actual = int(result.text.replace(",", "")) if result and result.score >= .8 else None
        expected = pending["balance"] - pending["price"]
        session.pop("shop_pending")
        target = pending.pop("edit_target", None)
        if actual == expected:
            session["shop_balance"] = actual
            policy = session["capture"].selection
            if pending["operation"] == "buy":
                # 已换出但未识别出牌名时，旧持牌下限不再可靠，按未知换出处理后再登记新牌。
                if target is not None:
                    policy.apply_edit("exchange", target.get("catalog_id"), target.get("base_name"))
                policy.acquired(pending["catalog_id"], pending.get("base_name"))
            elif target is not None:
                policy.apply_edit(pending["operation"], target["catalog_id"], target["base_name"])
        elif (actual == pending["balance"] and session.get("shop_drinks_full")
              and pending["operation"] == "buy" and pending["attempt"][1] >= (6 if interval else 4)):
            session["shop_balance"] = actual
        elif (actual == pending["balance"] and session.get("shop_drinks_full")
              and pending["operation"] == "strengthen" and not pending.get("retried_after_drink_full")
              and shop_exit_visible(context, image)):
            full = context.run_recognition("ProduceShoppingDrinkFull", image)
            if full and full.hit:
                logger.debug("商店 · 饮料栏已满，余额未变且仍在货架，补点强化入口")
                return {**pending, "retried_after_drink_full": True}
            session["shop_stop_reason"] = "成交余额未核实，结束购买"
        else:
            session["shop_stop_reason"] = "成交余额未核实，结束购买"

    @staticmethod
    def shop(session):
        capture = session["capture"]
        shop = capture.shop
        points = session.get("shop_balance")
        if not shop or points is None:
            return None
        used = session.get("shop_used", set())
        policy = capture.selection
        choices = []
        shelf = []
        for index, item in enumerate(shop["candidates"]):
            price = item["price"]["value"]
            if item["available"] is not True or price is None or not 0 < price <= points or ("buy", index) in used:
                continue
            identity = item["identity"] or {}
            if session.get("shop_drinks_full") and index >= (6 if shop.get("scope") == "hif_interval" else 4):
                continue
            shelf.append(identity)
            grade, reason = policy.evaluate_candidate(identity, "buy")
            if policy.scenario == "HIF" and identity.get("item_kind") == "skill_card":
                # 中场上排右两格还要交出一张牌，只有高收益目标才值得换。
                exchange = shop.get("scope") == "hif_interval" and index in (2, 3)
                if grade < (75 if exchange else 50):
                    continue
            if grade:
                name = identity.get("display_name") or identity["database_name"]
                choices.append({"operation": "buy", "attempt": ("buy", index), "catalog_id": identity["catalog_id"], "name": name,
                                "base_name": identity.get("base_name"), "balance": points, "grade": grade, "price": price,
                                "reason": "购买" + name + "，" + reason, "box": item["box"]})
        for service in shop["services"]:
            kind = service["operation"]
            if kind in used or not 0 < service["price"] <= points:
                continue
            cards = [candidate for candidate, _ in policy.holdings()]
            best = policy.choose(cards, kind, shop_estimate=True)
            if best:
                action = "强化" if kind == "strengthen" else "删除"
                choices.append({**service, "attempt": kind, "balance": points, "grade": best["grade"],
                                "reason": f"拟{action}，预估收益：{best['reason']}"})
        if not choices:
            capped = any(policy.at_copy_target(c.get("catalog_id"), c.get("base_name")) for c in shelf)
            if capped or (policy.build and shelf and all(c.get("catalog_id") in policy.rows for c in shelf)):
                # 首次进店也须拦住流水线的打折商品兜底，避免重新点击已排除的商品。
                session["shop_rule_active"] = True
                session["shop_stop_reason"] = "同名牌已达目标张数，无其他合适商品或服务" if capped else "已识别的商品与服务均无需购买"
        return max(choices, key=lambda c: (c["grade"], -c["price"]), default=None)


@AgentServer.custom_recognition("ProduceChooseIdolAuto")
class ProduceChooseIdolAuto(CustomRecognition):
    """
    自动识别当前偶像名称和歌曲
    """

    # 文本相似度阈值，低于该值视为识别失败
    SIMILARITY_THRESHOLD = 0.7

    def analyze(
        self,
        context: Context,
        argv: CustomRecognition.AnalyzeArg,
    ) -> Union[CustomRecognition.AnalyzeResult, Optional[RectType]]:
        idol_name = json.loads(argv.custom_recognition_param)["idol_name"]
        song_name = json.loads(argv.custom_recognition_param)["song_name"]
        recognized_name = ""
        recognized_song = ""

        scenario = context.get_node_data("ProduceChooseScenario") or {}
        hif_selection = scenario.get("attach", {}).get("hif_stage") == "预选拔"
        true_end_detail = context.run_recognition(
            "ProduceChooseIdolTrueEnd",
            argv.image,
            pipeline_override={
                "ProduceChooseIdolTrueEnd": {
                    "recognition": "OCR",
                    "expected": ["True", "End"],
                    "roi": [430, 60, 266, 48] if hif_selection else [430, 34, 266, 48],
                }
            },
        )
        if hif_selection:
            # 音符栏可能是另选的演出曲。预选按姓名上方的卡面标题核对，排除后面的服装名。
            offset = 22 if true_end_detail and true_end_detail.hit else 0
            idol_name_roi = [380, 132 + offset, 326, 56]
            song_name_roi = [280, 70 + offset, 435, 64]
        elif true_end_detail and true_end_detail.hit:
            logger.debug("识别到True End")
            idol_name_roi = [440, 128, 280, 64]
            song_name_roi = [380, 90, 320, 45]
        else:
            logger.debug("未识别到True End")
            idol_name_roi = [400, 98, 320, 64]
            song_name_roi = [340, 60, 380, 45]

        name_detail = context.run_recognition(
            "ProduceChooseIdolName",
            argv.image,
            pipeline_override={"ProduceChooseIdolName": {"recognition": "OCR", "roi": idol_name_roi}},
        )
        name_score = 0.0
        if name_detail and name_detail.hit:
            recognized_name = "".join([item.text for item in name_detail.all_results]).replace(" ", "")
            name_score = self.similarity_ratio(recognized_name, idol_name)
            logger.info(f"识别到偶像名称: {recognized_name}，相似度: {name_score:.2f}")

        song_detail = context.run_recognition(
            "ProduceChooseIdolSong",
            argv.image,
            pipeline_override={"ProduceChooseIdolSong": {"recognition": "OCR", "roi": song_name_roi}},
        )
        song_score = 0.0
        if song_detail and song_detail.hit:
            recognized_song = "".join(item.text for item in song_detail.all_results)
            if hif_selection:
                title = re.search(r"[\[【［]([^\]】］]+)", recognized_song)
                if title:
                    recognized_song = title.group(1)
            recognized_song = recognized_song.replace("[", "").replace("]", "")
            song_score = self.song_similarity_ratio(recognized_song, song_name)
            if song_score < self.SIMILARITY_THRESHOLD and (alias := translated_song_title(song_name)):
                if self.normalize_text(alias) == self.normalize_text(recognized_song):
                    song_score = 1.0
            logger.info(f"识别到歌曲名称: {recognized_song}，相似度: {song_score:.2f}")

        if name_score >= self.SIMILARITY_THRESHOLD and song_score >= self.SIMILARITY_THRESHOLD:
            return CustomRecognition.AnalyzeResult(box=[0, 0, 1, 1], detail={
                "detail": "识别偶像卡成功", "observed_idol": recognized_name, "observed_song": recognized_song,
                "configured_idol": idol_name, "configured_song": song_name,
                "idol_similarity": name_score, "song_similarity": song_score,
            })
        else:
            logger.debug(f"识别偶像卡失败，偶像相似度: {name_score:.2f}，歌曲相似度: {song_score:.2f}")
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "识别偶像卡失败"})

    @staticmethod
    def normalize_text(text: str) -> str:
        """
        归一化 OCR 文本，抹平特殊符号带来的差异

        OCR 对特殊符号识别不稳定，例如「36℃ U･B･U」常被识别成「36°C U・B・U」，
        直接比较相似度只有 0.63，会导致该偶像卡无法被识别。
        NFKC 会先把全角转半角、把 ℃ 拆成 °C、把 ･ 转成 ・，
        之后只保留字母、数字、假名与汉字，符号与空格一律忽略。
        """
        return "".join(ch for ch in unicodedata.normalize("NFKC", text) if ch.isalnum())

    @staticmethod
    def similarity_ratio(str1, str2):
        """返回0-1之间的相似度分数，1表示完全相同（比较前先归一化，忽略符号差异）"""
        return SequenceMatcher(
            None,
            ProduceChooseIdolAuto.normalize_text(str1),
            ProduceChooseIdolAuto.normalize_text(str2),
        ).ratio()

    @classmethod
    def song_similarity_ratio(cls, recognized_song: str, song_name: str) -> float:
        """歌曲名完整包含时忽略皮肤附加文案，否则沿用相似度比较。"""
        recognized = cls.normalize_text(recognized_song)
        configured = cls.normalize_text(song_name)
        if not recognized or not configured:
            return 0.0
        if configured in recognized:
            return 1.0
        return SequenceMatcher(None, recognized, configured).ratio()


@AgentServer.custom_recognition("ProduceShowStart")
class ProduceShowStart(CustomRecognition):
    """
    检测通过屏幕是否旋转判断演出开始
    """

    def analyze(
        self,
        context: Context,
        argv: CustomRecognition.AnalyzeArg,
    ) -> Union[CustomRecognition.AnalyzeResult, Optional[RectType]]:
        image = argv.image
        height, width = image.shape[0], image.shape[1]
        if height < width:
            return CustomRecognition.AnalyzeResult(box=[0, 0, 1, 1], detail={"detail": "屏幕旋转"})
        return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "屏幕未旋转"})


@AgentServer.custom_recognition("ProduceShowEnd")
class ProduceShowEnd(CustomRecognition):
    """
    检测通过屏幕是否旋转判断演出结束
    """

    def analyze(
        self,
        context: Context,
        argv: CustomRecognition.AnalyzeArg,
    ) -> Union[CustomRecognition.AnalyzeResult, Optional[RectType]]:
        image = argv.image
        height, width = image.shape[0], image.shape[1]
        if height > width:
            return CustomRecognition.AnalyzeResult(box=[0, 0, 1, 1], detail={"detail": "屏幕旋转"})
        return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "屏幕未旋转"})


@AgentServer.custom_recognition("ProduceCardsFlagAuto")
class ProduceCardsFlagAuto(CustomRecognition):
    """
    自动识别出牌场景
    """

    def analyze(
        self,
        context: Context,
        argv: CustomRecognition.AnalyzeArg,
    ) -> Union[CustomRecognition.AnalyzeResult, Optional[RectType]]:
        cards_reco_detail = context.run_recognition("ProduceRecognitionCards", argv.image)
        health_reco_detail = context.run_recognition("ProduceRecognitionHealthFlag", argv.image)
        in_battle = cards_reco_detail and cards_reco_detail.hit and health_reco_detail and health_reco_detail.hit
        # 同场断点可能停在空手阶段，交给控制器核验现场，入口不额外点击。
        resuming = health_reco_detail and health_reco_detail.hit and (session := SESSIONS.get(context)) and session["state"].get("onnx_exam")
        if resuming and not in_battle:
            ready = context.run_recognition("ProduceRecognitionSkipRound", argv.image)
            in_battle = ready and ready.hit
        if not resuming:
            context.run_action("Click_1")
        if in_battle:
            return CustomRecognition.AnalyzeResult(box=[0, 0, 1, 1], detail={"detail": "识别到出牌场景"})
        else:
            return CustomRecognition.AnalyzeResult(box=None, detail={"detail": "未识别到选择场景"})
