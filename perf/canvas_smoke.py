"""
Canvas behaviour smoke test — runs the real frontend in headless Chrome
(offline, no backend) and checks that the incremental renderer shows the
right thing after every kind of change, and that modals open/close cleanly.

Usage:  python perf/canvas_smoke.py      (exit code 1 on any failure)
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canvas_bench as cb  # noqa: E402
from playwright.sync_api import sync_playwright
srv, port = cb._serve()
errs=[]
failed=[]
with sync_playwright() as pw:
    b = pw.chromium.launch(channel="chrome") if cb._has_chrome() else pw.chromium.launch(); p = b.new_page(viewport={"width":1440,"height":900})
    p.on("pageerror", lambda e: errs.append(str(e)))
    p.route("**/*", lambda r: r.continue_() if r.request.url.startswith(f"http://127.0.0.1:{port}/") and "/api/" not in r.request.url else r.abort())
    p.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
    p.wait_for_function("typeof _doRenderCanvas === 'function'")
    p.evaluate("hideLanding()")
    p.evaluate(cb.SEED_JS, {"lanes":4,"steps":5,"perCell":1,"conns":6})
    settle = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 30))))"
    def render(js):
        p.evaluate(js); p.evaluate("renderCanvas()"); p.evaluate(settle)
    def check(name, js):
        ok = p.evaluate(js); print(("PASS " if ok else "FAIL ")+name)
        if not ok: failed.append(name)
        return ok
    render("0")
    check("initial cards rendered", "() => document.querySelectorAll('.el-card').length === 20")
    check("connectors drawn", "() => document.querySelectorAll('#connector-svg path').length > 0")
    render("boardState.elements[0].name = 'Renamed card'")
    check("edit shows new name", "() => document.querySelector('.el-card[data-el-id=\"E0_0_0\"] .el-name').textContent === 'Renamed card'")
    render("boardState.elements.push({id:'NEW1',type:'risk',name:'Fresh',swimlane_id:'L2',step_id:'S3',status:'draft'})")
    check("add lands in right cell", "() => !!document.querySelector('.bp-cell[data-lane=\"L2\"][data-step=\"S3\"] .el-card[data-el-id=\"NEW1\"]')")
    check("add button kept last in cell", "() => document.querySelector('.bp-cell[data-lane=\"L2\"][data-step=\"S3\"]').lastElementChild.classList.contains('bp-cell-add-btn')")
    render("boardState.elements.find(e=>e.id==='NEW1').step_id='S4'")
    check("move: gone from old cell", "() => !document.querySelector('.bp-cell[data-lane=\"L2\"][data-step=\"S3\"] .el-card[data-el-id=\"NEW1\"]')")
    check("move: present in new cell", "() => !!document.querySelector('.bp-cell[data-lane=\"L2\"][data-step=\"S4\"] .el-card[data-el-id=\"NEW1\"]')")
    render("boardState.elements = boardState.elements.filter(e=>e.id!=='NEW1')")
    check("delete removes card", "() => !document.querySelector('.el-card[data-el-id=\"NEW1\"]')")
    render("boardState.steps.push({id:'S9',name:'Added step',order:99})")
    check("structural change: new step column", "() => !!document.querySelector('.bp-step-header[data-id=\"S9\"]') && !!document.querySelector('.bp-cell[data-step=\"S9\"]')")
    p.evaluate("renameStep('S1')"); p.evaluate(settle)
    check("inline rename shows input", "() => !!document.querySelector('.bp-step-header[data-id=\"S1\"] input.bp-inline-edit')")
    p.keyboard.press("Escape"); p.evaluate(settle)
    check("escape restores header", "() => !document.querySelector('input.bp-inline-edit') && document.querySelector('.bp-step-header[data-id=\"S1\"] .bp-step-name').textContent.includes('Step 1')")
    p.evaluate("renameStep('S1')"); p.evaluate(settle)
    p.fill("input.bp-inline-edit", "Checkout"); p.keyboard.press("Enter"); p.evaluate(settle)
    check("enter commits rename", "() => document.querySelector('.bp-step-header[data-id=\"S1\"] .bp-step-name').textContent.includes('Checkout')")
    p.evaluate("toggleStagingMode && toggleStagingMode()") if p.evaluate("typeof toggleStagingMode==='function'") else None
    p.evaluate(settle)
    check("staging mode re-renders stage row", "() => typeof toggleStagingMode!=='function' || !!document.querySelector('.bp-stage-row-corner')")
    p.evaluate("typeof toggleStagingMode==='function' && toggleStagingMode()"); p.evaluate(settle)
    # role dimming toggled directly on DOM, then a render must stay consistent
    render("0")
    check("cards still 20 after many ops", "() => document.querySelectorAll('.el-card').length === 20")
    # overlays
    check("closed overlay hidden + no blur", "() => { const o=document.querySelector('.overlay'); const cs=getComputedStyle(o); return cs.visibility==='hidden' && cs.backdropFilter==='none'; }")
    oid = p.evaluate("document.querySelector('.overlay').id")
    p.evaluate(f"document.getElementById('{oid}').classList.add('open')"); p.wait_for_timeout(250)
    check("open overlay visible + blurred", f"() => {{ const cs=getComputedStyle(document.getElementById('{oid}')); return cs.visibility==='visible' && cs.backdropFilter.includes('blur') && cs.opacity==='1'; }}")
    p.evaluate(f"document.getElementById('{oid}').classList.remove('open')"); p.wait_for_timeout(300)
    check("closed again after fade", f"() => getComputedStyle(document.getElementById('{oid}')).visibility==='hidden'")
    b.close()
srv.shutdown()
# Blocked /api calls raise "Failed to fetch" offline — expected, not a bug.
real_errs = [e for e in errs if "Failed to fetch" not in e]
print("page errors:", real_errs or "none")
sys.exit(1 if failed or real_errs else 0)
