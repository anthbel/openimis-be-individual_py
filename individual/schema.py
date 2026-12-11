import contextvars
import json
from functools import partial

import graphene
import graphene_django_optimizer as gql_optimizer
import pandas as pd

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db.models import Q, OuterRef, Subquery

from core.custom_filters import CustomFilterWizardStorage
from core.gql.export_mixin import ExportableQueryMixin
from core.services import wait_for_mutation
from core.utils import append_validity_filter, is_valid_uuid
from individual.apps import IndividualConfig
from individual.data_masking import check_filter_lookups, custom_filter_lookups, filter_lookups, mask_export_columns
from individual.gql_mutations import CreateIndividualMutation, UpdateIndividualMutation, DeleteIndividualMutation, \
    CreateGroupMutation, UpdateGroupMutation, DeleteGroupMutation, CreateGroupIndividualMutation, \
    UpdateGroupIndividualMutation, DeleteGroupIndividualMutation, \
    CreateGroupIndividualsMutation, CreateGroupAndMoveIndividualMutation, ConfirmIndividualEnrollmentMutation, \
    UndoDeleteIndividualMutation, ConfirmGroupEnrollmentMutation
from individual.gql_queries import IndividualGQLType, IndividualHistoryGQLType, IndividualDataSourceGQLType, \
    GroupGQLType, GroupIndividualGQLType, \
    IndividualDataSourceUploadGQLType, GroupHistoryGQLType, \
    IndividualSummaryEnrollmentGQLType, IndividualDataUploadQGLType, \
    GroupIndividualHistoryGQLType, GlobalSchemaType, \
    GroupSummaryEnrollmentGQLType, GroupDataSourceGQLType, MaskedOrderedFilterConnectionField
from individual.gql_queries import MaskedOrderedConnectionField
from individual.models import Individual, IndividualDataSource, Group, \
    GroupIndividual, IndividualDataSourceUpload, IndividualDataUploadRecords, GroupDataSource
from location.apps import LocationConfig


def patch_details(data_df: pd.DataFrame):
    # Transform extension to DF columns
    if 'json_ext' in data_df:
        # Nullable dtypes keep whole numbers whole when some rows lack the key
        # (plain int columns turn float when pandas fills the gaps with NaN);
        # whole-valued floats are written as integers too.
        df_unfolded = pd.json_normalize(data_df['json_ext']).convert_dtypes()
        # A json_ext key with the name of an exported field (case-insensitive) would add
        # a second column of that name; the field's own column is kept, the key is dropped.
        exported = {str(column).lower() for column in data_df.columns}
        df_unfolded = df_unfolded.drop(
            columns=[column for column in df_unfolded.columns if str(column).lower() in exported])
        # Merge unfolded DataFrame with the original DataFrame
        df_final = pd.concat([data_df, df_unfolded], axis=1)
        df_final = df_final.drop('json_ext', axis=1)
        return df_final
    return data_df


_EXPORTING_USER = contextvars.ContextVar("individual_exporting_user", default=None)


