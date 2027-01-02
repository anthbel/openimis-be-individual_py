"""The members of a household whose rows are accepted in several votes, once its household approvals are given."""
import threading
import time
from itertools import product
from unittest import mock

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from core.test_helpers import create_test_interactive_user
from individual.apps import IndividualConfig
from individual.models import (
    Group, GroupDataSource, GroupIndividual, Individual, IndividualDataSource, IndividualDataSourceUpload,
    IndividualDataUploadRecords,
)
from individual.services import GroupIndividualService, GroupService
from individual.signals.on_validation_import_valid_items import BaseGroupColumnAggregationClass, written_whole
from individual.tests.test_upload_run_states import PIPELINE, SQL, UPDATE, RunFixtures
from individual.tests.test_upload_written_whole import REFUSAL
from tasks_management.apps import TasksManagementConfig
from tasks_management.models import Task
from tasks_management.services import TaskService

NAMES = ("One", "Two", "Three")
Role = GroupIndividual.Role
PRIMARY = GroupIndividual.RecipientType.PRIMARY


class HouseholdFixtures(RunFixtures):
    def setUp(self):
        super().setUp()
        self.group_approval(True).start()

    def household_tasks(self, upload):
        return list(Task.objects.filter(
            business_event=IndividualConfig.validation_import_group_valid_items,
            json_ext__data_upload_id=str(upload.id)).order_by("date_created"))

    def approve_households(self, upload, last_first=False):
        tasks = self.household_tasks(upload)
        for task in reversed(tasks) if last_first else tasks:
            self.assertTrue(self.approve_whole(task)["success"])
            task.refresh_from_db()
            self.assertEqual(task.status, Task.Status.COMPLETED, task.json_ext)

    def file_rows(self, workflow, code, names=NAMES, roles=None):
        """Rows of new persons, or of stored ones when ``workflow`` updates them."""
        roles = roles or ["SON"] * len(names)
        return [self.row(self.person(name) if workflow == UPDATE else name, code, role)
                for name, role in zip(names, roles)]

    def voted(self, workflow, code, names=NAMES, roles=None):
        """An upload whose rows are accepted in one vote each; its household tasks are open."""
        upload, task = self.opened(workflow, *self.file_rows(workflow, code, names, roles))
        for name in names:
            self.vote(task, ACCEPT=[name])
        self.assertEqual(len(self.household_tasks(upload)), len(names))
        return upload

    def stored_household(self, code):
        household = Group(code=code, json_ext={})
        household.save(user=self.user)
        GroupIndividual(group=household, individual=self.person("Head"), role="HEAD").save(user=self.user)
        return household

    def household_rows(self, upload, *first_names):
        """The staged household rows that list the persons of these rows of the upload."""
        persons = IndividualDataSource.objects.filter(
            upload=upload, json_ext__first_name__in=first_names).values_list("individual_id", flat=True)
        return GroupDataSource.objects.filter(upload=upload, id__in=[
            row.id for row in GroupDataSource.objects.filter(upload=upload)
            if {data["individual_id"] for data in row.json_ext["individuals_data"]} & set(map(str, persons))])

    def assert_members(self, code, *first_names, ended=()):
        """One live household has the code; each person has one membership in it, live unless ``ended``."""
        self.assertEqual(Group.objects.filter(code=code, is_deleted=False).count(), 1)
        memberships = GroupIndividual.objects.filter(group__code=code).values_list(
            "individual__first_name", "is_deleted")
        self.assertEqual(sorted(memberships), sorted(
            [(name, False) for name in first_names] + [(name, True) for name in ended]))

    def places(self, code):
        return {name: (role, recipient) for name, role, recipient in GroupIndividual.objects.filter(
            group__code=code, is_deleted=False).values_list("individual__first_name", "role", "recipient_type")}


