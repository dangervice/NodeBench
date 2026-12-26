import base64
import json
from urllib.parse import quote, urlencode


def singbox_link(node, out):
    """Links in the form v2rayN itself imports."""
    kind, host = out["type"], node["address"]
    authority = f"[{host}]" if ":" in host and not host.startswith("[") else host
    tail = f"@{authority}:{node['port']}"
    label = "#" + quote(node["remarks"] or host, safe="")
    if kind == "socks":
        auth = base64.urlsafe_b64encode(f"{out.get('username', '')}:{out.get('password', '')}".encode()).decode()
        return f"socks://{auth}{tail}{label}"
    if kind == "wireguard":
        peer = out["peers"][0]
        query = dict(publickey=peer["public_key"], address=",".join(out["address"]), mtu=out["mtu"])
        if "reserved" in peer:
            query["reserved"] = ",".join(map(str, peer["reserved"]))
        if "pre_shared_key" in peer:
            query["presharedkey"] = peer["pre_shared_key"]
        return f"wireguard://{quote(out['private_key'], safe='')}{tail}?{urlencode(query, quote_via=quote)}{label}"
    tls = out["tls"]
    query = dict(security="reality" if "reality" in tls else "tls", sni=tls["server_name"])
    if tls["insecure"]:
        query.update(insecure=1, allowInsecure=1)
    if tls.get("alpn"):
        query["alpn"] = ",".join(tls["alpn"])
    if "utls" in tls:
        query["fp"] = tls["utls"]["fingerprint"]
    if "reality" in tls:
        query.update(pbk=tls["reality"]["public_key"], sid=tls["reality"]["short_id"])
    secret = quote(out["password"], safe="")
    if kind == "tuic":
        secret = quote(out["uuid"], safe="") + ":" + secret
        query["congestion_control"] = out["congestion_control"]
    if "obfs" in out:
        query.update(obfs="salamander", **{"obfs-password": out["obfs"]["password"]})
    if "server_ports" in out:
        query["mport"] = ",".join(x.replace(":", "-") for x in out["server_ports"])
    return f"{kind}://{secret}{tail}?{urlencode(query, quote_via=quote)}{label}"


def share_link(node, outbound):
    if "type" in outbound:
        return singbox_link(node, outbound)
    proto, stream = outbound["protocol"], outbound["streamSettings"]
    net, sec = stream["network"], stream["security"]
    host = node["address"]
    authority = f"[{host}]" if ":" in host and not host.startswith("[") else host
    address = f"{authority}:{node['port']}"
    label = quote(node["remarks"] or host, safe="")
    settings = outbound["settings"]
    transport = stream.get(net + "Settings", {})
    tls = stream.get(sec + "Settings", {})
    network = "tcp" if net == "raw" else net
    if proto == "vmess":
        user = settings["vnext"][0]["users"][0]
        payload = dict(v="2", ps=node["remarks"], add=host, port=node["port"], id=user["id"],
                       aid=user["alterId"], scy=user["security"], net=network,
                       type=transport.get("mode", "none"), host=transport.get("host", transport.get("authority", "")),
                       path=transport.get("path", transport.get("serviceName", "")),
                       tls="" if sec == "none" else sec, sni=tls.get("serverName", ""),
                       alpn=",".join(tls.get("alpn", [])), fp=tls.get("fingerprint", ""))
        return "vmess://" + base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    if proto == "shadowsocks":
        server = settings["servers"][0]
        auth = base64.urlsafe_b64encode(f"{server['method']}:{server['password']}".encode()).decode().rstrip("=")
        return f"ss://{auth}@{address}#{label}"
    query = dict(type=network, security=sec, **transport)
    if net == "grpc":
        query.setdefault("mode", "gun")
    for key, field in (("sni", "serverName"), ("fp", "fingerprint"), ("pbk", "publicKey"),
                       ("sid", "shortId"), ("spx", "spiderX")):
        if tls.get(field):
            query[key] = tls[field]
    if tls.get("alpn"):
        query["alpn"] = ",".join(tls["alpn"])
    if proto == "vless":
        user = settings["vnext"][0]["users"][0]
        secret = user["id"]
        query.update(encryption=user["encryption"], flow=user["flow"])
    else:
        secret = settings["servers"][0]["password"]
    return f"{proto}://{quote(secret, safe='')}@{address}?{urlencode(query, quote_via=quote)}#{label}"
