"""The deployment state machine: which status a deployment may move to from each
one. A deployment runs its phases in order and may fail or be cancelled in any of
them; success, failed and cancelled are final."""

from app.schemas.deployments import DeploymentStatus

TRANSITIONS: dict[DeploymentStatus, frozenset[DeploymentStatus]] = {
    DeploymentStatus.PENDING: frozenset(
        {DeploymentStatus.CLONING, DeploymentStatus.FAILED, DeploymentStatus.CANCELLED}
    ),
    DeploymentStatus.CLONING: frozenset(
        {DeploymentStatus.BUILDING, DeploymentStatus.FAILED, DeploymentStatus.CANCELLED}
    ),
    DeploymentStatus.BUILDING: frozenset(
        {
            DeploymentStatus.DEPLOYING,
            DeploymentStatus.FAILED,
            DeploymentStatus.CANCELLED,
        }
    ),
    DeploymentStatus.DEPLOYING: frozenset(
        {
            DeploymentStatus.HEALTH_CHECKING,
            DeploymentStatus.FAILED,
            DeploymentStatus.CANCELLED,
        }
    ),
    DeploymentStatus.HEALTH_CHECKING: frozenset(
        {DeploymentStatus.SUCCESS, DeploymentStatus.FAILED, DeploymentStatus.CANCELLED}
    ),
    DeploymentStatus.SUCCESS: frozenset(),
    DeploymentStatus.FAILED: frozenset(),
    DeploymentStatus.CANCELLED: frozenset(),
}

# The statuses a deployment never leaves
TERMINAL_STATUSES = frozenset(
    status for status, following in TRANSITIONS.items() if not following
)


class InvalidTransitionError(ValueError):
    """A status change the deployment state machine forbids."""

    def __init__(self, old: DeploymentStatus | None, new: DeploymentStatus) -> None:
        if old is None:
            super().__init__(f"A deployment cannot start as {new}")
        else:
            super().__init__(f"A deployment cannot move from {old} to {new}")


def can_transition(old: DeploymentStatus | None, new: DeploymentStatus) -> bool:
    """Whether a deployment in status `old` may move to `new`. `old` is None for a
    deployment not yet recorded, which may only start as pending."""
    if old is None:
        return new == DeploymentStatus.PENDING
    return new in TRANSITIONS[old]
