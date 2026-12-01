package skyaudio;

import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.resources.Identifier;
import net.minecraft.world.level.block.state.BlockState;

/**
 * 方块吸声系数表（中频 500 Hz–1 kHz 的代表值）。
 *
 * 为什么自己定表：Minecraft 没有任何声学材质属性，方块只有碰撞箱和贴图。要做
 * "羊毛房比石头房干"这件事，必须给每种方块一个吸声系数 α，再换算成每次反射
 * 保留的振幅 r = sqrt(1 - α)。这一层是 Sound Physics Remastered / amaratmos
 * 这类 mod 的共同做法，区别只在表里的数值。
 *
 * 数值来源：建筑声学常用吸声系数表（混凝土/石材 0.01–0.02、抹灰 0.02–0.05、
 * 木地板 0.10、地毯 0.45、玻璃棉/羊毛织物 0.55–0.80）。这里取"有代表性的一档"，
 * 不做频率细分——高频差异由桥接器侧的 cutoff 统一表达，够用且不会让参数爆炸。
 *
 * 匹配方式：按方块 id 的子串，**顺序敏感**（先特殊后一般）。用 id 而不是
 * Blocks.XXX 常量，是为了不必为每个版本新增方块维护一长串字段引用。
 *
 * 表用 "名字:α" 的字符串定义再解析，避免两个平行数组长度不一致——
 * 那种错不会编译失败，只会在某个方块上抛 ArrayIndexOutOfBounds。
 */
public final class Materials {

    /** α 未知/未列出时的默认值：接近"抹灰墙"。 */
    private static final float DEFAULT = 0.05f;

    /**
     * 顺序即优先级。越靠前越特殊。
     *
     * α 值：0.55 羊毛织物 / 0.45 地毯 / 0.30 雪 / 0.25 树叶 / 0.20 书架 /
     *       0.10 木质 / 0.06 圆石 / 0.05 石砖·粗糙石材 / 0.02 抛光面·金属。
     *
     * 石材为什么不是 0.01–0.02：那是**抛光大理石/水磨石**的实验室值。MC 的
     * 方块是一米见方、表面有凹凸和灰缝的砌块，等效吸声更接近"粗糙石墙"。
     * 取 0.02 会让 Sabine 反推出 8 秒以上的混响 —— 空石教堂的量级，听感上
     * 表现为低频在延迟线频率上长久驻留，也就是俗称的"弹簧音"。
     */
    private static final String RULES =
        // 强吸声：织物类
        // 床写成 "_bed" 而不是 "bed"：所有床 id 都是 <颜色>_bed，带下划线才不会
        // 误中 bedrock（基岩实际是 0.05 的硬岩，被当成地毯吸声会凭空吃掉混响）。
        "wool:0.55, carpet:0.45, _bed:0.45,"
        // 中吸声：疏松有机质
        + "leaves:0.25, vine:0.25, moss:0.25, azalea:0.25,"
        + "snow:0.30, hay:0.35, scaffolding:0.30,"
        + "bookshelf:0.20, lectern:0.20, cartography:0.20,"
        // 木质
        + "planks:0.10, log:0.10, wood:0.10, fence:0.10, door:0.10, trapdoor:0.10,"
        + "barrel:0.10, chest:0.10, table:0.10, sign:0.10, ladder:0.10,"
        // 玻璃
        + "glass:0.05, pane:0.05, beacon:0.05, lantern:0.05,"
        // 疏松地面
        + "dirt:0.05, grass_block:0.05, sand:0.05, gravel:0.05, clay:0.05,"
        + "mud:0.05, farmland:0.05, podzol:0.05, mycelium:0.05, soul_soil:0.05, path:0.05,"
        // 硬质石材：砌块表面粗糙 + 灰缝，比抛光面多吸一点
        + "cobble:0.06, mossy_cobble:0.07,"
        + "stone:0.05, deepslate:0.05, andesite:0.05, diorite:0.05,"
        + "granite:0.05, tuff:0.05, basalt:0.05, blackstone:0.05, ore:0.05,"
        + "brick:0.04, concrete:0.04, terracotta:0.04, purpur:0.04, prismarine:0.04,"
        // 抛光面 / 金属：真正光滑的一档
        + "tile:0.02, obsidian:0.02, iron:0.02,"
        + "gold:0.02, copper:0.02, netherite:0.02, anvil:0.02, quartz:0.02";

    private static final String[] NAMES;
    private static final float[] ALPHA;

    static {
        String[] parts = RULES.split(",");
        NAMES = new String[parts.length];
        ALPHA = new float[parts.length];
        for (int i = 0; i < parts.length; i++) {
            String p = parts[i].trim();
            int c = p.lastIndexOf(':');
            NAMES[i] = p.substring(0, c).trim();
            ALPHA[i] = Float.parseFloat(p.substring(c + 1).trim());
        }
    }

    private Materials() { }

