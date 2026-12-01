"""
name: Atmos Reverb Bed (FDN)
version: 0.2.0
updated: 2026-11-28
changelog: 见仓库根 CHANGELOG.md

为什么是"床"而不是"对象"：
  Dolby Atmos 渲染器只做对象定位与 HRTF，不带混响。混响尾是弥散场，
  用单个对象发声会被听成"前方多了一个小喇叭"。7.1.4 静态床本身就是
  固定扬声器位置，正是扩散尾该待的地方（Wwise/FMOD 的 room reverb 同理）。

为什么单声道：
  11 路独立尾音 = 11 倍算力，纯 Python 扛不住。这里做一路尾音、按 4 组
  交叉分配（每组 2 条延迟线求和），组间已部分去相关；11 路床再按组复用
  同一份样本，写缓冲只需要 memmove。听感上仍是"整个房间在响"。

为什么延迟线都 > 最大块长：
  8 条线最短 1123 样本，远大于每帧 480 样本。以后若改成块处理（list 切片
  一次算一整块），块内不会出现反馈自依赖，算法不用重写。

"房间大小"怎么来的：
  尺寸 = 早期反射时间 × 衰减时间 × 高频吸收。前两项分别由 scale（延迟线
  整体缩放）与 t60 决定，第三项由 cutoff 决定。三条一起改，耳朵才会听出
  "换了个空间"，只改 T60 会像"同一个房间把尾巴拉长"。
"""
import math

RATE = 48000

# 8 条延迟线（样本数，互质避免模态重合）。1123~2203 = 23.4~45.9ms，
# scale=1.0 时正好覆盖"小石屋/走廊/洞穴"的早期反射密度范围。
_BASE_LINES = (1123, 1277, 1423, 1567, 1723, 1879, 2017, 2203)

# 延迟线最大可放大倍数（缓冲按此上限预分配，缩放不动内存）
MAX_SCALE = 1.35

# 4 个输出组：每组 2 条线求和。组间相位不同，避免 11 路床完全同相。
GROUPS = 4

# 床 -> 组 的分配（7 耳平面 + 4 顶置）。顶置不集中在同一组，
# 否则头顶的尾音会和侧环绕完全同相，听起来像"天花板一只喇叭"。
BED_GROUP = {
    "L": 0, "R": 1, "C": 0,
    "Lss": 2, "Rss": 3, "Lrs": 2, "Rrs": 3,
    "Ltf": 0, "Rtf": 1, "Ltr": 2, "Rtr": 3,
}

# 注入量：干声同时注入 8 条线。取 1/sqrt(8) 让注入总能量与干声相等
# （8 条线各得 x，总能量 8x²；x=A/sqrt(8) 时 8x²=A²）。
# 实测注 0.25 时整体尾音比干声低 33dB，听不出"空间"；改成能量守恒后
# 再由桥接器的 --reverb-gain 定最终电平（默认调到约 -18dB，见 bridge）。
INJECT = 1.0 / 8 ** 0.5

# 两套房间预设。参数含义：
#   scale    延迟线缩放（0.4~1.35），决定"早期反射有多早" = 空间尺度
#   t60      衰减时间（秒），决定"空间有多大、多空"
#   cutoff   尾音高频阻尼（Hz），越大越"硬"（石头/瓷砖），越小越"闷"（土洞/大厅）
#   predelay 预延迟（秒），拉开干声与第一次反射的距离，防止尾音糊住瞬态
#   send     干声送进混响的基础比例（近处还会再乘距离系数）
#   gain     尾音进静态床的总增益（实测校准，见文件末尾 _calibrate）
ROOM_PRESETS = {
    "small": {
        "label": "小石屋（约 3×3×3，硬墙、尾巴短、亮）",
        "scale": 0.55, "t60": 0.50, "cutoff": 8500.0,
        "predelay": 0.005, "send": 0.34, "gain": 1.30,
    },
    "large": {
        "label": "大厅 / 洞穴（早期反射 30~60ms、尾巴长、越拖越暗）",
        "scale": 1.30, "t60": 3.00, "cutoff": 3000.0,
        "predelay": 0.045, "send": 0.30, "gain": 1.50,
    },
}
DEFAULT_ROOM = "small"


