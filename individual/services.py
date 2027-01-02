import logging
from datetime import datetime as py_datetime
import json
import uuid
import pandas as pd
from pandas import DataFrame
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction

from core.custom_filters import CustomFilterWizardStorage
from core.models import User
from core.service_errors import ServiceError
from core.services import BaseService
from core.signals import register_service_signal
from django.apps import apps
# from django.utils.translation import gettext as _
from django.db.models import Q, OuterRef, Subquery, Count
from individual.apps import IndividualConfig
from individual.data_masking import check_filter_lookups, check_masked_values_sent_back, custom_filter_lookups, \
    masked_row_fields_holding_the_mask
from individual.models import (
    Individual,
    IndividualDataSource,
    GroupIndividual,
    Group,
    IndividualDataUploadRecords,
    IndividualDataSourceUpload
)
from individual import upload_typing
from individual.task_masking import group_code, person_name
from individual.utils import (
    load_dataframe,
    fetch_summary_of_broken_items
)
from individual.validation import (
    IndividualValidation,
    IndividualDataSourceValidation,
    GroupIndividualValidation,
    GroupValidation, CrateGroupAndMoveIndividualValidation
)
from core.services.utils import check_authentication as check_authentication, output_exception, output_result_success, \
    model_representation
from location.models import Location, LocationManager
from tasks_management.models import Task
from tasks_management.services import UpdateCheckerLogicServiceMixin, CreateCheckerLogicServiceMixin, \
    crud_business_data_builder, DeleteCheckerLogicServiceMixin
from workflow.systems.base import WorkflowHandler

logger = logging.getLogger(__name__)


def refuse_masked_values_sent_back(service, masking_model, obj_data):
    """The failed result of an update that sends a masked value back (``check_masked_values_sent_back``), or
    None; ``obj_data`` is adjusted in place."""
    instance = service.OBJECT_TYPE.objects.filter(id=obj_data.get("id")).first() if obj_data else None
    try:
        check_masked_values_sent_back(service.user, masking_model, instance, obj_data)
    except ValidationError as exc:
        return output_exception(model_name=service.OBJECT_TYPE.__name__, method="update", exception=exc)
    return None


def raise_if_failed(result):
    """Raises the error of a failed service result, so that the caller's transaction rolls back."""
    error = ServiceError.from_dict(result)
    if error:
        error.reraise()


