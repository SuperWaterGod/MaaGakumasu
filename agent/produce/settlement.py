"""通过页面标签、评级图标和 OCR 读取最终培育结算。"""

import re
import unicodedata
from pathlib import Path
from functools import lru_cache

ATTRIBUTES = ("Vo", "Da", "Vi")
FIELDS = ("score", "rank", *ATTRIBUTES)
FINAL_EXAM = r"(?:最終試験|最终考试|最終考試)"
EXAM_FIELD = re.compile(rf"({FINAL_EXAM})?(?:(?P<score>スコア|得点|得分|分数)|順位|名次)\s*[:：]?\s*(?P<value>.*)")
HIF_EXAM_LABEL = r"(?:选拔考试|選拔考試|選抜試験)"
HIF_OUTCOMES = {"突破": "passed", "通过": "passed", "通過": "passed", "敗退": "failed", "败退": "failed"}
LOG_LABELS = {"ログ", "日志", "日誌"}
HIF_FINAL_NODES = {
    "ProduceHIFFirstRound": "intermediate",
    "ProduceHIFFinalVictory": "passed",
    "ProduceHIFFinalDefeat": "failed",
}
HIF_RESULT_NODES = set(HIF_FINAL_NODES) | {"ProduceHIFPassed", "ProduceHIFFailed", "ProduceHIFButton"}
LABELS = {
    "score": r"(?:プロデュース評価(?:値|点)?|育成評価(?:値|点)?|最終評価(?:値|点)?|評価値|評価点|総合評価|最终评价(?:分数|分|点)?|最終評價(?:分數|分|點)?|培育评[价分]|培育評[價分]|最终得分|最終得点|总得分|總得分)",
    "rank": r"(?:プロデュース評価|育成評価|評価ランク|最終評価|総合評価|最终评级|最終評級|评价等级|評價等級|最终评价|最終評價|培育评价|培育評價)",
    "Vo": r"(?:ボーカル|Vocal|Vo\.?|声乐|聲樂|歌唱)",
    "Da": r"(?:ダンス|Dance|Da\.?|舞蹈)",
    "Vi": r"(?:ビジュアル|Visual|Vi\.?|形象|视觉|視覺)",
}
PAGE_LABEL = re.compile(
    r"プロデュース(?:結果|評価)|育成結果|最終(?:評価|パラメータ)|培育(?:结果|結果|评价|評價)|最终(?:评价|评级|属性)|最終(?:評價|評級|屬性)",
    re.IGNORECASE,
)
RANK = re.compile(r"(?:F|[ABC]\+?|S{1,3}\+?|S4\+?|S5)")
RANK_GLYPHS = re.compile(r"[SABCF45+]+")
# 三维属性通过麦克风、鞋和调色盘图标定位，
# 不使用评级字母推断属性。
PARAMETER_ICONS = {
    field: {"roi": [x, 640, 65, 118], "template": f"produce/settlement/{field}.png", "threshold": 0.94, "method": 10001}
    for field, x in zip(ATTRIBUTES, (145, 280, 430))
}

# 公式来自与卡库对应的社区计算器，
# 许可说明见 assets/data/GAKUMAS_DATA_LICENSE.txt，
# 计算值只用于校验，不能替代未观察到的游戏结果。
FORMULA_SOURCE = {
    "repository": "https://github.com/gakumas-tools/gakumas-tools",
    "path": "gakumas-tools/utils/nia.js",
    "rank_path": "gakumas-tools/utils/produceRank.js",
    "kind": "community_calculator",
}
RANK_THRESHOLDS = (("S5", 35000), ("S4+", 30000), ("S4", 26000), ("SSS+", 23000), ("SSS", 20000),
                   ("SS+", 18000), ("SS", 16000), ("S+", 14500), ("S", 13000), ("A+", 11500),
                   ("A", 10000), ("B+", 8000), ("B", 6000), ("C+", 4500), ("C", 3000), ("F", 0))
# 各项依次为投票下限、固定贡献，以及以千分之一为单位的投票系数。
VOTE_RATING = ((140000, 5200, 30), (120000, 3800, 40), (100000, 2600, 50), (80001, 1600, 60),
               (60001, 1200, 65), (40001, 900, 70), (20001, 300, 85))


def rank_for_score(score):
    """按培育评价分数查评级门槛。"""
    return next((rank for rank, bound in RANK_THRESHOLDS if score >= bound), None)


_ROOT = Path(__file__).resolve().parents[2]
_RANK_DIR = (_ROOT if (_ROOT / "resource/base").is_dir() else _ROOT / "assets") / "resource/base/image/produce/settlement/ranks"
_RANK_NAMES = frozenset(rank for rank, _ in RANK_THRESHOLDS) | {"D", "E"}


@lru_cache(maxsize=18)
def rank_icon(rank):
    """识别和回放共用原图，只接受已知评级文件名。"""
    if rank in _RANK_NAMES:
        try:
            return (_RANK_DIR / f"{rank}.png").read_bytes()
        except OSError:
            return None
    return None


