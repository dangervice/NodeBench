"""Read v2rayN profiles and convert them to core outbounds.

VMess, Shadowsocks, VLESS and Trojan use Xray ("protocol" key); the other types use sing-box ("type" key).
"""
import hashlib
import json
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATABASE = ROOT / "guiConfigs/guiNDB.db"
IGNORED = {"indexid", "remarks", "subid", "sort", "delay", "speed", "issub"}


def snapshot(path=DATABASE):
    db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        return [{k.lower(): r[k] for k in r.keys()} for r in db.execute(
            "SELECT * FROM ProfileItem ORDER BY sort, indexId")]
    finally:
        db.close()


def subscriptions(source, path=DATABASE):
    """{node identity: names of the v2rayN subscription groups that contain it}"""
    db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
    try:
        names = dict(db.execute("SELECT id, remarks FROM SubItem"))
    finally:
        db.close()
    found = {}
    for n in source:
        name = (names.get(n["subid"]) or "未命名订阅") if n["subid"] else "手动添加"
        found.setdefault(identity(n), {})[name] = None  # a dict keeps v2rayN's order
    return {key: "、".join(group) for key, group in found.items()}


def same_site(first, second):
    hosts = [(urlsplit(url).hostname or "").removeprefix("www.") for url in (first, second)]
    return hosts[0] == hosts[1]


def v2rayn_custom_dns(path=DATABASE):
    """The custom DNS v2rayN gives to sing-box, or None if that option is off."""
    db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
    try:
        row = db.execute("SELECT NormalDNS FROM DNSItem WHERE CoreType=24 AND Enabled=1").fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except (sqlite3.Error, ValueError):
        return None
    finally:
        db.close()


def v2rayn_uses_singbox(out):
    """Whether v2rayN runs this sing-box outbound on sing-box too, by its own core settings."""
    kind = {"socks": 4, "hysteria2": 7, "tuic": 8, "wireguard": 9, "anytls": 11}[out["type"]]
    if kind in (8, 11):
        return True
    try:
        settings = json.loads((ROOT / "guiConfigs/guiNConfig.json").read_text(encoding="utf-8-sig"))
        return any(x["ConfigType"] == kind and x["CoreType"] == 24 for x in settings.get("CoreTypeItem") or [])
    except (OSError, ValueError, KeyError):
        return False


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:20]


def identity(n):
    """The same server account, whatever its name, subscription or transport details."""
    parts = [n["configtype"], str(n["address"]).lower(), str(n["port"]), n.get("password") or n["id"]]
    if n["configtype"] in (4, 8):
        parts.append(n.get("username") or n["id"])
    return digest(parts)


def config_key(n, out=None):
    """The exact configuration: a cached result is only reused for an identical one."""
    return digest(out if out is not None else {k: v for k, v in n.items() if k not in IGNORED})


def is_udp(out):
    """These have no TCP entry port to measure."""
    return out.get("type") in ("hysteria2", "tuic", "wireguard")


def port_ranges(text):
    """v2rayN writes 443,5000-6000; sing-box wants 443:443 and 5000:6000."""
    ranges = []
    for part in text.replace(" ", "").split(","):
        first, _, last = part.replace(":", "-").partition("-")
        if not first.isdigit() or not (last or first).isdigit():
            raise ValueError("端口范围无法识别")
        ranges.append(f"{first}:{last or first}")
    return ranges


