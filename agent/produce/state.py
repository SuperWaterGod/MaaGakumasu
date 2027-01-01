"""使用 Maa 原生 OCR 和配置中的绿幕模板读取对局状态。"""

import re
import json
import hashlib
import unicodedata
from pathlib import Path

import numpy as np
from utils.image_io import bgr_image, resize_image

PRODUCE_FRAME_SIZE = (720, 1280)
STATE_FIELDS = ("turns_remaining", "score", "stamina", "genki", "attribute", "attribute_multiplier_percent")
ANOMALY_FIELDS = (
    "stance",
    "stance_stage",
    "full_power_charge",
    "next_stance",
    "transition_after_turns",
    "held_cards_count",
    "held_cards_capacity",
)
STANCE_NAMES = {"strength": "强气", "preservation": "温存", "fullPower": "全力", "none": "通常"}


def _exam_colors(pixels):
    """回合环和属性栏共用声乐、舞蹈、形象的色域。"""
    red, green, blue = pixels.reshape(-1, 3).astype(int).T
    colors = np.zeros(red.size, dtype=int)
    colors[(red > green + 90) & (red > blue + 50) & (blue > green + 30)] = 1
    colors[(blue > red + 100) & (blue > green + 55)] = 2
    colors[(red > blue + 100) & (green > blue + 60) & (red > green + 30)] = 3
    return colors


def _exam_attribute_color(rgb):
    """倍率栏白字占据部分底色，有其他明显属性色时拒绝补读。"""
    colors = _exam_colors(rgb[49:105, 119:194, :3])
    counts = np.bincount(colors, minlength=4)[1:]
    best = counts.argmax()
    if counts[best] > colors.size * .40 and counts.sum() - counts[best] < colors.size * .05:
        return ("Vo", "Da", "Vi")[best]
    return None


def exam_turn_ring(rgb, remaining, attribute):
    """从十二点顺时针读取试镜回合环；最后一个彩色扇区对应当前回合。"""
    if not isinstance(remaining, int) or remaining < 1 or attribute not in ("Vo", "Da", "Vi"):
        return None
    angles = np.radians(np.arange(360))

    def sample(radius):
        x = np.rint(62 + radius * np.sin(angles)).astype(int)
        y = np.rint(90 - radius * np.cos(angles)).astype(int)
        return rgb[y, x, :3]

    ring = _ring_schedule(_exam_colors(sample(40)), remaining, attribute)
    if ring:
        return ring
    # 动画可能遮挡外圈。仅在两个内圈的日程与当前属性均一致时补读。
    inner = _ring_schedule(_ring_colors(sample(37)), remaining, attribute)
    if inner and inner == _ring_schedule(_ring_colors(sample(38)), remaining, attribute):
        return inner
    return None


def _ring_colors(pixels):
    colors = _exam_colors(pixels)
    # 白色动画扫过回合环时仍保留扇区色相。仅在环内补读，灰白间隔和指针保持无色。
    red, green, blue = pixels.astype(int).T
    light = (colors == 0) & (pixels.max(axis=1) >= 225)
    colors[light & (red - green >= 18) & (red - blue >= 10) & (blue - green >= 4)] = 1
    colors[light & (blue - red >= 18) & (blue - green >= 10) & (green - red >= 4)] = 2
    colors[light & (red - blue >= 18) & (green - blue >= 10) & (red - green >= 4)] = 3
    return colors


def _ring_schedule(colors, remaining, attribute):
    matches = []
    for total in range(remaining, 31):
        # 避开扇区交界与白色指针，校验每个扇区中央以及所有分隔线。
        width = 360 / total
        starts = np.arange(total) * width
        samples = colors[np.rint(starts[:, None] + width * np.array([.25, .4, .5, .6, .75])).astype(int) % 360]
        sectors = np.array([np.bincount(row, minlength=4).argmax() for row in samples])
        if np.any((samples == sectors[:, None]).sum(axis=1) < 3):
            continue
        if not all(sectors[:remaining]) or any(sectors[remaining:]):
            continue
        sequence = sectors[:remaining][::-1].tolist()
        if sequence[0] == {"Vo": 1, "Da": 2, "Vi": 3}[attribute]:
            # 对照完整色环，忽略白色指针遮住的一小段；末回合也必须能区分相邻网格。
            angles_deg = np.arange(360)
            sector_at = np.floor(angles_deg / width).astype(int).clip(0, total - 1)
            predicted = sectors[sector_at].copy()
            distance = np.minimum(angles_deg % width, width - angles_deg % width)
            predicted[distance < 4] = 0
            mismatch = int(np.count_nonzero(predicted != colors))
            matches.append((mismatch, total, sequence))
    matches.sort()
    if not matches or matches[0][0] > 30 or (len(matches) > 1 and matches[1][0] - matches[0][0] < 2):
        return None
    _, total, sequence = matches[0]
    return {"turn": total - remaining + 1, "limit": total, "remaining_types": sequence}


