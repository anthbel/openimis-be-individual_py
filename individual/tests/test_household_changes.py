"""Rights of createGroupAndMoveIndividual, deletion of a household with former members, and one live membership
per person and household."""
import json
import threading
import time
import uuid
from unittest import mock

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from core.models import InteractiveUser, MutationLog, User, UserRole
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import create_right_only_user, create_test_interactive_user
from individual.apps import IndividualConfig
from individual.models import Group, GroupIndividual, Individual
from individual.services import GroupIndividualService, GroupService, IndividualService
from individual.tests.test_membership_move import MoveFixtures, RecipientType, Role
from location.test_helpers import create_test_village
from tasks_management.models import Task

ALREADY_MEMBER = "individual.validation.already_member"


class MutationTestCase(openIMISGraphQLTestCase, MoveFixtures):
    def setUp(self):
        super().setUp()
        self.build_move_fixtures()
        self.village = create_test_village({"name": "Change village", "code": "HcV"})

    def editor(self, username, *rights):
        return create_right_only_user(username, list(rights), [self.village.parent.parent.code])

    def mutate(self, user, name, fields):
        token = BaseTestContext(user=user).get_jwt()
        response = self.query(
            f"mutation {{ {name}(input: {{ {fields} }}) {{ internalId }} }}",
            headers={"HTTP_AUTHORIZATION": f"Bearer {token}"})
        self.assertResponseNoErrors(response)
        return MutationLog.objects.get(id=json.loads(response.content)["data"][name]["internalId"])


class CreateGroupAndMoveRightsTest(MutationTestCase):
    def test_both_the_group_create_and_update_rights_are_required(self):
        users = {name: self.editor(f"hc_{name}", *rights) for name, rights in (
            ("create_only", ["gql_group_create_perms"]),
            ("update_only", ["gql_group_update_perms"]),
        )}
        before, tasks = self.written(), Task.objects.count()
        for required in (False, True):
            for name, user in users.items():
                with self.subTest(name, approval=required), mock.patch.multiple(
                        IndividualConfig, check_group_individual_update=required, check_group_create=required):
                    log = self.mutate(user, "createGroupAndMoveIndividual",
                                      f'code: "HC-NEW" groupIndividualId: "{self.son.id}"')
                    self.assertEqual(log.status, MutationLog.ERROR)
                    self.assertIn("unauthorized", log.error)
                    self.assertEqual((self.written(), Task.objects.count()), (before, tasks))
        both = self.editor("hc_both", "gql_group_create_perms", "gql_group_update_perms")
        log = self.mutate(both, "createGroupAndMoveIndividual", f'code: "HC-NEW" groupIndividualId: "{self.son.id}"')
        self.assertEqual(log.status, MutationLog.SUCCESS, log.error)


class HouseholdWithFormerMemberDeletionTest(TestCase, MoveFixtures):
    def setUp(self):
        super().setUp()
        self.build_move_fixtures()
        self.daughter = self.member(self.left, "Daughter", Role.DAUGHTER)
        result = GroupIndividualService(self.user).delete({"id": str(self.daughter.id)})
        self.assertTrue(result["success"], result)

    def state(self, membership):
        row = GroupIndividual.objects.filter(id=membership.id).values(
            "is_deleted", "date_updated", "version", "role", "recipient_type").get()
        return row

    def test_the_household_is_deleted_and_only_its_live_memberships_end(self):
        former = self.state(self.daughter)
        result = GroupService(self.user).delete({"id": str(self.left.id)})
        self.assertTrue(result["success"], result)
        self.assertTrue(Group.objects.get(id=self.left.id).is_deleted)
        self.assertFalse(GroupIndividual.objects.filter(group=self.left, is_deleted=False).exists())
        self.assertTrue(all(self.state(membership)["is_deleted"] for membership in (self.head, self.son)))
        self.assertEqual(self.state(self.daughter), former)


