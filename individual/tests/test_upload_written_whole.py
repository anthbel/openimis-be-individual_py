"""An upload asks ``group_service.precheck_upload`` before it writes a person; refused or stopped, it writes nothing."""
import importlib.util
import sys
import types
import uuid
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import DataError, OperationalError
from django.test import SimpleTestCase, TestCase

from core.service_signals import ServiceSignalBindType
from core.signals import REGISTERED_SERVICE_SIGNALS, bind_service_signal
from core.test_helpers import create_test_interactive_user
from individual import import_pipeline
from individual.apps import IndividualConfig
from individual.models import (
    Group, GroupDataSource, GroupIndividual, Individual, IndividualDataSource, IndividualDataSourceUpload,
    IndividualDataUploadRecords,
)
from individual.services import GroupService, IndividualImportService, IndividualTaskCreatorService
from individual.signals import on_validation_import_valid_items as handlers
from individual.signals.on_validation_import_valid_items import BaseGroupColumnAggregationClass
from tasks_management import services as task_services
from tasks_management.models import Task, TaskExecutor, TaskFlow, TaskFlowStep, TaskGroup
from tasks_management.services import TaskService
from workflow.services import WorkflowService

SIGNAL = "group_service.precheck_upload"
REFUSAL = "upload refused: WHOLE-H"
STOPPED = "The same persons or households were being changed at the same time."
NOT_SAVED = "The data could not be saved."
Status = IndividualDataSourceUpload.Status


def deadlock():
    """A deadlock as Django raises it: the driver's error, which holds the SQLSTATE, is its cause."""
    error = OperationalError("deadlock detected\nDETAIL:  Process 71 waits for ShareLock on transaction 9")
    error.__cause__ = type("DeadlockDetected", (Exception,), {"sqlstate": "40P01"})()
    return error


