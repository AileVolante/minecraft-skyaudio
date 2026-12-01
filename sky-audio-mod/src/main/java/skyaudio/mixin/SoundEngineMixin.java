package skyaudio.mixin;

import skyaudio.AtmosEventSender;
import skyaudio.MutedSoundInstance;
import skyaudio.SkyAudioConfig;
import skyaudio.SkyAudioMod;
import skyaudio.SkySoundInstance;
import skyaudio.SoundMatcher;
import net.minecraft.client.Minecraft;
import net.minecraft.client.resources.sounds.SoundInstance;
import net.minecraft.client.sounds.SoundEngine;
import org.spongepowered.asm.mixin.Mixin;
import org.spongepowered.asm.mixin.injection.At;
import org.spongepowered.asm.mixin.injection.Inject;
import org.spongepowered.asm.mixin.injection.ModifyVariable;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfo;
import org.spongepowered.asm.mixin.injection.callback.CallbackInfoReturnable;

/**
 * 拦截 SoundEngine.play(SoundInstance)，把命中的音效换成「天空版」包装实例。
 *
 * 26.3 是非混淆版本，直接用 Mojang 原名：
 *   method = "play"，参数 SoundInstance，返回 PlayResult
 */
@Mixin(SoundEngine.class)
public abstract class SoundEngineMixin {

    @ModifyVariable(
        method = "play(Lnet/minecraft/client/resources/sounds/SoundInstance;)Lnet/minecraft/client/sounds/SoundEngine$PlayResult;",
        at = @At("HEAD"),
        argsOnly = true
    )
    private SoundInstance skyaudio$liftToSky(SoundInstance original) {
        original = MutedSoundInstance.originalOf(original);
        if (original == null) return null;

        SkyAudioConfig cfg = SkyAudioMod.getConfig();
        if (cfg == null) return original;

        try {
            // Atmos 动态对象模式：命中即发 UDP 事件，并可选静音原 MC 播放
            if (cfg.emitAtmosEvents && AtmosEventSender.isEnabled()
                && SoundMatcher.shouldEmit(original, cfg)) {

                // 桥接器失联时放行原声：UDP 单向发送在 Windows 上不会报错，
                // 若继续静音原声，白名单内的音效（方块破坏、脚步）会直接消失，
                // 白名单外的（蝙蝠、玩家攻击）却正常，症状极难定位。
                if (!AtmosEventSender.bridgeAlive()) {
                    return original;
                }

                // relative 音效（自己的脚步、物品栏、UI）坐标恒为 (0,0,0)，没有世界方位。
                // 送进 Atmos 会被固定渲染在正前方，比原声更糟，所以默认挡在门外。
                if (!cfg.emitRelative && isRelativeSafe(original)) {
                    return original;
                }

                // 距离闸门：超出桥接器会丢弃的，就别静音原声。
                // 两边各判各的会出空洞——mod 静音、桥接器丢弃，结果两头都不响。
                // 实测雷声在 19.9/75/88/124 格，大部分 Thunder 当时是彻底没声的。
                if (isBeyondEmitRange(original, cfg)) {
                    return original;
                }

                return AtmosEventSender.send(original, cfg.muteOriginal);
            }

            // 旧模式：抬 Y hack（OpenAL 平面定位）
            if (!SoundMatcher.shouldLift(original, cfg)) return original;

            SkySoundInstance wrapped = new SkySoundInstance(original, cfg);
            if (cfg.debugLog) {
                String id = original.getIdentifier() == null
                    ? "?" : original.getIdentifier().toString();
                System.out.println("[SkyAudio] 抬高 -> " + id
                    + "  Y:" + original.getY() + "->" + wrapped.getY());
            }
            return wrapped;
        } catch (Throwable t) {
            // 音频路径不能抛异常，否则整个声音线程挂掉
            System.err.println("[SkyAudio] 包装失败，回退原实例: " + t.getMessage());
            return original;
        }
    }

    /** 取 isRelative()，任何异常都当作 false（不影响正常播放）。 */
    private static boolean isRelativeSafe(SoundInstance inst) {
        try {
            return inst.isRelative();
        } catch (Throwable t) {
            return false;
        }
    }

    @ModifyVariable(method = "stop(Lnet/minecraft/client/resources/sounds/SoundInstance;)V",
                    at = @At("HEAD"), argsOnly = true)
    private SoundInstance skyaudio$stop(SoundInstance inst) {
        SoundInstance playback = AtmosEventSender.playbackInstance(inst);
        AtmosEventSender.sendStop(inst);
        return playback;
    }

    @ModifyVariable(method = "isActive", at = @At("HEAD"), argsOnly = true)
    private SoundInstance skyaudio$activeInstance(SoundInstance inst) {
        return AtmosEventSender.playbackInstance(inst);
    }

    @Inject(method = "play(Lnet/minecraft/client/resources/sounds/SoundInstance;)Lnet/minecraft/client/sounds/SoundEngine$PlayResult;",
            at = @At("RETURN"))
    private void skyaudio$discardFailedPlay(SoundInstance inst, CallbackInfoReturnable<SoundEngine.PlayResult> ci) {
        if (ci.getReturnValue() == SoundEngine.PlayResult.NOT_STARTED) AtmosEventSender.sendStop(inst);
    }

    /**
     * 全停（切维度、退出世界、重载资源）：一次性把所有登记过的循环音效通知掉。
     *
     * stopAll 是直接 clear 各个 map，不会逐个调用 stop(SoundInstance)，
     * 所以上面那个 @Inject 在这里不会触发，必须单独拦。
     */
    @Inject(method = "stopAll()V", at = @At("HEAD"))
    private void skyaudio$notifyStopAll(CallbackInfo ci) {
        try {
            AtmosEventSender.sendStopAll();
        } catch (Throwable ignored) { }
    }

    /**
     * 超出发送距离就放行原声（不送 Atmos、也不静音）。
     *
     * 拿不到玩家时返回 true：`send()` 在没有玩家的情况下会退化成**世界坐标**，
     * 那些事件到桥接器那边距离几百格，必然被丢弃；而原声又被静音，
     * 等于白丢。日志里那 6280 条 `trial_spawner @(270,...)` 就是这么来的。
     */
    private static boolean isBeyondEmitRange(SoundInstance inst, SkyAudioConfig cfg) {
        try {
            var p = Minecraft.getInstance().player;
            if (p == null) return true;
            double lim = (cfg.emitterMaxDist > 0.5 && cfg.emitterMaxDist < 256.0)
                ? cfg.emitterMaxDist : 20.0;
            double dx = inst.getX() - p.getX();
            double dy = inst.getY() - p.getEyeY();
            double dz = inst.getZ() - p.getZ();
            return (dx * dx + dy * dy + dz * dz) > lim * lim;
        } catch (Throwable t) {
            return false;   // 取不到坐标就别拦，宁可多发一条，也不能凭空静音
        }
    }
}
