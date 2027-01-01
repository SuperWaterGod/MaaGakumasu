"""单次试镜的原子断点。仅保存建档事实、已核对帧和实际操作，不保存建议或点击坐标。"""

import json
import hashlib
from dataclasses import asdict

from .reporting import atomic_text
from .cli_battle import BattleFrame, BattleConflict


def _frame(values):
    """还原帧中的有序元组，保留可见数值的字典结构。"""

    def unpack(value):
        return tuple(map(unpack, value)) if isinstance(value, list) else value

    return BattleFrame(**{k: unpack(v) for k, v in values.items()})


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _replay_identity(identity):
    """保留同场身份和数据、组件指纹。源码和展示资源仅供追溯。"""
    *battle, files = identity
    return battle, {k: v for k, v in files.items() if k.startswith(("data/", "assets/data/")) or k == "agent/produce/onnx_version.json"}


class ExamProgress:
    """每个版本有一帧和至多一个动作。下一帧既是独立回执，也是下一次决策的依据。"""

    def __init__(self, path, identity):
        self.path = path
        self.identity = identity
        self.steps = []

    def _save(self, phase):
        doc = dict(identity=self.identity, opening=self.opening, steps=self.steps, phase=phase)
        doc["digest"] = hashlib.sha256(_encode(doc).encode()).hexdigest()
        atomic_text(self.path, _encode(doc))

    def open(self, observed, frame, details):
        state = observed["battle_state"]
        hud = {k: state[k] for k in ("turn_ring", "fields", "buffs")}
        self.opening = [dict(battle_state=hud, idol_card=observed["idol_card"], max_stamina=observed["max_stamina"]), details]
        self.confirm(0, frame)

    def confirm(self, revision, frame):
        if revision != len(self.steps):
            raise BattleConflict("断点回执不连续")
        self.steps.append([revision, asdict(frame), None])
        self._save("ready")

    def align(self, revision, frame):
        """更正待决策帧。保留原始建档与动作回执，重放时先恢复再修正。"""
        if revision != len(self.steps) - 1 or self.steps[-1][2] is not None:
            raise BattleConflict("不能覆盖待确认动作")
        self.steps[-1][1]["aligned"] = asdict(frame)
        self._save("ready")

    def reserve(self, revision, action):
        if revision != len(self.steps) - 1 or self.steps[-1][2] is not None:
            raise BattleConflict("重复或过期的试镜输入")
        self.steps[-1][2] = action
        self._save("reserved")

    def sent(self, selection=None):
        if selection:
            self.steps[-1][1]["selection"] = selection
        self._save("sent")

    def restore(self, pilot, setup):
        """重放不经过决策或输入接口。最后一条操作必须等待现场新帧，发送中断时禁止补点。"""
        doc = json.loads(self.path.read_bytes())
        digest = doc.pop("digest", None)
        if digest != hashlib.sha256(_encode(doc).encode()).hexdigest() or _replay_identity(doc["identity"]) != _replay_identity(self.identity):
            raise BattleConflict("试镜断点损坏或本局、尝试、组件版本不一致")
        steps, phase = doc["steps"], doc["phase"]
        if not steps or phase not in ("ready", "reserved", "sent") or (steps[-1][2] is None) != (phase == "ready"):
            raise BattleConflict("试镜断点操作状态不完整")
        shadow = pilot.shadow
        opening, details = doc["opening"]
        for i, (revision, values, action) in enumerate(steps):
            if revision != i or (not action and i < len(steps) - 1):
                raise BattleConflict("试镜断点缺少连续动作")
            frame = _frame({k: v for k, v in values.items() if k not in ("aligned", "selection")})
            if i == 0:
                battle = setup(opening, frame, details)
            else:
                battle.confirm(i - 1, frame, shadow.reconcile, prepare_draws=shadow.prepare_draws)
            if "aligned" in values:
                shadow.frame, shadow.battle = frame, battle
                frame = _frame(values["aligned"])
                shadow.align(frame)
            if action:
                battle.record_input(i, frame, tuple(action))
                battle.selection = values.get("selection")
        self.opening, self.steps = doc["opening"], steps
        shadow.frame, shadow.battle = frame, battle
        pilot.build = pilot._retry_at = None
