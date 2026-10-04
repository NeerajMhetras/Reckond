import time

from app.database.database import SessionLocal
from app.recommendation.content_engine import build_content_model


db = SessionLocal()



try:
    start = time.perf_counter()

    model = build_content_model(db)

    elapsed = time.perf_counter() - start

    print(f"Model built in: {elapsed:.2f}s")
    print(f"Media count: {len(model.media_ids)}")
    print(f"Matrix shape: {model.tfidf_matrix.shape}")
    print(f"Vocabulary size: {len(model.vectorizer.vocabulary_)}")

finally:
    db.close()