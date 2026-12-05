# LightClaw

LightClaw is a self-hosted assistant with an aiohttp back end, streaming web chat,
agent profiles, local SQLite memory, background workers, and recurring automations.

This is a **public source snapshot**, not the live deployment. It starts with a
mock model, an empty database, and a loopback-only single-user profile. The mock
backend makes the UI and basic workflows testable without an API key or charges.

## Run locally

Use Python 3.11+ with SQLite FTS5 support:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -c 'import os,secrets; fd=os.open(".webpass",os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600); os.write(fd,(secrets.token_urlsafe(24)+"\n").encode()); os.close(fd)'
python web.py
```

Open http://127.0.0.1:7730 and use the generated local password in `.webpass`.
Do not commit that password. To use a real model, configure your own provider in
the local UI. No account or model-provider credentials are included.

## What's in this snapshot

- Streaming chat, configurable agents and local notes/pins.
- Background workers, recurring web automations, and provider/model routing.
- Portable web UI and optional vector-memory support (`pip install fastembed`,
  then opt in with `LC_ENABLE_EMBEDDINGS=1`; the model may be downloaded).
- Smoke test for authentication, mock streaming, notes, and automations.

The production deployment, personal assistant policies, runtime database, imported
memories, private connectors, privileged integrations, bundled avatars and animation
assets, and Mac app are not distributed here. The public profile is for local
experimentation, not for exposing the app to the internet; it is not a security audit.

Run the smoke test with `python -m unittest discover -s tests -v`.

## Head-pat demo

With LightClaw running, open [the demo](http://127.0.0.1:7730/static/headpat/index.html).
Rub the dotted area back and forth without clicking. A pass or a mouse drag
does not count. The demo runs in the browser without a model, API key, or network
request for the gesture. The public demo uses its own SVG and does not include
the Mac app or any VRM models.

## License status

Public visibility does not grant a reuse or redistribution license. No repository-wide
open-source license is specified in this snapshot. Dependencies retain their
respective licenses.
