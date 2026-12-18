# DayCut · 烛龙（原 CanvasPR）v3.2.1（20261215，网页版 + Windows 版同版）

> 统一命名（2026-12-14）：本项目新名 **DayCut · 烛龙**，旧名 CanvasPR 保留作别名（代码标识/CLI/路径不改）。登记表见 `~/workspace/项目命名登记表.md`。

自研剪辑软件，参照 Premiere Pro / Final Cut Pro 官方文档（研读见 `docs/官方文档研读_Premiere与FinalCut.md`）。
路线：先网页版跑通，再打包 Windows 版（预案 `docs/Windows打包预案.md`）。

## 启动（一条命令）

```bash
cd ~/workspace/lm/canvaspr && python3 app/server.py --port 8791
# 打开 http://127.0.0.1:8791
```

无第三方 pip 依赖（Python 标准库）；需要 ffmpeg + ffprobe（PATH、程序目录/bin 均可，
缺 ffprobe 降级 ffmpeg -i 解析并中文引导，缺 ffmpeg 中文引导安装）。
本地 AI：装有 Ollama 时启动自动探测、自动选模型（优先 qwen2.5:7b），
标题/字幕文案与智能剪辑建议真调用；没装给一键安装/拉模型引导，云端密钥可作备用。

## 结构

- `app/engine.py` — 共享引擎：工程 JSON 模型、编辑操作、撤销栈、ffmpeg filter_complex 导出、MLT XML 互换导出、无损切分
- `app/server.py` — 本地 HTTP 服务（工程/媒体/导出/AI API、Range 媒体流、启动工具与 AI 探测）
- `app/ai.py` — 本地 AI 接入（Ollama 探测/选模型/手动不覆盖/引导/云端备用/文案生成）
- `app/static/index.html` — 剪辑界面（媒体池/预览/多轨时间线/属性面板，拖拽、修剪、吸附、快捷键）
- `agent-cli/` — agent CLI（--help/--json/真后端）+ SKILL.md + TEST.md + 单元测试
- `e2e/run_e2e.sh` — 端到端真导出核验
- `docs/` — 官方文档研读、Windows 打包预案、GitHub 开源学习与拆包报告

## Windows 移植点（打包阶段照此对齐，禁止两套逻辑漂移）

1. 工程 JSON 模型原样复用（字段见 engine.new_project）。
2. 导出滤镜生成规则原样移植（engine.export_mp4 的 filter_complex 构造语义：base 黑场、
   逐轨 overlay、xfade 溶解链、drawtext textfile 标题、amix 音频）。
3. Go 壳只做：WebView2 托管同一前端 + 本地 API 对齐 server.py 路由 + 调随包 ffmpeg。
4. CLI 改 `DayCut.exe cli` 子命令同体（`canvaspr` 旧名别名保留），命令面与本 CLI 一致。

## 构建、校验与回退（v1.2.1 起统一口径）

- 版本单源：`desktop/main.go` 的 `version`/`buildDate` 常量与两构建脚本的
  `VERSION`/`BUILD_DATE` 必须一致，漂移直接停构建。产物固定命名：
  网页版 `build/DayCut_web-v1.2.1_20261215.zip`（内目录 `web-v1.2.1/`）、
  Windows 版 `build/DayCut_win-v1.2.1_20261215.zip`（内目录
  `DayCut-win-v1.2.1/`），包内 `version.txt`/`START.txt`/`README.txt`
  同步同版同日期。
- 构建：`bash build/build_web.sh` / `bash desktop/build_windows.sh`。
  两脚本先预检（工具、源文件、随包第三方 zip 与许可证 sha256 钉死校验）
  后动手，暂存目录组装、许可证审计门与 `MANIFEST.sha256` 自校验全过
  才发布；同名产物已存在默认拒绝覆盖（旧版留作回退），确需重打设
  `DAYCUT_FORCE=1`。时间戳/排序/权限归一化（SOURCE_DATE_EPOCH 固定
  2026-12-15），同源码同缓存重打 zip 字节一致；包内 `BUILD_INFO.txt`
  记录组件版本与输入哈希。
- 校验：zip 对同名 `.zip.sha256` 核哈希；解压后在包目录运行
  `sha256sum -c MANIFEST.sha256` 应全 OK。
