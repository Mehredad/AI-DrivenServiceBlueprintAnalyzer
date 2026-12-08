"""
Code → blueprint UI flow, end to end in headless Chrome with the backend
simulated: connect a repo (progress), choose journey + detail, review
(assumptions, gaps, file:line links), accept, code badges on the canvas,
evidence in the card drawer, and saving a card keeps its evidence.

Usage:  python perf/code_map_ui.py      (exit code 1 on any failure)
"""
import sys, json, re
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import canvas_bench as cb  # noqa: E402
from playwright.sync_api import sync_playwright
srv, port = cb._serve()
BID = "11111111-1111-1111-1111-111111111111"
state = {"advance": 0, "elements": [], "patched": None, "lanes": [], "steps": []}
SRC = {"id":"s1","repo":"acme/web","ref":"main","commit_sha":"abc1234def","label":"Frontend","status":"indexing","error":None,
       "progress":{"done":0,"total":40},"summary":{"files":0,"screens":0,"endpoints":0,"api_calls":0,"models":0,"externals":0}}
EV = {"id":"A:E2","repo":"acme/api","file":"api/routes/appointments.py","line":4,"url":"https://github.com/acme/api/blob/abc/api/routes/appointments.py#L4","what":"POST /appointments"}
RESULT = {"title":"Book a GP appointment","summary":"Patient picks a slot and books it.",
  "swimlanes":[{"name":"User actions","lane_type":"customer_actions","order":0},{"name":"Backend services","lane_type":"backstage_actions","order":1}],
  "steps":[{"name":"Choose a slot","description":"","order":0},{"name":"Confirm","description":"","order":1}],
  "elements":[{"swimlane_name":"User actions","step_name":"Choose a slot","type":"customer_action","name":"Pick a time","notes":None,"confidence":"inferred","evidence":[]},
              {"swimlane_name":"Backend services","step_name":"Confirm","type":"backstage_action","name":"Create appointment","notes":"POST /appointments","confidence":"evidenced","evidence":[EV]}],
  "gaps":["Is there a triage step before booking?"],"stats":{"cards":2,"evidenced":1,"inferred":1},"evidence_considered":12,"journey":"GP appointments","detail":"high"}
def handle(route):
    req = route.request; url = req.url; m = req.method
    path = url.split(f"127.0.0.1:{port}")[-1]
    def ok(body, status=200): route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
    if path.endswith("/code-sources") and m == "GET": return ok([])
    if path.endswith("/code-sources") and m == "POST": return ok(SRC, 201)
    if "/advance" in path:
        state["advance"] += 1
        done = min(40, state["advance"]*20)
        s = dict(SRC, progress={"done":done,"total":40}, status="ready" if done>=40 else "indexing",
                 summary={"files":40,"screens":5,"endpoints":12,"api_calls":9,"models":4,"externals":2} if done>=40 else SRC["summary"])
        return ok(s)
    if path.endswith("/code-map") and m == "POST":
        body = json.loads(req.post_data); state["map_req"] = body
        return ok({"job_id":"j1","status":"done","journey":body["journey"],"detail":body["detail"],"result":RESULT,"error":None})
    if path.endswith("/code-map/j1/accept"):
        state["lanes"] = [{"id":"L1","name":"User actions","order":0,"lane_type":"customer_actions"},{"id":"L2","name":"Backend services","order":1,"lane_type":"backstage_actions"}]
        state["steps"] = [{"id":"T1","name":"Choose a slot","order":0},{"id":"T2","name":"Confirm","order":1}]
        state["elements"] = [
          {"id":"e1","board_id":BID,"swimlane_id":"L1","step_id":"T1","type":"customer_action","name":"Pick a time","status":"draft","meta":{"source":"code","confidence":"inferred","evidence":[],"journey":"GP appointments"},"created_by_actor":"agent","updated_by_actor":"agent"},
          {"id":"e2","board_id":BID,"swimlane_id":"L2","step_id":"T2","type":"backstage_action","name":"Create appointment","notes":"POST /appointments","status":"draft","meta":{"source":"code","confidence":"evidenced","evidence":[EV],"journey":"GP appointments"},"created_by_actor":"agent","updated_by_actor":"agent"}]
        return ok({"success":True,"board_id":BID,"elements_created":2,"swimlanes":2,"steps":2})
    if re.search(r"/api/boards/[^/]+/elements/e2$", path) and m == "PATCH":
        state["patched"] = json.loads(req.post_data)
        el = dict(state["elements"][1]); el.update(state["patched"]); return ok(el)
    if re.search(r"/api/boards/[^/]+/elements$", path): return ok(state["elements"])
    if re.search(r"/api/boards/[^/]+/connectors$", path): return ok([])
    if re.search(r"/api/boards/[^/]+/branches$", path): return ok([])
    if path.startswith("/api/boards") and path.endswith(("/insights", "/capabilities", "/collaborators", "/history")): return ok([])
    if re.search(r"/api/boards/[^/]+$", path) and m == "GET":
        return ok({"id":BID,"title":"Board","domain":None,"owner_id":"u1","version":2,"state":{"swimlanes":state["lanes"],"steps":state["steps"]},"current_phase":"understand"})
    return ok({})
