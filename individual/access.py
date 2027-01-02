"""The checks a lookup by node id makes on its caller, in this order: signed in, then the right."""
from django.core.exceptions import PermissionDenied

from core.gql_errors import AuthenticationRequired
from individual.apps import IndividualConfig


def check_signed_in(user):
    """Refuses a caller who is not signed in as core does, with ``AuthenticationRequired``: the GraphQL view
    answers it with HTTP 401 and the code UNAUTHENTICATED, which fe-core reads as an ended session."""
    if user is None or getattr(user, "is_anonymous", True) or not getattr(user, "id", None):
        raise AuthenticationRequired()


class NodeRightMixin:
    """A node type whose lookup by node id needs the right ``node_perms`` names in ``IndividualConfig``: the one
    the list query of the type checks. Only the ``node`` field calls ``get_node``; a row reached through a
    relation is given under the checks of the type the relation starts from."""

    node_perms = None

    @classmethod
    def get_node(cls, info, id):
        check_signed_in(info.context.user)
        if not info.context.user.has_perms(getattr(IndividualConfig, cls.node_perms)):
            raise PermissionDenied("Unauthorized")
        return super().get_node(info, id)
