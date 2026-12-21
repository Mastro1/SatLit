"""Measure SatLit startup time, phase by phase.

    python scripts/profile_startup.py            # all phases
    python scripts/profile_startup.py imports    # import cost per top-level package
    python scripts/profile_startup.py net        # IPv4/IPv6 reachability + socket trace of ee.Initialize
    python scripts/profile_startup.py calls      # runtime work done on first page load
    python scripts/profile_startup.py apptest    # full first script run (imports + calls + render)
    python scripts/profile_startup.py server     # `run.py` launch -> server answering health check
    python scripts/profile_startup.py apptest --prof startup.prof   # + cProfile dump

Every phase runs in a fresh interpreter so nothing is pre-imported.
Run it twice: the first run after a reboot/pip install pays cold-disk/.pyc costs.
"""
import argparse
import re
import subprocess
import sys
import time
import urllib.request
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "src" / "interface" / "app.py"
PY = sys.executable

# Everything app.py pulls in, without executing app.py itself (it calls st.set_page_config).
APP_IMPORTS = [
    "streamlit",
    "src.infrastructure.configuration.SettingsService",
    "src.infrastructure.update.UpdateChecker",
    "src.interface.sidebar",
    "src.interface.main_panel",
]


def run_py(code, *flags, timeout=300):
    return subprocess.run([PY, *flags, "-c", code], cwd=ROOT, capture_output=True,
                          text=True, timeout=timeout)


def phase_imports(top=20):
    code = f"import sys; sys.path.insert(0, r'{ROOT}')\n" + "\n".join(f"import {m}" for m in APP_IMPORTS)
    res = run_py(code, "-X", "importtime")
    if res.returncode:
        sys.exit(res.stderr[-3000:])
    by_pkg, project, total = defaultdict(int), [], 0
    for line in res.stderr.splitlines():
        m = re.match(r"import time:\s+(\d+) \|\s+(\d+) \|( *)(\S+)", line)
        if not m:
            continue
        self_us, cum_us, indent, name = int(m[1]), int(m[2]), len(m[3]), m[4]
        by_pkg[name.split(".")[0]] += self_us
        total += self_us
        if name.startswith("src."):
            project.append((cum_us, name))

    print(f"\n== IMPORTS  total {total / 1e6:.2f}s (self time, grouped by top-level package)")
    for pkg, us in sorted(by_pkg.items(), key=lambda kv: -kv[1])[:top]:
        print(f"  {us / 1e6:7.3f}s  {us / total:5.1%}  {pkg}")
    print("\n  project modules, cumulative (includes everything they pull in first):")
    for cum, name in sorted(project, reverse=True)[:12]:
        print(f"  {cum / 1e6:7.3f}s  {name}")
    print("  tip: `python -X importtime ... 2> imp.log` then `pip install tuna; tuna imp.log` for a tree view")


CALLS = r"""
import sys, time, warnings, logging
warnings.filterwarnings("ignore"); logging.disable(logging.WARNING)
sys.path.insert(0, r"{root}")
from src.infrastructure.utils.network import prefer_ipv4
prefer_ipv4()  # as app.py does
T = {{}}
def tick(label, fn):
    t = time.perf_counter()
    try:
        out = fn()
    except Exception as e:
        out = None; label += f"  [FAILED: {{type(e).__name__}}: {{str(e)[:60]}}]"
    T[label] = time.perf_counter() - t
    return out

for m in {mods!r}:
    tick("import " + m, lambda m=m: __import__(m))
from src.infrastructure.configuration.SettingsService import SettingsService
from src.infrastructure.update.UpdateChecker import UpdateChecker
from src.interface import main_panel
import ee
s = tick("SettingsService()", SettingsService)
project = s.get_setting("gee", "project_id")
tick("UpdateChecker.check_for_updates  (git fetch)", lambda: UpdateChecker().check_for_updates())
tick("ee.Initialize(project)", lambda: ee.Initialize(project=project))
tick("get_task_watcher()", lambda: main_panel.get_task_watcher.__wrapped__())
tick("load_satellites()", main_panel.load_satellites)
for k, v in T.items():
    print(f"{{v:8.3f}}s  {{k}}")
print(f"{{sum(T.values()):8.3f}}s  TOTAL")
"""


def phase_calls():
    res = run_py(CALLS.format(root=ROOT, mods=APP_IMPORTS))
    print("\n== FIRST-LOAD CALLS  (sequential, in the order the app does them)")
    print(res.stdout or res.stderr[-3000:])