class SeveralVotesTest(HouseholdFixtures, TestCase):
    """Each row accepted in its own vote, or one vote and then the whole file, before any household approval."""

    def each_way(self, check):
        """``check(workflow, code, last_first)``: the order the household approvals are given in."""
        for workflow, last_first in product((UPDATE, SQL, PIPELINE), (False, True)):
            with self.subTest(workflow=workflow, last_first=last_first):
                check(workflow, f"VOTES-{workflow[7:11]}-{last_first}", last_first)

    def test_persons_accepted_one_by_one_join_the_stored_household(self):
        def check(workflow, code, last_first):
            household = self.stored_household(code)
            upload = self.voted(workflow, code)
            rows = GroupDataSource.objects.filter(upload=upload).order_by("date_created").values_list(
                "json_ext", flat=True)
            shown = list(rows)
            self.assertEqual([(set(row), row["id"], row["code"], len(row["individuals_data"])) for row in shown],
                             [({"id", "code", "individuals_data"}, str(household.id), code, 2)] * 3)
            self.approve_households(upload, last_first)
            self.assert_members(code, "Head", *NAMES)
            self.assertEqual(list(rows.all()), shown)

        self.each_way(check)

    def test_persons_accepted_one_by_one_make_one_new_household(self):
        def check(workflow, code, last_first):
            upload = self.voted(workflow, code)
            self.approve_households(upload, last_first)
            self.assert_members(code, *NAMES)
            household = Group.objects.get(code=code)
            self.assertEqual(set(household.json_ext["members"].values()), {f"{name} Uploaded" for name in NAMES})
            self.assertEqual(set(GroupDataSource.objects.filter(upload=upload).values_list("group_id", flat=True)),
                             {household.id})

        self.each_way(check)

    def test_one_vote_then_the_whole_file(self):
        def check(workflow, code, last_first):
            self.stored_household(code)
            upload, task = self.opened(workflow, *self.file_rows(workflow, code))
            self.vote(task, ACCEPT=["One"])
            self.approve_whole(task)
            self.approve_households(upload, last_first)
            self.assert_members(code, "Head", *NAMES)

        self.each_way(check)

    def test_the_household_approvals_are_given_row_by_row(self):
        def check(workflow, code, last_first):
            self.stored_household(code)
            upload = self.voted(workflow, code)
            new = self.voted(workflow, f"{code}-N")
            for voted in (upload, new):
                task = self.household_tasks(voted)[0]
                for name in reversed(NAMES) if last_first else NAMES:
                    row, = self.household_rows(voted, name)
                    self.assertTrue(self.resolve(task, {"ACCEPT": [str(row.id)]})["success"])
            self.assert_members(code, "Head", *NAMES)
            self.assert_members(f"{code}-N", *NAMES)

        self.each_way(check)

    def test_a_household_approval_between_two_votes(self):
        def check(workflow, code, last_first):
            self.stored_household(code)
            upload, task = self.opened(
                workflow, *self.file_rows(workflow, code, NAMES[:2]), *self.file_rows(workflow, f"{code}-N", ["Three"]),
                *self.file_rows(workflow, f"{code}-N", ["Four"]))
            for names in (["One", "Three"], ["Two", "Four"]):
                self.vote(task, ACCEPT=names)
                self.approve_whole(self.household_tasks(upload)[-1])
            self.assert_members(code, "Head", "One", "Two")
            self.assert_members(f"{code}-N", "Three", "Four")

        self.each_way(check)

    def test_a_household_code_that_is_a_number(self):
        upload = self.voted(PIPELINE, 7042)
        self.approve_households(upload)
        self.assert_members("7042", *NAMES)

    def test_the_head_and_the_recipient_are_those_of_one_vote(self):
        roles = ["SON", "DAUGHTER", "HEAD"]
        for votes in (False, True):
            code = f"VOTES-ROLES-{votes}"
            with self.subTest(votes=votes):
                if votes:
                    upload = self.voted(PIPELINE, code, roles=roles)
                else:
                    upload, task = self.opened(PIPELINE, *self.file_rows(PIPELINE, code, roles=roles))
                    self.approve_whole(task)
                self.approve_households(upload)
                self.assertEqual(self.places(code), {
                    "One": (Role.SON, None), "Two": (Role.DAUGHTER, None), "Three": (Role.HEAD, PRIMARY)})

    def test_the_head_and_the_recipient_of_a_stored_household_stay(self):
        code = "VOTES-KEEP"
        self.stored_household(code)
        before = self.places(code)
        self.assertEqual(before, {"Head": (Role.HEAD, PRIMARY)})
        self.approve_households(self.voted(PIPELINE, code))
        self.assertEqual(self.places(code), {**before, **dict.fromkeys(NAMES, (Role.SON, None))})


