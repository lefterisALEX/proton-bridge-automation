#!/usr/bin/env python3
"""Turn labeled Proton mail into Todoist tasks, driven by a label.

The Sieve label filter files matching mail into a dedicated label (default
"todo") in addition to its normal label.  This script treats that label as a
queue: every message in INBOX that carries the label gets a Todoist task
created for it (subject + sender + date + Message-ID), and then the label is
removed from the message so the next run does not create the task again.  Old
mail is never touched -- Sieve only labels new arrivals.

Add the queue label to PMB_KEEP_LABELS so labeled_mover.py leaves the message in
INBOX while you work through it in Todoist.

The task text is the subject; the description carries the sender, date, and the
correlation id (Message-ID / X-Pm-Gluon-Id) used to detect duplicates.  A
project name (PMB_TODOIST_PROJECT) and optional section/priority are supported.

Safe by default: without --send the script only reports what it would do.

Environment variables:
    PMB_IMAP_HOST        IMAP host of the bridge      (default: 127.0.0.1)
    PMB_IMAP_PORT        IMAP port of the bridge      (default: 1143)
    PMB_USER             Bridge mailbox username (email address)
    PMB_PASSWORD         Bridge mailbox password
    PMB_LABEL_ROOT       IMAP root under which labels live (default: Labels)
    PMB_TODOIST_LABEL    Queue label to drain          (default: todo)
    PMB_TODOIST_KEEP     Label to move mail into after a task is created
                         (default: action_required; '' just clears the queue label)
    PMB_TODOIST_TOKEN    Todoist API token             (required)
    PMB_TODOIST_PROJECT  Todoist project name or id    (default: Inbox)
    PMB_TODOIST_PRIORITY Todoist priority 1-4          (default: 1, i.e. none)
    PMB_TODOIST_DUE      Due date: '', 'today', 'tomorrow', or YYYY-MM-DD
    PMB_SOURCE           Mailbox scanned for the queue (default: INBOX)
"""

from __future__ import annotations

import argparse
import datetime as dt
import email
import getpass
import imaplib
import json
import logging
import os
import sys
import urllib.error
import urllib.request

import unlabeled_mover as um

log = logging.getLogger("todoist_sync")

TODOIST_API = "https://api.todoist.com/api/v1"


def fetch_headers(M: imaplib.IMAP4, mailbox: str, uid: int) -> email.message.Message:
    """Return the parsed headers for a UID in mailbox."""
    um.select(M, mailbox)
    fields = "FROM SUBJECT DATE MESSAGE-ID X-PM-GLUON-ID"
    typ, data = M.uid("fetch", str(uid), f"(BODY.PEEK[HEADER.FIELDS ({fields})])")
    if typ != "OK":
        raise RuntimeError(f"UID FETCH failed in {mailbox!r}: {typ} {data!r}")
    for item in data:
        if isinstance(item, tuple):
            return email.message_from_bytes(item[1])
    raise RuntimeError(f"no headers returned for UID {uid} in {mailbox!r}")


def correlation_id(headers: email.message.Message) -> str:
    """Stable per-message id, matching unlabeled_mover's correlation logic."""
    for header in ("Message-ID", "X-Pm-Gluon-Id"):
        value = headers.get(header)
        if value:
            return value.strip().lower()
    return ""


def remove_label(M: imaplib.IMAP4, mailbox: str, uid: int) -> bool:
    """Remove a message from a label mailbox without touching other mailboxes.

    In the bridge a label is a mailbox sharing the message with INBOX; expunging
    it here drops the label and leaves the message elsewhere.
    """
    um.select(M, mailbox)
    typ, _ = M.uid("store", str(uid), "+FLAGS", r"(\Deleted)")
    if typ != "OK":
        return False
    typ, _ = M.uid("expunge", str(uid))
    if typ != "OK":
        typ, _ = M.expunge()
    return typ == "OK"


