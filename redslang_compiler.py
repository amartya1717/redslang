#!/usr/bin/env python3
# RedSlang Compiler — Single File Bundle
# Contains: Layer 1 (AWIP-RSL) + Layer 2/3 (Assembler) + BAIR + Bytecode Emitter
# Compile:  pyinstaller --onefile --name redslang_compiler redslang_compiler_merged.py

from __future__ import annotations
from dataclasses import dataclass
from dataclasses import dataclass, field
from typing import List, Dict, Any
from typing import List, Optional, Dict, Any
from typing import List, Optional, Tuple, Dict
from typing import List, Tuple, Optional
import json
import os
import re
import struct
import sys


# ────────────────────────────────────────────────────────────
# AWIP Layer 1 — RedSlang Unit Detector
# ────────────────────────────────────────────────────────────

# redslang_layer1.py
# AWIP Layer 1 — RedSlang Unit Detector
#
# Responsibility:
#   Scan RedSlang source lines and produce a flat list of Units.
#   Each Unit has: kind, start line, end line, weight, meta.
#
# Does NOT build the tree — that is Layer 2 (build_tree), unchanged from AWIP-C.
# Does NOT normalize parallel groups — that is Layer 3 (post-pass), applied after.
#
# Weight rule: attribute capacity (how much a construct can hold)
#   The more a construct can bind, the heavier it is.
#   Lightest constructs resolve first → checkpoint → heavier ones claim them.


# ─────────────────────────────────────────────
#  Weight Table — by attribute capacity
# ─────────────────────────────────────────────
WEIGHT: Dict[str, int] = {
    # Single value — minimum capacity
    "print":        1,
    "note":         1,
    "trigger":      1,

    # Name + single value
    "wait":         2,
    "hide":         2,
    "stop":         2,
    "check":        2,
    "show_response":2,

    # Id + multiple params
    "set":          3,
    "show":         3,
    "play":         3,
    "start":        3,
    "measure":      3,
    "calibrate":    3,
    "clean":        3,
    "log":          3,
    "run_task":     3,

    # Block capacity — condition/count + arbitrary block
    "if":           4,
    "else":         4,
    "if_end":       4,
    "repeat":       4,
    "repeat_end":   4,
    "repeat_until": 4,
    "repeat_until_end": 4,
    "for_each":     4,
    "for_end":      4,

    # Parallel group — multiple actions + barrier semantics
    "parallel":     5,

    # Step — one 'then' block, holds multiple actions/parallels
    "step":         6,

    # Task — holds multiple steps + name + metadata
    "task":         7,

    # Experiment — holds everything
    "run_exp":      8,

    # Root
    "program":      9,

    # Scheduler directives — resolved at compile time, not runtime
    "settings":          2,
    "settings_kv":       2,
    "schedule_directive":2,
}

# ─────────────────────────────────────────────
#  Unit — same structure as AWIP-C for Layer 2 compatibility
# ─────────────────────────────────────────────
@dataclass
class Unit:
    kind:   str
    start:  int
    end:    Optional[int] = None
    meta:   dict = field(default_factory=dict)
    weight: int  = 0


