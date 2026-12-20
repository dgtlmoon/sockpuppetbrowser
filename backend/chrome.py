#!/usr/bin/env python3

"""Launch and teardown of a single Chrome instance for one proxied connection.

Chrome is started with --remote-debugging-port=0 and the resulting CDP websocket URL is read
straight off its stderr ("DevTools listening on ws://..."), which is both faster and more
reliable than polling /json/version on a port we guessed.

Everything here uses asyncio's native subprocess pipes.  The previous implementation read
Chrome's stdout/stderr via loop.run_in_executor(None, stream.readline), which parked two
default-executor threads per browser for the lifetime of the connection and exhausted the pool
(min(32, cpu_count+4) workers) well before MAX_CONCURRENT_CHROME_PROCESSES was reached.
"""

import asyncio
import glob
import json
import os
import re
import shutil
import signal
import socket
import sys
import tempfile
import time
from asyncio.subprocess import DEVNULL, PIPE
from collections import deque
from urllib.parse import parse_qs, urlparse

import psutil
import websockets
from loguru import logger

from strtobool import strtobool

# "DevTools listening on ws://127.0.0.1:36743/devtools/browser/9cc0662e-..."
DEVTOOLS_RE = re.compile(r'DevTools listening on (ws://\S+)')

# The display argument in an Xvfb command line, e.g. "Xvfb :100 -screen 0 1920x1080x24 ...".
XVFB_DISPLAY_RE = re.compile(r'^:(\d+)$')

# X11 hardcodes both of these, TMPDIR has no say in it.
X11_LOCK = '/tmp/.X{display}-lock'
X11_SOCKET = '/tmp/.X11-unix/X{display}'

CHROME_START_TIMEOUT = float(os.getenv('CHROME_START_TIMEOUT', 25))

# Everything below assumes the container, which is where this normally runs. Running the proxy
# straight on Windows works, but the POSIX-only parts of teardown are skipped there - see
# _graceful_stop() and sweep_orphan_x_displays().
WINDOWS = sys.platform == 'win32'

# Chrome's usual location. The container sets CHROME_BIN explicitly; these are the fallbacks
# for running the proxy directly on a host.
DEFAULT_CHROME_BIN = (r'C:\Program Files\Google\Chrome\Application\chrome.exe' if WINDOWS
                      else '/usr/bin/google-chrome')

# Where the per-connection scratch dirs go. In the docker image this is usually a tmpfs/ramdisk;
# off-container, whatever the platform calls its temp dir.
TEMP_ROOT = os.getenv('SOCKPUPPET_TEMP_ROOT', tempfile.gettempdir() if WINDOWS else '/tmp')

# Drop any --user-data-dir the client puts on the connection URL, so every connection gets the
# throwaway per-connection profile. For shared/multi-tenant pools: clients that hand out the same
# path to two connections at once make the second Chrome exit with code 21 (profile in use), and
# per-client paths are never cleaned up, so they pile up on the tmpfs. Enforced here, it no
# longer depends on every client being configured right.
IGNORE_USER_DATA_DIR = strtobool(os.getenv('IGNORE_USER_DATA_DIR', 'False'))

# --disable-remote-fonts stops pages downloading their @font-face web fonts - less bandwidth and
# faster page loads, but icon fonts (Font Awesome and friends) then render as tofu boxes in
# screenshots. Set false to let Chrome load web fonts.
# https://github.com/dgtlmoon/sockpuppetbrowser/issues/66
CHROME_DISABLE_REMOTE_FONTS = strtobool(os.getenv('CHROME_DISABLE_REMOTE_FONTS', 'True'))

# --disable-web-security switches off Chrome's cross-origin rules: page script may read responses
# from any host. It also stops Chrome sending the Origin header on cross-origin requests, and an
# API that checks Origin then refuses the page's own calls (seen as a 401 and an empty page).
# Set false to run Chrome with its normal cross-origin behaviour - that also drops a
# --disable-web-security the client puts on the connection URL, so it holds for every client.
CHROME_DISABLE_WEB_SECURITY = strtobool(os.getenv('CHROME_DISABLE_WEB_SECURITY', 'True'))

# Prefix of the one dir we create per browser. Both the profile and Chrome's own TMPDIR live
# inside it, so a single rmtree at teardown gets everything Chrome put in temp.
TEMP_DIR_PREFIX = 'chrome-puppeteer-proxy'

# Chrome's ProcessSingleton names its socket dir "<product>.XXXXXX" (base::ScopedTempDir +
# base::TempFileName); the product part depends on the build and the leading dot on the
# version. Only used by the orphan sweep - browsers we launch get a private TMPDIR instead.
SINGLETON_DIR_GLOBS = (
    'org.chromium.Chromium.*', '.org.chromium.Chromium.*',
    'com.google.Chrome.*', '.com.google.Chrome.*',
)

# Don't sweep anything younger than this: a browser needs a moment to create its socket, and a
# dir with no socket in it yet must not be mistaken for an orphan.
SWEEP_MIN_AGE = float(os.getenv('SOCKPUPPET_SWEEP_MIN_AGE', 300))