class SecondMembershipTest(TestCase, MoveFixtures):
    def setUp(self):
        super().setUp()
        self.build_move_fixtures()
        self.service = GroupIndividualService(self.user)

    def add(self, person_id, group=None, **fields):
        return self.service.create({
            "group_id": str((group or self.left).id), "individual_id": str(person_id), **fields})

    def assert_refused(self, result):
        self.assertFalse(result["success"], result)
        self.assertIn(ALREADY_MEMBER, result["detail"])

    def test_a_second_addition_is_refused_and_changes_nothing(self):
        before = self.written()
        self.assert_refused(self.add(self.son.individual_id, role=Role.SPOUSE))
        self.assertEqual(self.written(), before)

    def test_a_person_whose_membership_ended_is_added_again(self):
        self.assertTrue(self.service.delete({"id": str(self.son.id)})["success"])
        self.assertTrue(self.add(self.son.individual_id)["success"])
        self.assertEqual(len(self.live(self.son.individual_id)), 1)

    def test_the_person_is_added_to_another_household(self):
        self.assertTrue(self.add(self.son.individual_id, self.joined)["success"])
        self.assertEqual(len(self.live(self.son.individual_id)), 2)

    def test_the_household_is_locked_before_its_memberships_are_read(self):
        person = Individual(first_name="New", last_name="Move", dob="1990-01-01")
        person.save(user=self.user)
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(self.add(person.id)["success"])
        statements = [query["sql"] for query in queries]
        locked = next(index for index, sql in enumerate(statements)
                      if "FOR UPDATE" in sql and 'FROM "individual_group"' in sql)
        read = next(index for index, sql in enumerate(statements)
                    if sql.startswith("SELECT") and 'FROM "individual_groupindividual" WHERE' in sql
                    and '"individual_groupindividual"."individual_id" =' in sql)
        written = next(index for index, sql in enumerate(statements)
                       if sql.startswith('INSERT INTO "individual_groupindividual"'))
        self.assertLess(locked, read)
        self.assertLess(read, written)

    def test_a_move_into_a_household_that_holds_the_person_changes_nothing(self):
        self.assertTrue(self.add(self.son.individual_id, self.joined)["success"])
        before = self.written()
        result = self.service.update({"id": str(self.son.id), "group_id": str(self.joined.id)})
        self.assert_refused(result)
        self.assertEqual(self.written(), before)

    def test_a_move_sent_to_approval_is_refused_when_the_household_holds_the_person(self):
        self.assertTrue(self.add(self.son.individual_id, self.joined)["success"])
        before, tasks = self.written(), Task.objects.count()
        result = self.service.create_update_task({
            "id": str(self.son.id), "group_id": str(self.joined.id), "individual_id": str(self.son.individual_id)})
        self.assert_refused(result)
        self.assertEqual((self.written(), Task.objects.count()), (before, tasks))

    def test_a_membership_is_not_given_to_a_member_of_its_household(self):
        before = self.written()
        result = self.service.update({"id": str(self.son.id), "individual_id": str(self.head.individual_id)})
        self.assert_refused(result)
        self.assertEqual(self.written(), before)

    def test_a_household_listing_a_person_twice_is_not_created(self):
        person = self.head.individual_id
        result = GroupService(self.user).create({
            "code": "HC-TWICE", "individuals_data": [{"individual_id": person}, {"individual_id": person}]})
        self.assert_refused(result)
        self.assertFalse(Group.objects.filter(code="HC-TWICE").exists())


class ExistingSecondMembershipTest(TestCase, MoveFixtures):
    """A person the database already holds twice in a household."""

    def setUp(self):
        super().setUp()
        self.build_move_fixtures()

    def twice(self, membership):
        second = GroupIndividual(group=membership.group, individual=membership.individual)
        second.save(user=self.user)
        self.assertEqual(len(self.live(membership.individual_id)), 2)
        return second

    def test_both_memberships_are_edited(self):
        second = self.twice(self.son)
        for membership in (self.son, second):
            result = GroupIndividualService(self.user).update({
                "id": str(membership.id), "individual_id": str(self.son.individual_id), "role": Role.BROTHER})
            self.assertTrue(result["success"], result)

    def test_leaving_the_person_out_of_the_household_ends_both(self):
        self.twice(self.son)
        result = GroupService(self.user).update({
            "id": str(self.left.id), "individuals_data": [{"individual_id": self.head.individual_id}]})
        self.assertTrue(result["success"], result)
        self.assertEqual(self.live(self.son.individual_id), [])
        self.assertEqual(self.places(self.left), {"Head": (Role.HEAD, RecipientType.PRIMARY)})

    def test_a_person_alone_twice_in_a_household_is_deleted(self):
        alone = self.member(self.joined, "Alone", Role.HEAD)
        self.twice(alone)
        result = IndividualService(self.user).delete({"id": str(alone.individual_id)})
        self.assertTrue(result["success"], result)
        self.assertEqual(self.live(alone.individual_id), [])

    def test_the_household_is_deleted(self):
        self.twice(self.son)
        result = GroupService(self.user).delete({"id": str(self.left.id)})
        self.assertTrue(result["success"], result)
        self.assertEqual(self.live(self.son.individual_id), [])


