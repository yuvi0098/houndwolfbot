import os, json, time, uuid, random, threading
from datetime import datetime
import requests
from flask import Flask, request, jsonify, Response
from instagrapi import Client

app = Flask(__name__)
S = {"run": False, "stop": threading.Event(), "logs": [], "started": 0}
LOCK = threading.Lock()
_BOOTED = False

HELP = """+------ IGBOT HELP ------+
!ping [@u]    latency / ping
!minereact    react owner msgs
!breact       react own msgs
!react @u [e] react @u msgs
!kick @u      remove user
!add @u       add user
!rloop @u t   reply @u's msgs
!dl           stop rloop/react
!uloop d t    loop text (30s/5m)
!du           stop uloop
!status       bot status
!afk [why]    set afk
!help         this menu
---- owner only ----
!sudo @u      make admin
!dsudo @u     remove admin
!listsudo     list admins
+------------------------+"""

TGHELP = """Commands:
/on - bot chalu
/off - bot band
/status - haal
/logs - last logs
/token <sessionid>
/groups id1,id2
/admins owner,admin2
/welcome <message> (ek line = ek message)"""

TG = os.environ.get("TG_TOKEN", "").strip()
OWNER = os.environ.get("TG_OWNER", "").strip()
CFG = dict(
    token=os.environ.get("IG_SESSION", "").strip(),
    groups=os.environ.get("IG_GROUPS", "").strip(),
    admins=os.environ.get("IG_ADMINS", "").strip(),
    delay=os.environ.get("IG_DELAY", "5").strip(),
    poll=os.environ.get("IG_POLL", "25").strip(),
    msgs=os.environ.get("IG_MSGS", "Welcome {name}!").replace("|", "\n"),
)


def log(m):
    line = time.strftime("%H:%M:%S ") + str(m)
    print(f"[IGBOT] {line}", flush=True)
    with LOCK:
        S["logs"].append(line)
        del S["logs"][:-50]


def tg(method, **kw):
    r = requests.post(
        f"https://api.telegram.org/bot{TG}/{method}",
        json=kw,
        timeout=40,
    )
    r.raise_for_status()
    return r.json()


def tg_send(text):
    if TG and OWNER:
        try:
            tg("sendMessage", chat_id=OWNER, text=text[:4000])
        except Exception as e:
            print(f"[TG_SEND_ERR] {e}", flush=True)


@app.before_request
def auth():
    if request.path in ("/ping", "/health"):
        return "ok"
    pw = os.environ.get("PANEL_PASSWORD")
    a = request.authorization
    if not pw or not a or a.password != pw:
        return Response(
            "Password chahiye",
            401,
            {"WWW-Authenticate": 'Basic realm="Bot"'},
        )


def reply(cl, gid, text, m=None):
    try:
        return cl.direct_send(text, thread_ids=[int(gid)], reply_to_message=m)
    except Exception:
        return cl.direct_send(text, thread_ids=[int(gid)])


def react(cl, gid, m, emoji="❤️"):
    ctx = str(uuid.uuid4())
    cl.private_request(
        "direct_v2/threads/broadcast/reaction/",
        data={
            "thread_id": gid,
            "item_type": "reaction",
            "reaction_type": "like",
            "reaction_status": "created",
            "node_type": "item",
            "emoji": emoji,
            "item_id": m.id,
            "client_context": ctx,
            "mutation_token": ctx,
            "_uuid": cl.uuid,
        },
        with_signature=False,
    )


def secs(s):
    n, u = s[:-1], s[-1:]
    return int(n) * (60 if u == "m" else 1) if n.isdigit() and u in ("s", "m") else 0


def uloop(cl, gid, sec, text, ev, cfg):
    for _ in range(60):
        try:
            reply(cl, gid, text)
        except Exception as e:
            log(f"uloop error: {e}")
        if ev.wait(sec):
            break
    if cfg["ul"].get(gid) is ev:
        del cfg["ul"][gid]


def passive(cl, gid, m, who, txt, cfg):
    r = cfg["rules"].setdefault(gid, {"rl": {}, "re": {}})
    if who in r["re"]:
        try:
            react(cl, gid, m, r["re"][who])
        except Exception as e:
            log(f"react error: {e}")
    if who == "__bot__":
        return
    if who in r["rl"] and txt and time.time() - cfg["last"].get(who, 0) > 5:
        cfg["last"][who] = time.time()
        reply(cl, gid, r["rl"][who][0], m)
        r["rl"][who][1] -= 1
        if r["rl"][who][1] <= 0:
            del r["rl"][who]
    if who in cfg["afk"]:
        cfg["afk"].pop(who)
        reply(cl, gid, f"@{who} wapas aa gaye, AFK band", m)
    for u, why in list(cfg["afk"].items()):
        if u != who and "@" + u in txt.lower():
            reply(cl, gid, f"@{u} AFK hai: {why}", m)


