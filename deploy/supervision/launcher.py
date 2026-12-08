"""Offline build and launcher composition for the supervision runtime."""

import os
from pathlib import Path
import subprocess
import sys
import time

from remote_provider import ProviderError as ControlError, environment
from .build import prepare_build
from .history import configure as configure_history

from . import runtime_paths
from .config import validate
from .control import control_request, controller_status
from .system_api import SYSTEM_VERSION


def start(project, config_file, no_dashboard=False, no_desktop=False, report=None):
    emit = report or print
    config_file = config_file.resolve(strict=True)
    config = runtime_paths.load_runtime_config(config_file)
    validate(config)
    data_project = runtime_paths.data_project_root(config, config_file)
    code = runtime_paths.code_root()
    profile = Path(config['profile'])
    directory = profile / 'control'
    directory.mkdir(mode=0o700, exist_ok=True)
    status = controller_status(directory / 'supervisor.sock', version=SYSTEM_VERSION)
    if status:
        emit('Supervisor already running. Reusing its settings and live services.')
        if not no_dashboard:
            if (not runtime_paths.frozen() and status.get('dashboard_enabled') is False
                    and 'dashboard' in config['components']):
                prepare_build(code, report=report)
            # Make a repeated startup useful after an earlier --no-dashboard or a
            # stopped dashboard, without stopping anything that is already live.
            # Frontends stay manual-only and are never launched here.
            components = ('dashboard',) + (() if no_desktop else ('opencode',))
            for component in components:
                control_request(directory / 'supervisor.sock', 'POST', '/action',
                                {'component': component, 'action': 'start'})
    else:
        # The gateway is stopped here, so migrating per-host history into the
        # shared host-labelled file cannot race a live writer.
        config = configure_history(data_project, config_file, config, report=emit)
        validate(config)
        # No network recovery precedes these offline builds or dashboard startup.
        # A frozen bundle ships its engine and assets; never rebuild from source.
        if not runtime_paths.frozen():
            if no_dashboard:
                prepare_build(code, report=report, dashboard=False)
            elif report is None:
                prepare_build(code)
            else:
                prepare_build(code, report=report)
        emit('Starting persistent local supervisor')
        if runtime_paths.frozen():
            command = [sys.executable, '--internal-supervisor', '--config', str(config_file)]
        else:
            command = [sys.executable, '-B', str(code / 'deploy/supervisor.py'),
                       '--config', str(config_file)]
        if no_dashboard:
            command.append('--no-dashboard')
        if no_desktop:
            command.append('--no-desktop')
        pass_env = config.get('remote', {}).get('pass_env', ())
        fd = os.open(directory / 'supervisor.log', os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'ab') as log:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True, cwd=data_project, env=environment(pass_env=pass_env))
        deadline = time.monotonic() + 40
        while not controller_status(directory / 'supervisor.sock'):
            if child.poll() is not None or time.monotonic() >= deadline:
                raise ControlError('supervisor_start_failed')
            time.sleep(0.1)
        emit('Supervisor started. Network recovery continues in the background.')
    dashboard = config['components'].get('dashboard', {})
    if not no_dashboard and dashboard.get('port'):
        emit(f'Dashboard: http://127.0.0.1:{dashboard["port"]}')
        if 'remote' not in config:
            emit(f'Set up your remote computer: http://127.0.0.1:{dashboard["port"]}/controls')
    elif no_dashboard and 'remote' not in config:
        emit('Remote setup required. Run ./deltarelay setup --help.')
    emit('Remote-host controls depend on provider capabilities. Automatic wake is off by default.')
    return config
