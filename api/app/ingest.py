"""One path for every way data enters REDline (browser upload, API key, SDK, connectors):
checksum → dedupe → immutable raw object → run row. Caller audits, commits, then enqueues parsing."""

import hashlib
import io
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import parsers, storage
from .models import Run


class IngestError(ValueError):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def store_run(db: Session, *, org_id: uuid.UUID, program_id: uuid.UUID, user_id: uuid.UUID, filename: str, fileobj,
              name: str = "", dbc_bytes: bytes | None = None, source: dict | None = None,
              csv_mapping: dict | None = None) -> tuple[Run, bool]:
    """Returns (run, duplicate). fileobj must be seekable (UploadFile spool or temp file).
    CSV: an explicit wizard mapping wins; otherwise a lab template with the same layout signature applies."""
    from . import csvmap

    head = fileobj.read(csvmap.HEAD)
    fileobj.seek(0)
    fmt = parsers.detect(filename, head[:4096])
    meta: dict = {"source": source} if source else {}
    if fmt == "csv" or (csv_mapping and fmt in (None, "nmea")):  # wizard can also read .txt/.dat exports
        if csv_mapping:
            meta["csv_mapping"] = csvmap.CsvMapping.model_validate(csv_mapping).model_dump()
        elif tpl := csvmap.match_template(db, org_id, program_id, head):
            meta["csv_mapping"], meta["csv_template"] = tpl.mapping, tpl.name
        fmt = "csv" if csv_mapping else fmt
    if fmt is None:
        raise IngestError(415, f"unsupported file type; supported: {', '.join(sorted(parsers.FORMATS))}")
    if fmt in parsers.NEEDS_DBC and not dbc_bytes:
        raise IngestError(422, "CAN logs (.log/.blf) need a DBC file to decode signals")
    h, size = hashlib.sha256(), 0
    while chunk := fileobj.read(8 * 1024 * 1024):
        h.update(chunk)
        size += len(chunk)
    if size == 0:
        raise IngestError(422, "file is empty")
    sha = h.hexdigest()
    existing = db.scalar(select(Run).where(Run.program_id == program_id, Run.sha256 == sha))
    if existing:  # idempotent: same bytes in the same program → same run
        return existing, True
    fileobj.seek(0)
    run = Run(id=uuid.uuid4(), org_id=org_id, program_id=program_id, name=(name or filename.rsplit(".", 1)[0])[:200],
              filename=filename[:255], format=fmt, sha256=sha, size_bytes=size, status="queued", error="",
              sample_count=0, created_by=user_id, meta=meta or None)
    # raw files are stored once per org by content: the same bytes uploaded to another program cost no space
    run.object_key = f"{org_id}/sha256/{sha}"
    if not db.scalar(select(Run.id).where(Run.org_id == org_id, Run.object_key == run.object_key).limit(1)):
        storage.put_raw(run.object_key, fileobj, size, sha)
    if dbc_bytes:
        run.dbc_key = f"{org_id}/{program_id}/{run.id}/decode.dbc"
        storage.put_raw(run.dbc_key, io.BytesIO(dbc_bytes), len(dbc_bytes), hashlib.sha256(dbc_bytes).hexdigest())
    try:
        with db.begin_nested():  # savepoint: a concurrent upload of the same bytes may win the unique (program, sha)
            db.add(run)
            db.flush()
    except IntegrityError:
        winner = db.scalar(select(Run).where(Run.program_id == program_id, Run.sha256 == sha))
        if winner is None:
            raise
        return winner, True  # same content key: nothing orphaned
    return run, False
