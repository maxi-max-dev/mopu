# Mopu

Local human/agent Android control console, MCP/CLI broker, and reviewed social-publishing runtime (macOS/Linux; Windows unsupported).

![Mopu light console — synthetic demonstration](docs/console-demo.png)

## Quickstart

Requirements: Python 3.11+, Node.js 22+, and `adb` (Android platform-tools). macOS native window also requires Apple Command Line Tools.

```sh
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/mopu setup --install-dependencies
.venv/bin/mopu doctor
.venv/bin/mopu install-app   # macOS native window (or `.venv/bin/mopu open` for browser)
```

Connect an assistant via stdio MCP (`mopu mcp --agent <unique-id> --name <display-name>`) or shell CLI (`mopu call --agent <unique-id> list`).

### Main-screen navigation

- Use `phone_look` for a fresh look at the idle main screen. It can wait up to six seconds for routine device work, wake the phone, and dismiss a confirmed non-secure lock screen. A secure lock stops the operation.
- From an explicit instruction in the current conversation, call `phone_scope_start` with `allowed_apps` (Android package names, first choice first), `allowed_actions` (include `look`; optionally add `tap`, `swipe`, `back`, `home`, or `search_input`), `endpoint`, `user_authorization` (the user's exact wording), and `authorization_source` (a unique reference to the actual message). Optionally set `arrival_text` to text unique to the destination and `duration_seconds` (20 minutes by default, up to two hours). The adapter supplies the grant ID, timestamp, and device-control generation.
- An idle secondary-screen mode switches back to the main screen. If the foreground app is outside the card, Mopu opens the first allowed app. If the arrival marker is already visible, use text specific to the destination before opening the card.
- After `phone_wait`, observe with `phone_call` and use `phone_step` for individual inputs. In authorized apps and action categories, input can include sends, comments, and verification codes. Payment controls and password fields are refused. A refusal explains what to do next without dispatching input. Five consecutive refusals close the card.
- End with `phone_scope_end` or `phone_finish`. Arrival, expiry, takeover, disconnection, or leaving the permitted app scope can end the card. Do not reuse an expired or revoked grant.

Navigation cards have no per-card call allowance. Their `max_deliveries: 0` means they do not use the legacy delivery workflow or grant Review Publisher approval. It does **not** prevent in-app sends through authorized navigation. Legacy whole tasks still use `phone_start`.

The public Android bridge uses package `dev.mopu.multiscreen`. These tools require an installed bridge and its enabled accessibility service. They do not install or upgrade the bridge. Bridge v10 supports native checked actions. With v8 or v9, Mopu rechecks the target and window before dispatch. If the legacy tree omits a control, a coordinate tap requires the card's own screenshot and the location must still match. The broker uses the configured bridge authority and package, with the public defaults from `config.example.json`.

## Development & Checks

```sh
python3 tools/preview.py                          # synthetic UI preview (no phone/ADB)
PYTHONPATH=src python3 -m mopu.lints              # architecture, schema, recipe, UI & privacy lints
PYTHONPATH=src python3 -m unittest discover -s tests
node --test tests/actions.test.cjs tests/connection.test.cjs tests/whole-review.test.cjs integrations/openclaw/bridge.test.mjs
```

Offline tests use fake devices and do not establish physical Android acceptance.

## Policies & Agent Rules

- Agent instructions: [AGENTS.md](AGENTS.md)
- Security & trust boundaries: [SECURITY.md](SECURITY.md)
- Third-party licenses: [THIRD_PARTY.md](THIRD_PARTY.md) · Repo license: [LICENSE](LICENSE)