# The symlinks Chrome's ProcessSingleton keeps in a profile. It removes them on a clean exit;
# we SIGKILL when a graceful shutdown does not finish, so a reused profile inherits them.
SINGLETON_LINKS = ('SingletonSocket', 'SingletonCookie', 'SingletonLock')

# Lowest X display the sweep will touch. `xvfb-run -a` starts looking at :99, so anything below
# that belongs to someone else - a host X server shared into the container through the
# /tmp/.X11-unix bind mount in docker-compose.yml, for instance.
X_DISPLAY_FLOOR = int(os.getenv('SOCKPUPPET_X_DISPLAY_FLOOR', 99))

# Wrappers that must not be mistaken for the browser. Their command line looks exactly like
# Chrome's because they pass our flags straight through: alpine's /usr/bin/chromium-browser is
# a symlink to chromium-launcher.sh, and headful mode runs the lot under xvfb-run.
BROWSER_WRAPPERS = ('sh', 'bash', 'dash', 'ash', 'busybox', 'xvfb-run')

# How long to let Chrome shut itself down before SIGKILLing it. Chrome flushes its cookie
# store and Local Storage while exiting and takes about 0.2s to do it, so a client reusing a
# --user-data-dir keeps the session it just logged in with. Set to 0 to go straight to SIGKILL.
CHROME_SHUTDOWN_GRACE = float(os.getenv('CHROME_SHUTDOWN_GRACE', 3))

# How often to check whether Chrome has died. Only used for logging, so coarse is fine.
EXIT_POLL_INTERVAL = 0.25

# Chrome's stderr is noisy; keep the tail around so a startup failure can be reported usefully.
STARTUP_LOG_LINES = 50

# Lines Chrome always emits in a container and which never indicate a problem. Keeping them
# out of the kept tail matters: they are the FIRST thing Chrome prints, so otherwise they are
# what gets quoted back as "Last stderr" when something actually goes wrong.
BENIGN_STDERR = (
    "Failed to connect to the bus",
    "dbus_bus_get_private",
    "Floating point exception",   # from the GPU probe on headless hosts, harmless
    "vkCreateInstance",           # no Vulkan driver in the container
    "Failed to load libEGL",
    "Cloud management controller",  # CBCM not enabled, logged at ERROR on every startup
)


def _is_benign(line):
    return any(marker in line for marker in BENIGN_STDERR)


async def probe_chrome_version(timeout=10):
    """Ask the browser binary what it is, e.g. "Google Chrome 141.0.7390.65".

    Deliberately probed from the binary rather than read off the CHROME_VERSION build arg:
    that arg defaults to "current", which says nothing about what actually got installed, and
    it is stale the moment someone mounts a different browser over /usr/bin or runs the proxy
    off-container. Called once at startup - /stats must not fork a browser per request.

    Returns None rather than raising: not knowing the version is never a reason to refuse to
    start, and the caller reports it as "unknown".
    """
    chrome_location = os.getenv("CHROME_BIN", DEFAULT_CHROME_BIN)
    try:
        proc = await asyncio.create_subprocess_exec(
            chrome_location, '--version', stdout=PIPE, stderr=DEVNULL)
    except (OSError, ValueError) as e:
        logger.warning(f"Could not run '{chrome_location} --version': {e}")
        return None

    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(f"'{chrome_location} --version' did not answer within {timeout}s")
        try:
            proc.kill()
            await proc.wait()  # reap it, or it lingers as a zombie on our PID
        except (ProcessLookupError, OSError):
            pass
        return None

    version = stdout.decode('utf-8', errors='replace').strip()
    if proc.returncode != 0 or not version:
        logger.warning(f"'{chrome_location} --version' exited {proc.returncode} "
                       f"with output {version!r}")
        return None
    return version

XVFB_SCREEN_ARGS = (
    "-screen 0 1920x1080x24 -ac +extension GLX +extension RANDR +extension RENDER "
    "+extension DAMAGE +extension XINERAMA +extension MIT-SHM +extension XTEST "
    "+extension SYNC -dpi 96 -fbdir /var/tmp "
    "-fp /usr/share/fonts/X11/misc,/usr/share/fonts/X11/Type1"
)


def parse_query_args(query):
    """Split a connection query string into Chrome flags (--foo) and proxy options (bar).

    Returns (chrome_flags, options) where chrome_flags is a list of "--k=v" strings and
    options is a dict of the non-dashdash keys.
    """
    chrome_flags = []
    options = {}
    for k, v in parse_qs(urlparse(query).query).items():
        if k.startswith('--'):
            chrome_flags.append(f"{k}={v[0]}")
        else:
            options[k] = v[0]
    return chrome_flags, options