class IndividualService(BaseService, UpdateCheckerLogicServiceMixin, DeleteCheckerLogicServiceMixin):
    @register_service_signal('individual_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    def create_update_task(self, obj_data):
        refused = refuse_masked_values_sent_back(self, "Individual", obj_data)
        if refused:
            return refused
        self._update_json_ext(obj_data)
        return super().create_update_task(obj_data)

    @register_service_signal('individual_service.update')
    def update(self, obj_data):
        refused = refuse_masked_values_sent_back(self, "Individual", obj_data)
        if refused:
            return refused
        self._update_json_ext(obj_data)
        return super().update(obj_data)

    @register_service_signal('individual_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)

    def delete_instance(self, obj_):
        """Deletes the person after ending each of its live memberships through ``GroupIndividualService``, under
        the deleter's row scope; all of it is written or none. Refused while the person is the head or the primary
        recipient of a household with other live members, and when a membership cannot be ended."""
        with transaction.atomic():
            memberships = list(GroupIndividual.objects.filter(individual_id=obj_.id, is_deleted=False)
                               .select_related("group"))
            for membership in memberships:
                self._refuse_leaving_a_household_without_its_head(membership)
            service = GroupIndividualService(self.user)
            for membership in memberships:
                raise_if_failed(service.delete({"id": str(membership.id)}))
            return super().delete_instance(obj_)

    def _refuse_leaving_a_household_without_its_head(self, membership):
        """Raises ValidationError, naming the household, when the membership holds its head or primary recipient
        and the household has other persons as live members."""
        held = [label for label, holds in (
            ("head", membership.role == GroupIndividual.Role.HEAD),
            ("primary recipient", membership.recipient_type == GroupIndividual.RecipientType.PRIMARY),
        ) if holds]
        if not held:
            return
        others = GroupIndividual.objects.filter(group_id=membership.group_id, is_deleted=False) \
            .exclude(individual_id=membership.individual_id)
        if others.exists():
            raise ValidationError(
                f"the person is the {' and '.join(held)} of household {group_code(self.user, membership.group)}, "
                "which has other members")

    @register_service_signal('individual_service.undo_delete')
    @check_authentication
    def undo_delete(self, obj_data):
        try:
            with transaction.atomic():
                self.validation_class.validate_undo_delete(obj_data)
                obj_ = self.OBJECT_TYPE.objects.filter(id=obj_data['id']).first()
                obj_.is_deleted = False
                obj_.save(user=self.user)
                return {
                    "success": True,
                    "message": "Ok",
                    "detail": "Undo Delete",
                }
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="undo_delete", exception=exc)

    @register_service_signal('individual_service.select_individuals_to_benefit_plan')
    def select_individuals_to_benefit_plan(self, custom_filters, benefit_plan_id, status, user):
        check_filter_lookups(user, Individual, custom_filter_lookups(custom_filters))
        individual_query = Individual.get_queryset(Individual.objects.filter(is_deleted=False), user)
        subquery = GroupIndividual.objects.filter(
            individual=OuterRef('pk')
        ).exclude(
            is_deleted=True
        ).values('individual')
        individual_query_with_filters = CustomFilterWizardStorage.build_custom_filters_queryset(
            "individual",
            "Individual",
            custom_filters,
            individual_query,
        )
        individual_query_with_filters = individual_query_with_filters.filter(~Q(pk__in=Subquery(subquery))).distinct()
        if benefit_plan_id:
            individuals_assigned_to_selected_programme = individual_query_with_filters. \
                filter(is_deleted=False, beneficiary__benefit_plan_id=benefit_plan_id)
            individuals_not_assigned_to_selected_programme = individual_query_with_filters.exclude(
                id__in=individuals_assigned_to_selected_programme.values_list('id', flat=True)
            )
            output = {
                "individuals_assigned_to_selected_programme": individuals_assigned_to_selected_programme,
                "individuals_not_assigned_to_selected_programme": individuals_not_assigned_to_selected_programme,
                "individual_query_with_filters": individual_query_with_filters,
                "benefit_plan_id": benefit_plan_id,
                "status": status,
                "user": user,
            }
            return output
        return None

    @register_service_signal('individual_service.create_accept_enrolment_task')
    def create_accept_enrolment_task(self, individual_queryset, benefit_plan_id):
        pass

    def _update_json_ext(self, obj_data):
        if not obj_data or 'json_ext' not in obj_data or 'location_id' not in obj_data:
            return

        json_ext = obj_data['json_ext']
        if not json_ext:
            return

        location_id = obj_data['location_id']
        if location_id:
            location = Location.objects.get(id=location_id)
            json_ext['location_str'] = str(location)
        else:
            json_ext['location_str'] = None

        obj_data['json_ext'] = json_ext

    OBJECT_TYPE = Individual

    def __init__(self, user, validation_class=IndividualValidation):
        super().__init__(user, validation_class)


class IndividualDataSourceService(BaseService):
    @register_service_signal('individual_data_source_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    @register_service_signal('individual_data_source_service.update')
    def update(self, obj_data):
        return super().update(obj_data)

    @register_service_signal('individual_data_source_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)

    OBJECT_TYPE = IndividualDataSource

    def __init__(self, user, validation_class=IndividualDataSourceValidation):
        super().__init__(user, validation_class)


class GroupService(
    BaseService,
    CreateCheckerLogicServiceMixin,
    UpdateCheckerLogicServiceMixin,
    DeleteCheckerLogicServiceMixin
):
    OBJECT_TYPE = Group

    def __init__(self, user, validation_class=GroupValidation):
        super().__init__(user, validation_class)

    @check_authentication
    @register_service_signal('group_service.create')
    def create(self, obj_data):
        try:
            with transaction.atomic():
                individuals_data = obj_data.pop('individuals_data', None)
                result = super().create(obj_data)
                group_id = result.get('data', {}).get('id')

                if not group_id:
                    return result

                if individuals_data:
                    individual_ids = [data["individual_id"] for data in individuals_data]
                    self._update_group_json_ext(group_id, individual_ids)
                    for data in self._in_assembly_order(individuals_data):
                        obj_data = {
                            'group_id': group_id,
                            'individual_id': data.get("individual_id"),
                            'role': data.get("role"),
                            'recipient_type': data.get("recipient_type")
                        }
                        service = GroupIndividualService(self.user)
                        raise_if_failed(service.create(obj_data))
                    self._store_version(group_id)
                    return output_result_success(dict_representation=model_representation(
                        Group.objects.get(id=group_id)))
                return result
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="create", exception=exc)

    def create_update_task(self, obj_data):
        refused = refuse_masked_values_sent_back(self, "Group", obj_data)
        return refused or super().create_update_task(obj_data)

    @check_authentication
    @register_service_signal('group_service.update')
    def update(self, obj_data):
        """Updates the group's fields, then brings its memberships to ``individuals_data`` when given.

        The group row is locked, then a masked value sent back refuses the call before anything is written.
        A call that changes a membership ends with a save that stores the group's version after every
        membership write; a failed membership change rolls the whole call back.
        """
        try:
            with transaction.atomic():
                individuals_data = obj_data.pop('individuals_data', None)
                group_id = obj_data.get('id')
                Group.objects.select_for_update().filter(id=group_id).first()
                refused = refuse_masked_values_sent_back(self, "Group", obj_data)
                if refused:
                    return refused
                result = super().update(obj_data)
                if not individuals_data or not result.get('success'):
                    return result
                if self._apply_memberships(group_id, individuals_data):
                    self._store_version(group_id)
                return output_result_success(dict_representation=model_representation(
                    Group.objects.get(id=group_id)))
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="update", exception=exc)

    def _apply_memberships(self, group_id, individuals_data):
        """Removes the live members ``individuals_data`` does not list and adds the listed persons who never
        had a membership of the group; a person whose membership was deleted is not added again.

        Returns True when a membership changed.
        """
        memberships = GroupIndividual.objects.filter(group_id=group_id)
        live = [membership for membership in memberships if not membership.is_deleted]
        present = {str(membership.individual_id) for membership in memberships}
        listed = {str(data['individual_id']) for data in individuals_data}
        service = GroupIndividualService(self.user)
        changed = False
        for membership in live:
            if str(membership.individual_id) not in listed:
                raise_if_failed(service.delete({'id': membership.id}))
                changed = True
        for data in self._in_assembly_order(individuals_data):
            individual_id = str(data['individual_id'])
            if individual_id in present:
                continue
            raise_if_failed(service.create({
                'group_id': group_id,
                'individual_id': individual_id,
                'role': data.get('role'),
                'recipient_type': data.get('recipient_type'),
            }))
            present.add(individual_id)
            changed = True
        return changed

    def _store_version(self, group_id):
        """Saves the group as stored after its membership writes, under a new version and history record."""
        group = Group.objects.get(id=group_id)
        group.refresh_from_db()
        group.date_updated = py_datetime.now()
        group.save(user=self.user)

    @register_service_signal('group_service.precheck_upload')
    def precheck_upload(self, data_sources):
        """Sent with the ``GroupDataSource`` rows of an upload before its individuals are written, and again with
        the pending ones before its group step processes any.

        The first time, the rows are unsaved: one per group code of the upload, with the members of the group and
        the individuals the upload updates, not those it creates, then one whose ``code`` is None with the
        individuals updated by rows without a group code. An individual that a row updates has ``updated`` set. An
        import without a group code sends nothing.
        A receiver bound before this signal refuses the upload by raising: no individual and no group is written,
        and the exception's message is the reason the upload fails. What a receiver locks the first time stays
        locked until the groups are written; an import queued to celery asks again in its task.
        """
        return data_sources

    @staticmethod
    def _in_assembly_order(individuals_data):
        """Save a declared primary recipient first, then the head, then everyone else.

        Every GroupIndividual save appoints a fallback primary recipient if the group has
        none yet. Saving members in payload order lets that fallback pick whichever member
        happens to come first - and once a primary exists it is never reconsidered, so a
        head saved later is not made primary. The sort is stable, so the remaining members
        keep their payload order.
        """
        def rank(data):
            if data.get("recipient_type") == GroupIndividual.RecipientType.PRIMARY:
                return 0
            if data.get("role") == GroupIndividual.Role.HEAD:
                return 1
            return 2
        return sorted(individuals_data, key=rank)

    @register_service_signal('group_service.delete')
    def delete(self, obj_data):
        # if there ever was a requirement to undo group delete, remember to use members from json_ext, you will avoid
        # adding individuals that had been deleted from the group before group deletion
        with transaction.atomic():
            group_id = obj_data.get('id')
            # A former membership is already ended and keeps its dates.
            group_individuals = GroupIndividual.objects.filter(group_id=group_id, is_deleted=False)
            for group_individual in group_individuals:
                # cant use .delete() on query since it will completely remove instances from db instead of marking
                # them as isDeleted
                group_individual.delete(user=self.user)
            return super().delete(obj_data)

    @transaction.atomic
    def _update_group_json_ext(self, group_id, individual_ids):
        # it makes sure GroupIndividual .save() won't add each individual separately to group json_ext
        # because their ids will be already there
        group = Group.objects.get(id=group_id)
        group_members = {
            str(individual.id): f"{individual.first_name} {individual.last_name}"
            for individual in Individual.objects.filter(id__in=individual_ids)
        }
        group.json_ext["members"] = group_members
        group.save(user=self.user)
        return group

    @register_service_signal('group_service.select_groups_to_benefit_plan')
    def select_groups_to_benefit_plan(self, custom_filters, benefit_plan_id, status, user):
        check_filter_lookups(user, Group, custom_filter_lookups(custom_filters))
        group_query = Group.get_queryset(Group.objects.filter(is_deleted=False), user)
        # criteria will be based on head of the group
        group_query_with_filters = CustomFilterWizardStorage.build_custom_filters_queryset(
            "individual",
            "Group",
            custom_filters,
            group_query,
        )
        if benefit_plan_id:
            groups_assigned_to_selected_programme = group_query_with_filters. \
                filter(is_deleted=False, groupbeneficiary__benefit_plan_id=benefit_plan_id)
            groups_not_assigned_to_selected_programme = group_query_with_filters.exclude(
                id__in=groups_assigned_to_selected_programme.values_list('id', flat=True)
            )
            output = {
                "groups_assigned_to_selected_programme": groups_assigned_to_selected_programme,
                "groups_not_assigned_to_selected_programme": groups_not_assigned_to_selected_programme,
                "group_query_with_filters": group_query_with_filters,
                "benefit_plan_id": benefit_plan_id,
                "status": status,
                "user": user,
            }
            return output
        return None


class CreateGroupAndMoveIndividualService(CreateCheckerLogicServiceMixin):
    OBJECT_TYPE = Group

    def __init__(self, user, validation_class=CrateGroupAndMoveIndividualValidation):
        self.user = user
        self.validation_class = validation_class

    @check_authentication
    @register_service_signal('create_group_and_move_individual.create')
    def create(self, obj_data):
        try:
            with transaction.atomic():
                self.validation_class.validate_create(self.user, **obj_data)
                group_data = {key: value for key, value in obj_data.items() if key != 'group_individual_id'}
                group_individual_id = obj_data['group_individual_id']
                group = GroupService(self.user).create(group_data)
                raise_if_failed(group)
                raise_if_failed(GroupIndividualService(self.user).update(
                    {'id': group_individual_id, 'group_id': group['data']['id']}))
                return {**group, 'detail': group_individual_id}
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="create", exception=exc)

    def _adjust_create_task_data(self, entity, obj_data):
        """The task's data is stored as JSON: the ids of ``individuals_data`` are written as text."""
        return super()._adjust_create_task_data(entity, json.loads(json.dumps(obj_data, cls=DjangoJSONEncoder)))

    def _business_data_serializer(self, data):
        def serialize(key, value):
            if key == 'group_individual_id':
                group_individual = GroupIndividual.objects.get(id=value)
                return person_name(self.user, group_individual.individual)
            return value

        serialized_data = crud_business_data_builder(data, serialize)
        # TODO change to group code
        serialized_data['incoming_data']["id"] = 'NEW_GROUP'
        return serialized_data


