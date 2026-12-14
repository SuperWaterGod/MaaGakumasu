"""将已识别的战斗效果与 GKMSUINet master 字段核对。"""

import re
import json
import unicodedata
from functools import lru_cache
from itertools import product
from collections import Counter

from .catalog import normalize_name

# 只在固定词边界消除图标干扰，避免替换卡名、数值、次数和运算符。
_EFFECT_LABEL = r"(?:集中|やる気|好調|好印象|元気|全力値|スキルカード|パラメータ)"
_EFFECT_ICON = re.compile(r"(?:(?<=[、・での])[A-Z命鸣鳴今★✦◆◇✧×]{1,2}|[★✦◆◇✧])(?=" + _EFFECT_LABEL + r")")


def effect_text(value):
    value = unicodedata.normalize("NFKC", re.sub("<[^>]+>", "", value))
    value = re.sub(r"\s+", "", value)
    value = re.sub(r"スコ(?:ア|ァ(?=値))", "パラメータ", value)
    value = value.replace("ベ", "べ").replace("值", "値").replace("增加", "増加")
    value = re.sub(r"[タ夕][ー一-]ン", "ターン", value)
    value = re.sub(r"パラメ[ー一-][タ夕]", "パラメータ", value)
    value = _EFFECT_ICON.sub("", value.replace("おすすめ効果", ""))
    return value.replace("試験・ステージ中1回", "レッスン中1回")


@lru_cache(maxsize=16)
def master_rows(directory, table):
    with (directory / f"{table}.jsonl").open(encoding="utf-8") as source:
        return tuple(json.loads(line)["decoded"] for line in source)


def described_effect(row):
    return "".join(token.get("text", "") for token in row.get("produceDescriptions", ()))


@lru_cache(maxsize=1)
def enchant_index(directory):
    mapping = {}
    for row in master_rows(directory, "ProduceExamStatusEnchant"):
        body = effect_text(described_effect(row))
        if body:
            mapping.setdefault(body, set()).add(row["id"])
    return mapping


@lru_cache(maxsize=1)
def enchant_readings(directory):
    """从标准正文生成单处缺字或形近字读法。保留所有冲突 ID，不改写标题、数字和运算符。"""
    exact = enchant_index(directory)
    readings = {}
    boundaries = (
        (re.compile(r"(?<=使用す)るご(?=とに、)"), ("",)),
        (re.compile(r"(?<=すべてのスキルカード)の(?=パラメータ値)"), ("",)),
        (re.compile(r"(?<=スキルカー)ド(?=使用後|(?:の)?パラメータ値)"), ("で", "'", "ト")),
    )
    for text, ids in exact.items():
        for pattern, variants in boundaries:
            if not (match := pattern.search(text)):
                continue
            for variant in variants:
                reading = text[:match.start()] + variant + text[match.end():]
                if reading not in exact:
                    readings.setdefault(reading, set()).update(ids)
    return exact | readings


@lru_cache(maxsize=1)
def enchant_application(directory):
    definitions = {row["id"]: row for row in master_rows(directory, "ProduceExamStatusEnchant")}
    triggers = {row["id"]: row for row in master_rows(directory, "ProduceExamTrigger")}
    result = {}
    for row in master_rows(directory, "ProduceExamEffect"):
        key = row.get("produceExamStatusEnchantId")
        if row.get("effectType") != 22 or key not in definitions:
            continue
        trigger = definitions[key].get("produceExamTriggerId", "")
        interval = (triggers.get(trigger, {}).get("phaseValues") or [0])[0] if trigger.startswith("e_trigger-exam_play_count_interval-") else 0
        result.setdefault(key, set()).add((row.get("effectCount") or -1, row.get("effectTurn") or -1, interval))
    return result


