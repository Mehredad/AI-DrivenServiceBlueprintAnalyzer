"""Code index — framework coverage, linking and file selection (no network, no AI)."""
from app.services import code_index as ci


def _idx(files: dict[str, str]) -> ci.Index:
    return ci.build_index(files)


def test_express_routes_and_frontend_calls_link():
    idx = _idx({
        "server/routes/booking.js": (
            "const router = require('express').Router();\n"
            "router.get('/slots/:clinicId', list);\n"
            "router.post('/bookings', create);\n"
        ),
        "web/src/api.ts": (
            "export const getSlots = (id) => fetch(`/api/slots/${id}`);\n"
            "export const book = (b) => axios.post('/api/bookings', b);\n"
        ),
    })
    paths = {(e["method"], e["path"]) for e in idx.endpoints}
    assert ("GET", "/slots/:clinicId") in paths and ("POST", "/bookings") in paths
    calls = {c["path"]: c for c in idx.api_calls}
    # mounted under /api by app.use('/api', router) — linked by suffix
    assert calls["/api/slots/${id}"]["endpoint_ids"] == [idx.endpoints[0]["id"]]
    assert calls["/api/bookings"]["endpoint_ids"] == [idx.endpoints[1]["id"]]


def test_fastapi_prefix_and_method_tiebreak():
    idx = _idx({
        "app/api/users.py": (
            "router = APIRouter(prefix='/users')\n"
            "@router.get('/me')\ndef read_me(): ...\n"
            "@router.patch('/me')\ndef update_me(): ...\n"
        ),
        "web/client.ts": "apiFetch('/api/v1/users/me', { method: 'PATCH' })\n",
    })
    assert [e["path"] for e in idx.endpoints] == ["/users/me", "/users/me"]
    assert idx.endpoints[0]["handler"] == "read_me"
    patch_ep = next(e for e in idx.endpoints if e["method"] == "PATCH")
    assert idx.api_calls[0]["endpoint_ids"] == [patch_ep["id"]]


def test_variable_does_not_match_unrelated_literal():
    idx = _idx({
        "api/main.py": "@app.get('/health')\ndef h(): ...\n@app.get('/boards/{id}')\ndef b(): ...\n",
        "web/app.js": "apiFetch(`/api/boards/${boardId}`)\n",
    })
    board = next(e for e in idx.endpoints if e["path"] == "/boards/{id}")
    assert idx.api_calls[0]["endpoint_ids"] == [board["id"]]


def test_flask_render_template_becomes_screen_linked_to_route():
    idx = _idx({
        "app/views/appointments.py": (
            "@main.route('/appointments/book', methods=['GET', 'POST'])\n"
            "def book():\n    return render_template('views/appointments/choose-slot.html')\n"
        ),
    })
    ep = idx.endpoints[0]
    assert ep["method"] == "GET,POST" and ep["path"] == "/appointments/book"
    assert idx.screens[0]["name"] == "Choose Slot"
    assert ep["renders"] == [idx.screens[0]["id"]]


def test_spring_controller_views_and_jpa_entities():
    idx = _idx({
        "src/main/java/clinic/OwnerController.java": (
            "@Controller\n@RequestMapping(\"/owners\")\nclass OwnerController {\n"
            "  private static final String VIEWS_OWNER_FORM = \"owners/createOrUpdateOwnerForm\";\n"
            "  @GetMapping(\"/new\")\n  public String initCreationForm() { return VIEWS_OWNER_FORM; }\n"
            "  @PostMapping(\"/new\")\n  public String process() { return \"redirect:/owners/1\"; }\n}\n"
        ),
        "src/main/java/clinic/Owner.java": "@Entity\n@Table(name = \"owners\")\npublic class Owner extends Person {}\n",
    })
    assert {(e["method"], e["path"]) for e in idx.endpoints} == {("GET", "/owners/new"), ("POST", "/owners/new")}
    assert [s["name"] for s in idx.screens] == ["Create Or Update Owner Form"]  # redirect is not a page
    assert [m["name"] for m in idx.models] == ["Owner"]


def test_nextjs_app_router_pages_and_route_handlers():
    idx = _idx({
        "app/(shop)/checkout/[orderId]/page.tsx": "export default function Page() {}",
        "app/api/orders/route.ts": "export async function POST(req) {}\nexport async function GET() {}",
    })
    assert idx.screens[0]["route"] == "/checkout/[orderId]"
    assert {e["method"] for e in idx.endpoints} == {"POST", "GET"}
    assert idx.endpoints[0]["path"] == "/api/orders"


