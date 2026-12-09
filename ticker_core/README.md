# Raspberry Pi ticker rewrite

`ticker_core` is the new Raspberry Pi application. It owns every operation between a backend response and the LED panels.

Legacy modules remain output oracles during parity work. The new entry point will not import them.

## Ownership

| Package | Responsibility |
| --- | --- |
| `protocol` | Parse backend responses and perform backend requests. |
| `runtime` | Choose visible content and control display timing. |
| `rendering` | Route typed scenes and compose exact `384x32` frames. |
| `features` | Render one display family without controller state. |
| `assets` | Plan and warm shared assets before mode filtering. |
| `platform` | Store device identity and run operating system commands. |
| `drivers` | Present complete frames to hardware, memory, or the emulator. |

## Performance history

`platform.performance.TickerPiLogger` writes bounded JSONL history to `<TICKER_DATA_DIR>/logs/ticker-performance.jsonl`.

The logger aggregates frame timing, render work, hardware presentation, FPS, brightness, modes, overlays, panel size, and system health.
It also aggregates WebSocket connections, reconnects, message counts, message bytes, sequence progress, and client decode time.

The logger samples process CPU, RSS, load, and Pi temperature in its writer thread. The frame loop performs memory aggregation only, then writes one window record every ten seconds.

The logger rotates five files at ten megabytes each. Stream counts appear inside each `window` record.
The file stays on the Pi. Copy it from `<TICKER_DATA_DIR>/logs/ticker-performance.jsonl` for review.
Read `window`, `poll`, `payload`, and `issue` records with any JSONL tool.

## Device install dependencies

The Pi updater watches `requirements.txt`. Keep this file Pi-compatible. Backend-only ASGI packages live in `requirements-backend.txt`. CI installs the backend file on the server.

## User modes

The application exposes seven modes: `sports`, `weather`, `music`, `flights`, `airports`, `stock`, and `clock`.

Golf and racing are sports content. A pinned sports item uses `sports_presentation: pinned` and its canonical content ID.

Tracked visitor flights use `flights`. Airport activity uses `airports`. Alerts compose over the active mode.

## Throwback style

The server sends `settings.display_style`. A live delay of exactly 15 seconds selects `throwback`.
The runtime adds `display_style: throwback` to each selected content item and to each frame decision.
The catalog selects a renderer for each display style and content family. A missing renderer is an error.

`features/throwback/` draws every family in the style of the original December 2025 controller.
Scrolling content uses 64 pixel cards with DejaVu Sans fonts and black gaps. Playoff and finals rules keep their colors.
Weather and clock keep the original 128 pixel layouts. Other static scenes use the same fonts and colors.
Score alerts and news slide in 32 steps of 0.04 seconds, as original page changes did.
Pairing, update, Wi-Fi setup, offline, and connection-loss screens keep the modern style.

## Asset cache

Every parsed payload enters the asset coordinator before the scheduler filters its mode.

The short-term content cache stores the last valid display payload. It keeps the ticker useful during a brief backend outage.

The first failed poll adds a connection-lost icon over cached content. Cache expiry replaces content with the offline screen.

The long-term asset cache stores logos, album art, airline marks, and racing cars across restarts.

A bounded decoded-image working set accelerates rendering inside the asset service. It is not the short-term content cache.

All renderers use the same memory-only asset view. Render methods never start downloads or read disk.

## Runtime priorities

The controller resolves one display action for each frame.

Hardware profiles declare the logical frame geometry and supported modes. The full Pi profile uses `384x32`. Custom Pi deployments can set `TICKER_DISPLAY_WIDTH`, `TICKER_DISPLAY_HEIGHT`, `TICKER_DISPLAY_FIT_MODE`, and `TICKER_PANEL_COUNT`.

1. Show an update screen during an active update.
2. Show the pairing code before ordinary content.
3. Keep sleeping panels dark.
4. Show the offline screen after the contact deadline.
5. Show fresh score alerts before scheduled content.
6. Apply fresh news banners over scheduled content.
7. Show static scenes or the scrolling strip.
8. Show the empty screen when no content exists.

## Completion contract

- The Pi uses `GET /api/v2/tickers/<ticker_id>/data` for boot state and `WS /api/v2/tickers/<ticker_id>/stream` for display updates.
- The Pi keeps `PATCH /api/v2/tickers/<ticker_id>` and `POST /api/v2/tickers/<ticker_id>/heartbeat` for settings and telemetry.
- The controller acknowledges reboot commands with `POST /api/v2/tickers/<ticker_id>/commands/reboot/ack` before it restarts.
- The app keeps mode, brightness, speed, inversion, pairing, sleep, reboot, and update behavior.
- Every renderer returns the same panel pixels for equivalent deterministic inputs.
- Animation receives explicit time values and never reads hidden controller clocks.
- Network and hardware operations stay outside renderers.
- Constructors never start threads or perform network requests.
- The executable can use RGB matrix hardware, an emulator, or an in-memory sink.
- Debug tools can render any scene without starting the full controller.
