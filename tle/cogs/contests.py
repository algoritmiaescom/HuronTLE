import asyncio
import datetime as dt
import functools
import json
import logging
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import discord
from aiocache import cached
from discord.ext import commands
from matplotlib import pyplot as plt

from tle import constants
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    db,
    discord_common,
    events,
    graph_common as gc,
    paginator,
    ranklist as rl,
    table,
    tasks,
    vc_rating,
)
from tle.util.cache import CacheError, RanklistNotMonitored
from tle.util.db.user_db_conn import RatedVC

_CONTESTS_PER_PAGE = 5
_CONTEST_PAGINATE_WAIT_TIME = 5 * 60
_STANDINGS_PER_PAGE = 15
_UNOFFICIAL_LABELS = {'VIRTUAL': ' [V]', 'OUT_OF_COMPETITION': ' [OOC]'}
_STANDINGS_PAGINATE_WAIT_TIME = 2 * 60
_FINISHED_CONTESTS_LIMIT = 5
_WATCHING_RATED_VC_WAIT_TIME = 5 * 60  # seconds
_RATED_VC_EXTRA_TIME = 10 * 60  # seconds


@cached(ttl=5 * 60)
async def _ranklist_submissions(contest_id: int, handle: str) -> list[dict]:
    try:
        return await vc_rating.get_submissions(contest_id, handle)
    except cf.TrueApiError as error:
        missing_handle = f'HTTP Error 400, handle: User with handle {handle} not found'
        if error.comment.casefold() == missing_handle.casefold():
            return []
        raise


class ContestCogError(commands.CommandError):
    pass


def _contest_start_time_format(contest: Any, tz: dt.timezone) -> str:
    start = dt.datetime.fromtimestamp(contest.startTimeSeconds, tz)
    return f'{start.strftime("%d %b %y, %H:%M")} {tz}'


def _contest_duration_format(contest: Any) -> str:
    duration_days, duration_hrs, duration_mins, _ = cf_common.time_format(
        contest.durationSeconds
    )
    duration = f'{duration_hrs}h {duration_mins}m'
    if duration_days > 0:
        duration = f'{duration_days}d ' + duration
    return duration


def _get_formatted_contest_desc(
    id_str: str, start: str, duration: str, url: str, max_duration_len: int
) -> str:
    em = '\N{EN SPACE}'
    sq = '\N{WHITE SQUARE WITH UPPER RIGHT QUADRANT}'
    desc = f'`{em}{id_str}{em}|{em}{start}{em}|{em}{duration.rjust(max_duration_len, em)}{em}|{em}`[`link {sq}`]({url} "Link to contest page")'  # noqa: E501
    return desc


def _get_embed_fields_from_contests(contests: Sequence[Any]) -> list[tuple[str, str]]:
    infos = [
        (
            contest.name,
            str(contest.id),
            _contest_start_time_format(contest, dt.timezone.utc),
            _contest_duration_format(contest),
            contest.register_url,
        )
        for contest in contests
    ]

    max_duration_len = max(len(duration) for _, _, _, duration, _ in infos)

    fields = []
    for name, id_str, start, duration, url in infos:
        value = _get_formatted_contest_desc(
            id_str, start, duration, url, max_duration_len
        )
        fields.append((name, value))
    return fields


async def _send_reminder_at(
    channel: discord.TextChannel,
    role: discord.Role,
    contests: list[Any],
    before_secs: int,
    send_time: float,
) -> None:
    delay = send_time - time.time()
    if delay <= 0:
        return
    await asyncio.sleep(delay)
    values = cf_common.time_format(before_secs)

    def make(value: int, label: str) -> str:
        tmp = f'{value} {label}'
        return tmp if value == 1 else tmp + 's'

    labels = 'day hr min sec'.split()
    before_str = ' '.join(
        make(value, label)
        for label, value in zip(labels, values, strict=False)
        if value > 0
    )
    desc = f'About to start in {before_str}'
    embed = discord_common.cf_color_embed(description=desc)
    for name, value in _get_embed_fields_from_contests(contests):
        embed.add_field(name=name, value=value)
    await channel.send(role.mention, embed=embed)


