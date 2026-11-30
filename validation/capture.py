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


SELECT_RUN_JS = """((prefix) => {
  const leaf = (pred) => [...document.querySelectorAll('div,span,a,li')]
      .filter(e => e.childElementCount === 0 && pred(e.textContent.trim()));
  const opt = leaf(t => t.startsWith(prefix))[0];
  if (opt) { opt.click(); return 'picked'; }
  const box = leaf(t => t === 'Latest run' || t.includes(' / Run '))[0];
  if (!box) return 'no dropdown';
  (box.closest('[data-component]') || box.parentElement).click();
  return 'opened';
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
                for _ in range(4):   # open the Simulation run dropdown, then click the option
                    res = await call("Runtime.evaluate", expression=f"{SELECT_RUN_JS}({json.dumps(run_label)})",
                                     returnByValue=True)
                    state = res["result"].get("value")
                    await asyncio.sleep(1.5)
                    if state == "picked":
                        break
                else:
                    raise SystemExit(f"could not select run {run_label} ({state})")
                await asyncio.sleep(wait_s / 2)   # the tables re-query for the selected run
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
