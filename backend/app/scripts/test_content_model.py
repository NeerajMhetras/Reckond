import time

from app.database.database import SessionLocal, engine
from app.recommendation.content_engine import get_content_scores
from app.recommendation.lifecycle import build_candidate
from app.models.interactions.rating import Rating


def main():
    start = time.perf_counter()
    model = build_candidate(engine, "content").model
    if model is None:
        print("Empty catalog or vocabulary")
        return
    with SessionLocal() as db:
        ratings = db.query(Rating).filter(Rating.user_id == 1).all()
    score_start = time.perf_counter()

    scores = get_content_scores(
        model,
        ratings
    )

    print(
        f"Content scoring time: "
        f"{time.perf_counter() - score_start:.4f}s"
    )

    print(f"Number of scores: {len(scores) if scores is not None else 0}")

    elapsed = time.perf_counter() - start

    print(f"Model built in: {elapsed:.2f}s")
    print(f"Media count: {len(model.media_ids)}")
    print(f"Matrix shape: {model.tfidf_matrix.shape}")
    print(f"Vocabulary size: {len(model.vectorizer.vocabulary_)}")


if __name__ == "__main__":
    main()
