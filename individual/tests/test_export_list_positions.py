"""An export column that goes through a list position is masked as the column without it."""
import pandas as pd

from django.test import TestCase

from core.test_helpers import create_right_only_user
from individual.data_masking import mask_export_columns
from individual.models import Group, Individual
from individual.tests.test_data_masking import MASKED, SEARCH_PERMS, RegisteredFieldsTestMixin
from location.test_helpers import create_test_village


class ExportListPositionTest(RegisteredFieldsTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.village = create_test_village({"name": "Position village", "code": "MkP"})
        district = self.village.parent.parent.code
        self.viewer = create_right_only_user("mask_pos_viewer", SEARCH_PERMS, [district])
        self.register(
            person=lambda: ["json_ext.contacts.phone", "json_ext.years.2020.income"],
            group=lambda: [], membership=lambda: ["role"])

    def masked(self, model, columns):
        """The value each column of ``columns`` (lookup: stored value) is written with."""
        frame = mask_export_columns(model, self.viewer, pd.DataFrame([columns]))
        return frame.to_dict("records")[0]

    def test_a_column_through_list_positions_is_masked_as_without_them(self):
        for position in ("0", "-1", "+1", "007"):
            with self.subTest(position=position):
                column = f"groupdatasource__json_ext__individuals_data__{position}__role"
                self.assertEqual(self.masked(Group, {column: "HEAD"}), {column: MASKED})
                column = f"json_ext__contacts__{position}__phone"
                self.assertEqual(self.masked(Individual, {column: "+257 9"}), {column: MASKED})

    def test_a_column_of_a_list_entry_has_its_masked_keys_masked(self):
        column = "groupdatasource__json_ext__individuals_data__0"
        self.assertEqual(self.masked(Group, {column: {"role": "HEAD", "individual_id": "x"}}),
                         {column: {"role": MASKED, "individual_id": "x"}})

    def test_a_masked_key_that_reads_as_a_number_stays_masked(self):
        self.assertEqual(self.masked(Individual, {"json_ext__years__2020": {"income": 5, "crop": "tea"}}),
                         {"json_ext__years__2020": {"income": MASKED, "crop": "tea"}})
        self.assertEqual(self.masked(Individual, {"json_ext__years__2020__income": 5}),
                         {"json_ext__years__2020__income": MASKED})
