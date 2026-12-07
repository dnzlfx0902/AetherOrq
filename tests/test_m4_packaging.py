#!/usr/bin/env python3
"""M4 packaging: `pip install .` in a clean venv yields a working `aether` command.

The metadata tests are hermetic. The install test really builds and installs the
project into a throwaway venv (needs a network or a warm pip cache to fetch the
build backend); it skips, with the reason, only when that backend is unreachable.
"""
import email
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import venv
import zipfile
from pathlib import Path

try:  # tomllib is 3.11+; the runtime floor stays 3.10
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
AETHER = ROOT / "aether.py"
CONTRACT = ROOT / "CONTRACT.md"
OFFLINE_MARKERS = ("Network", "Temporary failure", "Connection", "ProxyError", "Could not find a version")


def build_artifact(fmt, dest):
    """Build a real `sdist`/`wheel` from a clean copy of the tree into `dest`.

    Raises SkipTest when the build backend cannot be fetched (offline).
    """
    if fmt not in ("sdist", "wheel"):
        raise ValueError(fmt)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src"
        shutil.copytree(ROOT, src, ignore=shutil.ignore_patterns(
            ".git", "build", "dist", "*.egg-info", "__pycache__", "*.pyc"))
        env_dir = Path(tmp) / "venv"
        venv.EnvBuilder(with_pip=True).create(env_dir)
        scripts = env_dir / ("Scripts" if sys.platform == "win32" else "bin")
        fetched = subprocess.run(
            [str(scripts / "pip"), "install", "--quiet", "setuptools>=77"],
            capture_output=True, text=True, timeout=900,
        )
        if fetched.returncode != 0:
            detail = fetched.stdout + fetched.stderr
            if any(marker in detail for marker in OFFLINE_MARKERS):
                raise unittest.SkipTest(f"build backend unreachable (offline): {detail.strip()[-300:]}")
            raise AssertionError(f"pip install setuptools failed (rc={fetched.returncode}):\n{detail}")
        built = subprocess.run(
            [str(scripts / "python"), "-c",
             "import sys, setuptools.build_meta as b; "
             "print(b.build_sdist(sys.argv[1]) if sys.argv[2] == 'sdist' else b.build_wheel(sys.argv[1]))",
             str(dest), fmt],
            cwd=src, capture_output=True, text=True, timeout=300,
        )
        if built.returncode != 0:
            raise AssertionError(f"{fmt} build failed:\n{built.stderr[-2000:]}")
    pattern = "*.tar.gz" if fmt == "sdist" else "*.whl"
    artifacts = list(Path(dest).glob(pattern))
    if len(artifacts) != 1:
        raise AssertionError(f"expected one {fmt}, built {artifacts}")
    return artifacts[0]



