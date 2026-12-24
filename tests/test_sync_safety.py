"""Replays of data-loss and duplication faults in Notion sync, against a fake Notion."""
import copy
import os
import threading
import time
import urllib.error

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from dayglass.database.task_repository import TaskRepository
from dayglass.services.notion_sync import NotionSyncService
from dayglass.ui.main_window import MainWindow

DAY = "2026-11-07"


def _text(value):
    return [{"text": {"content": value}, "plain_text": value}] if value else []


def _page(pid, title, day=DAY, status="To do", notes=""):
    return {"id": pid, "properties": {
        "Task": {"title": _text(title)},
        "Planned": {"date": {"start": day}},
        "Status": {"select": {"name": status}},
        "Notes": {"rich_text": _text(notes)},
    }}


def _http_error(code):
    return urllib.error.HTTPError("https://api.notion.com", code, "error", {}, None)


class FakeNotion(NotionSyncService):
    """An in-memory Notion. No request leaves the process."""

    def __init__(self, delay=0.0):
        super().__init__({"token": "ntn_test", "tasks_data_source_id": "ds", "tasks_database_id": "db"})
        self.pages, self.delay, self.fail, self.page_size, self.made = {}, delay, None, 100, 0

    def is_online(self):
        return True

    def start_network_monitor(self, *args, **kwargs):
        pass

    def add(self, *args, **kwargs):
        page = _page(*args, **kwargs)
        self.pages[page["id"]] = page

    def status(self, pid):
        return self.pages[pid]["properties"]["Status"]["select"]["name"]

    def live(self):
        return [p for p in self.pages if self.status(p) != "Dropped"]

    def _api_request(self, method, path, payload=None):
        time.sleep(self.delay)
        if self.fail and (error := self.fail(method, path)):
            raise error
        if path.endswith("/query"):
            day = payload["filter"]["and"][0]["date"]["equals"]
            found = [p for pid, p in self.pages.items()
                     if pid in self.live() and p["properties"]["Planned"]["date"]["start"] == day]
            start = int(payload.get("start_cursor") or 0)
            end = start + self.page_size
            return copy.deepcopy({"results": found[start:end], "has_more": end < len(found), "next_cursor": str(end)})
        if method == "GET":
            pid = path.split("/")[1]
            if pid not in self.pages:
                raise _http_error(404)
            return copy.deepcopy(self.pages[pid])
        for value in payload["properties"].values():
            for part in value.get("title", []) + value.get("rich_text", []):
                assert len(part["text"]["content"].encode("utf-16-le")) <= 4000
                part["plain_text"] = part["text"]["content"]
        if method == "POST":
            self.made += 1
            pid = f"new-{self.made}"
            self.pages[pid] = {"id": pid, "properties": payload["properties"]}
            return {"id": pid}
        pid = path.split("/")[1]
        if pid not in self.pages:
            raise _http_error(404)
        self.pages[pid]["properties"].update(payload["properties"])
        return {"id": pid}


def _settle():
    deadline = time.time() + 10
    while time.time() < deadline and any(t.daemon and t.is_alive() for t in threading.enumerate()):
        time.sleep(0.02)


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def repo(tmp_path):
    return TaskRepository(tmp_path / "sync.sqlite3")


def _window(repo, notion):
    window = MainWindow(task_repository=repo, watch_wallpaper=False, notion_sync=notion)
    _settle()
    return window


def _linked(repo, notion, title="task", **page):
    task_id = repo.add_task(title, DAY, notion_id="p1")
    notion.add("p1", title, **page)
    return task_id


def test_adding_a_task_creates_exactly_one_page(app, repo):
    notion = FakeNotion(delay=0.2)
    window = _window(repo, notion)
    window._task_input.setText("Buy milk")
    window._add_task_from_input()
    _settle()
    assert len(notion.pages) == 1
    window.close()


def test_long_notes_survive_a_sync(repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion)
    notes = "word \U0001F600 " * 1000
    repo.save_task_notes(task_id, notes)
    notion.push_notes_async(task_id, "p1", notes, repo)
    _settle()
    notion.pull_tasks_for_date(DAY, repo)
    assert repo.get_task_notes(task_id) == notes
    sent = notion.pages["p1"]["properties"]["Notes"]["rich_text"]
    assert "".join(p["plain_text"] for p in sent) == notes


