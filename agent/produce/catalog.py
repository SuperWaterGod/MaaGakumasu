"""技能卡、饮料和 P 道具的身份查库与结构化参考数据。"""

import copy
import json
import hashlib
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from collections import defaultdict


def normalize_name(text):
    text = unicodedata.normalize("NFKC", text).replace("＋", "+")
    return "".join(c for c in text if c.isalnum() or c == "+").casefold()


def split_variant(text):
    normalized = normalize_name(text)
    base = normalized.rstrip("+")
    return base, len(normalized) - len(base)


def unique_card_prefix(identity):
    """只接受查库已排除异名歧义的高置信前缀，不据此推断强化等级。"""
    evidence = identity.get("prefix_evidence") or {}
    return (identity.get("match_method") == "prefix" and bool(identity.get("database_card_id"))
            and evidence.get("ambiguous") is False and (identity.get("ocr_confidence") or 0) >= .95)


def translated_name(row):
    """读取数据库确认的汉化名称，补齐强化版缺失的加号。"""
    name = row.get("name_zh_cn")
    if name and row.get("upgraded") and not name.endswith(("+", "＋")):
        return name + "+"
    return name


def name_match_allowed(observed, candidate, confidence, similarity, margin):
    """完整名称共用容错规则；短名称、歧义名称和强化标记仍严格核验。"""
    base, plus = split_variant(observed)
    target, target_plus = split_variant(candidate)
    single_substitution = len(base) == len(target) and len(base) >= 5 and sum(a != b for a, b in zip(base, target)) == 1
    return (confidence >= .65 and margin >= .08 and bool(plus) == bool(target_plus)
            and base.count("+") == target.count("+") and (similarity >= .90 or similarity >= .80 and single_substitution))


