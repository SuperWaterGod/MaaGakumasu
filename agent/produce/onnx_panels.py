"""读取试镜回合与持有卡详情页；按画面重叠对齐翻页，用分区张数核对完整性。"""


import numpy as np
from utils.task_control import wait_running, click_running

from .state import normalized_image


def page_shift(before, after, *, top=110, bottom=990, grid=False, rebound=0):
    """在图标和卡名区域比较重叠内容；重复卡导致偏移不唯一时拒绝拼接。"""
    # 缩略图末页可能只剩一行重叠，奇数像素位移也要逐像素对齐。
    step = 1 if grid else 2

    def strip(frame):
        return frame[top:bottom:step, 46:570:4*step, 1].astype(np.int16)
    first, second = strip(before), strip(after)
    scores = []
    for dy in range(-(rebound // step), min(481 if grid else 351, len(first) - 80 // step)):
        a, b = (first[dy:], second[:len(first) - dy]) if dy >= 0 else (first[:dy], second[-dy:])
        mask = (abs(np.diff(a, axis=1)) > 35) | (abs(np.diff(b, axis=1)) > 35)
        if mask.sum() < 70:
            continue
        diff = abs(a[:, 1:] - b[:, 1:])[mask]
        scores.append((float(np.minimum(diff, 100).mean()), dy * step))
    if not scores:
        return None
    score, shift = min(scores)
    other = min((s for s, d in scores if abs(d - shift) > 8), default=100)
    return shift if score < 28 and other > score + 3 else None


class ExamPanels:
    """只操作开场面板，依据图标、滚动位移及固定区域定位。"""

    def __init__(self, context):
        self.context = context
        self.tasker = context.tasker
        self.screen_size = None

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

    def close_effects(self):
        box = self.panel_close_button(self.shot())
        if box:
            x, y, w, h = box
            self.tap(x + w // 2, y + h // 2)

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
            return self.shot()

        def content(frame):
            return frame[20:bottom, 40:681]

        def stopped(before, after):
            a, b = content(before), content(after)
            # 卡片外的舞台仍在播放动画，只比较白卡区域，同时核对上下边界。
            left, right = (np.all(page[:, 9] > 252, axis=1) for page in (a, b))
            rows = left & right
            return rows.sum() >= 70 and (left ^ right).sum() <= 5 and np.mean(abs(a[rows, 17:-28].astype(float) - b[rows, 17:-28])) < 1.4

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
            if stopped(frame, following):
                break
            delta = page_shift(frame, following, top=20, bottom=bottom, grid=True, rebound=8)
            if delta is None:
                raise RuntimeError("详情列表滚动重叠不唯一")
            if delta < 0:
                break
            frame = following
            if delta == 0:
                continue
            # 滚动前后可能有一像素取整差。优先在白卡间隙拼接，避免切断图标和数字。
            page = content(frame)
            overlap = len(page) - delta
            gaps = np.flatnonzero((combined[-overlap:, 9].min(1) <= 252) & (page[:overlap, 9].min(1) <= 252))
            tail = overlap - int(gaps[-1]) if gaps.size else 0
            combined = np.concatenate((combined[:len(combined) - tail], page[overlap - tail:]))
        else:
            raise RuntimeError("详情列表未能确认首尾")
        if np.all(combined[0, 9] > 252):
            raise RuntimeError("详情首项标题被截断")
        return combined

    def read_panel(self, x, y, parse):
        """状态和道具共用白卡列表。读数不完整时只在当前面板复核一次。"""
        frame = self.tap(x, y)
        for _ in range(8):
            if self.panel_close_button(frame) is not None:
                break
            if not wait_running(self.tasker, .2):
                raise InterruptedError("读取详情列表时停止")
            frame = self.shot()
        else:
            raise RuntimeError("未确认详情列表")
        try:
            try:
                return parse(self.read_panel_sheet(frame, bottom=690))
            except ValueError:
                frame = self.shot()
                if not self.panel_close_button(frame):
                    raise
                return parse(self.read_panel_sheet(frame, bottom=690))
        finally:
            if not self.tasker.stopping:
                self.close_effects()

    @staticmethod
    def pile_view_button(frame):
        """在右侧白色切换钮内区分四格和两行图标，按钮纵坐标随界面布局定位。"""
        area = frame[340:995, 620:680].astype(np.int16)
        gray = area.mean(axis=2)
        ink = (gray > 55) & (gray < 180) & (np.ptp(area, axis=2) < 30)
        from .rewards import components

        boxes = [(int(x)+620, int(y)+340, int(w), int(h)) for (x, y, w, h), size in components(ink)
                 if size >= 15 and 5 <= w <= 29 and 5 <= h <= 13]
        rows = []
        for box in sorted(boxes, key=lambda box: (box[1], box[0])):
            x, y, w, h = box
            if 17 <= w <= 29:
                rows.append((x, y, w, h, "detail"))
            elif 5 <= w <= 13:
                for bx, by, bw, bh in boxes:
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