def relabel(M: imaplib.IMAP4, queue_mbox: str, queue_uid: int, keep_label: str) -> bool:
    """Replace the queue label with a persistent label on a message.

    The queue label mailbox must be selected; the message is copied into the
    persistent label's mailbox, then dropped from the queue label.  Both labels
    share the message with INBOX, so the message itself never leaves INBOX.
    """
    keep_mbox = None
    if keep_label:
        names = um.list_mailboxes(M)
        keep_mbox = next(
            (n for n in names if n.rsplit("/", 1)[-1].lower() == keep_label.lower()),
            None,
        )
        if keep_mbox is None:
            keep_mbox = keep_label
            typ, _ = M.create(um.quote_mailbox(keep_mbox))
            if typ != "OK":
                return False
        um.select(M, queue_mbox)
        typ, _ = M.uid("copy", str(queue_uid), um.quote_mailbox(keep_mbox))
        if typ != "OK":
            return False
    return remove_label(M, queue_mbox, queue_uid)


def api_request(token: str, method: str, path: str, payload: dict | None = None) -> object:
    """Call the Todoist REST API and return the decoded JSON (or empty dict)."""
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        TODOIST_API + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "proton-bridge-automation",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"Todoist {method} {path} failed: {exc.code} {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Todoist {method} {path} failed: {exc.reason}") from exc
    if not body:
        return {}
    return json.loads(body.decode())


def resolve_project_id(token: str, project: str) -> str | None:
    """Map a project name to its id; pass through if it looks like an id.

    Returns None for the Inbox (Todoist treats a missing project_id as Inbox).
    The v1 API paginates GET /projects as {"results": [...], "next_cursor": ...}.
    """
    if not project or project.lower() == "inbox":
        return None
    response = api_request(token, "GET", "/projects")
    projects = response.get("results", []) if isinstance(response, dict) else response
    wanted = project.strip().lower()
    for item in projects:
        if item.get("name", "").strip().lower() == wanted:
            return item["id"]
    # Not a known project name; assume the caller passed an id directly.
    return project


def create_task(
    token: str,
    content: str,
    description: str,
    project_id: str | None,
    priority: int,
    due: str,
) -> dict:
    payload: dict = {"content": content, "description": description, "priority": priority}
    if project_id:
        payload["project_id"] = project_id
    if due:
        payload["due_string"] = due
    result = api_request(token, "POST", "/tasks", payload)
    if not isinstance(result, dict):
        raise RuntimeError("unexpected Todoist response")
    return result


def build_description(headers: email.message.Message, cid: str) -> str:
    sender = headers.get("From", "(unknown sender)")
    date = headers.get("Date", "")
    lines = [f"From: {sender}"]
    if date:
        lines.append(f"Date: {date}")
    if cid:
        lines.append(f"Message-ID: {cid}")
    return "\n".join(lines)


