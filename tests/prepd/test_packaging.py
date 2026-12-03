"""The ``prepd`` distribution: one version, the default service, and that it stands alone.

These run in the main suite and, in the ``package`` CI job, against the built wheel on the
oldest supported Python without the services installed. So this module imports only
``prepd`` and the standard library, and reads the repository's files as text.
"""

from __future__ import annotations

import ast
import io
import re
import sys
from importlib import metadata
from pathlib import Path

import pytest

import prepd
from prepd import cli
from prepd.cli import DEFAULT_AGENT_URL, main
from tests.prepd.test_cli import FakeTransport, run

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "clients" / "prepd"


class TestVersion:
    def test_version_flag_prints_the_packages_own_version(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            main(["--version"])
        assert capsys.readouterr().out == f"prepd {prepd.__version__}\n"

    def test_prepd_and_baskd_are_released_under_one_version(self) -> None:
        # One tag releases both: the service image and the client files (AGENTS.md §5).
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        baskd = re.search(r'^version = "([^"]+)"$', pyproject, flags=re.MULTILINE)
        assert baskd is not None
        assert baskd.group(1) == prepd.__version__

    @pytest.mark.parametrize("readme", [ROOT / "README.md", PACKAGE / "README.md"])
    def test_install_instructions_name_this_version(self, readme: Path) -> None:
        text = readme.read_text(encoding="utf-8")
        files = set(re.findall(r"prepd-(\d+\.\d+\.\d+[a-z0-9]*)[-.]", text))
        tags = set(re.findall(r"releases/download/v([^/]+)/", text))
        assert files == {prepd.__version__}, "update the file names in the install instructions"
        assert tags <= {prepd.__version__}


class TestDefaultServices:
    def test_agent_defaults_to_the_deployed_service(self) -> None:
        assert DEFAULT_AGENT_URL.startswith("https://")
        fake = FakeTransport([(200, {"items": []})])
        code, _, _ = run(["tasks"], fake, env={"PREPD_KEY": "k-123"})
        assert code == 0
        assert fake.sent[0].url == f"{DEFAULT_AGENT_URL}/v1/tasks"

    def test_environment_overrides_the_default_and_a_flag_overrides_both(self) -> None:
        env = {"PREPD_KEY": "k-123", "PREPD_AGENT_URL": "http://localhost:8100/"}
        fake = FakeTransport([(200, {"items": []}), (200, {"items": []})])
        run(["tasks"], fake, env=env)
        run(["tasks", "--agent-url", "http://other.test"], fake, env=env)
        assert [sent.url for sent in fake.sent] == [
            "http://localhost:8100/v1/tasks",
            "http://other.test/v1/tasks",
        ]


class TestStandsAlone:
    def test_sources_import_only_the_standard_library_and_keyring(self) -> None:
        allowed = set(sys.stdlib_module_names) | {"prepd", "keyring"}
        imported: set[str] = set()
        for source in (PACKAGE / "src" / "prepd").glob("*.py"):
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imported |= {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
        assert imported - allowed == set()
        assert "keyring" in imported

    def test_the_distribution_requires_only_keyring(self) -> None:
        requirements = metadata.requires("prepd") or []
        assert [re.split(r"[^A-Za-z0-9_.-]", line)[0] for line in requirements] == ["keyring"]


class TestTolerantOutput:
    def test_a_stream_that_cannot_encode_a_character_prints_a_question_mark(self) -> None:
        raw = io.BytesIO()
        stream = cli._tolerant(io.TextIOWrapper(raw, encoding="cp1252"))
        print("✓ Signed in.", file=stream, flush=True)
        assert raw.getvalue().decode("cp1252").strip() == "? Signed in."

    def test_a_utf8_stream_and_a_plain_text_buffer_are_left_alone(self) -> None:
        utf8 = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        assert cli._tolerant(utf8).errors == "strict"
        buffer = io.StringIO()
        assert cli._tolerant(buffer) is buffer