def extra_turn_badge_visible(array):
    """核对回合环右下方的白底蓝字。遮挡或颜色不明确时不判断。"""
    patch = array[121:153, 101:148].astype(int)
    blue, green, red = patch.transpose(2, 0, 1)
    ink = (blue > 195) & (green > red + 45) & (blue > green + 28)
    white = patch.min(axis=2) > 235
    if ink.sum() < 8 and white.sum() < 200:
        return False
    if ink.sum() < 25 or white.sum() < 500:
        return None
    return True


def extra_turn_badge(array, ocr):
    """从回合环右下方的白底蓝字读 +N，区分徽标消失和读数失败。"""
    visible = extra_turn_badge_visible(array)
    if visible is not True:
        return 0 if visible is False else None
    roi = [98, 119, 62, 39]
    for token in ocr(array, roi):
        text = unicodedata.normalize("NFKC", token["text"]).strip()
        if token["confidence"] >= .75 and re.fullmatch(r"\+[1-9]\d?", text):
            return int(text[1:])
    return None


def normalized_image(image):
    image = bgr_image(image)
    height, width = image.shape[:2]
    target_width, target_height = PRODUCE_FRAME_SIZE
    if abs(width / height - target_width / target_height) > 0.005:
        raise ValueError("截图比例不适用于竖屏培育识别")
    return resize_image(image, target_width, target_height)


def scale_box(box, source_size, target_size):
    """按矩形两端换算截图坐标，供识别与点击之间转换。"""
    x, y, width, height = box
    sx, sy = (target / source for source, target in zip(source_size, target_size))
    left, top = round(x * sx), round(y * sy)
    return [left, top, round((x + width) * sx) - left, round((y + height) * sy) - top]


def unknown_field(reason="not_observed", roi=None, raw=None):
    return {"value": None, "status": "unknown", "reason": reason, "roi": roi, "raw_ocr": raw or [], "confidence": None}


def number_field(raw, roi, *, maximum, percent=False, minimum_confidence=0.70):
    values = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        pattern = r"\d[\d,]*\s*%" if percent else r"[(), .]*\d[\d,]*[(), .]*"
        if not re.fullmatch(pattern, text) or item["confidence"] < minimum_confidence:
            continue
        value = int(re.sub(r"\D", "", text))
        if value <= maximum:
            values.append((value, item["confidence"]))
    if len({value for value, _ in values}) != 1:
        return unknown_field("missing_or_ambiguous_number", roi, raw)
    value, confidence = max(values, key=lambda item: item[1])
    return {"value": value, "status": "observed", "confidence": confidence, "roi": roi, "raw_ocr": raw}


def buff_number(raw, roi, format_name):
    if format_name in ("integer", "percent"):
        return number_field(raw, roi, maximum=9999, percent=format_name == "percent")
    # Maa 偶尔将「タ」误识为「夕」，将「ン」误识为「ノ」。
    suffix = {"turns": r"(?:ターン|ターノ|夕ーン|回合)", "times": r"(?:回|次)", "turns_after": r"(?:ターン|ターノ|夕ーン)後|回合后|回合後"}[format_name]
    accepted = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        match = re.fullmatch(r"(\d{1,4})\s*(?:" + suffix + ")", text)
        if match:
            accepted.append({**item, "text": match.group(1)})
    result = number_field(accepted, roi, maximum=9999)
    result["raw_ocr"] = raw
    return result


def lesson_turns(raw, roi):
    """课程的追加回合显示为剩余数＋追加数；保留原始读数，不把加号丢弃后拼成整数。"""
    normalized = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        match = re.fullmatch(r"(\d{1,2})\s*\+\s*(\d{1,2})", text)
        normalized.append({**item, "text": str(int(match[1]) + int(match[2]))} if match else item)
    result = number_field(normalized, roi, maximum=99)
    result["raw_ocr"] = raw
    return result


def number_views(views):
    """合并可读数值视图，存在分歧时保留未知。"""
    values = {view["value"] for view in views if view["value"] is not None}
    if len(values) == 1:
        reading = max((view for view in views if view["value"] is not None), key=lambda view: view["confidence"])
        return {**reading, "value_views": views}
    reason = "conflicting_number_views" if values else "missing_or_ambiguous_number"
    reading = unknown_field(reason, views[0]["roi"], [item for view in views for item in view["raw_ocr"]])
    return {**reading, "value_views": views}


def enlarged_number(array, roi, read_ocr, *, maximum):
    """小号描边数字识别不稳定时放大原裁片，保持置信度门槛和原图坐标。"""
    x, y, width, height = roi
    tile = resize_image(array[y:y + height, x:x + width], width * 3, height * 3)
    tokens = []
    for token in read_ocr(tile, [0, 0, width * 3, height * 3]):
        bx, by, bw, bh = token["box"]
        tokens.append({**token, "box": [x + round(bx / 3), y + round(by / 3), round(bw / 3), round(bh / 3)]})
    return number_field(tokens, roi, maximum=maximum)