def handle(cl, gid, txt, cfg, cur, m, who):
    p = txt.split()
    c = p[0].lower()
    tgt = p[1].lstrip("@").lower() if len(p) > 1 and p[1][0] == "@" else ""
    rest = " ".join(p[2:] if tgt else p[1:])
    send = lambda t: reply(cl, gid, t, m)
    r = cfg["rules"].setdefault(gid, {"rl": {}, "re": {}})
    ids = {u.lower(): k for k, u in cur.items()}
    own = who == cfg["owner"]

    if c == "!help":
        send(HELP)
    elif c == "!ping":
        try:
            lat = (datetime.now(m.timestamp.tzinfo) - m.timestamp).total_seconds()
            send(f"pong {lat:.1f}s" + (f" @{tgt}" if tgt else ""))
        except Exception:
            send("pong")
    elif c == "!status":
        ul = "on" if gid in cfg["ul"] else "off"
        up = (time.time() - S["started"]) // 60
        send(
            f"Running {up:.0f}m | groups {len(cfg['groups'])} | "
            f"rloop {len(r['rl'])} | react {len(r['re'])} | uloop {ul}"
        )
    elif c == "!afk":
        cfg["afk"][who] = " ".join(p[1:]) or "busy"
        send(f"AFK set: {cfg['afk'][who]}")
    elif c == "!react" and tgt:
        r["re"][tgt] = rest or "❤️"
        send(f"@{tgt} ke msgs par {r['re'][tgt]} lagega")
    elif c == "!minereact":
        r["re"][cfg["owner"]] = " ".join(p[1:]) or "❤️"
        send("Done")
    elif c == "!breact":
        r["re"]["__bot__"] = " ".join(p[1:]) or "❤️"
        send("Done")
    elif c == "!rloop" and tgt:
        if tgt == cfg["owner"]:
            send("Owner par rloop nahi")
        else:
            r["rl"][tgt] = [rest or "👀", 50]
            send(f"rloop on: @{tgt} (max 50 replies)")
    elif c == "!dl":
        r["rl"].clear()
        r["re"].clear()
        send("rloop/react band")
    elif c == "!uloop" and len(p) > 2:
        if not secs(p[1]):
            send("Time aise do: 30s ya 5m")
        else:
            sec = max(30, secs(p[1]))
            if gid in cfg["ul"]:
                cfg["ul"][gid].set()
            ev = cfg["ul"][gid] = threading.Event()
            threading.Thread(
                target=uloop,
                daemon=True,
                args=(cl, gid, sec, " ".join(p[2:]), ev, cfg),
            ).start()
            send(f"uloop on: har {sec}s (max 60 baar)")
    elif c == "!du":
        if gid in cfg["ul"]:
            cfg["ul"].pop(gid).set()
        send("uloop band")
    elif c == "!kick" and tgt:
        if tgt == cfg["owner"] or tgt not in ids:
            send("User nahi mila ya owner hai")
        else:
            cl.private_request(
                f"direct_v2/threads/{gid}/remove_users/",
                data={"user_ids": json.dumps([int(ids[tgt])]), "_uuid": cl.uuid},
                with_signature=False,
            )
            send(f"@{tgt} hata diya")
    elif c == "!add" and tgt:
        pk = cl.user_id_from_username(tgt)
        cl.private_request(
            f"direct_v2/threads/{gid}/add_user/",
            data={"user_ids": json.dumps([int(pk)]), "_uuid": cl.uuid},
            with_signature=False,
        )
        send(f"@{tgt} add kiya")
    elif c == "!say" and len(p) > 1:
        reply(cl, gid, " ".join(p[1:]))
    elif c == "!welcome" and len(p) > 1:
        cfg["msgs"].append(" ".join(p[1:]))
        send("Welcome message add ho gaya")
    elif c in ("!sudo", "!dsudo", "!listsudo", "!stop") and not own:
        send("Sirf owner")
    elif c == "!sudo" and tgt:
        cfg["admins"].add(tgt)
        send(f"@{tgt} ab admin")
    elif c == "!dsudo" and tgt:
        if tgt != cfg["owner"]:
            cfg["admins"].discard(tgt)
        send(f"@{tgt} admin nahi raha")
    elif c == "!listsudo":
        send("Admins: " + ", ".join(sorted(cfg["admins"])))
    elif c == "!stop":
        send("Bot band ho raha hai")
        S["stop"].set()