# ─────────────────────────────────────────────
#  Layer 1: RedSlang Unit Detector
# ─────────────────────────────────────────────
class RedSlangDetector:
    """
    Scans RedSlang source line by line.
    Produces a flat list of Units with spans and weights.

    Scope rules:
      TASK name:        opens task scope
      ENDTASK           closes task scope
      RUN_EXP:          opens run_exp scope
      ENDRUN_EXP        closes run_exp scope
      IF ... THEN       opens if scope
      ELSE              closes if, opens else scope
      ENDIF             closes if/else scope
      REPEAT n TIMES    opens repeat scope
      ENDREPEAT         closes repeat scope
      FOR EACH x IN     opens for_each scope
      ENDFOR            closes for_each scope

    Step detection:
      'then' is a step boundary — it closes the current step and opens a new one.
      Steps are implicit spans between 'then' markers within a TASK.

    Parallel detection:
      'and' within a step line splits actions into a parallel group.
      Handled as a post-pass in Layer 3 — Layer 1 just emits the raw actions.
    """

    def __init__(self):
        self.units: List[Unit] = []
        self.stack: List[Unit] = []   # open scope stack
        self._step_start: Optional[int] = None   # tracks current step boundary

    def detect(self, lines: List[str]) -> List[Unit]:
        self.units = []
        self.stack = []
        self._step_start = None

        for i, raw in enumerate(lines, start=1):
            line = self._clean(raw)
            if not line:
                continue
            self._scan_line(line, i)

        # close any unclosed scopes at EOF
        last = len(lines)
        for u in self.stack:
            u.end = last

        # close any open step
        if self._step_start is not None:
            self._close_step(last)

        return self.units

    # ── internal ──────────────────────────────

    def _clean(self, raw: str) -> str:
        """Strip whitespace and inline comments."""
        line = raw.strip()
        if '#' in line:
            line = line[:line.index('#')].strip()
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
        """Emit a single-line atomic unit."""
        u = Unit(kind, line, line, meta or {}, WEIGHT[kind])
        self.units.append(u)

    def _open_step(self, line_no: int):
        self._step_start = line_no

    def _close_step(self, line_no: int):
        if self._step_start is not None:
            u = Unit("step", self._step_start, line_no, {}, WEIGHT["step"])
            self.units.append(u)
            self._step_start = None

    def _scan_line(self, line: str, i: int):
        u = line.upper()

        # ── Structural openers/closers ─────────────────────────────

        # TASK name:
        m = re.match(r'^TASK\s+(\w+)\s*:', line, re.IGNORECASE)
        if m:
            self._push("task", i, {"name": m.group(1)})
            self._open_step(i + 1)   # first step starts after TASK line
            return

        # ENDTASK
        if re.match(r'^ENDTASK\b', line, re.IGNORECASE):
            self._close_step(i - 1)
            self._pop(i)
            return

        # RUN_EXP:
        if re.match(r'^RUN_EXP\s*:', line, re.IGNORECASE):
            self._push("run_exp", i, {})
            return

        # ENDRUN_EXP
        if re.match(r'^ENDRUN_EXP\b', line, re.IGNORECASE):
            self._pop(i)
            return

        # SETTINGS block opener
        if re.match(r'^SETTINGS$', line, re.IGNORECASE):
            self._push("settings", i, {})
            return

        # ENDSETTINGS
        if re.match(r'^ENDSETTINGS$', line, re.IGNORECASE):
            self._pop(i)
            return

        # SETTINGS key-value lines — DEFAULT_PRIORITY, LOG_RESOLUTION, DISPLAY_MODE
        in_settings = bool(self.stack) and self.stack[-1].kind == "settings"
        m = re.match(r'^(\w+)\s*:\s*(\w+)$', line, re.IGNORECASE) if in_settings else None
        if m:
            self._emit("settings_kv", i, {
                "key":   m.group(1).upper(),
                "value": m.group(2).upper()
            })
            return

        # SCHEDULE(priority, deadline) — task-level scheduling directive
        # Valid inside TASK blocks. priority = RTP|HP|MP|LP, deadline = Xms|Xus|Xs
        m = re.match(r'^SCHEDULE\s*\(\s*(RTP|HP|MP|LP)\s*,\s*(\d+)(ms|us|s)\s*\)$',
                     line, re.IGNORECASE)
        if m:
            pri   = m.group(1).upper()
            value = int(m.group(2))
            unit  = m.group(3).lower()
            # Normalise to microseconds internally
            if unit == "ms": deadline_us = value * 1000
            elif unit == "s": deadline_us = value * 1_000_000
            else:             deadline_us = value  # already us
            if deadline_us > 0xFFFFFFFF:
                raise ValueError(
                    f"line {i+1}: SCHEDULE deadline {value}{unit} exceeds the "
                    f"maximum of 4294967295us (~71 minutes)")
            self._emit("schedule_directive", i, {
                "priority":    pri,
                "deadline_us": deadline_us,
                "deadline_ms": deadline_us / 1000.0
            })
            return

        # SCHEDULE(priority) — no deadline, use class default
        m = re.match(r'^SCHEDULE\s*\(\s*(RTP|HP|MP|LP)\s*\)$', line, re.IGNORECASE)
        if m:
            pri = m.group(1).upper()
            defaults = {"RTP": 2000, "HP": 16000, "MP": 100000, "LP": 0}
            self._emit("schedule_directive", i, {
                "priority":    pri,
                "deadline_us": defaults[pri],
                "deadline_ms": defaults[pri] / 1000.0
            })
            return

        # IF condition THEN
        m = re.match(r'^IF\s+(.+?)\s+THEN$', line, re.IGNORECASE)
        if m:
            self._push("if", i, {"condition": m.group(1)})
            return

        # ELSE
        if re.match(r'^ELSE$', line, re.IGNORECASE):
            self._pop(i)             # close the IF
            self._push("else", i, {})
            return

        # ENDIF
        if re.match(r'^ENDIF$', line, re.IGNORECASE):
            self._pop(i)
            self._emit("if_end", i, {})
            return

        # REPEAT n TIMES
        m = re.match(r'^REPEAT\s+(\d+)\s+TIMES$', line, re.IGNORECASE)
        if m:
            self._push("repeat", i, {"count": int(m.group(1))})
            return

        # ENDREPEAT
        # REPEAT UNTIL condition
        m = re.match(r'^REPEAT\s+UNTIL\s+(.+)$', line, re.IGNORECASE)
        if m:
            condition = m.group(1).strip()
            parsed = self._parse_condition(condition)
            self._push("repeat_until", i, {"condition": condition, "condition_parsed": parsed})
            return

        # ENDREPEAT — closes either REPEAT N TIMES or REPEAT UNTIL
        if re.match(r'^ENDREPEAT$', line, re.IGNORECASE):
            top = self.stack[-1] if self.stack else None
            if top and top.kind == "repeat_until":
                self._pop(i)
                self._emit("repeat_until_end", i, {})
            else:
                self._pop(i)
                self._emit("repeat_end", i, {})
            return

        # FOR EACH var IN [...]
        m = re.match(r'^FOR\s+EACH\s+(\w+)\s+IN\s+\[(.+?)\]$', line, re.IGNORECASE)
        if m:
            items = [x.strip() for x in m.group(2).split(',')]
            self._push("for_each", i, {"var": m.group(1), "items": items})
            return

        # ENDFOR
        if re.match(r'^ENDFOR$', line, re.IGNORECASE):
            self._pop(i)
            self._emit("for_end", i, {})
            return

        # ── Step boundary ──────────────────────────────────────────

        # 'then' closes current step and opens a new one
        if re.match(r'^then$', line, re.IGNORECASE):
            self._close_step(i - 1)
            self._open_step(i + 1)
            return

        # ── RUN_EXP body ───────────────────────────────────────────

        # REPEAT taskname FOR n  (experiment-level repeat)
        m = re.match(r'^REPEAT\s+(\w+)\s+FOR\s+(\d+)$', line, re.IGNORECASE)
        if m:
            self._emit("repeat", i, {"target": m.group(1), "count": int(m.group(2))})
            return

        # RUN taskname
        m = re.match(r'^RUN\s+(\w+)$', line, re.IGNORECASE)
        if m:
            self._emit("run_task", i, {"target": m.group(1)})
            return

        # LOG var1, var2, ...
        m = re.match(r'^LOG\s+(.+)$', line, re.IGNORECASE)
        if m:
            vars_ = [v.strip() for v in m.group(1).split(',')]
            self._emit("log", i, {"vars": vars_})
            return

        # ── Action atomics ─────────────────────────────────────────
        # These are split on 'and' by Layer 3 into parallel groups.
        # Layer 1 detects the whole line first, then marks parallel if needed.

        # Lines containing 'and' — emit as raw line, Layer 3 will split
        # Only trigger if 'and' appears outside of a quoted string
        # Quick check: if the line starts with Print/Note it's a string literal line
        _is_string_line = re.match(r'^(Print|Note)\s+', line, re.IGNORECASE)
        if not _is_string_line and re.search(r'\band\b', line, re.IGNORECASE):
            parts = re.split(r'\band\b', line, flags=re.IGNORECASE)
            first = len(self.units)
            for part in parts:
                self._scan_action(part.strip(), i)
            # count the units that were REALLY emitted (a part may not match)
            n_actions = len(self.units) - first
            if n_actions >= 2:
                u = Unit("parallel", i, i, {"action_count": n_actions}, WEIGHT["parallel"])
                self.units.append(u)
            return

        # Single action line
        self._scan_action(line, i)

    def _parse_condition(self, condition: str) -> dict:
        c = condition.strip()
        m = re.match(r'^(\w+)\s+IS\s+above\s+(\w+)$', c, re.IGNORECASE)
        if m: return {"left": m.group(1), "op": ">", "right": m.group(2)}
        m = re.match(r'^(\w+)\s+IS\s+below\s+(\w+)$', c, re.IGNORECASE)
        if m: return {"left": m.group(1), "op": "<", "right": m.group(2)}
        m = re.match(r'^(\w+)\s+IS\s+(\w+)$', c, re.IGNORECASE)
        if m: return {"left": m.group(1), "op": "==", "right": m.group(2)}
        return {"raw": condition}

    def _scan_action(self, line: str, i: int):
        """Detect a single atomic action and emit it."""

        # SHOW image 'x.png' for Nms
        m = re.match(r"^Show\s+image\s+'(.+?)'\s+for\s+(\d+)ms$", line, re.IGNORECASE)
        if m:
            self._emit("show", i, {"asset": m.group(1), "duration_ms": int(m.group(2))})
            return

        # SHOW response
        if re.match(r'^Show\s+response$', line, re.IGNORECASE):
            self._emit("show_response", i, {})
            return

        # HIDE 'x.png'
        m = re.match(r"^Hide\s+'(.+?)'$", line, re.IGNORECASE)
        if m:
            self._emit("hide", i, {"asset": m.group(1)})
            return

        # PLAY 'file.wav'
        m = re.match(r"^Play\s+'(.+?)'$", line, re.IGNORECASE)
        if m:
            self._emit("play", i, {"asset": m.group(1)})
            return

        # START device 'id' WITH params  OR  START device 'id' for Xml (legacy)
        m = re.match(r"^Start\s+device\s+'(.+?)'\s+(?:WITH\s+volume:\s*(\d+(?:\.\d+)?)(\w+)|for\s+(\d+(?:\.\d+)?)ml)$",
                     line, re.IGNORECASE)
        if m:
            vol = float(m.group(2) or m.group(4))
            self._emit("start", i, {"device_id": m.group(1), "volume_ml": vol})
            return

        # STOP device 'id'
        m = re.match(r"^Stop\s+device\s+'(.+?)'$", line, re.IGNORECASE)
        if m:
            self._emit("stop", i, {"device_id": m.group(1)})
            return

        # MEASURE FROM 'device' SAVE AS varname
        m = re.match(r"^Measure\s+from\s+'(.+?)'\s+save\s+as\s+(\w+)$", line, re.IGNORECASE)
        if m:
            self._emit("measure", i, {"device_id": m.group(1), "save_as": m.group(2)})
            return

        # CALIBRATE 'device'
        m = re.match(r"^Calibrate\s+'(.+?)'$", line, re.IGNORECASE)
        if m:
            self._emit("calibrate", i, {"device_id": m.group(1)})
            return

        # CLEAN 'device'
        m = re.match(r"^Clean\s+'(.+?)'$", line, re.IGNORECASE)
        if m:
            self._emit("clean", i, {"device_id": m.group(1)})
            return

        # WAIT Nms
        m = re.match(r'^Wait\s+(\d+)ms$', line, re.IGNORECASE)
        if m:
            self._emit("wait", i, {"duration_ms": int(m.group(1))})
            return

        # WAIT FOR response [TIMEOUT Nms]
        m = re.match(r'^Wait\s+for\s+response(?:\s+TIMEOUT\s+(\d+)ms)?$', line, re.IGNORECASE)
        if m:
            meta = {"event": "response"}
            if m.group(1):
                meta["timeout_ms"] = int(m.group(1))
            self._emit("wait", i, meta)
            return

        # WAIT FOR event
        m = re.match(r'^Wait\s+for\s+(\w+)$', line, re.IGNORECASE)
        if m:
            self._emit("wait", i, {"event": m.group(1)})
            return

        # CHECK
        if re.match(r'^Check$', line, re.IGNORECASE):
            self._emit("check", i, {})
            return

        # SET var TO value
        m = re.match(r'^Set\s+(\w+)\s+to\s+(.+)$', line, re.IGNORECASE)
        if m:
            self._emit("set", i, {"name": m.group(1), "value": m.group(2).strip()})
            return

        # PRINT value
        m = re.match(r'^Print\s+(.+)$', line, re.IGNORECASE)
        if m:
            self._emit("print", i, {"value": m.group(1).strip()})
            return

        # NOTE "message"
        m = re.match(r'^Note\s+(.+)$', line, re.IGNORECASE)
        if m:
            self._emit("note", i, {"message": m.group(1).strip()})
            return

        # SEND TRIGGER n
        m = re.match(r'^Send\s+trigger\s+(\d+)$', line, re.IGNORECASE)
        if m:
            self._emit("trigger", i, {"value": int(m.group(1))})
            return

        # EXPORT AS format TO 'path'
        m = re.match(r"^Export\s+as\s+(\w+)\s+to\s+'(.+?)'$", line, re.IGNORECASE)
        if m:
            self._emit("log", i, {"export_format": m.group(1), "export_path": m.group(2)})
            return

        # DEVICE declaration
        m = re.match(r"^Device\s+'(.+?)'\s+type\s+(\w+)\s+port\s+(.+)$", line, re.IGNORECASE)
        if m:
            self._emit("set", i, {
                "kind": "device_decl",
                "name": m.group(1),
                "type": m.group(2),
                "port": m.group(3).strip()
            })
            return

        # Unknown — don't silently drop, emit with raw text for debugging
        u = Unit("print", i, i, {"_unknown": True, "raw": line}, WEIGHT["print"])
        self.units.append(u)


