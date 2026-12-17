"""upwork-cron: watch Upwork for new AI jobs and notify on the desktop.

Typical use:

  upwork-cron status          is it alive, when did it last check
  upwork-cron probe           run one live search and print what came back
  upwork-cron since 60        stored jobs from the last 60 minutes, local SQL
  upwork-cron metrics         observed notify latency distribution
  upwork-cron logs -n 50      what it has been doing
  upwork-cron auth            (re)sign in through the browser

Requires a token: run `upwork-cron auth` once.
"""

import argparse
import asyncio
import json
import os
import platform
import sys
import time
from pathlib import Path

from . import auth, dispatch, keywords, portfolio, runner, schedule, updater, watcher
from .mcp_client import AuthError, NetworkError, probe, search as mcp_search
from .notify import LOG
from .paths import DATA, DB, LOOP_LOG, STDERR_LOG, TOKEN_PATH, WATCH_LOG, ensure_data_dir


def _apply_termux_flag(a) -> None:
    """-t means Termux for this invocation only.

    Not sticky: a later plain `start` is desktop again, which is what
    "regular is regular" means.
    """
    if getattr(a, "t", False):
        os.environ[dispatch.TERMUX_ENV] = "1"


def cmd_auth(_a):
    auth.login()
    return 0


def cmd_start(a):
    rc = runner.start(termux=dispatch.termux_mode())
    if rc == 0:
        updater.auto_check()
    return rc


def cmd_stop(_a):
    return runner.stop()


def cmd_ensure(_a):
    return runner.ensure()


def cmd_tsetup(a):
    """Diagnose Termux notification delivery."""
    from . import notify_termux

    info = notify_termux.diagnose()
    print("Termux notification diagnostics\n")
    for k, v in info.items():
        print(f"  {k:<18} {v}")
    t = info["transport"]
    print()
    if t == "http":
        print("transport: HTTP 127.0.0.1:8787 (preferred, works inside proot)")
    elif t == "cli":
        print("transport: termux-notification CLI (fallback)")
        print("  note: this path breaks on Android 15/OneUI 7 (proot #516)")
    else:
        print("transport: NONE - notifications will be skipped\n")
        print("  fix, in Termux (not inside proot):")
        print("    pkg install termux-api")
        print("    termux-api-start &")
        print("  the Termux:API app must be installed separately and")
        print("  notification permission granted in Android settings")
    if a.send:
        title = "upwork-cron test"
        body = "Termux notifications are working."
        ok = notify_termux.notify(title, body, url="https://www.upwork.com/nx/search/jobs/")
        print(f"\ntest notification sent: {'delivered' if ok else 'FAILED'}")
    return 0


def _ago(v):
    try:
        n = int(v)
        if n <= 0:
            return "never"
        d = int(time.time()) - n
        if d < 0:
            left = -d
            if left < 60:
                return f"in {left}s"
            if left < 3600:
                return f"in {left // 60}m"
            return f"in {left // 3600}h"
        if d < 60:
            return f"{d}s ago"
        if d < 3600:
            return f"{d // 60}m ago"
        return f"{d // 3600}h ago"
    except ValueError:
        return "?"


def cmd_status(_a):
    conn = watcher.db()
    pid = runner.running_pid()
    stored = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    bucket = watcher.meta_get(conn, "bucket", "")
    sched = schedule.query()
    print(f"background loop : {'running, pid ' + str(pid) if pid else 'stopped'}")
    print(f"mode            : {dispatch.recorded_mode()}")
    print(f"schedule        : {'installed' if sched.get('installed') else 'not installed'}")
    if sys.platform == "win32" and sched.get("status"):
        print(f"  task status   : {sched.get('status')}")
        if sched.get("last_run"):
            print(f"  last run      : {sched.get('last_run')} (result {sched.get('last_result', '?')})")
    print(f"last check      : {_ago(watcher.meta_get(conn, 'last_check', '0'))}")
    print(f"last tick       : {_ago(watcher.meta_get(conn, 'last_tick', '0'))}")
    consec = watcher.backoff_level(conn)
    if consec:
        print(
            f"health          : FAILING - {consec} consecutive failure(s),"
            f" last {_ago(watcher.meta_get(conn, 'last_error_at', '0'))}"
        )
        err = watcher.meta_get(conn, "last_error", "")
        if err:
            print(f"last error      : {err}")
    else:
        print("health          : ok")
    if bucket == "":
        print("bucket          : not drawn yet")
    else:
        try:
            print(f"bucket          : {int(bucket)}s remaining")
        except ValueError:
            print("bucket          : ?")
    print(f"jobs stored     : {stored} (retention {watcher.RETENTION_DAYS}d)")
    notice = updater.available_line()
    if notice:
        print(notice)
    print(f"token           : {'stored' if TOKEN_PATH.exists() else 'missing'}")
    print(f"data dir        : {DATA}")
    print(f"log             : {LOG}")
    conn.close()
    return 0