class ChangedMeanwhileTest(HouseholdFixtures, TestCase):
    """A household changed by hand between the vote and the household approval."""

    def member(self, household, first_name):
        person = self.person(first_name)
        result = GroupIndividualService(self.user).create(
            {"group_id": household.id, "individual_id": person.id, "role": "SON"})
        self.assertTrue(result["success"], result)
        return person

    def membership(self, household, first_name):
        return GroupIndividual.objects.get(group=household, individual__first_name=first_name, is_deleted=False)

    def test_a_member_added_by_hand_stays(self):
        for workflow in (UPDATE, SQL, PIPELINE):
            with self.subTest(workflow=workflow):
                code = f"HAND-{workflow[7:11]}"
                household = self.stored_household(code)
                upload = self.voted(workflow, code, NAMES[:1])
                self.member(household, "ByHand")
                self.approve_households(upload)
                self.assert_members(code, "Head", "ByHand", "One")

    def test_a_member_removed_or_moved_by_hand_is_not_put_back(self):
        household, other = self.stored_household("HAND-FROM"), self.stored_household("HAND-TO")
        self.member(household, "Removed")
        self.member(household, "Moved")
        upload = self.voted(PIPELINE, "HAND-FROM", NAMES[:2])
        service = GroupIndividualService(self.user)
        self.assertTrue(service.delete({"id": self.membership(household, "Removed").id})["success"])
        self.assertTrue(service.update(
            {"id": self.membership(household, "Moved").id, "group_id": str(other.id)})["success"])
        self.approve_households(upload)
        self.assert_members("HAND-FROM", "Head", "One", "Two", ended=["Removed", "Moved"])
        self.assert_members("HAND-TO", "Head", "Moved")

    def test_a_person_of_the_file_added_by_hand_has_one_membership(self):
        household = self.stored_household("HAND-SAME")
        upload = self.voted(UPDATE, "HAND-SAME", NAMES[:2])
        person = IndividualDataSource.objects.get(upload=upload, json_ext__first_name="One").individual
        result = GroupIndividualService(self.user).create(
            {"group_id": household.id, "individual_id": person.id, "role": "GRANDSON"})
        self.assertTrue(result["success"], result)
        self.approve_households(upload)
        self.assert_members("HAND-SAME", "Head", "One", "Two")
        self.assertEqual(self.places("HAND-SAME")["One"], (Role.GRANDSON, None))

    def test_a_new_code_joins_the_household_created_with_it_meanwhile(self):
        upload = self.voted(PIPELINE, "HAND-NEW", NAMES[:2])
        self.stored_household("HAND-NEW")
        self.approve_households(upload)
        self.assert_members("HAND-NEW", "Head", "One", "Two")

    def test_two_files_with_the_same_new_code_make_one_household(self):
        first, second = self.voted(PIPELINE, "HAND-TWO", NAMES[:1]), self.voted(PIPELINE, "HAND-TWO", NAMES[1:])
        self.approve_households(second)
        self.approve_households(first)
        self.assert_members("HAND-TWO", *NAMES)

    def test_the_persons_of_the_file_make_a_new_household_when_theirs_was_deleted(self):
        household = self.stored_household("HAND-GONE")
        self.member(household, "Before")
        upload = self.voted(PIPELINE, "HAND-GONE", NAMES[:2])
        self.assertTrue(GroupService(self.user).delete({"id": household.id})["success"])
        self.approve_households(upload)
        self.assertEqual(GroupIndividual.objects.filter(group=household, is_deleted=False).count(), 0)
        live = Group.objects.get(code="HAND-GONE", is_deleted=False)
        self.assertEqual(set(live.json_ext["members"].values()), {"One Uploaded", "Two Uploaded"})

    def test_a_code_that_a_deleted_household_had_names_the_live_one(self):
        deleted = self.stored_household("HAND-CODE")
        self.assertTrue(GroupService(self.user).delete({"id": deleted.id})["success"])
        household = self.stored_household("HAND-CODE")
        for name in NAMES:
            upload = self.voted(PIPELINE, "HAND-CODE", [name])
            self.assertEqual([call["households"]["HAND-CODE"] for call in self.calls], [str(household.id)] * 2)
            self.approve_households(upload)
            self.calls.clear()
        self.assertEqual(set(household.groupindividuals.filter(is_deleted=False).values_list(
            "individual__first_name", flat=True)), {"Head", *NAMES})
        self.assertFalse(deleted.groupindividuals.filter(is_deleted=False).exists())


