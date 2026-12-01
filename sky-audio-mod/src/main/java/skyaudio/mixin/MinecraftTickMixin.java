package skyaudio.mixin;

import skyaudio.ActiveLoops;
import skyaudio.RoomProbe;
import net.minecraft.client.Minecraft;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;

/**
 * 每 tick 驱动一次房间探针，以及循环音效的遮挡刷新。
 *
 * 为什么挂在 Minecraft.tick 而不是自己的线程：射线要读客户端世界的方块状态，
 * 主线程读最安全（另起线程读 ClientLevel 属于数据竞争，偶发 ConcurrentModification）。
 * 探针自身有 5 Hz 节流，tick 只是"问一次要不要跑"，开销可以忽略。
 *
 * 26.3 是非混淆版本，直接写方法名：tick()V。
 */
@Mixin(Minecraft.class)
public abstract class MinecraftTickMixin {

    @Inject(method = "tick()V", at = @At("TAIL"))
    private void skyaudio$probeRoom(CallbackInfo ci) {
        RoomProbe.tick();
        // 循环音效的遮挡跟随：0.1.3 只在起播时算一次，长音因此永远不变闷。
        // 本类内部有数量/距离/频率三重预算，空闲时几乎零开销。
        ActiveLoops.tick();
    }
}
