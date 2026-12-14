"""试镜首回合的四列缩略图。仅用于允许缺少成长和改造信息的旁路观测。"""

import re
import unicodedata
from collections import Counter

import numpy as np

from .catalog import normalize_name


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

    def identify(self, frame, x, y):
        tile = frame[y:y+self.size, x:x+self.size]
        if tile.shape != (self.size, self.size, 3) or np.mean(tile[43:97, 43:97] > 249) > .995:
            return None
        hit = self.icons.lookup(frame, (x, y, self.size, self.size), "skill_card", allow_unverified_variant=True)
        if not hit or hit["similarity"] < .80:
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
        else:
            return None
        return next(((key, u) for key, u in versions if u == level), None)

    def _counts(self, panel, frame):
        rows = panel.pile_rows(panel.ocr(frame, [20, 402, 324, 285]))
        counts = sorted((y, row[1], row[2]) for y, row in rows if row[0] == "zone")
        if len(counts) != 2:
            return None
        (y, zone, n), (dy, other, deck) = counts
        if (zone, other) != ("hand", "deck") or not 405 <= y <= 425 or not 620 <= dy <= 640:
            return None
        if n != len(self.hand) or not 1 <= n <= 4 or not 1 <= deck <= 48:
            return None
        totals = set()
        for token in panel.ocr(frame, [52, 1010, 270, 70]):
            text = unicodedata.normalize("NFKC", token["text"]).replace(" ", "")
            match = re.fullmatch(r"(?:スキルカード|技能卡|技能牌)\((\d+)\)", text)
            if match and token["confidence"] >= .85:
                totals.add(int(match[1]))
        return deck if totals == {n + deck} else None

    def read(self, panel, frame, page_shift):
        """首屏核对标题、总数和起手，后续按实际滚动距离拼接，允许每页一次加载补读。"""
        self.swipes = 0
        self.reason = None
        count = self._counts(panel, frame)
        if count is None:
            self.reason = "手牌、山札或总数不一致"
            return None
        expected = Counter((key, level - int(mark)) for (key, level), mark in zip(self.hand, self.support, strict=True))
        deck = []
        origin = 0
        for page in range(7):
            start = len(deck)
            for attempt in range(2):
                if attempt:
                    retry = panel.shot()
                    if page == 0:
                        if self._counts(panel, retry) != count:
                            self.reason = "补读时牌区标题或数量变化"
                            return None
                    elif page_shift(frame, retry, top=408, bottom=992) != 0:
                        self.reason = "补读时缩略图位置未稳定"
                        return None
                    frame = retry
                    del deck[start:]
                if page == 0:
                    hand = [self.identify(frame, x, 467) for x in self.columns[:len(self.hand)]]
                    # 支援的临时强化可能超过图库最高等级，缩略图显示的是基础版本或最高版本。
                    if Counter(hand) not in (expected, Counter(self.hand)):
                        self.reason = "缩略图与当前起手不符"
                        if not attempt:
                            continue
                        return None
                self.reason = None
                while len(deck) < count:
                    row, col = divmod(len(deck), 4)
                    top = 682 + row * self.pitch - origin
                    if top + self.size > 995:
                        break
                    if top < 404:
                        self.reason = "翻页跨过未读卡牌"
                        return None
                    card = self.identify(frame, self.columns[col], top)
                    if not card:
                        self.reason = f"第 {len(deck)+1} 张山札未确认"
                        break
                    deck.append({"id": card[0], "u": card[1], "source": "grid"})
                if not self.reason:
                    break
                if attempt:
                    return None
            if len(deck) == count:
                hand = [{"id": key, "u": u, "source": "grid"} for key, u in self.hand]
                return {"deck": deck, "hand": hand, "grave": [], "hold": [], "lost": []}
            if page == 6 or not panel.swipe(540, 867, 645, duration=540):
                self.reason = "缩略图翻页达到上限或中断"
                return None
            self.swipes += 1
            after = panel.shot()
            shift = page_shift(frame, after, top=408, bottom=992, grid=True)
            if not shift or not 40 <= shift <= 480:
                self.reason = "缩略图翻页无法唯一对齐"
                return None
            origin += shift
            frame = after