# ─────────────────────────────────────────────
#  CLI — dump detected units for inspection
# ─────────────────────────────────────────────


# ────────────────────────────────────────────────────────────
# AWIP Layer 2+3 — Assembler + Post-pass
# ────────────────────────────────────────────────────────────

# awip_assembler.py
# AWIP Layer 2 — Language-Agnostic Weighted Span Assembler
#
# Extracted from the original AWIP-C parser.py
# Works identically for ANY language — C, RedSlang, or future targets.
#
# Input:  flat list of Unit objects (from any Layer 1 detector)
# Output: intention tree of Node objects
#
# Core algorithm:
#   1. Sort units by weight ascending (lightest first — bottom-up)
#   2. Place each unit as a Node
#   3. Determine children by span containment
#   4. Lighter nodes are already placed when heavier ones are processed
#      so each heavier node simply claims its already-resolved children
#   5. Result: a fully nested intention tree



# ─────────────────────────────────────────────
#  Node — universal intention tree node
#  Compatible with both AWIP-C and AWIP-RSL
# ─────────────────────────────────────────────

@dataclass
class Node:
    kind:     str
    span:     Tuple[int, int]
    meta:     dict
    children: List["Node"]

    def to_dict(self) -> dict:
        return {
            "kind":     self.kind,
            "span":     list(self.span),
            "meta":     self.meta,
            "children": [c.to_dict() for c in self.children],
        }


# ─────────────────────────────────────────────
#  Unit — input from any Layer 1 detector
#  (same structure as redslang_layer1.Unit
#   and parser.py Unit — compatible)
# ─────────────────────────────────────────────

@dataclass
class Unit:
    kind:   str
    start:  int
    end:    Optional[int] = None
    meta:   dict = field(default_factory=dict)
    weight: int  = 0


# ─────────────────────────────────────────────
#  AWIP Layer 2: Weighted Span Assembler
# ─────────────────────────────────────────────

class AWIPAssembler:
    """
    Language-agnostic tree assembler.

    Takes a flat list of Units (any language) and builds
    a nested intention tree using weighted span containment.

    Rules:
      - Units sorted by (weight, span_length, start) ascending
      - A Node is a child of another if its span is contained within it
      - Direct children only — no grandchildren at placement time
      - Lighter nodes resolve first → heavier nodes claim them as children
    """

    def build(self, units: List[Unit], total_lines: int,
              root_kind: str = "program") -> Node:

        # Sort ascending by weight → lightest resolve first
        def span_len(u: Unit) -> int:
            return (u.end or u.start) - u.start

        units_sorted = sorted(
            units,
            key=lambda u: (u.weight, span_len(u), u.start)
        )

        placed: List[Node] = []

        def contains(outer: Tuple[int,int], inner: Tuple[int,int]) -> bool:
            """
            True if inner span lies within outer span (inclusive bounds).
            Inclusive, because a one-line child can sit on the last line of
            its parent: in `if (x) {` / `return 1;` / `} else if ...` the
            detector closes the `if` at the line of its last statement, so a
            strict test (inner.end < outer.end) wrongly leaves `return` as a
            sibling and blocks if-chain merging.  Identical spans never nest.
            """
            return (outer != inner
                    and outer[0] <= inner[0] and inner[1] <= outer[1])

        def direct_children(span: Tuple[int,int]) -> List[Node]:
            """
            Find nodes already placed that are directly inside span.
            'Direct' means not already contained by another placed node
            that is itself inside span.
            """
            inside = [n for n in placed if contains(span, n.span)]
            inside.sort(key=lambda n: (n.span[0], -(n.span[1] - n.span[0])))
            direct = []
            for cand in inside:
                # only include if no other inside-node contains this candidate
                if not any(
                    contains(other.span, cand.span)
                    for other in inside
                    if other is not cand
                ):
                    direct.append(cand)
            direct.sort(key=lambda n: n.span[0])
            return direct

        # Leaf kinds — never have children regardless of span
        LEAF_KINDS = {
            # C atomics
            "include", "return", "call", "decl", "atomic",
            # RedSlang atomics
            "print", "note", "trigger", "wait", "hide", "stop",
            "check", "show_response", "set", "show", "play",
            "start", "measure", "calibrate", "clean", "log",
            "run_task",
        }

        nodes: List[Node] = []

        for u in units_sorted:
            span = (u.start, u.end if u.end is not None else u.start)

            if u.kind in LEAF_KINDS:
                node = Node(u.kind, span, u.meta, [])
            else:
                node = Node(u.kind, span, u.meta, direct_children(span))

            placed.append(node)
            nodes.append(node)

        # Collect top-level nodes (not contained by anything)
        def is_child(n: Node) -> bool:
            return any(
                contains(p.span, n.span)
                for p in nodes
                if p is not n
            )

        top = [n for n in nodes if not is_child(n)]
        top.sort(key=lambda n: n.span[0])

        root = Node(root_kind, (1, total_lines), {}, top)
        return root


# ─────────────────────────────────────────────
#  AWIP Layer 3: Post-pass Normalizations
#  Language-specific — one per language
# ─────────────────────────────────────────────

class CAWIP_PostPass:
    """
    Layer 3 for C — if/elseif/else chain merging.
    Extracted from original parser.py apply_if_chain_merge.
    """

    def apply(self, root: Node) -> Node:
        self._merge_if_chains(root)
        return root

    def _merge_if_chains(self, node: Node):
        node.children = self._merge_siblings(node.children)
        for ch in node.children:
            self._merge_if_chains(ch)

    def _merge_siblings(self, children: List[Node]) -> List[Node]:
        result = []
        i = 0
        while i < len(children):
            cur = children[i]
            if cur.kind == "if":
                chain = [cur]
                j = i + 1
                while j < len(children) and children[j].kind in ("elseif", "else"):
                    chain.append(children[j])
                    j += 1
                if len(chain) > 1:
                    span = (chain[0].span[0], chain[-1].span[1])
                    branches = [
                        Node("branch", b.span, {"type": b.kind}, b.children)
                        for b in chain
                    ]
                    result.append(Node("if_chain", span, {}, branches))
                    i = j
                    continue
                result.append(cur)
            else:
                result.append(cur)
            i += 1
        return result


class RSLAWIPPostPass:
    """
    Layer 3 for RedSlang — parallel group normalization.

    The 'and' detector in Layer 1 emits individual actions
    followed by a 'parallel' marker. This post-pass groups
    those actions into a proper parallel node.

    Also merges if/else chains for RSL.
    """

    def apply(self, root: Node) -> Node:
        self._normalize_parallels(root)
        self._merge_if_chains(root)
        return root

    def _normalize_parallels(self, node: Node):
        """
        Find parallel markers and group their sibling actions into
        a parallel container node.
        """
        new_children = []
        i = 0
        children = node.children

        while i < len(children):
            cur = children[i]

            # Look ahead: if next sibling is a parallel marker
            # group current + preceding actions into parallel node
            if cur.kind == "parallel":
                count = cur.meta.get("action_count", 2)
                # collect the preceding 'count' action nodes
                start_idx = max(0, len(new_children) - count)
                grouped = new_children[start_idx:]
                new_children = new_children[:start_idx]

                if grouped:
                    span = (grouped[0].span[0], grouped[-1].span[1])
                    parallel_node = Node(
                        "parallel_group",
                        span,
                        {"action_count": len(grouped)},
                        grouped
                    )
                    new_children.append(parallel_node)
                i += 1
                continue

            self._normalize_parallels(cur)
            new_children.append(cur)
            i += 1

        node.children = new_children

    def _merge_if_chains(self, node: Node):
        node.children = self._merge_siblings(node.children)
        for ch in node.children:
            self._merge_if_chains(ch)

    def _merge_siblings(self, children: List[Node]) -> List[Node]:
        result = []
        i = 0
        while i < len(children):
            cur = children[i]
            if cur.kind == "if":
                chain = [cur]
                j = i + 1
                while j < len(children) and children[j].kind == "else":
                    chain.append(children[j])
                    j += 1
                if len(chain) > 1:
                    span = (chain[0].span[0], chain[-1].span[1])
                    branches = [
                        Node("branch", b.span, {"type": b.kind}, b.children)
                        for b in chain
                    ]
                    result.append(Node("if_chain", span, {}, branches))
                    i = j
                    continue
                result.append(cur)
            else:
                result.append(cur)
            i += 1
        return result


# ────────────────────────────────────────────────────────────
# BAIR — Extraction + Scheduler
# ────────────────────────────────────────────────────────────

