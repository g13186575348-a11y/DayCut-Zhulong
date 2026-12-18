#!/bin/bash
# DayCut·烛龙 Windows 打包：Go+WebView2 壳 + 同引擎 Python 服务 +
# embeddable CPython + ffmpeg/ffprobe 成对随包 + whisper.cpp 识别程序
# 子集（官方预编译 b5907，MIT）+ VC++ 运行库 app-local 随包 +
# GPLv3/PSF/MIT 许可证归档。
# 产物 build/DayCut_win-v1.2.1_20261215.zip（解压即用，免安装，
# 与网页版同版本号/日期）。
# 纪律：先预检后动手（失败早停、不删旧产物）；暂存目录组装、校验
# 全过才发布；同名产物已存在默认拒绝覆盖（旧版留作回退），确需
# 重打设 DAYCUT_FORCE=1。随包第三方 zip/许可证全部 sha256 钉死校验；
# 时间戳/排序/权限归一化，同源码同缓存重打 zip 字节一致。
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION=3.2.1
BUILD_DATE=20261215
SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-1797292800} # 2026-12-15 00:00 UTC（zip 内日期即 2026-12-15）
export SOURCE_DATE_EPOCH TZ=UTC LC_ALL=C
export PATH="$HOME/gotmp/go/bin:$PATH" CGO_ENABLED=0 GOPROXY=off GOTOOLCHAIN=local
FINAL=build/DayCut-win-v$VERSION
ZIP=DayCut_win-v$VERSION\_$BUILD_DATE.zip
OUT=build/.staging-win-v$VERSION-$$
LOCK=build/.build.lock
fail() { echo "构建失败：$*" >&2; exit 1; }
cleanup() {
  rm -rf "$OUT" desktop/vendor-dl/ffx desktop/vendor-dl/whisperx desktop/vendor-dl/piperx
  rmdir "$LOCK" 2>/dev/null || true
}
trap cleanup EXIT

# 0) 预检（动任何产物之前）：版本一致、防覆盖、工具与源文件/缓存齐全
SHELL_VERSION=$(sed -n 's/^[[:space:]]*version[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' desktop/main.go | head -n 1)
SHELL_DATE=$(sed -n 's/^[[:space:]]*buildDate[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' desktop/main.go | head -n 1)
[ "$SHELL_VERSION" = "$VERSION" ] || fail "版本漂移：desktop/main.go=$SHELL_VERSION 本脚本=$VERSION，先统一再构建"
[ "$SHELL_DATE" = "$BUILD_DATE" ] || fail "日期漂移：desktop/main.go=$SHELL_DATE 本脚本=$BUILD_DATE"
if { [ -e "$FINAL" ] || [ -e "build/$ZIP" ]; } && [ "${DAYCUT_FORCE:-}" != 1 ]; then
  fail "产物已存在（$FINAL 或 build/$ZIP），拒绝覆盖旧版回退件；确需重打设 DAYCUT_FORCE=1"
fi
for tool in go zip unzip sha256sum find sort xargs sed grep touch; do
  command -v "$tool" >/dev/null || fail "缺构建工具：$tool"
done
MISSING=""
for f in desktop/main.go desktop/go.mod app/engine.py app/server.py \
         app/ai.py app/asr.py app/smart.py app/static/index.html \
         agent-cli/canvaspr.py agent-cli/canvaspr agent-cli/daycut \
         agent-cli/SKILL.md THIRD_PARTY_NOTICES.md \
         desktop/licenses/THIRD_PARTY.md desktop/licenses/ffmpeg-LICENSE.txt \
         desktop/licenses/ffmpeg-README.txt desktop/licenses/python-LICENSE.txt \
         desktop/vendor-dl/python-embed.zip desktop/vendor-dl/ffmpeg-essentials.zip \
         "docs/开源skill调研_2026-12-14.md"; do
  [ -s "$f" ] || MISSING="$MISSING $f"