class Contests(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot: commands.Bot = bot

        self.future_contests: list[Any] | None = None
        self.active_contests: list[Any] | None = None
        self.finished_contests: list[Any] | None = None
        self.start_time_map: defaultdict[int, list[Any]] = defaultdict(list)
        self.task_map: defaultdict[int, list[asyncio.Task[None]]] = defaultdict(list)

        self.member_converter: commands.MemberConverter = commands.MemberConverter()
        self.role_converter: commands.RoleConverter = commands.RoleConverter()

        self.logger: logging.Logger = logging.getLogger(self.__class__.__name__)

    async def _get_ongoing_vc_participants(self) -> set[str]:
        """Returns `member_id` of users who are registered in an ongoing vc."""
        ongoing_vc_ids = await self.bot.user_db.get_ongoing_rated_vc_ids()
        ongoing_vc_participants = set()
        for vc_id in ongoing_vc_ids:
            vc_participants = set(await self.bot.user_db.get_rated_vc_user_ids(vc_id))
            ongoing_vc_participants |= vc_participants
        return ongoing_vc_participants

    @commands.Cog.listener()
    @discord_common.once
    async def on_ready(self) -> None:
        assert isinstance(self._update_task, tasks.Task)
        self._update_task.start()
        assert isinstance(self._watch_rated_vcs_task, tasks.Task)
        self._watch_rated_vcs_task.start()

    @tasks.task_spec(
        name='ContestCogUpdate',
        waiter=tasks.Waiter.for_event(events.ContestListRefresh),
    )
    async def _update_task(self, _: Any) -> None:
        contest_cache = self.bot.cf_cache.contest_cache
        self.future_contests = contest_cache.get_contests_in_phase('BEFORE')
        self.active_contests = (
            contest_cache.get_contests_in_phase('CODING')
            + contest_cache.get_contests_in_phase('PENDING_SYSTEM_TEST')
            + contest_cache.get_contests_in_phase('SYSTEM_TEST')
        )
        self.finished_contests = contest_cache.get_contests_in_phase('FINISHED')

        # Future contests already sorted by start time.
        self.active_contests.sort(key=lambda contest: contest.startTimeSeconds)
        self.finished_contests.sort(key=lambda contest: contest.end_time, reverse=True)
        # Keep most recent _FINISHED_LIMIT
        self.finished_contests = self.finished_contests[:_FINISHED_CONTESTS_LIMIT]

        self.logger.info('Refreshed cache')
        self.start_time_map.clear()
        for contest in self.future_contests:
            if not cf_common.is_nonstandard_contest(contest):
                # Exclude non-standard contests from reminders.
                self.start_time_map[contest.startTimeSeconds].append(contest)
        await self._reschedule_all_tasks()

    async def _reschedule_all_tasks(self) -> None:
        for guild in self.bot.guilds:
            await self._reschedule_tasks(guild.id)

    async def _reschedule_tasks(self, guild_id: int) -> None:
        for task in self.task_map[guild_id]:
            task.cancel()
        self.task_map[guild_id].clear()
        self.logger.info(f'Tasks for guild {guild_id} cleared')
        if not self.start_time_map:
            return
        try:
            settings = await self.bot.user_db.get_reminder_settings(guild_id)
        except db.DatabaseDisabledError:
            return
        if settings is None:
            return
        channel_id, role_id, before = settings
        channel_id, role_id, before = int(channel_id), int(role_id), json.loads(before)
        guild = self.bot.get_guild(guild_id)
        channel, role = guild.get_channel(channel_id), guild.get_role(role_id)
        for start_time, contests in self.start_time_map.items():
            for before_mins in before:
                before_secs = 60 * before_mins
                task = asyncio.create_task(
                    _send_reminder_at(
                        channel, role, contests, before_secs, start_time - before_secs
                    )
                )
                self.task_map[guild_id].append(task)
        self.logger.info(
            f'{len(self.task_map[guild_id])} tasks scheduled for guild {guild_id}'
        )

    @staticmethod
    def _make_contest_pages(
        contests: list[Any], title: str
    ) -> list[tuple[str, discord.Embed]]:
        pages = []
        chunks = paginator.chunkify(contests, _CONTESTS_PER_PAGE)
        for chunk in chunks:
            embed = discord_common.cf_color_embed()
            for name, value in _get_embed_fields_from_contests(chunk):
                embed.add_field(name=name, value=value, inline=False)
            pages.append((title, embed))
        return pages

    async def _send_contest_list(
        self,
        ctx: commands.Context,
        contests: list[Any] | None,
        *,
        title: str,
        empty_msg: str,
    ) -> None:
        if contests is None:
            raise ContestCogError('Contest list not present')
        if len(contests) == 0:
            await ctx.send(embed=discord_common.embed_neutral(empty_msg))
            return
        pages = self._make_contest_pages(contests, title)
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=_CONTEST_PAGINATE_WAIT_TIME,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.hybrid_group(brief='Commands for listing contests', fallback='show')
    async def clist(self, ctx: commands.Context) -> None:
        await ctx.send_help(ctx.command)

    @clist.command(brief='List future contests')
    async def future(self, ctx: commands.Context) -> None:
        """List future contests on Codeforces."""
        await self._send_contest_list(
            ctx,
            self.future_contests,
            title='Future contests on Codeforces',
            empty_msg='No future contests scheduled',
        )

    @clist.command(brief='List active contests')
    async def active(self, ctx: commands.Context) -> None:
        """List active contests on Codeforces, namely those in coding phase,
        pending system test or in system test."""
        await self._send_contest_list(
            ctx,
            self.active_contests,
            title='Active contests on Codeforces',
            empty_msg='No contests currently active',
        )

    @clist.command(brief='List recent finished contests')
    async def finished(self, ctx: commands.Context) -> None:
        """List recently concluded contests on Codeforces."""
        await self._send_contest_list(
            ctx,
            self.finished_contests,
            title='Recently finished contests on Codeforces',
            empty_msg='No finished contests found',
        )

    @commands.hybrid_group(brief='Commands for contest reminders', fallback='show')
    async def remind(self, ctx: commands.Context) -> None:
        await ctx.send_help(ctx.command)

    @remind.command(brief='Set reminder settings', with_app_command=False)
    @commands.has_role(constants.TLE_ADMIN)
    async def here(
        self, ctx: commands.Context, role: discord.Role, *before: int
    ) -> None:
        """Sets reminder channel to current channel, role to the given role,
        and reminder times to the given values in minutes."""
        if not role.mentionable:
            raise ContestCogError('The role for reminders must be mentionable')
        if not before or any(before_mins <= 0 for before_mins in before):
            raise ContestCogError('Please provide valid `before` values')
        before_sorted = sorted(before, reverse=True)
        await self.bot.user_db.set_reminder_settings(
            ctx.guild.id, ctx.channel.id, role.id, json.dumps(before_sorted)
        )
        await ctx.send(
            embed=discord_common.embed_success('Reminder settings saved successfully')
        )
        await self._reschedule_tasks(ctx.guild.id)

    @remind.command(brief='Clear all reminder settings')
    @commands.has_role(constants.TLE_ADMIN)
    async def clear(self, ctx: commands.Context) -> None:
        await self.bot.user_db.clear_reminder_settings(ctx.guild.id)
        await ctx.send(embed=discord_common.embed_success('Reminder settings cleared'))
        await self._reschedule_tasks(ctx.guild.id)

    @remind.command(brief='Show reminder settings')
    async def settings(self, ctx: commands.Context) -> None:
        """Shows the role, channel and before time settings."""
        settings = await self.bot.user_db.get_reminder_settings(ctx.guild.id)
        if settings is None:
            await ctx.send(embed=discord_common.embed_neutral('Reminder not set'))
            return
        channel_id, role_id, before = settings
        channel_id, role_id, before = int(channel_id), int(role_id), json.loads(before)
        channel, role = ctx.guild.get_channel(channel_id), ctx.guild.get_role(role_id)
        if channel is None:
            raise ContestCogError(
                'The channel set for reminders is no longer available'
            )
        if role is None:
            raise ContestCogError('The role set for reminders is no longer available')
        before_str = ', '.join(str(before_mins) for before_mins in before)
        embed = discord_common.embed_success('Current reminder settings')
        embed.add_field(name='Channel', value=channel.mention)
        embed.add_field(name='Role', value=role.mention)
        embed.add_field(name='Before', value=f'At {before_str} mins before contest')
        await ctx.send(embed=embed)

    async def _get_remind_role(self, guild: discord.Guild) -> discord.Role:
        settings = await self.bot.user_db.get_reminder_settings(guild.id)
        if settings is None:
            raise ContestCogError('Reminders are not enabled.')
        _, role_id, _ = settings
        role = guild.get_role(int(role_id))
        if role is None:
            raise ContestCogError('The role set for reminders is no longer available.')
        return role

    @remind.command(brief='Subscribe to contest reminders')
    async def on(self, ctx: commands.Context) -> None:
        """Subscribes you to contest reminders. Use ';remind settings' to see
        the current settings.
        """
        role = await self._get_remind_role(ctx.guild)
        if role in ctx.author.roles:
            embed = discord_common.embed_neutral(
                'You are already subscribed to contest reminders'
            )
        else:
            await ctx.author.add_roles(
                role, reason='User subscribed to contest reminders'
            )
            embed = discord_common.embed_success(
                'Successfully subscribed to contest reminders'
            )
        await ctx.send(embed=embed)

    @remind.command(brief='Unsubscribe from contest reminders')
    async def off(self, ctx: commands.Context) -> None:
        """Unsubscribes you from contest reminders."""
        role = await self._get_remind_role(ctx.guild)
        if role not in ctx.author.roles:
            embed = discord_common.embed_neutral(
                'You are not subscribed to contest reminders'
            )
        else:
            await ctx.author.remove_roles(
                role, reason='User unsubscribed from contest reminders'
            )
            embed = discord_common.embed_success(
                'Successfully unsubscribed from contest reminders'
            )
        await ctx.send(embed=embed)

    @staticmethod
    def _get_cf_or_ioi_standings_table(
        problem_indices: Sequence[str],
        handle_standings: Sequence[tuple[str, Any]],
        deltas: Sequence[int | None] | None = None,
        *,
        mode: str,
    ) -> tuple[str, str, list[str], list[list[Any]]]:
        assert mode in ('cf', 'ioi')

        def maybe_int(value: Any) -> Any:
            return int(value) if mode == 'cf' else value

        header_style = '{:>} {:<}    {:^}  ' + '  '.join(
            ['{:^}'] * len(problem_indices)
        )
        body_style = '{:>} {:<}    {:>}  ' + '  '.join(['{:>}'] * len(problem_indices))
        header = ['#', 'Handle', '='] + list(problem_indices)
        if deltas:
            header_style += '  {:^}'
            body_style += '  {:>}'
            header += ['\N{INCREMENT}']

        body = []
        for handle, standing in handle_standings:
            label = _UNOFFICIAL_LABELS.get(standing.party.participantType, '')
            tokens = [
                standing.rank or '—',
                handle + label + ':',
                maybe_int(standing.points),
            ]
            for problem_result in standing.problemResults:
                score = ''
                if problem_result.points:
                    score = str(maybe_int(problem_result.points))
                tokens.append(score)
            body.append(tokens)

        if deltas:
            for tokens, delta in zip(body, deltas, strict=False):
                tokens.append('' if delta is None else f'{delta:+}')
        return header_style, body_style, header, body

    @staticmethod
    def _get_icpc_standings_table(
        problem_indices: Sequence[str],
        handle_standings: Sequence[tuple[str, Any]],
        deltas: Sequence[int | None] | None = None,
    ) -> tuple[str, str, list[str], list[list[Any]]]:
        header_style = '{:>} {:<}    {:^}  {:^}  ' + '  '.join(
            ['{:^}'] * len(problem_indices)
        )
        body_style = '{:>} {:<}    {:>}  {:>}  ' + '  '.join(
            ['{:<}'] * len(problem_indices)
        )
        header = ['#', 'Handle', '=', '-'] + list(problem_indices)
        if deltas:
            header_style += '  {:^}'
            body_style += '  {:>}'
            header += ['\N{INCREMENT}']

        body = []
        for handle, standing in handle_standings:
            label = _UNOFFICIAL_LABELS.get(standing.party.participantType, '')
            tokens = [
                standing.rank or '—',
                handle + label + ':',
                int(standing.points),
                int(standing.penalty),
            ]
            for problem_result in standing.problemResults:
                score = '+' if problem_result.points else ''
                if problem_result.rejectedAttemptCount:
                    penalty = str(problem_result.rejectedAttemptCount)
                    if problem_result.points:
                        score += penalty
                    else:
                        score = '-' + penalty
                tokens.append(score)
            body.append(tokens)

        if deltas:
            for tokens, delta in zip(body, deltas, strict=False):
                tokens.append('' if delta is None else f'{delta:+}')
        return header_style, body_style, header, body

    def _make_standings_pages(
        self,
        contest: Any,
        problem_indices: list[str],
        handle_standings: list[tuple[str, Any]],
        deltas: list[int | None] | None = None,
    ) -> list[tuple[str, None]]:
        pages = []
        handle_standings_chunks = paginator.chunkify(
            handle_standings, _STANDINGS_PER_PAGE
        )
        num_chunks = len(handle_standings_chunks)
        delta_chunks: list[Sequence[Any] | None]
        if deltas:
            delta_chunks = list(paginator.chunkify(deltas, _STANDINGS_PER_PAGE))
        else:
            delta_chunks = [None] * num_chunks

        get_table: Callable[..., tuple[str, str, list[str], list[list[Any]]]]
        if contest.type == 'CF':
            get_table = functools.partial(
                self._get_cf_or_ioi_standings_table, mode='cf'
            )
        elif contest.type == 'ICPC':
            get_table = self._get_icpc_standings_table
        elif contest.type == 'IOI':
            get_table = functools.partial(
                self._get_cf_or_ioi_standings_table, mode='ioi'
            )
        else:
            raise AssertionError(f'Unexpected contest type {contest.type}')

        num_pages = 1
        for handle_standings_chunk, delta_chunk in zip(
            handle_standings_chunks, delta_chunks, strict=False
        ):
            header_style, body_style, header, body = get_table(
                problem_indices, handle_standings_chunk, delta_chunk
            )
            t = table.Table(table.Style(header=header_style, body=body_style))
            t += table.Header(*header)
            t += table.Line('\N{EM DASH}')
            for row in body:
                t += table.Data(*row)
            t += table.Line('\N{EM DASH}')
            page_num_footer = (
                f' # Page: {num_pages} / {num_chunks}' if num_chunks > 1 else ''
            )

            # We use yaml to get nice colors in the ranklist.
            content = f'```yaml\n{t}\n{page_num_footer}```'
            pages.append((content, None))
            num_pages += 1

        return pages

    @staticmethod
    def _make_contest_embed_for_ranklist(ranklist: Any) -> discord.Embed:
        contest = ranklist.contest
        assert contest.phase != 'BEFORE', f'Contest {contest.id} has not started.'
        embed = discord_common.cf_color_embed(title=contest.name, url=contest.url)
        phase = contest.phase.capitalize().replace('_', ' ')
        embed.add_field(name='Phase', value=phase)
        if ranklist.is_rated:
            embed.add_field(name='Deltas', value=ranklist.deltas_status)
        now = time.time()
        en = '\N{EN SPACE}'
        if contest.end_time > now:
            elapsed = cf_common.pretty_time_format(
                now - contest.startTimeSeconds, shorten=True
            )
            remaining = cf_common.pretty_time_format(
                contest.end_time - now, shorten=True
            )
            msg = f'{elapsed} elapsed{en}|{en}{remaining} remaining'
            embed.add_field(name='Tick tock', value=msg, inline=False)
        else:
            start = _contest_start_time_format(contest, dt.timezone.utc)
            duration = _contest_duration_format(contest)
            since = cf_common.pretty_time_format(
                now - contest.end_time, only_most_significant=True
            )
            msg = f'{start}{en}|{en}{duration}{en}|{en}Ended {since} ago'
            embed.add_field(name='When', value=msg, inline=False)
        return embed

    @commands.command(brief='Show ranklist for given handles and/or server members')
    async def ranklist(
        self, ctx: commands.Context, contest_id: int, *args: str
    ) -> None:
        """
        Shows ranklist for the contest with given contest id. If handles contains
        '+server', all server members are included. No handles defaults to '+server'.
        Use '+official' for only showing rated participants for the round
        """
        (show_official,), handles = cf_common.filter_flags(args, ['+official'])
        handles = await cf_common.resolve_handles(
            ctx, self.member_converter, handles, maxcnt=None, default_to_all_server=True
        )
        contest = self.bot.cf_cache.contest_cache.get_contest(contest_id)
        wait_msg = await ctx.channel.send('Generating ranklist, please wait...')
        try:
            try:
                ranklist = self.bot.cf_cache.ranklist_cache.get_ranklist(
                    contest, show_official
                )
            except RanklistNotMonitored:
                if contest.phase == 'BEFORE':
                    raise ContestCogError(
                        f'Contest `{contest.id} | {contest.name}` has not started'
                    )
                ranklist = await self.bot.cf_cache.ranklist_cache.generate_ranklist(
                    contest.id, fetch_changes=True, show_unofficial=not show_official
                )
        finally:
            with suppress(discord.HTTPException):
                await wait_msg.delete()

        await ctx.channel.send(embed=self._make_contest_embed_for_ranklist(ranklist))
        if show_official or contest_id >= cf.GYM_ID_THRESHOLD:
            await self._show_ranklist(
                ctx.channel, contest_id, handles, ranklist, ctx=ctx
            )
            return

        await self._show_public_ranklist(ctx, handles, ranklist)

    async def _show_public_ranklist(
        self, ctx: commands.Context, handles: list[str], ranklist: rl.Ranklist
    ) -> None:
        contest_id = ranklist.contest.id
        official = self._ranklist_pages(contest_id, handles, ranklist)
        content, embed = (
            official[0] if official else ('Generating ranklist, please wait...', None)
        )
        initial_view = None
        if len(official) > 1:
            initial_view = paginator.PaginatorView(
                official, timeout=_STANDINGS_PAGINATE_WAIT_TIME
            )
            message = await ctx.send(content, embed=embed, view=initial_view)
            initial_view.message = message
        else:
            message = await ctx.send(content, embed=embed)

        unofficial, unavailable = await self._public_unofficial_standings(
            ranklist.contest, ranklist.problems, handles
        )
        pages = (
            official
            if unavailable or not unofficial
            else self._ranklist_pages(
                contest_id, handles, ranklist, unofficial=unofficial
            )
        )
        if official and pages == official:
            return
        if initial_view is not None:
            initial_view.stop()
        with suppress(discord.NotFound):
            if not pages:
                await message.edit(
                    content='No standings available for the requested handles.'
                )
                return
            content, embed = pages[0]
            if len(pages) == 1:
                await message.edit(content=content, embed=embed)
            else:
                view = paginator.PaginatorView(
                    pages, timeout=_STANDINGS_PAGINATE_WAIT_TIME
                )
                view.message = message
                await message.edit(content=content, embed=embed, view=view)

    async def _public_unofficial_standings(
        self,
        contest: cf.Contest,
        problems: list[cf.Problem],
        handles: list[str],
    ) -> tuple[list[tuple[str, cf.RanklistRow]], int]:
        async def fetch(handle: str):
            for attempt in range(2):
                try:
                    return await asyncio.wait_for(
                        _ranklist_submissions(contest.id, handle.casefold()), timeout=25
                    )
                except (cf.CodeforcesApiError, TimeoutError) as error:
                    if attempt == 1:
                        self.logger.info(
                            'Unofficial standings unavailable for %s: %s', handle, error
                        )
            return None

        base_points = {problem.index: problem.points for problem in problems}
        empty = cf.ProblemResult(0, None, 0, 'FINAL', None)
        rows = []
        unavailable = 0
        for chunk in paginator.chunkify(
            list({h.casefold(): h for h in handles}.values()), 5
        ):
            submissions = await asyncio.gather(*(fetch(handle) for handle in chunk))
            for handle, entries in zip(chunk, submissions, strict=True):
                if entries is None:
                    unavailable += 1
                    continue
                sessions = defaultdict(list)
                for sub in entries:
                    party = sub['author']
                    mode = party['participantType']
                    elapsed = sub['relativeTimeSeconds']
                    if mode not in _UNOFFICIAL_LABELS or elapsed < 0:
                        continue
                    if (
                        contest.durationSeconds is not None
                        and elapsed > contest.durationSeconds
                    ):
                        continue
                    start = party.get('startTimeSeconds')
                    if start is None:
                        start = sub['creationTimeSeconds'] - elapsed
                    sessions[mode, start].append(sub)

                for mode in _UNOFFICIAL_LABELS:
                    latest = max(
                        (start for kind, start in sessions if kind == mode),
                        default=None,
                    )
                    if latest is None:
                        continue
                    ordered = sorted(
                        sessions[mode, latest],
                        key=lambda sub: (sub['creationTimeSeconds'], sub['id']),
                    )
                    results = vc_rating.problem_results_for(
                        ordered, contest.type, base_points
                    )
                    results = [results.get(index, empty) for index in base_points]
                    party = cf.Party(
                        contest.id,
                        [cf.Member(handle)],
                        mode,
                        None,
                        None,
                        False,
                        None,
                        latest,
                    )
                    rows.append(
                        (
                            handle,
                            cf.RanklistRow(
                                party,
                                0,
                                sum(result.points for result in results),
                                sum(result.penalty or 0 for result in results),
                                results,
                            ),
                        )
                    )
        return rows, unavailable

    async def _show_ranklist(
        self,
        channel: discord.TextChannel,
        contest_id: int,
        handles: list[str],
        ranklist: rl.Ranklist,
        vc: bool = False,
        delete_after: float | None = None,
        ctx: commands.Context | None = None,
        *,
        unofficial: Sequence[tuple[str, cf.RanklistRow]] = (),
    ) -> None:
        pages = self._ranklist_pages(
            contest_id, handles, ranklist, vc=vc, unofficial=unofficial
        )
        if pages:
            await paginator.paginate(
                channel,
                pages,
                wait_time=_STANDINGS_PAGINATE_WAIT_TIME,
                delete_after=delete_after,
                ctx=ctx,
            )
            return
        error = (
            'None of the handles are present in the ranklist of '
            f'`{ranklist.contest.name}`'
        )
        if not vc:
            raise ContestCogError(error)
        await channel.send(
            embed=discord_common.embed_alert(error), delete_after=delete_after
        )

    def _ranklist_pages(
        self,
        contest_id: int,
        handles: list[str],
        ranklist: rl.Ranklist,
        *,
        vc: bool = False,
        unofficial: Sequence[tuple[str, cf.RanklistRow]] = (),
    ) -> list[paginator.Page]:
        contest = ranklist.contest
        handle_standings = []
        rating_only = []
        public_ranklist = not vc and contest_id < cf.GYM_ID_THRESHOLD
        for handle in {h.casefold(): h for h in handles}.values():
            try:
                standing = ranklist.get_standing_row(handle)
            except rl.HandleNotPresentError:
                if public_ranklist:
                    change = ranklist.rating_changes_by_handle.get(handle.casefold())
                    if change is not None:
                        rating_only.append(change)
                continue

            # Database has correct handle ignoring case, update to it
            handle = rl.Ranklist.get_ranklist_lookup_key(standing)
            if vc and standing.party.participantType != 'VIRTUAL':
                continue
            handle_standings.append((handle, standing))

        handle_standings.extend(unofficial)
        if unofficial:
            handle_standings.sort(
                key=lambda data: (
                    -data[1].points,
                    data[1].penalty,
                    data[1].rank or float('inf'),
                )
            )
        else:
            handle_standings.sort(key=lambda data: data[1].rank)
        deltas = (
            [
                ranklist.get_delta(handle)
                if row.party.participantType == 'CONTESTANT'
                else None
                for handle, row in handle_standings
            ]
            if ranklist.is_rated
            else None
        )
        pages = self._make_standings_pages(
            contest,
            [problem.index for problem in ranklist.problems],
            handle_standings,
            deltas,
        )
        if rating_only:
            lines = [
                f'{change.rank}. **{discord.utils.escape_markdown(change.handle)}** '
                f'· Δ {change.newRating - change.oldRating:+d}'
                for change in sorted(rating_only, key=lambda change: change.rank)
            ]
            pages.extend(
                (
                    None,
                    discord_common.cf_color_embed(
                        title='Published rating changes',
                        description='Problem scores unavailable.\n\n'
                        + '\n'.join(chunk),
                    ),
                )
                for chunk in paginator.chunkify(lines, _STANDINGS_PER_PAGE)
            )
        return pages

    @commands.command(
        brief='Start a rated vc.',
        usage='<contest_id> <@user1 @user2 ...>',
        aliases=['vcrated'],
    )
    async def ratedvc(
        self, ctx: commands.Context, contest_id: int, *members: discord.Member
    ) -> None:
        ratedvc_channel_id = await self.bot.user_db.get_rated_vc_channel(ctx.guild.id)
        if not ratedvc_channel_id or ctx.channel.id != ratedvc_channel_id:
            raise ContestCogError('You must use this command in ratedvc channel.')
        if not members:
            raise ContestCogError('Missing members')
        members = tuple(dict.fromkeys(members))
        try:
            contest = await vc_rating.get_contest(contest_id)
        except (cf.CodeforcesApiError, vc_rating.VirtualRatingError) as error:
            raise ContestCogError(f'Cannot start this virtual: {error}') from error
        assert contest.durationSeconds is not None

        ongoing_vc_member_ids = await self._get_ongoing_vc_participants()
        this_vc_member_ids = {str(member.id) for member in members}
        intersection = this_vc_member_ids & ongoing_vc_member_ids
        if intersection:
            busy_members = ', '.join(
                [
                    ctx.guild.get_member(int(member_id)).mention
                    for member_id in intersection
                ]
            )
            error = f'{busy_members} are registered in ongoing ratedvcs.'
            raise ContestCogError(error)

        handles = await cf_common.members_to_handles(members, ctx.guild.id)
        for handle in handles:
            try:
                submissions = await vc_rating.get_submissions(contest_id, handle)
            except cf.CodeforcesApiError as error:
                raise ContestCogError(
                    'Cannot verify Codeforces submissions '
                    f'for {handle} in this contest.'
                ) from error
            if any(sub.get('verdict') != 'COMPILATION_ERROR' for sub in submissions):
                raise ContestCogError(
                    f'{handle} already has submissions in this contest.'
                )
        start_time = time.time()
        finish_time = start_time + contest.durationSeconds + _RATED_VC_EXTRA_TIME
        await self.bot.user_db.create_rated_vc(
            contest_id,
            start_time,
            finish_time,
            ctx.guild.id,
            [member.id for member in members],
        )
        title = f'Starting {contest.name} for:'
        msg = '\n'.join(
            f'[{discord.utils.escape_markdown(handle)}]({cf.PROFILE_BASE_URL}{handle})'
            for handle in handles
        )
        embed = discord_common.cf_color_embed(
            title=title, description=msg, url=contest.url
        )
        await ctx.send(embed=embed)
        embed = discord_common.embed_alert(
            f'You have {int(finish_time - start_time) // 60}'
            ' minutes to complete the vc!'
        )
        embed.set_footer(text='Local Elo results will be posted after the contest.')
        await ctx.send(embed=embed)

    @commands.command(brief='Recover a rated virtual', usage='[vc_id]')
    @commands.guild_only()
    @commands.has_any_role(constants.TLE_ADMIN, constants.TLE_MODERATOR)
    @commands.max_concurrency(1, per=commands.BucketType.guild)
    async def vcrecover(self, ctx: commands.Context, vc_id: int | None = None) -> None:
        """List pending rated virtuals or calculate their local Elo results."""
        if vc_id is None:
            pending = []
            for candidate_id in await self.bot.user_db.get_ongoing_rated_vc_ids():
                vc = await self.bot.user_db.get_rated_vc(candidate_id)
                if str(vc.guild_id) == str(
                    ctx.guild.id
                ) and await self.bot.user_db.get_rated_vc_user_ids(candidate_id):
                    pending.append(
                        f'`{candidate_id}` · Contest {vc.contest_id} · ends '
                        f'<t:{int(vc.finish_time)}:R>'
                    )
            if not pending:
                await ctx.send('There are no pending rated virtuals on this server.')
                return
            await self._send_vc_recovery_pages(ctx, 'Pending rated virtuals', pending)
            return

        vc = await self.bot.user_db.get_rated_vc(vc_id)
        if (
            vc is None
            or str(vc.guild_id) != str(ctx.guild.id)
            or vc.status != RatedVC.ONGOING
        ):
            raise ContestCogError('No pending virtual with that ID on this server.')
        if time.time() < vc.finish_time:
            raise ContestCogError('Wait until the virtual contest has ended.')

        async with ctx.typing():
            report = await self._recover_public_vc(vc_id, ctx.guild.id)
        title, lines = self._vc_recovery_message(report)
        await self._send_vc_recovery_pages(ctx, title, lines)

    async def _recover_public_vc(
        self, vc_id: int, guild_id: int | str, *, publish: bool = False
    ) -> dict:
        script = Path.home() / 'tle-deploy' / 'tools' / 'recover_rated_vc.py'
        if not script.is_file():
            raise ContestCogError('The rated virtual recovery tool is unavailable.')
        options = ['recover', str(vc_id), '--guild-id', str(guild_id)]
        if publish:
            options.append('--publish')
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(script),
            *options,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            self.logger.error(
                'Rated VC recovery failed for %s: %s',
                vc_id,
                stderr.decode(errors='replace').strip(),
            )
            raise ContestCogError('Recovery could not complete. Check the bot logs.')
        try:
            report = json.loads(stdout)
        except ValueError as error:
            raise ContestCogError(
                'The recovery tool returned an invalid report.'
            ) from error
        if 'error' in report:
            raise ContestCogError(report['error'])
        return report

    @staticmethod
    def _vc_recovery_message(report: dict) -> tuple[str, list[str]]:
        applied = report['applied']
        lines = []
        for entry in report['participants']:
            handle = discord.utils.escape_markdown(entry['handle'])
            old = entry['old_rating']
            if applied:
                delta = entry['delta']
                result = f'{old} → **{old + delta}** ({delta:+d})'
            else:
                result = f'Δ {entry["min_delta"]:+d} to {entry["max_delta"]:+d}'
            lines.append(f'{handle} · {result}')
        if report.get('method') == 'local_elo':
            title = 'VC results · local Elo'
            if not lines:
                lines.append(
                    'No virtual submissions were recorded during this session.'
                )
            absent = report.get('absent', [])
            if lines and absent and report['participants']:
                lines.append(
                    'No submissions: '
                    + ', '.join(discord.utils.escape_markdown(h) for h in absent)
                )
            return f'{title} · Contest {report["contest_id"]}', lines
        title = 'Estimated VC ratings saved' if applied else 'VC estimates need review'
        return f'{title} · Contest {report["contest_id"]}', lines

    @staticmethod
    async def _send_vc_recovery_pages(
        ctx: commands.Context, title: str, lines: list[str]
    ) -> None:
        pages = [
            (
                None,
                discord_common.cf_color_embed(
                    title=title, description='\n'.join(chunk)
                ),
            )
            for chunk in paginator.chunkify(lines, _STANDINGS_PER_PAGE)
        ]
        await paginator.paginate(ctx.channel, pages, wait_time=5 * 60, ctx=ctx)

    @tasks.task_spec(
        name='WatchRatedVCs',
        waiter=tasks.Waiter.fixed_delay(_WATCHING_RATED_VC_WAIT_TIME),
    )
    async def _watch_rated_vcs_task(self, _: Any) -> None:
        await self.bot.wait_until_ready()
        # Publish completed results first, even if another contest has an API error.
        await self._publish_rated_vc_results()
        for vc_id in await self.bot.user_db.get_ongoing_rated_vc_ids():
            try:
                vc = await self.bot.user_db.get_rated_vc(vc_id)
                if (
                    time.time() >= vc.finish_time
                    and not await self.bot.user_db.has_rated_vc_result(vc_id)
                    and await self.bot.user_db.get_rated_vc_user_ids(vc_id)
                ):
                    await self._recover_public_vc(vc_id, vc.guild_id, publish=True)
            except (
                cf.CodeforcesApiError,
                ContestCogError,
                discord.HTTPException,
                OSError,
            ) as error:
                self.logger.warning(
                    'Could not process rated virtual %s: %s', vc_id, error
                )
        await self._publish_rated_vc_results()

    async def _publish_rated_vc_results(self) -> None:
        for (
            vc_id,
            guild_id,
            payload,
        ) in await self.bot.user_db.unpublished_rated_vc_results():
            channel_id = await self.bot.user_db.get_rated_vc_channel(guild_id)
            channel = (
                self.bot.get_channel(channel_id) if channel_id is not None else None
            )
            if channel is None:
                self.logger.warning('Cannot find channel for rated virtual %s', vc_id)
                continue

            report = json.loads(payload)
            title, lines = self._vc_recovery_message(report)
            nonce = f'tle-vc-{vc_id}-{int(report["applied"])}'
            pages = [
                (
                    None,
                    discord_common.cf_color_embed(
                        title=title, description='\n'.join(chunk)
                    ),
                )
                for chunk in paginator.chunkify(lines, _STANDINGS_PER_PAGE)
            ]
            try:
                if len(pages) == 1:
                    message = await channel.send(embed=pages[0][1], nonce=nonce)
                else:
                    view = paginator.PaginatorView(pages, timeout=5 * 60)
                    message = await channel.send(
                        embed=pages[0][1], view=view, nonce=nonce
                    )
                    view.message = message
            except discord.HTTPException as error:
                self.logger.warning(
                    'Could not announce rated virtual %s: %s', vc_id, error
                )
                continue
            await self.bot.user_db.mark_rated_vc_result_published(vc_id, message.id)

    @commands.hybrid_command(
        brief='Unregister this user from an ongoing ratedvc', usage='@user'
    )
    @commands.has_any_role(constants.TLE_ADMIN, constants.TLE_MODERATOR)
    async def _unregistervc(self, ctx: commands.Context, user: discord.Member) -> None:
        """Unregister this user from an ongoing ratedvc."""
        ongoing_vc_member_ids = await self._get_ongoing_vc_participants()
        if str(user.id) not in ongoing_vc_member_ids:
            raise ContestCogError(f'{user.mention} has no ongoing ratedvc!')
        await self.bot.user_db.remove_last_ratedvc_participation(user.id)
        await ctx.send(
            embed=discord_common.embed_success(
                f'Successfully unregistered {user.mention} from the ongoing vc.'
            )
        )

    @commands.hybrid_command(brief='Set the rated vc channel to the current channel')
    @commands.has_role(constants.TLE_ADMIN)
    async def set_ratedvc_channel(self, ctx: commands.Context) -> None:
        """Sets the rated vc channel to the current channel."""
        await self.bot.user_db.set_rated_vc_channel(ctx.guild.id, ctx.channel.id)
        await ctx.send(
            embed=discord_common.embed_success('Rated VC channel saved successfully')
        )

    @commands.hybrid_command(brief='Get the rated vc channel')
    async def get_ratedvc_channel(self, ctx: commands.Context) -> None:
        """Gets the rated vc channel."""
        channel_id = await self.bot.user_db.get_rated_vc_channel(ctx.guild.id)
        channel = ctx.guild.get_channel(channel_id)
        if channel is None:
            raise ContestCogError('There is no rated vc channel')
        embed = discord_common.embed_success('Current rated vc channel')
        embed.add_field(name='Channel', value=channel.mention)
        await ctx.send(embed=embed)

    @commands.hybrid_command(brief='Show vc ratings')
    async def vcratings(self, ctx: commands.Context) -> None:
        users = []
        for member_id, handle in await self.bot.user_db.get_handles_for_guild(
            ctx.guild.id
        ):
            member = await self.member_converter.convert(ctx, str(member_id))
            rating = await self.bot.user_db.get_vc_rating(
                member_id, default_if_not_exist=False
            )
            users.append((member, handle, rating))
        # Filter only rated users. (Those who entered at least one rated vc.)
        users = [
            (member, handle, rating)
            for member, handle, rating in users
            if rating is not None
        ]
        users.sort(key=lambda user: -user[2])

        _PER_PAGE = 10

        def make_page(chunk: Sequence[Any], page_num: int) -> tuple[str, discord.Embed]:
            style = table.Style('{:>}  {:<}  {:<}  {:<}')
            t = table.Table(style)
            t += table.Header('#', 'Name', 'Handle', 'Rating')
            t += table.Line()
            for index, (member, handle, rating) in enumerate(chunk):
                rating_str = f'{rating} ({cf.rating2rank(rating).title_abbr})'
                t += table.Data(
                    _PER_PAGE * page_num + index,
                    f'{member.display_name}',
                    handle,
                    rating_str,
                )

            table_str = f'```\n{t}\n```'
            embed = discord_common.cf_color_embed(description=table_str)
            return 'VC Ratings', embed

        if not users:
            raise ContestCogError('There are no active VCers.')

        pages = [
            make_page(chunk, k)
            for k, chunk in enumerate(paginator.chunkify(users, _PER_PAGE))
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(
        brief='Plot vc rating for a list of at most 5 users', usage='@user1 @user2 ..'
    )
    async def vcrating(self, ctx: commands.Context, *members: discord.Member) -> None:
        """Plots VC rating for at most 5 users."""
        assert isinstance(ctx.author, discord.Member)
        members = members or (ctx.author,)
        if len(members) > 5:
            raise ContestCogError('Cannot plot more than 5 VCers at once.')
        plot_data = defaultdict(list)

        min_rating = 1100
        max_rating = 1800

        for member in members:
            rating_history = await self.bot.user_db.get_vc_rating_history(member.id)
            if not rating_history:
                raise ContestCogError(f'{member.mention} has no vc history.')
            for vc_id, rating in rating_history:
                vc = await self.bot.user_db.get_rated_vc(vc_id)
                date = dt.datetime.fromtimestamp(vc.finish_time)
                plot_data[member.display_name].append((date, rating))
                min_rating = min(min_rating, rating)
                max_rating = max(max_rating, rating)

        plt.clf()
        # plot at least from mid gray to mid purple
        for rating_data in plot_data.values():
            x, y = zip(*rating_data, strict=False)
            plt.plot(
                x,
                y,
                linestyle='-',
                marker='o',
                markersize=4,
                markerfacecolor='white',
                markeredgewidth=0.5,
            )

        gc.plot_rating_bg(cf.RATED_RANKS)
        plt.gcf().autofmt_xdate()

        plt.ylim(min_rating - 100, max_rating + 200)
        labels = [
            gc.StrWrap('{} ({})'.format(member_display_name, rating_data[-1][1]))
            for member_display_name, rating_data in plot_data.items()
        ]
        plt.legend(labels, loc='upper left', prop=gc.fontprop)

        discord_file = gc.get_current_figure_as_file()
        embed = discord_common.cf_color_embed(title='VC rating graph')
        discord_common.attach_image(embed, discord_file)
        discord_common.set_author_footer(embed, ctx.author)
        await ctx.send(embed=embed, file=discord_file)

    @discord_common.send_error_if(
        ContestCogError,
        rl.RanklistError,
        CacheError,
        cf_common.ResolveHandleError,
    )
    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Contests(bot))
