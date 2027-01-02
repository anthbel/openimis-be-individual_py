"""Python import pipeline for individuals: chunked, parallel, with upload-wide deduplication.

Opt-in. It runs when an upload picks the ``Python Pipeline Import Individuals``
workflow; the SQL workflows stay the default and are untouched.

Stages:

1. **Stage and validate** (map, one task per chunk, parallel). Parse a chunk of
   the file, validate each row (required fields, validation calculations,
   location), and insert the rows with their result. The village is resolved
   once, here, and kept with the row.
2. **Deduplicate** (reduce, once). Set-based comparison of the ``uniqueness``
   fields over the whole upload, the other uploads still pending, and the
   existing individuals. Chunks only produce rows; comparing happens after all
   of them are in, so a duplicate split across two chunks is still found.
3. **Review**. The usual maker-checker task, or an immediate import when
   maker-checker is off.
4. **Import**. Create the individuals of the valid, accepted rows, chunk by
   chunk, then their groups, in one transaction. Each row is linked to the
   individual created from it by id.

Executors (``individual_import_pipeline_executor``):

* ``inline``: in the calling process, chunk by chunk.
* ``process``: a local process pool of ``individual_import_pipeline_workers``,
  for stage 1. Stage 4 runs inline: it runs inside the approval's transaction,
  where forking would close the connection the approval still needs.
* ``celery``: one celery task per chunk for stage 1; the last one to finish
  triggers stage 2. One task for stage 4, which holds its one transaction.
"""
import datetime
import json
import logging
import multiprocessing
import uuid
from collections import OrderedDict, deque
from concurrent.futures import ProcessPoolExecutor

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import DatabaseError, connections, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform
from django.utils.translation import gettext_lazy as _

from core.models import User
from workflow.exceptions import PythonWorkflowHandlerException
from individual.apps import IndividualConfig
from individual.models import (
    Individual,
    IndividualDataSource,
    IndividualDataSourceUpload,
)

logger = logging.getLogger(__name__)

WORKFLOW_GROUP = "individual"
PIPELINE_IMPORT_WORKFLOW = "Python Pipeline Import Individuals"
PIPELINE_VALID_WORKFLOW = "Python Pipeline Valid Upload Individuals"

CSV_CONTENT_TYPE = "text/csv"
SUPPORTED_CONTENT_TYPES = (
    CSV_CONTENT_TYPE,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.oasis.opendocument.spreadsheet",
)
PENDING_STATUSES = (
    IndividualDataSourceUpload.Status.TRIGGERED,
    IndividualDataSourceUpload.Status.IN_PROGRESS,
    IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION,
)


def is_pipeline_workflow(workflow_name):
    return workflow_name == PIPELINE_IMPORT_WORKFLOW


def valid_items_workflow(upload_record):
    """The workflow that imports an upload's valid rows once they are approved."""
    if upload_record is not None and is_pipeline_workflow(upload_record.workflow):
        return f"{WORKFLOW_GROUP}.{PIPELINE_VALID_WORKFLOW}"
    return IndividualConfig.validation_import_valid_items_workflow


# --- configuration -----------------------------------------------------------

def _executor():
    """The configured executor; "auto" picks the fastest one the deployment supports.

    "auto" means celery (chunks across the workers, nothing held in the request)
    when async mutations are on - which is when celery workers are deployed -
    and inline otherwise, so an installation without a broker never waits on one.
    """
    executor = IndividualConfig.individual_import_pipeline_executor or "auto"
    if executor == "auto":
        import core

        return "celery" if core.async_mutations else "inline"
    return executor


def _chunk_size():
    return int(IndividualConfig.individual_import_pipeline_chunk_size or 5000)


def _workers():
    return int(IndividualConfig.individual_import_pipeline_workers or 4)


def _dispatch_in_worker():
    return (IndividualConfig.individual_import_pipeline_dispatch or "worker") == "worker"


def _schema_properties():
    return json.loads(IndividualConfig.individual_schema).get("properties", {})