class SkillCardCatalog:
    def __init__(self, path: Path | None, aliases_path=None, *, localized_names=False):
        raw = path.read_bytes() if path is not None else None
        database = json.loads(raw) if raw is not None else {"source": {}, "cards": []}
        self.sha256 = hashlib.sha256(raw).hexdigest() if raw is not None else None
        self.source = database["source"]
        self.cards = database["cards"]
        self.by_id = {card["id"]: card for card in self.cards}
        self.localized_names = localized_names
        self.entries = []
        self.exact_names = set()
        self.literal_entries = defaultdict(set)
        self.base_ids = defaultdict(set)
        aliases = {}
        if path is not None and aliases_path and aliases_path.exists():
            aliases = json.loads(aliases_path.read_text(encoding="utf-8-sig"))
        for card in self.cards:
            for game in card.get("game_keys", []):
                if game.get("table") == "ProduceCard" and game.get("upgradeCount") == 0:
                    self.base_ids[game["id"]].add(card["id"])
            names = [card["name"], translated_name(card), *card.get("aliases", []), *aliases.get(str(card["id"]), [])]
            for name in dict.fromkeys(name for name in names if name):
                base, plus = split_variant(name)
                self.entries.append((base, plus, card))
                self.exact_names.add(normalize_name(name))
                self.literal_entries[clean(name)].add(card["id"])

    def _overlap_name(self, normalized):
        """完整库名称已经出现时，允许清理少量混入的相邻卡名尾字。"""
        prefixes = set()
        for base, variant_plus, _ in self.entries:
            if len(base) < 4 or not normalized.startswith(base):
                continue
            remainder = normalized[len(base) :]
            markers = len(remainder) - len(remainder.lstrip("+"))
            suffix = remainder[markers:]
            recognized = base + "+" * markers
            if bool(markers) == bool(variant_plus) and 0 < len(suffix) <= 2 and len(recognized) / len(normalized) >= 0.75:
                prefixes.add(recognized)
        return max(prefixes, key=len) if prefixes else None

    def _truncated_name(self, normalized):
        """按可见前缀覆盖率排列候选；基础版和强化版按同名归组。"""
        base, plus = split_variant(normalized)
        if len(base) < 3 or "+" in base:
            return None
        names = {candidate for candidate, _, _ in self.entries if candidate.startswith(base) and candidate != base}
        ranked = sorted(((len(base) / len(name), name) for name in names), reverse=True)
        if not ranked:
            return None
        coverage, name = ranked[0]
        margin = coverage - ranked[1][0] if len(ranked) > 1 else 1.0
        # 不同卡名共享同一可见前缀时，名称更短只提高长度覆盖率，
        # 不能因此确认其中某张卡。
        if coverage < 0.60:
            return None
        return {
            "name": name + "+" * plus,
            "visible_prefix": base,
            "coverage": coverage,
            "candidate_margin": margin,
            "ambiguous": len(ranked) > 1,
        }

    def match_hand(self, tokens, overlap):
        """仅对试镜牌名候选逐项查库。保留未决前缀，供本场牌组继续核验。"""
        identities = [self.match(t["text"], t["confidence"], allow_overlap=overlap) for t in tokens]
        if not identities:
            return self.match("")
        valid = [i for i in identities if i.get("database_card_id")]
        if valid:
            exact = [i for i in valid if i.get("name_similarity") == 1]
            identities = exact or valid
            if len({i["database_card_id"] for i in identities}) > 1:
                return self.match("")
        return max(identities, key=lambda i: (i.get("name_similarity", 0), i["ocr_confidence"]))

    def match(self, text, ocr_confidence=1.0, *, allow_overlap=False, hand_title=False):
        normalized = normalize_name(text)
        recognized = normalized
        prefix = None
        # 额外强化仍是完整牌名，不能将母牌的双加号识别成同前缀衍生卡。
        base, markers = split_variant(normalized)
        complete_upgrade = markers > 1 and base + "+" in self.exact_names
        if allow_overlap and normalized not in self.exact_names and not complete_upgrade:
            corrected = self._overlap_name(normalized)
            if corrected:
                recognized = corrected
            else:
                prefix = self._truncated_name(normalized)
                if prefix and not prefix["ambiguous"]:
                    recognized = prefix["name"]
        base, plus = split_variant(recognized)
        result = {
            "observed_name": text,
            "normalized_name": normalized,
            "recognized_name": recognized if recognized != normalized else text,
            "observed_plus_count": plus,
            "ocr_confidence": ocr_confidence,
            "status": "unknown",
            "card_id": None,
            "database_card_id": None,
            "effective_effect_dsl": None,
            "customization": None,
            "candidates": [],
        }
        if prefix:
            result["prefix_evidence"] = prefix
        elif recognized != normalized:
            result["overlap_correction"] = {"removed_suffix": normalized[len(recognized) :], "method": "complete_catalog_prefix"}
        if len(base) < 2:
            result["unknown_reason"] = "name_missing_or_too_short"
            return result
        scores = {}
        literal_ids = self.literal_entries.get(clean(text))
        for candidate_base, candidate_plus, card in self.entries:
            if literal_ids and card["id"] not in literal_ids:
                continue
            # 可见加号选择强化条目；双加号仍标记为待确认的运行时变体。
            if bool(plus) != bool(candidate_plus) or bool(plus) != bool(card.get("upgraded", candidate_plus)):
                continue
            # 模糊匹配不得丢弃名称内部尚未解析的强化标记。
            if base.count("+") != candidate_base.count("+"):
                continue
            similarity = SequenceMatcher(None, base, candidate_base).ratio()
            if card["id"] not in scores or similarity > scores[card["id"]][0]:
                scores[card["id"]] = (similarity, card, candidate_base + "+" * candidate_plus)
        ranked = sorted(scores.values(), key=lambda item: (-item[0], item[1]["id"]))
        result["candidates"] = [
            {
                "source_id": card["id"],
                "card_id": f"skill_card_{card['id']:04d}",
                "name": card["name"],
                "name_similarity": SequenceMatcher(None, prefix["visible_prefix"], split_variant(matched_name)[0]).ratio() if prefix else score,
            }
            for score, card, matched_name in ranked[:3]
        ]
        if not ranked:
            result["unknown_reason"] = "no_catalog_variant"
            return result
        best, card, matched_name = ranked[0]
        margin = best - ranked[1][0] if len(ranked) > 1 else 1.0
        result.update(name_similarity=best, similarity_margin=margin, match_method="exact" if best == 1 else "fuzzy")
        if prefix and prefix["ambiguous"]:
            result.update(match_method="prefix_candidates", unknown_reason="shared_visible_prefix")
            return result
        # 手牌末尾可能被遮挡或与强化符号粘连。只确认明显领先的牌名，不推断强化层数。
        name_only = not name_match_allowed(recognized, matched_name, ocr_confidence, best, margin)
        if name_only:
            target, _ = split_variant(matched_name)
            shared = len(base) - 1 if allow_overlap else 3
            if not (
                hand_title and not plus and not prefix and ocr_confidence >= .85 and margin >= .20
                and len(base) >= (4 if allow_overlap else 6) and best >= (.70 if allow_overlap else .80)
                and base[:shared] == target[:shared]
            ):
                result["unknown_reason"] = "low_confidence_or_ambiguous_name"
                return result
            result.update(recognized_name=card["name"], match_method="hand_title_only")
        if prefix:
            result.update(
                recognized_name=card["name"],
                match_method="prefix",
                name_similarity=SequenceMatcher(None, prefix["visible_prefix"], split_variant(recognized)[0]).ratio(),
                similarity_margin=prefix["candidate_margin"],
            )
        bases = {base_id for game in card.get("game_keys", []) if game.get("table") == "ProduceCard"
                 for base_id in self.base_ids.get(game["id"], ())}
        result.update(
            base_source_id=next(iter(bases)) if len(bases) == 1 else None,
            database_card_id=f"skill_card_{card['id']:04d}",
            source_id=card["id"],
            database_name=card["name"],
            upgraded=bool(card.get("upgraded")),
            plan=card.get("plan"),
            type=card.get("type"),
            source_type=card.get("sourceType"),
            rarity=card.get("rarity"),
            available_customizations=card.get("availableCustomizations"),
            reference_effect_dsl={key: card.get(key, "") for key in ("conditions", "cost", "actions", "limit", "effects")},
        )
        result["base_name"] = card["name"].rstrip("+")
        if self.localized_names and (name := translated_name(card)):
            result["display_name"] = name
        # 额外强化与本条卡牌一同安装。裁切补全、模糊命中或加号不明时不能推断具体强化层数。
        extra = card.get("extra_upgrades", {}).get(str(plus)) if plus > 1 and card.get("upgraded") else None
        if extra and result["match_method"] == "exact" and margin > 0 and not prefix and "overlap_correction" not in result:
            result.update(
                status="matched", card_id=result["database_card_id"], upgrade_status="visible_catalog_variant",
                effect_resolution="catalog_extra_upgrade",
                effective_effect_dsl={**result["reference_effect_dsl"], "cost": extra["cost"], "actions": extra["actions"]},
            )
        elif name_only:
            result.update(status="base_match_variant_unresolved", unknown_reason="uncertain_title_variant", upgrade_status="unresolved", upgraded=None)
        elif plus > 1 or prefix or (allow_overlap and plus == 0):
            reason = "extra_upgrade_markers" if plus > 1 else "upgrade_not_visible_in_overlap"
            result.update(status="base_match_variant_unresolved", unknown_reason=reason, upgrade_status="unresolved", upgraded=None)
        else:
            # 名称匹配只确定库中的变体，不能确认不可见的改造或临时效果。
            result.update(
                status="matched", card_id=result["database_card_id"], upgrade_status="visible_catalog_variant", effect_resolution="catalog_reference_only"
            )
        # 额外强化可能只能查到强化版。按游戏主表关联普通版，不能把强化版的费用当成普通费用。
        if result["upgraded"] is None and card.get("upgraded"):
            ordinary = self.by_id.get(result["base_source_id"])
            if ordinary and not ordinary.get("upgraded") and ordinary["name"] == result["base_name"]:
                result["base_effect_dsl"] = {key: ordinary.get(key, "") for key in result["reference_effect_dsl"]}
        return result