class UploadFixtures:
    @classmethod
    def setUpTestData(cls):
        cls.user = create_test_interactive_user(username="whole_admin")

    def setUp(self):
        self.calls, self.refuse, self.refusal = [], lambda call: False, ValidationError(REFUSAL)
        bind_service_signal(SIGNAL, self.receiver, bind_type=ServiceSignalBindType.BEFORE)
        self.addCleanup(REGISTERED_SERVICE_SIGNALS[SIGNAL].before_service_signal.disconnect, self.receiver)
        self.sync = mock.patch.object(IndividualImportService, "synchronize_data_for_reporting").start()
        self.addCleanup(mock.patch.stopall)
        self.household = Group(code="WHOLE-H", json_ext={})
        self.household.save(user=self.user)
        self.head = self.person("Head")
        GroupIndividual(group=self.household, individual=self.head, role="HEAD").save(user=self.user)
        self.newcomer = self.person("Newcomer")

    def receiver(self, **kwargs):
        args, named = kwargs["data"]
        rows = [source.json_ext for source in (args[0] if args else named["data_sources"])]
        persons = {data["individual_id"] for row in rows for data in row["individuals_data"]}
        self.calls.append({
            "households": {row["code"]: row.get("id") for row in rows},
            "persons": persons,
            "updated": {data["individual_id"] for row in rows for data in row["individuals_data"]
                        if data.get("updated")},
            "last_names": set(Individual.objects.filter(id__in=persons).values_list("last_name", flat=True)),
        })
        if self.refuse(self.calls[-1]):
            raise self.refusal

    def person(self, first_name):
        person = Individual(first_name=first_name, last_name="Stored", dob="1990-01-01", json_ext={"kept": True})
        person.save(user=self.user)
        return person

    def row(self, person, code=None, role="SON", **values):
        """A row of an update upload, or of an import when ``person`` is a name."""
        named = isinstance(person, str)
        return {
            **({} if named else {"ID": str(person.id)}), "first_name": person if named else person.first_name,
            "last_name": "Uploaded", "dob": "1990-01-01", "location_name": None, "location_code": None,
            **({"group_code": code, "individual_role": role} if code else {}), **values}

    def upload(self, *rows, workflow="Python Update Individuals"):
        upload = IndividualDataSourceUpload(source_name="whole", source_type="test")
        upload.save(user=self.user)
        IndividualDataUploadRecords(data_upload=upload, workflow=workflow, json_ext={
            "group_aggregation_column": "group_code"}).save(user=self.user)
        for row in rows:
            IndividualDataSource(upload=upload, json_ext=row, validations={"validation_errors": []}).save(
                user=self.user)
        return upload

    def group_approval(self, required):
        return mock.patch.object(IndividualConfig, "enable_maker_checker_for_group_upload", required)

    def task(self, upload, event="validation_upload_valid_items"):
        create = {"validation_upload_valid_items": "create_task_with_update_valid_items",
                  "validation_import_valid_items": "create_task_with_importing_valid_items"}[event]
        getattr(IndividualTaskCreatorService(self.user), create)(upload.id)
        return Task.objects.get(business_event=getattr(IndividualConfig, event),
                                json_ext__data_upload_id=str(upload.id))

    def approve(self, upload, group_approval=False, **kwargs):
        task = self.task(upload, **kwargs)
        with self.group_approval(group_approval):
            TaskService(self.user).complete_task({"id": task.id})
        return task

    def run_directly(self, upload, name, maker_checker):
        """The upload's workflow when its persons need no approval."""
        workflow = WorkflowService.get_workflows(name, "individual")["data"]["workflows"][0]
        with mock.patch.object(IndividualConfig, maker_checker, False), self.group_approval(False):
            IndividualImportService(self.user)._trigger_workflow(workflow, upload)

    def stored(self, *persons):
        return [Individual.objects.values_list("last_name", "json_ext").get(id=person.id) for person in persons]

    def members(self):
        return set(GroupIndividual.objects.filter(group=self.household, is_deleted=False).values_list(
            "individual_id", flat=True))

    def assert_nothing_written(self, upload, error):
        """``error``: the upload's error by key, each a text."""
        upload = IndividualDataSourceUpload.objects.get(id=upload.id)
        self.assertEqual((upload.status, upload.error), (Status.FAIL, error))
        self.assertEqual(self.stored(self.head, self.newcomer), [("Stored", {"kept": True})] * 2)
        self.assertEqual(self.members(), {self.head.id})
        self.assertFalse(GroupDataSource.objects.filter(upload=upload).exists())
        self.assertFalse(IndividualDataSource.objects.filter(upload=upload, individual__isnull=False).exists())
        self.assertFalse(Individual.objects.filter(last_name="Uploaded").exists())
        self.assertFalse(Task.objects.filter(
            business_event=IndividualConfig.validation_import_group_valid_items,
            json_ext__data_upload_id=str(upload.id)).exists())

    def assert_failed(self, task, reason):
        task.refresh_from_db()
        self.assertEqual((task.status, (task.json_ext or {}).get("completion_error")), (Task.Status.FAILED, reason))