# --- pipeline state on the upload ------------------------------------------

def _update_state(upload_id, **changes):
    """Merge ``changes`` into the upload's pipeline state, atomically, and return it.

    A queryset update, not ``save()``: a state change is bookkeeping and must
    not add a history row per chunk.
    """
    with transaction.atomic():
        upload = IndividualDataSourceUpload.objects.select_for_update().get(id=upload_id)
        json_ext = upload.json_ext or {}
        state = {**json_ext.get("pipeline", {}), **changes}
        IndividualDataSourceUpload.objects.filter(id=upload_id).update(
            json_ext={**json_ext, "pipeline": state}
        )
        return state


def _count(upload_id, key, increment=1):
    """Add to a counter of the pipeline state; returns the state."""
    with transaction.atomic():
        state = _update_state(upload_id)
        return _update_state(upload_id, **{key: state.get(key, 0) + increment})


def _set_status(upload_id, status, error=None):
    values = {"status": status}
    if error is not None:
        values["error"] = error
    IndividualDataSourceUpload.objects.filter(id=upload_id).update(**values)


# The key of an upload's error that holds the reason its group step was refused.
GROUP_STEP_ERROR = "group_step"

CHANGED_MEANWHILE = _("The same persons or households were being changed at the same time.")
NOT_SAVED = _("The data could not be saved.")
NOT_QUEUED = _("The import was not started: the task queue did not answer.")
NOT_QUEUED_TASK_OPEN = _("The import was not started: the task queue did not answer. Its task is open again: "
                         "approve it again.")
# The SQLSTATE of a statement stopped by another transaction: serialization failure, deadlock, lock not available.
_CONCURRENT_CHANGE = ("40001", "40P01", "55P03")


def failure_reason(exc):
    """The message of a failure as the upload's error shows it; a database error is described, not quoted."""
    if isinstance(exc, ValidationError):
        return "; ".join(exc.messages)
    if isinstance(exc, DatabaseError):
        sqlstate = getattr(exc.__cause__, "sqlstate", None) or getattr(exc.__cause__, "pgcode", None)
        return str(CHANGED_MEANWHILE if sqlstate in _CONCURRENT_CHANGE else NOT_SAVED)
    return str(exc)


def failure_error(upload_id, entries):
    """``entries`` as the upload's error, after the reason its group step was refused, if it was."""
    previous = IndividualDataSourceUpload.objects.filter(id=upload_id).values_list("error", flat=True).first()
    refusal = previous.get(GROUP_STEP_ERROR) if isinstance(previous, dict) else None
    if refusal:
        return {GROUP_STEP_ERROR: refusal, **entries}
    return entries


def _fail(upload_id, exc, reason=None):
    """Sets the upload FAIL for ``exc``, with ``reason``, or the message of ``exc``, as its error."""
    logger.error("Individual import pipeline failed for upload %s", upload_id, exc_info=exc)
    _set_status(
        upload_id,
        IndividualDataSourceUpload.Status.FAIL,
        failure_error(upload_id, {
            "pipeline": str(reason or failure_reason(exc)), "timestamp": datetime.datetime.now().isoformat()}),
    )


class NotQueued(Exception):
    """The task queue did not take a task."""


def _queue(task, *arguments):
    try:
        task.delay(*arguments)
    except Exception as exc:
        raise NotQueued(str(NOT_QUEUED)) from exc


# --- stage 0: register the upload (in the request) -------------------------

def register_upload(user, import_file):
    """Create the upload entry pointing at the stored file, without reading it.

    The request only records where the file is; parsing and validating happen
    in the pipeline, so a large file does not hold the request.
    """
    if import_file.content_type not in SUPPORTED_CONTENT_TYPES:
        raise ValueError("Unsupported content type: {}".format(import_file.content_type))
    upload = IndividualDataSourceUpload(
        source_name=import_file.name,
        source_type="individual import",
        json_ext={"pipeline": {
            "file": IndividualConfig.get_individual_upload_file_path(import_file.name),
            "content_type": import_file.content_type,
        }},
    )
    upload.save(username=user.login_name)
    return upload


