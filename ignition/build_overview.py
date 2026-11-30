"""Add the KPI row and the line diagram to the Dashboard view (idempotent).

    python ignition/build_overview.py

The view is JSON, which is awkward to edit by hand for eleven near-identical
cards, so this script generates them. It only *selects and formats* rows the
existing Named Queries already return: every number still comes from the L4
views (ARCHITECTURE rule: Ignition never calculates OEE, yield or Pareto).
"""

import json
from pathlib import Path

VIEW = Path(__file__).resolve().parent / "project/com.inductiveautomation.perspective/views/Dashboard/view.json"

STATIONS = [("printer", "Printer"), ("spi", "SPI"), ("pnp", "Pick & place"),
            ("reflow", "Reflow"), ("aoi", "AOI"), ("ict", "ICT")]
BUFFERS = ["buf_printer_spi", "buf_spi_pnp", "buf_pnp_reflow", "buf_reflow_aoi", "buf_aoi_ict"]

# State colours: own losses are saturated, waiting on a neighbour is pale.
STATE_COLORS = {
    "RUNNING": ("#2e8b57", "#ffffff"),
    "STARVED": ("#f6e7a8", "#18222e"),
    "BLOCKED": ("#f7c59f", "#18222e"),
    "DOWN": ("#d64545", "#ffffff"),
    "STARVED_MATERIAL": ("#a23b72", "#ffffff"),
    "SETUP": ("#3b78c4", "#ffffff"),
    "PM": ("#7b8798", "#ffffff"),
}
LEGEND = [("RUNNING", "Running"), ("STARVED", "Starved (waiting upstream)"),
          ("BLOCKED", "Blocked (waiting downstream)"), ("DOWN", "Down"),
          ("STARVED_MATERIAL", "Out of material"), ("SETUP", "Setup / changeover"), ("PM", "Planned maint.")]

TEXT = "#18222e"
MUTED = "#485869"


def query_binding(query: str, params: dict) -> dict:
    return {"binding": {"type": "query", "config": {
        "queryPath": query, "returnFormat": "json", "parameters": params,
        "polling": {"enabled": True, "rate": "5"}, "cacheAndShare": True}}}


RUN_LINE = {"run_id": "{view.custom.runId}", "line": "{view.custom.line}"}
RUN_LINE_SHIFT = {**RUN_LINE, "shift": "{view.custom.shift}"}


def script(code: str) -> dict:
    lines = code.strip("\n").splitlines()
    return {"type": "script", "code": "\n".join("\t" + ln for ln in lines)}


DIAGRAM_SCRIPT = f"""
colors = {json.dumps(STATE_COLORS)}
out = {{}}
for r in (value['stations'] or []):
    bg, fg = colors.get(r['state'], ('#c7cdd6', '{TEXT}'))
    out[r['station']] = {{'state': (r['state'] or '-').replace('_', ' '),
                         'reason': (r['reason_code'] or ' ').replace('_', ' '),
                         'product': r['product'] or ' ', 'bg': bg, 'fg': fg}}
for s in {json.dumps([s for s, _ in STATIONS])}:
    if s not in out:
        out[s] = {{'state': 'no data', 'reason': ' ', 'product': ' ', 'bg': '#c7cdd6', 'fg': '{TEXT}'}}
for b in (value['buffers'] or []):
    cap = b['capacity'] or 0
    lvl = b['level'] or 0
    pct = int(round(100.0 * lvl / cap)) if cap else 0
    out[b['buffer']] = {{'text': '%d / %d' % (lvl, cap), 'pct': '%d%%' % pct,
                        'fill': '#d64545' if cap and lvl >= cap else '#485869'}}
for b in {json.dumps(BUFFERS)}:
    if b not in out:
        out[b] = {{'text': '-', 'pct': '0%', 'fill': '#485869'}}
return out
""".replace("    ", "\t")