def parse_flags(
    args: argparse.Namespace, env: dict[str, str]
) -> tuple[str, int, str, str, str, str, str, str, str, int, str, str]:
    host = args.host or env.get("PMB_IMAP_HOST", "127.0.0.1")
    port = args.port or int(env.get("PMB_IMAP_PORT", "1143"))
    user = args.user or env.get("PMB_USER", "")
    password = args.password or env.get("PMB_PASSWORD", "")
    if args.password_file:
        with open(args.password_file, encoding="utf-8") as fh:
            password = fh.read().strip()
    label_root = args.label_root or env.get("PMB_LABEL_ROOT", "Labels")
    queue_label = args.queue_label or env.get("PMB_TODOIST_LABEL", "todo")
    keep_label = args.keep_label if args.keep_label is not None else env.get("PMB_TODOIST_KEEP", "action_required")
    token = args.token or env.get("PMB_TODOIST_TOKEN", "")
    if args.token_file:
        with open(args.token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
    project = args.project or env.get("PMB_TODOIST_PROJECT", "Inbox")
    priority = args.priority if args.priority is not None else int(env.get("PMB_TODOIST_PRIORITY", "1"))
    due = args.due if args.due is not None else env.get("PMB_TODOIST_DUE", "")
    source = args.source or env.get("PMB_SOURCE", "INBOX")
    return host, port, user, password, label_root, queue_label, keep_label, token, project, priority, due, source


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Create Todoist tasks for mail queued in a label, via the Proton Mail Bridge.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--host", help="Bridge IMAP host (env: PMB_IMAP_HOST)")
    p.add_argument("--port", type=int, help="Bridge IMAP port (env: PMB_IMAP_PORT)")
    p.add_argument("--user", help="Bridge mailbox username (env: PMB_USER)")
    p.add_argument("--password", help="Bridge mailbox password (env: PMB_PASSWORD)")
    p.add_argument("--password-file", help="Read the mailbox password from a file")
    p.add_argument("--label-root", help="IMAP prefix under which labels live (env: PMB_LABEL_ROOT)")
    p.add_argument("--queue-label", help="Queue label to drain (env: PMB_TODOIST_LABEL)")
    p.add_argument("--keep-label", help="Label to move mail into after a task is created, '' to just clear the queue label (env: PMB_TODOIST_KEEP)")
    p.add_argument("--token", help="Todoist API token (env: PMB_TODOIST_TOKEN)")
    p.add_argument("--token-file", help="Read the Todoist API token from a file")
    p.add_argument("--project", help="Todoist project name or id (env: PMB_TODOIST_PROJECT)")
    p.add_argument("--priority", type=int, choices=(1, 2, 3, 4), help="Todoist priority (env: PMB_TODOIST_PRIORITY)")
    p.add_argument("--due", help="Due date: '', 'today', 'tomorrow', or YYYY-MM-DD (env: PMB_TODOIST_DUE)")
    p.add_argument("--source", help="Mailbox to scan for the queue (env: PMB_SOURCE)")
    p.add_argument("--env-file", help="Load configuration from a KEY=VALUE file (default: .env if present)")
    p.add_argument("--send", action="store_true", help="Actually create tasks and remove the label (default is a dry run)")
    p.add_argument("-v", "--verbose", action="count", default=0, help="Increase log verbosity")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    env_file = args.env_file or um.find_env_file()
    env = um.load_env_file(env_file)

    (host, port, user, password, label_root, queue_label, keep_label, token, project,
     priority, due, source) = parse_flags(args, env)

    if not user:
        user = input("Bridge username (email address): ").strip()
    if not password:
        password = getpass.getpass("Bridge mailbox password: ")
    if args.send and not token:
        log.error("no Todoist token; set PMB_TODOIST_TOKEN or --token")
        return 2

    log_level = logging.INFO if args.verbose else logging.WARNING
    logging.basicConfig(level=log_level, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    queue_mbox = f"{label_root}/{queue_label}"
    log.info("connecting to %s:%s as %s", host, port, user)
    M = um.connect(host, port, user, password)
    try:
        mailboxes = um.list_mailboxes(M)
        if queue_mbox not in mailboxes:
            log.warning("queue label %s does not exist; nothing to do", queue_mbox)
            return 0

        inbox_ids, _ = um.fetch_metadata(M, source)
        queue_ids, _ = um.fetch_metadata(M, queue_mbox)
        queue_by_id = {cid: uid for uid, cid in queue_ids.items()}
        if not queue_by_id:
            log.warning("no messages queued in %s", queue_mbox)
            return 0

        candidates = [
            (uid, cid, queue_by_id[cid])
            for uid, cid in inbox_ids.items()
            if cid in queue_by_id
        ]
        if not candidates:
            log.warning("no queued messages in %s", source)
            return 0

        project_id = None
        if args.send:
            project_id = resolve_project_id(token, project)

        log.warning("found %d queued message(s) to sync to Todoist", len(candidates))
        created = 0
        failed = 0
        for uid, cid, queue_uid in candidates:
            try:
                headers = fetch_headers(M, source, uid)
            except Exception as exc:  # noqa: BLE001
                log.error("UID %s: header fetch failed: %s", uid, exc)
                failed += 1
                continue
            subject = headers.get("Subject", "(no subject)")
            cid_str = cid.decode("latin-1", "replace")
            if not args.send:
                log.warning("UID %-8s would create task %r -> %s (%s)", uid, subject, project, cid_str)
                continue
            try:
                task = create_task(
                    token,
                    content=subject,
                    description=build_description(headers, cid_str),
                    project_id=project_id,
                    priority=priority,
                    due=due,
                )
            except Exception as exc:  # noqa: BLE001
                log.error("UID %s: Todoist create failed: %s", uid, exc)
                failed += 1
                continue
            if relabel(M, queue_mbox, queue_uid, keep_label):
                dest = f"relabeled -> {keep_label}" if keep_label else "label cleared"
                log.warning("UID %-8s created task %s %r (%s) %s", uid, task.get("id"), subject, cid_str, dest)
                created += 1
            else:
                log.error("UID %s: task created but failed to update labels; would duplicate next run", uid)
                created += 1

        log.warning("done: %d created, %d failed%s", created, failed, "" if args.send else " (dry run)")
        return 1 if failed else 0
    finally:
        try:
            M.logout()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
