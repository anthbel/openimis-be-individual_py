"""Moving a person to another household (``GroupIndividualService.update`` with another ``group_id``,
``CreateGroupAndMoveIndividualService``) is written whole or not at all."""
import json
import uuid
from contextlib import contextmanager
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from core.models import MutationLog
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.signals import REGISTERED_SERVICE_SIGNALS
from core.test_helpers import LogInHelper, create_right_only_user
from individual.apps import IndividualConfig
from individual.models import Group, GroupIndividual, Individual
from individual.services import CreateGroupAndMoveIndividualService, GroupIndividualService
from location.test_helpers import create_test_village
from tasks_management.models import Task
from tasks_management.services import TaskService

Role, RecipientType = GroupIndividual.Role, GroupIndividual.RecipientType
REFUSED = "refused by a receiver"


@contextmanager
def refused_by_a_receiver(signal_name):
    """A receiver bound before the service call ``signal_name`` refuses it by raising."""
    def receiver(**kwargs):
        raise ValidationError(REFUSED)

    signal = REGISTERED_SERVICE_SIGNALS[signal_name].before_service_signal
    signal.connect(receiver, weak=False)
    try:
        yield
    finally:
        signal.disconnect(receiver)


class MoveFixtures:
    def build_move_fixtures(self):
        self.user = LogInHelper().get_or_create_user_api()
        self.left, self.joined = self.household("MV-LEFT"), self.household("MV-JOINED")
        self.head = self.member(self.left, "Head", Role.HEAD)
        self.son = self.member(self.left, "Son", Role.SON, RecipientType.SECONDARY, {"since": "2020"})

    def household(self, code):
        group = Group(code=code)
        group.save(user=self.user)
        return group

    def member(self, group, name, role=None, recipient_type=None, json_ext=None):
        person = Individual(first_name=name, last_name="Move", dob="1990-01-01")
        person.save(user=self.user)
        membership = GroupIndividual(group=group, individual=person, role=role, recipient_type=recipient_type,
                                     json_ext=json_ext or {})
        membership.save(user=self.user)
        return membership

    @staticmethod
    def live(person_id):
        """The live memberships of the person."""
        return list(GroupIndividual.objects.filter(individual_id=person_id, is_deleted=False))

    @staticmethod
    def places(group):
        """{person's first name: (role, recipient type)} of the live members."""
        return {row.individual.first_name: (row.role, row.recipient_type)
                for row in GroupIndividual.objects.filter(group=group, is_deleted=False)}

    @staticmethod
    def written():
        """What a refused move leaves as it was."""
        return (set(GroupIndividual.objects.values_list("id", "group_id", "role", "recipient_type", "is_deleted")),
                set(Group.objects.values_list("id", "version", "is_deleted")))


