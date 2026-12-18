# 第三方声明（DayCut·烛龙 v1.1.1，20261215）

自研代码全部自建（Python 标准库 + 原生 JS + Go 壳），**未集成任何第三方源码**；
第三方只以独立进程调用随包/按需下载的官方二进制，或只借概念自研实现。
构建脚本对随包输入与许可证全文做 sha256 钉死校验，审计门不过不发布。

## 审计总表（随包 / 按需下载 / 只借概念）

| 组件 | 方式 | 许可证 | 来源与校验 |
|---|---|---|---|
| FFmpeg 9.1 essentials（ffmpeg/ffprobe 成对） | Windows 随包 `bin/`，独立进程调用；网页版不随包 | GPLv3，全文 `licenses/ffmpeg-LICENSE.txt` | gyan.dev 官方包，zip sha256 `b9bbbb3a…` 构建校验；源码 ffmpeg.org 9.1 |
| CPython 3.12.8 embeddable | Windows 随包 `python/`，未修改 | PSF，全文 `licenses/python-LICENSE.txt` | python.org 官方，zip sha256 `8d3f33be…` 构建校验 |
| whisper.cpp b5907（v1.9.6）子集 | Windows 随包 `bin/`，独立进程调用；模型按需下载 | MIT，全文 `licenses/whisper-LICENSE.txt`（sha256 `94f29bbe…`） | ggml-org 官方 release，zip sha256 `ecca07b2…` 构建校验 |
| Piper TTS 2023.11.14-2 | Windows 随包 `bin/piper/`；网页版按需下载；语音模型按需下载 | MIT，全文 `licenses/piper-LICENSE.txt`（sha256 `4cd71dec…`） | rhasspy/piper 官方 release，zip sha256 `f3c58906…` 构建校验 |
| espeak-ng（随 Piper 包内含） | 随 Piper 包，独立进程间接使用 | GPLv3，全文 `licenses/espeak-ng-COPYING.txt`（sha256 `8ceb4b9e…`） | espeak-ng/espeak-ng 源码 |
| Microsoft VC++ Runtime 14.44.35211.0 x64 | Windows app-local 随包 `bin/`+`python/`；缺失时用户装官方 Redistributable | 微软 app-local 部署条款 | 微软官方 VC_redist.x64.exe 提取，原包 sha256 `cc0ff0eb…` 构建校验 |
| go-webview2 / go-winloader / golang.org/x/sys | 编译进 Go 壳 | MIT / MIT / BSD-3-Clause | jchv/go-webview2 等，版本钉在 `desktop/go.mod`；WebView2 Runtime 为系统组件不随包 |
| MODNet 模型（Xenova/modnet） | 按需下载不随包 | Apache-2.0 | huggingface.co/Xenova/modnet |
| onnxruntime 1.32.0 + numpy 2.5.5 | 按需下载不随包 | MIT / BSD-3-Clause | PyPI 官方 wheel |
| MDX-Net 权重（UVR-MDX-NET-Voc_FT.onnx） | 按需下载**不随包**（构建审计门拦 `.onnx` 入包） | 无明确许可证，商用分发前须复核 | UVR 社区公开分发 |
| 内置开源技能包（skills/） | Windows 随包，各包 LICENSE 原文保留 | MIT（Poppins 字体 OFL）；remotion-official-notes 零复制 | 见下节 |
| OpenASR / BaoCut | 只借概念/接口形状，自研实现，零代码复制 | Apache-2.0+MIT / source-available 商用须授权 | 见下节 |
| MLT XML / LosslessCut / OpenCut classic 等 | 只学机制，零代码复制 | — | 见下节 |

- FFmpeg：以外部二进制调用（`ffmpeg`/`ffprobe` 子进程），网页版不随包分发其二进制；
  Windows 版随包 gyan.dev 9.1 essentials（GPLv3），许可证与构建说明在包内
  `licenses/`，对应源码获取方式见 `licenses/THIRD_PARTY.md`。
- 机制学习（B 栏，只学机制、零代码复制）：MLT XML 工程格式（Shotcut/Kdenlive 生态）、
  LosslessCut 的 stream-copy 切分机制、网页多轨时间线交互机制（OpenCut classic/FableCut 一带）。
  本工程的 MLT 生成器、切分与时间线代码均为自建实现。
- 详细许可分栏与拆包对照见 `docs/GitHub开源学习与拆包报告.md`。

## 内置开源技能包（2026-12-14 堆料，skills/ 目录）

- kajisho5/ffmpeg-skill（MIT）：41 个 ffmpeg 工具脚本+MCP，原文保留 LICENSE 于 skills/ffmpeg-skill/。
- social-media-skills/video-editing-skill（MIT；Poppins 字体 OFL）：口播粗剪技能，skills/talking-head-editing/。
- haidrrrry/claude-remotion-skill（MIT）：Remotion 动效技能，skills/remotion-motion-graphics/。
- ahkamboh/agent-caption（MIT）：强制对齐字幕技能，skills/agent-caption/（未带 demo 媒体与字体包）。
- remotion-dev/skills（无 LICENSE）：零文件复制，仅自述借鉴笔记 skills/remotion-official-notes/。

## OpenASR 借鉴（2026-12-15，用户令「抄过来」）

- QuintinShaw/openasr（https://github.com/QuintinShaw/openasr）：
  开源核心 Apache-2.0，ggml 推理后端 MIT；各模型包按其上游
  许可（Apache-2.0/MIT/CC-BY/FunASR 等，另有 CC BY-NC 的可选
  分割包须显式确认）；OpenASR 名称/Logo/官方图标为品牌保留，
  Apache-2.0 不覆盖品牌。
- DayCut 抄的是能力与接口形状：带说话人标记的 SRT
  （`transcribe --diarize` 的 [SPEAKER_00] 形状）与现成口播稿
  对齐音频（`align --transcript`）。实现为自研：本机装有
  openasr CLI 时作可选本地后端调用（不随包分发其程序/模型、
  不静默下载、品牌不冒用）；没装时稿子对轴走内置
  whisper token 时间戳 + 单调文本对齐重写。未复制其 Rust 源码。

## BaoCut 借鉴（2026-12-15，用户令「这个」）

- JimLiu/baocut（https://github.com/JimLiu/baocut）：source-available，
  BaoCut Community License 1.0——个人/研究/非商用修改免费；卖软件、
  换皮、托管服务或把其代码/引擎嵌入商用产品须单独书面商用许可。
- DayCut 只借鉴两个概念、零代码零文案复制、自研实现：
  1) `skill install` 把剪辑手册装进智能体技能目录一键可发现；
  2) 人机同改同一条时间线、改一句字幕只动那一句的增量改+回执。
  实现落在 agent-cli/canvaspr.py（skill install/status）、
  app/engine.py（edit_subtitle）、app/server.py 与界面文字稿「改此句」。