@unittest.skipIf(tomllib is None, "tomllib needs Python 3.11+")
class PackagingMetadataTest(unittest.TestCase):
    def setUp(self):
        assert tomllib is not None  # class is skipped without it
        self.data = tomllib.loads(PYPROJECT.read_text())

    def test_console_script_resolves_to_callable(self):
        target = self.data["project"]["scripts"]["aether"]
        self.assertEqual(target, "aether:main")
        sys.path.insert(0, str(ROOT))
        try:
            module = __import__(target.split(":")[0])
        finally:
            sys.path.remove(str(ROOT))
        self.assertTrue(callable(getattr(module, target.split(":")[1])))

    def test_requires_python_matches_documented_floor(self):
        """pyproject's floor and README must state the same Python version."""
        floor = self.data["project"]["requires-python"]
        self.assertEqual(floor, ">=3.10")
        documented = set(re.findall(r"Python (\d+\.\d+)\+", (ROOT / "README.md").read_text()))
        self.assertEqual(documented, {floor.removeprefix(">=")},
                         f"README documents {documented or 'no floor'}, pyproject declares {floor}")

    def test_no_runtime_dependencies(self):
        self.assertEqual(self.data["project"]["dependencies"], [])

    def test_contract_states_the_declared_python_floor(self):
        """The normative document must name the floor it declares support for."""
        floor = self.data["project"]["requires-python"].removeprefix(">=")
        documented = re.findall(r"Python (\d+\.\d+)\+", (ROOT / "CONTRACT.md").read_text())
        self.assertIn(floor, documented, f"CONTRACT.md states Python {documented}, pyproject declares >={floor}")

    def test_readme_test_count_matches_suite(self):
        """README's stated count is hand-written; keep it honest."""
        match = re.search(r"(\d+) end-to-end tests", (ROOT / "README.md").read_text())
        if match is None:
            self.fail("README no longer states the suite size")
        suite = unittest.TestLoader().discover(str(ROOT / "tests"))
        self.assertEqual(int(match.group(1)), suite.countTestCases())

    def test_roadmap_test_counts_match_the_suite(self):
        """ROADMAP's per-milestone counts are hand-written; keep them honest."""
        roadmap = (ROOT / "ROADMAP.md").read_text()
        stated = {
            "test_engine.py": re.search(r"M0's (\d+) engine tests", roadmap),
            "test_m1_visibility.py": re.search(r"adds (\d+) visibility tests", roadmap),
        }
        for name, match in stated.items():
            self.assertIsNotNone(match, f"ROADMAP no longer states the count for {name}")
            assert match is not None
            actual = len(re.findall(r"^\s+def test_", (ROOT / "tests" / name).read_text(), re.M))
            self.assertEqual(int(match.group(1)), actual, f"ROADMAP misstates {name}")

    def test_ci_matrix_runs_every_supported_python(self):
        """M4 acceptance: CI green on *every* supported version.

        The matrix once silently lost the declared floor, so the claim is checked,
        not trusted: the first entry must be `requires-python`'s floor and the
        versions must be contiguous from there.
        """
        floor = tuple(int(part) for part in self.data["project"]["requires-python"].removeprefix(">=").split("."))
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        block = re.search(r"python-version:\s*\[([^\]]*)\]", workflow)
        if block is None:
            self.fail("ci.yml declares no python-version matrix")
        versions = [tuple(int(part) for part in v.split(".")) for v in re.findall(r'"(\d+\.\d+)"', block.group(1))]
        expected = [(floor[0], minor) for minor in range(floor[1], versions[-1][1] + 1)] if versions else []
        self.assertEqual(versions, expected, f"ci.yml matrix {versions} must be a contiguous run from the floor {floor}")


class PosixOnlyClassificationTest(unittest.TestCase):
    """Plain text on purpose: no tomllib, so it also runs on the 3.10 floor.

    The wheel advertised `Operating System :: OS Independent` while `run` needs
    `fcntl.flock` for the writer lock: a Windows user installed it, `--help`
    worked, `run` died. Metadata, code and README must keep agreeing.
    """

    def test_published_os_claim_matches_the_posix_only_engine(self):
        pyproject = PYPROJECT.read_text()
        self.assertNotIn("Operating System :: OS Independent", pyproject)
        self.assertIn("Operating System :: POSIX", pyproject)
        self.assertIn("import fcntl", AETHER.read_text())
        self.assertIn("POSIX", (ROOT / "README.md").read_text())


class SdistContentsTest(unittest.TestCase):
    """M4 ships an sdist, and it carries `tests/`, so that suite must be runnable.

    This used to grep MANIFEST.in, which proves what we *asked* for, not what
    setuptools *built*: setuptools merges MANIFEST.in with its own defaults and
    any `[tool.setuptools]` packaging, so the tarball can lose the suite's
    fixtures (CONTRACT.md, the example flow, ci.yml) while the grep stays green.
    Build the real artifact from a clean copy and pin its contents instead.
    """

    def test_built_sdist_carries_the_suite_and_its_fixtures(self):
        with tempfile.TemporaryDirectory() as tmp:
            tarball = build_artifact("sdist", Path(tmp))
            with tarfile.open(tarball) as tar:
                shipped = {name.split("/", 1)[1] for name in tar.getnames() if "/" in name}
            needed = {"CONTRACT.md", "LICENSE", "README.md", "pyproject.toml",
                      "examples/flow.json", ".github/workflows/ci.yml",
                      *(f"tests/{test.name}" for test in (ROOT / "tests").glob("test_*.py"))}
            missing = sorted(needed - shipped)
            self.assertEqual(missing, [], f"the built sdist never ships {missing}")


