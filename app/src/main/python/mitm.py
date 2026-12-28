#!/usr/bin/env python3
#
#  This file is part of PCAPdroid.
#
#  PCAPdroid is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  PCAPdroid is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with PCAPdroid.  If not, see <http://www.gnu.org/licenses/>.
#
#  Copyright 2023-26 - Emanuele Faranda
#

import os

MITMPROXY_CONF_DIR = os.environ["HOME"] + "/.mitmproxy"
CA_CERT_PATH = MITMPROXY_CONF_DIR + "/mitmproxy-ca-cert.cer"

from mitmproxy import options
from mitmproxy.tools import dump, cmdline
from mitmproxy.tools.main import mitmdump, process_options
from mitmproxy.certs import CertStore, Cert
from pcapdroid import PCAPdroid, AddonOpts
from js_injector import JsInjector
from pathlib import Path
import traceback
import shlex
import socket
import asyncio
import sys
import importlib
import logging
import mitmproxy.platform
from mitmproxy import log as mitmlog

# Python 3.13 reports sys.platform as "android" rather than "linux", so mitmproxy
# fails to detect transparent mode support even though SO_ORIGINAL_DST works.
if (sys.platform == "android") and (mitmproxy.platform.original_addr is None):
    from mitmproxy.platform import linux
    mitmproxy.platform.original_addr = linux.original_addr

master = None
pcapdroid = None
js_injector = None
running = False

orig_stdout = sys.stdout
class StdOut:
    def isatty(self):
        return orig_stdout.isatty()
    def write(self, msg):
        if pcapdroid:
            pcapdroid.log(msg)

orig_stderr = sys.stderr
class StdErr:
    def isatty(self):
        return orig_stderr.isatty()
    def write(self, msg):
        if pcapdroid:
            pcapdroid.log_warn(msg)
    def flush(self):
        pass

sys.stdout = StdOut()
sys.stderr = StdErr()

# no extra newline in logcat
import builtins
builtins.print = lambda x, *args, **kargs: sys.stdout.write(str(x))

def load_addon(modname, addons):
    try:
        existing_module = modname in sys.modules

        m = importlib.import_module(modname)
        if not m:
            return

        if existing_module:
            # reload the module if already loaded in a previous execution
            importlib.reload(m)

        if hasattr(m, "addons") and isinstance(m.addons, list):
            for addon in m.addons:
                addons.add(addon)
    except Exception:
        sys.stderr.write("Failed to load addon \"" + modname + "\"")
        sys.stderr.write(traceback.format_exc())

def remove_stale_log_handlers():
    root = logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, mitmlog.MitmLogHandler):
            root.removeHandler(h)

def jarray_to_set(arr):
    rv = set()
    for elem in arr:
        rv.add(elem)
    return rv

def mask_credentials(args):
    prefix = "--upstream-auth="
    return [prefix + "***" if arg.startswith(prefix) else arg for arg in args]

# Entrypoint: runs mitmproxy
# From mitmproxy.tools.main.run, without the signal handlers
def run(fd: int, jenabled_addons, addons_home: str, dump_client: bool,
        dump_keylog: bool, short_payload: bool, mitm_args: str):
    global master
    global running
    global pcapdroid, js_injector
    running = True

    try:
        with socket.fromfd(fd, socket.AF_INET, socket.SOCK_STREAM) as sock:
            async def main():
                global master
                global pcapdroid, js_injector
                remove_stale_log_handlers()
                opts = options.Options()
                master = dump.DumpMaster(opts)

                # workaround to prevent mitmproxy from leaking the proxy credentials to the
                # destination server with plaintext HTTP requests with upstream mode (upstream bug)
                master.addons.get("upstreamauth").requestheaders = None

                # instantiate PCAPdroid early to send error log via the API
                pcapdroid = PCAPdroid(sock, AddonOpts(dump_client, dump_keylog, short_payload))

                if addons_home:
                    try:
                        os.chdir(addons_home)
                    except Exception:
                        sys.stderr.write("Cannot change directory")
                        print(traceback.format_exc())

                enabled_addons = jarray_to_set(jenabled_addons)

                # Load addons (order is important)
                master.addons.add(pcapdroid)

                # JsInjector addon
                if "Js Injector" in enabled_addons:
                    js_injector = JsInjector()
                    master.addons.add(js_injector)

                if os.path.exists(addons_home):
                    sys.path.append(addons_home)
                    importlib.invalidate_caches()

                    for f in os.listdir(addons_home):
                        if f.endswith(".py"):
                            fname = f[:-3]

                            if fname in enabled_addons:
                                print("Loading user addon: " + f)
                                load_addon(fname, master.addons)

                args_list = shlex.split(mitm_args)
                print("mitmdump " + " ".join(mask_credentials(args_list)))
                parser = cmdline.mitmdump(opts)
                args = parser.parse_args(args_list)
                # mitmproxy.tools.main.run() applies --set via opts.set(*args.setoptions,
                # defer=True) before process_options(); this embedded runner never did, so any
                # addon-registered --set option silently kept its default.
                opts.set(*args.setoptions, defer=True)
                process_options(parser, opts, args)
                checkCertificate()

                print("Running mitmdump...")
                try:
                    await master.run()
                finally:
                    # The proxyserver is not stopped by master.shutdown. Must be
                    # stopped to properly close the TCP socket.
                    proxyserver = master.addons.lookup.get("proxyserver")
                    if proxyserver:
                        # see test_proxyserver.py
                        print("Stopping proxyserver...")
                        master.options.update(server=False)
                        await proxyserver.setup_servers()

            asyncio.run(main())
    except (Exception, SystemExit):
        print(traceback.format_exc())

    print("mitmdump stopped")
    master = None
    running = False
    pcapdroid = None
    js_injector = None

# Entrypoint: stops the running mitmproxy
def stop():
    global running

    if not running:
        return

    print("Stopping mitmdump...")
    running = False

    if master:
        master.shutdown()

# Entrypoint: logs a message to console/PCAPdroid
def log(lvl: int, msg: str):
    if pcapdroid:
        pcapdroid.log(msg, lvl)

def checkCertificate():
    if os.path.exists(CA_CERT_PATH):
        try:
            with open(CA_CERT_PATH, "rb") as cert_file:
                cert_data = cert_file.read()
                cert = Cert.from_pem(cert_data)
                if (cert.cn == "PCAPdroid CA") and (not cert.has_expired()):
                    # valid
                    return
                print(cert.cn)
        except Exception as e:
            print(e)

    # needs generation
    print("Generating certificates...")
    CertStore.create_store(Path(MITMPROXY_CONF_DIR), "mitmproxy", 2048, "PCAPdroid", "PCAPdroid CA")

# Entrypoint: returns the mitmproxy CA certificate PEM
def getCAcert() -> str:
    checkCertificate()

    try:
        with open(CA_CERT_PATH, "r") as cert_file:
            return cert_file.read()
    except IOError as e:
        print(e)
        return None

# Entrypoint: reloads the Js Injector userscripts
def reloadJsUserscripts():
    if js_injector:
        js_injector.needs_scripts_reload = True
