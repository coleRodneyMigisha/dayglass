"""Bidirectional synchronization between Dayglass and Notion Personal HQ with offline queueing."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("dayglass.notion_sync")

MAX_REPLY_BYTES = 10 * 1024 * 1024
MAX_QUERY_PAGES = 50
# Notion limits: 2000 UTF-16 units per rich-text part, 100 parts per property.
TEXT_PART_UNITS = 2000
MAX_TEXT_PARTS = 100


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would forward the Authorization header to the redirect target."""

    def redirect_request(self, *args, **kwargs):
        return None


def _rich_text(text: str) -> list[dict]:
    """Split text into as many parts as Notion needs, losing nothing below its limit."""
    parts, start, units = [], 0, 0
    for i, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > TEXT_PART_UNITS:
            parts.append(text[start:i])
            start, units = i, 0
        units += width
    parts.append(text[start:])
    return [{"type": "text", "text": {"content": p}} for p in parts[:MAX_TEXT_PARTS] if p]


def _is_truncated_copy(local: str, remote: str, parts: int) -> bool:
    """True when the remote text is only the start of the local text because it was cut."""
    cut = (parts == 1 and len(remote) == TEXT_PART_UNITS) or parts >= MAX_TEXT_PARTS
    return cut and len(local) > len(remote) and local.startswith(remote)


