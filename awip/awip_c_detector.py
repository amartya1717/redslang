"""
awip_c_detector.py
AWIP Layer 1 — C Unit Detector

Same architecture as RedSlangDetector:
  - Produces flat Unit list with kind, start, end, weight, meta
  - Feeds into the universal AWIPAssembler (Layer 2)
  - Followed by CAWIP_PostPass (Layer 3) for if-chain merging

Weight table (attribute capacity):
  1  — single value:         include, return, atomic statement
  2  — name + value:         call, decl (simple)
  3  — id + multiple params: decl (with init), assignment
  4  — block capacity:       if, else, while, for
  5  — parallel group:       (not used in C)
  6  — step:                 (not used in C)
  7  — named block:          function definition
  8  — program scope:        (root, assigned by assembler)
"""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import List, Optional, Tuple, Dict
import re

WEIGHT: Dict[str, int] = {
    "include":   1,
    "return":    1,
    "atomic":    1,       # standalone expression statement
    "call":      2,       # function call statement
    "decl":      3,       # variable declaration
    "typedef":   3,       # typedef / struct def
    "if":        4,
    "else":      4,
    "elseif":    4,
    "while":     4,
    "for":       4,
    "function":  7,
}

@dataclass
class Unit:
    kind:   str
    start:  int
    end:    Optional[int] = None
    meta:   dict = field(default_factory=dict)
    weight: int  = 0


