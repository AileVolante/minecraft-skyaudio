package skyaudio;

import net.minecraft.client.Minecraft;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.client.resources.sounds.SoundInstance;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** 每 tick 最多刷新两个循环声源；定期重发完整状态也可恢复丢失的 UDP 更新。 */
public final class ActiveLoops {
    private static final int MAX_TRACKED = 16;
    private static final int MAX_PER_TICK = 2;
    private static final long INTERVAL_NS = 200_000_000L;
    private static final long MAX_WAIT_NS = 500_000_000L;
    private static final Map<Long, Entry> loops = new LinkedHashMap<>();

    private static final class Entry {
        final long uid;
        final SoundInstance sound;
        long nextProbe;
        double priority;

        Entry(long uid, SoundInstance sound) {
            this.uid = uid;
            this.sound = sound;
            this.nextProbe = System.nanoTime();
        }
    }

    private ActiveLoops() {}

    static synchronized void track(long uid, SoundInstance sound) {
        if (loops.size() < MAX_TRACKED) loops.putIfAbsent(uid, new Entry(uid, sound));
    }

    static synchronized void untrack(long uid) { loops.remove(uid); }
    static synchronized void clear() { loops.clear(); }

    public static void tick() {
        SkyAudioConfig cfg = SkyAudioMod.getConfig();
        Minecraft mc = Minecraft.getInstance();
        LocalPlayer player = mc.player;
        if (cfg == null || player == null || mc.level == null) return;

        long now = System.nanoTime();
        List<Entry> ready;
        synchronized (ActiveLoops.class) {
            if (loops.isEmpty()) return;
            ready = new ArrayList<>(loops.size());
            for (Entry e : loops.values()) {
                if (now - e.nextProbe < 0) continue;
                try {
                    double dx = e.sound.getX() - player.getX();
                    double dy = e.sound.getY() - player.getEyeY();
                    double dz = e.sound.getZ() - player.getZ();
                    double distance = Math.sqrt(dx * dx + dy * dy + dz * dz);
                    e.priority = e.sound.getVolume() / (1.0 + distance / 8.0);
                    ready.add(e);
                } catch (RuntimeException ignored) {
                    // 起播时素材可能仍在解析。
                }
            }
            // 通常按近、响优先；超时的声源优先补发，避免静音或远处声源永远收不到更新。
            ready.sort(Comparator.comparingLong((Entry e) -> now - e.nextProbe >= MAX_WAIT_NS
                    ? e.nextProbe : Long.MAX_VALUE).thenComparingDouble(e -> -e.priority));
            ready = ready.subList(0, Math.min(MAX_PER_TICK, ready.size()));
            for (Entry e : ready) e.nextProbe = now + INTERVAL_NS;
        }
        for (Entry e : ready) {
            try {
                double x = e.sound.getX(), y = e.sound.getY(), z = e.sound.getZ();
                double occ = cfg.occlusion ? Occlusion.probe(
                    player.getX(), player.getEyeY(), player.getZ(), x, y, z, cfg.occlusionMaxDist) : 1.0;
                AtmosEventSender.sendUpdate(e.uid, x, y, z, e.sound.getVolume(), occ);
            } catch (RuntimeException ignored) {
                // 第三方 SoundInstance 可能正在卸载，下次刷新重试。
            }
        }
    }
}
