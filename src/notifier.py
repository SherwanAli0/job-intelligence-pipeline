"""
notifier.py - delivers scored job results via Gmail (HTML digest) and/or Notion.
"""

import html
import os
import re
import smtplib
from datetime import date, datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

# -- Gmail ----------------------------------------------------------------------

SCORE_COLOR = {
    "excellent": "#16a34a",   # green  85+
    "good":      "#2563eb",   # blue   70-84
    "decent":    "#d97706",   # amber  55-69
    "weak":      "#ea580c",   # orange 40-54
    "longshot":  "#71717a",   # gray   1-39
}

# A job posted this recently gets the 🔥 fresh badge - first-mover advantage,
# applications submitted within 24h convert ~4× better
FRESH_HOURS = 12


def _score_label(score: int) -> tuple[str, str]:
    """Map a 0-100 fit score to a label + colour for the digest table."""
    if score >= 85:
        return "Excellent", SCORE_COLOR["excellent"]
    if score >= 70:
        return "Good", SCORE_COLOR["good"]
    if score >= 55:
        return "Decent", SCORE_COLOR["decent"]
    if score >= 40:
        return "Weak", SCORE_COLOR["weak"]
    return "Long shot", SCORE_COLOR["longshot"]


def _hours_since(posted_at) -> float | None:
    """
    Return hours since the job was posted, or None if timestamp missing/bad.
    Accepts ISO 8601 strings, "YYYY-MM-DD HH:MM:SS", and "YYYY-MM-DD".
    """
    if posted_at is None:
        return None
    s = str(posted_at).strip()
    if not s or s.lower() in ("nan", "none", "nat"):
        return None
    try:
        # ISO 8601 (with or without Z, with or without microseconds)
        if "T" in s:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        elif " " in s and ":" in s:
            # "YYYY-MM-DD HH:MM:SS" - try parsing the first 19 characters
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        else:
            # Date-only "YYYY-MM-DD"
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return max(0.0, (now - dt).total_seconds() / 3600.0)
    except Exception:
        return None


def _freshness_badge(posted_at: str) -> str:
    """HTML snippet for the fresh-job indicator. Empty if not fresh or unknown."""
    hours = _hours_since(posted_at)
    if hours is None:
        return ""
    if hours <= FRESH_HOURS:
        # Truly fresh - 🔥 first-mover badge
        return (
            '<span style="background:#fef3c7;color:#b45309;padding:2px 8px;'
            'border-radius:10px;font-size:11px;font-weight:600;margin-left:6px;'
            f'">🔥 {int(hours)}h ago</span>'
        )
    if hours <= 48:
        # Still recent - quiet timestamp
        return (
            '<span style="color:#9ca3af;font-size:11px;margin-left:6px;">'
            f'{int(hours)}h ago</span>'
        )
    if hours <= 24 * 7:
        days = int(hours / 24)
        return (
            '<span style="color:#9ca3af;font-size:11px;margin-left:6px;">'
            f'{days}d ago</span>'
        )
    return ""


_EVIDENCE_COLORS = {"met": "#059669", "partial": "#d97706", "gap": "#b91c1c"}


def _evidence_html(j: dict) -> str:
    """Compact requirement table (met / partial / gap with source ids). Present
    only when the evidence layer attached matches. Every value is escaped: the
    requirement text comes from the job ad."""
    matches = j.get("evidence") or []
    if not matches:
        return ""
    rows = ""
    for m in matches[:6]:
        status = m.get("status") if m.get("status") in _EVIDENCE_COLORS else "gap"
        src = ", ".join(html.escape(str(e.get("id", ""))) for e in (m.get("evidence") or [])[:2]) or "none"
        rows += (
            f'<tr><td style="padding:1px 6px 1px 0;color:#374151;">{html.escape(str(m.get("requirement", ""))[:120])}</td>'
            f'<td style="padding:1px 6px;font-weight:700;color:{_EVIDENCE_COLORS[status]};">{status}</td>'
            f'<td style="padding:1px 0;color:#6b7280;">{src}</td></tr>'
        )
    return (
        '<div style="margin-top:5px;padding:6px 9px;background:#f0fdf4;border-radius:6px;'
        'border:1px solid #bbf7d0;font-size:11px;"><b style="color:#166534;">Requirements vs evidence</b>'
        f'<table style="border-collapse:collapse;margin-top:3px;font-size:11px;">{rows}</table></div>'
    )