class RejectedHouseholdTest(HouseholdFixtures, TestCase):
    """A rejected household approval writes none of its rows, whatever is decided on the others."""

    def assert_only_two_joined(self, upload, code):
        self.approve_households_still_open(upload)
        self.assert_members(code, "Head", "Two")
        self.assertEqual(set(IndividualDataSource.objects.filter(upload=upload).values_list(
            "individual__first_name", flat=True)), {"One", "Two"})

    def approve_households_still_open(self, upload):
        for task in self.household_tasks(upload):
            if task.status in (Task.Status.RECEIVED, Task.Status.ACCEPTED):
                self.assertTrue(self.approve_whole(task)["success"])

    def test_rejected_as_a_whole(self):
        for workflow in (UPDATE, SQL, PIPELINE):
            with self.subTest(workflow=workflow):
                code = f"REJECT-{workflow[7:11]}"
                self.stored_household(code)
                upload = self.voted(workflow, code, NAMES[:2])
                first, _ = self.household_tasks(upload)
                self.resolve(first, "FAILED")
                self.assert_only_two_joined(upload, code)
                first.refresh_from_db()
                self.assertEqual(first.status, Task.Status.FAILED)
                self.assertNotIn("completion_error", first.json_ext)

    def test_the_last_one_rejected_as_a_whole_leaves_the_rows_of_the_first(self):
        self.stored_household("REJECT-LAST")
        upload = self.voted(PIPELINE, "REJECT-LAST", ("Two", "One"))
        self.resolve(self.household_tasks(upload)[1], "FAILED")
        self.assert_only_two_joined(upload, "REJECT-LAST")

    def test_rejected_by_row(self):
        self.stored_household("REJECT-ROW")
        upload = self.voted(PIPELINE, "REJECT-ROW", NAMES[:2])
        row, = self.household_rows(upload, "One")
        self.resolve(self.household_tasks(upload)[0], {"REJECT": [str(row.id)]})
        self.assert_only_two_joined(upload, "REJECT-ROW")

    def test_the_rows_of_an_approval_stopped_by_an_error_are_written_by_the_next(self):
        self.stored_household("REJECT-ERR")
        upload = self.voted(PIPELINE, "REJECT-ERR", NAMES[:2])
        first, _ = self.household_tasks(upload)
        with mock.patch.object(GroupService, "update", side_effect=RuntimeError("worker out of memory")):
            self.approve_whole(first)
        first.refresh_from_db()
        self.assertEqual(first.status, Task.Status.FAILED)
        self.approve_households_still_open(upload)
        self.assert_members("REJECT-ERR", "Head", "One", "Two")


