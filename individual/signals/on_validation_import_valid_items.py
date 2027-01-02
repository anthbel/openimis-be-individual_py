import logging
import random
import string
from contextlib import contextmanager
from typing import List

from django.contrib.postgres.aggregates import ArrayAgg
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _

from core.models import User
from individual.apps import IndividualConfig
from individual.import_pipeline import (
    GROUP_STEP_ERROR, NOT_SAVED, failure_error, failure_reason, valid_items_workflow,
)
from individual.models import (
    IndividualDataSourceUpload,
    IndividualDataSource,
    IndividualDataUploadRecords, Group, GroupIndividual, Individual, GroupDataSource
)
from individual.services import GroupService
from tasks_management.apps import TasksManagementConfig
from tasks_management.models import Task, TaskDecision
from tasks_management.services import TaskService
from workflow.services import WorkflowService

logger = logging.getLogger(__name__)

VOTE_WHILE_WRITTEN = _("The vote was not recorded: an import of the same file, or another vote on it, is running. "
                       "Give it again once that has ended.")


def _pending_group_sources(upload_id):
    """The upload's ``GroupDataSource`` rows not yet turned into a group, rejected ones left out, oldest first."""
    return GroupDataSource.objects.filter(
        upload_id=upload_id, group=None, is_deleted=False).order_by('date_created')


def _lock_named_groups(data_sources):
    """[(id, code)] of the live groups the rows name, by id or by code, locked in id order until the caller's
    transaction ends."""
    rows = [source.json_ext for source in data_sources]
    groups = Group.objects.select_for_update().filter(
        Q(id__in=[row['id'] for row in rows if row.get('id')]) | Q(code__in=[str(row['code']) for row in rows]),
        is_deleted=False,
    ).order_by('id').values_list('id', 'code')
    return [(str(group_id), code) for group_id, code in groups]


def _rows_by_group(data_sources, groups):
    """[(group id, rows)], the rows of one group together. ``groups`` are the live ones: a row joins the one it has
    the id of, else the first with its code. The id is None for a code that none of them has."""
    ids = {group_id for group_id, _code in groups}
    by_code = {code: group_id for group_id, code in reversed(groups)}
    gathered = {}
    for source in data_sources:
        code = str(source.json_ext['code'])
        group_id = source.json_ext.get('id')
        if group_id not in ids:
            group_id = by_code.get(code)
        gathered.setdefault((group_id, None if group_id else code), []).append(source)
    return [(group_id, sources) for (group_id, _code), sources in gathered.items()]


def _group_data(group_id, sources):
    """The data that creates or updates the group of the rows ``sources``: the persons they list, each once, and the
    members the group has now. ``GroupService.update`` removes a member it is not given, and adds nobody twice."""
    persons = {}
    for source in sources:
        for data in source.json_ext['individuals_data']:
            persons.setdefault(str(data['individual_id']), data)
    obj_data = {**sources[0].json_ext, 'id': group_id}
    if any(source.json_ext.get('id') not in (None, group_id) for source in sources):
        # A row also lists the members of the group it has the id of. That one is deleted: its members stay out.
        uploaded = IndividualDataSource.objects.filter(
            upload_id=sources[0].upload_id, individual_id__in=persons).values_list('individual_id', flat=True)
        persons = {str(individual_id): persons[str(individual_id)] for individual_id in uploaded}
    if group_id:
        for individual_id in GroupIndividual.objects.filter(
                group_id=group_id, is_deleted=False).values_list('individual_id', flat=True):
            persons.setdefault(str(individual_id), {'individual_id': str(individual_id)})
    else:
        del obj_data['id']
    return {**obj_data, 'individuals_data': list(persons.values())}


class GroupStepRefused(ValidationError):
    """A receiver of ``group_service.precheck_upload`` refused the upload, or could not answer."""


def _mark_refused(upload_id, reason, user):
    upload = IndividualDataSourceUpload.objects.get(id=upload_id)
    upload.status = IndividualDataSourceUpload.Status.FAIL
    upload.error = {GROUP_STEP_ERROR: reason}
    upload.save(user=user)


