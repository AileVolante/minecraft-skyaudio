package skyaudio;

import net.fabricmc.loader.api.FabricLoader;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;

/**
 * 随游戏启停 Python 桥接器。
 *
 * <p>为什么这件事只能由 mod 做：只有它在 JVM 里，确切知道"游戏真的起来了"
 * 和"游戏真的没了"。外部脚本抓不到这两个边界——游戏可能是 PCL 拉起的、
 * 可能是 IDE 拉起的、也可能用 --quickPlaySingleplayer 直接进存档，
 * 启动器各不相同，包一层脚本总有一边漏。
 *
 * <p>停的两条路：
 * <ul>
 *   <li>正常退出：JVM 关闭钩子主动 destroy，桥接器干净收尾；</li>
 *   <li>被强杀（任务管理器 / 崩溃）：钩子不执行，但子进程的 stdin 管道
 *       会随父进程一起关闭，桥接器侧读到 EOF 自行退出
 *       （见 atmos_bridge.py 的 _watch_parent_pipe）。</li>
 * </ul>
 */
public final class BridgeLauncher {

    /** atmos_bridge.py 的常见位置（相对 .minecraft 工作目录），按顺序试；
     *  config 里设了 bridgeScript 就以 config 为准。 */
    private static final List<String> SCRIPT_CANDIDATES = List.of(
        "sky-audio-native/atmos_bridge.py",
        "../sky-audio-native/atmos_bridge.py",
        "skyaudio/atmos_bridge.py"
    );

    private static Process proc;
    private static boolean hookAdded;

    private BridgeLauncher() { }

