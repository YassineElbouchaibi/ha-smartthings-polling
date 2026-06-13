# SmartThings (Polling) — Home Assistant custom integration

A fork of the official Home Assistant **SmartThings** integration that **polls
the SmartThings REST API instead of using the SSE push subscription**, so it
works with a **self-created SmartThings OAuth app** and **without a Home
Assistant Cloud (Nabu Casa) subscription**.

## Why this exists

The official integration requires the **`sse`** OAuth scope to open a
Server-Sent-Events stream for real-time updates. `sse` is a **Samsung
partner-only scope** — Nabu Casa holds it, but a self-created developer OAuth
app **cannot obtain it** (the API rejects it as `"Invalid scope definition"`).
The HA config flow validates all scopes and aborts with `missing_scopes`, so
without Nabu Casa the official integration can't be set up.

This fork:

- **Removes `sse`** from the requested/validated scopes.
- **Removes** `create_subscription` / `subscribe` / `delete_subscription`.
- **Adds a REST poll loop** (`get_device_status` + `get_device_health` every
  `POLL_INTERVAL` seconds, default **30s**) that updates the in-place `Status`
  objects the entities hold and re-fires the **same** capability/availability
  listeners the entities register — so **none of the entity platforms change**.

It is otherwise identical to the upstream integration (same `smartthings`
domain, same config/OAuth flow, same entities).

## Trade-offs / caveats

- **Updates are polled, not instant** — expect up to ~`POLL_INTERVAL` seconds of
  latency, and more API calls than the push model.
- **Couples to `pysmartthings` internals.** The poll loop dispatches events by
  reaching the library's (name-mangled) listener registries, because the
  library exposes registration but not emission. The `pysmartthings` version is
  pinned in `manifest.json` (`4.0.1`); a different version could change those
  internals. Keep them aligned with your HA core's bundled version.
- **Overrides the core integration.** Because it uses the `smartthings` domain,
  Home Assistant loads this `custom_components/smartthings/` copy instead of the
  built-in one. Remove it to fall back to core.
- **Unofficial / unsupported.** Not affiliated with Home Assistant, Nabu Casa,
  or Samsung. The HA project's position is that SmartThings needs account
  linking (Nabu Casa); this is a community workaround.

## Setup

1. **Create your own SmartThings OAuth-In app** (SmartThings CLI:
   `smartthings apps:create`), with scopes
   `r:devices:* w:devices:* x:devices:* r:hubs:* r:locations:* w:locations:*
   x:locations:* r:scenes:* x:scenes:* r:rules:* w:rules:* r:installedapps
   w:installedapps` (**no `sse`**) and redirect URIs
   `https://my.home-assistant.io/redirect/oauth` and
   `https://<your-external-url>/auth/external/callback`. Note the client id/secret.
2. **Install this repo via HACS** as a custom repository (type: Integration),
   then restart Home Assistant.
3. In HA: **Settings → Devices & Services → ⋮ → Application Credentials**, add
   the SmartThings client id/secret.
4. **Add Integration → SmartThings**, choose your application-credentials
   implementation, authorize, pick your location.

> Tip: if OAuth bounces through `my.home-assistant.io` and fails, disabling the
> `my` integration makes HA use the direct `…/auth/external/callback` redirect.

## License

Derived from Home Assistant core (Apache-2.0). See upstream:
https://github.com/home-assistant/core/tree/dev/homeassistant/components/smartthings