def refuse_vote_while_written(**kwargs):
    """Before task_service.resolve_task: refuses a vote on the rows of an upload while an import or another vote
    holds the upload's record, instead of waiting for it. Nothing of the vote is recorded: it can be given again.
    The record is then locked until the vote's transaction ends."""
    args, named = kwargs['data']
    obj_data = args[0] if args else named['obj_data']
    task = Task.objects.filter(
        id=obj_data.get('id'), status__in=(Task.Status.RECEIVED, Task.Status.ACCEPTED), business_event__in=(
            IndividualConfig.validation_import_valid_items, IndividualConfig.validation_upload_valid_items,
            IndividualConfig.validation_import_group_valid_items)).first()
    record = IndividualDataUploadRecords.objects.filter(id=task.entity_id) if task else None
    if record and not list(record.select_for_update(skip_locked=True).values_list("id")):
        raise ValidationError(VOTE_WHILE_WRITTEN)


def _lock_record(upload_id):
    """Locks the upload's record until the caller's transaction ends, so that what its votes, imports and group task
    write is written one after the other. The upload row stays free for a workflow that runs in another process."""
    list(IndividualDataUploadRecords.objects.select_for_update().filter(data_upload_id=upload_id).values_list("id"))


@contextmanager
def written_whole(upload_id, user):
    """Writes what an upload writes in one transaction: refused or stopped, it writes none of it. The reason of a
    refusal is kept on the upload, and the locks the receivers take last until the end of the block. The upload's
    record is locked first: two of its imports, or an import and its group task, run one after the other."""
    try:
        with transaction.atomic():
            _lock_record(upload_id)
            yield
    except GroupStepRefused as refusal:
        _mark_refused(upload_id, failure_reason(refusal), user)
        raise


def _precheck_group_step(service, upload_id, data_sources):
    """Sends ``group_service.precheck_upload``; a refusal marks the upload FAIL and raises GroupStepRefused.

    An upload whose group step was refused once stays refused: the stored reason is raised again
    without sending the signal. The receivers run in a savepoint, so the upload can still be marked
    after a database error.
    """
    upload = IndividualDataSourceUpload.objects.get(id=upload_id)
    refusal = upload.error.get(GROUP_STEP_ERROR) if isinstance(upload.error, dict) else None
    if upload.status == IndividualDataSourceUpload.Status.FAIL and refusal:
        raise GroupStepRefused(refusal)
    try:
        with transaction.atomic():
            service.precheck_upload(data_sources)
    except Exception as exc:
        reason = failure_reason(exc)
        logger.warning("Group step of upload %s refused: %s", upload_id, exc)
        _mark_refused(upload_id, reason, service.user)
        raise GroupStepRefused(reason) from exc


def _report_failed_row(source, result, user):
    """Records a failed group create or update on its ``GroupDataSource``, which stays without a group."""
    reason = result.get('detail') or result.get('message')
    logger.warning("Group step row %s failed: %s", source.id, reason)
    source.validations = {**(source.validations or {}), GROUP_STEP_ERROR: reason}
    source.save(username=user.username)


class ItemsUploadTaskCompletionEvent:
    # True when the workflow only queued its work (the Python pipeline's celery
    # import): what follows the import then runs when the last chunk finishes.
    workflow_deferred = False

    def run_workflow(self):
        """Runs the upload's workflow; raises when it answers a failure."""
        group, name = self.workflow_name.split('.')
        workflow = self._get_workflow(group, name)
        result = workflow.run({
            'user_uuid': str(self.user.id),
            'upload_uuid': str(self.upload_id),
            'accepted': self.accepted
        })
        data = result.get('data') if result.get('success') else None
        self.workflow_deferred = isinstance(data, dict) and bool(data.get('deferred'))
        if not result.get('success'):
            raise ValidationError(str(result.get('message')))

    def _get_workflow(self, group, name):
        result_workflow = WorkflowService.get_workflows(name, group)
        if not result_workflow.get('success'):
            raise ValueError('{}: {}'.format(result_workflow.get("message"), result_workflow.get("details")))
        workflows = result_workflow.get('data', {}).get('workflows')
        if not workflows:
            raise ValueError('Workflow not found: group={} name={}'.format(group, name))
        if len(workflows) > 1:
            raise ValueError('Multiple workflows found: group={} name={}'.format(group, name))
        workflow = workflows[0]
        return workflow

    def __init__(self, workflow: str, upload_record, upload_id: str, user: User, accepted: List[str] = None):
        """
        Workflow name should be in workflow_group.workflow_name notation.
        Upload ID is IndividualDataSource upload id.
        User is actor performing action.
        """
        self.workflow_name = workflow
        self.upload_record = upload_record
        self.upload_id = upload_id
        self.user = user
        self.accepted = accepted


