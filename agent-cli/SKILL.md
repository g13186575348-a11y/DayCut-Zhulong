---
name: daycut
description: 用 DayCut·烛龙剪辑视频：转录加字幕、剪口播、改一句字幕、加标题转场、导出成片。用户给音视频要剪辑/字幕/导出，或要在已有 DayCut 工程上继续改时用。先 info 探针，再走 CLI 真改工程，人机同改同一条时间线。
---

# DayCut·烛龙 agent CLI — SKILL.md

DayCut·烛龙是自研剪辑软件（v3.2.1，旧名 CanvasPR 作别名，Windows 打包预案见 `docs/Windows打包预案.md`）。工程模型 v2 为帧整数时间真源（fps_num/fps_den），v1 工程自动迁移；保存带 revision 乐观锁与原子写，双写冲突报错退出。v0.4.2 快赢：删转场/闭合空隙/分离音频/倒放镜像旋转/定格/标记点/导出尺寸帧率编码预设。v0.5 引擎大项：主轨磁吸/画布比例/曲线变速/蒙版/节拍检测/多选批量/Delta 历史/色键/区域导出。v0.6 引擎批次：复合片段/多机位/工程模板/自绘贴纸/片段特效/花字预设/说话人字幕着色（全部自制素材与预设，语义见下表与「坑」）。
CLI 与 GUI 共用同一引擎 `app/engine.py`：所有命令真改工程 JSON、真调用 ffmpeg 渲染，
导出产出 ffprobe 可核的真 MP4，不许只改 JSON 冒充导出。

## 快速开始

```bash
cd ~/workspace/lm/canvaspr
python3 agent-cli/daycut --help   # canvaspr 为旧名别名，同实现            # 全部命令组
python3 agent-cli/canvaspr.py --version        # 版本（v3.2.1，不加载引擎）
python3 agent-cli/canvaspr.py --json commands  # 发现：全部命令路径+说明（结构化）
python3 agent-cli/canvaspr.py --json info       # 先探：引擎/ffmpeg/字体
python3 agent-cli/canvaspr.py --json project new --name 我的片子 --width 1280 --height 720 --fps 30 --out ./project.json
python3 agent-cli/canvaspr.py --json media add /path/clip.mp4
python3 agent-cli/canvaspr.py --json clip add --media <media_id> --track V1 --start 0 --in 0 --out 5
python3 agent-cli/canvaspr.py --json export --out ./out.mp4
```

工程定位：`--project <path>` > 环境变量 `CANVASPR_PROJECT` > session（`project new` 与
`session set --project` 会写 `agent-cli/.session.json`）。

## 命令面

