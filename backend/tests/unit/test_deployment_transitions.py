import itertools

import pytest
from sqlalchemy.orm.attributes import set_committed_value

from app.models import DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.utils.deployments.transitions import (
    TERMINAL_STATUSES,
    InvalidTransitionError,
    can_transition,
)

PENDING = DeploymentStatus.PENDING
CLONING = DeploymentStatus.CLONING
BUILDING = DeploymentStatus.BUILDING
DEPLOYING = DeploymentStatus.DEPLOYING
HEALTH_CHECKING = DeploymentStatus.HEALTH_CHECKING
SUCCESS = DeploymentStatus.SUCCESS
FAILED = DeploymentStatus.FAILED
CANCELLED = DeploymentStatus.CANCELLED

# The documented state machine: the statuses a deployment may move to from each
DOCUMENTED_TRANSITIONS = {
    PENDING: {CLONING, FAILED, CANCELLED},
    CLONING: {BUILDING, FAILED, CANCELLED},
    BUILDING: {DEPLOYING, FAILED, CANCELLED},
    DEPLOYING: {HEALTH_CHECKING, FAILED, CANCELLED},
    HEALTH_CHECKING: {SUCCESS, FAILED, CANCELLED},
    SUCCESS: set(),
    FAILED: set(),
    CANCELLED: set(),
}


def test_the_table_lists_every_status() -> None:
    assert DOCUMENTED_TRANSITIONS.keys() == set(DeploymentStatus)


@pytest.mark.parametrize(
    ("old", "new"), list(itertools.product(DOCUMENTED_TRANSITIONS, repeat=2))
)
def test_a_transition_is_allowed_only_where_documented(
    old: DeploymentStatus, new: DeploymentStatus
) -> None:
    assert can_transition(old, new) is (new in DOCUMENTED_TRANSITIONS[old])


@pytest.mark.parametrize("new", list(DeploymentStatus))
def test_a_deployment_not_yet_recorded_starts_as_pending(
    new: DeploymentStatus,
) -> None:
    assert can_transition(None, new) is (new == PENDING)


def test_success_failed_and_cancelled_are_final() -> None:
    assert {SUCCESS, FAILED, CANCELLED} == TERMINAL_STATUSES


def test_the_error_names_both_statuses() -> None:
    error = InvalidTransitionError(SUCCESS, CLONING)
    assert str(error) == "A deployment cannot move from success to cloning"


def test_an_unsaved_deployment_starts_only_as_pending() -> None:
    assert DeploymentModel(status=PENDING).status == PENDING

    with pytest.raises(
        InvalidTransitionError, match="A deployment cannot start as cloning"
    ):
        DeploymentModel(status=CLONING)


def test_a_status_change_is_checked_against_the_loaded_status() -> None:
    deployment = DeploymentModel()
    # As though loaded from the database
    set_committed_value(deployment, "status", SUCCESS)

    with pytest.raises(
        InvalidTransitionError,
        match="A deployment cannot move from success to cloning",
    ):
        deployment.status = CLONING
    assert deployment.status == SUCCESS


def test_a_second_change_is_checked_against_the_loaded_status() -> None:
    deployment = DeploymentModel()
    set_committed_value(deployment, "status", PENDING)

    deployment.status = CLONING
    with pytest.raises(
        InvalidTransitionError,
        match="A deployment cannot move from pending to building",
    ):
        deployment.status = BUILDING
    # Cancelling is still allowed from pending
    deployment.status = CANCELLED
    assert deployment.status == CANCELLED
