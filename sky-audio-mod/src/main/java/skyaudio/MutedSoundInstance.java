package skyaudio;

import net.minecraft.client.resources.sounds.Sound;
import net.minecraft.client.resources.sounds.SoundInstance;
import net.minecraft.client.resources.sounds.TickableSoundInstance;
import net.minecraft.client.sounds.WeighedSoundEvents;
import net.minecraft.client.sounds.SoundManager;
import net.minecraft.resources.Identifier;
import net.minecraft.sounds.SoundSource;

/**
 * 只做一件事：把原 MC 播放静音（getVolume=0），其余全部转发。
 *
 * 用途：Atmos 动态对象模式下，音效已由 Python 桥接器用真实音效经 Atmos 播放，
 * 原 OpenAL 播放必须静音，否则会双重发声。位置不改动——定位完全交给 Atmos 对象。
 */
public class MutedSoundInstance implements SoundInstance {

    private final SoundInstance delegate;

    public MutedSoundInstance(SoundInstance delegate) {
        this.delegate = delegate;
    }

    public static SoundInstance originalOf(SoundInstance inst) {
        return inst instanceof MutedSoundInstance muted ? muted.delegate : inst;
    }

    /**
     * 包装入口：委托对象是可 tick 的声音时必须用能转发 tick 的子类。
     *
     * SoundEngine.play 只在实例本身 instanceof TickableSoundInstance 时把它放进
     * tickingSounds。统一包成普通静音实例，矿车、唱片机、信标、熔炉这类声音就再也
     * 不会被 tick——位置不跟、loop 永不结束，实例一直占着声道。
     */
    public static SoundInstance wrap(SoundInstance delegate) {
        if (delegate instanceof TickableSoundInstance t) {
            return new MutedTickable(delegate, t);
        }
        return new MutedSoundInstance(delegate);
    }

    /** 只加 tick/isStopped 转发，其余全部沿用父类的静音 + 委托。 */
    private static final class MutedTickable extends MutedSoundInstance
            implements TickableSoundInstance {

        private final TickableSoundInstance tickable;

        MutedTickable(SoundInstance delegate, TickableSoundInstance tickable) {
            super(delegate);
            this.tickable = tickable;
        }

        @Override
        public void tick() { tickable.tick(); }

        @Override
        public boolean isStopped() { return tickable.isStopped(); }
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
    public boolean isRelative() { return delegate.isRelative(); }

    @Override
    public int getDelay() { return delegate.getDelay(); }

    @Override
    public float getVolume() { return 0.0f; }   // 关键：静音原播放

    @Override
    public float getPitch() { return delegate.getPitch(); }

    @Override
    public double getX() { return delegate.getX(); }

    @Override
    public double getY() { return delegate.getY(); }

    @Override
    public double getZ() { return delegate.getZ(); }

    @Override
    public Attenuation getAttenuation() { return delegate.getAttenuation(); }

    @Override
    public boolean canStartSilent() { return delegate.isLooping() || delegate.canStartSilent(); }

    @Override
    public boolean canPlaySound() { return delegate.canPlaySound(); }
}