KPI_SCRIPT = """
def pct(x):
    return '-' if x is None else '%.1f%%' % (x * 100.0)
rows = value['line'] or []
if not rows:
    return {'shift': '', 'oee': '-', 'oeeColor': '#18222e', 'good': '-', 'fpy': '-',
            'fpySub': ' ', 'stop': '-', 'stopSub': ' '}
cur = rows[0]
shift = cur['shift']
oee = cur['oee']
color = '#18222e' if oee is None else ('#2e8b57' if oee >= 0.85 else ('#b7791f' if oee >= 0.60 else '#d64545'))
q = [r for r in (value['quality'] or []) if r['shift'] == shift]
d = [r for r in (value['downtime'] or []) if r['shift'] == shift]
out = {'shift': shift, 'oee': pct(oee), 'oeeColor': color, 'good': str(cur['good_out']),
       'fpy': pct(q[0]['fpy']) if q else '-',
       'fpySub': ('Rework %s, scrap %s' % (q[0]['rework'], q[0]['scrap'])) if q else ' ',
       'stop': ('%s: %s' % (d[0]['station'], (d[0]['reason_code'] or d[0]['state']).replace('_', ' '))) if d else 'none',
       'stopSub': ('%.0f min, %s stop(s)' % (d[0]['total_s'] / 60.0, d[0]['occurrences'])) if d else ' '}
return out
""".replace("    ", "\t")


def label(name, text=None, style=None, bind_text=None, bind_style=None, basis="auto"):
    node = {"type": "ia.display.label", "version": 0, "meta": {"name": name},
            "props": {"text": text or "", "style": style or {}},
            "position": {"basis": basis, "shrink": 0}, "custom": {}}
    pc = {}
    if bind_text:
        pc["props.text"] = {"binding": {"type": "property", "config": {"path": bind_text}}}
    for key, path in (bind_style or {}).items():
        pc[f"props.style.{key}"] = {"binding": {"type": "property", "config": {"path": path}}}
    if pc:
        node["propConfig"] = pc
    return node


def flex(name, direction, children, style=None, position=None, extra=None):
    node = {"type": "ia.container.flex", "version": 0, "meta": {"name": name},
            "props": {"direction": direction, "style": style or {}, **(extra or {})},
            "position": position or {"basis": "auto", "shrink": 0}, "custom": {}, "children": children}
    return node


def station_card(key, title):
    d = f"view.custom.diagram.{key}"
    card = flex(f"Station_{key}", "column", [
        label("Name", title, {"fontSize": "14px", "fontWeight": 700}, bind_style={"color": f"{d}.fg"}),
        label("State", style={"fontSize": "12px", "fontWeight": 600, "whiteSpace": "normal"}, bind_text=f"{d}.state",
              bind_style={"color": f"{d}.fg"}),
        label("Reason", style={"fontSize": "11px", "whiteSpace": "normal", "overflowWrap": "anywhere"},
              bind_text=f"{d}.reason", bind_style={"color": f"{d}.fg"}),
        label("Product", style={"fontSize": "10px", "opacity": 0.85, "whiteSpace": "normal", "overflowWrap": "anywhere"},
              bind_text=f"{d}.product",
              bind_style={"color": f"{d}.fg"}),
    ], style={"padding": "6px 8px", "borderRadius": "6px", "gap": "2px", "minWidth": "0px", "overflow": "hidden"},
        position={"basis": "0px", "grow": 1, "shrink": 1})
    card["propConfig"] = {"props.style.backgroundColor": {"binding": {"type": "property",
                                                                       "config": {"path": f"{d}.bg"}}}}
    return card


def buffer_node(key):
    d = f"view.custom.diagram.{key}"
    bar = flex("Bar", "row", [
        label("Fill", style={"height": "8px", "borderRadius": "4px"},
              bind_style={"width": f"{d}.pct", "backgroundColor": f"{d}.fill"}),
    ], style={"width": "30px", "height": "8px", "backgroundColor": "#d6dce3", "borderRadius": "4px",
              "overflow": "hidden"})
    return flex(f"Buffer_{key}", "column", [
        label("Arrow", "→", {"fontSize": "16px", "color": MUTED, "textAlign": "center"}),
        bar,
        label("Level", style={"fontSize": "11px", "color": MUTED, "textAlign": "center"}, bind_text=f"{d}.text"),
    ], style={"gap": "3px"}, position={"basis": "38px", "grow": 0, "shrink": 0},
        extra={"justify": "center", "alignItems": "center"})


def kpi_tile(name, caption, value_path, sub_path=None, color_path=None, caption_path=None, size="26px"):
    children = [
        label("Caption", caption, {"fontSize": "12px", "color": MUTED, "fontWeight": 600}, bind_text=caption_path),
        label("Value", style={"fontSize": size, "fontWeight": 700, "color": TEXT, "whiteSpace": "normal",
                              "overflowWrap": "anywhere"}, bind_text=value_path,
              bind_style={"color": color_path} if color_path else None),
    ]
    if sub_path:
        children.append(label("Sub", style={"fontSize": "12px", "color": MUTED}, bind_text=sub_path))
    return flex(name, "column", children,
                style={"backgroundColor": "#ffffff", "border": "1px solid #d6dce3", "borderRadius": "6px",
                       "padding": "10px 14px", "gap": "2px", "overflow": "hidden"},
                position={"basis": "180px", "grow": 1, "shrink": 1})


