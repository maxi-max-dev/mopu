"""Executable repository and architecture lints replacing prose documentation rules."""
import ast
import json
import re
import subprocess
from pathlib import Path

from . import __version__
from . import mcp as mcp_mod
import phone_harness
import phone_harness.mcp as legacy_mcp

SUBPROCESS_ALLOWLIST = frozenset({
    'activity.py',
    'desktop.py',
    'device.py',
    'doctor.py',
    'input_activity.py',
    'launcher.py',
    'lints.py',
    'multiscreen_agent.py',
    'multiscreen_backend.py',
    'multiscreen_console.py',
    'runtime.py',
    'setup.py',
    'transfers.py',
})

FORBIDDEN_EXEC_ATTRS = frozenset({'create_subprocess_shell', 'system', 'popen'})
COORDINATE_KEYS = frozenset({'x', 'y', 'end_x', 'end_y', 'bounds', 'coordinates'})
PRIVATE_PATTERNS = (
    ('private_user_state_path', re.compile(r'/Users/[A-Za-z0-9._-]+/\.local/share/(?:mopu|phone-harness)\b')),
    ('private_key_block', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
    ('live_phone_token', re.compile(r'X-Phone-Token["\']?\s*[:=]\s*["\'][0-9a-f]{24,}["\']', re.I)),
)


def repo_root() -> Path:
    cwd = Path.cwd()
    if (cwd / 'pyproject.toml').is_file() and (cwd / 'src/mopu').is_dir():
        return cwd
    return Path(__file__).resolve().parents[2]


def check_ast_boundaries(src_dir: Path) -> list[str]:
    """Enforce broker/recipe ADB isolation, shell=False, and loopback-only binding."""
    errors: list[str] = []
    for py in sorted(src_dir.glob('*.py')):
        source = py.read_text(encoding='utf-8')
        tree = ast.parse(source, filename=str(py))
        uses_subprocess = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == 'subprocess' or alias.name.startswith('subprocess.') for alias in node.names):
                    uses_subprocess = True
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith('subprocess'):
                uses_subprocess = True
            elif isinstance(node, ast.Attribute):
                if node.attr in FORBIDDEN_EXEC_ATTRS:
                    errors.append(f'{py.name}:{node.lineno}: forbidden shell execution primitive {node.attr}')
                if node.attr == 'create_subprocess_exec':
                    uses_subprocess = True
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == 'shell' and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                        errors.append(f'{py.name}:{node.lineno}: shell=True is forbidden')
                    if kw.arg == 'host' and isinstance(kw.value, ast.Constant) and kw.value.value in ('0.0.0.0', '::', ''):
                        errors.append(f'{py.name}:{node.lineno}: non-loopback bind host={kw.value.value!r} is forbidden')
        if uses_subprocess and py.name not in SUBPROCESS_ALLOWLIST:
            errors.append(f'{py.name}: subprocess execution forbidden outside transport allowlist')
    return errors


def check_no_duplicate_top_level_defs(root: Path) -> list[str]:
    """Catch recurring agent failure mode: shadowed duplicate top-level def/class definitions."""
    errors: list[str] = []
    targets = sorted((root / 'src/mopu').glob('*.py')) + sorted((root / 'tests').glob('test_*.py'))
    for py in targets:
        tree = ast.parse(py.read_text(encoding='utf-8'), filename=str(py))
        seen: dict[str, int] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in seen:
                    errors.append(
                        f'{py.relative_to(root)}:{node.lineno}: duplicate top-level {type(node).__name__} '
                        f'{node.name!r} shadows line {seen[node.name]}'
                    )
                else:
                    seen[node.name] = node.lineno
    return errors


