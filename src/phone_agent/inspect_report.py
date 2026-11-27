"""A self-contained, read-only screen/element report for first-device debugging."""

import base64
import html
from pathlib import Path


def render_report(state: dict, output: Path) -> Path:
    image = base64.b64encode(Path(state["screenshot_ref"]).read_bytes()).decode()
    boxes, rows = [], []
    for index, element in enumerate(state["elements"]):
        bounds = element["bounds"]
        label = html.escape(
            element["text"] or element["content_desc"] or element["resource_id"] or str(index)
        )
        x, y = bounds["left"], bounds["top"]
        w, h = bounds["right"] - x, bounds["bottom"] - y
        boxes.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}"><title>{index}: {label}</title></rect>')
        rows.append(
            f"<tr><td>{index}</td><td>{label}</td><td>{html.escape(element['source'])}</td>"
            f"<td>{(x + w / 2):.1f}, {(y + h / 2):.1f}</td></tr>"
        )
    width, height = state["screen_width"], state["screen_height"]
    page = f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>手机界面观测</title>
<style>body{{font:15px system-ui;margin:24px;background:#f5f6f8;color:#182333}}
main{{display:flex;gap:24px;align-items:flex-start}}.screen{{position:relative;width:min(40vw,420px)}}
img,svg{{width:100%;display:block}}svg{{position:absolute;inset:0;height:100%;}}
rect{{fill:transparent;stroke:#03a9f4;stroke-width:2}}rect:hover{{fill:#03a9f455;stroke:#f44}}
table{{border-collapse:collapse;background:white}}
td,th{{padding:8px;text-align:left;border-bottom:1px solid #ddd}}
@media(max-width:720px){{main{{display:block}}.screen{{width:100%;max-width:420px}}}}
</style><h1>手机界面观测</h1><p>页面：{html.escape(str(state.get("page_id")))} ·
观测：{html.escape(state["observation_id"])} · 坐标单位：手机像素</p><main>
<div class="screen"><img src="data:image/png;base64,{image}" alt="手机原始截图">
<svg viewBox="0 0 {width} {height}">{"".join(boxes)}</svg></div>
<table><thead><tr><th>序号</th><th>文本／定位信息</th><th>来源</th><th>中心坐标</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></main></html>"""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page)
    return output