def build_chrome_args(chrome_flags, headful=False):
    """Build the Chrome command line. Returns (argv, owned_temp_dir)."""
    chrome_location = os.getenv("CHROME_BIN", DEFAULT_CHROME_BIN)

    # Needs chrome 121+ or so, Defaults taken from a live Puppeteer
    # https://github.com/GoogleChrome/chrome-launcher/blob/main/docs/chrome-flags-for-tools.md
    chrome_run = [
        chrome_location,
        "--allow-pre-commit-input",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-blink-features=AutomationControlled",
        "--disable-breakpad",
        "--disable-client-side-phishing-detection",
        "--disable-component-update",
        "--disable-dev-shm-usage",
        # UserAgentClientHint - Say no to https://www.chromium.org/updates/ua-ch/ and force sites to rely on HTTP_USER_AGENT
        "--disable-features=AutofillServerCommunication,Translate,AcceptCHFrame,MediaRouter,OptimizationHints,Prerender2,UserAgentClientHint",
        "--disable-gpu",
        "--disable-hang-monitor",
        "--disable-ipc-flooding-protection",
        "--disable-popup-blocking",
        "--disable-prompt-on-repost",
        "--disable-remote-fonts",  # unless CHROME_DISABLE_REMOTE_FONTS=false, see below
        "--disable-renderer-backgrounding",
        "--disable-search-engine-choice-screen",
        "--disable-sync",
        "--disable-web-security=true",  # unless CHROME_DISABLE_WEB_SECURITY=false, see below
        #        "--enable-automation", # Leave out off the notification that the browser is driven by automation
        "--enable-blink-features=IdleDetection",
        "--enable-features=NetworkServiceInProcess2",
        "--enable-logging=stderr",
        "--export-tagged-pdf",
        "--force-color-profile=srgb",
        "--hide-scrollbars",
        "--log-level=2",
        "--metrics-recording-only",
        "--mute-audio",
        "--no-first-run",
        "--no-sandbox",
        "--password-store=basic",
        "--use-mock-keychain",
        "--v1=1",
        # Port 0 = let the OS pick a free one; we read the real port back off stderr.
        "--remote-debugging-port=0",
        "about:blank",
    ]

    if not CHROME_DISABLE_REMOTE_FONTS:
        chrome_run.remove("--disable-remote-fonts")

    if not CHROME_DISABLE_WEB_SECURITY:
        chrome_run.remove("--disable-web-security=true")

    if not headful:
        chrome_run.append("--headless")
    else:
        # Additional anti-detection flags for headful mode
        chrome_run.extend([
            #            "--start-maximized",
            "--disable-infobars",
            "--disable-default-apps",
            "--disable-extensions-file-access-check",
            "--disable-plugins-discovery",
            "--disable-translate",
            "--disable-plugins",
            "--disable-geolocation",
        ])
        # Remove some automation-detection flags when in headful mode
        for flag in ("--disable-blink-features=AutomationControlled",
                     "--enable-blink-features=IdleDetection"):
            if flag in chrome_run:
                chrome_run.remove(flag)

    if IGNORE_USER_DATA_DIR:
        ignored = [f for f in chrome_flags if f.split('=', 1)[0] == '--user-data-dir']
        if ignored:
            logger.debug(f"IGNORE_USER_DATA_DIR is set, ignoring client supplied {', '.join(ignored)} - using a throwaway profile")
            chrome_flags = [f for f in chrome_flags if f.split('=', 1)[0] != '--user-data-dir']

    if not CHROME_DISABLE_WEB_SECURITY:
        # Clients often send the flag themselves on the connection URL, which would put it straight back
        ignored = [f for f in chrome_flags if f.split('=', 1)[0] == '--disable-web-security']
        if ignored:
            logger.debug(f"CHROME_DISABLE_WEB_SECURITY is false, ignoring client supplied {', '.join(ignored)}")
            chrome_flags = [f for f in chrome_flags if f.split('=', 1)[0] != '--disable-web-security']

    chrome_run += chrome_flags

    # Decide from the parsed flags, not a substring search of the raw query string.
    supplied = {f.split('=', 1)[0] for f in chrome_flags}

    if '--window-size' not in supplied:
        if os.getenv('SCREEN_WIDTH') and os.getenv('SCREEN_HEIGHT'):
            screen_wh_arg = f"--window-size={int(os.getenv('SCREEN_WIDTH'))},{int(os.getenv('SCREEN_HEIGHT'))}"
            logger.debug(f"No --window-size in start query, falling back to env var {screen_wh_arg}")
            chrome_run.append(screen_wh_arg)
        else:
            logger.warning("No --window-size in query, and no SCREEN_HEIGHT + SCREEN_WIDTH env vars found :-(")

    # One scratch dir per browser. It doubles as Chrome's TMPDIR (see ChromeInstance.start),
    # which is what keeps /tmp clean: Chrome's ProcessSingleton creates
    # <TMPDIR>/org.chromium.Chromium.XXXXXX to hold the SingletonSocket that the profile
    # symlinks to, and only removes it on a graceful shutdown. We SIGKILL the tree at teardown,
    # so that dir used to leak - one per connection, forever. Anything Chrome writes to temp
    # now lands in here (including the shared-memory files --disable-dev-shm-usage sends to
    # temp) and goes away with the rmtree in _cleanup_temp_dir().
    owned_temp_dir = tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX, dir=TEMP_ROOT)

    if '--user-data-dir' not in supplied:
        # Kept short: the singleton socket path has to fit in sockaddr_un (108 bytes).
        user_data_dir = os.path.join(owned_temp_dir, 'profile')
        os.mkdir(user_data_dir)
        chrome_run.append(f"--user-data-dir={user_data_dir}")
        logger.debug(f"No user-data-dir in query, using {user_data_dir}")

    return chrome_run, owned_temp_dir


