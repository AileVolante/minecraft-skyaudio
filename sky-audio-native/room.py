"""
name: Room Switch (atmos bridge control)
version: 1.1.0
updated: 2026-11-28
changelog: 见仓库根 CHANGELOG.md

用法：
    python room.py                 # 列出可选房间
    python room.py small           # 切到小石屋
    python room.py large           # 切到大厅/洞穴
    python room.py small --port 39731
"""
import socket
import sys

ROOMS = ("small", "large")


def probe(port, timeout=0.8):
    """PING/PONG 探测端口上是否真有桥接器在服务。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        # 同一端口连发两次：UDP 无重传，本地回环也偶有丢包
        for _ in range(2):
            s.sendto(b"SKYA_PING", ("127.0.0.1", port))
        for _ in range(2):
            try:
                data, _ = s.recvfrom(64)
            except socket.timeout:
                return False
            if data.strip() == b"SKYA_PONG":
                return True
        return False
    except OSError:
        return False
    finally:
        s.close()


def main():
    args = [a for a in sys.argv[1:]]
    port = 39731
    if "--port" in args:
        i = args.index("--port")
        port = int(args[i + 1])
        del args[i:i + 2]
    if not args:
        print("可选房间: %s" % ", ".join(ROOMS))
        print("用法: python room.py <room> [--port 39731]")
        return 0
    room = args[0].strip().lower()
    if room not in ROOMS:
        print("未知房间 '%s'，可选: %s" % (room, ", ".join(ROOMS)))
        return 2

    if not probe(port):
        print("端口 %d 上没有桥接器在应答（PING 无回应），未发送。" % port)
        print("  · 游戏正在运行时：看 bridge_status.txt / bridge_heartbeat.txt 判断是否被杀")
        print("  · 手工启动：python atmos_bridge.py --verbose")
        return 3

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # 同一端口发两次：UDP 无重传，多发一份抵一次丢包
    for _ in range(2):
        s.sendto(("SKYA_ROOM|%s" % room).encode(), ("127.0.0.1", port))
    s.close()
    print("已发送: SKYA_ROOM|%s -> 127.0.0.1:%d（桥接器在应答）" % (room, port))
    return 0


if __name__ == "__main__":
    sys.exit(main())