# --- reading the file --------------------------------------------------------

def _iter_chunks(path, content_type, chunk_size):
    from individual import upload_typing

    with default_storage.open(path, "rb") as handle:
        if content_type == CSV_CONTENT_TYPE:
            for chunk in upload_typing.read_csv(handle, chunksize=chunk_size):
                yield chunk
        else:
            frame = upload_typing.read_excel(handle)
            for start in range(0, len(frame), chunk_size):
                yield frame.iloc[start:start + chunk_size]


def _records(chunk):
    from individual.upload_typing import typed_record

    if "Unnamed: 0" in chunk.columns:
        chunk = chunk.drop("Unnamed: 0", axis=1)
    properties = _schema_properties()
    # Same conversion as the SQL path's per-row `row.to_json()`, once per chunk.
    return [typed_record(record, properties) for record in json.loads(chunk.to_json(orient="records"))]


def check_headers(columns):
    from individual.workflows.utils import check_dataframe_headers

    # "id" is a base field the SQL workflows add to every row before this check;
    # here rows get their id when staged.
    check_dataframe_headers(set(columns) | {"id"}, json.loads(IndividualConfig.individual_schema))


# --- row validation (stage 1, per worker) -----------------------------------

class _ValidationContext:
    """What every row of an upload is checked against, loaded once per process."""

    def __init__(self, user):
        from location.models import Location, LocationManager

        self.user = user
        self.properties = _schema_properties()
        villages = {}
        ambiguous = set()
        rows = Location.objects.filter(type="V", *Location.filter_validity()).values_list(
            "id", "name", "code", "parent_id", "parent__parent_id", "parent__parent__parent_id"
        )
        for village_id, name, code, *ancestors in rows:
            key = (name, code)
            if key in villages:
                ambiguous.add(key)
            villages[key] = (village_id, *ancestors)
        self.villages = villages
        self.ambiguous = ambiguous
        unrestricted = (
            not settings.ROW_SECURITY or user.is_superuser or getattr(user, "is_imis_admin", False)
        )
        # A user is granted locations at some level (officer villages, user
        # districts): a village is allowed when it, or one of its ancestors, is.
        self.allowed = None if unrestricted else set(LocationManager().get_allowed_ids(user))


# One context per upload, built when its first chunk is validated: locations,
# grants and schema are read fresh for every upload, and a worker keeps only the
# few uploads it is working on.
_CONTEXTS = OrderedDict()
_MAX_CONTEXTS = 4


def _context(upload_id, user_id):
    key = str(upload_id)
    context = _CONTEXTS.get(key)
    if context is None:
        context = _CONTEXTS[key] = _ValidationContext(User.objects.get(id=user_id))
        while len(_CONTEXTS) > _MAX_CONTEXTS:
            _CONTEXTS.popitem(last=False)
    else:
        _CONTEXTS.move_to_end(key)
    return context


def _forget_context(upload_id):
    _CONTEXTS.pop(str(upload_id), None)


def _blank(value):
    return value is None or (isinstance(value, str) and value.strip() == "")


