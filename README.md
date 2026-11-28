# Cocktail Competition

Zero-dependency Python web app for hosting a home cocktail competition with mobile voting, a live 16:9 TV scoreboard (Chromecast / AirPlay friendly), configurable 1–5 scoring categories, category & overall winners, and per-cocktail tasting-note word clouds.

## Features

- **Mobile Voting (`/vote` or `/`):** Rate each cocktail 1–5 across your active categories plus a free-text tasting note. Uses a browser token so guests can vote without accounts and update their own ratings.
- **TV Display (`/tv`):**
  - **Tasting Mode:** Live-updating cocktail menu with photos, maker names, descriptions, vote counts, and a pinned **QR code** so guests can scan and vote.
  - **Reveal Mode:** Overall podium, individual category winners, and a word cloud per cocktail built from guests' tasting notes.
- **Host Admin (`/admin`):** PIN-protected controls to add/remove cocktails (with photo upload), add/rename/delete scoring categories (pre-seeded with *Inventiveness*, *Taste*, *Presentation*), open/close voting, and switch the TV between Tasting and Reveal modes.

## Quick Start

Requires Python 3.10+ (no external packages needed):

```bash
ADMIN_PIN=4321 python3 server.py
```

- Guest voting: `http://localhost:8080/vote`
- TV scoreboard: `http://localhost:8080/tv`
- Host admin: `http://localhost:8080/admin`

### Exposing with Cloudflare Tunnel (no auth)

```bash
cloudflared tunnel --url http://localhost:8080
```

Open the generated `https://*.trycloudflare.com/tv` URL in Chrome (to Cast to Chromecast) or Safari/Chrome on a Mac/iPad (to AirPlay to Apple TV). The QR code on `/tv` automatically encodes the tunnel URL.

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
