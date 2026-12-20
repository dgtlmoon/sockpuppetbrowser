#!/usr/bin/env python3
"""A client that merely disconnects still gets Chrome's graceful Browser.close.

The old teardown path sent SIGHUP directly. That usually flushes storage, but a very short
connection can disconnect before Chromium's cookie backend has committed the write; SIGHUP then
exits before the cookie reaches the profile DB. CDP `Browser.close` is the path a polite client
uses, and the profile-persistence test shows it deterministically flushes.

These tests replace the CDP client, so no browser or network is needed.

    python3 test/test_browser_close.py
"""

import asyncio
import json
import os
import signal
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'backend'))

import chrome  # noqa: E402

FAILURES = []


def check(condition, description, detail=''):
    print(f"{'ok  ' if condition else 'FAIL'} {description}" + (f" - {detail}" if detail and not condition else ''))
    if not condition:
        FAILURES.append(description)


class FakeBrowserProc:
    def __init__(self):
        self.pid = 4321
        self.returncode = None
        self.signals = []
        self.name_value = 'chromium'

    def name(self):
        return self.name_value

    def send_signal(self, sig):
        self.signals.append(sig)


class FakeWebSocket:
    def __init__(self, module):
        self.module = module

    async def __aenter__(self):
        self.module.connected.append(self)
        return self

    async def send(self, message):
        self.module.sent.append(json.loads(message))
        if self.module.exit_on_close:
            self.module.proc.returncode = 0

    async def recv(self):
        await asyncio.sleep(0)
        return json.dumps({'id': 1, 'result': {}})

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeWebSockets:
    """Just enough of the websockets module for chrome._browser_close()."""

    def __init__(self, exit_on_close=True, fail_connect=False):
        self.proc = None
        self.sent = []
        self.connected = []
        self.url = None
        self.kwargs = {}
        self.fail_connect = fail_connect
        self.exit_on_close = exit_on_close

    def connect(self, url, **kwargs):
        self.url = url
        self.kwargs = kwargs
        if self.fail_connect:
            raise OSError('CDP endpoint unavailable')
        return FakeWebSocket(self)


def make_instance(module, fail_connect=False):
    proc = FakeBrowserProc()
    module.proc = proc
    module.sent = []
    module.connected = []
    module.fail_connect = fail_connect
    inst = chrome.ChromeInstance(chrome_flags=[], conn_id='test')
    inst.proc = proc
    inst.devtools_url = 'ws://127.0.0.1:1/devtools/browser/test'
    inst._browser_process = lambda: proc
    return inst, module, proc


async def main():
    saved_ws = getattr(chrome, 'websockets', None)
    saved_grace = chrome.CHROME_SHUTDOWN_GRACE
    chrome.CHROME_SHUTDOWN_GRACE = 0.02
    try:
        module = FakeWebSockets()
        chrome.websockets = module
        inst, module, proc = make_instance(module)

        # Give the poll loop a chance to see the fake process exit after Browser.close.
        async def poll():
            while proc.returncode is None:
                await asyncio.sleep(0.005)

        asyncio.create_task(poll())
        await inst._graceful_stop()

        check([m.get('method') for m in module.sent] == ['Browser.close'],
              'abrupt disconnect asks Chrome for a graceful Browser.close', module.sent)
        check(module.url == 'ws://127.0.0.1:1/devtools/browser/test',
              'the CDP close uses the browser endpoint', module.url)
        check(proc.signals == [], 'no SIGHUP follows a successful Browser.close', proc.signals)
        check(proc.returncode == 0, 'the graceful close is awaited', proc.returncode)

        module = FakeWebSockets(fail_connect=True)
        chrome.websockets = module
        inst, module, proc = make_instance(module, fail_connect=True)
        await inst._graceful_stop()

        check(module.sent == [], 'a CDP failure sends no Browser.close', module.sent)
        check(proc.signals == [signal.SIGHUP],
              'a CDP failure falls back to SIGHUP', proc.signals)
    finally:
        if saved_ws is None:
            try:
                del chrome.websockets
            except AttributeError:
                pass
        else:
            chrome.websockets = saved_ws
        chrome.CHROME_SHUTDOWN_GRACE = saved_grace

    if FAILURES:
        print(f"\n{len(FAILURES)} check(s) failed")
        sys.exit(1)
    print("\nall good")


if __name__ == '__main__':
    asyncio.run(main())