# bair.py
# BAIR — Bite-Adjacent Intermediate Representation
# RedSlang Compiler Stage 3
#
# Responsibility:
#   Takes the flat Unit list from Layer 1 and extracts every
#   concrete operational requirement into typed BAIR nodes.
#
#   Each node carries:
#     channel    — what system resource it touches
#     priority   — REALTIME / HIGH / NORMAL / LOW
#     lane       — which execution lane it runs in
#     deadline_ms — hard timing deadline (REALTIME nodes only)
#     payload    — all operational parameters
#
# ── Channel taxonomy ─────────────────────────────────────────
#   USB      device start/stop/calibrate/clean via serial/USB
#   HDMI     display show/hide
#   AUDIO    play sound
#   SERIAL   raw serial port communication
#   COMPUTE  math, assign, compare
#   TIMING   wait_ms, wait_event, barrier
#   DATA     log, export
#   TRIGGER  EEG/hardware sync markers
#   CONTROL  branch, loop, call
#   SYSTEM   print, note, device declaration
#
# ── Priority rules ───────────────────────────────────────────
#   REALTIME  trigger, device start/stop, barrier
#   HIGH      show, hide, play, measure, wait, check
#   NORMAL    set, compare, call, calibrate, clean, repeat, for_each
#   LOW       log, export, print, note
#
# ── Lane rules ───────────────────────────────────────────────
#   HARDWARE  USB, SERIAL, TRIGGER
#   DISPLAY   HDMI, AUDIO
#   COMPUTE   COMPUTE, CONTROL
#   IO        DATA, SYSTEM(print/note)


# ─────────────────────────────────────────────
#  BAIR Node
# ─────────────────────────────────────────────

_EXPR_TOKEN = re.compile(r'\s*(\d+\.?\d*|\.\d+|[A-Za-z_]\w*|[-+*/()])')

def expr_to_rpn(text: str):
    """
    Convert an arithmetic expression to a space-separated RPN string, or
    return None if `text` is not an expression (plain literal, quoted
    string, single number, unary-minus literal like -5...).
    Supports + - * / ( ) and unary minus; * and / bind tighter than + and -.
    Unary minus is emitted as the token 'neg'.
    """
    text = text.strip()
    if not text or text[0] in "\"'":
        return None
    toks, pos = [], 0
    while pos < len(text):
        m = _EXPR_TOKEN.match(text, pos)
        if not m: return None            # something that is not arithmetic
        toks.append(m.group(1)); pos = m.end()
        if text[pos:].strip() == "": break
    if sum(1 for t in toks if t in "+-*/") == 0: return None
    # a lone leading '-' (negative literal) is not an expression
    if toks[0] == "-" and not any(t in "+-*/" for t in toks[1:]): return None

    prec = {"+": 1, "-": 1, "*": 2, "/": 2, "neg": 3}
    out, ops, prev_operand = [], [], False
    for t in toks:
        if t == "(":
            ops.append(t); prev_operand = False
        elif t == ")":
            while ops and ops[-1] != "(": out.append(ops.pop())
            if not ops: return None
            ops.pop(); prev_operand = True
        elif t in ("+", "-", "*", "/"):
            if t == "-" and not prev_operand:
                t = "neg"
                ops.append(t)            # unary: right-assoc, no popping
            else:
                while ops and ops[-1] != "(" and prec[ops[-1]] >= prec[t]:
                    out.append(ops.pop())
                ops.append(t)
            prev_operand = False
        else:
            out.append(t); prev_operand = True
    while ops:
        if ops[-1] == "(": return None
        out.append(ops.pop())
    return " ".join(out)


SETTINGS_ALLOWED = {
    "DEFAULT_PRIORITY": ("RTP", "HP", "MP", "LP"),
    "LOG_RESOLUTION":   ("MILLISECOND", "MICROSECOND"),
    "DISPLAY_MODE":     ("STANDARD", "FREE_RUNNING", "VSYNC_TRIGGER"),
}


def fmt_us(us):
    """Human-readable microsecond duration: 500us, 2ms, 1.5ms, 3s."""
    if not us: return "—"
    if us % 1_000_000 == 0: return f"{us // 1_000_000}s"
    if us % 1000 == 0:      return f"{us // 1000}ms"
    if us >= 1000:          return f"{us / 1000:g}ms"
    return f"{us}us"


@dataclass
class BAIRNode:
    # Identity
    channel:     str                    # USB/HDMI/AUDIO/COMPUTE/TIMING/DATA/TRIGGER/CONTROL/SYSTEM
    operation:   str                    # specific operation within channel
    # Scheduler metadata
    priority:    str                    # REALTIME/HIGH/NORMAL/LOW
    lane:        str                    # HARDWARE/DISPLAY/COMPUTE/IO
    deadline_us: Optional[int] = None  # onset-latency deadline in microseconds
    # Source location
    source_line: int = 0
    # Operational payload
    payload:     Dict[str, Any] = field(default_factory=dict)
    # Scheduler analysis (filled by Scheduler)
    latency_risk:    Optional[str] = None
    scheduled_offset_ms: Optional[int] = None
    # How priority was resolved: "explicit" | "settings" | "inferred"
    schedule_source: str = "inferred"

    @property
    def deadline_ms(self):
        return None if not self.deadline_us else self.deadline_us / 1000.0

    def __repr__(self):
        dl = f" deadline={fmt_us(self.deadline_us)}" if self.deadline_us else ""
        risk = f" [{self.latency_risk}]" if self.latency_risk else ""
        return (f"[{self.priority:<8}] {self.lane:<8} | "
                f"{self.channel:<8}.{self.operation:<20} "
                f"line={self.source_line}{dl}{risk} {self.payload}")


@dataclass
class BAIRBlock:
    """A named collection of BAIR nodes — maps to one TASK or RUN_EXP."""
    name:  str
    nodes: List[BAIRNode] = field(default_factory=list)
    # Explicit SCHEDULE() directive on this task (None = use defaults)
    task_schedule: Optional[dict] = None

    def __repr__(self):
        return f"BAIRBlock({self.name}, {len(self.nodes)} nodes)"


@dataclass
class BAIRProgram:
    """Top-level BAIR output — device registry + all blocks."""
    devices:  Dict[str, dict] = field(default_factory=dict)
    globals_: List[BAIRNode]  = field(default_factory=list)
    blocks:   List[BAIRBlock] = field(default_factory=list)
    scheduler_warnings: List[str] = field(default_factory=list)
    # Experiment-wide SETTINGS defaults
    experiment_settings: Dict[str, str] = field(default_factory=lambda: {
        "DEFAULT_PRIORITY": None,   # None = use opcode defaults
        "LOG_RESOLUTION":   "MICROSECOND",
        "DISPLAY_MODE":     "STANDARD",
    })


# ─────────────────────────────────────────────
#  Priority + Lane tables
# ─────────────────────────────────────────────

PRIORITY: Dict[str, str] = {
    # REALTIME — must fire at exact time
    "trigger":      "REALTIME",
    "start":        "REALTIME",
    "stop":         "REALTIME",
    "barrier":      "REALTIME",
    # HIGH — timing sensitive
    "show":         "HIGH",
    "hide":         "HIGH",
    "play":         "HIGH",
    "measure":      "HIGH",
    "wait":         "HIGH",
    "check":        "HIGH",
    "show_response":"HIGH",
    # NORMAL — no hard timing requirement
    "set":          "NORMAL",
    "if":           "NORMAL",
    "else":         "NORMAL",
    "repeat":       "NORMAL",
    "for_each":     "NORMAL",
    "repeat_until": "NORMAL",
    "repeat_until_end": "NORMAL",
    "run_task":     "NORMAL",
    "calibrate":    "NORMAL",
    "clean":        "NORMAL",
    # LOW — explicitly deferred
    "log":          "LOW",
    "export":       "LOW",
    "print":        "LOW",
    "note":         "LOW",
}

LANE_MAP: Dict[str, str] = {
    "trigger":       "HARDWARE",
    "start":         "HARDWARE",
    "stop":          "HARDWARE",
    "measure":       "HARDWARE",
    "calibrate":     "HARDWARE",
    "clean":         "HARDWARE",
    "show":          "DISPLAY",
    "hide":          "DISPLAY",
    "play":          "DISPLAY",
    "show_response": "DISPLAY",
    "wait":          "COMPUTE",
    "barrier":       "COMPUTE",
    "check":         "COMPUTE",
    "set":           "COMPUTE",
    "if":            "COMPUTE",
    "else":          "COMPUTE",
    "if_end":        "COMPUTE",
    "repeat":        "COMPUTE",
    "for_each":      "COMPUTE",
    "repeat_until":  "COMPUTE",
    "repeat_until_end": "COMPUTE",
    "run_task":      "COMPUTE",
    "log":           "IO",
    "export":        "IO",
    "print":         "IO",
    "note":          "IO",
}

CHANNEL: Dict[str, str] = {
    "trigger":       "TRIGGER",
    "start":         "USB",
    "stop":          "USB",
    "measure":       "USB",
    "calibrate":     "USB",
    "clean":         "USB",
    "show":          "HDMI",
    "hide":          "HDMI",
    "show_response": "HDMI",
    "play":          "AUDIO",
    "wait":          "TIMING",
    "barrier":       "TIMING",
    "check":         "TIMING",
    "set":           "COMPUTE",
    "if":            "CONTROL",
    "else":          "CONTROL",
    "if_end":        "CONTROL",
    "repeat_end":    "CONTROL",
    "repeat_until_end": "CONTROL",
    "for_end":       "CONTROL",
    "repeat":        "CONTROL",
    "for_each":      "CONTROL",
    "repeat_until":  "CONTROL",
    "run_task":      "CONTROL",
    "log":           "DATA",
    "export":        "DATA",
    "print":         "SYSTEM",
    "note":          "SYSTEM",
}

