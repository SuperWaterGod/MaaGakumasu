"""试镜专用的固定栏位、数字和面板识别。颜色使用 Maa 的 BGR 顺序。"""

import numpy as np
from utils.image_io import read_image

from .icons import gray, normalized, load_gallery, resize_image
from .state import exam_turn_ring, player_score_roi, _exam_attribute_color, extra_turn_badge_visible
from .catalog import normalize_name


def spans(mask):
    edges = np.flatnonzero(np.diff(np.r_[False, mask.any(axis=0), False]))
    for left, right in zip(edges[::2], edges[1::2]):
        part = mask[:, left:right]
        ys = np.flatnonzero(part.any(axis=1))
        yield left, part[ys[0] : ys[-1] + 1]


def digit(mask):
    """按七个笔画区域的前景占比区分数字。残缺字形和多解均留空。"""
    h, w = mask.shape
    if not 0.35 <= w / h <= 0.99 or not .15 < mask.mean() < .85:
        return None
    rows = ((np.arange(20) + .5) * h / 20).astype(int)
    cols = ((np.arange(15) + .5) * w / 15).astype(int)
    strokes = mask[np.ix_(rows, cols)].reshape(5, 4, 3, 5).mean(axis=(1, 3))
    top, middle, bottom = strokes[::2, 1]
    # 左上、右上、左下、右下四处竖笔画，与上中下三处横笔画组合。
    (ul, ur), (ll, lr) = strokes[1::2, ::2]
    # 细体 2 和 7 的斜笔相近，只有 2 的底横贯穿字宽。
    base = mask[-2:].any(axis=0).mean()
    candidates = (
        min(top, ul, ur, ll, lr, bottom) >= .5 and middle < .2,
        ur < .3 and lr < .3 and min(top, middle) >= .5 and bottom >= .75,
        min(top, ur) >= .6 and lr < .3 and ll < .55 and base >= .8,
        ul < .35 and ll < .25 and min(top, bottom, lr) >= .5 and middle >= .2,
        ul < .35 and ur >= .35 and min(ll, lr) >= .5 and bottom < .65,
        ul >= .4 and ur < .3 and ll < .25 and min(top, lr, bottom) >= .5,
        min(top, ll, lr, bottom) >= .5 and ur < .3,
        top >= .5 and ur >= .3 and ll < .35 and lr < .2 and base < .45,
        min(top, ul, ur, middle, ll, lr, bottom) >= .5,
        min(top, ul, ur, bottom) >= .5 and ll < .35 and middle >= .4 and lr >= .2 and base < .45,
    )
    return candidates.index(True) if sum(candidates) == 1 else None


def number(image, x, y, w, h, height, *, dark=False, outlined=False, orange=False):
    from .rewards import components

    crop = image[y : y + h, x : x + w]
    # 小号描边数字的细笔画经过抗锯齿后亮度偏低。
    threshold = 190 if outlined and height <= 15 else 202
    mask = crop[:, :, 0] < 150 if orange else crop.max(2) < 165 if dark else crop.min(2) > threshold
    if outlined:
        labels = np.zeros(mask.shape, dtype=np.int32)
        boxes = sorted((box, n) for n, (box, _) in enumerate(components(mask, labels=labels), 1) if box[1] and box[1] + box[3] < h)
        parts = ((l, labels[t : t + dh, l : l + dw] == n) for (l, t, dw, dh), n in boxes)
    else:
        parts = spans(mask)
    result = []
    for left, part in parts:
        if not height <= len(part) <= height * (1.2 if outlined else 1.35) or part.shape[1] < height * 0.36:
            continue
        value = digit(part)
        if value is None:
            return None
        result.append(str(value))
    return int("".join(result)) if result else None


def selection(image):
    values = {i: number(image, x, 415, 108, 36, 24) for i, x in enumerate((159, 325, 491), 1)}
    hp = number(image, 385, 53, 47, 31, 17)
    return values, hp


def turn_rates(image):
    return [number(image, x, 228, 105, 37, 24, dark=True) for x in (124, 321, 518)]


def field(value, roi=None):
    return dict(
        value=value, roi=roi, status="observed" if value is not None else "unknown", source="geometry", confidence=1 if value is not None else 0
    )


