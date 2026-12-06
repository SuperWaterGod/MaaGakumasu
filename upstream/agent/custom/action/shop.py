import time

from utils import logger
from maa.context import Context
from maa.custom_action import CustomAction
from maa.agent.agent_server import AgentServer


@AgentServer.custom_action("ShoppingCoinGachaAuto")
class ShoppingCoinGachaAuto(CustomAction):
    """自动执行扭蛋商店的金币扭蛋购买。

    根据活动是否存在动态调整布局，遍历各扭蛋类别（活动/好友/感性/理性/非凡），
    通过 OCR 识别当前持有数量，数量 >= 10 时自动切换页面并执行购买。
    每页一次 OCR 识别全部扭蛋横幅目标，再按类型从中选择点击。
    """

    GACHA_TEXTS = {
        "activity": ["期限"],
        "friend": ["フレンドガシャ", "好友扭蛋"],
        "sense": ["センスガシャ", "感性扭蛋"],
        "logic": ["ロジックガシャ", "理性扭蛋"],
        "anomaly": ["アノマリーガシャ", "非凡扭蛋"],
    }

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        """执行金币扭蛋购买流程。

        流程：检测活动扭蛋 → 计算各扭蛋项的布局和 ROI → OCR 读取持有数量 → 按需翻页购买。

        Args:
            context: MAA 任务上下文，提供控制器、识别和任务执行能力。
            argv: 自定义动作运行参数。

        Returns:
            True 表示动作执行完毕（无论是否实际购买）。
        """
        image = context.tasker.controller.post_screencap().wait().get()
        reco_detail = context.run_recognition(
            "ShoppingCoinGachaCheckActivity",
            image,
            pipeline_override={
                "ShoppingCoinGachaCheckActivity": {
                    "recognition": "TemplateMatch",
                    "template": "shopping_gacha_anomaly_coin.png",
                    "roi": [296, 135, 62, 66],
                }
            },
        )
        if reco_detail and reco_detail.hit:
            logger.info("检测到活动扭蛋")
            has_activity = True
        else:
            has_activity = False

        BASE_X = 344
        BASE_Y = 26
        OFFSET_X = 202
        OFFSET_Y = 58
        WIDTH = 150
        HEIGHT = 44

        # 所有条目
        items = {
            "activity": ("活动", "ShoppingCoinGachaActivityGacha"),
            "friend": ("好友", "ShoppingCoinGachaFriendGacha"),
            "sense": ("感性", "ShoppingCoinGachaSenseGacha"),
            "logic": ("理性", "ShoppingCoinGachaLogicGacha"),
            "anomaly": ("非凡", "ShoppingCoinGachaAnomalyGacha"),
        }

        layout = (
            {
                # 无 activity 时（4 项）
                "friend": (0, 0),
                "sense": (0, 1),
                "logic": (1, 0),
                "anomaly": (1, 1),
            }
            if not has_activity
            else {
                # 有 activity 时（5 项）
                "activity": (0, 0),
                "friend": (0, 1),
                "sense": (1, 0),
                "logic": (1, 1),
                "anomaly": (2, 0),
            }
        )

        params = {}

        for key, (row, col) in layout.items():
            name, node_key = items[key]
            node_data = context.get_node_data(node_key) or {}
            roi = [
                BASE_X + OFFSET_X * col,
                BASE_Y + OFFSET_Y * row,
                WIDTH,
                HEIGHT,
            ]
            params[key] = {
                "name": name,
                "enabled": node_data.get("enabled", True),
                "roi": roi,
                "count": 0,
                "page": row + 1,
            }

        image = context.tasker.controller.post_screencap().wait().get()

        # 一次 OCR 读取整个数量面板，按数字框中心落入的格子归类到各扭蛋类型
        # 归类时同步记录、打印需抽类型并生成 remaining（勾选且数量 >= 10）
        reco_detail = context.run_recognition("ShoppingCoinGachaCount", image)
        remaining = {}
        if reco_detail and reco_detail.filtered_results:
            for result in reco_detail.filtered_results:
                box = result.box
                cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
                for key, (row, col) in layout.items():
                    if key in remaining:
                        continue
                    x0 = BASE_X + OFFSET_X * col
                    y0 = BASE_Y + OFFSET_Y * row
                    if x0 <= cx <= x0 + WIDTH and y0 <= cy <= y0 + HEIGHT:
                        count_str = "".join(filter(lambda c: c.isdigit(), (result.text or "").replace(",", "")))
                        info = params[key]
                        info["count"] = int(count_str) if count_str else 0
                        if info["enabled"] and info["count"] >= 10:
                            logger.info(f"{info['name']}硬币数量:{info['count']}")
                            remaining[key] = list(self.GACHA_TEXTS[key])
                        else:
                            logger.info(f"{info['name']}硬币数量不足10，跳过购买")
                        break

        max_page = max(info["page"] for info in params.values())
        page = 1
        while remaining and page <= max_page:
            if context.tasker.stopping:
                logger.error("任务中断")
                return True

            # 逐条结果与 remaining 比对，匹配到即购买并从 remaining 移除
            image = context.tasker.controller.post_screencap().wait().get()
            reco_detail = context.run_recognition("ShoppingCoinGachaBuy", image)
            if reco_detail and reco_detail.filtered_results:
                for result in reco_detail.filtered_results:
                    if context.tasker.stopping:
                        logger.error("任务中断")
                        return True
                    for key, texts in remaining.items():
                        if any(t in (result.text or "") for t in texts):
                            box = result.box
                            logger.info(f"开始购买 {params[key]['name']}扭蛋")
                            context.tasker.controller.post_click(box[0] + 330, box[1] + 120).wait()
                            context.run_task("ShoppingCoinGachaDecide")
                            time.sleep(0.8)
                            remaining.pop(key)
                            break

            if not remaining or page == max_page:
                break
            logger.debug(f"切换到第{page + 1}页")
            context.run_task("ShoppingNextPage")
            time.sleep(0.5)
            page += 1

        if remaining:
            logger.warning(f"以下扭蛋未完成购买: {[params[k]['name'] for k in remaining]}")

        logger.debug("结束扭蛋购买")
        return True


