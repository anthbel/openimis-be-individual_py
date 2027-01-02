"""The states of an upload, its approval task and its rows: votes, whole approvals and queued imports that meet."""
import json
import uuid
from contextlib import contextmanager
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase

from core.test_helpers import create_test_interactive_user
from individual import import_pipeline
from individual.apps import IndividualConfig
from individual.models import Group, GroupIndividual, Individual, IndividualDataSource, IndividualDataSourceUpload
from individual.services import GroupService, IndividualImportService
from individual.tasks import finish_validation_task, import_rows_task, stage_chunk_task
from individual.tests.test_helpers import create_test_village
from individual.tests.test_upload_written_whole import REFUSAL, UploadFixtures
from location.models import Location
from tasks_management.models import Task, TaskDecision, TaskExecutor, TaskFlow, TaskFlowStep, TaskGroup
from tasks_management.services import TaskService

NOT_QUEUED = "The import was not started: the task queue did not answer."
APPROVE_AGAIN = f"{NOT_QUEUED} Its task is open again: approve it again."
SQL = "Python Import Individuals"
PIPELINE = import_pipeline.PIPELINE_IMPORT_WORKFLOW
UPDATE = "Python Update Individuals"
Status = IndividualDataSourceUpload.Status


class RunFixtures(UploadFixtures):
    """Tasks of a group of policy ANY, approved as a whole or row by row. ``self.queue`` holds the queued imports."""

    EXECUTOR = "inline"

    def setUp(self):
        super().setUp()
        self.task_group = TaskGroup(code="runs-any", completion_policy="ANY", json_ext={
            "task_sources": ["import_valid_items", "import_group_valid_items"]})
        self.task_group.save(user=self.user)
        TaskExecutor(task_group=self.task_group, user=self.user).save(user=self.user)
        self.queue, self.queue_error = [], None
        mock.patch.object(import_rows_task, "delay", self.send).start()
        mock.patch.multiple(IndividualConfig, individual_import_pipeline_executor=self.EXECUTOR,
                            individual_import_pipeline_chunk_size=1,
                            enable_maker_checker_for_group_upload=False).start()

    def send(self, *arguments):
        if self.queue_error:
            raise self.queue_error
        self.queue.append(arguments)

    @contextmanager
    def no_queue(self):
        self.queue_error = ConnectionRefusedError("[Errno 61] Connection refused")
        yield
        self.queue_error = None

    def flow(self, *steps):
        """An approval flow of the imports; ``steps``: the task group and the policy of each."""
        flow = TaskFlow(code="runs-flow", name="runs-flow", json_ext={"task_sources": ["import_valid_items"]})
        flow.save(user=self.user)
        for order, (group, policy) in enumerate(steps, 1):
            TaskFlowStep(flow=flow, task_group=group, completion_policy=policy, order=order).save(user=self.user)

    def opened(self, workflow, *rows):
        """An upload of ``rows`` and its open approval task."""
        upload = self.upload(*rows, workflow=workflow)
        event = "validation_upload_valid_items" if workflow == UPDATE else "validation_import_valid_items"
        return upload, self.task(upload, event)

    def resolve(self, task, verdict, user=None):
        user = user or self.user
        with self.captureOnCommitCallbacks(execute=True):
            return TaskService(user).resolve_task(
                {"id": str(task.id), "business_status": {str(user.id): verdict}})

    def approve_whole(self, task):
        return self.resolve(task, "APPROVED")

    def vote(self, task, user=None, **names):
        """``names``: for ACCEPT and REJECT, the first names of the rows."""
        upload_id = task.json_ext["data_upload_id"]
        return self.resolve(task, {verdict: [str(row.id) for row in self.rows(upload_id, first_names)]
                                   for verdict, first_names in names.items()}, user)

    def rows(self, upload_id, first_names):
        return IndividualDataSource.objects.filter(upload_id=upload_id, json_ext__first_name__in=first_names)

    def run_next(self, failing_chunk=None):
        """Runs the oldest queued import; ``failing_chunk`` is the number of the chunk that fails."""
        arguments, chunks = self.queue.pop(0), []
        import_chunk = import_pipeline.import_chunk

        def chunk(*args):
            chunks.append(args)
            if len(chunks) == failing_chunk:
                raise RuntimeError("worker out of memory")
            return import_chunk(*args)

        with mock.patch.object(import_pipeline, "import_chunk", chunk), \
                self.captureOnCommitCallbacks(execute=True):
            result = import_rows_task.apply(args=arguments)
        self.assertEqual(result.failed(), failing_chunk is not None, result.result)
        return arguments

    def written(self, upload):
        """{first name: number of individuals} of the upload's rows, each row checked against its own individual."""
        found = {}
        for row in IndividualDataSource.objects.filter(upload=upload, individual__isnull=False):
            self.assertEqual(row.individual.first_name, row.json_ext["first_name"])
            found.setdefault(row.individual.first_name, set()).add(row.individual_id)
        created = Individual.objects.filter(last_name="Uploaded", is_deleted=False)
        self.assertEqual(created.count(), sum(map(len, found.values())))
        return {name: len(ids) for name, ids in found.items()}

    def assert_state(self, upload, task, upload_status, task_status, written, reason=None):
        """``written``: the first names of the individuals the upload wrote, each once."""
        upload = IndividualDataSourceUpload.objects.get(id=upload.id)
        task.refresh_from_db()
        self.assertEqual((upload.status, task.status), (upload_status, task_status), upload.error)
        self.assertEqual(self.written(upload), dict.fromkeys(written, 1))
        if reason:
            self.assertEqual(upload.error["pipeline"], reason)
        elif upload_status != Status.FAIL:
            self.assertEqual(upload.error, {})
        self.assertEqual((task.json_ext or {}).get("completion_error"),
                         reason if task_status == Task.Status.FAILED else None)

    def group_members(self, code):
        return set(GroupIndividual.objects.filter(group__code=code, is_deleted=False).values_list(
            "individual__first_name", flat=True))


