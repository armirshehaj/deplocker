import contextlib
import re
from pathlib import Path


def is_step_output(line: str, text: str) -> bool:
    """Whether `line` is a build step printing `text`, as BuildKit's plain
    progress shows it: the step's number, the time into the step, the text."""
    return re.fullmatch(rf"#\d+ \d+\.\d+ {re.escape(text)}", line) is not None


def docker_processes() -> list[str]:
    """The Docker command line's processes alive in this container."""
    names = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            # "<pid> (<name>) <state> …"; a zombie's state is Z
            head, _, rest = stat.read_text().rpartition(")")
            name, state = head.partition("(")[2], rest.split()[0]
            if name.startswith("docker") and state != "Z":
                names.append(name)
    return names
