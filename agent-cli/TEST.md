# CanvasPR 测试计划

## 单元测试（数据层）`agent-cli/tests/test_engine.py`，6 项

1. add/trim/split：片段时长与分割后入点正确
2. ripple remove：删除后后续片段左移合拢
3. undo/redo：撤销栈往返
4. transition overlap：溶解转场 B 左移重叠、总时长缩短
5. title + set：变速时长、标题轨
6. atempo 链：速度 >2 时分段 atempo

运行：`python3 -m unittest discover -s agent-cli/tests -v`

## E2E（真文件真后端）`e2e/run_e2e.sh`

1. ffmpeg 生成素材：testsrc2 视频+sine、smptebars 视频+sine、sine 音频、纯色 PNG
2. CLI 建工程：导入 4 媒体、V1 两片段（修剪/变速 1.25/音量 0.6/调色）、溶解转场 1s、
   V2 图片 opacity 0.5、分割、A1 背景音、中文标题
3. 导出 MP4 → ffprobe 断言：640×360、h264+aac 双流、时长 6–9.5s
4. 抽帧 PNG：字节数 >3000 且 signalstats YAVG > 0（非黑）；人工/视觉核标题中文渲染
5. HTTP 冒烟：server 起 8799，`GET /` 200、`/api/info`、`/api/project` 可用
6. 附带核验（手动）：`media cut` stream-copy 切分、`project export-mlt` XML 可解析

产物：`exports/e2e_out.mp4`、`exports/e2e_frame.png`、`e2e/ffprobe.json`、`e2e/export_result.json`

## v0.2 新增覆盖

- 单测新增：v1→v2 迁移、revision 冲突、原子写、关键帧求值（线性/缓动/hold）、
  kind 校验拒绝、SRT/ASS 解析、patch 批量与一次撤销、compact 结构、split 关键帧分段。
- E2E v0.2（`e2e/run_e2e_v02.sh`）：迁移、关键帧位置/透明度抽帧量化断言、字幕烧录
  底部区域对照、代理 180p 且导出仍原片、autocut 时长缩短、patch+frame、
  slideleft/acrossfade、导出进度 stderr、波形峰值、revision 冲突非零退出。
- v0.1 E2E（`e2e/run_e2e.sh`）作回归（v0.3 滤镜图已改，导出字节不再与 v0.1 一致，以 ffprobe 回验为准）。

## 未覆盖（诚实标注）

- Windows 真机 GUI/导出验收（打包阶段，预案清单在 docs/Windows打包预案.md）
- 长素材/4K 性能、复杂多转场链的边界组合
- 浏览器端拖拽交互的自动化 UI 测试（今晚以 HTTP 冒烟 + 引擎单测覆盖后端真操作）

## v0.3 新增覆盖（模拟用户 20 轮问题全修）

- 单测新增 10 项（共 40）：Windows 路径转义、字体族名、filtergraph 内联（无
  filter_complex_script）、缩放关键帧链垫画布后才 eq、ffmpeg 错误中文翻译、
  缺工具中文引导（无 WinError）、AI 选模型/手动不覆盖/BOM 配置/未就绪引导。
- E2E v0.3（`e2e/run_e2e_v03.sh`）：六路导出（简单拼接/转场/PiP/中文字幕烧录/
  中文标题/缩放关键帧）+ 缩放关键帧×xfade 组合 + 放大关键帧，每路 ffprobe 回验
  时长/分辨率/fps/编码。
- 已知坑（实测）：`amix` 后裸 `apad` 间歇空转（ffmpeg 8.1），已改 `apad=whole_dur`；
  overlay 静态偏移用 eval=init。

## v0.3.1 十轮 bug 测试（2026-12-14）
- 单测新增 10 项（共 50）：负起始无残片、同轨重叠、速度边界与夹界、
  trim 负入点、转场相邻/查重/分割守卫、fade 重叠、标题边界、
  waveform/proxy 参数界、快照不含历史、未来版本拒绝。
- 十轮 harness 77 项（R1 服务/R2 时间线/R3 关键帧/R4 13 转场/R5 字幕/
  R6 音频/R7 媒体/R8 CLI fuzz/R9 数据安全/R10 压力）基线 56/77，
  修复后 77/77。报告 docs/十轮bug测试报告_2026-12-14.md。

## v0.3.2 超负荷测试（2026-12-14）
- 单测新增 6 项（共 56）：快照 keyframes 不别名、历史深度随规模收缩、
  patch 重叠整批回滚、双写同时保存一胜一冲突、落盘历史预算、
  分块边界与子工程。
- 超负荷矩阵与崩点/天花板见 docs/超负荷测试报告_2026-12-14.md。

## v0.3.3 压测修复 B-07/B-08/B-09（2026-12-14）
- CLI help/报错先行（argparse 后才导入 engine/ai）、info 并行探活+
  短超时、localhost endpoint 改写 127.0.0.1；未知顶层参数 exit 2
  不开 GUI；version.txt/README.txt 对齐 v0.3.3。jy 真机回归见
  `~/workspace/stress-test-20261214/修复报告_9bug_2026-12-14.md`。