def overlap_ratio(left, right):
    x0, y0 = max(left[0], right[0]), max(left[1], right[1])
    x1, y1 = min(left[0] + left[2], right[0] + right[2]), min(left[1] + left[3], right[1] + right[3])
    intersection = max(0, x1 - x0) * max(0, y1 - y0)
    union = left[2] * left[3] + right[2] * right[3] - intersection
    return intersection / union if union else 0


def selected_card(cards, box):
    """优先使用实际选牌框，历史重检结果只在重叠明确时关联。"""
    if not box:
        return None
    exact = [card for card in cards if card.get("box") == box]
    if len(exact) == 1:
        return exact[0]
    matches = [(overlap_ratio(card["box"], box), card) for card in cards if card.get("box")]
    matches.sort(key=lambda match: match[0], reverse=True)
    if matches and matches[0][0] >= .7 and (len(matches) == 1 or matches[0][0] - matches[1][0] >= .15):
        return matches[0][1]
    return None


def player_score_roi(rgb):
    """通过宽白色排名框定位 NIA 玩家，不依赖颜色。

    对手也可能使用彩色或相似头像；仅接受唯一的一对边框，
    不通过颜色和角色头像判断玩家位置。
    """
    frame = rgb[10:156, 216:720].astype(int)
    white = (frame.min(axis=2) > 225) & (frame.max(axis=2) - frame.min(axis=2) < 30)
    columns = np.flatnonzero(white.sum(axis=0) >= 120) + 216
    groups = np.split(columns, np.flatnonzero(np.diff(columns) > 2) + 1) if len(columns) else []
    pairs = [
        (int(left[0]), int(right[0])) for index, left in enumerate(groups) for right in groups[index + 1 :] if 116 <= right[0] - left[0] <= 126
    ]
    merged_margin = False
    if len(pairs) != 1:
        # 部分赛场的白色背景与左边框连成宽列，使用靠近框内的一端。
        pairs = [
            (int(left[-1]), int(right[0]))
            for index, left in enumerate(groups) for right in groups[index + 1 :]
            if 116 <= right[0] - left[-1] <= 126
        ]
        merged_margin = True
    if len(pairs) == 1:
        left, right = pairs[0]
        if merged_margin:
            # 去掉框线，避免竖线与分数一起被 OCR 读成额外的 1。
            return [left, 124, right - left, 46]
        left, right = max(216, left - 4), min(720, right + 8)
        return [left, 124, right - left, 49]
    return None


def held_card_fields(raw, roi):
    """只解析明确显示的保留卡计数，未显示时不推断为零。"""
    pairs = []
    for item in raw:
        text = unicodedata.normalize("NFKC", item["text"]).strip()
        match = re.fullmatch(r"保留\s*(\d{1,2})\s*/\s*(\d{1,2})", text)
        if match and item["confidence"] >= 0.70:
            count, capacity = map(int, match.groups())
            if 0 <= count <= capacity <= 99:
                pairs.append((count, capacity, item["confidence"]))
    if len({(count, capacity) for count, capacity, _ in pairs}) != 1:
        return [unknown_field("missing_or_ambiguous_held_counter", roi, raw) for _ in range(2)]
    count, capacity, confidence = max(pairs, key=lambda pair: pair[2])
    return [{"value": value, "status": "observed", "roi": roi, "raw_ocr": raw, "confidence": confidence} for value in (count, capacity)]