def _user_data_dir_of(argv):
    for a in argv:
        if a.startswith('--user-data-dir='):
            return a.split('=', 1)[1]
    return None


def _discard_stale_devtools_port(user_data_dir):
    """Delete a DevToolsActivePort left in the profile by an earlier browser.

    Chrome removes this file itself on a clean exit, but we SIGKILL, so a profile the client
    reuses across connections still holds the port and browser id of the browser we killed.
    _devtools_url_from_profile() would then hand the client an endpoint for a browser that no
    longer exists - and because these are ephemeral ports, one that may since have been handed
    to a different browser of ours, quietly wiring two connections to the same Chrome.

    Chrome does not read the file, only write it, so removing it before launch costs nothing.
    """
    if not user_data_dir:
        return
    try:
        os.unlink(os.path.join(user_data_dir, 'DevToolsActivePort'))
    except FileNotFoundError:
        pass
    except OSError as e:
        # A read-only or root-owned profile dir; the mtime check below is the backstop.
        logger.debug(f"Could not remove stale DevToolsActivePort in {user_data_dir}: {e}")


def _unix_socket_state(path, timeout=0.25):
    """'live', 'dead' or 'unknown' for a unix socket - is anything listening on it?

    This is the test Chrome itself uses on a profile it finds already locked, and the same one
    works for an X display: a running server accepts the connection, a dead one's leftover
    socket refuses it.
    """
    if not hasattr(socket, 'AF_UNIX'):
        return 'unknown'      # Windows: nothing to test, so nothing gets swept either

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(path)
        return 'live'
    except (ConnectionRefusedError, FileNotFoundError):
        return 'dead'
    except OSError:
        return 'unknown'  # permissions, ENOTSOCK, timeout - not ours to judge
    finally:
        sock.close()


def _clear_stale_singleton(user_data_dir, conn_id='unknown'):
    """Clear Singleton* links a dead browser left in a client-supplied profile.

    Chrome decides whether a profile is in use by connecting to its SingletonSocket, and it
    copes with a dead one by itself - except when SingletonLock names a different host, where
    it refuses outright and keeps refusing:

        The profile appears to be in use by another Google Chrome process (323270)
        on another computer (989ba27971e3).

    A container gets a new hostname every time it is recreated, so a profile dir kept on a
    bind-mounted volume (a ramdisk at /tmp, for instance) is poisoned by every restart, and
    every connection using it fails from then on. Chrome's own advice is to delete the three
    links, which is what this does.

    Only when the socket actively refuses a connection - nothing is listening. A live browser's
    profile is left alone, so Chrome's protection against two browsers sharing a profile still
    works, and a socket we cannot classify (no AF_UNIX on this platform, say) is left to Chrome
    to judge.
    """
    if not user_data_dir:
        return
    socket_path = os.path.join(user_data_dir, 'SingletonSocket')
    if not os.path.lexists(socket_path):
        return
    if _unix_socket_state(socket_path) != 'dead':
        return

    for name in SINGLETON_LINKS:
        try:
            os.unlink(os.path.join(user_data_dir, name))
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.debug(f"WebSocket ID: {conn_id} - Could not remove {name} in {user_data_dir}: {e}")
    logger.debug(f"WebSocket ID: {conn_id} - Cleared a stale profile lock in {user_data_dir}")


def _singleton_socket_is_live(path):
    """Is a Chrome still listening on the SingletonSocket inside this dir?

    The socket is at <dir>/SingletonSocket for a bare singleton dir, or one level down for a
    scratch dir of ours (which is the browser's TMPDIR, so the singleton dir sits inside it).
    Anything we cannot classify counts as live, so a sweep never races a working browser.
    """
    sockets = glob.glob(os.path.join(path, 'SingletonSocket'))
    sockets += glob.glob(os.path.join(path, '*', 'SingletonSocket'))
    return any(_unix_socket_state(p) != 'dead' for p in sockets)