| 命令 | 说明 |
|---|---|
| `commands` / `--version` | 发现全部命令路径与说明 / 打印版本（均不加载引擎、秒回） |
| `skill install [--dir <技能根>] [--link] [--force]` / `skill status` | 把本手册装进智能体技能目录（缺省 `~/.agents/skills/daycut` + `~/.claude/skills/daycut`），一键可发现；重跑=升级，目标有非 DayCut 内容拒绝覆盖 |
| `info` | 探针：引擎、ffmpeg/ffprobe、字体、AI 状态（先探后改） |
| `tools` | ffmpeg/ffprobe 探测与缺失中文引导 |
| `ai status` | 本地 AI 状态：探测 Ollama、自动选模型、未就绪引导（含 OLLAMA_ORIGINS 卡） |
| `ai generate --kind title\|subtitle\|advice --topic <主题>` | AI 真生成标题/字幕文案或剪辑建议（本地 Ollama 优先，云端备用） |
| `ai settings [--model <名>] [--enabled 0/1] ...` | AI 设置；手动模型不被自动探测覆盖，`--model ""` 恢复自动选 |
| `ai pull [--model qwen2.5:7b]` | 一键拉取模型（CLI 同步拉完才返回，进度打 stderr；GUI 内为后台） |
| `probe <file>` | ffprobe 探媒体（时长/分辨率/流） |
| `project new/info/compact` | 建工程 / 工程信息 / compact 摘要（agent 快速读工程：帧级时长、轨道片段、关键帧计数、磁吸/beats 状态） |
| `project set --magnetic/--no-magnetic` | 主轨（V1）磁吸开关：默认开，只影响新操作不改存量几何；开时主轨移动=重排贴紧、删除自动闭合、裁切/变速波纹贴紧（转场重叠几何保持），关时自由摆放（v0.4 行为） |
| `canvas preset --ratio 16:9\|9:16\|1:1\|4:3\|3:4\|21:9` / `canvas set --width --height` | 画布比例切换（预设保长边像素）；片段 transform 分数坐标不变=相对占比保持、居中仍居中，跑出画面的位置钳回可见，标题/字幕字号按面积比缩放 |
| `project export-mlt --out x.mlt` | 导出 MLT XML 工程互换文件（学 Shotcut/Kdenlive 的 MLT 机制、自建生成器） |
| `media add/list/remove --id` | 导入媒体（真 ffprobe）/ 列表 / 移除（被引用时拒绝并报引用数） |
| `media waveform --media <id>` | 音频波形峰值（ffmpeg 解码计算，带缓存） |
| `media beats --id <id> [--apply-markers]` | 节拍点检测（ffmpeg 解 PCM、能量 onset 峰值法，无第三方库；只分析前 10 分钟）：返回节拍秒数组+估计 BPM；`--apply-markers` 落标记点（label=节拍）并缓存 `project.beats`，一次撤销步 |
| `media proxy --media <id> --height 360` | 生成低清代理（预览用；导出恒用原片） |
| `media cut --file --start --end --out` | 无损切分（stream copy，关键帧对齐，实际时长可能略长于请求） |
| `clip add/trim/split/move/remove [--ripple]/duplicate/set/list` | 片段真操作；set 可调 speed/volume/opacity/brightness/contrast/saturation/hue + `--reverse/--no-reverse` 倒放（超 30 秒拒绝，reverse 整段缓冲）/`--flip-h/--flip-v` 镜像（各有 `--no-` 取消）/`--rotate 0\|90\|180\|270` 旋转（顺时针）；音频片段只可倒放，图片不可倒放 |
| `clip set --speed-curve "0:1,0.5:2,1:0.5"` / `--no-speed-curve` | 曲线变速：归一时间:倍速分段线性（≤16 点，0.1~8 倍），时长=积分 ∫du/v；导出视频 setpts 精确积分映射、音频分段 atempo 段界同步；与倒放互斥（中文拒绝），设恒定 `--speed` 清除曲线 |
| `clip set --mask rect:0.1,0.1,0.8,0.8,feather=0.05[,invert]` / `--no-mask` | 蒙版（rect/circle/linear，片段自身归一坐标，随 transform 移动缩放）：导出 geq alpha 羽化；linear 为左→右渐变（feather>0 平滑） |
| `clip set --chroma 00ff00:0.3:0.1` / `--no-chroma` | 色键抠像（颜色:similarity:blend）：导出 chromakey 滤镜，透明区透出下层 |
| `clip batch --ids a,b,c --op delete\|ripple-delete\|duplicate\|mute\|unmute\|speed\|move\|volume\|opacity [--speed 1.5] [--delta 秒] [--offset 秒]` | 多选批量：一个撤销步、任一失败整体回滚；duplicate 整体偏移（缺省=选区跨度）、move 整体平移保持相对位置（不触发磁吸重排）、mute 清音量关键帧 |
| `clip split-audio --id` | 分离音频：同媒体音频片段上空闲 A 轨同位置、原片段静音（音量关键帧移交），一次撤销步；无音频流/无空轨/已分离中文拒绝 |
| `clip freeze --id [--at 秒] [--duration 3] [--track]` | 定格：源媒体直接抽帧（烘镜像/旋转/裁剪/调色）成图入媒体池，上空闲视频轨（无空轨新建置顶轨），默认 3 秒，一次撤销步 |
| `clip transform --id --x --y --scale --crop` | 片段变换 PiP（分数坐标，导出真 scale+overlay） |
| `clip keyframe set/remove --id --channel opacity\|volume\|x\|y\|scale --at --value --ease` | 关键帧（线性/缓入/缓出/缓入缓出/hold，导出真表达式渲染） |
| `clip autocut --id --threshold-db --min-silence` | 静音检测自动粗剪（自建逐帧幅值检测） |
| `track set --id --volume` | 轨级音量 |
| `track add --kind video\|audio` / `track remove --id` | 加轨 / 删空轨（标题字幕轨与末条同类轨不可删） |
| `track close-gaps --id` | 闭合本轨空隙：按序贴紧，首片段作锚点，有转场的对按重叠贴 |
| `transition add --a --b --duration --type <13种>` | 转场库：cross_dissolve/fade/fadeblack/fadewhite/slide*/wipe*/circleopen/pixelize（真 xfade）+ acrossfade（音频真交叉淡化） |
| `transition remove --id <转场id\|左片段id>` | 删转场并恢复几何（B 与后续片段右移转场时长） |
| `marker add --at 秒 [--label]` / `marker remove --at 秒\|--frame 帧` / `marker list` | 标记点（工程 `markers:[{f,label}]`，同帧 add 更新 label，旧工程默认空） |
| `subtitle add/import/export-srt/list` | 字幕轨：SRT/ASS 导入、导出烧录（ASS+libass，中文正确）、sidecar SRT 导出 |
| `subtitle edit --id <id>\|--index <编号> --text <新句> [--start/--duration/--fontsize] [--revision N]` | 人机同改增量改：只动这一句、其余片段不动，回执报 changed 逐字段与未动片段数；`--revision` 防撞（工程被别人改过则拒绝，先 list 再改）；patch op `edit_subtitle` 同义，界面文字稿「改此句」同路 |
| `asr status` | 本地语音识别状态：探测 whisper-cli/模型（环境变量>随包 bin/>数据目录>PATH，手动 env 不被覆盖）、未就绪中文引导 |
| `asr download-model [--model small-q5_1\|base-q5_1\|tiny-q5_1\|small]` | 一键下载识别模型到数据目录 asr/models（默认 small-q5_1 约181MB 简体准；断点续传+sha256 校验，进度打 stderr；模型不进安装包） |
| `asr download-binary` | 一键下载 whisper.cpp 官方预编译识别程序到数据目录 asr/bin（约9MB；打包版随包 bin/ 时不需要） |
| `asr transcribe --media <文件>` | 本机识别出字幕分段（不上传、不落轨；ffmpeg 抽 16k 音频→whisper.cpp，词级时间戳） |
| `asr transcribe --clip <id>\|--media-id <id> [--apply] [--replace]` | 识别片段/媒体口播并映射时间线；缺省只预览分段，`--apply` 落 S1 字幕轨并保存（一次撤销，`--replace` 只换旧 ASR 字幕） |
| `asr transcribe --clip <id>\|--media-id <id> --diarize [--apply]` | 说话人分离标记识别（借鉴 OpenASR）：走本机 openasr CLI 后端（自动探测/DAYCUT_OPENASR_BIN），分段带 speaker 落轨；没装中文报错不假装 |
| `asr align --script-file <稿子.txt>\|--script-text <文字> --clip <id>\|--media-id <id> [--apply] [--backend auto\|builtin\|openasr]` | 口播稿对轴（借鉴 OpenASR align）：现成稿子对齐音频生成字幕时间轴；auto=装了 OpenASR 先走其强制对齐、失败回退内置（whisper token 时间戳+单调文本对齐，报 coverage）；稿子可带「说话人1：」标记 |
| `subtitle export-srt --out <文件> [--speaker-labels]` | 导出 SRT；--speaker-labels 带 [SPEAKER_00] 说话人标记，导入可读回 speaker |
| `asr cut --delete-segments 1,3,5 \| --delete-text <文字> [--pad 秒] [--no-ripple]` | 改文字稿剪视频：删掉某几句字幕=剪掉对应口播区间、全轨波纹拼接（编号为字幕轨顺序，一次撤销；压住切点的转场会被摘掉并在结果里报） |
| `smart status` | 智能媒体状态：抠像/人声分离/TTS 三能力探测（环境变量>随包 bin/models>数据目录>PATH，手动 env 不被覆盖）、未就绪中文引导与下载大小 |
| `smart download [--what all\|runtime\|cutout\|separate\|tts\|piper] [--model modnet\|modnet-quantized]` | 一键下载到数据目录 smart/（断点续传+sha256 校验，进度打 stderr；模型/运行时不进安装包）：all 约200MB、runtime 推理运行时 onnxruntime+numpy 约29MB（win）、cutout MODNet 约25MB、separate MDX-Net 约64MB、tts 中文语音约60MB、piper 配音程序约22MB |
| `smart cutout --media <图片> [--out x.png]` | 智能抠像（MODNet 人像抠图，本机不上传）：图片->带 alpha PNG（发丝级边缘）；`--max-side 512` 推理边长，调大更细更慢 |
| `smart cutout --media <视频> [--out x.webm\|x.mov] [--max-frames 900] [--fps 15]` | 逐帧抠像视频->带 alpha WebM（VP9）/MOV（ProRes 4444），原声保留；帧数/分辨率护栏，逐帧无时序一致性边缘可能闪烁 |
| `smart separate --media <文件> [--out-dir 目录] [--overlap 0.25]` | 人声分离（MDX-Net，本机不上传）：-> `<名>_vocals.wav` + `<名>_accompaniment.wav`（44100 立体声，两轨相加还原混音）；时长护栏默认 1200 秒 |
| `smart tts --text <文案> --out x.wav [--speed 1.0]` | TTS 配音（Piper + 中文女声 huayan，本机合成）：-> wav 22050Hz 单声道，回读时长/采样率；多音字/数字读法不保证 |
| `patch apply --file ops.json [--revision N]` | patch ops 批量编辑（一次撤销步，revision 不符拒绝） |
| `frame --at <秒> --out x.png` | 渲染时间线单帧（给 agent 看画面） |
| `title add --text --start --duration` | 标题文字轨（导出 drawtext 真渲染，中文字体自动探测） |
| `export --out x.mp4 [--width W --height H] [--fps 60] [--codec h264\|h265] [--crf 20] [--preset veryfast] [--from 秒 --to 秒]` | 真渲染 AAC 音频；width/height 缩放画布等比 pad 不拉伸（只给一边按工程比例补，竖屏 `--width 1080 --height 1920`）、fps 重采样、h265=libx265（缺失中文报错）；`--from/--to` 区域导出只渲染该区间（片段/转场/字幕/标题按区间裁剪，切开的转场缩短至剩余重叠或丢弃）；分块导出同样支持；进度打 stderr（--json 时每行 `{"progress": pct}`）；内建 ffprobe 回验按目标尺寸/帧率/编码/区间时长（verify.ok） |
| `clip compound --ids a,b,c [--name]` / `clip uncompound --id` | 复合片段：选中多片段（可跨轨，含标题/字幕）打包成一个，子时间线存片段内；落轨=含主轨落主轨、否则最早视频轨（纯音频落音频轨）；与外部相连的转场拒绝打包、落轨被未选片段占用拒绝；复合片段可移动/裁切（入出点为子时间线帧窗）/变速/曲线/倒放/加转场/分割/复制，导出时子工程递归渲染中间文件再替换（结果含 compounds_rendered）；嵌套上限 4 层；解组按当前起点/裁切窗/恒定变速仿射映射回原轨道（轨道已删重建），窗外内部片段丢弃、半截裁齐，倒放/曲线复合拒绝解组，复合自身转场/关键帧不保留（报数）；复合不能分离音频/定格/静音粗剪（中文拒绝，先解组） |
| `multicam create --media a,b,c [--offsets 0,1.2] [--name]` | 多机位组（2-4 路视频）：缺省音频波形对齐（ffmpeg 解 PCM→5ms RMS 包络→FFT 互相关，机位1 为基准，返回 offsets_s 与 align_scores），`--offsets` 手动偏移秒（源时间=时间线+偏移）；无音频流中文拒绝并提示手动 |
| `multicam cut --at 5.2 --angle 2 [--id]` / `multicam list` | 切机位点（机位号 1 起，同点后者为准）；list 回偏移/切点/可用时长读数 |
| `multicam apply [--id] [--track V1] [--start 0] [--replace] [--audio-angle 1]` | 按切点生成主轨片段序列（导出按切点取对应机位，源入点=切点+该机位偏移）；目标轨区间被占用拒绝，`--replace` 先删本组旧片段重铺；声音缺省跟画面，`--audio-angle` 指定只有该机位出声 |
| `template list [--dir]` / `template apply --name <名> --out <新工程.json>` / `template save --name <名> [--overwrite]` | 工程模板：内置 6 套自制（talking_vertical 口播竖屏/product_showcase 产品展示/travel_mix 旅行混剪/big_caption 字幕大字报/pip_explain 画中画讲解/intro_outro 片头片尾），骨架=画布/轨道/占位槽/标题字幕占位/转场/调色预设+槽位说明；apply 生成新工程（占位槽落自绘渐变图/占位 WAV 到工程旁 `.canvaspr_templates/`，开箱可导出，拒绝覆盖已存在文件，并切 session 到新工程）；save 把当前工程去媒体路径存为用户模板（媒体片段变占位槽留时机/变换/调色/关键帧，复合片段整体变一槽），用户模板目录缺省 `~/.canvaspr/templates` |
| `sticker list` / `sticker add --name star [--start --duration --track --color #FFD600 --scale 0.3 --x --y --anim pop\|fade\|slide\|none]` | 自绘贴纸库 16 种（arrow/circle/star/heart/check/exclaim/question/underline/bubble/plus/cross/bolt/sparkle/play/frame/banner，程序化 SDF 绘制透明 PNG，颜色可调），落工程旁 `.canvaspr_stickers/` 入媒体池上视频轨（缺省找空闲轨/新建置顶轨，缺省居中），入场动画落关键帧组合 |
| `effect list` / `effect apply --id <片段> --name shake\|flash\|vignette\|blur_in\|zoom_punch\|none [--amount 0~1] [--duration 秒]` | 片段特效预设：抖动/缩放冲击落 x/y/scale 关键帧，闪白/暗角/模糊入场落 effect 字段由导出滤镜渲染（片段自身坐标系）；none 清除 effect 字段（已落关键帧保留） |
| `title presets` / `title preset --name poster [--id <现有标题> \| --text <文字> --start --duration] [--anim fade\|rise\|zoom\|typewriter\|reveal\|none]` | 花字预设 10 套（outline 描边/shadow 阴影/bar 底条/poster 大字报/typewriter 打字机/reveal 逐字浮现/neon 霓虹/minimal 极简/badge 角标/subtitle 字幕风）：样式落 clip.style（描边/阴影/底条），入场动画导出 drawtext 表达式/多条 drawtext 真渲染（打字机逐前缀、逐字浮现逐字定位淡入上浮，仅单行，多行退化 fade）；字号按画布高比例 |
| `subtitle speaker-colors [--palette #FFFFFF,#FFD166,...]` | 智能字幕跟随说话人（简单版）：ASR 字幕按溯源分组着色（优先 clip.speaker 组号，否则 asr_src_clip/asr_src_media 分组），色板轮转，导出 ASS 按色分 Style；无 ASR 溯源字幕不动 |
| `undo/redo` | 工程内撤销栈：片段级去重快照（小工程 100 步、10000 片段工程 50 步，内存有界）；大工程落盘为 delta 条目、重开保 50 步，旧工程全量快照照常可开 |
| `session show/set` | 默认工程会话 |

