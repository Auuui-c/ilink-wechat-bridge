#!/usr/bin/env python3
"""WeChat iLink bridge: personal WeChat <-> a local AI assistant.

Tencent's official personal-account Bot API (iLink / ClawBot), base URL
https://ilinkai.weixin.qq.com, HTTP/JSON, long-poll. No webhook, no public IP.

Architecture:
  WeChat user --DM--> bot identity (xxx@im.bot) --iLink long-poll--> serve loop
  serve loop writes inbound text to inbox/<message_id>.json
  Your local assistant (woken by a hook) reads inbox, writes replies to outbox/pending/*.json
  serve loop sends pending replies via sendmessage, moves them to outbox/sent/

Security:
  - bot_token lives ONLY in state/session.json (gitignored, never printed/logged).
  - Only messages from the owner's WeChat ID (ilink_user_id) are processed.
    Group messages (group_id set) are ignored.
  - All API calls retry 3x with backoff (WeChat servers drop connections).

Commands:
  login       fetch a login QR code -> state/qrcode.png (+ state/qrcode.json)
  wait-login  poll scan status until confirmed -> writes state/session.json
  serve       long-poll getupdates + drain outbox/pending (runs forever)
  send        one-off send: send <to_user_id> <context_token> <text>
  status      show login state (never prints the token)
"""
import base64
import hashlib
import http.client
import json
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, "state")
INBOX = os.path.join(ROOT, "inbox")
OUTBOX_PENDING = os.path.join(ROOT, "outbox", "pending")
OUTBOX_SENT = os.path.join(ROOT, "outbox", "sent")

DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
CHANNEL_VERSION = "2.1.1"
CLIENT_VERSION = "132102"  # iLink-App-ClientVersion

for d in (STATE, INBOX, OUTBOX_PENDING, OUTBOX_SENT):
    os.makedirs(d, exist_ok=True)


def log(msg):
    # Print only: the serve loop's stdout is redirected to state/serve.log
    # by its supervisor (nohup/systemd), so appending here too would
    # duplicate every line in the file.
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def public_headers():
    return {
        "iLink-App-Id": "bot",
        "iLink-App-ClientVersion": CLIENT_VERSION,
    }


def auth_headers(token):
    h = public_headers()
    h.update({
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {token}",
        "X-WECHAT-UIN": base64.b64encode(
            str(random.randint(0, 2 ** 32 - 1)).encode()).decode(),
    })
    return h


def request_json(method, url, headers, body=None, timeout=45):
    """One HTTP call with retries. Returns parsed JSON (or {} for empty 200)."""
    data = json.dumps(body).encode() if body is not None else None
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8", "replace"))
        except (urllib.error.URLError, http.client.HTTPException,
                TimeoutError, ConnectionError) as e:
            last_err = e
            # 4xx: don't retry blindly, but a method mismatch is retried by caller
            if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500:
                raise
            log(f"request failed ({e}), retry {attempt + 1}/3")
            time.sleep(1 * (2 ** attempt))
    raise RuntimeError(f"request failed after 3 attempts: {last_err}")


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_session():
    p = os.path.join(STATE, "session.json")
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def load_cursor():
    p = os.path.join(STATE, "cursor.json")
    if not os.path.exists(p):
        return ""
    with open(p, encoding="utf-8") as f:
        return json.load(f).get("get_updates_buf", "")


def save_cursor(buf):
    atomic_write_json(os.path.join(STATE, "cursor.json"),
                      {"get_updates_buf": buf})


