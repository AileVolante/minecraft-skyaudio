package skyaudio;

import net.minecraft.client.resources.sounds.Sound;
import net.minecraft.client.resources.sounds.SoundInstance;
import net.minecraft.client.sounds.WeighedSoundEvents;
import net.minecraft.client.sounds.SoundManager;
import net.minecraft.resources.Identifier;
import net.minecraft.sounds.SoundSource;

/**
 * 委托型 SoundInstance：包住原始实例，只改三件事——
 *   1) getY()            -> 抬到玩家头顶 skyHeight 格
 *   2) isRelative()      -> false（让 Y 进入空间化计算）
 *   3) getAttenuation()  -> NONE（避免声源太远被衰减掉）
 * 其余方法全部转发给被包装的原实例。
 */
public final class SkySoundInstance implements SoundInstance {

    private final SoundInstance delegate;
    private final SkyAudioConfig config;
    private final double liftedY;
    private final double liftX;
    private final double liftZ;

    public SkySoundInstance(SoundInstance delegate, SkyAudioConfig config) {
        this.delegate = delegate;
        this.config = config;
        // 关键：声源位置用「原始声源的 X/Z + 玩家头顶的 Y」。
        // 对于 relative 的雨声，原始 X/Z 就是玩家坐标附近，直接用即可。
        this.liftX = delegate.getX();
        this.liftZ = delegate.getZ();
        this.liftedY = delegate.getY() + config.skyHeight;
    }

    @Override
    public Identifier getIdentifier() { return delegate.getIdentifier(); }

    @Override
    public WeighedSoundEvents getOrResolve(SoundManager manager) { return delegate.getOrResolve(manager); }

    @Override
    public Sound getSound() { return delegate.getSound(); }

    @Override
    public WeighedSoundEvents getSoundEvent() { return delegate.getSoundEvent(); }

    @Override
    public SoundSource getSource() { return delegate.getSource(); }

    @Override
    public boolean isLooping() { return delegate.isLooping(); }

    @Override
    public boolean isRelative() {
        return config.forceNonRelative ? false : delegate.isRelative();
    }

    @Override
    public int getDelay() { return delegate.getDelay(); }

    @Override
    public float getVolume() {
        // Atmos 模式：静音原 MC 播放，由 Python 桥接器用真实音效经 Atmos 动态对象播放
        return config.emitAtmosEvents && config.muteOriginal ? 0.0f : delegate.getVolume();
    }

    @Override
    public float getPitch() { return delegate.getPitch(); }

    @Override
    public double getX() { return liftX; }

    @Override
    public double getY() { return liftedY; }

    @Override
    public double getZ() { return liftZ; }

    @Override
    public Attenuation getAttenuation() {
        return config.forceAttenuationNone ? Attenuation.NONE : delegate.getAttenuation();
    }

    @Override
    public boolean canStartSilent() { return delegate.canStartSilent(); }

    @Override
    public boolean canPlaySound() { return delegate.canPlaySound(); }
}
