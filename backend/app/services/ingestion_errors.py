"""Classify database failures without formatting exception text, SQL or parameters."""
import re

from sqlalchemy.exc import DBAPIError, DataError, DisconnectionError, TimeoutError


_DESCRIPTIONS = {
    "22001": "string exceeds column length",
    "22003": "numeric value out of range",
    "22007": "invalid datetime format",
    "22008": "datetime field out of range",
    "22021": "invalid character encoding",
    "22023": "invalid parameter value",
    "22P02": "invalid text representation",
    "22P05": "untranslatable character",
    "23502": "required value missing",
    "23503": "foreign key violation",
    "23505": "unique constraint violation",
    "23514": "check constraint violation",
    "40001": "serialization failure",
    "40P01": "deadlock detected",
    "53300": "too many connections",
    "55P03": "lock unavailable",
    "57014": "query canceled",
    "57P01": "database shutdown",
    "57P02": "database crash shutdown",
    "57P03": "database not accepting connections",
}
_TRANSIENT = {
    "08000", "08001", "08003", "08006", "08007",
    "40001", "40P01", "53300", "55P03", "57P01", "57P02", "57P03",
}


def database_failure(exc):
    """Return a safe description and whether a new attempt could succeed."""
    original = getattr(exc, "orig", None)
    code = (getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
            or getattr(getattr(original, "diag", None), "sqlstate", None))
    if isinstance(code, str) and re.fullmatch(r"[0-9A-Z]{5}", code):
        fallback = {"08": "connection error", "22": "invalid data",
                    "23": "integrity constraint violation"}.get(code[:2], "database error")
        reason = _DESCRIPTIONS.get(code, fallback)
        return f"PostgreSQL SQLSTATE {code}: {reason}", code in _TRANSIENT
    if isinstance(exc, DataError):
        return "Database rejected input data (SQLSTATE unavailable)", False
    transient = isinstance(exc, (TimeoutError, DisconnectionError)) or (
        isinstance(exc, DBAPIError) and exc.connection_invalidated
    )
    return f"Database failure ({type(exc).__name__}, SQLSTATE unavailable)", transient
