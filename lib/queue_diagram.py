"""Verify that docs/queue-diagram.html stays faithful to the queue code.

Reads order states, simq job states, and fleet computers straight from Jolly's
Python and Go implementations and checks that every one appears visibly in both
the desktop (.jolly-diagram-wide) and phone (.jolly-diagram-tall) SVGs.
"""
from __future__ import annotations

import ast
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import order_queue
import order_waits
import simq_place
import work_record

REPO = Path(__file__).resolve().parent.parent
DIAGRAM = REPO / "docs" / "queue-diagram.html"

_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.S)
_GO_HOST_BLOCK_RE = re.compile(r"func defaultHosts\(\)\s*\[\]Host\s*\{(.*?)\n\}", re.S)
_GO_HOST_NAME_RE = re.compile(r'Name:\s*"([^"]+)"')
_GO_STATE_RE = re.compile(r'(?:S\("state"\)\s*[!=]=\s*"([a-z_]+)"|j\["state"\][^=\n]*=\s*"([a-z_]+)")')
_ORDER_UPDATE_RE = re.compile(r"UPDATE orders SET[^;]*?status\s*=\s*'([a-z_]+)'")


def code_order_states(repo: Path = REPO) -> set[str]:
    """Every order status declared or written by the order ledger code."""
    states = set(order_waits.ACTIVE) | set(order_queue.QUEUED) | set(work_record.OVER) | set(work_record.HELD)
    board_main = (repo / "bin" / "board_main.py").read_text(encoding="utf-8")
    states.update(_ORDER_UPDATE_RE.findall(board_main))
    return states


def _py_simq_states(paths: list[Path]) -> set[str]:
    """Every string literal assigned to or compared against a job's `state` key in Python simq."""
    found: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                left_is_state = (
                    isinstance(node.left, ast.Subscript)
                    and isinstance(node.left.slice, ast.Constant)
                    and node.left.slice.value == "state"
                ) or (
                    isinstance(node.left, ast.Call)
                    and isinstance(node.left.func, ast.Attribute)
                    and node.left.func.attr == "get"
                    and node.left.args
                    and isinstance(node.left.args[0], ast.Constant)
                    and node.left.args[0].value == "state"
                )
                if left_is_state:
                    for comp in node.comparators:
                        if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                            found.add(comp.value)
            elif isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "state" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        found.add(kw.value.value)
    return found


def _go_simq_states(paths: list[Path]) -> set[str]:
    """Every job `state` string literal in the Go queue implementation."""
    found: set[str] = set()
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for a, b in _GO_STATE_RE.findall(text):
            val = a or b
            if val:
                found.add(val)
    return found


def code_simq_states(repo: Path = REPO) -> tuple[set[str], set[str], set[str]]:
    """Return (union, python_states, go_states) for simq job states, including idle/ended lifecycle states."""
    py = _py_simq_states([repo / "bin" / "simq", repo / "lib" / "simq_lead.py"])
    go = _go_simq_states([repo / "go" / "internal" / "lead" / "lead.go", repo / "go" / "internal" / "client" / "client.go"])
    # Also include `idle` (job giving back cores while waiting) and `ended` (job finished & room freed)
    # when those transitions exist in simq_lead.py.
    lead_text = (repo / "lib" / "simq_lead.py").read_text(encoding="utf-8")
    extra: set[str] = set()
    if 'job["idle"] = True' in lead_text:
        extra.add("idle")
    if '"ended"' in lead_text:
        extra.add("ended")
    return (py | go | extra), py, go


def code_computers(repo: Path = REPO) -> tuple[list[str], list[str], list[str]]:
    """Return (union_ordered, python_hosts, go_hosts) from simq_place.DEFAULT_HOSTS and go/internal/place/hosts.go."""
    py = [str(h["name"]) for h in simq_place.DEFAULT_HOSTS]
    hosts_go = (repo / "go" / "internal" / "place" / "hosts.go").read_text(encoding="utf-8")
    m = _GO_HOST_BLOCK_RE.search(hosts_go)
    go = _GO_HOST_NAME_RE.findall(m.group(1)) if m else []
    union = list(dict.fromkeys([*py, *go]))
    return union, py, go


def _has_token(text: str, token: str) -> bool:
    """Case-insensitive whole-token check so e.g. 'ops' does not falsely match 'ops-burst' alone."""
    pattern = rf"(?<![a-z0-9_-]){re.escape(token.lower())}(?![a-z0-9_-])"
    return bool(re.search(pattern, text.lower()))


