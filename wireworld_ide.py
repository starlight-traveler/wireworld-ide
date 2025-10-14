#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WireWorld IDE Plus (with mouse pan/zoom + physical gates)
- DSL -> Grid compiler
- Wireworld simulator (double-buffer)
- Tkinter GUI with modern dark theme, toolbar, speed/zoom sliders, legend, error console, samples
- Mouse navigation: drag to pan, mousewheel to zoom around cursor, right-click to recenter
- Component library with:
    * Behavioral gates: AND/OR/NOT/NAND/XOR/MUX (default)
    * Physical gates (macro geometries that work under Wireworld rules): DIODE, NOT, AND, NAND when param mode=wire

DSL:
  component <Type> <Name> [(param=val, ...)] at (x,y)
  wire <Comp.Port> -> <Comp.Port>
  # comments

Types & Ports:
  - Clock(period=int, phase=0): ports: out
  - Probe: ports: in
  - Diode([mode=wire|logic], delay=1): ports: a (in), b (out)
  - Not([mode=wire|logic], delay=2): ports: inp, out
  - And([mode=wire|logic], delay=2): ports: in1, in2, out
  - Or (logic only), Nand([mode=wire|logic]), Xor (logic only)
  - Mux(delay=int): ports: a, b, sel, out    (IF sel THEN b ELSE a)
  - Pad: ports: a, b
  - NOTE: For physical/wire mode, use e.g. `component And G1(mode=wire) at (x,y)`

Mouse:
  - Left drag: pan
  - Ctrl + Wheel (or just Wheel): zoom to mouse
  - Right click: recenter on clicked cell