NET = r"""
import sys, time, socket, warnings
warnings.filterwarnings("ignore")
sys.path.insert(0, r"{root}")
for host in ("oauth2.googleapis.com", "earthengine.googleapis.com", "storage.googleapis.com"):
    for fam in (socket.AF_INET6, socket.AF_INET):
        try:
            addr = socket.getaddrinfo(host, 443, fam, socket.SOCK_STREAM)[0][4]
            t = time.perf_counter(); socket.create_connection(addr[:2], timeout=3).close()
            r = f"{{time.perf_counter() - t:.2f}}s ok"
        except OSError as e:
            r = f"FAILED ({{type(e).__name__}})"
        print(f"  {{fam.name:9}} {{host:28}} {{r}}")
oc = socket.socket.connect
def connect(self, addr):
    t = time.perf_counter()
    try:
        return oc(self, addr)
    finally:
        print(f"  {{time.perf_counter() - t:6.2f}}s  connect {{self.family.name:9}} {{addr[0]}}", flush=True)
socket.socket.connect = connect
import ee
from src.infrastructure.configuration.SettingsService import SettingsService
print("  -- every socket connect during ee.Initialize --")
t = time.perf_counter(); ee.Initialize(project=SettingsService().get_setting("gee", "project_id"))
print(f"  {{time.perf_counter() - t:6.2f}}s  ee.Initialize TOTAL")
"""


def phase_net():
    print("\n== NETWORK  (3s probe per address family, then ee.Initialize socket trace)")
    res = run_py(NET.format(root=ROOT), timeout=900)
    print(res.stdout or res.stderr[-3000:])
    print("  ~21s connects = Windows TCP timeout on an unreachable address; Python tries them one by one.")


APPTEST = r"""
import sys, time, warnings, logging
warnings.filterwarnings("ignore"); logging.disable(logging.WARNING)
sys.path.insert(0, r"{root}")
prof = {prof!r}
t0 = time.perf_counter()
from streamlit.testing.v1 import AppTest
t_st = time.perf_counter() - t0
at = AppTest.from_file(r"{app}", default_timeout=300)
if prof:
    import cProfile; p = cProfile.Profile(); p.enable()
t = time.perf_counter(); at.run(); first = time.perf_counter() - t
if prof:
    p.disable(); p.dump_stats(prof)
t = time.perf_counter(); at.run(); rerun = time.perf_counter() - t
print(f"{{t_st:8.3f}}s  import streamlit testing harness (not part of the app)")
print(f"{{first:8.3f}}s  first script run (imports + init + render)")
print(f"{{rerun:8.3f}}s  rerun (what every widget click costs)")
if at.exception:
    print("  app raised:", [e.message[:120] for e in at.exception])
"""


def phase_apptest(prof=None):
    prof = str(Path(prof).resolve()) if prof else None
    res = run_py(APPTEST.format(root=ROOT, app=APP, prof=prof))
    print("\n== APPTEST  (Streamlit's headless runner, fresh interpreter)")
    print(res.stdout or res.stderr[-3000:])
    if prof:
        import pstats
        print(f"  cProfile written to {prof}  (view: `pip install snakeviz; snakeviz {prof}`)")
        print("  top 25 by cumulative time:")
        pstats.Stats(prof).sort_stats("cumulative").print_stats(25)


def phase_server(port=8599):
    url = f"http://localhost:{port}/_stcore/health"
    t = time.perf_counter()
    proc = subprocess.Popen([PY, "run.py", "--server.headless", "true", "--server.port", str(port)],
                            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while time.perf_counter() - t < 120:
            try:
                urllib.request.urlopen(url, timeout=1)
                break
            except OSError:
                time.sleep(0.05)
        print(f"\n== SERVER  {time.perf_counter() - t:.2f}s  `run.py` launch -> health check OK"
              "  (browser can connect; the app script only runs after that)")
    finally:
        proc.terminate()
        proc.wait()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", nargs="?", default="all", choices=["all", "imports", "net", "calls", "apptest", "server"])
    ap.add_argument("--prof", help="write a cProfile of the first apptest run to this file")
    a = ap.parse_args()
    if a.phase in ("all", "server"):
        phase_server()
    if a.phase in ("all", "imports"):
        phase_imports()
    if a.phase in ("all", "net"):
        phase_net()
    if a.phase in ("all", "calls"):
        phase_calls()
    if a.phase in ("all", "apptest"):
        phase_apptest(a.prof)
