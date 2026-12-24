from tle.util.vc_rating import elo_deltas, scores_for, virtual_submissions


def submission(index, elapsed, verdict='OK', start=1000, mode='VIRTUAL', points=None):
    return {
        'author': {'participantType': mode, 'startTimeSeconds': start},
        'problem': {'index': index, 'points': points},
        'creationTimeSeconds': start + elapsed,
        'relativeTimeSeconds': elapsed,
        'id': elapsed,
        'verdict': verdict,
    }


def test_elo_ignores_non_participants_and_is_zero_sum():
    ratings = {'a': 1500, 'b': 1500, 'c': 1500, 'other': 2500}
    assert elo_deltas(ratings, {'a': (3, 0), 'b': (2, 0), 'c': (2, 0)}) == {
        'a': 16,
        'b': -8,
        'c': -8,
    }
    scores = {'a': (3, 0), 'b': (2, 0), 'c': (2, 0), 'other': (4, 0)}
    assert sum(elo_deltas({**ratings, 'b': 1391, 'c': 1820}, scores).values()) == 0
    assert elo_deltas(ratings, {'a': (1, 0)}) == {'a': 0}
    assert elo_deltas(ratings, {}) == {}


def test_virtual_submissions_respect_the_actual_contest_duration():
    late = submission('A', 9000)
    practice = submission('B', 700, mode='PRACTICE')
    earlier_session = submission('C', 300, start=900)
    rows = [late, practice, earlier_session]
    assert virtual_submissions(rows, 1000.5, 20000, 7200) == []
    assert virtual_submissions(rows, 1000.5, 20000, 18000) == [late]


def test_gym_penalty_uses_elapsed_time_and_wrong_attempts():
    first = [
        submission('A', 60, 'COMPILATION_ERROR'),
        submission('A', 600, 'WRONG_ANSWER'),
        submission('A', 1800),
    ]
    second = [submission('A', 2400)]
    assert scores_for({'first': first, 'second': second}, 'ICPC') == (
        {'first': (1, -50), 'second': (1, -40)},
        'ICPC',
    )


def test_regular_round_uses_codeforces_problem_scores():
    rows = [
        submission('A', 60, 'WRONG_ANSWER', points=500),
        submission('A', 600, points=500),
    ]
    assert scores_for({'first': rows}, 'CF') == ({'first': (430, 0)}, 'CF')
