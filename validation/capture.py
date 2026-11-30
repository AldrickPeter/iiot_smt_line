"""Screenshot an Ignition Perspective page with headless Edge or Chrome (DevTools protocol).

    python validation/capture.py URL OUT_PREFIX

Writes OUT_PREFIX_overview.png (title down to the line diagram) and
OUT_PREFIX_full.png (the whole page). The page is given a tall viewport so the
Perspective root container shows every table without scrolling, and it is
captured after a real-time wait so the 5 s query polls have filled the tables.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

BROWSERS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "microsoft-edge", "google-chrome", "chromium"]
WIDTH, HEIGHT, SCALE = 1280, 3400, 1.5

LAYOUT_JS = """(() => {
  const box = (txt, up) => { let el = [...document.querySelectorAll('div,span')]
      .find(e => e.childElementCount === 0 && e.textContent.trim() === txt);
    if (!el) return null; for (let i = 0; i < up; i++) el = el.parentElement;
    const r = el.getBoundingClientRect(); return {y: r.y, h: r.height}; };
  return JSON.stringify({stations: box('Station status', 1), output: box('Output vs. target', 2)});
})()"""


def find_browser() -> str:
    for b in BROWSERS:
        if Path(b).exists() or shutil.which(b):
            return b
    raise SystemExit("No Edge or Chrome found for screenshots")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Centre of the Simulation run dropdown, or of the option whose label starts with a prefix.
# Perspective's dropdown reacts only to real mouse input, so these points are clicked with CDP.
RUN_BOX_JS = """(() => {
  const v = [...document.querySelectorAll('div')].find(e => e.childElementCount === 0
      && (e.textContent.trim() === 'Latest run' || e.textContent.includes(' / Run ')));
  if (!v) return null; const r = v.getBoundingClientRect();
  return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});
})()"""
OPTION_JS = """((prefix) => {
  const o = [...document.querySelectorAll('a.iaDropdownCommon_option')]
      .find(e => e.textContent.trim().startsWith(prefix));
  if (!o) return null; o.scrollIntoView({block: 'nearest'}); const r = o.getBoundingClientRect();
  return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});
})"""


async def capture(url: str, prefix: Path, wait_s: float = 15, run_label: str | None = None) -> list[Path]:
    """run_label: pick the run whose dropdown label starts with this (e.g. '20261101T0600Z')."""
    profile = tempfile.mkdtemp(prefix="smt-capture-")
    PORT = free_port()
    proc = subprocess.Popen([find_browser(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                             f"--remote-debugging-port={PORT}", f"--user-data-dir={profile}", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                pages = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list"))
                ws_url = next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page")
                break
            except Exception:
                time.sleep(0.2)
        else:
            raise SystemExit("browser did not start")
        async with websockets.connect(ws_url, max_size=2**28) as ws:
            seq = 0

            async def call(method, **params):
                nonlocal seq
                seq += 1
                await ws.send(json.dumps({"id": seq, "method": method, "params": params}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == seq:
                        if "error" in msg:
                            raise RuntimeError(msg["error"])
                        return msg.get("result", {})

            await call("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT,
                       deviceScaleFactor=SCALE, mobile=False)
            await call("Page.navigate", url=url)
            await asyncio.sleep(wait_s)
            if run_label:
                async def point(expr):
                    res = await call("Runtime.evaluate", expression=expr, returnByValue=True)
                    value = res["result"].get("value")
                    return json.loads(value) if value else None

                async def click(xy):
                    await call("Input.dispatchMouseEvent", type="mouseMoved", x=xy["x"], y=xy["y"])
                    await asyncio.sleep(0.2)
                    for kind, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
                        await call("Input.dispatchMouseEvent", type=kind, x=xy["x"], y=xy["y"],
                                   button="left", buttons=buttons, clickCount=1)
                        await asyncio.sleep(0.1)

                box = await point(RUN_BOX_JS)
                if not box:
                    raise SystemExit("run dropdown not found")
                await click(box)
                await asyncio.sleep(1.5)
                opt = await point(f"{OPTION_JS}({json.dumps(run_label)})")
                if not opt:
                    raise SystemExit(f"run {run_label} is not in the dropdown (menu not open?)")
                # Walk down the open menu with the keyboard to the option, then Enter.
                idx = await call("Runtime.evaluate", returnByValue=True, expression=(
                    "[...document.querySelectorAll('a.iaDropdownCommon_option')]"
                    f".findIndex(e => e.textContent.trim().startsWith({json.dumps(run_label)}))"))
                steps = idx["result"]["value"]

                async def key(name, code):
                    for kind in ("rawKeyDown", "keyUp"):
                        await call("Input.dispatchKeyEvent", type=kind, key=name, code=name,
                                   windowsVirtualKeyCode=code, nativeVirtualKeyCode=code)
                    await asyncio.sleep(0.15)

                for _ in range(steps):
                    await key("ArrowDown", 40)
                await key("Enter", 13)
                await asyncio.sleep(wait_s / 2)   # the tables re-query for the selected run
                shown = await call("Runtime.evaluate", returnByValue=True, expression=(
                    "[...document.querySelectorAll('div,span')].find(e => e.childElementCount === 0"
                    " && e.textContent.startsWith('Run start'))?.textContent || ''"))
                if run_label not in shown["result"].get("value", ""):
                    dbg = await call("Page.captureScreenshot", format="png",
                                     clip={"x": 0, "y": 0, "width": WIDTH, "height": 400, "scale": 1})
                    prefix.with_name(f"{prefix.name}_debug.png").write_bytes(base64.b64decode(dbg["data"]))
                    raise SystemExit(f"dropdown did not switch to {run_label}: {shown['result'].get('value')!r}")
            res = await call("Runtime.evaluate", expression=LAYOUT_JS, returnByValue=True)
            layout = json.loads(res["result"]["value"])
            if not layout.get("stations") or not layout.get("output"):
                text = await call("Runtime.evaluate", expression="document.body.innerText.slice(0, 300)",
                                  returnByValue=True)
                raise SystemExit(f"page did not render the dashboard: {url}: "
                                 f"{text['result'].get('value', '')!r}")
            out = []
            for name, height in (("overview", layout["stations"]["y"] - 6),
                                 ("full", layout["output"]["y"] + layout["output"]["h"] + 20)):
                data = await call("Page.captureScreenshot", format="png", captureBeyondViewport=True,
                                  clip={"x": 0, "y": 0, "width": WIDTH, "height": height, "scale": 1})
                path = prefix.with_name(f"{prefix.name}_{name}.png")
                path.write_bytes(base64.b64decode(data["data"]))
                out.append(path)
            return out
    finally:
        if os.name == "nt":   # the browser's child processes too
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    for p in asyncio.run(capture(sys.argv[1], Path(sys.argv[2]), run_label=sys.argv[3] if len(sys.argv) > 3 else None)):
        print("wrote", p)