def audition_enchant(body, directory, prefix):
    """试镜应援说明与实际剧本、档位及偶像效果同时匹配后，确认所用 master ID。"""
    if not prefix:
        return None
    header = re.match(r"^応援(?:(\d+)回)?(?:(\d+)ターン)?[小+×今0-9A-Zx一二]{0,2}", body)
    if not header:
        return None
    description = body[header.end():]
    if not description:
        return None
    candidates = {item for item in enchant_readings(directory).get(description, ()) if item.startswith(prefix)}
    # 尾部数值滚出视口时只查标准文本，不能再叠加缺字纠正。
    if not candidates:
        for text, ids in enchant_index(directory).items():
            if description == re.sub(r"\+\d+$", "", text):
                candidates.update(item for item in ids if item.startswith(prefix))
    if len(candidates) != 1:
        return None
    key = next(iter(candidates))
    result = enchant_limits(key, int(header[1]) if header[1] else None, int(header[2]) if header[2] else None, directory)
    return ["応援", *result] if result else None


def enchant_limits(key, visible_uses, visible_turns, directory):
    limits = enchant_application(directory).get(key, ())
    if len(limits) != 1:
        return None
    total_uses, total_turns, interval = next(iter(limits))

    if interval and (total_uses != -1 or visible_uses is not None and not 0 <= visible_uses <= interval):
        return None
    remaining_uses = -1 if total_uses == -1 else visible_uses
    remaining_turns = -1 if total_turns == -1 else visible_turns
    if remaining_uses is None or remaining_turns is None:
        return None
    return [key, remaining_uses, remaining_turns, visible_uses if interval else None]


def description_enchant(body, directory):
    """完整正文唯一匹配后，读取持续效果的剩余期限与触发计数。"""
    candidates = [(text, ids) for text, ids in enchant_readings(directory).items() if body.endswith(text) and len(text) >= 18]
    matches = []
    for text, ids in candidates:
        header = re.fullmatch(r"([^0-9]+?)(?:(\d+)回)?(?:(\d+)ターン)?[^0-9]?", body[:-len(text)])
        if header:
            matches.extend((key, header) for key in ids)
    if len({key for key, _ in matches}) != 1:
        return None
    key, header = matches[0]
    result = enchant_limits(key, int(header[2]) if header[2] else None, int(header[3]) if header[3] else None, directory)
    if not result:
        return None
    name = header[1]
    if (source := re.fullmatch(r"enchant-(p_card-.+)-enc\d+", key)) and (card := card_rows(directory).get((source[1], 0))):
        name = effect_text(card["name"]).rstrip("+")
    return [name, *result]


def card_description(text):
    text = effect_text(text)
    text = re.sub(r"[♡♥❤]コスト", "コスト", text.replace("重複不可", "").replace("熱意追加", "熱意"))
    text = re.sub(r"(?:試験|试験)・ステージ(開始時|中強化)", r"レッスン\1", text)
    # 彩色效果图标有时被 OCR 拼进正文，只在已核对的标签边界清理。
    text = re.sub(r"(?:^[内4](?=全力値消費|(?:温存|強気)[12]段階目に変更)|^(?:4日|[B8X])(?=温存)|[+★十](?=(?:温存|強気)(?:[12]段階目)?に変更|元気\+))", "", text)
    text = re.sub(r"(?<=、)[A-Z](?=スキルカード)|(?<=移動)[今★一A-Z]{1,2}(?=スキルカード)", "", text)
    text = re.sub(r"★[A-Z](?=元気\+)", "", text)
    return text.replace("试験", "試験")


def matches_card_description(observed, expected):
    if not expected:
        return False
    if isinstance(observed, (list, tuple)):
        # 仅在标准正文确有状态条件时核对缺字。单张模糊裁片不能独立补全条件。
        if "状態の場合" in expected and any("状態の場合" in view for view in observed):
            observed = [re.sub(r"状_?の場合", "状態の場合", view) for view in observed]
        if any(matches_card_description(view, expected) for view in observed):
            return True
        # 原图能读清限次脚注、去图标图能读清正文时，允许合并两份独立的完整证据。
        # 正文必须逐字吻合全部数值，脚注也必须完整出现；不靠近似文本补齐数值。
        footer = "レッスン中1回"
        if not expected.endswith(footer) or not any(view.endswith(footer) for view in observed):
            return False
        body = expected[:-len(footer)]
        return bool(body) and any(view.startswith(body) and len(view) > len(body)
                                  and not view[len(body)].isdigit() and len(view) - len(body) <= len(footer) + 2
                                  and re.findall(r"\d+", view[len(body):]) == ["1"] for view in observed)
    # 牌区已用牌旁的图标偶被拼成 R6、团6 等。必须先完整吻合正文，不能省略尾部改过的数值。
    if not observed.startswith(expected):
        return False
    tail = observed[len(expected):]
    return (not tail or re.fullmatch(r"[A-Z团习可]\d{1,2}", tail) is not None
            or expected.endswith("レッスン中1回") and re.fullmatch(r"\d{1,2}", tail) is not None)