def _is_rejected(exc: Exception) -> bool:
    """True when retrying cannot help this one change (page gone, value refused)."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (400, 404)
    return isinstance(exc, (KeyError, TypeError))


def _plain_text(prop_value: list[dict] | None) -> str:
    if not prop_value:
        return ""
    text = "".join(part.get("plain_text", part.get("text", {}).get("content", "")) for part in prop_value)
    # SQLite refuses lone surrogates, and a NUL makes a title count as empty.
    return text.replace("\0", "").encode("utf-8", "replace").decode("utf-8")


def _read_text(path: Path) -> str:
    """Read an optional settings file; a damaged one must not stop the app."""
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        log.warning(f"Could not read {path}: {type(exc).__name__}")
        return ""


def check_network_connectivity(timeout: float = 1.5) -> bool:
    """Quick check if internet is reachable."""
    try:
        with socket.create_connection(("1.1.1.1", 53), timeout=timeout):
            return True
    except OSError:
        pass
    try:
        with socket.create_connection(("api.notion.com", 443), timeout=timeout):
            return True
    except OSError:
        return False


def load_notion_config() -> dict[str, str]:
    """Find Notion configuration from ~/.config/dayglass/notion.env, environment, or notion-personal-hq."""
    token = os.environ.get("NOTION_TOKEN", "")
    tasks_ds = os.environ.get("NOTION_TASKS_DATA_SOURCE_ID", "")
    tasks_db = os.environ.get("NOTION_TASKS_DATABASE_ID", "")
    version = os.environ.get("NOTION_VERSION", "2026-03-11")

    # 1. Check ~/.config/dayglass/notion.env
    config_file = Path.home() / ".config" / "dayglass" / "notion.env"
    if config_file.exists():
        for line in _read_text(config_file).splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip("'\"")
                if k == "NOTION_TOKEN" and not token:
                    token = v
                elif k == "NOTION_TASKS_DATA_SOURCE_ID" and not tasks_ds:
                    tasks_ds = v
                elif k == "NOTION_TASKS_DATABASE_ID" and not tasks_db:
                    tasks_db = v
                elif k == "NOTION_VERSION" and version == "2026-03-11":
                    version = v

    # 2. Check /home/kingcole/Code/notion-personal-hq/.env
    notion_hq_env = Path.home() / "Code" / "notion-personal-hq" / ".env"
    if not token and notion_hq_env.exists():
        for line in _read_text(notion_hq_env).splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip("'\"")
                if k == "NOTION_TOKEN":
                    token = v

    # 3. Check /home/kingcole/Code/notion-personal-hq/data/state/notion_state.json
    state_path = Path.home() / "Code" / "notion-personal-hq" / "data" / "state" / "notion_state.json"
    if (not tasks_ds or not tasks_db) and state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            tasks_info = state.get("databases", {}).get("tasks", {})
            if not tasks_ds:
                tasks_ds = tasks_info.get("data_source_id", "")
            if not tasks_db:
                tasks_db = tasks_info.get("database_id", "")
        except Exception:
            pass

    return {
        "token": token.strip(),
        "tasks_data_source_id": tasks_ds,
        "tasks_database_id": tasks_db,
        "notion_version": version,
    }


@contextmanager
def _one_process(task_repo: Any):
    """Let only one Dayglass process at a time send or apply changes."""
    with open(f"{task_repo.database_path}.sync-lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


class NotionSyncService:
    """Handles synchronization between Dayglass SQLite and Notion Tasks with offline support."""

    def __init__(self, config: dict[str, str] | None = None):
        self.config = config if config is not None else load_notion_config()
        self.token = self.config.get("token", "")
        self.tasks_ds = self.config.get("tasks_data_source_id", "")
        self.tasks_db = self.config.get("tasks_database_id", "")
        self.notion_version = self.config.get("notion_version", "2026-03-11")
        self._lock = threading.Lock()
        self._monitor_running = False
        self._refused: set[int] = set()  # queue ids Notion rejected this session

    @property
    def is_configured(self) -> bool:
        return bool(self.token and (self.tasks_ds or self.tasks_db))

    def is_online(self) -> bool:
        return check_network_connectivity()

    def _api_request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = f"https://api.notion.com/v1/{path.lstrip('/')}"
        if not self.token.isprintable():
            # http.client would quote the whole header, token included, in its error.
            raise ValueError("The Notion token contains a line break or control character.")
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": self.notion_version,
            "Content-Type": "application/json",
        }
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as resp:
            body = resp.read(MAX_REPLY_BYTES + 1)
        if len(body) > MAX_REPLY_BYTES:
            raise ValueError("Notion reply is too large.")
        reply = json.loads(body.decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError("Notion reply is not an object.")
        return reply

    # ------------------------------------------------------------------ PULL
    def pull_tasks_for_date(self, task_date: str, task_repo: Any) -> bool:
        """Fetch tasks from Notion for a specific date and sync them to Dayglass SQLite."""
        if not self.is_configured:
            return False
        with _one_process(task_repo):
            return self._pull(task_date, task_repo)

    def _pull(self, task_date: str, task_repo: Any) -> bool:
        filter_body = {
            "filter": {
                "and": [
                    {"property": "Planned", "date": {"equals": task_date}},
                    {"property": "Status", "select": {"does_not_equal": "Dropped"}},
                ]
            }
        }

        path = (
            f"data_sources/{self.tasks_ds}/query"
            if self.tasks_ds
            else f"databases/{self.tasks_db}/query"
        )
        try:
            pages = self._query_all(path, filter_body)
        except Exception as exc:
            log.debug(f"Notion pull query failed (offline?): {exc}")
            return False

        changed = False

        # Local changes that Notion has not received yet must win over its older copy.
        deleted_pages: set[str] = set()
        unsent_status: set[int] = set()
        unsent_notes: set[int] = set()
        for action in task_repo.get_pending_sync_actions():
            kind = action["action_type"]
            if kind == "delete_task":
                deleted_pages.add(action["payload"].get("notion_id"))
            if kind in ("set_status", "add_task"):
                unsent_status.add(action["task_id"])
            if kind in ("save_notes", "add_task"):
                unsent_notes.add(action["task_id"])

        existing_tasks = task_repo.get_tasks_for_date(task_date)
        by_notion_id = {t["notion_id"]: t for t in existing_tasks if t.get("notion_id")}
        unlinked = {t["title"].strip().lower(): t for t in existing_tasks if not t.get("notion_id")}
        linked_titles = {t["title"].strip().lower() for t in existing_tasks if t.get("notion_id")}

        for page in pages:
            try:
                pid = page["id"]
                if not isinstance(pid, str) or pid in deleted_pages:
                    continue
                props = page.get("properties", {})
                t_title = _plain_text(props.get("Task", {}).get("title") or []).strip()
                if not t_title:
                    continue

                status = (props.get("Status", {}).get("select") or {}).get("name")
                is_done = status == "Done"
                parts = props.get("Notes", {}).get("rich_text") or []
                notes = _plain_text(parts)

                local = by_notion_id.get(pid)
                if local is None:
                    # The page is planned here now: a copy on another date must
                    # no longer control it (deleting that copy would drop the page).
                    task_repo.unlink_notion_id(pid, task_date)
                    local = unlinked.pop(t_title.lower(), None)
                    if local is not None:
                        task_repo.set_notion_id(local["id"], pid)
                        by_notion_id[pid] = local
                    elif t_title.lower() in linked_titles:
                        continue  # a second page of the same name: leave the first alone

                if local is None:
                    new_id = task_repo.add_task(
                        title=t_title,
                        task_date=task_date,
                        notion_id=pid,
                        notes=notes,
                    )
                    if is_done:
                        task_repo.set_completed(new_id, True)
                    changed = True
                    continue

                if local["id"] not in unsent_status and is_done != (local["completed_at"] is not None):
                    task_repo.set_completed(local["id"], is_done)
                    changed = True
                if (
                    local["id"] not in unsent_notes
                    and notes
                    and notes != local.get("notes")
                    and not _is_truncated_copy(local.get("notes") or "", notes, len(parts))
                ):
                    task_repo.save_task_notes(local["id"], notes)
                    changed = True
            except Exception as exc:
                log.warning(f"Skipped an unreadable Notion page: {type(exc).__name__}")

        return changed

    def _query_all(self, path: str, body: dict) -> list:
        """Return every result of a query, following Notion's pagination."""
        pages: list = []
        cursor = None
        for _ in range(MAX_QUERY_PAGES):
            res = self._api_request("POST", path, {**body, "start_cursor": cursor} if cursor else body)
            results = res.get("results")
            if not isinstance(results, list):
                raise ValueError("Notion reply has no result list.")
            pages.extend(results)
            cursor = res.get("next_cursor")
            if not res.get("has_more") or not cursor:
                break
        return pages

    def pull_tasks_for_date_async(
        self,
        task_date: str,
        task_repo: Any,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        def worker():
            with self._lock:
                changed = self.pull_tasks_for_date(task_date, task_repo)
                if changed and on_change:
                    try:
                        on_change()
                    except Exception as exc:
                        log.debug(f"Callback error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------ PUSH & QUEUE
    def push_add_task(
        self,
        task_id: int,
        title: str,
        task_date: str,
        task_repo: Any,
        notes: str = "",
        completed: bool = False,
    ) -> str | None:
        if not self.is_configured:
            return None
        try:
            return self._create_task_page(task_id, title, task_date, task_repo, notes, completed)
        except Exception as exc:
            log.warning(f"Could not push task to Notion: {exc}")
            return None

    def _create_task_page(
        self,
        task_id: int,
        title: str,
        task_date: str,
        task_repo: Any,
        notes: str,
        completed: bool,
    ) -> str | None:
        """Create the page for a local task once. Raise if Notion did not take it."""
        task = task_repo.get_task_by_id(task_id)
        if task is None:
            return None  # deleted before it could be sent
        if task.get("notion_id"):
            return task["notion_id"]

        props = {
            "Task": {"title": _rich_text(title)},
            "Planned": {"date": {"start": task_date}},
            "Status": {"select": {"name": "Done" if completed else "To do"}},
        }
        if notes:
            props["Notes"] = {"rich_text": _rich_text(notes)}
        if completed:
            props["Completed on"] = {"date": {"start": date.today().isoformat()}}

        return self._post_page(task_id, props, task_repo)

    def _post_page(self, task_id: int, props: dict, task_repo: Any) -> str:
        parent = {"data_source_id": self.tasks_ds, "type": "data_source_id"} if self.tasks_ds else {
            "database_id": self.tasks_db, "type": "database_id"
        }
        try:
            res = self._api_request("POST", "pages", {"parent": parent, "properties": props})
        except urllib.error.HTTPError as exc:
            # Retry with the other parent only when Notion surely created nothing.
            if not (self.tasks_ds and self.tasks_db and exc.code in (400, 404)):
                raise
            parent = {"database_id": self.tasks_db, "type": "database_id"}
            res = self._api_request("POST", "pages", {"parent": parent, "properties": props})
        pid = res.get("id")
        if not pid:
            raise ValueError("Notion did not return a page id.")
        task_repo.set_notion_id(task_id, pid)
        if task_repo.get_task_by_id(task_id) is None:
            # Deleted while the page was being created.
            task_repo.queue_sync_action("delete_task", task_id, {"notion_id": pid})
        return pid

    def _flush_async(self, task_repo: Any) -> None:
        """Send the queue in order. One lock, so nothing is sent twice."""
        def worker():
            with self._lock:
                # Just send: a proxy can make the direct connectivity probe fail.
                self.flush_pending_actions(task_repo, check_online=False)

        threading.Thread(target=worker, daemon=True).start()

    def push_add_task_async(
        self,
        task_id: int,
        title: str,
        task_date: str,
        task_repo: Any,
        notes: str = "",
        completed: bool = False,
    ) -> None:
        task = task_repo.get_task_by_id(task_id) if hasattr(task_repo, "get_task_by_id") else None
        if task and task.get("notion_id"):
            return

        task_repo.queue_sync_action("add_task", task_id, {
            "task_id": task_id,
            "title": title,
            "task_date": task_date,
            "notes": notes,
            "completed": completed,
        })
        self._flush_async(task_repo)

    def push_status(self, notion_id: str, completed: bool) -> None:
        if not self.is_configured or not notion_id:
            return
        status_name = "Done" if completed else "To do"
        completed_on = {"date": {"start": date.today().isoformat()}} if completed else {"date": None}
        body = {
            "properties": {
                "Status": {"select": {"name": status_name}},
                "Completed on": completed_on,
            }
        }
        self._api_request("PATCH", f"pages/{notion_id}", body)

    def push_status_async(
        self,
        task_id: int,
        notion_id: str | None,
        completed: bool,
        task_repo: Any,
    ) -> None:
        task_repo.queue_sync_action("set_status", task_id, {
            "task_id": task_id,
            "notion_id": notion_id,
            "completed": completed,
        })
        self._flush_async(task_repo)

    def push_notes(self, notion_id: str, notes: str) -> None:
        if not self.is_configured or not notion_id:
            return
        body = {
            "properties": {
                "Notes": {"rich_text": _rich_text(notes)}
            }
        }
        self._api_request("PATCH", f"pages/{notion_id}", body)

    def push_notes_async(
        self,
        task_id: int,
        notion_id: str | None,
        notes: str,
        task_repo: Any,
    ) -> None:
        task_repo.queue_sync_action("save_notes", task_id, {
            "task_id": task_id,
            "notion_id": notion_id,
            "notes": notes,
        })
        self._flush_async(task_repo)

    def push_delete(self, notion_id: str) -> None:
        if not self.is_configured or not notion_id:
            return
        body = {"properties": {"Status": {"select": {"name": "Dropped"}}}}
        self._api_request("PATCH", f"pages/{notion_id}", body)

    def _was_moved(self, notion_id: str, task_date: str | None) -> bool:
        """True when Notion now plans this page on another day than the deleted copy."""
        if not task_date:
            return False
        page = self._api_request("GET", f"pages/{notion_id}")
        planned = ((page.get("properties") or {}).get("Planned") or {}).get("date") or {}
        start = planned.get("start")
        return isinstance(start, str) and start[:10] != task_date

    def push_delete_async(
        self,
        task_id: int,
        notion_id: str | None,
        task_repo: Any,
        task_date: str | None = None,
    ) -> None:
        if not notion_id:
            return
        task_repo.queue_sync_action("delete_task", task_id, {
            "notion_id": notion_id,
            "task_date": task_date,
        })
        self._flush_async(task_repo)

    def push_carry_forward(
        self,
        old_notion_id: str | None,
        new_task_id: int,
        title: str,
        target_date: str,
        task_repo: Any,
        notes: str = "",
    ) -> None:
        if not self.is_configured:
            return

        new_task = task_repo.get_task_by_id(new_task_id)
        if new_task is None or new_task.get("notion_id"):
            return  # deleted, or already sent

        if not old_notion_id and new_task.get("carried_from_task_id"):
            old_task = task_repo.get_task_by_id(new_task["carried_from_task_id"])
            old_notion_id = old_task.get("notion_id") if old_task else None

        if old_notion_id:
            try:
                self._api_request("PATCH", f"pages/{old_notion_id}", {
                    "properties": {"Status": {"select": {"name": "Not done"}}}
                })
            except Exception as exc:
                if not _is_rejected(exc):
                    raise
                log.warning(f"Could not mark carried task Not done in Notion: {exc}")

        props = {
            "Task": {"title": _rich_text(title)},
            "Planned": {"date": {"start": target_date}},
            "Status": {"select": {"name": "To do"}},
            "Carried over": {"checkbox": True},
        }
        if notes:
            props["Notes"] = {"rich_text": _rich_text(notes)}

        self._post_page(new_task_id, props, task_repo)

    def push_carry_forward_async(
        self,
        old_notion_id: str | None,
        new_task_id: int,
        title: str,
        target_date: str,
        task_repo: Any,
        notes: str = "",
    ) -> None:
        task_repo.queue_sync_action("carry_forward", new_task_id, {
            "old_notion_id": old_notion_id,
            "new_task_id": new_task_id,
            "title": title,
            "target_date": target_date,
            "notes": notes,
        })
        self._flush_async(task_repo)

    # ------------------------------------------------------------------ OFFLINE FLUSH & RECONNECT
    def flush_pending_actions(self, task_repo: Any, check_online: bool = True) -> int:
        """Process and push all queued offline changes to Notion."""
        if not self.is_configured:
            return 0
        if check_online and not self.is_online():
            return 0
        with _one_process(task_repo):
            return self._drain(task_repo)

    def _drain(self, task_repo: Any) -> int:
        synced = 0
        seen: set[int] = set()
        blocked: set = set()  # task ids, or (task id, kind), Notion refused
        while True:
            # Read again each round: changes may be queued while we are sending.
            pending = [a for a in task_repo.get_pending_sync_actions() if a["id"] not in seen]
            if not pending:
                return synced
            for item in pending:
                action_id = item["id"]
                seen.add(action_id)
                kind = item["action_type"]
                # Without its page nothing else of a task can be sent; otherwise
                # only the same kind of change has to wait its turn.
                block = item["task_id"] if kind in ("add_task", "carry_forward") else (item["task_id"], kind)
                if item["task_id"] in blocked or block in blocked:
                    continue
                if action_id in self._refused:
                    blocked.add(block)  # kept for the next start, not hammered now
                    continue
                try:
                    self._send_action(item, task_repo)
                except Exception as exc:
                    task_repo.record_sync_attempt(action_id, str(exc))
                    log.warning(f"Failed to flush pending sync action #{action_id}: {exc}")
                    if not _is_rejected(exc):
                        return synced  # offline or server trouble: keep the order, retry later
                    self._refused.add(action_id)
                    blocked.add(block)
                    continue
                task_repo.remove_sync_action(action_id)
                synced += 1

    def _send_action(self, item: dict, task_repo: Any) -> None:
        """Send one queued change. Raise if it must stay in the queue."""
        action_type = item["action_type"]
        payload = item.get("payload", {})
        if action_type == "add_task":
            self._create_task_page(
                payload["task_id"],
                payload["title"],
                payload["task_date"],
                task_repo,
                payload.get("notes", ""),
                payload.get("completed", False),
            )
        elif action_type in ("set_status", "save_notes"):
            task = task_repo.get_task_by_id(payload.get("task_id") or item["task_id"])
            if task is None:
                return  # deleted since: a late change would bring its page back
            notion_id = payload.get("notion_id") or task.get("notion_id")
            if notion_id:
                if action_type == "set_status":
                    self.push_status(notion_id, payload["completed"])
                else:
                    self.push_notes(notion_id, payload["notes"])
        elif action_type == "delete_task":
            if payload.get("notion_id"):
                try:
                    if self._was_moved(payload["notion_id"], payload.get("task_date")):
                        return  # deleting the old day's copy must not drop the moved task
                    self.push_delete(payload["notion_id"])
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:  # already gone is what was asked for
                        raise
        elif action_type == "carry_forward":
            self.push_carry_forward(
                old_notion_id=payload.get("old_notion_id"),
                new_task_id=payload["new_task_id"],
                title=payload["title"],
                target_date=payload["target_date"],
                task_repo=task_repo,
                notes=payload.get("notes", ""),
            )

    def sync_all(
        self,
        task_repo: Any,
        current_date: str | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        """Full bidirectional sync: push offline changes, then pull fresh Notion tasks."""
        def worker():
            with self._lock:
                flushed = self.flush_pending_actions(task_repo)

                dates_to_pull = [current_date or date.today().isoformat()]
                today = date.today()
                for d in (today, today + timedelta(days=1), today - timedelta(days=1)):
                    d_str = d.isoformat()
                    if d_str not in dates_to_pull:
                        dates_to_pull.append(d_str)

                changed = flushed > 0
                for d_str in dates_to_pull:
                    try:
                        if self.pull_tasks_for_date(d_str, task_repo):
                            changed = True
                    except Exception as exc:
                        log.warning(f"Notion pull failed: {exc}")

                if changed and on_change:
                    try:
                        on_change()
                    except Exception as exc:
                        log.debug(f"Sync callback error: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def start_network_monitor(
        self,
        task_repo: Any,
        get_current_date: Callable[[], str],
        on_change: Callable[[], None],
        check_interval: float = 4.0,
    ) -> None:
        """Monitor internet connectivity and automatically sync upon connecting."""
        if self._monitor_running:
            return
        self._monitor_running = True

        def monitor_loop():
            was_online = check_network_connectivity()
            while self._monitor_running:
                time.sleep(check_interval)
                now_online = check_network_connectivity()
                if not was_online and now_online:
                    log.info("Internet connection detected! Automatically syncing with Notion...")
                    current_d = get_current_date() if get_current_date else date.today().isoformat()
                    self.sync_all(task_repo, current_d, on_change)
                elif now_online:
                    # Flush any offline pending actions
                    try:
                        pending = task_repo.get_pending_sync_actions()
                        if pending:
                            with self._lock:
                                self.flush_pending_actions(task_repo)
                    except Exception:
                        pass
                was_online = now_online

        threading.Thread(target=monitor_loop, daemon=True).start()