class FdnReverb:
    """单声道反馈延迟网络混响。

    process(dry, n) 返回 4 组湿声（每组长度 n 的新 list）。调用方决定
    干湿比与分配到哪些床；本类只管"一段干声进、4 组扩散尾出"。
    """

    def __init__(self, t60=1.2, cutoff=6000.0, predelay=0.02, rate=RATE,
                 scale=1.0):
        self.rate = rate
        self.n = len(_BASE_LINES)
        # 缓冲按最大缩放预分配：运行期改 scale 只改"回绕长度"，不重新分配
        self.buf = [[0.0] * (int(d * MAX_SCALE) + 2) for d in _BASE_LINES]
        self.pos = [0] * self.n
        self.lp = [0.0] * self.n            # 每条线的阻尼低通状态
        self.predelay = 0.0
        self.pre_buf = [0.0] * int(rate * 0.25 + 2)
        self.pre_pos = 0
        self.pre_n = 0
        self.t60 = 1.2
        self.cutoff = 6000.0
        self.scale = 1.0
        self.d = list(_BASE_LINES)
        self.gm = [0.0] * self.n
        self.a = 0.5
        self.set_params(t60, cutoff, predelay, scale)

    def set_params(self, t60=None, cutoff=None, predelay=None, scale=None):
        """四个参数都可以单独更新；越界值夹到安全范围。"""
        if t60 is not None:
            self.t60 = max(0.1, min(8.0, float(t60)))
        if cutoff is not None:
            self.cutoff = max(500.0, min(18000.0, float(cutoff)))
        if predelay is not None:
            self.predelay = max(0.0, min(0.24, float(predelay)))
        if scale is not None:
            self.scale = max(0.4, min(MAX_SCALE, float(scale)))
        # 实际回绕长度（缩放后），同时保证不短于一块（480 样本）
        self.d = [max(480, int(d * self.scale)) for d in _BASE_LINES]
        # 每条线按自身往返时间给衰减：10^(-3*d/(fs*T60))，
        # 这样 8 条线虽然长度不同，听感衰减率一致（T60 相同）
        norm = 1.0 / math.sqrt(self.n)
        self.gm = [10.0 ** (-3.0 * d / (self.rate * self.t60)) * norm
                   for d in self.d]
        # 阻尼：一阶低通，反馈回路里高频每圈被削一点，表现为尾音越拖越暗
        self.a = 1.0 - math.exp(-2.0 * math.pi * self.cutoff / self.rate)
        self.pre_n = int(self.predelay * self.rate)

    def reset(self):
        for b in self.buf:
            for i in range(len(b)):
                b[i] = 0.0
        for i in range(self.n):
            self.lp[i] = 0.0
            self.pos[i] = 0
        for i in range(len(self.pre_buf)):
            self.pre_buf[i] = 0.0
        self.pre_pos = 0

    def process(self, dry, n):
        """推进 n 个样本，返回 4 组湿声。dry 长度须 >= n。"""
        b = self.buf
        b0, b1, b2, b3, b4, b5, b6, b7 = b
        p0, p1, p2, p3, p4, p5, p6, p7 = self.pos
        lp0, lp1, lp2, lp3, lp4, lp5, lp6, lp7 = self.lp
        g0, g1, g2, g3, g4, g5, g6, g7 = self.gm
        d0, d1, d2, d3, d4, d5, d6, d7 = self.d
        a = self.a
        pb = self.pre_buf
        pp = self.pre_pos
        plen = len(pb)
        pre_n = self.pre_n
        inj = INJECT
        s2 = 0.5 ** 0.5

        o0 = [0.0] * n
        o1 = [0.0] * n
        o2 = [0.0] * n
        o3 = [0.0] * n

        for i in range(n):
            # ---- 预延迟：干声先进环形缓冲，隔 pre_n 之后再注入 ----
            pb[pp] = dry[i]
            rp = pp - pre_n
            if rp < 0:
                rp += plen
            x = pb[rp] * inj
            pp += 1
            if pp >= plen:
                pp = 0

            # ---- 读 8 条线 + 阻尼（一阶低通，状态跨帧延续）----
            v0 = b0[p0]
            lp0 += a * (v0 - lp0)
            v0 = lp0
            v1 = b1[p1]
            lp1 += a * (v1 - lp1)
            v1 = lp1
            v2 = b2[p2]
            lp2 += a * (v2 - lp2)
            v2 = lp2
            v3 = b3[p3]
            lp3 += a * (v3 - lp3)
            v3 = lp3
            v4 = b4[p4]
            lp4 += a * (v4 - lp4)
            v4 = lp4
            v5 = b5[p5]
            lp5 += a * (v5 - lp5)
            v5 = lp5
            v6 = b6[p6]
            lp6 += a * (v6 - lp6)
            v6 = lp6
            v7 = b7[p7]
            lp7 += a * (v7 - lp7)
            v7 = lp7

            # ---- 8 阶 Hadamard（快速沃尔什，3 级 24 次加减，正交无损）----
            h0 = v0 + v1
            h1 = v0 - v1
            h2 = v2 + v3
            h3 = v2 - v3
            h4 = v4 + v5
            h5 = v4 - v5
            h6 = v6 + v7
            h7 = v6 - v7
            k0 = h0 + h2
            k1 = h1 + h3
            k2 = h0 - h2
            k3 = h1 - h3
            k4 = h4 + h6
            k5 = h5 + h7
            k6 = h4 - h6
            k7 = h5 - h7

            # ---- 写回（反馈 + 注入），角度归一化已折进 gm ----
            b0[p0] = x + (k0 + k4) * g0
            b1[p1] = x + (k1 + k5) * g1
            b2[p2] = x + (k2 + k6) * g2
            b3[p3] = x + (k3 + k7) * g3
            b4[p4] = x + (k0 - k4) * g4
            b5[p5] = x + (k1 - k5) * g5
            b6[p6] = x + (k2 - k6) * g6
            b7[p7] = x + (k3 - k7) * g7

            # ---- 4 组输出（每组 2 条线求和，组间去相关）----
            o0[i] = (v0 + v1) * s2
            o1[i] = (v2 + v3) * s2
            o2[i] = (v4 + v5) * s2
            o3[i] = (v6 + v7) * s2

            p0 += 1
            if p0 >= d0:
                p0 = 0
            p1 += 1
            if p1 >= d1:
                p1 = 0
            p2 += 1
            if p2 >= d2:
                p2 = 0
            p3 += 1
            if p3 >= d3:
                p3 = 0
            p4 += 1
            if p4 >= d4:
                p4 = 0
            p5 += 1
            if p5 >= d5:
                p5 = 0
            p6 += 1
            if p6 >= d6:
                p6 = 0
            p7 += 1
            if p7 >= d7:
                p7 = 0

        self.pos = [p0, p1, p2, p3, p4, p5, p6, p7]
        self.lp = [lp0, lp1, lp2, lp3, lp4, lp5, lp6, lp7]
        self.pre_pos = pp
        return [o0, o1, o2, o3]


