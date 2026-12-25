"""Where the tests find the CherryMountain Brewery topology directory.

The app reads plant.yaml, the plantgen output, the program ZIPs, and the
injects from the ``topology/`` directory of the brew repository
(GhostofGoes/brew), which is ``sourceDir`` in a range and is not part of this
repository. The tests run the app on a checkout of it:

* ``CHERRYMOUNTAIN_TOPOLOGY_DIR`` names the ``topology/`` directory of a
  checkout, or a link to it (``/phenix/topologies/cherrymountain-brewery`` on a
  phenix host), or
* ``topology/`` of a ``brew`` checkout next to this repository is used.

The tests of the brand also read ``brand/`` and ``images/`` of the same
checkout, which are next to ``topology/`` (``conftest.REPO``).

Without either, the tests that need the directory are skipped.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

ENV: Final[str] = "CHERRYMOUNTAIN_TOPOLOGY_DIR"
#: What a skipped test reports.
MISSING: Final[str] = (
    f"needs the CherryMountain Brewery topology: set {ENV} to the topology "
    "directory of a checkout of the brew repository (with its Git LFS files), "
    "or put a checkout named brew next to this repository"
)
#: How far above this file the directory that holds this repository's checkout
#: is: tests, cherrymountain, apps, phenix_apps, python, src, the repository.
_LEVELS_TO_REPOSITORY_PARENT: Final[int] = 7


def _is_topology(path: Path) -> bool:
    return (path / "plant" / "plant.yaml").is_file()


def find() -> Path | None:
    """The topology directory, or None when there is no checkout to use.

    A directory the environment names must be the topology: a wrong value
    fails instead of skipping the tests it was set to run."""
    named: str | None = os.environ.get(ENV)
    if named:
        path: Path = Path(named).resolve()
        if not _is_topology(path):
            raise FileNotFoundError(
                f"{ENV}={named} is not the topology directory of a checkout "
                "of the brew repository: it has no plant/plant.yaml"
            )
        return path
    # An installed copy of the package can sit less deep than a checkout.
    parents = Path(__file__).resolve().parents
    if len(parents) <= _LEVELS_TO_REPOSITORY_PARENT:
        return None
    sibling: Path = parents[_LEVELS_TO_REPOSITORY_PARENT] / "brew" / "topology"
    return sibling if _is_topology(sibling) else None
