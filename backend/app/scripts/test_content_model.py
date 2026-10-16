import time

from app.database.database import SessionLocal
from app.recommendation.content_engine import build_content_model,get_content_scores
from app.models.interactions.rating import Rating


db = SessionLocal()



try:
    start = time.perf_counter()

    model = build_content_model(db)
    user_id = 1

    ratings = (
        db.query(Rating)
        .filter(Rating.user_id == user_id)
        .all()
    )
    score_start = time.perf_counter()

    scores = get_content_scores(
        model,
        ratings
    )

    print(
        f"Content scoring time: "
        f"{time.perf_counter() - score_start:.4f}s"
    )

    print(f"Number of scores: {len(scores)}")

    elapsed = time.perf_counter() - start

    print(f"Model built in: {elapsed:.2f}s")
    print(f"Media count: {len(model.media_ids)}")
    print(f"Matrix shape: {model.tfidf_matrix.shape}")
    print(f"Vocabulary size: {len(model.vectorizer.vocabulary_)}")

finally:
    db.close()