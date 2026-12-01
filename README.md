# 耳听八方 · Sky Audio

![耳听八方 · Sky Audio](assets/hero.svg)

Minecraft Java 26.3 客户端模组。Windows 桥接器将游戏音效作为空间音频对象播放，支持有方向的雷声、随遮蔽变化的雨声和混响。

从 [GitHub Releases](https://github.com/AileVolante/minecraft-skyaudio/releases) 下载 Windows ZIP，按[安装说明](sky-audio-mod/安装说明.txt)安装。需要 Fabric Loader 0.20.1、Python 3.11、FFmpeg 和可用的 Windows 空间音频输出。

## 从源码构建

在 JDK 25 环境进入 sky-audio-mod，运行 gradlew.bat build。随后在仓库根目录运行 py sky-audio-mod/package_windows.py，并将生成的模组 JAR 路径作为参数传入。

许可证为 LGPL-3.0-only。本项目与 Mojang、Microsoft 和 Dolby 无隶属关系。
