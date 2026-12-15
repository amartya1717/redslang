"""
awip_c_analyze.py
Runs AWIP on sample.c using:
  - CDetector        (C-specific Layer 1, this repo)
  - AWIPAssembler    (universal Layer 2, from redslang_compiler.py)
  - CAWIP_PostPass   (C Layer 3 if-chain merge, from redslang_compiler.py)

Then reports node counts and compares against a Clang AST baseline that is
MEASURED from the same file (clang -fsyntax-only -Xclang -ast-dump, nodes whose
source is the analysed file only; header declarations are excluded).

If clang is not installed, pass --baseline N (and --baseline-depth D) explicitly.
No expected value is hard-coded and no result is declared PASS/FAIL against a
target: this script reports numbers. Structural checks live in test_awip_c.py.

Note: the comparison is block-level (AWIP) against expression-level (Clang);
see the paper's granularity caveat.
"""

import sys
import os
import json
import re
import shutil
import subprocess
import argparse

# ── Import shared assembler from redslang_compiler ────────────
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + '/..')
from redslang_compiler import AWIPAssembler, CAWIP_PostPass, Node

# ── Import C Layer 1 ──────────────────────────────────────────
from awip_c_detector import CDetector


def clang_baseline(path):
    """Return (nodes, max_depth, plumbing_nodes) for nodes of `path` in the Clang
    AST, or None if clang is unavailable. Depth: TU children = 1."""
    exe = shutil.which('clang') or shutil.which('clang-18') or shutil.which('clang-17')
    if not exe:
        return None
    r = subprocess.run([exe, '-fsyntax-only', '-fno-color-diagnostics', '-Xclang',
                        '-ast-dump', path], capture_output=True, text=True)
    base = os.path.basename(path)
    in_main, nodes, depth_max, plumbing = False, 0, 0, 0
    for ln in r.stdout.splitlines():
        mm = re.match(r'^([ |`\-]*)([A-Za-z]\w*)', ln)
        if not mm:
            continue
        prefix, name = mm.group(1), mm.group(2)
        if name == 'TranslationUnitDecl':
            continue
        depth = len(prefix) // 2
        if depth == 1:  # top-level declaration: decides which file we are in
            if base in ln:
                in_main = True
            elif re.search(r'<(?:[^>]*[\\/])?[^>:]+\.\w+:\d+', ln) or '<<invalid sloc>>' in ln or '<built-in>' in ln or '<scratch space>' in ln:
                in_main = False
        if in_main:
            nodes += 1
            depth_max = max(depth_max, depth)
            if name in ('ImplicitCastExpr', 'DeclRefExpr', 'IntegerLiteral'):
                plumbing += 1
    return nodes, depth_max, plumbing


def count_nodes(node: Node) -> int:
    return 1 + sum(count_nodes(c) for c in node.children)

def collect_kinds(node: Node, kinds: dict):
    kinds[node.kind] = kinds.get(node.kind, 0) + 1
    for c in node.children:
        collect_kinds(c, kinds)

def max_depth(node: Node, depth: int = 0) -> int:
    if not node.children:
        return depth
    return max(max_depth(c, depth + 1) for c in node.children)

def print_tree(node: Node, indent: int = 0):
    meta_str = ''
    if node.meta:
        key = next(iter(node.meta))
        meta_str = f" [{key}={str(node.meta[key])[:30]}]"
    print(f"{'  ' * indent}{node.kind}{meta_str}  span={node.span}")
    for c in node.children:
        print_tree(c, indent + 1)

def run(path: str, baseline=None, baseline_depth=None):
    with open(path, 'r') as f:
        lines = f.readlines()

    print(f"Source: {path}  ({len(lines)} lines)")
    print("=" * 60)

    # ── Layer 1: C Unit Detection ─────────────────────────────
    detector = CDetector()
    units = detector.detect(lines)
    print(f"\n[Layer 1] {len(units)} units detected")
    for u in units:
        print(f"  {u.kind:<12} line={u.start:<4} weight={u.weight}  {u.meta}")

    # ── Layer 2: Universal Assembler ──────────────────────────
    assembler = AWIPAssembler()
    root = assembler.build(units, len(lines), root_kind="program")

    # ── Layer 3: C Post-pass (if-chain merge) ─────────────────
    post = CAWIP_PostPass()
    root = post.apply(root)

    # ── Analysis ──────────────────────────────────────────────
    total = count_nodes(root)
    depth = max_depth(root)
    kinds = {}
    collect_kinds(root, kinds)

    plumbing = None
    if baseline is None:
        res = clang_baseline(path)
        if res:
            baseline, baseline_depth, plumbing = res
    if baseline:
        reduction = (baseline - total) / baseline * 100

    print(f"\n[Layer 2+3] Intention Tree")
    print_tree(root)

    print(f"\n{'=' * 60}")
    print(f"AWIP NODE REDUCTION REPORT")
    print(f"{'=' * 60}")
    if baseline:
        print(f"  Clang AST nodes (measured):  {baseline}  (max depth {baseline_depth})")
        if plumbing is not None:
            print(f"  of which cast/ref/literal:   {plumbing} ({plumbing / baseline * 100:.0f}%)")
    else:
        print("  Clang AST baseline unavailable (install clang or pass --baseline N)")
    print(f"  AWIP nodes:                  {total}")
    if baseline:
        print(f"  Reduction:                   {reduction:.1f}%")
    print(f"  Max tree depth:              {depth}  (root = 0)")
    print(f"\n  Node type breakdown:")
    for k, v in sorted(kinds.items(), key=lambda x: -x[1]):
        print(f"    {k:<20} {v}")
    print(f"\n  Caveat: AWIP is block-level; Clang is expression-level.")
    print(f"{'=' * 60}")

    # Save tree as JSON
    out_path = path.replace('.c', '.awip.json')
    with open(out_path, 'w') as f:
        json.dump(root.to_dict(), f, indent=2)
    print(f"\n  Tree saved: {out_path}")

if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('src', nargs='?', default='sample.c')
    ap.add_argument('--baseline', type=int, default=None, help='Clang node count if clang is unavailable')
    ap.add_argument('--baseline-depth', type=int, default=None)
    a = ap.parse_args()
    run(a.src, a.baseline, a.baseline_depth)