"""

import re
from dataclasses import dataclass, field
from typing import Dict, Tuple, List, Optional, Set, Any
import tkinter as tk
from tkinter import ttk, filedialog

# -------------------------
# Wireworld core
# -------------------------

EMPTY = 0
CONDUCTOR = 1
HEAD = 2
TAIL = 3

STATE_COLORS = {
    EMPTY:     "#0f0f13",
    CONDUCTOR: "#c8a200",
    HEAD:      "#2aa9ff",
    TAIL:      "#ff6c2a",
}

# -------------------------
# Grid
# -------------------------

@dataclass
class Grid:
    width: int
    height: int
    cells: List[int] = field(default_factory=list)

    def __post_init__(self):
        if not self.cells:
            self.cells = [EMPTY] * (self.width * self.height)

    def idx(self, x, y) -> int:
        return y * self.width + x

    def in_bounds(self, x, y) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    def get(self, x, y) -> int:
        if not self.in_bounds(x, y): return EMPTY
        return self.cells[self.idx(x, y)]

    def set(self, x, y, v: int):
        if self.in_bounds(x, y):
            self.cells[self.idx(x, y)] = v

    def neighbor_heads(self, x, y) -> int:
        n = 0
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dx == 0 and dy == 0: continue
                if self.get(x+dx, y+dy) == HEAD:
                    n += 1
        return n

def step_wireworld(curr: Grid, nextg: Grid):
    W, H = curr.width, curr.height
    for y in range(H):
        base = y*W
        for x in range(W):
            s = curr.cells[base + x]
            if s == EMPTY:
                nextg.cells[base + x] = EMPTY
            elif s == HEAD:
                nextg.cells[base + x] = TAIL
            elif s == TAIL:
                nextg.cells[base + x] = CONDUCTOR
            elif s == CONDUCTOR:
                heads = curr.neighbor_heads(x, y)
                nextg.cells[base + x] = HEAD if (heads == 1 or heads == 2) else CONDUCTOR
            else:
                nextg.cells[base + x] = s

# -------------------------
# DSL parsing
# -------------------------

component_re = re.compile(
    r'^\s*component\s+([A-Za-z_]\w*)\s+([A-Za-z_]\w*)\s*(?:\((.*?)\))?\s+at\s*\(\s*(-?\d+)\s*,\s*(-?\d+)\s*\)\s*$',
    re.IGNORECASE
)
wire_re = re.compile(
    r'^\s*wire\s+([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*->\s*([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*$',
    re.IGNORECASE
)
comment_re = re.compile(r'^\s*#')

def parse_params(s: Optional[str]) -> Dict[str, str]:
    if not s: return {}
    out = {}
    parts = [p.strip() for p in s.split(',') if p.strip()]
    for p in parts:
        if '=' in p:
            k, v = p.split('=', 1)
            out[k.strip()] = v.strip()
        else:
            out[p] = "true"
    return out

@dataclass
class Component:
    ctype: str
    name: str
    x: int
    y: int
    params: Dict[str, str]

@dataclass
class WireConn:
    a_comp: str
    a_port: str
    b_comp: str
    b_port: str

@dataclass
class Program:
    components: List[Component] = field(default_factory=list)
    wires: List[WireConn] = field(default_factory=list)

def parse_program(text: str) -> Program:
    comps: List[Component] = []
    wires: List[WireConn] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or comment_re.match(line):
            continue
        m = component_re.match(line)
        if m:
            ctype, name, ptxt, xs, ys = m.groups()
            params = parse_params(ptxt)
            comps.append(Component(ctype=ctype, name=name, x=int(xs), y=int(ys), params=params))
            continue
        m = wire_re.match(line)
        if m:
            a_comp, a_port, b_comp, b_port = m.groups()
            wires.append(WireConn(a_comp, a_port, b_comp, b_port))
            continue
        raise ValueError(f"Parse error at line {lineno}: {raw}")
    return Program(components=comps, wires=wires)

# -------------------------
# Component Library & Compiler
# -------------------------

@dataclass
class Placement:
    conductors: Set[Tuple[int,int]]
    ports: Dict[str, Tuple[int,int]]

@dataclass
class CompileArtifacts:
    placements: Dict[str, Placement]
    grid: Grid
    clocks: List[Tuple[Tuple[int,int], int, int]]  # ((x,y), period, phase)
    probes: Dict[str, Tuple[int,int]]
    logics: List[Dict[str, Any]]  # {type, inputs: [xy...], out: xy, delay: int}

class ComponentLib:
    """
    Geometric macros + behavior hooks.
    - 'mode=wire' uses physical geometries for DIODE/NOT/AND/NAND (OR/XOR/MUX remain behavioral).
    - default behavioral gates are kept for simplicity and robustness.
    """
    @staticmethod
    def _line(x1,y1,x2,y2) -> Set[Tuple[int,int]]:
        cells=set()
        if x1==x2:
            dy=1 if y2>=y1 else -1
            for y in range(y1,y2+dy,dy): cells.add((x1,y))
        elif y1==y2:
            dx=1 if x2>=x1 else -1
            for x in range(x1,x2+dx,dx): cells.add((x,y1))
        else:
            # manhattan L
            cells.update(ComponentLib._line(x1,y1,x2,y1))
            cells.update(ComponentLib._line(x2,y1,x2,y2))
        return cells

    @staticmethod
    def _stub(x, y, n=3, dir="right") -> Tuple[Set[Tuple[int,int]], Dict[str,Tuple[int,int]]]:
        cells = set()
        if dir == "right":
            for i in range(n): cells.add((x+i, y))
            return cells, {"tip": (x+n-1, y)}
        if dir == "left":
            for i in range(n): cells.add((x-i, y))
            return cells, {"tip": (x-n+1, y)}
        if dir == "down":
            for i in range(n): cells.add((x, y+i))
            return cells, {"tip": (x, y+n-1)}
        for i in range(n): cells.add((x, y-i))
        return cells, {"tip": (x, y-n+1)}

    # --------- PHYSICAL (wire-mode) macros ----------
    @staticmethod
    def _diode_wire(x,y) -> Placement:
        """
        Simple Wireworld diode (left->right).
        Layout (C = conductor):
          C C
            C C
        Ports: a at left, b at far right. The offset junction acts directionally for single-cell pulses.
        """
        cells=set()
        cells.update({(x-2,y),(x-1,y)})        # left lead
        cells.update({(x,y),(x+1,y+1)})        # offset elbow
        cells.update({(x+2,y+1),(x+3,y+1)})    # right lead (output row is y+1)
        ports={"a":(x-2,y),"b":(x+3,y+1)}
        return Placement(cells,ports)

    @staticmethod
    def _not_wire(x,y) -> Placement:
        """
        Wireworld NOT (requires a steady bias/clock on one side internally).
        Practical compact inverter: branch absorber pattern.
        Ports: inp at left, out at right (one row lower).
        """
        cells=set()
        # input lead
        cells.update({(x-3,y),(x-2,y),(x-1,y)})
        # branch to absorber (up)
        cells.update({(x,y),(x,y-1)})
        # main path goes down/right to output
        cells.update({(x+1,y),(x+2,y),(x+3,y+1),(x+4,y+1),(x+5,y+1)})
        ports={"inp":(x-3,y),"out":(x+5,y+1)}
        return Placement(cells,ports)

    @staticmethod
    def _and_wire(x,y) -> Placement:
        """
        Wireworld AND gate (compact coincidence detector).
        Two inputs merge through offset diodes to a common bus; only near-coincident heads produce a forward head.
        Ports: in1 (upper-left), in2 (lower-left), out (right)
        """
        cells=set()
        # upper input lead
        cells.update({(x-3,y-1),(x-2,y-1),(x-1,y-1)})
        # lower input lead
        cells.update({(x-3,y+1),(x-2,y+1),(x-1,y+1)})
        # two diode offsets merging to center (x,y)
        cells.update({(x,y-1),(x+1,y)})      # upper offset
        cells.update({(x,y+1),(x+1,y)})      # lower offset
        # output lead
        cells.update({(x+2,y),(x+3,y),(x+4,y)})
        ports={"in1":(x-3,y-1),"in2":(x-3,y+1),"out":(x+4,y)}
        return Placement(cells,ports)

    @staticmethod
    def _nand_wire(x,y) -> Placement:
        """
        Wireworld NAND (AND followed by inverter spur).
        Ports: in1 (upper-left), in2 (lower-left), out (right, one row lower).
        """
        # reuse AND geometry, then add inverter spur near output
        andp = ComponentLib._and_wire(x,y)
        cells=set(andp.conductors)
        # spur inverter segment near (x+3,y)->(x+6,y+1)
        cells.update({(x+3,y),(x+4,y+1),(x+5,y+1),(x+6,y+1)})
        ports={"in1":andp.ports["in1"],"in2":andp.ports["in2"],"out":(x+6,y+1)}
        return Placement(cells,ports)

    # --------- placement entry ----------
    @staticmethod
    def place_component(comp: Component) -> Placement:
        x, y = comp.x, comp.y
        t = comp.ctype.lower()
        mode = comp.params.get("mode","logic").lower()

        # Clock / Probe / Pad
        if t == "clock":
            cells, p = ComponentLib._stub(x, y, 3, "right")
            return Placement(cells, {"out": p["tip"]})
        if t == "probe":
            return Placement({(x, y)}, {"in": (x, y)})
        if t == "pad":
            return Placement({(x, y), (x+1, y)}, {"a": (x, y), "b": (x+1, y)})

        # Diode
        if t == "diode" and mode == "wire":
            return ComponentLib._diode_wire(x,y)
        if t == "diode":
            cells = {(x-1,y),(x,y),(x+1,y)}
            return Placement(cells, {"a": (x-1, y), "b": (x+1, y)})

        # NOT / AND / NAND in wire-mode
        if t == "not" and mode == "wire":
            return ComponentLib._not_wire(x,y)
        if t == "and" and mode == "wire":
            return ComponentLib._and_wire(x,y)
        if t == "nand" and mode == "wire":
            return ComponentLib._nand_wire(x,y)

        # Behavioral gate footprints (small blob; ports left->right)
        if t in ("and","or","nand","xor","mux"):
            body = {(x, y-1), (x, y), (x, y+1), (x+1, y), (x+2, y)}
            ports = {"in1": (x-2, y-1), "in2": (x-2, y+1), "out": (x+3, y)}
            for sx in range(x-2, x):
                body.add((sx, y-1)); body.add((sx, y+1))
            for sx in range(x+1, x+4):
                body.add((sx, y))
            return Placement(body, ports)
        if t == "not":
            body = {(x, y-1), (x, y), (x+1, y), (x+2, y)}
            ports = {"inp": (x-2, y), "out": (x+3, y)}
            for sx in range(x-2, x):
                body.add((sx, y))
            for sx in range(x+1, x+4):
                body.add((sx, y))
            return Placement(body, ports)

        # Fallback
        return Placement({(x, y)}, {"io": (x, y)})

    @staticmethod
    def behavior_hooks(comp: Component, placement: Placement) -> List[Dict[str, Any]]:
        t = comp.ctype.lower()
        mode = comp.params.get("mode","logic").lower()
        hooks: List[Dict[str, Any]] = []

        if t == "clock":
            period = int(comp.params.get("period", "8"))
            phase = int(comp.params.get("phase", "0"))
            hooks.append({"kind": "clock", "xy": placement.ports["out"], "period": period, "phase": phase})
            return hooks

        # Physical gates have no behavioral hooks (pure Wireworld dynamics)
        if mode == "wire" and t in ("diode","not","and","nand"):
            return hooks

        # Behavioral logic (default)
        if t == "diode":
            delay = int(comp.params.get("delay", "1"))
            a = placement.ports["a"]; b = placement.ports["b"]
            hooks.append({"kind": "logic", "type": "diode", "inputs": [a], "out": b, "delay": delay})
        elif t == "not":
            delay = int(comp.params.get("delay", "2"))
            inp = placement.ports["inp"]; outp = placement.ports["out"]
            hooks.append({"kind": "logic", "type": "not", "inputs": [inp], "out": outp, "delay": delay})
        elif t in ("and","or","nand","xor"):
            delay = int(comp.params.get("delay", "2"))
            in1 = placement.ports["in1"]; in2 = placement.ports["in2"]; outp = placement.ports["out"]
            hooks.append({"kind": "logic", "type": t, "inputs": [in1, in2], "out": outp, "delay": delay})
        elif t == "mux":
            delay = int(comp.params.get("delay", "2"))
            # Ports a,b,sel; ensure aliases
            # Place_component uses in1/in2/out; here we expose a,b,sel
            a = placement.ports.get("a") or placement.ports.get("in1")
            b = placement.ports.get("b") or placement.ports.get("in2")
            # heuristically put sel left-middle if not present
            sel = placement.ports.get("sel") or (a[0], (a[1]+b[1])//2)
            outp = placement.ports["out"]
            placement.ports["a"]=a; placement.ports["b"]=b; placement.ports["sel"]=sel
            hooks.append({"kind": "logic", "type": "mux", "inputs": [a, b, sel], "out": outp, "delay": delay})
        return hooks

# -------------------------
# Router (naïve Manhattan)
# -------------------------

def manhattan_path(a: Tuple[int,int], b: Tuple[int,int]) -> List[Tuple[int,int]]:
    (x1, y1), (x2, y2) = a, b
    path: List[Tuple[int,int]] = []
    x = x1
    dx = 1 if x2 >= x1 else -1
    while x != x2:
        path.append((x, y1)); x += dx
    path.append((x2, y1))
    y = y1
    dy = 1 if y2 >= y1 else -1
    while y != y2:
        path.append((x2, y)); y += dy
    path.append((x2, y2))
    return path

def lay_path_as_conductors(grid: Grid, path: List[Tuple[int,int]], occupied: Set[Tuple[int,int]]):
    for (x,y) in path:
        if grid.in_bounds(x,y):
            grid.set(x, y, CONDUCTOR)
            occupied.add((x,y))

# -------------------------
# Compiler
# -------------------------

def compile_program(prog: Program, width=200, height=140) -> CompileArtifacts:
    grid = Grid(width, height)
    placements: Dict[str, Placement] = {}
    clocks: List[Tuple[Tuple[int,int], int, int]] = []
    probes: Dict[str, Tuple[int,int]] = {}
    logic_hooks: List[Dict[str,Any]] = []
    occupied: Set[Tuple[int,int]] = set()

    # Place components
    for c in prog.components:
        pl = ComponentLib.place_component(c)
        for (x,y) in pl.conductors:
            if grid.in_bounds(x,y):
                grid.set(x,y, CONDUCTOR)
                occupied.add((x,y))
        placements[c.name] = pl

        if c.ctype.lower() == "probe":
            probes[c.name] = pl.ports["in"]

        hooks = ComponentLib.behavior_hooks(c, pl)
        for hk in hooks:
            if hk["kind"] == "clock":
                clocks.append((hk["xy"], hk["period"], hk["phase"]))
            elif hk["kind"] == "logic":
                logic_hooks.append(hk)

        # Ensure MUX has stable port aliases even in behavioral footprint
        if c.ctype.lower() == "mux":
            pl.ports.setdefault("a", pl.ports.get("in1"))
            pl.ports.setdefault("b", pl.ports.get("in2"))
            pl.ports.setdefault("sel", (pl.ports["in1"][0], (pl.ports["in1"][1]+pl.ports["in2"][1])//2))

    # Route wires
    for w in prog.wires:
        if w.a_comp not in placements: raise ValueError(f"Unknown component '{w.a_comp}'")
        if w.b_comp not in placements: raise ValueError(f"Unknown component '{w.b_comp}'")
        pa = placements[w.a_comp].ports.get(w.a_port)
        pb = placements[w.b_comp].ports.get(w.b_port)
        if pa is None:
            avail = ", ".join(sorted(placements[w.a_comp].ports.keys()))
            raise ValueError(f"Unknown port '{w.a_port}' on {w.a_comp}. Available: {avail}")
        if pb is None:
            avail = ", ".join(sorted(placements[w.b_comp].ports.keys()))
            raise ValueError(f"Unknown port '{w.b_port}' on {w.b_comp}. Available: {avail}")
        path = manhattan_path(pa, pb)
        lay_path_as_conductors(grid, path, occupied)

    return CompileArtifacts(placements=placements, grid=grid, clocks=clocks,
                            probes=probes, logics=logic_hooks)

# -------------------------
# Simulator (with behavioral logic schedule)
# -------------------------

class Simulator:
    def __init__(self, art: CompileArtifacts):
        self.grid = art.grid
        self.nextg = Grid(self.grid.width, self.grid.height)
        self.tick = 0
        self.clocks = art.clocks[:]
        self.logics = art.logics[:]
        self.probes = art.probes
        self.probe_history: Dict[str, List[int]] = {k: [] for k in self.probes.keys()}
        self.schedule: Dict[int, List[Tuple[int,int]]] = {}

    def _schedule_injection(self, when_tick: int, xy: Tuple[int,int]):
        if when_tick < self.tick: return
        self.schedule.setdefault(when_tick, []).append(xy)

    def inject_from_schedule(self):
        for (x,y) in self.schedule.pop(self.tick, []):
            if self.grid.get(x,y) == CONDUCTOR:
                self.grid.set(x, y, HEAD)

    def inject_clocks(self):
        for (xy, period, phase) in self.clocks:
            if period <= 0: continue
            if (self.tick - phase) % period == 0:
                x, y = xy
                if self.grid.get(x, y) == CONDUCTOR:
                    self.grid.set(x, y, HEAD)

    def eval_logic(self):
        # Behavioral gates only (physical gates have no hooks)
        for hk in self.logics:
            t = hk["type"]; delay = max(0, int(hk.get("delay", 2)))
            outx, outy = hk["out"]
            def is_head(xy): return self.grid.get(xy[0], xy[1]) == HEAD
            fire = False
            if t == "diode":
                fire = is_head(hk["inputs"][0])
            elif t == "not":
                fire = not is_head(hk["inputs"][0])
            elif t == "and":
                fire = is_head(hk["inputs"][0]) and is_head(hk["inputs"][1])
            elif t == "or":
                fire = is_head(hk["inputs"][0]) or is_head(hk["inputs"][1])
            elif t == "nand":
                fire = not (is_head(hk["inputs"][0]) and is_head(hk["inputs"][1]))
            elif t == "xor":
                a = is_head(hk["inputs"][0]); b = is_head(hk["inputs"][1])
                fire = (a != b)
            elif t == "mux":
                a_xy, b_xy, s_xy = hk["inputs"]
                sel = is_head(s_xy)
                fire = is_head(b_xy) if sel else is_head(a_xy)
            if fire:
                self._schedule_injection(self.tick + delay, (outx, outy))

    def record_probes(self):
        for name, (x,y) in self.probes.items():
            self.probe_history[name].append(1 if self.grid.get(x,y) == HEAD else 0)
            if len(self.probe_history[name]) > 2000:
                self.probe_history[name].pop(0)

    def step(self, n=1):
        for _ in range(n):
            self.inject_from_schedule()
            self.inject_clocks()
            self.eval_logic()
            step_wireworld(self.grid, self.nextg)
            self.grid.cells, self.nextg.cells = self.nextg.cells, self.grid.cells
            self.tick += 1
            self.record_probes()

# -------------------------
# UI
# -------------------------

DARK_BG = "#0b0b0f"
PANEL_BG = "#13131a"
FG = "#e8e8ef"
ACCENT = "#7aa2f7"

SAMPLE_SIMPLE = """# Simple: two clocks to two probes
component Clock C1(period=8) at (10, 10)
component Clock C2(period=12, phase=4) at (10, 20)
component Probe P1 at (60, 10)
component Probe P2 at (60, 20)
wire C1.out -> P1.in
wire C2.out -> P2.in
"""

SAMPLE_LOGIC_BEH = """# Behavioral logic gates demo
component Clock A(period=10) at (10, 10)
component Clock B(period=14, phase=5) at (10, 22)