def _rank_feature(image):
    import numpy as np
    from utils.image_io import resize_image

    # 履历白底图标约 92 像素。按块平均减小缩放锯齿影响，保留右下方加号的区分度。
    ink = 255 - resize_image(image, 92, 92).astype(np.float32)
    ink[54:76, 62:90] *= 1.6
    blocks = ink.reshape(23, 4, 23, 4, 3).mean((1, 3)).ravel()
    return blocks / max(1, np.linalg.norm(blocks))


@lru_cache(maxsize=1)
def _rank_templates():
    from utils.image_io import decode_image

    templates = {}
    for rank in sorted(_RANK_NAMES):
        if data := rank_icon(rank):
            try:
                templates[rank] = _rank_feature(decode_image(data))
            except (ValueError, RuntimeError):
                continue
    return templates


def history_rank(image, score):
    """在已确认的本战履历上比对图标，评分仅用于排除误识别。"""
    if image is None or image.shape != (1280, 720, 3):
        return None
    import numpy as np

    templates = _rank_templates()
    if len(templates) < 2:
        return None
    boxes = [(x, y) for y in (221, 223, 225) for x in (48, 49, 50)]
    crops = np.stack([_rank_feature(image[y:y + 92, x:x + 92]) for x, y in boxes])
    scores = np.stack(list(templates.values())) @ crops.T
    best, second = scores.max(axis=1).argsort()[-2:][::-1]
    rank = list(templates)[best]
    similarity = float(scores[best].max())
    if similarity < .83 or similarity - scores[second].max() < .012:
        return None
    if score is None or rank_for_score(score) != rank:
        return None
    x, y = boxes[int(scores[best].argmax())]
    return {"value": rank, "status": "observed", "evidence": [{"template": f"{rank}.png", "box": [x, y, 92, 92], "score": similarity}]}


