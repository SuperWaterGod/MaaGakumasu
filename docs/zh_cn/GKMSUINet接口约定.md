# GKMSUINet 接口约定

## 当前状态

GKMSUINet 实机出牌暂不可用。客户端已移除自有状态执行器、旧实时模型桥接及动作后完整重同步补丁，等待 GakumasCLI 接入。`onnx` 配置键保留；资源预检和直接出牌入口均提示原因并返回失败，不自动切换策略。

模型安装、组件校验、golden 自检和离线 `Policy.decide(obs)` 保留。`onnx_panels.py`、`onnx_effects.py` 和 `capture.py` 保留实际详情读取与静态身份核对，尚未构成 CLI 状态提供端，也不代表全部卡牌和汉化读取已验证。旧回放事件保留只读兼容。

以下内容描述固定模型的输入契约及未来适配要求，不表示客户端当前能够自动提供完整输入。CLI 的职责、缺口、实施顺序与验收见 [GakumasCLI 接入计划](GakumasCLI接入计划.md)。

## 输入与输出

当前固定模型为 `model/gkms_uinet_2.1hn.onnx`，使用 `uiobs.v2`。JSON 经配套 `Policy.decide(obs)`、编码器与词表转换后成为 ONNX 张量；模型不直接读取截图、中文名称或点击坐标。

| 字段 | 语义与单位 |
| --- | --- |
| `v` | `uiobs.v2`。 |
| `exam.produce` | 初 REGULAR／PRO／MASTER 为 `produce-001`／`002`／`003`，NIA PRO／MASTER 为 `produce-004`／`005`；模型支持不等于客户端开放对应完整流程。 |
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

完整状态种类与枚举以固定发布包中的 `gkms_uinet/data/uiobs.v2.schema.json`、`capabilities.json` 为准。模型没有训练必需字段未知的输入；缺失时不得推理。schema 之外的附加字段不参与当前模型决策。

输出 `action` 必须属于本次 `legal`；`probs` 与候选等长同序，非负、有限且和为 1。`score_quantiles` 为最终得分预测，不能当作游戏实际分数或结算结果。

## 训练兼容与未来 CLI 转换

- 初／NIA 使用原生 `produce` ID。HIF 使用独立模型及 `produce-007`／`008`，不因 CLI 支持而自动开放客户端 HIF 流程。
- 按固定模型作者约定，仅模型请求中的 `full_power_point_add` 转为 `["full_power_point_add", 0, -1]`，兼容训练侧读取错误；真实画面和 CLI 状态保留实际值。
- 追加回合的 `limit` 包含总追加量，`types` 保留原定日程。当前剩余徽标不能单独证明累计追加总量。
- CLI 负责状态、次数、到期与实体生命周期；模型只消费当前可见快照。客户端不得重建旧规则执行器来补 CLI 缺口。
- 实体 ID、来源与原等级可用于客户端绑定和回放；当前模型忽略额外字段，不能靠加键让模型自动理解新信息。
- 有限次道具、周期触发、累计全力值、指针计数等即使不直接传给模型，也可能影响后续结算，须由完整原生会话正确维护。模型协议完整不等于 CLI 会话完整。
- 二次选牌、随机结果和中途恢复先验证上游支持，再定义转换。禁止先假设可恢复，再靠 HUD 覆盖消除偏差。

## 保留组件与验收

`onnx_version.json` 统一记录固定策略／master 来源、ONNX Runtime、模型与编码器摘要、组件兼容版本及生成清单摘要。它表示模型组件版本，不表示未来 CLI 核心版本。

`onnx_runtime.py` 保留安装、完整性校验与独立 CPU 推理进程。`tools/build_gkmsuinet_bundle.py` 继续按原清单生成模型和配套数据；资源生成与安装成功不会恢复实机出牌。保留数据中的阶段规则表暂不由客户端自有执行器消费，后续与 CLI 数据契约统一评估。

安装和启动离线模型时，使用固定发布包 `examples/golden.json` 中属于 Ver2.1hn 的四个样例核对：动作一致、逐项概率误差不超过 0.001、分位数相对误差不超过 1%。该检查只证明模型、编码器与 master 组合，不证明真实状态读取或 CLI 连续同步。

恢复实机前须分别完成 CLI 规则与随机结果同步、CLI→UIObs 转换、动作绑定与确认、初／NIA 连续运行和策略收益验收，具体门槛集中维护在接入计划。

## 来源

- [GKMSUINet 固定发布版本](https://github.com/yuzeis/GKMSUINet/tree/58127593cbde3c7c538d1ebdec3e639597cffa1e)：README、能力清单、schema、编码器及 golden 样例。
- [游戏 master 固定版本](https://github.com/vertesan/gakumasu-diff/tree/928da0de728506cac1e90deeffd4e0f9aa56fa27)：模型配套枚举、卡牌、效果与规则。CLI 所需 master 全集另行核验。
- [GKMSMainWheel 候选核心](https://github.com/yuzeis/GKMSMainWheel/tree/8e14d763fc7152d54d7fb895257fb1207c79bb81)：后续 CLI 接入来源，尚未在客户端验收。
