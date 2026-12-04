package skyaudio;

import net.minecraft.client.Minecraft;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.client.resources.sounds.Sound;
import net.minecraft.client.resources.sounds.SoundInstance;
import net.minecraft.core.BlockPos;
import net.minecraft.resources.Identifier;
import net.minecraft.tags.FluidTags;
import net.minecraft.util.Mth;
import net.minecraft.world.entity.Entity;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.nio.charset.StandardCharsets;

/**
 * 把 MC 音效事件以 UDP 发给本机 Python Atmos 桥接器。
 *
 * 报文格式（UTF-8 文本，管道分隔，单行）：
 *   SKYA|{path}|{dx}|{dy}|{dz}|{volume}|{pitch}|{looping}|{eventId}|{waterDepth}|{relative}|{occlusion}|{uid}
 *
 * 第 13 段 uid 是**末尾追加**的：老版桥接器按前 12 段解析，多出来的字段会被
 * 忽略（parse 用 len(parts) > N 判断），所以新 mod + 老桥接器不会炸，只是
 * 拿不到后续的 SKYA_UPD / SKYA_STOP。反向同理，缺字段按 0 处理。
 *
 * uid 的必要性：eventId 是 Identifier（如 minecraft:block.fire.ambient），
 * 同一时刻可能有三个熔炉在响，光凭 eventId 无法定位是哪一个槽位。
 * 循环音效要在播放过程中持续刷新遮挡（SKYA_UPD）和结束时通知（SKYA_STOP），
 * 必须有一个能对上号的一次性编号。
 *
 * 坐标系：相对玩家、按玩家朝向旋转后的 Atmos 坐标。
 *   x = 右为正, y = 上为正, z = 后为正（正前 = 负 z）
 * 这样 Python 侧可以直接喂给 ISpatialAudioObject::SetPosition，无需再知道玩家朝向。
 *
 * 线程安全：SoundEngine.play 在声音线程调用；DatagramSocket 单实例 + synchronized。
 */
public final class AtmosEventSender {

    private static DatagramSocket socket;
    private static InetAddress target;
    private static int port = 39731;
    private static boolean enabled = false;
    /** 无条件限频日志（logRate）与可开关的坐标调试行各自计时，互不吞掉。 */
    private static long lastLog = 0;
    private static long lastDiagLog = 0;
    private static int errCount = 0;

    private record Loop(long uid, SoundInstance playback) {}
    private static final java.util.IdentityHashMap<SoundInstance, Loop> loops =
        new java.util.IdentityHashMap<>();
    private static long nextUid = 1;

    private static synchronized Loop registerLoop(SoundInstance original, boolean mute) {
        Loop existing = loops.get(original);
        if (existing != null) return existing;
        if (loops.size() >= 512) return null;
        Loop loop = new Loop(nextUid++, mute ? MutedSoundInstance.wrap(original) : original);
        loops.put(original, loop);
        return loop;
    }

    /** 原版 SoundEngine 的表按传给 play 的对象身份索引。 */
    public static synchronized SoundInstance playbackInstance(SoundInstance inst) {
        Loop loop = loops.get(inst);
        return loop == null ? inst : loop.playback();
    }

    private AtmosEventSender() { }

    /** 由 mod 初始化时调用。失败不抛异常，只是禁用发送。 */
    public static void init(String host, int p) {
        try {
            port = p;
            target = InetAddress.getByName(host);
            socket = new DatagramSocket();
            socket.setSendBufferSize(65536);
            enabled = true;
            System.out.println("[SkyAudio] Atmos UDP sender -> " + host + ":" + port);
            startWatchdog();
        } catch (Throwable t) {
            enabled = false;
            System.err.println("[SkyAudio] Atmos UDP sender init failed: " + t.getMessage());
        }
    }

    public static boolean isEnabled() { return enabled; }