class BattleStateReader:
    def __init__(self, registry: Path, read_ocr, match_templates=None, image_root=None):
        self.read_ocr = read_ocr
        self.match_templates = match_templates
        self.template_sha256 = None
        self.template_error = None
        self.templates = []
        self.ambiguity_margin = 0.025
        try:
            content = registry.read_bytes()
            data = json.loads(content)
            self.ambiguity_margin = float(data.get("ambiguity_margin", 0.025))
            digest = hashlib.sha256(content)
            problems = []
            entries = [
                (kind, entry)
                for group, kind in (("buffs", "buff"), ("stances", "stance"), ("stance_previews", "stance_preview"))
                for entry in data.get(group, [])
            ]
            for kind, definition in entries:
                entry = {**definition, "kind": kind}
                if entry.get("enabled") is False:
                    continue
                if entry.get("reading", {}).get("format", "integer") not in ("integer", "percent", "turns", "times", "turns_after"):
                    raise ValueError("Unsupported Buff value format")
                if image_root:
                    root = Path(image_root).resolve()
                    template = (root / entry["template"]).resolve()
                    if not template.is_relative_to(root):
                        raise ValueError("Template escaped image directory")
                    if not template.is_file():
                        problems.append("Missing template: " + entry["template"])
                        continue
                    raw = template.read_bytes()
                    if hashlib.sha256(raw).hexdigest() != entry["template_sha256"]:
                        problems.append("Template checksum mismatch: " + entry["template"])
                        continue
                    digest.update(raw)
                self.templates.append(entry)
            self.template_sha256 = digest.hexdigest()
            if problems:
                self.template_error = "; ".join(problems)
            if not match_templates:
                self.template_error = "Native TemplateMatch callback unavailable"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.templates = []
            self.template_error = str(exc)

    def _ocr(self, array, roi, errors):
        try:
            return self.read_ocr(array, roi)
        except Exception as exc:
            errors.append({"roi": roi, "error": str(exc)})
            return []

    def _reading(self, array, box, spec, errors):
        dx, dy, width, height = spec["roi_offset"]
        left, top = max(0, box[0] + dx), max(0, box[1] + dy)
        roi = [left, top, min(width, 720 - left), min(height, 1280 - top)]
        raw = self._ocr(array, roi, errors)
        return buff_number(raw, roi, spec["format"])

    def _matches(self, array, kind, errors):
        hits = []
        if self.match_templates:
            for entry in self.templates:
                if entry["kind"] != kind:
                    continue
                if getattr(self, "layout", None) == "lesson":
                    # 课程 HUD 比考试更靠上，保留原模板像素，只调整搜索区域。
                    x, y, w, h = entry["roi"]
                    entry = {**entry, "roi": [x, max(0, y - 40), w, h + min(40, y)]}
                try:
                    matches = self.match_templates(array, entry)
                    # 通常指针的底色随舞台变化，原模板未命中时用去均值相关性核对同一箭头轮廓。
                    if entry["id"] == "stance_neutral" and not any(hit["score"] >= entry["threshold"] for hit in matches):
                        entry = {**entry, "method": 5}
                        matches = self.match_templates(array, entry)
                    for hit in matches:
                        if hit["score"] >= entry["threshold"] - self.ambiguity_margin:
                            hits.append({**hit, "definition": entry})
                except Exception as exc:
                    errors.append({"template": entry["template"], "error": str(exc)})
        groups = []
        for hit in sorted(hits, key=lambda item: -item["score"]):
            group = next((g for g in groups if overlap_ratio(g[0]["box"], hit["box"]) >= 0.45), None)
            if group is None:
                groups.append([hit])
            else:
                group.append(hit)
        return sorted(groups, key=lambda g: g[0]["box"][1])

    @staticmethod
    def _icon_evidence(best, group):
        entry = best["definition"]
        return {
            "backend": "MaaFramework.TemplateMatch",
            "template_id": entry["id"],
            "template": entry["template"],
            "score": best["score"],
            "threshold": entry["threshold"],
            "method": entry["method"],
            "green_mask": True,
            "candidates": [{"id": hit["definition"]["id"], "score": hit["score"]} for hit in group[:3]],
        }

    def _buffs(self, array, rgb, errors):
        buffs, unknown = [], []
        observed_keys = set()
        # 同一状态在侧栏合并显示，优先读取匹配最强的图标，避免淡色相似图标重复归类。
        for group in sorted(self._matches(array, "buff", errors), key=lambda group: -group[0]["score"]):
            original_group = group
            unit_evidence = None
            family = group[0]["definition"].get("value_family")
            relatives = [hit for hit in group if family and hit["definition"].get("value_family") == family]
            # 只有明确登记为同源的图标才能通过数值单位区分，
            # 其他不同图标仍按匹配分数竞争。
            if len({hit["definition"]["reading"]["format"] for hit in relatives}) > 1:
                readings = []
                for hit in relatives:
                    spec = hit["definition"]["reading"]
                    views = [self._reading(array, hit["box"], spec, errors)]
                    if spec.get("second_roi_offset"):
                        views.append(self._reading(array, hit["box"], {**spec, "roi_offset": spec["second_roi_offset"]}, errors))
                    readings.extend({"format": spec["format"], "reading": view} for view in views)
                observed_formats = {view["format"] for view in readings if view["reading"]["value"] is not None}
                if len(observed_formats) == 1:
                    value_format = observed_formats.pop()
                    group = [
                        hit
                        for hit in group
                        if hit["definition"].get("value_family") != family or hit["definition"]["reading"]["format"] == value_format
                    ]
                    unit_evidence = {"family": family, "format": value_format, "value_views": readings}
            best = group[0]
            entry, box = best["definition"], best["box"]
            if best["score"] < entry["threshold"]:
                continue
            rival = next((hit for hit in group if hit["definition"]["key"] != entry["key"]), None)
            evidence = self._icon_evidence(best, original_group)
            if unit_evidence:
                evidence["value_format_disambiguation"] = unit_evidence
            margin = (
                max(entry.get("ambiguity_margin", self.ambiguity_margin), rival["definition"].get("ambiguity_margin", self.ambiguity_margin))
                if rival
                else self.ambiguity_margin
            )
            if rival and best["score"] - rival["score"] < margin:
                unknown.append({"box": box, "icon_evidence": evidence, "value": None, "status": "unknown", "reason": "ambiguous_templates"})
                continue
            if entry["key"] in observed_keys:
                unknown.append({"box": box, "icon_evidence": evidence, "value": None, "status": "unknown", "reason": "duplicate_status_icon"})
                continue
            reading = self._reading(array, box, entry["reading"], errors)
            views = [reading]
            second_offset = entry["reading"].get("second_roi_offset")
            if second_offset:
                views.append(self._reading(array, box, {**entry["reading"], "roi_offset": second_offset}, errors))
            observed_values = {view["value"] for view in views if view["value"] is not None}
            incompatible_unit = {
                "integer": r"\d\s*(?:%|ターン|夕ーン|回合|回|次)",
                "turns": r"\d\s*%",
            }.get(entry["reading"]["format"])
            if incompatible_unit and any(
                re.search(incompatible_unit, unicodedata.normalize("NFKC", item["text"])) for view in views for item in view["raw_ocr"]
            ):
                # 效果修正可能复用基础图标；出现明确的修正单位时，
                # 不能将其解释为基础层数或持续回合。
                unknown.append(
                    {
                        "box": box,
                        "icon_evidence": evidence,
                        "candidate_key": entry["key"],
                        "value": None,
                        "status": "unknown",
                        "reason": "value_unit_conflict",
                        "value_views": views,
                    }
                )
                continue
            observed_keys.add(entry["key"])
            # 窄框只复核两种情况：宽框数字冲突，或两框都读到同一数字后紧跟标签。
            digits_roi = entry["reading"].get("digits_roi_offset")
            if digits_roi and len(observed_values) != 1:
                prefixes = []
                for view in views:
                    tokens = view["raw_ocr"]
                    if len(tokens) == 1 and tokens[0]["confidence"] >= .70:
                        match = re.fullmatch(r"(\d+)[a-zA-Z\u3400-\u9fff]+", unicodedata.normalize("NFKC", tokens[0]["text"]).strip())
                        if match:
                            prefixes.append(int(match[1]))
                confirmed_prefix = len(prefixes) == len(views) and len(set(prefixes)) == 1
                if len(observed_values) > 1 or confirmed_prefix:
                    digits = self._reading(array, box, {**entry["reading"], "roi_offset": digits_roi}, errors)
                    views.append(digits)
                    if digits["value"] in (observed_values or set(prefixes)) and digits["confidence"] >= .9:
                        observed_values = {digits["value"]}
            conflict = len(observed_values) > 1
            if not conflict:
                reading = next((view for view in views if view["value"] in observed_values), reading)
            value = reading["value"] if not conflict else None
            duration = value if entry["unit"] == "turns" else None
            duration_evidence = None
            if entry.get("duration_reading"):
                duration_evidence = self._reading(array, box, entry["duration_reading"], errors)
                duration = duration_evidence["value"]
            buffs.append(
                {
                    "box": box,
                    "key": entry["key"],
                    "name": entry["name"],
                    "unit": entry["unit"],
                    "value": value,
                    "duration": duration,
                    "duration_evidence": duration_evidence,
                    "status": "observed" if value is not None else "icon_only",
                    "unknown_reason": "conflicting_value_views" if conflict else ("value_not_observed" if value is None else None),
                    "icon_evidence": evidence,
                    "value_views": views,
                    "raw_ocr": reading["raw_ocr"],
                    "ocr_confidence": reading["confidence"],
                }
            )
        # 保留未分类区域以便补充新机制素材，
        # 不认定每个采样区域都包含 Buff。
        for slot in range(8):
            cy = round(263 + slot * 61.4)
            box = [14, cy - 30, 60, 60]
            if not any(overlap_ratio(box, b["box"]) >= 0.45 for b in [*buffs, *unknown]):
                unknown.append({"box": box, "status": "candidate_region", "reason": "no_registered_template", "value": None})
        return sorted(buffs, key=lambda buff: buff["box"][1]), sorted(unknown, key=lambda buff: buff["box"][1])

    def _single_icon(self, array, kind, errors):
        groups = self._matches(array, kind, errors)
        qualified = [group for group in groups if group[0]["score"] >= group[0]["definition"]["threshold"]]
        if len(qualified) != 1:
            return None, unknown_field("no_unique_" + kind + "_icon")
        group = qualified[0]
        best = group[0]
        evidence = self._icon_evidence(best, group)
        rival = next((hit for hit in group if hit["definition"]["id"] != best["definition"]["id"]), None)
        if rival and best["score"] - rival["score"] < self.ambiguity_margin:
            return None, {**unknown_field("ambiguous_templates"), "icon_evidence": evidence}
        return best, {"value": best["definition"]["key"], "status": "observed", "box": best["box"], "icon_evidence": evidence}

    def _numeric_views(self, array, box, spec, errors):
        views = [self._reading(array, box, spec, errors)]
        if spec.get("second_roi_offset"):
            views.append(self._reading(array, box, {**spec, "roi_offset": spec["second_roi_offset"]}, errors))
        return number_views(views)

    def _anomaly(self, array, errors, buffs=()):
        result = {key: unknown_field() for key in ANOMALY_FIELDS}
        result["pointer_condition"] = {"value": None, "status": "unknown", "raw_ocr": []}
        current, result["stance"] = self._single_icon(array, "stance", errors)
        result["hud_present"] = current is not None
        if current is None:
            return result
        entry, box = current["definition"], current["box"]
        competing = next(
            (
                buff
                for buff in buffs
                if overlap_ratio(box, buff["box"]) >= 0.45 and buff["icon_evidence"]["score"] >= current["score"] - self.ambiguity_margin
            ),
            None,
        )
        if competing:
            result["stance"] = {
                **unknown_field("conflicts_with_buff_icon"),
                "icon_evidence": result["stance"]["icon_evidence"],
                "competing_buff": competing["icon_evidence"],
            }
            result["hud_present"] = False
            return result
        upcoming, result["next_stance"] = self._single_icon(array, "stance_preview", errors)
        if entry["key"] == "none" and upcoming is None:
            # 单独的灰色通常姿态图标可能与变暗的普通 Buff 相似。
            # 先核验非凡流派独立的姿态预告，再确认该布局。
            preview_roi = [100, 145, 140, 50]
            countdown = self._reading(array, [0, 0, 0, 0], {"roi_offset": preview_roi, "format": "turns_after"}, errors)
            neutral_charge = self._numeric_views(array, box, entry["charge_reading"], errors)
            if countdown["value"] is None and neutral_charge["value"] is None:
                result["stance"] = {**unknown_field("neutral_icon_without_anomaly_context"), "icon_evidence": result["stance"]["icon_evidence"]}
                result["hud_present"] = False
                return result
            if countdown["value"] is not None:
                result["transition_after_turns"] = countdown
        held_views = [held_card_fields(self._ocr(array, roi, errors), roi) for roi in ([503, 1140, 124, 35], [514, 1146, 112, 29])]
        result["held_cards_count"] = number_views([view[0] for view in held_views])
        result["held_cards_capacity"] = number_views([view[1] for view in held_views])
        if entry.get("reading"):
            stage = self._numeric_views(array, box, entry["reading"], errors)
            result["stance_stage"] = stage if stage["value"] in (1, 2) else {**stage, "value": None, "status": "unknown"}
        elif entry["key"] == "none":
            result["stance_stage"] = {"value": 0, "status": "observed", "source": "neutral_icon_and_anomaly_context"}
        elif entry["key"] == "fullPower":
            # 全力没有段阶数字，模型统一使用第一阶段。
            result["stance_stage"] = {"value": 1, "status": "observed", "source": "full_power_icon"}
        result["full_power_charge"] = self._numeric_views(array, box, entry["charge_reading"], errors)
        if upcoming:
            result["transition_after_turns"] = self._numeric_views(array, upcoming["box"], upcoming["definition"]["reading"], errors)
        # 该行只描述指针触发条件或阈值，
        # 不表示实际累计全力值或姿态切换次数。
        roi = [104, 201, 210, 42]
        raw = self._ocr(array, roi, errors)
        texts = [item["text"] for item in raw if item["confidence"] >= 0.70 and re.search(r"変更|变更|變更|累計|累计|累計", item["text"])]
        result["pointer_condition"] = {
            "value": " ".join(texts) or None,
            "status": "observed" if texts else "unknown",
            "roi": roi,
            "raw_ocr": raw,
            "interpretation": "visible_condition_text_only",
        }
        return result

    def read(self, array, *, layout_hint=None, stability_only=False):
        errors = []
        self.layout = "exam"
        rgb = array[..., ::-1]
        fields = {key: unknown_field() for key in STATE_FIELDS}
        lesson = layout_hint == "lesson"
        present = False
        if not lesson:
            views = [number_field(self._ocr(array, roi, errors), roi, maximum=99) for roi in ([14, 64, 88, 64], [32, 69, 60, 46])]
            if all(view["value"] is None for view in views):
                # 回合数字贴边时补读留白较均匀的区域，已有读数冲突时仍保留未知。
                roi = [24, 61, 76, 60]
                views.append(number_field(self._ocr(array, roi, errors), roi, maximum=99))
            fields["turns_remaining"] = number_views(views)
            if fields["turns_remaining"]["value"] is None and fields["turns_remaining"].get("reason") != "conflicting_number_views":
                fields["turns_remaining"] = enlarged_number(
                    array, [32, 69, 60, 46], lambda image, roi: self._ocr(image, roi, errors), maximum=99)
            # 排除左侧爱心，避免零体力时把图标右半边连读为十位数。
            roi = [580, 206, 62, 44]
            fields["stamina"] = number_field(self._ocr(array, roi, errors), roi, maximum=999)
            fields["genki"] = number_views(
                [number_field(self._ocr(array, roi, errors), roi, maximum=99999) for roi in ([606, 170, 109, 43], [591, 169, 126, 45])]
            )
            if fields["genki"]["value"] is None and fields["genki"].get("reason") != "conflicting_number_views":
                fields["genki"] = enlarged_number(
                    array, [591, 169, 126, 45], lambda image, roi: self._ocr(image, roi, errors), maximum=99999)
            elif not stability_only and fields["genki"].get("reason") == "conflicting_number_views":
                views = fields["genki"]["value_views"]
                weak, strong = sorted(views, key=lambda v: v["confidence"])
                if weak["confidence"] < .85 and strong["confidence"] >= .95:
                    checks = [enlarged_number(array, v["roi"], lambda image, roi: self._ocr(image, roi, errors), maximum=99999)
                              for v in views]
                    if all(c["value"] == strong["value"] and c["confidence"] >= .95 for c in checks):
                        fields["genki"] = dict(strong, value_views=views, enlarged_views=checks)
            roi = [106, 44, 115, 81]
            raw = self._ocr(array, roi, errors)
            fields["attribute_multiplier_percent"] = number_field(raw, roi, maximum=99999, percent=True)
            attributes = []
            for item in raw:
                text = unicodedata.normalize("NFKC", item["text"]).casefold()
                for value, tokens in {
                    "Vo": ("ボーカル", "声乐", "聲樂", "vocal"),
                    "Da": ("ダンス", "舞蹈", "dance"),
                    "Vi": ("ビジュアル", "形象", "visual"),
                }.items():
                    if item["confidence"] >= 0.70 and any(token in text for token in tokens):
                        attributes.append((value, item["confidence"]))
            if len({value for value, _ in attributes}) == 1:
                value, confidence = max(attributes, key=lambda item: item[1])
                fields["attribute"] = {"value": value, "status": "observed", "roi": roi, "raw_ocr": raw, "confidence": confidence}
            present = sum(fields[key]["value"] is not None for key in ("turns_remaining", "stamina", "genki", "attribute_multiplier_percent")) >= 3
        if not present and layout_hint is None:
            # 初的课程采用独立 HUD；NIA 没有课程。
            header = self._ocr(array, [15, 25, 170, 43], errors)
            lesson = any(item["confidence"] >= 0.8 and re.search(r"残りターン数|剩余回合|剩餘回合", item["text"]) for item in header)
        if lesson:
            self.layout = "lesson"
            for key, roi, maximum in (
                ("turns_remaining", [65, 65, 98, 50], 99),
                ("stamina", [570, 169, 70, 40], 999),
                ("genki", [655, 129, 65, 45], 99999),
            ):
                raw = self._ocr(array, roi, errors)
                fields[key] = lesson_turns(raw, roi) if key == "turns_remaining" else number_field(raw, roi, maximum=maximum)
            fields["attribute"] = unknown_field("lesson_has_no_exam_attribute_label")
            fields["attribute_multiplier_percent"] = unknown_field("lesson_has_no_exam_multiplier")
            present = sum(fields[key]["value"] is not None for key in ("turns_remaining", "stamina", "genki")) >= 2
        state = {
            "schema_version": 1,
            "hud_present": present,
            "layout": self.layout,
            "fields": fields,
            "buffs": [],
            "unknown_buffs": [],
            "buffs_complete": False,
            "turn_number": None,
            "card_uses_remaining": None,
            "stance": None,
            "errors": errors,
            "icon_templates_sha256": self.template_sha256,
        }
        if self.template_error:
            state["template_error"] = self.template_error
        if not present:
            state["fields"] = {key: unknown_field("battle_hud_not_confirmed", field["roi"], field["raw_ocr"]) for key, field in fields.items()}
            return state
        if self.layout == "exam":
            left = fields["turns_remaining"]
            attribute = fields["attribute"]["value"]
            if not attribute and (left.get("confidence") or 0) >= .95 and fields["attribute_multiplier_percent"]["value"] is not None:
                # 底色只用于交叉核验完整色环，不伪造文字置信度或猜测总回合数。
                attribute = _exam_attribute_color(rgb)
            state["turn_ring"] = exam_turn_ring(rgb, left["value"], attribute)
            if stability_only:
                # 试镜双帧核验的首样不参与决策，不重复读取分数和状态图标。
                state["stability_only"] = True
                return state
            score_roi = player_score_roi(rgb)
            if score_roi:
                score = number_field(self._ocr(array, score_roi, errors), score_roi, maximum=999999999)
                value = score["value"]
                if value is None or 0 < value < 10:
                    read = lambda image, roi: self._ocr(image, roi, errors)
                    large = enlarged_number(array, score_roi, read, maximum=999999999)
                    if value is None:
                        score = large
                    elif large["value"] is not None and str(large["value"]).startswith(str(value)) and 10 <= large["value"] < 100:
                        # 排名框背景可能吞掉第二位。仅在放大和左侧短裁片均读到同一完整分数时补齐。
                        x, y, width, height = score_roi
                        short = [x, y, min(width, 80), height]
                        check = number_field(read(array, short), short, maximum=999999999)
                        if check["value"] == large["value"] and min(check["confidence"], large["confidence"]) >= .95:
                            score = large
                state["fields"]["score"] = score
                state["score_locator"] = "unique_wide_white_player_rank_frame"
            else:
                state["fields"]["score"] = unknown_field("unsupported_or_ambiguous_score_layout")
        else:
            # 课程仅使用中央目标进度，右上角总属性和追い込み奖励不参与出牌状态。
            state["fields"]["score"] = unknown_field("lesson_score_requires_goal_target")
            state["score_locator"] = "lesson_goal_progress"
            labels = self._ocr(array, [265, 88, 175, 38], errors)
            phase = next((name for name in ("CLEAR", "PERFECT") if any(name in t["text"] and t["confidence"] >= .8 for t in labels)), None)
            if phase:
                remaining = enlarged_number(array, [295, 120, 135, 62], lambda image, roi: self._ocr(image, roi, errors), maximum=99999)
                if remaining["value"] is not None:
                    state["lesson_goal"] = {"phase": phase, "remaining": remaining["value"], "evidence": remaining}
        state["buffs"], state["unknown_buffs"] = self._buffs(array, rgb, errors)
        state["anomaly"] = self._anomaly(array, errors, state["buffs"])
        state["stance"] = state["anomaly"]["stance"]["value"]
        # 侧边列表可能滚动或省略，未出现的状态不自动补零。
        state["buffs_incomplete_reason"] = "registered_visible_templates_only; hidden, faded and unregistered icons may be unparsed"
        return state


