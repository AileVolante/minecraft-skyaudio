"""
纯 Python + ctypes 的 Dolby Atmos 渲染器。

name: Python Atmos Renderer
version: 0.1.0
updated: 2026-11-28
changelog: 见仓库根 CHANGELOG.md

绕开 OpenAL Soft 的崩溃 spatial-api 实现，直接喂 Windows Spatial Audio API，
由 Dolby Atmos for Home Theater 编码成 Atmos 码流送 HDMI -> LX505。

用法（先确保 Windows 空间音效选 Dolby Atmos for Home Theater）:
    python atmos_renderer.py                 # 播放默认声道测试音（每声道不同频率）
    python atmos_renderer.py --mode beds     # 只测 7.1.4 静态床
    python atmos_renderer.py --mode dynamic  # 只测动态对象（飞怪轨迹）
    python atmos_renderer.py --mode both     # 床 + 动态对象
    python atmos_renderer.py --seconds 8     # 播放时长

通道测试音频率（bed）：
    L 220 / R 247 / C 277 / LFE 60 / Lss 330 / Rss 370 / Lrs 415 / Rrs 440
    Ltf 523 / Rtf 587 / Ltr 659 / Rtr 698
天空声道（Ltf/Rtf/Ltr/Rtr）用高频，容易分辨是否从头顶出声。
"""

import ctypes
import math
import sys
import time
import uuid
import argparse
from ctypes import wintypes as wt

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
F = sys.stdout.flush

ole32 = ctypes.WinDLL("ole32")
kernel32 = ctypes.WinDLL("kernel32")

# ---------- COM 基础结构 ----------
class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

def guid(s):
    return GUID.from_buffer_copy(uuid.UUID(s).bytes_le)

class _BLOB(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("pBlobData", ctypes.c_void_p)]

class _PVU(ctypes.Union):
    _fields_ = [("blob", _BLOB), ("ulVal", ctypes.c_ulong), ("ptr", ctypes.c_void_p)]

class PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort),
                ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort), ("u", _PVU)]

class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wt.WORD), ("nChannels", wt.WORD),
                ("nSamplesPerSec", wt.DWORD), ("nAvgBytesPerSec", wt.DWORD),
                ("nBlockAlign", wt.WORD), ("wBitsPerSample", wt.WORD),
                ("cbSize", wt.WORD)]

class PARAMS(ctypes.Structure):
    _fields_ = [("ObjectFormat", ctypes.c_void_p),
                ("StaticObjectTypeMask", ctypes.c_uint32),
                ("MinDynamicObjectCount", ctypes.c_uint32),
                ("MaxDynamicObjectCount", ctypes.c_uint32),
                ("Category", ctypes.c_int),
                ("EventHandle", ctypes.c_void_p),
                ("NotifyObject", ctypes.c_void_p)]

HRESULT = ctypes.c_long
CLSCTX_ALL = 0x17
IID_SAC = guid("bbf8e066-aaaa-49be-9a4d-fd2a858ea27f")   # ISpatialAudioClient
IID_SAS = guid("bab5f473-b423-477b-85f5-b5a332a04153")   # ISpatialAudioObjectRenderStream
CLSID_MMDE = guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_MMDE = guid("A95664D2-9614-4F35-A746-DE8DB63617E6")

# AudioObjectType 枚举（spatialaudioclient.h，**位掩码**口径：每个类型是一个 bit）
# 踩坑：这里曾经写成顺序值 2,3,4...13，除 L(=2=FL) 外全部错位，
# 静态床的"左/右/中/顶置"实际映射到别的通道上。
AOT_NONE, AOT_DYNAMIC = 0, 1
AOT = {
    "L":   1 << 1,   # 2    FrontLeft
    "R":   1 << 2,   # 4    FrontRight
    "C":   1 << 3,   # 8    FrontCenter
    "LFE": 1 << 4,   # 16   LowFrequency
    "Lss": 1 << 5,   # 32   SideLeft
    "Rss": 1 << 6,   # 64   SideRight
    "Lrs": 1 << 7,   # 128  BackLeft
    "Rrs": 1 << 8,   # 256  BackRight
    "Ltf": 1 << 9,   # 512  TopFrontLeft
    "Rtf": 1 << 10,  # 1024 TopFrontRight
    "Ltr": 1 << 11,  # 2048 TopBackLeft
    "Rtr": 1 << 12,  # 4096 TopBackRight
}
BED_KEYS = ["L", "R", "C", "Lss", "Rss", "Lrs", "Rrs", "Ltf", "Rtf", "Ltr", "Rtr"]
FREQ = {"L":220, "R":247, "C":277, "LFE":60, "Lss":330, "Rss":370,
        "Lrs":415, "Rrs":440, "Ltf":523, "Rtf":587, "Ltr":659, "Rtr":698}
