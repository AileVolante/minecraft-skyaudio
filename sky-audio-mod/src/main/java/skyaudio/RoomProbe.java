package skyaudio;

import net.minecraft.client.Minecraft;
import net.minecraft.client.multiplayer.ClientLevel;
import net.minecraft.client.player.LocalPlayer;
import net.minecraft.core.BlockPos;
import net.minecraft.core.Direction;
import net.minecraft.world.level.ClipContext;
import net.minecraft.world.level.block.state.BlockState;
import net.minecraft.world.level.levelgen.Heightmap;
import net.minecraft.world.phys.BlockHitResult;
import net.minecraft.world.phys.HitResult;
import net.minecraft.world.phys.Vec3;

/**
 * 听者所在空间的声学探针：从耳朵位置打一束射线，反推混响时间与高频截止。
 *
 * 算法不是我们发明的，是顺着前人走的路搬的——Sound Physics Remastered
 * （32 条射线 × 4 次反弹 + 方块材质表）和 amaratmos 的 Acoustics.probe
 * （96 条射线 × 4 次反弹）本质是同一套：
 *
 *   1. 以听者为中心均匀撒 N 条射线（Fibonacci 球面分布，确定性强，
 *      站着不动每次结果一致，参数不会抖）；
 *   2. 每条射线最多反弹 K 次，每撞一次记录：自由程、该材质的反射振幅 r；
 *   3. 用"每次反弹留下的能量"估衰减：
 *        mfp  = 平均自由程（撞点间距离的均值，≈ 4V/S）
 *        keep = (1 - 逃逸率) × E[r²]        —— 一次反弹后还留着的能量
 *        T60  = 13.82 / -ln(keep) × mfp / c  —— Sabine 的等价写法
 *      （13.82 = 6·ln10，c=343 m/s 声速）
 *   4. 高频截止由平均反射率反推：墙面越硬（r 越接近 1）尾音越亮；
 *   5. 逃逸率（第一跳就飞出去的射线比例）就是"露天程度"，决定 t60 自动变短。
 *
 * 为什么这套够用：它不需要真实几何，只要"墙有多硬、房间有多大、有多封闭"
 * 三个量，而这三个量恰好就是混响的三个听感维度。
 *
 * 成本：48 × 3 = 144 次 clip / 探针，5 Hz → 720 次/秒。实测（见日志
 * ROOMPROBE 行）在 26.3 客户端约 0.3–0.8 ms/次，主线程可接受。
 */
public final class RoomProbe {

    private static final int RAYS = 48;
    private static final int BOUNCES = 3;
    private static final double MAX_DIST = 64.0;
    /** 雨声射线：只数"第一跳就命中的朝上淋雨面"，32 条足够稳定。 */
    private static final int RAIN_RAYS = 32;
    private static final double RAIN_DIST = 64.0;
    /** 默认每 4 tick 探一次 = 5 Hz。实际值取自配置 probeInterval（2 = 10 Hz）。 */
    private static final int DEFAULT_INTERVAL = 4;

    // ---- 平滑后的对外结果（桥接器只看到这组）----
    private static float envT60 = 0.50f;
    private static float envCut = 6000f;
    private static float envMfp = 8f;
    private static float envOpen = 0.50f;
    /**
     * 可见淋雨面占比 0..1：0=四周全是雨淋不到的墙，1=旷野。
     * 这是雨声强度的物理依据，不是"头顶能不能见天"那种代理量。
     */
    private static Vec3 rainDirection = new Vec3(0, 1, 0);
    private static float envRain = 0.50f;

    private static int tickCount;
    private static Vec3 previousFlightPosition;
    private static LocalPlayer previousFlyer;
    private static long lastLog;

    private RoomProbe() { }

    public static float t60() { return envT60; }
    public static float cutoff() { return envCut; }
    public static float open() { return envOpen; }

