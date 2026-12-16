"""Validate persistent TMDB job settings and translate them to a provider request."""
import re
from dataclasses import dataclass
from datetime import date

from app.models.media.entertainment import MediaType


class InvalidJob(ValueError):
    pass


@dataclass(frozen=True)
class Discovery:
    path: str
    query: dict
    first: int
    last: int

    def resume(self, cursor):
        page = cursor.get("page", self.first)
        if (cursor.keys() - {"page", "done"} or type(page) is not int
                or not self.first <= page <= self.last + 1
                or type(cursor.get("done", False)) is not bool):
            raise InvalidJob("Invalid page checkpoint")
        return page


def parse_date(value):
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() == value:
            return parsed
    except (TypeError, ValueError):
        pass
    raise InvalidJob("Expected a valid YYYY-MM-DD date")


def validate(provider, media_type, job_type, params):
    if (provider != "TMDB" or job_type != "discover"
            or media_type not in (MediaType.MOVIE, MediaType.SERIES)):
        raise InvalidJob("Expected TMDB discover job for movie or series")
    if not isinstance(params, dict):
        raise InvalidJob("Expected discovery settings as an object")
    endpoint = params.get("endpoint", "top_rated")
    first = params.get("start_page", 1)
    count = params.get("pages", params.get("max_pages", 1))
    if "pages" in params and "max_pages" in params:
        raise InvalidJob("Specify only one page count")
    if (type(first) is not int or type(count) is not int or first < 1
            or count < 1 or first + count - 1 > 500):
        raise InvalidJob("Requested page range must fit within pages 1 through 500")
    media = "movie" if media_type == MediaType.MOVIE else "tv"
    allowed = {"endpoint", "start_page", "pages", "max_pages"}
    query = {}
    if endpoint in ("popular", "top_rated"):
        path = f"{media}/{endpoint}"
    elif endpoint == "trending":
        allowed.add("time_window")
        window = params.get("time_window", "day")
        if window not in ("day", "week"):
            raise InvalidJob("Trending time window must be day or week")
        if first != 1 or count != 1:
            raise InvalidJob("Trending supports a single daily or weekly snapshot")
        path = f"trending/{media}/{window}"
    elif endpoint == "discover":
        path = f"discover/{media}"
        allowed.update(("start_date", "end_date", "with_genres", "with_original_language", "sort_by"))
        field = "primary_release_date" if media == "movie" else "first_air_date"
        for key, suffix in (("start_date", "gte"), ("end_date", "lte")):
            if key in params:
                query[f"{field}.{suffix}"] = parse_date(params[key]).isoformat()
        if "start_date" in params and "end_date" in params and params["start_date"] > params["end_date"]:
            raise InvalidJob("Start date cannot follow end date")
        if "with_genres" in params:
            genres = params["with_genres"]
            if (not isinstance(genres, list) or not genres
                    or any(type(g) is not int or not 0 < g <= 2147483647 for g in genres)):
                raise InvalidJob("Genres must be a nonempty list of positive integer IDs")
            query["with_genres"] = ",".join(map(str, dict.fromkeys(genres)))
        if "with_original_language" in params:
            language = params["with_original_language"]
            if not isinstance(language, str) or not re.fullmatch("[a-z]{2}", language):
                raise InvalidJob("Expected a lowercase two-letter original language")
            query["with_original_language"] = language
        if "sort_by" in params:
            fields = {"popularity", "vote_average", "vote_count", field}
            fields.update({"revenue", "title", "original_title"} if media == "movie"
                          else {"name", "original_name"})
            sort = params["sort_by"]
            if not isinstance(sort, str) or sort not in {
                f"{key}.{direction}" for key in fields for direction in ("asc", "desc")
            }:
                raise InvalidJob("Invalid sort for this media type")
            query["sort_by"] = sort
    else:
        raise InvalidJob("Unsupported TMDB endpoint")
    if params.keys() - allowed:
        raise InvalidJob("Unsupported parameters for this TMDB endpoint")
    return Discovery(path, query, first, first + count - 1)