done
[ -d skills ] || MISSING="$MISSING skills/"
[ -z "$MISSING" ] || fail "源文件/缓存缺失或为空：$MISSING"
# 随包二进制输入钉死校验（与 licenses/THIRD_PARTY.md 记录同值，
# 2026-12-14 对官方来源核对；校验不过不解压、直接停）
echo "8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb  desktop/vendor-dl/python-embed.zip" | sha256sum -c - >/dev/null \
  || fail "python-embed.zip sha256 不符（CPython 3.12.8 embeddable）"
echo "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd  desktop/vendor-dl/ffmpeg-essentials.zip" | sha256sum -c - >/dev/null \
  || fail "ffmpeg-essentials.zip sha256 不符（gyan.dev 9.1 essentials）"
mkdir "$LOCK" 2>/dev/null || fail "另一构建正在跑（锁 $LOCK）；确认无构建后手动 rmdir 该目录"

mkdir -p "$OUT/app/static" "$OUT/agent-cli" "$OUT/bin" "$OUT/bin/piper" "$OUT/licenses"

# 1) Go 壳（单实例 + cli 子命令同体，无同名垫片）
(cd desktop && GOOS=windows GOARCH=amd64 go build -trimpath -buildvcs=false \
  -ldflags "-s -w -H windowsgui -buildid=" -o "../$OUT/DayCut.exe" .)

# 2) 同一份引擎/服务/界面（禁止两套逻辑漂移）
cp app/engine.py app/server.py app/ai.py app/asr.py app/smart.py "$OUT/app/"
cp app/static/index.html "$OUT/app/static/"
cp agent-cli/canvaspr.py agent-cli/canvaspr agent-cli/daycut \
   agent-cli/SKILL.md "$OUT/agent-cli/"

# 3) embeddable CPython（python.org 官方，未修改）
unzip -qo desktop/vendor-dl/python-embed.zip -d "$OUT/python"

# 4) ffmpeg/ffprobe 成对（gyan.dev 9.1 essentials，GPLv3，未修改）
unzip -qo desktop/vendor-dl/ffmpeg-essentials.zip \
  "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe" \
  "ffmpeg-9.1-essentials_build/bin/ffprobe.exe" -d desktop/vendor-dl/ffx
cp desktop/vendor-dl/ffx/ffmpeg-9.1-essentials_build/bin/ffmpeg.exe \
   desktop/vendor-dl/ffx/ffmpeg-9.1-essentials_build/bin/ffprobe.exe "$OUT/bin/"
rm -rf desktop/vendor-dl/ffx

# 5) whisper.cpp 本地语音识别程序子集（官方预编译 b5907 / v1.9.6，MIT）
#    只取 whisper-cli 真正需要的整组：whisper-cli.exe + whisper.dll +
#    ggml.dll + ggml-base.dll + ggml-cpu-*.dll（按 CPU 指令集运行时挑选）。
#    zip 缓存在 desktop/vendor-dl/，缺失时从官方 release 下载并校验 sha256
#    （与 app/asr.py BINARY_CATALOG 同值，校验不过直接停构建）。
WHISPER_ZIP=desktop/vendor-dl/whisper-bin-x64.zip
WHISPER_SHA256=ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b
WHISPER_URL=https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip
if [ ! -f "$WHISPER_ZIP" ]; then
  echo "下载 whisper.cpp 官方预编译包 b5907 ..."
  curl -fL --retry 3 -o "$WHISPER_ZIP.tmp" "$WHISPER_URL"
  mv "$WHISPER_ZIP.tmp" "$WHISPER_ZIP"
fi
echo "$WHISPER_SHA256  $WHISPER_ZIP" | sha256sum -c -
rm -rf desktop/vendor-dl/whisperx
unzip -qo "$WHISPER_ZIP" \
  "Release/whisper-cli.exe" "Release/whisper.dll" \
  "Release/ggml.dll" "Release/ggml-base.dll" "Release/ggml-cpu-*.dll" \
  -d desktop/vendor-dl/whisperx
