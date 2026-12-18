# DayCut·烛龙 Android v3.2.1

安卓本地剪辑 App（包名 `com.gao.daycut`）：WebView 编辑界面 + 原生
MediaExtractor/MediaMuxer 导出。导入视频自动上 V1、预览播放、裁剪起止、
加一条字幕、导出到相册 `Movies/DayCut/`（无损裁剪 MP4 + 同名 SRT）。

边界如实说：APK 不打包 FFmpeg 二进制（避免 GPL 二进制再分发与体积），
多轨合成、转场、特效、字幕烧录、ASR 与智能媒体在桌面版；安卓版是
单轨快剪。导出为关键帧对齐的无损裁剪，起止点可能吸附到关键帧。

构建（jy，Android SDK build-tools 36）：源码同步到
`DayCutAndroid-build（自选目录）` 后跑 `build.ps1`，产物
`DayCut-v3.2.1.apk`。签名 keystore 在构建目录，勿删（升级签名靠它）。
