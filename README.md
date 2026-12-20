# MIAA Hoops Dashboard

<!-- ste-allow: MIAA, III, TBD -->

This repository builds [www.themissingmiaahoopsdashboard.com](https://www.themissingmiaahoopsdashboard.com/), the 2026-27 dashboard for MIAA Division III men's and women's basketball.

## Build and publish

- `schools.json` lists the nine schools with colors, logos, and per-sport URLs. Saint Mary's is women only, so there are eight men's teams and nine women's teams.
- `fetch_data.py` reads each school's schedule, roster, and statistics pages and the D3hoops.com Top 25. It also reads the D3 Datacast sheet (men's NCAA Power Index (NPI) and efficiency) and The D3 Stat Lab JSON (women's NPI, preseason rank, simulations). It writes `data/season.json`. When a source fails, it keeps the previous run's data for that piece and records the error.
- `build_site.py` renders `docs/index.html`. `docs/index.html` contains both sports. The browser shows one.
- `departures.json` lists players who left the program and still appear on last season's statistics pages.
- `.github/workflows/update.yml` runs both scripts on a schedule and commits the result. GitHub Pages serves `docs/`.
- `tools/dispatch_update.sh` triggers those runs from the Mac. launchd runs it every 10 minutes (`com.scottpeterson.miaa-hoops-update`, plist in `tools/`). GitHub's own cron skipped all eight evening runs on 2026-11-13. In the evening windows the script dispatches a run when the newest one is older than 25 minutes. At other times the limit is 5 hours 50 minutes. It skips while a run is queued or running. A run queued more than 4 minutes with none in progress is stuck: the script cancels it and dispatches a new one. While a member game is in progress, a run is due every 9 minutes at any hour. Presto's CloudFront answers 405 to GitHub's runners. So before each run the script reads Olivet's Presto pages in the runner clone `~/projects/miaa-hoops-runner` (`python fetch_data.py --presto`) and pushes `data/presto_cache.json`. The fetcher uses that copy when its own read fails. After 3 hours, the fetcher records the copy under `stale` in `data/season.json`.

Run it locally:

```
python3 fetch_data.py
python3 build_site.py
python3 -m http.server 8000 --directory docs
```

## Rules the scripts follow

- Games before Friday, November 6, 2026 are exhibitions. They appear in the schedule with an Exhibition tag and do not count in the records.
- The host's listing sets the tipoff time, the gym, and a missing watch link for a road game. On 2026-12-11, two members' pages disagreed on 11 conference tipoffs. Hope's page listed its game at Whitman at 3:30 PM Pacific. Whitman and FloSports listed 4:00.
  - At another member, the host's copy of the game wins (`cross_fill`).
  - At a non-member, the host's listing in Sidearm's hub feed wins (`hub_host_listings`). The hub lists games from yesterday through tomorrow, so the correction appears within a day of the game. A non-Sidearm host is not corrected.
- If a member's home row lists only the city, the fetcher takes the gym from the member's other home rows in either sport. Trine's men's page lists "Angola, IN". Its women's page lists "Angola, IN, MTI Center".
- A link label matches with or without a note in parentheses: "Watch ($)", "Watch (Paid)", "FloSports ($)".
- If a game's status is still "pre" after its live window closes, the school never posted a result. Kalamazoo's Nov 5 exhibition is an example. That game is never a team's next game on the next-game cards, the team cards, or the standings.
- Men's game cards for today show D3 Datacast's line and total from its score predictions tab (Google Sheet tab 788973009). Its Line column is from the away team's side. The card names the favorite. D3 Datacast publishes no women's predictions, so women's game cards for today show The D3 Stat Lab's line and predicted score, favorite first. Both come from `pregame_margin` and `pregame_score` in today's scoreboard slate (`statlab_lines` in `fetch_data.py`), the numbers of the Stat Lab's schedule report. A game against a team the model does not rate has no line.
- A game today with no line, when its source lists games today, adds a warning to the page footer (`miss_line` in `fetch_data.py`). The warning lists the source's rows for the member, so a name the match misses shows next to the game. Find the cause before you move on: fix `name_words` or the school's source name. A game the Stat Lab slate lists as unrated gives no warning.
- Games after February 21, 2027 are dropped. Some schools list placeholder rows for MIAA Tournament games.
- A game between two members is a conference game when it falls in December, January, or February.
- The roster link points at this season's roster when that roster page lists players. Otherwise it points at last season's roster and the card says so.
- Players to know lists the top two scorers and the leader in rebounds, assists, steals, and blocks from the latest statistics page. The list skips last season's seniors and graduates, anyone in `departures.json`, and, when this season's roster page lists players, anyone missing from it. Players skipped for the last two reasons appear under the team, one per line, with points per game, highest scorer first.
- Each team gets one next-game card. The card shows the first of these that exists:
  1. a game in progress
  2. an upcoming game today (Eastern date)
  3. a final from today
  4. the next game within 8 days
  5. the next game on the schedule

  A final from an earlier day never appears. The card moves to the team's next game at the first build after midnight Eastern.
- The next-game cards sort in three groups. Games in progress come first, furthest along first, measured as the share of regulation played. Finished games come next, earliest finish first. Games not yet started come last, by tipoff. The page sorts the cards again after each live score check, so a game that ends moves into the finished group. The page knows a finish time only for games that end while it is open. Other finished games use tipoff plus two hours.
- Men's games have an NPI label on the card and an NPI game column in the schedules. A game counts when the opponent is on the D3 Datacast 2026-27 team list (`npi.d3_teams` in `data/season.json`). Opponents in a provisional stage that does not count are the exception. [The D3 Stat Lab reference](https://thed3statlab.com/reference.html) lists those stages. Exhibitions never count. `content/npi_rules.json` lists the provisional members, the opponents that are not Division III, and aliases for schedule names that do not match the list. When an opponent matches nothing, `build_site.py` prints a warning and the page shows TBD. Add the name to `npi_rules.json`. Update the provisional list each season from the reference page.
- Page order within a sport is the preseason rating: D3 Datacast efficiency rank for the men, The D3 Stat Lab preseason rank for the women. Standings sort by conference record, then overall record, then that rating. The MIAA does not publish its tiebreaker rules. The tournament section on the page says so and cites school releases and d3boards.com posts instead. The section's text is hand-written in `tournament_section()` in `build_site.py`. Recheck miaa.org for the 2027 tournament pages and a published tiebreaker procedure. Update that function when either appears.

## Live scores

No national API covers these games. The page polls each school's live stats feed once a minute while a game is in its window. The window runs from 30 minutes before tipoff until 4 hours after.

- Sidearm schools (every member except Olivet): `https://sidearmstats.com/<client>/{mbball|wbball}/game.json`. The fetcher finds the client name on the school's live stats page. The game date in the feed must match the card's date and one side of the feed must name the team. A host runs one feed per court (`wbball`, `wbball2`). A schedule page can link the first court for a game on the second (Calvin vs DePauw at Hope, 2026-11-13). So after tipoff the page tries the host's other courts once every 10 minutes until one shows the game. A tournament host also lists games it does not play, such as "La Roche vs Oshkosh" on Trine's schedule. The fetcher drops a row whose opponent cell names two teams.
- Olivet (PrestoSports): `https://data.prestolivestats.com/xml/<site>/events/<event>.xml`, from the StatView link on the schedule. Olivet's page labels the current day's game "Today" and the days beside it "Tomorrow" and "Yesterday", read against the Eastern date. A "Live stats" short link (`olivetcomets.com/links/<code>`) redirects to the host's live stats page, often another school's Sidearm page. The fetcher follows the redirect for games in the next 3 days. It keeps the target under the short link, so each link costs one request. Presto's WAF challenges a reader after about six requests a minute. The fetcher spaces Presto requests 10 seconds apart and treats a challenge page as a failed read.

For a conference game the live score comes from the home team's feed, so every home game of a member has one. An away game at a non-member has a feed in two cases:

- The schedule page links live stats on a Sidearm or Presto host.
- Sidearm's hub feed lists the game with a live stats link. The hub feed (`aggregation-service.sidearmsports.com/services/games.ashx`) lists every game a Sidearm school has from yesterday through tomorrow. This case covers a tournament host that runs the stats crew while the member's page links nothing (Albion vs St. Francis (PA) at Heidelberg, 2026-11-13).

A hub listing matches a game when the sport and tipoff agree and one side names the member. The other side's name must also share a word with the opponent.

At halftime the card shows which team has the possession arrow. No feed publishes the arrow, so the page infers it from the play-by-play:

1. The team that did not get the opening possession has the arrow first.
2. Each held ball flips it.
3. In a quarters game, each quarter start after the first uses it.

The card labels the result an estimate.

## Deploying

1. Create the public repository and push `main`.
2. In the repository settings, enable GitHub Pages from the `main` branch, `/docs` folder.
3. Add the custom domain in Pages and put it in `docs/CNAME`.
4. Point the domain's DNS at GitHub Pages (DNS only, no proxy).
5. Run the Update site workflow once by hand to confirm it can push.

Live at [www.themissingmiaahoopsdashboard.com](https://www.themissingmiaahoopsdashboard.com/).

## D3hoops.com poll

D3hoops.com answers every scripted read with a bot challenge, so `content/d3hoops_poll.json` supplies the poll. D3hoops.com publishes the Top 25 once a week, Sunday night or Monday. Each week, read both polls in Chrome (`/top25/men/` and `/top25/women/`). Then write these fields into the file: `label`, `url`, `read_at`, `rows` (rank, school with first-place votes, record, points, previous), and `receiving_votes`. When the file predates the most recent Tuesday 00:00 Eastern, the fetch lists a warning in `errors`.

## Massey rank

Massey's Cloudflare check refuses requests from Actions, so the fetch reads
`content/massey_ranks.json` instead. At 7:55 AM Eastern, the d3-bball-npi morning run reads the men's and
women's Massey D3 pages in Chrome. Then
`scripts/publish_miaa_massey.sh` in that repository writes this file and pushes it.
The file keys each sport's ranks by Massey's team name, which `schools.json`
stores as `massey_name` (Olivet is "Olivet MI"). The fetch adds a warning to the
page footer when a member has no rank or the ranks are more than 2 days old.
