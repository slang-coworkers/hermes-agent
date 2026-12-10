"""SCRATCH (never merge): watch the test's process tree while it runs.

Every 15 s: a ps snapshot of python/hermes processes, and a copy of every *.log / receipt under the
runner's per-file temp roots (the runner deletes them when the file ends). From +60 s, every 30 s:
SIGUSR2 to each process that registered the faulthandler hook (all-thread stack dump), plus lsof.
"""
import glob
import os
import shutil
import signal
import subprocess
import sys
import time

D, budget = sys.argv[1], float(sys.argv[2])
start = time.time()
next_dump = start + 60
psf = open(os.path.join(D, "ps.log"), "a", buffering=1)
lsf = open(os.path.join(D, "lsof.log"), "a", buffering=1)
ROOTS = ("/private/var/tmp/hermes-pytest-*/r-*", "/var/tmp/hermes-pytest-*/r-*")
PATS = ("**/*.log", "**/bot_live_delivery/*.json", "**/runner-admitted", "**/*.txt")


def snapshot():
    for pattern in ROOTS:
        for root in glob.glob(pattern):
            for pat in PATS:
                for path in glob.glob(os.path.join(root, pat), recursive=True, include_hidden=True):
                    rel = os.path.relpath(path, os.path.dirname(root))
                    dest = os.path.join(D, "snap", rel)
                    try:
                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                        shutil.copyfile(path, dest)
                    except OSError:
                        pass


while time.time() - start < budget and not os.path.exists(os.path.join(D, "STOP")):
    now = time.time()
    out = subprocess.run(["ps", "-axo", "pid,ppid,pgid,stat,etime,pcpu,rss,command"],
                         capture_output=True, text=True).stdout
    keep = [ln for ln in out.splitlines()
            if ("PID" in ln or "python" in ln.lower() or "hermes" in ln) and "watch.py" not in ln]
    psf.write(f"=== {now:.1f} (+{now - start:.0f}s)\n" + "\n".join(keep) + "\n")
    if now >= next_dump:
        pids = []
        for marker in os.listdir(os.path.join(D, "reg")):
            pid = int(marker)
            if pid == os.getpid():
                continue
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
            if "python" not in cmd.lower():
                os.unlink(os.path.join(D, "reg", marker))
                continue
            try:
                os.kill(pid, signal.SIGUSR2)
                pids.append(pid)
            except ProcessLookupError:
                os.unlink(os.path.join(D, "reg", marker))
        if pids:
            res = subprocess.run(["lsof", "-nP", "-a", "-p", ",".join(map(str, pids)), "-i", "-U"],
                                 capture_output=True, text=True)
            lsf.write(f"=== {now:.1f} (+{now - start:.0f}s) pids={pids}\n{res.stdout}\n")
        next_dump = now + 30
    snapshot()
    time.sleep(15)
snapshot()
