"""The proactive pulse: run by a Hermes cron job (no_agent=True), prints what is due.

Hermes cron delivers this script's stdout verbatim to the job's `deliver` target; empty stdout
sends nothing. So the pulse is cheap (no LLM), deterministic, and keeps working when the model is
down. Anything that needs reasoning (the daily brief) belongs in a separate agent-mode cron job.

Every item it sends ends with the goal it serves, and is logged as a `pulse.*` event whose `ref`
names the row that caused it, which is what `/ha why` reads back.

Invoked through the shim the plugin installs at <HERMES_HOME>/scripts/hyperactive_pulse.py.
`brief()` is the other entry point: the data for the daily brief, printed by a second shim as the
pre-run script of an agent-mode cron job. It changes nothing; empty output skips the model call.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

try:
    from . import hands, jobs, memory, records, store
except ImportError:  # loaded as a top-level module by the cron shim
    import hands  # type: ignore[no-redef]
    import jobs  # type: ignore[no-redef]
    import memory  # type: ignore[no-redef]
    import records  # type: ignore[no-redef]
    import store  # type: ignore[no-redef]

DEFAULTS = {"quiet_hours": "", "card_timeout": "1h", "stale_after": "3d", "max_items": 5, "max_messages_per_day": 4,
            "timezone": "", "review_at": "21:00", "weekly_review_day": "sun"}
FYI_GRACE = timedelta(hours=24)  # an fyi item waits for a brief or review this long, then the pulse sends it
STAKES_REASON = {"money": "It involves money", "public": "It's public",
                 "irreversible": "It can't be undone"}


def load_settings(data_dir: Path) -> dict:
    f = data_dir / "pulse.json"
    try:
        saved = json.loads(f.read_text()) if f.exists() else {}
    except ValueError:
        saved = {}
    cfg = {**DEFAULTS, **{k: v for k, v in saved.items() if v not in (None, "")}}
    store.set_timezone(cfg["timezone"])  # Hermes's timezone, written by the plugin
    return cfg


def in_quiet_hours(spec: str, at: datetime) -> bool:
    """spec like '22:00-07:00' (local time, may wrap midnight). Empty = never quiet."""
    if not spec or "-" not in spec:
        return False
    start_s, end_s = (s.strip() for s in spec.split("-", 1))
    start, end = time.fromisoformat(start_s), time.fromisoformat(end_s)
    t = store.local(at).time()
    return start <= t < end if start < end else (t >= start or t < end)


def messages_today(conn, at: datetime) -> int:
    """Messages the pulse sent on `at`'s local day: one per pulse run that logged an event, however many items it held."""
    day = store.local(at).date()
    since = store.iso(at - timedelta(hours=36))
    stamps = {r[0] for r in conn.execute("SELECT at FROM events WHERE kind LIKE 'pulse.%' AND at>=?", (since,))}
    return sum(1 for s in stamps if store.local(store.parse_iso(s)).date() == day)


def span(td: timedelta) -> str:
    """timedelta -> '1h', '4 days', '3 min'."""
    s = int(td.total_seconds())
    if s >= 2 * 86400:
        return f"{s // 86400} days"
    if s >= 3600:
        return f"{s // 3600}h" if s % 3600 == 0 else f"{s / 3600:.1f}h"
    return f"{max(1, s // 60)} min"


def either(options: list[str]) -> str:
    """['yes', 'no'] -> 'yes or no'; ['a', 'b', 'c'] -> 'a, b or c'."""
    return options[0] if len(options) == 1 else f"{', '.join(options[:-1])} or {options[-1]}"


