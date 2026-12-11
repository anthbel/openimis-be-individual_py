"""Deleting a person through IndividualService ends the person's live memberships through GroupIndividualService,
with the deleter's row scope, in the same transaction as the person's delete. The delete is refused, and nothing
written, while the person heads a household or is its primary recipient and the household has other members, and
when one of the memberships cannot be ended."""
import json
from unittest import mock

from django.core.cache import caches
from django.test import TestCase, override_settings

from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import LogInHelper, create_right_only_user
from individual.apps import IndividualConfig
from individual.models import Group, GroupIndividual, Individual
from individual.services import IndividualService
from location.models import Location
from tasks_management.models import Task
from tasks_management.services import on_task_complete_service_handler

PERSON_RIGHTS = ["gql_individual_search_perms", "gql_individual_delete_perms"]
GROUP_RIGHTS = ["gql_group_search_perms", "gql_group_update_perms", "gql_group_delete_perms"]


def clear_location_cache():
    caches["location"].clear()
    caches["default"].clear()


def make_location(code, loc_type, parent=None):
    return Location.objects.create(code=code, name=code, type=loc_type, parent=parent, validity_from="2019-06-01",
                                   audit_user_id=-1)


class Households:
    """Persons and the households they belong to, created by ``self.admin``."""

    def household(self, code, location=None):
        group = Group(code=code, location=location)
        group.save(user=self.admin)
        return group

    def person(self, last_name):
        person = Individual(first_name="Pdm", last_name=last_name, dob="1990-01-01")
        person.save(user=self.admin)
        return person

    def member(self, group, person, role, recipient_type=None):
        GroupIndividual(group=group, individual=person, role=role, recipient_type=recipient_type).save(user=self.admin)
        return person

    def live_memberships(self, person):
        return GroupIndividual.objects.filter(individual_id=person.id, is_deleted=False)

    @staticmethod
    def stored(*groups):
        """Each group's json_ext, version and last editor as stored now."""
        stored = {}
        for group in groups:
            group.refresh_from_db()
            stored[group] = (group.json_ext, group.version, group.user_updated_id)
        return stored

    def assert_nothing_written(self, person, stored):
        """The person and all its memberships are live, and each group is as ``stored`` read it."""
        self.assertFalse(Individual.objects.get(id=person.id).is_deleted)
        self.assertFalse(GroupIndividual.objects.filter(individual_id=person.id, is_deleted=True).exists())
        for group, state in stored.items():
            group.refresh_from_db()
            self.assertEqual((group.json_ext, group.version, group.user_updated_id), state, group.code)


