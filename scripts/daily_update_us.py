"""One-command daily update for the US tab: collect, verify, push, confirm live.

Why this exists
---------------
The US prices come from a GitHub Actions cron (`update_us.yml`, 21:30 UTC).
GitHub runs scheduled workflows on a best-effort queue, and on this repo it has
been starting 5-13 hours late for weeks — then on 2026-12-02 it skipped the run
entirely and the site sat a session behind with nobody noticing. Korea never
shows that because the local 20:05 task backstops it; the US side had no
backstop. This script is that backstop.

It mirrors scripts/daily_update.py on purpose: one fixed command, so the
scheduled task never has to assemble a shell line and never trips a permission
prompt at an hour when nobody is awake to answer it.

Usage: python scripts/daily_update_us.py [--skip-live]

Exit code 0 = nothing to do or success, 1 = failed before pushing,
2 = pushed but the live site lagged.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_us_prices as fu  # noqa: E402

DATA_FILE = "data/us_prices.json"
LIVE = "https://jblee1031.github.io/ETF_trend/data/us_prices.json"
# SPY trades every session the NYSE is open, so its last bar is the last
# finished session. fetch_history already drops a session still in progress.
BELLWETHER = "SPY"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")


def git(*args, check=True):
    done = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done


def stale_autostash():
    """Leftover autostash entries that hold nothing but the regenerated price file."""
    refs = []
    for line in git("stash", "list").stdout.splitlines():
        ref, _, rest = line.partition(":")
        if "autostash" not in rest:
            continue
        files = git("stash", "show", "--name-only", ref, check=False).stdout.split()
        if files and all(f == DATA_FILE for f in files):
            refs.append(ref)
    return refs


def recover_wedged_tree():
    """Reset a leftover or conflicted price file, and refuse to touch anything else.

    The Korea run wedged itself twice this month the same way: an autostash that
    could not be reapplied left the tree in UU, and every later run aborted on
    "Pulling is not possible because you have unmerged files" while the task list
    showed only "update failed". This file is refetched seconds later, so
    discarding it costs nothing. Anything else is left alone and stops the run.
    """
    dirty = [l for l in git("status", "--porcelain").stdout.splitlines()
             if l[:2] != "??"]
    strays = [l for l in dirty if l[3:].strip('"') != DATA_FILE]
    if strays:
        raise RuntimeError("uncommitted changes outside " + DATA_FILE
                           + "; not touching them: " + ", ".join(strays))
    if dirty:
        print(f"recovering working tree: resetting {DATA_FILE} to HEAD", flush=True)
        git("checkout", "HEAD", "--", DATA_FILE)
    for _ in range(10):                      # dropping one reindexes the rest
        refs = stale_autostash()
        if not refs:
            break
        print(f"dropping leftover autostash {refs[0]}", flush=True)
        git("stash", "drop", refs[0])


def published_date():
    """The newest date already in the committed file, or '' if there is none."""
    path = ROOT / DATA_FILE
    if not path.exists():
        return ""
    with path.open(encoding="utf-8") as f:
        tickers = json.load(f)["tickers"]
    return max((t["history"][-1]["date"] for t in tickers.values() if t["history"]),
               default="")


def collect(log_path):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with log_path.open("w", encoding="utf-8") as log:
        done = subprocess.run([sys.executable, "-u", "scripts/fetch_us_prices.py"],
                              cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    return None if done.returncode == 0 else "fetch_us_prices.py"


def verify(session):
    """Returns (ok, problems, warnings, stats)."""
    problems, warnings, stats = [], [], {}

    with (ROOT / DATA_FILE).open(encoding="utf-8") as f:
        tickers = json.load(f)["tickers"]
    expected = len(fu.unique_tickers(fu.load_groups()))
    stats["tickers"] = len(tickers)
    if not tickers:
        problems.append("no tickers in the file at all")
        return False, problems, warnings, stats
    if len(tickers) < expected:
        problems.append(f"only {len(tickers)} of {expected} tickers were collected")

    # 1. 마지막 날짜. 거래정지 등으로 한두 종목이 뒤처질 수는 있지만, 다수가
    #    어긋나면 수집이 잘못된 것이다.
    behind = sorted(c for c, t in tickers.items()
                    if not t["history"] or t["history"][-1]["date"] != session)
    if len(behind) > max(2, len(tickers) // 20):
        problems.append(f"{len(behind)} tickers do not end at {session}: {behind[:6]}")
    elif behind:
        warnings.append(f"{len(behind)} ticker(s) behind {session}: {behind}")

    # 2. 날짜가 오름차순이고 중복이 없어야 한다.
    for code, t in tickers.items():
        days = [r["date"] for r in t["history"]]
        if days != sorted(set(days)):
            problems.append(f"{code} history has duplicate or out-of-order dates")
            break

    # 3. 너무 짧은 이력. 신규 상장이면 정상이므로 경고로만 남긴다.
    short = {c: len(t["history"]) for c, t in tickers.items() if len(t["history"]) < 60}
    if short:
        warnings.append(f"short history (new listing?): {short}")

    # 4. 하루 ±30% 넘는 등락. 개별 종목은 실적일에 실제로 그럴 수 있으므로,
    #    같은 날 여러 종목이 동시에 튀는 경우에만 데이터 오류로 본다.
    by_day = {}
    for code, t in tickers.items():
        h = t["history"]
        for prev, cur in zip(h, h[1:]):
            if prev["close"] and abs(cur["close"] / prev["close"] - 1) > 0.30:
                by_day.setdefault(cur["date"], []).append(code)
    systemic = {d: cs for d, cs in by_day.items() if len(cs) > 3}
    if systemic:
        problems.append(f"many tickers moved beyond ±30% on the same day: {systemic}")
    elif by_day.get(session):
        # 오늘 치만 알린다. 이력 전체를 알리면 SOXL 같은 3배 ETF 때문에 날마다
        # 같은 경고가 되풀이돼 정작 새로 생긴 이상을 못 알아본다.
        warnings.append(f"moved beyond ±30% on {session}: {by_day[session]}")

    # 5. 그날의 등락 요약
    moves = []
    for code, t in tickers.items():
        h = t["history"]
        if len(h) >= 2 and h[-1]["date"] == session and h[-2]["close"]:
            moves.append((code, round((h[-1]["close"] / h[-2]["close"] - 1) * 100, 2)))
    moves.sort(key=lambda x: x[1])
    if moves:
        stats.update(best=moves[-1], worst=moves[0],
                     up=sum(1 for _, v in moves if v > 0),
                     down=sum(1 for _, v in moves if v < 0),
                     flat=sum(1 for _, v in moves if v == 0))
    return not problems, problems, warnings, stats


def commit_and_push(session):
    git("add", DATA_FILE)
    if not git("diff", "--cached", "--quiet", check=False).returncode:
        return None  # nothing staged — someone else already pushed this session
    git("commit", "-q", "-m",
        f"chore: update US prices ({session}, scheduled local run)\n\n"
        "Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>")
    for attempt in range(3):
        git("fetch", "-q", "origin")
        if git("pull", "-q", "--rebase", "--autostash", "origin", "main",
               check=False).returncode == 0 \
                and git("push", "origin", "main", check=False).returncode == 0:
            return git("rev-parse", "--short", "HEAD").stdout.strip()
        time.sleep(10 * (attempt + 1))
    raise RuntimeError("push failed after 3 attempts")


def live_is_current(session):
    try:
        with urllib.request.urlopen(f"{LIVE}?n={time.time()}", timeout=15) as resp:
            tickers = json.load(resp)["tickers"]
    except Exception:  # noqa: BLE001
        return False
    return max((t["history"][-1]["date"] for t in tickers.values() if t["history"]),
               default="") == session


def main():
    skip_live = "--skip-live" in sys.argv
    recover_wedged_tree()
    git("fetch", "-q", "origin")
    git("pull", "-q", "--rebase", "--autostash", "origin", "main")

    try:
        session = fu.fetch_history(BELLWETHER)[-1]["date"]
    except Exception as exc:  # noqa: BLE001
        print(f"RESULT: failed | step=bellwether | {exc}")
        return 1
    current = published_date()
    if session <= current:
        print(f"RESULT: up-to-date | session={session} | published={current}")
        return 0

    log_path = Path(tempfile.gettempdir()) / "etf_daily_update_us.log"
    print(f"collecting {session} (published {current or 'none'}); log: {log_path}",
          flush=True)
    if collect(log_path):
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
        print("RESULT: failed | step=fetch_us_prices.py")
        print("\n".join(tail))
        return 1

    ok, problems, warnings, stats = verify(session)
    if not ok:
        print("RESULT: failed | step=verify | not pushed")
        for p in problems:
            print(f"  PROBLEM {p}")
        return 1

    commit = commit_and_push(session)
    for w in warnings:
        print(f"  WARN {w}")
    print(f"RESULT: {'pushed' if commit else 'no-change'} | session={session} "
          f"| commit={commit or '-'} | tickers={stats['tickers']}")
    if "best" in stats:
        print(f"  up={stats['up']} down={stats['down']} flat={stats['flat']} "
              f"best={stats['best']} worst={stats['worst']}")

    if skip_live or not commit:
        return 0
    for _ in range(18):
        if live_is_current(session):
            print("LIVE: ok")
            return 0
        time.sleep(30)
    print("LIVE: still lagging after 9 minutes (GitHub Pages deploy is slow)")
    return 2


if __name__ == "__main__":
    sys.exit(main())