class IdenticalRowsTest(RunFixtures, TestCase):
    def test_each_of_two_identical_rows_has_its_own_individual(self):
        for workflow in (SQL, PIPELINE):
            for votes in (False, True):
                with self.subTest(workflow=workflow, row_by_row=votes):
                    Individual.objects.filter(last_name="Uploaded").update(last_name="Before")
                    code = f"WHOLE-{workflow[7:11]}-{votes}"
                    upload, task = self.opened(workflow, self.row("Twin", code), self.row("Twin", code))
                    self.vote(task, ACCEPT=["Twin"]) if votes else self.approve_whole(task)
                    self.assertEqual(self.written(upload), {"Twin": 2})
                    self.assertEqual(GroupIndividual.objects.filter(group__code=code).count(), 2)

    def test_a_row_whose_village_has_a_namesake_creates_one_individual(self):
        village = create_test_village({"name": "Runs", "code": "RunsV"})
        Location(code=village.code, name=village.name, type="V", parent=village.parent,
                 audit_user_id=village.audit_user_id).save()
        upload, task = self.opened(SQL, self.row("One", location_name=village.name, location_code=village.code))
        self.approve_whole(task)
        self.assertEqual(self.written(upload), {"One": 1})


class RejectedRowsTest(RunFixtures, TestCase):
    """A rejected row is not written, whatever is decided next on the others."""

    def assert_rejected_row_left_out(self, workflow, queued=False):
        other = self.person("Other")
        people = [self.newcomer, other] if workflow == UPDATE else ["Newcomer", "Other"]
        upload, task = self.opened(workflow, *(self.row(person, "WHOLE-NEW") for person in people))
        self.vote(task, REJECT=["Other"])
        self.approve_whole(task)
        if queued:
            self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["Newcomer"])
        self.assertEqual(self.stored(other), [("Stored", {"kept": True})])
        self.assertEqual(self.group_members("WHOLE-NEW"), {"Newcomer"})
        self.assertEqual(self.queue, [])

    def test_by_an_update(self):
        self.assert_rejected_row_left_out(UPDATE)

    def test_by_the_sql_import(self):
        self.assert_rejected_row_left_out(SQL)

    def test_by_the_pipeline(self):
        self.assert_rejected_row_left_out(PIPELINE)

    def test_by_a_queued_import(self):
        with mock.patch.object(IndividualConfig, "individual_import_pipeline_executor", "celery"):
            self.assert_rejected_row_left_out(PIPELINE, queued=True)

    def test_by_a_vote_that_also_accepts_it(self):
        for workflow in (UPDATE, SQL, PIPELINE):
            with self.subTest(workflow=workflow):
                Individual.objects.filter(last_name="Uploaded").update(last_name="Before")
                person = self.newcomer if workflow == UPDATE else "Newcomer"
                upload, task = self.opened(workflow, self.row(person))
                self.vote(task, REJECT=["Newcomer"])
                self.vote(task, ACCEPT=["Newcomer"])
                self.assertEqual(self.written(upload), {})

    def test_a_rejected_row_that_names_nobody_does_not_refuse_the_others(self):
        unknown = Individual(id=uuid.uuid4(), first_name="Unknown")
        upload, task = self.opened(UPDATE, self.row(self.newcomer), self.row(unknown))
        self.vote(task, REJECT=["Unknown"])
        self.approve_whole(task)
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["Newcomer"])

    def test_a_row_already_written_keeps_its_individual_when_it_is_rejected(self):
        for workflow in (SQL, PIPELINE):
            with self.subTest(workflow=workflow):
                Individual.objects.filter(last_name="Uploaded").update(last_name="Before")
                upload, task = self.opened(workflow, self.row("One"), self.row("Two"))
                self.vote(task, ACCEPT=["One"])
                self.vote(task, REJECT=["One"])
                row, = self.rows(upload.id, ["One"])
                self.assertEqual((row.is_deleted, row.individual.first_name), (False, "One"))

    def test_a_vote_rejects_no_row_of_another_upload(self):
        other, _ = self.opened(SQL, self.row("Elsewhere"))
        _, task = self.opened(SQL, self.row("One"))
        self.resolve(task, {"REJECT": [str(self.rows(other.id, ["Elsewhere"]).get().id)]})
        self.assertFalse(self.rows(other.id, ["Elsewhere"]).get().is_deleted)

    def test_a_row_rejected_in_an_approval_flow_does_not_hold_the_status(self):
        self.flow((self.task_group, None))
        upload, task = self.opened(PIPELINE, self.row("One"), self.row("Two"))
        self.vote(task, ACCEPT=["One"], REJECT=["Two"])
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One"])