    // ---- 桥接器存活探测 ----
    // 为什么必须探测：UDP 是单向的，发送端在 Windows 上收不到"端口无人监听"的
    // 任何反馈。mod 命中白名单就静音原声，一旦 Python 侧挂了（被杀、崩溃、
    // 被另一个进程顶掉），方块破坏、脚步这些白名单内的音效会**全部消失**，
    // 而蝙蝠、玩家攻击这些不在白名单里的反而正常，表现非常像"某一个音效坏了"。
    // 所以每 2s 打一次 PING，5s 内没收到 PONG 就当失联，退回原版音频。
    private static volatile long lastPong = 0;
    private static volatile boolean wasAlive = false;

    private static void startWatchdog() {
        Thread t = new Thread(() -> {
            try (DatagramSocket probe = new DatagramSocket()) {
                probe.setSoTimeout(500);
                byte[] ping = "SKYA_PING".getBytes(StandardCharsets.US_ASCII);
                byte[] buf = new byte[64];
                while (true) {
                    try {
                        probe.send(new DatagramPacket(ping, ping.length, target, port));
                        DatagramPacket pong = new DatagramPacket(buf, buf.length);
                        probe.receive(pong);
                        String s = new String(pong.getData(), 0, pong.getLength(),
                                              StandardCharsets.US_ASCII).trim();
                        if (s.equals("SKYA_PONG")) lastPong = System.currentTimeMillis();
                        else if (s.equals("SKYA_VANILLA")) lastPong = 0;
                    } catch (Throwable ignored) {
                        // 超时/未监听都走这里，正常路径，不打印
                    }
                    try { Thread.sleep(250); } catch (InterruptedException e) { return; }
                }
            } catch (Throwable e) {
                System.err.println("[SkyAudio] 存活探测启动失败: " + e.getMessage());
            }
        }, "skyaudio-watchdog");
        t.setDaemon(true);
        t.start();
    }

    /** 桥接器是否在线（5s 内有 PONG）。失联时调用方必须放行原声，不许静音。 */
    public static boolean bridgeAlive() {
        boolean alive = enabled && (System.currentTimeMillis() - lastPong) < 5000;
        if (alive != wasAlive) {
            wasAlive = alive;
            System.out.println("[SkyAudio] 桥接器" + (alive
                ? "已连接" : "失联 —— 退回原版音频（不再静音原声）"));
        }
        return alive;
    }