def state_changes(before, after):
    changes = {}
    if not before or not after or not before.get("hud_present") or not after.get("hud_present"):
        return changes
    for key in STATE_FIELDS:
        old, new = before["fields"][key]["value"], after["fields"][key]["value"]
        if old is not None and new is not None and old != new:
            changes[key] = {"before": old, "after": new}
    for key in ANOMALY_FIELDS:
        old = before.get("anomaly", {}).get(key, {}).get("value")
        new = after.get("anomaly", {}).get(key, {}).get("value")
        if old is not None and new is not None and old != new:
            changes["anomaly_" + key] = {"before": old, "after": new}
    old_buffs = {b["key"]: b["value"] for b in before["buffs"] if sum(other["key"] == b["key"] for other in before["buffs"]) == 1}
    for buff in after["buffs"]:
        if sum(other["key"] == buff["key"] for other in after["buffs"]) != 1:
            continue
        old = old_buffs.get(buff["key"])
        if old is not None and buff["value"] is not None and old != buff["value"]:
            changes[buff["key"]] = {"before": old, "after": buff["value"]}
    return changes



def read_produce_health(context, image):
    """复用培育页面体力解析；无法读取时保留未知。"""
    detail = context.run_recognition("ProduceRecognitionHealth", image)
    if not (detail and detail.hit):
        return None
    try:
        parts = detail.best_result.text.split("/")
        current = int("".join(filter(str.isdigit, parts[0])))
        maximum = int("".join(filter(str.isdigit, parts[1])))
        return {"current": current, "max": maximum, "ratio": current / maximum}
    except (ValueError, IndexError, ZeroDivisionError):
        return None


