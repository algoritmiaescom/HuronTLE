import datetime
import math
import random
import re
from collections import defaultdict
from collections.abc import Sequence

import discord
from discord import app_commands
from discord.ext import commands

from tle import constants
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    discord_common,
    paginator,
)
from tle.util.cache import ContestNotFound, ProblemsetNotCached
from tle.util.db.user_db_conn import Gitgud

_GITGUD_NO_SKIP_TIME = 3 * 60 * 60
_RECENCY_HALF_LIFE_SECONDS = 2 * 365.25 * 24 * 60 * 60
_LEGACY_GITGUD_SCORES = (2, 3, 5, 8, 12, 17, 23)
_GITGUD_MIN_DELTA = min(constants.GITGUD_POINTS_BY_DELTA)
_GITGUD_MAX_DELTA = max(constants.GITGUD_POINTS_BY_DELTA)


def _format_delta(delta: int) -> str:
    return f'{delta:+d}' if delta else '0'


def _format_delta_range(lower: int, upper: int) -> str:
    if lower == upper:
        return _format_delta(lower)
    return f'{_format_delta(lower)} to {_format_delta(upper)}'


_GITGUD_SCORING_HELP = '\n'.join(
    (
        'Delta  | '
        + ' | '.join(
            _format_delta(delta).rjust(4) for delta in constants.GITGUD_POINTS_BY_DELTA
        ),
        'Points | '
        + ' | '.join(
            f'{points:>4d}' for points in constants.GITGUD_POINTS_BY_DELTA.values()
        ),
    )
)
_UPSOLVE_PAGE_SIZE = 10
_POOL_PAGE_SIZE = 10
_POOL_MIN_COUNT = 1
_POOL_MAX_SIZE = 100
_POOL_DEFAULT_COUNT = 10
_POOL_DEFAULT_UPSOLVE_PCT = 0
_ADDPOOL_MAX_PROBLEMS = 10
_PROBLEM_ID_RE = re.compile(r'^(\d+)([A-Za-z][A-Za-z0-9]*)$')


class CodeforcesCogError(commands.CommandError):
    pass


class FillPoolModal(discord.ui.Modal, title='Fill Problem Pool'):
    count_input: discord.ui.Label['FillPoolModal'] = discord.ui.Label(
        text=f'Problems to add ({_POOL_MIN_COUNT}-{_POOL_MAX_SIZE})',
        description=(
            'Number of new problems to add to your pool '
            f'(max total pool size: {_POOL_MAX_SIZE}).'
        ),
        component=discord.ui.TextInput(
            default=str(_POOL_DEFAULT_COUNT),
            placeholder=str(_POOL_DEFAULT_COUNT),
            required=False,
            max_length=4,
        ),
    )
    upsolve_pct_input: discord.ui.Label['FillPoolModal'] = discord.ui.Label(
        text='Problems from available upsolving (%)',
        description=(
            'What percentage of the new problems should be taken from your '
            'available upsolving (0-100)?'
        ),
        component=discord.ui.TextInput(
            default=str(_POOL_DEFAULT_UPSOLVE_PCT),
            placeholder=str(_POOL_DEFAULT_UPSOLVE_PCT),
            required=False,
            max_length=4,
        ),
    )
    replace_input: discord.ui.Label['FillPoolModal'] = discord.ui.Label(
        text='Replace existing pool?',
        description='Choose whether to replace all problems currently in your pool.',
        component=discord.ui.Select(
            options=[
                discord.SelectOption(
                    label='No',
                    value='no',
                    description='Keep existing problems and add new ones',
                    default=True,
                ),
                discord.SelectOption(
                    label='Yes',
                    value='yes',
                    description='Replace all problems currently in your pool',
                ),
            ],
            required=False,
        ),
    )
    min_limit_input: discord.ui.Label['FillPoolModal'] = discord.ui.Label(
        text=(
            f'Minimum delta ({_format_delta(_GITGUD_MIN_DELTA)} '
            f'to {_format_delta(_GITGUD_MAX_DELTA)})'
        ),
        description=(
            'Lower rating offset relative to your rounded rating (multiple of 100).'
        ),
        component=discord.ui.TextInput(
            default=_format_delta(_GITGUD_MIN_DELTA),
            placeholder=_format_delta(_GITGUD_MIN_DELTA),
            required=False,
            max_length=6,
        ),
    )
    max_limit_input: discord.ui.Label['FillPoolModal'] = discord.ui.Label(
        text=(
            f'Maximum delta ({_format_delta(_GITGUD_MIN_DELTA)} '
            f'to {_format_delta(_GITGUD_MAX_DELTA)})'
        ),
        description=(
            'Upper rating offset relative to your rounded rating (multiple of 100).'
        ),
        component=discord.ui.TextInput(
            default=_format_delta(_GITGUD_MAX_DELTA),
            placeholder=_format_delta(_GITGUD_MAX_DELTA),
            required=False,
            max_length=6,
        ),
    )

    def __init__(self, cog: 'Codeforces') -> None:
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        user_id = interaction.user.id
        active = cf_common.active_groups['gitgud']
        if user_id in active:
            await interaction.response.send_message(
                embed=discord_common.embed_alert(
                    'You already have a challenge command running.'
                ),
                ephemeral=True,
            )
            return

        active.add(user_id)
        try:
            await interaction.response.defer()

            count_field = self.count_input.component
            upsolve_field = self.upsolve_pct_input.component
            replace_field = self.replace_input.component
            min_field = self.min_limit_input.component
            max_field = self.max_limit_input.component
            assert isinstance(count_field, discord.ui.TextInput)
            assert isinstance(upsolve_field, discord.ui.TextInput)
            assert isinstance(replace_field, discord.ui.Select)
            assert isinstance(min_field, discord.ui.TextInput)
            assert isinstance(max_field, discord.ui.TextInput)

            raw_count = count_field.value.strip()
            raw_upsolve_pct = upsolve_field.value.strip()
            raw_min = min_field.value.strip()
            raw_max = max_field.value.strip()

            try:
                count = int(raw_count) if raw_count else _POOL_DEFAULT_COUNT
            except ValueError as error:
                raise CodeforcesCogError(
                    f'Count must be an integer between {_POOL_MIN_COUNT} '
                    f'and {_POOL_MAX_SIZE}.'
                ) from error

            try:
                upsolve_pct = (
                    int(raw_upsolve_pct)
                    if raw_upsolve_pct
                    else _POOL_DEFAULT_UPSOLVE_PCT
                )
            except ValueError as error:
                raise CodeforcesCogError(
                    'Upsolve percentage must be an integer between 0 and 100.'
                ) from error

            selected_replace = replace_field.values[0] if replace_field.values else 'no'
            replace = selected_replace == 'yes'

            try:
                min_limit = int(raw_min) if raw_min else None
                max_limit = int(raw_max) if raw_max else None
            except ValueError as error:
                raise CodeforcesCogError(
                    'Delta limits must be integers (multiples of 100).'
                ) from error

            lower, upper = self.cog._resolve_delta_bounds(
                min_limit, max_limit, single_as_exact=False
            )

            handle = await self.cog.bot.user_db.get_handle(
                user_id, interaction.guild_id
            )
            if handle is None:
                raise cf_common.HandleNotRegisteredError(interaction.user)

            embed = await self.cog._execute_fillpool(
                user_id=user_id,
                handle=handle,
                count=count,
                upsolve_pct=upsolve_pct,
                replace=replace,
                lower=lower,
                upper=upper,
            )
            await interaction.followup.send(embed=embed)
        except (
            CodeforcesCogError,
            cf_common.ResolveHandleError,
            cf.CodeforcesApiError,
        ) as error:
            await interaction.followup.send(embed=discord_common.embed_alert(error))
        finally:
            active.discard(user_id)