def sweep_orphan_temp_dirs(exclude=(), min_age=SWEEP_MIN_AGE, temp_root=TEMP_ROOT):
    """Delete Chrome temp dirs whose browser is gone. Returns the number removed.

    Two kinds get left behind:
      * scratch dirs of ours (TEMP_DIR_PREFIX*) from a proxy that was killed before teardown,
      * bare singleton dirs (org.chromium.Chromium.*) from a Chrome that had no private TMPDIR,
        i.e. one started before this cleanup existed, or one we did not launch.

    Only dirs that are older than min_age, not in `exclude`, and have no browser listening on
    their SingletonSocket are removed.
    """
    now = time.time()
    exclude = {os.path.realpath(p) for p in exclude if p}
    removed = 0

    for pattern in (TEMP_DIR_PREFIX + '*',) + SINGLETON_DIR_GLOBS:
        for path in glob.glob(os.path.join(temp_root, pattern)):
            if not os.path.isdir(path) or os.path.realpath(path) in exclude:
                continue
            try:
                if now - os.stat(path).st_mtime < min_age:
                    continue
            except OSError:
                continue
            if _singleton_socket_is_live(path):
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1

    if removed:
        logger.info(f"Swept {removed} orphaned Chrome temp dir(s) from {temp_root}")
    return removed


def sweep_orphan_x_displays(min_age=SWEEP_MIN_AGE):
    """Release X displays whose Xvfb is gone. Returns the number released.

    Per-connection cleanup handles this (see ChromeInstance._cleanup_xvfb), so what is left
    here comes from a proxy that was killed before it could tear a headful browser down. The
    lock alone is enough to make `xvfb-run -a` skip that display number for good.
    """
    if WINDOWS:
        return 0              # no X server, no display locks

    now = time.time()
    released = 0

    for lock in glob.glob(X11_LOCK.format(display='*')):
        match = re.search(r'\.X(\d+)-lock$', lock)
        if not match:
            continue
        display = match.group(1)
        if int(display) < X_DISPLAY_FLOOR:
            continue
        try:
            if now - os.stat(lock).st_mtime < min_age:
                continue
        except OSError:
            continue
        sock_path = X11_SOCKET.format(display=display)
        if _unix_socket_state(sock_path) != 'dead':
            continue  # an X server is still answering on this display, or we cannot tell
        for path in (lock, sock_path):
            try:
                os.unlink(path)
            except OSError:
                pass
        released += 1

    if released:
        logger.info(f"Swept {released} orphaned X display lock(s)")
    return released


def sweep_orphans(exclude=(), min_age=SWEEP_MIN_AGE, temp_root=TEMP_ROOT):
    """Clean up after browsers whose proxy never got to its teardown path.

    Returns the total number of things removed. Called at startup (where nothing of ours is
    running yet, so min_age can be 0) and periodically while serving.
    """
    return (sweep_orphan_temp_dirs(exclude=exclude, min_age=min_age, temp_root=temp_root)
            + sweep_orphan_x_displays(min_age=min_age))


class ChromeStartupError(RuntimeError):
    pass


