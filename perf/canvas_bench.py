"""
Canvas performance benchmark for Blueprint AI.

Loads the real frontend (frontend/index.html) in headless Chrome, seeds a large
board in memory (no backend needed — all /api calls are blocked), and times the
operations users feel:

  full_render_ms   — redraw of the whole canvas (board open, view switch)
  edit_ms          — rename one card and see it on screen
  edit_incl_lines_ms — same, until connector lines have also been redrawn
  add_ms           — add one card to a cell and see it on screen
  connectors_ms    — redraw of all connector lines
  scroll_fps       — frames per second while scrolling the canvas

Usage:
  python perf/canvas_bench.py                  # default large board
  python perf/canvas_bench.py --lanes 12 --steps 40 --per-cell 3 --conns 300
  python perf/canvas_bench.py --check          # exit 1 if over budget (CI)

Budgets (aim: feel as fast as Miro / Mural):
  edit/add  < 50 ms  (instant)      full render < 250 ms on the large board
  connectors < 60 ms                scroll >= 50 fps
"""
from __future__ import annotations

import argparse
import functools
import http.server
import json
import statistics
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1] / "frontend"

BUDGETS = {"edit_ms": 50, "add_ms": 50, "full_render_ms": 250, "connectors_ms": 60,
           "edit_incl_lines_ms": 100}
MIN_FPS = 50

SEED_JS = r"""
({lanes, steps, perCell, conns}) => {
  const types = ['customer_action','frontstage_action','backstage_action','support_process','touchpoint','system','risk','opportunity'];
  boardState.title = 'Benchmark board';
  boardState.swimlanes = Array.from({length: lanes}, (_, i) => ({id: 'L'+i, name: 'Lane '+i, order: i}));
  boardState.steps     = Array.from({length: steps}, (_, i) => ({id: 'S'+i, name: 'Step '+i, order: i}));
  boardState.stages    = [];
  const els = [];
  for (let l = 0; l < lanes; l++) for (let s = 0; s < steps; s++) for (let k = 0; k < perCell; k++)
    els.push({id: `E${l}_${s}_${k}`, type: types[(l+s+k) % types.length], name: `Card ${l}.${s}.${k}`,
              swimlane_id: 'L'+l, step_id: 'S'+s, status: 'draft'});
  boardState.elements = els;
  const cs = [];
  for (let i = 0; i < conns && i + 1 < els.length; i++) {
    const a = els[(i * 7) % els.length], b = els[(i * 7 + perCell) % els.length];
    cs.push({id: 'C'+i, tier: 'element', connector_type: 'sequence',
             source_element_id: a.id, target_element_id: b.id, waypoints: []});
  }
  boardConnectors = cs;
  showElementConnectors = true;
  currentBoardId = 'local-bench';
  return els.length;
}
"""

TIME_JS = r"""
async ({op}) => {
  const grid = document.getElementById('canvas-grid');
  const settle = () => new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)));
  const t0 = performance.now();
  if (op === 'full') {
    if (typeof _invalidateGrid === 'function') _invalidateGrid();  // real rebuild
    _doRenderCanvas();
  } else if (op === 'edit') {
    const el = boardState.elements[Math.floor(boardState.elements.length / 2)];
    el.name = el.name + '!';
    renderCanvas();
  } else if (op === 'add') {
    boardState.elements.push({id: 'N' + Math.random(), type: 'risk', name: 'New card',
      swimlane_id: boardState.swimlanes[1].id, step_id: boardState.steps[2].id, status: 'draft'});
    renderCanvas();
  } else if (op === 'connectors') {
    renderConnectors();
  } else if (op === 'edit_with_lines') {
    const el = boardState.elements[3];
    el.name = el.name + '!';
    renderCanvas();
    await settle();          // cards
  }
  await settle();          // wait for rAF-scheduled card work to run
  if (op === 'connectors') await settle();
  void grid.offsetHeight;  // force style + layout so the cost is counted
  return performance.now() - t0;
}
"""

FPS_JS = r"""
async () => {
  const sc = document.querySelector('.bp-grid-scroll') || document.getElementById('canvas-grid').parentElement;
  let frames = 0, running = true;
  const tick = () => { frames++; if (running) requestAnimationFrame(tick); };
  requestAnimationFrame(tick);
  const t0 = performance.now();
  for (let i = 0; i < 60; i++) {
    sc.scrollLeft += 40; sc.scrollTop += 15;
    await new Promise(r => requestAnimationFrame(r));
  }
  running = false;
  return frames / ((performance.now() - t0) / 1000);
}
"""


def _serve() -> tuple[http.server.ThreadingHTTPServer, int]:
    class _Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a, **k):  # noqa: D401 - silence request log
            pass
    handler = functools.partial(_Quiet, directory=str(ROOT))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def run(lanes: int, steps: int, per_cell: int, conns: int, runs: int) -> dict:
    srv, port = _serve()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="chrome") if _has_chrome() else pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            # Offline: block every request that isn't the local static page.
            page.route("**/*", lambda r: r.continue_()
                       if r.request.url.startswith(f"http://127.0.0.1:{port}/") and "/api/" not in r.request.url
                       else r.abort())
            page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
            page.wait_for_function("typeof _doRenderCanvas === 'function'")
            # Show the signed-in app shell (benchmark only): canvas must be
            # visible, otherwise layout cost is never measured.
            page.evaluate("hideLanding()")
            n = page.evaluate(SEED_JS, {"lanes": lanes, "steps": steps, "perCell": per_cell, "conns": conns})
            page.evaluate(TIME_JS, {"op": "full"})  # warm-up
            if page.evaluate("document.getElementById('canvas-grid').getBoundingClientRect().width") == 0:
                raise RuntimeError("canvas is not visible — benchmark would not measure layout")

            res: dict = {"elements": n, "connectors": conns}
            for key, op in (("full_render_ms", "full"), ("edit_ms", "edit"),
                            ("add_ms", "add"), ("connectors_ms", "connectors"),
                            ("edit_incl_lines_ms", "edit_with_lines")):
                samples = [page.evaluate(TIME_JS, {"op": op}) for _ in range(runs)]
                res[key] = round(statistics.median(samples), 1)
            res["scroll_fps"] = round(page.evaluate(FPS_JS), 1)
            res["dom_nodes"] = page.evaluate("document.getElementById('canvas-grid').getElementsByTagName('*').length")
            browser.close()
            return res
    finally:
        srv.shutdown()


def _has_chrome() -> bool:
    return any(Path(p).exists() for p in ("/usr/bin/google-chrome", "/opt/google/chrome/chrome",
                                          "/Applications/Google Chrome.app"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lanes", type=int, default=12)
    ap.add_argument("--steps", type=int, default=30)
    ap.add_argument("--per-cell", type=int, default=2)
    ap.add_argument("--conns", type=int, default=150)
    ap.add_argument("--runs", type=int, default=7)
    ap.add_argument("--check", action="store_true", help="fail if any budget is exceeded")
    ap.add_argument("--slack", type=float, default=1.0,
                    help="multiply budgets (CI runners are slower than laptops)")
    a = ap.parse_args()
    res = run(a.lanes, a.steps, a.per_cell, a.conns, a.runs)
    print(json.dumps(res, indent=2))
    if a.check:
        over = [k for k, v in BUDGETS.items() if res[k] > v * a.slack]
        if res["scroll_fps"] < MIN_FPS / a.slack:
            over.append("scroll_fps")
        if over:
            print("OVER BUDGET: " + ", ".join(over), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