def run_bot(cfg):
    try:
        cl = Client()
        cl.delay_range = [1, 3]
        cl.login_by_sessionid(cfg["token"])
        log("Login ho gaya")
    except Exception as e:
        log(f"Login fail: {e}")
        tg_send(f"Login fail: {e}")
        S["run"] = False
        return

    tg_send("Bot chalu: login ho gaya")
    known, seen = {}, {}
    while not S["stop"].is_set():
        for gid in cfg["groups"]:
            if S["stop"].is_set():
                break
            try:
                t = cl.direct_thread(int(gid))
                cur = {str(u.pk): u.username for u in t.users}
                if gid not in known:
                    known[gid] = set(cur)
                    seen[gid] = {m.id for m in t.messages}
                    log(f"Group {gid}: {len(cur)} members yaad kiye")
                    continue
                for m in reversed(t.messages):
                    if m.id in seen[gid]:
                        continue
                    seen[gid].add(m.id)
                    me = str(m.user_id) == str(cl.user_id)
                    who = "__bot__" if me else cur.get(str(m.user_id), "").lower()
                    txt = (m.text or "").strip()
                    if txt.startswith("!") and who in cfg["admins"]:
                        handle(cl, gid, txt, cfg, cur, m, who)
                        log(f"Command {txt.split()[0]} by @{who}")
                    else:
                        passive(cl, gid, m, who, txt, cfg)
                new = [n for p, n in cur.items() if p not in known[gid]]
                known[gid] |= set(cur)
                if new:
                    if S["stop"].wait(cfg["delay"]):
                        break
                    names = " ".join("@" + n for n in new)
                    msg = random.choice(cfg["msgs"]).replace("{name}", names)
                    cl.direct_send(msg, thread_ids=[int(gid)])
                    log(f"Welcome bheja: {names}")
            except Exception as e:
                log(f"Error {gid}: {e}")
        S["stop"].wait(cfg["poll"])

    for ev in cfg["ul"].values():
        ev.set()
    S["run"] = False
    log("Stopped")
    tg_send("Bot band ho gaya")


def launch(d):
    with LOCK:
        if S["run"]:
            return False, "Pehle se chal raha hai"
        adm = [
            a.strip().lower().lstrip("@")
            for a in str(d.get("admins", "")).split(",")
            if a.strip()
        ]
        raw_msgs = d.get("msgs", "")
        msgs = (
            [str(m).strip() for m in raw_msgs if str(m).strip()]
            if isinstance(raw_msgs, list)
            else [m.strip() for m in str(raw_msgs).splitlines() if m.strip()]
        )
        cfg = dict(
            token=str(d.get("token", "")).strip(),
            groups=[g.strip() for g in str(d.get("groups", "")).split(",") if g.strip()],
            delay=max(0, int(d.get("delay") or 5)),
            poll=max(15, int(d.get("poll") or 25)),
            admins=set(adm),
            owner=adm[0] if adm else "",
            rules={},
            afk={},
            ul={},
            last={},
            msgs=msgs,
        )
        if not (cfg["token"] and cfg["groups"] and cfg["msgs"]):
            return False, "Token, Group IDs aur Messages bharo"
        S["stop"] = threading.Event()
        S["run"] = True
        S["started"] = time.time()
        threading.Thread(target=run_bot, args=(cfg,), daemon=True).start()
        return True, "ok"


def tg_status():
    s = int(time.time() - S["started"]) if S["run"] else 0
    return (
        ("Running" if S["run"] else "Stopped")
        + f" {s // 3600}h {s % 3600 // 60}m\n"
        + f"Groups: {CFG['groups'] or '-'}\nAdmins: {CFG['admins'] or '-'}\n"
        + "\n".join(S["logs"][-5:])
    )


def tg_cmd(text, msg):
    p = text.split(None, 1)
    c = p[0].lower().split("@")[0]
    arg = p[1].strip() if len(p) > 1 else ""
    if c == "/on":
        ok, m = launch(CFG)
        return "Chalu ho raha hai, /status dekho" if ok else m
    if c == "/off":
        S["stop"].set()
        return "Band kar raha hu"
    if c == "/status":
        return tg_status()
    if c == "/logs":
        return "\n".join(S["logs"][-15:]) or "Abhi koi log nahi"
    keys = {
        "/token": "token",
        "/groups": "groups",
        "/admins": "admins",
        "/welcome": "msgs",
    }
    if c in keys and arg:
        CFG[keys[c]] = arg
        if c == "/token":
            try:
                tg(
                    "deleteMessage",
                    chat_id=msg["chat"]["id"],
                    message_id=msg["message_id"],
                )
            except Exception:
                pass
            return "Token set (message hata diya). Ab /on"
        return f"{keys[c]} set ho gaya"
    return TGHELP


