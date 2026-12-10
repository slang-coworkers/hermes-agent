"""SCRATCH (never merge): install diagnostics into the test venv's site-packages.

- every venv Python process registers SIGUSR2 -> faulthandler all-thread dump into <diag>/fh/<pid>.txt
  and drops a marker <diag>/reg/<pid> so the watcher only signals processes that have the handler;
- a pytest11 entry point writes a per-test timeline into <diag>/timeline.txt.
"""
import sys
from pathlib import Path

diag, site = Path(sys.argv[1]), Path(sys.argv[2])
(diag / "reg").mkdir(parents=True, exist_ok=True)
(diag / "fh").mkdir(parents=True, exist_ok=True)

(site / "upg_f68_diag_site.py").write_text(f'''
import faulthandler, os, signal, sys, time
_D = {str(diag)!r}
try:
    _f = open(os.path.join(_D, "fh", f"{{os.getpid()}}.txt"), "a", buffering=1)
    _f.write(f"pid={{os.getpid()}} ppid={{os.getppid()}} t={{time.time():.3f}} argv={{getattr(sys, 'orig_argv', None)!r}}\\n")
    faulthandler.register(signal.SIGUSR2, file=_f, all_threads=True, chain=False)
    with open(os.path.join(_D, "reg", str(os.getpid())), "w") as _m:
        _m.write(repr(getattr(sys, "orig_argv", None)))
except Exception:
    pass
''', encoding="utf-8")
(site / "zz_upg_f68_diag.pth").write_text("import upg_f68_diag_site\n", encoding="utf-8")

(site / "upg_f68_diag_plugin.py").write_text(f'''
import os, time
_T = os.path.join({str(diag)!r}, "timeline.txt")
def _w(line):
    with open(_T, "a") as f:
        f.write(f"{{time.time():.3f}} pid={{os.getpid()}} {{line}}\\n")
def pytest_runtest_logstart(nodeid, location):
    _w(f"START {{nodeid}}")
def pytest_runtest_logreport(report):
    _w(f"{{report.when}} {{report.outcome}} {{report.duration:.2f}}s {{report.nodeid}}")
''', encoding="utf-8")
dist = site / "upg_f68_diag-0.0.dist-info"
dist.mkdir(exist_ok=True)
(dist / "METADATA").write_text("Metadata-Version: 2.1\nName: upg-f68-diag\nVersion: 0.0\n", encoding="utf-8")
(dist / "entry_points.txt").write_text("[pytest11]\nupg_f68_diag = upg_f68_diag_plugin\n", encoding="utf-8")
print("installed diag hooks into", site)