def cmd_probe(_a):
    # probe() is a coroutine; it has to be driven by a loop. Calling it bare
    # returned an un-awaited coroutine and then died on .get(), which made the
    # one command for diagnosing a live problem unusable.
    try:
        r = asyncio.run(probe())
    except AuthError as e:
        print("probe failed: auth:", e)
        return 2
    except NetworkError as e:
        print("probe failed: network:", e)
        return 1
    except Exception as e:
        print(f"probe failed: {type(e).__name__}: {e}")
        return 1
    jobs = r.get("jobs", [])
    print(f"probe OK - {len(jobs)} jobs")
    for j in jobs[:10]:
        print(f"  {j.get('published_date')}  {j.get('title','')[:64]}")
    return 0


def cmd_since(a):
    """Local SQL over stored jobs. No MCP calls."""
    conn = watcher.db()
    cutoff = int(time.time()) - a.minutes * 60
    rows = conn.execute(
        """SELECT pub_ts, tier, pay, country, title, url, notified_at
           FROM jobs WHERE pub_ts >= ? ORDER BY pub_ts DESC LIMIT ?""",
        (cutoff, a.n),
    ).fetchall()
    if not rows:
        print(f"no stored jobs in the last {a.minutes} minutes")
        return 0
    print(f"{len(rows)} job(s) from the last {a.minutes} minutes:\n")
    for pub_ts, tier, pay, country, title, url, notified in rows:
        age = watcher.age_label(pub_ts)
        flag = "notified" if notified else "stored only"
        print(f"{age}  {tier}  {country}  [{flag}]")
        print(f"   {title[:90]}")
        print(f"   {pay}  {url}")
    return 0


def cmd_metrics(_a):
    """Observed latency: time from posting to notification."""
    conn = watcher.db()
    rows = conn.execute(
        """SELECT notified_at - pub_ts FROM jobs
           WHERE notified_at IS NOT NULL ORDER BY notified_at DESC LIMIT 500"""
    ).fetchall()
    if not rows:
        print("no notifications recorded yet")
        return 0
    lats = sorted(r[0] for r in rows)
    n = len(lats)

    def pct(p):
        return lats[min(n - 1, int(n * p))]

    print(f"notify latency over {n} notification(s), seconds from posting to popup:\n")
    print(f"  min    {lats[0]:>6}s")
    print(f"  p50    {pct(0.50):>6}s")
    print(f"  p90    {pct(0.90):>6}s")
    print(f"  max    {lats[-1]:>6}s")
    under2 = sum(1 for x in lats if x <= 120)
    print(f"\n  within 2 min target: {under2}/{n} ({100*under2//n}%)")
    return 0