class SecondMembershipMutationTest(MutationTestCase):
    def test_a_repeated_addition_is_refused(self):
        user = self.editor("hc_adder", "gql_group_create_perms")
        person = Individual(first_name="New", last_name="Move", dob="1990-01-01")
        person.save(user=self.user)
        fields = f'groupId: "{self.left.id}" individualId: "{person.id}"'
        self.assertEqual(self.mutate(user, "addIndividualToGroup", fields).status, MutationLog.SUCCESS)
        log = self.mutate(user, "addIndividualToGroup", fields)
        self.assertEqual(log.status, MutationLog.ERROR)
        self.assertIn(ALREADY_MEMBER, log.error)
        self.assertEqual(len(self.live(person.id)), 1)


class HeadEditAgainstHeadAdditionTest(SimpleTestCase):
    """The head's membership edited while another person is added as head, on two connections and committed for
    real. Each save of a membership is held back, so that both calls hold their first lock at once. The rows saved
    are removed at the end."""
    databases = {"default"}

    def setUp(self):
        self.name = f"hc_race_{uuid.uuid4().hex[:8]}"
        self.addCleanup(self.remove_rows)
        self.user = create_test_interactive_user(username=self.name, roles=[], custom_props={"is_superuser": True})
        self.group = Group(code=self.name)
        self.group.save(user=self.user)
        head, self.successor = (Individual(first_name=first, last_name="Race", dob="1990-01-01")
                                for first in ("Head", "Successor"))
        head.save(user=self.user)
        self.successor.save(user=self.user)
        self.membership = GroupIndividual(group=self.group, individual=head, role=Role.HEAD)
        self.membership.save(user=self.user)

    def remove_rows(self):
        user = User.objects.filter(username=self.name).first()
        if user is None:
            return
        for rows in (
            GroupIndividual.history.filter(user_created=user), GroupIndividual.objects.filter(user_created=user),
            Group.history.filter(user_created=user), Group.objects.filter(user_created=user),
            Individual.history.filter(user_created=user), Individual.objects.filter(user_created=user),
            UserRole.objects.filter(user_id=user.i_user_id),
            User.history.filter(username=user.username), User.objects.filter(id=user.id),
            InteractiveUser.history.filter(login_name=user.username),
            InteractiveUser.objects.filter(id=user.i_user_id),
        ):
            rows._raw_delete(rows.db)

    def test_both_calls_succeed_and_the_edit_is_kept(self):
        save = GroupIndividual.save

        def slow_save(membership, *args, **kwargs):
            time.sleep(1)
            return save(membership, *args, **kwargs)

        calls = (
            ("edit", "update", {"id": str(self.membership.id), "group_id": str(self.group.id), "role": Role.SON}),
            ("addition", "create", {"group_id": str(self.group.id), "individual_id": str(self.successor.id),
                                    "role": Role.HEAD}),
        )
        results, barrier = {}, threading.Barrier(len(calls))

        def run(name, method, obj_data):
            try:
                barrier.wait(timeout=30)
                results[name] = getattr(GroupIndividualService(self.user), method)(obj_data)
            finally:
                connection.close()

        with mock.patch.object(GroupIndividual, "save", slow_save):
            threads = [threading.Thread(target=run, args=call) for call in calls]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual({name: result["success"] for name, result in results.items()},
                         {"edit": True, "addition": True}, results)
        live = GroupIndividual.objects.filter(group=self.group, is_deleted=False)
        self.assertEqual({membership.individual_id: membership.role for membership in live},
                         {self.membership.individual_id: Role.SON, self.successor.id: Role.HEAD})