class BaseGroupColumnAggregationClass(ItemsUploadTaskCompletionEvent):
    group_code_str = 'group_code'
    recipient_info_str = 'recipient_info'
    individual_role_str = 'individual_role'
    individuals = None
    group_aggregation_column = None
    grouped_individuals = None

    def run_workflow(self):
        self.write_whole(super().run_workflow)

    def write_whole(self, write_individuals):
        """Sends ``group_service.precheck_upload``, writes the individuals, then groups them, as a whole.

        The receivers are asked about the groups and the individuals the staged rows name before any individual is
        written. They are asked about a deferred workflow here, and again by the task that writes it.
        """
        with written_whole(self.upload_id, self.user):
            self._precheck_staged_rows()
            write_individuals()
            if not self.workflow_deferred:
                self.run_group_step()

    def _precheck_staged_rows(self):
        if not self.upload_record:
            return
        self._read_group_aggregation_column()
        data_sources = [*_pending_group_sources(self.upload_id), *self._planned_group_sources()]
        if data_sources:
            _precheck_group_step(GroupService(self.user), self.upload_id, data_sources)

    def _staged_rows(self):
        """The rows the workflow writes: valid, not rejected, not written yet, and accepted when the approval names
        its rows."""
        rows = IndividualDataSource.objects.filter(
            upload_id=self.upload_id, individual__isnull=True, is_deleted=False, validations__validation_errors=[])
        return rows if self.accepted is None else rows.filter(id__in=self.accepted)

    def _updated_individuals(self, rows):
        """{row id: individual id} of the rows that update a stored individual."""
        return {}

    def _planned_group_sources(self):
        """Unsaved ``GroupDataSource`` rows: those the group step makes of the staged rows, one per group code, with
        the members of the group and the individuals the rows update, then one without a code, with the individuals
        that rows without a code update. An individual that a row updates has ``updated`` set."""
        rows = list(self._staged_rows().values(
            'id', code=F(f'json_ext__{self.group_aggregation_column}'), named_id=F('json_ext__ID'),
            role=F(f'json_ext__{self.individual_role_str}'),
            recipient_info=F(f'json_ext__{self.recipient_info_str}')))
        updated = self._updated_individuals(rows)
        uploaded, ungrouped = {}, {}
        for row in rows:
            members = ungrouped if row['code'] in (None, '') else uploaded.setdefault(row['code'], {})
            if row['id'] in updated:
                individual_id = updated[row['id']]
                members[individual_id] = {
                    **self._individual_data(individual_id, row['role'], row['recipient_info']), 'updated': True}
        groups = {}
        for group_id, code in Group.objects.filter(
                code__in=[str(code) for code in uploaded]).order_by('is_deleted', 'pk').values_list('id', 'code'):
            groups.setdefault(code, group_id)
        assigned = {}
        for group_id, individual_id in GroupIndividual.objects.filter(
                group_id__in=groups.values(), individual__is_deleted=False).values_list('group_id', 'individual_id'):
            individual_id = str(individual_id)
            assigned.setdefault(group_id, {})[individual_id] = self._individual_data(individual_id)
        sources = []
        for code, members in uploaded.items():
            group_id = groups.get(str(code))
            json_ext = {'individuals_data': list({**assigned.get(group_id, {}), **members}.values()), 'code': code}
            if group_id:
                json_ext['id'] = str(group_id)
            sources.append(GroupDataSource(upload_id=self.upload_id, json_ext=json_ext))
        if ungrouped:
            sources.append(GroupDataSource(
                upload_id=self.upload_id, json_ext={'individuals_data': list(ungrouped.values()), 'code': None}))
        return sources

    def _read_group_aggregation_column(self):
        self.set_group_aggregation_column(
            self._get_json_ext(self.upload_record).get('group_aggregation_column', self.group_code_str))

    def run_group_step(self):
        """Group the imported individuals; runs once the individuals exist."""
        if not self.upload_record:
            return

        self._read_group_aggregation_column()
        self.individuals = self._query_individuals()
        self.grouped_individuals = self._get_grouped_individuals()

    def _create_task(self):
        json_ext = {
            'source_name': self.upload_record.data_upload.source_name,
            'workflow': self.upload_record.workflow,
            'data_upload_id': str(self.upload_record.data_upload.id),
            'group_aggregation_column':
                self.upload_record.json_ext.get('group_aggregation_column')
                if isinstance(self.upload_record.json_ext, dict)
                else None,
        }
        TaskService(self.user).create({
            'source': 'import_group_valid_items',
            'entity': self.upload_record,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': IndividualConfig.validation_import_group_valid_items,
            'json_ext': json_ext
        })

        data_upload = self.upload_record.data_upload
        data_upload.status = IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION
        data_upload.save(user=self.user)

    @staticmethod
    def group_data_sources_into_entities(upload_id, user, accepted: List[str] = None, precheck_pending=False):
        """Creates or updates the group of each pending ``GroupDataSource`` of the upload, in one call for all the
        rows of a group: it adds the persons they list and removes no member. The groups are locked first.

        ``group_service.precheck_upload`` is sent first with every row to process, or with every
        pending row of the upload when ``precheck_pending`` is set (a partial approval, whose later
        votes process the others); a refusal marks the upload FAIL and propagates before any row
        is processed.
        """
        pending = _pending_group_sources(upload_id)
        data_sources = pending

        # `is not None`, not truthiness: an approval flow that rejected every
        # row passes an empty list, which means "process nothing". Treating
        # [] as "no filter" would import the whole upload - the exact inverse
        # of the guarantee. None still means "no flow, process everything".
        if accepted is not None:
            data_sources = data_sources.filter(id__in=accepted)

        service = GroupService(user)
        prechecked = pending if precheck_pending else data_sources
        groups = _lock_named_groups(prechecked)
        _precheck_group_step(service, upload_id, prechecked)
        for group_id, sources in _rows_by_group(data_sources, groups):
            obj_data = _group_data(group_id, sources)
            result = service.update(obj_data) if group_id else service.create(obj_data)
            for source in sources:
                if not result.get('success'):
                    _report_failed_row(source, result, user)
                elif result["data"].get('id'):
                    source.group_id = result["data"]['id']
                    source.save(username=user.username)

    def set_group_aggregation_column(self, group_aggregation_column):
        if group_aggregation_column == 'null' or not group_aggregation_column:
            self.group_aggregation_column = self.group_code_str
        else:
            self.group_aggregation_column = group_aggregation_column

    def _with_group_code(self, queryset):
        return (
            queryset
            .exclude(**{f'json_ext__{self.group_aggregation_column}__isnull': True})
            .exclude(**{f'json_ext__{self.group_aggregation_column}': ''})
            .exclude(**{f'json_ext__{self.group_aggregation_column}': None})
        )

    def _get_grouped_individuals(self):
        return (
            self._with_group_code(self.individuals)
            .values(f'json_ext__{self.group_aggregation_column}')
            .annotate(
                record_ids=ArrayAgg('id'),
                value=F(f'json_ext__{self.group_aggregation_column}')
            )
        )

    def _clean_json_ext(self):
        def clean_json_ext(json_ext):
            if json_ext is None:
                return None
            json_ext.pop(self.group_code_str, None)
            json_ext.pop(self.recipient_info_str, None)
            json_ext.pop(self.individual_role_str, None)
            return json_ext

        for individual in self.individuals:
            original_json_ext = self._get_json_ext(individual)
            cleaned_json_ext = clean_json_ext(original_json_ext.copy() if original_json_ext else None)
            if cleaned_json_ext != original_json_ext:
                individual.json_ext = cleaned_json_ext
                individual.save(user=self.user)

    def _query_individuals(self):
        return Individual.objects.filter(
            individualdatasource__upload__id=self.upload_id, is_deleted=False, individualdatasource__is_deleted=False
        )

    @staticmethod
    def _get_json_ext(instance):
        if not hasattr(instance, 'json_ext'):
            return {}
        return instance.json_ext or {}

    def _create_or_update_groups_using_group_code(self):
        for individual_group in self.grouped_individuals:
            ids = individual_group['record_ids']
            ids_str = [str(uuid) for uuid in ids]
            group_code = individual_group['value']
            group = Group.objects.filter(code=group_code).order_by('is_deleted', 'pk').first()

            if group:
                assigned_individual_ids = list(Individual.objects.filter(
                    groupindividuals__group=group, is_deleted=False
                ).values_list('id', flat=True))
                assigned_individual_ids_str = [str(uuid) for uuid in assigned_individual_ids]
                updated_ids = list(set(ids_str + assigned_individual_ids_str))
                update_individuals_data = self._build_individual_data(updated_ids)
                obj_data = {"id": str(group.id), "individuals_data": update_individuals_data, "code": group_code}
            else:
                individuals_data = self._build_individual_data(ids_str)
                obj_data = {"individuals_data": individuals_data, "code": group_code}

            self._create_group_data_source(obj_data)

    def _build_individual_data(self, ids):
        def build_single_individual_data(individual_id):
            individual = Individual.objects.get(id=individual_id)
            individual_json_ext = self._get_json_ext(individual)
            return self._individual_data(
                individual_id,
                individual_json_ext.get(self.individual_role_str),
                individual_json_ext.get(self.recipient_info_str),
            )

        return [build_single_individual_data(individual_id) for individual_id in ids]

    def _individual_data(self, individual_id, role=None, recipient_info=None):
        return {
            'individual_id': individual_id,
            'recipient_type': self._recipient_type_parser(recipient_info),
            'role': self._individual_role_parser(role),
        }

    @staticmethod
    def _recipient_type_parser(recipient_type):
        if recipient_type in [1, '1', 1.0]:
            return GroupIndividual.RecipientType.PRIMARY
        if recipient_type in [2, '2', 2.0]:
            return GroupIndividual.RecipientType.SECONDARY
        return None

    @staticmethod
    def _individual_role_parser(individual_role):
        # A member already in the group had `individual_role` removed from its json_ext by
        # _clean_json_ext() when its own upload finished, so it arrives here as None.
        # GroupService.update() only creates rows for individuals not yet assigned and
        # leaves existing GroupIndividual rows untouched, so no role is needed for them.
        if not individual_role:
            return None
        return getattr(GroupIndividual.Role, individual_role.upper(), None)

    def _create_group_data_source(self, json_ext_data):
        data_source = GroupDataSource(upload=self.upload_record.data_upload, json_ext=json_ext_data)
        data_source.save(user=self.user)

    def _create_groups(self):
        for individual_group in self.grouped_individuals:
            ids = individual_group['record_ids']
            ids_str = [str(uuid) for uuid in ids]
            code = self.generate_unique_code()
            individuals_data = self._build_individual_data(ids_str)
            obj_data = {"individuals_data": individuals_data, "code": code}
            self._create_group_data_source(obj_data)

    @staticmethod
    def generate_unique_code():
        """Generate a unique 8-digit code."""
        while True:
            code = ''.join(random.choices(string.ascii_letters + string.digits, k=8))
            if not Group.objects.filter(code=code).exists():
                return code

    def _create_task_or_data_source_into_entity(self):
        if IndividualConfig.enable_maker_checker_for_group_upload:
            upload_id = self.upload_record.data_upload.id
            _precheck_group_step(GroupService(self.user), upload_id, _pending_group_sources(upload_id))
            self._create_task()
        else:
            self.group_data_sources_into_entities(self.upload_record.data_upload.id, self.user)