class MaskedExportQueryMixin(ExportableQueryMixin):
    """Core's exports, refusing to a user without the masked-data right the filters and custom filters that read
    a masked field, and writing the columns that read one masked (``mask_export_columns``, the first patch).

    The exporters belong to the class declaring the exported fields: the schema's query class, which combines
    it with the queries of other modules, inherits them as they are, so the export settings of those modules
    (``related_field``, ``object_type``) and their exporters never apply to these fields."""

    @classmethod
    def get_patches_for_field(cls, field_type):
        patches = super().get_patches_for_field(field_type) or []
        return [partial(mask_export_columns, getattr(cls, field_type).model, _EXPORTING_USER.get()), *patches]

    # The columns of an export that follow a relation, by exported field: those the frontends request.
    export_relation_columns = {}

    @classmethod
    def check_export_columns(cls, field_name, model, fields):
        """Refuses an export whose ``fields`` name a column other than ``model``'s own columns, its ``json_ext``
        keys and the ``export_relation_columns`` of ``field_name``: a column following any other relation reads
        rows outside the reader's scope."""
        allowed = {name for field in model._meta.concrete_fields for name in (field.name, field.attname)}
        allowed.update(cls.export_relation_columns.get(field_name, ()))
        for column in (cls._adjust_notation(field) for field in fields):
            if column not in allowed and not column.startswith("json_ext__"):
                raise PermissionDenied(f"the export column {column} is not exportable")

    @classmethod
    def create_export_function(cls, field_name):
        resolver_name = f"resolve_{field_name}_export"
        if getattr(getattr(cls, resolver_name, None), "masked_export", False):
            return
        super().create_export_function(field_name)
        core_exporter = getattr(cls, resolver_name)

        def exporter(root, info, **kwargs):
            field = getattr(cls, field_name)
            cls.check_export_columns(field_name, field.model, kwargs.get("fields") or [])
            filters = {name: value for name, value in kwargs.items() if name in field.filtering_args}
            custom_filters, relation = kwargs.get("customFilters"), cls.get_related_field()
            check_filter_lookups(info.context.user, field.model, filter_lookups(field.filterset_class, filters)
                                 + custom_filter_lookups(custom_filters)
                                 + (custom_filter_lookups(custom_filters, relation) if relation else []))
            token = _EXPORTING_USER.set(info.context.user)
            try:
                return core_exporter(root, info, **kwargs)
            finally:
                _EXPORTING_USER.reset(token)

        exporter.masked_export = True
        setattr(cls, resolver_name, staticmethod(exporter))