def _validate_record(record, context):
    """The row's validation errors, and the village it resolves to. A masked column holding the mask placeholder
    is refused, as the update workflow refuses it."""
    from individual.data_masking import masked_row_fields_holding_the_mask
    from individual.services import IndividualImportService

    errors = [
        {"field_name": field, "note": f"'{field}' holds the mask placeholder, which is not a value"}
        for field in masked_row_fields_holding_the_mask(record)
    ]
    for field in ("first_name", "last_name"):
        if _blank(record.get(field)):
            errors.append({"field_name": field, "note": f"'{field}' is required"})
    try:
        datetime.datetime.strptime(str(record.get("dob")), "%Y-%m-%d")
    except ValueError:
        errors.append({"field_name": "dob", "note": "'dob' must be a date formatted YYYY-MM-DD"})

    for field, properties in context.properties.items():
        if "validationCalculation" in properties and field in record:
            result = IndividualImportService._handle_validation_calculation(record, field, properties)
            if not result.get("success", False):
                errors.append({"field_name": result.get("field_name", field), "note": result.get("note")})

    location_id = None
    name, code = record.get("location_name"), record.get("location_code")
    if not (_blank(name) and _blank(code)):
        key = (name, code)
        if key not in context.villages:
            note = (f"Location with name '{name}' and code '{code}' is not valid. Please check the "
                    f"spelling against the list of locations in the system.")
        elif key in context.ambiguous:
            note = (f"Location with name '{name}' and code '{code}' is ambiguous, because there are "
                    f"more than one location with this name and code found in the system.")
        elif context.allowed is not None and not context.allowed.intersection(context.villages[key]):
            note = (f"Location with name '{name}' and code '{code}' is outside the current user's "
                    f"location permissions.")
        else:
            note = None
            location_id = context.villages[key][0]
        if note:
            errors.append({"field_name": "location_name", "note": note})
    return errors, location_id


def stage_chunk(upload_id, user_id, records, first_row):
    """Stage 1 for one chunk: validate its rows and insert them with the result."""
    context = _context(upload_id, user_id)
    rows = []
    for offset, record in enumerate(records):
        errors, location_id = _validate_record(record, context)
        rows.append(IndividualDataSource(
            id=uuid.uuid4(),
            upload_id=upload_id,
            json_ext=record,
            validations={
                "validation_errors": errors,
                "row": first_row + offset,
                "location_id": location_id,
            },
            user_created_id=user_id,
            user_updated_id=user_id,
        ))
    IndividualDataSource.objects.bulk_create(rows, batch_size=1000)
    return len(rows)


# --- executors ----------------------------------------------------------------

def _process_pool():
    # Forked workers must not share the parent's database connection.
    connections.close_all()
    return ProcessPoolExecutor(max_workers=_workers(), mp_context=multiprocessing.get_context("fork"))


# --- stage 1 driver ----------------------------------------------------------

def run_validation(upload_id, user_id, in_worker=False):
    """Read the file in chunks and stage them; then deduplicate and open the review.

    With the celery executor and ``individual_import_pipeline_dispatch`` set to
    "worker", the request only queues the dispatch: reading the file and
    queueing its chunks happen in a worker too, so the request returns at once.
    """
    upload = IndividualDataSourceUpload.objects.get(id=upload_id)
    state = (upload.json_ext or {}).get("pipeline", {})
    _set_status(upload_id, IndividualDataSourceUpload.Status.IN_PROGRESS)
    try:
        if _executor() == "celery" and not in_worker and _dispatch_in_worker():
            from individual.tasks import dispatch_task

            _queue(dispatch_task, str(upload_id), str(user_id))
            return
        chunks = _iter_chunks(state["file"], state["content_type"], _chunk_size())
        if _executor() == "celery":
            _dispatch_celery(upload_id, user_id, chunks)
            return
        rows, count = _stage_all(upload_id, user_id, chunks)
        _update_state(upload_id, rows=rows, chunks_total=count, chunks_done=count, reduced=True)
        finish_validation(upload_id, user_id)
    except Exception as exc:
        _fail(upload_id, exc)
        if in_worker:
            raise
        # The workflow handler keeps the message of this exception only; any
        # other is saved as "Error while executing workflow" over the reason.
        raise PythonWorkflowHandlerException(failure_reason(exc)) from exc


def _stage_all(upload_id, user_id, chunks):
    """Stage every chunk as it is read, never holding more than a few in memory."""
    pool = _process_pool() if _executor() == "process" else None
    in_flight = deque()
    first_row = 0
    count = 0
    try:
        for index, chunk in enumerate(chunks):
            if index == 0:
                check_headers(chunk.columns)
            arguments = (upload_id, user_id, _records(chunk), first_row)
            first_row += len(chunk)
            count += 1
            if pool is None:
                stage_chunk(*arguments)
                continue
            in_flight.append(pool.submit(stage_chunk, *arguments))
            while len(in_flight) >= 2 * _workers():
                in_flight.popleft().result()
        while in_flight:
            in_flight.popleft().result()
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
    # A header-only file still yields one (empty) chunk: count the rows.
    if not first_row:
        raise ValueError("Import file is empty")
    return first_row, count


