# HurónTLE

HurónTLE is the [TLE](https://github.com/cheran-senthil/TLE) fork maintained by the Club de Algoritmia de ESCOM. It brings Codeforces practice, contest standings, duels, rating graphs, and a starboard to Discord.

Use `;help` in a server channel to browse commands. HurónTLE uses the `;` prefix, and many commands are also available as slash commands. Link a Codeforces account with `;handle identify` when Codeforces OAuth is configured. A moderator or administrator can also use `;handle set @member handle`.

## Practice and contests

| Command | Behavior |
| --- | --- |
| `;upsolve [number\|random\|lowest\|highest] [min_limit [max_limit]]` | Lists unsolved problems from contests you entered officially, virtually, or out of competition within 500 rating points of your rounded Codeforces rating. Use the Discord buttons to browse 10 problems per page, then select a number, `random`, or `lowest`/`highest` (among the lowest- or highest-rated eligible problems); `random`, `lowest`, and `highest` favor more recent problems using exponential decay with a 2-year half-life. Optionally pass `min_limit` and `max_limit` (or a single delta with `random`/`lowest`/`highest`, or independent `min_limit`/`max_limit` in `/upsolve`) to filter by delta range; filtered lists preserve full-list numbering. You can browse with an active challenge and start a new one after clearing it. |
| `;gitgud [min_limit [max_limit]]` | Assigns a challenge within 500 rating points of your rounded Codeforces rating by default, favoring more recent problems using exponential decay with a 2-year half-life. Pass a single delta (e.g. `;gitgud 0`) for an exact rating offset, or `min_limit` and `max_limit` for a delta range (or set `min_limit` and/or `max_limit` independently in `/gitgud`). Use `;gotgud` to claim points after solving it; skipping with `;nogud` does not exclude the problem from future challenges. |
| `;pool [number\|random]` | Displays your personal problem pool (sorted newest to oldest, with ratings) or assigns a challenge from it using `random` (uniform probability across the pool) or a specific `#number` (rating hidden in the challenge card). Completing via `;gotgud` awards standard points (clamped to the nearest scoring limit if your rating changed) and removes the problem from your pool; problems solved directly on Codeforces are removed automatically, and skipping with `;nogud` keeps the problem in your pool unless it was replaced with `;fillpool`. |
| `;fillpool [count] [upsolve_pct] [replace] [min_limit [max_limit]]` | Adds `count` new unique problems (`1–100`, default `10`, max total pool size `100`) to your personal pool, or replaces it when `replace` is `true` (default `false`). Takes `upsolve_pct`% (`0–100`, default `0`) from available upsolving problems (rounded to nearest, taking all available if fewer exist) and fills the rest from general eligible problems using 2-year half-life recency weighting without duplicates. Returns a summary embed without listing the problems; `/fillpool` opens a Discord form (Modal) to fill in the options. |
| `;addpool <problem_id...>` | Adds up to 10 specific Codeforces problems to your personal pool using strict IDs such as `1900C` or `1900C1` (resolving multi-division problems to the canonical cached entry). Enforces rated, standard, unsolved, non-writer problems within your `-500..+500` delta range and the 100-problem pool cap, returning a summary of added/skipped problems plus a second alert message explaining the first failure if any. |
| `;active_challenge [@member]` | Shows your active gitgud challenge (or another member's) without assigning, claiming, or skipping it. Displays the problem link with its rating hidden, how long ago it was assigned, and when `;nogud` becomes available. |
| `;duel challenge @member [rating]` | Starts a rated duel at a minimum default difficulty of 800, or the lower participant's rounded rating minus 400 when that is higher. Choosing a difficulty or filtering by tags also counts toward duel ratings. |
| `;ranklist <contest_id> [+official]` | Shows contest standings for registered server members by default. For regular rounds, the table updates once virtual and out-of-competition results are available, and rating deltas apply to official participants. Use `+official` to limit the results to official participants. |
| `;ratedvc <contest_id> @member ...` | Schedules a rated virtual for a finished public Codeforces round or Gym. Run it in the channel configured with `;set_ratedvc_channel`, then start the virtual on Codeforces. HurónTLE posts local Elo changes after the contest window when scores are available. Ratings start at 1500 and each virtual's deltas sum to zero across its participants. |
| `;roleupdate publish here` | Lets moderators and administrators enable automatic announcements of official Codeforces rating changes in the current channel. The announcement includes gains and losses, sorted from highest to lowest delta. |

`;vcrated` is an alias for `;ratedvc`. Use `;vc` to get virtual contest recommendations. Moderators and administrators can use `;vcrecover [vc_id]` to retry processing a pending rated virtual.

`;upsolve`, `;gitgud`, `;pool`, `;fillpool`, and `;addpool` skip `*special problem` entries and non-standard contests, and share the challenge scoring below. The problem rating appears in the upsolve and pool lists and is hidden in the assigned challenge.

| Delta | −500 | −400 | −300 | −200 | −100 | 0 | +100 | +200 | +300 | +400 | +500 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Points | 1 | 1 | 2 | 3 | 5 | 8 | 13 | 21 | 34 | 55 | 89 |

## Run a separate instance with Docker

Use Docker with Compose. Enable the Server Members and Message Content intents in the Discord Developer Portal and invite your bot to a test server.

```sh
git clone https://github.com/algoritmiaescom/HuronTLE.git
cd HuronTLE
cp .env.example .env
mkdir -p data
```

Edit `.env` before starting the bot. Keep the file private and give the container's bot user write access to the `data` directory.

| Variable | Configuration |
| --- | --- |
| `BOT_TOKEN` | Required Discord bot token. |
| `LOGGING_COG_CHANNEL_ID` | Optional numeric Discord channel ID for warnings and errors. Remove the example line to disable this feature. |
| `ALLOW_DUEL_SELF_REGISTER` | Set to `true` to let users with linked handles register themselves for duels. The default is `false`. |
| `TLE_ADMIN`, `TLE_MODERATOR` | Optional Discord role names or IDs. The defaults are `Admin` and `Moderator`. |
| `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, `OAUTH_REDIRECT_URI` | Set all three for `;handle identify`. Leave them empty to disable OAuth. |
| `OAUTH_SERVER_PORT` | OAuth callback server port. The default is `8080`. |

```sh
docker compose up -d --build
docker compose logs -f tle
```

For an update, back up `data/`, pull the latest `master`, and run `docker compose up -d --build` again. Compose recreates the bot container and reuses the mounted data directory.

## Data and backups

`docker-compose.yaml` mounts `./data` at `/bot/data`. Preserve this directory when moving or upgrading an instance.

- `data/db/user.db` stores persistent state, including linked handles, challenge history and points, duel and virtual ratings, and server settings.
- `data/db/cache.db` stores Codeforces cache data. `data/misc/` can also contain the contest writers list.

## Contributing and deployment

Open pull requests against `master` in this fork. Only repository administrators can merge them, and `HuronTLE tests` must pass before merging.

The club's Azure instance deploys from `master` with systemd. After the merged commit passes `HuronTLE tests` on GitHub, Azure runs the tests, switches the bot to the new release, and verifies its connection to Discord. It restores the previous release if startup fails. Persistent data and Discord credentials stay on the VM.

For local development, use Python 3.11 or newer. Docker includes the native graphics libraries. For a native install, use the system dependencies in the [CI workflow](.github/workflows/club-tests.yml) as a reference.

```sh
python -m pip install '.[test]' 'ruff==0.9.7'
ruff check .
ruff format --check .
python -m pytest -q
```

The Python package and dependencies are defined in [`pyproject.toml`](pyproject.toml). The bot code is in [`tle/`](tle) and the test suite is in [`tests/`](tests).

## License

[MIT](LICENSE)
