"""Switch the live Sky Audio bridge between native Minecraft and spatial audio."""
import socket
import time
import tkinter as tk
from tkinter import ttk


def main():
    root = tk.Tk()
    root.title("耳听八方 · A/B 试听")
    root.configure(padx=22, pady=18)
    root.attributes("-topmost", True)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.connect(("127.0.0.1", 39731))
    sock.setblocking(False)
    status = tk.StringVar(value="正在连接桥接器")
    ttk.Label(root, textvariable=status, font=("Microsoft YaHei UI", 13)).grid(columnspan=2, pady=8)
    def send(mode):
        try:
            sock.send(("SKYA_AB|" + mode).encode())
        except OSError:
            pass
    for i, (mode, title) in enumerate([("A", "A · 原版"), ("B", "B · Sky Audio")]):
        ttk.Button(root, text=title, command=lambda m=mode: send(m)).grid(row=1, column=i, padx=4)
    last = 0
    def poll():
        nonlocal last
        send("?")
        try:
            while True:
                data = sock.recv(32)
                if data in (b"SKYA_AB|A", b"SKYA_AB|B"):
                    last = time.monotonic()
                    status.set("当前：" + ("原版" if data.endswith(b"A") else "Sky Audio"))
        except (BlockingIOError, ConnectionResetError):
            pass
        if time.monotonic()-last > 2:
            status.set("等待支持 A/B 的游戏桥接器")
        root.after(350, poll)
    poll()
    root.mainloop()
    sock.close()


if __name__ == "__main__":
    main()