def gauges(image):
    left = [30, 69, 65, 43]
    turns = number(image, *left, 28)
    score = player_score_roi(image[:, :, ::-1])
    attr = _exam_attribute_color(image[:, :, ::-1])
    return dict(
        turns_remaining=field(turns, left),
        attribute=field(attr),
        attribute_multiplier_percent=field(number(image, 110, 83, 108, 34, 23)),
        score=field(number(image, score[0] + 9, 127, score[2] - 4, 41, 26, outlined=True) if score else None),
        stamina=field(number(image, 574, 211, 67, 33, 20, outlined=True)),
        genki=field(number(image, 630, 177, 77, 29, 17, outlined=True)),
    )


def panel_title(tile, read_title):
    """只将分隔线上方的名称行交给 OCR，排除数值和说明区。"""
    title = np.ascontiguousarray(tile[10:55, 98:614])
    return read_title(title, [0, 0, title.shape[1], title.shape[0]]) if read_title else []


def item_art(icons, tile):
    """道具面板不显示外框，比较挂环以下的插画及独立的强化加号。"""
    gallery = load_gallery(str(icons.directory), icons.idol_id).get("p_item")
    if not gallery:
        return None
    entries, _, _, art = gallery
    views = [resize_image(tile[56 - r : 56 + r, 56 - r : 56 + r], 128, 128) for r in (34, 36, 38, 40)]

    def features(images):
        return normalized(images[:, 14:114:3, 14:114:3].reshape(len(images), -1))

    matches = features(art) @ features(np.stack([gray(view) for view in views])).T
    scores = matches.max(axis=1)
    best = int(scores.argmax())
    if scores[best] < 0.70:
        return None
    base = entries[best]["database_name"].rstrip("+")
    # 同形异色的道具在灰度图库中分差很小。仅在两张原图确实不同的像素上复核颜色。
    rivals = [i for i in np.flatnonzero(scores > scores[best] - 0.09) if entries[i]["database_name"].rstrip("+") != base]
    if rivals:
        def color(i):
            return resize_image(read_image(entries[i]["icon_path"]), 128, 128)[15:-15, 15:-15].astype(np.float32)

        query = views[matches[best].argmax()][15:-15, 15:-15]
        ref = color(best)
        error = np.linalg.norm(query - ref, axis=2)
        for i in rivals:
            other = color(i)
            mask = np.max(abs(ref - other), axis=2) > 60
            if mask.sum() < 100 or np.mean((error + 15 < np.linalg.norm(query - other, axis=2))[mask]) < 0.8:
                return None
    variants = [e for e in entries if e["database_name"].rstrip("+") == base]
    if len(variants) == 1:
        return variants[0]["catalog_id"]
    plus = plus_count(tile[14:57, 99:615])
    keys = {e["catalog_id"] for e in variants if e["database_name"] == base + "+" * plus}
    return next(iter(keys)) if len(keys) == 1 else None