class RefusedHouseholdTest(HouseholdFixtures, TestCase):
    def test_a_refused_household_is_reported_on_each_of_its_rows_and_the_others_go_on(self):
        upload, task = self.opened(PIPELINE, *self.file_rows(PIPELINE, "REFUSED-A", NAMES[:2]),
                                   *self.file_rows(PIPELINE, "REFUSED-B", NAMES[2:]))
        for name in NAMES:
            self.vote(task, ACCEPT=[name])
        create = GroupService.create

        def refuse_one(service, obj_data):
            if obj_data["code"] == "REFUSED-A":
                return {"success": False, "message": "Failed to create Group", "detail": "refused"}
            return create(service, obj_data)

        with mock.patch.object(GroupService, "create", refuse_one):
            self.approve_households(upload)
        reasons = {row.json_ext["code"] + str(number): (row.validations or {}).get("group_step")
                   for number, row in enumerate(GroupDataSource.objects.filter(upload=upload).order_by("date_created"))}
        self.assertEqual(reasons, {"REFUSED-A0": "refused", "REFUSED-A1": "refused", "REFUSED-B2": None})
        self.assert_members("REFUSED-B", "Three")
        self.assertFalse(Group.objects.filter(code="REFUSED-A").exists())

    def test_the_receivers_are_asked_with_the_rows_of_every_vote(self):
        household = self.stored_household("REFUSED-ASK")
        upload = self.voted(PIPELINE, "REFUSED-ASK", NAMES[:2])
        self.calls.clear()
        self.refuse = lambda call: True
        self.approve_whole(self.household_tasks(upload)[0])
        call, = self.calls
        self.assertEqual(call["households"], {"REFUSED-ASK": str(household.id)})
        self.assertEqual(len(call["persons"]), 3)
        upload = IndividualDataSourceUpload.objects.get(id=upload.id)
        self.assertEqual((upload.status, upload.error["group_step"]),
                         (IndividualDataSourceUpload.Status.FAIL, REFUSAL))
        self.assert_members("REFUSED-ASK", "Head")


class OpenTaskTest(HouseholdFixtures, TestCase):
    """Household tasks whose rows list every member the household had on the day of the vote."""

    def stored_rows(self, upload, code, household, *votes):
        """One row and one task per vote, as a list of ids with the persons accepted first."""
        upload.status = IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION
        upload.save(user=self.user)
        record = upload.individualdatauploadrecords_set.get()
        for persons, members in votes:
            data = [{"individual_id": str(person.id), "role": "SON", "recipient_type": None} for person in persons]
            data += [{"individual_id": str(person.id), "role": None, "recipient_type": None} for person in members]
            GroupDataSource(upload=upload, json_ext={
                "individuals_data": data, "code": code, **({"id": str(household.id)} if household else {}),
            }).save(user=self.user)
            self.assertTrue(TaskService(self.user).create({
                "source": "import_group_valid_items", "entity": record, "status": Task.Status.RECEIVED,
                "executor_action_event": TasksManagementConfig.default_executor_event,
                "business_event": IndividualConfig.validation_import_group_valid_items,
                "json_ext": {"data_upload_id": str(upload.id)},
            })["success"])

    def written_upload(self, code, *persons):
        upload = self.upload(*(self.row(person, code) for person in persons))
        for person in persons:
            IndividualDataSource.objects.filter(upload=upload, json_ext__ID=str(person.id)).update(individual=person)
        return upload

    def test_of_a_stored_household(self):
        for last_first in (False, True):
            with self.subTest(last_first=last_first):
                code = f"OPEN-{last_first}"
                household = self.stored_household(code)
                head, gone = household.groupindividuals.get().individual, self.person("Gone")
                membership = GroupIndividual(group=household, individual=gone, role="SON")
                membership.save(user=self.user)
                persons = [self.person(name) for name in NAMES]
                upload = self.written_upload(code, *persons)
                self.stored_rows(upload, code, household, *(([person], [head, gone]) for person in persons))
                membership.delete(user=self.user)
                GroupIndividual(group=household, individual=self.person("ByHand"), role="SON").save(user=self.user)
                self.approve_households(upload, last_first)
                self.assert_members(code, "Head", "ByHand", *NAMES, ended=["Gone"])

    def test_of_a_new_household(self):
        persons = [self.person(name) for name in NAMES]
        upload = self.written_upload("OPEN-NEW", *persons)
        self.stored_rows(upload, "OPEN-NEW", None, *(([person], []) for person in persons))
        self.approve_households(upload)
        self.assert_members("OPEN-NEW", *NAMES)