@lru_cache(maxsize=1)
def card_rows(directory):
    return {(row["id"], row.get("upgradeCount", 0)): row for row in master_rows(directory, "ProduceCard")}


@lru_cache(maxsize=1)
def master_card_names(directory):
    names = {}
    for key, row in card_rows(directory).items():
        if name := row.get("name"):
            names.setdefault(normalize_name(name), set()).add(key)
    return names


@lru_cache(maxsize=1)
def card_description_index(directory):
    return {key: card_description(described_effect(row)) for key, row in card_rows(directory).items()}


@lru_cache(maxsize=1)
def customization_rows(directory):
    rows = {}
    for row in master_rows(directory, "ProduceCardCustomize"):
        rows.setdefault(row["id"], {})[row["customizeCount"]] = row["produceCardGrowEffectIds"]
    return rows


@lru_cache(maxsize=1)
def enchant_growths(directory):
    effects = {row["id"]: row for row in master_rows(directory, "ProduceExamEffect")}
    grows = {row["id"]: row.get("value") for row in master_rows(directory, "ProduceCardGrowEffect")}
    result = {}
    for row in master_rows(directory, "ProduceExamStatusEnchant"):
        links = row.get("produceExamEffectIds", ())
        if len(links) != 1:
            continue
        effect = effects.get(links[0], {})
        growth = effect.get("produceCardGrowEffectIds", ())
        if effect.get("effectType") == 156 and len(growth) == 1 and type(grows.get(growth[0])) is int:
            result[row["id"]] = growth[0], grows[growth[0]]
    return result


@lru_cache(maxsize=1)
def card_growth_triggers(directory):
    path = directory.parent / "card_growth_triggers.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


@lru_cache(maxsize=1)
def direct_growths(directory):
    searches = {row["id"]: set(row.get("produceCardIds", ())) for row in master_rows(directory, "ProduceCardSearch")}
    return {row["id"]: (searches.get(row.get("produceCardSearchId"), set()), tuple(row["produceCardGrowEffectIds"]))
            for row in master_rows(directory, "ProduceExamEffect")
            if row.get("effectType") == 156 and row.get("produceCardGrowEffectIds")}


def observed_stance_changes(entries, current, *, by_stance=False):
    """从首回合起核对指针变化链；段阶提升不计为指针切换。"""
    names = {"強気": "Concentration", "温存": "Preservation", "全力": "FullPower",
             "のんびり": "Leisurely", "温存強化": "OverPreservation"}
    last = None
    counts = Counter()
    if entries is None or not current:
        return None
    for raw in entries:
        text = effect_text(raw)
        if not text.startswith("指針") or not ("→" in text or "に変化" in text):
            continue
        pattern = r"(強気|温存強化|温存|全力|のんびり)(?::段階[12])?"
        match = re.fullmatch("指針" + pattern + "(?:→" + pattern + "|に変化)", text)
        if not match:
            return None
        source, target = match.groups()
        if target is None:
            if last is not None:
                return None
            target = source
        elif last != names[source]:
            return None
        if last != names[target]:
            counts[names[target]] += 1
            last = names[target]
    if last != current[0]:
        return None
    return dict(counts) if by_stance else sum(counts.values())


