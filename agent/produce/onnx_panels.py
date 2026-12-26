"""读取试镜回合与持有卡详情页；按画面重叠对齐翻页，用分区张数核对完整性。"""

import re
import hashlib
import unicodedata
from difflib import SequenceMatcher

import numpy as np
from utils.task_control import wait_running, click_running

from .state import number_field, enlarged_number, normalized_image
from .catalog import split_variant, normalize_name, translated_name, name_match_allowed
from .onnx_effects import (
    card_rows,
    effect_text,
    timed_effect,
    enchant_index,
    status_header,
    enchant_growths,
    audition_enchant,
    card_description,
    reconcile_growth,
    growth_candidates,
    growth_popup_rows,
    master_card_names,
    description_enchant,
    additional_card_uses,
    card_growth_triggers,
    card_description_index,
    observed_customizations,
    observed_stance_changes,
    matches_card_description,
)

ZONES = {
    "保留": "hold", "手札": "hand", "手牌": "hand", "山札": "deck", "牌堆": "deck",
    "捨札": "grave", "捨て札": "grave", "弃牌": "grave", "棄牌": "grave", "除外": "lost", "移除": "lost",
}
CURRENT_TURN = re.compile(r"(?:現在|当前|當前)\s*(\d+)\s*(?:ターン目|回合)")
PILE_TITLE = re.compile(r"所持スキルカード|持有技能卡")
HAND_INFO = {"手札情報", "手牌信息", "手牌資訊"}
PLAYED_TITLES = ("使用したスキルカード", "已使用的技能卡", "已使用的技能卡牌")
HAND_TITLES = ("手札のスキルカード", "手牌中的技能卡", "手牌中的技能卡牌")
SCORE_LABELS = {"獲得スコア", "获得分数", "獲得分數"}
EMPTY_LOG = re.compile(r"まだ[ロ口]グはありません")


def score_heading(tokens, minimum=.75):
    return next((t for t in tokens if t["text"].strip() in SCORE_LABELS and t.get("confidence", 0) >= minimum), None)


def empty_log(tokens):
    return any(t.get("confidence", 0) >= .8 and EMPTY_LOG.fullmatch(t["text"].strip()) for t in tokens)


def log_turn(text):
    """回合标题前可能有折叠箭头或星形；不将正文中的回合数当作标题。"""
    title = unicodedata.normalize("NFKC", text).strip()
    match = re.fullmatch(r"[+*十↓↑↕◆◇✦✧★☆・\s]*(?:(\d+)ターン目|第\s*(\d+)\s*回合)", title)
    return int(match[1] or match[2]) if match else None