def _dispatch_celery(upload_id, user_id, chunks):
    from individual.tasks import stage_chunk_task

    first_row = 0
    count = 0
    for index, chunk in enumerate(chunks):
        if index == 0:
            check_headers(chunk.columns)
        _queue(stage_chunk_task, str(upload_id), str(user_id), _records(chunk), first_row)
        first_row += len(chunk)
        count += 1
    if not first_row:
        raise ValueError("Import file is empty")
    _update_state(upload_id, rows=first_row, chunks_total=count)
    chunk_done(upload_id, user_id, increment=0)


def _advance(upload_id, done_key, total_key, flag_key, increment=1):
    """Count a finished chunk; True for exactly one caller: the one completing the set."""
    with transaction.atomic():
        upload = IndividualDataSourceUpload.objects.select_for_update().get(id=upload_id)
        state = (upload.json_ext or {}).get("pipeline", {})
        done = state.get(done_key, 0) + increment
        total = state.get(total_key)
        ready = total is not None and done >= total and not state.get(flag_key)
        _update_state(upload_id, **{done_key: done, flag_key: state.get(flag_key) or ready})
    return ready


def chunk_done(upload_id, user_id, increment=1):
    """Count a finished validation chunk; the last one triggers the reduce, once."""
    if _advance(upload_id, "chunks_done", "chunks_total", "reduced", increment):
        from individual.tasks import finish_validation_task

        _queue(finish_validation_task, str(upload_id), str(user_id))


# --- stage 2: deduplicate -----------------------------------------------------

def _unique_fields():
    return [field for field, props in _schema_properties().items() if "uniqueness" in props]


def _uploads_to_import():
    """The uploads whose valid rows can still be imported: they run, wait for a decision, or have an open approval
    task, as an upload that is FAIL because the task queue did not take its import."""
    from tasks_management.models import Task

    open_tasks = Task.objects.filter(
        business_event=IndividualConfig.validation_import_valid_items, is_deleted=False,
        status__in=(Task.Status.RECEIVED, Task.Status.ACCEPTED)).values_list("entity_id", flat=True)
    return IndividualDataSourceUpload.objects.filter(
        Q(status__in=PENDING_STATUSES) | Q(individualdatauploadrecords__id__in=list(open_tasks))).values("id")


def find_duplicates(upload_id, policy=None):
    """Rows of the upload duplicating another row, keyed by row id, with their notes."""
    policy = policy or IndividualConfig.individual_import_duplicate_policy or "flag_all"
    duplicates = {}

    def flag(row_id, field, note):
        duplicates.setdefault(row_id, []).append({"field_name": field, "note": note})

    for field in _unique_fields():
        value = KeyTextTransform(field, "json_ext")
        rows = (
            IndividualDataSource.objects.filter(upload_id=upload_id, is_deleted=False)
            .annotate(value=value)
            .exclude(value__isnull=True)
            .exclude(value="")
        )

        # Within the upload: one comparison over all chunks.
        repeated = (
            rows.values("value").annotate(n=Count("id")).filter(n__gt=1).values("value")
        )
        groups = {}
        for row_id, field_value, validations in (
            rows.filter(value__in=repeated).values_list("id", "value", "validations")
        ):
            groups.setdefault(field_value, []).append(((validations or {}).get("row", 0), row_id))
        for field_value, members in groups.items():
            members.sort()
            flagged = members[1:] if policy == "keep_first" else members
            for __, row_id in flagged:
                flag(row_id, field, f"'{field}' Field value '{field_value}' is duplicated in this upload")

        # Against the individuals already registered.
        existing = (
            Individual.objects.filter(is_deleted=False)
            .annotate(existing_value=KeyTextTransform(field, "json_ext"))
            .filter(existing_value=OuterRef("value"))
        )
        for row_id, field_value in rows.filter(Exists(existing)).values_list("id", "value"):
            flag(row_id, field, f"'{field}' Field value '{field_value}' already belongs to an individual")

        # Against the other uploads still waiting to be imported.
        pending = (
            IndividualDataSource.objects.filter(
                is_deleted=False,
                individual__isnull=True,
                validations__validation_errors=[],
                upload__in=_uploads_to_import(),
            )
            .exclude(upload_id=upload_id)
            .annotate(pending_value=KeyTextTransform(field, "json_ext"))
            .filter(pending_value=OuterRef("value"))
        )
        for row_id, field_value in rows.filter(Exists(pending)).values_list("id", "value"):
            flag(row_id, field, f"'{field}' Field value '{field_value}' is pending in another upload")
    return duplicates