class IndividualItemsImportTaskCompletionEvent(BaseGroupColumnAggregationClass):

    def _planned_group_sources(self):
        """None when another column groups the rows: their groups are all new, under generated codes."""
        return super()._planned_group_sources() if self.group_aggregation_column == self.group_code_str else []

    def run_group_step(self):
        super().run_group_step()

        if self.grouped_individuals is None or not self.grouped_individuals.exists():
            return

        if self.group_aggregation_column == self.group_code_str:
            self._create_or_update_groups_using_group_code()
        else:
            self._create_groups()

        self._create_task_or_data_source_into_entity()
        self._clean_json_ext()


class IndividualItemsUploadTaskCompletionEvent(BaseGroupColumnAggregationClass):

    def _updated_individuals(self, rows):
        to_id = Individual._meta.pk.to_python
        named = {row['id']: to_id(row['named_id']) for row in rows if row['named_id']}
        stored = set(Individual.objects.filter(
            id__in=named.values(), is_deleted=False).values_list('id', flat=True))
        return {row_id: str(individual_id) for row_id, individual_id in named.items() if individual_id in stored}

    def run_group_step(self):
        super().run_group_step()

        if self.grouped_individuals is None or not self.grouped_individuals.exists():
            return

        self._create_or_update_groups_using_group_code()
        self._create_task_or_data_source_into_entity()
        self._clean_json_ext()