    /** 由 MinecraftTickMixin 每 tick 调一次（客户端主线程）。 */
    public static void tick() {
        SkyAudioConfig cfg = SkyAudioMod.getConfig();
        if (cfg == null) return;

        Minecraft mc = Minecraft.getInstance();
        LocalPlayer p = mc.player;
        ClientLevel lvl = mc.level;
        if (p == null || lvl == null) return;

        // 天气状态 1 Hz 独立下发。为什么不能靠"雨声事件有没有来"推断：
        // MC 在洞里/天坑底部会连续几十秒一条雨声事件都不发（它只在玩家
        // 头顶能见到天空时补事件），但天还在下雨。桥接器靠事件判雨停，
        // 就会在洞里反复把雨声关掉；靠 isRaining() 才是事实。
        tickCount++;
        boolean flying = p.getAbilities().flying || p.isFallFlying();
        Vec3 position = p.position();
        Vec3 motion = previousFlyer == p && previousFlightPosition != null
                ? position.subtract(previousFlightPosition) : Vec3.ZERO;
        double speed = motion.length() * 20;
        previousFlightPosition = position;
        previousFlyer = p;
        // Ignore small downward steps and use physical velocity for gravity-driven falls.
        boolean airborne = !p.onGround() && !p.isInWater() && !p.isInLava()
                && !p.onClimbable() && !p.isPassenger();
        double descent = -20.0 * p.getDeltaMovement().y;
        // A normal jump falls about 1.25 blocks from its apex. Blend in only on longer drops.
        double fallWeight = Math.clamp(p.fallDistance - 2.0, 0.0, 1.0);
        double fallWind = airborne ? fallWeight * Math.max(0, descent - 4.0) : 0;
        AtmosEventSender.sendFlightSpeed(flying ? speed : fallWind, p, motion);
        if (!cfg.roomProbe) return;
        if ((tickCount % 20) == 0) {
            try {
                AtmosEventSender.sendWeather(lvl.isRaining(), lvl.getRainLevel(1.0f));
            } catch (Throwable ignored) { }
        }
        int interval = (cfg.probeInterval >= 1 && cfg.probeInterval <= 20)
            ? cfg.probeInterval : DEFAULT_INTERVAL;
        if ((tickCount % interval) != 0) return;

        long t0 = System.nanoTime();
        try {
            probe(lvl, p);
        } catch (Throwable t) {
            // 探针失败绝不能让客户端崩，也不能刷屏
            if (System.currentTimeMillis() - lastLog > 5000) {
                lastLog = System.currentTimeMillis();
                System.err.println("[SkyAudio] 房间探针失败: " + t);
            }
            return;
        }
        float ms = (System.nanoTime() - t0) / 1e6f;

        AtmosEventSender.sendEnv(envT60, envCut, envMfp, envOpen, envRain, rainDirection);

        long now = System.currentTimeMillis();
        if (cfg.emitterDebugLog && now - lastLog > 4000) {
            lastLog = now;
            System.out.println(String.format(java.util.Locale.ROOT,
                "[SkyAudio][diag] ROOMPROBE t60=%.2fs cutoff=%.0fHz mfp=%.1fm open=%.2f rain=%.2f (%.2f ms)",
                envT60, envCut, envMfp, envOpen, envRain, ms));
        }
    }

