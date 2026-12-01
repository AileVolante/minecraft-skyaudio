package skyaudio;

import net.fabricmc.loader.api.FabricLoader;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;

/**
 * 天空声道配置文件。
 * 位置：.minecraft/config/skyaudio.properties
 *
 * 用最朴素的 properties，零依赖，方便热改。
 */
public final class SkyAudioConfig {

    /**
     * 旧路线（抬 Y hack）总开关。默认 false：这条分支会把白名单音效全部搬到
     * (0, Y+24, 0) 且关掉距离衰减，没装桥接器时听感是错的。想要天空声道请开
     * emitAtmosEvents，走真实空间音频。
     */
    public boolean enabled = false;
    public double skyHeight = 24.0;          // 声源抬到玩家头顶多少格
    public boolean liftRain = true;
    public boolean liftThunder = true;
    public boolean liftMobs = true;
    public boolean forceNonRelative = true; // 强制 isRelative=false，让 Y 参与空间化
    public boolean forceAttenuationNone = true; // 取消距离衰减，避免天空声源太远听不见
    /** 旧 hack 的逐条打印。默认关：发布版不该刷日志。 */
    public boolean debugLog = false;

    // ---- Atmos UDP 事件发射 ----
    /** 总开关：把命中的音效以 UDP 发给 Python Atmos 桥接器 */
    public boolean emitAtmosEvents = false;
    /** 发射目标主机 / 端口 */
    public String emitterHost = "127.0.0.1";
    public int emitterPort = 39731;
    /** 发射时是否静音原 MC 播放（避免双重声音）。true=原声静音，只走 Atmos */
    public boolean muteOriginal = true;
    /** 发射调试日志 */
    public boolean emitterDebugLog = true;
    /** 匹配挖方块/放置/脚步声（block.*），这是定位测试的关键 */
    public boolean liftBlocks = true;

    /**
     * 是否把 relative 音效也送进 Atmos。
     * relative 音效（玩家自己的脚步、物品栏、UI）坐标恒为 (0,0,0)，
     * 没有世界方位；送进 Atmos 会被固定渲染到正前方，听感明显错误。
     * 默认 false：这类音效保留 MC 原声，交给普通混音。
     */
    public boolean emitRelative = false;

    // ---- 桥接器生命周期（由 mod 随游戏自动启停）----
    /** 游戏启动时自动拉起 Python 桥接器，退出时随之关闭 */
    public boolean autoStartBridge = true;
    /** python 解释器路径；留空则用 PATH 里的 python */
    public String bridgePython = "";
    /** atmos_bridge.py 路径；留空则按常见位置自动查找 */
    public String bridgeScript = "";
    /** 启动时使用的房间预设（small / large）；留空用桥接器默认。
     *  不设这个的话，用 Ctrl+F9/F10 或 room.py 切过的房间每次重启都会丢。 */
    public String bridgeRoom = "";

    // ---- 房间声学探针（几何驱动混响）----
    /** 从耳朵位置撒射线估计 T60/截止，每 200ms 发给桥接器（SKYA_ENV 报文）。
     *  关掉就退回桥接器的手动房间预设（Ctrl+F9/F10）。 */
    public boolean roomProbe = true;

    /**
     * 房间探针的采样间隔（tick）。4 = 5 Hz，2 = 10 Hz。
     *
     * 默认 4 不动：48 射线 × 3 反弹 = 144 次 clip/探针，5 Hz 是 720 次/秒，
     * 实测 0.3–0.8 ms/次。提到 10 Hz 会让固定成本翻倍、收敛时间减半
     * （仿真：石室→露天 1.4 s → 0.9 s），但混响侧还有 300 ms 参数缓动兜底，
     * 再快也会被那一级吃掉一半。想试就改成 2，改完重启；觉得卡或抖动改回 4。
     *
     * 允许范围 1–20：1 是每 tick 都探（20 Hz，成本 2880 clip/s，不推荐），
     * 20 是 1 Hz（跟得很慢，只适合调试）。
     */
    public int probeInterval = 4;

    // ---- 逐声源遮挡（射线透射）----
    /**
     * 声音穿墙就变闷、变小：从耳朵到声源打一条直射线，沿途累乘方块透射率。
     * 关掉则一律按"无遮挡"发送（旧行为），便于 A/B 对照。
     */
    public boolean occlusion = true;
    /** 超过这个距离不做遮挡（格）。默认与 emitterMaxDist 一致，再远本就不会被发送。 */
    public double occlusionMaxDist = 20.0;