class CDetector:
    """
    Scans C source line by line.
    Tracks brace depth to assign span ends to block constructs.
    Produces a flat list of Units compatible with AWIPAssembler.
    """

    def __init__(self):
        self.units: List[Unit] = []
        self.stack: List[Unit] = []   # open scope stack
        self._brace_depth = 0

    def detect(self, lines: List[str]) -> List[Unit]:
        self.units = []
        self.stack = []
        self._brace_depth = 0

        for i, raw in enumerate(lines, start=1):
            line = self._clean(raw)
            if not line:
                continue
            self._scan_line(line, i, raw)

        # close any unclosed scopes at EOF
        last = len(lines)
        for u in self.stack:
            u.end = last

        return self.units

    # ── internal ──────────────────────────────────────────────

    def _clean(self, raw: str) -> str:
        line = raw.strip()
        # strip inline comments
        if '//' in line:
            line = line[:line.index('//')].strip()
        return line

    def _push(self, kind: str, start: int, meta: dict = None):
        u = Unit(kind, start, None, meta or {}, WEIGHT[kind])
        self.stack.append(u)
        self.units.append(u)

    def _pop(self, end: int) -> Optional[Unit]:
        if self.stack:
            u = self.stack.pop()
            u.end = end
            return u
        return None

    def _emit(self, kind: str, line: int, meta: dict = None):
        u = Unit(kind, line, line, meta or {}, WEIGHT[kind])
        self.units.append(u)

    def _scan_line(self, line: str, i: int, raw: str):

        # ── Preprocessor ──────────────────────────────────────
        if line.startswith('#include'):
            self._emit('include', i, {'path': line.split(None, 1)[1] if ' ' in line else ''})
            return

        if line.startswith('#define') or line.startswith('#pragma'):
            self._emit('atomic', i, {'raw': line})
            return

        # ── Typedef / struct definition ───────────────────────
        if re.match(r'^typedef\b', line):
            self._push('typedef', i, {'raw': line})
            if '{' in line:
                self._brace_depth += 1
            return

        # } Student; or }; — closes typedef
        if re.match(r'^}\s*\w*\s*;', line):
            if self.stack and self.stack[-1].kind == 'typedef':
                self._pop(i)
                self._brace_depth = max(0, self._brace_depth - 1)
            return

        # ── Closing brace — may close a scope ────────────────
        if line == '}' or line == '};':
            self._brace_depth -= 1
            if self.stack:
                top = self.stack[-1]
                # close scope when brace depth returns to level before it opened
                if top.kind in ('function', 'if', 'else', 'elseif',
                                'while', 'for', 'typedef'):
                    self._pop(i)
            return

        # ── Function definition ───────────────────────────────
        # Matches: return_type name(...) {
        m = re.match(r'^(\w[\w\s\*]*)\s+(\w+)\s*\(([^)]*)\)\s*\{?\s*$', line)
        if m and not self._is_control(line) and not self._is_call(line):
            ret  = m.group(1).strip()
            name = m.group(2)
            params = m.group(3).strip()
            # exclude if it looks like a variable declaration
            if ret not in ('return', 'if', 'while', 'for', 'else'):
                self._push('function', i, {'name': name, 'return': ret, 'params': params})
                if '{' in line:
                    self._brace_depth += 1
                return

        # ── Control flow ──────────────────────────────────────
        # if (...)  {
        m = re.match(r'^if\s*\((.+?)\)\s*\{?\s*$', line)
        if m:
            self._push('if', i, {'condition': m.group(1).strip()})
            if '{' in line:
                self._brace_depth += 1
            return

        # } else if (...) {  or  else if (...) {
        m = re.match(r'^(?:}\s*)?else\s+if\s*\((.+?)\)\s*\{?\s*$', line)
        if m:
            # close previous if/elseif
            if self.stack and self.stack[-1].kind in ('if', 'elseif'):
                self._pop(i - 1)
            self._push('elseif', i, {'condition': m.group(1).strip()})
            if '{' in line:
                self._brace_depth += 1
            return

        # } else {  or  else {
        if re.match(r'^(?:}\s*)?else\s*\{?\s*$', line):
            if self.stack and self.stack[-1].kind in ('if', 'elseif'):
                self._pop(i - 1)
            self._push('else', i, {})
            if '{' in line:
                self._brace_depth += 1
            return

        # while (...) {
        m = re.match(r'^while\s*\((.+?)\)\s*\{?\s*$', line)
        if m:
            self._push('while', i, {'condition': m.group(1).strip()})
            if '{' in line:
                self._brace_depth += 1
            return

        # for (...) {
        m = re.match(r'^for\s*\((.+?)\)\s*\{?\s*$', line)
        if m:
            self._push('for', i, {'header': m.group(1).strip()})
            if '{' in line:
                self._brace_depth += 1
            return

        # Opening brace alone
        if line == '{':
            self._brace_depth += 1
            return

        # ── return statement ──────────────────────────────────
        if re.match(r'^return\b', line):
            val = line[6:].strip().rstrip(';')
            self._emit('return', i, {'value': val})
            return

        # ── Variable declaration ──────────────────────────────
        # int x = ...; or Type name[...] = ...;
        m = re.match(r'^((?:int|float|double|char|long|short|unsigned|void|Student|struct\s+\w+)'
                     r'(?:\s*\*)?)\s+(\w+)', line)
        if m and not self._is_control(line):
            typ  = m.group(1).strip()
            name = m.group(2)
            init = ''
            if '=' in line:
                init = line.split('=', 1)[1].strip().rstrip(';')
            self._emit('decl', i, {'type': typ, 'name': name, 'init': init})
            return

        # ── Function call statement ───────────────────────────
        m = re.match(r'^(\w+)\s*\(', line)
        if m and line.rstrip().endswith(';'):
            self._emit('call', i, {'name': m.group(1), 'raw': line})
            return

        # ── Assignment / expression statement ─────────────────
        if line.endswith(';') and not self._is_control(line):
            self._emit('atomic', i, {'raw': line})

    def _is_control(self, line: str) -> bool:
        return bool(re.match(r'^(if|else|while|for|switch|return|typedef)\b', line))

    def _is_call(self, line: str) -> bool:
        """True if line looks like a call statement not a definition."""
        return bool(re.match(r'^\w+\s*\(', line) and line.rstrip().endswith(';'))
