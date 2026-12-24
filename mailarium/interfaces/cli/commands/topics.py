"""The ``topics`` command: build and persist topic models and clusters."""

from __future__ import annotations

import argparse
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mailarium.archive import ArchiveDatabase
    from mailarium.interfaces.cli.dependencies import CliDependencies
    from mailarium.investigation.topic_modeler import TopicModeler

_PREDICTION_BATCH_SIZE = 2000


def run(args: argparse.Namespace, dependencies: CliDependencies) -> None:
    """Handle `topics` subcommand."""
    action = getattr(args, "topics_action", None)
    if action == "build":
        run_topics_build(
            dependencies.archive_database,
            n_topics=getattr(args, "n_topics", 20),
            n_clusters=getattr(args, "n_clusters", None),
            skip_topics=getattr(args, "skip_topics", False),
            skip_clusters=getattr(args, "skip_clusters", False),
        )
    else:
        print("Usage: mailarium topics build [--n-topics N] [--n-clusters N]")
        sys.exit(2)
    sys.exit(0)


def _archive_texts(db: ArchiveDatabase) -> tuple[list[str], list[str]]:
    """Return (uids, texts) for all emails with non-empty body text."""
    return db.queries.nonempty_body_texts()


def run_topics_build(
    db: ArchiveDatabase,
    *,
    n_topics: int = 20,
    n_clusters: int | None = None,
    skip_topics: bool = False,
    skip_clusters: bool = False,
) -> None:
    """Build topic model and clusters, then persist results to the database.

    Args:
        db: The runtime-owned ArchiveDatabase instance.
        n_topics: Number of NMF topics to extract.
        n_clusters: Fixed number of clusters (None = auto-detect).
        skip_topics: Skip NMF topic modeling.
        skip_clusters: Skip KMeans clustering.
    """
    uids, texts = _archive_texts(db)

    if len(uids) < 2:
        print("Not enough emails for topic/cluster analysis (need at least 2).")
        return

    print(f"  {len(uids)} emails loaded for analysis.")

    if not skip_topics:
        _build_topics(db, uids, texts, n_topics=n_topics)

    if not skip_clusters:
        _build_clusters(db, uids, texts, n_clusters=n_clusters)


def _build_topics(db: ArchiveDatabase, uids: list[str], texts: list[str], *, n_topics: int) -> None:
    """Fit NMF topic model and persist topics + email-topic assignments."""
    from mailarium.investigation.topic_modeler import TopicModeler

    print(f"  Fitting NMF topic model (up to {n_topics} topics)…")
    modeler = TopicModeler(n_topics=n_topics)
    modeler.fit(texts)

    if not modeler.is_fitted:
        print("  Topic model could not be fitted (corpus too small or uniform).")
        return

    topics = modeler.get_topics(top_words=10)
    print(f"  Discovered {len(topics)} topics.")

    with db.operation():
        try:
            db.analytics.clear_topics()
            db.analytics.insert_topics(topics, commit=False)
            inserted = _assign_topics(db, modeler, uids, texts)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    print(f"  Topics stored. Email-topic assignments: {inserted}/{len(uids)} emails.")


def _assign_topics(db: ArchiveDatabase, modeler: TopicModeler, uids: list[str], texts: list[str]) -> int:
    """Predict in batches and stage each email's topics; return how many emails got one."""
    inserted = 0
    for start in range(0, len(uids), _PREDICTION_BATCH_SIZE):
        batch = slice(start, start + _PREDICTION_BATCH_SIZE)
        for uid, weights in zip(uids[batch], modeler.predict_batch(texts[batch]), strict=True):
            if weights:
                db.analytics.insert_email_topics_batch(uid, weights, commit=False)
                inserted += 1
    return inserted


def _build_clusters(db: ArchiveDatabase, uids: list[str], texts: list[str], *, n_clusters: int | None) -> None:
    """Fit TF-IDF KMeans cluster model and persist cluster assignments."""
    from sklearn.cluster import KMeans
    from sklearn.feature_extraction.text import TfidfVectorizer

    from mailarium.investigation.thread_summarizer import _tfidf_stop_words

    if len(uids) < 3:
        print("  Skipping clusters: need at least 3 emails.")
        return

    print("  Fitting TF-IDF cluster model…")
    vectorizer = TfidfVectorizer(max_features=5000, stop_words=_tfidf_stop_words(), sublinear_tf=True)
    tfidf = vectorizer.fit_transform(texts)

    if n_clusters is None:
        # Simple heuristic: sqrt(n/2), capped 5–30
        n_clusters = max(5, min(30, int((len(uids) / 2) ** 0.5)))

    actual_clusters = min(n_clusters, len(uids))
    print(f"  Using {actual_clusters} clusters for {len(uids)} emails.")

    km = KMeans(n_clusters=actual_clusters, random_state=42, n_init="auto")
    km.fit(tfidf)

    labels: list[int] = km.labels_.tolist()

    # Build cluster info
    cluster_labels: dict[int, list[str]] = {}
    for uid, label in zip(uids, labels, strict=True):
        cluster_labels.setdefault(label, []).append(uid)

    feature_names = vectorizer.get_feature_names_out()
    cluster_info = []
    for cluster_id, center in enumerate(km.cluster_centers_):
        top_indices = center.argsort()[::-1][:5]
        top_words = [feature_names[i] for i in top_indices]
        label_str = " / ".join(top_words[:3])
        cluster_info.append(
            {
                "cluster_id": cluster_id,
                "label": label_str,
                "size": len(cluster_labels.get(cluster_id, [])),
                "top_words": top_words,
            }
        )

    # Build assignments: (uid, cluster_id, distance_to_centroid); the closest email represents its cluster.
    assignments: list[tuple[str, int, float]] = []
    for start in range(0, len(uids), _PREDICTION_BATCH_SIZE):
        batch = slice(start, start + _PREDICTION_BATCH_SIZE)
        distances = km.transform(tfidf[batch])
        for uid, label, row in zip(uids[batch], labels[batch], distances, strict=True):
            assignments.append((uid, int(label), float(row[label])))

    closest: dict[int, tuple[float, str]] = {}
    for uid, label, distance in assignments:
        closest[label] = min((distance, uid), closest.get(label, (distance, uid)))
    for cluster_id, cluster in enumerate(cluster_info):
        cluster["representative_uid"] = closest[cluster_id][1] if cluster_id in closest else None

    with db.operation():
        try:
            db.analytics.clear_clusters()
            db.analytics.insert_cluster_info(cluster_info, commit=False)
            db.analytics.insert_clusters_batch(assignments, commit=False)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    print(f"  Clusters stored: {actual_clusters} clusters, {len(assignments)} assignments.")
