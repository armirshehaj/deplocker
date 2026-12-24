import re
from typing import Annotated

from pydantic import AfterValidator

# The longest name DNS can hold
MAX_HOSTNAME_LENGTH = 253

# One of the parts dots separate: letters, digits and inner hyphens
LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def ensure_hostname(domain: str) -> str:
    """`domain` in lowercase, since domains that differ only in case are the
    same. Raises ValueError unless it is a full hostname, such as
    shop.example.com: wildcards, IP addresses, ports and URLs are not."""
    hostname = domain.lower()
    labels = hostname.split(".")
    if (
        len(hostname) > MAX_HOSTNAME_LENGTH
        or len(labels) < 2
        or not all(LABEL.fullmatch(label) for label in labels)
        # An IP address: no top-level domain is a number
        or labels[-1].isdigit()
    ):
        raise ValueError("Domain must be a full hostname, such as shop.example.com")
    return hostname


# The domain an application answers on. Request schemas use it, so a malformed
# one is rejected as a 422 before it reaches a route.
Hostname = Annotated[str, AfterValidator(ensure_hostname)]
