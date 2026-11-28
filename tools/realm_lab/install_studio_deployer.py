#!/usr/bin/env python3
"""Install the fixed-purpose host worker; never grant Docker access to the web."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
SERVICE = 'wow-character-deployer.service'


def quote(path):
    value = str(path)
    if any(char in value for char in '\n\r\0$'):
        raise ValueError('Unsupported checkout path')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def render_unit(root=ROOT, python=None):
    python = python or Path(sys.executable).resolve()
    # WorkingDirectory is one literal path, not a shell/argv word list.
    # Unlike ExecStart/ReadWritePaths, quotes become part of this setting.
    directory = str(root)
    quote(root)  # Apply the same control-character/specifier input guard.
    directory = directory.replace('%', '%%')
    return f'''[Unit]
Description=AI World Character Studio deployment worker
Requires=docker.service
After=docker.service network-online.target

[Service]
Type=simple
User=root
WorkingDirectory={directory}
ExecStart={quote(python)} -u {quote(root / 'tools/realm_lab/studio_deploy.py')} --serve
Restart=on-failure
RestartSec=5
TimeoutStopSec=60
UMask=0077
Environment=PYTHONDONTWRITEBYTECODE=1
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths={quote(root / 'runtime/lab/character-deploy')} {quote(root / 'runtime/lab/character-overrides')} {quote(root / 'runtime/lab/deploy.lock')}

[Install]
WantedBy=multi-user.target
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--print-unit', action='store_true')
    parser.add_argument('--no-start', action='store_true')
    args = parser.parse_args()
    unit = render_unit()
    if args.print_unit:
        print(unit, end='')
        return
    if not sys.platform.startswith('linux') or os.geteuid() != 0:
        raise SystemExit('Run the installer as root on the Linux realm host.')
    if not (ROOT / '.env').is_file() or not (ROOT / 'compose.yml').is_file():
        raise SystemExit('The canonical realm checkout and private .env are required.')
    for folder, mode in (('character-deploy/requests', 0o700), ('character-deploy/status', 0o755),
                         ('character-deploy/jobs', 0o700), ('character-overrides', 0o755)):
        path = ROOT / 'runtime/lab' / folder
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise SystemExit('Linked deployment storage refused.')
        path.mkdir(parents=True, exist_ok=True, mode=mode)
        path.chmod(mode)
    lock = ROOT / 'runtime/lab/deploy.lock'
    if lock.is_symlink():
        raise SystemExit('Linked deployment lock refused.')
    lock.touch(exist_ok=True)
    destination = Path('/etc/systemd/system') / SERVICE
    temporary = destination.with_suffix('.service.new')
    temporary.write_text(unit, encoding='utf-8')
    temporary.chmod(0o644)
    os.replace(temporary, destination)
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', SERVICE], check=True)
    if not args.no_start:
        subprocess.run(['systemctl', 'restart', SERVICE], check=True)
    print('Installed the character deployment worker. Enable CHARACTER_STUDIO_DEPLOY_ENABLED=1 in the private realm .env after native support is deployed.')


if __name__ == '__main__':
    main()
