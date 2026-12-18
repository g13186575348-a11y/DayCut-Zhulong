# DayCut·烛龙 第三方组件与许可证

## FFmpeg 9.1 (essentials build, gyan.dev)
- 随包文件：`bin/ffmpeg.exe`、`bin/ffprobe.exe`（同源同版本成对分发，未修改）
- 许可证：GPL v3，全文见 `ffmpeg-LICENSE.txt`；构建说明见 `ffmpeg-README.txt`
- 来源：https://www.gyan.dev/ffmpeg/builds/ （ffmpeg-release-essentials.zip，
  实际版本 ffmpeg-9.1-essentials_build，下载包 sha256
  b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd，
  与 gyan.dev 官方 .sha256 一致，2026-12-14 核对）
- 对应源码获取方式：FFmpeg 源码 https://ffmpeg.org/download.html 与
  https://git.ffmpeg.org/ffmpeg.git （9.1 标签）；gyan.dev 构建脚本与配置
  见其 README（ffmpeg-README.txt 内含 configure 选项）。
  本软件仅以独立进程方式调用 ffmpeg/ffprobe，不链接其库。

## CPython 3.12.8 (embeddable distribution, python.org)
- 随包目录：`python/`（未修改）
- 许可证：PSF License，全文见 `python-LICENSE.txt`
- 来源：https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip
  （sha256 8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb）

## go-webview2 (WebView2 绑定)
- 许可证：MIT（https://github.com/jchv/go-webview2）
- Microsoft Edge WebView2 Runtime 为系统组件，不随包分发；
  缺失时 DayCut 自动回退默认浏览器打开界面。
