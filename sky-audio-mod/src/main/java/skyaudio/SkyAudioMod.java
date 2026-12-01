package skyaudio;

import net.fabricmc.api.ClientModInitializer;

/**
 * Sky Audio 入口。持有全局配置单例。
 */
public final class SkyAudioMod implements ClientModInitializer {

    private static SkyAudioConfig config;

    public static SkyAudioConfig getConfig() {
        return config;
    }

    @Override
    public void onInitializeClient() {
        config = SkyAudioConfig.load();
        System.out.println("[SkyAudio] 已加载，enabled=" + config.enabled
            + " skyHeight=" + config.skyHeight
            + " (config/skyaudio.properties)");
        if (config.emitAtmosEvents) {
            AtmosEventSender.init(config.emitterHost, config.emitterPort);
            // 先建好存活探测，再拉桥接器：桥接器起来之前 watchdog 会判失联，
            // mod 选择放行原声，所以启动那两秒玩家听到的是原版音频，不会静音。
            BridgeLauncher.start(config);
        } else {
            System.out.println("[SkyAudio] Atmos UDP 发射未启用（emitAtmosEvents=false）");
        }
    }
}
