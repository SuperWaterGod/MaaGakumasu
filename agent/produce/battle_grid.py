"""试镜首回合的四列缩略图。按标记补读成长图标。"""

from collections import Counter

import numpy as np
from utils.task_control import wait_running

from .catalog import normalize_name
from .rewards import components
from .exam_vision import number
from .onnx_effects import master_rows
from .onnx_runtime import master_directory


class OpeningGrid:
    """从当前场景独立读取。任何歧义都放弃整份缩略图结果，不能与详情列表混拼。"""

    columns = (47, 207, 368, 529)
    size = 143
    pitch = 154

    def __init__(self, icons, rows, hand, support):
        self.icons = icons
        self.hand = hand
        self.support = support
        self.names = {}
        self.reason = None
        self.swipes = 0
        for row in rows.values():
            keys = [k for k in row.get("game_keys", ()) if k["table"] == "ProduceCard"]
            if len(keys) != 1 or not row.get("name"):
                continue
            name = normalize_name(row["name"]).rstrip("+")
            self.names.setdefault(name, set()).add((keys[0]["id"], keys[0]["upgradeCount"]))

    @staticmethod
    def _plus(tile):
        """只把有明确十字形的彩色加号当作强化证据，不用缺失的加号推断原版。"""
        b, g, r = tile[53:89, 107:142].astype(np.int16).transpose(2, 0, 1)
        ink = (r > 220) & (g < 185) & (r - b > 45)
        return bool(ink.sum(axis=0).max() >= 18 and ink.sum(axis=1).max() >= 18 and 155 <= ink.sum() <= 400)

    def identify(self, frame, x, y, *, in_hand=False):
        tile = frame[y : y + self.size, x : x + self.size]
        if tile.shape != (self.size, self.size, 3) or np.mean(tile[43:97, 43:97] > 249) > 0.995:
            return None
        hit = self.icons.lookup(frame, (x, y, self.size, self.size), "skill_card", allow_unverified_variant=True)
        if not hit or hit["similarity"] < 0.80:
            return None
        name = normalize_name(hit["database_name"])
        base = name.rstrip("+")
        versions = self.names.get(base, ())
        if len({key for key, _ in versions}) != 1:
            return None
        plus = self._plus(tile)
        if hit["variant_verified"]:
            level = len(name) - len(base)
            if plus and not level:
                return None
        elif plus and {level for _, level in versions} == {0, 1}:
            level = 1
        elif in_hand and not plus:
            return next(iter(versions))[0], None
        else:
            return None
        return next(((key, u) for key, u in versions if u == level), None)

    def _opening_hand(self, frame, y):
        """按身份逐张核对。只用剩余的唯一基础等级补全起手，山札仍须独立确认。"""
        hand = [self.identify(frame, x, y, in_hand=True) for x in self.columns[:len(self.hand)]]
        if None in hand or Counter(k for k, _ in hand) != Counter(k for k, _ in self.hand):
            return None
        # 缩略图可能显示支援前的基础等级，也可能与手牌一致。
        if Counter(hand) == Counter(self.hand):
            return hand, self.hand
        display = list(self.hand)
        for i, ((key, _), layers) in enumerate(zip(self.hand, self.support, strict=True)):
            levels = [u for k, u in hand if k == key]
            if not layers and len(levels) == 1 and levels[0] is not None:
                display[i] = key, levels[0]
        bases = Counter((k, u - s) for (k, u), s in zip(display, self.support, strict=True))
        remaining = bases - Counter(hand)
        for i, (key, level) in enumerate(hand):
            if level is None:
                options = [pair for pair in remaining if pair[0] == key and remaining[pair]]
                if len(options) != 1:
                    return None
                hand[i] = options[0]
                remaining[hand[i]] -= 1
        return (hand, display) if Counter(hand) == bases else None

    def _layout(self, frame):
        """先读常规布局，再试上方有空保留栏的布局。以手牌、山札与总数共同确认。"""
        if not 1 <= len(self.hand) <= len(self.columns):
            return None
        total = number(frame, 250, 1031, 42, 33, 16, orange=True)
        for y in (414, 533):
            if number(frame, 134, y, 44, 36, 18) != len(self.hand):
                continue
            deck = number(frame, 134, y + 215, 44, 36, 18)
            if deck and deck <= 48 and total == len(self.hand) + deck:
                return deck, y + 53, y + 215 + 53
        return None

    def read(self, panel, frame, page_shift):
        """首屏核对标题、总数和起手，后续按实际滚动距离拼接，允许每页一次加载补读。"""
        self.swipes = 0
        self.reason = None
        layout = self._layout(frame)
        if layout is None:
            self.reason = "手牌、山札栏位或总数未确认"
            return None
        count, hand_y, deck_y = layout
        deck = []
        marked = []
        origin = 0
        for page in range(7):
            start = len(deck)
            for attempt in range(2):
                if attempt:
                    # 张数先于卡画出现，立即重截仍可能是同一批白底占位图。
                    if not wait_running(panel.tasker, .65):
                        raise InterruptedError("补读牌区时中断")
                    retry = panel.shot()
                    if page == 0:
                        if self._layout(retry) != layout:
                            self.reason = "补读时牌区标题或数量变化"
                            return None
                    elif page_shift(frame, retry, top=408, bottom=992) != 0:
                        self.reason = "补读时缩略图位置未稳定"
                        return None
                    frame = retry
                    del deck[start:]
                    del marked[start:]
                if page == 0:
                    opening = self._opening_hand(frame, hand_y)
                    if not opening:
                        self.reason = "缩略图与当前起手不符"
                        if not attempt:
                            continue
                        return None
                    hand, display = opening
                    marked_hand = [pair for x, pair in zip(self.columns, hand) if self._sprout(frame, x, hand_y)]
                self.reason = None
                while len(deck) < count:
                    row, col = divmod(len(deck), 4)
                    top = deck_y + row * self.pitch - origin
                    if top + self.size > 995:
                        break
                    if top < 404:
                        self.reason = "翻页跨过未读卡牌"
                        return None
                    card = self.identify(frame, self.columns[col], top)
                    if not card:
                        self.reason = f"第 {len(deck) + 1} 张山札未确认"
                        break
                    marked.append(self._sprout(frame, self.columns[col], top))
                    deck.append({"id": card[0], "u": card[1], "source": "grid"})
                if not self.reason:
                    break
                if attempt:
                    return None
            if len(deck) == count:
                hand = [{"id": key, "u": u, "source": "grid"} for key, u in display]
                piles = {"deck": deck, "hand": hand, "grave": [], "hold": [], "lost": []}
                if marked_hand or any(marked):
                    targets = [((card["id"], card["u"]), card) for card, flag in zip(deck, marked, strict=True) if flag]
                    for key, level in marked_hand:
                        hits = [c for c, base in zip(hand, self.support, strict=True) if c["id"] == key and level in (c["u"], c["u"] - base)]
                        if len(hits) != 1 or any(hits[0] is other for _, other in targets):
                            raise ValueError("起手成长标记无法绑定")
                        targets.append(((key, level), hits[0]))
                    self.read_growth(panel, frame, targets, page_shift)
                return piles
            if page == 6:
                self.reason = "缩略图翻页达到上限"
                return None
            # 从列间空隙起滑。仅当确认画面未移动时允许换一处重试。
            for x in (190, 351):
                if not panel.swipe(x, 824, 555, duration=680):
                    raise InterruptedError("缩略图翻页中断")
                self.swipes += 1
                after = panel.shot()
                shift = page_shift(frame, after, top=408, bottom=992, grid=True)
                # 载入时卡画会渐显。首屏三处计数仍在原位时，用新帧作为下一次滑动的基准。
                if shift is None and page == 0 and self._layout(after) == layout:
                    shift = 0
                if shift != 0:
                    break
                frame = after
            if shift is None or shift < 40:
                self.reason = f"缩略图第 {page + 1} 次翻页位移不足或不唯一（{shift}）"
                return None
            origin += shift
            frame = after

    @staticmethod
    def _sprout(frame, x, y):
        """日服 720×1280 缩略图左上角与详情分隔线共用的绿色幼芽。"""
        b, g, r = frame[y - 19 : y + 20, x - 19 : x + 20].astype(np.int16).transpose(2, 0, 1)
        green = (g - r > 28) & (g - b > 13) & (g > 138)
        white = np.minimum(np.minimum(r, g), b) > 225
        return 300 <= green.sum() <= 700 and any(
            19 <= w <= 27 and 14 <= h <= 23 and 135 <= size <= 240 for (_, _, w, h), size in components(white)
        )

    def growth_rows(self, sheet):
        """只读取完整卡片底部的成长图标和独立角标，忽略标题及说明。"""
        white = sheet[110:990, 25:31].min(2).mean(1) > 208
        edges = 110 + np.flatnonzero(np.diff(np.r_[False, white, False]))
        for start, end in zip(edges[::2], edges[1::2]):
            if end - start < 255 or end == 990 or start <= 111:
                continue
            y = end - 118
            if not self._sprout(sheet, 65, y):
                continue
            # 蓝色菱形内，白色上箭头和外侧弧线是两个独立连通域。
            badge = sheet[y + 26 : y + 81, 319:374]
            b, g, r = badge.astype(np.int16).transpose(2, 0, 1)
            if ((b > 215) & (b - r > 120) & (g > 120)).sum() < 800:
                continue
            shapes = [w for (x, y0, w, h), _ in components(badge.min(2) > 225) if x and y0 and x + w < 55 and y0 + h < 55 and abs(w - h) <= 5]
            if not any(13 <= w <= 19 for w in shapes) or not any(32 <= w <= 39 for w in shapes):
                continue
            value = number(sheet, 350, y + 53, 51, 33, 14, outlined=True)
            matches = [
                r["id"]
                for r in master_rows(master_directory(), "ProduceCardGrowEffect")
                if r["effectType"] == 1 and r.get("value") == value and value
            ]
            pair = self.identify(sheet, 36, start + 16)
            if pair and len(matches) == 1:
                yield int(y), pair, matches[0]

    def read_growth(self, panel, frame, targets, page_shift):
        """仅有成长标记时切换详情，按滚动位移去重，逐张核对标记数量。"""
        button = panel.pile_view_button(frame)
        if not button or button[0] != "grid":
            raise ValueError("未确认成长牌的视图切换按钮")
        frame = panel.tap(*button[1:])
        if (panel.pile_view_button(frame) or [None])[0] != "detail":
            raise ValueError("未进入牌区列表")
        found = {}
        for reverse in (True, False):
            origin = 0
            for _ in range(36):
                if not reverse:
                    for y, pair, growth in self.growth_rows(frame):
                        pos = next((p for p in found if abs(p - origin - y) <= 12), origin + y)
                        if found.setdefault(pos, (pair, growth)) != (pair, growth):
                            raise ValueError("成长牌重叠区域不一致")
                    if len(found) >= len(targets):
                        break
                start, end = (545, 785) if reverse else (785, 545)
                if not panel.swipe(540, start, end, duration=540):
                    raise InterruptedError("核对成长牌时中断")
                after = panel.shot()
                images = (after, frame) if reverse else (frame, after)
                shift = page_shift(*images, top=110, bottom=990, grid=True)
                frame = after
                if shift == 0:
                    break
                if not shift:
                    raise ValueError("成长牌列表翻页无法对齐")
                origin += shift
            else:
                raise ValueError("成长牌列表未确认边界")
        rows = list(found.values())
        if len(rows) != len(targets):
            raise ValueError("成长标记与详情数量不一致")
        for pair, card in targets:
            choices = [row for row in rows if row[0] == pair]
            if len(set(choices)) != 1:
                raise ValueError("成长牌实体不唯一")
            rows.remove(choices[0])
            card["g"] = [choices[0][1]]
