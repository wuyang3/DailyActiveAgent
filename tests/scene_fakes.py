"""Explicit synthetic resources for the split Scene observer protocol.

Tree reads never acquire a frame. OCR consumes the elements registered for its
specific frame reference, so later fixture state cannot rewrite an earlier read.
Fixtures opt into these helpers directly; no production adapters are patched.
"""

import time
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import uuid4

from phone_agent.device.adb import validate_hierarchy_mode
from phone_agent.device.observer import TreeSnapshot


def tree_snapshot(elements, *, app_package, mode="normal", evidence_dir=None, diagnostics=None):
    validate_hierarchy_mode(mode)
    native = tuple(element for element in elements if element.source == "T0")
    xml_ref = None
    if evidence_dir is not None:
        root = ET.Element("hierarchy", package=app_package or "")
        for element in native:
            bounds = element.bounds
            ET.SubElement(
                root,
                "node",
                {
                    "text": element.text,
                    "resource-id": element.resource_id,
                    "content-desc": element.content_desc,
                    "clickable": str(element.clickable).lower(),
                    "package": app_package or "",
                    "bounds": (
                        f"[{int(bounds.left)},{int(bounds.top)}][{int(bounds.right)},{int(bounds.bottom)}]"
                    ),
                },
            )
        path = Path(evidence_dir) / f"tree_{uuid4().hex}.xml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
        xml_ref = str(path)
    return TreeSnapshot(
        native,
        app_package,
        xml_ref,
        time.time(),
        {"capture_kind": "tree", "t0_dump_mode": mode, **(diagnostics or {})},
    )


class FrameOCR:
    """Register synthetic visible text at capture time; read it by frame identity."""

    min_confidence = 0.5

    def __init__(self):
        self.frames = {}
        self.calls = []

    def record(self, screenshot_ref, elements):
        self.frames[str(screenshot_ref)] = [element.model_copy(deep=True) for element in elements]

    def recognize(self, screenshot_ref):
        self.calls.append(str(screenshot_ref))
        return [
            element.model_copy(update={"source": "T1", "resource_id": "", "content_desc": ""})
            for element in self.frames[str(screenshot_ref)]
        ]
