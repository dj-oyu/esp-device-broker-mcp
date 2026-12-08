"""Registration digests bind approved *content*, never where files are stored."""

import hashlib
from typing import Any

SOURCE_LOCATION_FIELDS = {"cache_root"}
SOURCE_ADVISORY_FIELDS = {"submodule_repositories"}
PROJECT_EXCLUDE: dict[str, Any] = {
    "build_root": True,
    "source_repository": {name: True for name in SOURCE_LOCATION_FIELDS | SOURCE_ADVISORY_FIELDS},
}
FLASH_LOCATION_FIELDS = {"backup_directory"}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def source_digest(registration: Any, *, legacy: bool = False) -> str:
    del legacy
    return _sha(
        registration.model_dump_json(exclude=SOURCE_LOCATION_FIELDS | SOURCE_ADVISORY_FIELDS)
    )


def project_digest(project: Any) -> str:
    exclude = dict(PROJECT_EXCLUDE)
    # Build presets are executed options, so they are bound; a project without
    # presets keeps the digest it had before presets existed.
    if not getattr(project, "builds", None):
        exclude["builds"] = True
    return _sha(project.model_dump_json(exclude=exclude))


def project_digests(project: Any) -> frozenset[str]:
    return frozenset({project_digest(project)})


def flash_digest(registration: Any) -> str:
    return _sha(registration.model_dump_json(exclude=FLASH_LOCATION_FIELDS))


def flash_digests(registration: Any) -> frozenset[str]:
    return frozenset({flash_digest(registration)})
