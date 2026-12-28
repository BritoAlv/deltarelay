#!/usr/bin/env python3
"""Single executable entry point for the DeltaRelay release bundle.

Developer checkout use:

    python3 -B deploy/bundle.py --help

Hidden internal modes keep the supervisor and providers reachable from the
same frozen binary without exposing extra public commands.
"""

import importlib.util
import os
from pathlib import Path
import sys


def import_root():
    """Return the directory that holds the deploy modules in this context."""
    return Path(__file__).resolve().parent


def openchamber(args):
    os.environ['DELTARELAY_OPENCHAMBER_PYTHON'] = sys.executable
    if getattr(sys, 'frozen', False):
        script = Path(getattr(sys, '_MEIPASS', import_root())) / 'openchamber/start-openchamber.sh'
    else:
        script = import_root() / 'openchamber/start-openchamber.sh'
    if not script.is_file():
        print('OpenChamber launcher script is missing from this installation.', file=sys.stderr)
        return 1
    os.execvp('bash', ['bash', str(script), *args])


def openchamber_register(args):
    script = Path(getattr(sys, '_MEIPASS', import_root())) / 'openchamber/register_bridge.py'
    if not script.is_file():
        print('OpenChamber bridge registration helper is missing from this installation.', file=sys.stderr)
        return 1
    spec = importlib.util.spec_from_file_location('deltarelay_openchamber_bridge', script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot load OpenChamber bridge registration helper: {script}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.main(args)


def main(argv=None):
    root = str(import_root())
    if root not in sys.path:
        sys.path.insert(0, root)
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == '--internal-supervisor':
        from supervision.control import main as supervisor_main
        return supervisor_main(args[1:])
    if args and args[0] == '--internal-provider-ssh':
        from providers.common import main as provider_main
        from providers.ssh import SSHProvider
        return provider_main(SSHProvider)
    if args and args[0] == '--internal-openchamber':
        return openchamber(args[1:])
    if args and args[0] == '--internal-openchamber-register':
        return openchamber_register(args[1:])
    from cli import main as cli_main
    return cli_main(args)


if __name__ == '__main__':
    sys.exit(main())
