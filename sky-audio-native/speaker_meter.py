"""
name: 5.1.4 Speaker Meter (virtual)
version: 0.1.0
updated: 2026-11-28
changelog: 见仓库根 CHANGELOG.md

为什么需要它：
  WASAPI loopback 实测抓不到 Spatial Audio 对象流（普通共享流能抓到，对象流 801 包全 silent），
  所以无法在 Windows 侧直接量到"功放收到的第 N 声道电平"。
  这个工具在渲染前做等价测量：对象在球面上的方向 -> 各喇叭的增益分布 -> 能量占比。
  它验证的是"我们要求声音从哪来"这件事算得对不对，配合真机听感构成完整证据链。

坐标约定（与 mod/bridge 一致）：x 右为正，y 上为正，z 后为正（正前方 = -z）。
喇叭布局：5.1.4 = FL FR C LFE BL BR SL SR + TFL TFR TBL TBR。

用法：
  python speaker_meter.py                    # 打印预设位置的声道分布
  python speaker_meter.py --assert           # 断言模式，退出码非 0 表示定位逻辑有问题
  python speaker_meter.py --json out.json    # 落盘结果
"""
import argparse
import json
import math
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# (名称, 方位角°, 仰角°)  方位角：0=正前，+90=正右，±180=正后
SPEAKERS = [
    ("FL",  -30.0,  0.0),
    ("FR",   30.0,  0.0),
    ("C",     0.0,  0.0),
    ("BL", -110.0,  0.0),
    ("BR",  110.0,  0.0),
    ("SL",  -90.0,  0.0),
    ("SR",   90.0,  0.0),
    ("TFL", -30.0, 45.0),
    ("TFR",  30.0, 45.0),
    ("TBL",-110.0, 45.0),
    ("TBR", 110.0, 45.0),
]

HEIGHT = ("TFL", "TFR", "TBL", "TBR")
FRONT = ("FL", "FR", "C")
SURROUND = ("BL", "BR", "SL", "SR")


def to_unit(x, y, z):
    """Atmos 坐标 -> 单位向量（前 = -z）。"""
    n = math.sqrt(x * x + y * y + z * z)
    if n < 1e-9:
        return (0.0, 0.0, -1.0)      # 原点视为正前方，避免 NaN
    return (x / n, y / n, z / n)


def speaker_unit(az_deg, el_deg):
    az = math.radians(az_deg)
    el = math.radians(el_deg)
    # 方位角 0 指向 -z，+90 指向 +x
    x = math.cos(el) * math.sin(az)
    z = -math.cos(el) * math.cos(az)
    y = math.sin(el)
    return (x, y, z)


SPK_VEC = {name: speaker_unit(az, el) for name, az, el in SPEAKERS}


def gains(x, y, z, sharpness=6.0, rel_threshold=0.30):
    """方向能量分配：权重 = cos(夹角)^sharpness，裁掉弱喇叭后归一化到能量和 1。

    为什么不用纯余弦加权：5.1.4 有 4 只顶置喇叭，正前方的对象虽然每只顶置只有一点点，
    但 4 只加起来会累积成 5% 的"泄漏"，真 VBAP 三角剖分不会这样。
    这里用相对阈值（< 最大权重的 30% 直接归零）模拟"只落在所在三角内"的行为：
      头顶 -> 4 只顶置权重相等，全部保留，各 25%
      正前 -> C/FL/FR 保留，顶置被裁掉，泄漏 0%
      左后 -> BL/SL 保留，TBL 裁掉
    """
    u = to_unit(x, y, z)
    raw = {}
    for name, v in SPK_VEC.items():
        dot = max(0.0, u[0] * v[0] + u[1] * v[1] + u[2] * v[2])
        raw[name] = dot ** sharpness
    peak = max(raw.values()) if raw else 0.0
    if peak <= 1e-12:
        return {k: 0.0 for k in raw}
    raw = {k: (v if v >= peak * rel_threshold else 0.0) for k, v in raw.items()}
    total = sum(v * v for v in raw.values())
    if total <= 1e-12:
        return {k: 0.0 for k in raw}
    return {k: (v * v / total) for k, v in raw.items()}


