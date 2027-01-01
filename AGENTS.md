# AGENTS.md

本文件为在本仓库中工作的 AI/自动化代理提供项目上下文与协作规则。修改前请先阅读 `README.md`、`docs/zh_cn/功能说明.md`、`docs/zh_cn/开发相关.md` 以及本文件。

## 项目概览

MaaGakumasu 是基于 MaaFramework 的《学園アイドルマスター》自动化助手，采用 `JSON + 自定义逻辑扩展` 的开发模式。项目主要通过图像识别、OCR、YOLOv11 深度学习模型和模拟控制完成游戏日常、商店、社团、工作、竞赛与自动培育等任务。

目标运行环境以 Windows 为主，推荐 MuMu 模拟器 12，分辨率基准为 `1280x720 (240DPI)`。DMM 版和插件版汉化已适配，但部分组合仍未完全测试。

## 当前进度

功能状态以当前实现和任务配置为准。发布变更见[更新公告](assets/resource/announcement/01_更新公告.md)与 Git 历史。

已实现的主要功能包括：

- 启动游戏、领取活动费、邮箱礼物、任务奖励、每周免费礼包。
- 竞赛挑战，支持指定挑战、自动选择、无编队时自动编队。
- 社团互动，支持自动或指定请求。
- 安排工作，支持领取奖励、自动或指定偶像、自动或指定时长。
- 商店购买：金币扭蛋按各类型硬币数量判定（仅勾选且数量 ≥ 10 才购买），金币兑换与 AP 兑换支持按列表勾选，免费刷新自动识别并使用。
- 自动培育处于测试阶段，支持初 `REGULAR/PRO/MASTER`、NIA `PRO/MASTER` 和 HIF 预选拔／本战。支持指定偶像、自动选择、自动支援卡选择、体力药、道具、卡片选择优先级、跟随老师建议、培育失败重试、中断继续，以及 NIA 试镜难度降低和手动接管。
- 培育完整模式支持流派奖励选择、培育商店规划、过程记录与离线回放。
- 偶像之路自动挑战，支持自动编队、自动战斗与失败重试（暂未适配汉化版，仅官服/DMM）。
- Mirror 酱更新、插件版汉化、DMM 版适配、支援卡库存识别、i18n 繁体适配。

待实现或未完全完成的内容包括：

- 初 `LEGEND` 培育适配。
- HIF 以日服辅助模式为主要验证环境，汉化版和中场变换商品仍需更多样本。
- 更多语言与更多自动培育样本覆盖。

每次开始工作都先执行 `git status --short`、检查相关 diff，不依赖文档中的历史工作区快照；不要覆盖或回退已有修改，也不要把未跟踪文件当成可删除的临时文件，除非用户明确要求。

## 目录职责