def test_a_page_cut_at_2000_characters_does_not_shorten_local_notes(repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion, notes="x" * 2000)
    repo.save_task_notes(task_id, "x" * 3000)
    notion.pull_tasks_for_date(DAY, repo)
    assert repo.get_task_notes(task_id) == "x" * 3000


def test_stale_note_field_does_not_overwrite_a_remote_edit(app, repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion)
    window = _window(repo, notion)
    window._today = DAY
    window._load_tasks(trigger_sync=False)
    window._task_note_inputs[task_id].setPlainText("mine")
    window._save_item_notes("task", task_id)
    _settle()
    notion.pages["p1"]["properties"]["Notes"] = {"rich_text": _text("newer remote")}
    notion.pull_tasks_for_date(DAY, repo)
    window._load_tasks(trigger_sync=False)
    _settle()
    assert repo.get_task_notes(task_id) == "newer remote"
    assert notion.pages["p1"]["properties"]["Notes"]["rich_text"][0]["plain_text"] == "newer remote"
    window.close()


def test_a_background_sync_refreshes_the_window(app, repo):
    notion = FakeNotion()
    window = _window(repo, notion)
    app.processEvents()
    notion.add("p9", "From the phone", day=window._today)
    window._sync_from_notion()
    _settle()
    app.processEvents()
    assert [box.text() for box in window._task_checkboxes] == ["From the phone"]
    window.close()


def test_unsent_delete_is_not_undone_by_a_pull(repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion)
    notion.fail = lambda method, path: OSError("offline") if method == "PATCH" else None
    repo.delete_task(task_id)
    notion.push_delete_async(task_id, "p1", repo)
    _settle()
    notion.pull_tasks_for_date(DAY, repo)
    assert repo.get_tasks_for_date(DAY) == []


def test_unsent_completion_is_not_undone_by_a_pull(repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion)
    notion.fail = lambda method, path: _http_error(500) if method == "PATCH" else None
    repo.set_completed(task_id, True)
    notion.push_status_async(task_id, "p1", True, repo)
    _settle()
    notion.pull_tasks_for_date(DAY, repo)
    assert repo.get_task_by_id(task_id)["completed_at"] is not None


def test_a_deleted_page_does_not_block_the_queue(repo):
    notion = FakeNotion()
    dead = repo.add_task("dead", DAY, notion_id="gone")
    live = _linked(repo, notion, "live")
    for task_id, pid in ((dead, "gone"), (live, "p1")):
        repo.queue_sync_action("set_status", task_id, {"task_id": task_id, "notion_id": pid, "completed": True})
    notion.flush_pending_actions(repo)
    assert notion.status("p1") == "Done"
    assert [a["task_id"] for a in repo.get_pending_sync_actions()] == [dead]


def test_later_changes_are_kept_when_creating_the_page_fails(repo):
    notion = FakeNotion()
    task_id = repo.add_task("new", DAY)
    repo.queue_sync_action("add_task", task_id, {"task_id": task_id, "title": "new", "task_date": DAY})
    repo.queue_sync_action("set_status", task_id, {"task_id": task_id, "notion_id": None, "completed": True})
    notion.fail = lambda method, path: _http_error(503)
    notion.flush_pending_actions(repo)
    assert len(repo.get_pending_sync_actions()) == 2
    notion.fail = None
    assert notion.flush_pending_actions(repo) == 2
    assert notion.status("new-1") == "Done"


def test_a_lost_reply_does_not_post_to_the_other_parent(repo):
    notion = FakeNotion()
    task_id = repo.add_task("once", DAY)
    real, calls = notion._api_request, []

    def lose_reply(*args):
        calls.append(args)
        real(*args)
        raise TimeoutError("reply lost")

    notion._api_request = lose_reply
    assert notion.push_add_task(task_id, "once", DAY, repo) is None
    assert len(calls) == 1


def test_deleting_while_the_page_is_being_created_drops_it(repo):
    notion = FakeNotion(delay=0.3)
    task_id = repo.add_task("oops", DAY)
    notion.push_add_task_async(task_id, "oops", DAY, repo)
    time.sleep(0.1)
    repo.delete_task(task_id)
    repo.remove_sync_actions_for_task(task_id)
    _settle()
    notion.pull_tasks_for_date(DAY, repo)
    assert notion.live() == []
    assert repo.get_tasks_for_date(DAY) == []