def plus_count(crop):
    from .rewards import components

    # 不可用手牌的标题底色与字形一起变暗，按底色亮度同比调整阈值。
    light = crop.max(2)
    ink = light < min(130, np.median(light) * (130 / 240))
    count = 0
    for (x, y, w, h), size in components(ink):
        if x < crop.shape[1] * 0.45 or not 7 <= h <= 21 or abs(h - w) > 2 or not 0.18 < size / (h * w) < 0.55:
            continue
        mark = ink[y : y + h, x : x + w]
        ys, xs = np.ogrid[:h, :w]
        cross = (abs(ys - (h - 1) / 2) < h * 0.14) | (abs(xs - (w - 1) / 2) < w * 0.14)
        if np.count_nonzero(mark & ~cross) <= 2 and mark.sum(0).max() >= h - 1 and mark.sum(1).max() >= w - 1 and mark[h // 2, w // 2]:
            count += 1
    return count


def empty_hand(image):
    """空手提示为横跨手牌区的暗带和居中单行白字。漏框或动画不能单独证明空手。"""
    line = image[970:1035].min(2) > 200
    xs = np.flatnonzero(line.any(0))
    if not 15 <= (line.sum(1) > 6).sum() <= 30 or not 180 <= len(xs) <= 400 or abs(xs[0] + xs[-1] - 720) > 24:
        return False
    light = image[890:1115].mean((1, 2))
    return bool(light[:10].mean() - light[16:26].mean() > 15 and light[-10:].mean() - light[-26:-16].mean() > 15)


def exam_state(reader, image, stability_only=False):
    fields = gauges(image)
    turns = fields["turns_remaining"]["value"]
    attr = fields["attribute"]["value"]
    ring = exam_turn_ring(image[:, :, ::-1], turns, attr) if turns and attr else None
    # 属性底色受舞台背景影响时，保留可核验的数字，交由同场日程和唯一倍率确认回合。
    present = bool(ring or (turns and fields["attribute_multiplier_percent"]["value"] and (attr or fields["score"]["value"] is not None)))
    state = dict(layout="exam", hud_present=present, fields=fields, turn_ring=ring, buffs=[], stability_only=stability_only)
    if not present:
        return state
    if turns == 1:
        state["extra_turn_badge"] = extra_turn_badge_visible(image)
    reader.layout = "exam"
    for group in reader._matches(image, "buff", []):
        hit = group[0]
        spec = hit["definition"]
        if hit["score"] < spec["threshold"] or any(
            other["definition"]["key"] != spec["key"] and hit["score"] - other["score"] < reader.ambiguity_margin for other in group
        ):
            continue
        box = hit["box"]
        dx, dy, w, h = spec["reading"]["roi_offset"]
        value = number(image, box[0] + dx, box[1] + dy, w, h, max(10, int(h * 0.45)), outlined=True)
        state["buffs"].append(dict(key=spec["key"], name=spec["name"], unit=spec["unit"], box=box, **field(value)))
    return state


def tiles(sheet):
    edges = np.flatnonzero(np.diff(np.r_[False, (sheet[:, 9] > 252).all(1), False]))
    for start, end in zip(edges[::2], edges[1::2]):
        if end - start >= 70:
            if end == len(sheet) and end - start < 100:
                raise ValueError("面板末项被截断")
            yield sheet[start:end]


# 名称只关联原生字段，不从文案提取触发条件或参数。
_STATUS_NAMES = {
    "好調": "parameter_buff", "絶好調": "parameter_buff_multiple", "集中": "lesson_buff",
    "やる気": "aggressive", "好印象": "review", "応援": "enchant",
    "スキルカード使用数追加": "additional_uses", "消費体力減少": "stamina_consumption_down",
    "消費体力増加": "stamina_consumption_add", "パラメータ上昇量増加": "lesson_parameter_multiple",
    "消費体力削減": "stamina_consumption_down_fix", "消費体力追加": "stamina_consumption_add_fix",
    "低下状態無効": "anti_debuff", "集中効果増加": "lesson_buff_multiple", "好印象効果増加": "review_multiple",
    "発動予約": "timers", "パラメータ上昇量減少": "lesson_parameter_multiple_down",
}


def panel_status(tile, vision):
    """复用主画面的图标库。面板图标大小和遮挡不同，近似命中只核对名称。"""
    icon = np.ascontiguousarray(tile[:100, :100])
    margin = vision.state_reader.ambiguity_margin
    scores = {}
    for spec in vision.state_reader.templates:
        if spec["kind"] != "buff":
            continue
        for hit in vision.match_buff_templates(icon, dict(spec, roi=[20, 20, 72, 72], threshold=.95 - margin)):
            key = spec["id"]
            scores[key] = max(scores.get(key, 0), hit["score"])
    if scores:
        best = max(scores, key=scores.get)
        if scores[best] >= .95 and all(scores[best] - score >= margin for k, score in scores.items() if k != best):
            key = _PANEL_BUFFS.get(best)
            if key:
                return key
    names = {normalize_name(t["text"]).removesuffix("おすすめ効果") for t in panel_title(tile, vision._read_title) if t["confidence"] >= .9}
    matches = {_STATUS_NAMES[name] for name in names if name in _STATUS_NAMES}
    if len(matches) != 1:
        raise ValueError("开场状态图标与名称未确认")
    return matches.pop()


_PANEL_BUFFS = {
    "good_condition": "parameter_buff", "perfect_condition": "parameter_buff_multiple",
    "concentration": "lesson_buff", "motivation": "aggressive", "good_impression": "review",
    "half_cost": "stamina_consumption_down", "double_cost": "stamina_consumption_add",
    "additional_card_uses": "additional_uses", "nullify_debuff": "anti_debuff",
}


def opening_status(sheet, enchants, directory, vision):
    from .onnx_effects import enchant_limits

    statuses, triggers, sources = [], [], []
    extra = None
    for index, tile in enumerate(tiles(sheet)):
        if index == 0 and len(tile) > 400:
            # 指针栏为灰底深色箭头，反色后与主画面的通常指针做去均值相关匹配。
            arrow = 255 - tile[:120, :110]
            neutral = next((s for s in vision.state_reader.templates if s["id"] == "stance_neutral"), None)
            if not neutral or not vision.match_buff_templates(arrow, dict(neutral, roi=[20, 25, 82, 94], method=5, threshold=.6)):
                raise ValueError("开场指针未确认")
            charge = number(tile, 555, 55, 47, 42, 15, outlined=True)
            if charge is None:
                raise ValueError("全力值未确认")
            statuses.append(["full_power_point", charge, -1])
            continue
        key = panel_status(tile, vision)
        if key in ("timers", "lesson_parameter_multiple_down"):
            sources.append(key)
        elif key in ("lesson_parameter_multiple", "lesson_buff_multiple", "review_multiple"):
            # 只接受蓝色上箭头的独立百分比。同行另有期限或计数时不猜持续时间。
            marks = list(spans(tile[53:95, 102:-28, 2] < 165))
            if not marks or not 12 <= len(marks[-1][1]) <= 17 or marks[-1][0] > 72:
                raise ValueError("得分倍率或期限未确认")
            value = number(tile[:, :, 2:], 102, 53, marks[-1][0], 42, 19, dark=True)
            if not value:
                raise ValueError("得分倍率未确认")
            statuses.append([key, value / 100, -1])
        elif key == "enchant":
            if len(enchants) != 1 or triggers or not (limits := enchant_limits(enchants[0], None, None, directory)):
                raise ValueError("应援引用或期限不唯一")
            triggers.append(limits[:3])
        else:
            turns = key in ("parameter_buff", "parameter_buff_multiple")
            cost = key in ("stamina_consumption_down", "stamina_consumption_add")
            width = 24 if turns or cost or key == "additional_uses" else 90
            value = number(tile[:, :, 2:], 102, 53, width, 42, 19, dark=True)
            if value is None:
                raise ValueError("开场状态数字未确认")
            if key == "additional_uses":
                if extra is not None:
                    raise ValueError("额外行动记录重复")
                extra = value
                continue
            if cost:
                statuses.append([key, 1, value])
            else:
                statuses.append([key, value, value if turns else -1])
    if not (statuses or triggers or sources or extra is not None) or len(triggers) != len(enchants):
        raise ValueError("开场状态列表不完整")
    return dict(status=statuses, ench=triggers, additional_uses=extra or 0, stance=[None, 0], opening_sources=sources)


def result_panel(image, final, nia_match=None, *, hif_selection=False):
    """核对排名页。NIA 已进入奖励页时，核对同一行的三个属性图标。"""
    from .settlement import PARAMETER_ICONS, parameter_icons, highlighted_player_row

    blue, green, red = image[1100:1160, 240:475].transpose(2, 0, 1)
    if ((red > 235) & (green < 190) & (blue < 110)).mean() < 0.85:
        if not nia_match:
            return False
        icons = {key: dict(spec, roi=[x, 610, 95, 80]) for (key, spec), x in zip(PARAMETER_ICONS.items(), (35, 262, 490))}
        return parameter_icons(lambda spec: nia_match(image, spec), icons) is not None
    # NIA 和 HIF 再挑战次数用尽时左键变灰，仍须核对右键和排名区。
    if not (nia_match or hif_selection or final) and (image[1100:1160, 34:184].min(2) > 218).mean() < 0.65:
        return False
    if not final:
        return highlighted_player_row(image) is not None
    # HIF 本战为三行大号名次，每行下方均有连续色条。
    return all((image[y - 6 : y + 6, 225:300].max(2) > 175).mean() > 0.8 for y in (355, 535, 715))