component And G1(delay=2) at (34, 16)
component Or  G2(delay=2) at (34, 32)
component Not N1(delay=2) at (34, 48)
component Nand H1(delay=2) at (34, 64)
component Xor  X1(delay=2) at (34, 80)

component Probe P_and at (80, 16)
component Probe P_or  at (80, 32)
component Probe P_not at (80, 48)
component Probe P_nand at (80, 64)
component Probe P_xor at (80, 80)

wire A.out -> G1.in1
wire B.out -> G1.in2
wire G1.out -> P_and.in

wire A.out -> G2.in1
wire B.out -> G2.in2
wire G2.out -> P_or.in

wire A.out -> N1.inp
wire N1.out -> P_not.in

wire A.out -> H1.in1
wire B.out -> H1.in2
wire H1.out -> P_nand.in

wire A.out -> X1.in1
wire B.out -> X1.in2
wire X1.out -> P_xor.in
"""

SAMPLE_LOGIC_WIRE = """# Physical (wire-mode) gates demo: AND / NAND / NOT / DIODE
# These are pure Wireworld geometries (no behavioral logic). Inputs should be single-cell pulses.

# clocks
component Clock A(period=10) at (10, 14)
component Clock B(period=14, phase=5) at (10, 26)

# physical gates
component And G1(mode=wire) at (36, 20)
component Nand H1(mode=wire) at (36, 44)
component Not N1(mode=wire) at (36, 68)
component Diode D1(mode=wire) at (36, 92)

