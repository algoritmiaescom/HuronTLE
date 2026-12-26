import os
from pathlib import Path

DATA_DIR = Path('data')
LOGS_DIR = Path('logs')

DB_DIR = DATA_DIR / 'db'
MISC_DIR = DATA_DIR / 'misc'
TEMP_DIR = DATA_DIR / 'temp'

USER_DB_FILE_PATH = DB_DIR / 'user.db'
CACHE_DB_FILE_PATH = DB_DIR / 'cache.db'

NOTO_SANS_CJK_REGULAR_FONT_PATH = Path(
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc'
)
if not NOTO_SANS_CJK_REGULAR_FONT_PATH.is_file():
    NOTO_SANS_CJK_REGULAR_FONT_PATH = (
        DATA_DIR / 'assets' / 'fonts' / 'NotoSansCJK-Regular.ttc'
    )

CONTEST_WRITERS_JSON_FILE_PATH = MISC_DIR / 'contest_writers.json'

LOG_FILE_PATH = LOGS_DIR / 'tle.log'

ALL_DIRS = tuple(
    attrib_value
    for attrib_name, attrib_value in list(globals().items())
    if attrib_name.endswith('DIR')
)

GITGUD_POINTS_BY_DELTA = {
    -500: 1,
    -400: 1,
    -300: 2,
    -200: 3,
    -100: 5,
    0: 8,
    100: 13,
    200: 21,
    300: 34,
    400: 55,
    500: 89,
}


ALLOW_DUEL_SELF_REGISTER = False


def _get_role_from_env(name: str, default: str) -> str | int:
    value = os.environ.get(name, default)
    # Try parsing as an int, which is a role id.
    try:
        return int(value)
    except ValueError:
        return value


TLE_ADMIN = _get_role_from_env('TLE_ADMIN', 'Admin')
TLE_MODERATOR = _get_role_from_env('TLE_MODERATOR', 'Moderator')
TLE_TRUSTED = _get_role_from_env('TLE_TRUSTED', 'Trusted')
TLE_PURGATORY = _get_role_from_env('TLE_PURGATORY', 'Purgatory')

_DEFAULT_COLOR = 0xFFAA10
_DEFAULT_STAR = '\N{WHITE MEDIUM STAR}'

# OAuth / Codeforces OpenID Connect
OAUTH_CLIENT_ID = os.environ.get('OAUTH_CLIENT_ID')
OAUTH_CLIENT_SECRET = os.environ.get('OAUTH_CLIENT_SECRET')
OAUTH_REDIRECT_URI = os.environ.get('OAUTH_REDIRECT_URI')
OAUTH_SERVER_PORT = int(os.environ.get('OAUTH_SERVER_PORT', '8080'))
OAUTH_CONFIGURED = bool(OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET and OAUTH_REDIRECT_URI)