def _record_duplicates(duplicates):
    ids = list(duplicates)
    for start in range(0, len(ids), 5000):
        batch = list(IndividualDataSource.objects.filter(id__in=ids[start:start + 5000]))
        for row in batch:
            validations = row.validations or {}
            validations["validation_errors"] = validations.get("validation_errors", []) + duplicates[row.id]
            row.validations = validations
        IndividualDataSource.objects.bulk_update(batch, ["validations"], batch_size=1000)


def _refresh_statistics():
    """Let the planner see the rows just staged before comparing them.

    Deduplication runs right after a bulk insert, before autovacuum has
    analyzed it: the planner still believes the staging table holds what it
    held before (often nothing) and picks nested loops over the actual rows.
    Measured: 24 s for 10,000 rows instead of 0.01 s.
    """
    if connections["default"].vendor != "postgresql":
        return
    with connections["default"].cursor() as cursor:
        cursor.execute(f'ANALYZE "{IndividualDataSource._meta.db_table}"')


def finish_validation(upload_id, user_id):
    """Stage 2 and 3: deduplicate over the whole upload, then open the review."""
    from individual.services import IndividualImportService

    _forget_context(upload_id)
    try:
        _refresh_statistics()
        duplicates = find_duplicates(upload_id)
        _record_duplicates(duplicates)
        _update_state(upload_id, duplicates=len(duplicates))
        user = User.objects.get(id=user_id)
        IndividualImportService(user).create_task_with_importing_valid_items(upload_id)
    except Exception as exc:
        _fail(upload_id, exc)
        raise


# --- stage 4: import the approved rows ---------------------------------------

def import_chunk(user_id, row_ids):
    """Create the individuals of one chunk of valid rows, linked by row id; the registered upload columns stay
    on the row. A row rejected or imported since ``row_ids`` was read is left out."""
    from individual.upload_columns import person_json_ext

    schema_properties = _schema_properties()
    with transaction.atomic():
        rows = list(
            IndividualDataSource.objects.select_for_update()
            .filter(id__in=row_ids, individual__isnull=True, is_deleted=False)
        )
        individuals = []
        for row in rows:
            data = row.json_ext or {}
            individual = Individual(
                id=uuid.uuid4(),
                first_name=data.get("first_name"),
                last_name=data.get("last_name"),
                dob=datetime.datetime.strptime(str(data.get("dob")), "%Y-%m-%d").date(),
                location_id=(row.validations or {}).get("location_id"),
                json_ext=person_json_ext(data, schema_properties),
                user_created_id=user_id,
                user_updated_id=user_id,
            )
            individuals.append(individual)
            row.individual_id = individual.id
        Individual.objects.bulk_create(individuals, batch_size=1000)
        IndividualDataSource.objects.bulk_update(rows, ["individual"], batch_size=1000)
    return len(individuals)


def _rows_to_import(upload_id, accepted=None):
    """The valid rows of the upload without an individual (only the ``accepted`` ones when given), rejected ones
    left out."""
    rows = IndividualDataSource.objects.filter(
        upload_id=upload_id,
        individual__isnull=True,
        is_deleted=False,
        validations__validation_errors=[],
    )
    if isinstance(accepted, list):
        rows = rows.filter(id__in=accepted)
    return rows