class RoomReverb:
    """带房间预设、可运行期切换的混响。

    为什么需要交叉淡化：切换会改预延迟（5ms -> 45ms）与延迟线回绕点，
    直接换实例等于把输出从"旧尾音"瞬间跳到"新实例的静音"，听感是一声
    断裂。这里同时跑新旧两个 FDN，用 250ms 等功率淡化过去，然后丢弃旧的。
    两实例只在切换期间并存：FDN 单实例 RTF≈0.07，短暂翻倍无压力。

    process(dry, n) 与 FdnReverb 同签名，桥接器可以无差别调用。
    """

    def __init__(self, room=DEFAULT_ROOM, fade_s=0.25, rate=RATE,
                 overrides=None):
        if room not in ROOM_PRESETS:
            room = DEFAULT_ROOM
        self.rate = rate
        self.fade_n = int(fade_s * rate)
        self.room = room
        self.p = dict(ROOM_PRESETS[room])
        if overrides:
            self.p.update({k: v for k, v in overrides.items()
                           if v is not None and k in self.p})
        self.cur = FdnReverb(t60=self.p["t60"], cutoff=self.p["cutoff"],
                             predelay=self.p["predelay"], scale=self.p["scale"])
        self.prev = None
        self.fade_i = 0
        # 几何驱动目标（None = 没接探针，走预设）
        self.ext = None
        self.ext_live = False

    # 供桥接器读取（打印/参数下发）
    # 注意：接上几何驱动后，这里的"当前值"必须是探针目标，而不是预设——
    # 否则桥接器打印和死区判断都会读到那个已经失效的预设值。
    @property
    def t60(self):
        return self.ext[0] if self.ext else self.p["t60"]

    @property
    def cutoff(self):
        return self.ext[1] if self.ext else self.p["cutoff"]

    @property
    def live_t60(self):
        """FDN 当前实际使用的 T60（缓动过程中的瞬时值）。"""
        return self.cur.t60

    @property
    def live_cutoff(self):
        return self.cur.cutoff

    @property
    def predelay(self):
        return self.p["predelay"]

    @property
    def scale(self):
        return self.p["scale"]

    @property
    def send(self):
        return self.p["send"]

    @property
    def gain(self):
        return self.p["gain"]

    def names(self):
        return list(ROOM_PRESETS.keys())

    # ---------- 几何驱动（SKYA_ENV）----------
    def drive(self, t60, cutoff):
        """把探针测得的房间参数设为目标值，之后每帧缓动过去。

        为什么不复用 switch()：几何是连续量，200ms 一个值。每次 switch 都要
        新建实例 + 250ms 淡化，等于永远处在"新旧叠加"的状态；而 FDN 的
        t60/cutoff 本来就只是每样本增益的参数，缓慢改动不会产生咔哒声。
        """
        self.ext = (float(t60), float(cutoff))
        self.ext_live = True

    def _ramp(self, n):
        """向目标缓动（≈300ms 时间常数）。只改参数，不动延迟线长度，
        所以尾音会"自然变长/变短"而不是被截断。"""
        if self.ext is None:
            return
        t60_t, cut_t = self.ext
        k = min(1.0, n / (0.30 * self.rate))
        t60_c = self.cur.t60 + (t60_t - self.cur.t60) * k
        cut_c = self.cur.cutoff + (cut_t - self.cur.cutoff) * k
        if abs(t60_c - self.cur.t60) > 1e-3 or abs(cut_c - self.cur.cutoff) > 1.0:
            self.cur.set_params(t60=t60_c, cutoff=cut_c)

    def switch(self, room):
        """切到另一个房间；正在淡化时直接以新房间为目标重启淡化。"""
        if self.ext is not None:
            # 几何驱动期间拒绝手动切换：换预设会新建实例、丢掉正在跟随的
            # 参数，等下一帧探针报文又改回来，听觉上是一次没必要的抖动。
            return False
        if room not in ROOM_PRESETS or room == self.room:
            return False
        p = ROOM_PRESETS[room]
        # 正在淡化时，把"上一份"定为当前新实例（避免三层叠加）
        self.prev = self.cur
        self.cur = FdnReverb(t60=p["t60"], cutoff=p["cutoff"],
                             predelay=p["predelay"], scale=p["scale"])
        self.room = room
        self.p = dict(p)
        self.fade_i = 0
        return True

    def process(self, dry, n):
        self._ramp(n)
        new = self.cur.process(dry, n)
        if self.prev is None:
            return new
        old = self.prev.process(dry, n)
        out = []
        for g in range(4):
            og, ng = old[g], new[g]
            for i in range(n):
                t = (self.fade_i + i + 1) / float(self.fade_n)
                if t > 1.0:
                    t = 1.0
                # 等功率：新旧功率之和恒定，中间不会出现音量凹陷
                w = math.sqrt(t)
                og[i] = ng[i] * w + og[i] * math.sqrt(1.0 - t)
            out.append(og)
        self.fade_i += n
        if self.fade_i >= self.fade_n:
            self.prev = None
            self.fade_i = 0
        return out