SKY = {"Ltf", "Rtf", "Ltr", "Rtr"}

# 7.1.4 静态床 mask = FL|FR|FC|LFE|SL|SR|BL|BR|TFL|TFR|TBL|TBR = 0x1FFE
# 踩坑：原值 0x3FFC 是"FR..TBR + bit13"，漏掉 FL 且多要了一个不存在的类型，
# 结果是 ActivateSpatialAudioObject(FL) 恒返回 0x8889010B（对象不可用），
# 11 路床一路都起不来。设备上报的原生掩码是 0xC1FFE（=0x1FFE + 两个 vendor 位）。
BED_MASK_714 = 0x1FFE
CATEGORY_MOVIE = 10  # 探针实测 cat=10 成功；也支持 1-8,11

RATE = 48000

def hx(h):
    return "0x%08X" % (h & 0xFFFFFFFF)

def fn(p, idx, restype, *argtypes):
    """从 COM 接口指针的 vtbl 取第 idx 个方法，构造可调用 WINFUNCTYPE 函数。"""
    vtbl = ctypes.cast(p, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtbl[idx])

def check(hr, what):
    if hr < 0:
        raise RuntimeError("%s failed: %s" % (what, hx(hr)))
    return hr

class AtmosRenderer:
    def __init__(self, dynamic_count=4):
        self.dynamic_count = dynamic_count
        self.pEnum = None
        self.pDev = None
        self.pClient = None
        self.pFmtEnum = None
        self.pFmt = None
        self.pStream = None
        self.event = None
        self.obj = {}          # key -> ISpatialAudioObject pointer (bed)
        self.dyn = []          # dynamic object pointers
        self.phase = {k: 0.0 for k in BED_KEYS}
        self.dyn_phase = 0.0
        self.frames_total = 0
        self.max_frames = 0

    def init(self):
        hr = ole32.CoInitializeEx(None, 2)  # COINIT_MULTITHREADED
        if hr < 0 and hr != 0x80010106:      # RPC_E_CHANGED_MODE 可接受
            check(hr, "CoInitializeEx")

        self.pEnum = ctypes.c_void_p()
        check(ole32.CoCreateInstance(ctypes.byref(CLSID_MMDE), None, CLSCTX_ALL,
              ctypes.byref(IID_MMDE), ctypes.byref(self.pEnum)), "CoCreateInstance(MMDeviceEnumerator)")

        self.pDev = ctypes.c_void_p()
        check(fn(self.pEnum, 4, HRESULT, ctypes.c_int, ctypes.c_int,
                 ctypes.POINTER(ctypes.c_void_p))(self.pEnum, 0, 1, ctypes.byref(self.pDev)),
              "GetDefaultAudioEndpoint")

        self.pClient = ctypes.c_void_p()
        check(fn(self.pDev, 3, HRESULT, ctypes.POINTER(GUID), ctypes.c_ulong,
                 ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
              self.pDev, ctypes.byref(IID_SAC), CLSCTX_ALL, None, ctypes.byref(self.pClient)),
              "Activate(ISpatialAudioClient)")

        mask = ctypes.c_uint32()
        dyn = ctypes.c_uint32()
        fn(self.pClient, 4, HRESULT, ctypes.POINTER(ctypes.c_uint32))(self.pClient, ctypes.byref(mask))
        fn(self.pClient, 5, HRESULT, ctypes.POINTER(ctypes.c_uint32))(self.pClient, ctypes.byref(dyn))
        print("native static mask = %#010x  max dynamic = %d" % (mask.value, dyn.value)); F()
        if dyn.value == 0:
            raise RuntimeError("端点未启用空间音效（max dynamic = 0）。请在 Windows 声音设置选 Dolby Atmos for Home Theater")

        self.pFmtEnum = ctypes.c_void_p()
        check(fn(self.pClient, 6, HRESULT, ctypes.POINTER(ctypes.c_void_p))(
              self.pClient, ctypes.byref(self.pFmtEnum)), "GetSupportedAudioObjectFormatEnumerator")
        cnt = ctypes.c_uint32()
        fn(self.pFmtEnum, 3, HRESULT, ctypes.POINTER(ctypes.c_uint32))(self.pFmtEnum, ctypes.byref(cnt))
        self.pFmt = ctypes.c_void_p()
        fn(self.pFmtEnum, 4, HRESULT, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))(
            self.pFmtEnum, 0, ctypes.byref(self.pFmt))
        wf = ctypes.cast(self.pFmt, ctypes.POINTER(WAVEFORMATEX)).contents
        print("object format: tag=%#x ch=%d sr=%d bits=%d count=%d" % (
              wf.wFormatTag, wf.nChannels, wf.nSamplesPerSec, wf.wBitsPerSample, cnt.value)); F()

        # 探针实测 GetMaxFrameCount = 480（10ms @ 48kHz）。ISpatialAudioClient::GetMaxFrameCount
        # 需要 WAVEFORMATEX 参数，签名与这里不同，容易触发 access violation；直接用实测值。
        self.max_frames = 480
        print("max frames = %d (探针实测值)" % self.max_frames); F()

        self.event = kernel32.CreateEventW(None, 0, 0, None)
        if not self.event:
            raise RuntimeError("CreateEventW failed")

        prm = PARAMS()
        prm.ObjectFormat = self.pFmt.value
        prm.StaticObjectTypeMask = BED_MASK_714
        prm.MinDynamicObjectCount = 0
        prm.MaxDynamicObjectCount = self.dynamic_count
        prm.Category = CATEGORY_MOVIE
        prm.EventHandle = self.event
        pv = PROPVARIANT()
        pv.vt = 65  # VT_BLOB
        pv.u.blob.cbSize = ctypes.sizeof(PARAMS)
        pv.u.blob.pBlobData = ctypes.cast(ctypes.byref(prm), ctypes.c_void_p)

        self.pStream = ctypes.c_void_p()
        hr = fn(self.pClient, 10, HRESULT, ctypes.POINTER(PROPVARIANT),
                ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))(
              self.pClient, ctypes.byref(pv), ctypes.byref(IID_SAS), ctypes.byref(self.pStream))
        check(hr, "ActivateSpatialAudioStream(mask=%#x, maxdyn=%d)" % (BED_MASK_714, self.dynamic_count))
        print("stream activated: %s" % self.pStream.value); F()

        # 对象激活放在 renderLoop 的 BeginUpdatingAudioObjects 之后（照抄 amaratmos 的做法），
        # 静态床和动态对象都按需在 update 周期内激活。

        # 正确 vtbl 顺序（本地 spatialaudioclient.idl 权威）：
        # RenderStreamBase: 3=GetAvailableDynamicObjectCount 4=GetService 5=Start
        #                   6=Stop 7=Reset 8=BeginUpdating 9=EndUpdating
        # RenderStream:     10=ActivateSpatialAudioObject
        hr = fn(self.pStream, 5, HRESULT)(self.pStream)  # Start
        check(hr, "Start()")
        print("stream started"); F()

    def activate_object(self, aot):
        p = ctypes.c_void_p()
        hr = fn(self.pStream, 10, HRESULT, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
              self.pStream, aot, ctypes.byref(p))
        if hr < 0:
            return None, hr
        return p, hr

    def tick(self, seconds, mode):
        print("开始渲染 %s 秒, mode=%s ..." % (seconds, mode)); F()
        t0 = time.perf_counter()
        last_report = t0

        diag_count = 0
        while time.perf_counter() - t0 < seconds:
            # 等待系统通知（事件驱动，10ms 周期），然后重置事件
            wait = kernel32.WaitForSingleObject(self.event, 50)
            if wait == 0:
                kernel32.ResetEvent(self.event)

            dyn_count = ctypes.c_uint32()
            frames = ctypes.c_uint32()
            hr = fn(self.pStream, 8, HRESULT, ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_uint32))(
                  self.pStream, ctypes.byref(dyn_count), ctypes.byref(frames))
            if diag_count < 5:
                print("  [diag] wait=%d begin hr=%s frames=%d dynavail=%d" % (
                      wait, hx(hr), frames.value, dyn_count.value)); F()
                diag_count += 1
            if hr < 0 or frames.value == 0:
                continue

            n = frames.value
            now = time.perf_counter()
            elapsed = now - t0

            # 在 update 周期内按需激活对象（照抄 amaratmos renderLoop）
            dyn_left = dyn_count.value
            if mode in ("beds", "both"):
                for k in BED_KEYS:
                    if k in self.obj:
                        continue
                    p, hr_act = self.activate_object(AOT[k])
                    if p is not None:
                        self.obj[k] = p
                    # 静态床也可能占用动态预算，成功了就扣
                    elif dyn_left > 0:
                        dyn_left -= 1
            if mode in ("dynamic", "both"):
                for _ in range(self.dynamic_count - len(self.dyn)):
                    if dyn_left <= 0:
                        break
                    p, hr_act = self.activate_object(AOT_DYNAMIC)
                    if p is None:
                        break
                    self.dyn.append(p)
                    dyn_left -= 1

            # ---- 静态床音频 ----
            if mode in ("beds", "both"):
                for k in BED_KEYS:
                    if k not in self.obj:
                        continue
                    pObj = self.obj[k]
                    buf = ctypes.c_void_p()
                    nbytes = ctypes.c_uint32()
                    hr = fn(pObj, 3, HRESULT, ctypes.POINTER(ctypes.c_void_p),
                            ctypes.POINTER(ctypes.c_uint32))(pObj, ctypes.byref(buf), ctypes.byref(nbytes))
                    if hr < 0 or not buf.value:
                        continue
                    samples = ctypes.cast(buf, ctypes.POINTER(ctypes.c_float))
                    f = FREQ[k]
                    # 天空声道音量放大，便于听辨
                    amp = 0.28 if k in SKY else 0.16
                    for i in range(min(n, nbytes.value // 4)):
                        samples[i] = amp * math.sin(self.phase[k])
                        self.phase[k] += 2.0 * math.pi * f / RATE
                    if self.phase[k] > 1e9:
                        self.phase[k] %= 2.0 * math.pi

            # ---- 动态对象（飞怪轨迹：从头顶滑向身后）----
            if mode in ("dynamic", "both"):
                for idx, pObj in enumerate(self.dyn):
                    buf = ctypes.c_void_p()
                    nbytes = ctypes.c_uint32()
                    hr = fn(pObj, 3, HRESULT, ctypes.POINTER(ctypes.c_void_p),
                            ctypes.POINTER(ctypes.c_uint32))(pObj, ctypes.byref(buf), ctypes.byref(nbytes))
                    if hr < 0 or not buf.value:
                        continue
                    samples = ctypes.cast(buf, ctypes.POINTER(ctypes.c_float))
                    f = 880.0 + idx * 110.0
                    for i in range(min(n, nbytes.value // 4)):
                        samples[i] = 0.25 * math.sin(self.dyn_phase)
                        self.dyn_phase += 2.0 * math.pi * f / RATE
                    # 位置：x 右, y 上, z 后（Windows 约定 -z 前）
                    # 轨迹：从头顶前方 (0, 1.2, -0.9) 平滑滑到身后 (0.3, 0.2, 1.5)
                    prog = (elapsed % 3.0) / 3.0
                    x = 0.3 * prog
                    y = 1.2 - 1.0 * prog
                    z = -0.9 + 2.4 * prog
                    fn(pObj, 7, HRESULT, ctypes.c_float, ctypes.c_float, ctypes.c_float)(
                        pObj, ctypes.c_float(x), ctypes.c_float(y), ctypes.c_float(z))
                    fn(pObj, 8, HRESULT, ctypes.c_float)(pObj, ctypes.c_float(0.9))

            fn(self.pStream, 9, HRESULT)(self.pStream)  # EndUpdatingAudioObjects
            self.frames_total += n

            if now - last_report >= 2.0:
                print("  rendered %.1fs, frames=%d, beds=%d, dyn=%d" % (
                      elapsed, self.frames_total, len(self.obj), len(self.dyn))); F()
                last_report = now

        print("渲染完成: 总帧 %d, 床 %d 个, 动态对象 %d 个" % (
              self.frames_total, len(self.obj), len(self.dyn))); F()

    def close(self):
        if self.pStream:
            try:
                fn(self.pStream, 6, HRESULT)(self.pStream)  # Stop
            except Exception:
                pass
        ole32.CoUninitialize()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["beds", "dynamic", "both"], default="both")
    ap.add_argument("--seconds", type=float, default=6.0)
    ap.add_argument("--dyn", type=int, default=4)
    args = ap.parse_args()

    print("=== Python Atmos Renderer ==="); F()
    print("前提: Windows 空间音效 = Dolby Atmos for Home Theater"); F()
    r = AtmosRenderer(dynamic_count=args.dyn)
    try:
        r.init()
        r.tick(args.seconds, args.mode)
    except Exception as e:
        print("ERROR: %s" % e); F()
        import traceback
        traceback.print_exc()
        return 1
    finally:
        r.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
