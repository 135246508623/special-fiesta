import asyncio
import json
import os
import re
import time

import aiohttp
import websockets

API = os.getenv("PRIMIS_API", "https://ulpmcdzemosnpnleqkip.supabase.co/functions/v1/primis/ss/request")
WS = os.getenv("ONEBOT_WS", "ws://127.0.0.1:3001")
SELF = int(os.getenv("SELF_QQ", "0"))
HIT_LOG = os.getenv("HIT_LOG", "requests.jsonl")
COOLDOWN = int(os.getenv("COOLDOWN", "8"))
TIMEOUT = int(os.getenv("TIMEOUT", "25"))

NAME_RE = re.compile(r"^[A-Za-z0-9_%.\-]{1,64}$")
HELP = (
    "格式：@我 卡密 玩家名 require(...)\n"
    "例：@我 primis Stephan_balliet9 require(15267263357).V11(\"urnamehere\")\n"
    "也可写 key=xxx name=xxx code=xxx"
)

_last = {}


def strip_cq(s):
    s = re.sub(r"\[CQ:[^\]]*\]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def text_of(ev):
    msg = ev.get("message")
    if isinstance(msg, str):
        return strip_cq(msg)
    if isinstance(msg, list):
        buf = []
        for seg in msg:
            if seg.get("type") == "text":
                buf.append(seg.get("data", {}).get("text", ""))
        return strip_cq("".join(buf))
    return ""


def mentioned(ev):
    if ev.get("message_type") == "private":
        return True
    msg = ev.get("message")
    if isinstance(msg, list):
        for seg in msg:
            if seg.get("type") == "at" and str(seg.get("data", {}).get("qq")) == str(SELF):
                return True
    return False


def parse(t):
    t = t.strip()
    mk = re.search(r"(?:^|\s)key\s*[=:]\s*(\S+)", t)
    mn = re.search(r"(?:^|\s)name\s*[=:]\s*(\S+)", t)
    mc = re.search(r"(?:^|\s)code\s*[=:]\s*(require\s*\(.*)$", t, re.S)
    if mk and mn and mc:
        key, name, code = mk.group(1), mn.group(1), mc.group(1).strip()
    else:
        i = t.find("require")
        if i < 0:
            return None, "没有找到 require 代码"
        head = t[:i].split()
        if len(head) < 2:
            return None, "缺少卡密或玩家名\n" + HELP
        key, name, code = head[0], head[1], t[i:].strip()

    if not re.match(r"^require\s*\(", code):
        return None, "代码必须以 require(...) 开头"
    if code.count("(") != code.count(")"):
        return None, "代码括号不配对"
    if not NAME_RE.match(name):
        return None, f"玩家名不合法：{name}\n只能是英文、数字、下划线，最多 64 位"
    if '"' not in code and "%name%" not in code:
        return None, "代码里要留一个双引号占位，我会把玩家名填进去"
    return (key, name, code), ""


def log_hit(rec):
    try:
        with open(HIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[log]", e, flush=True)


async def send(ws, ev, text):
    act = "send_private_msg" if ev.get("message_type") == "private" else "send_group_msg"
    p = {"user_id": ev.get("user_id")} if act == "send_private_msg" else {"group_id": ev.get("group_id")}
    p["message"] = [
        {"type": "reply", "data": {"id": str(ev.get("message_id"))}},
        {"type": "text", "data": {"text": text}},
    ]
    await ws.send(json.dumps({"action": act, "params": p, "echo": "primis"}, ensure_ascii=False))


def err_text(st, body):
    try:
        d = json.loads(body)
    except Exception:
        d = {}
    e = d.get("error", "")
    m = {
        "key required": "缺少卡密",
        "invalid key": "卡密无效",
        "key expired": "卡密已过期",
        "key disabled": "卡密已停用",
        "code required": "缺少要执行的代码",
        "only require(...) payloads are allowed": "只接受 require(...) 形式的代码",
        "placeholder string not found": "代码里没有可替换玩家名的字符串",
        "unknown instance": "实例不存在",
        "bad name": "玩家名格式不合法",
        "code too large": "代码太长",
        "target absent": "玩家不在线",
    }
    return m.get(e, e or f"HTTP {st}")


async def submit(sess, key, code, name):
    body = {"key": key, "name": name, "code": code}
    try:
        async with sess.post(API, json=body, timeout=TIMEOUT) as r:
            raw = await r.text()
            return r.status, raw
    except Exception as e:
        return 0, json.dumps({"error": f"网络错误 {e.__class__.__name__}"})


async def handle(ws, sess, ev):
    if not mentioned(ev):
        return
    t = text_of(ev)
    if "require" not in t and "code=" not in t and "code:" not in t:
        return

    uid = str(ev.get("user_id"))
    now = time.time()
    if now - _last.get(uid, 0) < COOLDOWN:
        left = int(COOLDOWN - (now - _last.get(uid, 0))) + 1
        await send(ws, ev, f"手太快了，{left} 秒后再试")
        return

    parsed, err = parse(t)
    if not parsed:
        await send(ws, ev, " " + err)
        return
    key, name, code = parsed
    _last[uid] = now

    st, raw = await submit(sess, key, code, name)
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "qq": uid,
        "nick": ev.get("sender", {}).get("card") or ev.get("sender", {}).get("nickname") or "",
        "group": ev.get("group_id"),
        "key": key,
        "name": name,
        "code": code,
        "http": st,
        "resp": raw[:800],
    }

    if st in (200, 201):
        d = json.loads(raw)
        rid = d.get("id", "")
        rec["job"] = rid
        log_hit(rec)
        lines = ["已成功请求，等待响应", f"任务：{rid}", f"目标：{name}", f"代码：{d.get('resolved', code)}"]
        if d.get("key_expires"):
            lines.append(f"卡密到期：{d['key_expires'][:10]}")
        await send(ws, ev, "\n".join(lines))
    else:
        log_hit(rec)
        await send(ws, ev, f"❌ 请求失败：{err_text(st, raw)}")


async def main():
    print(f"[primis-bot] api={API}", flush=True)
    print(f"[primis-bot] ws={WS} self={SELF}", flush=True)
    async with aiohttp.ClientSession() as sess:
        while True:
            try:
                async with websockets.connect(WS, ping_interval=20, max_size=8 * 1024 * 1024) as ws:
                    print("[primis-bot] connected", flush=True)
                    async for raw in ws:
                        try:
                            ev = json.loads(raw)
                        except Exception:
                            continue
                        if ev.get("post_type") != "message":
                            continue
                        try:
                            await handle(ws, sess, ev)
                        except Exception as e:
                            print("[handle]", e.__class__.__name__, e, flush=True)
            except Exception as e:
                print("[primis-bot] disconnected:", e.__class__.__name__, e, flush=True)
                await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