def test_react_router_and_tanstack_file_routes():
    idx = _idx({
        "src/App.tsx": '<Routes><Route path="/prescriptions" element={<Prescriptions />} /></Routes>',
        "src/routes/_layout/items.tsx": 'export const Route = createFileRoute("/_layout/items")({})',
    })
    names = {(s["route"], s["name"]) for s in idx.screens}
    assert ("/prescriptions", "Prescriptions") in names and ("/items", "Items") in names


def test_aspnet_go_rails_laravel_routes():
    idx = _idx({
        "Controllers/AppointmentsController.cs": (
            '[ApiController]\n[Route("api/[controller]")]\npublic class AppointmentsController {\n'
            '  [HttpGet("{id}")] public IActionResult Get(int id) {}\n}\n'
        ),
        "cmd/server/main.go": 'r.GET("/api/v1/referrals", h)\n',
        "config/routes.rb": "  resources :prescriptions\n  post '/repeat-orders'\n",
        "routes/web.php": "Route::get('/gp/register', [GpController::class, 'show']);\n",
    })
    paths = {e["path"] for e in idx.endpoints}
    assert {"/api/appointments/{id}", "/api/v1/referrals", "/prescriptions", "/repeat-orders", "/gp/register"} <= paths


def test_models_dedupe_and_skip_pydantic():
    idx = _idx({
        "app/models.py": "class Appointment(Base):\n    __tablename__ = 'appointments'\n",
        "app/schemas.py": "class AppointmentIn(BaseModel):\n    pass\n",
        "app/sql/models.py": "class Slot(SQLModel, table=True):\n    pass\nclass SlotPublic(SQLModel):\n    pass\n",
        "db/schema.sql": "CREATE TABLE IF NOT EXISTS appointments (id uuid);",
        "prisma/schema.prisma": "model Patient {\n id Int @id\n}\n",
    })
    names = sorted(m["name"] for m in idx.models)
    assert names == ["Appointment", "Patient", "Slot"]
    appt = next(m for m in idx.models if m["name"] == "Appointment")
    assert appt["file"] == "app/models.py" and appt["also_in"]


def test_externals_from_sdks_and_used_urls_not_doc_links():
    idx = _idx({
        "server/pay.ts": "import Stripe from 'stripe';\nconst r = await fetch('https://api.notify.example-gov.uk/v2/sms');\n",
        "server/notes.ts": "// see https://docs.vendor.io/guide for details\n",
        "app/mail.py": "from notifications_python_client import NotificationsAPIClient\nimport boto3\n",
    })
    names = {x["name"] for x in idx.externals}
    assert "Stripe (payments)" in names and "AWS" in names
    assert "api.notify.example-gov.uk" in names
    assert "docs.vendor.io" not in names


def test_python_api_client_calls_detected():
    idx = _idx({"app/client.py": "class C:\n    def get_slots(self, sid):\n        return self.get(url=f'/service/{sid}/slots')\n"})
    assert idx.api_calls[0]["method"] == "GET" and idx.api_calls[0]["path"] == "/service/{sid}/slots"


def test_import_graph_and_reach():
    idx = _idx({
        "api/app/routers/booking.py": "from app.services.booking_service import book\n",
        "api/app/services/booking_service.py": "from app.models import Slot\nimport stripe\n",
        "api/app/models.py": "class Slot(Base):\n    pass\n",
    })
    reach = ci.file_reach(idx, "api/app/routers/booking.py")
    assert {"api/app/services/booking_service.py", "api/app/models.py"} <= reach


def test_candidate_selection():
    assert ci.is_candidate("src/routes/index.ts")
    assert ci.is_candidate("frontend/index.html", 500_000)  # single-file apps are kept
    assert not ci.is_candidate("node_modules/x/index.js")
    assert not ci.is_candidate("src/app.test.ts")
    assert not ci.is_candidate("dist/bundle.min.js")
    assert not ci.is_candidate("docs/readme.html")
    assert not ci.is_candidate("src/huge.js", 5_000_000)
    assert ci.priority("src/routes/user.ts") > ci.priority("src/utils/date.ts")
