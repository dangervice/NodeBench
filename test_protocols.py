"""Local end-to-end check of the sing-box protocols: python -B -m unittest test_protocols"""
import http.server
import json
import re
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

import engine
import nodes

UUID = "2dd61d93-75d8-4da4-ac0e-6aece7eac365"
BASE = dict(id="", password="pw:1", username="", network="", security="", remarks="t", sni="test.local", alpn="",
            fingerprint="", allowinsecure="true", streamsecurity="tls", publickey="", shortid="", ports="",
            address="127.0.0.1", protoextra="{}", transportextra="{}")


def free_port(kind):
    with socket.socket(type=kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def generate(what, *args):
    return subprocess.run([engine.SINGBOX, "generate", what, *args], capture_output=True, text=True, check=True).stdout


class Protocols(unittest.TestCase):
    def test_every_protocol_carries_a_request(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            def log_message(self, *args): pass
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)

        pair = generate("tls-keypair", "test.local")
        key, cert = (re.search(f"-----BEGIN {k}-----.*?-----END {k}-----", pair, re.S)[0]
                     for k in ("PRIVATE KEY", "CERTIFICATE"))
        tls = {"enabled": True, "server_name": "test.local", "key": [key], "certificate": [cert]}
        wg = [dict(re.findall(r"(\w+)Key: (\S+)", generate("wg-keypair"))) for _ in range(2)]
        ports = {k: free_port(socket.SOCK_DGRAM if k in (7, 8, 9) else socket.SOCK_STREAM) for k in (4, 7, 8, 9, 11)}

        def listen(kind, port, **extra):
            return {"type": kind, "listen": "127.0.0.1", "listen_port": port, **extra}
        server = {
            "log": {"level": "error"},
            "inbounds": [
                listen("socks", ports[4], users=[{"username": "u", "password": "pw:1"}]),
                listen("hysteria2", ports[7], users=[{"password": "pw:1"}], tls={**tls, "alpn": ["h3"]},
                       obfs={"type": "salamander", "password": "ob"}),
                listen("tuic", ports[8], users=[{"uuid": UUID, "password": "pw:1"}], tls={**tls, "alpn": ["h3"]}),
                listen("anytls", ports[11], users=[{"password": "pw:1"}], tls=tls)],
            "endpoints": [{"type": "wireguard", "address": ["10.9.0.1/32"], "private_key": wg[0]["Private"],
                           "listen_port": ports[9], "peers": [{"public_key": wg[1]["Public"], "allowed_ips": ["10.9.0.2/32"]}]}],
            "outbounds": [{"type": "direct", "tag": "direct"}],
        }
        profiles = [
            dict(BASE, configtype=4, username="u"),
            dict(BASE, configtype=7, protoextra=json.dumps({"SalamanderPass": "ob"})),
            dict(BASE, configtype=8, username=UUID, protoextra=json.dumps({"CongestionControl": "bbr"})),
            dict(BASE, configtype=9, password=wg[1]["Private"], protoextra=json.dumps(
                {"WgPublicKey": wg[0]["Public"], "WgInterfaceAddress": "10.9.0.2/32", "WgMtu": "1280"})),
            dict(BASE, configtype=11, fingerprint="chrome")]
        for profile in profiles:
            profile["port"] = ports[profile["configtype"]]

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            config = Path(folder) / "server.json"
            config.write_text(json.dumps(server), encoding="utf8")
            process = subprocess.Popen([engine.SINGBOX, "run", "-c", config], stderr=subprocess.PIPE,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                time.sleep(1.5)
                self.assertIsNone(process.poll())
                core = engine.Core([nodes.outbound(p) for p in profiles], folder)
                try:
                    for profile, port in zip(profiles, core.ports):
                        host = "10.9.0.1" if profile["configtype"] == 9 else "127.0.0.1"
                        url = f"http://{host}:{web.server_port}/"
                        with self.subTest(type=profile["configtype"]):
                            self.assertEqual(engine.curl(port, {"url": url}, 6)[:2], (0, 200))
                finally:
                    core.release()
            finally:
                process.kill()
                process.communicate()

    def test_xray_accepts_every_protocol(self):
        profile = dict(BASE, port=443, network="raw", id=UUID, alterid=0, flow="", requesthost="", path="", headertype="",
                       spiderx="", finalmask="", echconfiglist="", cert="", certsha="", verifypeercertbyname="")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            for kind, security in ((1, "auto"), (3, "aes-128-gcm"), (5, "none"), (6, "")):
                tls = "" if kind == 3 else "tls"
                out = nodes.outbound(dict(profile, configtype=kind, security=security, streamsecurity=tls,
                                          password=UUID))
                with self.subTest(type=kind):
                    self.assertIsNone(engine.config_error(out, folder))
                    self.assertEqual(engine.flat(out)["settings"]["address"], "127.0.0.1")

    def test_port_ranges(self):
        self.assertEqual(nodes.port_ranges("443, 5000-6000"), ["443:443", "5000:6000"])
        with self.assertRaises(ValueError):
            nodes.port_ranges("abc")


if __name__ == "__main__":
    unittest.main()