def growth_candidates(directory, target, source, changed_stance):
    cards = card_rows(directory)
    card = cards.get(target, {})
    origin = cards.get(source, {})
    direct = direct_growths(directory)
    candidates = set()
    for link in origin.get("playEffects", ()):
        effect = direct.get(link["produceExamEffectId"])
        if effect and (not effect[0] or target[0] in effect[0]):
            candidates.add(effect[1])
    intrinsic = card_growth_triggers(directory).get(card.get("produceCardStatusEnchantId"))
    if changed_stance and intrinsic and intrinsic[0].startswith("e_trigger-exam_stance_change_count_interval-"):
        # 一次日志可合并同一动作直接造成的成长和它触发的固有成长。
        own = tuple(intrinsic[1])
        candidates.update(effect + own for effect in tuple(candidates))
        candidates.add(own)
    return candidates


@lru_cache(maxsize=1)
def grow_parameters(directory):
    return {row["id"]: (row["effectType"], row.get("value", 1)) for row in master_rows(directory, "ProduceCardGrowEffect")}


def growth_total(directory, ids):
    counters = Counter()
    for key in ids:
        kind, value = grow_parameters(directory)[key]
        counters[kind] += value
    return counters


def reconcile_growth(directory, shown, events):
    if not events or any(not choices for choices in events):
        return None
    combinations = 1
    for choices in events:
        combinations *= len(choices)
        if combinations > 128:
            return None
    expected = growth_total(directory, shown)
    matches = set()
    for ordered in product(*events):
        applied = [item for group in ordered for item in group]
        if growth_total(directory, applied) == expected:
            matches.add(tuple(applied))
    return list(next(iter(matches))) if len(matches) == 1 else None


def observed_customizations(card, effects, directory):
    """用该卡允许的改造 ID 和次数核对效果组合。组合不唯一时缺少充分证据。"""
    row = card_rows(directory).get((card["id"], card["u"]), {})
    options = [(key, choices) for key in row.get("produceCardCustomizeIds", ())
               if (choices := customization_rows(directory).get(key))]
    maximum = row.get("maxCustomizeCount", 0)
    matches = []
    for counts in product(*[(0, *choices) for _, choices in options]):
        if not 0 < sum(counts) <= maximum:
            continue
        got = Counter(effect for count, (_, choices) in zip(counts, options) for effect in choices.get(count, ()))
        if got == Counter(effects):
            matches.append([[key, count] for count, (key, _) in zip(counts, options) if count])
    return matches[0] if len(matches) == 1 else None


# 数值、回合和次数按上游 uiobs.v2 定义编码。
STATUS_HEADERS = {
    "集中": ("lesson_buff", "value"), "好印象": ("review", "value"), "やる気": ("aggressive", "value"),
    "熱意": ("enthusiastic", "value"), "低下状態無効": ("anti_debuff", "uses"), "好調": ("parameter_buff", "turns"),
    "絶好調": ("parameter_buff_multiple", "flag"), "指針固定": ("stance_lock", "flag"),
    "集中減少": ("lesson_debuff", "value"), "弱気": ("lesson_debuff", "value"),
    "消費体力減少": ("stamina_consumption_down", "flag"), "消費体力増加": ("stamina_consumption_add", "flag"),
    "消費体力削減": ("stamina_consumption_down_fix", "value"), "消費体力追加": ("stamina_consumption_add_fix", "value"),
    "元気増加無効": ("block_restriction", "flag"), "体力回復無効": ("stamina_recover_restriction", "flag"),
    "体力回復量増加": ("stamina_recover_add", "value"), "強化状態コスト増加": ("buff_consumption_add", "flag"),
    "スランプ": ("slump", "flag"), "パニック": ("panic", "flag"), "手札減少": ("card_draw_down", "value"),
    "スキルカード使用制限": ("play_card_limit", "flag"), "追加ターン": ("extra_turn", "value"),
    "パラメータ上昇量増加": ("lesson_parameter_multiple", "percent"),
    "パラメータ上昇量減少": ("lesson_parameter_multiple_down", "percent"),
    "集中効果増加": ("lesson_buff_multiple", "percent"), "好印象効果増加": ("review_multiple", "percent"),
    "好印象強化": ("review_count_add", "value"), "全力の効果増加": ("full_power_lesson_multiple_add", "percent"),
    "強気の効果増加": ("concentration_lesson_multiple_add", "percent"),
    "熱意獲得量増加": ("enthusiastic_add", "value"),
    "集中獲得量増加": ("lesson_buff_gain_multiple", "percent"),
    "好調獲得量増加": ("parameter_buff_gain_multiple", "percent"),
    "やる気獲得量増加": ("aggressive_gain_multiple", "percent"),
    "好印象獲得量増加": ("review_gain_multiple", "percent"),
    "集中獲得量": ("lesson_buff_gain_fix", "value"), "やる気獲得量": ("aggressive_gain_fix", "value"),
    "好調獲得量": ("parameter_buff_gain_fix", "value"),
    "プライド": ("lesson_parameter_depend", "flag"),
}


