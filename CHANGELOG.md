# Changelog

## v0.1.0 — 2026-12-30

First public release.

- QR login (`login` / `wait-login`) via Tencent's official iLink /
  ClawBot Bot API; session stored in gitignored `state/session.json`.
- `serve` long-poll loop: owner-only DM filtering, group messages
  ignored, inbound text written to `inbox/<message_id>.json`, replies
  sent from `outbox/pending/*.json`, cursor persisted on disk so
  restarts lose no messages.
- Retry with backoff on dropped connections; `errcode=-14` session
  timeout pauses for 1 hour.
- Signal logging (SIGTERM/SIGINT) and a `state/heartbeat` file updated
  every loop, so supervisors can distinguish a quiet-but-alive process
  from a dead one.
- systemd user unit example with `Restart=always`.
- MIT license. No third-party dependencies for the bridge itself.