class GroupIndividualService(BaseService, UpdateCheckerLogicServiceMixin):
    OBJECT_TYPE = GroupIndividual

    def __init__(self, user, validation_class=GroupIndividualValidation):
        super().__init__(user, validation_class)

    @register_service_signal('groupindividual_service.create')
    def create(self, obj_data):
        return super().create(obj_data)

    def create_update_task(self, obj_data):
        refused = refuse_masked_values_sent_back(self, "GroupIndividual", obj_data)
        if refused:
            return refused
        if not obj_data.get('group_id'):
            stored = GroupIndividual.objects.filter(id=obj_data.get('id'), is_deleted=False)
            obj_data = {**obj_data, 'group_id': stored.values_list('group_id', flat=True).first()}
        return super().create_update_task(obj_data)

    @check_authentication
    @register_service_signal('groupindividual_service.update')
    def update(self, obj_data):
        """Updates the membership, or moves the person when ``group_id`` is another household than its own; left
        out or null, the household is kept. The call is written whole or not at all. The households, then the
        membership are locked, so that two moves of a person at once do not both create one."""
        try:
            with transaction.atomic():
                refused = refuse_masked_values_sent_back(self, "GroupIndividual", obj_data)
                if refused:
                    return refused
                group_individual_id = obj_data.get('id')
                # Households are locked before their memberships, in id order, as the writes that add a member do.
                own = GroupIndividual.objects.filter(id=group_individual_id).values('group_id')
                list(Group.objects.select_for_update().filter(Q(id__in=own) | Q(id=obj_data.get('group_id')))
                     .order_by('id').values_list('id', flat=True))
                group_individual = GroupIndividual.objects.select_for_update().filter(
                    id=group_individual_id, is_deleted=False).first()
                if not group_individual:
                    raise ValueError(f"no GroupIndividual found with this id {group_individual_id}")

                obj_data = {**obj_data, 'group_id': obj_data.get('group_id') or group_individual.group_id}
                if str(group_individual.group_id) == str(obj_data['group_id']):
                    return super().update(obj_data)
                return self._move(group_individual, obj_data)
        except Exception as exc:
            return output_exception(model_name=self.OBJECT_TYPE.__name__, method="update", exception=exc)

    def _move(self, membership, obj_data):
        """Ends ``membership``, then creates the one of the household ``obj_data`` gives; raises when either is
        refused, within the caller's transaction.

        The new membership keeps the person and the ``json_ext`` that ``obj_data`` leaves out. The role and the
        recipient type are those of a household: the new membership has the ones ``obj_data`` gives, or none.
        """
        moved = {'individual_id': membership.individual_id, 'json_ext': membership.json_ext, **obj_data}
        del moved['id']
        raise_if_failed(self.delete({'id': membership.id}))
        result = self.create(moved)
        raise_if_failed(result)
        return result

    @register_service_signal('groupindividual_service.delete')
    def delete(self, obj_data):
        return super().delete(obj_data)

    def _business_data_serializer(self, data):
        def serialize(key, value):
            if key == 'id':
                group_individual = GroupIndividual.objects.get(id=value)
                return person_name(self.user, group_individual.individual)
            if key == 'group_id':
                group = Group.objects.get(id=value)
                return group_code(self.user, group)
            return value

        serialized_data = crud_business_data_builder(data, serialize)
        return serialized_data