    /**
     * 发送一个音效事件。坐标转换在方法内完成（拿不到玩家时退化为世界坐标原始值）。
     * 任何异常都吞掉——绝不能让音频线程崩掉。
     */
    public static SoundInstance send(SoundInstance inst, boolean mute) {
        if (!enabled || socket == null || inst == null) return inst;
        try {
            // 音效逻辑路径：优先 Sound.getPath()，回退 getIdentifier()
            String soundPath = "";
            Sound sound = inst.getSound();
            if (sound != null && sound.getPath() != null) {
                soundPath = sound.getPath().toString();
            }
            if (soundPath.isEmpty()) {
                Identifier id = inst.getIdentifier();
                if (id != null) soundPath = id.toString();
            }
            if (soundPath.isEmpty()) {
                logRate("EMPTY_PATH id="
                    + (inst.getIdentifier() == null ? "null" : inst.getIdentifier().toString()));
                return inst;
            }
            // 世界坐标（26.3 中部分 SoundInstance 的 sound 字段为 null，getter 会 NPE，全部安全化）
            double wx = safeDouble(inst, 0), wy = safeDouble(inst, 1), wz = safeDouble(inst, 2);
            float volume = safeFloat(inst, 0), pitch = safeFloat(inst, 1);
            boolean looping = safeBool(inst);

            // 相对玩家 + 朝向旋转
            double rx = wx, ry = wy, rz = wz;
            double waterDepth = 0.0;
            double occlusion = 1.0;
            LocalPlayer player = Minecraft.getInstance().player;
            if (player != null) {
                double[] rel = toListenerSpace(player, wx, wy, wz);
                rx = rel[0]; ry = rel[1]; rz = rel[2];

                // 水下深度：从眼睛所在方块起向上扫，找到真正的水面，算眼睛离水面的格数。
                // 不能用 getFluidHeight：它算的是相对**实体包围盒**的液面高度，
                // 最多还原到 ~1.8 格，潜到 10 格深和刚沉下去返回值几乎一样，
                // 结果 depth 永远卡在 0.5、低通截止频率只降到 1.5kHz，闷声形同虚设。
                // 向上最多扫 48 格：扫满仍未出水（深海/竖井）按 48 封顶，
                // 桥接器侧 12 格以后已经压到 220Hz 下限，再深没有听感差别。
                waterDepth = waterDepthAt(player);

                // 逐声源遮挡：眼睛 → 声源一条直射线，沿途累乘方块透射率。
                // 墙后的声音不只是变小（gain），还要变闷（桥接器侧按 occ 压截止），
                // 只压音量听感上仍然是"贴着一张纸在响"。
                if (cfgOcclusion()) {
                    try {
                        occlusion = Occlusion.probe(player.getX(), player.getEyeY(), player.getZ(),
                                                    wx, wy, wz, cfgOcclusionMaxDist());
                    } catch (Throwable ignored) { }
                }
            }

            String eventId = "";
            Identifier eid = inst.getIdentifier();
            if (eid != null) eventId = eid.toString();
            // The roof-rain distance curve uses vertical separation in world coordinates.
            if (player != null && eventId.endsWith("weather.rain.above")) ry = wy - player.getEyeY();

            // relative 标记（第 11 段，仅诊断用：正常路径已在 Mixin 里挡掉 relative 音效）
            boolean relative = false;
            try { relative = inst.isRelative(); } catch (Throwable ignored) { }

            // 循环音效才分配 uid：它需要后续的 SKYA_UPD（持续刷新遮挡）和
            // SKYA_STOP（回收槽位）。一次性音效播完即弃，给 uid 只会让映射表膨胀。
            Loop loop = looping ? registerLoop(inst, mute) : null;
            if (looping && loop == null) return inst;
            long uid = looping ? loop.uid() : 0L;

            String line = String.format(java.util.Locale.ROOT,
                "SKYA|%s|%.3f|%.3f|%.3f|%.3f|%.3f|%d|%s|%.2f|%d|%.2f|%d\n",
                soundPath, rx, ry, rz, volume, pitch,
                looping ? 1 : 0, eventId, waterDepth, relative ? 1 : 0, occlusion, uid);

            byte[] buf = line.getBytes(StandardCharsets.UTF_8);
            if (buf.length > 900) buf = java.util.Arrays.copyOf(buf, 900);
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(buf, buf.length, target, port));
            }
            // send 成功之后才打印：出现 SENT 即证明 UDP 真发出去了
            logRate("SENT " + buf.length + "B path=" + soundPath);

            // 跟踪原始实例，刷新时读取它的实时坐标与未静音的音量。
            if (looping && player != null) {
                ActiveLoops.track(uid, inst);
            }

