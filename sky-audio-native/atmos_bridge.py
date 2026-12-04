"""
name: Atmos Bridge (Minecraft -> Dolby Atmos)
version: 0.6.4
updated: 2026-11-29
changelog: 见仓库根 CHANGELOG.md

整个链路的终端：
  Fabric mod --UDP--> 本桥接器 --ISpatialAudioClient--> Dolby Atmos -> HDMI -> 功放

每个 MC 音效 = 一个槽位（Atmos 动态对象），位置来自 mod 发来的相对玩家坐标（已按朝向旋转）。
挖头顶石头 vs 面前石头 -> 真正不同的 Atmos 对象位置。

关键设计（Windows Spatial Audio 动态对象规则）：
  对象一旦激活，必须每帧 BeginUpdating..EndUpdating 之间 GetBuffer 并写满数据，
  否则对象失效、之后永久无声。因此：固定槽位池，对象只激活一次、永不复用指针；
  空闲槽位每帧喂静音（memset 0，C 速度几乎零开销）；有音效时喂样本。

用法：
  python atmos_bridge.py                 # 监听 127.0.0.1:39731
  python atmos_bridge.py --port 39731 --dyn 16 --verbose
"""
from flight_wind import FlightWind
import argparse
import json
import atexit
import ctypes
import math
import os
import queue
import re
import socket
import sys
import threading
import time
import traceback

from array import array

from atmos_renderer import (
    AtmosRenderer, fn, HRESULT, AOT_DYNAMIC, AOT, BED_KEYS, RATE, hx, F,
)
from atmos_reverb import RoomReverb, ROOM_PRESETS, DEFAULT_ROOM, BED_GROUP
from mc_sound_provider import SoundProvider

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

kernel32 = ctypes.WinDLL("kernel32")

# 落盘诊断日志：记录 UDP 原文 -> 解析 -> 解码 -> 播放，便于无截图定位
DEBUG_LOG = os.environ.get("SKYA_DEBUG_LOG") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge_debug.log")

