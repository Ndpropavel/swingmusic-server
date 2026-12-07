import hmac
import hashlib

from flask_jwt_extended import current_user

from swingmusic.config import UserConfig
from swingmusic.logger import log

# Usernames that may only be created through dedicated endpoints (e.g. the
# guest user via /auth/profile/guest/create), never via normal create/rename.
RESERVED_USERNAMES = {"guest"}


MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256


def password_error(password: str | None) -> dict | None:
    """
    Shared password policy for registration, admin-created accounts and
    password changes. Returns an error payload (``{"msg", "error"}``) or None.
    """
    if not (MIN_PASSWORD_LENGTH <= len(password or "") <= MAX_PASSWORD_LENGTH):
        return {
            "msg": f"Password must be {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} characters",
            "error": "weak_password",
        }
    return None


def is_reserved_username(username: str) -> bool:
    """
    Returns True if the given username is reserved and therefore cannot be used
    for normal account creation or renaming. Matching is case-insensitive and
    ignores surrounding whitespace.
    """
    return (username or "").strip().casefold() in RESERVED_USERNAMES


def hash_password(password: str, serverId: str = None) -> str:
    """
    Hashes the given password using sha256 algorithm and the user id as salt.

    :param password: The password to hash.

    :return: The hashed password.
    """
    if not serverId:
        serverId = UserConfig().serverId

    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), serverId.encode("utf-8"), 100000
    ).hex()


def check_password(password: str, hashed: str) -> bool:
    """
    This function checks if the given password matches the hashed password.

    :param password: The password to check.
    :param hashed: The hashed password.

    :return: Whether the password matches.
    """

    verified = False
    with_legacy = False

    config = UserConfig()

    # TRY: Verify with legacy serverId
    if config.legacy_serverId:
        verified = hmac.compare_digest(
            hash_password(password, config.legacy_serverId), hashed
        )
        with_legacy = verified

    if not verified:
        verified = hmac.compare_digest(hash_password(password, config.serverId), hashed)

    return verified, with_legacy


def get_current_userid() -> int:
    """
    Get the current session user.
    """
    try:
        return current_user["id"]
    except RuntimeError as e:
        # Catch this error raised during migration execution
        if log:
            log.error("get_current_userid: Unable to get current user id")
            log.error(e)
        # TODO: possible change to other than real userid,
        #       because it is really hard to debug when no fault but data goes to wrong user
        return 1
