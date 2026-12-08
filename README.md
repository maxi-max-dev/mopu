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
