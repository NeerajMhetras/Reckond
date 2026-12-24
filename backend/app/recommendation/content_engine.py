from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from scipy.sparse import csr_matrix
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.recommendation.feature_builder import FeatureValues


@dataclass(frozen=True)
class ContentModel:
    media_ids: tuple[int, ...]
    media_id_to_index: Mapping[int, int]
    vectorizer: TfidfVectorizer
    tfidf_matrix: csr_matrix


def build_content_model(media_list: Iterable[FeatureValues], *, _mark=None) -> ContentModel:
    """Fit detached features. No I/O or publication."""
    if _mark:
        _mark()
    ids, feature_texts = [], []
    for media in media_list:
        ids.append(media.id)
        feature_texts.append(media.text())
    if _mark:
        _mark("features")
    media_ids = tuple(ids)
    del ids, media_list
    vectorizer = TfidfVectorizer(stop_words="english")
    if _mark:
        _mark()
    tfidf_matrix = vectorizer.fit_transform(feature_texts)
    if _mark:
        _mark("tfidf")
    del feature_texts
    for buffer in (tfidf_matrix.data, tfidf_matrix.indices, tfidf_matrix.indptr):
        buffer.flags.writeable = False
    return ContentModel(
        media_ids, MappingProxyType({mid: i for i, mid in enumerate(media_ids)}),
        vectorizer, tfidf_matrix,
    )


def build_user_preference_vector(
    model: ContentModel,
    ratings
) -> csr_matrix:

    preference_vector = None
    total_weight = 0.0

    for rating in ratings:

        media_index = model.media_id_to_index.get(
            rating.entertainment_id
        )

        if media_index is None:
            continue

        weight = (rating.rating - 5) / 5

        if weight == 0:
            continue

        media_vector = model.tfidf_matrix[media_index]

        weighted_vector = media_vector * weight

        if preference_vector is None:
            preference_vector = weighted_vector
        else:
            preference_vector += weighted_vector

        total_weight += abs(weight)

    if preference_vector is None:
        return csr_matrix(
            (1, model.tfidf_matrix.shape[1])
        )

    if total_weight > 0:
        preference_vector = preference_vector / total_weight

    return preference_vector


def get_content_scores(
    model: ContentModel,
    ratings,
    *, _mark=None,
):

    preference_vector = build_user_preference_vector(
        model,
        ratings
    )
    if _mark:
        _mark("preference")
    if preference_vector.nnz == 0:
        return None

    scores = cosine_similarity(
        preference_vector,
        model.tfidf_matrix
    )[0]

    if _mark:
        _mark("similarity")
    return scores