class GroupAndGroupIndividualAlignmentService:
    """
        Service used in overridden .save() of GroupIndividual model.
    """

    def __init__(self, user):
        self.user = user

    def handle_head_change(self, group_individual_id, role, group_id):
        """
            Method used for making sure that during head change, the old one is set to default role.
        """
        if role == GroupIndividual.Role.HEAD:
            self._change_head(group_individual_id, group_id)

    def handle_primary_recipient_change(self, group_individual_id, recipient_type, group_id):
        """
            Method used for making sure that during primary recipient change, the old one is set to default role.
        """
        if recipient_type == GroupIndividual.RecipientType.PRIMARY:
            self._change_primary(group_individual_id, group_id)

    def update_json_ext_for_group(self, group):
        """
        This method ensures that json_ext of a group is up-to-date with its roles and members.
        """
        group_individuals = GroupIndividual.objects.filter(group_id=group.id, is_deleted=False)
        head = group_individuals.filter(role=GroupIndividual.Role.HEAD).first()
        primary = group_individuals.filter(recipient_type=GroupIndividual.RecipientType.PRIMARY).first()
        secondary = group_individuals.filter(recipient_type=GroupIndividual.RecipientType.SECONDARY).first()

        group_members = {
            str(individual.individual.id): f"{individual.individual.first_name} {individual.individual.last_name}"
            for individual in group_individuals
        }

        head_str = f'{head.individual.first_name} {head.individual.last_name}' if head else None
        head_id = str(head.individual.id) if head else None
        head_json_ext = head.individual.json_ext if head and head.individual.json_ext else {}

        primary_str = f'{primary.individual.first_name} {primary.individual.last_name}' if primary else None
        primary_id = str(primary.individual.id) if primary else None

        secondary_str = f'{secondary.individual.first_name} {secondary.individual.last_name}' if secondary else None
        secondary_id = str(secondary.individual.id) if secondary else None

        changes_to_save = {}
        # The head's json_ext is copied onto the group: a head value set to None clears the
        # group's value. Keys the head lacks are the household's own and are kept, as are
        # the keys listed in group_json_ext_keys_not_copied_from_head.
        keys_not_copied = set(IndividualConfig.group_json_ext_keys_not_copied_from_head or ())
        for key, value in head_json_ext.items():
            if key in keys_not_copied:
                continue
            if value is None:
                group.json_ext.pop(key, None)
            else:
                group.json_ext[key] = value

        current_members = group.json_ext.get("members", {})
        additional_members = {k: v for k, v in group_members.items() if k not in current_members}
        remove_members = {k: v for k, v in current_members.items() if k not in group_members}
        updated_members = {**current_members, **additional_members}
        for member_id in remove_members:
            updated_members.pop(member_id, None)

        if current_members != updated_members:
            changes_to_save["members"] = updated_members

        if group.json_ext.get("head") != head_str:
            changes_to_save["head"] = head_str

        if group.json_ext.get("head_id") != head_id:
            changes_to_save["head_id"] = head_id

        if group.json_ext.get("primary_recipient") != primary_str:
            changes_to_save["primary_recipient"] = primary_str

        if group.json_ext.get("primary_recipient_id") != primary_id:
            changes_to_save["primary_recipient_id"] = primary_id

        if group.json_ext.get("secondary_recipient") != secondary_str:
            changes_to_save["secondary_recipient"] = secondary_str

        if group.json_ext.get("secondary_recipient_id") != secondary_id:
            changes_to_save["secondary_recipient_id"] = secondary_id

        if changes_to_save:
            group.json_ext.update(changes_to_save)
            group.save(update_fields=['json_ext', 'version', 'date_updated', 'user_updated'], user=self.user)

    def handle_assure_primary_recipient_in_group(self, group, recipient_type):
        """
            Making sure that group has a head.
        """
        if recipient_type == GroupIndividual.RecipientType.PRIMARY:
            return
        self._assure_primary_recipient_in_group(group)

    def ensure_location_consistent(self, group, individual, role):
        if group.location_id == individual.location_id:
            return

        if group.location_id is None:
            if role == GroupIndividual.Role.HEAD:
                group.location_id = individual.location_id
                group.save(user=self.user)
            # Only the head gives a group its location. Until the group has one, a member's
            # own location is the only record of where they live - overwriting it with None
            # destroys valid data without making anything consistent. A group whose head is
            # never added (e.g. the head's record was rejected on import) would otherwise
            # leave every one of its members with no location at all.
            return

        individual.location_id = group.location_id
        individual.save(user=self.user)

    def _assure_primary_recipient_in_group(self, group):
        group_individuals = GroupIndividual.objects.filter(group=group, is_deleted=False)
        primary_exists = group_individuals.filter(recipient_type=GroupIndividual.RecipientType.PRIMARY).exists()
        head_exists = group_individuals.filter(role=GroupIndividual.Role.HEAD).exists()

        if primary_exists:
            return

        # Prefer the head when the group has one. `first()` is unordered, so without
        # this the primary recipient is whichever member the database happens to return
        # - in a benefit context that decides who gets paid.
        new_primary = group_individuals.filter(role=GroupIndividual.Role.HEAD).first() \
            or group_individuals.first()

        if not new_primary:
            return

        new_primary.recipient_type = GroupIndividual.RecipientType.PRIMARY
        # Only appoint a head if this member has no role of its own. Overwriting a
        # declared role destroys it: the member is created with, say, SON, is promoted
        # to HEAD here because the group is still being assembled and has no head yet,
        # and when the real head is created moments later `_change_head` sets this
        # member's role to None - SON is gone, and nothing reports it.
        if not head_exists and not new_primary.role:
            new_primary.role = GroupIndividual.Role.HEAD
        new_primary.save(user=self.user)

    def _change_head(self, group_individual_id, group_id):
        heads_queryset = GroupIndividual.objects.filter(group_id=group_id, role=GroupIndividual.Role.HEAD)
        old_head = heads_queryset.exclude(id=group_individual_id).first()

        if not old_head:
            return

        old_head.role = None
        old_head.save(user=self.user)

    def _change_primary(self, group_individual_id, group_id):
        primaries_queryset = GroupIndividual.objects.filter(
            group_id=group_id, recipient_type=GroupIndividual.RecipientType.PRIMARY
        )
        old_primary = primaries_queryset.exclude(id=group_individual_id).first()

        if not old_primary:
            return

        old_primary.recipient_type = None
        old_primary.save(user=self.user)