- `agent/`：Python 自定义逻辑扩展，供 MaaFramework 的 Custom recognition/action 调用。
- `agent/custom/action/produce.py`：MaaFramework 培育动作入口，显式导入注册事件、出牌、选项动作，并处理奖励领取的框架适配；注册名称与流水线保持一致。
- `agent/produce/`：培育业务模块。`events.py` 管理事件选择，`battle.py` 管理出牌、饮料和 15 秒兜底，`options.py` 管理工作、属性、试镜等选项。`catalog.py` 负责查库，`rewards.py` 负责奖励候选识别，`selection.py` 按流派和持有情况评估奖励及商店候选，`icons.py` 负责本体图标匹配。`capture.py` 保存证据，`sessions.py` 管理会话生命周期及 sinks，`state.py` 读取共享状态，`analysis.py` 执行同步识别与路线分析，`console.py` 汇总用户日志。
- 培育回放由 `reporting.py` 生成和收尾，`audit.py` 审计证据，`replay.py` 聚合事件并使用 `replay.html` 渲染离线 `report.html`。战斗按场、商店按次聚合，截图按需加载并支持缺图降级。
- `agent/utils/`：仅放通用日志、MaaFramework 图像接口和任务停止检查等基础设施；培育专用业务归入 `agent/produce/`。
- `agent/produce/settlement.py`：统一结算页的最终评价分数、评级及 Vo/Da/Vi 读取；按文字标签或核验后的属性图标定位及 OCR，不按评级各建模板；初 REGULAR/PRO/MASTER 与 NIA 的公式值、实测值分开保存并作一致性校验，控制台按段输出一条折叠结算日志；考前倒推暂不接入。翻页证据由 `sessions.py` 监听结束阶段的现有输入保存，同步识别接入 `analysis.py`。
- `assets/resource/base/pipeline/`：MaaFramework 任务流水线。自动培育通用核心逻辑在 `Produce.json`，NIA 和 HIF 分别在 `ProduceNIA.json` 和 `ProduceHIF.json`，共用节点在 `ProduceUtils.json`。
- `assets/resource/base/image/` 或相邻资源目录：模板匹配、图像识别所需素材。
- `assets/data/`：结构化数据，例如偶像卡片数据 `idols_cards.json`。
- `assets/tasks/`：MFA/MaaFramework 任务入口与选项定义。培育任务入口在 `assets/tasks/produce.json`，中文任务配置在 `produce_cn.json`。
- `assets/lang/`：界面与任务选项翻译。新增任务选项时同步 `zh-CN` 和 `zh-Hant` 等已有语言。
- `assets/resource/announcement/`：客户端资源公告与首次使用欢迎弹窗。文件按名称数字前缀排序展示（`01_更新公告.md`、`02_常见问题.md`、`03_免责声明与使用须知.md`、`04_欢迎使用.md`、`05_功能介绍.md`）；`04_欢迎使用.md` 被 `assets/interface.json` 的 `welcome` 字段引用；`05_功能介绍.md` 为功能说明.md 的简化版公告，冲突时以功能说明.md 与任务配置为准；`02_常见问题.md` / `03_免责声明与使用须知.md` 为长期静态公告。
- `docs/zh_cn/`：中文用户与开发文档。
- `tools/`：项目维护脚本，包括构建/CI、偶像素材与卡片数据更新、语言同步、统一数据库构建、正式技能卡与奖励库同步、资源检查。
- `debug/`：运行日志和调试输出，包括历史截图、离线验证报告和训练素材；已被 Git 忽略，不应作为功能改动的一部分提交。
- 实验文件归属：分支实验、离线研究、回归验证、临时脚本、测试素材与归档统一写入 `../MaaGakumasuLab/debug/`，不要再写入主仓库 `debug/`。主仓库只保留主线运行日志、错误截图及问题反馈附件；beta 客户端正常运行产生的原始记录保留在 beta 自身的 `debug/`。2026-10-20 已按用户授权将主仓库历史实验材料迁至 `D:/Projects/MaaGakumasuLab/debug/migrated-from-maagakumasu-20261020/`，迁移清单见该目录的 `MIGRATION.json`。
- `deps/`、`install/`：依赖和打包相关内容，修改时需确认发布影响。

## 开发环境

- Python 版本：`>=3.12`。
- Python 运行依赖：`maafw`、`loguru`（NumPy 随 maafw 提供）；图像编解码与缩放使用 MaaFramework。维护工具可按需使用 Pillow。
- 可选开发依赖：`pytest>=7.0`、`ruff>=0.1.0`。
- Node 侧仅用于工具链；JSON 排版使用 `jsonc-parser`，首次运行前执行 `npm ci`。
- Python 包版本见 `pyproject.toml`，客户端界面版本见 `assets/interface.json`。

常用检查命令：

```powershell
python -m compileall -q agent
python -m pytest
python -m ruff check .
npm run format:json
npm run check:json
python tools/ci/check_resource.py ./assets/resource/base/
git diff --check
```

`py_compile` 接受文件路径，不能用来编译整个 `agent` 目录；目录检查使用 `compileall`。资源 CI（`.github/workflows/check.yml`）实际运行 `tools/ci/check_resource.py`，需要安装 `maafw`。

如果本地缺少测试目录或依赖，说明无法完整执行对应检查即可，不要为了通过检查凭空创建无关测试。仅修改 Markdown 时检查内容、引用路径与 `git diff --check`，无需运行 Python 或流水线检查。

## 代码与格式约定