# Estimated execution cost in ms per operation kind
# Used by scheduler for load estimation
COST_MS: Dict[str, int] = {
    "trigger":       1,
    "start":         5,
    "stop":          5,
    "measure":       10,
    "calibrate":     500,
    "clean":         200,
    "show":          16,    # one frame
    "hide":          8,
    "play":          5,
    "show_response": 8,
    "wait":          0,     # delegated to OS timer
    "barrier":       2,
    "check":         2,
    "set":           1,
    "if":            1,
    "else":          1,
    "repeat":        1,
    "for_each":      1,
    "run_task":      1,
    "log":           50,    # file IO is expensive
    "export":        200,
    "print":         5,
    "note":          1,
}


# ─────────────────────────────────────────────
#  BAIR Extractor
# ─────────────────────────────────────────────

class BAIRExtractor:
    """
    Converts flat Unit list from Layer 1 into a BAIRProgram.
    Handles all v1 RSL constructs.
    """

    def __init__(self):
        self._program = BAIRProgram()
        self._current_block: Optional[BAIRBlock] = None
        self._block_stack: List[BAIRBlock] = []
        self._current_task_schedule: Optional[dict] = None  # active SCHEDULE() directive

    def extract(self, units: list) -> BAIRProgram:
        self._program = BAIRProgram()
        self._current_block = None
        self._block_stack = []
        self._current_task_schedule = None

        for u in units:
            self._extract_unit(u)

        return self._program

    def _extract_unit(self, u):
        kind = u.kind
        meta = u.meta
        line = u.start

        # ── SETTINGS key-value (experiment-wide defaults) ─────
        if kind == "settings_kv":
            key, val = meta["key"], meta["value"]
            allowed = SETTINGS_ALLOWED.get(key)
            if allowed is None:
                self._program.scheduler_warnings.append(
                    f"[WARN] line {line+1}: unknown SETTINGS key '{key}' ignored "
                    f"(known: {', '.join(SETTINGS_ALLOWED)})")
            elif val not in allowed:
                self._program.scheduler_warnings.append(
                    f"[WARN] line {line+1}: {key}: {val} is not valid "
                    f"(use one of {', '.join(allowed)}) - setting ignored")
            else:
                self._program.experiment_settings[key] = val
            return

        # ── SCHEDULE() directive — attach to current task block ──
        if kind == "schedule_directive":
            self._current_task_schedule = meta
            if self._current_block is not None:
                self._current_block.task_schedule = meta
            return

        # ── Settings block open/close — structural, no nodes ──
        if kind == "settings":
            return

        # ── Device declaration ────────────────────────────────
        if kind == "set" and meta.get("kind") == "device_decl":
            self._program.devices[meta["name"]] = {
                "type": meta["type"],
                "port": meta["port"]
            }
            return

        # ── Global variable assignment (outside any block) ────
        if kind == "set" and self._current_block is None:
            node = self._make_node("set", line, meta)
            self._program.globals_.append(node)
            return

        # ── Block openers ─────────────────────────────────────
        if kind == "task":
            block = BAIRBlock(name=meta.get("name", f"task_{line}"))
            self._program.blocks.append(block)
            self._block_stack.append(block)
            self._current_block = block
            self._current_task_schedule = None   # reset — each task declares its own
            return

        if kind == "run_exp":
            block = BAIRBlock(name="run_experiment")
            self._program.blocks.append(block)
            self._block_stack.append(block)
            self._current_block = block
            return

        # ── Block closers — step is just a span marker, skip ──
        if kind == "step":
            return

        # ── Parallel marker — emit barrier ────────────────────
        # Emits  PAR_BEGIN(branches=N) <N branch nodes> BARRIER(thread_count=N).
        # Both markers go through _make_node so they INHERIT the task's
        # explicit SCHEDULE()/SETTINGS priority instead of being "inferred".
        if kind == "parallel":
            n = meta.get("action_count", 2)
            blk = self._current_block
            if blk is not None and n >= 2 and len(blk.nodes) >= n:
                begin = self._make_node("barrier", line, meta)
                begin.operation = "par_begin"
                begin.payload   = {"branches": n}
                blk.nodes.insert(len(blk.nodes) - n, begin)
            node = self._make_node("barrier", line, meta)
            node.payload = {"thread_count": n}
            self._emit(node)
            return

        # ── All other units → make node ───────────────────────
        if kind in CHANNEL:
            node = self._make_node(kind, line, meta)
            self._emit(node)
        # unknown kinds are silently skipped
        # (they were already flagged by Layer 1 with _unknown=True)

    def _make_node(self, kind: str, line: int, meta: dict) -> BAIRNode:
        channel  = CHANNEL.get(kind,   "SYSTEM")
        lane     = LANE_MAP.get(kind,  "COMPUTE")

        # ── 3-level priority resolver ─────────────────────────
        # Level 1: Explicit SCHEDULE() on this task
        # Level 2: SETTINGS DEFAULT_PRIORITY (experiment-wide)
        # Level 3: Opcode-class default (always present)

        schedule_source = "inferred"
        deadline = None

        # Level 3 baseline — opcode default
        priority = PRIORITY.get(kind, "NORMAL")
        if priority == "REALTIME":
            deadline = 2000

        # Map opcode-default priority to deadline defaults (microseconds)
        DEADLINE_DEFAULTS = {"REALTIME": 2000, "HIGH": 16000, "NORMAL": 100000, "LOW": 0}

        # Level 2: experiment-wide DEFAULT_PRIORITY from SETTINGS
        exp_default = self._program.experiment_settings.get("DEFAULT_PRIORITY")
        if exp_default:
            pri_map = {"RTP": "REALTIME", "HP": "HIGH", "MP": "NORMAL", "LP": "LOW"}
            priority = pri_map.get(exp_default, priority)
            deadline = DEADLINE_DEFAULTS.get(priority, 2000) if priority == "REALTIME" else None
            schedule_source = "settings"

        # Level 1: explicit SCHEDULE() on the task — highest precedence
        task_sched = self._current_task_schedule
        if task_sched:
            pri_map = {"RTP": "REALTIME", "HP": "HIGH", "MP": "NORMAL", "LP": "LOW"}
            priority = pri_map.get(task_sched["priority"], priority)
            deadline = task_sched.get("deadline_us")
            schedule_source = "explicit"

        # Build payload
        payload = self._build_payload(kind, meta)

        return BAIRNode(
            channel=channel,
            operation=kind,
            priority=priority,
            lane=lane,
            deadline_us=deadline,
            source_line=line,
            payload=payload,
            schedule_source=schedule_source
        )

    def _build_payload(self, kind: str, meta: dict) -> dict:
        """Extract clean payload from raw Layer 1 meta."""
        p = {}

        # USB operations
        if kind in ("start", "stop", "calibrate", "clean"):
            p["device_id"] = meta.get("device_id", "")
            if "volume_ml" in meta:
                p["volume_ml"] = meta["volume_ml"]

        elif kind == "measure":
            p["device_id"] = meta.get("device_id", "")
            p["save_as"]   = meta.get("save_as", "")

        # Display operations
        elif kind in ("show", "hide"):
            p["asset"] = meta.get("asset", "")
            if "duration_ms" in meta:
                p["duration_ms"] = meta["duration_ms"]

        elif kind == "play":
            p["asset"] = meta.get("asset", "")

        # Timing operations
        elif kind == "wait":
            if "duration_ms" in meta:
                p["mode"]        = "timed"
                p["duration_ms"] = meta["duration_ms"]
            elif "event" in meta:
                p["mode"]        = "event"
                p["event"]       = meta["event"]
                if "timeout_ms" in meta:
                    p["timeout_ms"] = meta["timeout_ms"]

        # Trigger
        elif kind == "trigger":
            p["value"] = meta.get("value", 0)

        # Compute — SET
        elif kind == "set":
            p["name"]  = meta.get("name", "")
            p["value"] = meta.get("value", "")
            # Detect math expression -> RPN (any number of operators, parentheses)
            rpn = expr_to_rpn(str(meta.get("value", "")))
            if rpn:
                p["rpn"] = rpn

        # Control — IF/ELSE
        elif kind == "if":
            p["condition"] = meta.get("condition", "")
            p["condition_parsed"] = self._parse_condition(meta.get("condition", ""))

        elif kind == "else":
            p["condition"] = "else"

        # Control — REPEAT
        elif kind == "repeat":
            if "count" in meta and "target" not in meta:
                p["kind"]  = "count"
                p["count"] = meta["count"]
            elif "target" in meta:
                p["kind"]   = "count"
                p["count"]  = meta.get("count", 1)
                p["target"] = meta["target"]

        # Control — REPEAT UNTIL
        elif kind == "repeat_until":
            p["condition"] = meta.get("condition", "")
            p["condition_parsed"] = meta.get("condition_parsed", {})

        # Control — FOR EACH
        elif kind == "for_each":
            p["var"]   = meta.get("var", "")
            p["items"] = meta.get("items", [])

        # Control — RUN task
        elif kind == "run_task":
            p["target"] = meta.get("target", "")

        # Data — LOG
        elif kind == "log":
            if "export_format" in meta:
                # This is actually an EXPORT
                p["format"] = meta["export_format"]
                p["path"]   = meta["export_path"]
            else:
                p["variables"] = meta.get("vars", [])

        # System — PRINT / NOTE
        elif kind in ("print", "note"):
            p["value"] = meta.get("value", meta.get("message", ""))

        # Check / show_response — no payload needed
        elif kind in ("check", "show_response"):
            pass

        return p

    def _parse_condition(self, condition: str) -> dict:
        """Parse 'x IS y', 'x IS above y', 'x IS correct' etc."""
        c = condition.strip()

        m_above = __import__('re').match(
            r'^(\w+)\s+IS\s+above\s+(\w+)$', c, __import__('re').IGNORECASE)
        if m_above:
            return {"left": m_above.group(1), "op": ">", "right": m_above.group(2)}

        m_below = __import__('re').match(
            r'^(\w+)\s+IS\s+below\s+(\w+)$', c, __import__('re').IGNORECASE)
        if m_below:
            return {"left": m_below.group(1), "op": "<", "right": m_below.group(2)}

        m_is = __import__('re').match(
            r'^(\w+)\s+IS\s+(\w+)$', c, __import__('re').IGNORECASE)
        if m_is:
            return {"left": m_is.group(1), "op": "==", "right": m_is.group(2)}

        return {"raw": condition}

    def _emit(self, node: BAIRNode):
        if self._current_block is not None:
            self._current_block.nodes.append(node)
        else:
            self._program.globals_.append(node)


