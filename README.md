<!-- markdownlint-disable MD033 MD041 -->

<p align="center">
  <img alt="LOGO" src="./logo.png" width="256" height="256" />
</p>

<div align="center">

# MaaGakumasu

基于全新架构的 **学園アイドルマスター(学マス)** 小助手。图像技术 + 模拟控制 + 深度学习，解放双手！  
由 [MaaFramework](https://github.com/MaaXYZ/MaaFramework) 强力驱动！

如果 MaaGakumasu 对你有帮助，欢迎在项目右上角点亮 Star 支持。

</div>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white">
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-blueviolet">
  <img alt="CodeFactor" src="https://www.codefactor.io/repository/github/superwatergod/maagakumasu/badge">
  <img alt="Yolo" src="https://img.shields.io/badge/Yolo-v11-blue">
  <br>
  <img alt="license" src="https://img.shields.io/github/license/SuperWaterGod/MaaGakumasu">
  <img alt="commit" src="https://img.shields.io/github/commit-activity/m/SuperWaterGod/MaaGakumasu">
  <img alt="stars" src="https://img.shields.io/github/stars/SuperWaterGod/MaaGakumasu?style=social">
  <img alt="downloads" src="https://img.shields.io/github/downloads/SuperWaterGod/MaaGakumasu/total?style=social">
  <a href="https://mirrorchyan.com/zh/projects?rid=MaaGakumasu" target="_blank"><img alt="mirrorc" src="https://img.shields.io/badge/Mirror%E9%85%B1-%239af3f6?logo=countingworkspro&logoColor=4f46e5"></a>
</p>

## 功能概览

功能和任务选项见 [功能说明](docs/zh_cn/功能说明.md)，各版本变化见 [更新公告](assets/resource/announcement/01_更新公告.md)。

| 模块 | 当前支持 |
| --- | --- |
| 启动与日常 | 启动游戏、领取活动费、邮箱礼物、任务奖励、每周免费礼包 |
| 竞赛挑战 | 可按分差、对手评分、随机或固定位置选择对手，无编队时自动编队 |
| 社团互动 | 自动请求库存较少的物品，或按配置指定请求 |
| 安排工作 | 领取奖励、自动或指定偶像、自动或指定工作时长 |
| 商店购买 | 扭蛋、金币/AP 兑换、推荐物品与碎片兑换，支持自动免费刷新 |
| 自动培育（测试中） | 初 `REGULAR/PRO/MASTER`、NIA `PRO/MASTER`、HIF 预选拔与本战。支持中断继续、失败重试、流派策略和离线回放。NIA 可降低试镜难度或手动接管 |
| 偶像之路 | 自动挑战，支持自动编队、自动战斗与失败重试（暂未适配汉化版，仅支持官服/DMM） |
| 实用工具 | 识别日文及插件汉化版的支援卡库存，导出推荐工具所需结果 |
| 适配能力 | Mirror 酱更新、插件版汉化、DMM 版、繁体界面 |

### 自动培育

> [!IMPORTANT]
> 自动培育仍处于测试阶段。一次完整培育通常约 `30min`，可能产生大量日志，也可能因弹窗、识别样本不足或游戏 UI 变化而卡住。

当前自动培育支持：

- `初` 难度：`REGULAR`、`PRO`、`MASTER`
- `NIA` 难度：`PRO`、`MASTER`
- [HIF](docs/zh_cn/功能说明.md#培育设置选项) 支持预选拔与本战，推荐使用日文原版并开启辅助模式
- 指定偶像卡、自动选择偶像、跳过选择偶像
- 自定义歌曲名称与第一、第二属性，支持培育尚未收录的歌曲卡片
- 培育次数支持固定次数、手动输入和无限循环
- 使用体力药、使用道具、自动回忆、关注租借
- 默认开启「精简模式」，使用游戏推荐出牌。关闭后进入完整模式，可使用七种推荐效果的出牌策略和流派奖励、商店规则，并生成离线回放。截图记录可在完整模式中单独开启。
- 安装包提供初始数据库。「一键培育」中的「培育资源管理」可下载完整模式使用的图标和更新数据库，默认不勾选。[培育资源更新](docs/zh_cn/培育资源更新.md)
- 中断后通过“从培育中途开始”继续培育
- 卡片选择优先级：`建议卡 > 活动卡`、`活动卡 > 建议卡`、`无`
- 考试失败时可自动再挑战，最终失败后可按剩余培育次数继续下一局
- 试镜难度降低（NIA）：可选择降低一档或两档
- 跟随老师的建议
- NIA 事件、试镜挑战（自动降档）、指导事件等自动选择逻辑
- 事件保底选择机制：无法匹配优先事件时自动回退到可用选项

完整模式默认使用「流派策略」，可选「游戏推荐」或实验性 ONNX 试镜策略。后者需先安装 CPU 推理组件，适用于初、NIA 和 HIF 的部分编成。 [出牌策略与流派取舍](docs/zh_cn/功能说明.md#出牌策略与流派取舍)

### 后续计划

- [ ] [重整 GakumasCLI 状态同步与执行控制](docs/zh_cn/GakumasCLI接入计划.md#当前阶段)，先用历史对局离线验证断点恢复、识别容错与防重复输入，再验收实机连续运行和耗时。
- [ ] 扩充不同流派、难度及运行环境的培育样本，建立「游戏推荐」与「流派策略」的同编成对照。
- [ ] 初 `LEGEND` 培育适配
- [ ] 补充 HIF 汉化版、不同回忆编成和本战中场商店的测试样本
- [ ] 更多语言补充

## 版本适配

日常使用建议下载与系统架构对应的最新正式版。测试未发布改动时可使用 CI 构建，反馈时附版本号或提交号。 [GitHub Releases](https://github.com/SuperWaterGod/MaaGakumasu/releases/latest)

| 运行环境 | 客户端资源 | 开发者推荐 |
| --- | --- | --- |
| Windows + MuMu 12 + 日文原版 | 官服 | **首选**。这是项目主要开发和实机验证的组合。 |
| 模拟器 + 插件汉化 | 插件版汉化 | **次选**。培育已适配，部分界面仍受汉化文本和贴图变动影响。 |
| PC + DMM 日文原版 | DMM | **备选**。实机覆盖少于主要测试环境。以管理员身份启动，可设置点击延迟。 |
| PC + DMM 插件汉化 | DMM 插件汉化版 | **优先级最低**。目前该组合的实机覆盖最少。 |

偶像之路支持官服与 DMM 原版。macOS 和 Linux 提供安装包，自动培育的主要验证环境仍是 Windows。

## 注意事项

> [!NOTE]  
> 项目主要在 Windows 与 MuMu 模拟器 12 上开发和测试。遇到问题请保存运行日志和截图。 [提问与反馈指南](docs/zh_cn/提问与反馈指南.md)

1. 推荐使用 `MuMu 模拟器 12`，模拟器支持情况请查看 [MaaFramework 官方文档](https://maa.plus/docs/zh-cn/manual/device/windows.html)。
2. 推荐模拟器分辨率为 `1280×720（240 DPI）`，游戏竖屏画面为 `720×1280`。其他分辨率及 DMM 端未做完整覆盖测试。
3. 使用 DMM 版时，需要以管理员身份启动程序。
4. 自动培育使用 `YOLOv11` 深度学习模型进行识别，请确保设备支持并启用 GPU 加速。
5. 培育前建议在游戏设置中开启跳过对话和弹窗。自动勾选与确认范围见[培育说明](docs/zh_cn/功能说明.md#培育说明)。
6. 本项目仅用于学习交流，请勿用于商业用途。
7. 本项目仅提供自动化脚本，不提供任何游戏资源。

## 使用说明

正式安装包见 [GitHub Releases](https://github.com/SuperWaterGod/MaaGakumasu/releases/latest)。

### Windows

| 架构 | 下载文件 |
| --- | --- |
| 绝大多数 Windows 电脑 | `MaaGakumasu-win-x86_64-vXXX.zip` |
| Windows on ARM | `MaaGakumasu-win-aarch64-vXXX.zip` |

解压后运行 `MaaGakumasu.exe` 即可。压缩包已自带 `Python 3.12.9` 环境，无需额外安装。

首次启动会自动安装相关依赖。如果无法运行，请先安装 [`Visual C++ 可再发行程序包`](https://aka.ms/vs/17/release/vc_redist.x64.exe) 和 [`.NET 桌面运行时 10`](https://dotnet.microsoft.com/zh-cn/download/dotnet/10.0)，然后重启电脑。

Windows 10 或 11 用户也可以使用 `winget` 安装运行库：

```bash
winget install Microsoft.VCRedist.2015+.x64 Microsoft.DotNet.DesktopRuntime.10
```

### macOS

| 架构 | 下载文件 |
| --- | --- |
| Intel 处理器 | `MaaGakumasu-macos-x86_64-vXXX.zip` |
| Apple Silicon | `MaaGakumasu-macos-aarch64-vXXX.zip` |

压缩包已自带 `Python 3.12.9` 环境。解压后，在文件夹内打开终端并执行：

```bash
chmod a+x MFAAvalonia
chmod a+x python/bin/python3
./MFAAvalonia
```

若启动失败并提示缺少运行库，请按提示安装 `.NET` 运行库。若系统提示“Apple 无法检查其是否包含恶意软件”，请在“系统设置”中的“隐私与安全性”里选择“仍要打开”。由于文件较多，可能需要重复确认。

### Linux

Linux 版本提供基础包体，但当前主要测试仍集中在 Windows。遇到问题请携带日志反馈。

## 开发相关

MaaGakumasu 基于 [MaaFramework](https://github.com/MaaXYZ/MaaFramework) 开发，采用 `JSON + 自定义逻辑扩展` 模式。开发前建议先阅读：

- [功能说明](docs/zh_cn/功能说明.md)
- [开发相关](docs/zh_cn/开发相关.md)
- [提问与反馈指南](docs/zh_cn/提问与反馈指南.md)
- [MaaFramework 文档](https://maa.plus/docs/zh-cn/)

### YOLOv11 训练

YOLOv11 主要用于自动培育识别。模型训练参考 [MaaNeuralNetworkCookbook](https://github.com/MaaXYZ/MaaNeuralNetworkCookbook/tree/main/NeuralNetworkDetect)，数据集标注使用 [Roboflow](https://app.roboflow.com/gakumasu)。

| 数据集 | 用途 | 当前样本 |
| --- | --- | --- |
| `cards` | 出牌识别 | 约 902 份，已标注完成，并强化多卡重叠场景 |

> [!NOTE]
> 早期用于上课、冲刺选项识别的 `button` 数据集已废弃；相关按钮识别已改为普通模板匹配，不再使用 YOLOv11。

欢迎参与标注或提供样本，具体说明请查看 [开发相关](docs/zh_cn/开发相关.md)。

## Mirror 酱

自 `2025/11/08` 起，MaaGakumasu 已全面支持 Mirror 酱，在其他地方购买的 CDK 同样可以在此使用。

Mirror 酱是第三方应用分发平台，用于简化开源应用更新。用户付费使用，收益与开发者共享，Mirror 酱本身也是开源项目。

CDK 购买入口：[Mirror 酱官网](https://mirrorchyan.com/zh/projects?rid=MaaGakumasu)

## 免责声明

本软件开源、免费，仅供学习交流使用。若您遇到商家使用本软件进行代练并收费，可能是分发、设备或时间等费用，产生的费用、问题及后果与本软件无关。

**在使用过程中，MaaGakumasu 可能存在任何意想不到的问题，因 MaaGakumasu 自身漏洞、文本理解有歧义、异常操作导致的账号问题等开发组不承担任何责任，请在确保在阅读完用户手册、自行尝试运行效果后谨慎使用！**

## Star History

<a href="https://www.star-history.com/?repos=SuperWaterGod%2FMaaGakumasu&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=SuperWaterGod/MaaGakumasu&type=date&theme=dark&legend=top-left&sealed_token=jsOqvuuCRz8HSTe1rE4WEiB_lh4OkFRfvx0tVecSJiZ0HukPzmuA_rfbaruvDCzvY3Xr0MkWgQ0mrWa8Qk3qXQkr0Iv1jAo5nJzyq5JRSXSBkNYlI5iOzOyJDrIz2XE6n8kMs5EECJErxI-YosO1cGCktJdlL18XRt0gFlpDvXabHzX8SNB0N1cRKBcr" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=SuperWaterGod/MaaGakumasu&type=date&legend=top-left&sealed_token=jsOqvuuCRz8HSTe1rE4WEiB_lh4OkFRfvx0tVecSJiZ0HukPzmuA_rfbaruvDCzvY3Xr0MkWgQ0mrWa8Qk3qXQkr0Iv1jAo5nJzyq5JRSXSBkNYlI5iOzOyJDrIz2XE6n8kMs5EECJErxI-YosO1cGCktJdlL18XRt0gFlpDvXabHzX8SNB0N1cRKBcr" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=SuperWaterGod/MaaGakumasu&type=date&legend=top-left&sealed_token=jsOqvuuCRz8HSTe1rE4WEiB_lh4OkFRfvx0tVecSJiZ0HukPzmuA_rfbaruvDCzvY3Xr0MkWgQ0mrWa8Qk3qXQkr0Iv1jAo5nJzyq5JRSXSBkNYlI5iOzOyJDrIz2XE6n8kMs5EECJErxI-YosO1cGCktJdlL18XRt0gFlpDvXabHzX8SNB0N1cRKBcr" />
 </picture>
</a>

## 鸣谢

本项目由 **[MaaFramework](https://github.com/MaaXYZ/MaaFramework)** 强力驱动！
UI 由 [MFAAvalonia](https://github.com/SweetSmellFox/MFAAvalonia) 大力支持！

感谢以下开发者对本项目作出的贡献:

[![Contributors](https://contrib.rocks/image?repo=SuperWaterGod/MaaGakumasu&max=1000)](https://github.com/SuperWaterGod/MaaGakumasu/graphs/contributors)

## Join us

- MaaGakumasu 交流群 QQ 群：799823681
- MaaFramework 开发交流 QQ 群: 595990173