            long now = System.currentTimeMillis();
            if (cfgDebugLog() && now - lastDiagLog > 400) {
                lastDiagLog = now;
                System.out.println("[SkyAudio] UDP " + soundPath
                    + " @(" + String.format(java.util.Locale.ROOT, "%.2f,%.2f,%.2f", rx, ry, rz) + ")"
                    + (occlusion < 0.99
                        ? String.format(java.util.Locale.ROOT, " occ=%.2f", occlusion) : "")
                    + (uid != 0 ? " uid=" + uid : ""));
            }
            if (looping) return loop.playback();
            return mute ? MutedSoundInstance.wrap(inst) : inst;
        } catch (Throwable t) {
            sendStop(inst);
            // UDP 失败不能影响游戏声音，但前 20 条异常无条件打印用于诊断
            if (errCount < 20) {
                errCount++;
                System.out.println("[SkyAudio][diag] EXCEPTION #" + errCount + " "
                    + t.getClass().getName() + ": " + t.getMessage());
                t.printStackTrace(System.out);
            }
        }
        return inst;
    }

    /**
     * 发送房间声学参数（第 12 段报文，与音效报文分开走）。
     *
     * 格式：SKYA_ENV|t60|cutoff|mfp|open|rain
     *   t60     混响时间（秒，0.1–3：RoomProbe 已用 3(1-e^-x/3) 软限幅封顶）
     *   cutoff  尾音高频截止（Hz，2000–9500：2500 + 6000·r³）
     *   mfp     平均自由程（米，1–40，诊断用，桥接器可拿来估空间尺寸）
     *   open    第一跳就飞出去的射线比例（0=全封闭，1=完全露天）
     *   rain    可见淋雨面占比（0=四周全是淋不到雨的墙，1=旷野）。
     *           **雨声强度**用它：雨滴砸在被雨淋到的地面/水面上发声，听者能听到
     *           多少，取决于从耳朵看出去"直接淋着雨的表面"占多大立体角。这个量
     *           随脚步连续变化，不像 MC 自己的雨声事件那样是二值开关。
     *
     * 为什么单独一条报文：音效事件是"谁在响"，房间参数是"听者在哪"，
     * 两者速率与生命周期都不同（音效随时来，房间 5 Hz 稳态刷新）。
     * 混在一条里会让解析分支变脏，也容易在丢包时把房间状态带到错误的音效上。
     */
    public static void sendEnv(float t60, float cutoff, float mfp, float open, float rain, net.minecraft.world.phys.Vec3 direction) {
        if (!enabled || socket == null) return;
        try {
            String line = String.format(java.util.Locale.ROOT,
                "SKYA_ENV|%.2f|%.0f|%.1f|%.2f|%.5f|%.3f|%.3f|%.3f\n",
                t60, cutoff, mfp, open, rain, direction.x, direction.y, direction.z);
            byte[] buf = line.getBytes(StandardCharsets.US_ASCII);
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(buf, buf.length, target, port));
            }
        } catch (Throwable ignored) {
            // 房间参数丢一帧无所谓，绝不能影响音频线程
        }
    }

    /**
     * 发送天气状态（1 Hz）。
     *
     * 格式：SKYA_WX|raining|rainLevel
     *   raining    0/1，直接来自 level.isRaining()
     *   rainLevel  0..1，雨的强度（level.getRainLevel）
     *
     * 为什么必须由客户端告诉桥接器，而不是让桥接器从"雨声事件"推断：
     * MC 只在玩家头顶能见到天空时补发雨声事件，人一走进洞里/天坑底部，
     * 事件就彻底停了——但雨还在下。桥接器把它当成"雨停"，于是洞里的雨声
     * 反复被关掉、走到洞口又重新起播，听感就是"某个点突然变大"。
     */
    public static void sendFlightSpeed(double speed, LocalPlayer player, net.minecraft.world.phys.Vec3 motion) {
        if (!enabled || socket == null) return;
        double[] v = toListenerSpace(player, player.getX() + motion.x,
                player.getEyeY() + motion.y, player.getZ() + motion.z);
        byte[] bytes = ("SKYA_FLIGHT|" + speed + "|" + v[0] + "|" + v[1] + "|" + v[2])
                .getBytes(StandardCharsets.US_ASCII);
        try {
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(bytes, bytes.length, target, port));
            }
        } catch (java.io.IOException ignored) { }
    }

    public static void sendWeather(boolean raining, float rainLevel) {
        if (!enabled || socket == null) return;
        try {
            String line = String.format(java.util.Locale.ROOT,
                "SKYA_WX|%d|%.2f\n", raining ? 1 : 0, rainLevel);
            byte[] buf = line.getBytes(StandardCharsets.US_ASCII);
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(buf, buf.length, target, port));
            }
        } catch (Throwable ignored) {
            // 天气状态丢一帧无所谓
        }
    }

    /**
     * 世界坐标 → 听者坐标系（x 右、y 上、z 后）。返回 {rx, ry, rz}。
     *
     * 高度基准取眼睛而不是脚：Atmos 对象的原点是听者（耳朵），
     * 用脚的 Y 会让所有声源整体高出 1.6 格，抬头听雷时尤其明显。
     *
     * MC yaw: 0=南(+z), -90=东(+x), 90=西(-x), 180=北(-z)
     *   前向量 = (-sin, 0, cos)；yaw=0 时 (0,0,1)=南 ✓
     *   右向量 = 前 × 上 = (-cos, 0, -sin)；yaw=0 时 (-1,0,0)=西，
     *   面朝南时右手正是西 —— 这里原来写成 (cos,0,sin)，整个左右镜像。
     *
     * 抽成方法是为了给 SKYA_UPD 复用：刷新遮挡时同样要把新坐标转成听者空间，
     * 两处各写一遍迟早会有一处忘记取反。
     */
    static double[] toListenerSpace(LocalPlayer player, double wx, double wy, double wz) {
        double px = player.getX(), py = player.getEyeY(), pz = player.getZ();
        double dx = wx - px, dy = wy - py, dz = wz - pz;
        double yaw = Math.toRadians(player.getYRot());
        double cos = Math.cos(yaw), sin = Math.sin(yaw);
        // 投影到右向量 / 前向量，再转成 Atmos (x=右, z=后=-前)
        double rx = -(dx * cos + dz * sin);
        double rz = dx * sin - dz * cos;          // = -dot(前)
        double pitch = Math.toRadians(player.getXRot());
        double up = dy * Math.cos(pitch) - rz * Math.sin(pitch);
        double back = rz * Math.cos(pitch) + dy * Math.sin(pitch);
        return new double[] { rx, up, back };
    }

    /** 眼睛到水面的距离（格）；不在水下返回 0。见 send() 里关于 getFluidHeight 的说明。 */
    private static double waterDepthAt(LocalPlayer player) {
        try {
            if (!player.isUnderWater()) return 0.0;
            var lvl = Minecraft.getInstance().level;
            if (lvl == null) return 0.0;
            int bx = Mth.floor(player.getX());
            int bz = Mth.floor(player.getZ());
            int eyeBlock = Mth.floor(player.getEyeY());
            int top = eyeBlock + 48;
            int surface = top;      // 默认：扫到顶就是"深不见底"
            BlockPos.MutableBlockPos mp = new BlockPos.MutableBlockPos();
            for (int y = eyeBlock; y <= top; y++) {
                mp.set(bx, y, bz);
                if (!lvl.getFluidState(mp).is(FluidTags.WATER)) {
                    surface = y;    // 该方块已不是水，水面就在它下沿
                    break;
                }
            }
            return Math.max(0.5, surface - player.getEyeY());
        } catch (Throwable t) {
            return 0.0;
        }
    }

    /**
     * 循环音效的实时刷新：位置、音量、遮挡。
     *
     * 报文格式：SKYA_UPD|uid|dx|dy|dz|volume|waterDepth|occlusion
     *
     * 为什么需要它：SoundEngine.play 对一个循环音效只调用一次，之后它靠
     * ChannelHandle 自己续命。0.1.3 的遮挡只在 play 那一刻算了一次，于是
     * 玩家走到墙后，水流、熔炉、蜘蛛爬行这些长音**永远不会变闷**——
     * 一次性音效（脚步、挖掘）是即时的，长音是定格的，差别很明显。
     *
     * 桥接器按 uid 找槽位，只改参数不重启播放，音量做短平滑避免咔哒。
     */
    public static void sendUpdate(long uid, double wx, double wy, double wz,
                                  double volume, double occlusion) {
        if (uid == 0L || !enabled || socket == null) return;
        try {
            LocalPlayer player = Minecraft.getInstance().player;
            if (player == null) return;
            double[] rel = toListenerSpace(player, wx, wy, wz);
            String line = String.format(java.util.Locale.ROOT,
                "SKYA_UPD|%d|%.3f|%.3f|%.3f|%.3f|%.3f|%.2f\n",
                uid, rel[0], rel[1], rel[2], volume, waterDepthAt(player), occlusion);
            byte[] buf = line.getBytes(StandardCharsets.US_ASCII);
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(buf, buf.length, target, port));
            }
        } catch (Throwable ignored) {
            // 刷新丢一帧无所谓，下一 tick 还会发
        }
    }

    /**
     * 循环音效结束：告诉桥接器回收槽位。
     *
     * 修的是一个一直存在的"幽灵声源"：MC 停掉一个循环音效时（走进范围外、
     * 挖掉熔炉、水流消失），mod 只拦了 play、没拦 stop，桥接器那边完全不知道，
     * 于是那个声音会**永远循环播放**，直到被别的新音效抢占槽位为止。
     * 表现为"我明明走开了，那个水流声还在原地响"。
     */
    public static void sendStop(SoundInstance inst) {
        if (inst == null || !enabled || socket == null) return;
        Loop loop;
        synchronized (AtmosEventSender.class) {
            loop = loops.remove(MutedSoundInstance.originalOf(inst));
        }
        if (loop == null) return;
        long uid = loop.uid();
        ActiveLoops.untrack(uid);
        try {
            String line = "SKYA_STOP|" + uid + "\n";
            byte[] buf = line.getBytes(StandardCharsets.US_ASCII);
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(buf, buf.length, target, port));
            }
        } catch (Throwable ignored) { }
    }

    /** 停止所有（切维度、退出世界）：一条报文清空桥接器侧的循环槽位。 */
    public static void sendStopAll() {
        if (!enabled || socket == null) return;
        synchronized (AtmosEventSender.class) { loops.clear(); }
        ActiveLoops.clear();
        try {
            byte[] buf = "SKYA_STOPALL\n".getBytes(StandardCharsets.US_ASCII);
            synchronized (AtmosEventSender.class) {
                socket.send(new DatagramPacket(buf, buf.length, target, port));
            }
        } catch (Throwable ignored) { }
    }

    private static boolean cfgDebugLog() {
        SkyAudioConfig c = SkyAudioMod.getConfig();
        return c != null && c.emitterDebugLog;
    }

    private static boolean cfgOcclusion() {
        SkyAudioConfig c = SkyAudioMod.getConfig();
        return c != null && c.occlusion;
    }

    private static double cfgOcclusionMaxDist() {
        SkyAudioConfig c = SkyAudioMod.getConfig();
        double d = (c == null) ? 20.0 : c.occlusionMaxDist;
        return (d < 2.0 || d > 64.0) ? 20.0 : d;   // 配置写坏了就用默认，别让射线走几百格
    }

    /** 安全取坐标：index 0=X 1=Y 2=Z，取不到返回 0 */
    private static double safeDouble(SoundInstance inst, int which) {
        try {
            switch (which) {
                case 0: return inst.getX();
                case 1: return inst.getY();
                case 2: return inst.getZ();
                default: return 0.0;
            }
        } catch (Throwable t) { return 0.0; }
    }

    /** 安全取音量/音调：index 0=volume 1=pitch，取不到返回 1.0 */
    private static float safeFloat(SoundInstance inst, int which) {
        try {
            return which == 0 ? inst.getVolume() : inst.getPitch();
        } catch (Throwable t) { return 1.0f; }
    }

    /** 安全取 looping，取不到返回 false */
    private static boolean safeBool(SoundInstance inst) {
        try { return inst.isLooping(); } catch (Throwable t) { return false; }
    }

    /** 无条件限频日志：诊断用，即便 emitterDebugLog=false 也打印（390ms 一条） */
    private static void logRate(String msg) {
        long now = System.currentTimeMillis();
        if (now - lastLog > 390) {
            lastLog = now;
            System.out.println("[SkyAudio][diag] " + msg);
        }
    }

    public static void close() {
        if (socket != null) {
            try { socket.close(); } catch (Throwable ignored) { }
            socket = null;
        }
        enabled = false;
    }
}
