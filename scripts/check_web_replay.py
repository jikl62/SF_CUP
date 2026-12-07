#!/usr/bin/env python3
"""通过 Firefox WebDriver 核验回放交互，需安装 Firefox 与 geckodriver。"""

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
FIELD = 'element-6066-11e4-a52e-4f735466cecf'


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def request(url, method='GET', body=None):
    payload = None if body is None else json.dumps(body).encode()
    req = Request(url, data=payload, method=method, headers={'Content-Type': 'application/json'})
    try:
        with urlopen(req, timeout=15) as response:
            return json.load(response)['value']
    except HTTPError as exc:
        raise RuntimeError(exc.read().decode(errors='replace')) from exc


def wait_until(predicate, description):
    end = monotonic() + 12
    while monotonic() < end:
        if predicate():
            return
        sleep(0.1)
    raise AssertionError(description)


class Browser:
    def __init__(self, driver):
        result = request(driver + '/session', 'POST', {'capabilities': {'alwaysMatch': {
            'browserName': 'firefox', 'moz:firefoxOptions': {'args': ['-headless']},
        }}})
        self.session = driver + '/session/' + result['sessionId']

    def visit(self, url):
        request(self.session + '/url', 'POST', {'url': url})

    def script(self, code, *args):
        return request(self.session + '/execute/sync', 'POST', {
            'script': 'const el = id => document.getElementById(id); ' + code, 'args': args,
        })

    def upload(self, path):
        wait_until(lambda: self.script('return Boolean(el("file"))'), '回放文件控件未出现')
        element = request(self.session + '/element', 'POST', {'using': 'css selector', 'value': '#file'})[FIELD]
        name = str(path)
        request(self.session + f'/element/{element}/value', 'POST', {'text': name, 'value': list(name)})

    def close(self):
        request(self.session, 'DELETE')


def check_replay(browser, home, large_replay):
    browser.visit(home)
    wait_until(lambda: browser.script('return el("scenario-name")?.textContent.includes("合成实验")'),
               '合成回放未完成加载')
    browser.script('el("load-comparison").click();')
    wait_until(lambda: browser.script('return el("comparison-body").children.length > 1'), '未加载批量结果')
    assert browser.script('return !el("fleet-graph").hidden')
    assert browser.script('return !el("reservations").disabled')
    browser.script('el("vehicle").value="V001"; el("vehicle").dispatchEvent(new Event("change"));')
    assert '个动作至' in browser.script('return el("vehicle-detail").textContent')
    browser.script('el("speed").value=30; el("play").click();')
    wait_until(lambda: browser.script('return Number(el("timeline").value) >= 3'), '倍速播放未推进')
    browser.script('el("play").click();')

    browser.visit((ROOT / 'index.html').as_uri())
    browser.upload(large_replay)
    wait_until(lambda: browser.script('return el("map-size").textContent.includes("350 台车")'),
               '本地大地图轨迹未加载')
    assert browser.script('return el("vehicle").options.length') == 351
    browser.script('el("next").click();')
    assert browser.script('return el("time").value') == '1 / 10 秒'
    browser.script('el("vehicle").value="V001"; el("vehicle").dispatchEvent(new Event("change"));'
                   'el("locate-vehicle").click();')
    assert browser.script('return el("vehicle-detail").textContent.includes("初始位置")')
    assert browser.script('return parseFloat(el("map-zoom").value) >= 3')
    print('PASS 合成场景、预约、批量对照、播放和本地紧凑轨迹')


def main():
    driver = shutil.which('geckodriver')
    if driver is None or shutil.which('firefox') is None:
        raise SystemExit('浏览器检查需要安装 Firefox 和 geckodriver')
    # Snap 安装的 Firefox 使用独立 /tmp，放在用户目录可测试真实本地文件导入。
    with TemporaryDirectory(prefix='agv-web-replay-', dir=Path.home()) as tmp:
        # 用真实 Python 仿真生成短小的大尺寸回放，文件仅在测试期间存在。
        subprocess.run([sys.executable, str(ROOT / 'src/batch_experiment.py'), 'run', '--algorithm', 'whca',
                        '--width', '240', '--height', '144', '--fleet', '350', '--tasks', '1', '--duration', '10',
                        '--compact-replay', '--output', tmp], check=True, stdout=subprocess.DEVNULL)
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            driver_port = reserved.getsockname()[1]
        driver_url = f'http://127.0.0.1:{driver_port}'
        web = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=ROOT))
        thread = Thread(target=web.serve_forever, daemon=True)
        thread.start()
        process = subprocess.Popen([driver, '--port', str(driver_port)], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            def ready():
                try:
                    return request(driver_url + '/status')['ready']
                except URLError:
                    return False

            wait_until(ready, 'geckodriver 未启动')
            browser = Browser(driver_url)
            try:
                check_replay(browser, f'http://127.0.0.1:{web.server_port}/', Path(tmp) / 'replay.json')
            finally:
                browser.close()
        finally:
            web.shutdown()
            web.server_close()
            process.terminate()
            process.wait(timeout=10)


if __name__ == '__main__':
    main()
