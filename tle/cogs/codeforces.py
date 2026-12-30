import datetime
import random
from collections import defaultdict
from collections.abc import Sequence

import discord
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


class CodeforcesCogError(commands.CommandError):
    pass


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

    @classmethod
    def _resolve_delta_range(
        cls,
        ctx: commands.Context,
        min_limit: int | None,
        max_limit: int | None,
    ) -> tuple[int, int]:
        scoring = constants.GITGUD_POINTS_BY_DELTA
        min_allowed = min(scoring)
        max_allowed = max(scoring)

        if min_limit is None and max_limit is None:
            return min_allowed, max_allowed

        if ctx.interaction is None:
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
            and not prob.is_special()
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
        noguds = await self.bot.user_db.get_noguds(ctx.message.author.id)

        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.rating is not None
            and prob.rating - rating in constants.GITGUD_POINTS_BY_DELTA
            and lower <= prob.rating - rating <= upper
            and prob.name not in solved
            and prob.name not in noguds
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

        points = constants.GITGUD_POINTS_BY_DELTA[delta]
        finish_time = int(datetime.datetime.now().timestamp())
        rc = await self.bot.user_db.complete_challenge(
            user_id, challenge_id, finish_time, points
        )
        if rc == 1:
            duration = cf_common.pretty_time_format(finish_time - issue_time)
            unit = 'point' if points == 1 else 'points'
            await ctx.send(
                f'Challenge completed in {duration}. {handle} gained {points} {unit}.'
            )
        else:
            await ctx.send('You have already claimed your points')

    @commands.hybrid_command(brief='Skip challenge')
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
