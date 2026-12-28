# GKMSUINet 接口约定

实验性试镜入口与安装组件见 [开发相关](开发相关.md#gkmsuinet-接入)。以下约定用于校验模型请求。状态证据、执行回执与恢复的重构顺序见 [GakumasCLI 接入计划](GakumasCLI接入计划.md#当前阶段)。模型输入只描述决策时可见的状态，不能用作完整断点。离线复现时，操作后重新截取的稳定画面仅用于核验和推进，不得回填到该次决策的输入。

## 输入与输出

初和 NIA 使用 `model/gkms_uinet_2.1hn.onnx`，HIF 使用 `model/gkms_uinet.onnx`。两者均使用 `uiobs.v2`。JSON 经配套 `Policy.decide(obs)`、编码器与词表转换后成为 ONNX 张量；模型不直接读取截图、中文名称或点击坐标。

| 字段 | 语义与单位 |
| --- | --- |
| `v` | `uiobs.v2`。 |
| `exam.produce` | 初 REGULAR／PRO／MASTER 为 `produce-001`／`002`／`003`，NIA PRO／MASTER 为 `produce-004`／`005`，HIF 预选拔／本战为 `produce-007`／`008`。 |
| `exam.step` | 试镜使用 `AUDITION_MID1`、`AUDITION_MID2`、`AUDITION_FINAL`；初仅有中间与最终。课程使用 ProduceStepType 1–9，表示属性与课程类型，不是课程序号。 |
| `exam.plan`、`exam.idol` | 计划类型为 2 センス、3 ロジック、4 アノマリー；偶像使用实际 `IdolCard` ID。 |
| `exam.turn`、`exam.limit` | 从 1 开始的实际回合、包含已获得追加回合的总回合数。 |
| `exam.types` | 原定审查日程，1 Vo、2 Da、3 Vi；不因追加回合补长，模型从 `limit - len(types)` 读取追加数量。课程为 `[]`。 |
| `exam.permil`、`exam.crit` | 三属性倍率的千分比值与审查基准；画面 923% 对应 9230。课程均为 `[0, 0, 0]`。 |
| `num` | `score`、`stamina`、`max_stamina`、`block`（元気）、`playable`（剩余用牌次数）、`plays`（本回合已用牌次数）。课程 `score` 是本场得分，不是右上角总属性。 |
| `stance` | `[指针, 段数]`；无指针为 `[null, 0]`。 |
| `status`、`ench` | 状态为 `[种类, 数值, 剩余回合]`；持续效果为 `[ProduceExamStatusEnchant id, 剩余次数, 剩余回合]`。不同层不得丢失。 |
| `hand` | 按实际画面顺序的手牌。 |
| `deck`、`grave`、`hold`、`lost` | 山札、弃牌、保留与除外成员；模型不使用真实隐藏牌序，不能以模拟器顺序充当已知。 |
| `played` | 本回合已用牌，按实际用牌顺序。 |
| `drinks` | 按画面顺序的 `ProduceDrink` ID。 |
| `legal` | 当前可选的 `["play", 手牌序号]`、`["drink", 饮料序号]`、`["end"]`；序号从 0 开始。 |
| `timers` | `[几回合后发动, ProduceExamEffect id, 回合结束时发动 1/0]`，0 为本回合。 |
| `costs` | `[ProduceCardSearch id 或 null, 变更后消耗, 剩余次数]`。 |
| `pcount` | `[ProduceCardSearch id, 追加发动次数, 剩余次数, 剩余回合]`。 |

卡牌格式为 `{"id": ProduceCard id, "u": 当前生效强化次数, "c": [[ProduceCardCustomize id, 次数]], "g": [ProduceCardGrowEffect id], "p": 能否打出 1/0}`。`p` 仅用于手牌。无定制／成长时 `c`、`g` 可省略或为空数组，但未知不能被解释为确认没有。无期限／次数限制用 `-1`；无效果的 `timers`、`costs`、`pcount` 写空数组。

完整状态种类与枚举以固定发布包中的 `gkms_uinet/data/uiobs.v2.schema.json`、`capabilities.json` 为准。模型没有为必需字段定义通用的未知值。实验适配层可采用有依据的推演或估计，并在请求外记录来源。仍缺必需值时跳过本次推理。schema 之外的附加字段不参与当前模型决策。

输出 `action` 必须属于本次 `legal`；`probs` 与候选等长同序，非负、有限且和为 1。`score_quantiles` 为最终得分预测，不能当作游戏实际分数或结算结果。

## 训练兼容与 CLI 转换

- 初／NIA 使用原生 `produce` ID。HIF 使用独立模型及 `produce-007`／`008`，按能力清单选择权重，拒绝未知剧本。
- 按固定模型作者约定，仅模型请求中的 `full_power_point_add` 转为 `["full_power_point_add", 0, -1]`，兼容训练侧读取错误；真实画面和 CLI 状态保留实际值。
- 追加回合的 `limit` 包含总追加量，`types` 保留原定日程。当前剩余徽标不能单独证明累计追加总量。
- 实体 ID、来源、原等级和估计依据留在会话与回放中。模型只消费可见快照，无法据此恢复道具次数、累计计数和未结算队列。
- 通过 `examples/golden.json` 中 Ver2.1hn 和 Ver2.1 各四个样例核对模型、编码器和 master。动作一致，逐项概率误差不超过 0.001，分位数相对误差不超过 1%。连续状态同步另行验证。

## 来源

- [GKMSUINet 固定发布版本](https://github.com/yuzeis/GKMSUINet/tree/58127593cbde3c7c538d1ebdec3e639597cffa1e)：README、能力清单、schema、编码器及 golden 样例。
- [模型训练 master](https://github.com/vertesan/gakumasu-diff/tree/928da0de728506cac1e90deeffd4e0f9aa56fa27) 与 [运行 master](https://github.com/vertesan/gakumasu-diff/tree/41a909eeb117262a7b768d7c94dadc653a22cac1) 分别锁定。新增偶像仅在计划与考试效果唯一对应时补映射。
- [GKMSMainWheel 1.2](https://github.com/yuzeis/GKMSMainWheel/tree/bc19841015e72d59d8569cc30255a155b9ae2ba3) 提供原生会话及 UIObs 转换。