class WrittenOnceTest(RunFixtures, TestCase):
    """The approval of the whole task after votes writes the rows the votes did not."""

    def test_an_update_leaves_what_was_changed_since_a_vote(self):
        other = self.person("Other")
        upload, task = self.opened(UPDATE, self.row(self.newcomer, "WHOLE-NEW"), self.row(other))
        self.vote(task, ACCEPT=["Newcomer"])
        person = Individual.objects.get(id=self.newcomer.id)
        person.last_name = "Corrected"
        person.save(user=self.user)
        self.refuse = lambda call: "WHOLE-NEW" in call["households"]
        self.approve_whole(task)
        self.assertEqual([last_name for last_name, _ in self.stored(self.newcomer, other)], ["Corrected", "Uploaded"])
        task.refresh_from_db()
        self.assertEqual(IndividualDataSourceUpload.objects.get(id=upload.id).status, Status.SUCCESS)
        self.assertEqual(task.status, Task.Status.COMPLETED)

    def test_a_second_row_on_the_same_individual_keeps_an_update_out_of_success(self):
        upload, task = self.opened(UPDATE, self.row(self.newcomer), self.row(self.newcomer))
        self.approve_whole(task)
        self.assertEqual(IndividualDataSource.objects.filter(upload=upload, individual=self.newcomer).count(), 1)
        self.assertEqual(IndividualDataSourceUpload.objects.get(id=upload.id).status, Status.PARTIAL_SUCCESS)

    def test_a_vote_of_the_pipeline_waits_for_the_other_rows(self):
        upload, task = self.opened(PIPELINE, self.row("One"), self.row("Two"))
        self.vote(task, ACCEPT=["One"])
        self.assert_state(upload, task, Status.WAITING_FOR_VERIFICATION, Task.Status.ACCEPTED, ["One"])
        self.approve_whole(task)
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One", "Two"])


