"""The content model and the legacy ORM similarity path share one text format."""
from dataclasses import dataclass, field


def add_feature(features, value, weight=1):
    if value:
        features.extend([value] * weight)


@dataclass(slots=True)
class FeatureValues:
    id: int
    title: str
    description: str | None
    genres: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    cast: list[str] = field(default_factory=list)
    crew: list[str] = field(default_factory=list)
    series_type: str | None = None
    animation_type: str | None = None
    authors: list[str] = field(default_factory=list)
    publisher: str | None = None
    platforms: list[str] = field(default_factory=list)

    def text(self) -> str:
        features = []
        add_feature(features, self.title, 2)
        add_feature(features, self.description)
        for values, weight in ((self.genres, 3), (self.keywords, 2),
                               (self.cast, 2), (self.crew, 3)):
            for value in values:
                add_feature(features, value, weight)
        add_feature(features, self.series_type, 2)
        add_feature(features, self.animation_type, 2)
        for author in self.authors:
            add_feature(features, author, 3)
        add_feature(features, self.publisher)
        for platform in self.platforms:
            add_feature(features, platform)
        return " ".join(features).lower()


def build_feature_text(media):
    """Adapter for callers that already have an Entertainment ORM instance."""
    values = FeatureValues(media.id, media.title, media.description)
    screen = media.movie_details or media.series_details
    if screen:
        values.genres = [g.name for g in screen.genres]
        values.keywords = [k.name for k in screen.keywords]
        values.cast = [c.person.name for c in screen.cast if c.person]
        values.crew = [c.person.name for c in screen.crew if c.person]
        if not media.movie_details:
            if screen.series_type:
                values.series_type = screen.series_type.value
            if screen.animation_type:
                values.animation_type = screen.animation_type.value
    elif media.book_details:
        values.authors = [a.name for a in media.book_details.authors]
        values.publisher = media.book_details.publisher
    elif media.game_details:
        values.platforms = [p.name for p in media.game_details.platforms]
    return values.text()