def status_header(lines, hud_values=None):
    visible = effect_text(lines[0][1])
    if len(lines) > 1 and re.fullmatch(r"[+−-]?\d+(?:%|回|ターン)?(?:・?\d+ターン)?", effect_text(lines[1][1])):
        visible += effect_text(lines[1][1])
    raw = "".join(text for _, text in lines)
    body = effect_text(raw)
    # 带推荐标签的详情若只剩标题和数字，不能当成独立的简写状态。
    if "おすすめ効果" in raw and body == visible and re.fullmatch(r"[^\d]+\d+", body):
        return None
    condition = re.fullmatch(r"好調(\d+)ターン[^\d]{0,2}パラメータ上昇量を50%増加(\d+)ターン", body)
    if condition:
        turns = int(condition[1])
        return ["parameter_buff", turns, turns] if condition[1] == condition[2] else None
    review = re.fullmatch(r"好印象(\d+)ターン[^\d]{0,2}ターン終了時、パラメータを(\d+)上昇。"
                          r"ターン開始時、好印象が1減少。?", body)
    if review:
        return ["review", int(review[1]), -1] if review[1] == review[2] else None
    gain = re.fullmatch(r"[命鸣鳴今★✦◆◇✧+×]{0,2}(集中|好調|やる気|好印象)増加量増加(\d+)%(\d+)ターン.{0,2}"
                        r"\1の増加量を(\d+)%増加(\d+)ターン", body)
    if gain:
        if gain[2] != gain[4] or gain[3] != gain[5]:
            return None
        key = {"集中": "lesson_buff", "好調": "parameter_buff", "やる気": "aggressive", "好印象": "review"}[gain[1]]
        return [key + "_gain_multiple", int(gain[2]) / 100, int(gain[3])]
    # 推荐标记不属于状态名称。用标题和说明中的两个独立数值核对やる気。
    motivation = re.fullmatch(r"やる気(\d+)[^\d]{0,2}元気の増加量を(\d+)増加", body)
    if motivation:
        actual = (hud_values or {}).get("motivation")
        amount = int(motivation[2])
        if actual is not None and actual != amount:
            return None
        if motivation[1] == motivation[2]:
            return ["aggressive", amount, -1]
        # 灰色说明图标可能粘成末尾数字。只有 HUD 模板及数值独立确认时才消歧。
        if actual == amount and motivation[1].startswith(motivation[2]) and len(motivation[1]) == len(motivation[2]) + 1:
            return ["aggressive", amount, -1]
        return None
    if reduction := re.fullmatch(r"[^\d]?消費体力減少(\d+)ターン[^\d]?消費体力を50%軽減(\d+)(?:ターン|夕)?", body):
        if reduction[1] == reduction[2]:
            return ["stamina_consumption_down", 1, int(reduction[1])]
    if visible.startswith("熱意追加"):
        if amount := re.search(r"熱意の増加量を(\d+)増加(∞|\d+)ターン", body):
            value, left = int(amount[1]), -1 if amount[2] == "∞" else int(amount[2])
            header_values = re.findall(r"\d+", body[:amount.start()])
            if header_values == [amount[1]]:
                return ["enthusiastic_add", value, left]
    if "%" in body and (boost := re.search(r"パラメータ上昇量を(\d+)%増加(?:\(好印象による上昇も含む\))?$", body)):
        raw_header = body[:boost.start()]
        if re.fullmatch(r"パラメータ上[^(%]{2,10}" + boost[1] + r"%[今A-Z+×4]{0,2}", raw_header):
            return ["lesson_parameter_multiple", int(boost[1]) / 100, -1]
    if visible.startswith("熱意"):
        amount = re.search(r"パラメータ上昇量を(\d+)増加", body)
        expires = re.search(r"(\d+)ターン後のターン終了時、熱意を0にする", body)
        if amount and expires:
            turns = int(expires[1]) + 1
            # 说明同时给出当前加成和归零时点，可核对 OCR 连在一起的两个数字。
            observed = body[:amount.start()]
            if re.search(rf"(?<!\d){amount[1]}{turns}ターン[^\d]{{0,2}}$", observed):
                return ["enthusiastic", int(amount[1]), turns]
    for title, (kind, unit) in STATUS_HEADERS.items():
        match = re.fullmatch(re.escape(title) + r"(?:[+−-]?(\d+)(%|回|ターン)?)?(?:・?(\d+)ターン)?", visible)
        if not match:
            continue
        amount, suffix, duration = match.groups()
        if unit == "turns" and amount is not None and suffix == "ターン" and duration is None:
            return [kind, int(amount), int(amount)]
        if duration is None and suffix == "ターン":
            duration, amount, suffix = amount, None, None
        left = int(duration) if duration else -1
        if unit == "flag" and duration and amount is None:
            return [kind, 1, left]
        if unit == "percent" and amount is not None and suffix == "%":
            return [kind, int(amount) / 100, left]
        if unit == "uses" and amount is not None and suffix == "回":
            return [kind, int(amount), left]
        if unit == "value" and amount is not None and suffix is None:
            return [kind, int(amount), 1 if kind == "card_draw_down" else left]
    return None