def dbfs(p):
    return -120.0 if p <= 1e-12 else 10.0 * math.log10(p)


PRESETS = [
    ("头顶正上方 (0,2,0)",        0.0,  2.0,  0.0),
    ("正前方 2 格 (0,0,-2)",      0.0,  0.0, -2.0),
    ("正下方 (0,-2,0)",           0.0, -2.0,  0.0),
    ("右侧 (2,0,0)",              2.0,  0.0,  0.0),
    ("左侧 (-2,0,0)",            -2.0,  0.0,  0.0),
    ("正后方 (0,0,2)",            0.0,  0.0,  2.0),
    ("左后方 (-1.4,0,1.4)",      -1.4,  0.0,  1.4),
    ("右后方 (1.4,0,1.4)",        1.4,  0.0,  1.4),
    ("右前上方 (1.4,1.4,-1.4)",   1.4,  1.4, -1.4),
    ("左后上方 (-1.4,1.4,1.4)",  -1.4,  1.4,  1.4),
]


def group_share(g, names):
    return sum(g.get(n, 0.0) for n in names)


def show(rows):
    hdr = "%-24s" % "位置"
    for name, _, _ in SPEAKERS:
        hdr += "%6s" % name
    print(hdr)
    print("-" * len(hdr))
    for label, x, y, z in rows:
        g = gains(x, y, z)
        line = "%-24s" % label
        for name, _, _ in SPEAKERS:
            line += "%6.0f" % (g.get(name, 0.0) * 100)
        print(line)
    print("\n单位：该声道占该音效总能量的百分比（同列相加 = 100）")


def audio_meter(sound_path, pos_str):
    """用真实解码样本算每只喇叭的 dBFS：总 RMS × 该声道幅度增益。"""
    from mc_sound_provider import SoundProvider, RATE

    try:
        x, y, z = [float(v) for v in pos_str.split(",")]
    except Exception:
        print("位置格式应为 x,y,z，例如 0,2,0")
        return 2

    sp = SoundProvider()
    samples, key = sp.decode(sound_path)
    if not samples:
        print("解码失败: %s（确认资源索引与 ffmpeg 可用）" % sound_path)
        return 2

    rms = math.sqrt(sum(s * s for s in samples) / len(samples))
    total_db = 20.0 * math.log10(rms) if rms > 0 else -120.0
    g = gains(x, y, z)

    print("音效   : %s" % sound_path)
    print("资源   : %s" % key)
    print("时长   : %.2f s" % (len(samples) / float(RATE)))
    print("总电平 : %.1f dBFS（单声道源，未计音量）" % total_db)
    print("位置   : (%g, %g, %g)" % (x, y, z))
    print()
    print("%-6s %10s %8s" % ("声道", "dBFS", "能量%"))
    print("-" * 28)
    for name, _, _ in SPEAKERS:
        e = g.get(name, 0.0)
        amp = math.sqrt(e)
        db = 20.0 * math.log10(rms * amp) if rms * amp > 1e-12 else -120.0
        print("%-6s %10.1f %8.0f" % (name, db, e * 100))

    print()
    print("顶置组 %5.1f%%  前方组 %5.1f%%  环绕组 %5.1f%%" % (
        group_share(g, HEIGHT) * 100, group_share(g, FRONT) * 100,
        group_share(g, SURROUND) * 100))
    return 0