def individuals_task(upload_id):
    """The task that approves the individuals an upload creates, locked; None when they need no approval."""
    record = IndividualDataUploadRecords.objects.get(data_upload_id=upload_id, is_deleted=False)
    return Task.objects.select_for_update(of=('self',)).filter(
        business_event=IndividualConfig.validation_import_valid_items, entity_id=str(record.id), is_deleted=False,
    ).first()


def _votes(decisions):
    """{(user id, row id)} of the decisions; the row id of a decision on the whole task is None."""
    return {(str(user_id), record_id) for user_id, record_id in decisions.values_list('user_id', 'record_id')}


def reopen_task(task, user, accepted):
    """Gives back the votes that asked for an import, so that the same rows can be decided again: those of the last
    step of a flow, every approval of the whole task when ``accepted`` is None, else the vote of ``user`` on the rows
    ``accepted``. A task they completed is open again. They leave the task's decisions too, where a decision hides
    the next one of its reviewer. A rejected row stays deleted."""
    votes = task.business_status or {}
    decisions = TaskDecision.objects.filter(task=task, is_deleted=False)
    approvals = decisions.filter(decision=TaskDecision.Decision.APPROVED)
    if task.flow_id:
        decided = decisions.filter(flow_step=task.current_step)
        given_back = _votes(decided) - _votes(approvals.exclude(flow_step=task.current_step))
    elif accepted is None:
        decided = approvals.filter(record_id__isnull=True)
        given_back = {(user_id, None) for user_id in votes}
    else:
        decided = approvals.filter(user=user, record_id__in=accepted)
        given_back = {(str(user.id), row_id) for row_id in accepted}
    if task.status == Task.Status.COMPLETED and (task.flow_id or accepted is None):
        task.status = Task.Status.ACCEPTED
    kept = {}
    for user_id, vote in votes.items():
        if isinstance(vote, dict):
            kept[user_id] = {**vote, 'ACCEPT': [
                row_id for row_id in vote.get('ACCEPT', []) if (user_id, row_id) not in given_back]}
        elif (user_id, None) not in given_back:
            kept[user_id] = vote
    task.business_status = kept
    task.save(user=user)
    TaskDecision.bulk_save([{'id': decision_id, 'is_deleted': True}
                            for decision_id in decided.values_list('id', flat=True)], user, include_deleted=True)