def additional_card_uses(body, hud_value):
    """核对额外次数。标题里的 +1 图标与数字粘连时，要求 HUD 独立确认。"""
    # OCR 将「用」误读为「田」时，仍保留标题、次数、回合及 HUD 的独立核对。
    header = re.fullmatch(r"スキルカード([^\d+]{3,13}追加)(\+?)(\d+)回(\d+)タ[ー-]ン[^\d]?スキルカードを追加で使[用田]できる", body)
    if not header or int(header[4]) < 1:
        return None
    exact = header[1] == "使用数追加"
    digits = header[3]
    if hud_value is not None:
        if digits == str(hud_value) or header[2] == "+" and digits == f"1{hud_value}":
            return hud_value
        return None
    if exact and not (header[2] == "+" and len(digits) > 1):
        return int(digits)
    return None


def effect_definition(text):
    """去掉说明尾部随战斗变化的剩余次数和回合。"""
    return re.sub(r"\((?:(?:\d+回|\d+ターン)(?:・(?:\d+回|\d+ターン))?)?\)$", "", effect_text(text)).rstrip("。")


@lru_cache(maxsize=1)
def effect_index(directory):
    result = {}
    for row in master_rows(directory, "ProduceExamEffect"):
        description = effect_definition(described_effect(row))
        if description:
            result.setdefault(description, []).append(row)
    return result