class ChangedAtTheSameMomentTest(TransactionTestCase):
    """Committed rows, removed on teardown in place of a flush."""

    CODE, WAIT_SECONDS = "IND-HOUSEHOLD-HELD", 10

    def setUp(self):
        self.user = create_test_interactive_user(username="ind_household_held")
        self.household = Group(code=self.CODE, json_ext={})
        self.household.save(user=self.user)
        self.head, self.accepted, self.by_hand = (self.person(name) for name in ("Head", "Accepted", "ByHand"))
        GroupIndividual(group=self.household, individual=self.head, role="HEAD").save(user=self.user)
        self.upload = IndividualDataSourceUpload(source_name=self.CODE, source_type="test")
        self.upload.save(user=self.user)
        IndividualDataUploadRecords(data_upload=self.upload, workflow="test").save(user=self.user)
        listed = [{"individual_id": str(person.id), "role": None, "recipient_type": None}
                  for person in (self.accepted, self.head)]
        GroupDataSource(upload=self.upload, json_ext={
            "id": str(self.household.id), "code": self.CODE, "individuals_data": listed}).save(user=self.user)

    def person(self, first_name):
        person = Individual(first_name=first_name, last_name=self.CODE, dob="1990-01-01")
        person.save(user=self.user)
        return person

    def _fixture_teardown(self):
        for model, rows in (
            (GroupIndividual, {"group__code": self.CODE}), (GroupDataSource, {"upload__source_name": self.CODE}),
            (IndividualDataUploadRecords, {"data_upload__source_name": self.CODE}),
            (IndividualDataSourceUpload, {"source_name": self.CODE}), (Group, {"code": self.CODE}),
            (Individual, {"last_name": self.CODE}),
        ):
            ids = list(model.objects.filter(**rows).values_list("id", flat=True))
            model.history.model.objects.filter(id__in=ids).delete()
            model.objects.filter(id__in=ids).delete()

    def add_by_hand(self, waiting_pid, holding):
        """Adds a member, and commits once the connection ``waiting_pid`` waits for a lock."""
        try:
            with transaction.atomic():
                Group.objects.select_for_update().get(id=self.household.id)
                GroupIndividual(group=self.household, individual=self.by_hand, role="SON").save(user=self.user)
                holding.set()
                end = time.monotonic() + self.WAIT_SECONDS
                with connection.cursor() as cursor:
                    while time.monotonic() < end and not self.waited:
                        cursor.execute("SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted", [waiting_pid])
                        self.waited = cursor.fetchone()[0] > 0
                        time.sleep(0.05)
        finally:
            connections.close_all()

    def test_a_member_added_while_the_approval_waits_for_the_household_stays(self):
        self.waited, holding = False, threading.Event()
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid = cursor.fetchone()[0]
        thread = threading.Thread(target=self.add_by_hand, args=(pid, holding))
        thread.start()
        self.assertTrue(holding.wait(self.WAIT_SECONDS))
        with written_whole(self.upload.id, self.user):
            BaseGroupColumnAggregationClass.group_data_sources_into_entities(self.upload.id, self.user)
        thread.join(self.WAIT_SECONDS)
        self.assertTrue(self.waited)
        self.assertEqual(
            sorted(self.household.groupindividuals.values_list("individual__first_name", "is_deleted")),
            [("Accepted", False), ("ByHand", False), ("Head", False)])