    private static void probe(ClientLevel lvl, LocalPlayer p) {
        double px = p.getX(), py = p.getEyeY(), pz = p.getZ();

        int hits = 0, escapedFirst = 0, escapedAny = 0;
        double sumFree = 0.0, sumRefl = 0.0, sumRefl2 = 0.0;

        for (int i = 0; i < RAYS; i++) {
            // Fibonacci 球面：均匀、无聚束、完全确定
            double u = 1.0 - 2.0 * (i + 0.5) / RAYS;
            double r = Math.sqrt(Math.max(0.0, 1.0 - u * u));
            double th = i * 2.399963229728653;      // 黄金角
            double dx = r * Math.cos(th);
            double dy = u;
            double dz = r * Math.sin(th);

            double x = px, y = py, z = pz;
            for (int b = 0; b < BOUNCES; b++) {
                Vec3 from = new Vec3(x, y, z);
                Vec3 to = new Vec3(x + dx * MAX_DIST, y + dy * MAX_DIST, z + dz * MAX_DIST);
                BlockHitResult hit = lvl.clip(new ClipContext(from, to,
                        ClipContext.Block.COLLIDER, ClipContext.Fluid.NONE, p));

                if (hit == null || hit.getType() != HitResult.Type.BLOCK) {
                    if (b == 0) escapedFirst++;
                    escapedAny++;
                    break;                          // 射出去了，这条射线的能量没了
                }

                Vec3 hp = hit.getLocation();
                double dist = hp.distanceTo(from);
                if (dist < 1e-4) break;             // 卡在面上，放弃这条

                BlockState st = lvl.getBlockState(hit.getBlockPos());
                float refl = Materials.reflect(st);
                if (refl <= 0f) {
                    // 草/花/藤这类不挡声的方块：穿过去继续走，不记作反射面
                    x = hp.x + dx * 0.05;
                    y = hp.y + dy * 0.05;
                    z = hp.z + dz * 0.05;
                    continue;
                }

                sumFree += dist;
                sumRefl += refl;
                sumRefl2 += (double) refl * refl;
                hits++;

                // 镜面反射；沿法线偏移 2 cm 防止下一次立刻打到同一面
                Direction dir = hit.getDirection();
                double nx = dir.getStepX(), ny = dir.getStepY(), nz = dir.getStepZ();
                double dot = dx * nx + dy * ny + dz * nz;
                dx -= 2.0 * dot * nx;
                dy -= 2.0 * dot * ny;
                dz -= 2.0 * dot * nz;
                double len = Math.sqrt(dx * dx + dy * dy + dz * dz);
                if (len < 1e-6) break;
                dx /= len; dy /= len; dz /= len;

                x = hp.x + nx * 0.02;
                y = hp.y + ny * 0.02;
                z = hp.z + nz * 0.02;
            }
        }

        float t60, cut, mfp, open;
        if (hits == 0) {
            // 全空：开阔天空下没有反射面，按最干处理
            t60 = 0.25f; cut = 8000f; mfp = (float) MAX_DIST; open = 1f;
        } else {
            double m = clamp(sumFree / hits, 1.0, 40.0);
            double refl = clamp(sumRefl / hits, 0.10, 0.995);
            double pEsc = escapedAny / (double) (hits + escapedAny);
            double keep = clamp((1.0 - pEsc) * (sumRefl2 / hits), 0.02, 0.9995);
            // 软限幅到 3s：Sabine 反推在"空石室"上能给出 9s 以上，那是空教堂的
            // 量级；游戏里超过 3s 只会让相邻音效互相糊住，且低频在 FDN 延迟线
            // 频率上长久驻留，听感就是"弹簧音"。
            // 用 3(1-e^-x/3) 而不是直接 min(x,3)：硬夹会让石头、砖、羊毛在超过
            // 阈值后全部压成同一个数，材质区分度就没了；软限幅保持单调递增，
            // 只是增速越来越缓，天花板正好 3s。
            double t60raw = 13.82 / -Math.log(keep) * m / 343.0;
            t60 = (float) clamp(3.0 * (1.0 - Math.exp(-t60raw / 3.0)), 0.10, 3.0);
            // 截止频率：三次方放大材质差异。原式 12000×r² 对石头给出 11.7kHz，
            // 等于高频几乎不衰减，硬墙尾巴会亮成金属感。同样的 r 差异，三次方
            // 才能把"石头 8.3kHz vs 羊毛 4.3kHz"拉开，且整体压到听觉舒适的区间。
            cut = (float) clamp(2500.0 + 6000.0 * refl * refl * refl, 2000.0, 9500.0);
            mfp = (float) m;
            open = escapedFirst / (float) RAYS;
        }

        // 平滑：5 Hz 采样，一阶低通的系数直接决定"走进去多久才听出新空间"。
        //
        // 收敛到 90% 所需的探针次数 n 满足 (1-a)^n < 0.1：
        //   a=0.25 → n≈8 → 1.6 s      （旧值，穿门后混响要拖一秒多才消失）
        //   a=0.40 → n≈5 → 1.0 s      （现在）
        //   aFast=0.75 → n≈2 → 0.4 s  （现在；混响变短时走这条）
        //
        // 为什么敢加快：Fibonacci 球面在静止时读数完全确定，抖动只来自玩家真实位移，
        // 不是采样噪声——那就不该用长平滑去"滤"一个不存在的噪声。
        // 上升（进到更混响的空间）仍走慢档：新出现的长尾音若跟着脚步瞬间长出来，
        // 会显得"声音先于空间"，听感反而不自然。
        float a = 0.40f;
        float aFast = 0.75f;
        envT60 += ((t60 < envT60 * 0.7f ? aFast : a)) * (t60 - envT60);
        // 截止频率比混响时间更直接对应"亮/暗"，跟快一点不会造成尾音忽长忽短。
        envCut += 0.45f * (cut - envCut);
        envMfp += a * (mfp - envMfp);
        envOpen += a * (open - envOpen);
        // 可见淋雨面占比：雨声强弱的物理依据。
        // 平滑系数 0.35（5 Hz → 约 0.45 s）：走近洞口时雨声要跟着脚步连续变强，
        // 跟慢了就变成"走了几米才响一下"，还是跳变。
        float rain = rainSurfaceGain(lvl, p);
        envRain += 0.35f * (rain - envRain);
    }