def timed_effect(lines, directory):
    title = effect_text(lines[0][1])
    detail = effect_text("".join(text for _, text in lines[1:]))
    if timer := re.fullmatch(r"予約効果(?:(\d+)ターン後|このターン)(?:の)?(開始時|終了時)", title):
        rows = effect_index(directory).get(effect_definition(detail), ())
        ids = {row["id"] for row in rows}
        if len(ids) == 1:
            return "timers", [int(timer[1] or 0), next(iter(ids)), int(timer[2] == "終了時")]
    if timer := re.fullmatch(r"[^\d]?発動予約[^\d]{0,2}1回(\d+)ターン[^\d]{0,2}4?(\d+)ターン後[、,]?(.*)", title + detail):
        turns = int(timer[2])
        if turns < 1:
            return None
        body = effect_definition(timer[3].replace("試験・ステージ中強化", "レッスン中強化"))
        # 仅允许完整的单抽短语容错，带数量、否定或附加条件的说明必须按原文查库。
        if re.fullmatch(r"[スフ]キルカードを引し?く", body):
            body = "スキルカードを引く"
        ids = {row["id"] for row in effect_index(directory).get(body, ())}
        # 103 号效果按剩余回合登记子效果；已走过的回合不能误当原始预约时长。
        scheduled = {row["chainProduceExamEffectId"] for row in master_rows(directory, "ProduceExamEffect")
                     if row.get("effectType") == 103 and row.get("effectValue1", 0) >= turns == int(timer[1])
                     and row.get("effectCount") == 1 and row.get("chainProduceExamEffectId") in ids}
        if len(scheduled) == 1:
            return "timers", [turns, next(iter(scheduled)), 0]
    lifetime = re.search(r"(\d+)回(?:・?(\d+)ターン)?$", title)
    if not lifetime or not detail:
        return None
    rows = effect_index(directory).get(effect_definition(detail), ())
    if "効果をもう" in detail and lifetime[2]:
        keys = {(row["produceCardSearchId"], row["effectValue1"]) for row in rows if row.get("effectType") == 38}
        if len(keys) == 1:
            search, extra = next(iter(keys))
            return "pcount", [search, extra, int(lifetime[1]), int(lifetime[2])]
    if "消費体力を0にする" in detail:
        keys = {row.get("produceCardSearchId") for row in rows if row.get("effectType") == 59}
        if len(keys) == 1:
            search = next(iter(keys))
            return "costs", [search, 0, int(lifetime[1])]
    return None


GROWTH_HEADERS = {
    "パラメータ値増加": 1, "パラメータ値減少": 2, "パラメータ上昇回数増加": 3, "パラメータ上昇回数減少": 4,
    "元気値増加": 5, "元気値減少": 6, "全力値増加": 7, "全力値減少": 8,
    "コスト値減少": 12, "コスト値増加": 13, "固定体力消費減少": 14, "固定体力消費増加": 15,
    "好調ターン数増加": 16, "集中値増加": 18, "好印象値増加": 20, "やる気値増加": 22,
    "絶好調ターン数増加": 26, "消費体力減少ターン数増加": 28,
}


@lru_cache(maxsize=1)
def grow_ids(directory):
    index = {}
    for row in master_rows(directory, "ProduceCardGrowEffect"):
        index.setdefault((row["effectType"], row.get("value")), []).append(row["id"])
    return index


@lru_cache(maxsize=1)
def grow_labels(directory):
    labels = {text: {kind} for text, kind in GROWTH_HEADERS.items()}
    for row in master_rows(directory, "ProduceExamEffect"):
        for token in row.get("produceDescriptions", ()):
            kind = token.get("produceCardGrowEffectType")
            if kind is not None and (text := effect_text(token.get("text", ""))):
                labels.setdefault(text, set()).add(kind)
    return {text: next(iter(kinds)) for text, kinds in labels.items() if len(kinds) == 1}


def growth_popup_rows(tokens, directory, title="成長効果"):
    if not any(title in t["text"] and t["box"][1] < 100 for t in tokens):
        return None
    headers = sorted((t for t in tokens if 125 <= t["box"][0] <= 190 and t["box"][1] > 150), key=lambda t: t["box"][1])
    grows = []
    index = grow_ids(directory)
    labels = grow_labels(directory)
    for i, token in enumerate(headers):
        kind = labels.get(effect_text(token["text"]))
        value = None
        if i + 1 < len(headers):
            amount = headers[i + 1]
            if 4 < amount["box"][1] - token["box"][1] < 60:
                value = re.fullmatch(r"[+−-]?(\d+)(?:回|ターン|%|枚)?", effect_text(amount["text"]))
        if kind is None and value is None:
            continue
        keys = index.get((kind, int(value[1]) if value else None), ())
        if len(keys) != 1:
            return None
        grows.append(keys[0])
    return grows or None