def run_assert():
    """核心断言：位置 -> 声道组。任何一条失败都说明坐标或布局算错了。"""
    fails = []

    def chk(name, cond, detail):
        print("  %s %-40s %s" % ("PASS" if cond else "FAIL", name, detail))
        if not cond:
            fails.append(name)

    print("=== 定位断言 ===")
    g = gains(0, 2, 0)
    chk("头顶 -> 顶置声道 >80%", group_share(g, HEIGHT) > 0.80,
        "%.0f%%" % (group_share(g, HEIGHT) * 100))
    chk("头顶 -> 前方声道 <2%", group_share(g, FRONT) < 0.02,
        "%.1f%%" % (group_share(g, FRONT) * 100))
    chk("头顶 -> 环绕声道 <20%", group_share(g, SURROUND) < 0.20,
        "%.0f%%" % (group_share(g, SURROUND) * 100))

    g = gains(0, 0, -2)
    chk("正前 -> 前方声道 >85%", group_share(g, FRONT) > 0.85,
        "%.0f%%" % (group_share(g, FRONT) * 100))
    chk("正前 -> 顶置声道 ≈0", group_share(g, HEIGHT) < 0.01,
        "%.1f%%" % (group_share(g, HEIGHT) * 100))

    g = gains(-1.4, 0, 1.4)
    chk("左后 -> BL 最大", max(g, key=g.get) in ("BL", "SL"),
        max(g, key=g.get) + " %.0f%%" % (g[max(g, key=g.get)] * 100))
    chk("左后 -> 右声道 <5%",
        g["FR"] + g["BR"] + g["SR"] + g["TFR"] + g["TBR"] < 0.05,
        "%.1f%%" % ((g["FR"] + g["BR"] + g["SR"] + g["TFR"] + g["TBR"]) * 100))

    g = gains(2, 0, 0)
    chk("右侧 -> 右声道 >90%",
        g["FR"] + g["BR"] + g["SR"] + g["TFR"] + g["TBR"] > 0.90,
        "%.0f%%" % ((g["FR"] + g["BR"] + g["SR"] + g["TFR"] + g["TBR"]) * 100))

    g = gains(-2, 0, 0)
    chk("左侧 -> 左声道 >90%",
        g["FL"] + g["BL"] + g["SL"] + g["TFL"] + g["TBL"] > 0.90,
        "%.0f%%" % ((g["FL"] + g["BL"] + g["SL"] + g["TFL"] + g["TBL"]) * 100))

    # 头顶 vs 面前：能量分布必须显著不同（这是用户最初的核心诉求）
    gt, gf = gains(0, 2, 0), gains(0, 0, -2)
    diff = sum(abs(gt[k] - gf[k]) for k in gt) / 2.0
    chk("头顶与面前分布差异 >80%", diff > 0.80, "%.0f%%" % (diff * 100))

    # 半径无关性：同一方向远近不同，分布应一致（位置被 clamp 到方向壳，这是设计）
    g1, g2 = gains(0, 1, 0), gains(0, 2, 0)
    same = sum(abs(g1[k] - g2[k]) for k in g1) / 2.0
    chk("同方向不同距离分布一致", same < 1e-9, "差 %.2e" % same)

    print("\n=== %s ===" % ("全部通过" if not fails else "失败 %d 项" % len(fails)))
    return 1 if fails else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--assert", dest="do_assert", action="store_true")
    ap.add_argument("--json", default="")
    ap.add_argument("--audio", default="", help="用真实音效解码后计算各声道 dBFS")
    ap.add_argument("--pos", default="0,2,0", help="配合 --audio 的位置 x,y,z")
    args = ap.parse_args()

    if args.do_assert:
        return run_assert()

    if args.audio:
        return audio_meter(args.audio, args.pos)

    show(PRESETS)

    if args.json:
        out = []
        for label, x, y, z in PRESETS:
            g = gains(x, y, z)
            out.append({"label": label, "pos": [x, y, z],
                        "share_pct": {k: round(v * 100, 1) for k, v in g.items()},
                        "height_pct": round(group_share(g, HEIGHT) * 100, 1),
                        "front_pct": round(group_share(g, FRONT) * 100, 1),
                        "surround_pct": round(group_share(g, SURROUND) * 100, 1)})
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print("JSON -> %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