def _by_hand_html(by_hand: list[dict] | None) -> str:
    """Roles the pipeline knows by title, place and link only, because their
    site refuses the page to a program. No score: the ad text was not read."""
    if not by_hand:
        return ""
    from html import escape
    shown = by_hand[:_BY_HAND_MAX]
    # A web-search row with too little text is listed here (main._web_rows_by_hand,
    # 2026-12-01) also when copies of the job were merged into it before the
    # filters, for example a German ad with its full text: their links follow
    # the row, so the readable copy is one click away (2026-12-02).
    # A link only when it is http(s), as in _also_html (2026-12-04).
    # A row let through because the same role was emailed before for another
    # town says so here too, as a scored row does (2026-12-04): web-search rows
    # whose page gives no ad text come to this list.
    def link(j):
        url, title = str(j.get("url") or ""), escape(str(j.get("title") or ""))
        if not url.lower().startswith("http"):
            return title
        return (f'<a href="{escape(url, quote=True)}" style="color:#1d4ed8;text-decoration:none;">'
                f'{title}</a>')
    # A row whose ad text could not be fetched in its last attempt says so
    # (2026-12-09, follow-up: main._body_retry_rows). A web-search or Brave row
    # whose page was not the ad says why, in its own note (2026-12-11, _hand_note).
    def text_note(j):
        note = str(j.get("_text_note") or j.get("_hand_note") or "")
        return (f'<br><span style="color:#6b7280;font-size:12px;">{escape(note)}</span>'
                if note else "")
    items = "".join(
        f'<div style="margin-top:4px;">&bull; {link(j)}'
        f' <span style="color:#6b7280;">{escape(str(j.get("company") or ""))}'
        f'{", " + escape(str(j.get("location") or "")) if j.get("location") else ""}</span>'
        f'{_also_html(j)}{_other_site_html(j)}{text_note(j)}</div>'
        for j in shown)
    # main.node_filter keeps the rest unseen, so the next email lists them.
    more = (f'<div style="margin-top:4px;color:#6b7280;">and {len(by_hand) - len(shown)} more '
            f'follow in the next emails</div>' if len(by_hand) > len(shown) else "")
    return (
        '<div style="background:#eff6ff;border:1px solid #bfdbfe;color:#1e3a8a;'
        'border-radius:8px;padding:10px 14px;margin:10px 28px 0;font-size:13px;">'
        '<b>To check by hand</b> <span style="color:#6b7280;">(the site does not let a program read '
        'these pages, so they have no score)</span>'
        f'{items}{more}</div>'
    )


_BY_HAND_MAX = 15

# Below this many characters of ad text a score rests on a snippet, and the
# row says so (2026-12-01). From 25 November to 1 December all 57 Adzuna rows
# the model judged had 290 to 500 characters and 21 of them were emailed; 3 of
# 215 LinkedIn rows were under 800, as were the web-search snippets.
# main._note_row records the length the model was shown as _scored_chars.
SHORT_TEXT_CHARS = 800


def _also_html(j: dict) -> str:
    """Where else the same job stands, and the other sites of one role, from
    the copies merged into it (main._merge_copies keeps them in _also and
    _also_places). Every value is escaped: it comes from the job boards."""
    also = [e for e in (j.get("_also") or []) if isinstance(e, dict)]
    places = [str(p) for p in (j.get("_also_places") or []) if p]
    if not also and not places:
        return ""
    links, named = [], {str(j.get("source") or "")}
    for e in also:
        src = str(e.get("source") or "")
        if not src or src in named:
            continue
        named.add(src)
        url = str(e.get("url") or "")
        links.append(f'<a href="{html.escape(url, quote=True)}" style="color:#6b7280;">{html.escape(src)}</a>'
                     if url.lower().startswith("http") else html.escape(src))
    parts = (["also on " + ", ".join(links)] if links else []) + (
        ["also in " + ", ".join(html.escape(p) for p in places)] if places else [])
    if not parts:
        return ""
    return f'<br><span style="color:#6b7280;font-size:12px;">Same job {" · ".join(parts)}</span>'


def _other_site_html(j: dict) -> str:
    """The same role was emailed before for another town (main.node_filter,
    2026-12-04): the row says so, with the earlier town and day. Escaped."""
    sites = [s for s in (j.get("_other_site") or []) if isinstance(s, dict) and s.get("towns")]
    if not sites:
        return ""
    parts = []
    for s in sites[:3]:
        day = str(s.get("date") or "")
        try:
            day = date.fromisoformat(day).strftime("%d %b %Y").lstrip("0")
        except ValueError:
            pass
        parts.append(f"{html.escape(str(s['towns']))}" + (f" ({html.escape(day)})" if day else ""))
    return ('<br><span style="color:#6b7280;font-size:12px;">Same role emailed before for another site: '
            + "; ".join(parts) + "</span>")