def measure_t60(sig, rate=RATE, win=0.05, lo=-5.0, hi=-35.0):
    """从脉冲响应估 T60：按窗 RMS 取 dB 包络，对 lo~hi 段线性拟合外推。

    返回 (t60, 拟合点数)。拟合点太少时返回 (0.0, n) 表示无法判定。
    """
    W = max(1, int(rate * win))
    env = []
    for i in range(0, len(sig) - W, W):
        seg = sig[i:i + W]
        r = math.sqrt(sum(v * v for v in seg) / W)
        env.append(20.0 * math.log10(max(r, 1e-12)))
    if not env:
        return 0.0, 0
    peak = max(env)
    xs = []
    ys = []
    for idx, db in enumerate(env):
        rel = db - peak
        if lo >= rel >= hi:
            xs.append(idx * win)
            ys.append(rel)
    if len(xs) < 3:
        return 0.0, len(xs)
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    den = sum((xs[i] - mx) ** 2 for i in range(n))
    if den <= 0:
        return 0.0, n
    slope = num / den          # dB / 秒（负）
    if slope >= -0.1:
        return 0.0, n
    return -60.0 / slope, n


def calib_gain(room, target_rel=-13.0, send_scale=1.0):
    """按一段稳态噪声实测：给目标"尾音相对干声"电平，反推 gain。

    只用于开发期标定，运行时不调用。返回 (建议 gain, 未加 gain 时的相对 dB)。
    参考：桥接器里 11 路床各拿一组尾音，所以按"单组"电平与干声比。
    """
    p = ROOM_PRESETS[room]
    rv = FdnReverb(t60=p["t60"], cutoff=p["cutoff"],
                   predelay=p["predelay"], scale=p["scale"])
    blk = [((i * 37) % 1000 - 500) / 5000.0 for i in range(480)]
    send = p["send"] * send_scale
    dry_rms = math.sqrt(sum(v * v for v in blk) / len(blk))

    def rms(x):
        return math.sqrt(sum(v * v for v in x) / max(1, len(x)))

    acc = []
    for _ in range(int(8.0 * RATE / 480)):     # 喂 8 秒，取后半段稳态
        acc += rv.process([v * send for v in blk], 480)[0]
    tail = acc[-int(3.0 * RATE):]
    rel = 20.0 * math.log10(max(rms(tail), 1e-9) / max(dry_rms, 1e-9))
    g = 10.0 ** ((target_rel - rel) / 20.0)
    return g, rel


