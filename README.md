<p align="center"><img src="sky-audio-mod/src/main/resources/assets/skyaudio/icon.png" width="112" height="112" alt="Sky Audio 项目图标"></p>

<h1 align="center">耳听八方 · Sky Audio</h1>

<p align="center">
  <img src="assets/badges/minecraft.svg" alt="Minecraft Java 26.3">
  <img src="assets/badges/fabric.svg" alt="Fabric Loader 0.20.1">
  <img src="assets/badges/windows.svg" alt="Windows Spatial Audio">
  <a href="LICENSE"><img src="assets/badges/license.svg" alt="LGPL-3.0-only"></a>
  <a href="https://www.curseforge.com/minecraft/mc-mods/sky-audio"><img src="assets/badges/curseforge.svg" alt="CurseForge · Sky Audio 项目主页"></a>
  <img src="assets/badges/qq.svg" alt="QQ 群 141401568">
</p>

<p align="center">
  <strong><a href="https://github.com/AileVolante/minecraft-skyaudio/releases/tag/v0.1.6-beta">下载 Windows Beta 版</a></strong> · <a href="#安装">安装</a> · <a href="#进游戏试一试">进游戏试一试</a> · <a href="#架构">架构</a> · <a href="#常见问题">常见问题</a> · <a href="#致谢">致谢</a>
</p>

<p align="center">
  <img src="assets/hero.svg" width="100%" alt="耳听八方 · Sky Audio — Minecraft 空间音频模组">
</p>

站在树下，抬手砍掉头顶的一截木头。用带天空音箱的家庭影院玩 Minecraft，**你可以听见木块在头顶碎开**。耳听八方（Sky Audio）会把方块、怪物和天气音效的位置交给 Windows 空间音频，让音箱播出它们在游戏里的方向和高度。

> [!TIP]
> 想交流音箱摆位或分享试听效果？加入玩家 QQ 群 **141401568**。遇到安装问题，也可以在 [GitHub Issues](https://github.com/AileVolante/minecraft-skyaudio/issues) 附上游戏版本、输出设备和相关日志。

## 安装

| 游戏版本 | 加载器 | 桥接器依赖 | 音频输出 |
| --- | --- | --- | --- |
| Minecraft Java 26.3 | Fabric Loader 0.20.1 | Python 3.11、FFmpeg | Windows 空间音频，已在物理 5.1.4 系统验证 |

1. **选好输出设备。** 将电脑通过 HDMI 接到支持 Atmos 的功放，在 Windows 声音设置里为这个输出选择 **Dolby Atmos for home theater**。
2. **安装 Windows 包。** 装好 Python 3.11 和 FFmpeg，关闭游戏。从 [0.1.6 Beta 发布页](https://github.com/AileVolante/minecraft-skyaudio/releases/tag/v0.1.6-beta) 下载 `sky-audio-windows-0.1.6-beta.zip`，把包里的 `mods`、`config`、`sky-audio-native` 合并到启动器为该实例指定的游戏目录。升级前请按[安装说明](sky-audio-mod/安装说明.txt)备份旧文件。
3. **进世界确认。** 用 Fabric 启动游戏，进入单人世界。打开游戏目录下的 `sky-audio-native/bridge_game.log`，看到 `Atmos stream started` 就表示空间音频流已启动。

**AI 辅助安装**　可以把[安装说明](sky-audio-mod/安装说明.txt)发给 AI 助手，请它带你找到当前游戏实例、检查 Python 和 FFmpeg，并从日志确认空间音频已启动。

## 进游戏试一试

| 去哪里试 | 留意什么声音 |
| --- | --- |
| 找一棵树，先砍面前的木块，再砍头顶的 | 两次都是木头碎裂声，第二次的声源移到了上方。 |
| 下雨时，从空地走进屋檐，再往屋内走 | 屋檐遮住头顶后，露天雨声减弱，仍能听到雨打屋顶。 |
| 沿洞口往深处走，一边走一边敲石头 | 同一种敲击声，在露天和洞内会留下不同的回响。 |

## 架构

<p align="center"><img src="assets/architecture.svg" width="840" alt="Fabric 筛选声音并采样房间，经本机 UDP 发送事件。自研 Python 桥接器解码音效，将直达声分配给动态对象、混响尾音分配给静态声道，再经 Windows 空间音频和 HDMI 输出到带天空声道的音响系统。未接管的声音走原版播放。"></p>

模组读取声源相对玩家的位置。桥接器从游戏资源中取出对应的声音，把它作为一个带三维坐标的音频对象交给 Windows。同时，模组探测周围的墙面、屋顶和开口，桥接器据此调整混响。混响尾音由 Sky Audio 自研的 Python 桥接器生成。于是同一块石头在什么方向、身处怎样的洞穴，都能在声音里体现出来。

## 常见问题

**联机时，服务器也要装吗？**

只需装在自己的 Fabric 客户端。音效和空间音频输出都在本机处理。

**普通耳机能试听这个效果吗？**

本版验证的是带实体天空音箱的 5.1.4 家庭影院。耳机上的听感尚未验证。

**启动了游戏，为什么听不到高度变化？**

先检查 Windows 当前选中的 HDMI 输出和空间音效，再看桥接器日志。如果没有启动记录，运行 `py -V` 和 `ffmpeg -version` 检查依赖。安装说明也列出了手动指定 Python 路径的方法。

**这个Beta 版验证到了哪一步？**

已在一台 Windows 机器上完成独立安装、进入世界和 Atmos 输出验证。第二台机器的首次安装、自然落雷的方向听感仍待复核，雷鸣与击中声叠加时也可能出现较高峰值。[Beta 版验证记录](https://github.com/AileVolante/minecraft-skyaudio/releases/tag/v0.1.6-beta)

## 从源码构建

在仓库根目录使用 JDK 25 和 PowerShell，执行以下命令构建模组并打包 Windows ZIP。

```powershell
Push-Location sky-audio-mod
.\gradlew.bat build
Pop-Location
py sky-audio-mod/package_windows.py sky-audio-mod/build/libs/sky-audio-mod-0.1.6-beta.jar
```

使用 [LGPL-3.0-only](LICENSE) 许可。本项目与 Mojang、Microsoft 和 Dolby 均无隶属关系。

## 致谢

感谢 **henkelmax 和 Sound Physics Remastered 的贡献者**。Sky Audio 的房间探针借鉴了他们用射线追踪声音反射、按方块材质估算吸声的思路。玩家从露天走进洞穴时听到的回响变化，就用到了这套方法。[Sound Physics Remastered 项目主页](https://github.com/henkelmax/sound-physics-remastered)