def fail_task(task_id, user, reason):
    """Sets the task FAILED, with ``reason`` under ``completion_error`` of its json_ext."""
    task = Task.objects.get(id=task_id)
    task.status = Task.Status.FAILED
    task.json_ext = {**(task.json_ext or {}), 'completion_error': reason}
    task.save(user=user)


def _fail_upload_and_task(upload_record, task_id, user, exc):
    """Marks the upload FAIL and its task FAILED, with the same reason."""
    reason = failure_reason(exc)
    data_upload = upload_record.data_upload
    data_upload.status = IndividualDataSourceUpload.Status.FAIL
    data_upload.error = failure_error(data_upload.id, {"Task Resolve": reason})
    # Todo: this should be changed to system user
    data_upload.save(username=data_upload.user_updated.username)
    fail_task(task_id, user, reason)


def _upload_outcome(upload_record):
    """The stored ``(status, error)`` of the upload."""
    return IndividualDataSourceUpload.objects.values_list('status', 'error').get(id=upload_record.data_upload_id)


def _fail_task_of_refused_rows(upload_record, task_id, user, before):
    """A workflow that refuses rows writes none and does not raise: it marks the upload FAIL, with the rows under
    ``errors``. Its task is then FAILED too. ``before`` is the upload's outcome ahead of the run: an upload that
    another task failed keeps it, and the task of this run stays as it is."""
    status, error = outcome = _upload_outcome(upload_record)
    if status == IndividualDataSourceUpload.Status.FAIL and outcome != before:
        refused = (error or {}).get('errors') or {}
        fail_task(task_id, user, str(refused.get('error') or NOT_SAVED))