_NOTES_SHOWN = 8              # plain facts about the run, in grey under the warnings


def _build_html(jobs: list[dict], warnings: list[str] | None = None,
                notes: list[str] | None = None, by_hand: list[dict] | None = None) -> str:
    today = date.today().strftime("%d %b %Y")

    # T1d: pipeline-health warnings (e.g. a job source silently dead for
    # several runs) render as a red banner so problems surface in the inbox,
    # not just in expiring CI logs.
    warn_html = ""
    if warnings:
        # Escaped: since 2026-12-01 a warning can carry the title and company
        # of a job ad (main.node_score names jobs left without a score).
        items = "".join(f"<div>⚠️ {html.escape(str(w), quote=False)}</div>" for w in warnings[:5])
        # The banner shows five. Several checks now put their line first (jobs
        # without a score, a missed run), so the rest are counted, not dropped
        # without a word (2026-12-02).
        if len(warnings) > 5:
            more = len(warnings) - 5
            items += (f"<div>... and {more} more warning{'' if more == 1 else 's'}: "
                      "they are in the run log and in this run's line of run_stats.jsonl.</div>")
        warn_html = (
            f'<div style="background:#fef2f2;border:1px solid #fecaca;color:#991b1b;'
            f'border-radius:8px;padding:10px 14px;margin:16px 28px 0;font-size:13px;">'
            f'<b>Pipeline health</b>{items}</div>'
        )
    # Plain facts about this run (which sources were checked), in grey. Not
    # warnings: they are the proof that a quiet day was a checked day.
    # Five since 2026-12-04: a run every two hours already has four, and the
    # web-search line is the fifth. Eight since 2026-12-28: how much of LinkedIn, Indeed
    # and the Bundesagentur was read, and on Mondays the check from outside.
    if notes:
        # Escaped like everything else that comes from a board (2026-12-04).
        items = "".join(f"<div>{html.escape(str(n), quote=False)}</div>" for n in notes[:_NOTES_SHOWN])
        warn_html += (
            f'<div style="background:#f9fafb;border:1px solid #e5e7eb;color:#4b5563;'
            f'border-radius:8px;padding:8px 14px;margin:10px 28px 0;font-size:12px;">'
            f'{items}</div>'
        )

    warn_html += _by_hand_html(by_hand)

    # Sort jobs so that fresh ones bubble to the top within their score band
    def _sort_key(j):
        h = _hours_since(j.get("posted_at", ""))
        # primary: work mode / belt (remote, near Bonn, rest of Germany -
        # 2026-09-07), then score (desc), then fresher first (None → far past)
        fresh_rank = h if h is not None else 1e9
        return (j.get("_where_rank", 3), -j.get("score", 0), fresh_rank)
    jobs = sorted(jobs, key=_sort_key)

    # Near misses (35-44, flagged by main.py) render in their own dimmed
    # section below the main table, so the score cutoff stops hiding jobs.
    main_jobs = [j for j in jobs if not j.get("near_miss")]
    near_jobs = [j for j in jobs if j.get("near_miss")]

    rows = ""
    near_rows = ""
    fresh_count = 0
    for j in jobs:
        label, color = _score_label(j["score"])
        badge = _freshness_badge(j.get("posted_at", ""))
        if "🔥" in badge:
            fresh_count += 1

        # -- Enrichment extras (all additive; render only when present) --------
        # Direct-apply link: apply at the company's own ATS, not the board relay.
        # Every value below comes from a job board or the model's answer and is
        # escaped; a link is a link only when it is http(s) (2026-12-04: title,
        # company, place, reason, salary and contact went in as they were).
        esc = lambda value: html.escape(str(value or ""))              # noqa: E731
        apply_url = str(j.get("apply_url") or "").strip()
        apply_html = (
            f' &nbsp;<a href="{html.escape(apply_url, quote=True)}" style="color:#16a34a;font-size:12px;'
            f'font-weight:600;text-decoration:none;">⚡ apply direct</a>'
        ) if apply_url and apply_url.lower().startswith("http") else ""

        # Salary band
        salary = str(j.get("salary") or "").strip()
        salary_html = (
            f'<span style="color:#059669;font-size:12px;"> · 💶 {esc(salary)}</span>'
        ) if salary else ""

        # Named contact / email / phone pulled from the ad body
        contact = str(j.get("contact") or "").strip()
        contact_html = (
            f'<br><span style="color:#0369a1;font-size:12px;">📇 {esc(contact)}</span>'
        ) if contact else ""

        # Keyword-gap tailoring hint
        mk = j.get("missing_keywords") or []
        hint = esc(str(j.get("cv_hint") or "").strip())
        tailor_html = ""
        if mk or hint:
            kw = ", ".join(esc(x) for x in mk[:8])
            kw_line = (f'<b>Tailor \u2014 add/emphasise:</b> {kw}' if kw else "")
            hint_line = (f'<br>{hint}' if hint else "")
            tailor_html = (
                f'<div style="margin-top:5px;padding:6px 9px;background:#fffbeb;'
                f'border-radius:6px;border:1px solid #fde68a;color:#92400e;'
                f'font-size:12px;">✍️ {kw_line}{hint_line}</div>'
            )

        # B4: Application Kit - pre-drafted screening-question answers
        kit = j.get("app_kit") or []
        kit_html = ""
        if kit:
            qa = "".join(
                f'<div style="margin-top:4px;"><b style="color:#3730a3;">Q: {esc(x.get("q"))}</b>'
                f'<br><span style="color:#4b5563;">A: {esc(x.get("a"))}</span></div>'
                for x in kit[:6] if isinstance(x, dict)
            )
            kit_html = (
                f'<div style="margin-top:5px;padding:6px 9px;background:#eef2ff;'
                f'border-radius:6px;border:1px solid #c7d2fe;color:#3730a3;font-size:12px;">'
                f'📝 Screening answers ready ({len(kit)}):{qa}</div>'
            )

        # Work mode + belt label (2026-09-07: Germany-wide, English-only
        # digest - the city and mode are what he decides on)
        where = j.get("_where") or ""
        where_html = ""
        if where:
            wcol = {"REMOTE": "#059669", "HYBRID": "#d97706"}.get(where, "#6b7280")
            wtxt = where + (" · near Bonn" if j.get("_belt")
                            else " · NRW" if j.get("_nrw") else "")
            if j.get("_relocate"):               # internships only, since 2026-11-11
                wtxt = "ON-SITE · RELOCATION"
            if j.get("_where_unknown"):
                wtxt = "LOCATION NOT STATED"     # kept for the scorer since 2026-11-11
            where_html = (
                f'<span style="background:{wcol};color:#fff;padding:1px 6px;'
                f'border-radius:8px;font-size:10px;font-weight:700;margin-right:6px;">{wtxt}</span>'
            )
        row_notes = _also_html(j) + _other_site_html(j)
        # Shown with the higher score of another copy of the job
        # (main._one_row_per_job); the reason below is this copy's own and can
        # name a cap under that score (2026-12-02).
        own = j.get("_own_score")
        if j.get("_score_from") and isinstance(own, int) and not isinstance(own, bool):
            row_notes += ('<br><span style="color:#6b7280;font-size:12px;">'
                          f'Score {html.escape(str(j.get("score")))} is that of its copy on '
                          f'{html.escape(str(j["_score_from"]))}; this copy got {own} for the reason below.</span>')
        if j.get("_german_ad"):                  # student roles only, since 2026-11-11
            where_html += (
                '<span style="background:#7c3aed;color:#fff;padding:1px 6px;'
                'border-radius:8px;font-size:10px;font-weight:700;margin-right:6px;">GERMAN AD</span>'
            )
            # ...whose text says German is not needed (2026-12-01; the wording
            # is found by evidence.german_not_required).
            if j.get("_german_optional"):
                where_html += (
                    '<span style="background:#059669;color:#fff;padding:1px 6px;'
                    'border-radius:8px;font-size:10px;font-weight:700;margin-right:6px;">GERMAN NOT REQUIRED</span>'
                )
                row_notes += ('<br><span style="color:#047857;font-size:12px;">German not required: &ldquo;'
                              f'{html.escape(str(j["_german_optional"]))}&rdquo;</span>')

        # Employment form (2026-10-14: full-time roles are in the pool)
        form = j.get("_form") or ""
        form_html = ""
        if form:
            fcol = {"full-time": "#1d4ed8", "part-time": "#7c3aed",
                    "internship": "#0891b2", "student": "#4b5563"}.get(form, "#4b5563")
            flabel = {"student": "working student"}.get(form, form)
            form_html = (
                f'<span style="background:{fcol};color:#fff;padding:1px 6px;'
                f'border-radius:8px;font-size:10px;font-weight:700;margin-right:6px;">{flabel}</span>'
            )

        # B6: ghost/stale posting tag
        ghost_html = (
            '<span style="background:#f3f4f6;color:#9ca3af;padding:1px 6px;'
            'border-radius:8px;font-size:10px;margin-left:6px;">👻 stale</span>'
        ) if j.get("ghost") else ""

        # Kept although the date it prints is old: it is new on a board that
        # was read before (main._mark_new_on_read_boards). Said in the email,
        # so an old date next to a new ad does not look like a mistake.
        ghost_html += (
            '<span style="background:#ecfdf5;color:#047857;padding:1px 6px;'
            'border-radius:8px;font-size:10px;margin-left:6px;">'
            + ("from a newly added board" if j.get("_first_read") else "new on this board") + '</span>'
        ) if j.get("_new_on_board") else ""

        # The score rests on a snippet, not the ad (2026-12-01): Adzuna gives
        # 500 characters. The number says how much the model read.
        chars = j.get("_scored_chars")
        if isinstance(chars, int) and not isinstance(chars, bool) and chars < SHORT_TEXT_CHARS:
            ghost_html += (
                '<span style="background:#f3f4f6;color:#4b5563;padding:1px 6px;'
                f'border-radius:8px;font-size:10px;margin-left:6px;">short excerpt: {chars} characters</span>'
            )

        # Evidence table rides on tailor_html so the flag-off HTML is byte-identical.
        tailor_html += _evidence_html(j)

        # An ad of the open index names the system it was found on as well (2026-12-28).
        source = f"{j.get('source') or ''} ({j['_origin']})" if j.get("_origin") else j.get("source")
        url = str(j.get("url") or "")
        title_html = (
            f'<a href="{html.escape(url, quote=True)}" style="font-weight:600;color:#111827;'
            f'text-decoration:none;font-size:14px;">\n              {esc(j.get("title"))}\n            </a>'
            if url.lower().startswith("http") else
            f'<span style="font-weight:600;color:#111827;font-size:14px;">{esc(j.get("title"))}</span>')
        row_html = f"""
        <tr{' style="opacity:0.75;"' if (j.get('near_miss') or j.get('ghost')) else ''}>
          <td style="padding:10px 8px;border-bottom:1px solid #e5e7eb;">
            {title_html}{badge}{ghost_html}{apply_html}<br>
            {where_html}{form_html}<span style="color:#6b7280;font-size:13px;">{esc(j.get('company'))} · {esc(j.get('location'))}{salary_html}</span>{contact_html}{row_notes}<br>
            <span style="color:#6b7280;font-size:12px;font-style:italic;">{esc(j.get('reason', ''))}</span>
            {tailor_html}
            {kit_html}
          </td>
          <td style="padding:10px 8px;border-bottom:1px solid #e5e7eb;text-align:center;white-space:nowrap;">
            <span style="background:{color};color:#fff;padding:3px 10px;border-radius:12px;font-size:13px;font-weight:600;">
              {j['score']} \u2014 {label}
            </span><br>
            <span style="color:#9ca3af;font-size:11px;">{esc(source)}</span>
          </td>
        </tr>"""
        if j.get("near_miss"):
            near_rows += row_html
        else:
            rows += row_html

    # Near-miss section - only rendered when main.py flagged any
    near_html = ""
    if near_rows:
        near_html = f"""
      <div style="margin-top:22px;padding:10px 14px;background:#f4f4f5;border-radius:6px 6px 0 0;">
        <div style="font-size:13px;font-weight:700;color:#52525b;">🕵️ Near misses ({len(near_jobs)}) \u2014 scored 35\u201344, just under the cutoff</div>
        <div style="font-size:11px;color:#a1a1aa;">The scorer wasn't convinced. Skim them anyway \u2014 miscalibrated good matches land here.</div>
      </div>
      <table style="width:100%;border-collapse:collapse;">
        <tbody>{near_rows}</tbody>
      </table>"""

    # -- B5: follow-up reminders + application funnel (from track.py) ----------
    tracker_html = ""
    try:
        import track
        fu = track.get_followups()
        funnel = track.get_funnel()
        if funnel["total"] > 0:
            chips = " · ".join(
                f"{s} {funnel[s]}" for s in track.STATES if funnel[s]
            ) or "applied 0"
            fu_rows = ""
            for j in fu[:8]:
                draft = track.followup_draft(j)
                stale = " · ⚠️ likely ghosted" if j.get("stale") else ""
                fu_rows += (
                    f'<div style="margin-top:8px;padding:8px 10px;background:#fff;'
                    f'border:1px solid #fde68a;border-radius:6px;">'
                    f'<b style="font-size:12px;color:#92400e;">{j.get("title","")} @ {j.get("company","")}</b>'
                    f' <span style="color:#a16207;font-size:11px;">\u2014 {j["days"]}d, no response{stale}</span>'
                    f'<div style="color:#57534e;font-size:12px;margin-top:3px;font-style:italic;">&ldquo;{draft}&rdquo;</div>'
                    f'</div>'
                )
            fu_block = (
                f'<div style="margin-top:6px;font-weight:700;color:#92400e;font-size:13px;">'
                f'✉️ {len(fu)} application(s) to follow up on:</div>{fu_rows}'
            ) if fu else ""
            tracker_html = (
                f'<div style="margin-top:22px;padding:12px 14px;background:#fffbeb;'
                f'border-radius:8px;border:1px solid #fde68a;">'
                f'<div style="font-size:13px;font-weight:700;color:#92400e;">📊 Your funnel</div>'
                f'<div style="font-size:12px;color:#a16207;">{funnel["total"]} tracked · {chips}</div>'
                f'{fu_block}</div>'
            )
    except Exception:
        tracker_html = ""  # tracker is optional; never break the digest

    fresh_summary = ""
    if fresh_count:
        fresh_summary = f" · 🔥 {fresh_count} posted in last {FRESH_HOURS}h"

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f9fafb;margin:0;padding:20px;">
  <div style="max-width:720px;margin:0 auto;background:#fff;border-radius:12px;overflow:hidden;
              box-shadow:0 1px 3px rgba(0,0,0,.1);">

    <div style="background:#1e3a5f;padding:24px 28px;">
      <h1 style="color:#fff;margin:0;font-size:20px;">🎯 Job Digest \u2014 {today}</h1>
      <p style="color:#93c5fd;margin:6px 0 0;font-size:14px;">
        {len(main_jobs)} new matches{f" · {len(near_jobs)} near misses" if near_jobs else ""} · remote first, then near Bonn, then NRW{fresh_summary}
      </p>
    </div>
    {warn_html}
    <div style="padding:20px 28px;">
      <table style="width:100%;border-collapse:collapse;">
        <thead>
          <tr style="background:#f3f4f6;">
            <th style="padding:8px;text-align:left;font-size:12px;color:#6b7280;text-transform:uppercase;">Role</th>
            <th style="padding:8px;text-align:center;font-size:12px;color:#6b7280;text-transform:uppercase;width:150px;">Score</th>
          </tr>
        </thead>
        <tbody>{rows}</tbody>
      </table>
      {near_html}
      {tracker_html}
    </div>

    <div style="padding:16px 28px;background:#f9fafb;border-top:1px solid #e5e7eb;">
      <p style="color:#9ca3af;font-size:12px;margin:0;">
        Auto-generated by your job hunter · <a href="https://github.com" style="color:#9ca3af;">View repo</a>
      </p>
    </div>
  </div>