def clean(text):
    return unicodedata.normalize("NFKC", text).strip()


class RewardCatalog:
    def __init__(self, skills, items_path=None):
        self.skills = skills
        self.index = defaultdict(list)
        self.literal_index = defaultdict(list)
        self.ids = {}
        self.card_names = {}
        self.item_sha256 = None
        self.item_source = None
        self.item_error = None
        self._skill_cache = {}
        for card in skills.cards:
            self._add("skill_card", card, [card["name"], *card.get("aliases", [])])
        for base, plus, card in skills.entries:
            self.card_names[base + "+" * plus] = card["name"]
            self.index[base + "+" * plus].append(("skill_card", card))
        for name, identifiers in skills.literal_entries.items():
            self.literal_index[name] = [self.ids[f"skill_card_{identifier:04d}"] for identifier in sorted(identifiers)]
        if items_path and Path(items_path).exists():
            try:
                raw = Path(items_path).read_bytes()
                items = json.loads(raw)
                if items["source"]["revision"] != skills.source["revision"]:
                    raise ValueError("Reward item and skill snapshots differ")
                for table, kind in (("drinks", "drink"), ("p_items", "p_item")):
                    for row in items[table]:
                        names = [row["name"], *row.get("aliases", [])]
                        if row.get("upgraded") and not row["name"].endswith("+"):
                            names.append(row["name"] + "+")
                        self._add(kind, row, names)
                self.item_sha256 = hashlib.sha256(raw).hexdigest()
                self.item_source = items["source"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.item_error = str(exc)
                # 可选道具快照无效时，仍保留技能卡查库能力。
                self.index = defaultdict(list, {key: [(kind, row) for kind, row in values if kind == "skill_card"]
                                                for key, values in self.index.items()})
                self.ids = {key: value for key, value in self.ids.items() if value[0] == "skill_card"}
                self.literal_index = defaultdict(list, {key: [(kind, row) for kind, row in values if kind == "skill_card"]
                                                        for key, values in self.literal_index.items()})

    @property
    def hashes(self):
        return {"skill_cards": self.skills.sha256, "reward_items": self.item_sha256}

    def display_name(self, catalog_id):
        _, row = self.ids[catalog_id]
        return (translated_name(row) if self.skills.localized_names else None) or row["name"]

    def _add(self, kind, row, names):
        key = f"{kind}_{row['id']:04d}"
        if key in self.ids:
            raise ValueError("Duplicate reward catalog id")
        self.ids[key] = (kind, row)
        for name in names:
            self.index[normalize_name(name)].append((kind, row))
            self.literal_index[clean(name)].append((kind, row))

    @staticmethod
    def dsl(kind, row):
        if kind == "skill_card":
            return {key: row.get(key, "") for key in ("conditions", "cost", "actions", "limit", "effects")}
        return {"conditions": "", "cost": "", "actions": row.get("actions", "") if kind == "drink" else "",
                "limit": "", "effects": row.get("effects", "") if kind == "p_item" else ""}

    def _fuzzy_candidates(self, normalized):
        base, plus = split_variant(normalized)
        scores = {}
        if len(base) < 2:
            return []
        for name, entries in self.index.items():
            candidate_base, candidate_plus = split_variant(name)
            if bool(plus) != bool(candidate_plus) or base.count("+") != candidate_base.count("+"):
                continue
            rows = {(kind, row["id"]): (kind, row) for kind, row in entries}
            if len(rows) > 1:
                rows = {key: value for key, value in rows.items() if bool(value[1].get("upgraded")) == bool(plus)}
            score = SequenceMatcher(None, base, candidate_base).ratio()
            for key, (kind, row) in rows.items():
                if kind != "skill_card" and plus != candidate_plus:
                    continue
                if key not in scores or score > scores[key][0]:
                    scores[key] = (score, name, kind, row)
        return sorted(scores.values(), key=lambda item: (-item[0], item[2], item[3]["id"]))

    def match(self, text, confidence=1.0):
        normalized = normalize_name(text)
        entries = self.literal_index.get(clean(text)) or self.index.get(normalized, [])
        rows = {(kind, row["id"]): (kind, row) for kind, row in entries}
        match_evidence = {}
        # 部分上游道具变体的名称省略加号，
        # 按明确的 upgraded 字段区分，不能随意选择首个同名条目。
        if len(rows) > 1:
            rows = {key: value for key, value in rows.items() if bool(value[1].get("upgraded")) == normalized.endswith("+")}
        if confidence < .65 or len(rows) != 1:
            if normalized.endswith("++") and normalized.rstrip("+") + "+" in self.card_names:
                identity = self.skills.match(text, confidence)
                if identity.get("database_card_id"):
                    return {**identity, "item_kind": "skill_card", "catalog_id": identity["database_card_id"], "needs_full_ocr": True}
            ranked = self._fuzzy_candidates(normalized) if confidence >= .65 and not rows else []
            if ranked:
                score, name, kind, row = ranked[0]
                margin = score - ranked[1][0] if len(ranked) > 1 else 1.0
                match_evidence = {"name_similarity": score, "similarity_margin": margin, "match_method": "fuzzy",
                                  "candidates": [{"catalog_id": f"{kind}_{row['id']:04d}", "source_id": row["id"],
                                                  "name": row["name"], "name_similarity": score}
                                                 for score, _, kind, row in ranked[:3]]}
            if not ranked or not name_match_allowed(normalized, name, confidence, score, margin):
                return {**self.skills.match(""), "observed_name": text, "normalized_name": normalized, "ocr_confidence": confidence,
                        **match_evidence, "item_kind": "other_or_unknown", "catalog_id": None,
                        "unknown_reason": "low_name_confidence" if confidence < .65 else "ambiguous_or_missing_reward_name",
                        "needs_full_ocr": True}
        else:
            kind, row = next(iter(rows.values()))
        if kind == "skill_card":
            if match_evidence:
                identity = self.skills.match(text, confidence)
            else:
                name = row["name"]
                if row.get("upgraded") and not name.endswith("+"):
                    name += "+"
                if name not in self._skill_cache:
                    self._skill_cache[name] = self.skills.match(name)
                identity = copy.deepcopy(self._skill_cache[name])
            identity.update(observed_name=text, normalized_name=normalized, ocr_confidence=confidence)
        else:
            identity = {"status": "matched", "observed_name": text, "normalized_name": normalized, "ocr_confidence": confidence,
                        "database_name": row["name"], "source_id": row["id"], "database_item_id": f"{kind}_{row['id']:04d}",
                        "upgraded": row.get("upgraded", False), "plan": row.get("plan"), "mode": row.get("mode"),
                        "match_method": "exact", "customization": None}
            if self.skills.localized_names and (name := translated_name(row)):
                identity["display_name"] = name
        dsl = self.dsl(kind, row)
        available = bool(dsl["actions"] or dsl["effects"]) and identity["status"] == "matched"
        identity.update(**match_evidence, item_kind=kind, catalog_id=f"{kind}_{row['id']:04d}", reference_effect_dsl=dsl,
                        effective_effect_dsl=copy.deepcopy(dsl) if available else None,
                        effect_resolution="catalog_default" if available else "runtime_variant_unresolved"
                        if identity["status"] != "matched" else "catalog_effect_missing", needs_full_ocr=not available,
                        effective_effect_confirmed=False)
        return identity

    def exact_title(self, tokens, kind):
        """试镜只接受名称栏完整命中且品类内唯一的库 ID，保留同名版本歧义。"""
        keys = {f"{kind}_{row['id']:04d}" for token in tokens if token["confidence"] >= .9
                for category, row in self.index.get(normalize_name(token["text"]), ()) if category == kind}
        return next(iter(keys)) if len(keys) == 1 else None

    def match_tokens(self, tokens):
        ordered = sorted(tokens, key=lambda token: (token["box"][1], token["box"][0]))
        choices = [self.match(token["text"], token.get("confidence", 0)) for token in ordered]
        if len(ordered) > 1:
            choices.append(self.match("".join(token["text"] for token in ordered), min(t.get("confidence", 0) for t in ordered)))
        matches = {}
        for choice in choices:
            if choice.get("catalog_id"):
                key = choice["catalog_id"]
                if key not in matches or choice.get("name_similarity", 1) > matches[key].get("name_similarity", 1):
                    matches[key] = choice
        if len(matches) == 1:
            return next(iter(matches.values()))
        if len(choices) == 1:
            return choices[0]
        return self.match(" ".join(t["text"] for t in ordered), 0)

    def by_id(self, catalog_id):
        found = self.ids.get(catalog_id)
        if not found:
            return self.match("")
        kind, row = found
        name = row["name"]
        if row.get("upgraded") and not name.endswith("+"):
            name += "+"
        identity = self.match(name)
        return identity if identity.get("catalog_id") == catalog_id else self.match("")


def catalog_effects(identity):
    dsl = identity.get("effective_effect_dsl")
    return {"source": "catalog_default", "catalog_id": identity.get("catalog_id"), "dsl": copy.deepcopy(dsl),
            "complete": bool(dsl), "current_effect_confirmed": False,
            "assumption": "standard_catalog_variant; customization_and_temporary_changes_not_confirmed"}
