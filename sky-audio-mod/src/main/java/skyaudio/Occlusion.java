package skyaudio;

import net.minecraft.client.Minecraft;
import net.minecraft.core.BlockPos;
import net.minecraft.util.Mth;
import net.minecraft.world.level.Level;
import java.util.function.ToDoubleFunction;

/**
 * 逐声源遮挡：从耳朵到声源打**一条**直射线，沿途按方块累乘透射系数。
 *
 * 为什么需要它：现有房间探针（RoomProbe）算的是"听者所在空间"的整体参数，
 * 它答不了"这块石头在墙后、那只僵尸在墙前"这种问题——同一个房间里，
 * 墙后的挖掘声和墙前的挖掘声拿到的混响参数完全一样，只是距离 send 不同。
 * 听感上就表现为"隔着一堵墙，声音几乎没变闷"。
 *
 * 为什么只打一条：这是听感收益/成本的第一步验证，不是最终形态。
 * 一条直射线能抓住"有没有墙"这个最主要的量，成本与音效数成正比且可封顶；
 * 多条射线（绕射、多次反射）留到实测确认收益之后再说，避免一上来就把
 * 音频线程的预算吃光。
 *
 * 预算：每帧最多评估若干个事件——用每秒钟的令牌桶实现。超预算的事件
 * 直接返回 1.0（不遮挡），宁可少挡一个，也不能让音频线程卡住。
 *
 * 边界处理（关键）：
 *   - 起点：眼睛所在的方块不算遮挡，否则站在墙里侧会把自己挡掉。
 *   - 终点：声源所在方块不算遮挡。方块破坏/放置的音效声源就锚在
 *     那个方块的中心，不排除的话"挖石头"会穿过石头本身，直接被自己闷掉。
 *   - 只认"能挡光"的方块：草、花、火把、水一律透传。
 */
public final class Occlusion {

    /** 最低透射率：再厚的墙也留 −34 dB，避免"完全没声"这种非物理的硬切。 */
    private static final double FLOOR = 0.02;

    private static long winStart = 0L;
    private static int winUsed = 0;

    private Occlusion() { }

    /**
     * 评估一次遮挡。
     *
     * @return 透射率 0.02–1.0；1.0 表示无遮挡（或未评估）。
     */
    public static double probe(double ex, double ey, double ez,
                               double tx, double ty, double tz, double maxDist) {
        double dx = tx - ex, dy = ty - ey, dz = tz - ez;
        if (dx * dx + dy * dy + dz * dz > maxDist * maxDist || !takeToken()) return 1.0;
        Level level = Minecraft.getInstance().level;
        if (level == null) return 1.0;
        return trace(ex, ey, ez, tx, ty, tz, pos -> Materials.transmission(level.getBlockState(pos)));
    }

    /** 按射线穿越方块面的顺序累乘；恰好经过棱角时同时跨轴，只计有长度的交集。 */
    static double trace(double ex, double ey, double ez, double tx, double ty, double tz,
                        ToDoubleFunction<BlockPos> transmission) {
        int x = Mth.floor(ex), y = Mth.floor(ey), z = Mth.floor(ez);
        int endX = Mth.floor(tx), endY = Mth.floor(ty), endZ = Mth.floor(tz);
        double dx = tx - ex, dy = ty - ey, dz = tz - ez;
        int sx = Integer.compare(endX, x), sy = Integer.compare(endY, y), sz = Integer.compare(endZ, z);
        double stepX = sx == 0 ? Double.POSITIVE_INFINITY : Math.abs(1.0 / dx);
        double stepY = sy == 0 ? Double.POSITIVE_INFINITY : Math.abs(1.0 / dy);
        double stepZ = sz == 0 ? Double.POSITIVE_INFINITY : Math.abs(1.0 / dz);
        double nextX = firstCrossing(ex, x, dx, sx);
        double nextY = firstCrossing(ey, y, dy, sy);
        double nextZ = firstCrossing(ez, z, dz, sz);
        double occ = 1.0;
        BlockPos.MutableBlockPos pos = new BlockPos.MutableBlockPos();
        while (true) {
            double t = Math.min(nextX, Math.min(nextY, nextZ));
            if (t >= 1.0) return occ;
            if (nextX == t) { x += sx; nextX = x == endX ? Double.POSITIVE_INFINITY : nextX + stepX; }
            if (nextY == t) { y += sy; nextY = y == endY ? Double.POSITIVE_INFINITY : nextY + stepY; }
            if (nextZ == t) { z += sz; nextZ = z == endZ ? Double.POSITIVE_INFINITY : nextZ + stepZ; }
            if (x == endX && y == endY && z == endZ) return occ;
            occ *= transmission.applyAsDouble(pos.set(x, y, z));
            if (occ <= FLOOR) return FLOOR;
        }
    }

    private static double firstCrossing(double origin, int cell, double delta, int direction) {
        if (direction == 0) return Double.POSITIVE_INFINITY;
        double face = direction > 0 ? cell + 1.0 : cell;
        return (face - origin) / delta;
    }

    /** 每秒最多评估多少次。120 次/秒 ≈ 最密场景下每 tick 2 次，音频线程无感。 */
    private static final int PER_SEC = 120;

    private static synchronized boolean takeToken() {
        long now = System.currentTimeMillis();
        if (now - winStart >= 1000L) {
            winStart = now;
            winUsed = 0;
        }
        if (winUsed >= PER_SEC) return false;
        winUsed++;
        return true;
    }

    /** 诊断用：本秒已用预算。 */
    public static int usedThisSecond() {
        return (System.currentTimeMillis() - winStart >= 1000L) ? 0 : winUsed;
    }
}
