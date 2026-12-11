"""The persons list applies a location-scoped reader's row scope once per statement, within a fixed query budget,
and lists the same persons as before to each kind of reader."""
import csv
import io
import json

from django.core.cache import caches
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from core.models import ExportableQueryModel
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import create_right_only_user, create_test_interactive_user
from individual.models import Group, GroupIndividual, Individual
from location.models import Location

SEARCH = ["gql_individual_search_perms"]
LIST_QUERY = '{ individual(first: 10, lastName_Istartswith: "Pls") { totalCount edges { node { lastName } } } }'
DELETED_QUERY = ('{ individual(first: 10, isDeleted: true, lastName_Istartswith: "Pls") '
                 '{ totalCount edges { node { lastName } } } }')
# The district part of the reader's scope, written once per application of the scope.
DISTRICT_SCOPE = '"individual_individual"."location_id" IN ('
# Statements of one list request of two persons for a district reader: session, user and rights, the count, the
# page and one json_ext read per person listed.
QUERY_BUDGET = 35


def clear_location_cache():
    caches["location"].clear()
    caches["default"].clear()


def make_location(code, loc_type, parent=None):
    return Location.objects.create(code=code, name=code, type=loc_type, parent=parent, validity_from="2019-06-01",
                                   audit_user_id=-1)


@override_settings(ROW_SECURITY=True)
class PersonListScopeOnceTest(openIMISGraphQLTestCase):
    def setUp(self):
        super().setUp()
        clear_location_cache()
        self.addCleanup(clear_location_cache)
        region = make_location("PLS-R", "R")
        district = make_location("PLS-D", "D", region)
        village = make_location("PLS-V", "V", make_location("PLS-W", "W", district))
        make_location("PLS-D2", "D", region)
        clear_location_cache()
        self.admin = create_test_interactive_user(username="pls_admin")
        self.far_reader = create_right_only_user("pls_far_reader", SEARCH, ["PLS-D2"])
        self.near_reader = create_right_only_user("pls_near_reader", SEARCH, ["PLS-D"])
        self.person("Plslive")
        self.person("Plsvillage", location=village)
        self.person("Plsretired").delete(user=self.admin)
        household = Group(code="PLS-G", location=village)
        household.save(user=self.admin)
        member = self.person("Plsmember")
        GroupIndividual(group=household, individual=member, role=GroupIndividual.Role.HEAD).save(user=self.admin)
        Individual.objects.get(id=member.id).delete(user=self.admin)
        clear_location_cache()

    def person(self, last_name, location=None):
        person = Individual(first_name="Pls", last_name=last_name, dob="1990-01-01", location=location)
        person.save(user=self.admin)
        return Individual.objects.get(id=person.id)

    def listed(self, user, query=LIST_QUERY):
        token = BaseTestContext(user=user).get_jwt()
        content = json.loads(self.query(query, headers={"HTTP_AUTHORIZATION": f"Bearer {token}"}).content)
        self.assertNotIn("errors", content)
        persons = content["data"]["individual"]
        names = {edge["node"]["lastName"] for edge in persons["edges"]}
        self.assertEqual(persons["totalCount"], len(names))
        return names

    def list_statements(self, user):
        """The statements of one persons list request of ``user``, and among them the count and the page."""
        self.listed(user)
        with CaptureQueriesContext(connection) as queries:
            self.listed(user)
        persons = [query["sql"] for query in queries.captured_queries
                   if query["sql"].startswith("SELECT") and 'FROM "individual_individual" WHERE' in query["sql"]
                   and DISTRICT_SCOPE in query["sql"]]
        self.assertEqual(len(persons), 2, persons)
        return queries.captured_queries, persons

    def test_a_location_scoped_reader_gets_the_scope_once_per_statement_within_the_budget(self):
        statements, persons = self.list_statements(self.near_reader)
        for sql in persons:
            self.assertEqual(sql.count(DISTRICT_SCOPE), 1, sql)
        self.assertLessEqual(len(statements), QUERY_BUDGET)

    def test_the_hidden_person_rule_reads_no_other_person_row(self):
        _statements, persons = self.list_statements(self.near_reader)
        for sql in persons:
            self.assertEqual(sql.count('FROM "individual_individual"'), 1, sql)

    def test_each_reader_lists_the_persons_of_its_rows(self):
        self.assertEqual(self.listed(self.far_reader), {"Plslive"})
        self.assertEqual(self.listed(self.near_reader), {"Plslive", "Plsvillage"})
        self.assertEqual(self.listed(self.admin), {"Plslive", "Plsvillage"})
        self.assertEqual(self.listed(self.far_reader, DELETED_QUERY), set())
        self.assertEqual(self.listed(self.near_reader, DELETED_QUERY), {"Plsmember"})
        self.assertEqual(self.listed(self.admin, DELETED_QUERY), {"Plsretired", "Plsmember"})

    def exported(self, user, arguments=""):
        token = BaseTestContext(user=user).get_jwt()
        content = json.loads(self.query(
            '{ individualExport(%slastName_Istartswith: "Pls", fields: ["lastName"], '
            'fieldsColumns: "{\\"last_name\\": \\"v\\"}") }' % arguments,
            headers={"HTTP_AUTHORIZATION": f"Bearer {token}"}).content)
        self.assertNotIn("errors", content)
        file = ExportableQueryModel.objects.get(name=content["data"]["individualExport"])
        file.content.open("rb")
        return {row["v"] for row in csv.DictReader(io.StringIO(file.content.read().decode()))}

    def test_the_person_export_keeps_the_reader_scope(self):
        self.assertEqual(self.exported(self.far_reader), {"Plslive"})
        self.assertEqual(self.exported(self.near_reader), {"Plslive", "Plsvillage"})
        self.assertEqual(self.exported(self.near_reader, "isDeleted: true, "), {"Plsmember"})