class IndividualImportService:
    import_loaders = {
        # .csv
        'text/csv': lambda f: upload_typing.read_csv(f),
        # .xlsx
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': lambda f: upload_typing.read_excel(f),
        # .ods
        'application/vnd.oasis.opendocument.spreadsheet': lambda f: upload_typing.read_excel(f),
    }

    def __init__(self, user):
        super().__init__()
        self.user = user

    @register_service_signal('individual.import_individuals')
    def import_individuals(self,
                           import_file: InMemoryUploadedFile,
                           workflow: WorkflowHandler,
                           group_aggregation_column: str):
        from individual.import_pipeline import is_pipeline_workflow, register_upload

        if is_pipeline_workflow(workflow.name):
            # The pipeline reads the stored file itself, in chunks.
            upload = register_upload(self.user, import_file)
        else:
            upload = self._save_sources(import_file)
        self._create_individual_data_upload_records(workflow, upload, group_aggregation_column)
        self._trigger_workflow(workflow, upload)
        return {'success': True, 'data': {'upload_uuid': upload.uuid}}

    @transaction.atomic
    def _save_sources(self, import_file):
        # Method separated as workflow execution must be independent of the atomic transaction.
        upload = self._create_upload_entry(import_file.name)
        dataframe = self._load_import_file(import_file)
        self._validate_dataframe(dataframe)
        self._save_data_source(dataframe, upload)
        return upload

    @transaction.atomic
    def _create_individual_data_upload_records(self, workflow, upload, group_aggregation_column):
        record = IndividualDataUploadRecords(
            data_upload=upload,
            workflow=workflow.name,
            json_ext={"group_aggregation_column": group_aggregation_column}
        )
        record.save(user=self.user)

    def validate_import_individuals(self, upload_id: uuid, individual_sources, refuse_mask_placeholder=False):
        """Validates the upload rows and stores their errors; ``refuse_mask_placeholder`` refuses a row whose
        masked field holds the string mask (an update upload, where it would replace the stored value)."""
        dataframe = load_dataframe(individual_sources)
        validated_dataframe, invalid_items = self._validate_possible_individuals(
            dataframe,
            upload_id,
            refuse_mask_placeholder,
        )
        return {'success': True, 'data': validated_dataframe, 'summary_invalid_items': invalid_items}

    def synchronize_data_for_reporting(self, upload_id: uuid):
        if 'opensearch_reports' in apps.app_configs:
            from individual.documents import IndividualDocument

            individuals = Individual.objects.filter(individualdatasource__upload=upload_id)
            if not individuals:
                return

            IndividualDocument().update(individuals, 'index')

    @staticmethod
    def process_chunk(
        chunk,
        properties,
        unique_validations,
        loc_name_code_district_ids_from_db,
        user_allowed_loc_ids,
        duplicate_village_name_code_tuples,
    ):
        validated_dataframe = []

        for __, row in chunk.iterrows():
            field_validation = {'row': row.to_dict(), 'validations': {}}
            for field, field_properties in properties.items():

                # Validation Calculation
                if "validationCalculation" in field_properties and field in row:
                    field_validation['validations'][field] = IndividualImportService._handle_validation_calculation(row, field, field_properties)

                # Uniqueness Check
                if "uniqueness" in field_properties and field in row:
                    field_validation['validations'][f'{field}_uniqueness'] = IndividualImportService._handle_uniqueness(row, field, unique_validations)

            if 'location_name' in chunk.columns:
                field_validation['validations']['location_name'] = (
                    IndividualImportService._validate_location(
                        row.location_name,
                        row.location_code,
                        loc_name_code_district_ids_from_db,
                        user_allowed_loc_ids,
                        duplicate_village_name_code_tuples,
                    )
                )

            validated_dataframe.append(field_validation)

        return validated_dataframe

    def _validate_possible_individuals(self, dataframe: DataFrame, upload_id: uuid, refuse_mask_placeholder=False):
        schema_dict = json.loads(IndividualConfig.individual_schema)
        properties = schema_dict.get("properties", {})

        unique_fields = [field for field, props in properties.items() if "uniqueness" in props]
        unique_validations = {}
        if unique_fields:
            unique_validations = {
                field: dataframe[field].duplicated(keep=False)
                for field in unique_fields
            }

        check_location = 'location_name' in dataframe.columns
        if check_location:
            # Issue a single DB query instead of per row for efficiency
            loc_name_code_district_ids_from_db = self._query_location_district_ids(dataframe)
            user_allowed_loc_ids = LocationManager().get_allowed_ids(self.user)
            duplicate_village_name_code_tuples = self._query_duplicate_village_name_code()
        else:
            loc_name_code_district_ids_from_db = None
            user_allowed_loc_ids = None
            duplicate_village_name_code_tuples = None

        # TODO: Use ProcessPoolExecutor after resolving django dependency loading issue
        validated_dataframe = IndividualImportService.process_chunk(
            dataframe,
            properties,
            unique_validations,
            loc_name_code_district_ids_from_db,
            user_allowed_loc_ids,
            duplicate_village_name_code_tuples,
        )
        if refuse_mask_placeholder:
            for field_validation in validated_dataframe:
                for field in masked_row_fields_holding_the_mask(field_validation['row']):
                    field_validation['validations'][f'{field}_mask_placeholder'] = {
                        'success': False,
                        'field_name': field,
                        'note': f"'{field}' holds the mask placeholder, which is not a value",
                    }

        self.save_validation_error_in_data_source_bulk(validated_dataframe)
        invalid_items = fetch_summary_of_broken_items(upload_id)
        return validated_dataframe, invalid_items

    @staticmethod
    def _query_location_district_ids(df):
        unique_tuples = df[['location_name', 'location_code']].drop_duplicates()
        query = Q()
        for __, row in unique_tuples.iterrows():
            query |= Q(name=row['location_name'], code=row['location_code'])
        locations = Location.objects.filter(type="V", *Location.filter_validity()).filter(query)
        return {(loc.name, loc.code): loc.parent.parent.id for loc in locations}

    @staticmethod
    def _query_duplicate_village_name_code():
        return (
            Location.objects
            .filter(type="V", *Location.filter_validity())
            .values('name', 'code')
            .annotate(name_count=Count('id'))
            .filter(name_count__gt=1)
            .values_list('name', 'code')
        )

    @staticmethod
    def _validate_location(
        location_name,
        location_code,
        loc_name_code_district_ids_from_db,
        user_allowed_loc_ids,
        duplicate_village_name_code_tuples
    ):
        result = {
            'field_name': 'location_name',
        }
        if (pd.isna(location_name) or location_name == "") and (pd.isna(location_code) or location_code == ""):
            result['success'] = True
        elif loc_name_code_district_ids_from_db is None and user_allowed_loc_ids is None:
            result['success'] = True
        elif (location_name, location_code) not in loc_name_code_district_ids_from_db:
            result['success'] = False
            result['note'] = f"Location with name '{location_name}' and code '{location_code}' is not valid. Please check the spelling against the list of locations in the system."
        elif (location_name, location_code) in duplicate_village_name_code_tuples:
            result['success'] = False
            result['note'] = f"Location with name '{location_name}' and code '{location_code}' is ambiguous, because there are more than one location with this name and code found in the system."
        elif loc_name_code_district_ids_from_db[(location_name, location_code)] not in user_allowed_loc_ids:
            result['success'] = False
            result['note'] = f"Location with name '{location_name}' and code '{location_code}' is outside the current user's location permissions."
        else:
            result['success'] = True
        return result

    @staticmethod
    def _handle_uniqueness(row, field, unique_validations):
        success = not unique_validations[field].loc[row.name]
        result = {
            "success": success,
            "field_name": field,
        }
        if not success:
            result["note"] = f"'{field}' Field value '{row[field]}' is duplicated"
        return result

    @staticmethod
    def _handle_validation_calculation(row, field, field_properties):
        validation_calculation = field_properties.get("validationCalculation", {}).get("name")
        if not validation_calculation:
            raise ValueError("Missing validation name")
        calculation_uuid = IndividualConfig.validation_calculation_uuid
        calculation = None
        if apps.is_installed("calculation"):
            from calculation.services import get_calculation_object
            calculation = get_calculation_object(calculation_uuid)
        if calculation is None:
            return {
                "success": False,
                "field_name": field,
                "note": f"'{field}' cannot be validated: no validation calculation is available "
                        f"for rule '{calculation_uuid}'",
            }
        result_row = calculation.calculate_if_active_for_object(
            validation_calculation,
            calculation_uuid,
            field_name=field,
            field_value=row[field],
        )
        return result_row

    def _create_upload_entry(self, filename):
        upload = IndividualDataSourceUpload(source_name=filename, source_type='individual import')
        upload.save(username=self.user.login_name)
        return upload

    def _validate_dataframe(self, dataframe: pd.DataFrame):
        if dataframe is None:
            raise ValueError("Unknown error while loading import file")
        if dataframe.empty:
            raise ValueError("Import file is empty")

    def _load_import_file(self, import_file) -> pd.DataFrame:
        if import_file.content_type not in self.import_loaders:
            raise ValueError("Unsupported content type: {}".format(import_file.content_type))

        return self.import_loaders[import_file.content_type](import_file)

    def _save_data_source(self, dataframe: pd.DataFrame, upload: IndividualDataSourceUpload):
        data_source_objects = []
        properties = upload_typing.schema_properties()

        for number, (__, row) in enumerate(dataframe.iterrows()):
            ds = IndividualDataSource(
                upload=upload,
                json_ext=upload_typing.typed_record(json.loads(row.to_json()), properties),
                validations={'row': number},
                user_created=self.user,
                user_updated=self.user,
                uuid=uuid.uuid4()
            )
            data_source_objects.append(ds)

        IndividualDataSource.objects.bulk_create(data_source_objects)

    def _trigger_workflow(self,
                          workflow: WorkflowHandler,
                          upload: IndividualDataSourceUpload):
        try:
            # Before the run in order to avoid racing conditions
            upload.status = IndividualDataSourceUpload.Status.TRIGGERED
            upload.save(username=self.user.login_name)

            result = workflow.run({
                # Core user UUID required
                'user_uuid': str(User.objects.get(username=self.user.login_name).id),
                'upload_uuid': str(upload.uuid),
            })

            # Conditions are safety measure for workflows. Usually handles like PythonHandler or LightningHandler
            #  should follow this pattern but return type is not determined in workflow.run abstract.
            if result and isinstance(result, dict) and result.get('success') is False:
                raise ValueError(result.get('message', 'Unexpected error during the workflow execution'))
        except ValueError as e:
            from individual.import_pipeline import failure_error
            upload.status = IndividualDataSourceUpload.Status.FAIL
            upload.error = failure_error(upload.id, {'workflow': str(e)})
            upload.save(username=self.user.login_name)
            return upload

    def save_validation_error_in_data_source_bulk(self, validated_dataframe):
        """Stores each row's validation errors; the row number staged with it is kept."""
        data_sources_to_update = []
        ids = [field_validation['row']['id'] for field_validation in validated_dataframe]
        numbers = dict(IndividualDataSource.objects.filter(id__in=ids).values_list('id', 'validations__row'))

        for field_validation in validated_dataframe:
            row = field_validation['row']
            error_fields = []

            for key, value in field_validation['validations'].items():
                if not value.get('success', False):
                    error_fields.append({
                        "field_name": value.get('field_name'),
                        "note": value.get('note')
                    })

            data_sources_to_update.append(
                IndividualDataSource(
                    id=row['id'],
                    validations={'validation_errors': error_fields,
                                 **({'row': numbers[row['id']]} if numbers.get(row['id']) is not None else {})}
                )
            )

        if data_sources_to_update:
            # Batched: one UPDATE ... CASE over every row grows much faster than the
            # row count, and never finished for 100,000 rows.
            IndividualDataSource.objects.bulk_update(data_sources_to_update, ['validations'], batch_size=1000)

    def create_task_with_importing_valid_items(self, upload_id: uuid):
        if IndividualConfig.enable_maker_checker_for_individual_upload:
            IndividualTaskCreatorService(self.user) \
                .create_task_with_importing_valid_items(upload_id)
        else:
            record = IndividualDataUploadRecords.objects.get(
                data_upload_id=upload_id,
                is_deleted=False
            )
            from individual.import_pipeline import valid_items_workflow
            from individual.signals.on_validation_import_valid_items import IndividualItemsImportTaskCompletionEvent
            IndividualItemsImportTaskCompletionEvent(
                valid_items_workflow(record),
                record,
                record.data_upload.id,
                self.user
            ).run_workflow()

    def create_task_with_update_valid_items(self, upload_id: uuid):
        # Resolve automatically if maker-checker not enabled
        if IndividualConfig.enable_maker_checker_for_individual_update:
            IndividualTaskCreatorService(self.user) \
                .create_task_with_update_valid_items(upload_id)
        else:
            record = IndividualDataUploadRecords.objects.get(
                data_upload_id=upload_id,
                is_deleted=False
            )
            from individual.signals.on_validation_import_valid_items import IndividualItemsUploadTaskCompletionEvent
            IndividualItemsUploadTaskCompletionEvent(
                IndividualConfig.validation_upload_valid_items_workflow,
                record,
                record.data_upload.id,
                self.user
            ).run_workflow()