def on_task_complete_action(business_event, **kwargs):
    from individual.apps import IndividualConfig

    result = kwargs.get('result')
    if not result or not result.get('success'):
        return

    data = result.get('data')
    task = data.get('task') if data else None
    # Further conditions for early return
    if not task or task.get('business_event') != business_event:
        return

    task_status = task.get('status')
    if task_status == Task.Status.FAILED and business_event == IndividualConfig.validation_import_group_valid_items:
        _delete_rows_of_rejected_task(task['id'])
    if task_status != Task.Status.COMPLETED:
        return

    # Main logic remains unchanged, assuming necessary variables are correctly set
    upload_record = None
    try:
        completion_user = User.objects.get(id=data['user']['id'])
        upload_record = IndividualDataUploadRecords.objects.get(id=task['entity_id'])
        before = _upload_outcome(upload_record)

        # A task that followed an approval flow accumulated its per-record
        # verdicts across every step. accepted=None below means "no filter,
        # process the whole upload" (both the SQL workflows and
        # group_data_sources_into_entities already support this) - a flow
        # task instead passes the surviving ids explicitly, which every one
        # of those paths already knows how to honour. This is the same
        # existing mechanism a manual re-run with a hand-picked id list would
        # use, not a new filter bolted on afterwards.
        accepted_ids = None
        task_obj = Task.objects.filter(id=task['id']).first()
        if task_obj and task_obj.flow_id:
            from tasks_management.signals import flow_rejected_record_ids
            rejected = flow_rejected_record_ids(task_obj)
            upload_id = upload_record.data_upload.id
            if business_event == IndividualConfig.validation_import_group_valid_items:
                universe = set(str(i) for i in GroupDataSource.objects.filter(
                    upload_id=upload_id, is_deleted=False).values_list('id', flat=True))
            else:
                universe = set(str(i) for i in IndividualDataSource.objects.filter(
                    upload_id=upload_id, is_deleted=False).values_list('id', flat=True))
            accepted_ids = list(universe - rejected)
            _delete_rejected(universe & rejected, upload_id, task_obj.source)
            logger.info(
                "individual.flow: task %s completion restricted to %s surviving "
                "record(s) of %s (%s rejected during the approval flow)",
                task_obj.id, len(accepted_ids), len(universe), len(rejected),
            )

        if business_event == IndividualConfig.validation_import_valid_items:
            # The pipeline's uploads are imported by the pipeline, the others as configured.
            workflow = valid_items_workflow(upload_record)
            IndividualItemsImportTaskCompletionEvent(
                workflow,
                upload_record,
                upload_record.data_upload.id,
                completion_user,
                accepted_ids,
            ).run_workflow()
        elif business_event == IndividualConfig.validation_upload_valid_items:
            workflow = IndividualConfig.validation_upload_valid_items_workflow
            IndividualItemsUploadTaskCompletionEvent(
                workflow,
                upload_record,
                upload_record.data_upload.id,
                completion_user,
                accepted_ids,
            ).run_workflow()
        elif business_event == IndividualConfig.validation_import_group_valid_items:
            with written_whole(upload_record.data_upload.id, completion_user):
                BaseGroupColumnAggregationClass.group_data_sources_into_entities(
                    upload_record.data_upload.id, completion_user, accepted_ids,
                )
        else:
            raise ValueError(f"Business event {business_event} doesn't have assigned workflow.")
        _fail_task_of_refused_rows(upload_record, task['id'], completion_user, before)
    except Exception as exc:
        if upload_record:
            _fail_upload_and_task(upload_record, task['id'], completion_user, exc)
        logger.error(f"Error while executing on_task_complete_action for {business_event}", exc_info=exc)


def on_task_complete_import_validated(**kwargs):
    from individual.apps import IndividualConfig
    on_task_complete_action(IndividualConfig.validation_import_valid_items, **kwargs)
    on_task_complete_action(IndividualConfig.validation_upload_valid_items, **kwargs)
    on_task_complete_action(IndividualConfig.validation_import_group_valid_items, **kwargs)


def _delete_rejected(row_ids, upload_id, task_source):
    """Soft-deletes the rows of the upload a vote rejects, which no later decision writes. A row already written
    stays: its individual or group exists. The upload's record is locked before the rows, as by an import."""
    if not row_ids:
        return
    rows = IndividualDataSource.objects.filter(individual__isnull=True)
    if task_source == 'import_group_valid_items':
        rows = GroupDataSource.objects.filter(group__isnull=True)
    with transaction.atomic():
        _lock_record(upload_id)
        rows.filter(id__in=row_ids, upload_id=upload_id).update(is_deleted=True)


def _delete_rows_of_rejected_task(task_id):
    """Rejects the group rows of a group task rejected as a whole, so that no other task of the upload writes them:
    those staged since the group task before it. Each group step stages its rows, then creates its task."""
    task = Task.objects.get(id=task_id)
    rows = _pending_group_sources(task.entity.data_upload_id).filter(date_created__lte=task.date_created)
    before = Task.objects.filter(
        business_event=task.business_event, entity_id=task.entity_id, date_created__lt=task.date_created,
    ).order_by('-date_created').first()
    if before:
        rows = rows.filter(date_created__gt=before.date_created)
    _delete_rejected(list(rows.values_list('id', flat=True)), task.entity.data_upload_id, task.source)


def _complete_task_for_accepted(_task, accept, user):
    """Writes the rows a vote accepts; refused or stopped, the vote writes none and ends the upload and its task."""
    upload_record = IndividualDataUploadRecords.objects.get(id=_task.entity_id)
    before = _upload_outcome(upload_record)
    try:
        _write_accepted(_task, upload_record, accept, user)
        _fail_task_of_refused_rows(upload_record, _task.id, user, before)
    except Exception as exc:
        _fail_upload_and_task(upload_record, _task.id, user, exc)
        raise