class QueuedImportTest(RunFixtures, TestCase):
    """Imports queued to celery: one task each, which writes its individuals and their groups or nothing."""

    EXECUTOR = "celery"

    def opened_import(self, *rows):
        return self.opened(PIPELINE, *(rows or (self.row("One", "WHOLE-NEW", "HEAD"), self.row("Two", "WHOLE-NEW"))))

    def test_an_accepted_import_writes_every_row_once_even_when_its_task_is_repeated(self):
        upload, task = self.opened_import()
        self.approve_whole(task)
        self.assert_state(upload, task, Status.IN_PROGRESS, Task.Status.COMPLETED, [])
        repeated = self.run_next()
        for _ in range(2):
            self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One", "Two"])
            self.assertEqual(self.group_members("WHOLE-NEW"), {"One", "Two"})
            self.queue.append(repeated)
            self.run_next()
        self.sync.assert_called_once_with(str(upload.id))

    def test_a_repeated_task_leaves_the_status_its_group_task_gives(self):
        with self.group_approval(True):
            upload, task = self.opened_import()
            self.approve_whole(task)
            repeated = self.run_next()
            self.queue.append(repeated)
            self.assert_state(upload, task, Status.WAITING_FOR_VERIFICATION, Task.Status.COMPLETED, ["One", "Two"])
            self.run_next()
            self.assert_state(upload, task, Status.WAITING_FOR_VERIFICATION, Task.Status.COMPLETED, ["One", "Two"])

    def test_a_failed_chunk_leaves_nobody_and_closes_the_task(self):
        upload, task = self.opened_import()
        self.approve_whole(task)
        self.run_next(failing_chunk=2)
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, [], "worker out of memory")
        self.assertFalse(Group.objects.filter(code="WHOLE-NEW").exists())
        self.sync.assert_not_called()

    def test_an_import_refused_or_stopped_after_its_approval_leaves_nobody(self):
        """The receivers are asked when it is approved, then before its individuals and before its groups."""
        for asked in (2, 3):
            with self.subTest(refused_at_call=asked):
                self.calls.clear()
                self.refuse = lambda call: len(self.calls) == asked
                upload, task = self.opened_import()
                self.approve_whole(task)
                with self.assertRaises(ValidationError):
                    import_pipeline.run_queued_import(*self.queue.pop())
                self.assertEqual(len(self.calls), asked)
                self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, [], REFUSAL)
                upload.refresh_from_db()
                self.assertEqual(upload.error["group_step"], REFUSAL)
                self.assertFalse(Group.objects.filter(code="WHOLE-NEW").exists())

    def test_an_error_while_the_groups_are_written_leaves_nobody(self):
        upload, task = self.opened_import()
        self.approve_whole(task)
        with mock.patch.object(GroupService, "create", side_effect=RuntimeError("group service down")), \
                self.assertRaises(RuntimeError):
            import_pipeline.run_queued_import(*self.queue.pop())
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, [], "group service down")

    def test_the_file_of_a_failed_import_can_be_uploaded_again(self):
        upload, task = self.opened_import()
        self.approve_whole(task)
        self.run_next(failing_chunk=2)
        self.assertFalse(self.approve_whole(task)["success"])
        self.assertEqual((self.written(upload), self.queue), ({}, []))
        again, task = self.opened_import()
        self.approve_whole(task)
        self.run_next()
        self.assert_state(again, task, Status.SUCCESS, Task.Status.COMPLETED, ["One", "Two"])

    def test_a_task_called_again_finishes_an_import_that_stopped_after_some_rows(self):
        upload, task = self.opened_import()
        self.approve_whole(task)
        row, = self.rows(upload.id, ["One"])
        import_pipeline.import_chunk(str(self.user.id), [row.id])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One", "Two"])
        self.assertEqual(self.group_members("WHOLE-NEW"), {"One", "Two"})

    def test_a_vote_waits_for_the_other_rows(self):
        upload, task = self.opened_import()
        self.vote(task, ACCEPT=["One"])
        self.run_next()
        self.assert_state(upload, task, Status.WAITING_FOR_VERIFICATION, Task.Status.ACCEPTED, ["One"])
        self.vote(task, REJECT=["Two"])
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.ACCEPTED, ["One"])

    def test_an_upload_is_in_progress_until_its_last_queued_vote(self):
        upload, task = self.opened_import()
        self.vote(task, ACCEPT=["One"])
        self.vote(task, ACCEPT=["Two"])
        self.assertEqual(self.progress(upload), (0, 2))
        self.run_next()
        self.assert_state(upload, task, Status.IN_PROGRESS, Task.Status.ACCEPTED, ["One"])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.ACCEPTED, ["One", "Two"])
        self.assertEqual(self.progress(upload), (2, 2))

    def progress(self, upload):
        progress = import_pipeline.progress(IndividualDataSourceUpload.objects.get(id=upload.id))
        self.assertEqual(progress["stage"], "import")
        return progress["done"], progress["total"]

    def test_a_row_rejected_while_its_vote_is_queued_is_not_written(self):
        upload, task = self.opened_import()
        self.vote(task, ACCEPT=["One"])
        self.vote(task, REJECT=["One"])
        self.assert_state(upload, task, Status.IN_PROGRESS, Task.Status.ACCEPTED, [])
        self.run_next()
        self.assert_state(upload, task, Status.WAITING_FOR_VERIFICATION, Task.Status.ACCEPTED, [])

    def test_a_row_rejected_while_its_import_runs_is_not_written(self):
        upload, _ = self.opened_import()
        ids = list(self.rows(upload.id, ["One", "Two"]).values_list("id", flat=True))
        self.rows(upload.id, ["One"]).update(is_deleted=True)
        self.assertEqual(import_pipeline.import_chunk(str(self.user.id), ids), 1)
        self.assertEqual(self.written(upload), {"Two": 1})

    def test_a_failed_vote_keeps_the_upload_out_of_success(self):
        upload, task = self.opened_import()
        self.vote(task, ACCEPT=["One"])
        self.vote(task, ACCEPT=["Two"])
        self.run_next(failing_chunk=1)
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, [], "worker out of memory")
        self.run_next()
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, ["Two"], "worker out of memory")

    def test_a_failed_vote_with_two_more_queued_keeps_the_upload_out_of_success(self):
        upload, task = self.opened_import(self.row("One"), self.row("Two"), self.row("Three"))
        for name in ("One", "Two", "Three"):
            self.vote(task, ACCEPT=[name])
        self.run_next(failing_chunk=1)
        self.run_next()
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, ["Two"], "worker out of memory")
        self.run_next()
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, ["Two", "Three"], "worker out of memory")

    def test_a_vote_then_the_whole_task_writes_each_row_once_in_either_order(self):
        for first in (0, 1):
            with self.subTest(first=first):
                Individual.objects.filter(last_name="Uploaded").update(last_name="Before")
                code = f"WHOLE-N{first}"
                upload, task = self.opened_import(self.row("One", code), self.row("Two", code))
                self.vote(task, ACCEPT=["One"])
                self.approve_whole(task)
                self.queue.insert(0, self.queue.pop(first))
                self.run_next()
                if first == 0:
                    self.assert_state(upload, task, Status.IN_PROGRESS, Task.Status.COMPLETED, ["One"])
                self.run_next()
                self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One", "Two"])
                self.assertEqual(self.group_members(code), {"One", "Two"})

    def test_a_vote_that_fails_leaves_its_row_to_the_approval_of_the_whole_task(self):
        upload, task = self.opened_import()
        self.vote(task, ACCEPT=["One"])
        self.approve_whole(task)
        self.run_next(failing_chunk=1)
        self.assert_state(upload, task, Status.IN_PROGRESS, Task.Status.COMPLETED, [])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One", "Two"])

    def test_the_whole_task_failing_after_a_vote_keeps_what_the_vote_wrote(self):
        upload, task = self.opened_import(self.row("One", "WHOLE-N1"), self.row("Two", "WHOLE-N2"),
                                          self.row("Three", "WHOLE-N3"), self.row("Four", "WHOLE-N4"))
        self.vote(task, ACCEPT=["One"], REJECT=["Four"])
        self.approve_whole(task)
        self.run_next()
        self.run_next(failing_chunk=2)
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, ["One"], "worker out of memory")
        self.assertEqual(self.group_members("WHOLE-N1"), {"One"})
        self.assertFalse(Group.objects.filter(code__in=["WHOLE-N2", "WHOLE-N3", "WHOLE-N4"]).exists())


