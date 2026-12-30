# TrueNAS-browser

A normal, headed Chromium for other NAS apps whose website needs a real browser or a login. The user
opens the screens at `/browser/` through [TrueNAS-Portal](https://github.com/b11015006/TrueNAS-Portal);
that page is the only way to see or use one.

## Rules

- **Each app has its own profile, named after the app.** A profile has its own login, Chromium and
  virtual screen. The first app that uses a name owns it: it sends a random key (`X-Profile-Key`) and
  any other key is refused. To hand a profile over, remove `owner` from `profiles/<name>.json` and restart.
- **Apps get answers, not the browser.** They name a page and the JSON fields they want from one of its
  replies. They can't click or run scripts. An app can ask for any reply of its own profile, so its
  owner is still trusted with that login.
- **No disguise.** When a site's bot check refuses Chromium the app gets `refused`. Nothing here tries
  to get around it.
- **A screen is just a remote screen.** This app doesn't know what the user does there. It closes on
  "Close" or after 15 minutes without mouse or keyboard input. Until then the app's captures answer `paused`.
- Chromium starts when an app needs it and closes after 15 idle minutes.
- "Remove" on the page deletes a profile and its logins. An app that is still installed gets a new one.

## API, for apps on the Docker network `browser`

`http://browser:8001`, JSON, header `X-Profile-Key` (32 characters or more).

| Call | |
|---|---|
| `POST /profiles/<name>` | `{url}`: the page the user's screen starts with |
| `GET /profiles/<name>` | `{running, opening, screen}` |
| `POST /profiles/<name>/capture` | opens `url` and returns the first GET reply that starts with `match` and has the parameters in `query` |

`capture` also takes `fields` (top-level JSON fields to return), `refused_header` and `refused_status`
(replies that mean "refused"; the page then gets 20 s to ask again) and `wait` (seconds, 40). It answers
`{"result": "ok", "status", "params", "json"}`, where `params` are the names of the parameters the page
sent, or `result` is `refused`, `timeout`, `paused` (the user has the screen open) or `error`.

An app joins with this in its compose file:

    services:
      app:
        networks: [default, browser]
    networks:
      browser:
        external: true

## Install on the NAS

1. Create the dataset `$JUPITER/apps/browser` with a folder `profiles`, owned by `apps` (568), mode 700.
   It holds logins: mount it nowhere else.
2. Render `compose.yaml` with `docker compose config` and add it as the custom app `browser`, before the
   apps that use it. Never publish port 8001 or the 9222+ control ports.
3. Redeploy the portal with its `/browser/` route.

## Test

    docker build -t truenas-browser:dev .
    bash tests/smoke.sh truenas-browser:dev