    private static void installRuntime() throws java.io.IOException {
        Path folder = gameDir().resolve("sky-audio-native").toAbsolutePath().normalize();
        try (var raw = BridgeLauncher.class.getResourceAsStream("/skyaudio/runtime.zip")) {
            if (raw == null) return;
            try (var zip = new java.util.zip.ZipInputStream(raw)) {
                for (var entry = zip.getNextEntry(); entry != null; entry = zip.getNextEntry()) {
                    Path target = folder.resolve(entry.getName()).normalize();
                    if (!target.startsWith(folder)) throw new java.io.IOException("Invalid runtime path");
                    if (entry.isDirectory()) continue;
                    Files.createDirectories(target.getParent());
                    Path temp = Files.createTempFile(target.getParent(), ".skyaudio-", ".tmp");
                    try {
                        Files.copy(zip, temp, java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                        if (!Files.exists(target) || Files.mismatch(temp, target) != -1) {
                            Files.move(temp, target, java.nio.file.StandardCopyOption.REPLACE_EXISTING);
                        }
                    } finally { Files.deleteIfExists(temp); }
                }
            }
        }
    }

    /** 游戏启动时调用。已有实例在跑就不重复拉起。 */
    public static void start(SkyAudioConfig cfg) {
        try { installRuntime(); }
        catch (java.io.IOException error) { System.err.println("[SkyAudio] runtime install: " + error); }
        if (!cfg.autoStartBridge) return;
        if (proc != null && proc.isAlive()) return;

        // 端口复用是允许的（SO_REUSEADDR），两个桥接器会抢同一批报文，
        // 所以先探一下：对面有 PONG 就说明有人已经在服务，别再起第二个。
        if (probeAlive(cfg)) {
            System.out.println("[SkyAudio] 已有桥接器在跑（探测有回应），跳过自动启动");
            return;
        }

        Path script = resolveScript(cfg.bridgeScript);
        if (script == null) {
            System.err.println("[SkyAudio] 找不到 atmos_bridge.py，自动启动跳过"
                + "（可在 config/skyaudio.properties 里设 bridgeScript）");
            return;
        }

        String python = (cfg.bridgePython == null || cfg.bridgePython.isBlank())
            ? "python" : cfg.bridgePython;

        try {
            // 端口必须跟着配置走，否则配置改了端口，拉起来的还是默认那一个
            List<String> cmd = new ArrayList<>();
            cmd.add(python);
            cmd.add("-u");
            cmd.add(script.toString());
            cmd.add("--port");
            cmd.add(String.valueOf(cfg.emitterPort));
            // 房间预设跟着配置走：否则热键切过的房间每次重启都被打回默认
            if (cfg.bridgeRoom != null && !cfg.bridgeRoom.isBlank()) {
                cmd.add("--room");
                cmd.add(cfg.bridgeRoom.trim());
            }
            cmd.add("--verbose");

            ProcessBuilder pb = new ProcessBuilder(cmd);
            pb.directory(script.getParent().toFile());
            // 只有本 mod 拉起的实例才认管道退出，手工在终端里跑不受影响
            pb.environment().put("SKYA_PARENT_PIPE", "1");
            pb.redirectErrorStream(true);
            pb.redirectOutput(ProcessBuilder.Redirect.appendTo(
                script.getParent().resolve("bridge_game.log").toFile()));

            proc = pb.start();
            System.out.println("[SkyAudio] 已拉起桥接器 pid=" + proc.pid()
                + "  python=" + python + "  script=" + script);

            if (!hookAdded) {
                hookAdded = true;
                Runtime.getRuntime().addShutdownHook(
                    new Thread(BridgeLauncher::stop, "skyaudio-bridge-stop"));
            }
        } catch (Throwable t) {
            System.err.println("[SkyAudio] 拉起桥接器失败: " + t.getMessage()
                + "（检查 bridgePython 是否指向可用的 python.exe）");
        }
    }

    /** 关闭钩子：先关 stdin 让桥接器自己收尾，3 秒不退才动手杀。 */
    private static void stop() {
        Process p = proc;
        if (p == null || !p.isAlive()) return;
        try {
            // 关键：不能上来就 destroy()。Windows 上它是 TerminateProcess，桥接器
            // 来不及写 exit-normal，而桥接器侧「没有 exit-normal 就当被外部终止」
            // 的取证逻辑就永远成立不了。关掉 stdin 会让它读到 EOF 自己退出。
            try { p.getOutputStream().close(); } catch (Throwable ignored) { }
            if (p.waitFor(3, java.util.concurrent.TimeUnit.SECONDS)) {
                System.out.println("[SkyAudio] 桥接器已随游戏关闭");
                return;
            }
            System.out.println("[SkyAudio] 桥接器 3 秒未退出，转为强制结束");
            p.destroy();
            if (!p.waitFor(2, java.util.concurrent.TimeUnit.SECONDS)) p.destroyForcibly();
        } catch (Throwable ignored) {
            // 关闭路径不能抛，否则 JVM 退出会被打断
        }
    }

    /** PING/PONG 探测，判断端口上是否已经有活着的桥接器。 */
    private static boolean probeAlive(SkyAudioConfig cfg) {
        try (DatagramSocket s = new DatagramSocket()) {
            s.setSoTimeout(400);
            byte[] ping = "SKYA_PING".getBytes(StandardCharsets.US_ASCII);
            s.send(new DatagramPacket(ping, ping.length,
                InetAddress.getByName(cfg.emitterHost), cfg.emitterPort));
            byte[] buf = new byte[64];
            DatagramPacket pong = new DatagramPacket(buf, buf.length);
            s.receive(pong);
            String r = new String(pong.getData(), 0, pong.getLength(),
                StandardCharsets.US_ASCII).trim();
            return r.startsWith("SKYA_PONG");
        } catch (Throwable t) {
            return false;
        }
    }

    private static Path resolveScript(String configured) {
        List<String> cands = new ArrayList<>();
        if (configured != null && !configured.isBlank()) cands.add(configured);
        cands.addAll(SCRIPT_CANDIDATES);
        // 候选是相对路径，必须按游戏目录解析。相对 JVM 工作目录在启动器下恰好
        // 相同，IDE 或 --gameDir 指到别处时会整个找错位置。
        Path base = gameDir();
        for (String c : cands) {
            try {
                Path p = base.resolve(c).toAbsolutePath().normalize();
                if (Files.isRegularFile(p)) return p;
            } catch (Throwable ignored) {
                // 非法路径直接跳过，试下一个
            }
        }
        return null;
    }

    private static Path gameDir() {
        try {
            return FabricLoader.getInstance().getGameDir();
        } catch (Throwable t) {
            return Path.of(".").toAbsolutePath().normalize();
        }
    }
}