def test_a_rescheduled_page_is_detached_from_the_old_copy(repo):
    notion = FakeNotion()
    task_id = repo.add_task("Dentist", DAY, notion_id="p1")
    notion.add("p1", "Dentist", day="2026-11-09")
    notion.pull_tasks_for_date("2026-11-09", repo)
    assert repo.get_task_by_id(task_id)["notion_id"] is None
    assert [t["notion_id"] for t in repo.get_tasks_for_date("2026-11-09")] == ["p1"]


def test_a_second_page_with_the_same_name_does_not_drive_the_first(repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion, "Gym")
    notion.add("p2", "Gym", status="Done", notes="other")
    notion.pull_tasks_for_date(DAY, repo)
    task = repo.get_task_by_id(task_id)
    assert (task["completed_at"], task["notes"]) == (None, "")


def test_every_page_of_results_is_pulled(repo):
    notion = FakeNotion()
    notion.page_size = 2
    for number in range(5):
        notion.add(f"q{number}", f"task {number}")
    notion.pull_tasks_for_date(DAY, repo)
    assert len(repo.get_tasks_for_date(DAY)) == 5


@pytest.mark.parametrize("bad", [
    {"properties": {}},
    {"id": "x", "properties": None},
    {"id": "x", "properties": {"Task": {"title": 5}}},
    _page("x", "half \ud800"),
    _page("x", "\x00nul"),
    _page("x", "notes", notes="\ud800"),
])
def test_one_bad_page_does_not_stop_the_pull(repo, bad):
    notion = FakeNotion()
    notion._api_request = lambda *args: {"results": [bad, _page("good", "good")]}
    notion.pull_tasks_for_date(DAY, repo)
    assert "good" in [t["title"] for t in repo.get_tasks_for_date(DAY)]


@pytest.mark.parametrize("reply", [{"results": None}, {"object": "error"}])
def test_an_unusable_reply_changes_nothing(repo, reply):
    notion = FakeNotion()
    repo.add_task("keep", DAY, notion_id="p1")
    notion._api_request = lambda *args: reply
    assert notion.pull_tasks_for_date(DAY, repo) is False
    assert len(repo.get_tasks_for_date(DAY)) == 1


def test_the_token_is_not_carried_across_a_redirect(monkeypatch):
    import http.server
    import urllib.request

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/moved":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            else:
                self.send_response(302)
                self.send_header("Location", "/moved")
                self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    local = f"http://127.0.0.1:{server.server_port}/"
    real = urllib.request.Request
    monkeypatch.setattr(urllib.request, "Request", lambda url, **kw: real(local, **kw))
    try:
        with pytest.raises(urllib.error.HTTPError):
            NotionSyncService({"token": "ntn_test"})._api_request("GET", "pages/p")
    finally:
        server.shutdown()
    assert [path for path, _ in seen] == ["/"]


def test_a_second_window_does_not_overwrite_the_scratchpad(app, repo):
    first = MainWindow(task_repository=repo, watch_wallpaper=False)
    second = MainWindow(task_repository=repo, watch_wallpaper=False)
    second._notes_input.setPlainText("written in the second window")
    second.close()
    first.close()
    assert first._notes_repository.get_notes(first._today) == "written in the second window"


def test_ampersand_in_a_title_is_not_a_shortcut(app, repo):
    window = MainWindow(task_repository=repo, watch_wallpaper=False)
    window._task_input.setText("R&D review")
    window._add_task_from_input()
    assert window._task_checkboxes[0].shortcut().isEmpty()
    window.close()


def test_a_push_does_not_depend_on_the_direct_connectivity_probe(repo):
    notion = FakeNotion()
    notion.is_online = lambda: False  # as behind an HTTP proxy
    task_id = repo.add_task("new", DAY)
    notion.push_add_task_async(task_id, "new", DAY, repo)
    _settle()
    assert len(notion.pages) == 1


def test_repeated_saves_keep_one_queued_copy(repo):
    task_id = repo.add_task("typing", DAY)
    service = NotionSyncService(config={})
    for length in range(1, 30):
        service.push_notes_async(task_id, None, "x" * length, repo)
    queued = repo.get_pending_sync_actions()
    assert [a["payload"]["notes"] for a in queued] == ["x" * 29]