## 人机同改纪律

agent 剪完留下的工程，人打开 GUI 能接着改；人改过的，agent 接着改。
同一工程 JSON、同一 revision 乐观锁、同一撤销栈。改动范围最小化：
改一句字幕用 `subtitle edit` 只动那一句，不要删轨重建、不要全量重写；
批量改走 `patch apply --revision`。保存冲突（revision 不符）时重新读
工程再改，不许强行覆盖。每次改动看回执（changed/未动数/revision）
再向用户报告。

## 输出约定

- `--json`：成功含 `ok:true` 与关键字段；失败含 `ok:false,code,error` 且退出码非零。`--json` 可放子命令之前或之后。
- 退出码：0 成功 / 1 一般错误 / 2 参数用法 / 3 revision 冲突（重读再改）/ 4 文件或权限 / 5 网络或超时 / 130 中断。
- 导出 JSON 含 `bytes/sha256/duration/duration_f/width/height/verify{ok,expected/actual}/filter_complex`（截断版）。
- 工程保存冲突（revision 不符）时退出码非零、error 明示，须重新打开工程。

## 典型工作流（E2E 已验，见 `e2e/run_e2e.sh`）

建工程 → 加两段视频（修剪+变速+调色）→ 溶解转场 → V2 图片半透明叠加 → 分割 →
A1 背景音 → 中文标题 → 导出 → ffprobe 核时长/分辨率/音视频流 → 抽帧核标题非黑。