def turn_details(tokens):
    values = {}
    for token in tokens:
        if token["confidence"] < .75:
            continue
        x, y, w, _ = token["box"]
        text = unicodedata.normalize("NFKC", token["text"]).replace(" ", "")
        if 123 < y < 165 and (turn := CURRENT_TURN.fullmatch(text)):
            values["turn"] = int(turn[1])
        if 158 < y < 210:
            for index, title in enumerate((
                r"1次オーディション|中間試験|一次试镜|中期考试|第?1次?選抜試験|選抜試験1|选拔考试1|前半戦|上半场|ラウンド1|第1轮",
                r"2次オーディション|二次试镜|第?2次?選抜試験|選抜試験2|选拔考试2",
                r"最終オーディション|最終試験|最终试镜|最终考试|第?3次?選抜試験|選抜試験3|选拔考试3|後半戦|下半场|ラウンド2|第2轮",
            ), 1):
                if re.search(title, text):
                    values["audition_index"] = index
        if 210 < y < 261 and (pct := re.fullmatch(r"(\d+)%", text)):
            col = int((x + w / 2) // 240)
            if col in values:
                return None
            values[col] = int(pct[1]) * 10
    if values.get("turn") and all(i in values for i in range(3)):
        return {"turn": values["turn"], "permil": [values[i] for i in range(3)], "audition_index": values.get("audition_index")}
    return None


def page_shift(before, after, *, top=110, bottom=990, expected=None, grid=False):
    """在图标和卡名区域比较重叠内容；重复卡导致偏移不唯一时拒绝拼接。"""
    # 缩略图末页可能只剩一行重叠，奇数像素位移也要逐像素对齐。
    step = 1 if grid else 2

    def strip(frame):
        return frame[top:bottom:step, 46:570:4*step, 1].astype(np.int16)
    first, second = strip(before), strip(after)
    scores = []
    for dy in range(0, min(481 if grid else 351, len(first) - 80 // step)):
        a, b = first[dy:], second[:len(first) - dy]
        mask = (abs(np.diff(a, axis=1)) > 35) | (abs(np.diff(b, axis=1)) > 35)
        if mask.sum() < 70:
            continue
        diff = abs(a[:, 1:] - b[:, 1:])[mask]
        scores.append((float(np.minimum(diff, 100).mean()), dy * step))
    if not scores:
        return None
    if expected is not None:
        scores = [(score, shift) for score, shift in scores if abs(shift - expected) <= 18]
        if not scores:
            return None
    score, shift = min(scores)
    other = min((s for s, d in scores if abs(d - shift) > 8), default=100)
    return shift if score < 28 and other > score + 3 else None


def pile_scroll_shift(before, after):
    """用右侧不随背景动画变化的滑块排除重复卡牌造成的整行偏移歧义。"""
    def thumb(frame):
        pixels = frame[110:995, 704].astype(np.int16)
        mask = np.max(abs(pixels - np.array([146, 143, 134])), axis=1) <= 4
        edges = np.flatnonzero(np.diff(np.r_[False, mask, False]))
        spans = [(start, end) for start, end in zip(edges[::2], edges[1::2]) if end - start >= 35]
        return spans[0] if len(spans) == 1 else None

    first, second = thumb(before), thumb(after)
    if first is None or second is None or abs((first[1] - first[0]) - (second[1] - second[0])) > 3:
        return None
    # 约 900 像素的内容视口；只用该估计限定像素对齐候选，不把估计值直接当滚动量。
    size = (first[1] - first[0] + second[1] - second[0]) / 2
    return float((second[0] - first[0]) * 900 / size)


def anchored_shift(previous, following, *, minimum_anchors=3):
    """用重复可见且位置一致的多行文字复核滚动距离。"""
    def positions(tokens):
        by_text = {}
        for token in tokens:
            text = token["text"].strip()
            if token["confidence"] >= .72 and len(text) >= 5:
                by_text.setdefault(text, []).append(token["box"][:2])
        return {text: boxes[0] for text, boxes in by_text.items() if len(boxes) == 1}

    first, second = positions(previous), positions(following)
    offsets = [first[text][1] - second[text][1] for text in first.keys() & second.keys()
               if abs(first[text][0] - second[text][0]) < 15 and -7 <= first[text][1] - second[text][1] <= 700]
    clusters = [[v for v in offsets if abs(v - offset) <= 8] for offset in offsets]
    if not clusters:
        return None
    best = max(clusters, key=len)
    if len(best) < minimum_anchors or any(len(c) == len(best) and abs(np.median(c) - np.median(best)) > 10 for c in clusters):
        return None
    return max(0, int(round(np.median(best))))


def effect_page_unchanged(previous, following):
    """文字和位置同时不变即视为未滚动，忽略背景与推荐标记的闪光动画。"""
    def positions(tokens):
        found = {}
        for token in tokens:
            text = effect_text(token["text"])
            if token.get("confidence", 0) >= .72 and len(text) >= 2:
                found.setdefault(text, []).append(token["box"][:2])
        return {text: boxes[0] for text, boxes in found.items() if len(boxes) == 1}

    first, second = positions(previous), positions(following)
    if min(len(first), len(second)) < 2:
        return False
    common = first.keys() & second.keys()
    stable = sum(abs(first[text][0] - second[text][0]) <= 8 and abs(first[text][1] - second[text][1]) <= 8
                 for text in common)
    return stable >= 2 and stable >= .8 * max(len(first), len(second))


def panel_lines(tokens):
    lines = []
    for token in sorted(tokens, key=lambda t: t["box"][1] + t["box"][3] / 2):
        x, y, _, h = token["box"]
        if not lines or abs(lines[-1][0] - (y + h / 2)) > 12:
            lines.append((y + h / 2, []))
        lines[-1][1].append((x, token["text"]))
    return [(y, "".join(text for _, text in sorted(line))) for y, line in lines]


def clear_effect_icons(tile):
    """擦除完整的小效果图标与灰色项目符号，保留正文和数值原样。"""
    from .rewards import components

    cleaned = tile.copy()
    colors = (np.ptp(tile, axis=2) > 70) & (tile.max(axis=2) > 185)
    for (x, y, w, h), count in components(colors):
        if 14 <= w <= 80 and 14 <= h <= 80 and .6 < w / h < 1.6 and count >= 45:
            cleaned[max(0, y - 2):y + h + 2, max(0, x - 2):x + w + 2] = 255
    gray = cleaned.mean(axis=2)
    bullets = (gray > 105) & (gray < 205) & (np.ptp(cleaned, axis=2) < 10)
    for (x, y, w, h), count in components(bullets):
        if 17 <= w <= 25 and 17 <= h <= 25 and count >= 65:
            cleaned[y:y + h, x:x + w] = 255
    return cleaned


class ExamPanels:
    def __init__(self, context, ocr, rows, directory=None):
        self.context = context
        self.tasker = context.tasker
        self.ocr = ocr
        self.cards = {}
        self.items = {}
        self.item_resolver = None
        self.play_log = None
        self._history = None
        self.played_failure = None
        self.player_score = None
        self.growth_icons = {}
        self.screen_size = None
        self.lesson = False
        for row in rows.values():
            keys = row.get("game_keys") or ()
            is_item = any(key["table"] == "ProduceItem" for key in keys)
            cards = [key for key in keys if key["table"] == "ProduceCard"]
            if not is_item and len(cards) != 1:
                continue
            for name in (row.get("name"), translated_name(row), *row.get("aliases", ())):
                if not name:
                    continue
                normalized = normalize_name(name)
                if is_item and row.get("id") is not None:
                    self.items.setdefault(normalized, set()).add(f"p_item_{row['id']:04d}")
                if len(cards) == 1:
                    self.cards.setdefault(normalized, set()).add((cards[0]["id"], cards[0]["upgradeCount"]))
        if directory is not None:
            for name, keys in master_card_names(directory).items():
                self.cards.setdefault(name, keys)

    def shot(self):
        raw = self.tasker.controller.post_screencap().wait().get()
        image = normalized_image(raw)
        self.screen_size = raw.shape[1::-1]
        return image

    def point(self, x, y):
        if self.screen_size is None:
            self.shot()
        width, height = self.screen_size
        return round(x * width / 720), round(y * height / 1280)

    def swipe(self, x, first_y, last_y, *, duration=450):
        start, end = self.point(x, first_y), self.point(x, last_y)
        return self.tasker.controller.post_swipe(*start, *end, duration).wait().succeeded and wait_running(self.tasker, .45)

    def tap(self, x, y):
        if not click_running(self.tasker, *self.point(x, y)) or not wait_running(self.tasker, .45):
            raise InterruptedError("读取试镜详情时停止")
        return self.shot()

    def read_turn(self, *, lesson=False):
        if lesson:
            # 课程点开的是短暂回合提示，不是试镜详情弹窗，不点击底部关闭位置。
            frame = self.shot()
            for attempt in range(4):
                tokens = self.ocr(frame, [125, 75, 240, 80])
                turns = {int(m[1]) for t in tokens if t["confidence"] >= .75
                         and (m := CURRENT_TURN.fullmatch(unicodedata.normalize("NFKC", t["text"]).replace(" ", "")))}
                if len(turns) == 1:
                    self.tap(60, 90)
                    return {"turn": next(iter(turns))}
                if attempt == 0:
                    frame = self.tap(60, 90)
                else:
                    if not wait_running(self.tasker, .2):
                        raise InterruptedError("读取课程回合时停止")
                    frame = self.shot()
            return None
        frame = self.tap(60, 90)
        tokens = self.ocr(frame, [35, 115, 650, 170])
        result = turn_details(tokens)
        if not result or not result["audition_index"]:
            # 属性图标偶尔和百分比粘连，改变同帧裁剪边界重做分行，不重复操作回合面板。
            retry = self.ocr(frame, [20, 120, 680, 171])
            alternative = turn_details(retry)
            if alternative and (not result or alternative["audition_index"]):
                result = alternative
            tokens = tokens + retry
        if result or any(re.search(r"ターン目|当前|當前|現在", t["text"]) for t in tokens):
            self.tap(360, 1160)
        return result

    def read_lesson_info(self, idols, *, max_stamina=None):
        """从 P 手帳核验当前课程、难度与实际偶像，保留截图可定位的 OCR 证据。"""
        frame = self.tap(655, 1200)
        menu = self.ocr(frame, [190, 900, 180, 150])
        if not any("P手帳" in unicodedata.normalize("NFKC", t["text"]).replace(" ", "") for t in menu):
            raise RuntimeError("未确认课程菜单中的 P 手帳")
        frame = self.tap(278, 976)
        # P 手帳的内容有淡入动画，必须先确认固定底栏再读编成。
        for _ in range(8):
            tabs = self.ocr(frame, [490, 1070, 160, 75])
            if any("編成" in t["text"] for t in tabs):
                break
            if not wait_running(self.tasker, .25):
                raise InterruptedError("等待课程手帳时停止")
            frame = self.shot()
        else:
            raise RuntimeError("未确认课程 P 手帳底栏")
        try:
            frame = self.tap(576, 1114)
            for attempt in range(8):
                words = self.ocr(frame, [180, 185, 480, 215])
                if any("定期公演" in t["text"] for t in words):
                    break
                if attempt == 2:
                    tabs = self.ocr(frame, [490, 1070, 160, 75])
                    buttons = [t["box"] for t in tabs if t["confidence"] >= .8 and t["text"].strip() == "編成"]
                    if len(buttons) == 1:
                        x, y, w, h = buttons[0]
                        frame = self.tap(x + w // 2, y + h // 2)
                        continue
                if not wait_running(self.tasker, .25):
                    raise InterruptedError("等待课程编成时停止")
                frame = self.shot()
            header = self.ocr(frame, [28, 20, 170, 120])
            kind = "".join(t["text"] for t in header if t["confidence"] >= .75)
            attribute = next((a for a in ("Vo", "Da", "Vi") if re.search(rf"{a}\.?\s*(?:追い込み)?レッスン", kind)), None)
            formation = "".join(t["text"] for t in words if t["confidence"] >= .75)
            if not attribute or not ("定期公演" in formation and "初" in formation):
                raise RuntimeError(f"未确认初课程类型或剧本：{kind}；{formation}")
            names = {normalize_name(t["text"]) for t in words if t["confidence"] >= .8}
            candidates = [row for rarity in ("SSR", "SR", "R") for row in idols.get(rarity, ())
                          if normalize_name(row["偶像名称"]) in names and normalize_name(row["歌曲名称"]) in names]
            if len(candidates) != 1:
                raise RuntimeError("课程编成中的实际偶像与歌曲未能唯一对应")
            level = {value for value, label in (("REGULAR", "レギュラー"), ("PRO", "プロ"), ("MASTER", "マスター"))
                     if any(label in t["text"] for t in words)}
            if len(level) != 1:
                raise RuntimeError("课程编成中的难度未能确认")
            health = self.ocr(frame, [280, 40, 175, 55])
            maxima = {int(m[2]) for t in health if t["confidence"] >= .8
                      and (m := re.fullmatch(r"(\d+)\s*/\s*(\d+)", t["text"])) and int(m[1]) <= int(m[2])}
            if not maxima and type(max_stamina) is int and max_stamina > 0:
                maxima = {max_stamina}
            if len(maxima) != 1 or max_stamina is not None and next(iter(maxima)) != max_stamina:
                raise RuntimeError("课程手帳中的体力上限未能确认")
            # ProduceStepType 的前三组依次为 Vo/Da/Vi 的普通、SP、追い込み课程。
            variant = 2 if "追い込み" in kind else 1 if "SP" in kind else 0
            return {"attribute": attribute, "step": 1 + 3 * ("Vo", "Da", "Vi").index(attribute) + variant,
                    "difficulty": next(iter(level)), "idol_card": candidates[0], "max_stamina": next(iter(maxima)),
                    "evidence": {"header": header, "formation": words, "health": health}}
        finally:
            if not self.tasker.stopping:
                self.tap(360, 1190)

    def effect_detail_close(self, frame):
        """仅在确认效果子说明标题后定位底部关闭按钮。"""
        title = "".join(token["text"] for token in self.ocr(frame, [35, 110, 650, 82]))
        if not any(name in title for name in ("効果詳細", "效果详情", "效果詳情", "效果詳細", "Pアイテム詳細", "P道具详情", "P道具詳情")):
            return None
        buttons = [token["box"] for token in self.ocr(frame, [225, 1110, 270, 92])
                   if token["text"].replace(" ", "") in ("閉じる", "关闭", "關閉")
                   and token.get("confidence", 0) >= .75]
        return buttons[0] if len(buttons) == 1 else None

    def close_effects(self):
        """关闭意外打开的效果子说明，再关闭状态总览；不在战斗 HUD 上补点。"""
        frame = self.shot()
        for _ in range(2):
            box = self.effect_detail_close(frame)
            if box:
                x, y, w, h = box
                frame = self.tap(x + w // 2, y + h // 2)
                continue
            box = self.panel_close_button(frame)
            if box:
                x, y, w, h = box
                self.tap(x + w // 2, y + h // 2)
            return

    def panel_close_button(self, frame):
        """用已有圆形关闭按钮模板复核弹窗，避免把露出的 SKIP 当作弹窗已关闭。"""
        from maa.pipeline import JTemplateMatch, JRecognitionType

        detail = self.context.run_recognition_direct(JRecognitionType.TemplateMatch, JTemplateMatch(
            roi=[310, 700, 100, 110], template="produce/round_close_button.png", threshold=[.95], method=10001,
        ), frame)
        hits = [hit for hit in detail.all_results if hit.score >= .95] if detail else []
        return list(max(hits, key=lambda hit: hit.score).box) if hits else None

    def read_panel_sheet(self, frame, *, bottom=737):
        """收集共享的滚动白卡面板；停止判定及翻页参数与效果详情一致。"""
        def swipe(down):
            if self.tasker.stopping:
                raise InterruptedError("读取状态时停止")
            start, end = (320, 540) if down else (540, 355)
            if not self.swipe(490, start, end, duration=560):
                raise RuntimeError("详情列表翻页失败")
            following = self.shot()
            box = self.effect_detail_close(following)
            if box:
                # 不可滚动区域的手势可能进入子说明，关闭后继续读取原状态总览。
                x, y, w, h = box
                following = self.tap(x + w // 2, y + h // 2)
            return following

        def content(frame):
            return frame[20:bottom, 40:681]

        def stopped(before, after):
            a, b = content(before), content(after)
            if np.mean(abs(a[20:-20, 17:-28].astype(float) - b[20:-20, 17:-28])) < 1.4:
                return True
            roi = [45, 23, 624, bottom - 27]
            return effect_page_unchanged(self.ocr(before, roi), self.ocr(after, roi))

        for _ in range(24):
            following = swipe(True)
            if stopped(frame, following):
                break
            frame = following
        else:
            raise RuntimeError("详情列表未能确认首尾")
        combined = content(frame).copy()
        for _ in range(48):
            following = swipe(False)
            a, b = content(frame), content(following)
            if stopped(frame, following):
                break
            # 白底面板只用有字的重叠区域定位，重复行导致歧义时放弃。
            a, b = a[:, 10:610:6, 0].astype(float), b[:, 10:610:6, 0].astype(float)
            scores = []
            for dy in range(1, min(602, len(a))):
                first, second = a[dy:], b[:-dy]
                ink = (first < 165) | (second < 165)
                if ink.sum() > 60:
                    scores.append((abs(first - second)[ink].mean(), dy))
            if not scores:
                raise RuntimeError("详情列表未能确认首尾")
            score, delta = min(scores)
            if score > 25 or any(s < score + 2 and abs(d - delta) > 5 for s, d in scores):
                roi = [45, 23, 624, bottom - 27]
                delta = anchored_shift(self.ocr(frame, roi), self.ocr(following, roi), minimum_anchors=2)
                if delta is None or delta >= len(content(following)):
                    raise RuntimeError("详情列表滚动重叠不唯一")
                if delta <= 5:
                    break
            if delta <= 5:
                break
            frame = following
            combined = np.concatenate((combined, content(frame)[-delta:]))
        else:
            raise RuntimeError("详情列表未能确认首尾")
        return combined

    def read_effects(self, state, directory, gimmick_prefix=None, *, idol_plan=None, final_anomaly=False):
        """遍历效果面板。仅在每个条目均识别后确认列表完整。"""
        anomaly = state.get("anomaly") or {}
        non_anomaly = idol_plan in ("ProducePlanType_Plan1", "ProducePlanType_Plan2")
        box = (anomaly.get("stance") or {}).get("box")
        if box is None:
            box = next((buff["box"] for buff in state.get("buffs", ()) if buff.get("key") and buff.get("box")), None)
        if box:
            x, y, w, h = box
            frame = self.tap(x + w // 2, y + h // 2)
        elif final_anomaly:
            # NIA 最终试镜的全场效果提示会挤压指针栏。以弹窗标题复核入口。
            frame = self.tap(44, 261)
        elif idol_plan == "ProducePlanType_Plan3" and state.get("hud_present"):
            # 未进入指针时图标为灰色，颜色模板不会命中；打开固定栏后核对说明标题。
            frame = self.tap(44, 252)
        else:
            return {"unresolved_effects": ["未找到状态图标"]}

        close = self.ocr(frame, [317, 717, 86, 75])
        if not any(t["text"] in ("X", "×", "x") for t in close) and np.mean(frame[739:764, 333:386] > 230) < .65:
            return {"unresolved_effects": ["效果面板未确认"]}
        try:
            if not box and not any("指針" in t["text"] for t in self.ocr(frame, [45, 52, 625, 120])):
                return {"unresolved_effects": ["未确认指针说明"]}
            try:
                combined = self.read_panel_sheet(frame, bottom=690)
            except RuntimeError as exc:
                return {"unresolved_effects": [str(exc)]}
            uses_hud = {buff["value"] for buff in state.get("buffs", ()) if buff.get("key") == "additionalCardUses"
                        and buff.get("status") == "observed" and isinstance(buff.get("value"), int)}
            return self.effect_rows(combined, anomaly, directory, gimmick_prefix,
                                    hud_uses=next(iter(uses_hud)) if len(uses_hud) == 1 else None, non_anomaly=non_anomaly,
                                    hud_values={b["key"]: b["value"] for b in state.get("buffs", ()) if b.get("status") == "observed"})
        finally:
            if not self.tasker.stopping:
                self.close_effects()

    def read_items(self):
        """首次建档打开本场道具列表，名称和次数均从详情读取，不查培育持有记录。"""
        frame = self.tap(666, 276)
        for _ in range(8):
            if self.panel_close_button(frame) is not None:
                break
            if not wait_running(self.tasker, .2):
                raise InterruptedError("读取道具列表时停止")
            frame = self.shot()
        else:
            raise RuntimeError("本场 P 道具列表未能打开")
        try:
            return self.item_rows(self.read_panel_sheet(frame, bottom=690))
        finally:
            if not self.tasker.stopping:
                self.close_effects()

    def item_rows(self, sheet):
        """逐张白卡读取标题和左上角剩余次数；被裁切的条目不当作完整库存。"""
        from .rewards import components

        white = np.all(sheet[:, 9] > 252, axis=1)
        edges = np.flatnonzero(np.diff(np.r_[False, white, False]))
        entries = []
        for start, end in zip(edges[::2], edges[1::2]):
            if end - start < 70:
                continue
            tile = np.ascontiguousarray(sheet[start:end])
            roi = [95, 0, 520, min(80, len(tile))]
            titles = self.ocr(tile, roi)
            # 同名活动道具须按正文消歧。解析器发现冲突时抛错，不再按名称猜测。
            resolved = self.item_resolver(titles, tile) if self.item_resolver else None
            matches = {resolved} if resolved else set()
            for token in (() if resolved else titles):
                if token.get("confidence", 0) >= .75:
                    matches.update(self.items.get(normalize_name(token["text"]), ()))
                    if not matches:
                        normalized = normalize_name(token["text"])
                        scores = {}
                        for name, identifiers in self.items.items():
                            if split_variant(name)[1] != split_variant(normalized)[1]:
                                continue
                            score = SequenceMatcher(None, normalized, name).ratio()
                            for identifier in identifiers:
                                if score > scores.get(identifier, (0, ""))[0]:
                                    scores[identifier] = score, name
                        ranked = sorted(((score, name, key) for key, (score, name) in scores.items()), reverse=True)
                        if ranked:
                            score, name, key = ranked[0]
                            margin = score - ranked[1][0] if len(ranked) > 1 else 1
                            if name_match_allowed(token["text"], name, token["confidence"], score, margin):
                                matches.add(key)
            if len(matches) != 1:
                raise RuntimeError("本场 P 道具名称或强化版本未能唯一确认：" + "、".join(t["text"] for t in titles))
            key = next(iter(matches))
            # 计数在图标右上侧独立灰色圆标中，与标题、效果正文和总触发上限分开读取。
            badge = tile[:36, 70:110]
            mask = (np.ptp(badge, axis=2) < 12) & (badge.mean(axis=2) > 80) & (badge.mean(axis=2) < 205)
            circles = [box for box, _ in components(mask) if 18 <= box[2] <= 36 and 18 <= box[3] <= 30]
            counter = {"value": None, "status": "unknown", "reason": "missing_or_ambiguous_counter_badge"}
            if len(circles) == 1:
                x, y, w, h = map(int, circles[0])
                # 道具挂环可能与圆标下缘连通，只读取顶部数字带，避免把挂环认成另一位。
                counter = enlarged_number(tile, [70 + x + 4, y + 3, w - 8, min(h - 6, 18)], self.ocr, maximum=99)
            entries.append({"catalog_id": key, "remaining": counter["value"], "counter_evidence": counter,
                            "name_evidence": titles})
        if not entries or len({e["catalog_id"] for e in entries}) != len(entries):
            raise RuntimeError("本场 P 道具列表为空或条目重复")
        return {"catalog_ids": [e["catalog_id"] for e in entries], "entries": entries, "source": "initial_item_details"}

    def effect_rows(self, sheet, anomaly, directory, gimmick_prefix=None, *, hud_uses=None, non_anomaly=False, hud_values=None):
        # 每张白色说明卡之间有彩色间隔。逐卡 OCR，避免把推荐效果当成生效状态。
        white = np.all(sheet[:, 9] > 252, axis=1)
        edges = np.flatnonzero(np.diff(np.r_[False, white, False]))
        found, enchants, statuses, unknown = {}, [], [], []
        active = {"timers": [], "costs": [], "pcount": []}
        enchant_names = {}
        seen_tiles = 0
        for start, end in zip(edges[::2], edges[1::2]):
            if end - start < 70:
                continue
            seen_tiles += 1
            tile = np.ascontiguousarray(sheet[start:end])
            tokens = self.ocr(tile, [0, 0, tile.shape[1], len(tile)])
            lines = panel_lines(tokens)
            if not lines:
                unknown.append("效果说明无法识别")
                continue
            body = effect_text("".join(s for _, s in lines))
            if "指針" in body and "全力値" in body:
                if "発動中の指針はありません" in body:
                    found["stance"] = [None, 0]
                else:
                    stance = {"strength": "Concentration", "preservation": "Preservation", "leisurely": "Leisurely",
                              "overPreservation": "OverPreservation", "fullPower": "FullPower"}.get((anomaly.get("stance") or {}).get("value"))
                    stage = (anomaly.get("stance_stage") or {}).get("value")
                    if not stance or stage not in (1, 2):
                        # 生效指针和实际段阶在说明开头相邻显示；下方两个规则标题不表示当前段阶。
                        header = "".join(effect_text(line) for y, line in lines[1:] if y < 220)
                        match = re.fullmatch(r"(強気|温存|全力)(?:おすすめ効果)?段階([12])", header)
                        if match:
                            stance = {"強気": "Concentration", "温存": "Preservation", "全力": "FullPower"}[match[1]]
                            stage = int(match[2])
                    if stance and stage in (1, 2):
                        found["stance"] = [stance, stage]
                charge = (anomaly.get("full_power_charge") or {}).get("value")
                if charge is None:
                    value = re.search(r"全力値(\d+)", effect_text(lines[0][1]))
                    charge = int(value[1]) if value else None
                if charge is None:
                    # 面板右上角的全力值比普通说明文字小，单独放大读取。
                    header = np.repeat(np.repeat(tile[48:109, 562:610], 2, axis=0), 2, axis=1)
                    roi = [0, 0, header.shape[1], header.shape[0]]
                    charge = number_field(self.ocr(np.ascontiguousarray(header), roi), roi, maximum=99)["value"]
                if charge is None:
                    unknown.append("全力値")
                else:
                    statuses.append(["full_power_point", charge, -1])
                continue
            result = self.effect_row(lines, directory, gimmick_prefix, hud_uses, hud_values)
            if result is None:
                cleaned = clear_effect_icons(tile)
                words = self.ocr(cleaned, [0, 0, cleaned.shape[1], len(cleaned)])
                result = self.effect_row(panel_lines(words), directory, gimmick_prefix, hud_uses, hud_values)
            if result is None:
                enlarged = np.ascontiguousarray(np.repeat(np.repeat(cleaned, 2, axis=0), 2, axis=1))
                words = self.ocr(enlarged, [0, 0, enlarged.shape[1], len(enlarged)])
                result = self.effect_row(panel_lines(words), directory, gimmick_prefix, hud_uses, hud_values)
            if result is None:
                unknown.append(body)
                continue
            kind, value = result
            if kind == "additional_uses":
                found[kind] = value
            elif kind == "status":
                statuses.append(value)
            elif kind in active:
                active[kind].append(value)
            else:
                name, enchant_id, uses, turns, trigger_left = value
                if trigger_left is not None:
                    found.setdefault("enchant_trigger_counters", {})[enchant_id] = trigger_left
                enchants.append([enchant_id, uses, turns])
                enchant_names.setdefault(name, []).append(enchant_id)
        if non_anomaly and seen_tiles and "stance" not in found:
            found["stance"] = [None, 0]
        if "stance" not in found:
            unknown.append("指針")
        if hud_uses and "additional_uses" not in found:
            unknown.append("未在效果面板核对追加用牌次数")
        found["enchant_names"] = enchant_names
        if unknown:
            found["unresolved_effects"] = unknown
        else:
            # 已读至面板底部，所有可见效果均已匹配。其余效果分类确认为空。
            found.update(ench=enchants, status=statuses, **active)
            found.setdefault("additional_uses", 0)
        return found

    @staticmethod
    def effect_row(lines, directory, gimmick_prefix, hud_uses=None, hud_values=None):
        if not lines:
            return None
        body = effect_text("".join(text for _, text in lines))
        if (uses := additional_card_uses(body, hud_uses)) is not None:
            return "additional_uses", uses
        if status := status_header(lines, hud_values):
            return "status", status
        if effect := timed_effect(lines, directory):
            return effect
        if enchant := audition_enchant(body, directory, gimmick_prefix) or description_enchant(body, directory):
            return "ench", enchant
        title = effect_text(lines[0][1])
        matches = [(key, ids) for key, ids in enchant_index(directory).items() if body.startswith(title) and body.endswith(key)
                   and re.fullmatch(r"(?:\d+回)?(?:\d+ターン)?", body[len(title):-len(key)])]
        if len(matches) == 1 and len(matches[0][1]) == 1:
            key, ids = matches[0]
            header = body[len(title):-len(key)]
            uses = re.search(r"(\d+)回", header)
            turns = re.search(r"(\d+)ターン", header)
            if header or title:
                return "ench", [title, next(iter(ids)), int(uses[1]) if uses else -1, int(turns[1]) if turns else -1, None]
        return None

    def played_count(self, frame, turn):
        tokens = self.ocr(frame, [35, 270, 650, 850])
        headings = {effect_text(t["text"]): t["box"] for t in tokens if t["confidence"] >= .75}
        upper = next((headings[k] for k in PLAYED_TITLES if k in headings), None)
        lower = next((headings[k] for k in HAND_TITLES if k in headings), None)
        if (not upper or not lower
                or not any(log_turn(t["text"]) == turn and upper[1] - 80 < t["box"][1] < upper[1] for t in tokens)):
            return None
        # 两标题之间的格子按行排列。用实际图像核对日志中已使用的卡数。
        top, bottom = upper[1] + upper[3] + 4, lower[1] - 4
        if bottom <= top:
            return None
        count = 0
        for y in range(top, bottom - 50, 90):
            for x in range(52, 650, 90):
                tile = frame[y + 12:y + 62, x + 12:x + 62]
                if np.ptp(tile, axis=2).mean() > 12 or tile.std() > 24:
                    count += 1
        return count

    def played_cards(self, count, log_names):
        if count != len(log_names):
            self.played_failure = f"手札弹窗显示已用 {count} 张，日志读到 {len(log_names)} 张"
            return None
        cards = []
        for name in log_names:
            keys = self.cards.get(normalize_name(name), ())
            if len(keys) != 1:
                self.played_failure = f"战斗日志卡名无法唯一匹配：{name}"
                return None
            card, upgrade = next(iter(keys))
            cards.append({"id": card, "u": upgrade})
        return cards

    @staticmethod
    def log_actions(entries):
        names = []
        for entry in entries:
            # 仅承认完整的用牌行；成长、移除等带后缀的记录不是实际出牌。
            text = unicodedata.normalize("NFKC", entry).strip()
            if action := re.fullmatch(r"スキルカー[ドト]\s*[「『](.+)[」』]", text):
                names.append(action[1])
        return names

    def open_battle_log(self):
        frame = self.tap(463, 1200)
        header_roi = [26, 105, 142, 56]
        tokens = self.ocr(frame, [25, 105, 666, 1030])
        if self.lesson:
            for _ in range(8):
                white_edges = np.mean(np.min(frame[180:1080, [24, 695]], axis=2) > 240) > .9
                empty = empty_log(tokens)
                if white_edges and empty:
                    # 首次可操作时日志明确为空，证实本场尚无用牌或得分记录。
                    self._history = []
                    self.player_score = 0
                    return frame, tokens
                body = any(t["confidence"] >= .75 and (
                    re.search(r"\d+ターン目|第\s*\d+\s*回合", t["text"]) or t["text"].startswith(("Pドリンク「", "スキルカード「"))
                    or re.search(r"(?:パラメータ|元気|体力|熱意)\s*\d+\s*→", t["text"])) for t in tokens)
                if white_edges and body:
                    return frame, tokens
                if not wait_running(self.tasker, .25):
                    raise InterruptedError("等待课程日志时停止")
                frame = self.shot()
                tokens = self.ocr(frame, [25, 105, 666, 1030])
            return None, None
        score_label = score_heading(tokens) or score_heading(self.ocr(frame, header_roi))
        if score_label is None:
            return None, None
        x, y, _, h = score_label["box"]
        if 25 <= x <= 80 and 105 <= y <= 160:
            roi = [x - 4, y + h - 4, 190, 41]
            self.player_score = number_field(self.ocr(frame, roi), roi, maximum=999999999)["value"]
        return frame, tokens

    def read_played(self, turn):
        self.played_failure = "未确认战斗日志"
        frame, tokens = self.open_battle_log()
        if frame is None:
            return None
        log_roi = [25, 105, 666, 1030]
        heading_top = 120 if self.lesson else 254
        try:
            if self._history == [] or empty_log(tokens):
                self._history = []
                self.played_failure = None
                self.play_log = []
                return []
            # 战斗日志会保留滚动位置。先定位最新日志，再从底部向上寻找当前回合。
            at_bottom = False
            self.played_failure = f"未定位第 {turn} 回合的手札信息按钮"
            for _ in range(30):
                headings = [(number, t["box"]) for t in tokens if (number := log_turn(t["text"])) is not None]
                headers = [box for number, box in headings if number == turn]
                buttons = [t["box"] for t in tokens if t["text"] in HAND_INFO]
                button = next((box for box in buttons if heading_top <= box[1] <= 1120 and any(abs(h[1] - box[1]) < 26 for h in headers)), None)
                if not button:
                    for _, y, _, h in headers:
                        if heading_top <= y <= 1094:
                            narrow = self.ocr(frame, [553, y - 5, 128, h + 13])
                            button = next((t["box"] for t in narrow if t["text"] in HAND_INFO and t["confidence"] >= .75), None)
                            if button:
                                break
                if button:
                    break
                if at_bottom and headings and not headers and max(n for n, _ in headings) == turn - 1:
                    # 已从日志底部连续回读到上一回合，当前可操作 HUD 还没有本回合的日志栏。
                    self.played_failure = None
                    return []
                if not at_bottom:
                    if not self.swipe(550, 1040, 350, duration=530):
                        return None
                    following = self.shot()
                    # 前往页底时无需 OCR 每张中间页。只有白色日志区域确实连续静止才开始回读。
                    previous_region = frame[248:1132:3, 43:665:3].astype(np.int16)
                    current_region = following[248:1132:3, 43:665:3].astype(np.int16)
                    at_bottom = float(np.mean(abs(previous_region - current_region))) < .7
                    frame = following
                    tokens = self.ocr(following, log_roi) if at_bottom else []
                    continue
                if not self.swipe(550, 450, 805, duration=550):
                    return None
                following = self.shot()
                following_tokens = self.ocr(following, log_roi)
                offset = page_shift(following, frame, top=243, bottom=1138)
                if offset is None:
                    offset = anchored_shift([t for t in following_tokens if t["box"][1] > 247],
                                           [t for t in tokens if t["box"][1] > 247])
                if not offset:
                    return None
                frame, tokens = following, following_tokens
            else:
                return None

            # 日志有滚动惯性，OCR 返回时按钮可能已移位；确认连续两帧位置稳定后再点。
            previous_button = None
            for _ in range(8):
                frame = self.shot()
                tokens = self.ocr(frame, log_roi)
                headers = [t["box"] for t in tokens if log_turn(t["text"]) == turn]
                button = next((t["box"] for t in tokens if t["text"] in HAND_INFO
                               and heading_top <= t["box"][1] <= 1120
                               and any(abs(h[1] - t["box"][1]) < 26 for h in headers)), None)
                if (button and previous_button
                        and max(abs(a - b) for a, b in zip(button, previous_button)) <= 5):
                    break
                previous_button = button
                if not wait_running(self.tasker, .2):
                    raise InterruptedError("等待手札信息按钮稳定时停止")
            else:
                self.played_failure = f"第 {turn} 回合的手札信息按钮尚未稳定"
                return None
            x, y, w, h = button
            info = self.tap(x + w // 2, y + h // 2)
            self.played_failure = f"手札弹窗未确认第 {turn} 回合的已用牌格"
            for attempt in range(2):
                count = self.played_count(info, turn)
                if count is not None:
                    self.tap(360, 1160)
                    break
                if attempt == 0 and wait_running(self.tasker, .35):
                    info = self.shot()
            else:
                return None

            if count == 0:
                # 当前回合的弹窗直接证明零次出牌，后续需要成长来源时再扫描日志。
                self.played_failure = None
                return []
            entries = self.play_log_rows(frame, tokens, y + 34, log_roi)
            if entries is None:
                # 翻页对齐失败时，只采用已见的日志行，且必须与弹窗数量完全相符。
                end = min((t["box"][1] for t in tokens if t["box"][1] > y + 34 and log_turn(t["text"]) is not None), default=1130)
                visible = [t for t in tokens
                           if t["box"][0] >= 125 and y + 34 < t["box"][1] < end and t["box"][1] + t["box"][3] <= 1130]
                names = self.log_actions([text for _, text in panel_lines(visible)])
            else:
                names = self.log_actions(entries)
            cards = self.played_cards(count, names)
            if cards is not None:
                self.play_log = entries
                self.played_failure = None
            return cards
        finally:
            if not self.tasker.stopping:
                after = self.tap(360, 1160)
                if score_heading(self.ocr(after, [25, 105, 125, 58])):
                    self.tap(360, 1160)

    def play_log_rows(self, frame, tokens, start, roi, *, include_previous=False):
        """手札照片用于核对动作数量，原日志可滚动读取动作名称及后续效果。"""
        entries = []
        origin = 0
        for _ in range(64 if include_previous else 32):
            next_turn = min((origin + t["box"][1] for t in tokens if origin + t["box"][1] > start
                             and log_turn(t["text"]) is not None), default=None) if not include_previous else None
            visible = [t for t in tokens if t["box"][0] >= 125 and (120 if self.lesson else 246) <= t["box"][1]
                       and t["box"][1] + t["box"][3] <= 1130]
            lines = panel_lines(visible)
            for index, (y, text) in enumerate(lines):
                position = origin + y
                if position <= start or next_turn is not None and position >= next_turn:
                    continue
                entry = unicodedata.normalize("NFKC", text).strip()
                if index + 1 < len(lines) and entry.endswith(("」を成", "』を成", "」を", "』を")):
                    following_y, tail = lines[index + 1]
                    if following_y - y <= 46 and (next_turn is None or origin + following_y < next_turn) and tail in ("長", "成長"):
                        entry += tail
                if growth := re.search(r"[「『]([^」』]+)[」』]を成長$", entry):
                    entry = f"「{growth[1]}」を成長"
                if not any(text == entry and abs(previous - position) <= 15 for previous, text in entries):
                    entries.append((position, entry))
            if next_turn:
                break
            if not self.swipe(545, 930 if include_previous else 865, 515 if include_previous else 630, duration=530):
                return None
            following = self.shot()
            following_tokens = self.ocr(following, roi)
            if self.log_stopped(frame, following) or effect_page_unchanged(
                    [t for t in tokens if t["box"][1] > 247], [t for t in following_tokens if t["box"][1] > 247]):
                break
            shift = anchored_shift([t for t in tokens if t["box"][1] > 247], [t for t in following_tokens if t["box"][1] > 247])
            if not shift:
                shift = page_shift(frame, following, top=247, bottom=1138)
            if not shift:
                return None
            origin += shift
            frame, tokens = following, following_tokens
        else:
            return None
        return [text for _, text in sorted(entries)]

    @staticmethod
    def log_stopped(before, after):
        first = before[248:1132:3, 43:665:3].astype(np.int16)
        second = after[248:1132:3, 43:665:3].astype(np.int16)
        return float(np.mean(abs(first - second))) < .7

    def growth_history(self):
        if self._history is not None:
            return self._history
        if not self.lesson and self.play_log and any("応援が付与" in entry for entry in self.play_log):
            return self.play_log
        roi = [25, 105, 666, 1030]
        if self.lesson:
            frame, tokens = self.open_battle_log()
            if frame is None:
                return None
        else:
            frame = self.tap(463, 1200)
            tokens = self.ocr(frame, roi)
        if not self.lesson and not score_heading(tokens, minimum=0):
            return None
        try:
            for _ in range(24):
                first = next((t for t in tokens if log_turn(t["text"]) == 1), None)
                if first:
                    self._history = self.play_log_rows(frame, tokens, first["box"][1] + 31, roi, include_previous=True)
                    return self._history
                if not self.swipe(550, 412, 1020, duration=550):
                    return None
                following = self.shot()
                if self.log_stopped(frame, following):
                    return None
                frame, tokens = following, self.ocr(following, roi)
        finally:
            if not self.tasker.stopping:
                self.tap(360, 1160)
        return None

    def read_lesson_score(self):
        """按完整课程日志中的实际参数变化累计得分，课程外的总属性不计入。"""
        history = self.growth_history()
        if history is None:
            return None
        score = 0
        for text in history:
            text = unicodedata.normalize("NFKC", text).replace(",", "").replace(" ", "")
            match = re.fullmatch(r"(?:パラメータ|ボーカル|ダンス|ビジュアル|Vo\.?|Da\.?|Vi\.?)(\d+)[→⇒](\d+)", text)
            if match:
                delta = int(match[2]) - int(match[1])
                if delta < 0:
                    return None
                score += delta
            elif re.match(r"^(?:パラメータ|ボーカル|ダンス|ビジュアル)(?:\d|[+＋])", text):
                return None
        return score

    def correlate_pile_growth(self, piles, details, directory):
        """成长面板可能合并同类数值，用实际日志与 master 还原原始效果。"""
        if not piles:
            return
        cards = [card for pile in piles.values() for card in pile]
        keys = [(card["id"], card["u"]) for card in cards]
        active = details.get("enchant_names", {})
        references = enchant_growths(directory)
        intrinsic = card_growth_triggers(directory)
        definitions = card_rows(directory)
        needs_history = any(card.get("g") and definitions.get(key, {}).get("produceCardStatusEnchantId") in intrinsic
                            or card.get("unresolved_description") for card, key in zip(cards, keys))
        needs_count = any((intrinsic.get(definitions.get(key, {}).get("produceCardStatusEnchantId")) or [""])[0]
                          .startswith("e_trigger-exam_stance_change_count_interval-") for key in keys)
        if not needs_history and not needs_count:
            return
        log = self.play_log if details["turn"] == 1 and self.play_log is not None else self.growth_history()
        counts = observed_stance_changes(log, details.get("stance"), by_stance=True)
        count = sum(counts.values()) if counts is not None else None
        if count is not None:
            details["stance_changes"] = count
            details["stance_counts"] = counts
        events = {}
        events_at = {}
        source = None
        card_source = None
        changed_stance = False
        for position, entry in enumerate(log or ()):
            name = effect_text(entry)
            if name in active and len(active[name]) == 1:
                source = references.get(active[name][0])
                continue
            if action := re.fullmatch(r"(スキルカード|Pアイテム|Pドリンク)[「『](.+)[」』]", name):
                source = None
                changed_stance = False
                source_keys = self.cards.get(normalize_name(action[2]), ())
                card_source = next(iter(source_keys)) if action[1] == "スキルカード" and len(source_keys) == 1 else None
                continue
            if name.endswith("が付与"):
                source = None
            if name.startswith("指針") and ("に変化" in name or "→" in name):
                source = None
                changed_stance = True
            if grow := re.search(r"[「『]([^」』]+)[」』]を成長$", entry):
                targets = self.cards.get(normalize_name(grow[1]), ())
                if len(targets) != 1:
                    continue
                key = next(iter(targets))
                effects = {(source[0],)} if source else growth_candidates(directory, key, card_source, changed_stance)
                events.setdefault(key, []).append(effects)
                events_at.setdefault(key, []).append((position, effects))

        for card, key in zip(cards, keys):
            if keys.count(key) != 1:
                continue
            recorded = events.get(key, [])
            shown = card.get("g")
            if shown and not log and definitions.get(key, {}).get("produceCardStatusEnchantId") in intrinsic:
                card["unresolved_growth"] = card.pop("g")
                continue
            if shown and recorded:
                if result := reconcile_growth(directory, shown, recorded):
                    card["g"] = result
                else:
                    card["unresolved_growth"] = card.pop("g")
                continue
            if not recorded or not all(len(event) == 1 for event in recorded) or card.get("unresolved_customization"):
                continue
            looks = card.get("unresolved_description")
            ids = [item for event in recorded for item in next(iter(event))]
            amounts = {grow_id: amount for grow_id, amount in references.values()}
            if isinstance(looks, str):
                looks = [looks]
            if not isinstance(looks, list) or not ids or any(gid not in amounts for gid in ids):
                continue
            base = card_description_index(directory).get(key)
            amount = sum(amounts[effect] for effect in ids)
            # 图标常被 OCR 读作 R、D 或 7。原文和数值均已由日志独立核对。
            if base and any(re.fullmatch(re.escape(base) + r"(?:[^\d+−-]{1,3}|7)" + str(amount), look) for look in looks):
                # 同一触发效果多次执行时，牌面只显示合计；保留已逐次核实的原始效果。
                del card["unresolved_description"]
                card.update(c=[], g=ids)

        if log and self.play_log and list(log[-len(self.play_log):]) == list(self.play_log):
            # 留下本回合的动作后成长证据，用于恢复当时打出的版本。
            self._turn_growth = (len(log) - len(self.play_log), events_at)

    def read_played_variants(self, cards, piles, entries):
        """日志证明已打出，且当前有唯一牌面证据时恢复已用牌版本。"""
        if not piles or entries is None:
            return
        for card in cards:
            key = card["id"], card["u"]
            matches = [c for pile in piles.values() for c in pile if (c["id"], c["u"]) == key]
            if len(matches) != 1 or not any(matches[0] is c for pile in ("grave", "lost") for c in piles[pile]):
                continue
            current = matches[0]
            if current.get("c") is None or current.get("g") is None:
                continue
            # 具体指向该卡或无指定目标的成长记录需要回到实际出牌快照核对。
            if any("成長" in entry and (
                not (target := re.search(r"[「『](.+?)[」』]", entry))
                or key in self.cards.get(normalize_name(target[1]), ())
            ) for entry in entries):
                evidence = getattr(self, "_turn_growth", None)
                if evidence is None:
                    continue
                offset, events = evidence
                plays = [i for i, text in enumerate(entries)
                         if (m := re.fullmatch(r"スキルカード[「『](.+)[」』]", effect_text(text)))
                         and key in self.cards.get(normalize_name(m[1]), ())]
                if len(plays) != 1:
                    continue
                later = [choices for i, choices in events.get(key, ()) if i > offset + plays[0]]
                # 单次成长可能同时含固有效果。只剥离顺序和来源都确定的后缀。
                if not later or any(len(choices) != 1 for choices in later):
                    continue
                suffix = [gid for choices in later for gid in next(iter(choices))]
                if not suffix or current["g"][-len(suffix):] != suffix:
                    continue
                card.update(c=list(current["c"]), g=current["g"][:-len(suffix)])
                continue
            card.update(c=current["c"], g=current["g"])

    @staticmethod
    def growth_button(frame, y):
        # 同一张卡可有多个并排的成长图标。实际彩色图标比整行中心更可靠。
        top = y + 33
        image = frame[top:y + 104, 214:506]
        colors = np.ptp(image, axis=2) > 70
        columns = np.count_nonzero(colors, axis=0)
        hits = columns >= 13
        edges = np.flatnonzero(np.diff(np.r_[False, hits, False]))
        shapes = [(left, right) for left, right in zip(edges[::2], edges[1::2]) if 10 <= right - left <= 65]
        if not shapes:
            return 360, y + 68
        left, right = min(shapes, key=lambda span: abs((span[0] + span[1]) / 2 - 146))
        points = np.flatnonzero(np.count_nonzero(colors[:, left:right], axis=1) >= 6)
        center = int(np.median(points)) if len(points) else 35
        return 214 + (left + right) // 2, top + center

    def observe_pile_growth(self, frame, tokens, origin, entries, known, directory):
        """卡面下方的「成長効果」入口展示已经生效的成长。"""
        badges = [(t["box"], effect_text(t["text"]), False) for t in tokens
                  if effect_text(t["text"]) in ("成長効果", "カスタマイズ効果", "カスタマイズ") and t["box"][0] < 185]
        # 大区域 OCR 偶尔把图标脚注一起漏掉。检测卡图下方的绿色标记后补读局部标签。
        green = frame[110:936, 42:84].astype(np.int16)
        green = (green[..., 1] - green[..., 2] > 28) & (green[..., 1] - green[..., 0] > 13) & (green[..., 1] > 138)
        hits = np.count_nonzero(green, axis=1) >= 8
        edges = np.flatnonzero(np.diff(np.r_[False, hits, False]))
        for top, bottom in zip(edges[::2], edges[1::2]):
            y = 110 + int(top)
            if not (9 <= bottom - top <= 42) or any(abs(box[1] - y) < 38 for box, _, _ in badges):
                continue
            card_top = max((pos - origin for pos, row in entries if row[0] == "card" and pos <= origin + y), default=-400)
            if not 115 <= y - card_top <= 310:
                continue
            found = self.ocr(frame, [55, max(y - 13, 105), 136, 51])
            badge = next((t["box"] for t in found if "成長効果" in effect_text(t["text"])), None)
            if badge:
                badges.append((badge, "成長効果", False))
        for token in tokens:
            x, y, width, _ = token["box"]
            if not (217 <= x <= 460 and width <= 100 and re.fullmatch(r"消[費背].{0,4}", effect_text(token["text"]))):
                continue
            card_top = max((pos - origin for pos, row in entries if row[0] == "card" and pos <= origin + y), default=-400)
            if 145 <= y - card_top <= 320 and not any(card_top < box[1] <= y + 20 for box, _, _ in badges):
                # 消費图标脚注可作点击定位。只有实际打开并识别出成长详情才读入状态。
                badges.append((token["box"], "成長効果", True))
        for (x, y, w, h), label, icon in badges:
            category = "g" if label == "成長効果" else "c"
            title = max((pos for pos, row in entries if pos < origin + y and row[0] == "card"), default=None)
            if title is None or origin + y - title > 320 or any(kind == category and abs(pos - title) <= 12 and value is not None for (pos, kind), value in known.items()):
                continue
            # 成长图标在卡片效果栏中央。标签文字和卡图本身可能打开普通卡详情。
            if icon:
                button = (x + w // 2, y + h + 12)
            else:
                button = self.growth_button(frame, y) if category == "g" else (x + w // 2, y + h // 2)
            if button[1] >= 934:
                continue
            icon_strip = frame[button[1] - 29:button[1] + 61, 205:538]
            fingerprint = hashlib.sha256(icon_strip.tobytes()).digest() if category == "g" and icon_strip.shape == (90, 333, 3) else None
            if fingerprint is not None and fingerprint in self.growth_icons:
                known[title, category] = list(self.growth_icons[fingerprint])
                continue
            popup = self.tap(*button)
            header = self.ocr(popup, [38, 28, 300, 74])
            if any(label in t["text"] for t in header):
                try:
                    popup_tokens = self.ocr(popup, [124, 138, 540, 970])
                    known[title, category] = growth_popup_rows([*header, *popup_tokens], directory, label)
                    if fingerprint is not None and known[title, category]:
                        self.growth_icons[fingerprint] = tuple(known[title, category])
                finally:
                    closed = self.tap(360, 1180)
            elif any("スキルカード詳細" in t["text"] for t in self.ocr(popup, [26, 101, 390, 95])):
                known[title, category] = None
                closed = self.tap(360, 1160)
            else:
                known[title, category] = None
                closed = popup
            if not PILE_TITLE.search("".join(t["text"] for t in self.ocr(closed, [21, 15, 350, 73]))):
                raise RuntimeError("无法返回牌区详情")
            closed_tokens = self.ocr(closed, [20, 105, 680, 895])
            delta = anchored_shift(tokens, closed_tokens, minimum_anchors=2)
            reverse = anchored_shift(closed_tokens, tokens, minimum_anchors=2) if delta is None else None
            offset = delta if delta is not None else -reverse if reverse is not None else page_shift(frame, closed)
            if offset is None:
                saved = self.pile_rows(tokens)
                current = self.pile_rows(closed_tokens)
                same = sum(any(old == new and abs(y1 - y2) <= 8 for y2, new in current) for y1, old in saved)
                if same >= 2 and same == len(saved) == len(current):
                    offset = 0
            if offset is None or abs(offset) > 8:
                return closed, offset
            frame = closed
        return frame, 0

    def pile_rows(self, tokens):
        entries = []
        for token in tokens:
            x, y, _, h = token["box"]
            if token["confidence"] < .7 or y < 109 or y + h > 995:
                continue
            text = unicodedata.normalize("NFKC", token["text"]).replace(" ", "")
            # 分区图标可能被识别为不同符号。只允许一个非文字前缀，仍严格核对完整区名、位置和数量。
            heading = re.fullmatch(r"[^\w()]?(\w+)\((\d+)(?:/\d+)?\)", text)
            if heading and heading[1] in ZONES and x < 115:
                entries.append((y, ("zone", ZONES[heading[1]], int(heading[2]))))
            if 178 <= x <= 204:
                keys = self.cards.get(normalize_name(text), ())
                if len(keys) == 1:
                    entries.append((y, ("card", *next(iter(keys)))))
        return entries

    def reread_pile_titles(self, pages, entries, totals, piles):
        """只重读计数不符区段已有的截图，保留全尺寸 OCR 误漏的卡名。"""
        known = sorted((pos, row[1]) for pos, row in entries if row[0] == "zone")
        additions = []
        for i, (heading, key) in enumerate(known):
            if len(piles.get(key, ())) >= totals[key]:
                continue
            upper = heading + 30
            lower = known[i + 1][0] if i + 1 < len(known) else pages[-1][0] + 940
            for origin, frame in pages:
                a = max(0, upper - origin - 105)
                b = min(len(frame), lower - origin - 105)
                if b - a < 30:
                    continue
                sample = np.pad(frame[a:b], ((10, 10), (16, 16), (0, 0)), constant_values=255)
                for token in self.ocr(sample, [0, 0, sample.shape[1], len(sample)]):
                    x, y, _, _ = token["box"]
                    if not 16 <= x <= 53 or token["confidence"] < .75:
                        continue
                    keys = self.cards.get(normalize_name(token["text"]), ())
                    if len(keys) != 1:
                        continue
                    row = ("card", *next(iter(keys)))
                    pos = origin + 105 + a + y - 10
                    if upper <= pos < lower and not any(old == row and abs(pos - p) <= 15 for p, old in (*entries, *additions)):
                        additions.append((pos, row))
        return additions

    def resolve_pile_card(self, card, badges, directory, pages, page_tokens, top, bottom):
        """先复用已核实的弹窗和整页文字，证据不足时才对单张卡重新识别。"""
        grows = badges.get("g", [])
        custom = []
        if "c" in badges:
            custom = observed_customizations(card, badges["c"], directory) if badges["c"] else None
        resolved = grows is not None and custom is not None
        if resolved and (grows or custom):
            card.update(c=custom, g=grows)
            return
        expected = card_description_index(directory).get((card["id"], card["u"]))
        if not badges and self.page_matches_card(page_tokens, top, bottom, expected):
            card.update(c=[], g=[])
            return
        matched, description = self.read_card_description(pages, top, bottom, expected)
        if resolved and matched:
            card.update(c=custom, g=grows)
        else:
            card["unresolved_description"] = description
            if custom is None:
                card["unresolved_customization"] = True

    @staticmethod
    def page_matches_card(page_tokens, top, bottom, expected):
        """仅复用同页完整卡面内的高置信正文，跨界、截断或数值不符时交回裁片复核。"""
        if not expected:
            return False
        for origin, tokens in page_tokens:
            if not origin + 105 <= top < bottom <= origin + 940:
                continue
            body = []
            for token in tokens:
                x, y, w, h = token["box"]
                y += origin
                if x + w <= 185 or y + h <= top or y >= bottom:
                    continue
                if x < 185 or x + w > 694 or y < top or y + h > bottom or token.get("confidence", 0) < .9:
                    return False
                body.append(token)
            raw = "".join(text for _, text in panel_lines(body))
            return (re.findall(r"\d+", unicodedata.normalize("NFKC", raw)) == re.findall(r"\d+", expected)
                    and card_description(raw) == expected)
        return False

    def read_card_description(self, pages, top, bottom, expected):
        slices = []
        for origin, frame in pages:
            if origin + 105 <= top and bottom <= origin + 940:
                slices = [frame[top - origin - 105:bottom - origin - 105, 10:]]
                top = bottom
                break
        while top < bottom:
            page = next(((origin, frame) for origin, frame in reversed(pages) if origin + 105 <= top < origin + 940), None)
            if page is None:
                return None, ""
            origin, frame = page
            end = min(bottom, origin + 940)
            slices.append(frame[top - origin - 105:end - origin - 105, 10:])
            top = end
        tile = np.ascontiguousarray(np.concatenate(slices))
        tile = np.pad(tile, ((12, 12), (12, 12), (0, 0)), constant_values=255)
        def read(view):
            tokens = self.ocr(view, [0, 0, view.shape[1], len(view)])
            return card_description("".join(s for _, s in panel_lines(tokens)))

        original = read(tile)
        if matches_card_description(original, expected):
            return True, original
        # 白底正文的彩色效果图标会偶尔被认成字符，尝试用白色去除高亮图标后重读。
        masked = tile.copy()
        mask = (np.ptp(masked, axis=2) > 80) & (masked.max(axis=2) > 195)
        masked[mask] = 255
        filtered = read(masked)
        if matches_card_description(filtered, expected):
            return True, filtered
        # 仅擦除形状完整的小图标，连同灰色星形项目符号一起清除，避免图标边缘
        # 残留被 OCR 拼成数值。正文的数字不替换，最终仍须完整吻合 master。
        without_icons = read(clear_effect_icons(tile))
        views = [original, filtered, without_icons]
        return matches_card_description(views, expected), views

    @staticmethod
    def last_pile_card_bottom(pages, title_top):
        for origin, frame in reversed(pages):
            top = title_top - origin - 105
            if 0 <= top < len(frame) - 64:
                white = np.mean(np.all(frame[:, -20:] > 235, axis=2), axis=1) >= .6
                trailing = np.flatnonzero(white[1:] & ~white[:-1])
                ending = np.flatnonzero(white[:-1] & ~white[1:])
                card_start = max((y for y in trailing if y <= top + 4), default=0)
                found = [y for y in ending if y > top + 63 and np.mean(white[card_start:y]) > .94]
                if found:
                    return origin + 105 + found[0]
        return None

    @staticmethod
    def pile_view_button(frame):
        """在右侧白色切换钮内区分四格和两行图标，按钮纵坐标随界面布局定位。"""
        area = frame[340:995, 620:680].astype(np.int16)
        gray = area.mean(axis=2)
        ink = (gray > 55) & (gray < 180) & (np.ptp(area, axis=2) < 30)
        seen = np.zeros(ink.shape, dtype=bool)
        components = []
        for y, x in zip(*np.nonzero(ink)):
            if seen[y, x]:
                continue
            stack, points = [(y, x)], []
            seen[y, x] = True
            while stack:
                cy, cx = stack.pop()
                points.append((cy, cx))
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < len(ink) and 0 <= nx < ink.shape[1] and ink[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            ys, xs = np.array(points).T
            box = (int(xs.min()) + 620, int(ys.min()) + 340, int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1))
            if len(points) >= 15 and 5 <= box[2] <= 29 and 5 <= box[3] <= 13:
                components.append(box)
        rows = []
        for box in sorted(components, key=lambda box: (box[1], box[0])):
            x, y, w, h = box
            if 17 <= w <= 29:
                rows.append((x, y, w, h, "detail"))
            elif 5 <= w <= 13:
                for bx, by, bw, bh in components:
                    if 5 <= bw <= 13 and 1 <= bx - x - w <= 7 and abs(y - by) <= 2 and abs(h - bh) <= 2:
                        rows.append((x, min(y, by), bx + bw - x, max(y + h, by + bh) - min(y, by), "grid"))
        matches = []
        for x, y, w, h, mode in rows:
            for bx, by, bw, bh, other in rows:
                if mode != other or abs(x - bx) > 2 or abs(w - bw) > 2 or not 1 <= by - y - h <= 7:
                    continue
                cx, cy = x + w // 2, (y + by + bh) // 2
                capsule = frame[cy - 17:cy + 18, cx - 35:cx + 36]
                if capsule.shape == (35, 71, 3) and np.mean(np.all(capsule > 225, axis=2)) >= .72:
                    matches.append((mode, cx, cy))
        return matches[0] if len(matches) == 1 else None

    def detail_pile_view(self, frame):
        """只在确认紧凑视图后切换；切换后等待两行图标，失败不进入牌区翻页。"""
        for attempt in range(3):
            button = self.pile_view_button(frame)
            if button and button[0] == "detail":
                return frame
            if button and attempt < 2:
                frame = self.tap(*button[1:])
            # 给按钮切换动画一次稳定机会，避免重复点击将视图切回。
            for _ in range(3):
                if not wait_running(self.tasker, .25):
                    raise InterruptedError("读取牌区时停止")
                frame = self.shot()
                button = self.pile_view_button(frame)
                if button and button[0] == "detail":
                    return frame
        self.pile_failure = {"reason": "未能切换到技能卡详细列表"}
        return None

    def pile_start(self, frame):
        """回到列表顶部；没有显示的前置保留区须经顶部与滚动边界共同确认。"""
        self.pile_empty_evidence = {}
        previous = None
        for _ in range(24):
            tokens = self.ocr(frame, [20, 105, 680, 895])
            rows = sorted(self.pile_rows(tokens))
            if any(row[:2] == ("zone", "hold") for _, row in rows):
                return frame
            if previous is not None and effect_page_unchanged(previous, tokens):
                # 部分界面隐藏空的保留区。只有向上滚动已到边界，且手札标题确在
                # 内容区顶端、其前没有卡牌时，才能确认前置保留区为空。
                if rows and rows[0][1][:2] == ("zone", "hand") and 109 <= rows[0][0] <= 155:
                    self.pile_empty_evidence["hold"] = {
                        "source": "hidden_zone_at_list_top", "first_zone": "hand",
                        "heading_y": rows[0][0], "verified_scroll_boundary": True,
                    }
                    return frame
                break
            previous = tokens
            if not self.swipe(540, 320, 850, duration=540):
                break
            frame = self.shot()
        self.pile_failure = {"reason": "未确认牌区列表顶部"}
        return None

    def read_piles(self, directory=None, *, opening_grid=None):
        self.pile_failure = None
        frame = self.tap(557, 1200)
        def words(roi):
            return "".join(t["text"] for t in self.ocr(frame, roi))
        for _ in range(8):
            if PILE_TITLE.search(words([16, 16, 400, 82])):
                break
            if not wait_running(self.tasker, .2):
                raise InterruptedError("等待牌区详情时停止")
            frame = self.shot()
        else:
            self.pile_failure = {"reason": "未确认持有技能卡面板"}
            return None
        panel_open = True
        try:
            if opening_grid is not None and not self.lesson and (self.pile_view_button(frame) or (None,))[0] == "grid":
                piles = opening_grid.read(self, frame, page_shift)
                if piles is not None:
                    return piles
                if self.tasker.stopping:
                    raise InterruptedError("读取缩略图时停止")
                # 回退前重新确认面板，避免在战斗主画面切换视图或点击关闭。
                frame = self.shot()
                panel_open = bool(PILE_TITLE.search(words([16, 16, 400, 82])))
                if not panel_open:
                    self.pile_failure = {"reason": "缩略图读取后未确认持有技能卡面板"}
                    return None
            frame = self.detail_pile_view(frame)
            if frame is None:
                return None
            frame = self.pile_start(frame)
            if frame is None:
                return None
            entries = [(0, ("zone", zone, 0)) for zone in self.pile_empty_evidence]
            origin = 0
            pages = []
            page_tokens = []
            observed_grows = {}
            reread = False
            for _ in range(48):
                tokens = self.ocr(frame, [20, 105, 680, 895])
                for y, entry in self.pile_rows(tokens):
                    if not any(e == entry and abs(pos - (origin + y)) <= 40 for pos, e in entries):
                        entries.append((origin + y, entry))
                if directory is not None:
                    pages.append((origin, frame[105:940, 175:694].copy()))
                    page_tokens.append((origin, tokens))
                    following, offset = self.observe_pile_growth(frame, tokens, origin, entries, observed_grows, directory)
                    if offset is None:
                        # 关闭子弹窗的过渡帧可能还没恢复列表，重截图后复核同一页。
                        if not wait_running(self.tasker, .35):
                            raise InterruptedError("读取牌区时停止")
                        following = self.shot()
                        retry = self.ocr(following, [20, 105, 680, 895])
                        offset = anchored_shift(tokens, retry, minimum_anchors=2)
                        if offset is None:
                            offset = page_shift(frame, following)
                        if offset is None:
                            self.pile_failure = {"reason": "成长详情关闭后无法对齐牌区", "offset": origin}
                            return None
                    if offset:
                        origin += offset
                        frame = following
                        continue
                    frame = following
                totals, piles, current = {}, {}, None
                positions = sorted(entries)
                bounds = []
                for i, (y, (kind, key, value)) in enumerate(positions):
                    if kind == "zone":
                        if key in totals:
                            self.pile_failure = {"reason": "牌区标题重复", "zone": key}
                            return None
                        totals[key], piles[key], current = value, [], key
                    elif current:
                        card = {"id": key, "u": value}
                        piles[current].append(card)
                        if directory is not None:
                            if i + 1 < len(positions):
                                bottom = positions[i + 1][0] - 9
                            else:
                                bottom = self.last_pile_card_bottom(pages, y)
                            bounds.append((card, y, bottom))
                complete = set(totals) == set(ZONES.values()) and all(len(piles[k]) == n for k, n in totals.items())
                if (directory is not None and not reread and not complete and set(totals) == set(ZONES.values())
                        and all(len(piles[k]) <= n for k, n in totals.items())):
                    reread = True
                    extra = self.reread_pile_titles(pages, entries, totals, piles)
                    if extra:
                        entries.extend(extra)
                        continue
                if complete and all(bottom is not None and bottom <= origin + 940 for _, _, bottom in bounds):
                    for card, title, bottom in bounds:
                        top = title + 34
                        if bottom <= top:
                            continue
                        badges = {}
                        for (pos, kind), value in observed_grows.items():
                            if abs(pos - title) <= 12 and (kind not in badges or value is not None):
                                badges[kind] = value
                        self.resolve_pile_card(card, badges, directory, pages, page_tokens, top, bottom)
                    return piles
                if self.tasker.stopping:
                    raise InterruptedError("读取牌区时停止")
                if not self.swipe(540, 845, 615, duration=540):
                    self.pile_failure = {"reason": "牌区翻页失败", "counts": totals}
                    return None
                following = self.shot()
                shift = page_shift(frame, following)
                if not shift:
                    # 两帧内容变动较大时先给列表一次稳定机会，再用文字行对齐。
                    if not wait_running(self.tasker, .35):
                        raise InterruptedError("读取牌区时停止")
                    following = self.shot()
                    following_tokens = self.ocr(following, [20, 105, 680, 895])
                    shift = anchored_shift(tokens, following_tokens, minimum_anchors=2)
                    if not shift:
                        expected_shift = pile_scroll_shift(frame, following)
                        shift = page_shift(frame, following, expected=expected_shift)
                if not shift:
                    self.pile_failure = {"reason": "牌区未对齐或已到页底", "counts": totals,
                                         "recognized": {k: len(v) for k, v in piles.items()}}
                    return None
                origin += shift
                frame = following
        finally:
            if panel_open and not self.tasker.stopping:
                self.tap(360, 1160)
        self.pile_failure = {"reason": "超过最大牌区翻页次数"}
        return None
