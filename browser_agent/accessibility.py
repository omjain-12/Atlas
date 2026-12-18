from typing import Any, Dict, List, Optional, Tuple

from .models import AccessibilityNode

SKIP_AX_ROLES = {"none", "InlineTextBox", "LineBreak"}


def _prop_map(raw_node: Dict[str, Any]) -> Dict[str, Any]:
    props: Dict[str, Any] = {}
    for item in raw_node.get("properties") or []:
        name = item.get("name")
        value = item.get("value", {})
        if name:
            props[name] = value.get("value")
    return props


def _ax_value(field: Any) -> str:
    if isinstance(field, dict):
        val = field.get("value")
        return "" if val is None else str(val)
    return ""


def fetch_accessibility_tree(
    page: Any,
    max_nodes: int = 120,
    root_selector: Optional[str] = None,
    include_bounds: bool = False,
) -> Tuple[List[AccessibilityNode], int, bool, str]:
    """Fetch a bounded accessibility tree using CDP, falling back to aria_snapshot."""
    max_nodes = max(1, min(max_nodes, 250))
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        target_backend_id: Optional[int] = None
        if root_selector:
            doc = cdp.send("DOM.getDocument", {"depth": 1})
            root_id = doc.get("root", {}).get("nodeId")
            if root_id:
                queried = cdp.send(
                    "DOM.querySelector",
                    {"nodeId": root_id, "selector": root_selector},
                )
                node_id = queried.get("nodeId")
                if not node_id:
                    return [], 0, False, "cdp_ax_tree"
                desc = cdp.send("DOM.describeNode", {"nodeId": node_id})
                target_backend_id = desc.get("node", {}).get("backendNodeId")

        raw = cdp.send("Accessibility.getFullAXTree", {"depth": 12})
        raw_nodes = raw.get("nodes") or []
        if not isinstance(raw_nodes, list):
            return [], 0, False, "cdp_ax_tree"

        by_id = {n.get("nodeId"): n for n in raw_nodes if n.get("nodeId")}
        root_ax_id = None
        if target_backend_id is not None:
            for n in raw_nodes:
                if n.get("backendDOMNodeId") == target_backend_id:
                    root_ax_id = n.get("nodeId")
                    break
            if root_ax_id is None:
                return [], 0, False, "cdp_ax_tree"
        elif raw_nodes:
            root_ax_id = raw_nodes[0].get("nodeId")

        collected: List[AccessibilityNode] = []
        total_meaningful = 0
        stack: List[Tuple[str, int]] = [(root_ax_id, 0)] if root_ax_id else []
        visited = set()
        bounds_resolved = 0

        while stack:
            ax_id, depth = stack.pop()
            if ax_id in visited or ax_id not in by_id:
                continue
            visited.add(ax_id)
            node = by_id[ax_id]
            child_ids = node.get("childIds") or []

            role = _ax_value(node.get("role"))
            name = _ax_value(node.get("name"))
            value = _ax_value(node.get("value")) or None
            props = _prop_map(node)
            ignored = bool(node.get("ignored", False))

            is_password = props.get("inputType") == "password"
            if is_password and value:
                value = "[REDACTED]"

            keep = not ignored and role not in SKIP_AX_ROLES and (
                role not in {"generic", "StaticText"} or bool(name or value)
            )
            if keep:
                total_meaningful += 1
                if len(collected) < max_nodes:
                    bounds = None
                    backend_id = node.get("backendDOMNodeId")
                    if include_bounds and backend_id and bounds_resolved < 40 and role not in {"RootWebArea", "StaticText"}:
                        bounds = _get_node_bounds(cdp, backend_id)
                        bounds_resolved += 1

                    collected.append(
                        AccessibilityNode(
                            node_id=str(ax_id),
                            role=role,
                            name=name[:200],
                            value=value[:200] if value else None,
                            checked=props.get("checked"),
                            selected=props.get("selected"),
                            focused=bool(props.get("focused", False)),
                            disabled=bool(props.get("disabled", False)),
                            bounds=bounds,
                            parent_id=node.get("parentId"),
                            backend_node_id=backend_id,
                            depth=depth,
                            child_count=len(child_ids),
                        )
                    )

            for cid in reversed(child_ids):
                stack.append((cid, depth + 1))

        return collected, total_meaningful, total_meaningful > len(collected), "cdp_ax_tree"
    except Exception:
        return _aria_snapshot_fallback(page, max_nodes, root_selector)
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass


def _get_node_bounds(cdp: Any, backend_node_id: int) -> Optional[Dict[str, int]]:
    try:
        model = cdp.send("DOM.getBoxModel", {"backendNodeId": backend_node_id})
        quad = (model.get("model") or {}).get("content") or []
        if len(quad) >= 8:
            xs = quad[0::2]
            ys = quad[1::2]
            return {
                "x": round(min(xs)),
                "y": round(min(ys)),
                "width": round(max(xs) - min(xs)),
                "height": round(max(ys) - min(ys)),
            }
    except Exception:
        pass
    return None


def _aria_snapshot_fallback(
    page: Any, max_nodes: int, root_selector: Optional[str]
) -> Tuple[List[AccessibilityNode], int, bool, str]:
    try:
        locator = page.locator(root_selector or "body").first
        snapshot = locator.aria_snapshot()
        if not isinstance(snapshot, str) or not snapshot.strip():
            return [], 0, False, "unavailable"
        nodes: List[AccessibilityNode] = []
        lines = [line for line in snapshot.splitlines() if line.strip()]
        for idx, line in enumerate(lines[:max_nodes]):
            stripped = line.lstrip(" -")
            depth = (len(line) - len(line.lstrip(" "))) // 2
            role, _, rest = stripped.partition(" ")
            nodes.append(
                AccessibilityNode(
                    node_id=f"aria-{idx}",
                    role=role.rstrip(":"),
                    name=rest.strip()[:200],
                    depth=depth,
                )
            )
        return nodes, len(lines), len(lines) > len(nodes), "aria_snapshot"
    except Exception:
        return [], 0, False, "unavailable"