## 坑

- 磁吸默认开：旧工程打开几何不变，但之后主轨移动/删除/裁切会自动贴紧；要自由摆放先 `project set --no-magnetic`。磁吸移动是重排（按落点插入序列），被移动片段的转场若不再相邻会被清理；add/duplicate 放置不触发磁吸（重叠仍拒绝）。
- 曲线变速片段不能倒放、不能 autocut（先清曲线）；分割/分块/区域导出按积分映射切分，速度形状在接缝连续。音频为分段 atempo（段长 ≤0.5s），段内音高阶梯近似、段界与画面精确同步。
- 蒙版/色键坐标是片段自身归一坐标（transform 之前），PiP 移动时蒙版随片段走；底轨带蒙版/色键时导出走 overlay 合成（透明区透黑/下层），不走 concat。

- 溶解转场会把 B 片段左移与 A 重叠（波纹后续片段），工程总时长相应缩短——这是真 xfade 语义；`transition remove` 精确逆转该左移。
- 倒放（reverse/areverse）需整段帧缓冲：片段超 30 秒 set 与导出都中文拒绝，先分割再倒放；分块导出边界自动避开倒放片段。
- 定格图落在源媒体旁 `.canvaspr_freeze/`，分离音频不自动加轨（无空闲 A 轨先 `track add --kind audio`）。
- `media cut` 的 copy 模式按关键帧对齐，实际时长可能大于请求区间（LosslessCut 同理）；要精确帧切请走时间线导出。
- 预览（GUI canvas 合成）与导出（ffmpeg）有差异：预览是近似（CSS filter + 顶轨合成），导出为准。详见交付报告。
- ASR 本地识别：音频不上传；首次用先 `asr status` 探、缺模型 `asr download-model` 一键下（国内网络下不动设 `CANVASPR_ASR_DOWNLOAD_BASE` 镜像，手动路径用 `CANVASPR_ASR_BIN`/`CANVASPR_ASR_MODEL`）。base 模型中文可能出繁体，默认 small-q5_1 出简体。倒放/曲线变速片段不能直接识别落轨，先取消。`asr cut` 编号按当前字幕轨顺序，删前先 `subtitle list` 核对。
- 复合片段导出走中间文件路线：子工程按父画布/帧率递归渲染（crf16）后替换为普通片段，同内容多份按哈希只渲染一次；复合内标题/字幕在子工程里烧录，改画布比例不缩放复合内部字号。解组不保留复合自身的转场/关键帧/变换/调色。
- 多机位自动对齐只分析每路前 180 秒音频、偏移搜索 ±60 秒；align_scores 低（<0.3）说明同拍证据弱，改用 `--offsets` 手动。机位号全程 1 起。
- 模板占位媒体是自绘渐变图/低音量正弦 WAV，只是占位：换素材时删占位片段、在同位置加自己的片段（槽位时机见 `template list` 与工程 `template.slots`）。贴纸 PNG 按名+颜色缓存，改色生成新文件。
- 智能媒体（smart）：素材不上传；首次用先 `smart status` 探、缺啥 `smart download --what <项>` 一键下（国内网络下不动设 `CANVASPR_SMART_HF_BASE` 镜像，手动路径用 `CANVASPR_SMART_RUNTIME`/`CANVASPR_CUTOUT_MODEL`/`CANVASPR_SEPARATE_MODEL`/`CANVASPR_PIPER_BIN`/`CANVASPR_TTS_VOICE`）。抠像视频 WebM 的 VP9 alpha 在附加块里，ffmpeg 原生 vp9 解码器会忽略（叠加变黑底），剪辑内直接叠加请输出 `.mov`（ProRes 4444 alpha 原生可读、文件大）或引擎侧用 libvpx-vp9 解码。分离长音频 CPU 慢（VM 实测约 3.5 倍实时耗时），先截片段。TTS 多音字/数字读法不保证，读错改写同音字。
- Windows 版 CLI 形态：`DayCut.exe cli` 子命令同体（预案已定），不得用与主程序仅大小写不同的垫片名（Daymake 风暴教训）。