</body>
</html>"""


# Seconds to wait after each failed SMTP attempt; the last entry is 0 because
# nothing follows it. Three attempts in total.
_SMTP_RETRY_WAITS = (5, 20, 0)


# The run log names the recipient by its first letter and its domain (2026-12-11):
# every "[Email] Sent digest" line printed the full address (7 lines in the 12 runs
# of 10 to 11 December), and the logs are read and kept outside the mailbox.
# JOBHUNTER_LOG_RECIPIENT=full prints the address as before.
def _recipient_for_log(to) -> str:
    if os.environ.get("JOBHUNTER_LOG_RECIPIENT", "masked").strip().lower() == "full":
        return str(to)
    shown = []
    for address in str(to or "").split(","):
        address = address.strip()
        if not address:
            continue
        name, at, domain = address.rpartition("@")
        shown.append(f"{name[:1]}***@{domain}" if at else f"{address[:1]}***")
    return ", ".join(shown)


# A failed send printed the server's answer as it came (2026-12-11, follow-up): a refused
# recipient named the address in full, a refused sender or message the account, up to three
# times and again in the "[Email] Failed" line. Every address in such a text is now shown as
# the recipient is: the sender and each recipient, and any other address the answer holds.
# JOBHUNTER_LOG_RECIPIENT=full prints the answer as it came.
# 2026-12-17: also an account without "@", the part before the "@" alone, an address
# written with "%40", "=40" or "(at)", and one whose host has no dot or stands in
# brackets. Only the first _ERROR_LOG_CHARS characters of an answer are printed, which
# also bounds the time the pattern takes on a long text without blanks.
_ERROR_LOG_CHARS = 2000
_RE_ADDRESS = re.compile(r"([\w.+\-]+)(?:@|%40|=40|\s?[(\[]at[)\]]\s?)(\[[^\]\s]+\]|[\w\-]+(?:\.[\w\-]+)*)", re.IGNORECASE)


def _error_for_log(error, *addresses) -> str:
    """The text of a failed send for the log, with the sender and the recipients
    (`addresses`, each one or several separated by commas) and any other address
    in it shown by first letter and domain (_recipient_for_log). It never raises:
    it is printed between two attempts to send."""
    try:
        text = str(error)
        if os.environ.get("JOBHUNTER_LOG_RECIPIENT", "masked").strip().lower() == "full":
            return text
        known = {a.strip() for value in addresses for a in str(value or "").split(",") if a.strip()}
        for address in sorted(known, key=len, reverse=True):          # a longer address first
            shown = _recipient_for_log(address)
            if "@" in address:
                text = re.sub(re.escape(address), lambda m: shown, text, flags=re.IGNORECASE)
        if len(text) > _ERROR_LOG_CHARS:
            text = text[:_ERROR_LOG_CHARS].rpartition(" ")[0] + " ..."
        text = _RE_ADDRESS.sub(lambda m: f"{m.group(1)[:1]}***@{m.group(2)}", text)
        # What is left of a known address: its account name alone (2026-12-17).
        for name in sorted({a.partition("@")[0] for a in known}, key=len, reverse=True):
            if len(name) >= 4:
                text = re.sub(rf"(?<![\w.]){re.escape(name)}(?!\w)", lambda m: f"{name[:1]}***", text, flags=re.IGNORECASE)
        return text
    except Exception:
        return f"{type(error).__name__} (its text is left out of the log)"


def send_email(jobs: list[dict], warnings: list[str] | None = None,
               notes: list[str] | None = None, by_hand: list[dict] | None = None) -> bool:
    """Send the digest. Returns True only on confirmed delivery - main.py uses
    this to decide whether jobs may be marked 'seen' (a failed send must not
    bury the day's matches). `warnings` are pipeline-health notes rendered as
    a banner (e.g. a scraper that has silently died)."""
    gmail_user = os.environ.get("GMAIL_USER")
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD")
    gmail_to   = os.environ.get("GMAIL_TO", gmail_user)

    if not gmail_user or not gmail_pass:
        print("  [Email] GMAIL_USER or GMAIL_APP_PASSWORD not set, skipping.")
        return False

    today = date.today().strftime("%d %b %Y")
    fresh_count = sum(
        1 for j in jobs
        if (h := _hours_since(j.get("posted_at", ""))) is not None and h <= FRESH_HOURS
    )
    subject_prefix = f"🔥 {fresh_count} fresh · " if fresh_count else "🎯 "

    msg = MIMEMultipart("alternative")
    by_hand = by_hand or []
    listed = min(len(by_hand), _BY_HAND_MAX)         # the rest follow in the next emails
    msg["Subject"] = (f"{subject_prefix}{len(jobs)} job matches"
                      + (f" + {listed} to check by hand" if by_hand else "")
                      + f" \u2014 {today}")
    msg["From"]    = gmail_user
    msg["To"]      = gmail_to

    html = _build_html(jobs, warnings, notes, by_hand)
    msg.attach(MIMEText(html, "html"))

    return _deliver(msg, gmail_user, gmail_pass, gmail_to,
                    f"Sent digest with {len(jobs)} jobs ({fresh_count} fresh"
                    + (f", {listed} to check by hand" if by_hand else "") + ")")


def send_quiet_note(line: str, warnings: list[str] | None = None, notes: list[str] | None = None) -> bool:
    """The short email of a run without matches (main._quiet_line), with its warnings and
    notes. True only on confirmed delivery."""
    gmail_user = os.environ.get("GMAIL_USER")
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD")
    gmail_to   = os.environ.get("GMAIL_TO", gmail_user)
    if not gmail_user or not gmail_pass:
        print("  [Email] GMAIL_USER or GMAIL_APP_PASSWORD not set, skipping.")
        return False
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"No new job matches \u2014 {date.today().strftime('%d %b %Y')}"
    msg["From"]    = gmail_user
    msg["To"]      = gmail_to
    small = "".join(f"<p style=\"margin:8px 0 0;font-size:12px;color:{colour};\">{html.escape(str(t), quote=False)}</p>"
                    for colour, texts in (("#991b1b", (warnings or [])[:5]), ("#6b7280", (notes or [])[:_NOTES_SHOWN]))
                    for t in texts)
    msg.attach(MIMEText(
        '<!DOCTYPE html><html><head><meta charset="UTF-8"></head>'
        '<body style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',sans-serif;color:#111827;padding:16px;">'
        f'<p style="margin:0;font-size:14px;">{html.escape(line, quote=False)}</p>{small}</body></html>', "html"))
    return _deliver(msg, gmail_user, gmail_pass, gmail_to, "Sent the short email of a run without matches")


def _deliver(msg, gmail_user: str, gmail_pass: str, gmail_to: str, sent_line: str) -> bool:
    """Hand one email to Gmail. True only on confirmed delivery."""
    # Three attempts with a short backoff: a dropped connection or a
    # transient 4xx from Gmail should not cost the day's digest. A persistent
    # failure (revoked app password) still ends in False, and main.main()
    # then fails the run so it is visible.
    import time as _time
    last_error = None
    for attempt, wait in enumerate(_SMTP_RETRY_WAITS, start=1):
        sent = False
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
                server.login(gmail_user, gmail_pass)
                server.sendmail(gmail_user, gmail_to, msg.as_string())
                sent = True
        except Exception as e:
            # The server's answer can name the sender and the recipients: shown masked
            # (2026-12-11, follow-up: _error_for_log).
            if not sent:
                last_error = e
                print(f"  [Email] attempt {attempt}/{len(_SMTP_RETRY_WAITS)} failed: "
                      f"{_error_for_log(e, gmail_user, gmail_to)}")
                if wait:
                    _time.sleep(wait)
                continue
            # sendmail() returned, so Gmail accepted the message; only the
            # closing QUIT failed. Retrying here would send the digest twice.
            print(f"  [Email] delivered; ignoring an error while closing: {_error_for_log(e, gmail_user, gmail_to)}")
        print(f"  [Email] {sent_line} to {_recipient_for_log(gmail_to)}"
              + (f" (attempt {attempt})" if attempt > 1 else ""))
        return True
    print(f"  [Email] Failed: {_error_for_log(last_error, gmail_user, gmail_to)}")
    return False


# -- Notion ---------------------------------------------------------------------

def add_to_notion(jobs: list[dict]) -> None:
    notion_token = os.environ.get("NOTION_TOKEN")
    database_id  = os.environ.get("NOTION_DATABASE_ID")

    if not notion_token or not database_id:
        print("  [Notion] NOTION_TOKEN or NOTION_DATABASE_ID not set, skipping.")
        return

    try:
        from notion_client import Client  # type: ignore
        notion = Client(auth=notion_token)

        for j in jobs:
            label, _ = _score_label(j["score"])
            try:
                notion.pages.create(
                    parent={"database_id": database_id},
                    properties={
                        "Title": {
                            "title": [{"text": {"content": j["title"]}}]
                        },
                        "Company": {
                            "rich_text": [{"text": {"content": j["company"]}}]
                        },
                        "Location": {
                            "rich_text": [{"text": {"content": j["location"]}}]
                        },
                        "Score": {
                            "number": j["score"]
                        },
                        "Label": {
                            "select": {"name": label}
                        },
                        "Source": {
                            "select": {"name": j["source"]}
                        },
                        "URL": {
                            "url": j["url"] or None
                        },
                        "Reason": {
                            "rich_text": [{"text": {"content": j.get("reason", "")}}]
                        },
                        "Status": {
                            "select": {"name": "New"}
                        },
                        "Date": {
                            "date": {"start": date.today().isoformat()}
                        },
                    },
                )
            except Exception as e:
                print(f"  [Notion] Could not add '{j['title']}': {e}")

        print(f"  [Notion] Added {len(jobs)} jobs to database")
    except ImportError:
        print("  [Notion] notion-client not installed, skipping.")
    except Exception as e:
        print(f"  [Notion] Failed: {e}")