- Python 代码遵循 `pyproject.toml` 中 Ruff 配置：目标版本 `py312`，行宽 `144`，启用 import 排序规则。
- JSON/JSONC 使用 VS Code 内置 JSON 格式化规则，2 空格缩进；工作区已配置保存时自动排版，并关闭 JSONC 的 `editor.detectIndentation`，避免文件原有缩进覆盖设置。YAML 沿用 2 空格缩进。
- Markdown 文档没有强制 lint 配置（`docs/.markdownlint.yaml` 已删除），保持与现有文档一致的简洁风格；根目录 `AGENTS.md` 主要服务代理协作，优先清晰准确。
- 随 Git 维护的 `README.md`、功能说明、开发相关等文档按简明参考编写。功能说明按需记录入口、开关、默认行为及使用限制。开发相关记录模块职责、接口、关键约束及验证入口。同一信息集中维护，其余位置按需引用。省略铺垫、重复解释和逐步演示，教程按明确需求单独编写。
- 每次修改 JSON/JSONC 后必须执行 `npm run format:json`，再执行 `npm run check:json`；脚本默认处理相对 HEAD 修改及新增的文件，也可用 `-- <文件路径>` 指定范围。保留字段顺序、注释和原有换行符，不使用默认 Prettier 重排 JSON，不格式化未修改的文件。
- 新增用户可见文案时优先使用中文；涉及游戏内名称时保留日文原名，并在已有数据结构支持时补充中文字段。
- 项目自有代码的说明性注释和文档字符串正文统一使用中文；`Args:`、`Returns:`、`Raises:`、`Attributes:` 等文档结构标记，以及 `:param`、`:return:` 等工具约定必须保留原文，确保 IDE 和文档生成器正常解析。接口名称、字段、类型、技术标识、工具指令和第三方许可证保留原文。
- 本地会话号、截图哈希、裁剪来源、实测流水和临时验证结论保存到 Git 忽略的 `debug/`，不得写成业务常量或混入正式功能文档。运行所需的识别参数、缓存/完整性校验、版本指纹及第三方来源与许可证说明正常保留。

### 模块组织与拆分规范

- 先找所属业务和现有模块，再决定是否新建文件。培育运行时业务统一归入 `agent/produce/`；`custom/` 保留框架入口及直接调用 Maa 的适配逻辑，`utils/` 只放可跨业务使用的基础设施。项目维护 CLI 放在 `tools/`；培育实验工具与回归维护在相邻 `MaaGakumasuLab`，实验产物放在其 `debug/` 中，客户端不得反向依赖 Lab。`analysis.py` 由客户端采集器启动，仍是运行时模块。
- 按实际职责、调用关系和生命周期划分文件，保持同类功能的尺度一致。事件策略、实时输入控制、证据写盘、会话生命周期、离线识别与日志展示可独立；不按每个函数、数据类型、常量、单个条件或卡牌拆文件。奖励的预览、缓存和读取一起维护，所有奖励类型一起查库，出牌和奖励日志一起维护。
- 单一调用方的短辅助逻辑优先放回所属模块。约 100 行以下且没有独立外部接口的辅助文件，新增前应先考虑合并；不得为了“区分职责”创建只有几个函数或几行代码的碎片文件。包声明、独立 CLI、框架入口或被多处调用的原生接口可保留短文件，但须有真实接口或复用需求。
- 大文件出现互不相关的职责、跨生命周期状态或难以单独验证的逻辑时再拆；超过约 700 行时检查是否有清晰的拆分边界。行数是检查提示，不是硬指标，不为凑行数合并不相关代码或拆散同一流程。
- 同一业务使用统一的包导入。只有脚本入口为内置 Python 设置一次 `agent/` 搜索路径；内部模块不各自修改 `sys.path`，不保留“相对导入失败就换裸模块名”的双重导入。包 `__init__.py` 保持轻量，离线导入分析模块不得自动注册输入动作或安装 sinks。
- 移动/合并模块时一并更新导入、框架注册入口、离线脚本启动路径、源码版本指纹、维护 CLI 和文档。迁移完成后清除旧源码及对应旧字节码，不用一串空转发文件保留内部旧布局；确有外部兼容契约时才保留适配入口并说明原因。
- 结构整理优先保留既有行为、流水线注册名称、参数、事件和派生数据 schema。验证普通包导入、脚本直接启动、内置 Python/AgentServer 和历史数据读取；同步 beta 时做目标路径检查、备份与 SHA 核对，禁止通过启动客户端完成复制。
- 客户端打包和 beta 同步的 `data/` 直接复制 `idols_cards.json`、`battle_buff_templates.json`、`produce_reward_rules.json`、`produce_battle_rules.json`；ONNX 独立分发构建（`ONNX_EXTERNAL=true`）只打包适配代码、版本锁、公钥与验签依赖，不把模型、原生核心或已安装组件复制到客户端；内置初始数据库通过 `tools/build_produce_resources.py --databases-only` 生成，连同来源、许可证及校验清单存入 `data/bundled/`。首次启动按事务安装到 `data/`，已有资源安装清单时保留当前数据库。技能卡、饮料、P 道具与支援卡数据库及图标都可通过“一键培育”的“培育资源管理”任务更新，无需客户端发版；原始图库通过任务下载。源码运行中的云端资源副本与 `data/` 整目录不得直接覆盖到 beta。支援卡写在 `produce_reward_items.json` 的 `support_cards` 中，由 `SupportCards.py` 直接读取中日文名称与别名。