def _selftest():
    import time

    print("=== FDN Reverb self-test ===")
    ok = True

    # [1] 11 路床都有分组
    missing = [k for k in ("L", "R", "C", "Lss", "Rss", "Lrs", "Rrs",
                           "Ltf", "Rtf", "Ltr", "Rtr") if k not in BED_GROUP]
    print("  [1] bed map 覆盖 11 路: %s" % ("PASS" if not missing else "FAIL %s" % missing))
    ok = ok and not missing
    used = sorted(set(BED_GROUP.values()))
    print("      使用的输出组: %s" % used)
    ok = ok and used == [0, 1, 2, 3]

    # [2] 预延迟：wet 的起点 = 最短延迟线 + 预延迟。
    #     最短线 1123 样本（23.4ms）本身就是"第一次反射"的到达时间，
    #     尾音不会糊在瞬态上；pre 只是在它之上再往后推。
    for pd in (0.0, 0.02, 0.05):
        rv = FdnReverb(t60=1.2, cutoff=12000.0, predelay=pd)
        imp = [0.0] * 4800
        imp[0] = 1.0
        out = rv.process(imp, len(imp))
        first = next((i for i, v in enumerate(out[0]) if abs(v) > 1e-9), -1)
        want = min(rv.d) + int(pd * RATE)
        good = abs(first - want) <= 2
        print("  [2] predelay=%.0fms -> 首个样本 %d（期望 %d）%s"
              % (pd * 1000, first, want, "PASS" if good else "FAIL"))
        ok = ok and good

    # [3] T60 准确度（阻尼会略微缩短，容差放宽到 ±25%）
    for t60 in (0.6, 1.2, 2.5):
        rv = FdnReverb(t60=t60, cutoff=16000.0, predelay=0.0)
        imp = [0.0] * (int(RATE * (t60 * 2.0 + 1.0)))
        imp[0] = 1.0
        out = rv.process(imp, len(imp))
        got, pts = measure_t60(out[0])
        good = got > 0 and abs(got - t60) / t60 <= 0.25
        print("  [3] T60 目标 %.2fs -> 实测 %.2fs（%d 点）%s"
              % (t60, got, pts, "PASS" if good else "FAIL"))
        ok = ok and good

    # [4] 截止越低，尾音高频越少（用零交叉率作高频代理）
    zcr_low = _zcr(_impulse_tail(cutoff=1200.0))
    zcr_hi = _zcr(_impulse_tail(cutoff=16000.0))
    good = zcr_low < zcr_hi * 0.8
    print("  [4] 高频随截止下降: 1.2kHz ZCR=%.4f < 16kHz ZCR=%.4f %s"
          % (zcr_low, zcr_hi, "PASS" if good else "FAIL"))
    ok = ok and good

    # [5] 稳定性：长噪声输入后无 NaN/Inf，幅度有限
    rv = FdnReverb(t60=4.0, cutoff=18000.0, predelay=0.0)
    peak, bad, total = _stress(rv, 200)
    good = (not bad) and peak < 20.0
    print("  [5] 稳定性: %d 样本 峰值 %.2f %s"
          % (total, peak, "PASS" if good else "FAIL"))
    ok = ok and good

    # [6] 实时率：480 样本/块，跑 10 秒音频（取最大房间，最坏情况）
    rv = RoomReverb("large")
    blk = [((i * 37) % 1000 - 500) / 5000.0 for i in range(480)]
    nblk = int(RATE * 10 / 480)
    t0 = time.perf_counter()
    for _ in range(nblk):
        rv.process(blk, 480)
    dt = time.perf_counter() - t0
    rtf = dt / 10.0
    print("  [6] 实时率(large): 10s 音频用时 %.2fs -> RTF %.3f（余量 %.0f%%）"
          % (dt, rtf, (1 - rtf) * 100))
    good = rtf < 0.25
    print("      %s（阈值 RTF<0.25，即单核占用 <25%%）"
          % ("PASS" if good else "FAIL 需要优化"))
    ok = ok and good

    # [7] 两个房间确实不一样：早期反射更晚、T60 更长、尾音更暗
    s, l = ROOM_PRESETS["small"], ROOM_PRESETS["large"]
    rv_s = FdnReverb(t60=s["t60"], cutoff=s["cutoff"], predelay=s["predelay"],
                     scale=s["scale"])
    rv_l = FdnReverb(t60=l["t60"], cutoff=l["cutoff"], predelay=l["predelay"],
                     scale=l["scale"])
    first_s = min(rv_s.d) / float(RATE) * 1000
    first_l = min(rv_l.d) / float(RATE) * 1000
    t60_s, _ = measure_t60(_impulse_tail(t60=s["t60"], cutoff=s["cutoff"],
                                         scale=s["scale"]), hi=-25.0)
    t60_l, _ = measure_t60(_impulse_tail(t60=l["t60"], cutoff=l["cutoff"],
                                         scale=l["scale"], dur=8.0), hi=-25.0)
    dark_s = _zcr(_impulse_tail(t60=1.2, cutoff=s["cutoff"], scale=s["scale"]))
    dark_l = _zcr(_impulse_tail(t60=1.2, cutoff=l["cutoff"], scale=l["scale"]))
    g1 = first_l > first_s * 1.8
    g2 = t60_l > t60_s * 3.0
    g3 = dark_l < dark_s * 0.8
    print("  [7] 房间差异: 首次反射 %.1fms vs %.1fms %s / T60 %.2fs vs %.2fs %s"
          " / 亮度 ZCR %.4f vs %.4f %s"
          % (first_s, first_l, "PASS" if g1 else "FAIL",
             t60_s, t60_l, "PASS" if g2 else "FAIL",
             dark_s, dark_l, "PASS" if g3 else "FAIL"))
    ok = ok and g1 and g2 and g3

    # [8] 切换：等功率淡化不爆音（相邻样本差不超过输入本身的量级）、无 NaN
    rr = RoomReverb("small")
    blk = [((i * 37) % 1000 - 500) / 5000.0 for i in range(480)]
    for _ in range(40):          # 先让旧房间有尾音
        rr.process(blk, 480)
    rr.switch("large")
    peak, bad, jumps = 0.0, False, 0.0
    prev = 0.0
    for k in range(120):         # 1.2s，跨越整段淡化
        out = rr.process(blk, 480)
        for v in out[0]:
            if v != v or v in (float("inf"), float("-inf")):
                bad = True
            if abs(v) > peak:
                peak = abs(v)
            if abs(v - prev) > jumps:
                jumps = abs(v - prev)
            prev = v
    good = (not bad) and peak < 5.0 and jumps < 0.5 and rr.prev is None
    print("  [8] 切换 small->large: 峰值 %.2f 最大样本跳变 %.3f 淡化已结束=%s %s"
          % (peak, jumps, rr.prev is None, "PASS" if good else "FAIL"))
    ok = ok and good

    # [9] 预设完整性：两套都有 6 个参数、scale 在合法区间、gain 已标定
    keys = ("scale", "t60", "cutoff", "predelay", "send", "gain")
    bad_rooms = []
    for name, p in ROOM_PRESETS.items():
        if any(k not in p for k in keys):
            bad_rooms.append(name + ":缺参")
        elif not (0.4 <= p["scale"] <= MAX_SCALE):
            bad_rooms.append(name + ":scale")
        elif not (0.1 <= p["t60"] <= 8.0):
            bad_rooms.append(name + ":t60")
        elif not (0.0 < p["gain"] <= 4.0):
            bad_rooms.append(name + ":gain")
    print("  [9] 预设完整性 %s: %s"
          % (list(ROOM_PRESETS), "PASS" if not bad_rooms else "FAIL %s" % bad_rooms))
    ok = ok and not bad_rooms
    print("      small: T60=%.2fs scale=%.2f 首次反射 %.1fms gain=%.2f"
          % (s["t60"], s["scale"], first_s, s["gain"]))
    print("      large: T60=%.2fs scale=%.2f 首次反射 %.1fms gain=%.2f"
          % (l["t60"], l["scale"], first_l, l["gain"]))

    print("=== Result: %s ===" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def _stress(rv, nblk):
    peak, bad, total = 0.0, False, 0
    for _ in range(nblk):
        blk = [0.5 if (i % 2) else -0.5 for i in range(480)]
        out = rv.process(blk, 480)
        total += 480
        for g in out:
            for v in g:
                if v != v or v in (float("inf"), float("-inf")):
                    bad = True
                av = abs(v)
                if av > peak:
                    peak = av
    return peak, bad, total


def _impulse_tail(t60=1.2, cutoff=6000.0, scale=1.0, dur=3.0):
    rv = FdnReverb(t60=t60, cutoff=cutoff, predelay=0.0, scale=scale)
    imp = [0.0] * int(RATE * dur)
    imp[0] = 1.0
    return rv.process(imp, len(imp))[0]


def _zcr(sig):
    prev = 0.0
    c = 0
    for v in sig:
        if (v >= 0.0) != (prev >= 0.0):
            c += 1
        prev = v
    return c / max(1, len(sig))


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "calib":
        for nm in ROOM_PRESETS:
            g, rel = calib_gain(nm, target_rel=-13.0)
            print("%-6s 当前 gain=%.2f 实测相对干声 %+.1f dB -> 建议 gain=%.2f"
                  % (nm, ROOM_PRESETS[nm]["gain"], rel, g))
        sys.exit(0)
    sys.exit(_selftest())
