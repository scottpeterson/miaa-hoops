#!/bin/bash
# Start the dashboard's update runs on GitHub Actions from the Mac. launchd runs this every 10 minutes
# (com.scottpeterson.miaa-hoops-update). GitHub's own cron skips runs on busy days. On 2026-11-13 none of the
# eight evening runs between 22:00 and 01:30 UTC started. Olivet's game at Wheaton (Ill.) never reached the
# page. A dispatched run starts within seconds.
#
# Inside the workflow's evening windows, a run is due when the newest run started more
# than 25 minutes ago. The windows are 22:00 to 05:59 UTC in season, plus Saturday 16:00 to 21:59 UTC. At any
# other time it is due after 5 hours 50 minutes (the four-times-a-day cron). The workflow takes one run at a
# time, so the script skips when a run is already queued or running, unless the queued run is stuck (below).
#
# Before each run, the runner clone (~/projects/miaa-hoops-runner) reads the Presto pages that Presto's
# CloudFront refuses to GitHub's runners (`fetch_data.py --presto`). It pushes data/presto_cache.json.
set -u
GH=/opt/homebrew/bin/gh
UV=/Users/scottpeterson/.local/bin/uv
REPO=scottpeterson/miaa-hoops
RUNNER=/Users/scottpeterson/projects/miaa-hoops-runner
hour=$((10#$(date -u +%H)))
month=$((10#$(date -u +%m)))
dow=$(date -u +%u)
window=0
case $month in
  11|12|1|2) if [ "$hour" -ge 22 ] || [ "$hour" -le 5 ] || { [ "$dow" = 6 ] && [ "$hour" -ge 16 ] && [ "$hour" -le 21 ]; }; then window=1; fi ;;
  3) [ "$hour" -le 5 ] && window=1 ;;
esac
[ $window = 1 ] && gap=1500 || gap=21000

# A member game in progress needs runs at any hour. Olivet vs Saint John's (Minn.) tipped at 1 PM Eastern on
# Sunday 2026-12-20, outside every window, so the next run was hours away. Its only live score was the NCAA.com
# scoreboard, which only a run reads. A game is in progress from 15 minutes before tipoff to 3 hours after,
# until the data calls it final. During one, a run is due every 9 minutes (each launchd tick).
if [ -d "$RUNNER/.git" ]; then
  git -C "$RUNNER" pull -q --rebase origin main 2>/dev/null
  live=$(/usr/bin/python3 - "$RUNNER/data/season.json" <<'PY'
import datetime, json, sys
try:
    data = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit()
now = datetime.datetime.now(datetime.timezone.utc)
for block in data.get("sports", {}).values():
    for team in block.get("teams", {}).values():
        for g in team.get("games", []):
            tip = datetime.datetime.fromisoformat(g["date"].replace("Z", "+00:00"))
            if g.get("state") != "post" and not g.get("time_tbd") and tip - datetime.timedelta(minutes=15) <= now <= tip + datetime.timedelta(hours=3):
                print("live")
                sys.exit()
PY
)
  [ "$live" = live ] && gap=540
fi

# A run can sit queued with no job while no other run is going. Run 50669609243 sat queued from 19:27 UTC on
# 2026-12-20 during Olivet vs Saint John's (Minn.), and every tick skipped behind it, so the line fix never reached
# the page. GitHub also refused to cancel it ("Cannot cancel a workflow run that is completed"). So a run queued
# more than STUCK_SECONDS with none in progress counts as stuck: the script tries to cancel it, and leaves it out of
# both the busy check and the age check. The normal gap then decides whether this tick dispatches.
STUCK_SECONDS=240
runs=$("$GH" run list -R "$REPO" --workflow update.yml --limit 5 --json databaseId,status,createdAt) || exit 1
verdict=$(/usr/bin/python3 - "$runs" "$gap" "$STUCK_SECONDS" <<'PY'
import datetime, json, sys
runs, gap, stuck_after = json.loads(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
now = datetime.datetime.now(datetime.timezone.utc)
age_of = lambda r: (now - datetime.datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00"))).total_seconds()
waiting = [r for r in runs if r["status"] in ("queued", "pending", "waiting")]
running = any(r["status"] == "in_progress" for r in runs)
stuck = [] if running else [r for r in waiting if age_of(r) > stuck_after]
live = [r for r in runs if r not in stuck]
print(" ".join(str(r["databaseId"]) for r in stuck))
if running or any(r["status"] in ("queued", "pending", "waiting") for r in live):
    print("busy")
elif not live:
    print("due")
else:
    age = min(age_of(r) for r in live)
    print("due" if age > gap else f"fresh {int(age // 60)}m")
PY
)
stuck=$(printf '%s\n' "$verdict" | sed -n 1p)
due=$(printf '%s\n' "$verdict" | sed -n 2p)
for id in $stuck; do
  if out=$("$GH" run cancel -R "$REPO" "$id" 2>&1); then
    echo "$(date -u '+%F %T') cancelled run $id: queued over $STUCK_SECONDS seconds with none in progress"
  else
    echo "$(date -u '+%F %T') run $id queued over $STUCK_SECONDS seconds and would not cancel ($out); left out of the checks"
  fi
done
case $due in
  busy) echo "$(date -u '+%F %T') skipped: a run is already queued or running"; exit 0 ;;
  due) ;;
  *) exit 0 ;;
esac

# The Mac's copy of the Presto pages, pushed before the run starts so the runner's checkout has it.
if [ -d "$RUNNER/.git" ]; then
  (
    cd "$RUNNER" || exit 1
    git pull -q --rebase origin main || { echo "$(date -u '+%F %T') runner clone: pull failed"; exit 1; }
    "$UV" run --quiet python3 fetch_data.py --presto 2>&1 | tail -3
    if [ -n "$(git status --porcelain data/presto_cache.json)" ]; then
      git add data/presto_cache.json
      git commit -q -m "Presto cache $(date -u '+%F %H:%M UTC')"
      git pull -q --rebase origin main && git push -q origin HEAD:main && echo "$(date -u '+%F %T') pushed the Presto cache"
    fi
  )
fi

"$GH" workflow run update.yml -R "$REPO" && echo "$(date -u '+%F %T') dispatched an update run (window=$window)"
exit 0