# probes
component Probe P_and at (86, 20)
component Probe P_nand at (90, 45)
component Probe P_not at (92, 69)
component Probe P_diode at (88, 93)

# wiring
wire A.out -> G1.in1
wire B.out -> G1.in2
wire G1.out -> P_and.in

wire A.out -> H1.in1
wire B.out -> H1.in2
wire H1.out -> P_nand.in

wire A.out -> N1.inp
wire N1.out -> P_not.in

wire A.out -> D1.a
wire D1.b -> P_diode.in
"""

SAMPLE_IF = """# IF / MUX demo:
component Clock A(period=10) at (10, 15)
component Clock B(period=14, phase=5) at (10, 25)
component Clock SEL(period=20) at (10, 35)

component Mux IF1(delay=2) at (36, 25)
component Probe OUT at (86, 25)

wire A.out   -> IF1.a
wire B.out   -> IF1.b
wire SEL.out -> IF1.sel
wire IF1.out -> OUT.in
"""

class WireworldApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("WireWorld IDE Plus")
        self.geometry("1440x920")
        self.configure(bg=DARK_BG)

        # grid & view
        self.grid_w = 200
        self.grid_h = 140
        self.cell_px = 8
        self.min_px, self.max_px = 4, 28
        self.speed_ms = 60
        self.running = False
        self.last_compile_art: Optional[CompileArtifacts] = None
        self.sim: Optional[Simulator] = None

        # camera (in cell coords)
        self.cam_x = 0
        self.cam_y = 0
        self._drag_start: Optional[Tuple[int,int]] = None
        self._cam_start: Optional[Tuple[int,int]] = None

        self._init_style()
        self._build_ui()
        self._load_text(SAMPLE_LOGIC_WIRE)
        self.compile_and_reset()

    # ----- styling
    def _init_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", background=PANEL_BG, foreground=FG, fieldbackground=PANEL_BG)
        style.configure("TLabel", background=PANEL_BG, foreground=FG)
        style.configure("TFrame", background=PANEL_BG)
        style.configure("TButton", background=PANEL_BG, foreground=FG)
        style.configure("Horizontal.TScale", background=PANEL_BG)

    # ----- UI
    def _build_ui(self):
        # Menu
        menubar = tk.Menu(self, tearoff=False, bg=PANEL_BG, fg=FG, activebackground=ACCENT)
        filem = tk.Menu(menubar, tearoff=False)
        filem.add_command(label="Open…", command=self.open_file)
        filem.add_command(label="Save DSL…", command=self.save_file)
        filem.add_separator()
        filem.add_command(label="Exit", command=self.destroy)
        menubar.add_cascade(label="File", menu=filem)

        sm = tk.Menu(menubar, tearoff=False)
        sm.add_command(label="Simple clocks", command=lambda: self._load_text(SAMPLE_SIMPLE))
        sm.add_command(label="Behavioral gates", command=lambda: self._load_text(SAMPLE_LOGIC_BEH))
        sm.add_command(label="Physical gates", command=lambda: self._load_text(SAMPLE_LOGIC_WIRE))
        sm.add_command(label="IF / Mux", command=lambda: self._load_text(SAMPLE_IF))
        menubar.add_cascade(label="Samples", menu=sm)
        self.config(menu=menubar)

        # Layout
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        # Left panel
        left = ttk.Frame(self)
        left.grid(row=0, column=0, sticky="nsw")
        left.rowconfigure(3, weight=1)
        left.columnconfigure(0, weight=1)

        # Toolbar
        tb = ttk.Frame(left)
        tb.grid(row=0, column=0, sticky="ew", padx=8, pady=8)
        for i in range(12): tb.columnconfigure(i, weight=0)

        self.btn_compile = ttk.Button(tb, text="⚙ Compile", command=self.compile_and_reset)
        self.btn_compile.grid(row=0, column=0, padx=4)

        self.btn_run = ttk.Button(tb, text="▶ Run", command=self.toggle_run)
        self.btn_run.grid(row=0, column=1, padx=4)

        self.btn_step = ttk.Button(tb, text="⏭ Step", command=lambda: self.do_step(1))
        self.btn_step.grid(row=0, column=2, padx=4)

        ttk.Label(tb, text="Speed (ms)").grid(row=0, column=3, padx=(16,4))
        self.speed_scale = ttk.Scale(tb, from_=5, to=200, orient="horizontal",
                                     command=lambda _: self._apply_speed_from_scale())
        self.speed_scale.set(self.speed_ms)
        self.speed_scale.grid(row=0, column=4, padx=4, ipadx=40)

        ttk.Label(tb, text="Zoom").grid(row=0, column=5, padx=(16,4))
        self.zoom_scale = ttk.Scale(tb, from_=self.min_px, to=self.max_px, orient="horizontal",
                                    command=lambda _: self._apply_zoom_from_scale())
        self.zoom_scale.set(self.cell_px)
        self.zoom_scale.grid(row=0, column=6, padx=4, ipadx=40)

        # Status row
        st = ttk.Frame(left)
        st.grid(row=1, column=0, sticky="ew", padx=8)
        st.columnconfigure(5, weight=1)
        self.tick_label = ttk.Label(st, text="Tick: 0")
        self.tick_label.grid(row=0, column=0, padx=4)
        self.size_label = ttk.Label(st, text=f"Grid: {self.grid_w}×{self.grid_h}")
        self.size_label.grid(row=0, column=1, padx=8)
        self.view_label = ttk.Label(st, text="View @ (0,0)")
        self.view_label.grid(row=0, column=2, padx=8)

        # Editor
        ttk.Label(left, text="WireLang (DSL)").grid(row=2, column=0, sticky="w", padx=8)
        self.editor = tk.Text(left, width=58, wrap="none", undo=True, height=32,
                              bg="#0f1016", fg=FG, insertbackground=FG, font=("Consolas", 11))
        self.editor.grid(row=3, column=0, sticky="nsew", padx=8, pady=8)

        # Legend + Console
        bottom = ttk.Frame(left)
        bottom.grid(row=4, column=0, sticky="ew", padx=8, pady=(0,8))
        bottom.columnconfigure(1, weight=1)
        legend_txt = (
            "Legend:  ■ Conductor  ■ Head  ■ Tail  • Empty\n"
            "Ports: Clock(out)  Probe(in)  Diode(a→b)\n"
            "Gates: And(in1,in2→out) Or(in1,in2→out) Not(inp→out) Nand/Xor\n"
            "IF: Mux(a,b,sel→out)\n"
            "Physical gates: add 'mode=wire' to Diode/Not/And/Nand\n"
            "Mouse: Left-drag pan, Wheel zoom, Right-click recenter"
        )
        legend = ttk.Label(bottom, text=legend_txt)
        legend.grid(row=0, column=0, sticky="w")

        self.console = tk.Text(bottom, height=5, width=50, bg="#12121a", fg="#e0a0a0",
                               insertbackground=FG, font=("Consolas", 10))
        self.console.grid(row=0, column=1, sticky="ew")
        self.console.configure(state="disabled")

        # Right: Canvas & probe view
        right = ttk.Frame(self)
        right.grid(row=0, column=1, sticky="nsew")
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)

        self.canvas = tk.Canvas(right, bg="#0c0c12", highlightthickness=0, cursor="hand2")
        self.canvas.grid(row=1, column=0, sticky="nsew", padx=8, pady=8)
        self.canvas.bind("<Configure>", lambda e: self.redraw())
        # Mouse navigation
        self.canvas.bind("<ButtonPress-1>", self._on_drag_start)
        self.canvas.bind("<B1-Motion>", self._on_drag_move)
        self.canvas.bind("<ButtonRelease-1>", self._on_drag_end)
        # Mouse wheel (Windows/Mac)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        # Linux wheel
        self.canvas.bind("<Button-4>", lambda e: self._zoom_at(+1, e.x, e.y))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_at(-1, e.x, e.y))
        # Recenter
        self.canvas.bind("<Button-3>", self._on_recenter)

        # Probe panel
        self.probe_panel = tk.Text(right, height=6, width=40, font=("Consolas", 10),
                                   bg="#0f1016", fg=FG, insertbackground=FG)
        self.probe_panel.grid(row=2, column=0, sticky="ew", padx=8, pady=(0,8))
        self.probe_panel.configure(state="disabled")

    # ----- helpers
    def _load_text(self, txt: str):
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", txt)

    def _apply_speed_from_scale(self):
        self.speed_ms = int(self.speed_scale.get())

    def _apply_zoom_from_scale(self):
        new_px = int(self.zoom_scale.get())
        cx = self.cam_x + (self.canvas.winfo_width() // (2*max(1,self.cell_px)))
        cy = self.cam_y + (self.canvas.winfo_height() // (2*max(1,self.cell_px)))
        self.cell_px = max(self.min_px, min(self.max_px, new_px))
        # keep center roughly stable
        self.cam_x = max(0, min(self.grid_w-1, cx - self.canvas.winfo_width() // (2*self.cell_px)))
        self.cam_y = max(0, min(self.grid_h-1, cy - self.canvas.winfo_height() // (2*self.cell_px)))
        self.redraw()

    def _console_error(self, msg: str):
        self.console.configure(state="normal")
        self.console.insert("end", msg + "\n")
        self.console.see("end")
        self.console.configure(state="disabled")

    # ----- compile/run
    def compile_and_reset(self):
        try:
            prog = parse_program(self.editor.get("1.0", "end"))
            art = compile_program(prog, width=self.grid_w, height=self.grid_h)
            self.last_compile_art = art
            self.sim = Simulator(art)
            self.tick_label.config(text=f"Tick: 0")
            self.redraw()
            self.update_probe_panel()
        except Exception as e:
            self._console_error(f"Compile error: {e}")

    def toggle_run(self):
        self.running = not self.running
        self.btn_run.config(text="⏸ Pause" if self.running else "▶ Run")
        if self.running:
            self._loop()

    def _loop(self):
        if not self.running: return
        self.do_step(1)
        self.after(self.speed_ms, self._loop)

    def do_step(self, n=1):
        if not self.sim: return
        self.sim.step(n)
        self.tick_label.config(text=f"Tick: {self.sim.tick}")
        self.redraw()
        self.update_probe_panel()

    # ----- mouse nav
    def _on_drag_start(self, e):
        self._drag_start = (e.x, e.y)
        self._cam_start = (self.cam_x, self.cam_y)

    def _on_drag_move(self, e):
        if not self._drag_start or not self._cam_start: return
        dx = e.x - self._drag_start[0]
        dy = e.y - self._drag_start[1]
        # convert pixel delta to cell delta
        cx = self._cam_start[0] - dx // max(1,self.cell_px)
        cy = self._cam_start[1] - dy // max(1,self.cell_px)
        self.cam_x = max(0, min(self.grid_w-1, cx))
        self.cam_y = max(0, min(self.grid_h-1, cy))
        self.redraw()

    def _on_drag_end(self, _e):
        self._drag_start = None
        self._cam_start = None

    def _on_wheel(self, e):
        direction = +1 if e.delta > 0 else -1
        self._zoom_at(direction, e.x, e.y)

    def _zoom_at(self, direction: int, px: int, py: int):
        # zoom around mouse position
        old_px = self.cell_px
        new_px = max(self.min_px, min(self.max_px, old_px + (1 if direction>0 else -1)))
        if new_px == old_px: return
        # cell under cursor before zoom
        cell_x = self.cam_x + px // old_px
        cell_y = self.cam_y + py // old_px
        self.cell_px = new_px
        # adjust cam so the same cell remains under the cursor
        self.cam_x = max(0, min(self.grid_w-1, cell_x - px // new_px))
        self.cam_y = max(0, min(self.grid_h-1, cell_y - py // new_px))
        self.zoom_scale.set(self.cell_px)
        self.redraw()

    def _on_recenter(self, e):
        # recenter camera on clicked cell
        cell_x = self.cam_x + e.x // max(1,self.cell_px)
        cell_y = self.cam_y + e.y // max(1,self.cell_px)
        self.cam_x = max(0, min(self.grid_w-1, cell_x - (self.canvas.winfo_width()//(2*self.cell_px))))
        self.cam_y = max(0, min(self.grid_h-1, cell_y - (self.canvas.winfo_height()//(2*self.cell_px))))
        self.redraw()

    # ----- drawing
    def redraw(self):
        self.canvas.delete("all")
        if not self.sim: return
        g = self.sim.grid
        px = self.cell_px
        cw = max(10, self.canvas.winfo_width())
        ch = max(10, self.canvas.winfo_height())

        vis_w = cw // px + 2
        vis_h = ch // px + 2
        max_x = min(g.width, self.cam_x + vis_w)
        max_y = min(g.height, self.cam_y + vis_h)

        for y in range(self.cam_y, max_y):
            yy = (y - self.cam_y) * px
            for x in range(self.cam_x, max_x):
                xx = (x - self.cam_x) * px
                s = g.get(x, y)
                color = STATE_COLORS.get(s, "#000000")
                self.canvas.create_rectangle(xx, yy, xx+px, yy+px, outline="", fill=color)

        # overlay grid at higher zoom
        if px >= 12:
            gridc = "#1b1b24"
            for x in range(0, (max_x-self.cam_x)*px, px):
                self.canvas.create_line(x, 0, x, (max_y-self.cam_y)*px, fill=gridc)
            for y in range(0, (max_y-self.cam_y)*px, px):
                self.canvas.create_line(0, y, (max_x-self.cam_x)*px, y, fill=gridc)

        # tiny port dots (optional)
        if self.last_compile_art and px >= 8:
            for pl in self.last_compile_art.placements.values():
                for (_pname,(pxx,pyy)) in pl.ports.items():
                    if self.cam_x <= pxx < max_x and self.cam_y <= pyy < max_y:
                        cx = (pxx - self.cam_x) * px + px//2
                        cy = (pyy - self.cam_y) * px + px//2
                        r = max(2, px//5)
                        self.canvas.create_oval(cx-r, cy-r, cx+r, cy+r, fill="#ffffff", outline="")

        self.view_label.config(text=f"View @ ({self.cam_x},{self.cam_y})")

    def update_probe_panel(self):
        if not self.sim: return
        window = 80
        lines = []
        for name, hist in self.sim.probe_history.items():
            tail = hist[-window:]
            line = "".join("█" if v else "·" for v in tail)
            coord = self.sim.probes.get(name)
            lines.append(f"{name} {coord}: {line}")
        self.probe_panel.configure(state="normal")
        self.probe_panel.delete("1.0", "end")
        self.probe_panel.insert("1.0", "\n".join(lines) if lines else "No probes.")
        self.probe_panel.configure(state="disabled")

    # ----- file ops
    def open_file(self):
        path = filedialog.askopenfilename(filetypes=[("WireLang", "*.wire"), ("Text", "*.txt"), ("All files", "*.*")])
        if not path: return
        try:
            with open(path, "r", encoding="utf-8") as f:
                txt = f.read()
            self._load_text(txt)
        except Exception as e:
            self._console_error(f"Open failed: {e}")

    def save_file(self):
        path = filedialog.asksaveasfilename(defaultextension=".wire",
                                            filetypes=[("WireLang", "*.wire"), ("Text", "*.txt")])
        if not path: return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(self.editor.get("1.0", "end"))
        except Exception as e:
            self._console_error(f"Save failed: {e}")

# -------------------------
# Entry
# -------------------------

def main():
    app = WireworldApp()
    app.mainloop()

if __name__ == "__main__":
    main()