class MembershipMoveTest(TestCase, MoveFixtures):
    def setUp(self):
        super().setUp()
        self.build_move_fixtures()
        self.service = GroupIndividualService(self.user)

    def move(self, membership, **fields):
        return self.service.update({"id": str(membership.id), "group_id": str(self.joined.id), **fields})

    def test_the_new_membership_keeps_what_the_former_one_held(self):
        result = self.move(self.son)
        self.assertTrue(result["success"], result)
        membership, = self.live(self.son.individual_id)
        self.assertEqual(str(membership.id), result["data"]["id"])
        self.assertEqual(
            (membership.group_id, membership.role, membership.recipient_type, membership.json_ext),
            (self.joined.id, Role.SON, RecipientType.PRIMARY, {"since": "2020"}))
        self.assertEqual(self.places(self.left), {"Head": (Role.HEAD, RecipientType.PRIMARY)})

    def test_a_secondary_recipient_stays_one_in_a_household_with_a_primary_recipient(self):
        self.member(self.joined, "Host", Role.HEAD)
        self.assertTrue(self.move(self.son)["success"])
        self.assertEqual(self.places(self.joined), {
            "Host": (Role.HEAD, RecipientType.PRIMARY), "Son": (Role.SON, RecipientType.SECONDARY)})

    def test_the_call_changes_the_role_and_the_recipient_type(self):
        self.member(self.joined, "Host", Role.HEAD)
        result = self.move(self.son, individual_id=str(self.son.individual_id), role="BROTHER", recipient_type=None)
        self.assertTrue(result["success"], result)
        self.assertEqual(self.places(self.joined)["Son"], (Role.BROTHER, None))

    def test_a_head_keeps_the_places_no_one_holds_in_the_household_joined(self):
        self.assertTrue(self.move(self.head)["success"])
        self.assertEqual(self.places(self.joined), {"Head": (Role.HEAD, RecipientType.PRIMARY)})

    def test_a_head_leaves_the_head_and_primary_recipient_of_the_household_joined_in_place(self):
        self.member(self.joined, "Host", Role.HEAD)
        for name, given in (("left out", {}), ("sent as read", {"role": "HEAD", "recipient_type": "PRIMARY"})):
            with self.subTest(name):
                newcomer = self.member(self.household(f"MV {name}"), name, Role.HEAD)
                result = self.move(newcomer, **given)
                self.assertTrue(result["success"], result)
                places = self.places(self.joined)
                self.assertEqual(places["Host"], (Role.HEAD, RecipientType.PRIMARY))
                self.assertEqual(places[name], (None, None))

    def test_a_role_changed_to_head_by_the_call_replaces_the_head(self):
        self.member(self.joined, "Host", Role.HEAD)
        self.assertTrue(self.move(self.son, role="HEAD")["success"])
        places = self.places(self.joined)
        self.assertEqual((places["Son"][0], places["Host"][0]), (Role.HEAD, None))

    def test_an_update_without_a_household_keeps_it(self):
        for name, group in (("left out", {}), ("null", {"group_id": None})):
            with self.subTest(name):
                role = Role.BROTHER if group else Role.GRANDSON
                result = self.service.update({"id": str(self.son.id), "role": role, **group})
                self.assertTrue(result["success"], result)
                membership, = self.live(self.son.individual_id)
                self.assertEqual((membership.id, membership.group_id, membership.role),
                                 (self.son.id, self.left.id, role))

    def test_an_update_without_a_household_is_sent_to_approval(self):
        result = self.service.create_update_task({"id": str(self.son.id), "role": "BROTHER"})
        self.assertTrue(result["success"], result)
        TaskService(self.user).complete_task({"id": result["data"]["id"]})
        membership, = self.live(self.son.individual_id)
        self.assertEqual((membership.id, membership.group_id, membership.role),
                         (self.son.id, self.left.id, Role.BROTHER))

    def test_a_move_refused_at_either_step_changes_nothing_and_answers_the_error(self):
        before = self.written()
        for signal_name in ("groupindividual_service.create", "groupindividual_service.delete"):
            with self.subTest(signal_name), refused_by_a_receiver(signal_name):
                result = self.move(self.son)
                self.assertFalse(result["success"], result)
                self.assertIn(REFUSED, result["detail"])
                self.assertEqual(self.written(), before)

    def test_a_step_answering_a_failure_changes_nothing_and_answers_the_error(self):
        before = self.written()
        failure = {"success": False, "message": "Failed", "detail": "no longer visible", "data": ""}
        for method in ("create", "delete"):
            with self.subTest(method), mock.patch.object(GroupIndividualService, method, return_value=failure):
                self.assertFalse(self.move(self.son)["success"])
                self.assertEqual(self.written(), before)

    def test_a_move_locks_the_membership_it_ends(self):
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(self.move(self.son)["success"])
        statements = [query["sql"] for query in queries]
        locked = next(index for index, sql in enumerate(statements)
                      if "FOR UPDATE" in sql and 'FROM "individual_groupindividual"' in sql)
        written = next(index for index, sql in enumerate(statements)
                       if sql.startswith('UPDATE "individual_groupindividual"'))
        self.assertLess(locked, written)

    def test_a_move_to_a_household_that_does_not_exist_changes_nothing(self):
        before = self.written()
        result = self.move(self.son, group_id=str(uuid.uuid4()))
        self.assertFalse(result["success"], result)
        self.assertEqual(self.written(), before)


