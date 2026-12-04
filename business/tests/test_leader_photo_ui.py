"""Leader photos in real Chrome against the disposable Java gateway."""
import pytest
from PIL import Image

from test_chapter_ui import expect, page
from test_workbench import password, workbench


@pytest.fixture
def projects(workbench, tmp_path):
    student = workbench[0]
    ids = [student.post("/api/projects", json={"title": title, "skill_id": "innovation-research"})
           .raise_for_status().json()["id"] for title in ("照片甲", "照片乙")]
    photos = []
    for width in (2, 3):
        path = tmp_path / f"photo-{width}.png"
        Image.new("RGB", (width, 1), (width, 0, 0)).save(path)
        photos.append(path)
    return student, *ids, *photos


def open_photos(page, student, pid):
    if page.url == "about:blank":
        page.goto(str(student.base_url), wait_until="domcontentloaded")
    page.locator(f'.project-item[data-id="{pid}"]').click()
    expect(page.locator("#projectHeading")).to_have_text(student.get(f"/api/projects/{pid}").json()["title"])
    page.locator('[data-target="facts-panel"]').click()
    page.locator("#factsSummary .fact-chip").filter(has_text="负责人照片").click()


def picker(page):
    with page.expect_file_chooser() as opened:
        page.locator("#chooseLeaderPhotoBtn").click()
    return opened.value


def seed(student, pid, path):
    return student.post(f"/api/projects/{pid}/leader-photo", files={
        "file": (path.name, path.read_bytes(), "image/png")
    }).raise_for_status().json()["document_id"]


def photo_id(student, pid):
    return student.get(f"/api/projects/{pid}").raise_for_status().json()["state"].get("leader_photo")


def image_width(page, width):
    expect(page.locator("#leaderPhotoPreview img")).to_have_js_property("naturalWidth", width)


def hold_receipts(page):
    # Keep Chrome's real multipart request and the actual gateway response intact.
    page.evaluate("""() => {
        const fetch = window.fetch.bind(window);
        window.releasePhoto = {};
        window.fetch = async (...args) => {
            const response = await fetch(...args);
            if (response.url.endsWith('/leader-photo')) {
                const id = new URL(response.url).pathname.split('/')[3];
                await new Promise(resolve => { releasePhoto[id] = resolve; });
            }
            return response;
        };
    }""")


def test_file_chosen_after_project_switch_is_discarded(page, projects):
    student, a, b, first, _ = projects
    open_photos(page, student, a)
    old_picker = picker(page)
    open_photos(page, student, b)
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.url.endswith("/leader-photo") else None)
    old_picker.set_files(first)
    page.wait_for_load_state("networkidle")
    assert writes == []
    assert photo_id(student, a) is None and photo_id(student, b) is None
    expect(page.locator("#leaderPhotoPreview")).to_have_text("暂无照片")


def test_same_rejected_file_can_be_selected_twice(page, projects, tmp_path):
    student, a, _, _, _ = projects
    open_photos(page, student, a)
    invalid = tmp_path / "unusable.txt"
    invalid.write_text("仅用于无效文件选择测试")
    for _ in range(2):
        picker(page).set_files(invalid)
        expect(page.locator("#toast")).to_contain_text("只支持")
        expect(page.locator("#leaderPhotoInput")).to_have_value("")
        page.locator("#toast").evaluate("el => { el.textContent = ''; }")
    assert photo_id(student, a) is None


def test_two_projects_can_mutate_independently_and_late_receipt_cannot_unlock(page, projects):
    student, a, b, first, second = projects
    seed(student, a, second)
    seed(student, b, first)
    open_photos(page, student, a)
    hold_receipts(page)
    submitted = []
    page.on("request", lambda r: submitted.append((r.method, r.url.rsplit("/", 2)[1]))
            if r.url.endswith("/leader-photo") else None)
    picker(page).set_files(first)
    page.wait_for_function("id => Boolean(releasePhoto[id])", arg=a)
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_disabled()
    # A second selection can still dispatch change while the first write is in flight.
    page.locator("#leaderPhotoInput").set_input_files(second)
    open_photos(page, student, b)
    expect(page.locator("#chooseLeaderPhotoBtn")).to_be_enabled()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#removeLeaderPhotoBtn").click()
    page.wait_for_function("id => Boolean(releasePhoto[id])", arg=b)
    page.evaluate("id => releasePhoto[id]()", a)
    expect(page.locator("#chooseLeaderPhotoBtn")).to_be_disabled()
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_disabled()
    page.evaluate("id => releasePhoto[id]()", b)
    expect(page.locator("#leaderPhotoPreview")).to_have_text("暂无照片")
    expect(page.locator("#chooseLeaderPhotoBtn")).to_be_enabled()
    open_photos(page, student, a)
    image_width(page, 2)
    assert photo_id(student, b) is None
    assert submitted == [("POST", a), ("DELETE", b)]