## 百版迭代洞察能力（v1.2.2→v3.2.1，共 100 个）

只读分析，不改工程。`insight list --json` 列全部；
`insight run <name> [--args '{"key": value}'] --json` 跑一个
（带 --project 用该工程，不带用临时空工程）。能力清单：
aspect_ratio_label, audio_clip_inventory, audio_coverage, audio_track_balance, beat_grid_plan, bpm_interval, canvas_report, caption_style_suggest, chapter_list_from_markers, chroma_inventory, chunk_plan, clip_density, clip_order_report, clip_volume_report, color_safe_palette, compound_inventory, contrast_ratio, csv_clip_list, duplicate_clip_detection, duration_label, edl_summary, effect_inventory, empty_clip_report, empty_tracks, export_estimate, export_fps_plan, export_name_suggest, export_resolution_plan, fade_inventory, filter_inventory, format_timecode, frames_to_timecode, gap_list_all, glass_budget_report, history_report, insight_catalog, keyframe_channels, keyframe_count_report, longest_clip, loudness_caption_hint, loudness_target_hint, marker_gaps, marker_inventory, mask_inventory, media_aspect_report, media_audio_inventory, media_codec_inventory, media_duplicate_names, media_kind_counts, media_largest, media_resolution_inventory, media_total_duration, media_unused, media_usage_counts, multicam_inventory, muted_tracks, naming_report, orphan_media_refs, out_of_bounds_report, overlap_report, parse_timecode, project_size_estimate, project_summary_card, proxy_plan, readable_font_size, reduced_motion_hint, revision_report, ripple_shift_plan, safe_margins, seconds_to_frames_at, shortcut_inventory, shortest_clip, silent_gap_report, snap_candidates, speed_report, split_points_suggest, subtitle_coverage_ratio, subtitle_cps_histogram, subtitle_gaps, subtitle_longest_line, subtitle_overlap_report, subtitle_reading_time, subtitle_shift_plan, subtitle_speaker_counts, subtitle_word_count, text_clip_inventory, thumbnail_plan, timeline_busy_ratio, title_inventory, touch_target_check, track_coverage, track_end_times, track_gaps, track_kind_counts, track_volume_report, transform_inventory, transition_inventory, transition_total_duration, validation_warnings, volume_keyframe_inventory。

## 百新创新（v3.2.1）

100 个自研新功能/新玩法，十大主题（AI剪辑/时间线交互/字幕/声音/流光玻璃/导出/人机协作/效率/叙事/无障碍分享），全部只读生成计划/配方/清单，不改工程：

- `daycut innovate list --json` 列全部 100 条（名字/玩法/为什么新）
- `daycut innovate run <id> [--args '{"seed":53}'] --json` 按当前工程跑一条，输出 metrics+plan
- 落地：人/agent 按 plan 用 patch 落工程，留 revision；受限条目（手语/二维码/画面描述等需外部模型或真人）结果带 `restricted` 明示，不假装完成
- GUI 顶栏「百新」按钮同等入口；服务端 `/api/innovations`、`/api/innovate?name=<id>`
