#!/usr/bin/env python3
"""Lightweight HTTP REST bridge between KOReader and T3 Code.

Exposes clean JSON, plain text, and e-ink-styled HTML (plus live working status
and expandable tool/step activity) over LAN or Tailscale for KOReader's
t3code.koplugin. Uses only the Python standard library.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from urllib.parse import parse_qs, quote, unquote, urlparse

VERSION = "1.0.0"

_DEFAULT_USERDATA = os.environ.get("T3_USERDATA") or os.path.expanduser("~/.t3/userdata")
T3_BIN = os.environ.get("T3_BIN") or shutil.which("t3") or os.path.expanduser("~/.local/bin/t3")
T3_DB = os.environ.get("T3_DB") or os.path.join(_DEFAULT_USERDATA, "statev2.sqlite")
T3_SETTINGS = os.environ.get("T3_SETTINGS") or os.path.join(_DEFAULT_USERDATA, "settings.json")
T3_DEFAULT_PROJECT = os.environ.get("T3_DEFAULT_PROJECT", "").strip()

DEFAULT_HOST = os.environ.get("KOREADER_T3_HOST") or "0.0.0.0"
DEFAULT_PORT = int(os.environ.get("KOREADER_T3_PORT") or "8198")
AUTH_TOKEN = os.environ.get("KOREADER_T3_TOKEN", "").strip()
CLI_TIMEOUT_SEC = int(os.environ.get("KOREADER_T3_CLI_TIMEOUT", "20"))

_T3_THREAD_URI_RE = re.compile(
    r"^(?:t3-thread://v2/[^/]+/|https?://app\.t3\.codes/threads/[^/]+/)([^/?#]+)"
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+?)\*\*|__([^_]+?)__")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+?)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^~]+?)~~")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL_RE = re.compile(r"^\s*(\d+)\.\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")

_ACTIVITY_SKIP_TYPES = {"user_message", "assistant_message", "checkpoint", "notification"}


def _open_db_ro() -> sqlite3.Connection | None:
    if not os.path.exists(T3_DB):
        return None
    conn = sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    return conn


def _fallback_project() -> dict:
    root = T3_DEFAULT_PROJECT or os.getcwd()
    title = os.path.basename(root.rstrip("/")) or root
    return {"projectId": title, "title": title, "workspaceRoot": root}


def _list_projects() -> list[dict]:
    conn = _open_db_ro()
    if conn is None:
        return [_fallback_project()]
    try:
        rows = conn.execute(
            """
            SELECT project_id, title, workspace_root
            FROM projection_projects
            WHERE deleted_at IS NULL AND archived_at IS NULL
            ORDER BY pinned_at DESC NULLS LAST, updated_at DESC
            """
        ).fetchall()
        projects = [
            {
                "projectId": r["project_id"],
                "title": r["title"] or r["workspace_root"],
                "workspaceRoot": r["workspace_root"],
            }
            for r in rows
            if r["workspace_root"]
        ]
        return projects or [_fallback_project()]
    except sqlite3.Error:
        return [_fallback_project()]
    finally:
        conn.close()


def _resolve_default_project() -> str:
    if T3_DEFAULT_PROJECT:
        return T3_DEFAULT_PROJECT
    projects = _list_projects()
    if projects:
        return str(projects[0]["workspaceRoot"])
    return os.getcwd()


def _recent_models(limit: int = 8) -> list[dict]:
    conn = _open_db_ro()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT provider_instance_id,
                   json_extract(payload_json, '$.modelSelection.model') AS model,
                   MAX(updated_at) AS last_used
            FROM orchestration_v2_projection_threads
            WHERE deleted_at IS NULL
              AND provider_instance_id IS NOT NULL
              AND json_extract(payload_json, '$.modelSelection.model') IS NOT NULL
            GROUP BY provider_instance_id, model
            ORDER BY last_used DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {"provider": r["provider_instance_id"], "model": r["model"]}
            for r in rows
            if r["provider_instance_id"] and r["model"]
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _pending_requests_for_thread(thread_id: str) -> list[dict]:
    conn = _open_db_ro()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT runtime_request_id, kind, status, created_at, payload_json
            FROM orchestration_v2_projection_runtime_requests
            WHERE thread_id = ? AND status NOT IN ('resolved', 'expired', 'cancelled')
            ORDER BY created_at DESC
            LIMIT 10
            """,
            (thread_id,),
        ).fetchall()
        return [
            {
                "id": r["runtime_request_id"],
                "kind": r["kind"],
                "status": r["status"],
                "createdAt": r["created_at"],
            }
            for r in rows
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _parse_iso(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _relative_age(ts: str | None) -> str:
    epoch = _parse_iso(ts)
    if epoch <= 0:
        return ""
    delta = max(0, int(datetime.now(timezone.utc).timestamp() - epoch))
    if delta < 60:
        return "now"
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    return f"{delta // 86400}d"


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    mins, secs = divmod(seconds, 60)
    if mins < 60:
        return f"{mins}m {secs}s" if secs else f"{mins}m"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


def _collapse_ws(s: str, max_len: int = 96) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    if len(s) > max_len:
        return s[: max_len - 1].rstrip() + "…"
    return s


def _summarize_turn_item(item_type: str, status: str, payload: dict) -> dict | None:
    if item_type in _ACTIVITY_SKIP_TYPES:
        return None

    label = item_type.replace("_", " ").title()
    detail = ""

    if item_type == "command_execution":
        label = "Cmd"
        raw_in = payload.get("input")
        if isinstance(raw_in, str):
            first_line = next((ln.strip() for ln in raw_in.splitlines() if ln.strip()), "")
            detail = _collapse_ws(first_line, 92)
        if not detail:
            detail = _collapse_ws(str(payload.get("title") or "shell command"), 92)
    elif item_type == "file_change":
        label = "Edit"
        fn = payload.get("fileName") or payload.get("path") or payload.get("title") or ""
        detail = os.path.basename(str(fn)) if "/" in str(fn) else str(fn)
        if fn and "/" in str(fn):
            detail = f"{os.path.basename(str(fn))} ({fn})"
        detail = _collapse_ws(detail, 92)
    elif item_type == "file_search":
        label = "Search"
        detail = _collapse_ws(str(payload.get("title") or payload.get("pattern") or ""), 92)
    elif item_type == "web_search":
        label = "Web"
        pats = payload.get("patterns")
        if isinstance(pats, list) and pats:
            detail = _collapse_ws(str(pats[0]), 92)
        else:
            detail = _collapse_ws(str(payload.get("title") or "web search"), 92)
    elif item_type == "subagent":
        label = "Agent"
        detail = _collapse_ws(str(payload.get("title") or "subagent"), 92)
    elif item_type == "dynamic_tool":
        label = "Tool"
        detail = _collapse_ws(str(payload.get("toolName") or payload.get("title") or "tool"), 92)
    elif item_type == "reasoning":
        label = "Thought"
        detail = _collapse_ws(str(payload.get("text") or payload.get("title") or "thinking…"), 120)
    elif item_type in ("approval_request", "user_input_request", "secret_request"):
        label = "Waiting"
        detail = _collapse_ws(str(payload.get("title") or payload.get("label") or item_type), 92)
    elif item_type == "error":
        label = "Error"
        failure = payload.get("failure") if isinstance(payload.get("failure"), dict) else {}
        detail = _collapse_ws(str(failure.get("message") or payload.get("title") or "error"), 120)
    elif item_type == "todo_list":
        label = "Plan"
        detail = _collapse_ws(str(payload.get("title") or "updated checklist"), 92)
    elif item_type in ("system_notice", "run_interrupt_request", "run_interrupt_result"):
        label = "Notice"
        detail = _collapse_ws(str(payload.get("message") or payload.get("title") or item_type), 100)
    elif item_type == "compaction":
        label = "Compact"
        detail = _collapse_ws(str(payload.get("title") or "context compacted"), 80)
    elif item_type == "handoff":
        label = "Handoff"
        detail = _collapse_ws(str(payload.get("title") or "provider handoff"), 80)
    elif item_type == "thread_created":
        label = "Thread"
        detail = _collapse_ws(str(payload.get("title") or "launched thread"), 92)
    else:
        detail = _collapse_ws(str(payload.get("title") or ""), 92)

    return {
        "type": item_type,
        "status": status or "completed",
        "label": label,
        "detail": detail,
    }


def _summarize_counts(steps: list[dict]) -> str:
    cmds = sum(1 for s in steps if s["type"] == "command_execution")
    edits = sum(1 for s in steps if s["type"] == "file_change")
    searches = sum(1 for s in steps if s["type"] in ("file_search", "web_search"))
    agents = sum(1 for s in steps if s["type"] == "subagent")
    tools = sum(1 for s in steps if s["type"] == "dynamic_tool")
    thoughts = sum(1 for s in steps if s["type"] == "reasoning")
    parts: list[str] = []
    if cmds:
        parts.append(f"{cmds} cmd" + ("s" if cmds != 1 else ""))
    if edits:
        parts.append(f"{edits} edit" + ("s" if edits != 1 else ""))
    if searches:
        parts.append(f"{searches} search" + ("es" if searches != 1 else ""))
    if agents:
        parts.append(f"{agents} agent" + ("s" if agents != 1 else ""))
    if tools:
        parts.append(f"{tools} tool" + ("s" if tools != 1 else ""))
    if not parts and thoughts:
        parts.append(f"{thoughts} thought" + ("s" if thoughts != 1 else ""))
    if not parts:
        parts.append(f"{len(steps)} step" + ("s" if len(steps) != 1 else ""))
    return ", ".join(parts)


def _thread_activity(thread_id: str) -> dict:
    """Return per-run work summaries and active run status from statev2.sqlite."""
    conn = _open_db_ro()
    if conn is None:
        return {"activeRun": None, "runs": {}}
    now_ts = datetime.now(timezone.utc).timestamp()
    try:
        run_rows = conn.execute(
            """
            SELECT run_id, ordinal, status, requested_at, completed_at
            FROM orchestration_v2_projection_runs
            WHERE thread_id = ?
            ORDER BY ordinal DESC
            LIMIT 25
            """,
            (thread_id,),
        ).fetchall()
        if not run_rows:
            return {"activeRun": None, "runs": {}}

        run_ids = [r["run_id"] for r in run_rows]
        placeholders = ",".join("?" for _ in run_ids)
        item_rows = conn.execute(
            f"""
            SELECT run_id, ordinal, type, status, payload_json
            FROM orchestration_v2_projection_turn_items
            WHERE thread_id = ? AND run_id IN ({placeholders})
            ORDER BY ordinal ASC
            """,
            [thread_id, *run_ids],
        ).fetchall()

        steps_by_run: dict[str, list[dict]] = {rid: [] for rid in run_ids}
        for ir in item_rows:
            try:
                payload = json.loads(ir["payload_json"]) if ir["payload_json"] else {}
            except json.JSONDecodeError:
                payload = {}
            step = _summarize_turn_item(ir["type"], ir["status"], payload)
            if step:
                steps_by_run.setdefault(ir["run_id"], []).append(step)

        runs: dict[str, dict] = {}
        active_run: dict | None = None
        for r in run_rows:
            rid = r["run_id"]
            st = r["status"] or "completed"
            start_ts = _parse_iso(r["requested_at"])
            end_ts = _parse_iso(r["completed_at"]) if r["completed_at"] else now_ts
            dur = max(0, int(end_ts - start_ts)) if start_ts > 0 else 0
            steps = steps_by_run.get(rid, [])
            running_steps = [s for s in steps if s["status"] in ("running", "in_progress", "pending")]
            current_step = running_steps[-1] if running_steps else (steps[-1] if steps else None)
            summary_bits = []
            if dur > 0:
                summary_bits.append(_format_duration(dur))
            if steps:
                summary_bits.append(_summarize_counts(steps))
            info = {
                "runId": rid,
                "ordinal": r["ordinal"],
                "status": st,
                "durationSec": dur,
                "durationText": _format_duration(dur),
                "stepCount": len(steps),
                "summary": " · ".join(summary_bits) if summary_bits else st,
                "currentStep": current_step,
                "steps": steps[-20:],
            }
            runs[rid] = info
            if st == "running" and active_run is None:
                active_run = info

        return {"activeRun": active_run, "runs": runs}
    except sqlite3.Error:
        return {"activeRun": None, "runs": {}}
    finally:
        conn.close()


def _active_work_summaries(thread_ids: list[str]) -> dict[str, str]:
    """Quick 1-line live work summary for running threads in /threads list."""
    if not thread_ids:
        return {}
    out: dict[str, str] = {}
    for tid in thread_ids[:8]:
        act = _thread_activity(tid)
        ar = act.get("activeRun")
        if not ar:
            continue
        cur = ar.get("currentStep")
        if cur:
            out[tid] = f"{ar['durationText']} · {cur['label']}: {_collapse_ws(cur['detail'], 28)}"
        else:
            out[tid] = f"working {ar['durationText']}"
    return out


def _default_model_for_project(project_ref: str) -> tuple[str, str]:
    """Resolve (provider, model) from project default, settings favorites, or recent threads."""
    conn = _open_db_ro()
    if conn is not None:
        try:
            row = conn.execute(
                """
                SELECT default_model_selection_json
                FROM projection_projects
                WHERE deleted_at IS NULL AND (project_id = ? OR workspace_root = ?)
                LIMIT 1
                """,
                (project_ref, project_ref),
            ).fetchone()
            if row and row["default_model_selection_json"]:
                sel = json.loads(row["default_model_selection_json"])
                prov = sel.get("instanceId") or sel.get("provider") or ""
                mod = sel.get("model") or ""
                if prov and mod:
                    return str(prov), str(mod)
        except (sqlite3.Error, json.JSONDecodeError):
            pass
        finally:
            conn.close()

    if os.path.exists(T3_SETTINGS):
        try:
            with open(T3_SETTINGS, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            favs = cfg.get("favorites") or []
            for fav in favs:
                if isinstance(fav, dict) and fav.get("provider") and fav.get("model"):
                    return str(fav["provider"]), str(fav["model"])
        except (OSError, json.JSONDecodeError):
            pass

    recent = _recent_models(1)
    if recent:
        return str(recent[0]["provider"]), str(recent[0]["model"])
    return "", ""


def _run_t3(args: list[str], stdin_text: str | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [T3_BIN, *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=CLI_TIMEOUT_SEC,
            check=False,
        )
    except FileNotFoundError:
        msg = f"t3 binary not found at {T3_BIN!r} (set T3_BIN or add t3 to PATH)"
        sys.stderr.write(f"[koreader-t3] {msg}\n")
        return 127, "", msg
    except subprocess.TimeoutExpired:
        msg = f"t3 CLI timed out after {CLI_TIMEOUT_SEC}s"
        sys.stderr.write(f"[koreader-t3] {msg}\n")
        return 124, "", msg

    if proc.returncode != 0:
        sys.stderr.write(
            f"[koreader-t3] t3 {' '.join(args[:4])} rc={proc.returncode} "
            f"err={proc.stderr.strip()!r} out={proc.stdout.strip()[:200]!r}\n"
        )
    return proc.returncode, proc.stdout, proc.stderr


def _clean_markdown_for_eink(text: str) -> str:
    if not text:
        return ""

    def _replace_link(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        if target.startswith("file://"):
            path = target[len("file://") :]
            return f"{label} ({path})"
        return f"{label} ({target})"

    cleaned = _MD_LINK_RE.sub(_replace_link, text)
    return cleaned.replace("\r\n", "\n").strip()


def _format_inline_md(text: str) -> str:
    """Convert inline markdown (code, links, bold, italic, strike) to safe HTML."""
    placeholders: list[str] = []

    def _stash(fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(fragment)
        return f"\x00PH{idx}\x00"

    def _code_sub(m: re.Match[str]) -> str:
        inner = html.escape(m.group(1), quote=False)
        return _stash(f"<code>{inner}</code>")

    s = _INLINE_CODE_RE.sub(_code_sub, text)

    def _link_sub(m: re.Match[str]) -> str:
        label = html.escape(m.group(1), quote=False)
        target = m.group(2).strip()
        tm = _T3_THREAD_URI_RE.match(target)
        if tm:
            tid = quote(unquote(tm.group(1)), safe=":-_")
            return _stash(f"<a href=\"#t3-open/{tid}\"><b>{label}</b></a>")
        if target.startswith("file://"):
            path = target[len("file://") :]
            short_path = html.escape(path, quote=False)
            return _stash(f"<b>{label}</b> <span class='path'>({short_path})</span>")
        safe_href = html.escape(target, quote=True)
        return _stash(f"<a href=\"{safe_href}\">{label}</a>")

    s = _MD_LINK_RE.sub(_link_sub, s)
    s = html.escape(s, quote=False)
    s = _BOLD_RE.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", s)
    s = _STRIKE_RE.sub(r"<del>\1</del>", s)
    s = _ITALIC_RE.sub(r"<i>\1</i>", s)

    for idx, frag in enumerate(placeholders):
        s = s.replace(f"\x00PH{idx}\x00", frag)
    return s


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _markdown_to_eink_html(text: str) -> str:
    """Render markdown into clean, MuPDF-friendly HTML for KOReader ScrollHtmlWidget."""
    if not text or not text.strip():
        return "<p><i>(empty)</i></p>"

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        if stripped.startswith("```"):
            lang = html.escape(stripped[3:].strip(), quote=False)
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_html = html.escape("\n".join(code_lines), quote=False)
            label_html = f"<div class='code-lang'>{lang}</div>" if lang else ""
            out.append(f"{label_html}<pre><code>{code_html}</code></pre>")
            continue

        if _HR_RE.match(line):
            out.append("<hr/>")
            i += 1
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            level = min(4, len(hm.group(1)) + 1)
            out.append(f"<h{level}>{_format_inline_md(hm.group(2).strip())}</h{level}>")
            i += 1
            continue

        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_cells = "".join(f"<th>{_format_inline_md(c)}</th>" for c in headers)
            body_rows = []
            for row in rows:
                td_cells = "".join(f"<td>{_format_inline_md(c)}</td>" for c in row)
                body_rows.append(f"<tr>{td_cells}</tr>")
            out.append(f"<table><thead><tr>{th_cells}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>")
            continue

        if stripped.startswith(">"):
            bq_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                bq_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            inner = _markdown_to_eink_html("\n".join(bq_lines))
            out.append(f"<blockquote>{inner}</blockquote>")
            continue

        if _UL_RE.match(line):
            items: list[str] = []
            while i < n:
                um = _UL_RE.match(lines[i])
                if not um:
                    break
                items.append(f"<li>{_format_inline_md(um.group(1).strip())}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        if _OL_RE.match(line):
            items = []
            while i < n:
                om = _OL_RE.match(lines[i])
                if not om:
                    break
                items.append(f"<li>{_format_inline_md(om.group(2).strip())}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        para_lines: list[str] = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if (
                not cur_s
                or cur_s.startswith("```")
                or cur_s.startswith(">")
                or _HR_RE.match(cur)
                or _HEADING_RE.match(cur)
                or _UL_RE.match(cur)
                or _OL_RE.match(cur)
                or ("|" in cur and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            para_lines.append(cur_s)
            i += 1
        out.append(f"<p>{_format_inline_md(' '.join(para_lines))}</p>")

    return "\n".join(out)


def _render_steps_html(steps: list[dict]) -> str:
    rows = []
    for s in steps:
        st = s.get("status") or "completed"
        if st in ("running", "in_progress", "pending"):
            badge = "<span class='st-run'>RUN</span>"
        elif st in ("failed", "error"):
            badge = "<span class='st-err'>ERR</span>"
        else:
            badge = "<span class='st-ok'>OK</span>"
        lbl = html.escape(s.get("label") or "", quote=False)
        det = html.escape(s.get("detail") or "", quote=False)
        rows.append(f"<div class='step'>{badge} <b>{lbl}:</b> {det}</div>")
    return "<div class='steps'>" + "\n".join(rows) + "</div>"


def _format_thread_eink(detail: dict, order: str = "newest", show_work: bool = False) -> str:
    thread = detail.get("thread") or {}
    messages = list(detail.get("messages") or [])
    pending = detail.get("pendingRequests") or []
    activity = detail.get("activity") or {}
    active_run = activity.get("activeRun")

    title = thread.get("title") or "(untitled)"
    status = thread.get("status") or "unknown"
    model = thread.get("model") or ""
    provider = thread.get("providerInstanceId") or ""
    age = _relative_age(thread.get("updatedAt"))
    pending_count = int(thread.get("pendingRequestCount") or 0)

    lines = [
        title,
        f"Status: {status}"
        + (f" ({age})" if age else "")
        + (f"  |  {provider}/{model}" if model else ""),
    ]
    if active_run:
        cur = active_run.get("currentStep")
        cur_txt = f" — {cur['label']}: {cur['detail']}" if cur else ""
        lines.append(f"WORKING ({active_run['summary']}){cur_txt}")
        if show_work and active_run.get("steps"):
            for s in active_run["steps"]:
                lines.append(f"  [{s['status'].upper()}] {s['label']}: {s['detail']}")
    if pending_count > 0 or pending:
        lines.append(f"ATTENTION: {max(pending_count, len(pending))} pending request(s) waiting in T3")
    if detail.get("error"):
        lines.append(f"Error: {detail['error']}")
    lines.append(f"Order: {'Newest first' if order == 'newest' else 'Oldest first'}  |  Messages: {len(messages)}")
    lines.append("=" * 42)
    lines.append("")

    indexed = list(enumerate(messages, start=1))
    if order == "newest":
        indexed.reverse()

    if not indexed:
        lines.append("(No messages yet — agent may still be working. Tap Refresh.)")
        return "\n".join(lines)

    for idx, msg in indexed:
        role = (msg.get("role") or "unknown").upper()
        body = _clean_markdown_for_eink(msg.get("text") or "")
        lines.append(f"[{idx}] {role}")
        lines.append("-" * 30)
        lines.append(body or "(empty)")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# {{KOREADER_DIR}} is replaced client-side with KOReader's runtime directory
# (e.g. /mnt/us/koreader on Kindle, /mnt/onboard/.adds/koreader on Kobo).
_EINK_CSS = """
@page { margin: 8px 16px 8px 24px; }
@font-face { font-family: 'KOReaderNoto'; src: url('{{KOREADER_DIR}}/fonts/noto/NotoSans-Regular.ttf'); }
@font-face { font-family: 'KOReaderNoto'; src: url('{{KOREADER_DIR}}/fonts/noto/NotoSans-Bold.ttf'); font-weight: bold; }
@font-face { font-family: 'KOReaderNoto'; src: url('{{KOREADER_DIR}}/fonts/noto/NotoSans-Italic.ttf'); font-style: italic; }
@font-face { font-family: 'KOReaderNoto'; src: url('{{KOREADER_DIR}}/fonts/noto/NotoSans-BoldItalic.ttf'); font-weight: bold; font-style: italic; }
@font-face { font-family: 'KOReaderMono'; src: url('{{KOREADER_DIR}}/fonts/droid/DroidSansMono.ttf'); }
body { font-family: 'KOReaderNoto', sans-serif; color: #000; line-height: 1.38; margin: 0; padding: 6px 16px 6px 26px; }
.thread-hdr { border-bottom: 2px solid #000; padding-bottom: 0.45em; margin-bottom: 0.7em; }
.thread-title { font-size: 1.12em; font-weight: bold; margin: 0 0 0.25em 0; }
.thread-meta { font-size: 0.82em; color: #333; margin: 0; }
.work-banner { border: 2px solid #000; background: #f0f0f0; padding: 0.45em 0.65em; margin: 0.4em 0 0.8em 0; }
.work-hdr { font-size: 0.88em; font-weight: bold; margin: 0 0 0.25em 0; }
.work-now { font-size: 0.85em; margin: 0 0 0.3em 0; }
.work-pill { font-size: 0.82em; background: #efefef; border: 1px solid #777; padding: 0.25em 0.5em; margin: 0.2em 0 0.5em 0; }
.work-pill a, .work-toggle a { color: #000; text-decoration: underline; font-weight: bold; }
.work-toggle { font-size: 0.82em; margin-top: 0.25em; }
.steps { margin: 0.35em 0 0.15em 0; padding-top: 0.3em; border-top: 1px solid #999; font-size: 0.8em; }
.step { margin: 0.2em 0; line-height: 1.3; }
.st-run { background: #000; color: #fff; font-family: 'KOReaderMono', monospace; font-size: 0.85em; padding: 0 0.25em; font-weight: bold; }
.st-ok { background: #ddd; color: #000; font-family: 'KOReaderMono', monospace; font-size: 0.85em; padding: 0 0.25em; border: 1px solid #888; }
.st-err { background: #000; color: #fff; font-family: 'KOReaderMono', monospace; font-size: 0.85em; padding: 0 0.25em; }
.alert { border: 2px solid #000; background: #eee; padding: 0.4em 0.6em; margin: 0.5em 0; font-weight: bold; font-size: 0.9em; }
.msg { margin: 0 0 1.0em 0; padding-bottom: 0.7em; border-bottom: 1px solid #888; }
.msg-user { border-left: 4px solid #000; padding-left: 0.6em; }
.role { font-size: 0.8em; font-weight: bold; letter-spacing: 0.04em; text-transform: uppercase; padding: 0.15em 0.4em; margin: 0 0 0.4em 0; display: inline-block; }
.role-user { background: #000; color: #fff; }
.role-assistant { background: #e5e5e5; color: #000; border: 1px solid #666; }
h2 { font-size: 1.1em; margin: 0.65em 0 0.3em 0; border-bottom: 1px solid #999; padding-bottom: 0.1em; }
h3 { font-size: 1.04em; margin: 0.6em 0 0.25em 0; }
h4 { font-size: 1.0em; margin: 0.5em 0 0.2em 0; }
p { margin: 0.35em 0 0.55em 0; }
ul, ol { margin: 0.3em 0 0.55em 1.2em; padding-left: 0.6em; }
li { margin: 0.2em 0; }
code { font-family: 'KOReaderMono', monospace; font-size: 0.88em; background: #ececec; padding: 0.05em 0.25em; }
.code-lang { font-family: 'KOReaderMono', monospace; font-size: 0.75em; color: #444; margin: 0.4em 0 0 0; }
pre { font-family: 'KOReaderMono', monospace; font-size: 0.82em; background: #f2f2f2; border: 1px solid #888; padding: 0.45em 0.55em; margin: 0.25em 0 0.6em 0; white-space: pre-wrap; word-wrap: break-word; }
pre code { background: transparent; padding: 0; font-size: 1em; }
blockquote { margin: 0.4em 0 0.55em 0.2em; padding: 0.1em 0 0.1em 0.7em; border-left: 3px solid #555; color: #222; }
table { border-collapse: collapse; width: 100%; margin: 0.45em 0 0.65em 0; font-size: 0.88em; }
th, td { border: 1px solid #777; padding: 0.25em 0.4em; text-align: left; }
th { background: #e6e6e6; font-weight: bold; }
hr { border: 0; border-top: 1px solid #888; margin: 0.6em 0; }
a { color: #000; text-decoration: underline; }
.path { font-family: 'KOReaderMono', monospace; font-size: 0.82em; color: #444; }
""".strip()


def _format_thread_eink_html(detail: dict, order: str = "newest", show_work: bool = False) -> str:
    thread = detail.get("thread") or {}
    messages = list(detail.get("messages") or [])
    pending = detail.get("pendingRequests") or []
    activity = detail.get("activity") or {}
    active_run = activity.get("activeRun")
    runs_map = activity.get("runs") or {}

    title = html.escape(thread.get("title") or "(untitled)", quote=False)
    status = html.escape(thread.get("status") or "unknown", quote=False)
    model = thread.get("model") or ""
    provider = thread.get("providerInstanceId") or ""
    age = _relative_age(thread.get("updatedAt"))
    pending_count = int(thread.get("pendingRequestCount") or 0)

    meta_parts = [f"<b>{status}</b>" + (f" ({html.escape(age)})" if age else "")]
    if model:
        meta_parts.append(html.escape(f"{provider}/{model}" if provider else model))
    meta_parts.append("Newest first" if order == "newest" else "Oldest first")
    meta_parts.append(f"{len(messages)} msg")

    parts = [
        "<div class='thread-hdr'>",
        f"<div class='thread-title'>{title}</div>",
        f"<div class='thread-meta'>{' &middot; '.join(meta_parts)}</div>",
        "</div>",
    ]

    if active_run:
        cur = active_run.get("currentStep")
        if cur:
            cur_html = (
                f"<div class='work-now'><b>Now:</b> {html.escape(cur['label'])} &mdash; "
                f"{html.escape(cur['detail'])}</div>"
            )
        else:
            cur_html = "<div class='work-now'><i>Agent is thinking… tap Refresh to check progress.</i></div>"
        toggle_label = (
            f"[- Hide activity ({active_run['stepCount']} steps)]"
            if show_work
            else f"[+ Show activity ({active_run['stepCount']} steps)]"
        )
        parts.append("<div class='work-banner'>")
        parts.append(f"<div class='work-hdr'>WORKING &middot; {html.escape(active_run['summary'])}</div>")
        parts.append(cur_html)
        if active_run.get("steps"):
            parts.append(f"<div class='work-toggle'><a href='#toggle-work'>{html.escape(toggle_label)}</a></div>")
            if show_work:
                parts.append(_render_steps_html(active_run["steps"]))
        parts.append("</div>")

    if pending_count > 0 or pending:
        parts.append(
            f"<div class='alert'>ATTENTION: {max(pending_count, len(pending))} pending request(s) waiting in T3</div>"
        )
    if detail.get("error"):
        parts.append(f"<div class='alert'>Error: {html.escape(str(detail['error']), quote=False)}</div>")

    indexed = list(enumerate(messages, start=1))
    if order == "newest":
        indexed.reverse()

    if not indexed:
        parts.append("<p><i>No messages yet &mdash; agent may still be working. Tap Refresh.</i></p>")
        return "\n".join(parts)

    shown_run_work: set[str] = set()
    for idx, msg in indexed:
        role_raw = (msg.get("role") or "unknown").lower()
        is_user = role_raw == "user"
        role_label = f"#{idx} YOU" if is_user else f"#{idx} {role_raw.upper()}"
        msg_cls = "msg msg-user" if is_user else "msg"
        role_cls = "role role-user" if is_user else "role role-assistant"
        body_html = _markdown_to_eink_html(msg.get("text") or "")

        parts.append(f"<div class='{msg_cls}'>")
        parts.append(f"<div class='{role_cls}'>{html.escape(role_label)}</div>")

        run_id = msg.get("runId")
        if not is_user and run_id and run_id not in shown_run_work:
            run_info = runs_map.get(run_id)
            if run_info and run_info.get("steps"):
                shown_run_work.add(run_id)
                prefix = "[- Hide work:" if show_work else "[+ Work:"
                parts.append("<div class='work-pill'>")
                parts.append(
                    f"<a href='#toggle-work'>{html.escape(prefix)} {html.escape(run_info['summary'])}]</a>"
                )
                if show_work:
                    parts.append(_render_steps_html(run_info["steps"]))
                parts.append("</div>")

        parts.append(body_html)
        parts.append("</div>")

    return "\n".join(parts)


def _list_threads(project_filter: str | None, limit: int) -> list[dict]:
    projects = _list_projects()
    project_map = {p["projectId"]: p for p in projects}
    targets = projects
    if project_filter and project_filter != "all":
        targets = [
            p
            for p in projects
            if p["projectId"] == project_filter or p["workspaceRoot"] == project_filter
        ]
        if not targets:
            targets = [{"projectId": project_filter, "title": project_filter, "workspaceRoot": project_filter}]

    seen: dict[str, dict] = {}
    for proj in targets:
        rc, out, _err = _run_t3(["thread", "list", "--project", proj["workspaceRoot"], "--json"])
        if rc != 0 or not out.strip():
            continue
        try:
            items = json.loads(out)
        except json.JSONDecodeError:
            continue
        if not isinstance(items, list):
            continue
        for item in items:
            tid = item.get("threadId")
            if not tid or item.get("archived"):
                continue
            item["projectTitle"] = project_map.get(item.get("projectId"), {}).get("title") or proj["title"]
            item["age"] = _relative_age(item.get("updatedAt"))
            seen[tid] = item

    threads = list(seen.values())
    threads.sort(
        key=lambda t: (
            1 if t.get("status") == "running" else 0,
            1 if int(t.get("pendingRequestCount") or 0) > 0 else 0,
            1 if t.get("pinned") else 0,
            _parse_iso(t.get("updatedAt")),
        ),
        reverse=True,
    )
    selected = threads[:limit]
    running_ids = [t["threadId"] for t in selected if t.get("status") == "running"]
    if running_ids:
        summaries = _active_work_summaries(running_ids)
        for t in selected:
            if t["threadId"] in summaries:
                t["workSummary"] = summaries[t["threadId"]]
    return selected


class T3BridgeHandler(BaseHTTPRequestHandler):
    server_version = f"KOReaderT3Bridge/{VERSION}"

    def log_message(self, fmt: str, *args: object) -> None:
        sys.stderr.write(f"[koreader-t3] {self.address_string()} {fmt % args}\n")

    def _send_json(self, code: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        if not AUTH_TOKEN:
            return True
        header = (self.headers.get("Authorization") or "").strip()
        if header.lower().startswith("bearer "):
            provided = header[7:].strip()
            if hmac.compare_digest(provided, AUTH_TOKEN):
                return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        return False

    def _read_json_body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 262_144:
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "version": VERSION, "authRequired": bool(AUTH_TOKEN)},
            )
            return

        if not self._check_auth():
            return

        if path == "/projects":
            self._send_json(
                HTTPStatus.OK,
                {"projects": _list_projects(), "defaultProject": _resolve_default_project()},
            )
            return

        if path == "/models":
            self._send_json(HTTPStatus.OK, {"models": _recent_models()})
            return

        if path == "/threads":
            project_filter = (qs.get("project") or ["all"])[0]
            try:
                limit = max(1, min(100, int((qs.get("limit") or ["40"])[0])))
            except ValueError:
                limit = 40
            threads = _list_threads(project_filter, limit)
            self._send_json(
                HTTPStatus.OK,
                {"threads": threads, "defaultProject": _resolve_default_project()},
            )
            return

        if path.startswith("/threads/"):
            thread_id = unquote(path[len("/threads/") :])
            if not thread_id or "/" in thread_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid thread id"})
                return
            try:
                messages = max(1, min(100, int((qs.get("messages") or ["25"])[0])))
            except ValueError:
                messages = 25
            order = (qs.get("order") or ["newest"])[0]
            if order not in ("newest", "oldest"):
                order = "newest"
            show_work = (qs.get("work") or ["0"])[0] in ("1", "true", "yes")

            rc, out, err = _run_t3(["thread", "show", "--messages", str(messages), "--json", thread_id])
            if rc != 0:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": (err or out or "t3 thread show failed").strip()},
                )
                return
            try:
                detail = json.loads(out)
            except json.JSONDecodeError:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": "invalid JSON from t3 thread show"})
                return

            detail["pendingRequests"] = _pending_requests_for_thread(thread_id)
            detail["activity"] = _thread_activity(thread_id)
            detail["showWork"] = show_work
            detail["einkText"] = _format_thread_eink(detail, order=order, show_work=show_work)
            detail["einkHtml"] = _format_thread_eink_html(detail, order=order, show_work=show_work)
            detail["einkCss"] = _EINK_CSS
            self._send_json(HTTPStatus.OK, detail)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return

        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/threads":
            body = self._read_json_body()
            if not body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected JSON body"})
                return
            message = str(body.get("message") or "").strip()
            if not message:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "message is required"})
                return
            raw_project = str(body.get("project") or "").strip()
            project = raw_project if (raw_project and raw_project != "all") else _resolve_default_project()
            args = ["thread", "start", "--generate-title", "--json"]
            title = str(body.get("title") or "").strip()
            if title:
                args.extend(["--title", title])
            provider = str(body.get("provider") or "").strip()
            model = str(body.get("model") or "").strip()
            if not (provider and model):
                provider, model = _default_model_for_project(project)
            if provider and model:
                args.extend(["--provider", provider, "--model", model])
            args.extend([project, "-"])

            rc, out, err = _run_t3(args, stdin_text=message)
            if rc != 0:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": (err or out or "t3 thread start failed").strip()},
                )
                return
            try:
                data = json.loads(out)
                if isinstance(data, dict):
                    self._send_json(HTTPStatus.CREATED, {"ok": True, **data})
                    return
            except json.JSONDecodeError:
                pass
            m = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", out, re.I)
            self._send_json(
                HTTPStatus.CREATED,
                {"ok": True, "threadId": m.group(0) if m else "", "raw": out.strip()},
            )
            return

        if path.startswith("/threads/") and path.endswith("/send"):
            thread_id = unquote(path[len("/threads/") : -len("/send")])
            if not thread_id or "/" in thread_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid thread id"})
                return
            body = self._read_json_body()
            if not body:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected JSON body"})
                return
            message = str(body.get("message") or "").strip()
            if not message:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "message is required"})
                return

            rc, out, err = _run_t3(["thread", "send", "--json", thread_id, "-"], stdin_text=message)
            if rc != 0:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": (err or out or "t3 thread send failed").strip()},
                )
                return
            try:
                data = json.loads(out)
                if isinstance(data, dict):
                    self._send_json(HTTPStatus.OK, {"ok": True, **data})
                    return
            except json.JSONDecodeError:
                pass
            self._send_json(HTTPStatus.OK, {"ok": True, "threadId": thread_id, "raw": out.strip()})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def main() -> None:
    global T3_BIN, T3_DB, T3_SETTINGS, T3_DEFAULT_PROJECT, AUTH_TOKEN

    parser = argparse.ArgumentParser(description="KOReader T3 Code REST bridge")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument("--t3-bin", default=T3_BIN, help="Path to the t3 CLI binary")
    parser.add_argument("--t3-db", default=T3_DB, help="Path to T3 Code's statev2.sqlite")
    parser.add_argument("--t3-settings", default=T3_SETTINGS, help="Path to T3 Code's settings.json")
    parser.add_argument("--default-project", default=T3_DEFAULT_PROJECT, help="Fallback workspace path for new threads")
    parser.add_argument("--token", default=AUTH_TOKEN, help="Optional Bearer token required on API requests")
    args = parser.parse_args()

    T3_BIN = args.t3_bin
    T3_DB = args.t3_db
    T3_SETTINGS = args.t3_settings
    T3_DEFAULT_PROJECT = args.default_project.strip()
    AUTH_TOKEN = args.token.strip()

    srv = ThreadingHTTPServer((args.host, args.port), T3BridgeHandler)
    auth_note = " (bearer auth enabled)" if AUTH_TOKEN else " (no auth token set)"
    sys.stderr.write(f"[koreader-t3] listening on http://{args.host}:{args.port}{auth_note}\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