def test_delete_updates_reopened_project_and_revokes_old_preview(page, projects):
    student, a, b, first, second = projects
    seed(student, a, first)
    seed(student, b, second)
    open_photos(page, student, a)
    image_width(page, 2)
    old_url = page.locator("#leaderPhotoPreview img").get_attribute("src")
    held = []
    page.route(f"**/projects/{a}/leader-photo", lambda route: held.append(route), times=1)
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_request(lambda r: r.method == "DELETE"):
        page.locator("#removeLeaderPhotoBtn").click()
    open_photos(page, student, b)
    image_width(page, 3)
    assert page.evaluate("url => fetch(url).then(() => false, () => true)", old_url)
    open_photos(page, student, a)
    image_width(page, 2)
    with page.expect_response(lambda r: r.request.method == "DELETE"):
        held[0].continue_()
    expect(page.locator("#leaderPhotoPreview")).to_have_text("暂无照片")
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_hidden()
    assert photo_id(student, a) is None and photo_id(student, b)


def test_repeated_render_shares_pending_preview_and_ignores_its_late_result(page, projects):
    student, a, b, first, second = projects
    old = seed(student, a, first)
    seed(student, b, second)
    open_photos(page, student, b)
    image_width(page, 3)
    # Startup may already have previewed A before the first click on B.
    held = []
    page.route(f"**/documents/{old}/file", lambda route: held.append(route))
    open_photos(page, student, a)
    expect(page.locator("#leaderPhotoPreview")).to_contain_text("正在加载")
    # Wait for A's second render to reach the DOM while its photo is still pending.
    refreshed_title = "照片甲（已更新）"
    student.patch(f"/api/projects/{a}", json={"title": refreshed_title}).raise_for_status()
    page.locator(f'.project-item[data-id="{a}"]').click()
    expect(page.locator("#projectHeading")).to_have_text(refreshed_title)
    open_photos(page, student, b)
    image_width(page, 3)
    assert len(held) == 1
    with page.expect_request_finished(lambda r: r.url.endswith("/documents/" + old + "/file")):
        held[0].continue_()
    image_width(page, 3)


def test_acknowledged_upload_reports_failed_refresh(page, projects):
    student, a, _, first, _ = projects
    open_photos(page, student, a)
    hold_receipts(page)
    picker(page).set_files(first)
    page.wait_for_function("id => Boolean(releasePhoto[id])", arg=a)
    page.route(f"**/api/projects/{a}", lambda route: route.fulfill(status=503, json={"detail": "临时读失败"}), times=1)
    page.evaluate("id => releasePhoto[id]()", a)
    expect(page.locator("#toast")).to_contain_text("刷新")
    assert photo_id(student, a)
    expect(page.locator("#chooseLeaderPhotoBtn")).to_be_enabled()
    open_photos(page, student, a)
    image_width(page, 2)


def use_local_account_events(page, student, a, b):
    # The Java gateway has one student login. Exercise the app's auth subscription with
    # two test sessions and give each session its own project from the temporary gateway.
    config = student.get("/api/config").raise_for_status().json()
    page.route("**/api/config", lambda r: r.fulfill(json={**config, "cloud_mode": True}))
    rows = student.get("/api/projects").raise_for_status().json()["projects"]

    def account_projects(route):
        allowed = a if page.evaluate("photoAccount") == "first" else b
        route.fulfill(json={"projects": [r for r in rows if r["id"] == allowed]})

    page.route("**/api/projects", account_projects)
    page.route("**/static/vendor/supabase-js-*.js", lambda r: r.fulfill(content_type="text/javascript", body="""
        window.photoAccount = "first";
        window.photoStorageCalls = [];
        const session = () => ({ user: { id: photoAccount } });
        window.supabase = { createClient: () => ({
            auth: {
                getSession: async () => ({ data: { session: session() } }),
                onAuthStateChange: callback => {
                    window.changeAccount = id => {
                        window.photoAccount = id;
                        callback(id ? "SIGNED_IN" : "SIGNED_OUT", id ? session() : null);
                    };
                    return { data: { subscription: { unsubscribe() {} } } };
                }
            },
            storage: { from: () => ({ upload: async path => {
                photoStorageCalls.push(path);
                return {};
            } }) }
        }) };
    """))


@pytest.mark.parametrize("sign_out", [False, True], ids=["switch-account", "sign-out-then-in"])
def test_old_account_picker_and_delete_receipt_cannot_touch_new_account(page, projects, sign_out):
    student, a, b, first, second = projects
    seed(student, a, first)
    seed(student, b, second)
    use_local_account_events(page, student, a, b)
    open_photos(page, student, a)
    image_width(page, 2)
    old_url = page.locator("#leaderPhotoPreview img").get_attribute("src")
    old_picker = picker(page)
    hold_receipts(page)
    page.on("dialog", lambda dialog: dialog.accept())
    page.locator("#removeLeaderPhotoBtn").click()
    page.wait_for_function("id => Boolean(releasePhoto[id])", arg=a)
    if sign_out:
        page.evaluate("changeAccount(null)")
        expect(page.locator("#authGate")).to_be_visible()
    page.evaluate("changeAccount('second')")
    open_photos(page, student, b)
    image_width(page, 3)
    assert page.evaluate("url => fetch(url).then(() => false, () => true)", old_url)
    old_picker.set_files(first)
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_enabled()
    page.locator("#removeLeaderPhotoBtn").click()
    page.wait_for_function("id => Boolean(releasePhoto[id])", arg=b)
    page.evaluate("id => releasePhoto[id]()", a)
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_disabled()
    image_width(page, 3)
    expect(page.locator("#projectHeading")).to_have_text("照片乙")
    page.evaluate("id => releasePhoto[id]()", b)
    expect(page.locator("#leaderPhotoPreview")).to_have_text("暂无照片")
    expect(page.locator("#chooseLeaderPhotoBtn")).to_be_enabled()
    assert photo_id(student, a) is None and photo_id(student, b) is None
    assert page.evaluate("photoStorageCalls") == []