class QueueThatDoesNotAnswerTest(QueuedImportTest):
    """The same imports when the task queue refuses the first task: the approval is given back."""

    def approve_whole(self, task):
        task.refresh_from_db()
        if task.status == Task.Status.ACCEPTED and not self.queue:
            upload = IndividualDataSourceUpload.objects.get(id=task.json_ext["data_upload_id"])
            written = self.written(upload)
            with self.no_queue():
                super().approve_whole(task)
            self.assert_state(upload, task, Status.FAIL, Task.Status.ACCEPTED, written, APPROVE_AGAIN)
            self.assertNotIn("APPROVED", task.business_status.values())
        return super().approve_whole(task)

    def vote(self, task, **names):
        if "ACCEPT" in names and not self.queue:
            upload = IndividualDataSourceUpload.objects.get(id=task.json_ext["data_upload_id"])
            written = self.written(upload)
            with self.no_queue():
                super().vote(task, **names)
            self.assert_state(upload, task, Status.FAIL, Task.Status.ACCEPTED, written, APPROVE_AGAIN)
        return super().vote(task, **names)

    def test_an_import_refused_or_stopped_after_its_approval_leaves_nobody(self):
        """The receivers are asked once more: when the approval is given again."""
        self.refuse = lambda call: len(self.calls) == 3
        upload, task = self.opened_import()
        self.approve_whole(task)
        with self.assertRaises(ValidationError):
            import_pipeline.run_queued_import(*self.queue.pop())
        self.assert_state(upload, task, Status.FAIL, Task.Status.FAILED, [], REFUSAL)

    def test_a_vote_of_an_approval_flow_is_given_again(self):
        self.flow((self.task_group, None))
        upload, task = self.opened_import()
        self.vote(task, ACCEPT=["One"], REJECT=["Two"])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One"])

    def test_an_import_without_an_approval_says_why_and_its_file_can_be_uploaded_again(self):
        with mock.patch.object(IndividualConfig, "enable_maker_checker_for_individual_upload", False):
            upload = self.upload(self.row("One", "WHOLE-NEW"), workflow=PIPELINE)
            service = IndividualImportService(self.user)
            with self.no_queue(), self.captureOnCommitCallbacks(execute=True):
                service.create_task_with_importing_valid_items(upload.id)
            upload.refresh_from_db()
            self.assertEqual((upload.status, upload.error["pipeline"]), (Status.FAIL, NOT_QUEUED))
            again = self.upload(self.row("One", "WHOLE-NEW"), workflow=PIPELINE)
            with self.captureOnCommitCallbacks(execute=True):
                service.create_task_with_importing_valid_items(again.id)
            self.run_next()
            self.assertEqual(self.written(again), {"One": 1})

    def test_a_validation_that_cannot_be_queued_says_why(self):
        upload = self.upload(workflow=PIPELINE)
        import_pipeline._update_state(upload.id, chunks_total=1)
        record = self.row("One", location_name=None, location_code=None)
        with mock.patch.object(finish_validation_task, "delay", side_effect=ConnectionRefusedError("refused")):
            stage_chunk_task.apply(args=(str(upload.id), str(self.user.id), [record], 0))
        upload.refresh_from_db()
        self.assertEqual((upload.status, upload.error["pipeline"]), (Status.FAIL, NOT_QUEUED))