    /**
     * 发送距离上限（格）：超过它就不再送 Atmos，**并且不静音原声**。
     *
     * 为什么必须有这个闸门：桥接器有自己的距离过滤（`--max-distance`，默认 20），
     * 超限事件直接丢弃；而 mixin 那边是"命中白名单就静音原声"，两边各判各的，
     * 结果 20 格外的音效被 mod 静音、又被桥接器丢掉，**两头都不响**。
     * 实测日志里 `entity.lightning_bolt.thunder` 的距离是 19.9 / 75 / 88 / 124 格，
     * 也就是说大部分雷声当时是彻底没声的；`block.trial_spawner.ambient` 更是
     * 155–379 格，占掉 48% 的 UDP 流量却一条都播不出来。
     *
     * 取值必须与桥接器 `--max-distance` 一致（默认都是 20）。改一边不改另一边，
     * 要么漏声（mod 判得更严），要么白发（mod 判得更宽）。
     */
    public double emitterMaxDist = 20.0;

    /** 额外白名单：标识符包含这些子串的声音也会被抬高 */
    public final List<String> extraMatchers = new ArrayList<>();

    /**
     * 配置路径必须落在游戏目录（.minecraft），不能用相对路径 Path.of("config", ...)：
     * 相对路径按 JVM 工作目录解析，用启动器（PCL/官方启动器）时恰好等于 gameDir，
     * 但 IDE 直接跑、或 --gameDir 指到别处时就会解析到完全不相干的位置，
     * 表现为「改了配置文件不生效」或「每次启动都重新生成一份」。
     */
    private static Path configPath() {
        try {
            return FabricLoader.getInstance().getGameDir()
                .resolve("config").resolve("skyaudio.properties");
        } catch (Throwable t) {
            return Path.of("config", "skyaudio.properties");
        }
    }

    public static SkyAudioConfig load() {
        SkyAudioConfig cfg = new SkyAudioConfig();
        Path path = configPath();
        if (!Files.exists(path)) {
            cfg.save();
            return cfg;
        }
        try {
            for (String raw : Files.readAllLines(path)) {
                String line = raw.trim();
                if (line.isEmpty() || line.startsWith("#")) continue;
                int eq = line.indexOf('=');
                if (eq < 0) continue;
                String key = line.substring(0, eq).trim();
                String val = line.substring(eq + 1).trim();
                switch (key) {
                    case "enabled" -> cfg.enabled = Boolean.parseBoolean(val);
                    case "skyHeight" -> cfg.skyHeight = parseDouble(val, cfg.skyHeight);
                    case "liftRain" -> cfg.liftRain = Boolean.parseBoolean(val);
                    case "liftThunder" -> cfg.liftThunder = Boolean.parseBoolean(val);
                    case "liftMobs" -> cfg.liftMobs = Boolean.parseBoolean(val);
                    case "forceNonRelative" -> cfg.forceNonRelative = Boolean.parseBoolean(val);
                    case "forceAttenuationNone" -> cfg.forceAttenuationNone = Boolean.parseBoolean(val);
                    case "debugLog" -> cfg.debugLog = Boolean.parseBoolean(val);
                    case "emitAtmosEvents" -> cfg.emitAtmosEvents = Boolean.parseBoolean(val);
                    case "emitterHost" -> cfg.emitterHost = val;
                    case "emitterPort" -> cfg.emitterPort = parseInt(val, cfg.emitterPort);
                    case "muteOriginal" -> cfg.muteOriginal = Boolean.parseBoolean(val);
                    case "emitterDebugLog" -> cfg.emitterDebugLog = Boolean.parseBoolean(val);
                    case "liftBlocks" -> cfg.liftBlocks = Boolean.parseBoolean(val);
                    case "emitRelative" -> cfg.emitRelative = Boolean.parseBoolean(val);
                    case "autoStartBridge" -> cfg.autoStartBridge = Boolean.parseBoolean(val);
                    case "bridgePython" -> cfg.bridgePython = val;
                    case "bridgeScript" -> cfg.bridgeScript = val;
                    case "bridgeRoom" -> cfg.bridgeRoom = val;
                    case "roomProbe" -> cfg.roomProbe = Boolean.parseBoolean(val);
                    case "probeInterval" -> cfg.probeInterval =
                        Math.max(1, Math.min(20, parseInt(val, cfg.probeInterval)));
                    case "occlusion" -> cfg.occlusion = Boolean.parseBoolean(val);
                    case "occlusionMaxDist" -> cfg.occlusionMaxDist =
                        parseDouble(val, cfg.occlusionMaxDist);
                    case "emitterMaxDist" -> cfg.emitterMaxDist =
                        parseDouble(val, cfg.emitterMaxDist);
                    case "extraMatcher" -> {
                        if (!val.isEmpty()) cfg.extraMatchers.add(val);
                    }
                    default -> { }
                }
            }
        } catch (IOException e) {
            System.err.println("[SkyAudio] 读取配置失败，使用默认值: " + e.getMessage());
        }
        return cfg;
    }