def test_lost_delete_receipt_reconciles_without_repeating_delete(page, projects):
    student, a, _, first, _ = projects
    seed(student, a, first)
    open_photos(page, student, a)
    image_width(page, 2)
    writes = []

    def lose_ack(route):
        writes.append(route.request.method)
        assert route.fetch().ok
        route.abort("failed")

    page.route(f"**/projects/{a}/leader-photo", lose_ack)
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#removeLeaderPhotoBtn").click()
    expect(page.locator("#leaderPhotoPreview")).to_have_text("暂无照片")
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_hidden()
    assert writes == ["DELETE"] and photo_id(student, a) is None


@pytest.mark.parametrize("replace", [False, True], ids=["delete", "replace"])
def test_stale_tab_cannot_change_a_photo_it_has_not_seen(page, projects, replace):
    student, a, _, first, second = projects
    seed(student, a, first)
    open_photos(page, student, a)
    image_width(page, 2)
    other = page.context.new_page()
    open_photos(other, student, a)
    picker(other).set_files(second)
    image_width(other, 3)
    latest = photo_id(student, a)
    writes = []
    page.on("request", lambda r: writes.append(r.method) if r.url.endswith("/leader-photo") else None)
    if replace:
        picker(page).set_files(first)
    else:
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#removeLeaderPhotoBtn").click()
    expect(page.locator("#toast")).to_contain_text("已变更")
    image_width(page, 3)
    assert writes == [] and photo_id(student, a) == latest


def test_two_tabs_cannot_submit_overlapping_photo_writes(page, projects):
    student, a, _, first, second = projects
    seed(student, a, first)
    open_photos(page, student, a)
    other = page.context.new_page()
    open_photos(other, student, a)
    image_width(other, 2)
    held = []
    page.route(f"**/projects/{a}/leader-photo", lambda route: held.append(route), times=1)
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_request(lambda r: r.method == "DELETE"):
        page.locator("#removeLeaderPhotoBtn").click()
    writes = []
    other.on("request", lambda r: writes.append(r.url) if r.url.endswith("/leader-photo") else None)
    picker(other).set_files(second)
    expect(other.locator("#toast")).to_contain_text("另一窗口")
    assert writes == []
    held[0].continue_()
    expect(page.locator("#leaderPhotoPreview")).to_have_text("暂无照片")
    assert photo_id(student, a) is None


@pytest.mark.parametrize("action, existing", [
    ("upload", False), ("upload", True), ("delete", True), ("cloud", False), ("cloud", True),
], ids=["first-photo", "replace", "delete", "cloud-first-photo", "cloud-replace"])
def test_photo_changed_between_preflight_and_write_returns_409(page, projects, action, existing):
    student, a, b, first, second = projects
    expected = seed(student, a, first) if existing else "none"
    if action == "cloud":
        use_local_account_events(page, student, a, b)
    open_photos(page, student, a)
    if existing:
        image_width(page, 2)
    endpoint = "documents/from-storage" if action == "cloud" else "leader-photo"
    path = f"/api/projects/{a}/{endpoint}"
    replacements = []

    def switch_before_write(route):
        # The browser's preflight succeeded. Commit with a second gateway client
        # while the actual browser write is paused, then deliver its original body.
        replacements.append(seed(student, a, second))
        route.continue_()

    page.route("**" + path, switch_before_write)
    with page.expect_response(lambda response: response.url.endswith(path)) as receipt:
        if action == "delete":
            page.once("dialog", lambda dialog: dialog.accept())
            page.locator("#removeLeaderPhotoBtn").click()
        else:
            picker(page).set_files(first)
    assert receipt.value.request.headers.get("x-expected-leader-photo") == expected
    assert receipt.value.status == 409, receipt.value.text()
    expect(page.locator("#toast")).to_contain_text("已变更")
    image_width(page, 3)
    expect(page.locator("#chooseLeaderPhotoBtn")).to_be_enabled()
    expect(page.locator("#removeLeaderPhotoBtn")).to_be_enabled()
    latest, = replacements
    assert photo_id(student, a) == latest
    assert student.get(f"/api/documents/{latest}/file").raise_for_status().content == second.read_bytes()
