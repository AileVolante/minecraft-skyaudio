"""
name: Interactive Atmos Position Tester
version: 0.1.0
updated: 2026-11-28
changelog: 见仓库根 CHANGELOG.md

交互式验证 Dolby Atmos 动态对象的 3D 定位。
线程分工：主线程 = tkinter GUI；后台线程 = COM 初始化 + Atmos 渲染循环。
CO 坐标约定：x 右为正，y 上为正，z 后为正（前方是 -z）。
"""
import ctypes
import math
import random
import sys
import threading
import time

from atmos_renderer import (
    AtmosRenderer, fn, HRESULT, AOT_DYNAMIC, RATE, hx, F,
)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


class Control:
    def __init__(self):
        self.x, self.y, self.z = 0.0, 2.0, 0.0   # 默认正上方
        self.volume = 0.5
        self.wave = 0                             # 0=噪声 1=脉冲 2=音调
        self.running = True
        self.sweep = False
        self.ab = False
        self.frames = 0
        self.ax = self.ay = self.az = 0.0         # 实际送出坐标
        self.status = "初始化中..."
        self.obj_count = 0


CTRL = Control()


def render_loop(ctrl):
    r = None
    try:
        r = AtmosRenderer(dynamic_count=4)
        r.init()                                   # 激活 7.1.4 stream + Start
        ctrl.status = "流已启动，等待对象激活"

        # 预生成 1 秒白噪声，循环取用（避免每 sample 调 random）
        noise = [random.uniform(-1.0, 1.0) for _ in range(RATE)]
        nidx = 0
        pObj = None
        pulse_t = 0.0

        kernel32 = ctypes.WinDLL("kernel32")
        sweep_start = time.perf_counter()

        while ctrl.running:
            wait = kernel32.WaitForSingleObject(r.event, 50)
            if wait == 0:
                kernel32.ResetEvent(r.event)

            dc = ctypes.c_uint32()
            frames = ctypes.c_uint32()
            hr = fn(r.pStream, 8, HRESULT,
                    ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_uint32))(
                  r.pStream, ctypes.byref(dc), ctypes.byref(frames))
            if hr < 0 or frames.value == 0:
                continue

            n = frames.value

            if pObj is None:
                pObj, hr_act = r.activate_object(AOT_DYNAMIC)
                if pObj is None:
                    ctrl.status = "动态对象激活失败: " + hx(hr_act)
                    continue
                ctrl.obj_count = 1
                ctrl.status = "渲染中"

            buf = ctypes.c_void_p()
            nbytes = ctypes.c_uint32()
            hr = fn(pObj, 3, HRESULT, ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(ctypes.c_uint32))(
                  pObj, ctypes.byref(buf), ctypes.byref(nbytes))
            if hr < 0 or not buf.value:
                continue
            samples = ctypes.cast(buf, ctypes.POINTER(ctypes.c_float))
            n = min(n, nbytes.value // 4)
            amp = ctrl.volume

            # ---- 波形 ----
            if ctrl.wave == 0:                     # 宽带白噪声（定位线索最丰富）
                for i in range(n):
                    samples[i] = amp * 0.5 * noise[nidx]
                    nidx = (nidx + 1) % RATE
            elif ctrl.wave == 1:                   # 脉冲串（瞬态定位最准）
                pulse_t += n / RATE
                in_pulse = (pulse_t % 0.5) < 0.08
                for i in range(n):
                    samples[i] = (amp * 0.7 * noise[nidx]) if in_pulse else 0.0
                    nidx = (nidx + 1) % RATE
            else:                                  # 纯音（对照用，定位最难）
                ph = (pulse_t * 660.0) % 1.0
                for i in range(n):
                    samples[i] = amp * 0.4 * math.sin(2.0 * math.pi * ph)
                    ph += 1.0 / RATE
                pulse_t += n / RATE

            # ---- 位置 ----
            now = time.perf_counter()
            if ctrl.sweep:
                t = now - sweep_start
                ang = t * 0.7
                x = 1.6 * math.sin(ang)
                z = -1.6 * math.cos(ang)
                y = 0.9 + 0.9 * math.sin(t * 0.4)
            elif ctrl.ab:
                # 头顶 <-> 正前方，每 0.8 秒切一次（差异对比最直观）
                x, y, z = (0.0, 2.0, 0.0) if int((now - sweep_start) / 0.8) % 2 == 0 else (0.0, 0.0, -2.0)
            else:
                x, y, z = ctrl.x, ctrl.y, ctrl.z

            fn(pObj, 7, HRESULT, ctypes.c_float, ctypes.c_float, ctypes.c_float)(
                pObj, ctypes.c_float(x), ctypes.c_float(y), ctypes.c_float(z))
            fn(pObj, 8, HRESULT, ctypes.c_float)(pObj, ctypes.c_float(1.0))
            fn(r.pStream, 9, HRESULT)(r.pStream)   # EndUpdating

            ctrl.ax, ctrl.ay, ctrl.az = x, y, z
            ctrl.frames += n

    except Exception as e:
        ctrl.status = "ERROR: %s" % e
        import traceback
        traceback.print_exc()
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass
        ctrl.status = "已停止"


PRESETS = [
    ("正上方", 0.0, 2.0, 0.0),
    ("正前方", 0.0, 0.0, -2.0),
    ("正后方", 0.0, 0.0, 2.0),
    ("正左", -2.0, 0.0, 0.0),
    ("正右", 2.0, 0.0, 0.0),
    ("左前上", -1.2, 1.4, -1.2),
    ("右前上", 1.2, 1.4, -1.2),
]


def build_gui(ctrl):
    import tkinter as tk
    root = tk.Tk()
    root.title("Atmos 交互式定位测试")
    root.geometry("560x640")
    root.configure(bg="#f5f5f5")

    tk.Label(root, text="Dolby Atmos 动态对象 · 实时定位测试",
             font=("Microsoft YaHei", 14, "bold"), bg="#f5f5f5").pack(pady=12)

    info = tk.Label(root, text="状态: 初始化中...", fg="#b00",
                    font=("Microsoft YaHei", 10), bg="#f5f5f5")
    info.pack()

    tip = tk.Label(root,
                   text="前提: Windows 空间音效 = Dolby Atmos for Home Theater，且已关掉 Minecraft",
                   fg="#666", font=("Microsoft YaHei", 9), bg="#f5f5f5")
    tip.pack(pady=4)

    # ---- 位置滑块 ----
    frame = tk.LabelFrame(root, text="发声位置（拖动即时生效）",
                          font=("Microsoft YaHei", 10), bg="#f5f5f5")
    frame.pack(fill="x", padx=16, pady=10)

    scales = {}
    btn_refs = {}   # 延迟绑定：sweep_btn/ab_btn 创建晚于 mkrow，用容器共享引用

    def mkrow(key, label, frm, to, default):
        row = tk.Frame(frame, bg="#f5f5f5")
        row.pack(fill="x", padx=8, pady=5)
        tk.Label(row, text=label, width=12, anchor="w",
                 font=("Microsoft YaHei", 10), bg="#f5f5f5").pack(side="left")
        var = tk.DoubleVar(value=default)
        sc = tk.Scale(row, from_=frm, to=to, resolution=0.05, orient="horizontal",
                      variable=var, length=360, bg="#f5f5f5")
        sc.pack(side="left")
        val = tk.Label(row, text="%.2f" % default, width=6,
                       font=("Consolas", 9), bg="#f5f5f5")
        val.pack(side="left")

        def on_change(*_):   # trace_add 传 3 参数(varname,index,op)，必须 *args
            # 顺序：先写控制值（关键！即使后面 UI 更新出错也要保证位置生效）
            v = var.get()
            setattr(ctrl, key, v)
            val.configure(text="%.2f" % v)
            ctrl.sweep = False
            ctrl.ab = False
            # sweep_btn/ab_btn 在 mkrow 定义时还不存在，用容器延迟查找
            for name, text in (("sweep", "自动扫掠: 关"), ("ab", "A/B 对比: 关")):
                btn = btn_refs.get(name)
                if btn is not None:
                    try:
                        btn.configure(text=text)
                    except Exception:
                        pass

        var.trace_add("write", on_change)
        scales[key] = (var, sc, val)

    mkrow("x", "左右 X", -2.0, 2.0, 0.0)
    mkrow("y", "高度 Y", -0.5, 2.5, 2.0)
    mkrow("z", "前后 Z", -2.0, 2.0, 0.0)
    tk.Label(frame, text="X 右为正 · Y 上为正 · Z 后为正（前 = 负值）",
             fg="#888", font=("Microsoft YaHei", 8), bg="#f5f5f5").pack(pady=2)

    # ---- 预设按钮 ----
    pf = tk.LabelFrame(root, text="一键定位", font=("Microsoft YaHei", 10), bg="#f5f5f5")
    pf.pack(fill="x", padx=16, pady=6)
    inner = tk.Frame(pf, bg="#f5f5f5")
    inner.pack(pady=6)

    def apply_preset(x, y, z):
        ctrl.sweep = False
        ctrl.ab = False
        sweep_btn.configure(text="自动扫掠: 关")
        ab_btn.configure(text="A/B 对比: 关")
        for key, v in (("x", x), ("y", y), ("z", z)):
            var, sc, val = scales[key]
            setattr(ctrl, key, v)       # 先写控制值，保证渲染线程立刻读到
            var.set(v)                  # 再更新滑块显示（触发 trace，幂等）
            sc.set(v)                   # 双保险：直接设 Scale 位置
            val.configure(text="%.2f" % v)

    for name, x, y, z in PRESETS:
        b = tk.Button(inner, text=name, width=8,
                      command=lambda x=x, y=y, z=z: apply_preset(x, y, z))
        b.pack(side="left", padx=3, pady=2)

    # ---- 波形选择 ----
    wf = tk.LabelFrame(root, text="声音类型（宽带噪声定位最容易）",
                       font=("Microsoft YaHei", 10), bg="#f5f5f5")
    wf.pack(fill="x", padx=16, pady=6)
    wrow = tk.Frame(wf, bg="#f5f5f5")
    wrow.pack(pady=6)
    wave_var = tk.IntVar(value=0)
    for i, name in enumerate(("宽带噪声", "脉冲串", "纯音 660Hz")):
        tk.Radiobutton(wrow, text=name, variable=wave_var, value=i,
                       bg="#f5f5f5", font=("Microsoft YaHei", 9),
                       command=lambda v=wave_var: setattr(ctrl, "wave", v.get())).pack(side="left", padx=8)

    vf = tk.Frame(root, bg="#f5f5f5")
    vf.pack(fill="x", padx=16, pady=4)
    tk.Label(vf, text="音量", width=12, anchor="w",
             font=("Microsoft YaHei", 10), bg="#f5f5f5").pack(side="left")
    vv = tk.DoubleVar(value=0.5)
    tk.Scale(vf, from_=0.0, to=1.0, resolution=0.05, orient="horizontal",
             variable=vv, length=360, bg="#f5f5f5",
             command=lambda v: setattr(ctrl, "volume", float(v))).pack(side="left")

    # ---- 自动模式 ----
    mf = tk.Frame(root, bg="#f5f5f5")
    mf.pack(pady=8)
    sweep_btn = tk.Button(mf, text="自动扫掠: 关", width=16,
                          command=lambda: toggle("sweep", sweep_btn, "自动扫掠"))
    sweep_btn.pack(side="left", padx=6)
    ab_btn = tk.Button(mf, text="A/B 对比: 关", width=16,
                       command=lambda: toggle("ab", ab_btn, "A/B 对比"))
    ab_btn.pack(side="left", padx=6)
    btn_refs["sweep"] = sweep_btn
    btn_refs["ab"] = ab_btn

    def toggle(which, btn, label):
        new = not getattr(ctrl, which)
        setattr(ctrl, which, new)
        btn.configure(text="%s: %s" % (label, "开" if new else "关"))
        if new:
            other = "ab" if which == "sweep" else "sweep"
            if getattr(ctrl, other):
                setattr(ctrl, other, False)
                (ab_btn if other == "ab" else sweep_btn).configure(
                    text=("%s: 关" % ("A/B 对比" if other == "ab" else "自动扫掠")))

    tk.Label(root, text="键盘: 方向键 = 左右/前后，Q/E = 降低/升高，空格 = A/B 对比",
             fg="#888", font=("Microsoft YaHei", 9), bg="#f5f5f5").pack(pady=2)

    def on_key(e):
        step = 0.2
        key = e.keysym
        if key in ("Left", "Right", "Up", "Down", "q", "e", "Q", "E") and not (ctrl.sweep or ctrl.ab):
            k, d = {"Left": ("x", -step), "Right": ("x", step),
                    "Up": ("z", -step), "Down": ("z", step),
                    "q": ("y", -step), "Q": ("y", -step),
                    "e": ("y", step), "E": ("y", step)}[key]
            var, sc, val = scales[k]
            var.set(max(sc.cget("from"), min(sc.cget("to"), getattr(ctrl, k) + d)))
        elif key == "space":
            toggle("ab", ab_btn, "A/B 对比")
        return "break"

    root.bind("<Key>", on_key)

    # ---- 状态刷新 ----
    def poll():
        info.configure(text="状态: %s  |  已渲染 %d 帧  |  实际位置 (%.1f, %.1f, %.1f)" % (
            ctrl.status, ctrl.frames, ctrl.ax, ctrl.ay, ctrl.az))
        if ctrl.running:
            root.after(200, poll)

    poll()

    def on_close():
        ctrl.running = False
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    return root


def main():
    th = threading.Thread(target=render_loop, args=(CTRL,), daemon=True)
    th.start()

    app = build_gui(CTRL)
    app.mainloop()
    CTRL.running = False


if __name__ == "__main__":
    main()
