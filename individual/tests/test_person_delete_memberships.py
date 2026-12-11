"""Deleting a person through IndividualService ends the person's live memberships the way GroupIndividual's delete
does, in the same transaction as the person's delete."""
from unittest import mock

from django.test import TestCase

from core.test_helpers import LogInHelper
from individual.models import Group, GroupIndividual, Individual
from individual.services import IndividualService
from tasks_management.models import Task
from tasks_management.services import on_task_complete_service_handler


class PersonDeleteMembershipsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = LogInHelper().get_or_create_user_api()

    def setUp(self):
        self.group = Group(code="PDM-G1")
        self.group.save(user=self.admin)
        self.other_group = Group(code="PDM-G2")
        self.other_group.save(user=self.admin)
        self.head = self.member(self.group, "Pdmhead", GroupIndividual.Role.HEAD)
        self.child = self.member(self.group, "Pdmchild", GroupIndividual.Role.SON)
        self.member(self.other_group, "Pdmchild", GroupIndividual.Role.NOT_RELATED, person=self.child)

    def member(self, group, last_name, role, person=None):
        if person is None:
            person = Individual(first_name="Pdm", last_name=last_name, dob="1990-01-01")
            person.save(user=self.admin)
        GroupIndividual(group=group, individual=person, role=role).save(user=self.admin)
        return person

    def live_memberships(self, person):
        return GroupIndividual.objects.filter(individual_id=person.id, is_deleted=False)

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

    def test_deleting_the_head_leaves_the_household_without_a_head(self):
        result = IndividualService(self.admin).delete({"id": str(self.head.id)})
        self.assertTrue(result["success"], result)
        self.assertFalse(self.live_memberships(self.head).exists())
        self.group.refresh_from_db()
        self.assertIsNone(self.group.json_ext.get("head"))
        self.assertIsNone(self.group.json_ext.get("head_id"))
        self.assertEqual(set(self.group.json_ext.get("members", {})), {str(self.child.id)})

    def test_a_failing_membership_delete_leaves_the_person_and_the_memberships_live(self):
        """The first membership is ended for real; the second refuses, and the first is restored with the person."""
        delete = GroupIndividual.delete
        calls = []

        def delete_then_refuse(membership, *args, **kwargs):
            calls.append(membership.id)
            if len(calls) > 1:
                raise RuntimeError("refused")
            return delete(membership, *args, **kwargs)

        with mock.patch.object(GroupIndividual, "delete", autospec=True, side_effect=delete_then_refuse):
            result = IndividualService(self.admin).delete({"id": str(self.child.id)})
        self.assertEqual(len(calls), 2)
        self.assertFalse(result["success"])
        self.assertFalse(Individual.objects.get(id=self.child.id).is_deleted)
        self.assertEqual(self.live_memberships(self.child).count(), 2)
        for group in (self.group, self.other_group):
            group.refresh_from_db()
            self.assertIn(str(self.child.id), group.json_ext.get("members", {}))

    def test_an_approved_delete_task_ends_the_memberships(self):
        handler = on_task_complete_service_handler(IndividualService)
        handler(result={"success": True, "data": {
            "user": {"id": self.admin.id},
            "task": {"id": None, "status": Task.Status.COMPLETED, "business_event": "IndividualService.delete",
                     "data": {"incoming_data": {"id": str(self.child.id)}}},
        }})
        self.assertTrue(Individual.objects.get(id=self.child.id).is_deleted)
        self.assertFalse(self.live_memberships(self.child).exists())