- 回退：升级把新版解到新目录、不覆盖旧目录；出问题直接启动旧目录
  （网页版旧目录服务 / Windows 旧文件夹 `DayCut.exe`）。数据目录与
  程序目录分离（Windows `%LOCALAPPDATA%\DayCut`），草稿不受影响；
  旧版 `project.json` 只复制迁移为草稿、原文件保留不动。
- 第三方审计：随包/按需下载/只借概念三栏见 `THIRD_PARTY_NOTICES.md`；
  许可未明权重（MDX-Net）不随包，构建审计门发现 `.onnx` 入包直接停。

## v0.3.1（2026-12-14 十轮 bug 测试）

十轮 77 项本地冒烟全过（报告 `docs/十轮bug测试报告_2026-12-14.md`）：同轨重叠/转场相邻/速度音量不透明度边界、失败操作回滚不留残片、fade 转场统一重叠语义、导出限幅防削波、撤销快照不再深拷贝历史（200 片段编辑 89s→1s、工程文件 12MB→3.1MB）、界面名换 DayCut·烛龙、CLI 新增 `daycut` 别名入口。独立成产品，不并入 Daymake（用户授权按最优执行，2026-12-14 15:24）。

## v0.3.2（2026-12-14 超负荷测试）

1000/2000/5000 片段、500 标题、1000 字幕、100 转场链、4K、11 分钟长素材、
100 并发、20 次连续导出全矩阵（报告 `docs/超负荷测试报告_2026-12-14.md`）。
修复：撤销快照结构化快拷贝+历史深度按规模封顶（jy 2000 片段逐个加 35.8s→7.7s）、
patch 批量单快照单校验（5000 片段 74ms）、保存跨进程锁防双写丢更新、
底轨/音频轨 concat 替代 overlay/amix 帧同步链（66 段长素材导出从卡死到 jy 58.8s）、
大工程分块导出（1000 片段导出内存 6.5GB 崩点→2.7GB 峰值完成）、
导出 120 秒无进展看门狗、服务监听 backlog 与锁外序列化（100 并发全过）。

## v0.3.3（2026-12-14 压测 9 bug 修复 B-07/B-08/B-09）

CLI help/未知命令/未知 flag 在 argparse 后才导入引擎、不探活；`info`
的 ffmpeg/ffprobe 版本与 Ollama 探活并行、探活短超时 1.5s，endpoint
的 localhost 请求时改写 127.0.0.1（不回写用户配置，避 ::1 约 2s 税）；
未知顶层参数报错退出码 2、不再开 GUI（无参数才开界面）；打包生成
version.txt 且与 README.txt 同步版本（旧部署残留 v0.3.1 文本已对齐）。

## v0.4.0（2026-12-14 界面整体重做）

用户判旧界面「丑的不像话」后整体重做（报告 `docs/界面重做报告_2026-12-14.md`）：
slim 顶栏（品牌+工程名+保存状态+导出主按钮）、媒体池缩略图+拖放导入区、
中央预览液态玻璃播放胶囊、右检查器四标签页（片段/字幕/AI/导出）不再表单倾倒、
时间线轨道头图标+片段缩略图条+波形+转场标记+播放头旗、SVG 图标全套、
空状态引导。功能零丢失，引擎与 CLI 不变。

## v1.2.1（2026-12-15 版本统一与构建审计）

网页版与 Windows 版版本号/日期统一为 v1.2.1 / 20261215（此前网页
脚本停在 v0.6.0、Windows 壳 v0.6.1）；壳 `--version`/`--help` 带日期，
启动前自检随包文件缺失并中文报错（不再裸抛 Python 堆栈/死窗口）。
构建侧：预检失败早停、暂存组装防覆盖旧产物、随包第三方输入与
许可证 sha256 钉死、许可证/来源审计门、清单与 zip 哈希自校验、
可复现打包（固定时间戳/排序/权限）、`BUILD_INFO.txt` 溯源、
回退说明入包。细则见上「构建、校验与回退」。


## v3.2.1（2026-12-15 百版迭代）

v1.2.1 起逐版推进 100 版至 v3.2.1（逢十进位），每版一个引擎只读
洞察能力经 CLI `insight list/run` 暴露并配专属单测，逐轮读数见
`docs/百版迭代记录_2026-12-15.md`。
