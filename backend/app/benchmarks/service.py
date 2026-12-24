"""Standalone, single-process measurement of the real model builders and service."""
import gc
import os
from contextlib import contextmanager, redirect_stdout

from pydantic import TypeAdapter
from sqlalchemy import select

from app.models import Rating
from app.recommendation import collaborative_engine as cf
from app.recommendation import content_engine as content
from app.recommendation.recommender import recommend_for_user
from app.recommendation.lifecycle import ModelManager, build_candidate
from app.schemas.recommendation.recommendation import RecommendationResponse

from .database import read_session
from .metrics import Stages, matrix_info, sql_sample
from .system import python_containers, rss_sample


@contextmanager
def isolated_models(engine):
    manager = ModelManager(engine)
    try:
        yield manager
    finally:
        manager.shutdown()


def build(engine, manager, name, measurements, memory):
    @contextmanager
    def probe(connection):
        nonlocal sql
        with sql_sample(connection) as sql:
            yield

    sql = None
    with rss_sample() as rss:
        timer = Stages()
        candidate = build_candidate(engine, name, _mark=timer, _probe=probe)
        timer.finish("build")
    if not manager.publish(candidate):
        raise RuntimeError("Benchmark model publication rejected")
    if candidate.model is not None:
        measurements.record(name, timer, sql)
        memory[name].append(rss)


def cold(engine, config, catalog, measurements, report):
    memory = report["memory"] = {"content": [], "collaborative": []}
    models = report["models"] = {}
    for _ in range(config.builds):
        state = None
        gc.collect()
        with isolated_models(engine) as manager:
            if catalog["entertainment"]:
                build(engine, manager, "content", measurements, memory)
            if catalog["ratings"]:
                build(engine, manager, "collaborative", measurements, memory)
            state = manager.capture()
    # Separate the first empty-cache construction from later rebuilds.
    report["first_build_ms"] = {
        key: values[0] for key, values in measurements.samples.items() if key.endswith(".build")
    }
    cm = state.content.model if state.content else None
    if cm is None:
        models["content"] = {"status": "insufficient_data", "reason": "empty catalog or vocabulary"}
        for stage in ("build", "metadata_load", "features", "tfidf"):
            measurements.unavailable("content." + stage, "empty catalog or vocabulary")
    else:
        models["content"] = dict(status="built", matrix=matrix_info(cm.tfidf_matrix),
                                 vocabulary=len(cm.vectorizer.vocabulary_),
                                 idf_bytes=int(cm.vectorizer.idf_.nbytes),
                                 python_index_estimate_bytes=python_containers(
                                     cm.media_ids, cm.media_id_to_index, cm.vectorizer.vocabulary_))
    model = state.collaborative.model if state.collaborative else None
    if model is None:
        models["collaborative"] = dict(status="insufficient_data", ratings=0, users=0, items=0)
        for stage in ("build", "ratings_load"):
            measurements.unavailable("collaborative." + stage, "no ratings")
    else:
        models["collaborative"] = dict(
            status="built", users=len(model.user_ratings), items=len(model.item_vectors),
            ratings=sum(map(len, model.user_ratings.values())),
            python_container_estimate_bytes=python_containers(vars(model)),
        )
    return state


def warm(engine, config, uid, measurements, report, state):
    # Missing stages stay explicit when the service takes a fallback path.
    for name in ("content.preference", "content.similarity", "hybrid.content_selection",
                 "hybrid.content_candidates", "hybrid.collaborative_candidates",
                 "hybrid.seen_filter", "hybrid.normalize_combine", "hybrid.ranking",
                 "hybrid.database_retrieval", "hybrid.media_serialization",
                 "service.warm", "service.response_json"):
        measurements.unavailable(name, "user, features or hybrid path unavailable")
    for stage in ("candidate_retrieval", "similarity", "generation"):
        measurements.unavailable("collaborative." + stage, "no qualifying collaborative candidates")
    if uid is None:
        report["service"] = {"status": "insufficient_data", "reason": "no matching user"}
        return
    with read_session(engine) as db:
        ratings = db.scalars(select(Rating).where(Rating.user_id == uid)).all()
    info = report["service"] = dict(user_ratings=len(ratings))
    cm = state.content.model if state.content else None
    model = state.collaborative.model if state.collaborative else None
    if ratings and (cm is None or model is None):
        info.update(status="insufficient_data", reason="required model unavailable")
        return
    adapter = TypeAdapter(list[RecommendationResponse])
    # Measure the uninstrumented service in its own pass. Never include
    # SQL hashing, stage callbacks or response validation in this latency.
    for iteration in range(-config.warmups, config.iterations):
        with read_session(engine) as db:
            service = Stages()
            results = recommend_for_user(db, uid, state=state, limit=config.limit)
            service.finish("warm")
        encoding = Stages()
        data = adapter.dump_json(adapter.validate_python(results))
        encoding.finish("response_json")
        if iteration >= 0:
            info.update(status="measured", results=len(results), response_bytes=len(data))
            measurements.record("service", service)
            measurements.record("service", encoding)

    for iteration in range(-config.warmups, config.iterations):
        measured = iteration >= 0
        if ratings:
            timer = Stages()
            scores = content.get_content_scores(cm, ratings, _mark=timer)
            if measured:
                measurements.record("content", timer)
            timer = Stages()
            candidates = cf.get_collaborative_recommendations(
                model, uid, limit=config.limit, _mark=timer)
            timer.finish("generation")
            if measured:
                info["collaborative_results"] = len(candidates)
                info["collaborative_status"] = "measured" if candidates else "insufficient_data"
                if not candidates:
                    # Keep only stages actually executed when no positive match exists.
                    del timer.elapsed["generation"]
                measurements.record("collaborative", timer)
        with read_session(engine) as db, sql_sample(db.connection()) as sql:
            timer = Stages()
            observations = []
            recommend_for_user(db, uid, state=state, limit=config.limit, _mark=timer,
                               observe=observations.append)
        if measured:
            info["fallback"] = observations[0].fallback
            info["path"] = "popularity" if timer.fallback else "hybrid"
            measurements.queries["service"].append(sql)
            if ratings and scores is None:
                timer.elapsed.pop("content_selection", None)
            measurements.record("hybrid", timer)


def benchmark_service(engine, config, catalog, uid, measurements, report):
    with open(os.devnull, "w") as sink, redirect_stdout(sink):
        state = cold(engine, config, catalog, measurements, report)
        warm(engine, config, uid, measurements, report, state)
        return state
