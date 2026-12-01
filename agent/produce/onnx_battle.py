"""将已识别的课程和试镜画面转换为 GKMSUINet 的 UIObs v2。"""

from . import onnx_runtime

STATUS = {
    "goodImpressionTurns": "review", "motivation": "aggressive", "concentration": "lesson_buff",
    "enthusiasm": "enthusiastic", "nullifyDebuff": "anti_debuff", "goodConditionTurns": "parameter_buff",
    "perfectConditionTurns": "parameter_buff_multiple", "halfCostTurns": "stamina_consumption_down",
    "doubleCostTurns": "stamina_consumption_add", "scoreBuffPercent": "lesson_parameter_multiple",
    "scoreDebuffPercent": "lesson_parameter_multiple_down", "concentrationEffectBuffPercent": "lesson_buff_multiple",
}


def game_key(target, rows, table):
    face = target.get("identity") or {}
    if face.get("status") not in (None, "matched"):
        return None
    row = rows.get(face.get("catalog_id") or face.get("database_card_id"), {})
    keys = [k for k in row.get("game_keys", ()) if k["table"] == table]
    return keys[0] if len(keys) == 1 else None


class OnnxBattle:
    def __init__(self):
        self.turn = 1
        self.remaining = None
        self.played = []
        self.pending_card = None
        self.end_turn = None
        self.drink_window = None

    def choose(self, observed, selection, *, empty_hand=False):
        state = observed.get("battle_state") or {}
        fields = {k: v.get("value") for k, v in state.get("fields", {}).items()}
        remaining = fields.get("turns_remaining")
        if not selection or not state.get("hud_present") or not remaining or fields.get("stamina") is None:
            return None
        cards = sorted((c for c in observed.get("cards", []) if c["in_hand_region"]), key=lambda c: c["box"][0])
        if not cards and not empty_hand:
            return None
        hand, legal = [], []
        for index, card in enumerate(cards):
            key = game_key(card, selection.rows, "ProduceCard")
            if not key:
                return None
            hand.append({"id": key["id"], "u": key["upgradeCount"], "p": int(card["available"])})
            if card["available"]:
                legal.append(["play", index])
        hand_ids = [(c["id"], c["u"]) for c in hand]
        if self.remaining is not None and remaining != self.remaining:
            self.turn += max(0, self.remaining - remaining)
            self.played.clear()
            self.pending_card = None
            self.end_turn = None
        if self.pending_card:
            old_ids, played = self.pending_card
            if old_ids.count(played) > hand_ids.count(played):
                self.played.append({"id": played[0], "u": played[1]})
                self.pending_card = None
        self.remaining = remaining

        drinks, bottles = [], []
        for bottle in sorted(observed.get("drinks") or [], key=lambda b: b["slot"]):
            key = game_key(bottle, selection.rows, "ProduceDrink")
            if key and bottle.get("box"):
                drinks.append(key["id"])
                bottles.append(bottle)
        window = (remaining, tuple((b["slot"], d) for b, d in zip(bottles, drinks)))
        if self.drink_window != window:
            legal.extend(["drink", i] for i in range(len(drinks)))
        if self.end_turn != remaining:
            legal.append(["end"])
        if not legal:
            return None
        buffs = {b["key"]: b["value"] for b in state.get("buffs", []) if b.get("key") and isinstance(b.get("value"), (int, float))}
        status = []
        for key, value in buffs.items():
            if key not in STATUS:
                continue
            amount = value / 100 if key.endswith("Percent") else value
            if key in ("perfectConditionTurns", "halfCostTurns", "doubleCostTurns"):
                amount = 1
            status.append([STATUS[key], amount, value if key.endswith("Turns") and key != "goodImpressionTurns" else -1])
        anomaly = state.get("anomaly") or {}
        stage = (anomaly.get("stance_stage") or {}).get("value") or 0
        stance = {"strength": "Concentration", "preservation": "Preservation", "fullPower": "FullPower"}.get(state.get("stance"))
        charge = (anomaly.get("full_power_charge") or {}).get("value")
        if charge:
            status.append(["full_power_point", charge, -1])
        attribute = {"Vo": 1, "Da": 2, "Vi": 3}.get(fields.get("attribute"), 0)
        permil = [0, 0, 0]
        if attribute:
            permil[attribute - 1] = (fields.get("attribute_multiplier_percent") or 0) * 10
        # 初与 NIA 共用上游编码器的未知类别；不填入 H.I.F 专属剧本和考试阶段。
        exam = {
            "turn": self.turn, "limit": self.turn + remaining - 1, "types": [0] * (self.turn - 1) + [attribute],
            "permil": permil, "crit": [0, 0, 0], "plan": {"感性": 2, "理性": 3, "非凡": 4}.get((selection.effect or "").split("·")[0]),
        }
        num = {
            "score": fields.get("score") or 0, "stamina": fields["stamina"],
            "max_stamina": observed.get("max_stamina") or max(1, fields["stamina"]), "block": fields.get("genki") or 0,
            "plays": len(self.played), "playable": (1 + buffs.get("additionalCardUses", 0)) if any(c["p"] for c in hand) else 0,
        }
        obs = {
            "v": "uiobs.v2", "exam": exam, "num": num, "hand": hand, "drinks": drinks, "legal": legal,
            "played": self.played, "stance": [stance, stage], "status": status,
            "deck": [], "grave": [], "hold": [], "lost": [], "ench": [], "timers": [], "costs": [], "pcount": [],
        }
        result = onnx_runtime.decide(obs)
        action = result["action"]
        target = cards[action[1]] if action[0] == "play" else bottles[action[1]] if action[0] == "drink" else None
        probability = result["probs"][legal.index(action)]
        return {"action": action, "target": target, "probability": probability, "legal": legal,
                "hand_ids": hand_ids, "drink_window": window}
