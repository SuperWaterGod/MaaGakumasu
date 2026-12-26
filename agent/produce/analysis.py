"""对已采集的对局和路线画面执行内存图像 OCR 与分析，不发送游戏输入。"""

import os
import re
import sys
import json
import math
import time
import hashlib
import argparse
from pathlib import Path
from datetime import datetime, timezone
from importlib.metadata import version

# 内置 Python 不自动加入脚本目录，在入口设置离线命令行工具的导入路径。
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from produce.icons import BattleDrinkReader, support_flash_view, support_title_layers, support_upgrade_marker
from produce.state import (
    STANCE_NAMES,
    STATE_FIELDS,
    ANOMALY_FIELDS,
    PRODUCE_FRAME_SIZE,
    BattleStateReader,
    scale_box,
    lesson_turns,
    number_field,
    enlarged_number,
    normalized_image,
)
from utils.image_io import read_image
from produce.catalog import SkillCardCatalog, clean, normalize_name, unique_card_prefix
from produce.console import RewardConsole, OperationConsole, SettlementConsole, state_lines, hand_summary
from produce.rewards import RewardReader
from produce.reporting import read_json
from produce.settlement import FIELDS, PARAMETER_ICONS, FinalExamTracker, settlement_observation


def labeled_value(tokens, labels, pattern):
    values = []
    evidence = []
    for token in tokens:
        if token.get("confidence", 0) < 0.8:
            continue
        text = clean(token["text"])
        label = re.search(labels, text, re.IGNORECASE)
        if not label:
            continue
        tail = text[label.end():].strip(" ：:")
        value = re.fullmatch(pattern, tail)
        if value:
            values.append(value.group())
            evidence.append(token)
            continue
        # 独立数值须与标签位于同一行，且在标签右侧。
        x, y, w, h = token["box"]
        nearby = [
            other
            for other in tokens
            if other is not token
               and other.get("confidence", 0) >= 0.8
               and x + w <= other["box"][0] <= x + w + 150
               and abs(other["box"][1] - y) <= max(10, h // 2)
               and re.fullmatch(pattern, clean(other["text"]))
        ]
        if len(nearby) == 1:
            values.append(clean(nearby[0]["text"]))
            evidence.extend([token, nearby[0]])
    unique = {int(value.replace(",", "")) if re.fullmatch(r"[0-9][0-9,]*", value) else value for value in values}
    return {
        "value": next(iter(unique)) if len(unique) == 1 else None,
        "evidence": evidence,
        "status": "read" if len(unique) == 1 else "unknown",
    }


def route_observation(tokens, catalog, event):
    candidates = []
    identity_tokens = [] if event.get("operation") in {"shop", "strengthen", "delete_copy_exchange", "move_cards"} else tokens
    for index, token in enumerate(identity_tokens):
        identity = catalog.match(token["text"], token.get("confidence", 0))
        # 路线描述也可能包含效果文本，只接受完整匹配的库名称。
        if identity["status"] == "unknown" or identity.get("match_method") != "exact":
            continue
        candidates.append(
            {
                "candidate_id": f"ocr_{index}",
                "name_box": token["box"],
                "identity": identity,
                "cost": {"value": None, "unit": None, "evidence": [], "status": "unknown"},
                "available": None,
                "ocr": token,
            }
        )
    price_tokens = []
    for token in tokens:
        match = re.fullmatch(r"(?:必要|消費|花费|价格|費用)?\s*([0-9][0-9,]*)\s*(?:P\s*ポイント|ポイント|Pt|PT|点)", clean(token["text"]))
        if match and token.get("confidence", 0) >= 0.8:
            price_tokens.append({"value": int(match[1].replace(",", "")), "unit": "produce_points", "evidence": [token]})
    # 只关联与唯一卡名处于同一行的明确价格。
    # 裸数字和商店余额保留为原始 OCR 证据。
    if event.get("operation", "").startswith("shop"):
        for card in candidates:
            cx, cy, cw, ch = card["name_box"]
            owned_prices = [
                price
                for price in price_tokens
                if abs(price["evidence"][0]["box"][1] - cy) <= max(price["evidence"][0]["box"][3], ch)
                   and 0 <= price["evidence"][0]["box"][0] - (cx + cw) <= 180
            ]
            if len(owned_prices) == 1:
                price = owned_prices[0]
                owners = [
                    other
                    for other in candidates
                    if abs(other["name_box"][1] - price["evidence"][0]["box"][1]) <= max(ch, other["name_box"][3])
                       and 0 <= price["evidence"][0]["box"][0] - (other["name_box"][0] + other["name_box"][2]) <= 180
                ]
                if len(owners) == 1:
                    card["cost"] = {**price, "status": "explicit_same_row"}
            elif len(owned_prices) > 1:
                card["cost"]["status"] = "conflicting_prices"
                card["cost"]["evidence"] = [token for price in owned_prices for token in price["evidence"]]
    return {
        "schema_version": 1,
        "operation": event.get("operation"),
        "node": event.get("node"),
        "candidates": candidates,
        "candidates_complete": False,
        "candidate_scope": "exact_catalog_names_visible_in_ocr; other_items_in_raw_ocr",
        "explicit_prices": price_tokens,
        "actual_cost": None,
        "levels": {
            "idol_level": labeled_value(tokens, r"(?:親愛度|好感度|偶像等级)", r"[0-9]+"),
            "player_level": labeled_value(tokens, r"(?:PLv\.?|Pレベル|玩家等级)", r"[0-9]+"),
        }
        if event["kind"] == "preparation_observation"
        else None,
        "deck_observation": {
            "cards": [card["identity"] for card in candidates],
            "complete": False,
            "scope": "visible_names; route_candidates_are_not_owned_cards",
        },
        "settlement": None,
        "raw_ocr": tokens,
        "game_action_confirmed": None,
    }


def selection_evidence(observation, action):
    point = action.get("actual_point")
    if not point:
        return {"candidate_id": None, "status": "unknown", "actual_point": None}
    x, y = point
    # 点击下方的牌名只表示几何位置对应，不确认库存变化。
    candidates = []
    for card in observation.get("candidates", []):
        left, top, width, height = card["name_box"]
        if left - 40 <= x <= left + width + 40 and top - 240 <= y <= top + height:
            candidates.append(card)
    return {
        "candidate_id": candidates[0]["candidate_id"] if len(candidates) == 1 else None,
        "status": "geometry_only" if len(candidates) == 1 else "unknown",
        "actual_point": point,
        "actual_box": action.get("actual_box"),
        "framework_action_succeeded": action.get("framework_action_succeeded"),
        "game_action_confirmed": None,
    }


def shop_observation(image, icons, read_text, *, interval=False, drink_reader=None):
    """读取入口可见商品及独立价格区域；不点击、不滚动，也不推断特别强化。"""
    from produce.icons import GRAY_BRIGHTNESS, gray

    def number(tokens):
        evidence = [token for token in tokens if token.get("confidence", 0) >= .8
                    and re.fullmatch(r"[0-9]+(?:,[0-9]{3})*(?:\s*(?:Pt|PT|点|ポイント))?", clean(token["text"]))]
        values = {int(re.match(r"[0-9,]+", clean(token["text"]))[0].replace(",", "")) for token in evidence}
        return {"value": next(iter(values)) if len(values) == 1 else None,
                "status": "read" if len(values) == 1 else "unknown", "evidence": evidence}

    points = number(read_text(image, [320, 80, 130, 60] if interval else [320, 100, 130, 54]))
    # 商店固定四列两行；按格子匹配本体，避免卡面纹理和饮料内框产生重复候选。
    boxes = [[x, y, 126, 126] for y in (481, 668) for x in (66, 220, 374, 529)]
    if interval:
        # 中场上排右侧为变换商品，下排前两格仍为技能卡。
        boxes = [[x, y, 126, 126] for y in (499, 694) for x in (54, 214, 374, 534)]
    candidates = []
    for index, box in enumerate(boxes):
        x, y, width, height = box
        badge_tokens = read_text(image, [x + 24, y + 112, 104, 23])
        sale = any(re.search(r"SALE", token["text"], re.I) and token.get("confidence", 0) >= .8 for token in badge_tokens)
        # P 图标不属于数字；折扣商品只读右侧现价，避免将划线原价与现价拼接成大整数。
        tokens = read_text(image, [x + (68 if sale else 24), y + 132, 60 if sale else 104, 35])
        kind = "skill_card" if index < (6 if interval else 4) else "drink"
        identity = icons.lookup(image, box, kind, allow_unverified_variant=True) if icons else None
        price = number(tokens)
        disabled = gray(image[y:y + height, x:x + width]).mean() < GRAY_BRIGHTNESS
        # 「交換済」出现在商品图标中间，价格和折扣区读不到它。
        sold_tokens = read_text(image, [x + 6, y + 48, width - 12, 62]) if not (identity or {}).get("catalog_id") else []
        sold = any(re.search(r"SOLD\s*OUT|売り切れ|售罄|已购买|已兑换|購入済|交換済", token["text"], re.I)
                   for token in tokens + badge_tokens + sold_tokens)
        if kind == "drink" and not identity and not sold and not disabled and icons and drink_reader:
            identity = drink_reader.read_juice_label(image[y:y + height, x:x + width])
        available = (False if disabled or sold else
                     points["value"] >= price["value"] if points["value"] is not None and price["value"] is not None else None)
        if identity is None and available is True:
            available = None
        candidates.append({"box": box, "identity": identity, "price": price, "sale": sale, "available": available,
                           "unavailable_reason": "sold_out" if sold else "disabled" if disabled else
                           "insufficient_points" if available is False else None})
    if interval:
        return {"points": points, "candidates": candidates, "services": [], "scope": "hif_interval", "candidates_complete": False}
    services = []
    for kind, x, words in (("strengthen", 48, ("強化", "强化")), ("delete", 365, ("削除", "删除", "刪除"))):
        # 只读普通服务按钮。灰色按钮即使保留文字和价格也不能使用。
        area = image[930:998, x:x + 304]
        if not (area.max(axis=2).astype(int) - area.min(axis=2) > 50).mean() > .2:
            continue
        label = read_text(image, [x + 28, 927, 134, 65])
        price = number(read_text(image, [x + 186, 937, 98, 51]))
        if any(any(word in token["text"] for word in words) for token in label) and price["value"] is not None:
            services.append({"operation": kind, "price": price["value"], "box": [x + 45, 949, 110, 32]})
    return {"points": points, "candidates": candidates, "services": services, "scope": "visible_goods_excluding_special_strengthen",
            "candidates_complete": False}


class BattleReadAhead:
    """手牌与 Buff 稳定后读取一次，推荐出现时直接交付整份结果。"""

    def __init__(self, vision):
        self.vision = vision
        self.clear()

    def clear(self):
        self.previous = None
        self.result = None
        self.event_id = None
        self.attempted = False
        self.regions = None

    @staticmethod
    def unchanged(before, after, roi):
        import numpy as np

        x, y, w, h = map(int, roi)
        if w < 2 or h < 2 or x < 0 or y < 0 or x + w > after.shape[1] or y + h > after.shape[0]:
            return False
        old = before[y:y + h, x:x + w].astype(np.float32).mean(axis=2)
        current = after[y:y + h, x:x + w].astype(np.float32).mean(axis=2)
        left, right = old - old.mean(), current - current.mean()
        norm = math.sqrt(float(np.sum(left * left)) * float(np.sum(right * right)))
        if norm == 0:
            return bool(np.max(np.abs(old - current)) <= 8)
        # 开始识别前按字形结构判断稳定，允许透明底色随人物动画变化。
        return bool(float(np.sum(left * right)) / norm >= .99)

    @staticmethod
    def hand(candidates):
        return sorted((item for item in candidates if item.get("in_hand_region")), key=lambda item: item["box"][0])

    @classmethod
    def same_slots(cls, before, after):
        old, current = cls.hand(before), cls.hand(after)
        return bool(old and len(old) == len(current) and all(
            abs(a["box"][axis] + a["box"][axis + 2] / 2 - b["box"][axis] - b["box"][axis + 2] / 2) <= 6
            for a, b in zip(old, current) for axis in (0, 1)
        ))

    def take(self, candidates, image):
        """沿卡槽顺序更新推荐标记和点击框，直接使用已读取的牌名与状态。"""
        started = time.perf_counter()
        result = self.result
        self.result = None
        prepared_cards = sorted(result["cards"], key=lambda item: item["box"][0])
        result["cards"] = [{**card, **current} for card, current in zip(prepared_cards, self.hand(candidates))]
        # 喝药后的瓶位可能前移，即使手牌框相同，也使用交付帧的瓶位。
        self.vision.read_drinks(result, normalized_image(image), image.shape[1::-1])
        result["read_ahead"] = {"event_id": self.event_id, "source_frame_sha256": result.get("source_frame_sha256"),
                                "handoff_seconds": time.perf_counter() - started}
        return result

    def prepare(self, image, catalog, candidates):
        if self.attempted:
            return None
        reader = getattr(self.vision, "state_reader", None)
        if reader is None:
            return None
        if not self.hand(candidates):
            self.previous = None
            self.regions = None
            return None
        try:
            array = normalized_image(image)
        except ValueError:
            return None
        regions = []
        source_size = image.shape[1::-1]
        for item in self.hand(candidates):
            x, y, w, h = scale_box(item["box"], source_size, PRODUCE_FRAME_SIZE)
            # 牌名在底部；卡面上方的预测分数属于游戏计算动画。
            top = y + int(h * .86)
            regions.append([x + 4, top, w - 8, y + h - top - 4])
        previous = self.previous
        now = time.monotonic()
        stable_hand = (previous is not None and self.same_slots(previous[1], candidates)
                       and all(self.unchanged(previous[0], array, roi) for roi in regions))
        if not stable_hand:
            self.previous = (array.copy(), candidates, now)
            self.regions = None
            return None
        if now - previous[2] < .3:
            return None
        # 每个输入窗口只定位一次观察区域，后续轮询只比较内存像素。
        if self.regions is None:
            self.regions = []
            reader.layout = self.vision._battle_layout or "lesson"
            for kind in ("buff", "stance", "stance_preview"):
                for group in reader._matches(array, kind, []):
                    hit = group[0]
                    entry, box = hit["definition"], hit["box"]
                    if hit["score"] < entry["threshold"]:
                        continue
                    for name in ("reading", "charge_reading", "duration_reading"):
                        spec = entry.get(name)
                        if spec:
                            dx, dy, w, h = spec["roi_offset"]
                            self.regions.append([box[0] + dx, box[1] + dy, w, h])
        if not all(self.unchanged(previous[0], array, roi) for roi in self.regions):
            self.previous = (array.copy(), candidates, now)
            return None
        self.attempted = True
        started = time.monotonic()
        started_at_ns = time.time_ns()
        before_ocr = self.vision.ocr_requests
        self.result = self.vision.analyze(image, catalog, candidates)
        self.previous = None
        return {"seconds": time.monotonic() - started, "ocr_requests": self.vision.ocr_requests - before_ocr,
                "read_started_at_ns": started_at_ns, "read_finished_at_ns": time.time_ns()}


class OfflineVision:
    def __init__(self, resource_path, context=None):
        self.context = context
        self._battle_id = None
        self._battle_layout = None
        self.read_ahead = BattleReadAhead(self)
        self.drink_reader = None
        self.hand_icons = None
        self.ocr_requests = 0
        self._template_frame = None
        self._template_results = {}
        if context is not None:
            self._ocr_cache = {}
            return
        import numpy as np
        from maa.define import LoggingLevelEnum
        from maa.tasker import Tasker
        from maa.resource import Resource
        from maa.controller import CustomController

        # 独立 OCR 进程不初始化 Toolkit 的落盘日志，也不自动保存识别绘图。
        Tasker.set_log_dir("")
        Tasker.set_stdout_level(LoggingLevelEnum.Error)
        Tasker.set_save_draw(False)
        Tasker.set_save_on_error(False)
        self.resource = Resource()
        if not self.resource.post_bundle(resource_path).wait().status.succeeded:
            raise RuntimeError("Cannot load analysis resource")
        # 使用内存控制器提供图像，所有游戏输入回调均拒绝执行。
        methods = {
            name: (lambda self, *args: False)
            for name in dir(CustomController)
            if getattr(getattr(CustomController, name), "__isabstractmethod__", False)
        }
        methods.update(
            connect=lambda self: True,
            request_uuid=lambda self: "capture-offline-analysis",
            screencap=lambda self: np.zeros((1280, 720, 3), dtype=np.uint8),
        )
        self.controller = type("InputFreeController", (CustomController,), methods)()
        if not self.controller.post_connection().wait().status.succeeded:
            raise RuntimeError("Cannot initialize offline image provider")
        self.tasker = Tasker()
        if not self.tasker.bind(self.resource, self.controller):
            raise RuntimeError("Cannot bind offline recognizer")
        self._ocr_cache = {}

    def recognize(self, kind, param, image):
        if self.context is not None:
            context = self.context() if callable(self.context) else self.context
            if context is None:
                raise RuntimeError("当前记录缺少有效识别 Context")
            detail = context.run_recognition_direct(kind, param, image)
            return detail.all_results if detail else []
        job = self.tasker.post_recognition(kind, param, image).wait()
        if not job.status.succeeded:
            raise RuntimeError(f"Recognition job failed: {kind}")
        detail = job.get()
        if not detail or not detail.nodes or not detail.nodes[0].recognition:
            raise RuntimeError(f"No recognition detail: {kind}")
        return detail.nodes[0].recognition.all_results

    def _read_title(self, array, roi):
        from maa.pipeline import JOCR, JRecognitionType

        left, top, width, height = roi
        crop_hash = (width, height, hashlib.sha256(array[top: top + height, left: left + width].tobytes()).hexdigest())
        if crop_hash not in self._ocr_cache:
            results = self.recognize(JRecognitionType.OCR, JOCR(roi=roi), array)
            self.ocr_requests += 1
            self._ocr_cache[crop_hash] = [
                {"text": item.text, "confidence": item.score, "box": [item.box[0] - left, item.box[1] - top, item.box[2], item.box[3]]}
                for item in results
            ]
            if len(self._ocr_cache) > 2048:
                self._ocr_cache.pop(next(iter(self._ocr_cache)))
        raw = [{**item, "box": [item["box"][0] + left, item["box"][1] + top, *item["box"][2:]]} for item in self._ocr_cache[crop_hash]]
        return raw

    def match_buff_templates(self, array, definition):
        from maa.pipeline import JTemplateMatch, JRecognitionType

        # 稳定区域定位与正式读取使用同一帧时，直接复用完全相同的模板查询。
        if array is not self._template_frame:
            self._template_frame = array
            self._template_results.clear()
        key = (definition["template"], tuple(definition["roi"]), definition["threshold"], definition["method"])
        if key in self._template_results:
            return self._template_results[key]
        items = self.recognize(
            JRecognitionType.TemplateMatch,
            JTemplateMatch(
                template=[definition["template"]],
                roi=definition["roi"],
                threshold=[definition["threshold"]],
                method=definition["method"],
                green_mask=True,
            ),
            array,
        )
        result = [{"score": item.score, "box": list(item.box)} for item in items if math.isfinite(item.score)]
        self._template_results[key] = result
        return result

    def set_battle(self, battle_id):
        """布局只在有明确边界的单场战斗内复用，切换场次或退出时失效。"""
        if self._battle_id != battle_id:
            self._battle_id = battle_id
            self._battle_layout = None
            self.read_ahead.clear()

    def read_drinks(self, result, array, source_size):
        """未能观察时返回未知，瓶位读取失败不影响同帧的手牌与状态。"""
        result["drinks"] = None
        result.pop("empty_drink_slots", None)
        result.pop("drinks_error", None)
        if self.drink_reader is None:
            return
        try:
            drinks = self.drink_reader.read(array, source_size)
            if drinks or result.get("battle_state", {}).get("hud_present"):
                result["drinks"] = drinks
        except Exception as exc:
            result["drinks_error"] = str(exc)

    def verify_battle_target(self, image, state, target, before):
        """核对回合与目标。手牌只比较可见标题字形，不再识别牌名。"""
        array = normalized_image(image)
        turns = state["fields"]["turns_remaining"]
        roi = turns["roi"]
        tokens = self._read_title(array, roi)
        current = lesson_turns(tokens, roi) if state["layout"] == "lesson" else number_field(tokens, roi, maximum=99)
        if state["layout"] == "exam" and current["value"] is None:
            current = enlarged_number(array, [32, 69, 60, 46], self._read_title, maximum=99)
        if current["value"] != turns["value"]:
            return False
        if target is None:
            return True
        if "slot" in target:
            bottles = self.drink_reader.read(array, image.shape[1::-1])
            return any(b["slot"] == target["slot"] and (b.get("identity") or {}).get("catalog_id") == target["identity"]["catalog_id"]
                       for b in bottles)
        if before is None:
            return False
        x, y, w, h = target["title_roi"]
        # 沿用提前识别的标题内区，避开卡框和预测分数动画。
        return BattleReadAhead.unchanged(normalized_image(before), array, [x + 4, y + int(h * .3), w - 8, h - int(h * .3) - 4])

    def analyze(self, image, catalog, candidates=None, *, stability_only=False):
        from maa.pipeline import JRecognitionType, JNeuralNetworkDetect

        array = normalized_image(image)
        source_size = image.shape[1::-1]
        if candidates is None:
            detections = self.recognize(
                JRecognitionType.NeuralNetworkDetect,
                JNeuralNetworkDetect(model="cards.onnx", labels=["cards", "suggestions", "useless"], expected=[0, 1, 2]),
                array,
            )
            candidates = [
                {
                    "candidate_id": f"detection_{i}",
                    "box": scale_box(item.box, PRODUCE_FRAME_SIZE, source_size),
                    "label": item.label,
                    "detector_confidence": item.score,
                    "in_hand_region": 840 <= item.box[1] <= 1000,
                    "available": item.label in ("cards", "suggestions") and 840 <= item.box[1] <= 1000,
                }
                for i, item in enumerate(detections)
            ]
        hand = [(candidate, scale_box(candidate["box"], source_size, PRODUCE_FRAME_SIZE))
                for candidate in candidates if candidate.get("in_hand_region")]
        cards = []
        for candidate, (x, y, width, height) in hand:
            # 日志与操作保留原坐标，OCR 按归一化画面裁切。
            left, top = max(0, x), max(0, y + int(height * 0.80))
            right, bottom = min(720, x + width), min(1280, y + height)
            if right <= left or bottom <= top:
                continue
            visible_right = right
            for _, (nx, ny, nw, nh) in hand:
                if nx >= x + width * 0.25 and nw >= width * 0.65 and ny <= (top + bottom) / 2 <= ny + nh:
                    visible_right = min(visible_right, int(nx))
            if self.hand_icons is None:
                # 每张手牌只读一次可见标题，遮挡部分不借用相邻卡的文字。
                overlap = visible_right < right
                roi = [left, top, visible_right - left, bottom - top]
                texts = self._read_title(array, roi)
                title = max(texts, key=lambda item: len(normalize_name(item["text"])), default=None)
                identity = catalog.match(title["text"], title["confidence"], allow_overlap=overlap, hand_title=True) if title else catalog.match("")
                cards.append(
                    {
                        **candidate,
                        "title_roi": roi,
                        "ocr_results": texts,
                        "identity": identity,
                        "overlap_pixels": right - visible_right,
                        "ocr_views": [{"roi": roi, "ocr_results": texts, "identity": identity}],
                    }
                )
                continue
            roi = (left, top, right - left, bottom - top)
            overlap = visible_right < right and visible_right - left >= 30
            rois = [(left, top, visible_right - left, bottom - top), roi] if overlap else [roi]
            views = []
            for title_roi in rois:
                texts = self._read_title(array, title_roi)
                # 相邻卡名的起点位于当前卡牌可见区域之外时，不将其整段选入。
                eligible = [item for item in texts if not overlap or item["box"][0] < visible_right]
                title = max(eligible, key=lambda item: len(normalize_name(item["text"])), default=None)
                identity = catalog.match(title["text"], title["confidence"], allow_overlap=overlap) if title else catalog.match("")
                views.append({"roi": list(title_roi), "ocr_results": texts, "identity": identity})
            flash = None
            if self.hand_icons and not overlap and left == x and right == x + width and bottom == y + height:
                flash = support_flash_view(array, (x, y, width, height))
            if flash is not None:
                texts = self._read_title(flash, (0, top - y, width, bottom - top))
                for item in texts:
                    item["box"] = [item["box"][0] + x, item["box"][1] + y, *item["box"][2:]]
                title = max(texts, key=lambda t: len(normalize_name(t["text"])), default=None)
                if title and title["confidence"] >= .9:
                    identity = catalog.match(title["text"], title["confidence"])
                    views.append({"roi": list(roi), "ocr_results": texts, "identity": identity, "source": "support_flash"})
            accepted = [view for view in views if view["identity"]["database_card_id"]]
            if accepted:
                # 裁切可能漏掉第二个加号，保留已观察到的最强强化标记证据。
                chosen = max(accepted, key=lambda view: view["identity"]["observed_plus_count"])
            else:
                chosen = max(views, key=lambda view: view["identity"].get("name_similarity", 0))
            identity = dict(chosen["identity"])
            if len({view["identity"]["database_card_id"] for view in accepted}) > 1:
                base_names = {normalize_name(view["identity"]["database_name"]).rstrip("+") for view in accepted}
                if len(base_names) == 1:
                    identity.update(
                        status="base_match_variant_unresolved",
                        card_id=None,
                        unknown_reason="inconsistent_upgrade_visibility",
                        variant_evidence_conflict=True,
                        upgrade_status="unresolved",
                        upgraded=None,
                    )
                else:
                    identity.update(status="unknown", card_id=None, database_card_id=None, unknown_reason="conflicting_ocr_views")
            extra_plus = identity.get("unknown_reason") == "extra_upgrade_markers" and identity.get("name_similarity") == 1
            support = flash is not None or support_upgrade_marker(
                array, (x, y, width, height), visible_right=visible_right if overlap else None, extra_plus=extra_plus
            )
            layers = (support_title_layers(array, (x, y, width, height))
                      if self.hand_icons and not overlap and support and identity.get("observed_plus_count") else 0)
            art = None
            if (self.hand_icons and overlap and identity.get("status") != "matched"
                    and identity.get("name_similarity") != 1 and not unique_card_prefix(identity)):
                art = self.hand_icons.hand_art(array, (x, y, width, height), visible_right)
            # 右侧追加强化号可能被邻牌挡住。边框只作旁证，由模型结合本场原等级判断。
            edge = (self.hand_icons and overlap and not extra_plus and identity.get("observed_plus_count")
                    and support_upgrade_marker(array, (x, y, width, height), visible_right=visible_right, extra_plus=True))
            cards.append(
                {
                    **candidate,
                    "title_roi": chosen["roi"],
                    **({"support_edge": True} if edge else {}),
                    **({"support_title_layers": layers} if layers else {}),
                    "support_upgrade": support,
                    **({"hand_art": art} if art else {}),
                    "ocr_results": chosen["ocr_results"],
                    "identity": identity,
                    "overlap_pixels": right - visible_right,
                    "ocr_views": views,
                }
            )
        result = {"analysis_size": [720, 1280], "source_size": [image.shape[1], image.shape[0]], "cards": cards}
        if self.hand_icons is not None:
            # 抽牌和强化白光覆盖卡画时保留原始记录，实际执行须重新取帧。
            for _, (x, y, width, height) in hand:
                center = array[y + height // 6:y + height * 5 // 6, x + width // 6:x + width * 5 // 6]
                if center.size and (center >= 230).mean() > .96:
                    result["hand_animating"] = True
                    break
        if not cards and self.hand_icons is not None:
            # 复用流水线的本地化空手提示。没有检测框本身不能证明手牌已用完。
            source = self.context() if callable(self.context) else self.context
            if source is None:
                source = getattr(self, "resource", None)
            node = source.get_node_data("ProduceRecognitionNoCards") if source else None
            param = (node or {}).get("recognition", {}).get("param", {})
            if param.get("roi") and param.get("expected"):
                for token in self._read_title(array, param["roi"]):
                    if token["confidence"] >= .9 and any(re.search(pattern, token["text"]) for pattern in param["expected"]):
                        result["empty_hand_evidence"] = token
                        break
        if getattr(self, "state_reader", None):
            try:
                layout = self._battle_layout if self._battle_id is not None else None
                state = self.state_reader.read(array, layout_hint=layout, stability_only=stability_only)
                result["battle_state"] = state
                if self._battle_id is not None and layout is None and state.get("hud_present"):
                    self._battle_layout = state["layout"]
            except Exception as exc:
                result["battle_state"] = {"hud_present": False, "error": str(exc), "fields": {}, "buffs": []}
        self.read_drinks(result, array, source_size)
        return result


def analyze_stream(directory, resource, database, aliases=None, *, context=None, emit=None, icon_resources=None,
                   battle_reader=None, on_reward_reader=None, selection_factory=None, database_ready=True, on_battle_observer=None,
                   selective_frames=False):
    """开启选择性留图时，首次读到的字段会交还调用方；调用方处理后用 next 恢复，写入最终截图摘要。"""
    directory = directory.resolve()
    capture_manifest = read_json(directory / "manifest.json")
    bindings = capture_manifest.get("metadata", {}).get("bindings", {})
    if icon_resources is None:
        icon_resources = capture_manifest.get("icon_resources")
    catalog = SkillCardCatalog(database if database_ready else None, aliases, localized_names=bindings.get("language") == "zh-CN")
    items = database.with_name("produce_reward_items.json") if database_ready else None
    reward_reader = RewardReader(catalog, items, directory if database_ready else None, icon_resources=icon_resources)
    if on_reward_reader:
        on_reward_reader(reward_reader)
    policy = selection_factory(reward_reader) if database_ready and selection_factory else None
    model_sha = hashlib.sha256((resource / "model/detect/cards.onnx").read_bytes()).hexdigest()
    state_templates = database.with_name("battle_buff_templates.json")
    signature = "current"
    output = directory / "analysis"
    output.mkdir(parents=True, exist_ok=True)
    status = {
        "schema_version": 1,
        "pid": os.getpid(),
        "status": "starting",
        "analysis_id": signature,
        "catalog_sha256": catalog.sha256,
        "catalog_source": catalog.source,
        "model_sha256": model_sha,
        "maafw_package_version": version("maafw"),
        "unique_frames_processed": 0,
        "event_links": 0,
        "matched": 0,
        "variant_unresolved": 0,
        "unknown": 0,
        "errors": 0,
        "state_errors": 0,
        "state_frames": 0,
        "state_field_observations": {key: 0 for key in STATE_FIELDS},
        "anomaly_frames": 0,
        "anomaly_field_observations": {key: 0 for key in ANOMALY_FIELDS},
        "route_frames": 0,
        "route_errors": 0,
        "settlement_frames": 0,
        "exam_result_frames": 0,
        "settlement_field_observations": {key: 0 for key in FIELDS},
        "reward_preview_frames": 0,
        "reward_preview_errors": 0,
        "reward_observation_schema_version": 2,
        "reward_effect_statuses": {},
        "reward_catalog_hashes": reward_reader.catalog.hashes,
        "reward_item_source": reward_reader.catalog.item_source,
        "reward_item_error": reward_reader.catalog.item_error,
        "reward_reading_counts": reward_reader.counts,
        "icon_resources": icon_resources,
    }
    status_path = output / "status.json"

    def notice(message, **extra):
        if emit:
            emit(message, **extra)

    def save_status():
        status["updated_at"] = datetime.now(timezone.utc).isoformat()
        from produce.reporting import atomic_json
        atomic_json(status_path, status)

    action_console = OperationConsole()
    reward_console = RewardConsole()
    settlement = SettlementConsole(bindings)
    end_event_id = None
    exam_tracker = FinalExamTracker(bindings.get("scenario"))
    try:
        save_status()
        vision = OfflineVision(resource, context)
        vision.drink_reader = BattleDrinkReader(vision.recognize, database.parent, reward_reader.catalog, icon_resources, read_text=vision._read_title)
        decision_frame = None

        def observe(image, candidates, current=None):
            nonlocal decision_frame
            result = vision.analyze(image, catalog, candidates) if current is None else current.copy()
            decision_frame = (image, candidates, result)
            return result

        def verify(image, state, target):
            return vision.verify_battle_target(image, state, target, decision_frame[0] if decision_frame else None)

        if on_battle_observer:
            on_battle_observer(observe, verify, vision._read_title)
        if reward_reader.icons:
            reward_reader.icons.recognize = vision.recognize
        vision.state_reader = BattleStateReader(state_templates, vision._read_title, vision.match_buff_templates, resource / "image")
        if battle_reader:
            battle_reader(lambda image, candidates: vision.read_ahead.prepare(image, catalog, candidates))
        status["buff_backend"] = "MaaFramework.TemplateMatch"
        status["buff_templates"] = [entry["id"] for entry in vision.state_reader.templates if entry["kind"] == "buff"]
        status["stance_templates"] = [entry["id"] for entry in vision.state_reader.templates if entry["kind"] == "stance"]
        status["stance_preview_templates"] = [entry["id"] for entry in vision.state_reader.templates if entry["kind"] == "stance_preview"]
        status["buff_template_errors"] = vision.state_reader.template_error
        if vision.state_reader.template_error:
            notice("部分 Buff 模板不可用，未确认的状态保留未知：" + vision.state_reader.template_error)
        from maa.library import Library

        status["framework_version"] = Library.version()
        status["status"] = "processing"
        save_status()
        cached = {}
        route_pending = {}
        last_summary = None
        with (output / "results.jsonl").open("w", encoding="utf-8", buffering=1) as index:
            while True:
                packet = yield
                if packet is None:
                    break
                event, supplied_image = packet
                if event["kind"] == "battle_invocation_start":
                    vision.set_battle(event["event_id"])
                elif event["kind"] == "battle_invocation_end":
                    vision.set_battle(None)
                    decision_frame = None
                if event["kind"] == "battle_read_ahead":
                    if vision.read_ahead.result is None:
                        # 离线重读时没有实时预读回调，只能从保留的这一帧恢复。
                        if supplied_image is None:
                            continue
                        vision.read_ahead.result = vision.analyze(supplied_image, catalog, event.get("candidates"))
                    vision.read_ahead.event_id = event["event_id"]
                    vision.read_ahead.result.update(source_frame_sha256=event["frame"]["sha256"],
                                                   catalog_sha256=catalog.sha256)
                    index.write(json.dumps({"event_id": event["event_id"], "battle_id": event.get("battle_id"),
                                            "frame_sha256": event["frame"]["sha256"],
                                            "observation": vision.read_ahead.result}, ensure_ascii=False) + "\n")
                    notice(f"出牌提前识别完成：{event['seconds']:.3f}秒｜OCR {event['ocr_requests']}次", scope="battle_read_ahead")
                    continue
                if event["kind"] in ("input_issued", "confirmation_task", "move_cards_screen", "move_cards_input"):
                    vision.read_ahead.clear()
                icon_matches = None
                # 强化入口与选牌节点连续观察同一页；入口提示在选牌节点识别成功时发出。
                # 只在其动作开始前扫描，避免入口提示之前输出一次、随后又重复输出。
                if (reward_reader.icons and supplied_image is not None
                        and event.get("node") != "ProduceChooseStrengthenFlag"
                        and (event["kind"] == "route_before" or event["kind"] == "move_cards_screen")
                        and event.get("operation") in {"strengthen", "delete_copy_exchange", "move_cards"}):
                    try:
                        layout = "hif_exchange" if event.get("node") == "ProduceHIFChangeSource" else event["operation"]
                        matches = reward_reader.icons.scan(normalized_image(supplied_image), layout, allow_unverified_variant=True)
                        icon_matches = matches
                        if event["kind"] == "move_cards_screen":
                            index.write(json.dumps({"event_id": event["event_id"], "icon_matches": matches,
                                                    "game_action_confirmed": None}, ensure_ascii=False) + "\n")
                        notice("页面图标识别", scope="icons", event_id=event["event_id"],
                               operation="copy_cards" if event.get("card_operation") == "copy" else event["operation"],
                               icon_matches=matches)
                    except Exception:
                        from utils import logger
                        logger.exception("页面上游图标识别失败，继续原流程")
                exam_tracker.observe(event)
                if event["kind"] == "produce_session_end":
                    end_event_id = event["event_id"]
                    continue
                if event["kind"].startswith("reward_") and event["kind"] != "reward_candidate_preview":
                    summary = reward_console.observe(event)
                    if summary:
                        notice(**summary)
                    continue
                if event["kind"] == "reward_candidate_preview":
                    result = {"error": "missing_frame", "detail_verified": False}
                    try:
                        array = None if event.get("observation_method") == "detail_ocr" else normalized_image(supplied_image)
                        result = reward_reader.read(array, event, vision._read_title)
                        result.update(source_frame_sha256=event["frame"]["sha256"], catalog_sha256=catalog.sha256)
                        semantic_status = result["effects"]["semantic_status"]
                        status["reward_effect_statuses"][semantic_status] = status["reward_effect_statuses"].get(semantic_status, 0) + 1
                        status["reward_preview_frames"] += 1
                    except Exception as exc:
                        result["error"] = str(exc)
                        status["reward_preview_errors"] += 1
                        from utils import logger
                        logger.exception("奖励名称识别异常")
                    index.write(json.dumps({
                        "event_id": event["event_id"], "session_id": event.get("session_id"),
                        "reward_page_id": event.get("reward_page_id"),
                        "candidate_id": event.get("candidate", {}).get("candidate_id"),
                        "observation": result,
                    }, ensure_ascii=False) + "\n")
                    status["event_links"] += 1
                    reward_console.observe(event, result)
                    save_status()
                    continue
                if event["kind"] == "route_input_result":
                    before = route_pending.pop(event.get("decision_id"), {})
                    selection = selection_evidence(before, event)
                    index.write(json.dumps({
                        "event_id": event["event_id"], "session_id": event.get("session_id"),
                        "decision_id": event.get("decision_id"), "selection": selection,
                        "game_action_confirmed": None,
                    }, ensure_ascii=False) + "\n")
                    status["event_links"] += 1
                    continue
                is_result = event["kind"] in ("settlement_observation", "exam_result_observation")
                if is_result or event["kind"] in ("route_before", "route_after", "shop_entry_observation", "preparation_observation"):
                    result = {"candidates": []}
                    try:
                        array = normalized_image(supplied_image)
                        tokens = vision._read_title(array, [0, 0, 720, 1280])
                        if is_result:
                            result = {"raw_ocr": tokens, "node": event.get("node")}
                            result.update(settlement_observation(tokens, lambda roi: vision._read_title(array, roi),
                                                                 lambda definition: vision.match_buff_templates(array, definition),
                                                                 hif_event=event if bindings.get("scenario") == "HIF" else None, image=array))
                            status["settlement_frames" if event["kind"] == "settlement_observation" else "exam_result_frames"] += 1
                        else:
                            result = route_observation(tokens, catalog, event)
                        if (event["kind"] == "preparation_observation" and event.get("node") == "ProduceUseItem"
                                and bindings.get("difficulty") == "本战" and policy and reward_reader.icons):
                            # 仅登记确认页可见的技能卡，同名但强化等级不明时只记卡名。
                            inherited = []
                            for y in (684, 798):
                                for x in range(27, 630, 90):
                                    box = [x, y, 82, 82]
                                    match = reward_reader.icons.lookup(array, box, "skill_card", allow_unverified_variant=True)
                                    if match:
                                        inherited.append({**match, "box": box})
                            policy.observe_card_list((m.get("catalog_id") for m in inherited),
                                                     (m.get("base_name") for m in inherited if not m.get("catalog_id")))
                            result["icon_matches"] = inherited
                        if event["kind"] == "shop_entry_observation":
                            interval = bindings.get("difficulty") == "本战" and any(
                                t["box"][1] < 100 and t["text"].strip() in {"インターバル", "幕间休息"}
                                for t in tokens
                            )
                            result["shop"] = shop_observation(array, reward_reader.icons, vision._read_title, interval=interval,
                                                              drink_reader=vision.drink_reader)
                            result["icon_matches"] = [{**item["identity"], "box": item["box"]}
                                                      for item in result["shop"]["candidates"] if item["identity"]]
                            notice("商店入口识别", scope="shop", event_id=event["event_id"], shop=result["shop"])
                        if icon_matches is not None:
                            result["icon_matches"] = icon_matches
                        result["catalog_sha256"] = catalog.sha256
                        status["route_frames"] += 1
                    except Exception as exc:
                        result["error"] = str(exc)
                        status["route_errors"] += 1
                    if event["kind"] == "route_before":
                        route_pending[event["event_id"]] = result
                    if is_result:
                        exam_tracker.observe(event, result)
                        settlement.observe(event, result)
                        counts = status["settlement_field_observations"]
                        observed = {key: len(settlement.observations[key]) for key in FIELDS}
                        status["settlement_field_observations"] = observed
                        if selective_frames and not event.get("frame_requested"):
                            first = [key for key in FIELDS if observed[key] and not counts[key]]
                            if first:
                                yield first
                    if "frame" in event:
                        result["source_frame_sha256"] = event["frame"]["sha256"]
                    index.write(json.dumps({
                        "event_id": event["event_id"], "session_id": event.get("session_id"),
                        "decision_id": event.get("decision_id"),
                        "observation": result,
                        "game_action_confirmed": None,
                    }, ensure_ascii=False) + "\n")
                    status["event_links"] += 1
                    save_status()
                    continue
                if event["kind"] == "decision_after" and "frame" not in event:
                    message, changes, number = action_console.finish(event, {"error": "本场最后一次操作，无后续出牌前画面"})
                    notice(message, event_id=event["event_id"], decision_id=event.get("decision_id"),
                           console_operation_number=number, scope="battle")
                    continue
                if "frame" not in event or event["kind"] not in (
                        "decision_before",
                        "decision_after",
                        "screen_observation",
                        "battle_entry",
                        "battle_exit_observation",
                ):
                    continue
                if event["kind"] == "screen_observation" and event.get("battle_hint") is not True:
                    continue
                sha = event["frame"]["sha256"]
                # 操作前的检测候选优于重新检测结果，按原始事件分别保留。
                key = event.get("frame_reference") or (event["event_id"] if event["kind"] == "decision_before" else sha)
                result_ref = cached.get(key, (None, None))[1]
                if key not in cached:
                    try:
                        image = supplied_image
                        source_size = event["frame"].get("source_size", [image.shape[1], image.shape[0]])
                        candidates = event.get("candidates") if tuple(source_size) == image.shape[1::-1] else None
                        if (event["kind"] == "decision_before" and decision_frame is not None
                                and image is decision_frame[0] and candidates == decision_frame[1]):
                            result = decision_frame[2]
                            decision_frame = None
                        elif (candidates and event["kind"] == "decision_before" and event.get("operation") == "play_card"
                                and vision.read_ahead.result is not None
                                and vision.read_ahead.same_slots(vision.read_ahead.result["cards"], candidates)):
                            result = vision.read_ahead.take(candidates, image)
                        else:
                            result = vision.analyze(image, catalog, candidates)
                        result["capture_source_size"] = source_size
                        result.update(schema_version=1, source_frame_sha256=sha, catalog_sha256=catalog.sha256)
                        for card in result["cards"]:
                            value = card["identity"]["status"]
                            status[{"matched": "matched", "base_match_variant_unresolved": "variant_unresolved"}.get(value, "unknown")] += 1
                        state = result.get("battle_state", {})
                        status["state_errors"] += bool(state.get("error") or state.get("errors"))
                        if state.get("hud_present"):
                            status["state_frames"] += 1
                            for field, value in state["fields"].items():
                                status["state_field_observations"][field] += value["value"] is not None
                            anomaly = state.get("anomaly", {})
                            if anomaly.get("hud_present"):
                                status["anomaly_frames"] += 1
                            for field in ANOMALY_FIELDS:
                                status["anomaly_field_observations"][field] += anomaly.get(field, {}).get("value") is not None
                    except Exception as exc:
                        result = {"schema_version": 1, "error": str(exc), "cards": [], "source_frame_sha256": sha}
                        status["errors"] += 1
                    cached[key] = (result, event["event_id"])
                    if len(cached) > 128:
                        cached.pop(next(iter(cached)))
                    status["unique_frames_processed"] += 1
                else:
                    result = cached[key][0]
                changes = None
                console_operation_number = None
                if event["kind"] == "decision_before":
                    if policy:
                        policy.observe_battle(result)
                    if result.get("read_ahead"):
                        reading = result["read_ahead"]
                        notice(f"出牌直接使用提前识别结果｜交付 {reading['handoff_seconds']:.3f}秒", scope="battle_read_ahead")
                    vision.read_ahead.clear()
                    action_console.start(event, result)
                    console_operation_number = action_console.count
                elif event["kind"] == "decision_after":
                    message, changes, console_operation_number = action_console.finish(event, result)
                    notice(
                        message,
                        event_id=event["event_id"],
                        decision_id=event.get("decision_id"),
                        console_operation_number=console_operation_number,
                        scope="battle",
                    )
                elif result.get("error"):
                    notice(f"本帧识别失败（#{event['seq']}）：{result['error']}", event_id=event["event_id"])
                elif event["kind"] == "screen_observation":
                    summary = "\n".join([*state_lines(result.get("battle_state")), "手牌：", hand_summary(result["cards"])])
                    if summary != last_summary:
                        notice(f"旁路观察 #{event['seq']}\n{summary}", event_id=event["event_id"])
                        last_summary = summary
                index.write(
                    json.dumps(
                        {
                            "event_id": event["event_id"],
                            "session_id": event.get("session_id"),
                            "battle_id": event.get("battle_id"),
                            "frame_sha256": sha,
                            **({"result_ref": result_ref} if result_ref else {"observation": result}),
                            "decision_id": event.get("decision_id"),
                            "state_changes": changes,
                            "game_action_confirmed": None,
                            "console_operation_number": console_operation_number,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                status["event_links"] += 1
                if status["event_links"] % 5 == 0:
                    save_status()
        for message, event_id, number in action_console.unfinished():
            notice(message, decision_id=event_id, console_operation_number=number, scope="battle")
        for summary in reward_console.unfinished():
            notice(**summary)
        summary = settlement.finish(end_event_id)
        if summary:
            status["evaluation_check"] = summary["evaluation_check"]
            notice(**summary)
        status["status"] = "completed"
        notice(
            f"分析结束：牌名覆盖 {status['matched'] + status['variant_unresolved']}，未知 {status['unknown']}；"
            f"可读状态 {status['state_frames']} 帧，状态识别异常 {status['state_errors']} 帧。",
            finished=True,
        )
    except Exception as exc:
        status.update(status="failed", error=str(exc))
        for message, event_id, number in action_console.unfinished():
            notice(message, decision_id=event_id, console_operation_number=number)
        for summary in reward_console.unfinished():
            notice(**summary)
        notice(f"记录分析失败：{exc}；培育继续。", finished=True)
        raise
    finally:
        save_status()
    return status


def analyze_capture(directory, resource, database, aliases=None, follow=False, max_frames=None):
    """离线 CLI 读取已有证据；客户端不经由磁盘传递待识别截图。"""
    stream = analyze_stream(directory, resource, database, aliases)
    next(stream)
    frames = 0
    with (directory / "events.jsonl").open(encoding="utf-8") as source:
        while True:
            position = source.tell()
            line = source.readline()
            if not line or not line.endswith("\n"):
                source.seek(position)
                if not follow or read_json(directory / "manifest.json")["status"] != "recording":
                    break
                time.sleep(.5)
                continue
            event = json.loads(line)
            image = None
            if event.get("frame", {}).get("path"):
                path = (directory / event["frame"]["path"]).resolve()
                if not path.is_relative_to(directory.resolve()):
                    raise ValueError("Frame escaped capture directory")
                image = read_image(path)
                frames += 1
            stream.send((event, image))
            if max_frames and frames >= max_frames:
                break
    try:
        stream.send(None)
    except StopIteration as finished:
        return finished.value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture-dir", type=Path, required=True)
    parser.add_argument("--resource", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--aliases", type=Path)
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--max-frames", type=int)
    args = parser.parse_args()
    analyze_capture(args.capture_dir, args.resource, args.database, args.aliases, args.follow, args.max_frames)


if __name__ == "__main__":
    main()
