"""Replace only the independent spectrometer serving the selected local port."""
from http.client import HTTPConnection, HTTPException
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time


MODULE = 'webcontrol.spectrometer_server'


def _run(*command):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('检查或停止旧光谱仪进程超时，请手动关闭后重试。') from exc


def _stop_unix(port):
    if shutil.which('lsof'):
        result = _run('lsof', '-nP', '-t', f'-iTCP:{port}', '-sTCP:LISTEN')
        pids = set(result.stdout.split())
    elif sys.platform.startswith('linux') and shutil.which('ss'):
        result = _run('ss', '-Hltpn', f'sport = :{port}')
        pids = set(re.findall(r'pid=(\d+)', result.stdout))
    else:
        raise RuntimeError('无法确认旧光谱仪 PID；请安装 lsof，或手动退出旧服务。')
    if result.returncode or len(pids) != 1:
        raise RuntimeError('无法确认唯一的旧光谱仪进程；请手动退出旧服务。')
    pid_text, = pids
    pid = int(pid_text)
    command = _run('ps', '-ww', '-p', pid_text, '-o', 'args=').stdout.strip()
    executable, _, flags = command.partition(' -')
    if (pid <= 1 or not re.fullmatch(r'python[0-9.]*', os.path.basename(executable))
            or flags.split()[:2] != ['m', MODULE]):
        raise RuntimeError('端口进程不是独立光谱仪服务，未停止任何进程。')
    try:
        os.kill(pid, signal.SIGINT)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        result = _run('ps', '-p', pid_text, '-o', 'stat=')
        if not result.stdout.strip() or result.stdout.lstrip().startswith('Z'):
            return
        time.sleep(0.1)
    raise RuntimeError('旧光谱仪未在限时内退出，请手动关闭后重试。')


def _stop_windows(port):
    # Check the actual listener and command line before stopping an older
    # console process, which does not expose a graceful shutdown command.
    script = rf"""
$ErrorActionPreference = 'Stop'
$listeners = @(Get-NetTCPConnection -State Listen -LocalPort {port} -LocalAddress '127.0.0.1')
if ($listeners.Count -ne 1) {{ exit 1 }}
$owner = $listeners[0].OwningProcess
$info = Get-CimInstance Win32_Process -Filter "ProcessId=$owner"
if ($info.CommandLine -notmatch '\s-m\s+{re.escape(MODULE)}(\s|$)') {{ exit 1 }}
$process = Get-Process -Id $owner
Stop-Process -InputObject $process -ErrorAction Stop
Wait-Process -InputObject $process -Timeout 8 -ErrorAction Stop
"""
    if _run('powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script).returncode:
        raise RuntimeError('无法确认或停止旧光谱仪进程，请手动关闭后重试。')


def stop_previous(port):
    if not 1024 <= port <= 65535:
        raise ValueError('端口必须在 1024–65535。')
    connection = HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        connection.connect()
    except ConnectionRefusedError:
        connection.close()
        return
    try:
        connection.request('GET', '/api/health')
        response = connection.getresponse()
        current = json.loads(response.read(4096)) if response.status == 200 else None
    except (OSError, HTTPException, ValueError):
        current = None
    finally:
        connection.close()
    if not isinstance(current, dict) or (current.get('app'), current.get('service')) != (
            'enzyflow-control', 'spectrometer'):
        raise RuntimeError(f'端口 {port} 被其他服务占用，未停止任何进程。')
    if sys.platform == 'win32':
        _stop_windows(port)
    else:
        _stop_unix(port)