class Query(MaskedExportQueryMixin, graphene.ObjectType):
    export_patches = {
        'group': [
            patch_details
        ],
        'individual': [
            patch_details
        ],
        'group_individual': [
            patch_details
        ]
    }
    exportable_fields = ['group', 'individual', 'group_individual']
    export_relation_columns = {
        'group_individual': ('individual__id', 'individual__first_name', 'individual__last_name', 'individual__dob'),
    }
    module_name = "individual"
    object_type = "Individual"
    object_type_group = "Group"
    related_field_individual = "groupindividuals__individual"

    individual = MaskedOrderedFilterConnectionField(
        IndividualGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String(),
        groupId=graphene.String(),
        customFilters=graphene.List(of_type=graphene.String),
        benefitPlanToEnroll=graphene.String(),
        benefitPlanId=graphene.String(),
        filterNotAttachedToGroup=graphene.Boolean(),
        parent_location=graphene.String(),
        parent_location_level=graphene.Int(),
    )

    individual_history = MaskedOrderedFilterConnectionField(
        IndividualHistoryGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String(),
        groupId=graphene.String()
    )

    individual_data_source = MaskedOrderedFilterConnectionField(
        IndividualDataSourceGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String()
    )

    group_data_source = MaskedOrderedFilterConnectionField(
        GroupDataSourceGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String()
    )

    individual_data_source_upload = MaskedOrderedConnectionField(
        IndividualDataSourceUploadGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String()
    )

    group = MaskedOrderedFilterConnectionField(
        GroupGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        dateValidFrom__Gte=graphene.DateTime(),
        dateValidTo__Lte=graphene.DateTime(),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String(),
        first_name=graphene.String(),
        last_name=graphene.String(),
        customFilters=graphene.List(of_type=graphene.String),
        benefitPlanToEnroll=graphene.String(),
        parent_location=graphene.String(),
        parent_location_level=graphene.Int(),
    )

    group_history = MaskedOrderedFilterConnectionField(
        GroupHistoryGQLType,
        json_ext_head__icontains=graphene.String(),
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String()
    )

    group_individual = MaskedOrderedFilterConnectionField(
        GroupIndividualGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        dateValidFrom__Gte=graphene.DateTime(),
        dateValidTo__Lte=graphene.DateTime(),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String()
    )

    group_individual_history = MaskedOrderedFilterConnectionField(
        GroupIndividualHistoryGQLType,
        orderBy=graphene.List(of_type=graphene.String),
        applyDefaultValidityFilter=graphene.Boolean(),
    )

    individual_enrollment_summary = graphene.Field(
        IndividualSummaryEnrollmentGQLType,
        customFilters=graphene.List(of_type=graphene.String),
        benefitPlanId=graphene.String()
    )

    individual_data_upload_history = MaskedOrderedConnectionField(
        IndividualDataUploadQGLType,
        orderBy=graphene.List(of_type=graphene.String),
        dateValidFrom__Gte=graphene.DateTime(),
        dateValidTo__Lte=graphene.DateTime(),
        applyDefaultValidityFilter=graphene.Boolean(),
        client_mutation_id=graphene.String()
    )

    group_enrollment_summary = graphene.Field(
        GroupSummaryEnrollmentGQLType,
        customFilters=graphene.List(of_type=graphene.String),
        benefitPlanId=graphene.String()
    )

    global_schema = graphene.Field(GlobalSchemaType)

    def resolve_individual(self, info, **kwargs):
        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_individual_search_perms)

        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        group_id = kwargs.get("groupId")
        if group_id:
            filters.append(Q(groupindividuals__group__id=group_id))

        benefit_plan_to_enroll = kwargs.get("benefitPlanToEnroll")
        if benefit_plan_to_enroll:
            filters.append(
                Q(is_deleted=False) & ~Q(
                    beneficiary__benefit_plan_id=benefit_plan_to_enroll
                )
            )

        benefit_plan_id = kwargs.get("benefitPlanId")
        if benefit_plan_id:
            filters.append(
                Q(is_deleted=False) & Q(
                    beneficiary__benefit_plan_id=benefit_plan_id
                )
            )

        filter_not_attached_to_group = kwargs.get("filterNotAttachedToGroup")
        if filter_not_attached_to_group:
            subquery = GroupIndividual.objects.filter(
                individual=OuterRef('pk')
            ).exclude(
                is_deleted=True
            ).values('individual')
            filters.append(~Q(pk__in=Subquery(subquery)))

        parent_location = kwargs.get('parent_location')
        parent_location_level = kwargs.get('parent_location_level')
        if parent_location is not None and parent_location_level is not None:
            check_filter_lookups(info.context.user, Individual, ["location"])
            filters.append(Query._get_location_filters(parent_location, parent_location_level))

        query = Individual.objects.filter(*filters)

        custom_filters = kwargs.get("customFilters", None)
        if custom_filters:
            query = CustomFilterWizardStorage.build_custom_filters_queryset(
                Query.module_name,
                Query.object_type,
                custom_filters,
                query,
            )

        # The reader's scope is applied last, on what the filters returned: the export calls this resolver
        # directly, and the connection field takes the marked result as scoped.
        return IndividualGQLType.scoped_queryset(gql_optimizer.query(query, info), info)

    def resolve_individual_enrollment_summary(self, info, **kwargs):
        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_individual_search_perms)
        subquery = GroupIndividual.objects.filter(
            individual=OuterRef('pk')
        ).exclude(
            is_deleted=True
        ).values('individual')
        visible = Individual.get_queryset(Individual.objects.filter(is_deleted=False), info.context.user)
        query = visible
        custom_filters = kwargs.get("customFilters", None)
        check_filter_lookups(info.context.user, Individual, custom_filter_lookups(custom_filters))
        benefit_plan_id = kwargs.get("benefitPlanId", None)
        if custom_filters:
            query = CustomFilterWizardStorage.build_custom_filters_queryset(
                Query.module_name,
                Query.object_type,
                custom_filters,
                query,
            )
        query = query.filter(~Q(pk__in=Subquery(subquery))).distinct()
        # Aggregation for selected individuals
        number_of_selected_individuals = query.count()

        # Aggregation for total number of individuals
        total_number_of_individuals = visible.distinct().count()
        individuals_not_assigned_to_programme = query.\
            filter(is_deleted=False, beneficiary__benefit_plan_id__isnull=True).count()
        individuals_assigned_to_programme = number_of_selected_individuals - individuals_not_assigned_to_programme

        individuals_assigned_to_selected_programme = "0"
        number_of_individuals_to_upload = number_of_selected_individuals
        if benefit_plan_id:
            individuals_assigned_to_selected_programme = query. \
                filter(is_deleted=False, beneficiary__benefit_plan_id=benefit_plan_id).count()
            number_of_individuals_to_upload = number_of_individuals_to_upload - individuals_assigned_to_selected_programme

        return IndividualSummaryEnrollmentGQLType(
            number_of_selected_individuals=number_of_selected_individuals,
            total_number_of_individuals=total_number_of_individuals,
            number_of_individuals_not_assigned_to_programme=individuals_not_assigned_to_programme,
            number_of_individuals_assigned_to_programme=individuals_assigned_to_programme,
            number_of_individuals_assigned_to_selected_programme=individuals_assigned_to_selected_programme,
            number_of_individuals_to_upload=number_of_individuals_to_upload
        )

    def resolve_individual_history(self, info, **kwargs):
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_individual_search_perms)
        query = Individual.history.filter(*filters)
        return gql_optimizer.query(query, info)

    def resolve_individual_data_source(self, info, **kwargs):
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_individual_search_perms)
        query = IndividualDataSource.get_queryset(IndividualDataSource.objects.filter(*filters), info)
        return gql_optimizer.query(query, info)

    def resolve_group_data_source(self, info, **kwargs):
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_individual_search_perms)
        query = GroupDataSource.objects.filter(*filters)
        return gql_optimizer.query(query, info)

    def resolve_individual_data_source_upload(self, info, **kwargs):
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_individual_search_perms)
        query = IndividualDataSourceUpload.get_queryset(IndividualDataSourceUpload.objects.filter(*filters), info)
        return gql_optimizer.query(query, info)

    def resolve_group(self, info, **kwargs):
        Query._check_permissions(
            info.context.user,
            IndividualConfig.gql_group_search_perms
        )
        filters = append_validity_filter(**kwargs)
        client_mutation_id = kwargs.get("client_mutation_id", None)
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        first_name = kwargs.get("first_name", None)
        last_name = kwargs.get("last_name", None)
        check_filter_lookups(info.context.user, Group, [
            lookup for value, lookup in ((first_name, "groupindividuals__individual__first_name"),
                                         (last_name, "groupindividuals__individual__last_name")) if value])
        if first_name:
            filters.append(Q(groupindividuals__individual__first_name__icontains=first_name))

        if last_name:
            filters.append(Q(groupindividuals__individual__last_name__icontains=last_name))

        benefit_plan_to_enroll = kwargs.get("benefitPlanToEnroll")
        if benefit_plan_to_enroll:
            filters.append(
                Q(
                    is_deleted=False
                ) & ~Q(
                    groupbeneficiary__benefit_plan_id=benefit_plan_to_enroll
                )
            )

        parent_location = kwargs.get('parent_location')
        parent_location_level = kwargs.get('parent_location_level')
        if parent_location is not None and parent_location_level is not None:
            check_filter_lookups(info.context.user, Group, ["location"])
            filters.append(Query._get_location_filters(parent_location, parent_location_level))

        query = GroupGQLType.get_queryset(None, info)
        query = query.filter(*filters).distinct()

        custom_filters = kwargs.get("customFilters", None)
        if custom_filters:
            query = CustomFilterWizardStorage.build_custom_filters_queryset(
                Query.module_name,
                "Group",
                custom_filters,
                query
            )
        return gql_optimizer.query(query, info)

    def resolve_group_history(self, info, **kwargs):
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id")
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        json_ext_head_icontains = kwargs.get("json_ext_head__icontains")
        if json_ext_head_icontains:
            check_filter_lookups(info.context.user, Group.history.model, ["json_ext__head__icontains"])
            filters.append(Q(json_ext__head__icontains=json_ext_head_icontains))

        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_group_search_perms)
        query = Group.history.filter(*filters)
        return gql_optimizer.query(query, info)

    def resolve_group_individual(self, info, **kwargs):
        Query._check_permissions(
            info.context.user,
            IndividualConfig.gql_group_search_perms
        )
        filters = append_validity_filter(**kwargs)

        group_id = kwargs.get("group__id")
        if not group_id or group_id and not is_valid_uuid(group_id):
            # it will result in empty query
            filters.append(Q(id__lt=0))

        client_mutation_id = kwargs.get("client_mutation_id", None)
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        query = GroupIndividualGQLType.get_queryset(None, info).filter(*filters)
        return gql_optimizer.query(query, info)

    def resolve_group_individual_history(self, info, **kwargs):
        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_group_search_perms)
        filters = append_validity_filter(**kwargs)
        query = GroupIndividual.history.filter(*filters)
        return gql_optimizer.query(query, info)

    def resolve_individual_data_upload_history(self, info, **kwargs):
        filters = append_validity_filter(**kwargs)

        client_mutation_id = kwargs.get("client_mutation_id", None)
        if client_mutation_id:
            wait_for_mutation(client_mutation_id)
            filters.append(Q(mutations__mutation__client_mutation_id=client_mutation_id))

        Query._check_permissions(
            info.context.user,
            IndividualConfig.gql_individual_search_perms
        )
        query = IndividualDataUploadRecords.get_queryset(IndividualDataUploadRecords.objects.filter(*filters), info)
        return gql_optimizer.query(query, info)

    def resolve_group_enrollment_summary(self, info, **kwargs):
        Query._check_permissions(info.context.user,
                                 IndividualConfig.gql_group_search_perms)
        visible = Group.get_queryset(Group.objects.filter(is_deleted=False), info.context.user)
        query = visible
        custom_filters = kwargs.get("customFilters", None)
        check_filter_lookups(info.context.user, Group, custom_filter_lookups(custom_filters))
        benefit_plan_id = kwargs.get("benefitPlanId", None)
        if custom_filters:
            query = CustomFilterWizardStorage.build_custom_filters_queryset(
                Query.module_name,
                "Group",
                custom_filters,
                query,
            )
        # Aggregation for selected groups
        number_of_selected_groups = query.count()

        # Aggregation for total number of groups
        total_number_of_groups = visible.count()
        groups_not_assigned_to_programme = query.\
            filter(is_deleted=False, groupbeneficiary__benefit_plan_id__isnull=True).count()
        groups_assigned_to_programme = number_of_selected_groups - groups_not_assigned_to_programme

        groups_assigned_to_selected_programme = "0"
        number_of_groups_to_upload = number_of_selected_groups
        if benefit_plan_id:
            groups_assigned_to_selected_programme = query. \
                filter(is_deleted=False, groupbeneficiary__benefit_plan_id=benefit_plan_id).count()
            number_of_groups_to_upload = number_of_groups_to_upload - groups_assigned_to_selected_programme

        return GroupSummaryEnrollmentGQLType(
            number_of_selected_groups=number_of_selected_groups,
            total_number_of_groups=total_number_of_groups,
            number_of_groups_not_assigned_to_programme=groups_not_assigned_to_programme,
            number_of_groups_assigned_to_programme=groups_assigned_to_programme,
            number_of_groups_assigned_to_selected_programme=groups_assigned_to_selected_programme,
            number_of_groups_to_upload=number_of_groups_to_upload
        )

    def resolve_global_schema(self, info):
        # The schema describes the register's fields: same right as reading it. The
        # class already defined _check_permissions without calling it here.
        Query._check_permissions(
            info.context.user, IndividualConfig.gql_individual_search_perms
        )
        individual_schema = IndividualConfig.individual_schema
        if individual_schema:
            individual_schema_dict = json.loads(individual_schema)
            return GlobalSchemaType(schema=individual_schema_dict)
        return GlobalSchemaType(schema={})

    @staticmethod
    def _check_permissions(user, perms):
        if type(user) is AnonymousUser or not user.id or not user.has_perms(perms):
            raise PermissionError("Unauthorized")

    @staticmethod
    def _get_location_filters(parent_location, parent_location_level):
        query_key = "uuid"
        for i in range(len(LocationConfig.location_types) - parent_location_level - 1):
            query_key = "parent__" + query_key
        query_key = "location__" + query_key
        return Q(**{query_key: parent_location})


class Mutation(graphene.ObjectType):
    create_individual = CreateIndividualMutation.Field()
    update_individual = UpdateIndividualMutation.Field()
    delete_individual = DeleteIndividualMutation.Field()
    undo_delete_individual = UndoDeleteIndividualMutation.Field()

    create_group = CreateGroupMutation.Field()
    update_group = UpdateGroupMutation.Field()
    delete_group = DeleteGroupMutation.Field()

    add_individual_to_group = CreateGroupIndividualMutation.Field()
    edit_individual_in_group = UpdateGroupIndividualMutation.Field()
    remove_individual_from_group = DeleteGroupIndividualMutation.Field()

    create_group_individuals = CreateGroupIndividualsMutation.Field()
    create_group_and_move_individual = CreateGroupAndMoveIndividualMutation.Field()

    confirm_individual_enrollment = ConfirmIndividualEnrollmentMutation.Field()
    confirm_group_enrollment = ConfirmGroupEnrollmentMutation.Field()
