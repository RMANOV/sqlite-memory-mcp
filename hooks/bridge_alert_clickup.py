#!/usr/bin/env python3
"""ClickUp channel for bridge policy alerts: one task per outage, closed on recovery.

bridge_sync_worker.py pipes one JSON alert to stdin. A refusal creates the outage
task unless a task with the same name already exists; a recovery comments on that
task and closes it. Exit 0 means the event is delivered, or already was. Any
other exit keeps it pending in the worker for the next cycle, and the lookup by
name means a lost response never produces a second task.

bridge-alert.json, beside bridge-policy.json:
  {"argv": ["<python>", "<repo>/hooks/bridge_alert_clickup.py",
            "--list", "<list id>", "--assignee", "<user id>"]}
The token comes from CLICKUP_API_TOKEN in the user environment.
"""

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.request

API = os.environ.get("CLICKUP_API_BASE", "https://api.clickup.com/api/v2")
MAX_PAGES = 20


def _call(method, path, token, body=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        API + path,
        data=data,
        method=method,
        headers={"Authorization": token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}


def _find_task(list_id, name, token):
    for page in range(MAX_PAGES):
        data = _call(
            "GET", f"/list/{list_id}/task?include_closed=true&page={page}", token
        )
        tasks = data.get("tasks") or []
        for task in tasks:
            if task.get("name") == name:
                return task
        if not tasks or data.get("last_page"):
            return None
    return None


def _task_name(alert):
    since = str(alert.get("since", "?"))
    if len(since) >= 19 and since[4] == "-" and since[10] == "T":
        since = f"{since[8:10]}.{since[5:7]}.{since[0:4]} {since[11:19]}"
    return f"Мостът спря на {alert.get('host', '?')} от {since}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--list", required=True, help="ClickUp list id for outage tasks"
    )
    parser.add_argument("--assignee", type=int, required=True, help="ClickUp user id")
    parser.add_argument("--closed-status", default="complete")
    args = parser.parse_args(argv)
    token = os.environ.get("CLICKUP_API_TOKEN")
    if not token:
        print("CLICKUP_API_TOKEN is not set", file=sys.stderr)
        return 2
    alert = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    event = alert.get("event")
    name = _task_name(alert)
    try:
        task = _find_task(args.list, name, token)
        if event == "refused":
            if task is None:
                _call(
                    "POST",
                    f"/list/{args.list}/task",
                    token,
                    {
                        "name": name,
                        "description": alert.get("text", ""),
                        "assignees": [args.assignee],
                        "priority": 1,
                    },
                )
        elif event == "recovered":
            if task is not None and (task.get("status") or {}).get("type") != "closed":
                text = alert.get("text", "")
                comments = _call("GET", f"/task/{task['id']}/comment", token)
                if not any(
                    (c.get("comment_text") or "").strip() == text.strip()
                    for c in comments.get("comments") or []
                ):
                    _call(
                        "POST",
                        f"/task/{task['id']}/comment",
                        token,
                        {"comment_text": text},
                    )
                _call(
                    "PUT", f"/task/{task['id']}", token, {"status": args.closed_status}
                )
        else:
            print(f"unknown event: {event!r}", file=sys.stderr)
            return 2
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        OSError,
        ValueError,
    ) as exc:
        print(f"ClickUp call failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