def nia_evaluation(parameters, votes):
    """使用试镜后的最终三维和投票数计算评价，不重复增加属性奖励。"""
    if len(parameters) != 3 or any(type(value) is not int or value < 0 for value in (*parameters, votes)):
        raise ValueError("Final parameters and votes must be nonnegative integers")
    parameter_rating = sum(parameters) * 23 // 10
    vote_rating = next((base + votes * rate // 1000 for bound, base, rate in VOTE_RATING if votes >= bound), 0)
    score = parameter_rating + vote_rating
    return {"score": score, "rank": rank_for_score(score), "parameter_rating": parameter_rating, "vote_rating": vote_rating}


def hajime_evaluation(parameters, exam_score, place, difficulty):
    """计算初 REGULAR/PRO/MASTER 评价，输入三维已包含名次属性奖励。"""
    if difficulty not in ("REGULAR", "PRO", "MASTER"):
        raise ValueError("Unsupported Hajime difficulty")
    if len(parameters) != 3 or any(type(value) is not int or value < 0 for value in (*parameters, exam_score)):
        raise ValueError("Final parameters and exam score must be nonnegative integers")
    if type(place) is not int or place < 1:
        raise ValueError("Final exam placement must be positive")
    parameter_rating = sum(parameters) * 23 // 10
    placement_rating = {1: 1700, 2: 900, 3: 500}.get(place, 0)
    # 先按百分之一整数累加，避免分段换算边界的浮点误差。
    exam_hundredths = sum(max(0, min(exam_score, upper) - lower) * rate
                          for lower, upper, rate in ((0, 5000, 30), (5000, 10000, 15), (10000, 20000, 8),
                                                     (20000, 30000, 4), (30000, 40000, 2), (40000, exam_score, 1)))
    exam_rating = exam_hundredths // 100
    score = parameter_rating + placement_rating + exam_rating
    return {"score": score, "rank": rank_for_score(score),
            "parameter_rating": parameter_rating, "placement_rating": placement_rating, "exam_rating": exam_rating}


def evaluation_check(scenario, final_settlement, fan_votes, final_exam=None, difficulty=None):
    inputs = {key: final_settlement[key]["value"] for key in ATTRIBUTES}
    final_exam = final_exam or {}
    difficulty = difficulty[0] if isinstance(difficulty, list) and len(difficulty) == 1 else difficulty
    if scenario == "NIA":
        inputs["fan_votes"] = fan_votes.get("value")
    elif scenario == "初":
        inputs.update(exam_score=(final_exam.get("score") or {}).get("value"),
                      place=(final_exam.get("place") or {}).get("value"))
    result = {"status": "unavailable", "source": FORMULA_SOURCE, "inputs": inputs,
              "calculated": None, "observed_score": final_settlement["score"]["value"],
              "observed_rank": final_settlement["rank"]["value"], "game_action_confirmed": None}
    hif_final = scenario == "HIF" and difficulty == "本战"
    if not hif_final and (scenario not in ("NIA", "初") or (scenario == "初" and difficulty not in ("REGULAR", "PRO", "MASTER"))):
        result["reason"] = "unsupported_scenario_or_difficulty"
        return result
    if scenario == "初" or hif_final:
        result["source"] = {**FORMULA_SOURCE, "path": FORMULA_SOURCE["rank_path"]}
    if result["observed_rank"] is None and not final_settlement["rank"].get("conflict") and type(result["observed_score"]) is int:
        result["rank_from_observed_score"] = rank_for_score(result["observed_score"])
    if hif_final:
        result["reason"] = "unsupported_scenario_or_difficulty"
        return result
    if any(value is None for value in inputs.values()):
        result["reason"] = "missing_formula_inputs"
        return result
    parameters = [inputs[key] for key in ATTRIBUTES]
    try:
        calculated = (nia_evaluation(parameters, inputs["fan_votes"]) if scenario == "NIA" else
                      hajime_evaluation(parameters, inputs["exam_score"], inputs["place"], difficulty))
    except (TypeError, ValueError):
        result["reason"] = "invalid_formula_inputs"
        return result
    result["calculated"] = calculated
    checks = [result[key] == calculated[field] for key, field in (("observed_score", "score"), ("observed_rank", "rank"))
              if result[key] is not None and calculated[field] is not None]
    result["status"] = ("match" if all(checks) else "mismatch") if checks else "calculated_only"
    return result


class SettlementReadings:
    """日志与回放共用同一套读数筛选、冲突判断和评价校验。"""

    def __init__(self):
        self.observations = {key: [] for key in (*FIELDS, "fan_votes", "exam_score", "place")}

    def observe(self, event, observation):
        exam = observation.get("final_exam") or {}
        fields = {**(observation.get("settlement") or {}), "fan_votes": observation.get("fan_votes"),
                  "exam_score": exam.get("score"), "place": exam.get("place")}
        for key, item in fields.items():
            if key not in self.observations or not item or item.get("value") is None:
                continue
            if key in ATTRIBUTES and event["kind"] != "settlement_observation":
                continue
            # 旧回放保留了标签原文。重新汇总时同样排除把任务说明当作标题的读数。
            evidence = item.get("evidence")
            if key in ("score", "rank") and evidence and all(
                isinstance(e, dict) and e.get("method") in ("below_label", "right_of_label")
                and e.get("tokens") and not label_match(e["tokens"][0], key) for e in evidence
            ):
                continue
            self.observations[key].append({**item, "event_id": event.get("event_id")})

    def summarize(self, bindings):
        fields = {}
        for key, items in self.observations.items():
            values = {item["value"] for item in items}
            fields[key] = {"value": next(iter(values)) if len(values) == 1 else None,
                           "conflict": len(values) > 1, "observations": items}
        # 动画 OCR 可能漏掉加号。仅当履历图标与唯一实测分数相互印证时消解这一种冲突。
        rank = fields["rank"]
        if bindings.get("difficulty") == "本战" and rank["conflict"] and fields["score"]["value"] is not None:
            expected = rank_for_score(fields["score"]["value"])
            observed = {item["value"] for item in rank["observations"]}
            if expected and observed == {expected, expected.removesuffix("+")} and any(
                item.get("template") == f"{expected}.png" for reading in rank["observations"] for item in reading.get("evidence", [])
            ):
                rank.update(value=expected, conflict=False, resolution="history_icon_and_score")
        votes = fields.pop("fan_votes")
        exam = {"score": fields.pop("exam_score"), "place": fields.pop("place")}
        check = evaluation_check(bindings.get("scenario"), fields, votes, exam, bindings.get("difficulty"))
        return fields, votes, exam, check


def text_value(text):
    return unicodedata.normalize("NFKC", text).strip()


def unknown(reason="missing_or_ambiguous_value", evidence=None):
    return {"value": None, "status": "unknown", "reason": reason, "evidence": evidence or []}


def parsed_value(text, field):
    text = re.sub(r"\s+", "", text_value(text)).strip(":：")
    if field == "rank":
        text = text.upper()
        return text if RANK.fullmatch(text) else None
    if not re.fullmatch(r"(?:[0-9]{1,7}|[0-9]{1,3}(?:,[0-9]{3}){1,2})", text):
        return None
    value = int(text.replace(",", ""))
    return value if 0 <= value <= (9999999 if field == "score" else 99999) else None


def eligible(tokens):
    return [item for item in tokens if item.get("confidence", 0) >= 0.8 and len(item.get("box", [])) == 4]


def label_match(token, field):
    match = re.fullmatch(LABELS[field] + r"\s*[:：]?\s*(.*?)", text_value(token["text"]), re.IGNORECASE)
    # 评价标题只允许独立出现或直接跟对应读数，任务进度句不能借用邻近数字。
    if match and field in ("score", "rank") and match[1] and parsed_value(match[1], field) is None:
        return None
    return match


def combine_rank(tokens):
    """只在单个独立标签区域内拼接拆开的 SS、S+ 等评级字符。"""
    parts = sorted(eligible(tokens), key=lambda item: item["box"][0])
    parts = [item for item in parts if RANK_GLYPHS.fullmatch(re.sub(r"\s+", "", text_value(item["text"])).upper())]
    if not parts:
        return None, []
    for left, right in zip(parts, parts[1:]):
        x, y, w, h = left["box"]
        rx, ry, rw, rh = right["box"]
        if rx - (x + w) > max(24, min(h, rh) * 0.65) or abs((y + h / 2) - (ry + rh / 2)) > max(h, rh) * 0.55:
            return None, parts
    return parsed_value("".join(item["text"] for item in parts), "rank"), parts


def label_region(label, field, tokens):
    """按相邻标签和下一段文字限定标签下方的读取区域。"""
    x, y, w, h = label["box"]
    same_row = [item for item in tokens if item is not label and any(label_match(item, key) for key in FIELDS)
                and abs(item["box"][1] - y) <= max(h, item["box"][3])]
    left = max(0, x - (24 if field in ATTRIBUTES else 12))
    right = min(720, x + max(w + 24, 140 if field in ATTRIBUTES else 240))
    for other in same_row:
        ox, _, ow, _ = other["box"]
        if ox >= x + w:
            right = min(right, (x + w + ox) // 2)
        elif ox + ow <= x:
            left = max(left, (ox + ow + x) // 2)
    top = y + h
    bottom = min(1100, top + (290 if field == "rank" else 150))
    for other in tokens:
        ox, oy, ow, oh = other["box"]
        # 粉丝、奖励等新文字行作为数字区域的下边界。
        if oy > top + 20 and ox < right and ox + ow > left and re.search(r"[ぁ-ヿ一-鿿]", other["text"]):
            bottom = min(bottom, oy)
    return [int(left), int(top), int(max(1, right - left)), int(max(1, bottom - top))]


def inside(token, roi):
    x, y, w, h = token["box"]
    left, top, width, height = roi
    return left <= x + w / 2 <= left + width and top <= y + h / 2 <= top + height


def merge_readings(readings):
    if any(reading.get("uncertain_rank_glyph") for reading in readings):
        return unknown("uncertain_rank_glyph", readings)
    accepted = [reading for reading in readings if reading.get("value") is not None]
    values = {reading["value"] for reading in accepted}
    if len(values) == 1:
        return {"value": next(iter(values)), "status": "observed", "evidence": accepted}
    return unknown("conflicting_ocr_views" if values else "missing_or_ambiguous_value", readings)


def uncertain_rank_glyph(items):
    return any(item.get("confidence", 0) < 0.8 and
               RANK_GLYPHS.fullmatch(re.sub(r"\s+", "", text_value(item["text"])).upper()) for item in items)


def field_value(items, field, parse_number=parsed_value):
    """评级可以拆字，数值只接受唯一候选。"""
    if field == "rank":
        return combine_rank(items)
    numbers = [(v, item) for item in eligible(items) if (v := parse_number(item["text"], field)) is not None]
    return (numbers[0][0], [numbers[0][1]]) if len(numbers) == 1 else (None, [])


def region_candidates(tokens, roi, field, read_ocr, parse_number=parsed_value):
    """整图与局部 OCR 各自读数，由调用方统一检查冲突。"""
    views = [[item for item in tokens if inside(item, roi)]]
    if read_ocr:
        views.append(read_ocr(roi))
    readings = []
    for items in views:
        value, _ = field_value(items, field, parse_number)
        readings.append({"value": value, "roi": roi, "tokens": items, "method": "verified_layout_roi",
                         "uncertain_rank_glyph": field == "rank" and uncertain_rank_glyph(items)})
    return readings


def region_reading(tokens, roi, field, read_ocr=None, parse_number=parsed_value):
    return merge_readings(region_candidates(tokens, roi, field, read_ocr, parse_number))


def final_evaluation_panel(tokens, read_ocr=None):
    headings = [item for item in eligible(tokens) if
                re.fullmatch(r"最終プロデュース評価|最终培育评价|最終培育評價|選抜試験評価|选拔考试评价|選拔考試評價", text_value(item["text"]))
                and 80 <= item["box"][1] <= 270]
    if len(headings) != 1 or not any(re.search(r"TAP.*(?:次|下)|点击.*继续|點擊.*繼續", text_value(item["text"]), re.I)
                                     and item["box"][1] >= 1050 for item in eligible(tokens)):
        return None
    result = {key: unknown("not_on_evaluation_panel") for key in FIELDS}
    # 标题、评级和得分整体随版面移动。只在已确认的评价页跟随小幅偏移。
    offset = max(-45, min(45, headings[0]["box"][1] - 165))
    result["score"] = region_reading(tokens, [175, 800 + offset, 370, 115], "score", read_ocr)
    # 评分出现前的评级可能仍在动画中，
    # 不将途中的 S 与完成后的 S+ 当作冲突结果。
    if result["score"]["value"] is None:
        result["rank"] = unknown("evaluation_animation_incomplete", headings)
    else:
        result["rank"] = region_reading(tokens, [165, 310 + offset, 390, 420], "rank", read_ocr)
    return result


def parameter_icons(match_templates, definitions=PARAMETER_ICONS):
    """三个属性图标须各自唯一且位于同一行。"""
    hits = {}
    for key, definition in definitions.items():
        # Maa 的 all_results 包含低分候选，只在达标的图标中判断唯一性。
        matches = [hit for hit in match_templates(definition) if hit["score"] >= definition["threshold"]]
        if len(matches) != 1:
            return None
        hits[key] = matches[0]
    ys = [hit["box"][1] for hit in hits.values()]
    return hits if max(ys) - min(ys) <= 5 else None


def parameter_panel(tokens, read_ocr, match_templates):
    # 只有出现疑似三维数字行时，才尝试匹配三个小属性图标。
    if not read_ocr or not match_templates or not any(
        630 <= item["box"][1] <= 755 and re.fullmatch(r"[0-9][0-9,\s]+", text_value(item["text"])) for item in eligible(tokens)
    ):
        return None
    hits = parameter_icons(match_templates)
    if not hits:
        return None
    result = {key: unknown("not_on_parameter_panel") for key in FIELDS}
    for key, hit in hits.items():
        x, y, w, h = hit["box"]
        roi = [x + w - 2, y - 4, 110 if key != "Vo" else 100, h + 8]
        result[key] = region_reading([], roi, key, read_ocr)
        result[key].update(attribute_icon=hit, icon_template=PARAMETER_ICONS[key]["template"])
    return result


def exam_value(text, field, *, labeled=False):
    if field == "place" and labeled and re.fullmatch(r"[1-9][0-9]?", text_value(text)):
        return int(text_value(text))
    suffix = r"(?:Pt|点|分)?" if field == "score" else r"位"
    match = re.fullmatch(r"([0-9]{1,7}|[0-9]{1,3}(?:,[0-9]{3}){1,2})\s*" + suffix, text_value(text), re.I)
    if not match:
        return None
    value = int(match[1].replace(",", ""))
    return value if field == "score" or 1 <= value <= 99 else None


def completion_panel(tokens, read_ocr):
    """初的完成卡中，评级和最终考试名次位于各自标签上方。"""
    if not read_ocr:
        return None
    tokens = eligible(tokens)
    exams = [item for item in tokens if re.fullmatch(FINAL_EXAM, text_value(item["text"]))
             and 940 <= item["box"][1] <= 1060 and item["box"][0] < 300]
    grades = [item for item in tokens if re.fullmatch(r"プロデュース評価|培育评价|培育評價", text_value(item["text"]))
              and item["box"][0] >= 360]
    if len(exams) != 1 or len(grades) != 1 or abs(exams[0]["box"][1] - grades[0]["box"][1]) > 20:
        return None
    if not any(re.fullmatch(r"完了する|完成|结束|結束", text_value(item["text"])) and item["box"][1] >= 1080 for item in tokens):
        return None
    x, y, w, _ = exams[0]["box"]
    place_roi = [int(x + w / 2 - 65), y - 241, 145, 165]
    x, y, w, _ = grades[0]["box"]
    grade_roi = [int(x + w / 2 - 125), y - 270, 250, 260]
    # 全屏 OCR 可能只读出 A 并漏掉独立的加号，
    # 因此在已核验的完成卡布局内读取完整评级区域。
    return {"rank": region_reading([], grade_roi, "rank", read_ocr),
            "place": region_reading([], place_roi, "place", read_ocr, exam_value)}


def final_exam_observation(tokens, read_ocr=None):
    """只读取明确标注的最终考试结果，不将最后一节课程当作考试。"""
    tokens = eligible(tokens)
    readings = {"score": [], "place": []}
    anchors = [t for t in tokens if re.fullmatch(FINAL_EXAM + r"(?:結果|结果)?", text_value(t["text"]))]
    under_heading = []
    if len(anchors) == 1:
        x, y, w, _ = anchors[0]["box"]
        under_heading = [t for t in tokens if x - 30 <= t["box"][0] <= x + w + 30 and y <= t["box"][1] <= y + 450]
    for item in tokens:
        text = text_value(item["text"])
        if item in under_heading and (place := re.fullmatch(r"第?([1-9][0-9]?)位", text)):
            readings["place"].append({"value": int(place[1]), "tokens": [anchors[0], item], "method": "below_final_exam_heading"})
        match = EXAM_FIELD.fullmatch(text)
        if not match or (not match[1] and item not in under_heading):
            continue
        field = "score" if match["score"] else "place"
        inline = exam_value(match["value"], field, labeled=True)
        if inline is not None:
            readings[field].append({"value": inline, "tokens": [item], "method": "explicit_final_exam_label"})
            continue
        x, y, w, h = item["box"]
        for other in tokens:
            ox, oy, _, oh = other["box"]
            if x + w <= ox <= x + w + 180 and abs(oy - y) <= max(h, oh) / 2:
                value = exam_value(other["text"], field, labeled=True)
                if value is not None:
                    readings[field].append({"value": value, "tokens": [item, other], "method": "final_exam_same_row"})
        if field == "score":
            labels = [t for t in tokens if exam_value(t["text"], "score") is None]
            readings[field].append(region_reading(tokens, label_region(item, "score", labels), "score", read_ocr, exam_value))
    if not anchors and not any(readings.values()):
        return {key: unknown("final_exam_label_missing") for key in readings}
    return {key: merge_readings(items) for key, items in readings.items()}


def selection_parameters(tokens, read_ocr=None):
    """选拔回忆页以属性名定位。缺一项时用同列百分比补位，不推算列宽。"""
    columns = sorted(t["box"] for t in tokens if text_value(t["text"]).endswith("%"))
    heading = any(re.fullmatch(HIF_EXAM_LABEL, text_value(t["text"])) for t in tokens)
    if not heading and len(columns) != 3:
        return None
    labels = {}
    for key in ATTRIBUTES:
        hits = [t["box"] for t in tokens if re.fullmatch(LABELS[key], text_value(t["text"]))]
        if len(hits) > 1:
            return None
        if hits:
            x, y, w, h = hits[0]
            labels[key] = [x, y + h, max(w, 88), h]
    if len(labels) < 2 or (not heading and len(labels) != 3):
        return None
    # 只接受同一行的属性名，避免把别处的同名卡牌或课程当成属性。
    tops = [box[1] for box in labels.values()]
    if max(tops) - min(tops) > min(box[3] for box in labels.values()):
        return None
    if len(columns) == 3:
        for key, (x, y, w, h) in zip(ATTRIBUTES, columns):
            left, top, width, height = labels.get(key, [x, y - h, w, h])
            if not (x <= left + width / 2 <= x + w and top < y <= top + 2 * height):
                return None
            labels[key] = [left, top, x + w + h - left, y - top]
    return {key: region_reading(tokens, roi, key, read_ocr) for key, roi in labels.items()}


def read_fields(tokens, read_ocr=None):
    """读取明确的最终评价字段，考试分数与投票数分别处理。"""
    all_tokens = tokens
    tokens = eligible(tokens)
    panel = final_evaluation_panel(all_tokens, read_ocr)
    if panel is not None:
        return panel
    result = {field: unknown("final_evaluation_label_missing") for field in FIELDS}
    parameters = selection_parameters(tokens, read_ocr)
    if parameters:
        result.update(parameters)
        return result
    if not any(PAGE_LABEL.search(text_value(token["text"])) for token in tokens):
        return result
    for field in FIELDS:
        readings = []
        for label in tokens:
            match = label_match(label, field)
            if not match:
                continue
            inline = parsed_value(match[1], field)
            if inline is not None:
                readings.append({"value": inline, "method": "inline_label", "tokens": [label]})
                continue
            # 同行数值须位于标签右侧且唯一。
            x, y, w, h = label["box"]
            row = [item for item in tokens if item is not label and x + w <= item["box"][0] <= x + w + 160
                   and abs(item["box"][1] + item["box"][3] / 2 - y - h / 2) <= max(h, item["box"][3]) / 2]
            value, evidence = field_value(row, field)
            if value is not None:
                readings.append({"value": value, "method": "right_of_label", "tokens": [label, *evidence]})
            roi = label_region(label, field, tokens)
            for candidate in region_candidates(all_tokens, roi, field, read_ocr):
                readings.append({**candidate, "method": "below_label", "tokens": [label, *candidate["tokens"]]})
        result[field] = merge_readings(readings)
    return result


def player_row(tokens, border=None):
    """各剧本均以本人日志按钮定位同行 Pt。HIF 可用已核验的高亮行补缺，两个位置冲突时放弃。"""
    logs = [t for t in tokens if t["box"][0] > 550 and 250 < t["box"][1] < 1080
            and re.sub(r"\s+", "", text_value(t["text"])) in LOG_LABELS]
    if len(logs) > 1 or (not logs and border is None):
        return None
    y = logs[0]["box"][1] + logs[0]["box"][3] / 2 if logs else border
    if border is not None and abs(y - border) > 20:
        return None
    scores = [t for t in tokens if inside(t, [175, y - 55, 215, 110]) and text_value(t["text"]).lower().endswith("pt")]
    score = None
    if len(scores) == 1 and (value := exam_value(scores[0]["text"], "score")) is not None:
        score = {"value": value, "status": "observed", "evidence": logs + scores}
    return y, logs, score


def ranking_observation(tokens):
    tokens = eligible(tokens)
    row = player_row(tokens)
    if not row:
        return None
    _, logs, score = row
    ranks = [t for t in tokens if t["box"][0] < 150 and abs(t["box"][1] - logs[0]["box"][1]) < 70
             and re.fullmatch(r"[1-9](?:st|nd|rd|th)", text_value(t["text"]), re.I)]
    if score is None or len(ranks) != 1:
        return None
    return {"score": score, "place": {"value": int(ranks[0]["text"][0]), "status": "observed", "evidence": logs + ranks}}


def highlighted_player_row(image):
    """本人行有两条贯穿榜单的细白边，宽色块、单条分隔线和多重候选不作为依据。"""
    if image is None or image.shape != (1280, 720, 3):
        return None
    import numpy as np

    white = (image[200:750, 60:660, :3].min(axis=2) > 225).mean(axis=1) > .92
    edges = np.flatnonzero(np.diff(white, prepend=False, append=False)).reshape(-1, 2)
    lines = [200 + int((start + end - 1) // 2) for start, end in edges if end - start <= 5]
    rows = [(a + b) // 2 for a, b in zip(lines, lines[1:]) if 128 <= b - a <= 147]
    return rows[0] if len(rows) == 1 else None


def read_hif_final(raw_ocr):
    """本战首轮只记排名。末轮要求胜负标题和本人名次一致，合计和本轮加分分开读取。"""
    tokens = eligible(raw_ocr)
    heading = {re.sub(r"\s+", "", text_value(t["text"])) for t in tokens if t["box"][0] < 270 and t["box"][1] < 220}
    row = player_row(tokens)
    if not row or not heading.intersection({"現在順位", "当前排名"}):
        return None
    y, logs, _ = row
    first = bool(heading.intersection({"ラウンド1結果", "第1轮结果"}))
    failed = bool(heading.intersection({"敗退", "败退"}))
    won = bool(heading.intersection({"優勝", "优胜"}))
    if sum((first, failed, won)) != 1:
        return None
    # 日服三行排名的「ログ」位于本人得分右侧；排除相邻行及右侧按钮。
    scores = sorted((t for t in tokens if 195 <= t["box"][0] < 550 and abs(t["box"][1] + t["box"][3] / 2 - y) < 32),
                    key=lambda t: t["box"][0])
    parts = re.sub(r"\s+", "", "".join(text_value(t["text"]) for t in scores)).split("+")
    values = [parsed_value(part, "score") for part in parts]
    if None in values or len(values) != (1 if first else 2) or values[0] < values[-1]:
        return None
    place = next((i for i, center in enumerate((310, 490, 670), 1) if abs(y - center) < 48), None)
    if not place or (failed and place == 1) or (won and place != 1):
        return None
    return {"stage": "本战", "round": 1 if first else 2, "place": place, "score": values[-1],
            "total": values[0], "outcome": "intermediate" if first else "passed" if won else "failed"}, logs[0]["box"]


def hif_exam_result(event, observation):
    """同一行读取本人分数，优先按晋级线区分胜负，不能按触发节点推断。"""
    if event.get("node") not in HIF_RESULT_NODES:
        return None
    if event["node"] in HIF_FINAL_NODES:
        result = read_hif_final(observation.get("raw_ocr") or [])
        return {"event_id": event["event_id"], **result[0]} if result else None
    result = read_hif_exam(observation.get("raw_ocr") or [], observation.get("hif_player_row"),
                           require_heading=event["node"] == "ProduceHIFButton")
    return {"event_id": event["event_id"], **result[0]} if result else None


def read_hif_exam(raw_ocr, border=None, *, require_heading=True):
    """实时与回放共用本人行判定，返回考试结果及可见的本人日志按钮框。"""
    tokens = eligible(raw_ocr)
    row = player_row(tokens, border)
    if not row:
        return None
    y, logs, score = row
    rounds, cutoffs = set(), []
    heading = False
    for token in tokens:
        text = re.sub(r"\s+", "", text_value(token["text"]))
        x, top, _, h = token["box"]
        if match := re.fullmatch(HIF_EXAM_LABEL + r"([1-3])(?:突破ライン|通过线|晋级分数线|晉級分數線)", text):
            rounds.add(int(match[1]))
            cutoffs.append(top + h / 2)
        elif x < 290 and top < 245:
            if re.fullmatch(r"H\.?I\.?F\.?" + HIF_EXAM_LABEL, text, re.I):
                heading = True
            if match := re.fullmatch(r"第([1-3])[回次轮輪](?:結果|结果)?", text):
                rounds.add(int(match[1]))
    if require_heading and not (heading and len(rounds) == 1):
        return None
    if len(cutoffs) > 1 or (not logs and not (heading and cutoffs)):
        return None
    # 晋级线不能落在本人行内。未识别到晋级线时只认同行的结果文字。
    if cutoffs and abs(cutoffs[0] - y) < 70:
        return None
    outcomes = {HIF_OUTCOMES[text] for t in tokens
                if inside(t, [0, y - 55, 150, 110]) and (text := text_value(t["text"])) in HIF_OUTCOMES}
    if cutoffs:
        outcomes.add("passed" if y < cutoffs[0] else "failed")
    if len(outcomes) != 1:
        return None
    result = {"round": next(iter(rounds)) if len(rounds) == 1 else None,
              "outcome": outcomes.pop(), "score": score["value"] if score else None}
    return result, logs[0]["box"] if logs else None


class FinalExamTracker:
    """排名先出现、最终考试标签后出现；仅关联同一场结束窗口，拒绝跨战斗沿用。"""

    def __init__(self, scenario):
        self.scenario = scenario
        self.pending = None
        self.final_audition = None

    def observe(self, event, observation=None):
        if event.get("kind") in ("battle_invocation_start", "exam_failure_or_retry", "produce_gameplay_entry"):
            self.pending = None
            self.final_audition = None
        if observation is None or self.scenario not in ("初", "NIA"):
            return
        ranking = observation.get("exam_ranking")
        if ranking:
            self.pending = {key: {**value, "source_event_id": event.get("event_id")} for key, value in ranking.items()}
        tokens = eligible(observation.get("raw_ocr") or [])
        if self.scenario == "NIA":
            heading = [t for t in tokens if re.fullmatch(r"最終オーディション|最终试镜|最終試鏡", text_value(t["text"]))
                       and 180 < t["box"][0] < 450 and 200 < t["box"][1] < 400]
            outcomes = [t for t in tokens if re.fullmatch(r"不合格|合格", text_value(t["text"]))
                        and 250 < t["box"][0] < 550 and 550 < t["box"][1] < 800]
            # 胜利页会以“1 位”代替“合格”。同时核对本场本人排名和终试标题，避免串入此前的试镜。
            if len(heading) != 1:
                return
            if len(outcomes) == 1:
                outcome = "failed" if text_value(outcomes[0]["text"]) == "不合格" else "passed"
            elif not outcomes and self.pending and (self.pending.get("place") or {}).get("value") == 1:
                place_tokens = [t for t in tokens if inside(t, [260, 550, 210, 235])]
                number = [t for t in place_tokens if text_value(t["text"]) == "1"]
                unit = [t for t in place_tokens if text_value(t["text"]) == "位"]
                first = [t for t in place_tokens if re.fullmatch(r"1\s*位", text_value(t["text"]))]
                if len(first) == 1:
                    outcomes = first
                elif len(number) == len(unit) == 1 and number[0]["box"][0] < unit[0]["box"][0]:
                    outcomes = number + unit
                else:
                    return
                outcome = "passed"
            else:
                return
            if self.final_audition is None or self.final_audition["outcome"] != outcome:
                self.final_audition = {"outcome": outcome, "event_id": event.get("event_id"),
                                       "evidence": heading + outcomes,
                                       "score": (self.pending or {}).get("score", unknown("ranking_not_observed")),
                                       "place": (self.pending or {}).get("place", unknown("ranking_not_observed"))}
            observation["final_audition"] = self.final_audition
            self.pending = None
            return
        # 只接受左上角的最终考试页面标签，不用完成卡上的历史标签关联旧排名。
        confirmed = any(re.fullmatch(FINAL_EXAM, text_value(t["text"]))
                        and t["box"][0] < 200 and t["box"][1] < 180 for t in tokens)
        if confirmed and self.pending:
            final = observation["final_exam"]
            for key, value in self.pending.items():
                final[key] = merge_readings([final[key], value])
            self.pending = None


def settlement_observation(tokens, read_ocr=None, match_templates=None, *, hif_event=None, image=None):
    visible = eligible(tokens)
    if hif_event and hif_event.get("node") == "ProduceHIFFinalHistoryClose" and any(
        text_value(t["text"]) in {"本戦", "正赛"} and inside(t, [345, 90, 180, 90]) for t in visible
    ):
        # 本战结束后从履历读取最终评价，不能用两轮合计替代。
        fields = {k: region_reading(visible, roi, k, read_ocr) for k, roi in {
            "Vo": [220, 473, 103, 38], "Da": [362, 473, 91, 38], "Vi": [496, 473, 98, 38],
        }.items()}
        fields["score"] = region_reading(visible, [139, 233, 195, 72], "score", read_ocr,
                                         lambda text, field: parsed_value(re.sub(r"(?i)pt$", "", text), field))
        score = fields["score"]["value"]
        fields["rank"] = history_rank(image, score) or region_reading(visible, [38, 225, 101, 80], "rank", read_ocr)
        if fields["rank"]["value"] is None:
            fields["rank"] = region_reading(visible, [54, 226, 82, 85], "rank", read_ocr)
    else:
        fields = parameter_panel(tokens, read_ocr, match_templates) or read_fields(tokens, read_ocr)
    fan_votes = unknown("final_fan_vote_label_missing")
    if any(PAGE_LABEL.search(text_value(item["text"])) for item in visible):
        labels = [item for item in visible if re.fullmatch(r"ファン投票数|粉丝投票数|粉絲投票數", text_value(item["text"]))]
        if len(labels) == 1:
            fan_votes = region_reading(tokens, label_region(labels[0], "score", visible), "score", read_ocr)
    final_exam = final_exam_observation(tokens, read_ocr)
    completion = completion_panel(tokens, read_ocr)
    if completion is not None:
        fields["rank"] = completion["rank"]
        final_exam["place"] = merge_readings([final_exam["place"], completion["place"]])
    result = {"schema_version": 2, "settlement": fields, "raw_ocr": tokens, "fan_votes": fan_votes, "final_exam": final_exam,
              "exam_ranking": None if hif_event else ranking_observation(tokens),
              "evaluation_page_observed": any(value["value"] is not None for value in fields.values()),
              "settlement_fields_complete": all(value["value"] is not None for value in fields.values()),
              "game_action_confirmed": None}
    if hif_event and hif_event.get("node") in HIF_RESULT_NODES:
        result["hif_player_row"] = highlighted_player_row(image)
        if exam := hif_exam_result(hif_event, result):
            result["hif_exam"] = exam
    return result
