"""``prepd``: the terminal interface to BASK'D (HW3 Level 2).

The CLI only calls our two services and renders what they answer: the API service for the
fixed meeting-prep workflow, and the agent service for natural-language requests and
approvals. Product rules (validation, approval, execution) live in the services, so a
caller that skips this client gets the same protection.

It is its own distribution (``clients/prepd``): the wheel and the single-file executables on
each GitHub Release contain this package and nothing of the services.
"""

#: The version of the ``prepd`` distribution. The build reads it from here (pyproject.toml,
#: ``[tool.hatch.version]``) and ``prepd --version`` prints it. It always equals the ``baskd``
#: version and the release tag; ``tests/prepd/test_packaging.py`` fails when they differ.
__version__ = "0.5.1"

__all__ = ["__version__"]