def run_import(upload_id, user_id, accepted=None):
    """Import the valid rows of the upload (only ``accepted`` ones when given), here, in the caller's transaction.

    Inline even with the process executor: a pool would close the connection the transaction still needs.
    """
    ids = list(_rows_to_import(upload_id, accepted).values_list("id", flat=True))
    size = _chunk_size()
    imported = sum(import_chunk(str(user_id), ids[start:start + size]) for start in range(0, len(ids), size))
    _finish_import(upload_id)
    return imported


def queue_import(upload_id, user_id, accepted=None):
    """Queue the import of the rows an approval accepts; False when none is left to import.

    One task imports them all (``run_queued_import``). It is sent once the current transaction commits, so
    that it sees the approval. When the queue does not take it, ``_import_not_queued`` gives the approval back.
    """
    from individual.tasks import import_rows_task

    if not _rows_to_import(upload_id, accepted).exists():
        return False
    _set_status(upload_id, IndividualDataSourceUpload.Status.IN_PROGRESS, {})
    _count(upload_id, "import_total")

    def send():
        try:
            _queue(import_rows_task, str(upload_id), str(user_id), accepted)
        except NotQueued as exc:
            _import_not_queued(upload_id, user_id, accepted, exc)

    transaction.on_commit(send)
    return True


def run_queued_import(upload_id, user_id, accepted=None):
    """What an approval queued, in a worker: the individuals of the rows it accepts and their groups, in one
    transaction. Run again, it finds the rows imported and the upload's status set, and changes nothing."""
    from individual.models import IndividualDataUploadRecords
    from individual.signals.on_validation_import_valid_items import IndividualItemsImportTaskCompletionEvent

    in_progress = IndividualDataSourceUpload.objects.filter(
        id=upload_id, status=IndividualDataSourceUpload.Status.IN_PROGRESS)
    if not _rows_to_import(upload_id, accepted).exists() and not in_progress.exists():
        return
    user = User.objects.get(id=user_id)
    record = IndividualDataUploadRecords.objects.get(data_upload_id=upload_id, is_deleted=False)
    event = IndividualItemsImportTaskCompletionEvent(
        valid_items_workflow(record), record, upload_id, user, accepted)
    try:
        event.write_whole(lambda: run_import(upload_id, user_id, accepted))
    except Exception as exc:
        _import_failed(upload_id, user, accepted, exc)
        raise
    synchronize_reporting_on_commit(upload_id, user_id)


@transaction.atomic
def _import_failed(upload_id, user, accepted, exc):
    """Ends a queued import that was refused or stopped, and wrote nothing: the upload is FAIL and its task FAILED,
    with the same reason. A vote that fails once the whole task is approved ends neither: the import of that
    approval takes its rows too."""
    from individual.signals.on_validation_import_valid_items import fail_task, individuals_task
    from tasks_management.models import Task

    task = individuals_task(upload_id)
    _count(upload_id, "import_done")
    if accepted is not None and task is not None and not task.flow_id and task.status == Task.Status.COMPLETED:
        logger.warning("Import of a vote on upload %s failed; its approval imports the rows", upload_id, exc_info=exc)
        return
    _fail(upload_id, exc)
    if task is not None:
        fail_task(task.id, user, failure_reason(exc))


@transaction.atomic
def _import_not_queued(upload_id, user_id, accepted, exc):
    """The upload is FAIL, and its task open again without the votes that asked for this import, so that the same
    approval can be given again. The import is counted no more."""
    from individual.signals.on_validation_import_valid_items import individuals_task, reopen_task
    from tasks_management.models import Task

    task = individuals_task(upload_id)
    _count(upload_id, "import_total", -1)
    if task is not None:
        reopen_task(task, User.objects.get(id=user_id), accepted)
    task_open = task is not None and task.status == Task.Status.ACCEPTED
    _fail(upload_id, exc, NOT_QUEUED_TASK_OPEN if task_open else None)