# ─────────────────────────────────────────────
#  BAIR Scheduler
# ─────────────────────────────────────────────

class BAIRScheduler:
    """
    Static analysis pass over a BAIRProgram.

    For each block:
      1. Walk nodes in order
      2. Track cumulative CPU load per step
      3. Flag REALTIME/HIGH nodes that follow heavy LOW/NORMAL load
      4. Suggest deferral of LOW nodes that precede REALTIME nodes
      5. Assign scheduled_offset_ms estimates
      6. Produce integrity report
    """

    # Load thresholds
    WARN_LOAD_MS     = 30    # warn if load before REALTIME node exceeds this
    CRITICAL_LOAD_MS = 60    # critical if exceeds this

    def analyse(self, program: BAIRProgram) -> BAIRProgram:
        warnings = []

        for block in program.blocks:
            block_warnings = self._analyse_block(block)
            warnings.extend(block_warnings)
        warnings.extend(self._priority_checks(program))

        program.scheduler_warnings = list(program.scheduler_warnings) + warnings
        return program

    # ── priority-consistency checks ──────────────────────────────
    _RANK = {"REALTIME": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
    _SCHED_TO_PRI = {"RTP": "REALTIME", "HP": "HIGH", "MP": "NORMAL", "LP": "LOW"}

    def _priority_checks(self, program: BAIRProgram) -> List[str]:
        w = []
        by_name = {b.name: b for b in program.blocks}
        for block in program.blocks:
            for node in block.nodes:
                # (1) timing-critical hardware op demoted by an explicit low priority
                if (node.schedule_source == "explicit"
                        and node.operation in ("trigger", "start", "stop")
                        and self._RANK[node.priority] >= 2):
                    w.append(f"[WARN] Block '{block.name}' line {node.source_line}: "
                             f"{node.operation} runs at {node.priority} (explicit SCHEDULE) - "
                             f"hardware timing is not protected")
                # (2) high-priority caller -> lower-priority callee (priority inversion)
                if node.operation == "run_task":
                    callee = by_name.get(node.payload.get("target", ""))
                    if callee and callee.task_schedule:
                        cp = self._SCHED_TO_PRI.get(callee.task_schedule["priority"])
                        if cp and self._RANK[cp] > self._RANK[node.priority] \
                                and node.priority in ("REALTIME", "HIGH"):
                            w.append(f"[WARN] Block '{block.name}' line {node.source_line}: "
                                     f"{node.priority} task calls '{callee.name}' which is "
                                     f"{cp} - priority inversion")
        return w

    def _analyse_block(self, block: BAIRBlock) -> List[str]:
        warnings = []
        accumulated_load = 0
        offset = 0

        for i, node in enumerate(block.nodes):
            cost = COST_MS.get(node.operation, 1)

            # Assign estimated time offset
            node.scheduled_offset_ms = offset

            # Check: is a REALTIME or HIGH node about to fire
            # after significant accumulated load?
            if node.priority in ("REALTIME", "HIGH"):
                if accumulated_load >= self.CRITICAL_LOAD_MS:
                    node.latency_risk = "CRITICAL"
                    warnings.append(
                        f"[CRITICAL] Block '{block.name}' line {node.source_line}: "
                        f"{node.operation} is {node.priority} but accumulated load "
                        f"before it is {accumulated_load}ms. "
                        f"Move preceding LOG/EXPORT/PRINT to async lane."
                    )
                elif accumulated_load >= self.WARN_LOAD_MS:
                    node.latency_risk = "WARN"
                    warnings.append(
                        f"[WARN] Block '{block.name}' line {node.source_line}: "
                        f"{node.operation} is {node.priority} with {accumulated_load}ms "
                        f"load ahead of it. Consider deferring IO operations."
                    )
                else:
                    node.latency_risk = "SAFE"
                # Reset load after a REALTIME checkpoint
                if node.priority == "REALTIME":
                    accumulated_load = 0
            else:
                node.latency_risk = "SAFE"

            # LOW lane nodes accumulate load
            if node.lane == "IO":
                accumulated_load += cost
            elif node.lane == "COMPUTE" and node.priority == "NORMAL":
                accumulated_load += cost // 2   # partial load

            # Advance time offset
            if node.operation == "wait" and node.payload.get("mode") == "timed":
                offset += node.payload.get("duration_ms", 0)
            else:
                offset += cost

        return warnings


# ─────────────────────────────────────────────
#  Full Pipeline Runner
# ─────────────────────────────────────────────

def run_bair_pipeline(rsl_path: str) -> BAIRProgram:
    # Import Layer 1
    layer1_path = os.path.join(os.path.dirname(__file__), "redslang_layer1.py")

    with open(rsl_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    # Layer 1 — detect units
    detector = layer1.RedSlangDetector()
    units = detector.detect(lines)

    # BAIR extraction
    extractor = BAIRExtractor()
    program   = extractor.extract(units)

    # Scheduler analysis
    scheduler = BAIRScheduler()
    program   = scheduler.analyse(program)

    return program


# ─────────────────────────────────────────────
#  Pretty Printer
# ─────────────────────────────────────────────

def print_program(program: BAIRProgram):
    print("=" * 70)
    print("BAIR PROGRAM")
    print("=" * 70)

    print(f"\n── Device Registry ({len(program.devices)} devices)")
    for name, info in program.devices.items():
        print(f"   {name:<12} type={info['type']:<15} port={info['port']}")

    print(f"\n── Global Variables ({len(program.globals_)} nodes)")
    for node in program.globals_:
        print(f"   {node}")

    for block in program.blocks:
        print(f"\n── Block: {block.name} ({len(block.nodes)} nodes)", end="")
        if block.task_schedule:
            s = block.task_schedule
            print(f"  [SCHEDULE({s['priority']}, {fmt_us(s.get('deadline_us',0))}) — explicit]", end="")
        print()
        print(f"   {'PRIORITY':<10} {'LANE':<10} {'CHANNEL':<10} "
              f"{'OPERATION':<20} {'LINE':<6} {'SRC':<10} {'RISK':<10} PAYLOAD")
        print(f"   {'-'*90}")
        for node in block.nodes:
            risk   = node.latency_risk or ""
            src    = node.schedule_source or "inferred"
            print(f"   {node.priority:<10} {node.lane:<10} {node.channel:<10} "
                  f"{node.operation:<20} {node.source_line:<6} "
                  f"{src:<10} {risk:<10} {node.payload}")

    print(f"\n── Scheduler Report")
    if program.scheduler_warnings:
        for w in program.scheduler_warnings:
            print(f"   {w}")
    else:
        print("   No warnings — timing integrity OK")


# ─────────────────────────────────────────────
#  CLI
# ─────────────────────────────────────────────



# ────────────────────────────────────────────────────────────
# Bytecode Emitter + CLI
# ────────────────────────────────────────────────────────────

# redslang_bytecode.py
# RedSlang Bytecode Specification + Emitter
#
# Reads BAIR program and emits .rslc binary file
#
# ── Instruction Format ────────────────────────────────────────
#
#  Every instruction is:
#
#  ┌─────────┬──────┬──────────┬──────────────┬──────────────────────┐
#  │ opcode  │ lane │ priority │ deadline_ms  │ payload              │
#  │ 1 byte  │1 byte│  1 byte  │   2 bytes    │ 4 byte length + data │
#  └─────────┴──────┴──────────┴──────────────┴──────────────────────┘
#
#  Total header: 5 bytes
#  Payload: 4 bytes (length) + N bytes (msgpack encoded dict)
#
# ── File Format (.rslc) ───────────────────────────────────────
#
#  [MAGIC]        4 bytes   "RSLC"
#  [VERSION]      2 bytes   major.minor
#  [DEVICE_COUNT] 2 bytes
#  [DEVICES]      variable  null-terminated name/type/port strings
#  [GLOBAL_COUNT] 2 bytes
#  [GLOBALS]      variable  instructions (SET nodes)
#  [BLOCK_COUNT]  2 bytes
#  [BLOCKS]       variable  each block:
#                             [NAME]           null-terminated string
#                             [INSTR_COUNT]    4 bytes
#                             [INSTRUCTIONS]   variable


# ─────────────────────────────────────────────
#  Opcodes — 1 byte each
# ─────────────────────────────────────────────

class OP:
    # System
    NOP           = 0x00
    HALT          = 0x01
    CONFIG        = 0x02   # experiment-wide SETTINGS (first global instruction)

    # Hardware / USB
    DEVICE_START  = 0x10
    DEVICE_STOP   = 0x11
    DEVICE_CALIB  = 0x12
    DEVICE_CLEAN  = 0x13
    DEVICE_MEAS   = 0x14

    # Display / HDMI
    DISP_SHOW     = 0x20
    DISP_HIDE     = 0x21
    DISP_SHOW_RSP = 0x22

    # Audio
    AUDIO_PLAY    = 0x30

    # Timing
    WAIT_MS       = 0x40
    WAIT_EVENT    = 0x41
    BARRIER       = 0x42
    CHECK         = 0x43
    PAR_BEGIN     = 0x44   # next N instructions run as parallel branches, joined at BARRIER

    # Trigger (EEG sync)
    TRIGGER       = 0x50

    # Compute
    SET_VAR       = 0x60
    SET_EXPR      = 0x61   # SET with math expression

    # Control
    IF_START      = 0x70
    ELSE_START    = 0x71
    IF_END        = 0x72
    REPEAT_START  = 0x73
    REPEAT_END    = 0x74
    FOREACH_START = 0x75
    FOREACH_END   = 0x76
    CALL_TASK     = 0x77
    REPEAT_UNTIL_START = 0x78
    REPEAT_UNTIL_END   = 0x79

    # Data
    LOG_VARS      = 0x80
    EXPORT        = 0x81

    # System output
    PRINT         = 0x90
    NOTE          = 0x91

    # Names for display
    NAMES = {
        0x00: "NOP",         0x01: "HALT",        0x02: "CONFIG",
        0x10: "DEV_START",   0x11: "DEV_STOP",
        0x12: "DEV_CALIB",   0x13: "DEV_CLEAN",  0x14: "DEV_MEAS",
        0x20: "DISP_SHOW",   0x21: "DISP_HIDE",  0x22: "DISP_SHOW_RSP",
        0x30: "AUDIO_PLAY",
        0x40: "WAIT_MS",     0x41: "WAIT_EVENT", 0x42: "BARRIER",
        0x43: "CHECK",       0x44: "PAR_BEGIN",
        0x50: "TRIGGER",
        0x60: "SET_VAR",     0x61: "SET_EXPR",
        0x70: "IF_START",    0x71: "ELSE_START", 0x72: "IF_END",
        0x73: "REPEAT_START", 0x74: "REPEAT_END",
        0x75: "FOREACH_START",0x76:"FOREACH_END",
        0x77: "CALL_TASK",
        0x78: "REPEAT_UNTIL_START", 0x79: "REPEAT_UNTIL_END",
        0x80: "LOG_VARS",    0x81: "EXPORT",
        0x90: "PRINT",       0x91: "NOTE",
    }

# ─────────────────────────────────────────────
#  Lane codes — 1 byte
# ─────────────────────────────────────────────

class LANE:
    HARDWARE = 0x01   # USB, serial, triggers — dedicated HW thread
    DISPLAY  = 0x02   # HDMI, audio — dedicated display thread
    COMPUTE  = 0x03   # math, control flow — main thread
    IO       = 0x04   # logging, export — background thread

    NAMES = {0x01:"HARDWARE", 0x02:"DISPLAY", 0x03:"COMPUTE", 0x04:"IO"}

    @staticmethod
    def from_str(s: str) -> int:
        return {"HARDWARE":0x01,"DISPLAY":0x02,"COMPUTE":0x03,"IO":0x04}.get(s, 0x03)

# ─────────────────────────────────────────────
#  Priority codes — 1 byte
# ─────────────────────────────────────────────

class PRI:
    REALTIME = 0x01   # must fire within deadline_ms, OS real-time thread
    HIGH     = 0x02   # timing sensitive, minimal delay
    NORMAL   = 0x03   # no hard timing requirement
    LOW      = 0x04   # background, defer freely

    NAMES = {0x01:"REALTIME", 0x02:"HIGH", 0x03:"NORMAL", 0x04:"LOW"}

    @staticmethod
    def from_str(s: str) -> int:
        return {"REALTIME":0x01,"HIGH":0x02,"NORMAL":0x03,"LOW":0x04}.get(s, 0x03)

# ─────────────────────────────────────────────
#  BAIR operation → opcode mapping
# ─────────────────────────────────────────────

BAIR_TO_OPCODE: Dict[str, int] = {
    "start":        OP.DEVICE_START,
    "stop":         OP.DEVICE_STOP,
    "calibrate":    OP.DEVICE_CALIB,
    "clean":        OP.DEVICE_CLEAN,
    "measure":      OP.DEVICE_MEAS,
    "show":         OP.DISP_SHOW,
    "hide":         OP.DISP_HIDE,
    "show_response":OP.DISP_SHOW_RSP,
    "play":         OP.AUDIO_PLAY,
    "wait":         OP.WAIT_MS,        # refined below
    "barrier":      OP.BARRIER,
    "par_begin":    OP.PAR_BEGIN,
    "check":        OP.CHECK,
    "trigger":      OP.TRIGGER,
    "set":          OP.SET_VAR,        # refined below
    "if":           OP.IF_START,
    "else":         OP.ELSE_START,
    "repeat":       OP.REPEAT_START,
    "repeat_end":   OP.REPEAT_END,
    "repeat_until": OP.REPEAT_UNTIL_START,
    "repeat_until_end": OP.REPEAT_UNTIL_END,
    "for_each":     OP.FOREACH_START,
    "for_end":      OP.FOREACH_END,
    "if_end":       OP.IF_END,
    "run_task":     OP.CALL_TASK,
    "log":          OP.LOG_VARS,       # refined below
    "print":        OP.PRINT,
    "note":         OP.NOTE,
}

# ─────────────────────────────────────────────
#  Instruction builder
# ─────────────────────────────────────────────

MAGIC   = b"RSLC"
VERSION_MAJOR, VERSION_MINOR = 1, 1
VERSION = struct.pack(">HH", VERSION_MAJOR, VERSION_MINOR)
COMPILER_VERSION = "1.1.1"
BYTECODE_HEADER_FMT = ">BBBIB"   # opcode lane pri deadline_us(u32) src  = 8 bytes
BYTECODE_HEADER_LEN = 8

def encode_str(s: str) -> bytes:
    """Null-terminated UTF-8 string."""
    return s.encode("utf-8") + b"\x00"

def encode_payload(payload: dict) -> bytes:
    """JSON-encode payload with 4-byte length prefix."""
    # ensure_ascii=False keeps strings clean, no escaped unicode
    data = json.dumps(payload, separators=(",",":"), ensure_ascii=False).encode("utf-8")
    return struct.pack(">I", len(data)) + data

def build_instruction(opcode: int, lane: int, priority: int,
                      deadline_us: int, payload: dict,
                      schedule_source: int = 0) -> bytes:
    """
    Build a single bytecode instruction.
    Header: opcode(1) + lane(1) + priority(1) + deadline_us(4) + sched_src(1) = 8 bytes
    deadline_us is the ONSET-LATENCY budget (dispatch -> action starts), 0 = unchecked.
    Body:   payload length(4) + payload data(N)

    schedule_source: 0=inferred, 1=settings, 2=explicit
    """
    header  = struct.pack(BYTECODE_HEADER_FMT, opcode, lane, priority,
                          deadline_us or 0, schedule_source)
    body    = encode_payload(payload)
    return header + body

# ─────────────────────────────────────────────
#  Bytecode Emitter
# ─────────────────────────────────────────────

class BytecodeEmitter:
    """
    Reads a BAIRProgram and emits a .rslc binary file.
    Each BAIR node becomes one bytecode instruction carrying
    its full scheduling metadata.
    """

    def emit(self, program, out_path: str):
        buf = bytearray()

        # ── File header ───────────────────────────────────────
        buf += MAGIC
        buf += VERSION

        # ── Device registry ───────────────────────────────────
        devices = program.devices
        buf += struct.pack(">H", len(devices))
        for name, info in devices.items():
            buf += encode_str(name)
            buf += encode_str(info.get("type", ""))
            buf += encode_str(info.get("port", ""))

        # ── Global variables ──────────────────────────────────
        cfg = {k: v for k, v in program.experiment_settings.items() if v}
        global_instrs = [build_instruction(OP.CONFIG, LANE.COMPUTE, PRI.NORMAL, 0, cfg, 1)]
        global_instrs += [self._node_to_instr(n) for n in program.globals_]
        buf += struct.pack(">H", len(global_instrs))
        for instr in global_instrs:
            buf += instr

        # ── Blocks ────────────────────────────────────────────
        buf += struct.pack(">H", len(program.blocks))
        for block in program.blocks:
            buf += encode_str(block.name)
            instrs = []
            for node in block.nodes:
                instr = self._node_to_instr(node)
                if instr:
                    instrs.append(instr)
            buf += struct.pack(">I", len(instrs))
            for instr in instrs:
                buf += instr

        # ── Write file ────────────────────────────────────────
        with open(out_path, "wb") as f:
            f.write(buf)

        return len(buf)

    def _node_to_instr(self, node) -> bytes:
        """Convert one BAIR node to one bytecode instruction."""
        op   = self._resolve_opcode(node)
        lane = LANE.from_str(node.lane)
        pri  = PRI.from_str(node.priority)
        dl   = node.deadline_us or 0
        pay  = node.payload or {}
        src_map = {"inferred": 0, "settings": 1, "explicit": 2}
        src  = src_map.get(getattr(node, "schedule_source", "inferred"), 0)
        return build_instruction(op, lane, pri, dl, pay, src)

    def _resolve_opcode(self, node) -> int:
        """
        Resolve opcode from BAIR operation.
        Some operations need refinement based on payload.
        """
        op = node.operation
        payload = node.payload or {}

        # wait: timed vs event
        if op == "wait":
            return OP.WAIT_EVENT if payload.get("mode") == "event" else OP.WAIT_MS

        # set: simple vs expression
        if op == "set":
            return OP.SET_EXPR if "rpn" in payload else OP.SET_VAR

        # log: data log vs export
        if op == "log":
            return OP.EXPORT if "format" in payload else OP.LOG_VARS

        return BAIR_TO_OPCODE.get(op, OP.NOP)


# ─────────────────────────────────────────────
#  Bytecode Disassembler (for inspection)
# ─────────────────────────────────────────────

class Disassembler:
    """
    Reads a .rslc file and prints human-readable disassembly.
    Used for debugging and verification.
    """

    def disassemble(self, path: str):
        with open(path, "rb") as f:
            data = f.read()

        offset = 0

        # Magic + version
        magic = data[offset:offset+4]
        offset += 4
        major, minor = struct.unpack_from(">HH", data, offset)
        offset += 4
        if (major, minor) != (VERSION_MAJOR, VERSION_MINOR):
            print(f"error: bytecode {major}.{minor} but this disassembler reads "
                  f"{VERSION_MAJOR}.{VERSION_MINOR}"); sys.exit(2)
        print(f"RedSlang Bytecode  magic={magic}  version={major}.{minor}")
        print(f"File size: {len(data)} bytes\n")

        # Devices
        dev_count = struct.unpack_from(">H", data, offset)[0]
        offset += 2
        print(f"── Device Registry ({dev_count} devices)")
        for _ in range(dev_count):
            name, offset = self._read_str(data, offset)
            typ,  offset = self._read_str(data, offset)
            port, offset = self._read_str(data, offset)
            print(f"   {name:<12} type={typ:<15} port={port}")

        # Globals
        glob_count = struct.unpack_from(">H", data, offset)[0]
        offset += 2
        print(f"\n── Global Variables ({glob_count} instructions)")
        for _ in range(glob_count):
            offset = self._print_instr(data, offset, indent=3)

        # Blocks
        block_count = struct.unpack_from(">H", data, offset)[0]
        offset += 2
        print(f"\n── Blocks ({block_count} blocks)")
        for _ in range(block_count):
            name, offset = self._read_str(data, offset)
            instr_count = struct.unpack_from(">I", data, offset)[0]
            offset += 4
            print(f"\n   Block: {name} ({instr_count} instructions)")
            print(f"   {'#':<5} {'OPCODE':<16} {'LANE':<10} "
                  f"{'PRI':<10} {'DEADLINE':<10} {'SRC':<10} PAYLOAD")
            print(f"   {'-'*85}")
            for idx in range(instr_count):
                offset = self._print_instr(data, offset, indent=3, idx=idx)

    def _read_str(self, data: bytes, offset: int):
        end = data.index(b"\x00", offset)
        s = data[offset:end].decode("utf-8")
        return s, end + 1

    def _print_instr(self, data: bytes, offset: int,
                     indent: int = 0, idx: int = None) -> int:
        prefix = " " * indent
        opcode, lane, pri, deadline, sched_src = struct.unpack_from(BYTECODE_HEADER_FMT, data, offset)
        offset += BYTECODE_HEADER_LEN
        pay_len = struct.unpack_from(">I", data, offset)[0]
        offset += 4
        payload_bytes = data[offset:offset+pay_len]
        offset += pay_len

        payload = json.loads(payload_bytes.decode("utf-8")) if payload_bytes else {}

        op_name   = OP.NAMES.get(opcode, f"0x{opcode:02X}")
        lane_name = LANE.NAMES.get(lane, f"0x{lane:02X}")
        pri_name  = PRI.NAMES.get(pri,  f"0x{pri:02X}")
        dl_str    = fmt_us(deadline)
        src_name  = {0:"inferred", 1:"settings", 2:"explicit"}.get(sched_src, "?")
        idx_str   = f"{idx:<5}" if idx is not None else "     "

        print(f"{prefix}{idx_str} {op_name:<16} {lane_name:<10} "
              f"{pri_name:<10} {dl_str:<10} {src_name:<10} {payload}")
        return offset


# ─────────────────────────────────────────────
#  CLI
# ─────────────────────────────────────────────

if __name__ == "__main__":
    # When output is piped (tests, redirects) emit UTF-8 instead of the
    # Windows ANSI code page, so symbols like the em dash stay decodable.
    if not sys.stdout.isatty():
        try: sys.stdout.reconfigure(encoding="utf-8")
        except Exception: pass
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print("usage: redslang_compiler <file.rsl>")
        print("       redslang_compiler --dis <file.rslc>")
        print("       redslang_compiler --version")
        sys.exit(0 if len(sys.argv) >= 2 else 1)

    if sys.argv[1] == "--version":
        print(f"RedSlang compiler v{COMPILER_VERSION}  (bytecode {VERSION_MAJOR}.{VERSION_MINOR})")
        sys.exit(0)

    if sys.argv[1] == "--dis":
        # Disassemble mode
        if len(sys.argv) < 3:
            print("error: --dis needs a .rslc file"); sys.exit(1)
        if not os.path.isfile(sys.argv[2]):
            print(f"error: file not found: {sys.argv[2]}"); sys.exit(1)
        d = Disassembler()
        d.disassemble(sys.argv[2])
    else:
        # Compile mode — run full pipeline then emit bytecode
        HERE = os.path.dirname(os.path.abspath(__file__))
        sys.path.insert(0, HERE)


        rsl_path = sys.argv[1]
        if not rsl_path.lower().endswith(".rsl"):
            print(f"error: expected a .rsl source file, got: {rsl_path}"); sys.exit(1)
        if not os.path.isfile(rsl_path):
            print(f"error: file not found: {rsl_path}"); sys.exit(1)
        try:
            with open(rsl_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except UnicodeDecodeError:
            print(f"error: {rsl_path} is not valid UTF-8 text"); sys.exit(1)
        except OSError as e:
            print(f"error: cannot read {rsl_path}: {e.strerror}"); sys.exit(1)

        print(f"RedSlang compiler v{COMPILER_VERSION}  (bytecode {VERSION_MAJOR}.{VERSION_MINOR})")
        print(f"[1] Layer 1 — detecting units")
        detector = RedSlangDetector()
        try:
            units = detector.detect(lines)
        except ValueError as e:
            print(f"error: {e}"); sys.exit(1)
        print(f"    {len(units)} units")

        print(f"[2] BAIR — extracting + scheduling")
        extractor = BAIRExtractor()
        program   = extractor.extract(units)
        scheduler = BAIRScheduler()
        program   = scheduler.analyse(program)

        total = sum(len(b.nodes) for b in program.blocks)
        print(f"    {total} BAIR nodes")
        if program.scheduler_warnings:
            for w in program.scheduler_warnings:
                print(f"    ⚠  {w}")

        print(f"[3] Emitting bytecode")
        out_path = os.path.splitext(rsl_path)[0] + ".rslc"
        emitter  = BytecodeEmitter()
        size     = emitter.emit(program, out_path)
        print(f"    Written: {out_path}  ({size} bytes)")

        print(f"\n[4] Disassembly")
        d = Disassembler()
        d.disassemble(out_path)