fails=[]; errs=[]
with sync_playwright() as pw:
    b = pw.chromium.launch(channel="chrome") if cb._has_chrome() else pw.chromium.launch()
    p = b.new_page(viewport={"width":1440,"height":900})
    p.on("pageerror", lambda e: errs.append(str(e)))
    p.route("**/*", lambda r: r.continue_() if r.request.url.startswith(f"http://127.0.0.1:{port}/") else r.abort())
    p.route("**/api/**", handle)
    p.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
    p.wait_for_function("typeof openCodeMap === 'function'")
    p.add_style_tag(content="#tour-overlay{display:none!important}")
    p.evaluate(f"hideLanding(); currentUser={{id:'u1',email:'x@y.z'}}; authToken='t'; currentBoardId='{BID}';")
    def check(name, cond):
        print(("PASS " if cond else "FAIL ")+name)
        if not cond: fails.append(name)
    p.click("text=</> From code"); p.wait_for_timeout(300)
    check("modal opens on connect step", p.is_visible("#cm-url"))
    p.fill("#cm-url", "https://github.com/acme/web"); p.fill("#cm-label", "Frontend"); p.click("#cm-connect-btn")
    p.wait_for_function("_cm.sources[0] && _cm.sources[0].status==='ready'", timeout=5000)
    p.wait_for_timeout(200)
    check("indexing progress reached ready", "5 screens" in p.inner_text("#cm-body"))
    p.click("text=Next: choose a journey →"); p.wait_for_timeout(200)
    check("journey step visible with 3 levels", p.locator(".cm-level").count() == 3)
    p.fill("#cm-journey", "GP appointments"); p.click(".cm-level >> text=High-level"); p.click("#cm-run-btn")
    p.wait_for_function("_cm.stage==='review'", timeout=8000); p.wait_for_timeout(200)
    check("request sent journey + detail", state.get("map_req") == {"journey":"GP appointments","detail":"high"})
    body = p.inner_text("#cm-body")
    check("review shows cards, assumption tag, gap", "Create appointment" in body and "assumption" in body and "triage" in body)
    check("evidence link points at file:line", p.get_attribute(".cm-ev", "href").endswith("appointments.py#L4"))
    p.click("#cm-accept-btn"); p.wait_for_timeout(800)
    check("modal closed after accept", not p.is_visible("#cm-body"))
    check("cards on canvas", p.locator(".el-card").count() == 2)
    check("code badge on mapped cards", p.locator(".el-card .el-code-badge").count() == 2)
    check("inferred card dashed", p.locator(".el-card.el-inferred").count() == 1)
    p.evaluate("openElementDrawer('e2')"); p.wait_for_timeout(300)
    dtext = p.evaluate("document.getElementById('el-drawer-body').textContent")
    check("drawer shows evidence", "From code" in dtext and "appointments.py:4" in dtext)
    p.fill("#eld-name", "Create appointment (API)"); p.click("#el-save-btn"); p.wait_for_timeout(500)
    meta = (state["patched"] or {}).get("meta", {})
    check("saving keeps evidence meta", meta.get("source") == "code" and meta.get("evidence", [{}])[0].get("line") == 4)
    # agent action card
    p.evaluate("""() => { const w=document.createElement('div'); document.body.appendChild(w); w.id='agentwrap';
       _appendCodeMapCard(w, {journey:'GP appointments', detail:'detailed'}); }""")
    check("agent map card renders", "Map \"GP appointments\" from code" in p.inner_text("#agentwrap") and "Detailed" in p.inner_text("#agentwrap"))
    b.close()
srv.shutdown()
real = [e for e in errs if "Failed to fetch" not in e]
print("page errors:", real or "none")
sys.exit(1 if fails or real else 0)