def singbox_outbound(n):
    kind = {4: "socks", 7: "hysteria2", 8: "tuic", 9: "wireguard", 11: "anytls"}[n["configtype"]]
    p = json.loads(n.get("protoextra") or "{}")
    if n.get("finalmask") or n.get("echconfiglist") or n.get("cert") or n.get("certsha") or n.get("verifypeercertbyname"):
        raise ValueError("此扩展配置尚未支持")
    out = {"type": kind, "server": n["address"], "server_port": int(n["port"])}
    secret = n.get("password") or n["id"] or ""
    if kind == "wireguard":
        peer = {"address": n["address"], "port": int(n["port"]), "public_key": p.get("WgPublicKey") or n["publickey"] or "",
                "allowed_ips": ["0.0.0.0/0", "::/0"]}
        if p.get("WgPresharedKey"):
            peer["pre_shared_key"] = p["WgPresharedKey"]
        if p.get("WgReserved"):
            peer["reserved"] = [int(x) for x in p["WgReserved"].split(",")]
        addresses = [a.strip() for a in (p.get("WgInterfaceAddress") or "").split(",") if a.strip()]
        if not addresses:
            raise ValueError("节点资料不完整")
        return {"type": kind, "private_key": secret, "peers": [peer], "mtu": int(p.get("WgMtu") or 1280),
                "address": [a if "/" in a else a + ("/128" if ":" in a else "/32") for a in addresses]}
    if kind == "socks":
        if n.get("username") or n["id"]:
            out.update(username=n.get("username") or n["id"], password=n.get("password") or "")
        return out
    out["password"] = secret
    tls = {"enabled": True, "server_name": n["sni"] or n["address"],
           "insecure": str(n["allowinsecure"]).lower() == "true"}
    if n["alpn"]:
        tls["alpn"] = n["alpn"].split(",")
    if kind == "hysteria2":
        if p.get("GeckoMinPacketSize") or p.get("GeckoMaxPacketSize"):
            raise ValueError("此扩展配置尚未支持")
        ports = p.get("Ports") or n.get("ports")
        if ports:
            out["server_ports"] = port_ranges(ports)
            del out["server_port"]
        if p.get("SalamanderPass"):
            out["obfs"] = {"type": "salamander", "password": p["SalamanderPass"]}
    elif kind == "tuic":
        out.update(uuid=n.get("username") or n["id"], congestion_control=p.get("CongestionControl") or "bbr")
        tls.setdefault("alpn", ["h3"])
    else:
        if n["fingerprint"]:
            tls["utls"] = {"enabled": True, "fingerprint": n["fingerprint"]}
        if n["streamsecurity"] == "reality":
            tls["utls"] = {"enabled": True, "fingerprint": n["fingerprint"] or "chrome"}
            tls["reality"] = {"enabled": True, "public_key": n["publickey"], "short_id": n["shortid"] or ""}
    out["tls"] = tls
    return out


def outbound(n):
    kind = n["configtype"]
    if kind in (4, 7, 8, 9, 11):
        return singbox_outbound(n)
    proto = {1: "vmess", 3: "shadowsocks", 5: "vless", 6: "trojan"}.get(kind)
    if not proto:
        raise ValueError("此协议尚未支持")
    p = json.loads(n.get("protoextra") or "{}")
    t = json.loads(n.get("transportextra") or "{}")
    server = {"address": n["address"], "port": int(n["port"])}
    secret = n.get("password") or n["id"]
    if proto in ("vmess", "vless"):
        user = {"id": secret}
        if proto == "vmess":
            user.update(security=p.get("VmessSecurity") or n["security"] or "auto",
                        alterId=int(p.get("AlterId") or n["alterid"] or 0))
        else:
            user.update(encryption=p.get("VlessEncryption") or n["security"] or "none",
                        flow=p.get("Flow") or n["flow"] or "")
        server["users"] = [user]
        settings = {"vnext": [server]}
    else:
        server["password"] = secret
        if proto == "shadowsocks":
            server["method"] = p.get("SsMethod") or n["security"]
        settings = {"servers": [server]}
    net = n["network"] or "raw"
    sec = n["streamsecurity"] or "none"
    stream = {"network": net, "security": sec}
    host = t.get("Host") or n["requesthost"] or ""
    path = t.get("Path") or n["path"] or "/"
    if net in ("ws", "httpupgrade", "xhttp"):
        stream[net + "Settings"] = {"path": path, "host": host}
        if net == "xhttp":
            stream["xhttpSettings"]["mode"] = t.get("Mode") or n["headertype"] or "auto"
    elif net == "grpc":
        stream["grpcSettings"] = {"serviceName": t.get("ServiceName") or n["path"] or "",
                                  "authority": t.get("Authority") or host}
    elif net not in ("tcp", "raw") or (t.get("RawHeaderType") or n["headertype"] or "none") != "none":
        raise ValueError("此传输配置尚未支持")
    if n.get("finalmask") or n.get("echconfiglist") or n.get("cert") or n.get("certsha") or n.get("verifypeercertbyname"):
        raise ValueError("此扩展配置尚未支持")
    if sec in ("tls", "reality"):
        tls = {"serverName": n["sni"] or host or n["address"]}
        if n["fingerprint"]:
            tls["fingerprint"] = n["fingerprint"]
        if sec == "reality":
            tls.update(publicKey=n["publickey"], shortId=n["shortid"] or "",
                       spiderX=n["spiderx"] or "")
        elif n["alpn"]:
            tls["alpn"] = n["alpn"].split(",")
        stream[sec + "Settings"] = tls
    return {"protocol": proto, "settings": settings, "streamSettings": stream}
