# -*- coding: utf-8 -*-
"""Тестовый сервер: живые, зависшие и «заглушечные» HLS-потоки. Адрес 127.0.0.2: ссылки на 127.0.0.1 движок отсеивает."""
import hashlib
import http.server
import random
import shutil
import subprocess
import socketserver
import threading
import time

HOST = "127.0.0.2"
CHANNELS = [("Первый канал", "live/pk"), ("Россия 1", "frozen/r1"), ("Россия 1", "live/r1b"), ("НТВ", "frozen/ntv"),
            ("Звезда", "stub/a"), ("МИР", "stub/b"), ("ОТР", "stub/c"), ("Мелодрамы", "short/m"),
            ("Карусель", "live/kar"), ("Пятый канал", "live/p5"), ("РЕН ТВ", "live/ren")]


def segment(seed):
    rnd = random.Random(hashlib.md5(seed.encode()).hexdigest())
    out = bytearray()
    for _ in range(600):
        out += b"\x47" + bytes(rnd.getrandbits(8) for _ in range(187))
    return bytes(out)


_VIDEO, _LOCK = {}, threading.Lock()


def video(seed):
    """Настоящее видео, своё для каждого канала (без ffmpeg — набор байт, картинку тогда не проверяют)."""
    if not shutil.which("ffmpeg"):
        return segment(seed)
    with _LOCK:
        if seed not in _VIDEO:
            hue = int(hashlib.md5(seed.encode()).hexdigest()[:4], 16) % 360
            _VIDEO[seed] = subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=2", "-vf", "hue=h=%d" % hue,
                 "-c:v", "mpeg2video", "-q:v", "3", "-f", "mpegts", "pipe:1"], capture_output=True, check=True).stdout
        return _VIDEO[seed]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0].strip("/")
        base = "http://%s:%d" % self.server.server_address
        if path == "list.m3u":
            text = "#EXTM3U\n" + "".join("#EXTINF:-1,%s\n%s/%s/index.m3u8\n" % (n, base, p) for n, p in CHANNELS)
            return self.reply(text.encode(), "audio/x-mpegurl")
        if path == "list2.m3u":   # источник, из которого пропали почти все каналы
            text = "#EXTM3U\n#EXTINF:-1,Первый канал\n%s/live/pk/index.m3u8\n" % base
            return self.reply(text.encode(), "audio/x-mpegurl")
        if path.endswith("index.m3u8"):
            kind = path.split("/")[0]
            seq = 100 if kind in ("frozen", "short") else int(time.time() / 2)
            text = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:%d\n" % seq
            text += "".join("#EXTINF:2,\nseg%d.ts\n" % (seq + i) for i in range(3))
            if kind == "short":
                text += "#EXT-X-ENDLIST\n"
            return self.reply(text.encode(), "application/vnd.apple.mpegurl")
        if path.endswith(".ts"):
            seed = "same-stub-video" if path.startswith("stub/") else path.rsplit("/", 1)[0]
            if path.startswith("live/pk/") and getattr(self.server, "video", None):
                return self.reply(self.server.video, "video/mp2t")
            return self.reply(video(seed), "video/mp2t")
        self.send_response(404)
        self.end_headers()


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def start():
    srv = Server((HOST, 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://%s:%d" % srv.server_address


if __name__ == "__main__":   # для проверки установщика в CI
    Server((HOST, 8766), Handler).serve_forever()