def cmd_exec(a):
    from .mcp_client import search as mcp_search

    try:
        params = json.loads(a.query) if a.query else {}
    except json.JSONDecodeError:
        print("exec failed: query must be valid JSON", file=sys.stderr)
        return 1
    try:
        rows = mcp_search(a.kind, params)
    except AuthError as e:
        print("exec failed: auth:", e, file=sys.stderr)
        return 2
    except Exception as e:
        print(f"exec failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(rows, indent=2))
    return 0


# --- self-update ---

def cmd_update(a):
    return updater.update(ref=a.ref, check_only=a.check)


# --- keyword searches (smart_search is always query #1) ---

def cmd_keyword(a):
    try:
        return a.kw_fn(a)
    except keywords.KeywordError as e:
        print(f"keyword error: {e}", file=sys.stderr)
        return 1


def cmd_keyword_list(_a):
    entries = keywords.load()
    print(f"Smart search: always on (limit {keywords.DEFAULT_LIMIT}, profile-matched)\n")
    if not entries:
        print("No keyword searches yet. Add one with:")
        print('  upcron keyword add "AI"')
        print('  upcron keyword add "machine learning" --kind title')
        print('  upcron keyword add "LLM automation" --kind query')
        return 0
    print("Keyword searches:")
    for i, entry in enumerate(entries, 1):
        print(
            f"  {i:2}. {entry['text']} "
            f"[{entry['kind']}] limit {entry['limit']}"
        )
    print(f"\n{len(entries)} keyword search(es). smart_search always runs first.")
    print("Changes take effect on the next check; no restart needed.")
    return 0


def cmd_keyword_add(a):
    try:
        added, entry = keywords.add(a.term, kind=a.kind, limit=a.limit)
    except keywords.KeywordError as e:
        print(f"keyword add failed: {e}", file=sys.stderr)
        return 1
    if added:
        print(f"added: {entry['text']} [{entry['kind']}] limit {entry['limit']}")
        print("Runs after smart_search on the next check.")
    else:
        print(f"already present: {entry['text']} [{entry['kind']}]")
    return 0


def cmd_keyword_remove(a):
    try:
        entry = keywords.remove(a.selector)
    except keywords.KeywordError as e:
        print(f"keyword remove failed: {e}", file=sys.stderr)
        return 1
    if entry is None:
        print(f"no such keyword: {a.selector}", file=sys.stderr)
        return 1
    print(f"removed: {entry['text']} [{entry['kind']}]")
    return 0


def cmd_keyword_clear(_a):
    count = keywords.clear()
    print(f"removed {count} keyword(s); smart_search is still on.")
    return 0


def cmd_keyword_test(a):
    """Run the keyword search(es) live against Upwork MCP and print results."""
    tests = []
    if a.selector:
        hit = keywords.find(a.selector)
        if hit:
            entry = hit[1]
            tests.append((entry["text"], "search", keywords.params_for(entry)))
        else:
            try:
                entry = keywords.entry_for(a.selector, a.kind, a.limit)
            except keywords.KeywordError as e:
                print(f"keyword test failed: {e}", file=sys.stderr)
                return 1
            tests.append((entry["text"], "search", keywords.params_for(entry)))
    else:
        entries = keywords.load()
        if entries:
            tests = [
                (e["text"], "search", keywords.params_for(e)) for e in entries
            ]
        else:
            tests = [("smart_search", "smart_search", {"limit": keywords.DEFAULT_LIMIT})]
    rc = 0
    for label, kind, params in tests:
        try:
            rows = mcp_search(kind, params)
        except (AuthError, NetworkError) as e:
            print(f"{kind} {label}: auth/network error: {e}", file=sys.stderr)
            rc = 2
            continue
        except Exception as e:
            print(f"{kind} {label}: failed: {type(e).__name__}: {e}", file=sys.stderr)
            rc = 1
            continue
        print(f"\n{kind} {label}: {len(rows)} result(s)")
        for job in rows[:5]:
            print(f"  - {(job.get('title') or '(no title)')[:90]}")
            if job.get("url"):
                print(f"    {job['url']}")
    return rc


def cmd_check(a):
    """Force one check now, with its own short-lived session."""
    lock = watcher.acquire_lock()
    if lock is None:
        print("another run holds the lock; nothing to do")
        return 0
    try:
        tok = auth.refresh()
        if not tok:
            print("no token; run: upwork-cron auth", file=sys.stderr)
            return 2
        conn = watcher.db()

        async def _go():
            from .mcp_client import session

            async with session(tok["access_token"]) as s:
                await watcher.check_once(conn, s)

        asyncio.run(_go())
        print("check done")
        print("last check:", watcher.meta_get(conn, "last_check", "0"))
        return 0
    except AuthError as e:
        print("auth failed:", e, file=sys.stderr)
        return 2
    except Exception as e:
        print(f"check failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        lock.close()


def cmd_stats(a):
    """Uptime, request rate, and coverage, from recorded per-check stats."""
    conn = watcher.db()
    since = int(time.time()) - a.hours * 3600
    rows = conn.execute(
        "SELECT ts,requests,pages,new_jobs,notified,secs FROM checks"
        " WHERE ts >= ? ORDER BY ts",
        (since,),
    ).fetchall()
    if not rows:
        print(f"no checks recorded in the last {a.hours}h")
        return 0

    first_ts = int(conn.execute("SELECT MIN(ts) FROM checks").fetchone()[0] or 0)
    uptime_h = (int(time.time()) - first_ts) / 3600 if first_ts else 0
    reqs = [r[1] for r in rows]
    pages = [r[2] for r in rows]
    newj = [r[3] for r in rows]
    notif = [r[4] for r in rows]
    secs = [r[5] for r in rows]

    # Peak: requests in any single clock hour within the window.
    by_hour: dict = {}
    for ts, rq, *_ in rows:
        h = ts - ts % 3600
        by_hour[h] = by_hour.get(h, 0) + rq
    peak_hour = max(by_hour.values()) if by_hour else 0

    total_req = sum(reqs)
    # With few checks the elapsed span is tiny; clamp to an hour so the
    # per-hour rate is a sane rate, not a division by ~0.
    span_h = max((rows[-1][0] - rows[0][0]) / 3600, 1.0)

    def avg(xs):
        return sum(xs) / len(xs) if xs else 0

    print(f"window              : last {a.hours}h ({len(rows)} checks)")
    print(f"loop uptime         : {uptime_h:.1f}h")
    print(f"check interval      : {span_h*3600/len(rows):.0f}s avg")
    print()
    print(f"requests total      : {total_req}")
    print(f"  per check         : {avg(reqs):.1f} avg, {max(reqs)} max")
    print(f"  per hour          : {total_req/span_h:.0f} avg, {peak_hour} peak")
    print(f"  as rqps           : {total_req/span_h/3600:.3f} avg (ceiling 10)")
    print()
    print(f"pages per check     : {avg(pages):.1f} avg, {max(pages)} max")
    print(f"jobs found          : {sum(newj)} (unique across queries)")
    print(f"notifications       : {sum(notif)}")
    print(f"check duration      : {avg(secs):.1f}s avg, {max(secs):.1f}s max")
    stored = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    print(f"jobs stored         : {stored} (retention {watcher.RETENTION_DAYS}d)")
    return 0


def cmd_logs(a):
    path = LOG
    if getattr(a, "loop", False):
        path = LOOP_LOG
    elif getattr(a, "stderr", False):
        path = STDERR_LOG
    if not path.exists():
        print("no log yet")
        return 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-a.n :]:
        print(line)
    return 0


def cmd_notify_test(_a):
    dispatch.notify(
        "Upwork Cron test notification",
        "If you can read this, notifications are working.\nClick behavior depends on your platform settings.",
        url="https://www.upwork.com/nx/search/jobs/",
        sticky=True,
    )
    print(f"test notification sent via {dispatch.backend_name()} backend")
    if sys.platform == "win32":
        print("if nothing appeared: check Windows notification settings and Focus Assist")
    else:
        print("click Open job on the notification to open the Upwork jobs page")
    return 0


def cmd_doctor(a):
    ensure_data_dir()
    print("upwork-cron doctor\n")
    print(f"  platform        {platform.platform()}")
    print(f"  python          {sys.version.split()[0]} ({sys.executable})")
    print(f"  data dir        {DATA}")
    print(f"  db              {DB} ({'exists' if DB.exists() else 'missing'})")
    try:
        print(f"  keywords        {len(keywords.load())} (smart_search always on)")
    except keywords.KeywordError as e:
        print(f"  keywords        error: {e}")
    print(f"  token           {'stored' if TOKEN_PATH.exists() else 'missing'} ({TOKEN_PATH})")
    if TOKEN_PATH.exists():
        try:
            tok = json.loads(TOKEN_PATH.read_text(encoding='utf-8'))
            exp = int(tok.get('expires_at', 0) or 0)
            if exp:
                left = exp - int(time.time())
                print(f"  token expires   {_ago(exp)} ({left}s from now)")
        except Exception as e:
            print(f"  token read      error: {e}")
    pid = runner.running_pid()
    print(f"  loop            {'running, pid ' + str(pid) if pid else 'stopped'}")
    sched = schedule.query()
    print(f"  schedule        {'installed' if sched.get('installed') else 'not installed'} ({schedule.describe()})")
    try:
        stale = schedule.stale_entries()
    except Exception:
        stale = []
    if stale:
        print(f"  stale cron      {len(stale)} dead entr{'y' if len(stale) == 1 else 'ies'} "
              "(old install) - run `upcron start` to clean")
    if sys.platform == 'win32':
        if sched.get('status'):
            print(f"  task status     {sched.get('status')}")
        if sched.get('last_result') is not None:
            print(f"  task last       {sched.get('last_run', '?')} result={sched.get('last_result')}")
    print(f"  backend         {dispatch.backend_name()}")
    if sys.platform == 'win32':
        try:
            from . import notify_windows
            info = notify_windows.diagnose()
            print(f"  windows toasts  {'ok' if info.get('available') else 'unavailable'} {info.get('version','')}".strip())
            if info.get('error'):
                print(f"    error         {info['error']}")
        except Exception as e:
            print(f"  windows toasts  error: {e}")
    try:
        conn = watcher.db()
        lc = watcher.meta_get(conn, 'last_check', '0')
        lt = watcher.meta_get(conn, 'last_tick', '0')
        consec = watcher.backoff_level(conn)
        print(f"  last check      {_ago(lc)}")
        print(f"  last tick       {_ago(lt)}")
        print(f"  health          {'ok' if not consec else f'FAILING ({consec})'}")
        if consec:
            err = watcher.meta_get(conn, 'last_error', '')
            if err:
                print(f"  last error      {err}")
        conn.close()
    except Exception as e:
        print(f"  db/state        error: {e}")
    print(f"  log             {LOG}")
    print(f"  loop log        {LOOP_LOG}")
    print(f"  stderr log      {STDERR_LOG}")
    if getattr(a, 'send_test', False):
        print()
        cmd_notify_test(a)
    return 0


# --- portfolio ---

def cmd_portfolio(a):
    try:
        return a.pf_fn(a)
    except portfolio.PortfolioError as e:
        print(f"portfolio error: {e}", file=sys.stderr)
        return 1


def cmd_portfolio_list(_a):
    items = portfolio.load()
    if not items:
        print("Portfolio is empty. Add an item or run `upcron portfolio fetch`.")
        return 0
    print(f"Portfolio ({len(items)} item(s)):\n")
    for i, item in enumerate(items, 1):
        print(f"  {i:2}. {item['title']}")
        if item["pay"]:
            print(f"      {item['pay']}")
        if item["url"]:
            print(f"      {item['url']}")
    return 0


def cmd_portfolio_add(a):
    added = portfolio.add(
        a.title, url=a.url or "", description=a.description or "",
        pay=a.pay or "", source=a.source or "manual",
    )
    print("added" if added else "already present (skipped)")
    return 0


def cmd_portfolio_remove(a):
    item = portfolio.remove(a.selector)
    if item is None:
        print(f"no such portfolio item: {a.selector}", file=sys.stderr)
        return 1
    print(f"removed: {item['title']}")
    return 0


def cmd_portfolio_clear(_a):
    count = portfolio.clear()
    print(f"removed {count} portfolio item(s)")
    return 0


def _fetch_portfolio(a) -> int:
    if a.live:
        print("Fetching latest listings from Upwork MCP ...")
        try:
            added = portfolio.fetch_live(limit=a.limit, use_keywords=not a.smart_only)
        except (AuthError, NetworkError) as e:
            print(f"fetch failed: {e}", file=sys.stderr)
            return 2
        except Exception as e:
            print(f"fetch failed: {type(e).__name__}: {e}", file=sys.stderr)
            return 1
    else:
        added = portfolio.fetch_stored(since_minutes=a.since, limit=a.limit)
    print(f"added {added} new item(s); {len(portfolio.load())} total")
    return 0


def cmd_portfolio_fetch(a):
    return _fetch_portfolio(a)


def cmd_portfolio_generate(a):
    path = portfolio.generate(a.output, a.format)
    print(f"wrote {path} ({len(portfolio.load())} item(s))")
    return 0


def cmd_portfolio_build(a):
    rc = _fetch_portfolio(a)
    if rc:
        return rc
    return cmd_portfolio_generate(a)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="upwork-cron",
        description="Watch Upwork for new jobs matching your profile and keywords.",
        epilog=(
            "examples:\n"
            "  upwork-cron status\n"
            "  upwork-cron metrics\n"
            "  upwork-cron since 60\n"
            "  upwork-cron probe\n"
            "  upwork-cron keyword add \"machine learning\"\n"
            "  upwork-cron keyword list\n"
            "  upwork-cron update --check\n"
            "  upwork-cron update\n"
            "  upwork-cron portfolio build --live\n"
            "  upwork-cron exec search '{\"title\": \"AI\", \"sort\": \"recency\"}'\n"
            "\n"
            "cron keeps the loop alive; status and metrics observe it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "-t",
        action="store_true",
        help="Termux mode for this run: Android notifications instead of desktop",
    )
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>")

    def add(name, fn, help_text, **kw):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.add_argument(
            "-t",
            action="store_true",
            help="Termux mode for this run",
        )
        for arg, opts in kw.items():
            p.add_argument(*opts[0], **opts[1])
        p.set_defaults(fn=fn)
        return p

    add("auth", cmd_auth, "Sign in through the browser (needed once)")
    add(
        "tsetup",
        cmd_tsetup,
        "Diagnose Termux notification delivery",
        send=(
            ("--send",),
            dict(action="store_true", help="also send a test notification"),
        ),
    )
    add("start", cmd_start, "Start the watcher and install its schedule")
    add("stop", cmd_stop, "Stop the watcher AND remove its schedule")
    add("ensure", cmd_ensure, "Internal: start the loop only if not running")
    add("status", cmd_status, "Loop state, schedule, jobs stored, token")
    add("probe", cmd_probe, "One live MCP search, bypassing stored data")
    add("check", cmd_check, "Force one check right now")
    add("metrics", cmd_metrics, "Observed notify latency (posting to popup)")
    add(
        "stats",
        cmd_stats,
        "Uptime, requests/hour, pages, coverage",
        hours=(
            ("-H", "--hours"),
            dict(type=int, default=24, help="window in hours (default 24)"),
        ),
    )
    add("loop", lambda _a: runner.loop(), "Internal: the 1s bucket ticker")
    add("update", cmd_update, "Update to the latest version (keeps keywords/data)",
        ref=(("--ref",), dict(default=updater.DEFAULT_REF,
                              help="branch, tag or commit (default: main)")),
        check=(("--check",), dict(action="store_true",
                                  help="only report whether an update is available")))
    add("notify-test", cmd_notify_test, "Send a sample notification to verify delivery")
    add(
        "doctor",
        cmd_doctor,
        "Diagnose installation, schedule, token, loop, and notifications",
        send_test=(
            ("--send-test",),
            dict(action="store_true", help="also send a sample notification"),
        ),
    )

    # Portfolio: manual items, listing fetch, document generation.
    pf = sub.add_parser(
        "portfolio",
        help="Build a portfolio from job listings",
        description="Manage portfolio items, fetch job listings, generate a document.",
    )
    pf.add_argument("-t", action="store_true", help="Termux mode for this run")
    pf.set_defaults(fn=cmd_portfolio, pf_fn=cmd_portfolio_list)
    pfs = pf.add_subparsers(dest="pf_cmd")

    def pf_add(name, fn, help_text, **kwargs):
        p = pfs.add_parser(name, help=help_text, description=help_text)
        p.add_argument("-t", action="store_true", help="Termux mode for this run")
        for arg, opts in kwargs.items():
            p.add_argument(*opts[0], **opts[1])
        p.set_defaults(pf_fn=fn)
        return p

    pf_add("list", cmd_portfolio_list, "Show portfolio items")
    pf_add(
        "add", cmd_portfolio_add, "Add a portfolio item manually",
        title=(("title",), dict(help="item title")),
        url=(("--url",), dict(default="", help="listing or project URL")),
        description=(("--description",), dict(default="", help="short description")),
        pay=(("--pay",), dict(default="", help="budget or rate text")),
        source=(("--source",), dict(default="manual", help="where it came from")),
    )
    pf_add(
        "remove", cmd_portfolio_remove,
        "Remove an item by list number or title",
        selector=(("selector",), dict(help="number from `portfolio list` or title")),
    )
    pf_add("clear", cmd_portfolio_clear, "Remove all portfolio items")
    for name, fn, help_text in (
        ("fetch", cmd_portfolio_fetch, "Fetch latest job listings into the portfolio"),
        ("build", cmd_portfolio_build, "Fetch listings then generate the document"),
    ):
        pf_add(
            name, fn, help_text,
            live=(("--live",), dict(action="store_true",
                                    help="fetch live from Upwork MCP (default: local DB)")),
            smart_only=(("--smart-only",), dict(action="store_true",
                                                help="with --live, use only smart_search")),
            limit=(("--limit",), dict(type=int, default=10,
                                      help="max listings per query (default 10)")),
            since=(("--since",), dict(type=int, default=0,
                                      help="local DB: only jobs seen in last N minutes")),
            output=(("-o", "--output"), dict(default=None,
                                             help="output file (default: <data>/portfolio.md)")),
            format=(("--format",), dict(choices=("md", "html"), default="md",
                                        help="output format (default: md)")),
        )
    pf_add(
        "generate", cmd_portfolio_generate, "Generate the portfolio document",
        output=(("-o", "--output"), dict(default=None,
                                         help="output file (default: <data>/portfolio.md)")),
        format=(("--format",), dict(choices=("md", "html"), default="md",
                                    help="output format (default: md)")),
    )

    # `keyword` has its own subcommands; plain `upcron keyword` lists.
    kw = sub.add_parser(
        "keyword",
        help="Manage keyword searches (smart_search is always on)",
        description="Manage extra keyword searches. smart_search always runs first.",
    )
    kw.add_argument("-t", action="store_true", help="Termux mode for this run")
    kw.set_defaults(fn=cmd_keyword, kw_fn=cmd_keyword_list)
    kws = kw.add_subparsers(dest="kw_cmd")

    def kw_add(name, fn, help_text, **kwargs):
        p = kws.add_parser(name, help=help_text, description=help_text)
        p.add_argument("-t", action="store_true", help="Termux mode for this run")
        for arg, opts in kwargs.items():
            p.add_argument(*opts[0], **opts[1])
        p.set_defaults(kw_fn=fn)
        return p

    kw_add("list", cmd_keyword_list, "Show smart_search and your keyword searches")
    kw_add(
        "add", cmd_keyword_add, "Add a keyword search",
        term=(("term",), dict(help="keyword or short phrase (quote spaces)")),
        kind=(
            ("--kind",),
            dict(choices=("title", "query"), default="title",
                 help="title: match job title (default); query: whole posting"),
        ),
        limit=(
            ("--limit",),
            dict(type=int, default=keywords.DEFAULT_LIMIT,
                 help="results per page, 1-10 (default 10)"),
        ),
    )
    kw_add(
        "remove", cmd_keyword_remove, "Remove a keyword by name or list number",
        selector=(("selector",), dict(help="keyword text or number from `keyword list`")),
    )
    kw_add("clear", cmd_keyword_clear, "Remove all keywords (smart_search stays on)")
    kw_add(
        "test", cmd_keyword_test, "Run keyword search(es) live and show results",
        selector=(
            ("selector",),
            dict(nargs="?", help="stored keyword/number to test, or an ad-hoc keyword"),
        ),
        kind=(
            ("--kind",),
            dict(choices=("title", "query"), default="title",
                 help="kind for an ad-hoc keyword"),
        ),
        limit=(
            ("--limit",),
            dict(type=int, default=keywords.DEFAULT_LIMIT,
                 help="results per page, 1-10 (default 10)"),
        ),
    )

    p = sub.add_parser(
        "since",
        help="Stored jobs from the last N minutes (local SQL, no MCP calls)",
        description="Query stored jobs from the last N minutes. Local SQL only.",
    )
    p.add_argument("minutes", type=int, help="how many minutes back")
    p.add_argument("-n", type=int, default=20, help="max rows (default 20)")
    p.set_defaults(fn=cmd_since)

    p = sub.add_parser(
        "exec",
        help="Run an arbitrary find_jobs query and print raw JSON",
        description="Run an arbitrary find_jobs query.\nkind is 'search' or 'smart_search'.",
    )
    p.add_argument("kind", nargs="?", default="search", help="search|smart_search")
    p.add_argument("query", nargs="?", default="{}", help="JSON params")
    p.set_defaults(fn=cmd_exec)

    p = sub.add_parser("logs", help="Print the last N log lines")
    p.add_argument("-n", type=int, default=30, help="how many lines (default 30)")
    p.add_argument("--loop", action="store_true", help="show loop.log instead of watch.log")
    p.add_argument("--stderr", action="store_true", help="show stderr.log instead of watch.log")
    p.add_argument("-t", action="store_true", help="Termux mode for this run")
    p.set_defaults(fn=cmd_logs)

    args = ap.parse_args(argv)
    _apply_termux_flag(args)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
