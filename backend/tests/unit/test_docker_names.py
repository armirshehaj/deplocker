import re
import uuid

import pytest

from app.utils.docker.names import ContainerRole, container_name, image_tag

COMMIT = "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"

# Docker's grammar for an image's repository and tag
IMAGE_REFERENCE = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*:\w[\w.-]{0,127}")

# A label of a host name, as DNS allows it: 63 characters at most
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def test_tag_of_a_commit() -> None:
    application_id = uuid.uuid4()

    tag = image_tag(application_id, COMMIT)

    assert tag == f"deplocker-app-{application_id}:{COMMIT}"
    assert IMAGE_REFERENCE.fullmatch(tag)


def test_applications_never_share_a_tag() -> None:
    assert image_tag(uuid.uuid4(), COMMIT) != image_tag(uuid.uuid4(), COMMIT)


@pytest.mark.parametrize(
    "commit_hash", ["7fd1a60", COMMIT.upper(), f"{COMMIT}0", "main"]
)
def test_not_a_full_commit_hash(commit_hash: str) -> None:
    with pytest.raises(ValueError, match="Not a full commit hash"):
        image_tag(uuid.uuid4(), commit_hash)


def test_container_names_of_the_roles() -> None:
    application_id = uuid.UUID("0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e")

    assert container_name(application_id) == (
        "deplocker-app-0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"
    )
    assert container_name(application_id, ContainerRole.NEXT) == (
        "deplocker-app-0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e-next"
    )
    assert container_name(application_id, ContainerRole.PREVIOUS) == (
        "deplocker-app-0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e-previous"
    )


@pytest.mark.parametrize("role", list(ContainerRole))
def test_container_name_is_a_host_name(role: ContainerRole) -> None:
    # The other containers on the network look it up by name
    assert HOST_LABEL.fullmatch(container_name(uuid.uuid4(), role))
