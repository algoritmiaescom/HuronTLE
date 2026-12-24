import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tle.cogs.contests import ContestCogError, Contests
from tle.util import paginator

pytestmark = pytest.mark.integration


@pytest.mark.parametrize('applied', [False, True])
async def test_vcrecover_reports_outcome(applied):
    vc = SimpleNamespace(guild_id='10', contest_id=2294, status=0, finish_time=0)
    cog = Contests(
        SimpleNamespace(
            user_db=SimpleNamespace(get_rated_vc=AsyncMock(return_value=vc))
        )
    )
    ctx = MagicMock()
    ctx.guild.id = 10
    report = {
        'applied': applied,
        'contest_id': 2294,
        'participants': [
            {
                'handle': 'Tester',
                'old_rating': 1500,
                'delta': 29,
                'min_delta': 29,
                'max_delta': 31,
            },
        ],
    }
    process = SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(json.dumps(report).encode(), b'')),
    )
    with (
        patch('pathlib.Path.is_file', return_value=True),
        patch('asyncio.create_subprocess_exec', AsyncMock(return_value=process)) as run,
        patch.object(paginator, 'paginate', AsyncMock()) as paginate,
    ):
        await Contests.vcrecover.callback(cog, ctx, 4)
    assert run.await_args.args[2:] == ('recover', '4', '--guild-id', '10')
    embed = paginate.await_args.args[1][0][1]
    if applied:
        assert 'ratings saved' in embed.title and '1529' in embed.description
    else:
        assert 'need review' in embed.title and '+29 to +31' in embed.description


async def test_vcrecover_rejects_other_guild():
    vc = SimpleNamespace(guild_id='11', status=0)
    cog = Contests(
        SimpleNamespace(
            user_db=SimpleNamespace(get_rated_vc=AsyncMock(return_value=vc))
        )
    )
    ctx = SimpleNamespace(guild=SimpleNamespace(id=10))
    with patch('asyncio.create_subprocess_exec', AsyncMock()) as run:
        with pytest.raises(ContestCogError, match='No pending virtual'):
            await Contests.vcrecover.callback(cog, ctx, 4)
    run.assert_not_awaited()


async def test_automatic_vc_result_is_sent_to_configured_channel_once(user_db):
    vc_id = await user_db.create_rated_vc(2294, 0, 1, 10, [41])
    await user_db.set_rated_vc_channel(10, 55)
    await user_db.finish_rated_vc(vc_id)
    report = {
        'contest_id': 2294,
        'applied': True,
        'participants': [{'handle': 'Tester', 'old_rating': 1500, 'delta': 29}],
    }
    await user_db.conn.execute(
        'INSERT INTO rated_vc_result (vc_id,payload) VALUES (?,?)',
        (vc_id, json.dumps(report)),
    )
    await user_db.conn.commit()
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=999)))
    bot = SimpleNamespace(user_db=user_db, get_channel=MagicMock(return_value=channel))
    cog = Contests(bot)

    await cog._publish_rated_vc_results()
    await cog._publish_rated_vc_results()

    bot.get_channel.assert_called_once_with(55)
    channel.send.assert_awaited_once()
    embed = channel.send.await_args.kwargs['embed']
    assert '2294' in embed.title and '1529' in embed.description
    assert not await user_db.unpublished_rated_vc_results()