def _card_text(card: dict, step: str, timeout: timedelta, result: str = "") -> str:
    q, rec, opts = card["question"], card["recommended"], " / ".join(card["options"])
    low = card["stakes"] == "low"
    reason = STAKES_REASON.get(card["stakes"], "")
    if step == "ask":
        tail = (f"I'd go with {rec}. If I don't hear back, I'll do that in {span(2 * timeout)}." if low
                else f"I'd go with {rec}, but it's yours to decide. {reason}.")
        return f"{q}  {opts}\n{tail}\nReply {either(card['options'])}."
    if step == "reask":
        tail = (f"Still no answer. I'll go with {rec} in {span(timeout)}." if low
                else f"{reason}, so it waits for you.")
        return f"Still open: {q}  {opts}\n{tail}"
    if step == "apply":
        return f"No reply on \"{q}\", so I went with {rec}" + (f": {result}." if result else ".")
    return (f"\"{q}\" is still open. {reason}, so I won't decide it for you.\n"
            f"Reply {either(card['options'])} when you're ready.")


def _housekeeping(conn, at: datetime) -> None:
    """Every pulse, quiet hours or not: notice ended background jobs; once a day: let weak memories fade."""
    try:
        jobs.poll(conn, hands.SSHRunner(), at)
    except Exception as exc:  # never let a device problem stop the pulse
        print(f"hyperactive: job poll failed: {exc}", file=sys.stderr)
    day = store.local(at).date().isoformat()
    if not conn.execute("SELECT 1 FROM events WHERE kind='maint' AND detail=?", (day,)).fetchone():
        memory.maintain(conn, at)
        store.log(conn, "maint", None, day, "", at=at)
        conn.commit()


