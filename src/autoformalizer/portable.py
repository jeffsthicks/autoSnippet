"""Mount a published formalization library in the authoring catalog."""

from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

from formalization_viewer.manifest import load_library, require_path

from . import catalog, library
from .files import external_state


def temporary_state():
    try:
        scratch = external_state(gettempdir())
    except ValueError:
        scratch = external_state(Path.home() / ".local/state/autoformalizer")
        scratch.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(prefix="autoformalizer-companion-", dir=scratch)


def validate(repository):
    return load_library(repository).summary()


def load(repository, database):
    return store(load_library(repository), database)


def store(edition, database):
    name, revision = edition.name, edition.revision
    with catalog.database(database) as db:
        library.ensure_schema(db)
        db.execute("INSERT INTO library_heads VALUES(?,?)", (name, revision))
        for identity, document in edition.documents.items():
            library.store_annotation(db, document, "repository-companion")
            db.execute("INSERT INTO retained_annotations VALUES(?,?,0)", (identity, None))
            if edition.reviews[identity] != "pending":
                db.execute("INSERT INTO annotation_review_baselines VALUES(?,?,0)", (identity, edition.reviews[identity]))
        db.executemany("INSERT INTO retained_lean_sources VALUES(?,?,?,?,?,?)",
                       ((name, revision, module, *held) for module, held in edition.modules.items()))
    return edition.title, {"library": {"project": str(edition.root), "name": name,
                                      "articles": {name: str(edition.root)}, "read_only": True, "portable": True}}