cp desktop/vendor-dl/whisperx/Release/whisper-cli.exe \
   desktop/vendor-dl/whisperx/Release/whisper.dll \
   desktop/vendor-dl/whisperx/Release/ggml.dll \
   desktop/vendor-dl/whisperx/Release/ggml-base.dll \
   desktop/vendor-dl/whisperx/Release/ggml-cpu-*.dll "$OUT/bin/"
rm -rf desktop/vendor-dl/whisperx
# MIT 许可证（官方仓库 b5907 的 LICENSE 原文，sha256 94f29bbed6a22c35…
# 2026-12-14 核对；缓存缺失时从官方仓库下载）
WHISPER_LICENSE=desktop/vendor-dl/whisper-LICENSE.txt
if [ ! -f "$WHISPER_LICENSE" ]; then
  curl -fL --retry 3 -o "$WHISPER_LICENSE.tmp" \
    https://raw.githubusercontent.com/ggml-org/whisper.cpp/b5907/LICENSE
  mv "$WHISPER_LICENSE.tmp" "$WHISPER_LICENSE"
fi
echo "94f29bbed6a22c35b992c5c6ebf0e7c92f13b836b90f36f461c9cf2f0f1d010d  $WHISPER_LICENSE" | sha256sum -c - >/dev/null \
  || fail "whisper-LICENSE.txt sha256 不符（官方 b5907 LICENSE 原文）"
cp "$WHISPER_LICENSE" "$OUT/licenses/whisper-LICENSE.txt"

# 5b) Piper TTS 配音程序随包（rhasspy/piper 2023.11.14-2 官方
#     piper_windows_amd64.zip，未修改；本体 MIT，内含 espeak-ng
#     GPLv3 与 onnxruntime MIT）。zip 缓存在 desktop/vendor-dl/，
#     缺失时从官方 release 下载并校验 sha256（与 app/smart.py
#     PIPER_CATALOG 同值，校验不过直接停构建）。解到 bin/piper/
#     （含 espeak-ng-data）；server 启动时桥接 CANVASPR_PIPER_BIN
#     指向随包 piper.exe。中文语音模型不随包，界面一键下载。
PIPER_ZIP=desktop/vendor-dl/piper_windows_amd64.zip
PIPER_SHA256=f3c58906402b24f3a96d92145f58acba6d86c9b5db896d207f78dc80811efcea
PIPER_URL=https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_windows_amd64.zip
if [ ! -f "$PIPER_ZIP" ]; then
  echo "下载 Piper 官方包 2023.11.14-2 ..."
  curl -fL --retry 3 -o "$PIPER_ZIP.tmp" "$PIPER_URL"
  mv "$PIPER_ZIP.tmp" "$PIPER_ZIP"
fi
echo "$PIPER_SHA256  $PIPER_ZIP" | sha256sum -c -
rm -rf desktop/vendor-dl/piperx
mkdir -p desktop/vendor-dl/piperx
unzip -qo "$PIPER_ZIP" -d desktop/vendor-dl/piperx
if [ -f desktop/vendor-dl/piperx/piper/piper.exe ]; then
  cp -r desktop/vendor-dl/piperx/piper/. "$OUT/bin/piper/"
else
  cp -r desktop/vendor-dl/piperx/. "$OUT/bin/piper/"
fi
rm -rf desktop/vendor-dl/piperx
test -f "$OUT/bin/piper/piper.exe"
# 许可证全文：Piper MIT（官方仓库 2023.11.14-2 的 LICENSE.md，
# sha256 4cd71dece7037f1d6d93cce7570c57ab75ea9ac566fd4990be2f3ab08d15b47f）与
# espeak-ng GPLv3（官方仓库 COPYING）；缓存缺失时下载原文。
PIPER_LICENSE=desktop/vendor-dl/piper-LICENSE.txt
if [ ! -f "$PIPER_LICENSE" ]; then
  curl -fL --retry 3 -o "$PIPER_LICENSE.tmp" \
    https://raw.githubusercontent.com/rhasspy/piper/2023.11.14-2/LICENSE.md
  mv "$PIPER_LICENSE.tmp" "$PIPER_LICENSE"
