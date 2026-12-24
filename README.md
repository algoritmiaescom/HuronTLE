# HurónTLE

HurónTLE is the [TLE](https://github.com/cheran-senthil/TLE) fork maintained by the Club de Algoritmia de ESCOM. It brings Codeforces practice, contest standings, duels, rating graphs, and a starboard to Discord.

Use `;help` in a server channel to browse commands. HurónTLE uses the `;` prefix, and many commands are also available as slash commands. Link a Codeforces account with `;handle identify` when Codeforces OAuth is configured. A moderator or administrator can also use `;handle set @member handle`.

## Practice and contests

| Command | Behavior |
| --- | --- |
| `;upsolve [number\|random]` | Lists unsolved problems from contests you entered officially, virtually, or out of competition. Use the Discord buttons to browse 10 problems per page, then select a number or use `random`. You can browse with an active challenge and start a new one after clearing it. |
| `;gitgud [delta\|random]` | Assigns a challenge at the requested rating offset, or picks a random eligible challenge within 400 rating points of your rounded Codeforces rating. Use `;gotgud` to claim points after solving it. |
| `;duel challenge @member [rating]` | Starts a rated duel at a minimum default difficulty of 800, or the lower participant's rounded rating minus 400 when that is higher. Choosing a difficulty or filtering by tags also counts toward duel ratings. |
| `;ranklist <contest_id> [+official]` | Shows contest standings for registered server members by default. For regular rounds, the table updates once virtual and out-of-competition results are available, and rating deltas apply to official participants. Use `+official` to limit the results to official participants. |
| `;ratedvc <contest_id> @member ...` | Schedules a rated virtual for a finished public Codeforces round or Gym. Run it in the channel configured with `;set_ratedvc_channel`, then start the virtual on Codeforces. HurónTLE posts local Elo changes after the contest window when scores are available. Ratings start at 1500 and each virtual's deltas sum to zero across its participants. |
| `;roleupdate publish here` | Lets moderators and administrators enable automatic announcements of official Codeforces rating changes in the current channel. The announcement includes gains and losses, sorted from highest to lowest delta. |

`;vcrated` is an alias for `;ratedvc`. Use `;vc` to get virtual contest recommendations. Moderators and administrators can use `;vcrecover [vc_id]` to retry processing a pending rated virtual.

`;upsolve` and `;gitgud` skip `*special problem` entries and share the challenge scoring below. The problem rating appears in the upsolve list and is hidden in the assigned challenge.

| Delta | −400 | −300 | −200 | −100 | 0 | +100 | +200 | +300 | +400 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Points | 1 | 2 | 3 | 5 | 8 | 13 | 21 | 34 | 55 |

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

Open pull requests against `master` in this fork. `HuronTLE tests` must pass before merging. The club's reviewers approve community PRs, and repository administrators can use the review exception from within a PR.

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
