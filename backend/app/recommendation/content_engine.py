import time
from dataclasses import dataclass

from scipy.sparse import csr_matrix
from sklearn.feature_extraction.text import TfidfVectorizer

from sqlalchemy.orm import Session

from app.recommendation.content_metadata import load_media_for_features


@dataclass
class ContentModel:
    media_ids: list[int]
    media_id_to_index: dict[int, int]
    vectorizer: TfidfVectorizer
    tfidf_matrix: csr_matrix


_content_model: ContentModel | None = None


def build_content_model(db: Session, *, _mark=None) -> ContentModel:
    start = time.perf_counter()
    media_list = load_media_for_features(db)
    if _mark:
        _mark("metadata_load")

    print(
        f"Loaded {len(media_list)} media in "
        f"{time.perf_counter() - start:.2f}s",
        flush=True
    )
    start = time.perf_counter()

    if _mark:
        _mark()
    feature_texts = [media.text() for media in media_list]
    if _mark:
        _mark("features")
    print(
        f"Built {len(feature_texts)} feature texts in "
        f"{time.perf_counter() - start:.2f}s",
        flush=True
    )

    media_ids = [media.id for media in media_list]
    del media_list

    vectorizer = TfidfVectorizer(
        stop_words="english"
    )

    if _mark:
        _mark()
    tfidf_matrix = vectorizer.fit_transform(feature_texts)
    if _mark:
        _mark("tfidf")
    del feature_texts

    media_id_to_index = {
        media_id: index
        for index, media_id in enumerate(media_ids)
    }

    return ContentModel(
        media_ids=media_ids,
        media_id_to_index=media_id_to_index,
        vectorizer=vectorizer,
        tfidf_matrix=tfidf_matrix,
    )

def get_content_model(db: Session) -> ContentModel:
    global _content_model

    if _content_model is None:
        print("Building Content model...", flush=True)

        start = time.perf_counter()

        _content_model = build_content_model(db)

        print(
            f"Content model built in "
            f"{time.perf_counter() - start:.2f}s",
            flush=True
        )
    return _content_model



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


from sklearn.metrics.pairwise import cosine_similarity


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