def _write_accepted(_task, upload_record, accept, user):
    from individual.apps import IndividualConfig

    if _task.business_event == IndividualConfig.validation_import_valid_items:
        IndividualItemsImportTaskCompletionEvent(
            valid_items_workflow(upload_record),
            upload_record,
            upload_record.data_upload.id,
            user,
            accept
        ).run_workflow()

    if _task.business_event == IndividualConfig.validation_upload_valid_items:
        IndividualItemsUploadTaskCompletionEvent(
            IndividualConfig.validation_upload_valid_items_workflow,
            upload_record,
            upload_record.data_upload.id,
            user,
            accept
        ).run_workflow()

    if _task.business_event == IndividualConfig.validation_import_group_valid_items:
        with written_whole(upload_record.data_upload.id, user):
            BaseGroupColumnAggregationClass.group_data_sources_into_entities(
                upload_record.data_upload.id, user, accept, precheck_pending=True
            )


def _resolve_task_any(_task: Task, _user):
    # Atomic resolution of individuals
    user_id_str = str(_user.id)
    if isinstance(_task.business_status.get(user_id_str), dict):
        last = _task.history.first().prev_record
        if last and isinstance(last.business_status.get(user_id_str), dict):
            # Only new approvals/rejections, the format is {user_id: {[ACCEPT|REJECT]: [uuid1_, ... uuid_n]}
            accept = list(set(
                _task.business_status[user_id_str].get('ACCEPT', [])
            ) - set(
                last.business_status[user_id_str].get('ACCEPT', [])
            ))
            reject = list(set(
                _task.business_status[user_id_str].get('REJECT', [])
            ) - set(
                last.business_status[user_id_str].get('REJECT', [])
            ))
        else:
            accept = _task.business_status[user_id_str].get('ACCEPT', [])
            reject = _task.business_status[user_id_str].get('REJECT', [])

        _delete_rejected(reject, _task.entity.data_upload_id, _task.source)
        _complete_task_for_accepted(_task, accept, _user)


def _resolve_task_all(_task, _user):
    # TODO for now hardcoded to any, to be updated
    _resolve_task_any(_task, _user)


def _resolve_task_n(_task, _user):
    # TODO for now hardcoded to any, to be updated
    _resolve_task_any(_task, _user)


def on_task_resolve(**kwargs):
    from tasks_management.apps import TasksManagementConfig
    from individual.apps import IndividualConfig
    """
    Partial approval requires custom resolve policy that doesn't rely on default APPROVE value in businessStatus.
    """
    try:
        result = kwargs.get('result', None)
        task_data = result['data']['task']
        if result and result['success'] \
                and task_data['status'] == Task.Status.ACCEPTED \
                and task_data['executor_action_event'] == TasksManagementConfig.default_executor_event \
                and task_data['business_event'] in [
            IndividualConfig.validation_import_valid_items,
            IndividualConfig.validation_upload_valid_items,
            IndividualConfig.validation_import_group_valid_items
        ]:
            data = kwargs.get("result").get("data")
            task = Task.objects.select_related('task_group').prefetch_related('task_group__taskexecutor_set').get(
                id=data["task"]["id"])
            user = User.objects.get(id=data["user"]["id"])

            # Task only relevant for this specific source
            if task.source != 'import_valid_items' and task.source != 'import_group_valid_items':
                return

            # A task following an approval flow is resolved by
            # tasks_management's batch path: each vote is recorded per record
            # against the current step, and the surviving set is applied once
            # at completion. Resolving here as well would run the import on
            # the first vote, bypassing every later step.
            if task.flow_id:
                return

            if not task.task_group:
                logger.error("Resolving task not assigned to TaskGroup: %s", data['task']['id'])
                return ['Task not assigned to TaskGroup']

            resolvers = {
                'ALL': _resolve_task_all,
                'ANY': _resolve_task_any,
                'N': _resolve_task_n,
            }

            if task.task_group.completion_policy not in resolvers:
                logger.error("Resolving task with unknown completion_policy: %s", task.task_group.completion_policy)
                return ['Unknown completion_policy: %s' % task.task_group.completion_policy]

            resolvers[task.task_group.completion_policy](task, user)
    except Exception as e:
        logger.error("Error while executing on_task_resolve", exc_info=e)
        return [str(e)]
