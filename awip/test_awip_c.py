"""Deterministic structural checks for the AWIP-C pipeline on sample.c.
Run: python test_awip_c.py   (needs redslang_compiler.py one directory up or on PYTHONPATH)"""
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, '..'))
from redslang_compiler import AWIPAssembler, CAWIP_PostPass
from awip_c_detector import CDetector

def walk(n, d=0):
    yield n, d
    for c in n.children:
        yield from walk(c, d + 1)

lines = open(os.path.join(HERE, 'sample.c')).readlines()
root = CAWIP_PostPass().apply(AWIPAssembler().build(CDetector().detect(lines), len(lines), root_kind="program"))
nodes = list(walk(root))
kinds = {}
for n, _ in nodes: kinds[n.kind] = kinds.get(n.kind, 0) + 1
fails = []
def check(c, m):
    print(("ok   " if c else "FAIL ") + m)
    if not c: fails.append(m)
check(len(nodes) == 34, f"34 nodes (got {len(nodes)})")
check(kinds.get('if_chain') == 2, f"2 if_chain (got {kinds.get('if_chain')})")
check(kinds.get('branch') == 6, f"6 branch nodes (got {kinds.get('branch')})")
check(max(d for _, d in nodes) == 4, "max depth 4")
# regression for the strict-containment bug: a one-line child on the last line of a branch must nest
check(any(c.kind == 'return' for n, _ in nodes if n.kind == 'branch' for c in n.children),
      "a return is nested under a branch")
sys.exit(1 if fails else 0)
