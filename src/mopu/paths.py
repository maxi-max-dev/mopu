"""Share existing private state across both command names; never silently fork it."""
from pathlib import Path
import os

def default_state(home=None):
    if home is None and os.environ.get('MOPU_STATE'):
        return Path(os.environ['MOPU_STATE'])
    root = Path(home) if home is not None else Path.home()
    legacy = root / '.local/share/phone-harness'
    current = root / '.local/share/mopu'
    # Existing legacy data takes precedence even when a new directory was created.
    # Explicit --state always overrides this resolver.
    return legacy if legacy.exists() else current