@AgentServer.custom_action("ShoppingDailyExchangeMoneyAuto")
class ShoppingDailyExchangeMoneyAuto(CustomAction):
    """自动执行每日金币商店的商品兑换。

    根据用户配置的启用状态遍历金币商品列表（推荐物品、各色碎片、笔记、券等），
    通过模板匹配在商店页面中定位目标商品，检测并点击加号按钮后执行购买。
    支持多页浏览，最多翻页 2 次。
    """

    # 商品显示名，与任务配置中的名称保持一致，仅用于日志
    ITEM_NAMES = {
        "recommend": "推荐物品",
        "sense_blue": "感性笔记(声乐)",
        "sense_red": "感性笔记(舞蹈)",
        "sense_yellow": "感性笔记(形象)",
        "logic_blue": "理性笔记(声乐)",
        "logic_red": "理性笔记(舞蹈)",
        "logic_yellow": "理性笔记(形象)",
        "anomaly_blue": "非凡笔记(声乐)",
        "anomaly_red": "非凡笔记(舞蹈)",
        "anomaly_yellow": "非凡笔记(形象)",
        "lesson_note": "课程笔记",
        "veteran_note": "资深笔记",
        "support_point": "支援强化Pt",
        "challenge_ticket": "再挑战卷",
        "record_key": "记录钥匙",
        "hanami_ume_shards": "[The rolling Riceball]花海佑芽",
        "katuragi_ririya_shards": "[白线]葛城莉莉亚",
        "sasazawa_hiro_shards": "[光景]篠泽广",
        "sion_sumika_shards": "[Tame-Lie-One-Step]紫云清夏",
        "tukimura_temari_shards": "[Luna say maybe]月村手毬",
        "huzita_kotone_shards": "[世界一可愛い私]藤田琴音",
        "kuramoto_tina_shards": "[Wonder Scale]仓本千柰",
        "hanami_saki_shards": "[Fighting My Way]花海咲季",
        "arimura_mao_shards": "[Fluorite]有村麻央",
        "himezaki_rinami_shards": "[clumsy trick]姬崎莉波",
        "misuzu_hataya_shards": "[ツキノカメ]秦谷美鈴",
        "sena_juo_shards": "[小さな野望]十王星南",
    }

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        """执行金币商店每日兑换流程。

        流程：读取各商品启用状态 → 构建购买清单 → 遍历页面匹配商品 →
        点击商品 → 检测加号按钮 → 确认购买。

        Args:
            context: MAA 任务上下文，提供控制器、识别和任务执行能力。
            argv: 自定义动作运行参数。

        Returns:
            True 表示动作执行完毕（无论是否实际购买）。
        """
        params = {
            "recommend": context.get_node_data("ShoppingDailyExchangeItemsRecommend").get("enabled", True),
            "sense_blue": context.get_node_data("ShoppingDailyExchangeItemsSenseBlue").get("enabled", False),
            "sense_red": context.get_node_data("ShoppingDailyExchangeItemsSenseRed").get("enabled", False),
            "sense_yellow": context.get_node_data("ShoppingDailyExchangeItemsSenseYellow").get("enabled", False),
            "logic_blue": context.get_node_data("ShoppingDailyExchangeItemsLogicBlue").get("enabled", False),
            "logic_red": context.get_node_data("ShoppingDailyExchangeItemsLogicRed").get("enabled", False),
            "logic_yellow": context.get_node_data("ShoppingDailyExchangeItemsLogicYellow").get("enabled", False),
            "anomaly_blue": context.get_node_data("ShoppingDailyExchangeItemsAnomalyBlue").get("enabled", False),
            "anomaly_red": context.get_node_data("ShoppingDailyExchangeItemsAnomalyRed").get("enabled", False),
            "anomaly_yellow": context.get_node_data("ShoppingDailyExchangeItemsAnomalyYellow").get("enabled", False),
            "lesson_note": context.get_node_data("ShoppingDailyExchangeItemsLessonNote").get("enabled", False),
            "veteran_note": context.get_node_data("ShoppingDailyExchangeItemsVeteranNote").get("enabled", False),
            "support_point": context.get_node_data("ShoppingDailyExchangeItemsSupportPoint").get("enabled", True),
            "challenge_ticket": context.get_node_data("ShoppingDailyExchangeItemsChallengeTicket").get("enabled", False),
            "record_key": context.get_node_data("ShoppingDailyExchangeItemsRecordKey").get("enabled", False),
            "hanami_ume_shards": context.get_node_data("ShoppingDailyExchangeItemsHanamiUme").get("enabled", False),
            "katuragi_ririya_shards": context.get_node_data("ShoppingDailyExchangeItemsKaturagiRiriya").get("enabled", False),
            "sasazawa_hiro_shards": context.get_node_data("ShoppingDailyExchangeItemsSasazawaHiro").get("enabled", False),
            "sion_sumika_shards": context.get_node_data("ShoppingDailyExchangeItemsSionSumika").get("enabled", False),
            "tukimura_temari_shards": context.get_node_data("ShoppingDailyExchangeItemsTukimuraTemari").get("enabled", False),
            "huzita_kotone_shards": context.get_node_data("ShoppingDailyExchangeItemsHuzitaKotone").get("enabled", False),
            "kuramoto_tina_shards": context.get_node_data("ShoppingDailyExchangeItemsKuramotoTina").get("enabled", False),
            "hanami_saki_shards": context.get_node_data("ShoppingDailyExchangeItemsHanamiSaki").get("enabled", False),
            "arimura_mao_shards": context.get_node_data("ShoppingDailyExchangeItemsArimuraMao").get("enabled", False),
            "himezaki_rinami_shards": context.get_node_data("ShoppingDailyExchangeItemsHimezakiRinami").get("enabled", False),
            "misuzu_hataya_shards": context.get_node_data("ShoppingDailyExchangeItemsMisuzuHataya").get("enabled", False),
            "sena_juo_shards": context.get_node_data("ShoppingDailyExchangeItemsSenaJuo").get("enabled", False),
        }

        wishlist = []
        for key, value in params.items():
            if value:
                wishlist.append((key, value))
        if not wishlist:
            logger.info("没有选择任何金币物品，跳过购买")
            return True
        logger.debug("购买金币物品")
        found = set()
        max_page = 2
        for i in range(max_page):
            logger.debug(f"第{i + 1}页")
            time.sleep(2)
            image = context.tasker.controller.post_screencap().wait().get()
            for key, value in wishlist:
                name = self.ITEM_NAMES.get(key, key)
                if key == "recommend":
                    reco_override = {
                        "recognition": "OCR",
                        "expected": ["おすすめ", "推荐"],
                        "replace": [["薦", "荐"]],
                        "roi": [30, 300, 660, 698],
                    }
                else:
                    reco_override = {
                        "recognition": "TemplateMatch",
                        "template": f"items/{key}.png",
                        "roi": [30, 300, 660, 698],
                        "threshold": 0.93,
                    }

                reco_detail = context.run_recognition(
                    "ShoppingDailyExchangeMoneyRecognition",
                    image,
                    pipeline_override={"ShoppingDailyExchangeMoneyRecognition": reco_override},
                )

                if context.tasker.stopping:
                    logger.error("任务中断")
                    return True

                if reco_detail and reco_detail.hit:
                    logger.info(f"购买{name}")
                    found.add(key)
                    for result in reco_detail.filtered_results:
                        box = result.box
                        if key == "recommend":
                            context.tasker.controller.post_click(box[0] + box[2] // 2, box[1] + box[3] + 40).wait()
                        else:
                            context.tasker.controller.post_click(box[0] + 70, box[1] + 70).wait()
                        time.sleep(0.5)

                        image_plus = context.tasker.controller.post_screencap().wait().get()
                        reco_detail = context.run_recognition("ShoppingPlus", image_plus)
                        if reco_detail and reco_detail.hit:
                            box = reco_detail.best_result.box
                            context.tasker.controller.post_click(box[0], box[1]).wait()
                        context.run_task("ShoppingDailyExchangeBuy")
                        time.sleep(0.8)

                    time.sleep(0.5)
                else:
                    # 该页未找到该物品，静默跳过，待所有页遍历完再汇总
                    pass
            if i + 1 == max_page:
                break
            context.run_task("ShoppingNextPage")

        # 商品列表每日变化，未出现的商品只汇总一行，避免逐条刷屏
        missing = [self.ITEM_NAMES.get(key, key) for key, _ in wishlist if key not in found]
        if missing:
            logger.debug(f"本次未找到{len(missing)}件物品: {missing}")

        logger.debug("结束购买")
        return True


@AgentServer.custom_action("ShoppingDailyExchangeAPAuto")
class ShoppingDailyExchangeAPAuto(CustomAction):
    """自动执行每日 AP 商店的体力物品兑换。

    根据用户配置的启用状态遍历 AP 商品列表（支援点增量、笔记增量、挑战券、回忆券），
    通过模板匹配在商店页面中定位目标商品，检测并点击加号按钮后执行购买。
    """

    # 商品显示名，与任务配置中的名称保持一致，仅用于日志
    ITEM_NAMES = {
        "support_point_increased": "支援强化Pt提升",
        "note_increased": "笔记数量提升",
        "challenge_ticket": "再挑战卷",
        "memory_ticket": "回忆生成卷",
    }

    def run(
        self,
        context: Context,
        argv: CustomAction.RunArg,
    ) -> bool:
        """执行 AP 商店每日兑换流程。

        流程：读取各商品启用状态 → 构建购买清单 → 截图匹配商品 →
        点击商品 → 检测加号按钮 → 确认购买。

        Args:
            context: MAA 任务上下文，提供控制器、识别和任务执行能力。
            argv: 自定义动作运行参数。

        Returns:
            True 表示动作执行完毕（无论是否实际购买）。
        """
        params = {
            "support_point_increased": context.get_node_data("ShoppingDailyExchangeAPSupportPointIncreased").get("enabled", False),
            "note_increased": context.get_node_data("ShoppingDailyExchangeAPNoteIncreased").get("enabled", False),
            "challenge_ticket": context.get_node_data("ShoppingDailyExchangeAPChallengeTicket").get("enabled", False),
            "memory_ticket": context.get_node_data("ShoppingDailyExchangeAPMemoryTicket").get("enabled", False),
        }

        wishlist = []
        for key, value in params.items():
            if value:
                wishlist.append((key, value))
        if not wishlist:
            logger.info("没有选择任何AP物品，跳过购买")
            return True
        logger.debug("购买AP物品")
        items_image = context.tasker.controller.post_screencap().wait().get()
        for key, value in wishlist:
            name = self.ITEM_NAMES.get(key, key)
            file_name = f"items/{key}.png"
            reco_detail = context.run_recognition(
                "ShoppingDailyExchangeAPRecognition",
                items_image,
                pipeline_override={
                    "ShoppingDailyExchangeAPRecognition": {
                        "recognition": "TemplateMatch",
                        "template": file_name,
                        "roi": [27, 311, 669, 230],
                        "threshold": 0.93,
                    }
                },
            )

            if context.tasker.stopping:
                logger.error("任务中断")
                return True

            if reco_detail and reco_detail.hit:
                logger.info(f"购买{name}")
                box = reco_detail.best_result.box
                context.tasker.controller.post_click(box[0] + 80, box[1] + 80).wait()
                time.sleep(0.8)
                image = context.tasker.controller.post_screencap().wait().get()
                reco_detail = context.run_recognition("ShoppingPlus", image)
                if reco_detail and reco_detail.hit:
                    box = reco_detail.best_result.box
                    context.tasker.controller.post_click(box[0], box[1]).wait()
                context.run_task("ShoppingDailyExchangeBuy")
                time.sleep(0.5)
                # 购买成功
            else:
                # 未找到该物品
                pass

        logger.debug("结束购买")
        return True