def build(view: dict) -> dict:
    root = view["root"]
    custom = view.setdefault("custom", {})
    pc = view.setdefault("propConfig", {})
    for name, query, params in [("stationsData", "Stations", RUN_LINE), ("buffersData", "Buffers", RUN_LINE),
                                ("lineOeeData", "LineOEE", RUN_LINE_SHIFT), ("qualityData", "Quality", RUN_LINE_SHIFT),
                                ("downtimeData", "Downtime", RUN_LINE_SHIFT)]:
        custom[name] = []
        pc[f"custom.{name}"] = query_binding(query, params)
    custom["diagram"] = {}
    pc["custom.diagram"] = {"binding": {"type": "expr-struct", "config": {"struct": {
        "stations": "{view.custom.stationsData}", "buffers": "{view.custom.buffersData}"}},
        "transforms": [script(DIAGRAM_SCRIPT)]}}
    custom["kpi"] = {}
    pc["custom.kpi"] = {"binding": {"type": "expr-struct", "config": {"struct": {
        "line": "{view.custom.lineOeeData}", "quality": "{view.custom.qualityData}",
        "downtime": "{view.custom.downtimeData}"}},
        "transforms": [script(KPI_SCRIPT)]}}

    kpis = flex("KpiRow", "row", [
        kpi_tile("KpiOee", "Line OEE", "view.custom.kpi.oee", color_path="view.custom.kpi.oeeColor"),
        kpi_tile("KpiGood", "Good boards", "view.custom.kpi.good"),
        kpi_tile("KpiFpy", "First-pass yield", "view.custom.kpi.fpy", sub_path="view.custom.kpi.fpySub"),
        kpi_tile("KpiStop", "Biggest stop", "view.custom.kpi.stop", sub_path="view.custom.kpi.stopSub", size="18px"),
    ], style={"gap": "12px"}, extra={"wrap": "wrap"})
    # Caption of the first tile names the shift the row describes.
    kpis["children"][0]["children"][0]["propConfig"] = {"props.text": {"binding": {"type": "expr", "config": {
        "expression": "if(len({view.custom.kpi.shift}) > 0, \"Line OEE, shift \" + {view.custom.kpi.shift}, \"Line OEE\")"}}}}
    kpi_section = flex("KpiSection", "column", [
        label("KpiHeading", "Latest shift", {"fontSize": "17px", "fontWeight": 650, "color": TEXT}),
        kpis], style={"gap": "6px"})

    nodes = []
    for i, (key, title) in enumerate(STATIONS):
        nodes.append(station_card(key, title))
        if i < len(BUFFERS):
            nodes.append(buffer_node(BUFFERS[i]))
    diagram = flex("Diagram", "row", nodes, style={"gap": "4px", "overflow": "hidden"},
                   extra={"alignItems": "stretch"})
    legend = flex("Legend", "row", [
        flex(f"Legend_{state}", "row", [
            label("Swatch", " ", {"width": "12px", "height": "12px", "borderRadius": "3px",
                                  "backgroundColor": STATE_COLORS[state][0]}),
            label("Text", text, {"fontSize": "11px", "color": MUTED}),
        ], style={"gap": "4px"}, extra={"alignItems": "center"})
        for state, text in LEGEND], style={"gap": "12px"}, extra={"wrap": "wrap"})
    line_section = flex("LineSection", "column", [
        label("LineHeading", "Line now", {"fontSize": "17px", "fontWeight": 650, "color": TEXT}),
        flex("LineCard", "column", [diagram, legend],
             style={"backgroundColor": "#ffffff", "border": "1px solid #d6dce3", "borderRadius": "6px",
                    "padding": "12px", "gap": "10px"}),
    ], style={"gap": "6px"})

    kids = [c for c in root["children"] if c["meta"]["name"] not in ("KpiSection", "LineSection")]
    at = next(i for i, c in enumerate(kids) if c["meta"]["name"] == "ActiveRun") + 1
    root["children"] = kids[:at] + [kpi_section, line_section] + kids[at:]
    return view


if __name__ == "__main__":
    view = json.loads(VIEW.read_text(encoding="utf-8"))
    VIEW.write_text(json.dumps(build(view), indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"updated {VIEW}")