class PersonDeleteMembershipsTest(Households, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = LogInHelper().get_or_create_user_api()

    def setUp(self):
        self.group = self.household("PDM-G1")
        self.other_group = self.household("PDM-G2")
        self.head = self.member(self.group, self.person("Pdmhead"), GroupIndividual.Role.HEAD,
                                GroupIndividual.RecipientType.PRIMARY)
        self.child = self.member(self.group, self.person("Pdmchild"), GroupIndividual.Role.SON)
        self.member(self.other_group, self.child, GroupIndividual.Role.NOT_RELATED)

    def test_deleting_a_person_ends_every_live_membership_of_the_person(self):
        result = IndividualService(self.admin).delete({"id": str(self.child.id)})
        self.assertTrue(result["success"], result)
        self.assertTrue(Individual.objects.get(id=self.child.id).is_deleted)
        self.assertFalse(self.live_memberships(self.child).exists())
        self.assertEqual(GroupIndividual.objects.filter(individual_id=self.child.id, is_deleted=True).count(), 2)
        for group in (self.group, self.other_group):
            group.refresh_from_db()
            self.assertNotIn(str(self.child.id), group.json_ext.get("members", {}))
        self.assertTrue(self.live_memberships(self.head).exists())

    def test_the_head_of_a_household_with_other_members_is_not_deleted(self):
        stored = self.stored(self.group, self.other_group)
        result = IndividualService(self.admin).delete({"id": str(self.head.id)})
        self.assertFalse(result["success"])
        self.assertIn("head and primary recipient of household PDM-G1", result["detail"])
        self.assert_nothing_written(self.head, stored)

    def test_the_primary_recipient_of_a_household_with_other_members_is_not_deleted(self):
        group = self.household("PDM-G3")
        self.member(group, self.person("Pdmhead3"), GroupIndividual.Role.HEAD)
        recipient = self.member(group, self.person("Pdmspouse"), GroupIndividual.Role.SPOUSE,
                                GroupIndividual.RecipientType.PRIMARY)
        stored = self.stored(group)
        result = IndividualService(self.admin).delete({"id": str(recipient.id)})
        self.assertFalse(result["success"])
        self.assertIn("the primary recipient of household PDM-G3", result["detail"])
        self.assert_nothing_written(recipient, stored)

    def test_the_head_alone_in_a_household_is_deleted_and_the_membership_ended(self):
        group = self.household("PDM-G4")
        alone = self.member(group, self.person("Pdmalone"), GroupIndividual.Role.HEAD,
                            GroupIndividual.RecipientType.PRIMARY)
        result = IndividualService(self.admin).delete({"id": str(alone.id)})
        self.assertTrue(result["success"], result)
        self.assertTrue(Individual.objects.get(id=alone.id).is_deleted)
        self.assertFalse(self.live_memberships(alone).exists())
        group.refresh_from_db()
        self.assertIsNone(group.json_ext.get("head"))
        self.assertEqual(group.json_ext.get("members"), {})

    def test_a_failing_membership_delete_leaves_the_person_and_the_memberships_live(self):
        """The first membership is ended for real; the second refuses, and the first is restored with the person."""
        delete = GroupIndividual.delete
        calls = []

        def delete_then_refuse(membership, *args, **kwargs):
            calls.append(membership.id)
            if len(calls) > 1:
                raise RuntimeError("refused")
            return delete(membership, *args, **kwargs)

        stored = self.stored(self.group, self.other_group)
        with mock.patch.object(GroupIndividual, "delete", autospec=True, side_effect=delete_then_refuse):
            result = IndividualService(self.admin).delete({"id": str(self.child.id)})
        self.assertEqual(len(calls), 2)
        self.assertFalse(result["success"])
        self.assert_nothing_written(self.child, stored)

    def test_an_approved_delete_task_ends_the_memberships(self):
        handler = on_task_complete_service_handler(IndividualService)
        handler(result={"success": True, "data": {
            "user": {"id": self.admin.id},
            "task": {"id": None, "status": Task.Status.COMPLETED, "business_event": "IndividualService.delete",
                     "data": {"incoming_data": {"id": str(self.child.id)}}},
        }})
        self.assertTrue(Individual.objects.get(id=self.child.id).is_deleted)
        self.assertFalse(self.live_memberships(self.child).exists())


@override_settings(ROW_SECURITY=True)
class PersonDeleteScopeTest(Households, TestCase):
    """A location-scoped deleter ends only the memberships of the households its row scope reaches."""

    def setUp(self):
        clear_location_cache()
        self.addCleanup(clear_location_cache)
        region = make_location("PDS-R", "R")
        village = make_location("PDS-V", "V", make_location("PDS-W", "W", make_location("PDS-D", "D", region)))
        far_village = make_location("PDS-V2", "V", make_location("PDS-W2", "W", make_location("PDS-D2", "D", region)))
        self.admin = LogInHelper().get_or_create_user_api()
        self.household_d = self.household("PDS-HV", village)
        self.household_d2 = self.household("PDS-HV2", far_village)
        clear_location_cache()

    def reader_of_d2(self, name, rights):
        user = create_right_only_user(name, rights, ["PDS-D2"])
        clear_location_cache()
        return user

    def test_a_member_of_a_household_outside_the_scope_is_not_deleted(self):
        self.member(self.household_d, self.person("Pdshead"), GroupIndividual.Role.HEAD,
                    GroupIndividual.RecipientType.PRIMARY)
        son = self.member(self.household_d, self.person("Pdsson"), GroupIndividual.Role.SON)
        self.member(self.household_d2, son, GroupIndividual.Role.NOT_RELATED)
        stored = self.stored(self.household_d, self.household_d2)
        result = IndividualService(self.reader_of_d2("pds_d2", PERSON_RIGHTS)).delete({"id": str(son.id)})
        self.assertFalse(result["success"])
        self.assertIn("does not exist", result["detail"])
        self.assert_nothing_written(son, stored)

    def test_the_head_of_a_household_outside_the_scope_is_not_deleted_with_or_without_group_rights(self):
        """The head and primary recipient of a household in district D with a son, also a member of a household
        in district D2, deleted by a reader scoped to D2."""
        head = self.member(self.household_d, self.person("Pdsheadb"), GroupIndividual.Role.HEAD,
                           GroupIndividual.RecipientType.PRIMARY)
        self.member(self.household_d, self.person("Pdssonb"), GroupIndividual.Role.SON)
        self.member(self.household_d2, head, GroupIndividual.Role.NOT_RELATED)
        stored = self.stored(self.household_d, self.household_d2)
        for name, rights in (("pds_d2_person", PERSON_RIGHTS), ("pds_d2_group", PERSON_RIGHTS + GROUP_RIGHTS)):
            with self.subTest(rights=name):
                result = IndividualService(self.reader_of_d2(name, rights)).delete({"id": str(head.id)})
                self.assertFalse(result["success"])
                self.assert_nothing_written(head, stored)


class PersonDeleteMutationTest(Households, openIMISGraphQLTestCase):
    """The person delete mutation reports the service's refusal and writes nothing."""

    def setUp(self):
        super().setUp()
        self.admin = LogInHelper().get_or_create_user_api()
        self.token = BaseTestContext(user=self.admin).get_jwt()
        self.group = self.household("PDM-MG")
        self.head = self.member(self.group, self.person("Pdmmhead"), GroupIndividual.Role.HEAD,
                                GroupIndividual.RecipientType.PRIMARY)
        self.son = self.member(self.group, self.person("Pdmmson"), GroupIndividual.Role.SON)
        no_task = mock.patch.object(IndividualConfig, "check_individual_delete", False)
        no_task.start()
        self.addCleanup(no_task.stop)

    def delete(self, *persons):
        ids = ", ".join(f'"{person.id}"' for person in persons)
        response = self.query(f'mutation {{ deleteIndividual(input: {{ ids: [{ids}] }}) {{ internalId }} }}',
                              headers={"HTTP_AUTHORIZATION": f"Bearer {self.token}"})
        return json.loads(response.content)["data"]["deleteIndividual"]["internalId"]

    def test_a_refused_delete_is_reported_as_failed(self):
        self.assert_mutation_error(self.delete(self.head), self.token,
                                   "head and primary recipient of household PDM-MG")
        self.assertFalse(Individual.objects.get(id=self.head.id).is_deleted)

    def test_a_refusal_rolls_back_the_persons_deleted_before_it(self):
        other_group = self.household("PDM-MG2")
        other = self.member(other_group, self.person("Pdmmother"), GroupIndividual.Role.NOT_RELATED)
        self.assert_mutation_error(self.delete(other, self.head), self.token, "household PDM-MG")
        self.assertFalse(Individual.objects.get(id=other.id).is_deleted)
        self.assertTrue(self.live_memberships(other).exists())

    def test_an_accepted_delete_is_reported_as_successful(self):
        self.assert_mutation_success(self.delete(self.son), self.token)
        self.assertTrue(Individual.objects.get(id=self.son.id).is_deleted)