class Codeforces(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.converter = commands.MemberConverter()

    @staticmethod
    def _validate_delta(delta: int) -> None:
        if delta % 100 != 0:
            raise CodeforcesCogError('Delta must be a multiple of 100.')

        scoring = constants.GITGUD_POINTS_BY_DELTA
        if delta not in scoring:
            raise CodeforcesCogError(
                f'Delta must range from {min(scoring)} to {max(scoring)}.'
            )

    @staticmethod
    def _clamp_delta(delta: int) -> int:
        scoring = constants.GITGUD_POINTS_BY_DELTA
        return min(scoring, key=lambda key: abs(key - delta))

    @classmethod
    def _resolve_delta_bounds(
        cls,
        min_limit: int | None,
        max_limit: int | None,
        *,
        single_as_exact: bool,
    ) -> tuple[int, int]:
        scoring = constants.GITGUD_POINTS_BY_DELTA
        min_allowed = min(scoring)
        max_allowed = max(scoring)

        if min_limit is None and max_limit is None:
            return min_allowed, max_allowed

        if single_as_exact:
            if max_limit is None:
                assert min_limit is not None
                lower = upper = min_limit
            else:
                lower = min_allowed if min_limit is None else min_limit
                upper = max_limit
        else:
            lower = min_allowed if min_limit is None else min_limit
            upper = max_allowed if max_limit is None else max_limit

        cls._validate_delta(lower)
        cls._validate_delta(upper)
        if lower > upper:
            raise CodeforcesCogError(
                'Minimum delta cannot be greater than maximum delta.'
            )
        return lower, upper

    @classmethod
    def _resolve_delta_range(
        cls,
        ctx: commands.Context,
        min_limit: int | None,
        max_limit: int | None,
    ) -> tuple[int, int]:
        return cls._resolve_delta_bounds(
            min_limit, max_limit, single_as_exact=ctx.interaction is None
        )

    async def _validate_gitgud_status(
        self, ctx: commands.Context, delta: int | None
    ) -> None:
        if delta is not None:
            self._validate_delta(delta)

        active_message = await self._active_challenge_message(ctx.message.author.id)
        if active_message is not None:
            raise CodeforcesCogError(active_message)

    async def _active_challenge_message(self, user_id: int) -> str | None:
        active = await self.bot.user_db.check_challenge(user_id)
        if active is None:
            return None
        _, _, name, contest_id, index, _ = active
        url = f'{cf.CONTEST_BASE_URL}{contest_id}/problem/{index}'
        return f'You have an active challenge {name} at {url}'

    async def _gitgud(
        self, ctx: commands.Context, handle: str, problem: cf.Problem, delta: int
    ) -> None:
        # The caller of this function is responsible for calling
        # `_validate_gitgud_status` first.
        user_id = ctx.author.id

        issue_time = datetime.datetime.now().timestamp()
        rc = await self.bot.user_db.new_challenge(user_id, issue_time, problem, delta)
        if rc != 1:
            raise CodeforcesCogError(
                'Your challenge has already been added to the database!'
            )

        title = f'{problem.index}. {problem.name}'
        desc = self.bot.cf_cache.contest_cache.get_contest(problem.contestId).name
        embed = discord.Embed(title=title, url=problem.url, description=desc)
        await ctx.send(f'Challenge problem for `{handle}`', embed=embed)

    def _pick_recency_weighted_problem(
        self, problems: Sequence[cf.Problem]
    ) -> cf.Problem:
        timestamps = [
            self.bot.cf_cache.contest_cache.get_contest(
                problem.contestId
            ).startTimeSeconds
            or 0
            for problem in problems
        ]
        latest = max(timestamps)
        weights = [
            0.5 ** ((latest - ts) / _RECENCY_HALF_LIFE_SECONDS) for ts in timestamps
        ]
        return random.choices(problems, weights=weights, k=1)[0]

    def _sample_recency_weighted_problems(
        self, problems: Sequence[cf.Problem], k: int
    ) -> list[cf.Problem]:
        if k <= 0 or not problems:
            return []
        if k >= len(problems):
            return list(problems)
        timestamps = [
            self.bot.cf_cache.contest_cache.get_contest(
                problem.contestId
            ).startTimeSeconds
            or 0
            for problem in problems
        ]
        latest = max(timestamps)
        weights = [
            0.5 ** ((latest - ts) / _RECENCY_HALF_LIFE_SECONDS) for ts in timestamps
        ]
        keyed = [
            (math.log(max(random.random(), 1e-300)) / weight, problem)
            for weight, problem in zip(weights, problems, strict=True)
        ]
        keyed.sort(key=lambda item: item[0], reverse=True)
        return [problem for _, problem in keyed[:k]]

    async def _load_clean_pool(
        self, user_id: int, solved_ok: set[str]
    ) -> list[cf.Problem]:
        rows = await self.bot.user_db.get_pool(user_id)
        if not rows:
            return []

        solved_in_pool = [
            row.problem_name for row in rows if row.problem_name in solved_ok
        ]
        if solved_in_pool:
            await self.bot.user_db.remove_from_pool(user_id, solved_in_pool)

        problem_by_name = self.bot.cf_cache.problem_cache.problem_by_name
        pool_problems: list[cf.Problem] = []
        seen: set[str] = set()
        for row in rows:
            name = row.problem_name
            if name in solved_ok or name in seen:
                continue
            prob = problem_by_name.get(name)
            if prob is None or prob.rating is None:
                continue
            seen.add(name)
            pool_problems.append(prob)

        pool_problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
                or 0
            ),
            reverse=True,
        )
        return pool_problems

    async def _execute_fillpool(
        self,
        *,
        user_id: int,
        handle: str,
        count: int,
        upsolve_pct: int,
        replace: bool,
        lower: int,
        upper: int,
    ) -> discord.Embed:
        if not _POOL_MIN_COUNT <= count <= _POOL_MAX_SIZE:
            raise CodeforcesCogError(
                f'Count must be between {_POOL_MIN_COUNT} and {_POOL_MAX_SIZE}.'
            )
        if not 0 <= upsolve_pct <= 100:
            raise CodeforcesCogError('Upsolve percentage must be between 0 and 100.')

        user = await self.bot.user_db.fetch_cf_user(handle)
        rating = round(user.effective_rating, -2)
        submissions = await cf.user.status(handle=handle)
        solved_ok = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}
        attempted = {sub.problem.name for sub in submissions}

        existing_rows = await self.bot.user_db.get_pool(user_id)
        solved_in_pool = [
            row.problem_name for row in existing_rows if row.problem_name in solved_ok
        ]
        unsolved_rows = [
            row for row in existing_rows if row.problem_name not in solved_ok
        ]

        if not replace:
            remaining_capacity = _POOL_MAX_SIZE - len(unsolved_rows)
            if count > remaining_capacity:
                raise CodeforcesCogError(
                    f'Pool currently has {len(unsolved_rows)}/{_POOL_MAX_SIZE} '
                    f'problems; you can add at most {remaining_capacity} more '
                    '(or set replace to true).'
                )

        excluded_names: set[str] = (
            set() if replace else {row.problem_name for row in unsolved_rows}
        )
        contests = {
            sub.contestId
            for sub in submissions
            if sub.contestId is not None
            and sub.author.participantType
            in ('CONTESTANT', 'VIRTUAL', 'OUT_OF_COMPETITION')
        }

        upsolve_candidates: list[cf.Problem] = []
        seen_upsolve: set[str] = set()
        for prob in self.bot.cf_cache.problem_cache.problems:
            if (
                prob.name not in solved_ok
                and prob.name not in excluded_names
                and prob.name not in seen_upsolve
                and not cf_common.is_nonstandard_problem(prob)
                and prob.contestId in contests
                and prob.rating is not None
                and lower <= prob.rating - rating <= upper
            ):
                seen_upsolve.add(prob.name)
                upsolve_candidates.append(prob)

        upsolve_target = round(count * upsolve_pct / 100)
        selected_upsolve = self._sample_recency_weighted_problems(
            upsolve_candidates, upsolve_target
        )
        excluded_names.update(prob.name for prob in selected_upsolve)

        general_target = count - len(selected_upsolve)
        general_candidates: list[cf.Problem] = []
        seen_general: set[str] = set()
        for prob in self.bot.cf_cache.problem_cache.problems:
            if (
                prob.rating is not None
                and lower <= prob.rating - rating <= upper
                and prob.name not in attempted
                and prob.name not in excluded_names
                and prob.name not in seen_general
                and not cf_common.is_nonstandard_problem(prob)
                and (
                    prob.contestId is None
                    or not cf_common.is_contest_writer(prob.contestId, handle)
                )
            ):
                seen_general.add(prob.name)
                general_candidates.append(prob)

        selected_general = self._sample_recency_weighted_problems(
            general_candidates, general_target
        )
        selected = selected_upsolve + selected_general

        if not selected:
            raise CodeforcesCogError(
                'No eligible problems found within the search parameters.'
            )

        if replace:
            await self.bot.user_db.replace_pool(user_id, selected)
            final_pool_size = len(selected)
            cached_final_probs = selected
        else:
            await self.bot.user_db.update_pool(user_id, solved_in_pool, selected)
            final_pool_size = len(unsolved_rows) + len(selected)
            problem_by_name = self.bot.cf_cache.problem_cache.problem_by_name
            existing_cached = [
                prob
                for row in unsolved_rows
                if (prob := problem_by_name.get(row.problem_name)) is not None
                and prob.rating is not None
            ]
            cached_final_probs = existing_cached + selected

        ratings = [
            prob.rating for prob in cached_final_probs if prob.rating is not None
        ]
        min_rating, max_rating = min(ratings), max(ratings)
        rating_range = (
            str(min_rating)
            if min_rating == max_rating
            else f'{min_rating}–{max_rating}'
        )
        added_value = (
            f'{len(selected)} (of {count} requested)'
            if len(selected) < count
            else str(len(selected))
        )

        title = (
            f'Problem pool replaced for `{handle}`'
            if replace
            else f'Problem pool updated for `{handle}`'
        )
        embed = discord_common.cf_color_embed(title=title)
        embed.add_field(name='Problems added', value=added_value, inline=True)
        embed.add_field(
            name='Breakdown',
            value=f'{len(selected_upsolve)} upsolve, {len(selected_general)} general',
            inline=True,
        )
        embed.add_field(
            name='Delta range',
            value=_format_delta_range(lower, upper),
            inline=True,
        )
        embed.add_field(
            name='Current pool size',
            value=f'{final_pool_size} / {_POOL_MAX_SIZE}',
            inline=True,
        )
        embed.add_field(
            name='Pool rating range',
            value=rating_range,
            inline=True,
        )
        return embed

    @commands.hybrid_command(
        brief='Pick or browse your problem pool',
        usage='[number|random]',
        help=(
            'Browse your personal problem pool or start a challenge from it.\n'
            'With no arguments, shows a paginated table of your pool with '
            'ratings (sorted from newest to oldest contest).\n'
            'Use random to pick uniformly from your pool, or pass a number '
            'from the list to assign that specific problem (rating is hidden '
            'in the assigned challenge).\n'
            'Solving via ;gotgud awards standard points (clamped to the '
            'nearest scoring limit if your rating changed) and removes the '
            'problem from your pool. Problems solved directly on Codeforces '
            'are removed automatically. Skipping with ;nogud keeps the '
            'problem in your pool unless it was replaced with ;fillpool.\n'
            + _GITGUD_SCORING_HELP
        ),
    )
    @cf_common.user_guard(group='gitgud')
    async def pool(
        self,
        ctx: commands.Context,
        choice: str | None = None,
    ) -> None:
        choice_mode = choice.casefold() if choice is not None else None
        is_random = choice_mode == 'random'
        position: int | None = None
        if choice is not None and not is_random:
            try:
                position = int(choice)
            except ValueError as error:
                raise CodeforcesCogError(
                    'Choose a problem number or use random.'
                ) from error

        active_message = await self._active_challenge_message(ctx.message.author.id)
        if active_message is not None:
            await ctx.send(active_message)

        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        user = await self.bot.user_db.fetch_cf_user(handle)
        rating = round(user.effective_rating, -2)
        submissions = await cf.user.status(handle=handle)
        solved_ok = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}
        pool_problems = await self._load_clean_pool(ctx.message.author.id, solved_ok)

        if not pool_problems:
            raise CodeforcesCogError(
                'Your problem pool is empty. Use ;fillpool to add problems.'
            )

        if active_message is None and is_random:
            problem = random.choice(pool_problems)
            delta = self._clamp_delta(problem.rating - rating)
            await self._gitgud(ctx, handle, problem, delta)
            return

        if active_message is None and position is not None:
            if 1 <= position <= len(pool_problems):
                problem = pool_problems[position - 1]
                delta = self._clamp_delta(problem.rating - rating)
                await self._gitgud(ctx, handle, problem, delta)
                return

        indexed_problems = list(enumerate(pool_problems, start=1))
        title = f'Select a problem from your pool (1-{len(pool_problems)}):'
        pages = []
        for chunk in paginator.chunkify(indexed_problems, _POOL_PAGE_SIZE):
            description = '\n'.join(
                f'{number}: [{problem.name}]({problem.url}) [{problem.rating}]'
                for number, problem in chunk
            )
            embed = discord_common.cf_color_embed(title=title, description=description)
            pages.append((None, embed))
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(
        brief='Fill or replace your problem pool',
        usage='[count] [upsolve_pct] [replace] [min_limit [max_limit]]',
        help=(
            'Fill your personal problem pool with new unique problems.\n'
            f'count: number of new problems to add ({_POOL_MIN_COUNT}-'
            f'{_POOL_MAX_SIZE}, default {_POOL_DEFAULT_COUNT}; max total pool '
            f'size is {_POOL_MAX_SIZE}).\n'
            'upsolve_pct: percentage (0-100, default 0) taken from your '
            'available upsolving problems, rounded to the nearest integer; if '
            'fewer upsolving problems are available, all of them are taken and '
            'the rest are filled from general eligible problems.\n'
            'replace: true/false (default false) to replace your existing '
            'pool.\n'
            'min_limit / max_limit: optional delta range relative to your '
            f'rounded rating (default {_format_delta(_GITGUD_MIN_DELTA)} to '
            f'{_format_delta(_GITGUD_MAX_DELTA)}; pass a single delta for an '
            'exact offset).\n'
            'Sampling uses exponential recency weighting (2-year half-life) '
            'without duplicates and returns a summary without listing the '
            'problems. Using /fillpool opens a Discord form (Modal).\n'
            + _GITGUD_SCORING_HELP
        ),
    )
    @cf_common.user_guard(group='gitgud')
    async def fillpool(
        self,
        ctx: commands.Context,
        count: int = _POOL_DEFAULT_COUNT,
        upsolve_pct: int = _POOL_DEFAULT_UPSOLVE_PCT,
        replace: bool = False,
        min_limit: int | None = None,
        max_limit: int | None = None,
    ) -> None:
        lower, upper = self._resolve_delta_bounds(
            min_limit, max_limit, single_as_exact=True
        )
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        embed = await self._execute_fillpool(
            user_id=ctx.message.author.id,
            handle=handle,
            count=count,
            upsolve_pct=upsolve_pct,
            replace=replace,
            lower=lower,
            upper=upper,
        )
        await ctx.send(embed=embed)

    @app_commands.command(
        name='fillpool',
        description='Open a form to fill or replace your personal problem pool',
    )
    async def fillpool_slash(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(FillPoolModal(self))

    async def _resolve_problem_by_id(
        self,
        contest_id: int,
        index: str,
        problem_by_key: dict[tuple[int, str], cf.Problem],
        fetched_contests: dict[int, tuple[cf.Contest | None, list[cf.Problem]]],
    ) -> tuple[cf.Problem | None, str | None]:
        direct = problem_by_key.get((contest_id, index))
        if direct is not None:
            return direct, None

        if contest_id not in fetched_contests:
            target_contest: cf.Contest | None = None
            problemset: list[cf.Problem] = []
            try:
                problemset = await self.bot.cf_cache.problemset_cache.get_problemset(
                    contest_id
                )
                try:
                    target_contest = self.bot.cf_cache.contest_cache.get_contest(
                        contest_id
                    )
                except ContestNotFound:
                    target_contest = None
            except ProblemsetNotCached:
                if contest_id < cf.GYM_ID_THRESHOLD:
                    try:
                        (
                            target_contest,
                            problemset,
                            _,
                        ) = await cf.contest.public_standings(
                            contest_id=contest_id, include_rows=False
                        )
                    except cf.CodeforcesApiError:
                        target_contest, problemset = None, []
            fetched_contests[contest_id] = (target_contest, problemset)
        else:
            target_contest, problemset = fetched_contests[contest_id]

        matched = next((p for p in problemset if p.index.upper() == index), None)
        if matched is None:
            return None, 'problem not found.'

        canonical = self.bot.cf_cache.problem_cache.problem_by_name.get(matched.name)
        if canonical is None:
            return None, 'problem has no rating or is not in the rated problemset.'

        if (
            target_contest is not None
            and target_contest.startTimeSeconds is not None
            and canonical.contestId is not None
        ):
            try:
                canonical_contest = self.bot.cf_cache.contest_cache.get_contest(
                    canonical.contestId
                )
            except ContestNotFound:
                canonical_contest = None
            if (
                canonical_contest is not None
                and canonical_contest.startTimeSeconds is not None
                and abs(
                    canonical_contest.startTimeSeconds - target_contest.startTimeSeconds
                )
                > 24 * 60 * 60
            ):
                return None, 'problem is not available in the rated problem cache.'

        return canonical, None

    @commands.hybrid_command(
        brief='Add specific problems to your pool',
        usage='<problem_id...>',
        help=(
            f'Add up to {_ADDPOOL_MAX_PROBLEMS} specific Codeforces problems '
            'to your personal pool.\n'
            'Pass space-separated problem IDs strictly in the format 1900C or '
            '1900C1.\n'
            'Shared problems across multiple divisions are automatically '
            'resolved to the canonical cached problem.\n'
            'Returns a summary of added and skipped problems; if any problem '
            'fails, a second alert message explains the reason for the first '
            'failure.\n' + _GITGUD_SCORING_HELP
        ),
    )
    @cf_common.user_guard(group='gitgud')
    async def addpool(
        self,
        ctx: commands.Context,
        *,
        problems: str | None = commands.parameter(
            default=None,
            description=(
                f'Space-separated problem IDs, up to {_ADDPOOL_MAX_PROBLEMS}, '
                'e.g. 1900C 1901C1.'
            ),
        ),
    ) -> None:
        tokens = problems.split() if problems else []
        if not tokens:
            raise CodeforcesCogError(
                f'Provide at least one problem ID (up to {_ADDPOOL_MAX_PROBLEMS}, '
                'e.g. ;addpool 1900C 1901C1).'
            )
        if len(tokens) > _ADDPOOL_MAX_PROBLEMS:
            raise CodeforcesCogError(
                f'You can add at most {_ADDPOOL_MAX_PROBLEMS} problems at a time.'
            )

        if ctx.interaction is not None:
            await ctx.defer()

        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        user_id = ctx.message.author.id
        user = await self.bot.user_db.fetch_cf_user(handle)
        rating = round(user.effective_rating, -2)
        submissions = await cf.user.status(handle=handle)
        solved_ok = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}

        existing_rows = await self.bot.user_db.get_pool(user_id)
        solved_in_pool = [
            row.problem_name for row in existing_rows if row.problem_name in solved_ok
        ]
        unsolved_rows = [
            row for row in existing_rows if row.problem_name not in solved_ok
        ]
        existing_names = {row.problem_name for row in unsolved_rows}

        problem_by_key: dict[tuple[int, str], cf.Problem] = {
            (prob.contestId, prob.index.upper()): prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.contestId is not None
        }
        fetched_contests: dict[int, tuple[cf.Contest | None, list[cf.Problem]]] = {}

        added_problems: list[cf.Problem] = []
        added_names: set[str] = set()
        failed_entries: list[tuple[str, str]] = []

        for token in tokens:
            match = _PROBLEM_ID_RE.match(token)
            if not match:
                failed_entries.append(
                    (
                        token,
                        'invalid problem ID format (expected e.g. 1900C or 1900C1).',
                    )
                )
                continue

            contest_id = int(match.group(1))
            index = match.group(2).upper()
            problem, error_reason = await self._resolve_problem_by_id(
                contest_id, index, problem_by_key, fetched_contests
            )
            if problem is None:
                failed_entries.append((token, error_reason or 'problem not found.'))
                continue

            if problem.rating is None:
                failed_entries.append((token, 'problem has no rating.'))
                continue

            if cf_common.is_nonstandard_problem(problem):
                failed_entries.append(
                    (token, 'problem is special or from a non-standard contest.')
                )
                continue

            if problem.contestId is not None and cf_common.is_contest_writer(
                problem.contestId, handle
            ):
                failed_entries.append((token, 'you are a writer for this contest.'))
                continue

            if problem.name in solved_ok:
                failed_entries.append((token, 'you have already solved this problem.'))
                continue

            delta = problem.rating - rating
            if delta not in constants.GITGUD_POINTS_BY_DELTA:
                failed_entries.append(
                    (
                        token,
                        f'problem rating ({problem.rating}) is outside your '
                        f'allowed delta range ({_format_delta(_GITGUD_MIN_DELTA)} '
                        f'to {_format_delta(_GITGUD_MAX_DELTA)}).',
                    )
                )
                continue

            if problem.name in existing_names:
                failed_entries.append((token, 'problem is already in your pool.'))
                continue

            if problem.name in added_names:
                failed_entries.append((token, 'duplicate problem in request.'))
                continue

            if len(unsolved_rows) + len(added_problems) >= _POOL_MAX_SIZE:
                failed_entries.append(
                    (token, f'your pool is full ({_POOL_MAX_SIZE}/{_POOL_MAX_SIZE}).')
                )
                continue

            added_names.add(problem.name)
            added_problems.append(problem)

        if added_problems:
            await self.bot.user_db.update_pool(user_id, solved_in_pool, added_problems)
            final_pool_size = len(unsolved_rows) + len(added_problems)
        else:
            final_pool_size = len(existing_rows)

        title = (
            f'Problem pool updated for `{handle}`'
            if added_problems
            else f'Problem pool unchanged for `{handle}`'
        )
        embed = discord_common.cf_color_embed(title=title)
        embed.add_field(name='Added', value=str(len(added_problems)), inline=True)
        embed.add_field(name='Not added', value=str(len(failed_entries)), inline=True)
        embed.add_field(
            name='Current pool size',
            value=f'{final_pool_size} / {_POOL_MAX_SIZE}',
            inline=True,
        )
        if added_problems:
            added_lines = '\n'.join(
                f'{prob.contest_identifier}: [{prob.name}]({prob.url}) [{prob.rating}]'
                for prob in added_problems
            )
            embed.add_field(name='Added problems', value=added_lines, inline=False)
        if failed_entries:
            failed_list = ', '.join(f'`{tok}`' for tok, _ in failed_entries)
            embed.add_field(name='Not added problems', value=failed_list, inline=False)

        await ctx.send(embed=embed)

        if failed_entries:
            first_token, first_reason = failed_entries[0]
            await ctx.send(
                embed=discord_common.embed_alert(
                    f'Could not add `{first_token}`: {first_reason}'
                )
            )

    @commands.hybrid_command(
        brief='Upsolve a problem',
        usage='[number|random|lowest|highest] [min_limit [max_limit]]',
        help=(
            'Request an unsolved problem from a contest you participated in.\n'
            'Choose a number from the list, use random for any eligible problem '
            f'within {_format_delta(_GITGUD_MIN_DELTA)} to '
            f'{_format_delta(_GITGUD_MAX_DELTA)} rating points, or use lowest / '
            'highest to pick among the lowest- or highest-rated eligible '
            'problems. Random, lowest, and highest favor more recent problems '
            '(exponential decay with a 2-year half-life).\n'
            'Optionally filter by delta range: pass min_limit and max_limit '
            '(or a single delta with random/lowest/highest) with the prefix '
            'command, or set min_limit and/or max_limit independently in the '
            'slash command.\n' + _GITGUD_SCORING_HELP
        ),
    )
    @cf_common.user_guard(group='gitgud')
    async def upsolve(
        self,
        ctx: commands.Context,
        choice: str | None = None,
        min_limit: int | None = None,
        max_limit: int | None = None,
    ) -> None:
        choice_mode = choice.casefold() if choice is not None else None
        auto_pick_mode = (
            choice_mode if choice_mode in ('random', 'lowest', 'highest') else None
        )
        position: int | None = None
        has_range_filter = min_limit is not None or max_limit is not None

        if auto_pick_mode is not None or choice is None:
            lower, upper = self._resolve_delta_range(ctx, min_limit, max_limit)
        else:
            try:
                first_int = int(choice)
            except ValueError as error:
                raise CodeforcesCogError(
                    'Choose a problem number or use random, lowest, or highest.'
                ) from error

            if ctx.interaction is None and min_limit is not None and max_limit is None:
                lower, upper = self._resolve_delta_range(ctx, first_int, min_limit)
                has_range_filter = True
            else:
                position = first_int
                lower, upper = self._resolve_delta_range(ctx, min_limit, max_limit)

        active_message = await self._active_challenge_message(ctx.message.author.id)
        if active_message is not None:
            await ctx.send(active_message)
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        user = await self.bot.user_db.fetch_cf_user(handle)
        rating = round(user.effective_rating, -2)
        submissions = await cf.user.status(handle=handle)
        contests = {
            sub.contestId
            for sub in submissions
            if sub.contestId is not None
            and sub.author.participantType
            in ('CONTESTANT', 'VIRTUAL', 'OUT_OF_COMPETITION')
        }
        solved = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}
        all_problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.name not in solved
            and not cf_common.is_nonstandard_problem(prob)
            and prob.contestId in contests
            and prob.rating is not None
            and prob.rating - rating in constants.GITGUD_POINTS_BY_DELTA
        ]
        all_problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
            ),
            reverse=True,
        )
        indexed_problems = [
            (number, prob)
            for number, prob in enumerate(all_problems, start=1)
            if lower <= prob.rating - rating <= upper
        ]

        if not indexed_problems:
            raise CodeforcesCogError('Problems not found within the search parameters')

        if auto_pick_mode is not None and active_message is None:
            candidates = [prob for _, prob in indexed_problems]
            if auto_pick_mode == 'lowest':
                target_rating = min(prob.rating for prob in candidates)
                candidates = [
                    prob for prob in candidates if prob.rating == target_rating
                ]
            elif auto_pick_mode == 'highest':
                target_rating = max(prob.rating for prob in candidates)
                candidates = [
                    prob for prob in candidates if prob.rating == target_rating
                ]
            problem = self._pick_recency_weighted_problem(candidates)
            await self._gitgud(ctx, handle, problem, problem.rating - rating)
            return

        if active_message is None and position is not None:
            selected = next(
                (prob for number, prob in indexed_problems if number == position),
                None,
            )
            if selected is not None:
                await self._gitgud(ctx, handle, selected, selected.rating - rating)
                return
            if has_range_filter:
                range_label = _format_delta_range(lower, upper)
                await ctx.send(
                    f'Problem {position} is not in the selected delta range '
                    f'({range_label}).'
                )

        if has_range_filter:
            range_label = _format_delta_range(lower, upper)
            title = (
                f'Select a problem to upsolve '
                f'({len(indexed_problems)} in {range_label}):'
            )
        else:
            title = f'Select a problem to upsolve (1-{len(all_problems)}):'

        pages = []
        for chunk in paginator.chunkify(indexed_problems, _UPSOLVE_PAGE_SIZE):
            description = '\n'.join(
                f'{number}: [{problem.name}]({problem.url}) [{problem.rating}]'
                for number, problem in chunk
            )
            embed = discord_common.cf_color_embed(title=title, description=description)
            pages.append((None, embed))
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(brief='Recommend a problem', usage='[+tag..] [~tag..] [rating]')
    @cf_common.user_guard(group='gitgud')
    async def gimme(self, ctx: commands.Context, *args: str) -> None:
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        cf_user = await self.bot.user_db.fetch_cf_user(handle)
        rating = round(cf_user.effective_rating, -2)
        tags = cf_common.parse_tags(args, prefix='+')
        bantags = cf_common.parse_tags(args, prefix='~')
        rating = cf_common.parse_rating(args, rating)

        submissions = await cf.user.status(handle=handle)
        solved = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}

        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.rating == rating
            and prob.name not in solved
            and not prob.is_special()
            and not cf_common.is_contest_writer(prob.contestId, handle)
            and prob.matches_all_tags(tags)
            and not prob.matches_any_tag(bantags)
        ]

        if not problems:
            raise CodeforcesCogError('Problems not found within the search parameters')

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
            )
        )

        choice = max([random.randrange(len(problems)) for _ in range(2)])
        problem = problems[choice]

        title = f'{problem.index}. {problem.name}'
        desc = self.bot.cf_cache.contest_cache.get_contest(problem.contestId).name
        embed = discord.Embed(title=title, url=problem.url, description=desc)
        embed.add_field(name='Rating', value=problem.rating)
        if tags:
            tagslist = ', '.join(problem.get_matched_tags(tags))
            embed.add_field(name='Matched tags', value=tagslist)
        await ctx.send(f'Recommended problem for `{handle}`', embed=embed)

    @commands.command(
        brief='List solved problems',
        usage='[handles] [+hardest] [+practice] [+contest] [+virtual] [+outof] [+team] [+tag..] [~tag..] [r>=rating] [r<=rating] [d>=[[dd]mm]yyyy] [d<[[dd]mm]yyyy] [c+marker..] [i+index..]',  # noqa: E501
    )
    async def stalk(self, ctx: commands.Context, *args: str) -> None:
        """Print problems solved by user sorted by time (default) or rating.
        All submission types are included by default (practice, contest, etc.)
        """
        (hardest,), remaining = cf_common.filter_flags(args, ['+hardest'])
        filt = cf_common.SubFilter(False)
        filtered_args = filt.parse(remaining)
        handles = filtered_args or ['!' + str(ctx.author)]
        handles = await cf_common.resolve_handles(ctx, self.converter, handles)
        all_subs = [await cf.user.status(handle=handle) for handle in handles]
        submissions = [sub for subs in all_subs for sub in subs]
        submissions = filt.filter_subs(submissions)

        if not submissions:
            raise CodeforcesCogError(
                'Submissions not found within the search parameters'
            )

        if hardest:
            submissions.sort(
                key=lambda sub: (sub.problem.rating or 0, sub.creationTimeSeconds),
                reverse=True,
            )
        else:
            submissions.sort(key=lambda sub: sub.creationTimeSeconds, reverse=True)

        def make_line(sub: cf.Submission) -> str:
            data = (
                f'[{sub.problem.name}]({sub.problem.url})',
                f'[{sub.problem.rating if sub.problem.rating else "?"}]',
                f'({cf_common.days_ago(sub.creationTimeSeconds)})',
            )
            return '\N{EN SPACE}'.join(data)

        def make_page(chunk: Sequence[cf.Submission]) -> tuple[str, discord.Embed]:
            title = '{} solved problems by `{}`'.format(
                'Hardest' if hardest else 'Recently', '`, `'.join(handles)
            )
            hist_str = '\n'.join(make_line(sub) for sub in chunk)
            embed = discord_common.cf_color_embed(description=hist_str)
            return title, embed

        pages = [
            make_page(chunk) for chunk in paginator.chunkify(submissions[:100], 10)
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(brief='Create a mashup', usage='[handles] [+tag..] [~tag..]')
    async def mashup(self, ctx: commands.Context, *args: str) -> None:
        """Create a mashup contest.

        The contest uses problems within +-100 of average rating of handles provided.
        Add tags with "+" before them.
        Ban tags with "~" before them.
        """
        handles: list[str] = [arg for arg in args if arg[0] not in '+~']
        tags = cf_common.parse_tags(args, prefix='+')
        bantags = cf_common.parse_tags(args, prefix='~')

        handles = handles or ['!' + str(ctx.author)]
        handles = await cf_common.resolve_handles(ctx, self.converter, handles)
        resp = [await cf.user.status(handle=handle) for handle in handles]
        submissions = [sub for user in resp for sub in user]
        solved = {sub.problem.name for sub in submissions}
        info = await cf.user.info(handles=handles)
        rating = int(
            round(sum(user.effective_rating for user in info) / len(handles), -2)
        )
        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if abs(prob.rating - rating) <= 100
            and prob.name not in solved
            and not any(
                cf_common.is_contest_writer(prob.contestId, handle)
                for handle in handles
            )
            and not cf_common.is_nonstandard_problem(prob)
            and prob.matches_all_tags(tags)
            and not prob.matches_any_tag(bantags)
        ]

        if len(problems) < 4:
            raise CodeforcesCogError('Problems not found within the search parameters')

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
            )
        )

        choices: list[int] = []
        for i in range(4):
            k = max(random.randrange(len(problems) - i) for _ in range(2))
            for c in choices:
                if k >= c:
                    k += 1
            choices.append(k)
            choices.sort()

        problems = list(reversed([problems[k] for k in choices]))
        msg = '\n'.join(
            f'{"ABCD"[i]}: [{p.name}]({p.url}) [{p.rating}]'
            for i, p in enumerate(problems)
        )
        str_handles = '`, `'.join(handles)
        embed = discord_common.cf_color_embed(description=msg)
        await ctx.send(f'Mashup contest for `{str_handles}`', embed=embed)

    @commands.hybrid_command(
        brief='Challenge',
        usage='[min_limit [max_limit]]',
        help=(
            'Request a problem for gitgud points.\n'
            'With no arguments, picks an eligible problem within '
            f'{_format_delta(_GITGUD_MIN_DELTA)} to '
            f'{_format_delta(_GITGUD_MAX_DELTA)} rating points.\n'
            'Selection favors more recent problems (exponential decay with a '
            '2-year half-life).\n'
            'Pass a single delta (e.g. ;gitgud 0) for an exact offset, or '
            'min_limit and max_limit for a range. In the slash command, '
            'min_limit and max_limit can be set independently.\n' + _GITGUD_SCORING_HELP
        ),
    )
    @cf_common.user_guard(group='gitgud')
    async def gitgud(
        self,
        ctx: commands.Context,
        min_limit: int | None = None,
        max_limit: int | None = None,
    ) -> None:
        lower, upper = self._resolve_delta_range(ctx, min_limit, max_limit)
        await self._validate_gitgud_status(ctx, None)
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        user = await self.bot.user_db.fetch_cf_user(handle)
        rating = round(user.effective_rating, -2)
        submissions = await cf.user.status(handle=handle)
        solved = {sub.problem.name for sub in submissions}

        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.rating is not None
            and prob.rating - rating in constants.GITGUD_POINTS_BY_DELTA
            and lower <= prob.rating - rating <= upper
            and prob.name not in solved
        ]

        def check(problem: cf.Problem) -> bool:
            return not cf_common.is_nonstandard_problem(problem) and (
                problem.contestId is None
                or not cf_common.is_contest_writer(problem.contestId, handle)
            )

        problems = list(filter(check, problems))
        if not problems:
            raise CodeforcesCogError('No problem to assign')

        problem = self._pick_recency_weighted_problem(problems)
        await self._gitgud(ctx, handle, problem, problem.rating - rating)

    @commands.hybrid_command(
        brief='Show active gitgud challenge',
        usage='[member]',
        help=(
            "Show your active gitgud challenge (or another member's) without "
            'assigning, claiming, or skipping it.\n'
            'Displays the problem link (with rating hidden), how long ago it was '
            'assigned, and when ;nogud becomes available.'
        ),
    )
    async def active_challenge(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        target = member or ctx.author
        active = await self.bot.user_db.check_challenge(target.id)
        if not active:
            if target.id == ctx.author.id:
                raise CodeforcesCogError('You do not have an active challenge')
            raise CodeforcesCogError(
                f'{target.mention} does not have an active challenge'
            )

        _, issue_time, name, contest_id, index, _ = active
        url = f'{cf.CONTEST_BASE_URL}{contest_id}/problem/{index}'
        try:
            contest_name = self.bot.cf_cache.contest_cache.get_contest(contest_id).name
        except ContestNotFound:
            contest_name = None

        now = int(datetime.datetime.now().timestamp())
        elapsed = max(0, now - issue_time)
        assigned_ago = f'{cf_common.pretty_time_format(elapsed)} ago'

        if now - issue_time < _GITGUD_NO_SKIP_TIME:
            skip_time = cf_common.pretty_time_format(
                issue_time + _GITGUD_NO_SKIP_TIME - now
            )
            nogud_status = f'Available in {skip_time}'
        else:
            nogud_status = 'Available now'

        title = f'{index}. {name}'
        embed = discord.Embed(title=title, url=url, description=contest_name)
        embed.add_field(name='Assigned', value=assigned_ago, inline=True)
        embed.add_field(name='Skip (;nogud)', value=nogud_status, inline=True)

        display_name = discord.utils.escape_mentions(target.display_name)
        await ctx.send(f'Active challenge for `{display_name}`', embed=embed)

    @commands.hybrid_command(brief='Print user gitgud history')
    async def gitlog(
        self, ctx: commands.Context, member: discord.Member | None = None
    ) -> None:
        """Displays the list of gitgud problems issued to the specified member,
        excluding those noguded by admins. If the challenge was completed, time
        of completion and amount of points gained will also be displayed.
        """

        def make_line(entry: tuple) -> str:
            _, finish, name, _, _, delta, status, points = entry
            problem = self.bot.cf_cache.problem_cache.problem_by_name[name]
            line = f'[{name}]({problem.url})\N{EN SPACE}[{problem.rating}]'
            if finish is not None and status == Gitgud.GOTGUD:
                time_str = cf_common.days_ago(finish)
                if points is None:
                    points = _LEGACY_GITGUD_SCORES[delta // 100 + 3]
                line += f'\N{EN SPACE}{time_str}\N{EN SPACE}[{points:+}]'
            return line

        def make_page(chunk: Sequence[tuple]) -> tuple[str, discord.Embed]:
            message = discord.utils.escape_mentions(
                f'gitgud log for {member.display_name}'
            )
            log_str = '\n'.join(make_line(entry) for entry in chunk)
            embed = discord_common.cf_color_embed(description=log_str)
            return message, embed

        assert isinstance(ctx.author, discord.Member)
        member = member or ctx.author
        data = await self.bot.user_db.gitlog(member.id)
        if not data:
            raise CodeforcesCogError(f'{member.mention} has no gitgud history.')

        pages = [make_page(chunk) for chunk in paginator.chunkify(data, 7)]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.hybrid_command(brief='Report challenge completion')
    @cf_common.user_guard(group='gitgud')
    async def gotgud(self, ctx: commands.Context) -> None:
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        user_id = ctx.message.author.id
        active = await self.bot.user_db.check_challenge(user_id)
        if not active:
            raise CodeforcesCogError('You do not have an active challenge')

        submissions = await cf.user.status(handle=handle)
        solved = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}

        challenge_id, issue_time, name, contestId, index, delta = active
        if name not in solved:
            raise CodeforcesCogError("You haven't completed your challenge.")

        points = constants.GITGUD_POINTS_BY_DELTA[self._clamp_delta(delta)]
        finish_time = int(datetime.datetime.now().timestamp())
        rc = await self.bot.user_db.complete_challenge(
            user_id, challenge_id, finish_time, points
        )
        if rc == 1:
            await self.bot.user_db.remove_from_pool(user_id, [name])
            duration = cf_common.pretty_time_format(finish_time - issue_time)
            unit = 'point' if points == 1 else 'points'
            await ctx.send(
                f'Challenge completed in {duration}. {handle} gained {points} {unit}.'
            )
        else:
            await ctx.send('You have already claimed your points')

    @commands.hybrid_command(
        brief='Skip challenge',
        help=(
            'Skip your active challenge after the 3-hour wait period.\n'
            'Skipped problems are no longer excluded from future challenges, '
            'and challenges taken from ;pool remain in your pool unless it '
            'was replaced with ;fillpool.'
        ),
    )
    @cf_common.user_guard(group='gitgud')
    async def nogud(self, ctx: commands.Context) -> None:
        await cf_common.resolve_handles(ctx, self.converter, ('!' + str(ctx.author),))
        user_id = ctx.message.author.id
        active = await self.bot.user_db.check_challenge(user_id)
        if not active:
            raise CodeforcesCogError('You do not have an active challenge')

        challenge_id, issue_time, name, contestId, index, delta = active
        finish_time = int(datetime.datetime.now().timestamp())
        if finish_time - issue_time < _GITGUD_NO_SKIP_TIME:
            skip_time = cf_common.pretty_time_format(
                issue_time + _GITGUD_NO_SKIP_TIME - finish_time
            )
            await ctx.send(f'Think more. You can skip your challenge in {skip_time}.')
            return
        await self.bot.user_db.skip_challenge(user_id, challenge_id, Gitgud.NOGUD)
        await ctx.send('Challenge skipped.')

    @commands.hybrid_command(brief='Force skip a challenge')
    @cf_common.user_guard(group='gitgud')
    @commands.has_any_role(constants.TLE_ADMIN, constants.TLE_MODERATOR)
    async def _nogud(self, ctx: commands.Context, member: discord.Member) -> None:
        active = await self.bot.user_db.check_challenge(member.id)
        if active is None:
            raise CodeforcesCogError(f'{member.mention} has no active challenge.')
        rc = await self.bot.user_db.skip_challenge(
            member.id, active[0], Gitgud.FORCED_NOGUD
        )
        if rc == 1:
            await ctx.send('Challenge skip forced.')
        else:
            await ctx.send('Failed to force challenge skip.')

    @commands.command(brief='Recommend a contest', usage='[handles...] [+pattern...]')
    async def vc(self, ctx: commands.Context, *args: str) -> None:
        """Recommends a contest based on Codeforces rating of the handle provided.
        e.g ;vc mblazev c1729 +global +hello +goodbye +avito"""
        markers = [x for x in args if x[0] == '+']
        handles = [x for x in args if x[0] != '+'] or ['!' + str(ctx.author)]
        handles = await cf_common.resolve_handles(
            ctx, self.converter, handles, maxcnt=25
        )
        info = await cf.user.info(handles=handles)
        contests = self.bot.cf_cache.contest_cache.get_contests_in_phase('FINISHED')

        if not markers:
            divr = sum(user.effective_rating for user in info) / len(handles)
            div1_indicators = ['div1', 'global', 'avito', 'goodbye', 'hello']
            markers = (
                ['div3']
                if divr < 1600
                else ['div2']
                if divr < 2100
                else div1_indicators
            )

        recommendations = {
            contest.id
            for contest in contests
            if contest.matches(markers)
            and not cf_common.is_nonstandard_contest(contest)
            and not any(
                cf_common.is_contest_writer(contest.id, handle) for handle in handles
            )
        }

        # Discard contests in which user has non-CE submissions.
        visited_contests = await cf_common.get_visited_contests(handles)
        recommendations -= visited_contests

        if not recommendations:
            raise CodeforcesCogError('Unable to recommend a contest')

        rec_list = list(recommendations)
        random.shuffle(rec_list)
        contests = [
            self.bot.cf_cache.contest_cache.get_contest(contest_id)
            for contest_id in rec_list[:25]
        ]

        def make_line(c: cf.Contest) -> str:
            dur = cf_common.pretty_time_format(c.durationSeconds or 0)
            return f'[{c.name}]({c.url}) {dur}'

        def make_page(chunk: Sequence[cf.Contest]) -> tuple[str, discord.Embed]:
            str_handles = '`, `'.join(handles)
            message = f'Recommended contest(s) for `{str_handles}`'
            vc_str = '\n'.join(make_line(contest) for contest in chunk)
            embed = discord_common.cf_color_embed(description=vc_str)
            return message, embed

        pages = [make_page(chunk) for chunk in paginator.chunkify(contests, 5)]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(
        brief='Display unsolved rounds closest to completion', usage='[keywords]'
    )
    async def fullsolve(self, ctx: commands.Context, *args: str) -> None:
        """Displays a list of contests, sorted by number of unsolved problems.
        Contest names matching any of the provided tags will be considered. e.g
        ;fullsolve +edu"""
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, ('!' + str(ctx.author),)
        )
        tags = [x for x in args if x[0] == '+']

        problem_to_contests = self.bot.cf_cache.problemset_cache.problem_to_contests
        contests = [
            contest
            for contest in self.bot.cf_cache.contest_cache.get_contests_in_phase(
                'FINISHED'
            )
            if (not tags or contest.matches(tags))
            and not cf_common.is_nonstandard_contest(contest)
        ]

        # subs_by_contest_id contains contest_id mapped to [list of problem.name]
        subs_by_contest_id: defaultdict[int, set[str]] = defaultdict(set)
        for sub in await cf.user.status(handle=handle):
            if sub.verdict == 'OK':
                try:
                    contest = self.bot.cf_cache.contest_cache.get_contest(
                        sub.problem.contestId
                    )
                    problem_id = (sub.problem.name, contest.startTimeSeconds)
                    for contestId in problem_to_contests[problem_id]:
                        subs_by_contest_id[contestId].add(sub.problem.name)
                except ContestNotFound:
                    pass

        contest_unsolved_pairs: list[tuple[cf.Contest, int, int]] = []
        for contest in contests:
            num_solved = len(subs_by_contest_id[contest.id])
            try:
                num_problems = len(
                    await self.bot.cf_cache.problemset_cache.get_problemset(contest.id)
                )
                if 0 < num_solved < num_problems:
                    contest_unsolved_pairs.append((contest, num_solved, num_problems))
            except ProblemsetNotCached:
                # In case of recent contents or cetain bugged contests
                pass

        contest_unsolved_pairs.sort(
            key=lambda p: (p[2] - p[1], -(p[0].startTimeSeconds or 0)),
        )

        if not contest_unsolved_pairs:
            raise CodeforcesCogError(
                f'`{handle}` has no contests to fullsolve :confetti_ball:'
            )

        def make_line(entry: tuple[cf.Contest, int, int]) -> str:
            contest, solved, total = entry
            return f'[{contest.name}]({contest.url})\N{EN SPACE}[{solved}/{total}]'

        def make_page(
            chunk: Sequence[tuple[cf.Contest, int, int]],
        ) -> tuple[str, discord.Embed]:
            message = f'Fullsolve list for `{handle}`'
            full_solve_list = '\n'.join(make_line(entry) for entry in chunk)
            embed = discord_common.cf_color_embed(description=full_solve_list)
            return message, embed

        pages = [
            make_page(chunk) for chunk in paginator.chunkify(contest_unsolved_pairs, 10)
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @staticmethod
    def getEloWinProbability(ra: float, rb: float) -> float:
        return 1.0 / (1 + 10 ** ((rb - ra) / 400.0))

    @staticmethod
    def composeRatings(
        left: float,
        right: float,
        ratings: list[tuple[int | None, int]],
    ) -> int:
        for _tt in range(20):
            r = (left + right) / 2.0

            rWinsProbability = 1.0
            for rating, count in ratings:
                prob = Codeforces.getEloWinProbability(r, rating or 0)
                rWinsProbability *= prob**count

            if rWinsProbability < 0.5:
                left = r
            else:
                right = r
        return round((left + right) / 2)

    @commands.command(brief='Calculate team rating', usage='[handles] [+peak]')
    async def teamrate(self, ctx: commands.Context, *args: str) -> None:
        """Provides the combined rating of the entire team. If +server is
        provided as the only handle, will display the rating of the entire
        server. Supports multipliers. e.g: ;teamrate gamegame*1000"""

        (is_entire_server, peak), handles = cf_common.filter_flags(
            args, ['+server', '+peak']
        )
        handles = handles or ['!' + str(ctx.author)]

        def rating(user: cf.User) -> int | None:
            return user.maxRating if peak else user.rating

        if is_entire_server:
            res = await self.bot.user_db.get_cf_users_for_guild(ctx.guild.id)
            ratings = [
                (rating(user), 1) for user_id, user in res if user.rating is not None
            ]
            user_str = '+server'
        else:

            def normalize(x: list[str] | tuple[str, ...]) -> list[str]:
                return [i.lower() for i in x]

            handle_counts: dict[str, int] = {}
            parsed_handles: list[str] = []
            for i in handles:
                parse_str = normalize(i.split('*'))
                if len(parse_str) > 1:
                    try:
                        handle_counts[parse_str[0]] = int(parse_str[1])
                    except ValueError:
                        raise CodeforcesCogError("Can't multiply by non-integer")
                else:
                    handle_counts[parse_str[0]] = 1
                parsed_handles.append(parse_str[0])

            cf_handles = await cf_common.resolve_handles(
                ctx, self.converter, parsed_handles, mincnt=1, maxcnt=1000
            )
            cf_handles = normalize(cf_handles)
            cf_to_original = {
                a: b for a, b in zip(cf_handles, parsed_handles, strict=False)
            }
            original_to_cf = {
                a: b for a, b in zip(parsed_handles, cf_handles, strict=False)
            }
            users = await cf.user.info(handles=cf_handles)
            user_strs: list[str] = []
            for a, b in handle_counts.items():
                if b > 1:
                    user_strs.append(f'{original_to_cf[a]}*{b}')
                elif b == 1:
                    user_strs.append(original_to_cf[a])
                elif b <= 0:
                    raise CodeforcesCogError(
                        'How can you have nonpositive members in team?'
                    )

            user_str = ', '.join(user_strs)
            ratings = [
                (rating(user), handle_counts[cf_to_original[user.handle.lower()]])
                for user in users
                if user.rating
            ]

        if len(ratings) == 0:
            raise CodeforcesCogError('No CF usernames with ratings passed in.')

        left = -100.0
        right = 10000.0
        teamRating = Codeforces.composeRatings(left, right, ratings)
        embed = discord.Embed(
            title=user_str,
            description=teamRating,
            color=cf.rating2rank(teamRating).color_embed,
        )
        await ctx.send(embed=embed)

    @discord_common.send_error_if(
        CodeforcesCogError, cf_common.ResolveHandleError, cf_common.FilterError
    )
    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Codeforces(bot))