def parse_svgs(html_text: str) -> dict[str, ET.Element]:
    """Extract and XML-parse the desktop (wide) and phone (tall) SVG elements."""
    out: dict[str, ET.Element] = {}
    for raw in _SVG_RE.findall(html_text):
        root = ET.fromstring(raw)
        cls = (root.attrib.get("class") or "").split()
        if "jolly-diagram-wide" in cls:
            out["wide"] = root
        elif "jolly-diagram-tall" in cls:
            out["tall"] = root
    return out


def _visible_text(el: ET.Element) -> str:
    return "\n".join("".join(node.itertext()).strip() for node in el.iter() if node.tag.endswith("text"))


def _section_text(svg: ET.Element, name: str) -> str | None:
    parts = [
        _visible_text(node)
        for node in svg.iter()
        if node.attrib.get("data-section") == name
    ]
    return "\n".join(parts) if parts else None


def validate_diagram(
    html_text: str,
    *,
    order_states: set[str] | None = None,
    simq_states: set[str] | None = None,
    computers: list[str] | None = None,
    py_simq_states: set[str] | None = None,
    go_simq_states: set[str] | None = None,
    py_computers: list[str] | None = None,
    go_computers: list[str] | None = None,
    repo: Path = REPO,
) -> list[str]:
    """Validate diagram markup, accessibility, code sync, and coverage of every state and computer."""
    failures: list[str] = []

    if order_states is None:
        order_states = code_order_states(repo)
    if simq_states is None or py_simq_states is None or go_simq_states is None:
        u_simq, py_s, go_s = code_simq_states(repo)
        simq_states = u_simq if simq_states is None else simq_states
        py_simq_states = py_s if py_simq_states is None else py_simq_states
        go_simq_states = go_s if go_simq_states is None else go_simq_states
    if computers is None or py_computers is None or go_computers is None:
        u_hosts, py_h, go_h = code_computers(repo)
        computers = u_hosts if computers is None else computers
        py_computers = py_h if py_computers is None else py_computers
        go_computers = go_h if go_computers is None else go_computers

    if py_simq_states != go_simq_states:
        failures.append(f"Python and Go simq states diverge: py={sorted(py_simq_states)} go={sorted(go_simq_states)}")
    if py_computers != go_computers:
        failures.append(f"Python and Go default hosts diverge: py={py_computers} go={go_computers}")

    if "—" in html_text or " -- " in html_text:
        failures.append("diagram contains banned em-dash or spaced double-hyphen (breaks impulsearc site check)")

    try:
        svgs = parse_svgs(html_text)
    except ET.ParseError as exc:
        return [*failures, f"invalid SVG XML: {exc}"]

    for variant in ("wide", "tall"):
        if variant not in svgs:
            failures.append(f"missing .jolly-diagram-{variant} <svg>")
            continue
        svg = svgs[variant]
        if svg.attrib.get("role") != "img" or not (svg.attrib.get("aria-label") or "").strip():
            failures.append(f"{variant} SVG missing role='img' or aria-label")
        vb = (svg.attrib.get("viewBox") or "").split()
        if len(vb) != 4:
            failures.append(f"{variant} SVG missing valid 4-number viewBox")
        else:
            vx, vy, vw, vh = (float(x) for x in vb)
            for el in svg.iter():
                if el.tag.endswith("text"):
                    tx = float(el.attrib.get("x", 0))
                    ty = float(el.attrib.get("y", 0))
                    if not (vx <= tx <= vx + vw and vy <= ty <= vy + vh):
                        failures.append(f"{variant} SVG <text> outside viewBox at ({tx}, {ty})")

        text = _visible_text(svg)
        orders_text = _section_text(svg, "orders")
        simq_text = _section_text(svg, "simq")
        fleet_text = _section_text(svg, "fleet")

        if orders_text is None:
            failures.append(f"{variant} SVG missing data-section='orders'")
        else:
            for st in sorted(order_states):
                if not _has_token(orders_text, st):
                    failures.append(f"{variant} SVG orders section missing order state {st!r}")

        if simq_text is None:
            failures.append(f"{variant} SVG missing data-section='simq'")
        else:
            for st in sorted(simq_states):
                if not _has_token(simq_text, st):
                    failures.append(f"{variant} SVG simq section missing simq state {st!r}")

        if fleet_text is None:
            failures.append(f"{variant} SVG missing data-section='fleet'")
        else:
            for host in computers:
                if not _has_token(fleet_text, host):
                    failures.append(f"{variant} SVG fleet section missing computer {host!r}")

        for concept, tokens in (
            ("waiting list", ("waiting list",)),
            ("freeing", ("freed", "frees")),
            ("agent", ("agent",)),
            ("cores & memory", ("cores", "ram")),
            ("delivery", ("delivery",)),
        ):
            if not all(t in text.lower() for t in tokens):
                failures.append(f"{variant} SVG missing required queue concept {concept!r}")

    return failures