    /**
     * 可见淋雨面占比 0..1 —— 雨声强度的物理依据。
     *
     * 雨声不是"从天上下来的声音"，是无数雨滴砸在**被雨淋到的地面/水面**上发声。
     * 所以它是分布声源：你能听到多少，取决于从耳朵看出去"直接淋着雨的表面"
     * 占多大立体角。对无限大平面，每个立体角元的贡献相同（面元面积 ∝ r² 与
     * 1/r² 衰减刚好抵消），于是直接数方向比例就够了，不必逐面元积分。
     *
     * 判据三条，缺一不可：
     *   1. 第一跳就命中 —— 中间没有墙，声波能直达；
     *   2. 命中面朝上（direction==UP）—— 雨滴打不到垂直岩壁，天坑四壁不计；
     *   3. 命中的上表面达到该列的降水高度，雨滴能落到这块地面或水面。
     *
     * 于是各场景自然分档：
     *   旷野       下半球全命中             ~1.00
     *   天坑底     坑底计、四壁不计         0.5~0.85（看坑口与坑底比例）
     *   走近洞口   洞口外可见的雨淋地面变大  连续上升
     *   洞内深处   只打到岩壁                ~0.00
     *
     * 为什么不用 Fluid.NONE：Fluid.NONE 会穿过水面打到水底，整片湖（雨打水面
     * 是最响的雨声源之一）会被判成 0。这里必须 Fluid.ANY。
     *
     * 成本：32 次 clip / 探针，5 Hz → 160 次/秒，相对混响探针的 144 次可忽略。
     */
    private static float rainSurfaceGain(ClientLevel lvl, LocalPlayer p) {
        Vec3 eye = p.getEyePosition();
        final int radius = 4;
        BlockPos origin = BlockPos.containing(eye);
        double wet = 0;
        Vec3 directionSum = Vec3.ZERO;
        for (int i = 0; i < RAIN_RAYS; i++) {
            // 同一套 Fibonacci 球面：均匀、确定，站着不动读数不抖
            double u = 1.0 - 2.0 * (i + 0.5) / RAIN_RAYS;
            double r = Math.sqrt(Math.max(0.0, 1.0 - u * u));
            double th = i * 2.399963229728653;
            Vec3 to = eye.add(r * Math.cos(th) * RAIN_DIST,
                              u * RAIN_DIST,
                              r * Math.sin(th) * RAIN_DIST);
            BlockHitResult hr = lvl.clip(new ClipContext(eye, to,
                    ClipContext.Block.COLLIDER, ClipContext.Fluid.ANY, p));
            if (hr.getType() != HitResult.Type.BLOCK) continue;
            if (hr.getDirection() != Direction.UP) continue;
            BlockPos surface = hr.getBlockPos();
            // 高度图指向最上层挡雨方块上方的第一格。石块内部的天空光通常为零。
            if (surface.getY() + 1 < lvl.getHeight(Heightmap.Types.MOTION_BLOCKING, surface)) continue;
            if (Math.abs(surface.getX() - origin.getX()) <= radius
                    && Math.abs(surface.getZ() - origin.getZ()) <= radius
                    && Math.abs(surface.getY() + 1 - eye.y) <= radius) continue;
            wet++;
            directionSum = directionSum.add(r * Math.cos(th), u, r * Math.sin(th));
        }
        // Integrate nearby exposed cells directly so a single tile cannot fall between rays.
        for (int x = origin.getX() - radius; x <= origin.getX() + radius; x++) {
            for (int z = origin.getZ() - radius; z <= origin.getZ() + radius; z++) {
                int top = lvl.getHeight(Heightmap.Types.MOTION_BLOCKING, new BlockPos(x, 0, z));
                if (Math.abs(top - eye.y) > radius || top - 1 >= eye.y) continue;
                Vec3 above = new Vec3(x + 0.5, top + 0.001, z + 0.5);
                BlockHitResult face = lvl.clip(new ClipContext(above, above.add(0, -1.001, 0),
                        ClipContext.Block.COLLIDER, ClipContext.Fluid.ANY, p));
                if (face.getType() != HitResult.Type.BLOCK || face.getLocation().y >= eye.y) continue;
                Vec3 end = face.getLocation().add(0, -0.001, 0);
                BlockHitResult hit = lvl.clip(new ClipContext(eye, end,
                        ClipContext.Block.COLLIDER, ClipContext.Fluid.ANY, p));
                if (hit.getType() != HitResult.Type.BLOCK || hit.getDirection() != Direction.UP
                        || !hit.getBlockPos().equals(new BlockPos(x, top - 1, z))) continue;
                Vec3 delta = hit.getLocation().subtract(eye);
                double distance = delta.length();
                if (distance < 0.001) continue;
                double weight = Math.min(1.0, -delta.y / (distance * distance * distance))
                        * RAIN_RAYS / (4.0 * Math.PI);
                wet += weight;
                directionSum = directionSum.add(delta.scale(weight / distance));
            }
        }
        // 理想值 = 下半球全部命中（RAIN_RAYS/2）
        if (wet > 0) {
            Vec3 mean = directionSum.scale(1.0 / wet);
            double yaw = Math.toRadians(p.getYRot());
            double pitch = Math.toRadians(p.getXRot());
            double right = -mean.x * Math.cos(yaw) - mean.z * Math.sin(yaw);
            double back = mean.x * Math.sin(yaw) - mean.z * Math.cos(yaw);
            rainDirection = new Vec3(right, mean.y * Math.cos(pitch) - back * Math.sin(pitch),
                    back * Math.cos(pitch) + mean.y * Math.sin(pitch));
        } else {
            rainDirection = new Vec3(0, 1, 0);
        }
        return (float) clamp(wet / (RAIN_RAYS * 0.5), 0.0, 1.0);
    }

    private static double clamp(double v, double lo, double hi) {
        return v < lo ? lo : (v > hi ? hi : v);
    }
}