fi
echo "4cd71dece7037f1d6d93cce7570c57ab75ea9ac566fd4990be2f3ab08d15b47f  $PIPER_LICENSE" | sha256sum -c - >/dev/null \
  || fail "piper-LICENSE.txt sha256 不符（官方 2023.11.14-2 LICENSE.md 原文）"
cp "$PIPER_LICENSE" "$OUT/licenses/piper-LICENSE.txt"
ESPEAK_LICENSE=desktop/vendor-dl/espeak-ng-COPYING.txt
if [ ! -f "$ESPEAK_LICENSE" ]; then
  curl -fL --retry 3 -o "$ESPEAK_LICENSE.tmp" \
    https://raw.githubusercontent.com/espeak-ng/espeak-ng/master/COPYING
  mv "$ESPEAK_LICENSE.tmp" "$ESPEAK_LICENSE"
fi
echo "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903  $ESPEAK_LICENSE" | sha256sum -c - >/dev/null \
  || fail "espeak-ng-COPYING.txt sha256 不符（GPLv3 全文）"
cp "$ESPEAK_LICENSE" "$OUT/licenses/espeak-ng-COPYING.txt"

# 6) VC++ 运行库 app-local 随包（whisper/ggml 导入 MSVCP140/VCOMP140/
#    VCRUNTIME140(+_1)，PE 导入表实测）。DLL 缓存在
#    desktop/vendor-dl/vcruntime/：2026-12-14 从微软官方
#    VC_redist.x64.exe（https://aka.ms/vs/17/release/vc_redist.x64.exe，
#    sha256 cc0ff0eb1dc3f5188ae6300faef32bf5beeba4bdd6e8e445a9184072096b713b，
#    原包同目录缓存）提取的 amd64 运行库 14.44.35211.0，按微软
#    app-local 部署方式随包分发。缓存缺失时不从不明来源下 DLL：
#    构建继续，README 写明装 VC++ Redistributable，界面 detect
#    binary_broken 会中文提示。
VC_DLLS="msvcp140.dll msvcp140_1.dll msvcp140_2.dll msvcp140_atomic_wait.dll msvcp140_codecvt_ids.dll vcomp140.dll vcruntime140.dll vcruntime140_1.dll"
VC_MISSING=""
for dll in $VC_DLLS; do
  if [ -f "desktop/vendor-dl/vcruntime/$dll" ]; then
    cp "desktop/vendor-dl/vcruntime/$dll" "$OUT/bin/"
    # 同时放 python/：智能推理运行时（onnxruntime）下载到数据目录后
    # 由随包 Python 加载，VC++ 依赖须与 python.exe 同目录才稳
    cp "desktop/vendor-dl/vcruntime/$dll" "$OUT/python/"
  else
    VC_MISSING="$VC_MISSING $dll"
  fi
done
if [ -f desktop/vendor-dl/VC_redist.x64.exe ]; then
  echo "cc0ff0eb1dc3f5188ae6300faef32bf5beeba4bdd6e8e445a9184072096b713b  desktop/vendor-dl/VC_redist.x64.exe" | sha256sum -c - >/dev/null \
    || fail "VC_redist.x64.exe 缓存 sha256 不符（微软官方原包）"
fi
VC_STATUS=bundled
if [ -n "$VC_MISSING" ]; then
  # 全缺可降级（用户装官方 Redistributable）；半套最危险——看似随包
  # 实则加载失败，直接停构建逼补齐或整组移除。
  VC_PRESENT=0
  for dll in $VC_DLLS; do [ -f "$OUT/bin/$dll" ] && VC_PRESENT=$((VC_PRESENT + 1)); done
  [ "$VC_PRESENT" -eq 0 ] || fail "VC++ 运行库只随包了 $VC_PRESENT/8 个（缺$VC_MISSING），半套不发布"
  VC_STATUS=missing-install-redistributable
  echo "警告：VC++ 运行库缓存缺失（$VC_MISSING），未随包附带；用户机需装 Microsoft VC++ Redistributable x64 才能用语音识别与智能推理。" >&2