class ApprovalGivenBackTest(RunFixtures, TestCase):
    """What is decided once the task queue did not take the import that an approval asked for."""

    EXECUTOR = "celery"

    def setUp(self):
        super().setUp()
        self.other = create_test_interactive_user(username="runs_other")
        TaskExecutor(task_group=self.task_group, user=self.other).save(user=self.user)

    def decisions(self, task):
        """{(reviewer, first name of the row, None for the whole task): decision}"""
        names = {str(row_id): name for row_id, name in IndividualDataSource.objects.filter(
            upload_id=task.json_ext["data_upload_id"]).values_list("id", "json_ext__first_name")}
        return {(decision.user.username, names.get(decision.record_id)): decision.decision
                for decision in TaskDecision.objects.filter(task=task, is_deleted=False)}

    def accepted(self, task, user):
        """The first names of the rows the task's votes of the reviewer accept."""
        task.refresh_from_db()
        return set(IndividualDataSource.objects.filter(
            id__in=task.business_status[str(user.id)]["ACCEPT"]).values_list("json_ext__first_name", flat=True))

    def assert_given_back(self, upload, task, written=()):
        self.assert_state(upload, task, Status.FAIL, Task.Status.ACCEPTED, written, APPROVE_AGAIN)

    def test_rows_rejected_the_second_time_in_a_flow_are_not_written(self):
        self.flow((self.task_group, None))
        for second in ({"REJECT": ["One", "Two"]}, {"ACCEPT": ["One"], "REJECT": ["Two"]}):
            with self.subTest(second=second):
                Individual.objects.filter(last_name="Uploaded").update(last_name="Before")
                upload, task = self.opened(PIPELINE, self.row("One"), self.row("Two"))
                with self.no_queue():
                    self.vote(task, ACCEPT=["One", "Two"])
                self.assert_given_back(upload, task)
                self.vote(task, **second)
                if self.queue:
                    self.run_next()
                self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, second.get("ACCEPT", []))
                expected = {(self.user.username, name): "REJECTED" for name in second["REJECT"]}
                expected.update({(self.user.username, name): "APPROVED" for name in second.get("ACCEPT", [])})
                self.assertEqual(self.decisions(task), expected)

    def test_a_last_step_that_needs_every_reviewer_asks_them_all_again(self):
        self.flow((self.task_group, "ALL"))
        upload, task = self.opened(PIPELINE, self.row("One"), self.row("Two"))
        self.vote(task, ACCEPT=["One", "Two"])
        with self.no_queue():
            self.vote(task, self.other, ACCEPT=["One", "Two"])
        self.assert_given_back(upload, task)
        self.vote(task, self.other, ACCEPT=["One", "Two"])
        self.assertEqual(self.queue, [])
        self.assert_given_back(upload, task)
        self.vote(task, ACCEPT=["One"], REJECT=["Two"])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One"])

    def test_the_votes_of_an_earlier_step_stay(self):
        last = TaskGroup(code="runs-last", completion_policy="ANY", json_ext={})
        last.save(user=self.user)
        TaskExecutor(task_group=last, user=self.other).save(user=self.user)
        self.flow((self.task_group, None), (last, None))
        upload, task = self.opened(PIPELINE, self.row("One"), self.row("Two"))
        self.vote(task, ACCEPT=["One"], REJECT=["Two"])
        with self.no_queue():
            self.vote(task, self.other, ACCEPT=["One"])
        self.assert_given_back(upload, task)
        first = {(self.user.username, "One"): "APPROVED", (self.user.username, "Two"): "REJECTED"}
        self.assertEqual(self.decisions(task), first)
        self.assertEqual((self.accepted(task, self.user), self.accepted(task, self.other)), ({"One"}, set()))
        self.vote(task, self.other, ACCEPT=["One", "Two"])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.COMPLETED, ["One"])

    def test_a_refusal_replaces_the_approvals_of_a_group_that_needs_every_reviewer(self):
        for policy, threshold in (("ALL", None), ("N", 2)):
            with self.subTest(policy=policy):
                TaskGroup.objects.filter(id=self.task_group.id).update(completion_policy=policy, threshold=threshold)
                upload, task = self.opened(PIPELINE, self.row("One"))
                self.approve_whole(task)
                with self.no_queue():
                    self.resolve(task, "APPROVED", self.other)
                self.assert_given_back(upload, task)
                self.assertEqual((task.business_status, self.decisions(task)), ({}, {}))
                self.resolve(task, "FAILED", self.other)
                task.refresh_from_db()
                self.assertEqual(task.status, Task.Status.FAILED)
                self.assertEqual(self.decisions(task), {(self.other.username, None): "FAILED"})
                self.assertEqual((self.written(upload), self.queue), ({}, []))

    def test_the_vote_of_another_reviewer_on_a_written_row_stays(self):
        upload, task = self.opened(PIPELINE, self.row("One"), self.row("Two"))
        self.vote(task, ACCEPT=["One"])
        self.run_next()
        with self.no_queue():
            self.vote(task, self.other, ACCEPT=["One", "Two"])
        self.assert_given_back(upload, task, ["One"])
        self.assertEqual(self.decisions(task), {(self.user.username, "One"): "APPROVED"})
        self.assertEqual((self.accepted(task, self.user), self.accepted(task, self.other)), ({"One"}, set()))
        self.vote(task, self.other, ACCEPT=["Two"])
        self.run_next()
        self.assert_state(upload, task, Status.SUCCESS, Task.Status.ACCEPTED, ["One", "Two"])

    def test_a_vote_taken_back_keeps_its_history(self):
        _, task = self.opened(PIPELINE, self.row("One"))
        with self.no_queue():
            self.vote(task, ACCEPT=["One"])
        decision = TaskDecision.objects.get(task=task)
        self.assertEqual((decision.is_deleted, decision.version), (True, 2))
        self.assertEqual(list(decision.history.order_by("history_date").values_list("decision", "is_deleted")),
                         [("APPROVED", False), ("APPROVED", True)])

    def test_a_second_file_with_a_unique_value_of_a_file_to_approve_again_is_flagged(self):
        schema = json.dumps({"properties": {"national_id": {"type": "string", "uniqueness": True}}})
        with mock.patch.object(IndividualConfig, "individual_schema", schema):
            first, task = self.opened(PIPELINE, self.row("One", national_id="N-1"))
            with self.no_queue():
                self.approve_whole(task)
            self.assert_given_back(first, task)
            second = self.upload(self.row("One", national_id="N-1"), workflow=PIPELINE)
            row, = self.rows(second.id, ["One"])
            self.assertEqual(import_pipeline.find_duplicates(second.id), {row.id: [{
                "field_name": "national_id",
                "note": "'national_id' Field value 'N-1' is pending in another upload"}]})
            self.approve_whole(task)
            self.run_next(failing_chunk=1)
            self.assertEqual(import_pipeline.find_duplicates(second.id), {})
