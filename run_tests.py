#!/usr/bin/env python3
"""
RedSlang regression suite.
usage:  python run_tests.py [path/to/runtime-executable]

Compiles and runs every .rsl test in this folder inside a scratch directory
and checks the contract of the 1.1 toolchain.  Exit code 0 = all passed.
Build the runtime first:
    Linux:   gcc -O2 -pthread -o redslang redslang_runtime.c -lm
    Windows: gcc -O2 -o redslang.exe redslang_runtime.c -lwinmm
"""
import csv, glob, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
EXE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    HERE, "redslang.exe" if os.name == "nt" else "redslang")
EXE = os.path.abspath(EXE)
_py  = os.path.join(HERE, "redslang_compiler.py")
_exe = os.path.join(HERE, "redslang_compiler.exe")
# prefer the .py; fall back to the frozen compiler .exe if that is all there is
COMPILER_CMD = [sys.executable, _py] if os.path.exists(_py) else [_exe]

passed = failed = 0
def check(name, cond, detail=""):
    global passed, failed
    if cond: passed += 1; print(f"  PASS  {name}")
    else:    failed += 1; print(f"  FAIL  {name}  {detail}")

def compile_rsl(work, rsl):
    src = os.path.join(HERE, rsl)
    if not os.path.exists(src): src = os.path.join(HERE, "examples", rsl)
    shutil.copy(src, work)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    r = subprocess.run(COMPILER_CMD + [rsl], cwd=work, capture_output=True, env=env,
                       text=True, encoding="utf-8", errors="replace")
    return r, os.path.join(work, rsl.replace(".rsl", ".rslc"))

def run_rslc(work, rslc):
    return subprocess.run([EXE, os.path.basename(rslc)], cwd=work, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")

def tsv_rows(work, name="redslang_log.tsv"):
    with open(os.path.join(work, name), encoding="utf-8") as f:
        return [l.rstrip("\n").split("\t") for l in f][1:]

def csv_aligned(path):
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    return all(len(r) == len(rows[0]) for r in rows), rows

def common(work, label, p):
    rows = tsv_rows(work)
    check(f"{label}: run completes (exit 0)", p.returncode == 0, p.stderr[-200:])
    check(f"{label}: first row is RUN_INFO", rows[0][1] == "RUN_INFO")
    check(f"{label}: EXP_END is the last row", rows[-1][1] == "EXP_END", str(rows[-1][:3]))
    info = dict(kv.split("=", 1) for kv in rows[0][2:])
    check(f"{label}: RUN_INFO has run id, wall clock, versions, hash",
          all(k in info for k in ("run_id", "wall_utc_us", "wall_epoch_offset_us",
                                  "runtime", "bytecode", "rslc_fnv1a")))
    check(f"{label}: unique per-run log file kept",
          os.path.exists(os.path.join(work, f"redslang_log_{info['run_id']}.tsv")))
    return rows

with tempfile.TemporaryDirectory() as work:
    print("== fixes_test.rsl")
    r, rslc = compile_rsl(work, "fixes_test.rsl")
    check("compiles", r.returncode == 0, r.stdout[-300:] + r.stderr[-300:])
    if r.returncode != 0:
        print("\nStopping: the compiler failed. If you see a UnicodeEncodeError, your "
              "redslang_compiler.exe is an old build - rebuild it from the latest "
              "redslang_compiler.py (pyinstaller --onefile --name redslang_compiler "
              "redslang_compiler.py), or put redslang_compiler.py in this folder.")
        sys.exit(1)
    check("compiler prints version", "compiler v1.1" in r.stdout)
    check("unknown SETTINGS key warned", "BOGUS_KEY" in r.stdout)
    check("trigger-in-LP warning", "hardware timing is not protected" in r.stdout)
    check("priority-inversion warning", "priority inversion" in r.stdout)
    check("500us deadline survives (not 0ms)", "500us" in r.stdout)
    p = run_rslc(work, rslc)
    rows = common(work, "fixes", p)
    ev = [x[1] for x in rows]
    check("multi-operator expressions", all(s in p.stdout for s in
          ["x = 22", "y = -3", "z = 2.5", "w = -8", "total = 13.5"]), p.stdout[:400])
    check("PAR_BEGIN / PAR_JOIN logged", "PAR_BEGIN" in ev and "PAR_JOIN" in ev)
    check("barrier after PAR_JOIN", ev.index("PAR_JOIN") < ev.index("BARRIER"))
    ok, crows = csv_aligned(os.path.join(work, "fixes_results.csv"))
    check("CSV header aligned with data", ok)
    check("CSV has run_id column", crows[0][0] == "run_id")
    check("no deadline violations (hold time is not latency)",
          "DEADLINE_VIOLATION" not in ev)
    # DEV_START must begin while DISP_SHOW is still held (real parallelism)
    t = {x[1]: int(x[0]) for x in rows if x[1] in ("DISP_SHOW", "DEV_START")}
    hide = next(int(x[0]) for x in rows if x[1] == "DISP_HIDE_AUTO")
    check("parallel branch started during the other branch's hold", t["DEV_START"] < hide)

    # two runs -> two logs
    time_a = len(glob.glob(os.path.join(work, "redslang_log_*.tsv")))
    import time; time.sleep(0.01)
    run_rslc(work, rslc)
    time_b = len(glob.glob(os.path.join(work, "redslang_log_*.tsv")))
    check("second run does not overwrite the first log", time_b == time_a + 1)
    # CSV header change -> rotated, not misaligned
    with open(os.path.join(work, "fixes_results.csv"), "w") as f: f.write("old,header\n1,2\n")
    run_rslc(work, rslc)
    check("mismatched CSV rotated to .old-*", glob.glob(os.path.join(work, "fixes_results.csv.old-*")) != [])
    ok, _ = csv_aligned(os.path.join(work, "fixes_results.csv"))
    check("CSV aligned after rotation", ok)

    # version mismatch refused
    bad = os.path.join(work, "old.rslc")
    data = bytearray(open(rslc, "rb").read()); data[7] = 0      # minor 1 -> 0
    open(bad, "wb").write(data)
    p = subprocess.run([EXE, "old.rslc"], cwd=work, capture_output=True, text=True)
    check("runtime rejects bytecode 1.0", p.returncode != 0 and "not supported" in p.stderr)

with tempfile.TemporaryDirectory() as work:
    print("== edge_case_test.rsl")
    r, rslc = compile_rsl(work, "edge_case_test.rsl")
    check("compiles", r.returncode == 0, r.stdout[-300:])
    p = run_rslc(work, rslc)
    rows = common(work, "edge", p)
    ev = [x[1] for x in rows]
    check("async rows tagged", any(x[-1].endswith("~async") for x in rows))
    check("parallel group ran", "PAR_JOIN" in ev)
    check("EC-07 barrier inherits explicit SCHEDULE",
          "BARRIER" in r.stdout and "REALTIME   2ms        explicit   {'thread_count': 2}" in r.stdout)
    for c in glob.glob(os.path.join(work, "*.csv")):
        ok, _ = csv_aligned(c)
        check(f"{os.path.basename(c)} aligned", ok)

with tempfile.TemporaryDirectory() as work:
    print("== schedule_dual_test.rsl")
    r, rslc = compile_rsl(work, "schedule_dual_test.rsl")
    check("compiles", r.returncode == 0, r.stdout[-300:])
    common(work, "dual", run_rslc(work, rslc))

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
