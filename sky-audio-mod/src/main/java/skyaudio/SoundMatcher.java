package skyaudio;

import net.minecraft.client.resources.sounds.SoundInstance;
import net.minecraft.resources.Identifier;

/**
 * 判断一个 SoundInstance 是否应该被抬到天空。
 * 同时检查 SoundEvent 标识符和底层音效标识符（两者命名不同）。
 */
public final class SoundMatcher {

    // 雨：weather.rain / weather.rain.above（玩家附近的环境雨声）
    private static final String[] RAIN = {
        "weather.rain"
    };

    // 雷：雷声事件 + 闪电相关
    private static final String[] THUNDER = {
        "lightning_bolt.thunder", "entity.lightning", "thunder"
    };

    // 怪物：常见敌对生物的受伤/死亡/环境声。用后缀匹配，避免误伤玩家自己。
    private static final String[] MOB_SUFFIX = {
        ".hurt", ".death", ".ambient", ".step", ".attack", ".growl", ".idle"
    };
    private static final String[] MOB_PREFIX = {
        "entity.zombie", "entity.skeleton", "entity.creeper", "entity.spider",
        "entity.enderman", "entity.witch", "entity.husk", "entity.stray",
        "entity.drowned", "entity.phantom", "entity.warden", "entity.pillager",
        "entity.vindicator", "entity.evoker", "entity.ghast", "entity.blaze",
        "entity.slime", "entity.magma_cube", "entity.silverfish", "entity.cave_spider"
    };

    // 音乐/唱片：永远不进 Atmos（除非用户用 extraMatcher 强制）。
    //
    // 三条理由，缺一条都足以否决：
    //   1. 没有世界方位——BGM 是「贴在耳机上的配乐」，抬成动态对象只会变成
    //      固定悬在正前方的一个点，比原版更难听；
    //   2. 长度是分钟级 ogg，桥接器解码走同步 ffmpeg（短音效 46ms，长曲会到
    //      几百 ms 甚至秒级），一放就卡渲染线程；
    //   3. 槽位池只有 16 个，一首 BGM 长期占掉一个，纯属浪费。
    //
    // 现在音乐本来也不匹配任何规则（liftBlocks 只认 block.），这里是把
    // 「隐式不匹配」变成「显式拒绝」：以后放宽方块/实体规则时不会误伤。
    private static final String[] MUSIC_EXCLUDE = {
        "music.", "music_disc.", "/music/", "records/"
    };

    // Match the event owner, so a parrot imitating another mob stays at the parrot.
    private static final java.util.Set<String> AIRBORNE_MOBS = java.util.Set.of(
        "allay", "bat", "bee", "blaze", "ender_dragon", "ghast", "ghastling",
        "happy_ghast", "parrot", "phantom", "vex", "wither", "breeze",
        "chicken", "baby_chicken", "chicken_picky"
    );

    static boolean isAirborneMobEvent(String id) {
        String prefix = "minecraft:entity.";
        if (!id.startsWith(prefix)) return false;
        int end = id.indexOf('.', prefix.length());
        return end > prefix.length() && AIRBORNE_MOBS.contains(id.substring(prefix.length(), end));
    }

    private SoundMatcher() { }

    /** 旧模式（抬 Y hack）：受 enabled 总开关控制 */
    public static boolean shouldLift(SoundInstance inst, SkyAudioConfig cfg) {
        if (!cfg.enabled) return false;
        return matches(inst, cfg);
    }

    /** Atmos 发射模式：不受 enabled 控制（enabled 只管旧 hack） */
    public static boolean shouldEmit(SoundInstance inst, SkyAudioConfig cfg) {
        return matches(inst, cfg);
    }

    private static boolean matches(SoundInstance inst, SkyAudioConfig cfg) {
        String eventId = idToString(inst.getIdentifier());
        String soundId = "";
        try {
            // 26.3: Sound 类暴露的是 getPath()，不是 getIdentifier()
            if (inst.getSound() != null && inst.getSound().getPath() != null) {
                soundId = inst.getSound().getPath().toString();
            }
        } catch (Throwable ignored) { }

        // 额外白名单优先
        for (String m : cfg.extraMatchers) {
            if (!m.isEmpty() && (eventId.contains(m) || soundId.contains(m))) return true;
        }

        // 音乐/唱片：显式拒绝，理由见 MUSIC_EXCLUDE。放在 extraMatcher 之后，
        // 所以用户仍可用 `extraMatcher=music` 强行接管（比如想把唱片机摆到
        // 房间某个角落当点声源，这是合理的玩法）。
        if (containsAny(eventId, soundId, MUSIC_EXCLUDE)) return false;

        // 雨
        if (cfg.liftRain && containsAny(eventId, soundId, RAIN)) return true;

        // 雷
        if (cfg.liftThunder && containsAny(eventId, soundId, THUNDER)) return true;

        // 怪物：前缀 + 后缀组合
        if (cfg.liftMobs) {
            if (isAirborneMobEvent(eventId) || soundId.contains("entity/bat/")) return true;
            boolean isMob = containsAny(eventId, soundId, MOB_PREFIX);
            if (isMob && containsAny(eventId, soundId, MOB_SUFFIX)) return true;
        }

        // 方块：挖/放/脚步。identifier 形如 minecraft:block.stone.hit
        if (cfg.liftBlocks && (eventId.contains("block.") || soundId.contains("/block/"))) {
            // 排除一些不适合空间化的 UI/音乐类
            return true;
        }

        return false;
    }

    private static String idToString(Identifier id) {
        return id == null ? "" : id.toString();
    }

    private static boolean containsAny(String a, String b, String[] needles) {
        for (String n : needles) {
            if (a.contains(n) || b.contains(n)) return true;
        }
        return false;
    }
}