def check_schema_and_version_parity(root: Path) -> list[str]:
    """Enforce single-source MCP schemas, OpenClaw adapter parity, and strict inputSchema."""
    errors: list[str] = []
    if phone_harness.__version__ != __version__:
        errors.append(f'phone_harness.__version__ ({phone_harness.__version__}) != mopu.__version__ ({__version__})')
    if legacy_mcp.TOOLS != mcp_mod.TOOLS:
        errors.append('phone_harness.mcp.TOOLS drifted from mopu.mcp.TOOLS')

    tools_json_path = root / 'integrations/openclaw/tools.json'
    openclaw_tools = json.loads(tools_json_path.read_text(encoding='utf-8'))
    if mcp_mod.TOOLS != openclaw_tools:
        errors.append('integrations/openclaw/tools.json drifted from src/mopu/mcp.py:TOOLS')

    tool_names = {t['name'] for t in mcp_mod.TOOLS}
    for tool in mcp_mod.TOOLS:
        schema = tool.get('inputSchema') or {}
        if schema.get('type') != 'object' or schema.get('additionalProperties') is not False:
            errors.append(f"MCP tool {tool.get('name')} must enforce object schema with additionalProperties=False")

    plugin = json.loads((root / 'integrations/openclaw/openclaw.plugin.json').read_text(encoding='utf-8'))
    if plugin.get('id') != 'phone-harness':
        errors.append(f"OpenClaw plugin id must remain 'phone-harness' for compatibility, got {plugin.get('id')!r}")
    for contract_tool in plugin.get('contracts', {}).get('tools', []):
        if contract_tool not in tool_names:
            errors.append(f'openclaw.plugin.json references unknown tool {contract_tool!r}')
    return errors


def check_recipes_and_presets(src_dir: Path) -> list[str]:
    """Enforce declarative selector-only recipes (no coordinates, single submit, unverified baseline)."""
    errors: list[str] = []
    for platform in ('xhs', 'douyin'):
        recipe_files = sorted((src_dir / 'recipes' / platform).glob('*.json'))
        if not recipe_files:
            errors.append(f'missing baseline recipe for {platform}')
        for rf in recipe_files:
            data = json.loads(rf.read_text(encoding='utf-8'))
            if data.get('platform') != platform:
                errors.append(f'{rf.name}: platform={data.get("platform")!r} != {platform!r}')
            if rf.name == 'device-a-1202.json' and (data.get('app_version') is not None or data.get('verified') is not False):
                errors.append(f'{rf.name}: historical baseline recipe must keep app_version=null and verified=false')
            steps = data.get('steps') or []
            keys = [s.get('key') for s in steps]
            submits = [s for s in steps if s.get('kind') == 'submit']
            if len(submits) != 1:
                errors.append(f'{rf.name}: expected exactly 1 submit step, got {len(submits)}')
            if not keys or keys[0] != 'profile':
                errors.append(f'{rf.name}: first step must verify account profile, got {keys[:1]}')
            if 'preview_check' not in keys or 'publish' not in keys or keys.index('preview_check') >= keys.index('publish'):
                errors.append(f'{rf.name}: preview_check must precede publish')
            if 'work_check' not in keys or keys.index('publish') >= keys.index('work_check'):
                errors.append(f'{rf.name}: work_check must follow publish')
            for step in steps:
                bad_keys = COORDINATE_KEYS.intersection(step)
                if bad_keys:
                    errors.append(f'{rf.name}:{step.get("key")}: coordinate fallback keys forbidden: {sorted(bad_keys)}')

    for pf in sorted((src_dir / 'presets').glob('*.json')):
        preset = json.loads(pf.read_text(encoding='utf-8'))
        if preset.get('display') != 0 or not preset.get('steps'):
            errors.append(f'{pf.name}: main-display preset must target display 0 with non-empty steps')
        for step in preset.get('steps', []):
            if step.get('action') not in ('tap', 'input', 'back'):
                errors.append(f'{pf.name}: navigation script allows only tap/input/back, got {step.get("action")!r}')
    return errors


