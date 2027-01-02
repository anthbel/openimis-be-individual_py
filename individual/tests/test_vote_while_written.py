"""A vote on an upload that an import writes is refused at once, records nothing, and can be given again."""
import threading
from contextlib import contextmanager
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TransactionTestCase

from core.test_helpers import create_test_interactive_user
from individual.apps import IndividualConfig
from individual.import_pipeline import PIPELINE_IMPORT_WORKFLOW
from individual.models import IndividualDataSource, IndividualDataSourceUpload, IndividualDataUploadRecords
from individual.services import IndividualTaskCreatorService
from individual.signals.on_validation_import_valid_items import written_whole
from individual.tasks import import_rows_task
from tasks_management.models import Task, TaskDecision, TaskExecutor, TaskGroup
from tasks_management.services import TaskService

WAIT_SECONDS = 10
GROUP = "IND-VOTE-WRITTEN"
REFUSED = ("The vote was not recorded: an import of the same file, or another vote on it, is running. "
           "Give it again once that has ended.")


class VoteWhileWrittenTest(TransactionTestCase):
    """Committed rows, removed on teardown in place of a flush."""

    def setUp(self):
        self.user = create_test_interactive_user(username="ind_vote_written")
        self.group = TaskGroup(code=GROUP, completion_policy="ANY", json_ext={"task_sources": ["import_valid_items"]})
        self.group.save(user=self.user)
        TaskExecutor(task_group=self.group, user=self.user).save(user=self.user)
        self.queue = []
        mock.patch.object(import_rows_task, "delay", lambda *arguments: self.queue.append(arguments)).start()
        mock.patch.object(IndividualConfig, "individual_import_pipeline_executor", "celery").start()
        self.addCleanup(mock.patch.stopall)
        self.upload, self.task, self.row = self.opened()

    def opened(self):
        upload = IndividualDataSourceUpload(source_name=GROUP, source_type="test")
        upload.save(user=self.user)
        IndividualDataUploadRecords(data_upload=upload, workflow=PIPELINE_IMPORT_WORKFLOW).save(user=self.user)
        row = IndividualDataSource(upload=upload, validations={"validation_errors": []}, json_ext={
            "first_name": "One", "last_name": "Written", "dob": "1990-01-01"})
        row.save(user=self.user)
        IndividualTaskCreatorService(self.user).create_task_with_importing_valid_items(upload.id)
        return upload, Task.objects.get(json_ext__data_upload_id=str(upload.id)), row

    def _fixture_teardown(self):
        uploads = list(IndividualDataSourceUpload.objects.filter(source_name=GROUP).values_list("id", flat=True))
        groups = list(TaskGroup.objects.filter(code=GROUP).values_list("id", flat=True))
        tasks = list(Task.objects.filter(task_group_id__in=groups).values_list("id", flat=True))
        for model, rows in (
            (TaskDecision, {"task_id__in": tasks}), (Task, {"id__in": tasks}),
            (TaskExecutor, {"task_group_id__in": groups}), (TaskGroup, {"id__in": groups}),
            (IndividualDataSource, {"upload_id__in": uploads}),
            (IndividualDataUploadRecords, {"data_upload_id__in": uploads}),
            (IndividualDataSourceUpload, {"id__in": uploads}),
        ):
            model.history.model.objects.filter(**rows).delete()
            model.objects.filter(**rows).delete()

    @contextmanager
    def being_written(self):
        """Another connection writes the upload, as an import does, until the end of the block."""
        holding, release = threading.Event(), threading.Event()

        def write():
            try:
                with written_whole(self.upload.id, self.user):
                    holding.set()
                    release.wait(WAIT_SECONDS)
            finally:
                connections.close_all()

        thread = threading.Thread(target=write)
        thread.start()
        try:
            self.assertTrue(holding.wait(WAIT_SECONDS))
            yield
        finally:
            release.set()
            thread.join(WAIT_SECONDS)

    def resolve(self, task, verdict):
        return TaskService(self.user).resolve_task(
            {"id": str(task.id), "business_status": {str(self.user.id): verdict}})

    def state(self):
        self.task.refresh_from_db()
        return (self.task.status, self.task.business_status, TaskDecision.objects.filter(task=self.task).count(),
                IndividualDataSourceUpload.objects.get(id=self.upload.id).status,
                IndividualDataSource.objects.get(id=self.row.id).is_deleted, len(self.queue))

    def test_a_vote_or_an_approval_is_refused_and_records_nothing(self):
        before = self.state()
        events = (IndividualConfig.validation_import_valid_items, IndividualConfig.validation_upload_valid_items,
                  IndividualConfig.validation_import_group_valid_items)
        with self.being_written():
            for event in events:
                Task.objects.filter(id=self.task.id).update(business_event=event)
                for verdict in ("APPROVED", "FAILED", {"ACCEPT": [str(self.row.id)]}, {"REJECT": [str(self.row.id)]}):
                    with self.subTest(event=event, verdict=verdict):
                        with self.assertRaises(ValidationError) as refused:
                            self.resolve(self.task, verdict)
                        self.assertEqual(refused.exception.messages, [REFUSED])
                        self.assertEqual(self.state(), before)

    def test_a_refused_approval_is_given_again_once_the_import_ended(self):
        with self.being_written(), self.assertRaises(ValidationError):
            self.resolve(self.task, "APPROVED")
        self.assertTrue(self.resolve(self.task, "APPROVED")["success"])
        self.assertEqual(self.queue, [(str(self.upload.id), str(self.user.id), None)])
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, Task.Status.COMPLETED)

    def test_a_vote_on_another_upload_is_taken(self):
        other, task, _ = self.opened()
        with self.being_written():
            self.assertTrue(self.resolve(task, "APPROVED")["success"])
        self.assertEqual([arguments[0] for arguments in self.queue], [str(other.id)])

    def test_a_closed_task_keeps_its_own_refusal(self):
        self.assertTrue(self.resolve(self.task, "APPROVED")["success"])
        with self.being_written():
            result = self.resolve(self.task, "APPROVED")
        self.assertIn("updating_completed_task", result["detail"])