class SdistInstallTest(unittest.TestCase):
    """A release publishes the *sdist*, yet nothing ever installed one: the clean-venv
    test installs the checkout, so a tarball missing `aether.py`, with malformed
    metadata or an unresolvable build backend would ship green and be unusable."""

    def test_pip_install_built_sdist_then_aether_runs(self):
        declared = re.search(r'^version = "([^"]+)"', PYPROJECT.read_text(), re.M)
        if declared is None:
            self.fail("pyproject.toml declares no version")
        with tempfile.TemporaryDirectory() as tmp:
            tarball = build_artifact("sdist", Path(tmp))
            env_dir = Path(tmp) / "venv"
            venv.EnvBuilder(with_pip=True).create(env_dir)
            scripts = env_dir / ("Scripts" if sys.platform == "win32" else "bin")
            install = subprocess.run(
                [str(scripts / "pip"), "install", "--quiet", str(tarball)],
                capture_output=True, text=True, timeout=900,
            )
            if install.returncode != 0:
                detail = install.stdout + install.stderr
                if any(marker in detail for marker in OFFLINE_MARKERS):
                    self.skipTest(f"build backend unreachable (offline): {detail.strip()[-300:]}")
                self.fail(f"pip install of the built sdist failed (rc={install.returncode}):\n{detail}")

            # A cwd outside the checkout: the installed sdist must stand alone.
            elsewhere = Path(tmp) / "elsewhere"
            elsewhere.mkdir()
            aether = str(scripts / "aether")
            version = subprocess.run([aether, "--version"], cwd=elsewhere, capture_output=True, text=True, timeout=120)
            self.assertEqual(version.returncode, 0, f"aether --version rc={version.returncode}: {version.stderr}")
            self.assertEqual(version.stdout.strip(), f"aether {declared.group(1)}")
            validate = subprocess.run(
                [aether, "validate", str(ROOT / "examples" / "flow.json")],
                cwd=elsewhere, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(validate.returncode, 0, f"aether validate rc={validate.returncode}: {validate.stderr}")


class WheelMetadataTest(unittest.TestCase):
    """M4 ships a v1.0 distribution, so the metadata a user (and PyPI) sees must be
    in the built wheel, not just in `pyproject.toml`: URLs, classifiers and author
    are only a claim until the artifact carries them, and the wheel — the thing
    `pip install` actually unpacks — was never inspected (only the sdist was)."""

    def test_built_wheel_metadata_matches_pyproject(self):
        if tomllib is None:
            self.skipTest("tomllib needs Python 3.11+")
        project = tomllib.loads(PYPROJECT.read_text())["project"]
        with tempfile.TemporaryDirectory() as tmp:
            wheel = build_artifact("wheel", Path(tmp))
            with zipfile.ZipFile(wheel) as archive:
                name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
                metadata = email.message_from_string(archive.read(name).decode())
                shipped = set(archive.namelist())

        self.assertEqual(metadata["Name"], project["name"])
        self.assertEqual(metadata["Version"], project["version"])
        self.assertEqual(metadata["License-Expression"], project["license"])
        self.assertEqual(metadata["Requires-Python"], project["requires-python"])

        declared_urls = {f"{label}, {url}" for label, url in project["urls"].items()}
        self.assertEqual(set(metadata.get_all("Project-URL") or []), declared_urls,
                         "the wheel drops the project URLs pyproject declares")
        self.assertTrue(set(project["classifiers"]) <= set(metadata.get_all("Classifier") or []),
                        "the wheel drops classifiers pyproject declares")
        self.assertIn(project["authors"][0]["email"], metadata.get("Author-email", ""))

        # A wheel must be self-contained: the module and its license, nothing that
        # only exists in the checkout.
        self.assertIn("aether.py", shipped)
        self.assertTrue(any(path.endswith("/licenses/LICENSE") for path in shipped),
                        f"the wheel ships no LICENSE: {sorted(shipped)}")


class ContractDocsTest(unittest.TestCase):
    """CONTRACT.md calls itself normative, so every option the CLI accepts must
    appear there. It documented none of the packaging surface: `--version`, the
    `aether` console script and the supported Python floor were missing."""

    def test_every_cli_option_is_documented(self):
        options = set(re.findall(r'"(--[a-z][a-z-]*)"', AETHER.read_text()))
        self.assertTrue(options, "no CLI options found in aether.py")
        contract = CONTRACT.read_text()
        missing = sorted(option for option in options if option not in contract)
        self.assertEqual(missing, [], f"CONTRACT.md never documents {missing}")

    def test_contract_documents_the_run_side_foreign_db_gate(self):
        """§8.1 is normative for `run`. The refusal was implemented and pinned by
        tests, but the contract described the gate only for read-only commands
        (§10), so the documented invariants were wider than the code."""
        invariants = CONTRACT.read_text().split("## 8.")[1].split("## 9.")[0]
        self.assertIn("`run` refuses a `--db`", invariants,
                      "§8 never states that `run` refuses a foreign --db")
        self.assertIn("is not an AetherOrq database", invariants)
        self.assertIn("Exit `2`", invariants)


class CiWorkflowTest(unittest.TestCase):
    """M4: "the tag exists and its commit passes the same suite", so the tag must
    trigger CI and CI must run that suite — the matrix check alone proves neither."""

    def test_ci_runs_the_suite_and_a_v_tag_triggers_it(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn("python3 -m unittest discover -s tests", workflow,
                      "ci.yml never runs the suite")
        tags = re.search(r"tags:\s*\[([^\]]*)\]", workflow)
        self.assertTrue(tags and '"v*"' in tags.group(1), f"ci.yml never triggers on v* tags: {tags and tags.group(1)}")

    def test_ci_installs_the_project_and_runs_the_console_script(self):
        """The matrix only proves the checkout passes. M4 also claims `pip install .`
        yields a working `aether`, and the suite's install test may skip offline, so
        CI itself must install the project and invoke the installed script."""
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        install = workflow.find("pip install .")
        script = workflow.find("aether --version")
        self.assertNotEqual(install, -1, "ci.yml never installs the project")
        self.assertNotEqual(script, -1, "ci.yml never runs the installed aether")
        self.assertLess(install, script, "the console-script check must come after the install")


class CliVersionTest(unittest.TestCase):
    """No tomllib skip: `--version` must work on the 3.10 floor too."""

    def test_cli_version_flag(self):
        done = subprocess.run(
            [sys.executable, "aether.py", "--version"],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(done.returncode, 0, f"aether --version rc={done.returncode}: {done.stderr}")
        self.assertRegex(done.stdout.strip(), r"^aether \d+\.\d+\.\d+")
        if tomllib is not None:
            declared = tomllib.loads(PYPROJECT.read_text())["project"]["version"]
            self.assertEqual(done.stdout.strip(), f"aether {declared}")


class CleanVenvInstallTest(unittest.TestCase):
    def test_pip_install_then_aether_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_dir = Path(tmp) / "venv"
            venv.EnvBuilder(with_pip=True).create(env_dir)
            scripts = env_dir / ("Scripts" if sys.platform == "win32" else "bin")
            pip = str(scripts / "pip")
            aether = str(scripts / "aether")

            install = subprocess.run(
                [pip, "install", "--quiet", str(ROOT)],
                capture_output=True, text=True, timeout=900,
            )
            if install.returncode != 0:
                detail = install.stdout + install.stderr
                if any(marker in detail for marker in OFFLINE_MARKERS):
                    self.skipTest(f"build backend unreachable (offline): {detail.strip()[-300:]}")
                self.fail(f"pip install . failed (rc={install.returncode}):\n{detail}")

            # Run from outside the checkout: an installed command must not need it.
            for args in (["--help"], ["validate", str(ROOT / "examples" / "flow.json")]):
                done = subprocess.run([aether, *args], cwd=tmp, capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 0, f"aether {args} rc={done.returncode}: {done.stderr}")
            help_text = subprocess.run([aether, "--help"], cwd=tmp, capture_output=True, text=True).stdout
            self.assertIn("usage: aether", help_text)

            # Distribution metadata is what the console script reports: the
            # checkout fallback cannot help here, so "unknown" or a stale number
            # means the installed package is misnamed or misversioned.
            declared = re.search(r'^version = "([^"]+)"', PYPROJECT.read_text(), re.M)
            if declared is None:
                self.fail("pyproject.toml declares no version")
            reported = subprocess.run(
                [aether, "--version"], cwd=tmp, capture_output=True, text=True, timeout=120
            )
            self.assertEqual(reported.returncode, 0, f"aether --version rc={reported.returncode}: {reported.stderr}")
            self.assertEqual(reported.stdout.strip(), f"aether {declared.group(1)}")

            # `validate` only parses JSON, so an installed command that cannot
            # execute anything would still pass. Run the shipped example for
            # real from a foreign cwd: tasks must execute, state must land in
            # the given db, and the artifact must appear next to it.
            db = Path(tmp) / "installed.db"
            ran = subprocess.run(
                [aether, "run", str(ROOT / "examples" / "flow.json"), "--db", str(db)],
                cwd=tmp, capture_output=True, text=True, timeout=300,
            )
            self.assertEqual(ran.returncode, 0, f"aether run rc={ran.returncode}: {ran.stderr}")
            self.assertTrue((Path(tmp) / "demo-artifact.txt").is_file(), ran.stdout)
            status = subprocess.run(
                [aether, "status", "--db", str(db), "--json"],
                cwd=tmp, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(status.returncode, 0, f"aether status rc={status.returncode}: {status.stderr}")
            tasks = json.loads(status.stdout)["tasks"]
            self.assertEqual({task["task_id"]: task["status"] for task in tasks},
                             {"greet": "succeeded", "write_artifact": "succeeded",
                              "verify_artifact": "succeeded"})

            # Every non-zero exit path is exercised through `python3 aether.py`
            # and CI only asserts `aether --version` rc=0, so nothing proved the
            # generated console script forwards main()'s return value: an entry
            # point that returned None would report success for a refused flow
            # (CONTRACT §3, §13). The refused flow must also write no db.
            bad = Path(tmp) / "invalid.json"
            bad.write_text(json.dumps({"name": "bad", "tasks": [
                {"id": "a", "argv": ["true"], "depends_on": ["a"]}]}))
            refused_db = Path(tmp) / "refused.db"
            refused = subprocess.run(
                [aether, "run", str(bad), "--db", str(refused_db)],
                cwd=tmp, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(refused.returncode, 2,
                             f"installed aether run on an invalid flow rc={refused.returncode}: {refused.stderr}")
            self.assertIn("depends on itself", refused.stderr)
            self.assertFalse(refused_db.exists(), "an invalid flow must not create a db")


class ReleaseTagGuardTest(unittest.TestCase):
    """M4: "the tag exists" is only meaningful if the tag names the version the
    tree ships. CI must enforce that, so this executes the shipped guard instead
    of grepping for it: `v1.1.0` on a 1.0.0 tree has to fail."""

    STEP = "release tag names the declared version"

    def _guard(self):
        lines = (ROOT / ".github" / "workflows" / "ci.yml").read_text().splitlines()
        start = next((i for i, line in enumerate(lines) if self.STEP in line), None)
        self.assertIsNotNone(start, f"ci.yml has no '{self.STEP}' step")
        assert start is not None
        self.assertIn("refs/tags/v", "\n".join(lines[start:start + 4]),
                      "the guard must run only on a v* tag push")
        run = next((j for j in range(start, len(lines))
                    if re.match(r"\s*run:\s*\|\s*$", lines[j])), None)
        self.assertIsNotNone(run, "the guard step has no `run: |` block")
        assert run is not None
        indent = len(lines[run]) - len(lines[run].lstrip())
        body = []
        for line in lines[run + 1:]:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
        return textwrap.dedent("\n".join(body))

    def _run_guard(self, tag):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "guard.sh"
            script.write_text("#!/usr/bin/env bash\n" + self._guard())
            return subprocess.run(
                ["bash", str(script)], cwd=ROOT, capture_output=True, text=True,
                timeout=120, env=dict(os.environ, GITHUB_REF_NAME=tag),
            )

    def _declared(self):
        found = re.search(r'^version = "([^"]+)"$', PYPROJECT.read_text(), re.M)
        self.assertIsNotNone(found, "pyproject.toml declares no version")
        assert found is not None
        return found.group(1)

    def test_matching_tag_passes(self):
        done = self._run_guard("v" + self._declared())
        self.assertEqual(done.returncode, 0, f"guard rejected its own version: {done.stderr}")

    def test_mismatched_tag_fails_closed(self):
        done = self._run_guard("v" + self._declared() + ".1")
        self.assertEqual(done.returncode, 1,
                         f"a mismatched tag passed the guard: rc={done.returncode} {done.stdout}")
        self.assertIn("does not match", done.stderr)


if __name__ == "__main__":
    unittest.main()