def run(data_dir: Path, at: datetime | None = None) -> str:
    at = at or store.now()
    cfg = load_settings(data_dir)
    timeout = store.parse_duration(cfg["card_timeout"])
    stale_after = store.parse_duration(cfg["stale_after"])
    cap = max(1, int(cfg["max_items"]))
    stamp = store.iso(at)
    conn = store.connect(data_dir / "hyperactive.db")
    out: list[str] = []

    def emit(kind: str, goal_id, ref: str, text: str, extra: str = "") -> None:
        out.append(f"{text}\n{store.goal_line(conn, goal_id, extra)}")
        store.log(conn, f"pulse.{kind}", goal_id, text, ref, at=at)

    def send_followup(f) -> None:
        conn.execute("UPDATE followups SET status='sent', sent_at=? WHERE id=?", (stamp, f["id"]))
        emit(f["kind"], f["goal_id"], f"followup:{f['id']}", ("Urgent: " if f["priority"] == "urgent" else "") + f["text"])

    try:
        _housekeeping(conn, at)
        due = [f for f in store.pending_followups(conn) if store.parse_iso(f["due_at"]) <= at]
        daily = int(cfg["max_messages_per_day"])
        held = in_quiet_hours(cfg["quiet_hours"], at) or (daily > 0 and messages_today(conn, at) >= daily)
        # Urgent items go out even in quiet hours and past the daily cap; nothing else does.
        for f in [f for f in due if f["priority"] == "urgent"][:cap]:
            send_followup(f)
        if held:
            conn.commit()
            return "\n\n".join(out)  # the rest is deferred, not dropped: it stays due
        # 1. Tap cards: decisions waiting on the person come first.
        for card in store.open_cards(conn):
            if len(out) >= cap:
                break
            step = store.card_action(card, at, timeout)
            if step == "wait":
                continue
            result = ""
            if step == "ask":
                conn.execute("UPDATE cards SET asked_at=? WHERE id=?", (stamp, card["id"]))
            elif step == "reask":
                conn.execute("UPDATE cards SET reasked_at=? WHERE id=?", (stamp, card["id"]))
            elif step == "apply":
                result = store.answer_card(conn, card["id"], card["recommended"], by="timeout", at=at)["result"]
            elif step == "hold":
                conn.execute("UPDATE cards SET held_at=? WHERE id=?", (stamp, card["id"]))
            emit(f"card.{step}", card["goal_id"], f"card:{card['id']}",
                 _card_text(card, step, timeout, result), f"card {card['id']}")

        # 2. Commitments that came due, both directions.
        for c in store.commitments(conn):
            if len(out) >= cap:
                break
            if not c["due_at"] or c["notified_at"] or store.parse_iso(c["due_at"]) > at:
                continue
            due_s = store.local_time(c["due_at"], at=at)
            text = (f"You owe {c['person']}: {c['what']} (due {due_s}). Done already? Just tell me."
                    if c["direction"] == "i_owe" else
                    f"{c['person']} owes you: {c['what']} (due {due_s}). Want a short nudge drafted?")
            conn.execute("UPDATE commitments SET notified_at=? WHERE id=?", (stamp, c["id"]))
            emit("commit", c["goal_id"], f"commit:{c['id']}", text)

        # 3. Calendar: one reminder before each planned entry.
        for e in conn.execute("SELECT * FROM calendar WHERE status='planned' AND reminded_at IS NULL AND remind_min>0 "
                              "AND starts_at>? ORDER BY starts_at", (store.iso(at - timedelta(minutes=10)),)).fetchall():
            if len(out) >= cap:
                break
            starts = store.parse_iso(e["starts_at"])
            if starts - timedelta(minutes=e["remind_min"]) > at:
                break  # ordered by start
            conn.execute("UPDATE calendar SET reminded_at=? WHERE id=?", (stamp, e["id"]))
            mins = max(0, int((starts - at).total_seconds() // 60))
            emit("event", e["goal_id"] or store.inbox_goal(conn), f"event:{e['id']}",
                 f"{'Now' if mins <= 1 else f'In {span(starts - at)}'}: {records.event_line(records.event(conn, e['id']), at)}"
                 + (f"\n{e['notes']}" if e["notes"] else ""))

        # 4. Decisions whose review date arrived.
        for d in conn.execute("SELECT * FROM decisions WHERE status='open' AND review_at IS NOT NULL "
                              "AND review_at<=? AND notified_at IS NULL ORDER BY review_at", (stamp,)).fetchall():
            if len(out) >= cap:
                break
            why = f" because {d['rationale']}" if d["rationale"] else ""
            made = store.local_time(d["created_at"], at=at)
            text = (f"Review time. On {made} you decided \"{d['title']}\": {d['choice'] or '(no choice noted)'}{why}.\n"
                    f"Still right? /ha decision {d['id']} keep, or tell me what changed.")
            conn.execute("UPDATE decisions SET notified_at=? WHERE id=?", (stamp, d["id"]))
            emit("decision", d["goal_id"], f"decision:{d['id']}", text)

        # 5. The user's own tasks that came due (the assistant's own wake it instead: see wake()).
        for t in conn.execute("SELECT * FROM tasks WHERE status='open' AND owner='user' AND due_at IS NOT NULL "
                              "AND due_at<=? AND notified_at IS NULL ORDER BY due_at", (stamp,)).fetchall():
            if len(out) >= cap:
                break
            conn.execute("UPDATE tasks SET notified_at=? WHERE id=?", (stamp, t["id"]))
            emit("task", t["goal_id"], f"task:{t['id']}",
                 f"Due {store.local_time(t['due_at'], at=at)}: {t['title']}. Done? Tell me, or when to move it to.")

        # 6. Follow-ups, reminders and nudges the agent scheduled. fyi ones wait for a brief or review.
        for f in due:
            if len(out) >= cap:
                break
            if f["priority"] == "urgent" or (f["priority"] == "fyi" and at - store.parse_iso(f["due_at"]) < FYI_GRACE):
                continue
            send_followup(f)

        # 7. At most one stale goal per pulse: a nudge, not a nag.
        for g in store.stale_goals(conn, at, stale_after)[:1]:
            if len(out) >= cap:
                break
            still = span(at - store.parse_iso(g["last_moved_at"]))
            conn.execute("UPDATE goals SET nudged_at=? WHERE id=?", (stamp, g["id"]))
            emit("stale", g["id"], f"goal:{g['id']}",
                 f"\"{g['title']}\" hasn't moved in {still}. Still on? Tell me the next step, or that it's done.")

        conn.commit()
        return "\n\n".join(out)
    finally:
        conn.close()


# --- /ha why --------------------------------------------------------------------------------

def _cause(conn, ref: str, kind: str) -> str:
    table, _, rid = (ref or "").partition(":")
    rid = int(rid) if rid.isdigit() else 0
    if table == "followup":
        f = store.get_followup(conn, rid)
        return (f"follow-up #{rid}, scheduled {store.local_time(f['created_at'])} for "
                f"{store.local_time(f['due_at'])}, came due" if f else f"follow-up #{rid}")
    if table == "card":
        c = store.get_card(conn, rid)
        if not c:
            return f"card #{rid}"
        step = kind.rsplit(".", 1)[-1]
        detail = {"ask": "was due to be asked", "reask": "got no answer, so I asked once more",
                  "apply": "got no answer twice and is low stakes, so I applied the recommendation",
                  "hold": f"got no answer twice, but it's a {c['stakes']} call, so it stays with you"}
        return f"card {rid} {detail.get(step, step)}"
    if table == "commit":
        c = conn.execute("SELECT c.*, p.name AS person FROM commitments c LEFT JOIN people p ON p.id=c.person_id "
                         "WHERE c.id=?", (rid,)).fetchone()
        return (f"commitment #{rid} ({store.commitment_text(dict(c))}) was due "
                f"{store.local_time(c['due_at'])}" if c else f"commitment #{rid}")
    if table == "decision":
        d = conn.execute("SELECT * FROM decisions WHERE id=?", (rid,)).fetchone()
        return (f"decision #{rid} \"{d['title']}\" reached its review date" if d else f"decision #{rid}")
    if table == "task":
        t = conn.execute("SELECT * FROM tasks WHERE id=?", (rid,)).fetchone()
        return f"task #{rid} \"{t['title']}\" came due" if t else f"task #{rid}"
    if table == "event":
        e = conn.execute("SELECT * FROM calendar WHERE id=?", (rid,)).fetchone()
        return (f"calendar entry #{rid} \"{e['title']}\" starts {store.local_time(e['starts_at'])}, "
                f"reminder {e['remind_min']} min before" if e else f"calendar entry #{rid}")
    if table == "goal":
        g = store.get_goal(conn, rid)
        return (f"goal #{rid} had not moved since {store.local_time(g['last_moved_at'])}" if g else f"goal #{rid}")
    return kind


def explain(conn, event_id: int | None = None) -> str:
    """Why hyperactive sent something: the cause and the goal chain it serves.
    No id: the whole most recent pulse message."""
    if event_id is None:
        last = conn.execute("SELECT at FROM events WHERE kind LIKE 'pulse.%' ORDER BY id DESC LIMIT 1").fetchone()
        if last is None:
            return "hyperactive hasn't messaged you yet."
        rows = conn.execute("SELECT * FROM events WHERE kind LIKE 'pulse.%' AND at=? ORDER BY id",
                            (last["at"],)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchall()
        if not rows:
            return f"no event #{event_id}"
    blocks = []
    for e in rows:
        chain = " < ".join(f"{g['title']} ({g['horizon']})" for g in store.goal_chain(conn, e["goal_id"]))
        sent = (e["detail"] or "").splitlines()[0]
        blocks.append(f"{store.local_time(e['at'])} (event {e['id']})\n"
                      f"  sent: {sent[:90] + '...' if len(sent) > 90 else sent}\n"
                      f"  why:  {_cause(conn, e['ref'], e['kind'])}\n"
                      f"  goal: {chain or 'none (inbox)'}")
    return "\n\n".join(blocks)


# --- the daily brief, the wake-up and the reviews: data for agent-mode cron jobs ---------------

def _goal_label(conn, gid) -> str:
    chain = store.goal_chain(conn, gid)
    return f"goal #{gid} {chain[0]['title']}" if chain else "inbox"


def _fyi(conn, at: datetime) -> list[str]:
    """Due fyi items, marked sent: a brief or review carries them instead of a ping of their own."""
    rows = [f for f in store.pending_followups(conn) if f["priority"] == "fyi" and store.parse_iso(f["due_at"]) <= at]
    for f in rows:
        conn.execute("UPDATE followups SET status='sent', sent_at=? WHERE id=?", (store.iso(at), f["id"]))
        store.log(conn, "digest.fyi", f["goal_id"], f["text"], f"followup:{f['id']}", at=at)
    conn.commit()
    return [f"- {f['text']} [{_goal_label(conn, f['goal_id'])}]" for f in rows]


def _people_lines(conn, at: datetime, within_days: int = 7) -> list[str]:
    lines = []
    for b in records.upcoming_birthdays(conn, at, within_days):
        when = "today" if b["in_days"] == 0 else "tomorrow" if b["in_days"] == 1 else f"in {b['in_days']} days ({b['date']})"
        lines.append(f"- {b['name']}'s birthday is {when}" + (f", turning {b['turns']}" if b["turns"] else ""))
    for p in records.overdue_contacts(conn, at)[:3]:
        since = f"{p['days_since']} days ago" if p["days_since"] is not None else "never logged"
        lines.append(f"- {p['name']} ({p['relation'] or 'contact'}): wants contact every {p['contact_every_days']} days, "
                     f"last {since}")
    return lines


def _day_sections(conn, at: datetime, day_start: datetime, day_end: datetime) -> list[tuple[str, list[str]]]:
    return [
        ("Calendar", [f"- {records.event_line(e, at)}" for e in records.events_between(conn, day_start, day_end)]),
        ("Tasks due or overdue", [f"- {records.task_line(t)} [{_goal_label(conn, t['goal_id'])}]"
                                  for t in records.tasks(conn) if t["due_at"]
                                  and store.parse_iso(t["due_at"]) <= day_end]),
    ]


def _render(title: str, at: datetime, sections) -> str:
    if not any(lines for _, lines in sections):
        return ""
    body = [f"{name}:\n" + "\n".join(lines) for name, lines in sections if lines]
    when = store.local(at)
    return f"{title} for {when:%A %b} {when.day}, {when:%H:%M}\n\n" + "\n\n".join(body)


def brief(data_dir: Path, at: datetime | None = None) -> str:
    """Facts for the daily brief. The agent-mode brief job gets this as its script output and writes
    the prose (skill hyperactive:brief). Empty when nothing is active, which makes Hermes skip the
    model call entirely. Only side effect: due fyi items are handed over (marked sent)."""
    at = at or store.now()
    cfg = load_settings(data_dir)
    stale_after = store.parse_duration(cfg["stale_after"])
    local = store.local(at)
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_of_day = local.replace(hour=23, minute=59, second=59, microsecond=0)
    conn = store.connect(data_dir / "hyperactive.db")
    try:
        def goal(gid) -> str:
            return _goal_label(conn, gid)

        sections: list[tuple[str, list[str]]] = []
        att = store.attention(conn, at)
        sections.append(("Waiting on the user (tap cards)", [
            f"- card {c['id']}: {c['question']} ({' / '.join(c['options'])}; recommended {c['recommended']}, "
            f"{c['stakes']} stakes) [{goal(c['goal_id'])}]" for c in att["cards"]]))
        sections += _day_sections(conn, at, day_start, end_of_day)
        sections.append(("Scheduled check-ins today", [
            f"- {store.local_time(f['due_at'], at=at)} {f['kind']}: {f['text']} [{goal(f['goal_id'])}]"
            for f in store.pending_followups(conn)
            if store.parse_iso(f["due_at"]) <= end_of_day and f["priority"] != "fyi"]))
        sections.append(("Promises due within a day or overdue", [
            f"- {store.commitment_text(c)}: "
            f"{'overdue since' if store.parse_iso(c['due_at']) <= at else 'due'} "
            f"{store.local_time(c['due_at'], at=at)} [{goal(c['goal_id'])}]" for c in att["commitments"]]))
        sections.append(("Decisions up for review", [
            f"- \"{d['title']}\": {d['choice']} [{goal(d['goal_id'])}]" for d in att["decisions"]]))
        sections.append(("People", _people_lines(conn, at)))
        sections.append(("Stalled goals", [
            f"- #{g['id']} {g['title']} ({g['horizon']}): no movement since "
            f"{store.local_time(g['last_moved_at'], at=at)}"
            for g in store.stale_goals(conn, at, stale_after, include_nudged=True)[:3]]))
        week = conn.execute("SELECT * FROM goals WHERE status='active' AND horizon='week' "
                            "ORDER BY last_moved_at DESC LIMIT 6").fetchall()
        sections.append(("Active week goals", [
            f"- #{g['id']} {g['title']}" + (f" (under {store.goal_chain(conn, g['id'])[1]['title']})"
                                             if len(store.goal_chain(conn, g["id"])) > 1 else "")
            for g in week]))
        if not any(lines for _, lines in sections):
            return ""
        sections.append(("FYI (no message of their own)", _fyi(conn, at)))
        return _render("hyperactive data", at, sections)
    finally:
        conn.close()


def _review_due(conn, cfg: dict, at: datetime) -> str | None:
    """'evening' or 'weekly' when the review time has come today and it hasn't run yet; else None."""
    spec = (cfg.get("review_at") or "").strip()
    if not spec:
        return None
    try:
        t = time.fromisoformat(spec)
    except ValueError:
        return None
    local = store.local(at)
    when = local.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if not (when <= local < when + timedelta(hours=3)):
        return None
    day = local.date().isoformat()
    if conn.execute("SELECT 1 FROM events WHERE kind LIKE 'review.%' AND detail=?", (day,)).fetchone():
        return None
    weekly = (cfg.get("weekly_review_day") or "").strip().lower()[:3]
    return "weekly" if weekly and local.strftime("%a").lower() == weekly else "evening"


def _moved_since(conn, since: datetime) -> list[str]:
    labels = {"task.done": "done", "commit.done": "kept a promise", "card.answered": "answered a card",
              "card.applied": "card applied", "decision.add": "decided", "decision.keep": "kept a decision",
              "decision.revise": "revised a decision", "goal.done": "goal done", "goal.add": "new goal",
              "job.done": "background job finished", "person.contact": "talked to"}
    out = []
    for e in conn.execute("SELECT * FROM events WHERE at>=? ORDER BY id", (store.iso(since),)):
        if e["kind"] in labels:
            out.append(f"- {labels[e['kind']]}: {(e['detail'] or '')[:100]}"
                       + (f" [{_goal_label(conn, e['goal_id'])}]" if e["goal_id"] else ""))
    return out[-15:]


def _review(conn, kind: str, cfg: dict, at: datetime) -> list[tuple[str, list[str]]]:
    local = store.local(at)
    tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == "evening":
        since = local.replace(hour=0, minute=0, second=0, microsecond=0)
        sections = [("Moved today", _moved_since(conn, since))]
        sections += [(f"{name}, through tomorrow", lines) for name, lines in
                     _day_sections(conn, at, local, tomorrow + timedelta(days=1))]
        sections.append(("Open cards", [f"- card {c['id']}: {c['question']} ({c['stakes']} stakes)"
                                        for c in store.open_cards(conn, asked_only=True)]))
        sections.append(("People", _people_lines(conn, at, within_days=2)))
        return sections
    since = local - timedelta(days=7)
    stale_after = store.parse_duration(cfg["stale_after"])
    moved = conn.execute("SELECT * FROM goals WHERE status='active' AND horizon IN ('week','quarter') "
                         "AND last_moved_at>=? AND title<>?", (store.iso(since), store.INBOX)).fetchall()
    sections = [
        ("This week", _moved_since(conn, since)),
        ("Goals that moved", [f"- #{g['id']} {g['title']} ({g['horizon']})" for g in moved]),
        ("Goals that stalled", [f"- #{g['id']} {g['title']} ({g['horizon']})"
                                for g in store.stale_goals(conn, at, stale_after, include_nudged=True)[:5]]),
        ("Promises open", [f"- {store.commitment_text(c)}" + (f", due {store.local_time(c['due_at'], at=at)}"
                                                              if c["due_at"] else "") for c in store.commitments(conn)][:8]),
        ("Decisions to review in the next 7 days", [
            f"- \"{d['title']}\": {d['choice']}, review {store.local_time(d['review_at'], at=at)}" for d in conn.execute(
                "SELECT * FROM decisions WHERE status='open' AND review_at IS NOT NULL AND review_at<=? ORDER BY review_at",
                (store.iso(at + timedelta(days=7)),))]),
        ("Next 7 days", [f"- {records.event_line(e, at)}" for e in
                         records.events_between(conn, at, at + timedelta(days=7))]),
        ("People", _people_lines(conn, at, within_days=14)),
        ("Year and quarter goals (to pick next week's from)", [
            f"- #{g['id']} {g['title']} ({g['horizon']})" for g in conn.execute(
                "SELECT * FROM goals WHERE status='active' AND horizon IN ('year','quarter') ORDER BY horizon, id")]),
    ]
    return sections


def wake(data_dir: Path, at: datetime | None = None) -> str:
    """Script output for the agent-mode wake job, run every pulse. Prints only when there is
    something for the model to think about: background jobs that ended, the assistant's own tasks
    that came due, or the evening / weekly review. Empty output skips the model call. Quiet hours
    hold all of it."""
    at = at or store.now()
    cfg = load_settings(data_dir)
    if in_quiet_hours(cfg["quiet_hours"], at):
        return ""
    conn = store.connect(data_dir / "hyperactive.db")
    try:
        parts: list[str] = []
        ended = jobs.unreported(conn)
        if ended:
            lines = []
            for j in ended:
                ran = span(store.parse_iso(j["ended_at"]) - store.parse_iso(j["started_at"])) if j["ended_at"] else "?"
                tail = (j["tail"] or "").strip()[-1500:]
                lines.append(f"- job {j['id']} \"{j['title']}\" on {j['where']}: {j['status']}, exit "
                             f"{j['exit_code'] if j['exit_code'] is not None else 'unknown'}, ran {ran}"
                             + (f" [{_goal_label(conn, j['goal_id'])}]" if j["goal_id"] else "")
                             + f"\n  command: {j['command'][:200]}\n  log tail:\n"
                             + ("\n".join("    " + x for x in tail.splitlines()[-25:]) or "    (empty)"))
            parts.append("Background jobs that ended:\n" + "\n".join(lines))
            jobs.mark_reported(conn, [j["id"] for j in ended])
        mine = [t for t in records.tasks(conn, owner="assistant", status=("open",))
                if t["due_at"] and store.parse_iso(t["due_at"]) <= at and not t["woke_at"]]
        if mine:
            parts.append("Your own tasks (owner: assistant) that are due:\n" + "\n".join(
                f"- {records.task_line(t)} [{_goal_label(conn, t['goal_id'])}]"
                + (f"\n  notes: {t['notes'][:300]}" if t["notes"] else "") for t in mine))
            for t in mine:
                conn.execute("UPDATE tasks SET woke_at=? WHERE id=?", (store.iso(at), t["id"]))
        review = _review_due(conn, cfg, at)
        if review:
            text = _render(f"{review.capitalize()} review", at,
                           _review(conn, review, cfg, at) + [("FYI (no message of their own)", _fyi(conn, at))])
            if text:
                parts.append(text)
            store.log(conn, f"review.{review}", None, store.local(at).date().isoformat(), "", at=at)
        conn.commit()
        if not parts:
            return ""
        head = (f"hyperactive wake-up, {store.local(at).strftime('%a %H:%M')}. Mode: "
                + ", ".join(m for m, on in (("jobs", bool(ended)), ("tasks", bool(mine)), (f"{review} review", bool(review)))
                            if on) + ". Follow the hyperactive:wake skill.")
        return head + "\n\n" + "\n\n".join(parts)
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    data_dir = Path(argv[1])
    text = {"brief": brief, "wake": wake}.get(argv[0], run)(data_dir)
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