## MaaFramework 流水线规则

- 先理解节点的 `recognition`、`action`、`next`、`timeout`、`pre_delay`、`post_delay`、`post_wait_freezes` 与 `focus`，再改流水线。
- 主流程默认保留现有节点及 `next` 顺序。局部场景的识别、重试和兜底放在所属子流程或既有动作内。只有现有子流程无法覆盖的场景才在主流程新增节点，须说明具体场景和新增的必要性，并验证识别优先级、误触风险及原有回跳。
- 优先保留已有 `pre_wait_freezes`、`post_wait_freezes` 及其区域、阈值、时长和超时，尤其是用户手工编写和调试的节点。禁止仅为精简模式、采集或性能优化删除、缩短或覆盖这些等待；确需调整时，须给出具体节点与问题证据，单独说明并验证。
- `DirectHit` 节点通常用于流程入口或无条件跳转，不要随意替换成模板识别。
- `[JumpBack]` 节点用于在循环中回退重试，修改 `next` 顺序时要考虑优先级和误触风险。
- `TemplateMatch` 应明确模板路径、ROI、阈值和必要的匹配方法。新增模板时使用与现有资源一致的分辨率基准。
- `OCR` 只在文本稳定、语言明确时使用；游戏 UI 文案变动风险较高时优先保留模板或自定义识别。
- 商店识别已统一改为 OCR：扭蛋横幅、免费刷新、推荐物品同时配置日文与简中汉化候选，并可用 `replace` 纠正 OCR 易错字；改动文案时保持两套候选同步。
- 兑换笔记的红、蓝、黄分别对应声乐、舞蹈、形象。修改商品时同步检查任务选项、流水线覆盖和 `agent/custom/action/shop.py` 显示名。
- `Custom` recognition/action 名称必须与 `agent/` 中实现一致，参数结构要向后兼容。
- 自动培育相关改动风险较高。修改 `Produce.json` 时重点验证：
  - 入口与中断继续流程：`Produce`、`ProduceLoop`、`ProduceSkipPreparation`、`ProduceEntry`。
  - 难度入口：`初` 走 `ProduceEntry`，`NIA` 走 `ProduceEntryNIA`；不要把 NIA 覆盖项误合到初流程。
  - 准备阶段：难度、偶像、支援、回忆、道具选择。
  - 培育阶段：事件选择、卡牌选择、饮料、道具、商店、强化、考试失败和结束流程。
  - 路线识别：初/NIA 保留选项区域连续静止 500 毫秒的等待。裁切模板时同步校验 SP 定位与 `EVENT_ICON_OFFSET`。[开发相关](docs/zh_cn/开发相关.md#培育记录与识别)
  - NIA 强化回跳：`ProduceEntryNIA` 和 `ProduceGuideEntry` 保留 `[JumpBack]ProduceChooseStrengthenFlag`。
  - 失败处理：初流程的 `ProduceFailedFlag` 和 NIA 流程的 `ProduceNIAFailedFlag` 优先处理局内再挑战。关闭 `启用培育失败重试` 或开启 `培育失败后继续` 时启用 `ProduceFailedStop` 处理结束按钮。
  - 试镜难度降低：NIA 模式通过 `ProduceMirrorFlag` 节点的 `custom_action_param` 控制降档逻辑，`启用试镜难度降低` 选项覆盖该参数。
  - NIA 事件参数：每张卡片通过 `ProduceChooseNIAEventFlag.custom_action_param` 设置 `effect`、`first`、`second`，字段顺序和语义都要保持一致。
  - 出牌逻辑：初/NIA 与偶像之路共用 `ProduceCardsAuto`；修改计时窗口时同步检查 `_reset_window` 与 `_play_a_card`，保留 15 秒兜底、有效手牌范围过滤和推荐优先逻辑。
  - 战斗退出：体力标志短暂消失时先复核，恢复识别后清零退出计数。移动及复制选牌沿用 `ProduceMoveCards` 的确认流程。
  - 弹窗和通用按钮处理：不要扩大 ROI 到容易误触的位置。
  - 培育结束流程：保留各结束循环末尾的 `[JumpBack]Click_1` 无条件兜底；没有 Next 的页面和需要点击才能跳过的动画不得等待冻结。结算等待限于明确识别到的 Next、生成或完成按钮，不得为采集完整性替换掉原有点击兜底。
  - 培育次数：`ProduceBackHome.next` 在 `ProduceLoop` 后保留 `ProduceComplete`，确保指定次数完成后正常结束。

## 任务配置规则

- 培育任务定义在 `assets/tasks/produce.json`，中文版本在 `assets/tasks/produce_cn.json`；新增或重命名选项时两边都要同步。
- 两套任务共用 `produce.json` 中的「精简模式」「出牌策略」和「开启截图记录」。「精简模式」沿用配置键 `快速模式` 和 `Produce.attach.fast_mode`，默认开启并采用游戏推荐。关闭后启用完整记录与回放，可通过 `Produce.attach.battle_strategy` 选择出牌策略，默认 `rules`。截图记录在完整模式下可单独开启，默认关闭。
- 完整模式的奖励规则使用歌曲的推荐效果判断流派，自定义歌曲沿用同一规则。
- 当前培育选项包括 `培育难度`、`培育偶像`、`培育次数`、`使用体力药`、`使用道具`、`跳过选择偶像`、`启用自动支援卡`、`启用自动回忆`、`启用关注租借`、`启用培育失败重试`、`培育失败后继续`、`跳过准备阶段`、`卡片选择优先级`、`跟随老师的建议`；`NIA` 难度下另有 `启用试镜难度降低` 与 `试镜手动接管`。
- 汉化版的 `培育难度`、`HIF阶段`、`HIF本战跳过准备阶段` 和 `培育偶像` 使用 `-zh_CN` 后缀，两套分支与流水线覆盖需同步维护。本战仅中途接管时显示培育偶像。预选拔最终败退后默认停止，开启 `培育失败后继续` 时按剩余次数继续。
- 任务选项通过 `pipeline_override` 调整节点属性；改选项时必须检查被覆盖节点在 `Produce.json`、`ProduceNIA.json` 或 `ProduceUtils.json` 中是否存在且语义匹配。
- `assets/tasks/preset.json` 的一键培育默认选择初 `PRO`。普通培育与一键培育默认关闭关注租借和老师建议，奖励默认活动卡优先。预设中的选项键使用 `跟随老师的建议`。新增默认项前核对误触及长流程失败风险。

## 数据与资源规则

- `assets/data/idols_cards.json` 包含 SSR/SR/R 卡片数据和保存时间。更新时保持字段名称一致，包括 `卡片名称`、`偶像名称`、`歌曲名称`、`偶像中文`、`歌曲中文`、`推荐效果`、`体力`、`Vo`、`Da`、`Vi`、`奖励加成`、`登场日期`。
- 卡片或素材更新优先使用 `tools/` 下已有脚本，不要手工批量改写大数据文件，除非用户明确要求。
- YOLOv11 数据集当前基于 README 与开发文档记录：
  - `cards` 集用于出牌识别，样本约 902 份。
  - 早期用于上课和冲刺选项识别的 `button` 集已废弃，相关按钮识别已改为普通模板匹配。
- 新增图像素材时应说明来源、截图环境和分辨率。不要提交游戏资源本体之外的非必要大文件。

### 出牌模型标注与诊断

- 同一实体卡牌仅标一个互斥类别：`cards`（普通可用）、`recommend`（推荐）、`useless`（不可用）。不同卡牌之间因遮挡产生的重叠框仍保留。
- MaaFramework 的跨类别去重会影响同一卡牌的重复类别标注；不能仅凭训练指标判断实际框架的识别效果，需验证导出的 ONNX 和实机出牌。
- 出牌原图为竖屏 `720x1280`，与流水线 ROI 一致；不要根据通用环境说明擅自旋转或缩放。
- 超时截图收集和候选导出工具已移除。排查出牌问题使用 MaaFramework 日志与模拟器原始截图。已有 debug 素材和历史离线报告应保留。

## 测试与验证

### ONNX 试镜专项

完整模式可选实验性 ONNX 试镜策略，课程沿用流派策略。修改版本锁或打包流程时按[独立组件发布](docs/zh_cn/培育资源更新.md#onnx-独立组件发布)核对六个平台的原生库、双模型自检及双渠道版本。全新安装和重启复用在 Lab 隔离目录验证，区分 Mirror 酱下载成功和回退 CF。实机连续完成与中断恢复分别验收。

处理 GakumasCLI／GKMSUINet 状态同步、执行控制或续跑时，先读 [接入计划的当前阶段](docs/zh_cn/GakumasCLI接入计划.md#当前阶段)。当前暂停以实机报错为驱动的修补。收到“继续”时按计划从首个未验收阶段接续，先用 Lab 和 beta 现有记录离线复现，不启动培育或消耗 AP。禁止按单张牌、单个 OCR 错字或单局结果堆补丁。下文的长流程验证安排在离线验收通过后。此专项不改变其他任务的测试要求。

### 通用检查

根目录 `tests/` 用于临时本地测试，已加入 `.gitignore`，不应提交。每次使用完毕后删除整个 `tests/` 目录（包括测试文件、缓存和生成产物）；删除前核对目标路径为当前仓库的 `tests/`。

培育实验与回归测试已迁至相邻 `MaaGakumasuLab`，客户端 CI 不依赖这些文件；新增实验产物放在 Lab 的 `debug/` 独立任务目录。

改动完成后，根据影响范围选择验证：

- Python 自定义逻辑：至少运行 `python -m compileall -q agent`；修改工具脚本时对对应文件执行 `python -m py_compile <脚本路径>`，有测试时运行 `python -m pytest`。
- 流水线或资源：运行 `python tools/ci/check_resource.py ./assets/resource/base/`，并在可能时进行实际 MaaFramework 调试。
- JSON/JSONC：运行 `npm run format:json` 与 `npm run check:json`；YAML 检查语法并沿用现有缩进。
- 培育回放展示：使用初和 NIA 的历史会话验证离线报告生成、流程跳转及缺图降级。
- 自动培育运行时：需要真实设备或模拟器长流程验证。如果无法运行，在交付说明中注明未做实机验证。

调试时优先查看 `debug/maafw.log`，旧版本也可能使用 `debug/maa.log`。自动培育一次通常约 30 分钟，会产生大量日志。不要提交日志文件。

## 协作注意事项

- 所有改动先交给用户审阅。只有用户明确授权提交本次改动后，才可创建或修改 Git 提交；实施、测试、同步 beta 或「继续」均不代表提交授权。推送也须取得用户明确授权。
- 不要回退用户已有修改。当前工作区若有不相关改动，保持原样。
- 不要在未确认的情况下调整发布、安装、依赖打包或 Mirror 酱相关配置。
- 不要把 README 中标注为测试阶段的自动培育描述成稳定功能。
- README、功能说明与更新公告若存在冲突，先检查最近提交、当前实现与任务配置；后续新增功能可能尚未同步到公告或 README。
- 不要改变项目许可证、免责声明或商业用途限制。
- 需要联网查询 MaaFramework、MFAAvalonia、Mirror 酱或 OpenAI 等外部信息时，优先使用官方文档，并在回复中说明来源。
- 对用户报告的运行问题，优先检查 MaaFramework 日志、模拟器类型、分辨率、系统平台、游戏版本及资源类型。反馈项目见 [提问与反馈指南](docs/zh_cn/提问与反馈指南.md)。