class UpdateUploadTest(UploadFixtures, TestCase):
    def household_upload(self):
        return self.upload(self.row(self.head, "WHOLE-H", "HEAD"), self.row(self.newcomer, "WHOLE-H"),
                           self.row(self.person("Founder"), "WHOLE-NEW", "HEAD"))

    def test_the_receivers_are_asked_about_every_household_before_a_person_is_written(self):
        other, alone = self.person("Other"), self.person("Alone")
        upload = self.upload(self.row(self.newcomer, "WHOLE-H"), self.row(other, "WHOLE-NEW"), self.row(alone))
        self.approve(upload)
        households = {"WHOLE-H": str(self.household.id), "WHOLE-NEW": None}
        grouped = {str(self.head.id), str(self.newcomer.id), str(other.id)}
        updated = {str(person.id) for person in (self.newcomer, other, alone)}
        # The individuals of the rows without a household code come under no code.
        self.assertEqual(self.calls[0], {
            "households": {**households, None: None}, "persons": grouped | {str(alone.id)}, "updated": updated,
            "last_names": {"Stored"}})
        # The other rows asked about before the writes are those the group step then makes.
        self.assertEqual({key: self.calls[1][key] for key in ("households", "persons", "updated")},
                         {"households": households, "persons": grouped, "updated": set()})

    def test_an_accepted_upload_writes_the_persons_and_their_household(self):
        upload = self.upload(self.row(self.newcomer, "WHOLE-H"))
        task = self.approve(upload)
        upload.refresh_from_db()
        self.assertEqual((upload.status, upload.error), (Status.SUCCESS, {}))
        task.refresh_from_db()
        self.assertEqual((task.status, "completion_error" in task.json_ext), (Task.Status.COMPLETED, False))
        self.assertEqual(self.stored(self.newcomer)[0][0], "Uploaded")
        self.assertEqual(self.members(), {self.head.id, self.newcomer.id})

    def test_an_upload_refused_after_its_approval_writes_nothing(self):
        for group_approval in (False, True):
            with self.subTest(group_approval=group_approval):
                upload = self.household_upload()
                self.refuse = lambda call: "WHOLE-H" in call["households"]
                task = self.approve(upload, group_approval)
                self.assert_nothing_written(upload, {"group_step": REFUSAL, "Task Resolve": REFUSAL})
                self.assert_failed(task, REFUSAL)

    def test_an_upload_refused_without_an_approval_writes_nothing(self):
        upload = self.household_upload()
        self.refuse = lambda call: True
        self.run_directly(upload, "Python Update Individuals", "enable_maker_checker_for_individual_update")
        self.assert_nothing_written(upload, {"group_step": REFUSAL, "workflow": REFUSAL})

    def test_the_same_file_is_accepted_once_it_is_no_longer_refused(self):
        self.refuse = lambda call: True
        self.approve(self.household_upload())
        self.refuse = lambda call: False
        upload = self.upload(self.row(self.head, "WHOLE-H", "HEAD"), self.row(self.newcomer, "WHOLE-H"))
        task = self.approve(upload)
        upload.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual((upload.status, task.status), (Status.SUCCESS, Task.Status.COMPLETED))
        self.assertEqual([last_name for last_name, _ in self.stored(self.head, self.newcomer)], ["Uploaded"] * 2)
        self.assertEqual(self.members(), {self.head.id, self.newcomer.id})

    def test_an_upload_stopped_by_a_deadlock_writes_nothing_and_says_so_without_the_database_text(self):
        for group_approval in (False, True):
            for asked in (1, 2):
                with self.subTest(group_approval=group_approval, stopped_at_call=asked):
                    self.calls.clear()
                    upload = self.household_upload()
                    self.refusal, self.refuse = deadlock(), lambda call: len(self.calls) == asked
                    task = self.approve(upload, group_approval)
                    self.assertEqual(len(self.calls), asked)
                    self.assert_nothing_written(upload, {"group_step": STOPPED, "Task Resolve": STOPPED})
                    self.assert_failed(task, STOPPED)

    def test_an_error_while_the_households_are_written_undoes_the_persons(self):
        upload = self.household_upload()
        with mock.patch.object(GroupService, "create", side_effect=RuntimeError("group service down")):
            task = self.approve(upload)
        self.assert_nothing_written(upload, {"Task Resolve": "group service down"})
        self.assert_failed(task, "group service down")

    def test_an_error_while_the_persons_are_written_stops_an_upload_without_households(self):
        upload = self.upload(self.row(self.head), self.row(self.newcomer, dob="not a date"))
        task = self.approve(upload)
        self.assertEqual(len(self.calls), 1)
        self.assert_nothing_written(upload, {"Task Resolve": NOT_SAVED})
        self.assert_failed(task, NOT_SAVED)

    def test_an_upload_without_households_is_asked_about_then_updates_its_persons(self):
        upload = self.upload(self.row(self.head), self.row(self.newcomer, group_code=""))
        persons = {str(self.head.id), str(self.newcomer.id)}
        task = self.approve(upload)
        upload.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual((upload.status, task.status), (Status.SUCCESS, Task.Status.COMPLETED))
        self.assertEqual(self.calls, [{"households": {None: None}, "persons": persons, "updated": persons,
                                       "last_names": {"Stored"}}])
        self.assertEqual([last_name for last_name, _ in self.stored(self.head, self.newcomer)], ["Uploaded"] * 2)

    def test_an_upload_without_households_that_is_refused_writes_nothing(self):
        self.refuse = lambda call: str(self.head.id) in call["updated"]
        upload = self.upload(self.row(self.head), self.row(self.newcomer))
        task = self.approve(upload)
        self.assert_nothing_written(upload, {"group_step": REFUSAL, "Task Resolve": REFUSAL})
        self.assert_failed(task, REFUSAL)

    def test_an_unknown_person_fails_the_upload_and_its_task(self):
        unknown = Individual(id=uuid.uuid4(), first_name="Unknown")
        upload = self.upload(self.row(self.head, "WHOLE-H", "HEAD"), self.row(unknown, "WHOLE-NEW"))
        task = self.approve(upload)
        upload.refresh_from_db()
        self.assertEqual(upload.status, Status.FAIL)
        self.assertEqual(len(upload.error["errors"]["failing_entries_invalid_id"]["uuids"]), 1)
        self.assertEqual(self.stored(self.head), [("Stored", {"kept": True})])
        self.assert_failed(task, "Invalid entries")

    def test_the_reporting_index_gets_the_persons_of_an_accepted_upload_once_they_are_saved(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.refuse = lambda call: len(self.calls) == 2
            self.approve(self.household_upload())
        self.sync.assert_not_called()
        self.refuse = lambda call: False
        upload = self.upload(self.row(self.newcomer, "WHOLE-H"))
        with self.captureOnCommitCallbacks(execute=True):
            self.approve(upload)
            self.sync.assert_not_called()
        self.sync.assert_called_once_with(str(upload.id))


class PartialApprovalTest(UploadFixtures, TestCase):
    """A task outside a flow, voted record by record."""

    def setUp(self):
        super().setUp()
        self.other = self.person("Other")
        self.data_upload = self.upload(self.row(self.newcomer, "WHOLE-H"), self.row(self.other, "WHOLE-NEW"))
        self.open_task = self.task(self.data_upload)
        task_group = TaskGroup(code="whole-any", completion_policy="ANY")
        task_group.save(user=self.user)
        TaskExecutor(task_group=task_group, user=self.user).save(user=self.user)
        self.open_task.task_group, self.open_task.status = task_group, Task.Status.ACCEPTED
        self.open_task.save(user=self.user)
        self.refuse = lambda call: "WHOLE-H" in call["households"]

    def vote(self, **persons):
        """``persons``: for ACCEPT and REJECT, the person of a row."""
        rows = {row.json_ext["ID"]: str(row.id) for row in IndividualDataSource.objects.filter(
            upload=self.data_upload)}
        self.open_task.refresh_from_db()
        with self.group_approval(False):
            TaskService(self.user).resolve_task({"id": str(self.open_task.id), "business_status": {
                str(self.user.id): {verdict: [rows[str(person.id)]] for verdict, person in persons.items()}}})

    def test_a_refused_vote_writes_nothing_and_closes_the_task(self):
        self.vote(ACCEPT=self.newcomer)
        self.assert_nothing_written(self.data_upload, {"group_step": REFUSAL, "Task Resolve": REFUSAL})
        self.assert_failed(self.open_task, REFUSAL)
        self.vote(ACCEPT=self.other)
        self.assertEqual(self.stored(self.other), [("Stored", {"kept": True})])
        self.assertFalse(Group.objects.filter(code="WHOLE-NEW").exists())

    def test_a_row_the_vote_does_not_accept_is_not_asked_about(self):
        self.vote(ACCEPT=self.other, REJECT=self.newcomer)
        self.assertEqual([set(call["households"]) for call in self.calls], [{"WHOLE-NEW"}] * 2)
        self.assertEqual([last_name for last_name, _ in self.stored(self.newcomer, self.other)],
                         ["Stored", "Uploaded"])
        self.assertTrue(Group.objects.filter(code="WHOLE-NEW").exists())
        self.open_task.refresh_from_db()
        self.assertEqual(self.open_task.status, Task.Status.ACCEPTED)

    def test_a_vote_stopped_by_an_error_writes_nothing_and_closes_the_task(self):
        with mock.patch.object(BaseGroupColumnAggregationClass, "group_data_sources_into_entities",
                               side_effect=RuntimeError("group service down")):
            self.vote(ACCEPT=self.other, REJECT=self.newcomer)
        self.assert_nothing_written(self.data_upload, {"Task Resolve": "group service down"})
        self.assertEqual(self.stored(self.other), [("Stored", {"kept": True})])
        self.assert_failed(self.open_task, "group service down")


class FlowApprovalTest(PartialApprovalTest):
    """The same votes on a task that follows an approval flow: its last step applies what every step left."""

    def setUp(self):
        super().setUp()
        flow = TaskFlow(code="whole-flow", name="whole-flow")
        flow.save(user=self.user)
        step = TaskFlowStep(flow=flow, task_group=self.open_task.task_group, order=1)
        step.save(user=self.user)
        self.open_task.flow, self.open_task.current_step = flow, step
        self.open_task.save(user=self.user)

    def test_a_row_the_vote_does_not_accept_is_not_asked_about(self):
        self.vote(ACCEPT=self.other, REJECT=self.newcomer)
        self.assertEqual([set(call["households"]) for call in self.calls], [{"WHOLE-NEW"}] * 2)
        self.assertEqual([last_name for last_name, _ in self.stored(self.newcomer, self.other)],
                         ["Stored", "Uploaded"])
        self.open_task.refresh_from_db()
        self.assertEqual(self.open_task.status, Task.Status.COMPLETED)


class VotesAfterAFailureTest(UploadFixtures, TestCase):
    """Votes on an upload that an earlier vote or task failed: persons row by row, then the task of their groups."""

    def setUp(self):
        super().setUp()
        self.other, self.third = self.person("Other"), self.person("Third")
        task_group = TaskGroup(code="whole-any", completion_policy="ANY", json_ext={
            "task_sources": ["import_valid_items", "import_group_valid_items"]})
        task_group.save(user=self.user)
        TaskExecutor(task_group=task_group, user=self.user).save(user=self.user)

    def vote(self, task, verdict):
        with self.group_approval(True):
            TaskService(self.user).resolve_task({"id": str(task.id), "business_status": {str(self.user.id): verdict}})

    def accept_persons(self, task, *persons):
        self.vote(task, {"ACCEPT": [str(row.id) for row in IndividualDataSource.objects.filter(
            upload_id=task.json_ext["data_upload_id"], json_ext__ID__in=[str(person.id) for person in persons])]})

    def accept_group(self, task, code):
        self.vote(task, {"ACCEPT": [str(GroupDataSource.objects.get(
            upload_id=task.json_ext["data_upload_id"], json_ext__code=code).id)]})

    def group_task(self, upload):
        return Task.objects.get(business_event=IndividualConfig.validation_import_group_valid_items,
                                json_ext__data_upload_id=str(upload.id))

    def assert_open(self, task):
        task.refresh_from_db()
        self.assertEqual((task.status, "completion_error" in task.json_ext), (Task.Status.ACCEPTED, False))

    def assert_upload_failed(self, upload):
        self.assertEqual(IndividualDataSourceUpload.objects.get(id=upload.id).status, Status.FAIL)

    def group_members(self, code):
        return set(GroupIndividual.objects.filter(group__code=code, is_deleted=False).values_list(
            "individual_id", flat=True))

    def stopped_group_task(self, upload, task):
        """The task of the first person's group, stopped by an error."""
        self.accept_persons(task, self.newcomer)
        group_task = self.group_task(upload)
        with mock.patch.object(GroupService, "create", side_effect=RuntimeError("group service down")):
            self.vote(group_task, "APPROVED")
        self.assert_failed(group_task, "group service down")
        self.assert_upload_failed(upload)

    def assert_group_task_completes_after_a_vote_on(self, failing_person, reason, **values):
        upload = self.upload(self.row(self.newcomer, "WHOLE-H"), self.row(failing_person, "WHOLE-NEW", **values))
        task = self.task(upload)
        self.accept_persons(task, self.newcomer)
        self.accept_persons(task, failing_person)
        self.assert_failed(task, reason)
        self.assert_upload_failed(upload)
        group_task = self.group_task(upload)
        self.vote(group_task, "APPROVED")
        group_task.refresh_from_db()
        self.assertEqual((group_task.status, "completion_error" in group_task.json_ext),
                         (Task.Status.COMPLETED, False))
        self.assertEqual(self.members(), {self.head.id, self.newcomer.id})

    def test_a_group_task_completes_after_a_vote_that_names_an_unknown_person(self):
        unknown = Individual(id=uuid.uuid4(), first_name="Unknown")
        self.assert_group_task_completes_after_a_vote_on(unknown, "Invalid entries")

    def test_a_group_task_completes_after_a_vote_stopped_by_an_error(self):
        self.assert_group_task_completes_after_a_vote_on(self.other, NOT_SAVED, dob="not a date")

    def test_a_group_task_voted_row_by_row_writes_each_group_after_a_failed_vote(self):
        upload = self.upload(self.row(self.newcomer, "WHOLE-H"), self.row(self.third, "WHOLE-T"),
                             self.row(self.other, "WHOLE-NEW", dob="not a date"))
        task = self.task(upload)
        self.accept_persons(task, self.newcomer, self.third)
        self.accept_persons(task, self.other)
        self.assert_failed(task, NOT_SAVED)
        group_task = self.group_task(upload)
        self.accept_group(group_task, "WHOLE-H")
        self.assertEqual(self.members(), {self.head.id, self.newcomer.id})
        self.assert_open(group_task)
        self.accept_group(group_task, "WHOLE-T")
        self.assertEqual(self.group_members("WHOLE-T"), {self.third.id})
        self.assert_open(group_task)

    def test_two_votes_in_a_row_leave_the_task_open_after_a_stopped_group_task(self):
        upload = self.upload(self.row(self.newcomer, "WHOLE-NEW"), self.row(self.other), self.row(self.third))
        task = self.task(upload)
        self.stopped_group_task(upload, task)
        for person in (self.other, self.third):
            self.accept_persons(task, person)
            self.assertEqual(self.stored(person)[0][0], "Uploaded")
            self.assert_open(task)

    def test_a_vote_that_fails_after_a_stopped_group_task_closes_its_task(self):
        unknown = Individual(id=uuid.uuid4(), first_name="Unknown")
        upload = self.upload(self.row(self.newcomer, "WHOLE-NEW"), self.row(unknown))
        task = self.task(upload)
        self.stopped_group_task(upload, task)
        self.accept_persons(task, unknown)
        self.assert_failed(task, "Invalid entries")


class GroupsWrittenApartTest(UploadFixtures, TestCase):
    """Groups written after their individuals, by the group task or by a queued import."""

    def failing_at_the_second_group(self):
        create, created = GroupService.create, []

        def failing(service, obj_data):
            if created:
                raise RuntimeError("group service down")
            created.append(obj_data["code"])
            return create(service, obj_data)

        return mock.patch.object(GroupService, "create", failing)

    def new_groups(self):
        return Group.objects.filter(code__startswith="WHOLE-N").count()

    def test_a_group_task_stopped_by_an_error_writes_no_group(self):
        upload = self.upload(self.row(self.newcomer, "WHOLE-N1"), self.row(self.head, "WHOLE-N2"))
        self.approve(upload, group_approval=True)
        task = Task.objects.get(business_event=IndividualConfig.validation_import_group_valid_items,
                                json_ext__data_upload_id=str(upload.id))
        with self.failing_at_the_second_group():
            TaskService(self.user).complete_task({"id": task.id})
        upload.refresh_from_db()
        self.assertEqual((upload.status, upload.error, self.new_groups()),
                         (Status.FAIL, {"Task Resolve": "group service down"}, 0))
        self.assert_failed(task, "group service down")

    def test_a_queued_import_stopped_by_an_error_while_it_groups_writes_nobody(self):
        upload = self.upload(self.row("One", "WHOLE-N1"), self.row("Two", "WHOLE-N2"),
                             workflow=import_pipeline.PIPELINE_IMPORT_WORKFLOW)
        with self.failing_at_the_second_group(), self.group_approval(False), self.assertRaises(RuntimeError):
            import_pipeline.run_queued_import(str(upload.id), str(self.user.id))
        self.assertEqual(self.new_groups(), 0)
        self.assertFalse(Individual.objects.filter(last_name="Uploaded").exists())


class ImportUploadTest(UploadFixtures, TestCase):
    """Uploads that create their persons, by the SQL workflow and by the Python pipeline."""

    def import_upload(self, workflow):
        return self.upload(self.row("Created", "WHOLE-H"), self.row("Founder", "WHOLE-NEW", "HEAD"),
                           workflow=workflow)

    def approve_import(self, workflow, executor="inline", **kwargs):
        upload = self.import_upload(workflow)
        with mock.patch.object(IndividualConfig, "individual_import_pipeline_executor", executor):
            return upload, self.approve(upload, event="validation_import_valid_items", **kwargs)

    def test_a_refused_import_creates_nobody(self):
        self.refuse = lambda call: "WHOLE-H" in call["households"]
        for workflow, executor in (("Python Import Individuals", "inline"),
                                   (import_pipeline.PIPELINE_IMPORT_WORKFLOW, "inline"),
                                   (import_pipeline.PIPELINE_IMPORT_WORKFLOW, "celery")):
            with self.subTest(workflow=workflow, executor=executor), \
                    mock.patch("individual.tasks.import_rows_task.delay") as queued, \
                    self.captureOnCommitCallbacks(execute=True):
                self.calls.clear()
                upload, task = self.approve_import(workflow, executor)
                self.assertEqual(self.calls[0]["persons"], {str(self.head.id)})
                self.assertEqual(len(self.calls), 1)
                self.assert_nothing_written(upload, {"group_step": REFUSAL, "Task Resolve": REFUSAL})
                self.assert_failed(task, REFUSAL)
            queued.assert_not_called()

    def test_an_import_refused_without_an_approval_creates_nobody(self):
        self.refuse = lambda call: True
        upload = self.import_upload("Python Import Individuals")
        self.run_directly(upload, "Python Import Individuals", "enable_maker_checker_for_individual_upload")
        self.assert_nothing_written(upload, {"group_step": REFUSAL, "workflow": REFUSAL})

    def test_an_error_while_an_import_creates_its_persons_shows_no_database_text(self):
        upload = self.upload(self.row("Created", "WHOLE-H", dob="not a date"), workflow="Python Import Individuals")
        task = self.approve(upload, event="validation_import_valid_items")
        self.assert_nothing_written(upload, {"Task Resolve": NOT_SAVED})
        self.assert_failed(task, NOT_SAVED)

    def test_an_accepted_import_creates_the_persons_and_their_households(self):
        for workflow in ("Python Import Individuals", import_pipeline.PIPELINE_IMPORT_WORKFLOW):
            with self.subTest(workflow=workflow):
                upload, task = self.approve_import(workflow)
                upload.refresh_from_db()
                task.refresh_from_db()
                self.assertEqual((upload.status, task.status), (Status.SUCCESS, Task.Status.COMPLETED))
                created = set(IndividualDataSource.objects.filter(
                    upload=upload, json_ext__group_code="WHOLE-H").values_list("individual_id", flat=True))
                self.assertEqual(len(created), 1)
                self.assertLessEqual(created, self.members())
        self.assertTrue(Group.objects.filter(code="WHOLE-NEW").exists())


class FailureReasonTest(TestCase):
    def test_a_database_error_is_not_shown_in_its_own_words(self):
        self.assertEqual(import_pipeline.failure_reason(deadlock()), STOPPED)
        self.assertEqual(import_pipeline.failure_reason(DataError('invalid value "not " for "YYYY"')), NOT_SAVED)
        self.assertEqual(import_pipeline.failure_reason(ValidationError(["one", "two"])), "one; two")
        self.assertEqual(import_pipeline.failure_reason(ValueError("three")), "three")


class TasksManagementNamesTest(SimpleTestCase):
    def test_the_handlers_load_with_the_public_names_of_tasks_management(self):
        public = types.ModuleType(task_services.__name__)
        vars(public).update({name: value for name, value in vars(task_services).items() if name[0] != "_"})
        spec = importlib.util.find_spec(handlers.__name__)
        with mock.patch.dict(sys.modules, {task_services.__name__: public}):
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