def _synchronize_reporting(upload_id, user_id):
    from individual.services import IndividualImportService

    try:
        IndividualImportService(User.objects.get(id=user_id)).synchronize_data_for_reporting(upload_id)
    except Exception as exc:
        # Reporting is a copy; an unreachable index must not fail an import that succeeded.
        logger.warning("Reporting synchronisation failed for upload %s", upload_id, exc_info=exc)


def synchronize_reporting_on_commit(upload_id, user_id):
    """Copies the upload's individuals to the reporting index once they are committed."""
    transaction.on_commit(lambda: _synchronize_reporting(upload_id, user_id))


def _finish_import(upload_id):
    """Set the status the rows give the upload after an import.

    While a valid row has no individual, an upload that failed stays FAIL; another is IN_PROGRESS when a further
    import is queued, else WAITING_FOR_VERIFICATION. Then SUCCESS, or PARTIAL_SUCCESS with invalid rows.
    """
    state = _count(upload_id, "import_done")
    rows = IndividualDataSource.objects.filter(upload_id=upload_id, is_deleted=False).aggregate(
        total=Count("id"), valid=Count("id", filter=Q(validations__validation_errors=[])))
    if _rows_to_import(upload_id).exists():
        if IndividualDataSourceUpload.objects.get(id=upload_id).status == IndividualDataSourceUpload.Status.FAIL:
            return
        queued = state["import_done"] < state.get("import_total", 0)
        _set_status(upload_id, IndividualDataSourceUpload.Status.IN_PROGRESS if queued
                    else IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION)
    elif rows["valid"] == rows["total"]:
        _set_status(upload_id, IndividualDataSourceUpload.Status.SUCCESS, {})
    else:
        _set_status(upload_id, IndividualDataSourceUpload.Status.PARTIAL_SUCCESS, {
            "error": "Partial success due to some invalid entries",
            "timestamp": datetime.datetime.now().isoformat(),
            "upload_id": str(upload_id),
            "total_valid_entries": rows["valid"],
            "total_entries": rows["total"],
        })


# --- what clients see ------------------------------------------------------------

# Bookkeeping the pipeline keeps on the upload that clients have no use for.
_INTERNAL_STATE = ("file", "content_type")


def public_json_ext(upload):
    """The upload's json_ext without the pipeline's internal bookkeeping."""
    json_ext = dict(upload.json_ext or {})
    if isinstance(json_ext.get("pipeline"), dict):
        json_ext["pipeline"] = {
            key: value for key, value in json_ext["pipeline"].items() if key not in _INTERNAL_STATE
        }
    return json_ext


def progress(upload):
    """Where a pipeline upload stands: {"stage", "done", "total", "duplicates"}, or None.

    ``total`` is None until the number of chunks is known (the file is still
    being read); a client then shows an indeterminate bar. An import counts as
    one: its rows appear together, when it commits.
    """
    state = (upload.json_ext or {}).get("pipeline")
    if not isinstance(state, dict):
        return None
    if state.get("import_total") is not None:
        stage, done, total = "import", state.get("import_done", 0), state.get("import_total")
    else:
        stage, done, total = "validation", state.get("chunks_done", 0), state.get("chunks_total")
    return {"stage": stage, "done": done, "total": total, "duplicates": state.get("duplicates")}


# --- workflow entry points ---------------------------------------------------

def process_pipeline_import_individuals_workflow(user_uuid, upload_uuid):
    run_validation(upload_uuid, user_uuid)


def process_pipeline_valid_individuals_workflow(user_uuid, upload_uuid, accepted=None):
    if _executor() == "celery" and queue_import(upload_uuid, user_uuid, accepted):
        # The approval event skips its group step: run_queued_import runs it.
        return {"deferred": True}
    _count(upload_uuid, "import_total")
    imported = run_import(upload_uuid, user_uuid, accepted)
    synchronize_reporting_on_commit(upload_uuid, user_uuid)
    return {"imported": imported}
