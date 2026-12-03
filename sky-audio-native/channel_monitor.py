"""Live Sky Audio bridge monitor. Run with pythonw on the game PC."""
import json
import math
import socket
import time
import tkinter as tk
from tkinter import ttk
from speaker_meter import gains

CHANNELS = dict(zip("FL FR C LFE SL SR BL BR TFL TFR TBL TBR".split(),
                    "L R C LFE Lss Rss Lrs Rrs Ltf Rtf Ltr Rtr".split()))
LABELS = "左前 右前 中置 低音 左侧 右侧 左后 右后 顶前左 顶前右 顶后左 顶后右".split()


def main():
    root = tk.Tk()
    root.title("Sky Audio · 游戏通道电平")
    root.configure(padx=18, pady=14)
    ttk.Label(root, text="7.1.4   游戏电平", font=("Microsoft YaHei UI", 17, "bold")).grid(columnspan=4, sticky="w")
    ttk.Label(root, text="RMS · dBFS     静态床实测 + 动态对象按方位估算").grid(columnspan=4, sticky="w", pady=6)
    rows = {}
    for i, (ch, label) in enumerate(zip(CHANNELS, LABELS), 2):
        ttk.Label(root, text=ch, width=5).grid(row=i, column=0)
        ttk.Label(root, text=label, width=7).grid(row=i, column=1)
        bar = ttk.Progressbar(root, maximum=72, length=220)
        bar.grid(row=i, column=2, pady=3, sticky="ew")
        value = ttk.Label(root, width=9, anchor="e")
        value.grid(row=i, column=3)
        rows[ch] = bar, value
    status = ttk.Label(root, text="连接桥接器…")
    status.grid(columnspan=4, sticky="w", pady=8)
    root.columnconfigure(2, weight=1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.connect(("127.0.0.1", 39731))
    sock.setblocking(False)
    sub = last = 0

    def tick():
        nonlocal sub, last
        now = time.monotonic()
        tracks = None
        try:
            if now - sub > 1:
                sock.send(b"SKYA_METER")
                sub = now
            while True:
                tracks = json.loads(sock.recv(65535))
        except (BlockingIOError, ConnectionResetError):
            pass
        if tracks is not None:
            last = now
            power = {ch: tracks.get(key, [0])[0] ** 2 for ch, key in CHANNELS.items()}
            active = []
            for name, (rms, peak, pos) in tracks.items():
                if pos is None or not rms:
                    continue
                active.append((rms, pos))
                for ch, share in gains(*pos).items():
                    power[ch] += rms * rms * share
            for ch, (bar, value) in rows.items():
                db = 10 * math.log10(power[ch]) if power[ch] else -math.inf
                bar["value"] = max(0, min(72, db + 72))
                value["text"] = "—" if ch == "LFE" and "LFE" not in tracks else f"{db:.1f}"
            text = "无活动对象"
            if active:
                pos = max(active, key=lambda entry: entry[0])[1]
                text = f"最响对象高度 Y = {pos[1]:+.2f}（正值在上方）"
            status["text"] = "已连接 · " + text
        elif now - last > 2:
            status["text"] = "等待游戏桥接器 · 暂无读数"
            for bar, value in rows.values():
                bar["value"] = 0
                value["text"] = "—"
        root.after(80, tick)

    tick()
    root.mainloop()
    sock.close()


if __name__ == "__main__":
    main()