def cmd_login():
    url = f"{DEFAULT_BASE}/ilink/bot/get_bot_qrcode?bot_type=3"
    try:
        res = request_json("GET", url, public_headers(), timeout=15)
    except urllib.error.HTTPError as e:
        log(f"GET login failed ({e.code}), trying POST")
        res = request_json("POST", url, public_headers(),
                           body={"local_token_list": []}, timeout=15)
    qrcode = res.get("qrcode")
    img = res.get("qrcode_img_content", "")
    if not qrcode or not img:
        raise RuntimeError(f"unexpected login response: {res}")
    atomic_write_json(os.path.join(STATE, "qrcode.json"),
                      {"qrcode": qrcode,
                       "qrcode_img_content": img,
                       "fetched_at": time.time()})
    png_path = os.path.join(STATE, "qrcode.png")
    if img.startswith("data:"):
        # Raw QR image as a data URI.
        b64 = img.split(",", 1)[1]
        with open(png_path, "wb") as f:
            f.write(base64.b64decode(b64))
    elif img.startswith("http"):
        # The content is a login page URL: the QR code must ENCODE this URL
        # (downloading the page HTML is not a QR code).
        try:
            import qrcode as _qrcode
        except ImportError:
            raise RuntimeError(
                "qrcode lib missing; run login with the bridge venv "
                "(for example, a project virtualenv python)")
        _qrcode.make(img).save(png_path)
    else:
        raise RuntimeError("qrcode_img_content is neither data URI nor URL")
    log(f"QR code saved: {png_path} (valid ~5 min, refresh up to 3x)")
    print(png_path)


def cmd_wait_login():
    qpath = os.path.join(STATE, "qrcode.json")
    if not os.path.exists(qpath):
        raise RuntimeError("no QR code yet, run `login` first")
    with open(qpath, encoding="utf-8") as f:
        qrcode = json.load(f)["qrcode"]
    base = DEFAULT_BASE
    deadline = time.time() + 280  # QR valid ~5 min
    while time.time() < deadline:
        url = f"{base}/ilink/bot/get_qrcode_status?qrcode={qrcode}"
        res = request_json("GET", url, public_headers(), timeout=40)
        status = res.get("status")
        log(f"scan status: {status}")
        if status == "confirmed":
            session = {
                "ilink_bot_id": res.get("ilink_bot_id"),
                "bot_token": res.get("bot_token"),
                "baseurl": res.get("baseurl") or DEFAULT_BASE,
                "ilink_user_id": res.get("ilink_user_id"),
                "saved_at": time.time(),
            }
            atomic_write_json(os.path.join(STATE, "session.json"), session)
            log(f"logged in as bot {session['ilink_bot_id']} "
                f"for user {session['ilink_user_id']}")
            print("LOGIN_OK")
            return
        if status == "expired":
            raise RuntimeError("QR code expired, run `login` again")
        if status in ("need_verifycode", "verify_code_blocked"):
            raise RuntimeError(f"login blocked by verification: {status}")
        if status == "scaned_but_redirect" and res.get("redirect_host"):
            base = f"https://{res['redirect_host']}"
            log(f"redirecting polls to {base}")
        time.sleep(2)
    raise RuntimeError("timed out waiting for scan, run `login` again")


def extract_text(msg):
    """Return (text or None, kind) for one WeixinMessage."""
    for item in msg.get("item_list") or []:
        t = item.get("type")
        if t == 1 and item.get("text_item"):
            return item["text_item"].get("text"), "text"
        if t == 3 and item.get("voice_item"):
            txt = item["voice_item"].get("text")
            if txt:
                return txt, "voice-asr"
            return None, "voice-no-asr"
    return None, "media"