def read_produce_attributes(context, image, rois, current_rois=None):
    """共享三维解析，页面布局由调用方提供；兜底与观测分别返回。"""
    legacy = {"Vo": 0, "Da": 0, "Vi": 0, "max": 0}
    observed = {}
    for name, roi in zip(("Vo", "Da", "Vi"), rois):
        detail = context.run_recognition("ProduceRecognitionScore", image,
                                         pipeline_override={"ProduceRecognitionScore": {"roi": roi}})
        value = None
        if detail and detail.hit and len(detail.filtered_results) == 2:
            try:
                current = int("".join(filter(str.isdigit, detail.filtered_results[0].text)))
                maximum = int("".join(filter(str.isdigit, detail.filtered_results[1].text.replace("/", ""))))
                if 0 <= current <= maximum and maximum > 0:
                    value = {"current": current, "max": maximum}
            except (ValueError, TypeError):
                pass
        if value is None and current_rois and detail and detail.hit:
            # 图标或描边会让检测器拆散当前数值；已读到上限时只补读数值行。
            limits = [re.fullmatch(r"/\s*(\d{1,4})", item.text.strip()) for item in detail.filtered_results]
            limits = [int(match[1]) for match in limits if match]
            if len(limits) == 1 and limits[0] > 0:
                retry = context.run_recognition("ProduceRecognitionScore", image, pipeline_override={
                    "ProduceRecognitionScore": {"roi": current_rois[("Vo", "Da", "Vi").index(name)],
                                                "only_rec": True, "expected": r"^\d{1,4}$"},
                })
                items = retry.filtered_results if retry and retry.hit else []
                if len(items) == 1 and items[0].score >= .8 and re.fullmatch(r"\d{1,4}", items[0].text.strip()):
                    current, maximum = int(items[0].text.strip()), limits[0]
                    if 0 <= current <= maximum:
                        value = {"current": current, "max": maximum}
        if value is not None:
            legacy[name] = value["current"]
            # 保留旧策略最大值规则，本次不改变选择阈值。
            if legacy["max"] < value["max"] < 9999:
                legacy["max"] = value["max"]
        observed[name] = produce_observation(value, "ProduceRecognitionScore", roi)
    return legacy, observed


def produce_observation(value, source, roi=None):
    """当前决策图像的观测，不混入旧策略默认值。"""
    from datetime import datetime, timezone
    return {"value": value, "status": "observed" if value is not None else "unknown",
            "source": source, "roi": roi, "observed_at": datetime.now(timezone.utc).isoformat(),
            "unknown_reason": "unreadable" if value is None else None}
