"""Start the isolated all-in-one lab platform; never touches existing services."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


def health(url):
    try:
        with urlopen(url + 'api/health', timeout=0.6) as response:
            value = json.load(response)
        return value if value.get('app') == 'enzyflow-control' and value.get('service') == 'platform' else None
    except Exception:
        return None


def open_browser(url):
    opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
    try:
        subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        print('无法自动打开浏览器，请手动访问 ' + url, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description='打开 Enzyflow 实验一体化平台')
    parser.add_argument('--port', type=int, default=8770)
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('端口必须为 1024–65535')
    url = 'http://127.0.0.1:%d/' % args.port
    runtime = ROOT / 'webcontrol/runtime/platform'
    runtime.mkdir(parents=True, exist_ok=True)
    current = health(url)
    if current and current.get('demo') != args.demo:
        parser.exit(1, '该端口已运行另一模式的平台；请先停止，或使用 --port 指定其他端口。\n')
    if not current:
        command = [sys.executable, '-m', 'webcontrol.platform_server',
                   '--port', str(args.port), '--no-browser']
        if args.demo:
            command.append('--demo')
        with (runtime / ('server-%d.log' % args.port)).open('a') as log:
            process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError('平台启动失败，请查看 webcontrol/runtime/platform/server-%d.log' % args.port)
            current = health(url)
            if current:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError('平台未就绪，请查看启动日志。')
    print('Enzyflow 实验平台：' + url, flush=True)
    if not args.no_browser:
        open_browser(url)


if __name__ == '__main__':
    main()