class ChromeInstance:
    """One Chrome browser, as an async context manager.

    Usage:
        async with ChromeInstance(query, conn_id) as chrome:
            ...  # chrome.devtools_url is ready
        # process tree killed, temp profile removed
    """

    def __init__(self, chrome_flags, headful=False, conn_id="unknown"):
        self.conn_id = conn_id
        self.headful = headful
        self.chrome_flags = chrome_flags

        self.proc = None
        self.devtools_url = None
        self.returncode = None
        self.exited_at = None

        self._argv = None
        self._owned_temp_dir = None
        self._xvfb_displays = set()
        self._launched_at = None
        self._pgid = None
        self._killed_by_us = False
        self._exit_reported = False
        self._tasks = []
        self._startup_log = deque(maxlen=STARTUP_LOG_LINES)

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    @property
    def temp_dir(self):
        """The scratch dir this browser owns, so a sweep can skip it while we are running."""
        return self._owned_temp_dir

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.aclose()
        return False

    async def start(self):
        loop = asyncio.get_running_loop()
        self._argv, self._owned_temp_dir = await loop.run_in_executor(
            None, lambda: build_chrome_args(self.chrome_flags, self.headful)
        )

        argv = self._argv
        if self.headful:
            logger.debug("Using headful mode with xvfb-run (auto display allocation)")
            argv = ["xvfb-run", "-a", "-s", XVFB_SCREEN_ARGS] + argv

        logger.debug(f"WebSocket ID: {self.conn_id} - launching: {' '.join(argv)}")

        # Point Chrome's temp dir at our scratch dir so the socket dir it never cleans up after
        # a kill is somewhere we delete wholesale. Also covers xvfb-run's Xauthority file.
        env = dict(os.environ, TMPDIR=self._owned_temp_dir)

        # Both only matter for a profile the client supplied and reuses: ours is new every
        # time. Chrome leaves these behind whenever it is killed rather than closed.
        user_data_dir = _user_data_dir_of(self._argv)
        _discard_stale_devtools_port(user_data_dir)
        _clear_stale_singleton(user_data_dir, self.conn_id)
        self._launched_at = time.time()

        try:
            # stdout to /dev/null: Chrome puts everything we care about on stderr, and an
            # undrained pipe blocks the browser once the 64KB kernel buffer fills.
            # start_new_session puts Chrome in its own process group, so teardown can signal
            # the whole group. Without it, anything that outlives the browser process can only
            # be found by walking the tree - and by then there is no tree left to walk.
            self.proc = await asyncio.create_subprocess_exec(
                *argv, stdout=DEVNULL, stderr=PIPE, env=env,
                start_new_session=not WINDOWS,
            )
            # Session leader, so the group id is the pid. Remembered because the pid may be
            # reaped before we get to teardown.
            self._pgid = None if WINDOWS else self.proc.pid
        except FileNotFoundError:
            self._cleanup_temp_dir()
            raise ChromeStartupError(
                f"Chrome binary not found at {argv[0]}, aborting!"
            )
        except Exception as e:
            self._cleanup_temp_dir()
            raise ChromeStartupError(f"Chrome startup failed: {e}")

        try:
            self.devtools_url = await asyncio.wait_for(
                self._await_devtools_url(), timeout=CHROME_START_TIMEOUT
            )
        except asyncio.TimeoutError:
            # xvfb-run can swallow stderr; the profile dir also records the port.
            self.devtools_url = self._devtools_url_from_profile()
            if not self.devtools_url:
                await self.aclose()
                raise ChromeStartupError(
                    f"Chrome did not report a DevTools URL within {CHROME_START_TIMEOUT}s. "
                    f"Last stderr: {self._tail()}"
                )
        except ChromeStartupError:
            await self.aclose()
            raise

        logger.debug(f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} ready at {self.devtools_url}")

        self._tasks.append(asyncio.create_task(self._drain_stderr()))
        self._tasks.append(asyncio.create_task(self._watch_exit()))
        return self

    async def _await_devtools_url(self):
        """Read stderr until Chrome announces its CDP endpoint."""
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                # EOF - Chrome exited before telling us anything useful.
                rc = await self.proc.wait()
                raise ChromeStartupError(
                    f"Chrome exited with code {rc} during startup. Do you need --cap-add=SYS_ADMIN? "
                    f"Permissions OK? Disk full? Last stderr: {self._tail()}"
                )
            text = line.decode(errors='replace').rstrip()
            if not text:
                continue
            match = DEVTOOLS_RE.search(text)
            if match:
                return match.group(1)
            if _is_benign(text):
                logger.trace(f"WebSocket ID: {self.conn_id} Chrome stderr PID {self.pid}: {text}")
                continue
            self._startup_log.append(text)
            logger.debug(f"WebSocket ID: {self.conn_id} Chrome stderr PID {self.pid}: {text}")

    def _devtools_url_from_profile(self):
        """Fallback: <user-data-dir>/DevToolsActivePort holds "<port>\\n<browser path>".

        Only trusted if the file was written by *this* browser. start() deletes any inherited
        one before launching; this second check covers the case where that delete failed, and
        refusing a good file only costs us the fallback, while trusting a stale one can point
        a client at somebody else's browser.
        """
        user_data_dir = _user_data_dir_of(self._argv)
        if not user_data_dir:
            return None
        port_file = os.path.join(user_data_dir, 'DevToolsActivePort')
        try:
            # Floored to the second: some filesystems only store mtime that coarsely, and
            # rounding down our launch time is the safe direction to be wrong in.
            if self._launched_at and os.stat(port_file).st_mtime < int(self._launched_at):
                logger.warning(
                    f"WebSocket ID: {self.conn_id} - Ignoring DevToolsActivePort in "
                    f"{user_data_dir}: written before this browser started, so it belongs to "
                    f"an older one")
                return None
            with open(port_file) as f:
                port = f.readline().strip()
                path = f.readline().strip()
            if port and path:
                logger.warning(f"WebSocket ID: {self.conn_id} - Recovered DevTools URL from DevToolsActivePort")
                return f"ws://127.0.0.1:{port}{path}"
        except (OSError, ValueError):
            pass
        return None

    def _tail(self):
        return " | ".join(self._startup_log) or "(nothing on stderr)"

    async def _drain_stderr(self):
        """Keep reading stderr for the connection's lifetime, or Chrome stalls on a full pipe."""
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode(errors='replace').rstrip()
                if not text:
                    continue
                level = logger.trace if _is_benign(text) else logger.debug
                level(f"WebSocket ID: {self.conn_id} Chrome stderr PID {self.pid}: {text}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"WebSocket ID: {self.conn_id} - Error draining Chrome stderr: {e}")

    async def _wait_for_exit(self, timeout=None):
        """Wait for the process to die, polling Process.returncode.

        Deliberately not proc.wait(): asyncio's subprocess transport only completes wait()
        once the process has exited AND every pipe has hit EOF. Chrome's renderer children
        inherit our stderr pipe, so a dead browser process with surviving children never
        satisfies that - and the exit goes unnoticed. Process.returncode, by contrast, is set
        by the child watcher as soon as the process is reaped.
        """
        deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
        while self.proc.returncode is None:
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(EXIT_POLL_INTERVAL)
        self._report_exit()
        return self.proc.returncode

    def _report_exit(self):
        """Log the exit exactly once, whichever waiter notices it first."""
        if self._exit_reported or self.proc is None or self.proc.returncode is None:
            return
        self._exit_reported = True
        self.returncode = self.proc.returncode
        self.exited_at = time.monotonic()
        if self._killed_by_us:
            logger.debug(f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} "
                         f"exited rc={self.returncode} (expected, proxy cleanup)")
        elif self.returncode == 0:
            # Chrome shut itself down cleanly - normally because the client sent Browser.close.
            logger.debug(f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} "
                         f"exited rc=0 (clean shutdown, client asked it to close)")
        else:
            logger.error(
                f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} exited rc={self.returncode} "
                f"(UNEXPECTED - Chrome died on its own). Last stderr: {self._tail()}"
            )

    async def _watch_exit(self):
        """Log the moment Chrome dies, and whether we were the ones who killed it.

        Nothing used to report this, which made "Session closed. Most likely the page has been
        closed." on the client side impossible to attribute.
        """
        try:
            await self._wait_for_exit()
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def settle(self, timeout=1.0):
        """Give a just-observed death a moment to be reaped before we attribute blame.

        Chrome's CDP socket drops in the same event-loop tick that the process dies, so a
        teardown summary written immediately would still see returncode=None and wrongly
        report "still running". The child watcher needs one dispatch to catch up.
        """
        if self.proc is None or self.proc.returncode is not None:
            return
        await self._wait_for_exit(timeout=timeout)

    def describe_exit(self):
        """One-line process state for the teardown summary."""
        self._report_exit()  # may have died since the last poll
        if self.returncode is None:
            return "chrome process: still running at teardown"
        if self._killed_by_us:
            why = "expected, proxy cleanup"
        elif self.returncode == 0:
            why = "clean shutdown, client asked it to close"
        else:
            why = "UNEXPECTED - Chrome died on its own"
        return f"chrome process: rc={self.returncode} ({why})"

    async def aclose(self):
        if self.proc is None:
            self._cleanup_temp_dir()
            return

        self._killed_by_us = True
        logger.debug(f"WebSocket ID: {self.conn_id} Cleaning up Chrome subprocess PID {self.pid}")

        # Snapshot the tree while everything is still alive - see _process_tree().
        tree = self._process_tree()

        # Before cancelling the stderr drain, so Chrome's shutdown output still gets consumed
        # and it never blocks on a full pipe while it is flushing.
        await self._graceful_stop()

        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

        self._kill_tree(tree)

        try:
            rc = await self._wait_for_exit(timeout=5.0)
            if rc is None:
                logger.warning(f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} did not reap within 5s")
            else:
                self.returncode = rc
        except Exception as e:
            logger.warning(f"WebSocket ID: {self.conn_id} - Error reaping Chrome: {e}")

        self._cleanup_temp_dir()
        self._cleanup_xvfb()

    def _note_xvfb_displays(self, procs):
        """Remember which X display our xvfb-run took, before we kill everything.

        Xvfb removes /tmp/.X<n>-lock and /tmp/.X11-unix/X<n> when it shuts down on its own,
        and xvfb-run's shell trap tidies up after it - neither of which survives a SIGKILL.
        Unremoved, the locks build up one per headful connection, and `xvfb-run -a` has to
        climb past every stale one to find a free display number.
        """
        for proc in procs:
            try:
                if proc.name() != 'Xvfb':
                    continue
                for arg in proc.cmdline()[1:]:
                    match = XVFB_DISPLAY_RE.match(arg)
                    if match:
                        self._xvfb_displays.add(match.group(1))
                        break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    def _cleanup_xvfb(self):
        """Drop the X lock and socket that Xvfb never got the chance to remove.

        Safe to unlink: while our Xvfb held the display nobody else could claim that number,
        and once it is dead the leftover lock only stops the number being reused.
        """
        for display in self._xvfb_displays:
            for path in (X11_LOCK.format(display=display), X11_SOCKET.format(display=display)):
                try:
                    os.unlink(path)
                except OSError:
                    pass  # never existed, or not ours to remove
        if self._xvfb_displays:
            logger.debug(f"WebSocket ID: {self.conn_id} - Released X display(s) "
                         f"{', '.join(sorted(self._xvfb_displays))}")
        self._xvfb_displays = set()

    def _browser_process(self):
        """The Chrome browser process itself.

        Not necessarily our direct child: that is xvfb-run's shell in headful mode, and a
        chromium-launcher.sh wrapper on the Alpine image. Identified by the flag only the
        browser process carries - it owns the CDP endpoint - while renderers and the GPU
        process carry --type= and signalling those would look like a crash, not a shutdown.
        """
        try:
            parent = psutil.Process(self.proc.pid)
            candidates = [parent] + parent.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return None

        for proc in candidates:
            try:
                name = proc.name().lower()
                if name in BROWSER_WRAPPERS or name.endswith('.sh'):
                    continue
                args = proc.cmdline()[1:]
                if any(arg.startswith('--type=') for arg in args):
                    continue
                if any(arg.startswith('--remote-debugging-port') for arg in args):
                    return proc
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None

    async def _browser_close(self):
        """Close the browser over CDP, the same graceful path `Browser.close` uses.

        A client that merely drops its websocket has already gone, but our CDP connection to the
        browser is still alive. Asking Chrome directly gives it the same clean shutdown - and the
        same storage flush - as an explicit `Browser.close`, instead of relying on SIGHUP. That
        matters for a cookie written moments before disconnect: Chromium 119 can tear down fast
        enough after SIGHUP to leave the cookie backend uncommitted.
        """
        if self.proc is None or not self.devtools_url or self.proc.returncode is not None:
            return False
        try:
            async with websockets.connect(self.devtools_url, open_timeout=1, close_timeout=1) as ws:
                await ws.send(json.dumps({'id': 1, 'method': 'Browser.close'}))
                logger.debug(f"WebSocket ID: {self.conn_id} - Asked Chrome to shut down: "
                             f"Browser.close via CDP")
                return True
        except Exception as e:
            logger.debug(f"WebSocket ID: {self.conn_id} - CDP Browser.close unavailable: {e}")
            return False

    async def _graceful_stop(self):
        """Ask Chrome to shut down, so it flushes storage, and wait a moment for it to finish.

        CDP `Browser.close` is preferred because it is the shutdown path Chrome itself treats as
        graceful. SIGHUP is the fallback: measured on Chrome 151, a cookie written a second
        earlier survives SIGHUP and SIGINT but not SIGTERM (which exits ~100ms sooner) and not
        SIGKILL. Local Storage survives all but SIGKILL. Without this the proxy SIGKILLs a
        browser that may be mid-shutdown - including one the client politely asked to close -
        and whatever it had not yet written is lost.
        """
        if CHROME_SHUTDOWN_GRACE <= 0 or self.proc.returncode is not None:
            return

        if await self._browser_close():
            if await self._wait_for_exit(timeout=CHROME_SHUTDOWN_GRACE) is None:
                logger.debug(f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} did not exit "
                             f"within {CHROME_SHUTDOWN_GRACE}s of Browser.close, killing it")
            return

        if not hasattr(signal, 'SIGHUP'):
            # Windows has no SIGHUP, and TerminateProcess gives Chrome no chance to flush.
            # Teardown falls through to _kill_tree(), which psutil handles cross-platform.
            logger.trace(f"WebSocket ID: {self.conn_id} - No SIGHUP on this platform, "
                         f"skipping the graceful shutdown")
            return

        browser = self._browser_process()
        if browser is None:
            return
        try:
            logger.debug(f"WebSocket ID: {self.conn_id} - Asking Chrome to shut down: SIGHUP to "
                         f"PID {browser.pid} ({browser.name()})")
            browser.send_signal(signal.SIGHUP)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return

        if await self._wait_for_exit(timeout=CHROME_SHUTDOWN_GRACE) is None:
            logger.debug(f"WebSocket ID: {self.conn_id} - Chrome PID {self.pid} did not exit "
                         f"within {CHROME_SHUTDOWN_GRACE}s of SIGHUP, killing it")

    def _process_tree(self):
        """Our subprocess and every descendant, as psutil handles.

        Worth taking *before* asking Chrome to shut down: once the browser process has exited
        there is no tree left to enumerate, and anything it left behind becomes invisible here.
        """
        try:
            parent = psutil.Process(self.proc.pid)
            return [parent] + parent.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            return []

    def _kill_tree(self, tree=None):
        """SIGKILL whatever is left of the browser, its children, and its process group.

        The group is the part that matters. Chrome's crashpad handlers outlive the browser on
        purpose, and a renderer that is stopped or wedged will not notice its parent going
        away, so after a graceful shutdown there can be survivors with no tree to find them
        through - they reparent to PID 1 and stay there for the life of the container. Killing
        the group catches them whether or not the browser is still around.
        """
        tree = self._process_tree() if tree is None else tree
        self._note_xvfb_displays(tree)

        if len(tree) > 1:
            logger.debug(f"WebSocket ID: {self.conn_id} - Killing {len(tree)} Chrome processes")

        # Children first, then the browser: killing a process does not kill its children, and
        # taking the browser down first can leave it spawning a crash handler for whichever
        # renderer went away underneath it.
        for proc in tree[1:] + tree[:1]:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        self._kill_process_group()

        if not tree:
            try:
                self.proc.kill()
            except (OSError, ProcessLookupError):
                pass  # already gone

    def _kill_process_group(self):
        """SIGKILL Chrome's whole process group, including anything we could not enumerate."""
        if not self._pgid or not hasattr(os, 'killpg'):
            return
        try:
            if self._pgid == os.getpgid(0):
                return  # never our own group - start_new_session must have failed
        except OSError:
            pass
        try:
            os.killpg(self._pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the group is already empty, which is the normal case
        except OSError as e:
            logger.debug(f"WebSocket ID: {self.conn_id} - Could not kill process group "
                         f"{self._pgid}: {e}")

    def _cleanup_temp_dir(self):
        """Remove our scratch dir: profile, Chrome's singleton socket dir, temp shmem files."""
        if not self._owned_temp_dir:
            return
        shutil.rmtree(self._owned_temp_dir, ignore_errors=True)
        self._owned_temp_dir = None
