import itertools, json, time, urllib.request
ids = itertools.count(1)

def rpc(url, token, method, params=None, origin=None, timeout=300):
    head = {"Content-Type": "application/json", "Authorization": f"Bearer {token}", **({"Origin": origin} if origin else {})}
    r = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": next(ids), "method": method, "params": params or {}}).encode(), head)
    return json.load(urllib.request.urlopen(r, timeout=timeout))

def tool(url, token, name, **arguments):
    t = time.perf_counter(); r = rpc(url, token, "tools/call", {"name": name, "arguments": arguments})["result"]
    return r["content"][0]["text"], round((time.perf_counter() - t) * 1000, 1)