class IndividualTaskCreatorService:

    def __init__(self, user):
        self.user = user

    def create_task_with_importing_valid_items(self, upload_id: uuid):
        self._create_task(upload_id, IndividualConfig.validation_import_valid_items)

    def create_task_with_update_valid_items(self, upload_id: uuid):
        self._create_task(upload_id, IndividualConfig.validation_upload_valid_items)

    @register_service_signal('individual.update_task')
    @transaction.atomic()
    def _create_task(self, upload_id, business_event):
        from tasks_management.services import TaskService
        from tasks_management.apps import TasksManagementConfig
        upload_record = IndividualDataUploadRecords.objects.get(
            data_upload_id=upload_id,
            is_deleted=False
        )
        json_ext = {
            'source_name': upload_record.data_upload.source_name,
            'workflow': upload_record.workflow,
            'percentage_of_invalid_items': self.__calculate_percentage_of_invalid_items(upload_id),
            'data_upload_id': str(upload_id),
            'group_aggregation_column':
                upload_record.json_ext.get('group_aggregation_column')
                if isinstance(upload_record.json_ext, dict)
                else None,
        }
        TaskService(self.user).create({
            'source': 'import_valid_items',
            'entity': upload_record,
            'status': Task.Status.RECEIVED,
            'executor_action_event': TasksManagementConfig.default_executor_event,
            'business_event': business_event,
            'json_ext': json_ext
        })

        data_upload = upload_record.data_upload
        data_upload.status = IndividualDataSourceUpload.Status.WAITING_FOR_VERIFICATION
        data_upload.save(user=self.user)

    def __calculate_percentage_of_invalid_items(self, upload_id):
        rows = IndividualDataSource.objects.filter(upload_id=upload_id, is_deleted=False)
        number_of_valid_items = rows.filter(validations__validation_errors=[]).count()
        number_of_invalid_items = rows.count() - number_of_valid_items
        total_items = number_of_invalid_items + number_of_valid_items

        if total_items == 0:
            percentage_of_invalid_items = 0
        else:
            percentage_of_invalid_items = (number_of_invalid_items / total_items) * 100

        percentage_of_invalid_items = round(percentage_of_invalid_items, 2)
        return percentage_of_invalid_items