def send_one(session, to_user_id, context_token, text):
    url = f"{session['baseurl']}/ilink/bot/sendmessage"
    body = {
        "msg": {
            "to_user_id": to_user_id,
            "client_id": uuid.uuid4().hex,
            "message_type": 2,
            "message_state": 2,
            "context_token": context_token,
            "item_list": [{"type": 1, "text_item": {"text": text}}],
        },
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    request_json("POST", url, auth_headers(session["bot_token"]),
                 body=body, timeout=15)
    return True


def drain_outbox(session):
    for name in sorted(os.listdir(OUTBOX_PENDING)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(OUTBOX_PENDING, name)
        try:
            with open(path, encoding="utf-8") as f:
                reply = json.load(f)
            send_one(session, reply["to_user_id"],
                     reply.get("context_token") or "", reply["text"])
            os.replace(path, os.path.join(OUTBOX_SENT, name))
            log(f"sent reply for inbox {reply.get('inbox_id')} "
                f"({len(reply['text'])} chars)")
        except Exception as e:
            log(f"failed to send {name}: {e}")


def cmd_serve():
    session = load_session()
    if not session:
        raise RuntimeError("not logged in, run `login` + `wait-login` first")
    owner = session["ilink_user_id"]
    buf = load_cursor()
    def _on_signal(signum, _frame):
        log(f"received signal {signum}, exiting")
        raise SystemExit(128 + signum)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_signal)
    log(f"serve started, bot={session['ilink_bot_id']}, owner={owner}")
    backoff = 2
    while True:
        # Heartbeat: lets a supervisor tell "alive but quiet" from dead.
        try:
            with open(os.path.join(STATE, "heartbeat"), "w") as f:
                f.write(str(int(time.time())))
        except OSError:
            pass
        try:
            url = f"{session['baseurl']}/ilink/bot/getupdates"
            res = request_json(
                "POST", url, auth_headers(session["bot_token"]),
                body={"get_updates_buf": buf,
                      "base_info": {"channel_version": CHANNEL_VERSION}},
                timeout=45)
        except Exception as e:
            log(f"getupdates failed: {e}; sleeping {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
            continue
        try:
            backoff = 2
            if res.get("ret") not in (0, None):
                err = res.get("errcode")
                log(f"getupdates ret={res.get('ret')} errcode={err} "
                    f"errmsg={res.get('errmsg')}")
                if err == -14:  # session timeout: pause 1h
                    time.sleep(3600)
                else:
                    time.sleep(30)
                continue
            new_buf = res.get("get_updates_buf")
            if new_buf is not None and new_buf != buf:
                buf = new_buf
                save_cursor(buf)
            for msg in res.get("msgs") or []:
                if msg.get("message_type") != 1:  # only USER messages
                    continue
                if msg.get("group_id"):
                    continue
                if msg.get("from_user_id") != owner:
                    log(f"ignored message from non-owner "
                        f"{msg.get('from_user_id')}")
                    continue
                mid = str(msg.get("message_id"))
                fpath = os.path.join(INBOX, f"{mid}.json")
                if os.path.exists(fpath):
                    continue
                text, kind = extract_text(msg)
                atomic_write_json(fpath, {
                    "message_id": msg.get("message_id"),
                    "text": text,
                    "kind": kind,
                    "from_user_id": msg.get("from_user_id"),
                    "to_user_id": msg.get("to_user_id"),
                    "context_token": msg.get("context_token") or "",
                    "create_time_ms": msg.get("create_time_ms"),
                    "received_at": time.time(),
                    "handled": False,
                })
                log(f"inbox {mid} ({kind}): "
                    f"{(text or '')[:60]}")
            drain_outbox(session)
        except Exception as e:
            # Any unexpected error in message handling / outbox drain must
            # not kill the serve loop: log it and keep polling.
            log(f"serve loop error: {e}; sleeping {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
            continue


def cmd_send(argv):
    if len(argv) < 4:
        raise RuntimeError("usage: send <to_user_id> <context_token> <text>")
    session = load_session()
    if not session:
        raise RuntimeError("not logged in")
    send_one(session, argv[1], argv[2], argv[3])
    log("sent one-off message")


def cmd_status():
    session = load_session()
    if not session:
        print("NOT_LOGGED_IN")
        return
    print(f"LOGGED_IN bot={session.get('ilink_bot_id')} "
          f"user={session.get('ilink_user_id')} "
          f"baseurl={session.get('baseurl')} "
          f"token_present={bool(session.get('bot_token'))} "
          f"cursor={load_cursor()[:20]}")


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        sys.exit(2)
    cmd = argv[1]
    try:
        if cmd == "login":
            cmd_login()
        elif cmd == "wait-login":
            cmd_wait_login()
        elif cmd == "serve":
            cmd_serve()
        elif cmd == "send":
            cmd_send(argv[1:])
        elif cmd == "status":
            cmd_status()
        else:
            print(f"unknown command: {cmd}")
            sys.exit(2)
    except Exception as e:
        log(f"ERROR: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv)
