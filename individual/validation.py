from django.utils.translation import gettext as _
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.contrib.contenttypes.models import ContentType

from individual.models import Individual, IndividualDataSource, GroupIndividual, Group
from core.models import target_queryset
from core.validation import BaseModelValidation, ObjectExistsValidationMixin
from tasks_management.models import Task


class IndividualValidation(BaseModelValidation, ObjectExistsValidationMixin):
    OBJECT_TYPE = Individual

    @classmethod
    def validate_undo_delete(cls, data):
        errors = []
        individual_id = data.get('id')
        cls.validate_object_exists(individual_id)
        is_deleted = Individual.objects.filter(id=individual_id, is_deleted=True).exists()
        if not is_deleted:
            errors += [_("individual.validation.validate_undo_delete.individual_not_deleted") % {
                'id': individual_id
            }]

        return errors


class IndividualDataSourceValidation(BaseModelValidation):
    OBJECT_TYPE = IndividualDataSource


class GroupValidation(BaseModelValidation):
    OBJECT_TYPE = Group
    # TODO: validate group code unique


class CrateGroupAndMoveIndividualValidation:
    @classmethod
    def validate_create(cls, user, **data):
        """Refuses a membership that has ended or that ``user`` may not read."""
        GroupValidation.validate_create(user, **data)
        memberships = target_queryset(GroupIndividual, user)
        if not memberships.filter(id=data.get('group_individual_id'), is_deleted=False).exists():
            raise ValidationError(
                _("individual.validation.validate_create_group_and_individual.group_individual_does_not_exist"))


class GroupIndividualValidation(BaseModelValidation):
    OBJECT_TYPE = GroupIndividual

    @classmethod
    def validate_create(cls, user, **data):
        errors = check_if_group_id(data) or validate_not_already_member(data['group_id'], data.get('individual_id'))
        if errors:
            raise ValidationError(errors)

    @classmethod
    def validate_update(cls, user, **data):
        errors = [
            *check_if_group_id(data),
            *validate_group_task_pending(data),
            *validate_new_place_not_taken(data),
        ]
        if errors:
            raise ValidationError(errors)


def check_if_group_id(data):
    group_id = data.get('group_id')

    if group_id:
        return []

    return [{"message": _("individual.validation.check_if_group_id")}]


def validate_not_already_member(group_id, individual_id):
    """Refuses a second live membership of a person in a household. The household stays locked until the
    transaction ends, so that of two additions at once the second reads the first."""
    if not individual_id:
        return []
    Group.objects.select_for_update().filter(id=group_id).first()
    if GroupIndividual.objects.filter(group_id=group_id, individual_id=individual_id, is_deleted=False).exists():
        return [{"message": _("individual.validation.already_member")}]
    return []


def validate_new_place_not_taken(data):
    """``validate_not_already_member`` for an update that gives the membership another person or household."""
    group_id, individual_id = data.get('group_id'), data.get('individual_id')
    if GroupIndividual.objects.filter(id=data.get('id'), group_id=group_id, individual_id=individual_id).exists():
        return []
    return validate_not_already_member(group_id, individual_id)


def validate_group_task_pending(data):
    group_id = data.get('group_id')
    content_type_groupindividual = ContentType.objects.get_for_model(GroupIndividual)
    content_type_group = ContentType.objects.get_for_model(Group)
    groupindividual_ids = list(GroupIndividual.objects.filter(group_id=group_id).values_list('id', flat=True))

    is_groupindividual_task = Task.objects.filter(
        Q(status=Task.Status.RECEIVED) | Q(status=Task.Status.ACCEPTED),
        entity_type=content_type_groupindividual,
        entity_id__in=groupindividual_ids,
    ).exists()

    is_group_task = Task.objects.filter(
        Q(status=Task.Status.RECEIVED) | Q(status=Task.Status.ACCEPTED),
        entity_type=content_type_group,
        entity_id=group_id,
    ).exists()

    if is_groupindividual_task or is_group_task:
        return [{"message": _("individual.validation.validate_group_task_pending") % {
            'group_id': group_id
        }}]
    return []
