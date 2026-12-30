# ilink-wechat-bridge

Bridge a personal WeChat account to a local AI assistant (or any local
program) through Tencent's official personal-account Bot API
(iLink / ClawBot), base URL `https://ilinkai.weixin.qq.com`.

HTTP/JSON, long-poll, QR login. No webhook, no public IP needed.
One-on-one DMs only; group messages are ignored. Text only.

## How it works

```
WeChat user --DM--> bot identity (xxx@im.bot)
  --iLink long-poll--> serve loop
  serve loop writes inbound text to inbox/<message_id>.json
  your local assistant reads inbox/, writes replies to outbox/pending/*.json
  serve loop sends pending replies via sendmessage, moves them to outbox/sent/
```

```mermaid
flowchart LR
    U["WeChat user<br/>(owner only)"] -->|"DM"| B["Bot identity<br/>xxx@im.bot"]
    B -->|"iLink long-poll<br/>getupdates"| S["bridge.py serve"]
    S -->|"inbox/&lt;id&gt;.json"| A["Local AI assistant<br/>or any local program"]
    A -->|"outbox/pending/&lt;id&gt;.json"| S
    S -->|"sendmessage"| B
    B -->|"reply"| U
```

The file queue is the whole interface: anything that can read JSON from
`inbox/` and write JSON to `outbox/pending/` can sit on the other side.

## Setup

Requires Python 3. No third-party dependencies for the bridge itself
(QR rendering uses `qrcode` + Pillow if available, and falls back to
printing the QR payload otherwise).

1. `python3 bridge.py login` — saves `state/qrcode.png`. Scan it with
   WeChat. A bot chat session appears in your WeChat (a separate bot
   identity, not your own account).
2. `python3 bridge.py wait-login` — waits for the scan, writes
   `state/session.json` (bot token, bot id, owner user id).
3. Run `python3 bridge.py serve` as a supervised service (see
   `wechat-bridge.service.example` for a systemd user unit). It
   long-polls `getupdates`, writes owner messages to `inbox/`, and
   sends replies from `outbox/pending/`.
4. Your assistant watches `inbox/` (poll or filesystem hook) and writes
   replies to `outbox/pending/<message_id>.json`:

   ```json
   {"to_user_id": "...", "context_token": "...", "text": "...",
    "inbox_id": "<message_id>"}
   ```

Other commands: `python3 bridge.py status` (login state, never prints
the token), `python3 bridge.py send <to_user_id> <context_token> <text>`
(one-off send).

## Security

- Only the owner's WeChat ID (`ilink_user_id`, recorded at login) is
  answered. Anyone else messaging the bot is ignored and logged.
- `state/session.json` holds the bot token. It is gitignored; never
  commit it, never paste it into chat, never print it.
- `state/`, `inbox/` and `outbox/` contain your session and messages
  and are all gitignored. Only code and docs belong in git.

## Known limitations

- Text messages only; no images or other media.
- Bot messages render links as plain text (not clickable) — keep
  replies short and link-free where possible.
- Tencent may throttle or terminate the service; `serve` backs off and
  resumes. `errcode=-14` (session timeout) pauses for 1 hour.
- In the author's deployment the `serve` loop has been observed to
  exit silently at times (no traceback; the process is killed
  externally, likely by the host runtime reaping background
  processes). `serve` now logs SIGTERM/SIGINT and writes a heartbeat
  to `state/heartbeat` every loop so a supervisor can tell "alive but
  quiet" from dead. Run it under a supervisor that restarts it
  (systemd `Restart=always`, see the example unit, or a periodic
  watchdog); no messages are lost across restarts because the queue
  and cursor are on disk.

## License

MIT. See [LICENSE](LICENSE).