def test_a_refused_change_is_not_resent_every_few_seconds(repo):
    notion = FakeNotion()
    task_id = repo.add_task("bad", DAY, notion_id="gone")
    repo.queue_sync_action("set_status", task_id, {"task_id": task_id, "notion_id": "gone", "completed": True})
    calls = []
    real = notion._api_request
    notion._api_request = lambda *args: (calls.append(args), real(*args))[1]
    for _ in range(5):
        notion.flush_pending_actions(repo)
    assert len(calls) == 1
    assert len(repo.get_pending_sync_actions()) == 1


def test_deleting_an_already_deleted_page_leaves_the_queue_empty(repo):
    notion = FakeNotion()
    repo.queue_sync_action("delete_task", 1, {"notion_id": "gone"})
    notion.flush_pending_actions(repo)
    assert repo.get_pending_sync_actions() == []


@pytest.mark.parametrize("action", ["flush", "pull"])
def test_two_app_processes_do_not_duplicate(repo, action):
    """Login autostart and a launch from the menu share one database."""
    import subprocess
    import sys

    posts = repo.database_path.with_suffix(".posts")
    if action == "flush":
        task_id = repo.add_task("once", DAY)
        repo.queue_sync_action("add_task", task_id, {"task_id": task_id, "title": "once", "task_date": DAY})
    child = f"""
import time
from dayglass.database.task_repository import TaskRepository
from dayglass.services.notion_sync import NotionSyncService

service = NotionSyncService({{"token": "ntn_test", "tasks_data_source_id": "ds"}})
service.is_online = lambda: True

def api(method, path, payload=None):
    time.sleep(0.8)
    if path.endswith("query"):
        title = [{{"plain_text": "From the phone"}}]
        return {{"results": [{{"id": "p1", "properties": {{"Task": {{"title": title}}}}}}]}}
    with open({str(posts)!r}, "a") as log:
        log.write("POST ")
    return {{"id": "created"}}

service._api_request = api
repo = TaskRepository({str(repo.database_path)!r})
if {action!r} == "flush":
    service.flush_pending_actions(repo)
else:
    service.pull_tasks_for_date({DAY!r}, repo)
"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    processes = [subprocess.Popen([sys.executable, "-c", child], env=env) for _ in range(2)]
    assert [process.wait(20) for process in processes] == [0, 0]
    if action == "flush":
        assert posts.read_text().split() == ["POST"]
    else:
        assert [t["title"] for t in repo.get_tasks_for_date(DAY)] == ["From the phone"]


def test_a_malformed_token_is_not_written_to_the_queue(repo):
    service = NotionSyncService({"token": "ntn_private\nx", "tasks_data_source_id": "ds"})
    repo.queue_sync_action("delete_task", 1, {"notion_id": "p1"})
    service.flush_pending_actions(repo, check_online=False)
    assert "ntn_private" not in repo.get_pending_sync_actions()[0]["last_error"]


def test_deleting_the_old_copy_of_a_moved_page_keeps_the_page(app, repo, monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    notion = FakeNotion()
    _linked(repo, notion)
    stays = repo.add_task("stays", DAY, notion_id="p2")
    notion.add("p2", "stays")
    window = _window(repo, notion)
    window._today = DAY
    notion.pages["p1"]["properties"]["Planned"]["date"]["start"] = "2026-11-12"  # moved in Notion
    for task in repo.get_tasks_for_date(DAY):
        window._delete_task(task["id"])
    _settle()
    assert notion.live() == ["p1"]  # the unmoved one is still dropped
    assert repo.get_pending_sync_actions() == [] and repo.get_task_by_id(stays) is None
    window.close()


def test_a_queued_change_does_not_revive_a_task_deleted_elsewhere(repo):
    notion = FakeNotion()
    task_id = _linked(repo, notion)
    notion.fail = lambda *_: urllib.error.URLError("offline")
    notion.push_status_async(task_id, "p1", False, repo)
    _settle()
    notion.fail = None
    notion.pages["p1"]["properties"]["Status"]["select"]["name"] = "Dropped"  # by the task viewer,
    repo.delete_task(task_id)  # which removes the local row too
    notion.flush_pending_actions(repo)
    assert notion.live() == [] and repo.get_pending_sync_actions() == []