    /** 方块吸声系数 α ∈ (0, 0.95]；不算反射面（空气/草/花）时返回 0。 */
    public static float absorption(BlockState state) {
        if (state == null || state.isAir()) return 0f;
        if (!state.canOcclude() && state.getFluidState().isEmpty()) {
            // 草、花、火把这类不挡光也不挡声的东西当"没有反射面"，
            // 否则一丛草就能把一条射线"吃掉"，把露天误判成封闭空间。
            return 0f;
        }
        String path = idOf(state);
        for (int i = 0; i < NAMES.length; i++) {
            if (path.contains(NAMES[i])) return ALPHA[i];
        }
        return DEFAULT;
    }

    private static String idOf(BlockState state) {
        try {
            Identifier id = BuiltInRegistries.BLOCK.getKey(state.getBlock());
            if (id != null) return id.getPath();
        } catch (Throwable ignored) { }
        return state.getBlock().toString();
    }

    /** 每次反射保留的振幅 r = sqrt(1-α)；α=0（非反射面）时返回 0。 */
    public static float reflect(BlockState state) {
        float a = absorption(state);
        if (a <= 0f) return 0f;
        return (float) Math.sqrt(Math.max(0.02, 1.0 - a));
    }

    // ---------------- 隔声（透射）----------------
    // 和上面的吸声 α 是**两件不同的事**，别混用：
    //   吸声 α —— 声波打在表面，有多少能量被吃进去、不再反射。决定混响长短。
    //   透射 τ —— 声波穿过这块方块，还有多少振幅活得下来。决定"墙后能不能听见"。
    // 典型反例：一堵厚羊毛墙吸声很高（α=0.55），但疏松材料隔声很差
    // （τ 可以到 0.45）；反过来薄玻璃吸声很低（α=0.05），隔声也一般（τ=0.55）——
    // 所以不能拿 sqrt(1-α) 当透射用，那样玻璃会变成一堵石墙。
    //
    // 数值取"一米厚的常见材质"的振幅透射率（= 10^(-TL/20)）：
    //   0.08 ≈ −22 dB 金属/黑曜石   0.15 ≈ −16 dB 砖石混凝土
    //   0.17 ≈ −15 dB 石/深板岩     0.28 ≈ −11 dB 木板原木
    //   0.45 ≈ −7 dB  羊毛织物      0.55 ≈ −5 dB  玻璃（薄，能透声）
    // 两块石头叠起来 = 0.17² ≈ 0.029（−31 dB），等于"墙后基本听不见"，
    // 与实感一致；一块石头 −15 dB，仍留一点"隔壁有动静"的信息。
    private static final String TRANSMIT_RULES =
        "wool:0.45, carpet:0.45, _bed:0.45,"
        + "leaves:0.75, vine:0.75, moss:0.70, azalea:0.70, snow:0.55, hay:0.50, scaffolding:0.60,"
        + "bookshelf:0.40, lectern:0.40, cartography:0.40,"
        + "glass:0.55, pane:0.55,"
        + "planks:0.28, log:0.28, wood:0.28, fence:0.60, door:0.30, trapdoor:0.30,"
        + "barrel:0.30, chest:0.30, table:0.30, sign:0.60, ladder:0.70,"
        + "dirt:0.22, grass_block:0.22, sand:0.20, gravel:0.20, clay:0.20,"
        + "mud:0.20, farmland:0.20, podzol:0.20, mycelium:0.20, soul_soil:0.20, path:0.20,"
        + "cobble:0.18, mossy_cobble:0.18,"
        + "stone:0.17, deepslate:0.15, andesite:0.17, diorite:0.17,"
        + "granite:0.17, tuff:0.17, basalt:0.17, blackstone:0.17, ore:0.17,"
        + "brick:0.15, concrete:0.14, terracotta:0.16, purpur:0.16, prismarine:0.16,"
        + "tile:0.12, obsidian:0.10, iron:0.08,"
        + "gold:0.08, copper:0.08, netherite:0.08, anvil:0.10, quartz:0.14";

    private static final String[] T_NAMES;
    private static final float[] T_VALUE;

    static {
        String[] parts = TRANSMIT_RULES.split(",");
        T_NAMES = new String[parts.length];
        T_VALUE = new float[parts.length];
        for (int i = 0; i < parts.length; i++) {
            String p = parts[i].trim();
            int c = p.lastIndexOf(':');
            T_NAMES[i] = p.substring(0, c).trim();
            T_VALUE[i] = Float.parseFloat(p.substring(c + 1).trim());
        }
    }

    /**
     * 穿过一个方块的振幅透射率 ∈ (0,1]。空气、草、花、水一律 1.0（不算遮挡）。
     *
     * 水和草不算遮挡是刻意的：水下的闷声由桥接器的水下低通负责，走过一片水
     * 不等于"隔了一堵墙"；草丛、火把这类方块本来就不挡视线，挡声只会让
     * 玩家莫名其妙听不见隔壁。
     */
    public static float transmission(BlockState state) {
        if (state == null || state.isAir()) return 1f;
        if (!state.canOcclude() && state.getFluidState().isEmpty()) return 1f;
        if (!state.getFluidState().isEmpty()) return 1f;   // 水/岩浆：不按墙体处理
        String path = idOf(state);
        for (int i = 0; i < T_NAMES.length; i++) {
            if (path.contains(T_NAMES[i])) return T_VALUE[i];
        }
        return 0.20f;
    }
}