def tg_loop():
    off = 0
    print(f"[TG_LOOP] started for owner={OWNER}", flush=True)
    while True:
        try:
            r = tg("getUpdates", offset=off, timeout=30)
            if not r.get("ok"):
                print(f"[TG_ERR] bad response: {r}", flush=True)
                time.sleep(10)
                continue
            for u in r.get("result", []):
                off = u["update_id"] + 1
                m = u.get("message") or {}
                if str(m.get("from", {}).get("id")) != OWNER or not m.get("text"):
                    continue
                out = tg_cmd(m["text"], m)
                if out:
                    tg("sendMessage", chat_id=m["chat"]["id"], text=out[:4000])
        except Exception as e:
            print(f"[TG_ERR] {e}", flush=True)
            time.sleep(5)


@app.post("/start")
def start():
    ok, msg = launch(request.json or {})
    return jsonify(ok=ok, msg=msg)


@app.post("/stop")
def stop():
    S["stop"].set()
    return jsonify(ok=True)


@app.get("/status")
def status():
    s = int(time.time() - S["started"]) if S["run"] else 0
    up = f"{s // 3600:02}:{s % 3600 // 60:02}:{s % 60:02}"
    return jsonify(run=S["run"], up=up, logs=S["logs"][-20:])


PAGE = """<!doctype html><html lang="hi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Instagram Bot</title><style>
:root{--bg:#140809;--card:#1e0f11;--line:#3a1b1f;--red:#e5383b;--tx:#f3e9ea;--mu:#a58d90}
@media(prefers-color-scheme:light){:root{--bg:#fff5f5;--card:#fff;--line:#efc9cc;--tx:#2a0f12;--mu:#7a5b5f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:16px/1.5 system-ui,sans-serif;padding:16px;max-width:480px;margin:auto}
h1{font-size:1.4rem;margin:8px 0 14px}
.bar{display:flex;justify-content:space-between;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-bottom:14px}
#st{font-weight:600;color:var(--red)}#st.on{color:#3fb950}
label{display:block;margin:12px 0 4px;color:var(--mu);font-size:.9rem}
input,textarea{width:100%;background:var(--card);color:var(--tx);border:1px solid var(--line);border-radius:10px;padding:11px;font:inherit}
input:focus,textarea:focus,button:focus-visible{outline:2px solid var(--red)}
.row{display:flex;gap:10px}.row>div{flex:1}
button{flex:1;margin-top:16px;padding:13px;border:0;border-radius:10px;font:inherit;font-weight:600;color:#fff;background:var(--red)}
#no{background:var(--card);color:var(--tx);border:1px solid var(--line)}
pre{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px;font-size:.8rem;min-height:90px;white-space:pre-wrap;overflow-x:auto}
</style></head><body>
<h1>Instagram Bot</h1>
<div class="bar"><span id="st">Stopped</span><span id="t">00:00:00</span></div>
<label for="token">Session token</label><input id="token" type="password" autocomplete="off" placeholder="sessionid">
<label for="groups">Group IDs (comma se alag)</label><input id="groups" placeholder="1234567890,0987654321">
<label for="admins">Admin usernames (pehla = owner)</label><input id="admins" placeholder="owner,admin2">
<div class="row"><div><label for="delay">Welcome delay (sec)</label><input id="delay" type="number" value="5"></div>
<div><label for="poll">Poll interval (sec)</label><input id="poll" type="number" value="25"></div></div>
<label for="msgs">Welcome messages (ek line = ek message, {name} = naya member)</label>
<textarea id="msgs" rows="4">Welcome {name}! Rules pin kiye hain, ek baar padh lena.</textarea>
<div class="row"><button id="go">Start</button><button id="no">Stop</button></div>
<label>Logs</label><pre id="log"></pre>
<script>
const $=id=>document.getElementById(id);
async function post(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json()}
$('go').onclick=async()=>{const r=await post('/start',{token:$('token').value,groups:$('groups').value,admins:$('admins').value,delay:$('delay').value,poll:$('poll').value,msgs:$('msgs').value});if(!r.ok)alert(r.msg);tick()};
$('no').onclick=async()=>{await post('/stop');tick()};
async function tick(){try{const s=await(await fetch('/status')).json();$('st').textContent=s.run?'Running':'Stopped';$('st').className=s.run?'on':'';$('t').textContent=s.up;$('log').textContent=s.logs.join('\\n')}catch(e){}}
setInterval(tick,3000);tick();
</script></body></html>"""


@app.get("/")
def index():
    return PAGE


def boot_once():
    global _BOOTED
    with LOCK:
        if _BOOTED:
            return
        _BOOTED = True
        print(
            f"[BOOT] TG={bool(TG)} OWNER={OWNER} SESSION={bool(CFG['token'])} GROUPS={bool(CFG['groups'])}",
            flush=True,
        )
        if TG and OWNER:
            threading.Thread(target=tg_loop, daemon=True).start()
        if os.environ.get("AUTOSTART") == "1":
            ok, msg = launch(CFG)
            print(f"[AUTOSTART] ok={ok} msg={msg}", flush=True)


boot_once()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
