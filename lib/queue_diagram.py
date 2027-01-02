"""Verify that docs/queue-diagram.html stays faithful to the queue code.

Reads order states, simq job states, and fleet computers straight from Jolly's
Go implementation and checks that every one appears visibly in both
the desktop (.jolly-diagram-wide) and phone (.jolly-diagram-tall) SVGs.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import order_queue
import order_waits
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


def code_simq_states(repo: Path = REPO) -> set[str]:
    """Every state of a queue job, the lifecycle states `idle` (a job giving back cores while it waits) and `ended` included."""
    lead = repo / "go" / "internal" / "lead" / "lead.go"
    found = _go_simq_states([lead, repo / "go" / "internal" / "client" / "client.go"])
    text = lead.read_text(encoding="utf-8")
    if 'j["idle"] = true' in text:
        found.add("idle")
    if '"ended"' in text:
        found.add("ended")
    return found


def code_computers(repo: Path = REPO) -> list[str]:
    """The queue's default computers, from go/internal/place/hosts.go."""
    hosts_go = (repo / "go" / "internal" / "place" / "hosts.go").read_text(encoding="utf-8")
    m = _GO_HOST_BLOCK_RE.search(hosts_go)
    return _GO_HOST_NAME_RE.findall(m.group(1)) if m else []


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
    repo: Path = REPO,
) -> list[str]:
    """Validate diagram markup, accessibility, code sync, and coverage of every state and computer."""
    failures: list[str] = []

    if order_states is None:
        order_states = code_order_states(repo)
    if simq_states is None:
        simq_states = code_simq_states(repo)
    if computers is None:
        computers = code_computers(repo)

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