fi

# 7) 许可证归档（+ whisper/VC++/智能组件第三方说明追加）
cp desktop/licenses/* "$OUT/licenses/"
cat >> "$OUT/licenses/THIRD_PARTY.md" <<'EOF'

## whisper.cpp b5907 (v1.9.6, ggml-org 官方预编译)
- 随包文件：`bin/whisper-cli.exe`、`bin/whisper.dll`、`bin/ggml.dll`、
  `bin/ggml-base.dll`、`bin/ggml-cpu-*.dll`（官方包子集，未修改）
- 许可证：MIT，全文见 `whisper-LICENSE.txt`
- 来源：https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip
  （sha256 ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b，
  构建时校验）。识别模型不随包分发，首次使用在界面一键下载到数据目录。
  本软件仅以独立进程方式调用 whisper-cli，不链接其库。

## Microsoft Visual C++ Runtime 14.44.35211.0 (x64)
- 随包文件：`bin/msvcp140*.dll`、`bin/vcomp140.dll`、`bin/vcruntime140*.dll`
  （app-local 部署，未修改）
- 来源：微软官方 VC++ Redistributable 安装包
  https://aka.ms/vs/17/release/vc_redist.x64.exe 提取（构建缓存核对）。
  若随包 DLL 缺失，安装 Microsoft VC++ Redistributable x64 亦可。
  同批 DLL 另复制一份到 `python/` 目录，供数据目录里下载的
  onnxruntime 推理运行时加载依赖。

## Piper TTS 2023.11.14-2 (rhasspy/piper 官方预编译)
- 随包文件：`bin/piper/` 整目录（piper.exe + espeak-ng-data 等，
  官方 piper_windows_amd64.zip 未修改解压）
- 许可证：Piper 本体 MIT，全文见 `piper-LICENSE.txt`
- 来源：https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_windows_amd64.zip
  （sha256 f3c58906402b24f3a96d92145f58acba6d86c9b5db896d207f78dc80811efcea，
  构建时校验）。中文语音模型 zh_CN-huayan-medium 不随包，首次使用
  在界面一键下载到数据目录。本软件仅以独立进程方式调用 piper。

## espeak-ng (随 Piper 包内含)
- 随包文件：`bin/piper/` 内的 espeak-ng 库与 espeak-ng-data
- 许可证：GPLv3，全文见 `espeak-ng-COPYING.txt`
- 源码获取：https://github.com/espeak-ng/espeak-ng（与随包二进制
  对应版本见 Piper 2023.11.14-2 发布说明）。本软件仅经 piper
  独立进程间接使用，不链接其库。

## MODNet 人像抠像模型 (Xenova/modnet，按需下载不随包)
- 权重约 25MB，首次抠像在界面一键下载到数据目录 smart/models。
- 许可证：Apache-2.0。来源：https://huggingface.co/Xenova/modnet

## onnxruntime 1.32.0 + numpy 2.5.5 (推理运行时，按需下载不随包)
- 官方 wheel 约 41MB，下载到数据目录 smart/runtime。
- 许可证：onnxruntime MIT、numpy BSD-3-Clause。来源：PyPI 官方 wheel。

## MDX-Net 人声分离权重 (UVR-MDX-NET-Voc_FT.onnx，按需下载不随包)
- 权重约 64MB，首次分离在界面一键下载到数据目录。
- 许可：UVR 社区公开分发、无明确许可证文件；商用分发前须复核，
  故不随包分发。
EOF

printf 'DayCut·烛龙 v%s (%s)\n' "$VERSION" "$BUILD_DATE" > "$OUT/version.txt"

cat > "$OUT/README.txt" <<EOF
DayCut·烛龙 v$VERSION ($BUILD_DATE)（Windows x64，免安装）
1) 双击 DayCut.exe 打开剪辑界面（单实例，重复双击不会开第二个）。
   需要 Microsoft Edge WebView2 Runtime（Win11 自带）；缺失时自动用
   默认浏览器打开界面，功能不变。
2) 数据目录 %LOCALAPPDATA%\DayCut（草稿/导出/上传/日志都在这；
   工程在 drafts\ 下多草稿自动保存，旧版 project.json 首次打开只
   复制迁移为草稿、原文件保留不动）。
3) agent CLI：DayCut.exe cli --help（--json 结构化输出，与网页版同命令面）。
4) 本地 AI：装有 Ollama 时启动自动探测自动选模型；没装界面里有引导，
   也可填云端密钥备用。
5) 本地语音识别字幕：识别程序 whisper-cli 已随包放在 bin\，首次在
   字幕页点「一键下载模型」（默认约 181MB，断点续传+校验，存数据
   目录 asr\models），之后识别全程本机、不上传。VC++ 运行库已随包
   附带；若界面仍提示识别程序无法运行，装 Microsoft VC++
   Redistributable x64（微软官方）后重试。
6) v0.6 新功能：复合片段（多选打包、双击进子时间线编辑、右键解组）、
   多机位（2-4 路自动波形对齐/手动偏移、切点、应用到主轨）、模板画廊
   （6 套内置点选生成新草稿，可存当前工程为模板）、贴纸 16 种/特效
   5 种/花字 10 套、说话人字幕着色。
7) 智能媒体三件（AI 页）：抠像 MODNet / 人声分离 MDX-Net / TTS 配音
   Piper，全程本机 CPU、不上传。配音程序 Piper 已随包放在 bin\piper\；
   推理运行时与模型/语音首次一键下载到数据目录（断点续传+校验，
   合计约 190MB，不进安装包）。
8) 第三方组件与许可证见 licenses\ 与 THIRD_PARTY_NOTICES.md
   （FFmpeg GPLv3、CPython PSF、whisper.cpp MIT、Piper MIT、
   espeak-ng GPLv3、VC++ 运行库；MODNet/onnxruntime/MDX 为按需
   下载，说明同在 licenses\THIRD_PARTY.md）。
9) 校验与回退：zip 对 DayCut_win-v$VERSION\_$BUILD_DATE.zip.sha256
   核哈希；包内 MANIFEST.sha256 为逐文件清单。升级时把新版解到
   新文件夹、不要覆盖旧版文件夹；出问题直接运行旧文件夹的
   DayCut.exe 即回退（数据在 %LOCALAPPDATA%\DayCut，与程序目录
   分开，草稿不受影响；旧版 project.json 只复制迁移、原文件保留）。
卸载：删掉本文件夹与 %LOCALAPPDATA%\DayCut 即可，无注册表残留。
EOF

# 8) 内置开源技能包堆料（skills/，各包 LICENSE 原文保留）+ 第三方声明
mkdir -p "$OUT/skills" "$OUT/docs"
cp -r skills/. "$OUT/skills/"
find "$OUT/skills" -name __pycache__ -type d -prune -exec rm -rf {} +
cp THIRD_PARTY_NOTICES.md "$OUT/"
cp "docs/开源skill调研_2026-12-14.md" "$OUT/docs/"

# 9) 许可证/来源审计门：许可证全文齐全、技能包各带 LICENSE
#    （remotion-official-notes 为零复制自述笔记，唯一例外）、
#    声明关键词在位、许可未明权重不入包、关键二进制成对在位。
for f in licenses/THIRD_PARTY.md licenses/ffmpeg-LICENSE.txt \
         licenses/ffmpeg-README.txt licenses/python-LICENSE.txt \
         licenses/whisper-LICENSE.txt licenses/piper-LICENSE.txt \
         licenses/espeak-ng-COPYING.txt THIRD_PARTY_NOTICES.md \
         DayCut.exe bin/ffmpeg.exe bin/ffprobe.exe bin/whisper-cli.exe \
         bin/piper/piper.exe python/python.exe app/server.py \
         app/static/index.html agent-cli/canvaspr.py version.txt README.txt; do
  [ -s "$OUT/$f" ] || fail "包内关键文件缺失/为空：$f"
done
for d in "$OUT"/skills/*/; do
  case "$d" in */remotion-official-notes/) continue ;; esac
  ls "$d"LICENSE* >/dev/null 2>&1 || fail "技能包缺 LICENSE：$d"