def check_ui_and_js_invariants(root: Path) -> list[str]:
    """Enforce web UI CSS/JS invariants and syntax checks across all web and adapter JS files."""
    errors: list[str] = []
    css = (root / 'src/mopu/web/style.css').read_text(encoding='utf-8')
    if 'color-scheme:light' not in css:
        errors.append('style.css must lock color-scheme:light')
    if not re.search(r'\.app-header\s*\{[^}]*height:44px', css):
        errors.append('style.css must preserve 44px .app-header')
    if ':focus-visible' not in css:
        errors.append('style.css must preserve :focus-visible keyboard outlines')

    actions_js = (root / 'src/mopu/web/actions.js').read_text(encoding='utf-8')
    if 'prefers-reduced-motion: reduce' not in actions_js:
        errors.append('actions.js must honor prefers-reduced-motion')
    if 'human?450:900' not in actions_js or 't+120' not in actions_js:
        errors.append('actions.js must retain 450ms/900ms/120ms gesture fade bounds')

    app_js = (root / 'src/mopu/web/app.js').read_text(encoding='utf-8')
    if '.inert=' not in app_js and 'inert' not in app_js:
        errors.append('app.js must mark covered controls inert when narrow drawer overlays stage')

    js_files = sorted((root / 'src/mopu/web').glob('*.js')) + sorted((root / 'integrations/openclaw').glob('*.js'))
    for jf in js_files:
        proc = subprocess.run(['node', '--check', str(jf)], capture_output=True, text=True)
        if proc.returncode != 0:
            errors.append(f'node --check failed for {jf.relative_to(root)}: {proc.stderr.strip()}')
    return errors


def check_privacy_and_doc_links(root: Path) -> list[str]:
    """Ensure no private state, keys, live tokens, or broken relative markdown links are committed."""
    errors: list[str] = []
    if (root / 'config.json').exists():
        errors.append('private config.json must never exist in repository root')
    gitignore = (root / '.gitignore').read_text(encoding='utf-8')
    for required_ignore in ('config.json', 'endpoint.json', 'queue.json', '*.key', '*.pem'):
        if required_ignore not in gitignore:
            errors.append(f'.gitignore missing required private pattern {required_ignore!r}')

    example_cfg = json.loads((root / 'config.example.json').read_text(encoding='utf-8'))
    if example_cfg.get('serial') != 'YOUR_USB_DEVICE_SERIAL':
        errors.append('config.example.json must use placeholder serial YOUR_USB_DEVICE_SERIAL')

    for path in sorted(root.rglob('*')):
        if '.git' in path.parts or '__pycache__' in path.parts or path.suffix in ('.png', '.pyc', '.whl'):
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if rel.parts[:1] in (('build',), ('dist',)) or any(p.endswith('.egg-info') for p in rel.parts):
            continue
        try:
            text = path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            continue
        for label, pattern in PRIVATE_PATTERNS:
            if rel == Path('src/mopu/lints.py') or rel == Path('tests/test_repo_lints.py'):
                continue
            match = pattern.search(text)
            if match:
                errors.append(f'{rel}: matched forbidden {label} ({match.group(0)!r})')
        if path.suffix == '.md':
            for target in re.findall(r'\[[^\]]+\]\(([^)#\s]+)(?:#[^)]+)?\)', text):
                if target.startswith(('http://', 'https://', 'mailto:')):
                    continue
                resolved = (path.parent / target).resolve()
                if not resolved.exists():
                    errors.append(f'{rel}: broken relative link -> {target}')
    return errors


def run_all(root: Path | None = None) -> list[str]:
    base = root or repo_root()
    src = base / 'src/mopu'
    return (
        check_ast_boundaries(src)
        + check_no_duplicate_top_level_defs(base)
        + check_schema_and_version_parity(base)
        + check_recipes_and_presets(src)
        + check_ui_and_js_invariants(base)
        + check_privacy_and_doc_links(base)
    )


def main() -> int:
    failures = run_all()
    if failures:
        for item in failures:
            print(f'LINT FAIL: {item}')
        return 1
    print('OK: all repository architecture, schema, recipe, UI, and privacy lints passed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
