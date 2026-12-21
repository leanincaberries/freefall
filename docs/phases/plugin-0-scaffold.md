# P0: `plugin-0-scaffold`

Plan written before coding, per CLAUDE.md. Full direction: Freefall becomes a Hermes plugin covering
Guide mode on macOS and supervised small-model work.

## Scope

1. `hermes_plugins/freefall_guide/`: a Hermes plugin (`plugin.yaml` + `register(ctx)`), standard
   library only, registering four draw-only tools in toolset `freefall_guide`:
   `guide_point_at(x, y, label)`, `guide_highlight_box(x1, y1, x2, y2, label)`, `guide_clear()`,
   `guide_status()`. Coordinates are screen fractions (0 to 1).
2. `freefall guide`: a helper process that shows the existing click-through `Overlay` and listens on
   `~/.freefall/guide.sock` (0600, in a 0700 directory) for one-JSON-line requests.
3. `freefall/guide/protocol.py`: validates every request (protocol version, op allow-list, finite
   fractions in range, box corner order, labels stripped of control characters and capped).
   The op list is `point`, `box`, `clear`, `status`; there is no input operation.
4. CLAUDE.md rewritten for the plugin direction.

Not in P0: accessibility-name targets, `show_steps`, `wait_for_user` (P1); the supervisor (P2).

## Why a socket and a separate helper

Hermes runs plugins in its own Python, which has neither Qt nor Freefall. The helper runs in
Freefall's environment and owns the overlay window; the plugin only forwards. Handlers never raise:
without the helper they return `{"ok": false, "error": "...start it with `freefall guide`"}`.

## Tests

`tests/test_guide_plugin.py` (22 tests): registration matches `plugin.yaml`; the plugin imports only the
standard library; no click/type/move op exists; tools report a missing or dead helper; a full round
trip through a real socket; invalid input (range, NaN, bool, string, bad box, version) is refused and
nothing is drawn; label cleaning; mark cap; non-JSON and oversize requests; socket permissions;
stale-socket replacement; refusal to overwrite a regular file or start twice; the CLI command.

## Real run on the Mac (2026-12-20, Hermes 1.0.8)

- `hermes plugins validate` passed, including its security scan and isolated registration check.
- Copied to `~/.hermes/plugins/`, `hermes plugins enable freefall-guide`: listed as 0.1.0, enabled;
  tools load from the next session.
- With `freefall guide` running, a new Hermes chat called `guide_point_at` for the Apple menu: a pointer
  and label appeared at the top-left Apple icon, nothing was clicked, Ctrl+C removed the overlay.
- Hermes had no screenshot (the bundled CuaDriver lacked Screen Recording), so it pointed from the
  standard macOS layout. P1 must not let a pointer rest on a guess: point only from a fresh screenshot
  or an accessibility target, and say so when neither is available.
- When computer use was blocked, Hermes tried a screenshot through its terminal tool instead. P1's
  Guide skill should tell Hermes to use only the computer-use screenshot and the guide tools, and to
  stop and ask for permissions rather than work around them.