done
for kw in FFmpeg CPython whisper Piper espeak-ng MODNet onnxruntime MDX OpenASR BaoCut; do
  grep -q "$kw" "$OUT/licenses/THIRD_PARTY.md" "$OUT/THIRD_PARTY_NOTICES.md" \
    || fail "第三方声明未提及 $kw，审计不过"
done
if find "$OUT" -iname '*.onnx' | grep -q .; then
  fail "包内发现 .onnx 权重（许可未明/按需下载件不得随包）"
fi
grep -q "v$VERSION" "$OUT/version.txt" || fail "version.txt 与构建版本不一致"

# 10) 构建溯源清单（固定日期、无墙钟时间，保证可复现）
cat > "$OUT/BUILD_INFO.txt" <<EOF
DayCut·烛龙 v$VERSION ($BUILD_DATE) Windows x64
package=$ZIP
directory=DayCut-win-v$VERSION
source_date_epoch=$SOURCE_DATE_EPOCH
build_script=desktop/build_windows.sh
shell_version_source=desktop/main.go ($SHELL_VERSION/$SHELL_DATE，已校验一致)
go=$(go version)
cpython_embed_sha256=8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb
ffmpeg_essentials_sha256=b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd
whisper_bin_sha256=$WHISPER_SHA256
piper_zip_sha256=$PIPER_SHA256
vc_runtime=$VC_STATUS
verify=sha256sum -c MANIFEST.sha256
EOF