    private static double parseDouble(String s, double fallback) {
        try { return Double.parseDouble(s); } catch (NumberFormatException e) { return fallback; }
    }

    private static int parseInt(String s, int fallback) {
        try { return Integer.parseInt(s); } catch (NumberFormatException e) { return fallback; }
    }

    public void save() {
        List<String> lines = new ArrayList<>();
        lines.add("# Sky Audio 配置 - 天空声道改造");
        lines.add("# 修改后需重启游戏（或 F3+T 重载资源不生效，必须重启）");
        lines.add("# enabled 是旧路线（把音效抬到头顶 24 格 + 关距离衰减）的总开关，默认关。");
        lines.add("# 想要真实的天空定位请开 emitAtmosEvents（需要配套桥接器与 Atmos 设备）。");
        lines.add("enabled=" + enabled);
        lines.add("# 声源抬到玩家头顶的格数。太大可能失去定位感，建议 16-40");
        lines.add("skyHeight=" + skyHeight);
        lines.add("liftRain=" + liftRain);
        lines.add("liftThunder=" + liftThunder);
        lines.add("liftMobs=" + liftMobs);
        lines.add("forceNonRelative=" + forceNonRelative);
        lines.add("forceAttenuationNone=" + forceAttenuationNone);
        lines.add("debugLog=" + debugLog);
        lines.add("");
        lines.add("# === Atmos 动态对象（需要配套 Python 桥接器）===");
        lines.add("# 命中音效以 UDP 发给本机 Python，由 Atmos 动态对象精确定位播放");
        lines.add("emitAtmosEvents=" + emitAtmosEvents);
        lines.add("emitterHost=" + emitterHost);
        lines.add("emitterPort=" + emitterPort);
        lines.add("# true=原 MC 声音静音，只走 Atmos（避免重音）；false=两者都响");
        lines.add("muteOriginal=" + muteOriginal);
        lines.add("emitterDebugLog=" + emitterDebugLog);
        lines.add("# 挖方块/放置/脚步声也走 Atmos（定位测试关键）");
        lines.add("liftBlocks=" + liftBlocks);
        lines.add("# relative 音效（自己的脚步/UI）坐标恒为 0，送 Atmos 会固定飞到正前方，默认不发");
        lines.add("emitRelative=" + emitRelative);
        lines.add("");
        lines.add("# === 桥接器生命周期 ===");
        lines.add("# 游戏启动时自动拉起 Python 桥接器，退出时随之关闭");
        lines.add("autoStartBridge=" + autoStartBridge);
        lines.add("# python 解释器；留空用 PATH 里的 python");
        lines.add("# bridgePython=C:/Program Files/Python311/python.exe");
        lines.add("bridgePython=" + bridgePython);
        lines.add("# atmos_bridge.py 路径；留空按常见位置自动查找");
        lines.add("bridgeScript=" + bridgeScript);
        lines.add("# 启动房间预设：small=小石屋 / large=大厅洞穴；留空用桥接器默认");
        lines.add("bridgeRoom=" + bridgeRoom);
        lines.add("");
        lines.add("# 房间声学探针：射线估计 T60/截止，随空间自动变（true 时手动房间预设失效）");
        lines.add("roomProbe=" + roomProbe);
        lines.add("# 探针采样间隔（tick）：4=5Hz，2=10Hz（更快但成本翻倍）。改完需重启");
        lines.add("probeInterval=" + probeInterval);
        lines.add("");
        lines.add("# 逐声源遮挡：从耳朵向声源打一条直射线，穿墙的声音变闷变小");
        lines.add("# 关掉可回到旧行为（所有声源都按无遮挡发），用于 A/B 对照");
        lines.add("occlusion=" + occlusion);
        lines.add("# 超过这个距离不算遮挡（格）；更远的声源桥接器会按距离丢弃");
        lines.add("occlusionMaxDist=" + occlusionMaxDist);
        lines.add("# 发送距离上限：超过它不送 Atmos，也不静音原声（交给原版播放）");
        lines.add("# 必须与桥接器 --max-distance 一致，否则会出现「静音了却没人播」的空洞");
        lines.add("emitterMaxDist=" + emitterMaxDist);
        lines.add("");
        lines.add("# 额外匹配：标识符含此子串即抬高，可重复多行");
        lines.add("# extraMatcher=block.note_block");
        for (String m : extraMatchers) lines.add("extraMatcher=" + m);
        try {
            Path path = configPath();
            Files.createDirectories(path.getParent());
            Files.write(path, lines);
        } catch (IOException e) {
            System.err.println("[SkyAudio] 写入配置失败: " + e.getMessage());
        }
    }
}
