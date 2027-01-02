"""A lookup by node id answers a signed-in holder of the right the list query of the type checks, on every node type
of the module. A row reached through a relation is given under the checks of the type the relation starts from."""
import json

from django.core.cache import caches
from django.test import override_settings
from graphene.relay import Node
from graphene_django import DjangoObjectType
from graphene_django.settings import graphene_settings
from graphql_relay import to_global_id

from core.gql_errors import FORBIDDEN, UNAUTHENTICATED
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import create_right_only_user, create_test_interactive_user
from individual.models import (
    Group, GroupDataSource, GroupIndividual, Individual, IndividualDataSource, IndividualDataSourceUpload,
    IndividualDataUploadRecords,
)
from individual.tests.test_unlocated_household_gate import clear_location_cache, make_location

PERSON, HOUSEHOLD = "gql_individual_search_perms", "gql_group_search_perms"
# The right of each node type: the one its list query checks.
RIGHTS = {
    "IndividualGQLType": PERSON,
    "IndividualHistoryGQLType": PERSON,
    "IndividualDataSourceGQLType": PERSON,
    "IndividualDataSourceUploadGQLType": PERSON,
    "IndividualDataUploadQGLType": PERSON,
    "GroupDataSourceGQLType": PERSON,
    "GroupGQLType": HOUSEHOLD,
    "GroupHistoryGQLType": HOUSEHOLD,
    "GroupIndividualGQLType": HOUSEHOLD,
    "GroupIndividualHistoryGQLType": HOUSEHOLD,
}
NODE = "query ($id: ID!) { node(id: $id) { id } }"


def node_types(module):
    """The names of the types of ``module`` the ``node`` field of the built schema reaches."""
    types = {name: getattr(built, "graphene_type", None)
             for name, built in graphene_settings.SCHEMA.get_type_map().items()}
    return {name for name, type_ in types.items()
            if isinstance(type_, type) and issubclass(type_, DjangoObjectType) and Node in type_._meta.interfaces
            and type_.__module__.split(".")[0] == module}


@override_settings(ROW_SECURITY=True)
class NodeRightsTest(openIMISGraphQLTestCase):
    """Every caller is assigned to the district of the rows, so that only the right tells them apart."""

    def setUp(self):
        super().setUp()
        clear_location_cache()
        self.addCleanup(clear_location_cache)
        district = make_location("NRT-D", "D", make_location("NRT-R", "R"))
        village = make_location("NRT-V", "V", make_location("NRT-W", "W", district))
        clear_location_cache()
        admin = create_test_interactive_user(username="nrt_admin")
        self.callers = {name: create_right_only_user(f"nrt{index}", perms, ["NRT-D"]) for index, (name, perms) in
                        enumerate((("none", []), (PERSON, [PERSON]), (HOUSEHOLD, [HOUSEHOLD])))}
        person = Individual(first_name="Nrt", last_name="Nrtmember", dob="1990-01-01", location=village)
        group = Group(code="NRT-G", location=village)
        upload = IndividualDataSourceUpload(source_name="nrt.csv", source_type="upload")
        for row in (person, group, upload):
            row.save(user=admin)
        member = GroupIndividual(group=group, individual=person, role=GroupIndividual.Role.HEAD)
        person_row = IndividualDataSource(individual=person, upload=upload)
        group_row = GroupDataSource(group=group, upload=upload)
        record = IndividualDataUploadRecords(data_upload=upload, workflow="nrt")
        for row in (member, person_row, group_row, record):
            row.save(user=admin)
        self.rows = {
            "IndividualGQLType": person,
            "IndividualHistoryGQLType": person.history.first(),
            "IndividualDataSourceGQLType": person_row,
            "IndividualDataSourceUploadGQLType": upload,
            "IndividualDataUploadQGLType": record,
            "GroupDataSourceGQLType": group_row,
            "GroupGQLType": group,
            "GroupHistoryGQLType": group.history.first(),
            "GroupIndividualGQLType": member,
            "GroupIndividualHistoryGQLType": member.history.first(),
        }
        caches["default"].clear()

    def answer(self, query, caller=None, variables=None):
        """(HTTP status, error codes, data) of a request, by a caller who is not signed in when ``caller`` is None."""
        headers = {"HTTP_AUTHORIZATION": f"Bearer {BaseTestContext(user=self.callers[caller]).get_jwt()}"} \
            if caller else {}
        response = self.query(query, variables=variables, headers=headers)
        content = json.loads(response.content)
        codes = {(error.get("extensions") or {}).get("code") for error in content.get("errors") or []}
        return response.status_code, codes, content.get("data")

    def look_up(self, name, caller=None):
        node_id = to_global_id(name, str(self.rows[name].pk))
        status, codes, data = self.answer(NODE, caller, {"id": node_id})
        return status, codes, ((data or {}).get("node") or {}).get("id") == node_id

    def test_every_node_type_of_the_module_is_covered(self):
        self.assertEqual(node_types("individual"), set(RIGHTS))

    def test_a_caller_who_is_not_signed_in_is_unauthenticated(self):
        for name in RIGHTS:
            with self.subTest(name):
                self.assertEqual(self.look_up(name), (401, {UNAUTHENTICATED}, False))

    def test_a_signed_in_caller_without_the_right_is_refused(self):
        for name, right in RIGHTS.items():
            for caller in ("none", HOUSEHOLD if right == PERSON else PERSON):
                with self.subTest(name, caller=caller):
                    self.assertEqual(self.look_up(name, caller), (200, {FORBIDDEN}, False))

    def test_a_holder_of_the_right_reads_the_row(self):
        for name, right in RIGHTS.items():
            with self.subTest(name):
                self.assertEqual(self.look_up(name, right), (200, set(), True))

    def test_a_relation_asks_for_no_right_of_its_own(self):
        group_id = self.rows["GroupGQLType"].id
        queries = (
            (HOUSEHOLD, '{ groupIndividual(group_Id: "%s") { edges { node { individual { lastName } } } } }' % group_id,
             "Nrtmember"),
            (HOUSEHOLD, '{ group(id: "%s") { edges { node { head { lastName } } } } }' % group_id, "Nrtmember"),
            (PERSON, '{ individual(lastName_Iexact: "Nrtmember") { edges { node { groupindividuals { edges { node '
                     '{ group { code } } } } } } } }', "NRT-G"),
        )
        for caller, query, shown in queries:
            with self.subTest(query):
                status, codes, data = self.answer(query, caller)
                self.assertEqual((status, codes), (200, set()))
                self.assertIn(shown, json.dumps(data))
