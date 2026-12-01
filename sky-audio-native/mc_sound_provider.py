"""
name: Minecraft Sound Provider
version: 0.3.0
updated: 2026-11-28
changelog: 见仓库根 CHANGELOG.md

把 MC 音效标识符（block.stone.hit / entity.zombie.hurt / weather.rain）
通过 assets/sounds.json 映射到真实资源文件（step/stone1.ogg / mob/zombie/hurt1.ogg），
再用 ffmpeg 解码为 48kHz float32 单声道样本。

不依赖 numpy/soundfile —— 用系统已有 ffmpeg。
"""
import json
import os
import re
import struct
import subprocess
import sys
import threading

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MC_ROOT = os.path.join(os.path.expanduser("~"), "AppData", "Roaming", ".minecraft")
ASSETS = os.path.join(MC_ROOT, "assets")
INDEX = os.path.join(ASSETS, "indexes", "34.json")
OBJECTS = os.path.join(ASSETS, "objects")
SOUNDS_JSON_SHA = "7975165ad4a3c0cb3c05078b914eac0f2c3b5f5f"
SOUNDS_JSON = os.path.join(OBJECTS, SOUNDS_JSON_SHA[:2], SOUNDS_JSON_SHA)

# ffmpeg: 优先系统 PATH，回退到 Shutter Encoder 自带
FFMPEG = None
for _cand in (
    "ffmpeg",
    r"C:\Program Files\Shutter Encoder\Library\ffmpeg.exe",
    r"C:\Program Files (x86)\CNTV\CBox\bin\ffmpeg.exe",
):
    if _cand == "ffmpeg":
        try:
            subprocess.run(["ffmpeg", "-version"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=2)
            FFMPEG = "ffmpeg"
            break
        except Exception:
            continue
    elif os.path.isfile(_cand):
        FFMPEG = _cand
        break

RATE = 48000


def _norm_event(s):
    """从 mod 发来的各种形式提取事件 id：block.stone.hit1 -> block.stone.hit"""
    s = s.lower().replace("minecraft:", "")
    s = s.replace("sounds/", "").replace(".ogg", "")
    s = s.replace("/", ".")
    parts = [p for p in s.split(".") if p]
    # 去掉词尾数字：hit1 -> hit, hurt2 -> hurt, rain1 -> rain
    if parts:
        parts[-1] = re.sub(r"\d+$", "", parts[-1])
        parts = [p for p in parts if p]
    return ".".join(parts)


class SoundProvider:
    def __init__(self):
        self.index = {}
        self.sounds = {}          # event id -> {"sounds":[...], ...}
        self.cache = {}           # logical key -> list[float]
        self.lock = threading.Lock()
        self._load()

    def _load(self):
        try:
            with open(INDEX, encoding="utf-8") as f:
                self.index = json.load(f).get("objects", {})
        except Exception as e:
            print("[SoundProvider] index load failed: %s" % e)
            return
        try:
            with open(SOUNDS_JSON, encoding="utf-8") as f:
                self.sounds = json.load(f)
            print("[SoundProvider] loaded %d sound events, %d assets, ffmpeg=%s" %
                  (len(self.sounds), len(self.index), FFMPEG))
        except Exception as e:
            print("[SoundProvider] sounds.json load failed: %s" % e)

    @staticmethod
    def obj_path(sha):
        return os.path.join(OBJECTS, sha[:2], sha)

    def resolve(self, sound_path):
        """返回 (logical_key, variants列表)。

        mod 发来的是 Sound.getPath() —— FileToIdConverter.idToFile 的结果，
        通常是文件型 identifier（如 minecraft:sounds/step/stone1.ogg 或 minecraft:block/stone/hit1）。
        优先当文件路径直接查 index；查不到再走 sounds.json 事件映射。
        """
        # 0) 优先：mod 发来的可能就是资源文件路径，直接查 index
        p0 = sound_path.lower().replace("minecraft:", "")
        direct = []
        if "/" in p0:
            cand = p0 if p0.startswith("minecraft/") else "minecraft/" + p0
            if not cand.startswith("minecraft/sounds/"):
                cand = "minecraft/sounds/" + cand[len("minecraft/"):]
            if cand.endswith(".ogg"):
                direct.append(cand)
            else:
                direct.append(cand + ".ogg")
        # 点分隔形式：block.stone.hit1 -> block/stone/hit1.ogg
        if "." in p0:
            rel = p0.replace(".", "/")
            direct.append("minecraft/sounds/" + rel + ".ogg")
        for k in direct:
            if k in self.index:
                return k, [k]

        ev = _norm_event(sound_path)
        if ev in self.sounds:
            variants = self.sounds[ev].get("sounds", [])
        else:
            # 去掉尾部动作词再试：block.stone.hit -> block.stone
            variants = []
            for key in self.sounds:
                if key == ev or key.startswith(ev + "."):
                    variants.extend(self.sounds[key].get("sounds", []))
            if not variants and "." in ev:
                stem = ev.rsplit(".", 1)[0]
                if stem in self.sounds:
                    variants = self.sounds[stem].get("sounds", [])
            if not variants:
                # 严格模式：宁可 MISS 也不猜。
                # 旧版这里按"主语名词"模糊兜底，而主语取的是最后一段（动作词），
                # 结果 block.dirt.break 被匹配到 block.amethyst_block.break ——
                # 挖泥土出紫水晶破音。错声音比没声音难查得多，所以彻底删掉猜测。
                return None, []

        # variants 形如 "step/stone1" 或 {"name":"...", "weight":...}
        names = []
        for v in variants:
            if isinstance(v, dict):
                v = v.get("name", "")
            if v:
                names.append(v)
        # 转成 logical key
        keys = []
        for n in names:
            k = n if n.startswith("minecraft/") else "minecraft/sounds/" + n
            if not k.endswith(".ogg"):
                k += ".ogg"
            if k in self.index:
                keys.append(k)
        return (keys[0] if keys else None), keys

    def decode(self, sound_path, variant=None, max_cache=256):
        """返回 (samples:list[float], asset_key:str) 或 (None, None)。
        variant: 可选的变体索引（0/1/2...），不传用第一个。"""
        primary, keys = self.resolve(sound_path)
        if not keys:
            return None, None
        key = keys[variant % len(keys)] if variant is not None else keys[0]
        with self.lock:
            if key in self.cache:
                return self.cache[key], key
        sha = self.index[key].get("hash")
        op = self.obj_path(sha) if sha else ""
        if not op or not os.path.isfile(op) or not FFMPEG:
            return None, None
        try:
            cmd = [FFMPEG, "-v", "error", "-i", op,
                   "-f", "f32le", "-ac", "1", "-ar", str(RATE), "-"]
            r = subprocess.run(cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, timeout=10)
            if r.returncode != 0 or not r.stdout:
                return None, None
            n = len(r.stdout) // 4
            samples = list(struct.unpack("<%df" % n, r.stdout[:n * 4]))
            if not samples:
                return None, None
            with self.lock:
                if len(self.cache) >= max_cache:
                    for k in list(self.cache.keys())[:max_cache // 2]:
                        del self.cache[k]
                self.cache[key] = samples
            return samples, key
        except Exception:
            return None, None


def selftest():
    sp = SoundProvider()
    tests = [
        "minecraft:block.stone.hit1",
        "minecraft:block.stone.step1",
        "minecraft:block.amethyst.step1",
        "minecraft:block.dirt.break1",
        "minecraft/sounds/ambient/weather/rain1.ogg",
        "minecraft:entity.zombie.hurt1",
        "minecraft:lightning_bolt.thunder1",
        "minecraft:block.grass.step1",
    ]
    for t in tests:
        s, key = sp.decode(t)
        if s:
            ev = _norm_event(t)
            print("  OK  %-42s [%s] -> %-48s %d samples (%.2fs)" %
                  (t, ev, key, len(s), len(s) / RATE))
        else:
            print("  MISS %-42s [%s]" % (t, _norm_event(t)))


if __name__ == "__main__":
    selftest()