# 11) 归一化（权限/时间戳）+ 清单生成后立即自校验
find "$OUT" -type d -exec chmod 755 {} +
find "$OUT" -type f -exec chmod 644 {} +
chmod 755 "$OUT/agent-cli/canvaspr" "$OUT/agent-cli/daycut"
find "$OUT" -exec touch -d "@$SOURCE_DATE_EPOCH" {} +
(cd "$OUT" && find . -type f ! -name MANIFEST.sha256 -print0 | sort -z \
  | xargs -0 sha256sum > MANIFEST.sha256 \
  && sha256sum -c MANIFEST.sha256 >/dev/null) \
  || fail "MANIFEST.sha256 自校验失败"
touch -d "@$SOURCE_DATE_EPOCH" "$OUT/MANIFEST.sha256" "$OUT"

# 12) 发布：校验全过才落位；zip 排序入包、-X 去额外字段、测包+哈希复核
if [ -e "$FINAL" ]; then rm -rf "$FINAL"; fi # 仅 DAYCUT_FORCE=1 时能走到
mv "$OUT" "$FINAL"
FILE_COUNT=$(find "$FINAL" -type f | wc -l)
(cd build && rm -f "$ZIP.tmp-$$" \
  && find "DayCut-win-v$VERSION" -print | sort | zip -q -X "$ZIP.tmp-$$" -@ \
  && unzip -tq "$ZIP.tmp-$$" >/dev/null \
  && mv "$ZIP.tmp-$$" "$ZIP" \
  && sha256sum "$ZIP" > "$ZIP.sha256" \
  && sha256sum -c "$ZIP.sha256")
ls -lh "build/$ZIP"
du -sh "$FINAL"
echo "完成：build/$ZIP（$FILE_COUNT 个文件，目录 DayCut-win-v$VERSION）"