def dbg(msg):
    try:
        with open(DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def _db(v):
    """线性幅度转 dBFS，用于诊断输出。"""
    return 20.0 * math.log10(max(v, 1e-6))


class StreamLost(Exception):
    """音频端点失效，必须重建整条流。

    触发场景：切换默认输出设备、被独占模式抢占、驱动重置、系统睡眠唤醒。
    这类情况的危险在于 ISpatialAudioClient 指针会变成野指针，继续调用 vtbl
    就是访问冲突——进程直接消失，Python 来不及打任何堆栈（实测踩过：
    桥接器无声退出，日志无 ERROR）。所以必须在第一次失败时就主动放弃旧流。
    """


class Slot:
    """一个固定的 Atmos 动态对象槽位。

    对象由 obj 持有，只激活一次，永不复用指针。每帧必须写满缓冲（空闲写静音），
    这是动态对象保持有效的唯一方式。样本播完后槽位变为空闲，可被新音效占用。
    """
    __slots__ = ("obj", "samples", "cursor", "pos", "volume", "looping",
                 "asset", "path", "busy", "started",
                 "is_weather", "weather_kind", "last_seen", "water_depth", "lp_prev",
                 "loop_len", "fade_len",
                 "gain", "gain_to", "gain_sec", "vol_now", "weather_ending",
                 "air_fc", "occ", "uid", "stop_pending")
    def __init__(self, obj):
        self.obj = obj
        self.samples = None
        self.cursor = 0
        self.pos = (0.0, 0.0, 0.0)
        self.volume = 0.0
        self.looping = False
        self.asset = ""
        self.path = ""
        self.busy = False
        self.started = time.perf_counter()
        self.is_weather = False     # 天气音效（雨/雪）：专用头顶槽位、循环播放
        self.weather_kind = ""      # "rain"=露天雨声 / "above"=雨打头顶结构
        self.last_seen = 0.0        # 最近一次收到该天气事件的时间（用于雨停检测）
        self.water_depth = 0.0      # 玩家浸没深度（格），>0 表示水下，触发低通闷声
        self.lp_prev = 0.0          # 低通滤波器状态（跨帧延续）
        self.air_fc = 0.0           # 空气吸收 + 遮挡合并出的低通截止（Hz），0=不滤波
        self.occ = 1.0              # 遮挡透射率（0.02–1.0），诊断与混响 send 用
        # uid：mod 侧为循环音效分配的唯一编号。eventId 是 Identifier，
        # 三个熔炉同时响时都是 minecraft:block.fire.ambient，靠它无法定位槽位；
        # SKYA_UPD（持续刷新遮挡）和 SKYA_STOP（回收槽位）都按 uid 找。
        self.uid = 0
        self.stop_pending = False   # 收到 SKYA_STOP，正在淡出，到 0 后回收
        self.loop_len = 0           # 循环周期（样本数），0 表示按整段长度循环
        self.fade_len = 0           # 循环接缝等功率交叉淡化长度，0 表示硬回绕
        # ---- 起停与音量渐变 ----
        # gain 是"槽位级"包络（0..1）：天气槽位重新起播时从 0 升到 1、
        # 雨停时从 1 降到 0 再关槽。原实现是 busy=True 直接满音量开、
        # busy=False 直接硬切，听感就是"某个地方雨声突然变大/突然消失"。
        self.gain = 1.0             # 当前包络值
        self.gain_to = 1.0          # 包络目标（1=正常，0=正在淡出）
        self.gain_sec = 0.0         # 完成本次过渡所需时间（0=直通，不渐变）
        self.vol_now = 1.0          # 音量平滑后的当前值（跟随 volume）
        self.weather_ending = False # 天气槽位正在淡出，到 0 后回收

    def exhausted(self):
        """样本已播完（非循环），可被新音效占用。"""
        return (not self.busy) or (
            self.samples is not None and not self.looping
            and self.cursor >= len(self.samples))


class OutputMeter:
    """提交给 Spatial Audio 的浮点 PCM。每窗分别统计各对象和各静态床。"""
    def __init__(self, report=None, window_frames=RATE):
        self.report = report or self.print_window
        self.window_frames = window_frames
        self.reset()

    def reset(self):
        self.frames = 0
        self.tracks = {}

    def measure(self, name, address, count, position=None):
        samples = (ctypes.c_float * count).from_address(address)
        track = self.tracks.setdefault(name, [0.0, 0.0, 0, None])
        peak = max(map(abs, samples), default=0.0)
        if peak:
            track[0] += sum(v * v for v in samples)
        track[1] = max(track[1], peak)
        track[2] += count
        track[3] = position

    def submitted(self, frames):
        self.frames += frames
        if self.frames >= self.window_frames:
            self.report({name: (math.sqrt(power / count), peak, pos)
                         for name, (power, peak, count, pos) in self.tracks.items() if count})
            self.reset()

    @staticmethod
    def print_window(tracks):
        def db(value):
            return "%.1f" % (20 * math.log10(value)) if value else "-inf"
        print("[输出 RMS/峰值 dBFS] " + "  ".join(
            "%s%s=%s/%s" % (name, pos or "", db(rms), db(peak))
            for name, (rms, peak, pos) in tracks.items()), flush=True)


class Bridge:
    def __init__(self, port=39731, max_dyn=16, verbose=False, distance_scale=1.0,
                 max_distance=20.0, reverb=True, room=DEFAULT_ROOM,
                 overrides=None, hotkeys=True, probe=True):
        self.port = port
        self.max_dyn = max_dyn
        self.verbose = verbose
        self.distance_scale = distance_scale
        # 超过此格数的音效直接丢弃：MC 方块/生物音效最大可听距离通常 16 格。
        # 试炼刷怪笼等环境音带世界坐标（几百格）刷屏，必须过滤。
        self.max_distance = max_distance
        # 自身音效（脚步/受击/进食）的前下方偏移。报文里这类音效坐标恒为
        # (0,0,0)，正好落在听者原点上；Atmos 对"贴在原点的声源"没有明确方位，
        # 实测被判成后方（用户反馈"脚步有点太靠后"）。给一个固定的前下方偏移，
        # 听感变成"自己脚下踩出来的"。可用环境变量按耳朵微调。
        self.self_fwd = float(os.environ.get("SKYA_STEP_FWD", "0.50"))
        self.self_drop = float(os.environ.get("SKYA_STEP_DOWN", "1.20"))
        self.last_spawn = {}      # path -> 上次播放时间戳（同音效节流）
        self.loop_cache = {}      # path -> (body, loop_len, fade_len) 循环素材裁剪结果
        # ---- 混响（v1：单声道 FDN -> 11 路 7.1.4 静态床）----
        self.reverb_on = reverb and os.environ.get("SKYA_REVERB", "1") != "0"
        # 房间预设：small / large。overrides 里非 None 的项覆盖预设
        # （--reverb-t60 之类手工调参走这里）。
        self.room = room if room in ROOM_PRESETS else DEFAULT_ROOM
        self.room_overrides = overrides or {}
        self.reverb_send = ROOM_PRESETS[self.room]["send"]    # 干声基础发送比例
        self.reverb_gain = ROOM_PRESETS[self.room]["gain"]    # 尾音进床总增益
        self.hotkeys = hotkeys
        self.room_req = None     # 待切换的房间名（UDP/热键投递，渲染循环执行）
        # ---- 几何驱动（mod 侧 SKYA_ENV 报文）----
        self.probe_on = probe    # False: 忽略探针，只用手动房间预设
        self.env = None          # (t60, cutoff, mfp, open)
        self.wind = FlightWind(os.path.join(os.path.dirname(__file__), "wind-assets"))
        self.wind_update = (0.0, 0.0, None)
        self.vanilla = False
        self.rain_position = (0.0, 2.0, 0.0)
        self.env_rain = None      # 可见淋雨面占比 0..1（None=老版 mod 没这字段）
        self.env_t = 0.0         # 最近一次收到的时间戳（monotonic）
        self.env_send_mult = 1.0 # 开阔度 -> 送进混响的干声比例
        self.env_logged = 0.0
        # ---- 天气状态（mod 1 Hz 直报，不靠雨声事件猜）----
        self.wx_raining = False
        self.wx_level = 0.0
        self.wx_t = 0.0          # 最近一次天气报文时间（monotonic）
        self.weather_rain_mul = 1.0  # 淋雨面占比 -> 露天花雨声强度（连续、平滑）
        self.weather_above_mul = 1.0  # 头顶雨声（above）的乘子，与露天成分分开算
        self._rain_t = 0.0        # 上一帧时间（perf_counter），算平滑步长用
        self.weather_asset = None    # 缓存的雨声素材，洞里自启时不必等事件
        self.reverb = None       # RoomReverb 实例（静态床激活成功后才建）
        self.beds = []           # [(key, ISpatialAudioObject)] 7.1.4 静态床
        self.beds_tried = False  # 床位激活只尝试一次（必须在 update 窗口内）
        self.bed_err = 0         # 床缓冲取用失败次数（>0 说明床通道有问题）
        self._last_tail = None   # 最近一帧的湿声（诊断电平用）
        self._tail_pk = 0.0      # 报告窗口内的尾音峰值（每条 5s 清零）
        self.provider = SoundProvider()
        self.events = queue.Queue()
        self.slots = []           # 固定槽位池（启动时一次性激活）
        self.weather_slot = None  # 专用天气槽位（雨/雪），固定头顶 + 循环
        self.weather_timeout = 12.0  # 天气槽位空闲多久判定为雨停（秒）
        # weather.rain.above = 玩家头顶有遮挡、雨落在头顶上方（檐下/室内）。
        # 原版靠"声源在头顶 4~6 格 + 线性衰减"把它自然压小，我们统一收到
        # 头顶 2 格的固定槽位，距离变近会让它比原版响 3~5 dB——玩家从露天
        # 走进檐下的瞬间听起来就是"雨声突然变大"。这里补回这个落差。
        self.rain_above_gain = float(os.environ.get("SKYA_RAIN_ABOVE", "0.85"))
        # 看不见任何淋雨面时的残留量（0=完全静音）。露天成分是直达声，封死后只
        # 剩墙缝漏进来的一点；头顶成分是"雨打在盖住你的结构上"的结构传声，
        # 天然比露天漏声更明显，所以下限更高。可现场用环境变量覆盖。
        self.rain_floor = float(os.environ.get("SKYA_RAIN_FLOOR", "0.03"))
        self.rain_above_floor = float(os.environ.get("SKYA_RAIN_ABOVE_FLOOR", "0.12"))
        # 原版音量校准：本版本 SoundInstance.getVolume() 恒返回 1.0（实测 2089
        # 条报文全是 1.000），但方块音效的真实播放音量是 SoundType.volume × 系数：
        #   step              ×0.15   Block.playStepSound
        #   hit               ×0.25   (volume+1)/4
        #   break/place/fall  ×1.00   (volume+1)/2
        # SoundType.volume 对绝大多数方块都是 1.0，按类型给固定系数即可。
        # 不校准的后果：脚步被放大 1/0.15 = 6.7 倍（+16.5dB），
        # 羊毛/布料的摩擦声集中在中频，人耳最敏感，听感就是"羊毛脚步声太大"。
        self.step_cal = float(os.environ.get("SKYA_STEP_CAL", "0.15"))
        self.hit_cal = float(os.environ.get("SKYA_HIT_CAL", "0.25"))
        # 材质级脚步增减益（dB）。0.15 只是"还原原版播放音量"，但原版各材质的
        # step 素材本身响度就差了 20 dB 以上——_measure_step_loudness.py 实测
        # 116 个材质（RMS dBFS，中位 -32.4）：
        #   grass  -42.9  全场最轻，比中位低 10.5 dB，峰值只有 -23.0 dBFS
        #   wool   -25.5  比中位高 6.9 dB（中频占比 0.54，人耳最敏感）
        #   stone  -33.9  接近中位，听感正常
        # 所以"全局乘一个系数"永远不可能同时让草地和羊毛都合适：按羊毛调，
        # 草地没声；按草地调，羊毛炸耳。这里只补偿偏差过大的柔软地表，
        # 其余材质保持原版比例。数值单位 dB，可用 SKYA_STEP_MAT_DB 覆盖。
        self.step_mat_db = {
            "grass": 9.0,          # 拉到石头水平；峰值 -23.0+9=-14 dBFS，仍有余量
            "moss": 7.0,           # -39.7 dBFS
            "moss_carpet": 7.0,    # 同上
            "wet_grass": 5.0,      # -37.2 dBFS
            "leaf_litter": 4.5,    # -37.1 dBFS
            "poplar_leaves": 4.5,  # 同上
        }
        for _item in os.environ.get("SKYA_STEP_MAT_DB", "").split(","):
            if "=" in _item:
                _k, _v = _item.split("=", 1)
                try:
                    self.step_mat_db[_k.strip().lower()] = float(_v)
                except ValueError:
                    pass
        self._step_gain = {k: self.step_cal * (10.0 ** (v / 20.0))
                           for k, v in self.step_mat_db.items()}
        # 起停时间：天坑/洞穴这类"头顶有开口、四周是墙"的空间里，MC 的雨声
        # 事件会成簇地断上十几秒。淡出必须比这个间隙更从容，否则雨声会跟着
        # 事件的稀疏度一起起伏，听感就是"雨一阵一阵变大变小"。5 秒淡出 +
        # 12 秒超时，等于只有真的雨停（或彻底走进深处）才会把它收掉。
        self.weather_fade_in = float(os.environ.get("SKYA_RAIN_FADE_IN", "0.60"))
        self.weather_fade_out = float(os.environ.get("SKYA_RAIN_FADE_OUT", "5.00"))
        self.weather_rms = []       # 天气槽位每 50ms 的输出 RMS，用于验证循环无断点
        self.wacc = 0.0             # 当前聚合窗的能量累加
        self.wcnt = 0               # 当前聚合窗的样本数
        self.wframes = 0            # 当前聚合窗的帧数
        self.running = True
        self.stats = {"recv": 0, "decoded": 0, "miss": 0, "played": 0, "drop": 0,
                      "skip_far": 0, "skip_dup": 0, "preempt": 0, "skip_relative": 0}
        self.udp = None
        self.renderer = None
        self.frames = 0          # 本桥接器实际渲染帧数
        self.output_meter = None
        self.meter_client = None
        self.gui_meter = OutputMeter(self.send_meter, RATE // 8)

    # ---------- UDP ----------
    def send_meter(self, tracks):
        client = self.meter_client
        if client:
            try:
                self.udp.sendto(json.dumps(tracks).encode(), client[0])
            except OSError:
                pass

    def udp_loop(self):
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.udp.bind(("127.0.0.1", self.port))
        self.udp.settimeout(0.5)
        print("[Bridge] UDP listening on 127.0.0.1:%d" % self.udp.getsockname()[1]); F()
        buf = bytearray(1024)
        while self.running:
            try:
                n, addr = self.udp.recvfrom_into(buf)
            except (socket.timeout, ConnectionResetError):
                continue
            except Exception as e:
                print("[Bridge] UDP error: %s" % e); F()
                break
            self.stats["recv"] += 1
            try:
                line = bytes(buf[:n]).decode("utf-8", "replace").strip()
                if line == "SKYA_METER" and addr[0] == "127.0.0.1":
                    self.meter_client = (addr, time.monotonic() + 3)
                    self.stats["recv"] -= 1
                    continue
                if line in ("SKYA_AB|A", "SKYA_AB|B", "SKYA_AB|?") and addr[0] == "127.0.0.1":
                    if line.endswith("|A") and not self.vanilla:
                        self.vanilla = True
                        self.wind_update = (0.0, 0.0, None)
                        self.events.put({"type": "stop", "all": True})
                    elif line.endswith("|B"):
                        self.vanilla = False
                    self.udp.sendto(b"SKYA_AB|A" if self.vanilla else b"SKYA_AB|B", addr)
                    continue
                if line == "SKYA_PING":
                    # 存活探测：mod 每 2s 发一次，立刻回 PONG。
                    # 这是"桥接器挂了就别静音原声"的判据——UDP 单向发送在
                    # Windows 上永远不会报错，mod 无从知道对端已经没了，
                    # 于是照旧静音原声，玩家听到的是"方块破坏和脚步全部消失"。
                    self.stats["recv"] -= 1     # 探测包不计入音效流量
                    try:
                        self.udp.sendto(b"SKYA_VANILLA" if self.vanilla else b"SKYA_PONG", addr)
                    except Exception:
                        pass
                    continue
                if self.vanilla:
                    continue
                dbg("RAW %s" % line[:300])
                # 控制报文：SKYA_ROOM|small / SKYA_ROOM|large
                # 单独走一条，不参与音效解析（音效报文才带坐标）。
                if line.startswith("SKYA_FLIGHT|"):
                    fields = line.split("|")
                    try:
                        direction = tuple(map(float, fields[2:5])) if len(fields) >= 5 else None
                        self.wind_update = (float(fields[1]), time.monotonic(), direction)
                    except ValueError:
                        continue
                    self.stats["recv"] -= 1
                    continue
                if line.startswith("SKYA_ENV|"):
                    # 第 12 段：听者所在空间的声学参数（5 Hz）。第 6 字段 rain 是
                    # 可见淋雨面占比（0=四周全是淋不到雨的墙，1=旷野），雨声强度用它。
                    f = line.split("|")
                    if len(f) >= 5:
                        try:
                            self.env = (float(f[1]), float(f[2]),
                                        float(f[3]), float(f[4]))
                            # 老版本 mod 不带第 6 字段：置 None，雨声退回纯事件驱动
                            self.env_rain = float(f[5]) if len(f) >= 6 else None
                            if len(f) >= 9:
                                self.rain_position = tuple(2 * max(-1., min(1., float(v))) for v in f[6:9])
                            else:
                                pan = max(-1., min(1., float(f[6]))) if len(f) >= 7 else 0.
                                self.rain_position = (2 * pan, 2 * (1 - abs(pan)), 0.)
                            self.env_t = time.monotonic()
                            self.stats["recv"] -= 1   # 不计入音效流量
                        except ValueError:
                            dbg("ENV_PARSE_FAIL %s" % line[:80])
                    continue
                if line.startswith("SKYA_WX|"):
                    # 天气状态（1 Hz）：rain|level。这是"还在不在下雨"的唯一
                    # 可信来源——洞里 MC 不发雨声事件，但天照样在下。
                    f = line.split("|")
                    if len(f) >= 2:
                        try:
                            self.events.put({"type": "weather", "raining": int(f[1]) != 0,
                                             "level": float(f[2]) if len(f) >= 3 else 1.0,
                                             "time": time.monotonic()})
                            self.stats["recv"] -= 1
                        except ValueError:
                            dbg("WX_PARSE_FAIL %s" % line[:60])
                    continue
                if line.startswith("SKYA_ROOM|"):
                    req = line.split("|", 1)[1].strip().lower()
                    self.room_req = req
                    print("[Bridge] 收到房间切换请求: %s" % req); F()
                    continue
                if line.startswith("SKYA_UPD|"):
                    # 循环音效的实时刷新（mod 每 200ms 最多 2 条）：
                    #   SKYA_UPD|uid|dx|dy|dz|volume|waterDepth|occlusion
                    # 只改参数、不重启播放，所以必须和 SKYA 事件走同一条队列
                    # 到音频线程处理——在 UDP 线程直接改槽位是数据竞争。
                    f = line.split("|")
                    if len(f) >= 8:
                        try:
                            self.events.put({
                                "type": "upd",
                                "uid": int(f[1]),
                                "x": float(f[2]), "y": float(f[3]), "z": float(f[4]),
                                "volume": float(f[5]),
                                "water_depth": float(f[6]),
                                "occlusion": float(f[7]),
                            })
                            self.stats["recv"] -= 1   # 控制报文不计入音效流量
                        except ValueError:
                            dbg("UPD_PARSE_FAIL %s" % line[:80])
                    continue
                if line.startswith("SKYA_STOP|"):
                    # 循环音效被 MC 停掉：回收槽位，否则它会永远原地循环。
                    try:
                        uid = int(line.split("|", 1)[1])
                        self.events.put({"type": "stop", "uid": uid, "all": False})
                        self.stats["recv"] -= 1
                    except ValueError:
                        dbg("STOP_PARSE_FAIL %s" % line[:60])
                    continue
                if line == "SKYA_STOPALL":
                    # 切维度/退出世界：stopAll 是直接 clear map，不会逐个 stop，
                    # 所以 mod 侧单独发一条全清。
                    self.events.put({"type": "stop", "uid": 0, "all": True})
                    self.stats["recv"] -= 1
                    continue
                ev = self.parse(line)
                if ev:
                    dbg("OK path=%s x=%.2f y=%.2f z=%.2f vol=%.2f loop=%d" %
                        (ev["path"], ev["x"], ev["y"], ev["z"],
                         ev["volume"], ev["looping"]))
                    self.events.put(ev)
                    if self.verbose:
                        print("  [recv] %s @(%.2f,%.2f,%.2f) vol=%.2f loop=%d" %
                              (ev["path"], ev["x"], ev["y"], ev["z"],
                               ev["volume"], ev["looping"])); F()
                else:
                    dbg("PARSE_FAIL")
            except Exception as e:
                dbg("UDP_PROC_ERR %s" % e)
        try:
            self.udp.close()
        except Exception:
            pass

    @staticmethod
    def parse(line):
        # SKYA|soundPath|dx|dy|dz|volume|pitch|looping|eventId[|waterDepth[|relative[|occlusion[|uid]]]]
        if not line.startswith("SKYA|"):
            return None
        parts = line.split("|")
        if len(parts) < 8:
            return None
        try:
            return {
                "path": parts[1],
                "x": float(parts[2]),
                "y": float(parts[3]),
                "z": float(parts[4]),
                "volume": float(parts[5]),
                "pitch": float(parts[6]),
                "looping": int(parts[7]) != 0,
                "event": parts[8] if len(parts) > 8 else "",
                "water_depth": float(parts[9]) if len(parts) > 9 else 0.0,
                # relative 音效没有世界方位（坐标恒 0），送动态对象会被固定在正前方
                "relative": (int(parts[10]) != 0) if len(parts) > 10 else False,
                # 第 12 段：mod 侧单条射线算出的透射率（0.02–1.0）。缺字段=老版 mod，
                # 一律按 1.0（无遮挡）处理，行为与加字段之前完全一致。
                "occlusion": float(parts[11]) if len(parts) > 11 else 1.0,
                # uid：只有循环音效才有（一次性音效为 0）。用于 SKYA_UPD / SKYA_STOP。
                "uid": int(parts[12]) if len(parts) > 12 else 0,
            }
        except Exception:
            return None

    # ---------- 槽位池 ----------
    def init_slots(self, r):
        for _ in range(self.max_dyn):
            obj, hr = r.activate_object(AOT_DYNAMIC)
            if obj is None:
                dbg("SLOT activate fail %s (count=%d)" % (hx(hr), len(self.slots)))
                break
            self.slots.append(Slot(obj))
        if not self.slots:
            raise RuntimeError("no dynamic object could be activated")
        # 第一个槽位固定给天气音效（雨/雪），永不参与普通音效抢占，
        # 保证雨声始终稳定从头顶来、不会被挖石头等音效挤掉。
        self.weather_slot = self.slots[0]
        print("[Bridge] %d fixed slots ready (weather=slot0, %d for effects)" %
              (len(self.slots), len(self.slots) - 1)); F()
        dbg("SLOTS %d ready" % len(self.slots))

    def init_beds(self, r):
        """激活 7.1.4 的 11 路静态床，作为混响尾的输出通道。

        为什么要床：Atmos 渲染器只做对象定位，不带混响；混响尾是弥散场，
        塞进一个动态对象会被听成"前方多了一只喇叭"。静态床本来就是固定
        扬声器位置，正是扩散尾该待的地方（Wwise/FMOD 的 room reverb 同理）。
        流创建时 mask 已经是 0x3FFC（11 床全开），这里只是把对象激活起来。

        **必须在 BeginUpdating 之后**（窗口外激活返回 0x8889000B
        SPTLAUDCLNT_E_OBJECT_NOT_AVAILABLE，实测踩过），所以由渲染循环
        在第一帧调用，而不是启动时调用。
        """
        if not self.reverb_on and not self.wind.tracks:
            print("[Bridge] reverb off (--no-reverb / SKYA_REVERB=0)"); F()
            return
        for key in BED_KEYS:
            obj, hr = r.activate_object(AOT[key])
            if obj is None:
                # 个别端点可能少给某几路（实测曾被 mask 漏掉 FL 卡死整组），
                # 少一路不影响扩散感，继续试其余的。
                dbg("BED activate fail %s key=%s" % (hx(hr), key))
                print("[Bridge] bed %s 激活失败 %s（跳过）" % (key, hx(hr))); F()
                continue
            self.beds.append((key, obj))
        if not self.reverb_on:
            return
        if len(self.beds) < 6:
            # 端点没给够床位（不同功放/驱动差异）时退回"无混响"，
            # 但已激活的床继续喂静音，避免流里出现未定义状态。
            print("[Bridge] 静态床只激活 %d/11，混响关闭" % len(self.beds)); F()
            dbg("BEDS only %d, reverb disabled" % len(self.beds))
            return
        self.reverb = RoomReverb(room=self.room, overrides=self.room_overrides)
        print("[Bridge] reverb ready: %d beds, room=%s (%s)" %
              (len(self.beds), self.reverb.room,
               ROOM_PRESETS[self.reverb.room]["label"])); F()
        self.log_room()
        dbg("REVERB beds=%d room=%s scale=%.2f t60=%.2f cutoff=%.0f pre=%.0fms "
            "send=%.2f gain=%.2f"
            % (len(self.beds), self.reverb.room, self.reverb.scale,
               self.reverb.t60, self.reverb.cutoff, self.reverb.predelay * 1000,
               self.reverb.send, self.reverb.gain))

    def log_room(self):
        rv = self.reverb
        line = ("  room=%s  scale=%.2f  T60=%.2fs  cutoff=%.0fHz  预延迟=%.0fms  "
                "send=%.2f  gain=%.2f"
                % (rv.room, rv.scale, rv.t60, rv.cutoff, rv.predelay * 1000,
                   rv.send, rv.gain))
        print(line); F()
        dbg("ROOM_CFG" + line)

    def apply_room_req(self):
        """渲染循环里执行房间切换（UDP/热键只投递名字，避免跨线程改状态）。"""
        req = self.room_req
        if not req or self.reverb is None:
            return
        self.room_req = None
        if self.reverb.ext is not None:
            print("[Bridge] 房间探针在驱动混响，忽略手动切换 '%s'" % req); F()
            return
        if not self.reverb.switch(req):
            if req != self.reverb.room:
                print("[Bridge] 未知房间 '%s'，可选: %s"
                      % (req, ", ".join(sorted(ROOM_PRESETS)))); F()
            return
        # 发送量/增益随房间走（小房间尾巴短，需要更干的发送、更高的床电平）
        self.reverb_send = self.reverb.send
        self.reverb_gain = self.reverb.gain
        self._tail_pk = 0.0
        print("[Bridge] >>> 切换房间: %s" % self.reverb.room); F()
        self.log_room()

    def apply_env(self):
        """把探针参数喂给混响（渲染循环内调用，不动线程状态）。

        超时保护：探针 5 Hz，若 3 秒没有新报文（切维度、菜单暂停、mod 卸载），
        保持最后一次参数不变，而不是跳回预设——跳回去等于在玩家没动的时候
        混响突然变了，比"停在旧值"更难解释。
        """
        if not self.probe_on or self.env is None or self.reverb is None:
            return
        if time.monotonic() - self.env_t > 3.0:
            return
        t60, cut, mfp, openf = self.env
        # 死区：探针在平滑，变化小于 1% 就不重复下发，省掉每帧的参数重算
        if (abs(t60 - self.reverb.t60) > 0.02 or
                abs(cut - self.reverb.cutoff) > 120.0):
            self.reverb.drive(t60, cut)
        # 露天程度 -> 干声发送量。全封闭 1.0，完全露天 0.45：
        # 站在草原上不该听到一个"房间"的尾巴，但也不该一点空间感都没有。
        self.env_send_mult = 1.0 - 0.55 * min(1.0, max(0.0, openf))
        now = time.monotonic()
        if now - self.env_logged > 20.0:
            self.env_logged = now
            # rain 一定要打出来：雨声大小对不对，全靠这个数判断
            # （"封在自己挖的洞里雨声没变"这类问题，看 rain 是不是真的到 0）
            rain = "n/a" if self.env_rain is None else "%.2f" % self.env_rain
            print("[Bridge] 房间探针: T60=%.2fs 截止=%.0fHz 自由程=%.1fm "
                  "开阔度=%.2f 淋雨面=%s 露天雨声=%.2f 头顶雨声=%.2f (几何驱动)"
                  % (t60, cut, mfp, openf, rain,
                     self.weather_rain_mul, self.weather_above_mul)); F()

    # ---------- 事件 -> 槽位 ----------
    def reverb_send_for(self, dist):
        """距离 -> 送进混响总线的比例。

        近处干、远处湿：贴脸的挖掘声不该裹一层尾音，而十几格外的僵尸
        必须"在空间里响"才不会像贴在耳边。0.45 ~ 1.0 倍基础发送量。
        """
        return (self.reverb_send * self.env_send_mult *
                (0.45 + 0.55 * min(1.0, max(0.0, dist) / 16.0)))

    # ---------- 空气吸收 / 遮挡 -> 一阶低通 ----------
    # 为什么需要：现在的动态对象只有"位置 + 音量"，没有距离带来的音色变化。
    # 二十格外的僵尸和两格外的僵尸**一样亮**，听感就像贴着你耳朵在走——
    # 这是"远处不够远"的主要来源，比音量不准更明显。
    #
    # 物理量级：20°C 空气对 8 kHz 的吸收约 0.1 dB/m、对 15 kHz 约 0.3 dB/m。
    # 本曲线比这个略强（约等于把 8 kHz 以上压到 −3～−6 dB/24m 的量级），
    # 目的是给出**可辨**的距离线索，而不是严格复刻空气吸收。数值未做实听
    # 标定，都集中在下面四个常量里，方便以后一次性调。
    AIR_NEAR_M = 4.0        # 近场：4 格内完全不滤波（贴脸的声音不该变闷）
    AIR_SCALE_M = 22.0      # 衰减尺度：每 22 格截止频率降到 1/e
    AIR_FC_MIN = 1500.0     # 截止下限：再远也要留清晰度，不能变成闷罐
    AIR_FC_TOP = 20000.0    # 起点：等于不做滤波

    @classmethod
    def air_fc(cls, dist):
        """距离 -> 一阶低通截止（Hz）。0 表示不滤波。"""
        try:
            d = float(dist)
        except (TypeError, ValueError):
            return 0.0
        if d <= cls.AIR_NEAR_M:
            return 0.0
        return max(cls.AIR_FC_MIN,
                   cls.AIR_FC_TOP * math.exp(-(d - cls.AIR_NEAR_M) / cls.AIR_SCALE_M))

    @staticmethod
    def occlusion_fc(occ):
        """透射率 -> 截止（Hz）。0 表示不滤波。

        隔一层石头 τ≈0.17（−15 dB）压到约 2.4 kHz，两层叠到 0.03 压到下限：
        听感上就是"墙后有人在动，但听不清是什么"。只压音量不压高频的话，
        声音仍然清晰，主观上会觉得"墙是纸糊的"。
        """
        if occ >= 0.99:
            return 0.0
        o = max(0.02, min(1.0, occ))
        return 1200.0 + 16800.0 * (o ** 1.5)

    @classmethod
    def spawn_fc(cls, dist, occ):
        """一次事件确定一个合并截止：空气与遮挡取更狠的那个。"""
        parts = [f for f in (cls.air_fc(dist), cls.occlusion_fc(occ)) if f > 0.0]
        return min(parts) if parts else 0.0

    @staticmethod
    def is_weather(path):
        """只有降水进循环雨轨。旧报文可能只带资源文件名。"""
        key = path.lower().split(":")[-1].removesuffix(".ogg")
        if key in ("rain", "snow", "weather.rain", "weather.rain.above", "weather.snow"):
            return True
        return re.fullmatch(r"(?:.*/)?weather/(?:rain|snow)\d*", key) is not None

    def object_position(self, x, y, z):
        """用同一个比例把远处声源放进 ±2 的对象坐标范围，保留方向。"""
        x, y, z = x * self.distance_scale, y * self.distance_scale, z * self.distance_scale
        factor = 2.0 / max(2.0, abs(x), abs(y), abs(z))
        return x * factor, y * factor, z * factor

    # 循环接缝的等功率交叉淡化长度（秒）。主体首尾都是满能量噪声，
    # 50ms 足以抹掉切点的瞬态，又不会明显改变雨声的颗粒感。
    LOOP_FADE_SEC = 0.05

    @staticmethod
    def loop_body_range(samples, win_sec=0.1, thr_ratio=0.75):
        """定位素材的"满能量主体"区间，跳过开头淡入与结尾淡出。

        MC 的天气素材（rain1.ogg 等）是为一次性播放做的：开头约 200ms 淡入，
        结尾约 150ms 淡出到 0。直接首尾相接循环，每 2 秒就有一次
        "渐弱到无声 -> 重新渐强"的空洞——实测包络最低点只有平均值的 2%
        （-32.5 dB），人耳听到的就是周期性断点。

        返回 (start, end)。若素材没有明显淡入淡出，返回整段 (0, len)。
        """
        L = len(samples)
        W = max(1, int(RATE * win_sec))
        n = (L - W) // W
        if n < 3:
            return 0, L
        env = []
        for i in range(n):
            a = i * W
            seg = samples[a:a + W]
            env.append(math.sqrt(sum(x * x for x in seg) / W))
        med = sorted(env)[len(env) // 2]
        if med <= 1e-6:
            return 0, L
        thr = med * thr_ratio
        start = 0
        for i, v in enumerate(env):
            if v >= thr:
                start = i * W
                break
        end = L
        for i in range(n - 1, -1, -1):
            if env[i] >= thr:
                end = (i + 1) * W
                break
        # 去掉的部分太少（本就无缝）或主体过短，都不做裁剪
        if end - start < RATE // 2 or (start + (L - end)) < L * 0.03:
            return 0, L
        return start, end

    def _loopify(self, path, samples):
        """为循环播放准备样本：掐掉淡入淡出段，返回 (body, loop_len, fade_len)。

        结果按音效路径缓存：天气槽位每次重启都要用同一份数据，
        重新做一次包络分析要几十毫秒，会顶掉渲染节奏造成欠载。
        """
        hit = self.loop_cache.get(path)
        if hit is not None:
            return hit
        # 诊断开关：SKYA_LOOP_FIT=0 可退回"整段直接回绕"，用于对照断点。
        if os.environ.get("SKYA_LOOP_FIT", "1") == "0":
            res = (samples, len(samples), 0)
            self.loop_cache[path] = res
            dbg("LOOP_FIT disabled for %s" % path[:48])
            return res
        start, end = self.loop_body_range(samples)
        if start == 0 and end == len(samples):
            res = (samples, len(samples), 0)      # 无缝素材，硬回绕即可
        else:
            body = samples[start:end]
            fade = min(int(RATE * self.LOOP_FADE_SEC), len(body) // 8)
            res = (body, len(body) - fade, fade)
            dbg("LOOP_FIT %s trim=%.2f~%.2fs body=%.2fs fade=%dms" %
                (path[:48], start / RATE, end / RATE, len(body) / RATE,
                 fade * 1000 // RATE))
            if self.verbose:
                print("  [loop-fit] %-34s 裁掉头 %.0fms / 尾 %.0fms，主体 %.2fs，交叉 %dms"
                      % (path[-34:], start / RATE * 1000, (len(samples) - end) / RATE * 1000,
                         len(body) / RATE, fade * 1000 // RATE)); F()
        self.loop_cache[path] = res
        return res

    @staticmethod
    def step_material(path):
        """minecraft:block.grass.step -> grass；非方块音效返回空串。"""
        p = path.lower().replace("minecraft:", "")
        parts = [x for x in p.split(".") if x]
        if len(parts) >= 3 and parts[0] == "block":
            return parts[1]
        return ""

    def volume_cal(self, path):
        """按音效类型还原原版播放音量。

        报文里的 volume 恒为 1.0（SoundInstance.getVolume() 在本版本拿不到
        真实播放值），而 MC 在 playStepSound / playHitSound 里对 SoundType
        音量再乘了系数。不还原就会把脚步放大 6.7 倍。见 __init__ 说明。

        脚步再叠一层材质增益：素材本身响度差 20 dB 以上，草地、苔藓这类
        柔软地表需要单独抬，否则"还原原版"等于把它们还原成听不见。
        """
        if path.endswith(".step") or ".step." in path:
            return self._step_gain.get(self.step_material(path), self.step_cal)
        if path.endswith(".hit") or ".hit." in path:
            return self.hit_cal
        return 1.0

    def find_slot_by_uid(self, uid):
        """按 uid 找在播槽位；找不到返回 None。

        uid 是 mod 侧给循环音效分配的一次性编号。不用 path 找是因为
        eventId 是 Identifier（minecraft:block.fire.ambient），三个熔炉同时响
        时完全一样，按 path 匹配会更新错对象。
        """
        if uid <= 0:
            return None
        for s in self.slots:
            if s.busy and s.uid == uid:
                return s
        return None

    def handle_update(self, ev):
        """循环音效的实时刷新：位置、遮挡、音量。

        为什么需要它：SoundEngine.play 对循环音效只调用一次，mod 侧 0.1.3
        把遮挡算在 send() 里，于是熔炉、水流这些长音的遮挡被冻在起播那一刻，
        玩家走到墙后声音不会变闷。mod 现在每 200ms 挑最显著的几个重算并发这条。

        只改参数、不碰 cursor/samples：这是"同一个声音还在响，只是环境变了"，
        重启播放会打断循环、还会重新触发淡入，听感就是每隔一会儿"顿一下"。
        """
        slot = self.find_slot_by_uid(ev.get("uid", 0))
        if slot is None:
            # 槽位已被抢占或播完：这个循环音效实际已经不在播了。
            # mod 侧稍后会收到 stop（或已经发了），这里静默忽略，不要复活它。
            return
        occ = max(0.02, min(1.0, ev.get("occlusion", 1.0)))
        dist = math.sqrt(ev["x"] * ev["x"] + ev["y"] * ev["y"] + ev["z"] * ev["z"])

        changed = abs(occ - slot.occ) > 1e-3
        slot.pos = self.object_position(ev["x"], ev["y"], ev["z"])
        slot.occ = occ
        slot.water_depth = ev.get("water_depth", 0.0)
        slot.air_fc = self.spawn_fc(dist, occ)
        # 只改 volume，不动 vol_now：渲染循环里 vol_now 按 150ms 一阶跟随 volume，
        # 直接赋 vol_now 会跳过平滑，墙后音量突变就是"咔"的一声。
        slot.volume = (ev["volume"] * self.volume_cal(slot.path) * occ
                       if dist <= self.max_distance else 0.0)
        if changed and self.verbose:
            print("  [upd] uid=%d occ=%.2f fc=%.0f" %
                  (slot.uid, occ, slot.air_fc)); F()

    def handle_stop(self, ev):
        """循环音效被 MC 停掉：淡出后回收槽位。

        修的是"幽灵声源"：mod 只拦了 play、没拦 stop 时，MC 停掉水流/熔炉，
        桥接器完全不知道，它会永远原地循环，直到被新音效抢占槽位为止。
        听感就是"我已经走开了，那个声音还在那边响"。

        用 120ms 淡出而不是立即 busy=False：循环音效正在满音量播放，
        硬切会在波形中间截断，产生一声"啪"。
        """
        if ev.get("all"):
            self.wx_raining = False
            self.wx_level = 0.0
            self.wx_t = 0.0
            self.weather_asset = None
            self.last_spawn.clear()
            for s in self.slots:
                if not s.busy:
                    continue
                if s.is_weather:
                    s.weather_ending = True
                else:
                    s.stop_pending = True
                s.gain_to = 0.0
                s.gain_sec = 0.12
            return
        slot = self.find_slot_by_uid(ev.get("uid", 0))
        if slot is not None:
            slot.stop_pending = True
            slot.gain_to = 0.0
            slot.gain_sec = 0.12
            dbg("STOP uid=%d %s" % (slot.uid, slot.path[:40]))

    def spawn(self, ev, r):
        now = time.perf_counter()

        # 天气音效专用通道：MC 把雨声拆成多个散布在玩家上方周围的世界点声源
        # （x/z 在 ±10 浮动），逐个放进动态对象会让 LCR/后方都有雨声。
        # 这里统一收到一个专用槽位，固定头顶 (0,2,0)、循环播放，雨停后超时自动关。
        weather_id = ev.get("event") or ev["path"]
        if self.is_weather(weather_id):
            slot = self.weather_slot
            if slot is None:
                return
            # 头顶雨声（above）：雨打在盖住你的结构上，靠结构传声。
            # 除了原有的 0.85 压低，再按"声源离你多远"衰减 —— 往下挖几格封顶后
            # 报文里的 y 会变大，屋顶雨声自然变弱，不必再另判"是否被封死"。
            above = "above" in weather_id.lower()
            kind = "above" if above else "rain"
            if above:
                target_vol = (ev["volume"] * self.rain_above_gain
                              * self.weather_above_dist_gain(ev.get("y", 0.0)))
            else:
                target_vol = ev["volume"]
            # 已在循环播放同一个天气音效：只刷新时间戳与水位，不重新解码/重启
            if slot.busy and slot.is_weather:
                old_depth = slot.water_depth
                slot.last_seen = now
                slot.water_depth = ev.get("water_depth", 0.0)
                slot.volume = target_vol
                slot.weather_kind = kind
                # 淡出途中雨又来了：把包络拉回来，别让正在关的槽位继续沉下去
                if slot.weather_ending:
                    slot.weather_ending = False
                    slot.gain_to = 1.0
                    slot.gain_sec = self.weather_fade_in * 0.6
                    dbg("WEATHER_RESUME (event arrived during fade-out)")
                self.stats["skip_dup"] += 1
                # 深度变化时留痕：否则"水下低通到底有没有启用"在日志里完全看不见
                if abs(slot.water_depth - old_depth) > 0.5:
                    fc = max(220.0, 1600.0 - slot.water_depth * 120.0)
                    dbg("WEATHER_DEPTH %.1f -> %.1f (lowpass cutoff=%.0fHz)" %
                        (old_depth, slot.water_depth, fc if slot.water_depth > 0.3 else 0.0))
                    if self.verbose:
                        print("  [weather-depth] %.1f -> %.1f 格, cutoff=%.0fHz" %
                              (old_depth, slot.water_depth,
                               fc if slot.water_depth > 0.3 else 0.0)); F()
                return
            raw, asset = self.provider.decode(ev["path"])
            if not raw:
                self.stats["miss"] += 1
                dbg("MISS weather path=%s" % ev["path"])
                return
            self.stats["decoded"] += 1
            # 掐掉素材自带的淡入淡出段，否则每 2 秒一个周期性断点
            samples, loop_len, fade_len = self._loopify(ev["path"], raw)
            # 缓存素材：洞里 MC 可能几十秒不发一条事件，天气状态一恢复就要能
            # 立刻出声，不能等下一次事件。缓存的正是已经掐好头尾的循环体。
            self.weather_asset = (samples, loop_len, fade_len, asset, ev["path"], kind)
            slot.samples = samples
            slot.loop_len = loop_len
            slot.fade_len = fade_len
            slot.cursor = 0
            slot.pos = (0.0, 2.0, 0.0)   # 强制头顶
            slot.volume = target_vol
            slot.vol_now = target_vol    # 音量先到位，只让包络淡入，避免双重渐强
            slot.looping = True          # 天气音效循环，避免频繁重启与断续
            slot.gain = 0.0              # 从静音淡入：雨声重新出现不再是硬起
            slot.gain_to = 1.0
            slot.gain_sec = self.weather_fade_in
            slot.weather_ending = False
            slot.asset = asset
            slot.path = ev["path"]
            slot.weather_kind = kind
            slot.busy = True
            slot.is_weather = True
            slot.last_seen = now
            slot.water_depth = ev.get("water_depth", 0.0)
            slot.lp_prev = 0.0
            slot.started = now
            self.stats["played"] += 1
            dbg("PLAY_WEATHER %s -> %s @(0,2,0) loop=1 depth=%.1f loop=%.2fs fade=%dms" %
                (ev["path"], asset, slot.water_depth, loop_len / RATE, fade_len * 1000 // RATE))
            if self.verbose:
                print("  [play-weather] %-30s -> %-38s @(0.0,2.0,0.0) depth=%.1f" %
                      (ev["path"][:30], asset[-38:], slot.water_depth)); F()
            return

        # 防线0：relative 音效（玩家自己的脚步、物品栏、UI）坐标恒为 (0,0,0)，
        # 没有世界方位。放进动态对象会被固定渲染在正前方，比原声更糟；
        # 天气音效已在上面单独处理，不会走到这里。
        if ev.get("relative"):
            self.stats["skip_relative"] += 1
            dbg("SKIP_RELATIVE path=%s" % ev["path"])
            return

        # 防线1：距离过滤。远环境音（试炼刷怪笼等带世界坐标几百格）必须丢弃，
        # 否则每个 2.6 秒长、每秒十几个，会占满所有槽位 -> 真正想听的声音发不出。
        dist = math.sqrt(ev["x"] ** 2 + ev["y"] ** 2 + ev["z"] ** 2)
        if dist > self.max_distance:
            self.stats["skip_far"] += 1
            dbg("SKIP_FAR d=%.1f path=%s" % (dist, ev["path"]))
            return

        # 防线2：同音效节流。防止同一高频环境音反复抢占槽位。
        # 200ms 内相同 path 不重复播放；挖石头连续点击间隔通常 >200ms，不受影响。
        uid = ev.get("uid", 0) if ev["looping"] else 0
        previous = self.find_slot_by_uid(uid)
        if uid:
            if previous is not None and not previous.stop_pending:
                self.stats["skip_dup"] += 1
                return
        else:
            last = self.last_spawn.get(ev["path"], 0.0)
            if now - last < 0.2:
                self.stats["skip_dup"] += 1
                return
            self.last_spawn[ev["path"]] = now

        samples, asset = self.provider.decode(ev["path"])
        if not samples:
            self.stats["miss"] += 1
            dbg("MISS path=%s (no asset)" % ev["path"])
            if self.verbose:
                print("  [miss] %s (no asset)" % ev["path"]); F()
            return
        self.stats["decoded"] += 1
        dbg("DECODED path=%s -> %s samples=%d" %
            (ev["path"], asset, len(samples) if samples else 0))

        sx, sy, sz = self.object_position(ev["x"], ev["y"], ev["z"])

        # 自身音效定位修正：脚步、受击、进食这类锚在玩家身上的音效，报文坐标
        # 恒为 (0,0,0)（实测 minecraft:block.stone.step -> 0.000|0.000|-0.000）。
        # 动态对象正好压在听者原点上时，Atmos 拿不到方位线索，实测被判到后方，
        # 于是"自己的脚步从背后传来"。这里只对**贴着听者**的音效做修正：
        # 水平 0.25 格内、且垂直 0.6 格内。垂直判据不能少——正上方的音效
        # （头顶方块、雨）水平偏移同样是 0，误伤它会把"头顶"改写成"前下方"。
        # 修正量：往前 self_fwd（报文/Atmos 里 -z 是前）、往下 self_drop
        # （脚在耳朵下方约 1.6 格），听感就是自己踩出来的。
        if abs(sx) <= 0.25 and abs(sz) <= 0.25 and abs(sy) <= 0.60:
            sx = 0.0
            sz = -self.self_fwd
            sy -= self.self_drop
            dbg("SELF_OFFSET %s -> (%.2f,%.2f,%.2f)"
                % (ev["path"][:32], sx, sy, sz))

        # 选槽位：优先空闲，其次已播完，最后抢占进度最靠后的（最接近播完的）
        # 天气槽位（slots[0]）保留给雨雪，普通音效不得占用
        effects = [s for s in self.slots if s is not self.weather_slot]
        if not effects:
            effects = self.slots
        slot = previous or next((s for s in effects if not s.busy), None)
        if slot is None:
            for s in effects:
                if s.exhausted():
                    slot = s
                    break
        if slot is None:
            def progress(s):
                if not s.samples:
                    return 1.0
                return s.cursor / float(len(s.samples))
            slot = max(effects, key=progress)
            self.stats["preempt"] += 1
            dbg("PREEMPT %s (progress=%.2f)" % (slot.path, progress(slot)))

        # 占用槽位（对象指针不变，只换内容）
        if ev["looping"]:
            samples, loop_len, fade_len = self._loopify(ev["path"], samples)
        else:
            loop_len, fade_len = len(samples), 0
        slot.samples = samples
        slot.loop_len = loop_len
        slot.fade_len = fade_len
        slot.cursor = 0
        slot.lp_prev = 0.0          # 新音效必须清掉上一个音效的滤波器残留
        slot.water_depth = ev.get("water_depth", 0.0)   # 一次性音效也要吃水下低通
        slot.pos = (sx, sy, sz)
        # 遮挡：mod 侧射线算出的透射率（老版 mod 没有这一段，取 1.0）。
        # 音量直接乘上去（墙后=更小），音色由 spawn_fc 一起给出（墙后=更闷）。
        occ = max(0.02, min(1.0, ev.get("occlusion", 1.0)))
        vol = ev["volume"] * self.volume_cal(ev["path"]) * occ
        slot.volume = vol
        slot.vol_now = vol            # 一次性音效不需要音量渐强，直接到位
        slot.occ = occ
        slot.air_fc = self.spawn_fc(dist, occ)
        slot.gain = 1.0               # 清掉上一个音效可能残留的淡出包络
        slot.gain_to = 1.0
        slot.gain_sec = 0.0
        slot.weather_ending = False
        slot.looping = ev["looping"]
        slot.asset = asset
        slot.path = ev["path"]
        # uid：循环音效才有；SKYA_UPD / SKYA_STOP 靠它定位这个槽位
        slot.uid = uid
        slot.stop_pending = False
        slot.busy = True
        slot.started = now

        self.stats["played"] += 1
        dbg("PLAY %s -> %s @(%.1f,%.1f,%.1f) vol=%.3f(cal) loop=%d depth=%.1f occ=%.2f fc=%.0f" %
            (ev["path"][:40], str(asset)[-40:], sx, sy, sz,
             vol, ev["looping"], slot.water_depth, occ, slot.air_fc))
        if self.verbose:
            print("  [play] %-28s -> %-42s @(%.1f,%.1f,%.1f)" %
                  (ev["path"][:28], asset[-42:], sx, sy, sz)); F()

    # ---------- 渲染 ----------
    def weather_rain_target(self, above=False):
        """可见淋雨面占比 -> 雨声强度（0..1）。

        rain 是物理量本身，不再是代理指标：mod 从耳朵向全向打 32 条射线，
        数"第一跳就命中、朝上、头顶没遮挡"的面占多少（相当于下半球比例），
        也就是你能直接看到多少正在被雨淋的地面/水面。
        对无限大平面，每个立体角元的贡献相同（面元面积 ∝ r² 与 1/r² 抵消），
        所以直接数方向比例就是声强，不需要再压幂。

        典型值：旷野 1.0；天坑底 0.5~0.85；刚进洞口 0.2~0.4；洞内深处 0。

        两个通道分开算，因为它们是两种不同的物理来源：
          rain （露天）：雨打在你能看见的湿面上 —— 直达声，看不见就基本没有。
                 下限 0.03（-30dB），只留一丝"墙缝漏进来的雨"。
          above（头顶）：雨打在盖住你的屋顶/岩层上 —— 结构传声，与能否看见雨面
                 无关，所以下限给 0.12（-18dB），比露天略高。

        v0.6.2 曾把两者统一成 `0.30 + 0.70·g^0.55`，结果 g=0 的**所有**封闭空间
        （屋里、地窖、封死的洞）都被钉在 0.30 这块地板上，听感完全一样。
        玩家反馈"在羊毛房子底下挖洞把自己封起来，雨声一点都没减小"就是这么来的：
        不是封死后没降，而是进到任何一个看不见雨面的地方之后，它就不再变了。
        """
        if self.env_rain is None:
            return 1.0                  # 老版 mod 没有这个字段，别乱压
        g = max(0.0, min(1.0, self.env_rain))
        # 雨越大越响；天气报文过期时不做这层，避免误伤
        if self.wx_t and (time.monotonic() - self.wx_t) < 3.0:
            g *= 0.6 + 0.4 * max(0.0, min(1.0, self.wx_level))
        if above:
            # g=0 → 0.12（结构传声）；g=0.32（檐下/天坑底）→ 0.59；g=1 → 1.00
            f = self.rain_above_floor
            return max(0.0, min(1.0, f + (1.0 - f) * (g ** 0.55)))
        # 露天下限压到 0.03，同时把中段抬住，别回到 v0.6.1"天坑底只剩 -10dB"：
        #   g=0 → 0.03（-30dB，封死几乎无声）   g=0.32 → 0.61（-4.3dB，仍响）
        #   g=0.5 → 0.74                        g=1.00 → 1.00（与原版等响）
        f = self.rain_floor
        return max(0.0, min(1.0, f + (1.0 - f) * (g ** 0.45)))

    # 头顶雨声的参考距离（格）：MC 把"雨滴砸在屋顶"的声源放在玩家上方 2~3 格，
    # 报文里的 y 就是它。3.5 格内不衰减，之后按球面扩散 1/d 衰减。
    WEATHER_ABOVE_REF = 3.5

    @classmethod
    def weather_above_dist_gain(cls, y):
        """屋顶雨声的距离衰减：隔着的地板/空气越厚，结构传声越弱。

        站在地上时 y≈3.5；往下挖几格再封顶，y 跟着变大，于是"挖得越深越听不到
        雨打屋顶"是自然结果，不需要再引入额外的判据。
        """
        try:
            d = float(y)
        except (TypeError, ValueError):
            return 1.0
        if d <= cls.WEATHER_ABOVE_REF:
            return 1.0
        return max(0.15, min(1.0, cls.WEATHER_ABOVE_REF / d))

    def _stop_weather_slot(self):
        ws = self.weather_slot
        if ws is None:
            return
        ws.busy = False
        ws.is_weather = False
        ws.weather_kind = ""
        ws.weather_ending = False
        ws.lp_prev = 0.0

    def _start_weather_slot(self):
        """天气状态说在下雨、但槽位是空的（洞里收不到事件）时主动起播。"""
        ws = self.weather_slot
        if ws is None or (ws.busy and ws.is_weather):
            return
        data = self.weather_asset
        if data is None:
            # 从没收到过雨声事件（比如一进游戏就在洞里）：直接按事件 id 解码
            raw, asset = self.provider.decode("minecraft:weather.rain")
            if not raw:
                return
            samples, loop_len, fade_len = self._loopify("minecraft:weather.rain", raw)
            data = (samples, loop_len, fade_len, asset, "minecraft:weather.rain", "rain")
            self.weather_asset = data
        samples, loop_len, fade_len, asset, path, kind = data
        ws.samples = samples
        ws.loop_len = loop_len
        ws.fade_len = fade_len
        ws.cursor = 0
        ws.pos = (0.0, 2.0, 0.0)
        # 缓存的素材可能是檐下（above）版本，起播时补上它该有的压低，
        # 否则雨一停又下、且这次没有新事件时，会以露天的音量起播。
        ws.volume = self.rain_above_gain if kind == "above" else 1.0
        ws.vol_now = ws.volume
        ws.looping = True
        ws.asset = asset
        ws.path = path
        ws.weather_kind = kind
        ws.busy = True
        ws.is_weather = True
        ws.water_depth = 0.0
        ws.lp_prev = 0.0
        ws.air_fc = 0.0        # 天气固定在头顶几格，不吃距离低通
        ws.occ = 1.0
        ws.last_seen = time.perf_counter()
        ws.started = time.perf_counter()
        # 自启用 1.4s 淡入：比事件触发的 0.6s 更长，因为这是在"本来没声音的
        # 位置"把雨声补出来，太快会像凭空插进来一段素材。
        ws.gain = 0.0
        ws.gain_to = 1.0
        ws.gain_sec = 1.4
        ws.weather_ending = False
        dbg("WEATHER_AUTOSTART path=%s (raining, no events)" % path)
        if self.verbose:
            print("  [weather-start] 天气在下雨但收不到事件，自动起播 %s" % path[-40:]); F()

    def weather_tick(self, now):
        """天气槽位的主控：天空可见度 -> 增益，天气状态 -> 存在与否。

        优先级：mod 直报的 SKYA_WX（1 Hz，事实）> 雨声事件超时（兜底）。
        这样洞里"MC 不发事件但天还在下"不会把雨声关掉，走出来也不会硬起。
        """
        # 天空可见度平滑：0.8s 时间常数。走近洞口时雨声跟着脚步连续变强，
        # 这条曲线就是"模拟现实"的主体，时间判定只负责雨真停时的收尾。
        dt = min(0.15, max(0.0, now - self._rain_t)) if self._rain_t else 0.01
        self._rain_t = now
        self.weather_rain_mul += ((self.weather_rain_target() - self.weather_rain_mul)
                                  * min(1.0, dt / 0.8))
        self.weather_above_mul += ((self.weather_rain_target(above=True)
                                    - self.weather_above_mul) * min(1.0, dt / 0.8))

        ws = self.weather_slot
        if ws is None:
            return
        wx_age = (time.monotonic() - self.wx_t) if self.wx_t else 1e9
        wx_fresh = wx_age < 3.0

        if ws.busy and ws.is_weather:
            target = (0.0, 2.0, 0.0) if ws.weather_kind == "above" else self.rain_position
            blend = 1.0 - math.exp(-dt / 0.10)
            ws.pos = tuple(v + (t - v) * blend for v, t in zip(ws.pos, target))

        if wx_fresh and self.wx_raining:
            if not (ws.busy and ws.is_weather):
                self._start_weather_slot()
                return
            if ws.weather_ending:       # 淡出途中雨又下起来了
                ws.weather_ending = False
                ws.gain_to = 1.0
                ws.gain_sec = max(0.8, self.weather_fade_in)
            ws.last_seen = now
            return

        if wx_fresh and not self.wx_raining:
            if ws.busy and ws.is_weather and not ws.weather_ending:
                ws.weather_ending = True
                ws.gain_to = 0.0
                ws.gain_sec = self.weather_fade_out
                dbg("WEATHER_FADE_OUT (isRaining=false)")
                if self.verbose:
                    print("  [weather-end] 雨停，%.1fs 淡出" % self.weather_fade_out); F()
                return
            if ws.busy and ws.is_weather and ws.gain <= 0.001:
                self._stop_weather_slot()
                dbg("WEATHER_END (faded out, isRaining=false)")
            return

        # ---- 兜底：老版 mod 或天气报文丢包，退回"事件超时"判据 ----
        if not ws.busy or not ws.is_weather:
            return
        if not ws.weather_ending and now - ws.last_seen > self.weather_timeout:
            ws.weather_ending = True
            ws.gain_to = 0.0
            ws.gain_sec = self.weather_fade_out
            dbg("WEATHER_FADE_OUT (no events for %.0fs)" % self.weather_timeout)
            if self.verbose:
                print("  [weather-end] 雨停，%.1fs 淡出" % self.weather_fade_out); F()
            return      # 当帧只启动淡出，回收留到下一帧（gain 还没走过）
        if ws.weather_ending and ws.gain <= 0.001:
            self._stop_weather_slot()
            dbg("WEATHER_END (faded out)")

    def render_loop(self):
        """渲染主循环：音频端点丢失时自动重建整条流。

        为什么需要这层：ISpatialAudioClient 的指针在设备切换/独占抢占/驱动
        重置后会变成野指针，继续调 vtbl 就是访问冲突，进程无声消失、日志里
        连 traceback 都没有。所以 _render_once 一旦发现取缓冲连续失败就抛
        StreamLost 主动放弃旧流，由这里重建，而不是硬撑到崩溃。
        """
        attempt = 0
        while self.running:
            try:
                self._render_once()
                if not self.running:
                    break
                # 内层返回但没被要求退出，说明流自己结束了，也走重建
                raise StreamLost("渲染循环意外结束")
            except StreamLost as e:
                attempt += 1
                print("[Bridge] 音频端点丢失（%s），第 %d 次重建…" % (e, attempt)); F()
                dbg("STREAM_LOST %s (attempt=%d)" % (e, attempt))
                if attempt > 8:
                    print("[Bridge] 连续 %d 次重建失败，放弃。请检查"
                          "「Windows 空间音效」是否仍为 Dolby Atmos for Home Theater"
                          % attempt); F()
                    break
                # 退避：设备真的不在时不要疯狂重建刷日志
                time.sleep(min(2.0, 0.4 * attempt))
            except Exception as e:
                print("[Bridge] ERROR: %s" % e); F()
                import traceback
                traceback.print_exc()
                break
        self.running = False

    def _render_once(self):
        r = None
        try:
            # 重建时必须清空旧槽位：上一个流里的动态对象指针已经失效，
            # 继续持有只会重复访问野指针。
            self.slots = []
            self.weather_slot = None
            self.beds = []
            self.beds_tried = False
            self.weather_rms = []
            if self.output_meter is not None:
                self.output_meter.reset()

            r = AtmosRenderer(dynamic_count=self.max_dyn)
            r.init()
            self.renderer = r
            print("[Bridge] Atmos stream started (max dyn=%d)" % self.max_dyn); F()
            self.init_slots(r)
            if not self.reverb_on:
                print("[Bridge] reverb off (--no-reverb / SKYA_REVERB=0)"); F()

            report_t = time.perf_counter()
            buf_fail = 0           # 连续取缓冲失败次数，判定端点是否已死
            while self.running:
                client = self.meter_client
                meter = self.gui_meter if client and time.monotonic() < client[1] else self.output_meter
                # 收新事件（非阻塞，最多一次处理 32 个）
                for _ in range(32):
                    try:
                        ev = self.events.get_nowait()
                    except queue.Empty:
                        break
                    # 控制类事件（刷新/停止）与音效事件同队列到音频线程，
                    # 保证改槽位的只有这一个线程。
                    kind = ev.get("type")
                    if kind == "weather":
                        self.wx_raining = ev["raining"]
                        self.wx_level = ev["level"]
                        self.wx_t = ev["time"]
                        continue
                    if kind == "upd":
                        self.handle_update(ev)
                        continue
                    if kind == "stop":
                        self.handle_stop(ev)
                        continue
                    self.spawn(ev, r)

                # 等系统通知
                wait = kernel32.WaitForSingleObject(r.event, 10)
                if wait == 0:
                    kernel32.ResetEvent(r.event)

                dc = ctypes.c_uint32()
                frames = ctypes.c_uint32()
                hr = fn(r.pStream, 8, HRESULT, ctypes.POINTER(ctypes.c_uint32),
                        ctypes.POINTER(ctypes.c_uint32))(
                      r.pStream, ctypes.byref(dc), ctypes.byref(frames))
                if hr < 0 or frames.value == 0:
                    # 偶发空帧是正常的（设备空闲），但**连续**失败说明端点已死。
                    # 阈值 100 帧 × 10ms ≈ 1 秒：足够容错，又不至于拖到在野指针上
                    # 调 GetBuffer 直接崩掉进程。
                    buf_fail += 1
                    if buf_fail > 100:
                        raise StreamLost("GetCurrentBufferSize hr=%s 连续 %d 次"
                                         % (hx(hr), buf_fail))
                    continue
                buf_fail = 0
                n = frames.value

                # 静态床只能在 BeginUpdating..EndUpdating 之间激活（窗口外
                # 返回 0x8889000B OBJECT_NOT_AVAILABLE），所以第一帧在这里做。
                if (self.reverb_on or self.wind.tracks) and not self.beds_tried:
                    self.beds_tried = True
                    self.init_beds(r)
                self.apply_room_req()
                self.apply_env()

                # 干声汇总缓冲：所有槽位的输出按距离加权送到混响一路（单声道）。
                # 混响属听者而非声源，所以只需要一路总线，不占动态对象槽位。
                mix = [0.0] * n if self.beds else None

                # 关键：每帧遍历所有槽位，无论有无音效都必须写满缓冲。
                # 空闲槽位写静音（memset 0），保证动态对象永不失效。
                for slot_index, s in enumerate(self.slots):
                    buf = ctypes.c_void_p()
                    nbytes = ctypes.c_uint32()
                    hrb = fn(s.obj, 3, HRESULT, ctypes.POINTER(ctypes.c_void_p),
                             ctypes.POINTER(ctypes.c_uint32))(
                           s.obj, ctypes.byref(buf), ctypes.byref(nbytes))
                    if hrb < 0 or not buf.value:
                        continue
                    nsamp = min(n, nbytes.value // 4)
                    if nsamp <= 0:
                        continue

                    if s.busy and s.samples is not None:
                        src = s.samples
                        dst = ctypes.cast(buf, ctypes.POINTER(ctypes.c_float))
                        # ---- 包络 / 音量平滑（按本块时长推进）----
                        # 天气槽位的起停必须渐变：MC 的雨声事件是成簇的，
                        # 稀疏处 6 秒收不到一条就会被判成"雨停"，硬切硬起
                        # 听起来就是"某个地方雨声突然变大/突然没了"。
                        dt = nsamp / float(RATE)
                        if s.gain_sec > 0.0:
                            step = dt / s.gain_sec
                            if s.gain < s.gain_to:
                                s.gain = min(s.gain_to, s.gain + step)
                            elif s.gain > s.gain_to:
                                s.gain = max(s.gain_to, s.gain - step)
                        else:
                            s.gain = s.gain_to
                        # SKYA_STOP 的淡出走完之后才真正让出槽位。
                        # 不在这里 busy=False 的话，一个已经被 MC 停掉的循环音效
                        # 会继续占着动态对象，直到被新音效抢占——期间一直是静音，
                        # 但槽位池（16 个）会被这些僵尸慢慢占满。
                        if s.stop_pending and s.gain <= 0.001:
                            s.stop_pending = False
                            s.busy = False
                            s.uid = 0
                            dbg("SLOT_RELEASED %s" % s.path[:40])
                        # 檐下(above)与露天(rain)来回切换时音量差 3~5dB，
                        # 直接赋值会有台阶，这里用 150ms 跟随抹平。
                        if abs(s.volume - s.vol_now) > 1e-4:
                            s.vol_now += (s.volume - s.vol_now) * min(1.0, dt / 0.15)
                        else:
                            s.vol_now = s.volume
                        # 雨声强度由"可见淋雨面占比"连续决定（v0.6.1 起；此前
                        # v0.6.0 用的是"头顶天空可见度"，那只是代理量）：越接近
                        # 洞口越响，不是走到某个点才突然出现（见 weather_rain_target）。
                        # 露天成分与头顶成分各用各的乘子：封死的洞里前者趋 0，
                        # 后者只剩结构传声，两者都不会再被同一块地板锁住。
                        if s.is_weather:
                            sky_mul = (self.weather_above_mul
                                       if s.weather_kind == "above"
                                       else self.weather_rain_mul)
                        else:
                            sky_mul = 1.0
                        gain = max(0.0, min(1.0, s.vol_now * s.gain * sky_mul))

                        # 水下闷声：**所有**音效在水下都做一阶低通，不只雨声。
                        # 水对高频的衰减是介质属性，挖方块、怪物、爆炸一样会被闷住；
                        # 只有雨声变闷、石头声依旧清脆，是水下体验的破绽。
                        # 空气（depth<=0）不滤波。
                        # 衰减分档：天气是持续环境声，压得多（0.08/格，下限 0.25）；
                        # 一次性音效压得少（0.03/格，下限 0.60），否则水下听不清
                        # 挖掘反馈，会误判成 mod 没生效。
                        # 注：一次性音效的 depth 在 spawn 那一刻取一次，播放中
                        # 玩家浮沉不会重算——短音效（<1s）无需更精细。
                        depth = s.water_depth
                        fc_water = 0.0
                        if depth > 0.3:
                            fc_water = max(220.0, 1600.0 - depth * 120.0)
                            if s.is_weather:
                                gain *= max(0.25, 1.0 - depth * 0.08)
                            else:
                                gain *= max(0.60, 1.0 - depth * 0.03)
                        # 空气吸收 / 遮挡带来的距离音色：与水下低通**取更狠的那个**，
                        # 不串两级——串起来会变成 12 dB/oct，远处的雨声会糊成一团。
                        cand = [f for f in (fc_water, s.air_fc) if f > 0.0]
                        fc = min(cand) if cand else 0.0
                        if fc > 0.0:
                            alpha = 1.0 - math.exp(-2.0 * math.pi * fc / RATE)
                        else:
                            alpha = 0.0

                        if s.looping:
                            # 循环播放：主体首尾在接缝处等功率交叉淡化。
                            # 素材自带的淡出段已被裁掉，这里只抹平切点瞬态，
                            # 因此不会再有周期性音量空洞（断点）。
                            P = s.loop_len or len(src)
                            fl = s.fade_len
                            cur = s.cursor
                            if cur >= P:
                                cur %= P
                            prev = s.lp_prev
                            if alpha > 0.0:
                                for i in range(nsamp):
                                    if fl and cur < fl:
                                        w = cur * (math.pi * 0.5) / fl
                                        v = (src[P + cur] * math.cos(w)
                                             + src[cur] * math.sin(w))
                                    else:
                                        v = src[cur]
                                    prev += alpha * (gain * v - prev)
                                    dst[i] = prev
                                    cur += 1
                                    if cur >= P:
                                        cur = 0
                                s.lp_prev = prev
                            else:
                                s.lp_prev = 0.0
                                for i in range(nsamp):
                                    if fl and cur < fl:
                                        w = cur * (math.pi * 0.5) / fl
                                        dst[i] = gain * (src[P + cur] * math.cos(w)
                                                         + src[cur] * math.sin(w))
                                    else:
                                        dst[i] = gain * src[cur]
                                    cur += 1
                                    if cur >= P:
                                        cur = 0
                            s.cursor = cur
                            if s.is_weather:
                                # 天气输出电平监测：按 50ms 聚合成一个 RMS，
                                # 再看相邻窗之间的最大跌幅。真正的"断点"是瞬间塌陷，
                                # 表现为一次 >20dB 的骤降；而整体电平（如潜入水下）
                                # 是渐变的，不会误判。
                                acc = 0.0
                                cnt = 0
                                for i in range(0, nsamp, 4):
                                    v = dst[i]
                                    acc += v * v
                                    cnt += 1
                                if cnt:
                                    self.wacc += acc
                                    self.wcnt += cnt
                                    self.wframes += 1
                                    if self.wframes >= 5:
                                        self.weather_rms.append(
                                            math.sqrt(self.wacc / self.wcnt))
                                        if len(self.weather_rms) > 1200:
                                            del self.weather_rms[:600]
                                        self.wacc = 0.0
                                        self.wcnt = 0
                                        self.wframes = 0
                        else:
                            remaining = len(src) - s.cursor
                            m = min(nsamp, remaining)
                            if m > 0:
                                cur = s.cursor
                                prev = s.lp_prev
                                if alpha > 0.0:
                                    for i in range(m):
                                        prev += alpha * (gain * src[cur + i] - prev)
                                        dst[i] = prev
                                    s.lp_prev = prev
                                else:
                                    s.lp_prev = 0.0
                                    for i in range(m):
                                        dst[i] = gain * src[cur + i]
                                s.cursor += m
                            # 尾部补静音
                            if m < nsamp:
                                ctypes.memset(buf.value + m * 4, 0, (nsamp - m) * 4)
                            if s.cursor >= len(src):
                                s.busy = False    # 播完，槽位空出（下一帧起喂静音）
                                dbg("SLOT_DONE %s" % s.path[:40])

                        # 送进混响总线：发送量随距离上升（近处干、远处湿）。
                        # 这直接修掉"贴脸挖石头和二十格外的僵尸一样干"的破绽。
                        if mix is not None:
                            d = math.sqrt(s.pos[0] ** 2 + s.pos[1] ** 2 + s.pos[2] ** 2)
                            send = self.reverb_send_for(d)
                            if send > 0.001:
                                for i in range(nsamp):
                                    mix[i] += dst[i] * send
                    else:
                        ctypes.memset(buf.value, 0, nsamp * 4)

                    # 位置 + 音量（空闲槽位也可设，无所谓）
                    pos_hr = fn(s.obj, 7, HRESULT, ctypes.c_float, ctypes.c_float,
                       ctypes.c_float)(
                       s.obj, ctypes.c_float(s.pos[0]), ctypes.c_float(s.pos[1]),
                       ctypes.c_float(s.pos[2]))
                    fn(s.obj, 8, HRESULT, ctypes.c_float)(
                       s.obj, ctypes.c_float(1.0))
                    if meter is not None:
                        meter.measure("obj%d" % slot_index, buf.value, nsamp,
                                                  s.pos if pos_hr >= 0 else None)

                # ---- 混响 -> 11 路静态床 ----
                # 4 组尾音各自做成一份 array 样本，同组的床直接 memmove 复用：
                # 若逐样本给 11×480 个 C 指针赋值，约 1.5ms/帧，等于吃掉 15% 单核。
                if self.beds:
                    arrs = None
                    if self.reverb is not None:
                        tails = self.reverb.process(mix, n)
                        # 削顶保护：总线是所有音效的叠加，8 路同时响时峰值可达 0.7+
                        # （实测 stone×8），再叠就过 1.0。超了整块等比压回，不做逐样本
                        # 软限幅——逐样本会在尾音里留下调制痕迹。
                        peak = 0.0
                        for t in tails:
                            m = max(map(abs, t))
                            if m > peak:
                                peak = m
                        if peak > self._tail_pk:
                            self._tail_pk = peak
                        if peak > 1.0:
                            k = 1.0 / peak
                            tails = [[v * k for v in t] for t in tails]
                            if self.verbose:
                                dbg("REVERB_LIMIT peak=%.2f" % peak)
                        g = self.reverb_gain
                        arrs = [array("f", [v * g for v in tails[i]]) for i in range(4)]
                        self._last_tail = tails
                    speed, received, direction = self.wind_update
                    wind = self.wind.render(n, speed if time.monotonic()-received < 0.6 else 0, direction)
                    if wind and meter is not None:
                        for channel, samples in wind.items():
                            meter.measure('wind_' + channel, samples.buffer_info()[0], len(samples))
                    for key, obj in self.beds:
                        ebuf = ctypes.c_void_p()
                        enb = ctypes.c_uint32()
                        hrb = fn(obj, 3, HRESULT, ctypes.POINTER(ctypes.c_void_p),
                                 ctypes.POINTER(ctypes.c_uint32))(
                               obj, ctypes.byref(ebuf), ctypes.byref(enb))
                        if hrb < 0 or not ebuf.value:
                            self.bed_err += 1
                            continue
                        total = enb.value // 4
                        if arrs is None:
                            ctypes.memset(ebuf.value, 0, total * 4)
                        else:
                            a = arrs[BED_GROUP.get(key, 0)]
                            cnt = min(n, total, len(a))
                            ctypes.memmove(ebuf.value, a.buffer_info()[0], cnt * 4)
                            if cnt < total:
                                ctypes.memset(ebuf.value + cnt * 4, 0, (total - cnt) * 4)
                        if wind and key in wind:
                            dst = (ctypes.c_float * total).from_address(ebuf.value)
                            for i in range(min(n, total)):
                                dst[i] = max(-1.0, min(1.0, dst[i] + wind[key][i]))
                        if meter is not None:
                            meter.measure(key, ebuf.value, total)

                end_hr = fn(r.pStream, 9, HRESULT)(r.pStream)
                if end_hr < 0:
                    raise StreamLost("EndUpdating hr=%s" % hx(end_hr))
                if meter is not None:
                    meter.submitted(n)
                self.frames += n

                now = time.perf_counter()
                # 雨停检测：天气槽位超过阈值没收到新事件，说明雨/雪已停。
                # 阈值必须明显大于 MC 的雨声事件间隔（实测成簇：密集时 1 秒
                # 一条，稀疏处隔几十秒才来一条），所以"没事件"不等于"雨停"。
                # 这里只当作兜底：先淡出再回收，雨真停时不会硬切，
                # 雨只是稀疏时下一个事件会把包络拉回来（见 spawn 里的 RESUME）。
                self.weather_tick(now)

                if now - report_t >= 5.0:
                    report_t = now
                    busy = sum(1 for s in self.slots if s.busy)
                    print("[Bridge] recv=%d played=%d far=%d dup=%d rel=%d preempt=%d busy=%d/%d" %
                          (self.stats["recv"], self.stats["played"],
                           self.stats["skip_far"], self.stats["skip_dup"],
                           self.stats["skip_relative"],
                           self.stats["preempt"], busy, len(self.slots))); F()
                    # 混响尾电平：床通道没有"对象音量"可查，只能看自己送出去的样本，
                    # 但至少能确认 FDN 在跑、尾音没掉到静音。
                    # 尾音用"窗口内峰值"而不是瞬时值：报告每 5 秒一次，
                    # 一次性音效的尾音早就衰完了，瞬时值永远是 -120，看不出好坏。
                    if self.reverb is not None:
                        line = ("  reverb-tail peak %.1f dBFS  (room=%s, beds=%d, err=%d)"
                                % (_db(self._tail_pk), self.reverb.room,
                                   len(self.beds), self.bed_err))
                        self._tail_pk = 0.0
                        dbg("REVERB_TAIL" + line)
                        if self.verbose:
                            print(line); F()

                    # 天气输出电平：看相邻 50ms 窗的最大跌幅。
                    # 断点 = 声音短暂掉到近静音，会表现为一次几十 dB 的骤降；
                    # 循环接缝若处理不好，每 1~2 秒就会来一次。
                    if (self.weather_rms and self.weather_slot is not None
                            and self.weather_slot.is_weather):
                        vals = self.weather_rms[-300:]      # 最近 15 秒
                        avg = sum(vals) / len(vals)
                        drops = [_db(vals[i]) - _db(vals[i + 1])
                                 for i in range(len(vals) - 1)]
                        worst = max(drops) if drops else 0.0
                        line = ("  weather-rms avg=%.1f dBFS  最大单窗跌幅=%.1fdB  %s"
                                % (_db(avg), worst,
                                   "无断点" if worst < 12 else "疑似断点"))
                        dbg("WEATHER_RMS" + line)
                        if self.verbose:
                            print(line); F()

        except StreamLost:
            raise                     # 交给 render_loop 重建整条流
        except Exception as e:
            print("[Bridge] ERROR: %s" % e); F()
            import traceback
            traceback.print_exc()
        finally:
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
            self.renderer = None

    def start_hotkeys(self):
        """全局热键 Ctrl+F9 = small，Ctrl+F10 = large。

        为什么不用控制台按键：实测时游戏在前台，切窗口会打断听感。全局热键
        由系统投递（RegisterHotKey + WM_HOTKEY），游戏在全屏也收得到。
        注册失败（被别的软件占用）只打印提示，不影响 UDP 切换。
        """
        if not self.hotkeys:
            return

        def worker():
            from ctypes import wintypes
            u = ctypes.WinDLL("user32", use_last_error=True)
            MOD_CONTROL, MOD_NOREPEAT = 0x0002, 0x4000
            combo = [(1, 0x78, "small"), (2, 0x79, "large")]   # VK_F9 / VK_F10
            got = []
            for hid, vk, room in combo:
                if u.RegisterHotKey(None, hid, MOD_CONTROL | MOD_NOREPEAT, vk):
                    got.append((hid, room))
            if not got:
                print("[Bridge] 热键注册失败（可能被占用），改用 python room.py small|large"); F()
                return
            print("[Bridge] 热键就绪: Ctrl+F9=small  Ctrl+F10=large"); F()
            msg = wintypes.MSG()
            while self.running:
                if u.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0:
                    break
                if msg.message == 0x0312:      # WM_HOTKEY
                    for hid, room in got:
                        if msg.wParam == hid:
                            self.room_req = room
                            dbg("HOTKEY room=%s" % room)
                            break
            for hid, _ in got:
                u.UnregisterHotKey(None, hid)

        threading.Thread(target=worker, daemon=True).start()

    def _watch_parent_pipe(self):
        """父进程（游戏）退出时 stdin 会 EOF，桥接器随即退出。

        为什么用管道而不是轮询 PID：正常退出、崩溃、被任务管理器结束，
        三种情况下管道都会关闭，判定逻辑是同一个，也不用跨平台查进程表。
        只在被 mod 拉起时启用（SKYA_PARENT_PIPE=1）——手工在终端跑时
        stdin 可能是 /dev/null，readline 立刻返回空，那样会秒退。
        """
        try:
            while self.running:
                line = sys.stdin.readline()
                if not line:
                    break
        except Exception:
            pass
        if self.running:
            print("[Bridge] 父进程已断开，桥接器退出"); F()
        self.running = False

    def _beat(self):
        """每秒刷一次心跳文件。

        为什么需要：桥接器被外部结束（任务管理器、父进程退出、系统回收）时
        不会有 traceback，也不走 atexit，日志里只剩"最后一条正常记录"，
        事后完全看不出是几点死的、死的是不是同一个进程。有心跳文件就能直接
        判断"最后活着 23:57:12 pid=6720"，而无 exit-normal 记录即外部终止。
        """
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "bridge_heartbeat.txt")
        while self.running:
            try:
                busy = sum(1 for s in self.slots if s.busy)
                with open(path, "w", encoding="utf-8") as f:
                    f.write("%s pid=%d port=%d busy=%d/%d room=%s\n" % (
                        time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), self.port,
                        busy, len(self.slots),
                        self.reverb.room if self.reverb else "-"))
            except Exception:
                pass
            time.sleep(1.0)

    def run(self):
        th = threading.Thread(target=self.udp_loop, daemon=True)
        th.start()
        self.start_hotkeys()
        threading.Thread(target=self._beat, daemon=True).start()
        # 由 mod 拉起时（SKYA_PARENT_PIPE=1）跟着游戏一起退出：
        # 父进程没了 stdin 就 EOF，比轮询 PID 可靠，也覆盖被强杀的情况。
        if os.environ.get("SKYA_PARENT_PIPE") == "1":
            threading.Thread(target=self._watch_parent_pipe, daemon=True).start()
        self.render_loop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=39731)
    ap.add_argument("--dyn", type=int, default=16,
                    help="固定槽位池大小（Atmos 动态对象上限 20），默认 16")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--meter", action="store_true", help="逐秒输出实际提交的对象与静态床 RMS/峰值 dBFS")
    ap.add_argument("--distance-scale", type=float, default=1.0,
                    help="MC 格数 -> Atmos 单位缩放，默认 1.0")
    ap.add_argument("--max-distance", type=float, default=20.0,
                    help="超过此格数的音效丢弃，默认 20（过滤远处刷屏环境音）")
    ap.add_argument("--air-scale", type=float, default=None,
                    help="空气吸收的距离尺度（格）：截止频率每这么多格降到 1/e。"
                         "默认 22；调小=远处更快变闷，调大=更亮，传 1e9 等于关闭")
    ap.add_argument("--air-fc-min", type=float, default=None,
                    help="空气吸收的截止下限（Hz），默认 1500：再远也要留清晰度")
    ap.add_argument("--no-reverb", action="store_true",
                    help="关闭空间混响（尾音走 11 路 7.1.4 静态床）")
    ap.add_argument("--room", default=DEFAULT_ROOM, choices=sorted(ROOM_PRESETS),
                    help="房间预设：small=小石屋（短尾、亮）/ large=大厅洞穴（长尾、暗）。"
                         "运行期可用 Ctrl+F9 / Ctrl+F10 或 python room.py 切换")
    ap.add_argument("--list-rooms", action="store_true",
                    help="打印房间预设参数后退出")
    ap.add_argument("--no-hotkeys", action="store_true",
                    help="不注册 Ctrl+F9/F10 切换热键")
    ap.add_argument("--no-probe", action="store_true",
                    help="忽略 mod 的房间探针报文（SKYA_ENV），只用手动房间预设")
    ap.add_argument("--reverb-t60", type=float, default=None,
                    help="覆盖预设：混响衰减时间 T60（秒）")
    ap.add_argument("--reverb-cutoff", type=float, default=None,
                    help="覆盖预设：尾音高频阻尼截止（Hz）")
    ap.add_argument("--reverb-predelay", type=float, default=None,
                    help="覆盖预设：预延迟（毫秒）")
    ap.add_argument("--reverb-scale", type=float, default=None,
                    help="覆盖预设：延迟线缩放（房间尺寸，0.4~1.35）")
    ap.add_argument("--reverb-send", type=float, default=None,
                    help="覆盖预设：干声送进混响的基础比例")
    ap.add_argument("--reverb-gain", type=float, default=None,
                    help="覆盖预设：尾音进静态床的总增益")
    args = ap.parse_args()

    # 空气吸收的两个旋钮做成启动参数：实听标定时不必改代码、重跑 py 文件，
    # 直接改 mod 配置里的 bridgeScript 后面追加即可（或手工起桥接器试）。
    if args.air_scale is not None:
        Bridge.AIR_SCALE_M = max(1.0, args.air_scale)
    if args.air_fc_min is not None:
        Bridge.AIR_FC_MIN = max(200.0, min(20000.0, args.air_fc_min))

    if args.list_rooms:
        for nm in sorted(ROOM_PRESETS):
            p = ROOM_PRESETS[nm]
            print("%-6s %s" % (nm, p["label"]))
            print("       scale=%.2f  T60=%.2fs  cutoff=%.0fHz  预延迟=%.0fms  "
                  "send=%.2f  gain=%.2f"
                  % (p["scale"], p["t60"], p["cutoff"], p["predelay"] * 1000,
                     p["send"], p["gain"]))
        return 0

    # 死亡现场记录：被外部结束（任务管理器 / 父进程退出 / 系统回收）时不会有
    # traceback，也不走 atexit，事后只能靠"start 有记录、exit-normal 没有"
    # 判断这个进程是被杀掉的，而不是自己崩的。配合 bridge_heartbeat.txt 的
    # 时间戳，能定位到具体几点死、死的是哪个 pid。
    _status = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge_status.txt")

    def _note(reason):
        try:
            with open(_status, "a", encoding="utf-8") as f:
                f.write("%s pid=%d port=%d %s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), args.port, reason))
        except Exception:
            pass

    def _hook(tp, val, tb):
        _note("CRASH %s: %s" % (tp.__name__, val))
        traceback.print_exception(tp, val, tb)

    sys.excepthook = _hook
    atexit.register(lambda: _note("exit-normal"))
    _note("start")

    print("=== Atmos Bridge: Minecraft -> Dolby Atmos ==="); F()
    print("前提: Windows 空间音效 = Dolby Atmos for Home Theater，且 HDMI 接功放"); F()
    print("MC 侧: config/skyaudio.properties 设 emitAtmosEvents=true"); F()

    try:
        with open(DEBUG_LOG, "w", encoding="utf-8") as f:
            f.write("=== bridge start %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    except Exception:
        pass

    b = Bridge(port=args.port, max_dyn=args.dyn, verbose=args.verbose,
               distance_scale=args.distance_scale, max_distance=args.max_distance,
               reverb=not args.no_reverb, room=args.room,
               overrides={"t60": args.reverb_t60,
                          "cutoff": args.reverb_cutoff,
                          "predelay": (args.reverb_predelay / 1000.0
                                       if args.reverb_predelay is not None else None),
                          "scale": args.reverb_scale,
                          "send": args.reverb_send,
                          "gain": args.reverb_gain},
               hotkeys=not args.no_hotkeys, probe=not args.no_probe)
    if args.meter:
        b.output_meter = OutputMeter()
    try:
        b.run()
    except KeyboardInterrupt:
        print("\n[Bridge] stopped"); F()
    return 0


if __name__ == "__main__":
    sys.exit(main())