class CreateGroupAndMoveTest(TestCase, MoveFixtures):
    def setUp(self):
        super().setUp()
        self.build_move_fixtures()
        self.service = CreateGroupAndMoveIndividualService(self.user)

    def payload(self, membership, **fields):
        return {"code": "MV-NEW", "group_individual_id": membership.id, **fields}

    def assert_moved(self, membership, place):
        group = Group.objects.get(code="MV-NEW", is_deleted=False)
        moved, = self.live(membership.individual_id)
        self.assertEqual((moved.group_id, moved.role, moved.recipient_type), (group.id, *place))
        return group

    def test_the_person_is_in_the_new_household_only(self):
        result = self.service.create(self.payload(self.son))
        self.assertTrue(result["success"], result)
        group = self.assert_moved(self.son, (Role.SON, RecipientType.PRIMARY))
        self.assertEqual(result["data"]["id"], str(group.id))
        self.assertNotIn("Son", self.places(self.left))

    def test_a_refused_move_creates_no_household_and_answers_the_error(self):
        before = self.written()
        for signal_name in ("groupindividual_service.update", "groupindividual_service.create",
                            "groupindividual_service.delete"):
            with self.subTest(signal_name), refused_by_a_receiver(signal_name):
                result = self.service.create(self.payload(self.son))
                self.assertFalse(result["success"], result)
                self.assertIn(REFUSED, result["detail"])
                self.assertEqual(self.written(), before)

    def test_a_membership_that_has_ended_or_does_not_exist_is_refused(self):
        self.son.delete(user=self.user)
        before, tasks = self.written(), Task.objects.count()
        for name, membership_id in (("ended", self.son.id), ("unknown", uuid.uuid4())):
            for method in (self.service.create, self.service.create_create_task):
                with self.subTest(name, method=method.__name__):
                    result = method({"code": "MV-NEW", "group_individual_id": membership_id})
                    self.assertFalse(result["success"], result)
                    self.assertIn("group_individual_does_not_exist", result["detail"])
                    self.assertEqual((self.written(), Task.objects.count()), (before, tasks))

    def submit(self, **fields):
        result = self.service.create_create_task(self.payload(self.son, **fields))
        self.assertTrue(result["success"], result)
        return Task.objects.get(id=result["data"]["id"])

    def approve(self, task):
        TaskService(self.user).complete_task({"id": task.id})
        task.refresh_from_db()
        return task

    def test_the_move_sent_to_approval_is_written_once_approved(self):
        other = self.member(self.household("MV-OTHER"), "Other", Role.SPOUSE).individual_id
        before = self.written()
        task = self.submit(individuals_data=[{"individual_id": other, "role": Role.HEAD}])
        self.assertEqual((task.status, task.business_event, self.written()),
                         (Task.Status.RECEIVED, "CreateGroupAndMoveIndividualService.create", before))
        task = self.approve(task)
        self.assertEqual(task.status, Task.Status.COMPLETED, task.json_ext)
        group = self.assert_moved(self.son, (Role.SON, RecipientType.SECONDARY))
        self.assertEqual(self.places(group)["Other"], (Role.HEAD, RecipientType.PRIMARY))

    def test_an_approved_move_of_a_membership_ended_since_fails_and_creates_no_household(self):
        task = self.submit()
        self.son.delete(user=self.user)
        before = self.written()
        task = self.approve(task)
        self.assertEqual(task.status, Task.Status.FAILED)
        self.assertIn("group_individual_does_not_exist", task.json_ext["completion_error"])
        self.assertEqual(self.written(), before)


class MembershipMoveMutationTest(openIMISGraphQLTestCase, MoveFixtures):
    """The mutations, with the approval settings off and on."""

    def setUp(self):
        super().setUp()
        self.build_move_fixtures()
        rights = ["gql_group_create_perms", "gql_group_update_perms"]
        self.village = create_test_village({"name": "Move village", "code": "MvV"})
        self.editor = create_right_only_user("move_editor", rights, [self.village.parent.parent.code])
        elsewhere = create_test_village({"name": "Move elsewhere", "code": "MvE"})
        self.outsider = create_right_only_user("move_outsider", rights, [elsewhere.parent.parent.code])

    def mutate(self, name, fields, user=None):
        token = BaseTestContext(user=user or self.editor).get_jwt()
        response = self.query(
            f"mutation {{ {name}(input: {{ {fields} }}) {{ internalId }} }}",
            headers={"HTTP_AUTHORIZATION": f"Bearer {token}"})
        self.assertResponseNoErrors(response)
        return MutationLog.objects.get(id=json.loads(response.content)["data"][name]["internalId"])

    def approval(self, required):
        return mock.patch.multiple(
            IndividualConfig, check_group_individual_update=required, check_group_create=required)

    def test_an_edit_without_a_household_keeps_it(self):
        fields = f'id: "{self.son.id}" individualId: "{self.son.individual_id}" role: '
        for required, role in ((False, "BROTHER"), (True, "GRANDSON")):
            with self.subTest(approval=required), self.approval(required):
                tasks = Task.objects.count()
                log = self.mutate("editIndividualInGroup", fields + role)
                self.assertEqual(log.status, MutationLog.SUCCESS, log.error)
                membership, = self.live(self.son.individual_id)
                self.assertEqual((membership.id, membership.group_id, membership.role),
                                 (self.son.id, self.left.id, Role.BROTHER))
                self.assertEqual(Task.objects.count(), tasks + required)

    def test_create_group_and_move_individual(self):
        for required in (True, False):
            with self.subTest(approval=required), self.approval(required):
                log = self.mutate("createGroupAndMoveIndividual",
                                  f'code: "MV-NEW" groupIndividualId: "{self.son.id}"')
                self.assertEqual(log.status, MutationLog.SUCCESS, log.error)
                membership, = self.live(self.son.individual_id)
                self.assertEqual(membership.group.code, "MV-LEFT" if required else "MV-NEW")

    def test_a_membership_outside_the_users_locations_is_not_moved(self):
        self.left.location = self.village
        self.left.save(user=self.user)
        before, tasks = self.written(), Task.objects.count()
        for required in (False, True):
            with self.subTest(approval=required), self.approval(required):
                log = self.mutate("createGroupAndMoveIndividual",
                                  f'code: "MV-NEW" groupIndividualId: "{self.son.id}"', self.outsider)
                self.assertEqual(log.status, MutationLog.ERROR)
                self.assertEqual((self.written(), Task.objects.count()), (before, tasks))
