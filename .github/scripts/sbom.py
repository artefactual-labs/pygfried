#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "cyclonedx-python-lib[validation]==11.12.0",
#     "packaging==26.3",
#     "packageurl-python==0.17.6",
#     "pyyaml==6.0.3",
# ]
#
# [tool.uv]
# exclude-newer = "2027-01-02T07:45:23Z"
# ///
"""Generate Pygfried SBOMs and upload validated inventories to Dependency-Track."""

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
import tomllib
import zipfile
from collections import defaultdict
from email.parser import BytesHeaderParser
from itertools import product
from pathlib import Path
from typing import Any
from typing import Literal
from typing import NamedTuple
from typing import NotRequired
from typing import TypedDict
from typing import overload
from urllib.parse import urlencode
from urllib.parse import urlsplit
from uuid import UUID

Tag = Literal["runtime", "tooling"]
Method = Literal["GET", "PUT", "PATCH"]
JsonObject = dict[str, Any]
WheelTarget = tuple[str, str]

PROJECTS: dict[Tag, str] = {"runtime": "Pygfried", "tooling": "Pygfried (tooling)"}
BUILD = ".github/workflows/_build.yml"
ACTIONS = ".github/workflows/actions.lock"
SIEGFRIED = "github.com/richardlehane/siegfried"
REPOSITORY = "https://github.com/artefactual-labs/pygfried"
PROJECT_REFERENCES = (
    {"type": "website", "url": REPOSITORY},
    {"type": "issue-tracker", "url": f"{REPOSITORY}/issues"},
)

# Match the target names in the build matrix to the Go build settings and
# wheel platform tags. A manylinux wheel can advertise several glibc baselines.
PLATFORMS = {
    ("linux", "amd64"): ("linux-x86_64", r"manylinux[\d_]+_x86_64"),
    ("linux", "arm64"): ("linux-aarch64", r"manylinux[\d_]+_aarch64"),
    ("darwin", "arm64"): ("macos-arm64", r"macosx_[\d_]+_arm64"),
    ("windows", "amd64"): ("windows-x86_64", "win_amd64"),
}


FileComponent = TypedDict(
    "FileComponent",
    {
        "type": Literal["file"],
        "bom-ref": str,
        "name": str,
        "hashes": list[dict[str, str]],
        "properties": list[dict[str, str]],
    },
)
LibraryComponent = TypedDict(
    "LibraryComponent",
    {
        "type": Literal["library"],
        "bom-ref": str,
        "name": str,
        "purl": str,
        "scope": Literal["required", "excluded"],
        "version": NotRequired[str],
    },
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Keep third-party imports local to generation. The job with upload credentials
# can then run this script with just the Python standard library.
class Inventory:
    """Keep package identities shared, with a separate edge from every input."""

    def __init__(self, tag: Tag) -> None:
        self.tag = tag
        self.components: dict[str, FileComponent | LibraryComponent] = {}
        self.edges: dict[str, set[str]] = defaultdict(set)

    def file(self, name: str, digest: str, **properties: str) -> None:
        self.edges["pygfried"].add(name)
        self.components[name] = {
            "type": "file",
            "bom-ref": name,
            "name": name,
            "hashes": [{"alg": "SHA-256", "content": digest}],
            "properties": [
                {"name": f"pygfried:{key}", "value": value}
                for key, value in properties.items()
            ],
        }

    def package(
        self, parent: str, ecosystem: str, name: str, version: str | None
    ) -> None:
        from packageurl import PackageURL

        namespace, _, leaf = name.rpartition("/")
        ref = PackageURL(ecosystem, namespace or None, leaf, version).to_string()
        self.edges[parent].add(ref)
        component: LibraryComponent = {
            "type": "library",
            "bom-ref": ref,
            "name": name,
            "purl": ref,
            "scope": "excluded" if self.tag == "tooling" else "required",
        }
        if version is not None:
            component["version"] = version
        self.components[ref] = component

    def render(self, version: str, commit: str) -> str:
        from cyclonedx.schema import SchemaVersion
        from cyclonedx.validation.json import JsonStrictValidator

        references = [
            *PROJECT_REFERENCES,
            {"type": "vcs", "url": f"{REPOSITORY}/commit/{commit}"},
        ]
        if run := os.environ.get("GITHUB_RUN_ID", ""):
            references.append(
                {"type": "build-system", "url": f"{REPOSITORY}/actions/runs/{run}"}
            )
        if version != "main":
            references.append(
                {
                    "type": "distribution",
                    "url": f"https://pypi.org/project/pygfried/{version[1:]}/",
                }
            )
        document = {
            "bomFormat": "CycloneDX",
            "specVersion": "1.6",
            "version": 1,
            "metadata": {
                "component": {
                    "type": "application" if self.tag == "tooling" else "library",
                    "name": PROJECTS[self.tag],
                    "version": version,
                    "bom-ref": "pygfried",
                    "externalReferences": references,
                }
            },
            "components": list(self.components.values()),
            "dependencies": [
                {"ref": ref, "dependsOn": sorted(deps)}
                for ref, deps in self.edges.items()
            ],
        }
        result = json.dumps(document, indent=2)
        errors = JsonStrictValidator(SchemaVersion.V1_6).validate_str(result)
        if errors:
            raise ValueError(f"Invalid CycloneDX inventory: {errors}")
        return result


def source_inputs(sdist: Path, commit: str) -> dict[str, bytes]:
    # setuptools-scm includes the repository manifests in the sdist. Check
    # their bytes before attributing the repository's dependencies to it.
    inputs: dict[str, bytes] = {}
    with tarfile.open(sdist) as archive:
        for path in (BUILD, ACTIONS, "go.mod", "go.sum", "uv.lock", "pyproject.toml"):
            member = archive.extractfile(f"{sdist.name.removesuffix('.tar.gz')}/{path}")
            data = subprocess.check_output(["git", "show", f"{commit}:{path}"])
            if member is None or member.read() != data:
                raise ValueError(f"{sdist.name}: {path} differs from {commit}")
            inputs[path] = data
    return inputs


def tooling_inventory(
    inputs: dict[str, bytes], runtime: Inventory, generators: set[str], temp: Path
) -> Inventory:
    import yaml
    from packaging.requirements import Requirement

    bom = Inventory("tooling")
    for path in ("go.mod", "pyproject.toml", ACTIONS):
        bom.file(path, sha256(inputs[path]), origin="source")

    # go.mod also covers tests. A module linked into even one wheel belongs
    # in the runtime inventory. Compare versions as well as module paths.
    linked = {
        (component["name"], component["version"])
        for component in runtime.components.values()
        if component["type"] == "library"
        and component["purl"].startswith("pkg:golang/")
    }
    (temp / "go.mod").write_bytes(inputs["go.mod"])
    module = json.loads(
        subprocess.check_output(["go", "mod", "edit", "-json"], cwd=temp)
    )
    if module.get("Replace"):
        raise ValueError("Handle Go module replacements before reporting")
    for dep in module["Require"]:
        if (dep["Path"], dep["Version"]) not in linked:
            bom.package("go.mod", "golang", dep["Path"], dep["Version"])

    # This script runs in its own uv environment.
    script_lock = Path(__file__).with_suffix(".py.lock")
    locks = {
        "uv.lock": inputs["uv.lock"],
        f".github/scripts/{script_lock.name}": script_lock.read_bytes(),
    }
    for path, data in locks.items():
        bom.file(path, sha256(data), origin="source")
        for package in tomllib.loads(data.decode())["package"]:
            if package["name"] != "pygfried":
                bom.package(path, "pypi", package["name"], package["version"])

    # The isolated build backend is declared separately from the lockfiles.
    project = tomllib.loads(inputs["pyproject.toml"].decode())
    for requirement in project["build-system"]["requires"]:
        name = Requirement(requirement).name
        # WHEEL identifies the actual generator, but other isolated build
        # requirements can have no recorded version.
        versions = {
            match[1]
            for generator in generators
            if (match := re.fullmatch(rf"{re.escape(name)} \(([^)]+)\)", generator))
        }
        for version in sorted(versions) or [None]:
            bom.package("pyproject.toml", "pypi", name, version)
    for action, pin in yaml.safe_load(inputs[ACTIONS])["dependencies"].items():
        name = action.split("@")[0]
        bom.package(ACTIONS, "github", name, pin["commit"].removeprefix("sha1-"))

    return bom


def wheel_inventory(
    bom: Inventory, wheel: Path, version: str, digest: str, temp: Path
) -> tuple[WheelTarget, str]:
    from packaging.requirements import Requirement
    from packaging.utils import parse_wheel_filename

    name, parsed_version, _, tags = parse_wheel_filename(wheel.name)
    if name != "pygfried" or str(parsed_version) != version:
        raise ValueError(f"Unexpected distribution: {wheel.name}")
    dist_info = f"pygfried-{version}.dist-info"
    with zipfile.ZipFile(wheel) as archive:
        headers = BytesHeaderParser()
        metadata = headers.parsebytes(archive.read(f"{dist_info}/METADATA"))
        if metadata["Name"] != "pygfried" or metadata["Version"] != version:
            raise ValueError(f"{wheel.name}: inconsistent package metadata")
        for requirement in metadata.get_all("Requires-Dist", []):
            marker = Requirement(requirement).marker
            if str(marker) != 'extra == "test"':
                raise ValueError(f"Unaccounted Python dependency: {requirement}")
        build = headers.parsebytes(archive.read(f"{dist_info}/WHEEL"))
        generator = build.get("Generator")
        if not isinstance(generator, str):
            raise ValueError(f"{wheel.name}: missing wheel generator")
        if set(build.get_all("Tag", [])) != {str(tag) for tag in tags}:
            raise ValueError(f"{wheel.name}: inconsistent platform tags")
        binaries = [
            path
            for path in archive.namelist()
            if path.endswith((".so", ".pyd", ".dll", ".dylib")) or ".so." in path
        ]
        if len(binaries) != 1 or not binaries[0].startswith("pygfried."):
            raise ValueError(f"{wheel.name}: unexpected native libraries: {binaries}")
        extension = temp / "extension"
        extension.write_bytes(archive.read(binaries[0]))

    # Read the linked modules from the final extension, including after
    # auditwheel repair. No target interpreter or native code execution needed.
    info = json.loads(
        subprocess.check_output(["go", "version", "-m", "-json", extension])
    )
    settings = {item["Key"]: item.get("Value", "") for item in info["Settings"]}
    platform = settings["GOOS"], settings["GOARCH"]
    target, pattern = PLATFORMS[platform]
    if any(not re.fullmatch(pattern, tag.platform) for tag in tags):
        raise ValueError(f"{wheel.name}: extension targets {platform}")
    ((interpreter, abi),) = {(tag.interpreter, tag.abi) for tag in tags}
    python = f"3.{interpreter.removeprefix('cp3')}"
    if abi == f"{interpreter}t":
        python += "t"
    elif abi != "abi3":
        raise ValueError(f"{wheel.name}: unsupported ABI")
    bom.file(
        wheel.name,
        digest,
        origin="wheel",
        platform=target,
        abi=abi,
        generator=generator,
    )
    bom.package(
        wheel.name, "golang", "stdlib", "v" + info["GoVersion"].removeprefix("go")
    )
    for dep in info["Deps"]:
        if dep.get("Replace") or not dep.get("Version"):
            raise ValueError(f"{wheel.name}: unsupported Go dependency: {dep['Path']}")
        bom.package(wheel.name, "golang", dep["Path"], dep["Version"])
    if not any(dep["Path"] == SIEGFRIED for dep in info["Deps"]):
        raise ValueError(f"{wheel.name}: missing Siegfried")
    return (target, python), generator


def generate(
    artifacts: Path, output_dir: Path, *, version: str, commit: str, pypi: Path | None
) -> None:
    import yaml
    from packaging.utils import parse_sdist_filename

    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"], text=True
    ).strip()
    sdists = list(artifacts.rglob("*.tar.gz"))
    wheels = sorted(artifacts.rglob("*.whl"))
    if len(sdists) != 1 or not wheels:
        raise ValueError("Expected one sdist and a complete set of wheels")
    sdist = sdists[0]
    name, parsed_version = parse_sdist_filename(sdist.name)
    package_version = str(parsed_version)
    if name != "pygfried" or version not in ("main", f"v{package_version}"):
        raise ValueError(f"{sdist.name} does not match Pygfried {version}")
    hashes = {path.name: sha256(path.read_bytes()) for path in [sdist, *wheels]}
    if version != "main":
        if pypi is None:
            raise ValueError("Release inventories require --pypi")
        files = json.loads(pypi.read_bytes())["urls"]
        if hashes != {f["filename"]: f["digests"]["sha256"] for f in files}:
            raise ValueError("Distribution files or hashes differ from PyPI")

    inputs = source_inputs(sdist, commit)
    matrix = yaml.safe_load(inputs[BUILD])["jobs"]["build"]["strategy"]["matrix"]
    expected: set[WheelTarget] = {
        (target["name"], python)
        for target, python in product(matrix["target"], matrix["python-version"])
    }
    runtime = Inventory("runtime")
    # Retain the published source archive's identity. Its development
    # manifests are not evidence of which dependencies ship in the binaries.
    runtime.file(sdist.name, hashes[sdist.name], origin="sdist")
    generators: set[str] = set()
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        for wheel in wheels:
            target, generator = wheel_inventory(
                runtime, wheel, package_version, hashes[wheel.name], temp
            )
            generators.add(generator)
            if target not in expected:
                raise ValueError(f"Unexpected or duplicate wheel: {wheel.name}")
            expected.remove(target)
        if expected:
            raise ValueError(f"Missing wheels: {sorted(expected)}")
        documents: dict[Tag, str] = {"runtime": runtime.render(version, commit)}
        if version == "main":
            tooling = tooling_inventory(inputs, runtime, generators, temp)
            documents["tooling"] = tooling.render("main", commit)

    output_dir.mkdir(parents=True, exist_ok=True)
    for tag, document in documents.items():
        (output_dir / f"{tag}.cdx.json").write_text(document + "\n")


def setting(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"Set {name} in the dependency-track environment")
    return value


@overload
def request(
    method: Method,
    path: str,
    payload: JsonObject | None = None,
    *,
    missing_ok: Literal[False] = False,
) -> JsonObject: ...


@overload
def request(
    method: Literal["GET"], path: str, *, missing_ok: Literal[True]
) -> JsonObject | None: ...


def request(
    method: Method,
    path: str,
    payload: JsonObject | None = None,
    *,
    missing_ok: bool = False,
) -> JsonObject | None:
    server = urlsplit(setting("DEPENDENCY_TRACK_URL"))
    if (
        server.scheme != "https"
        or server.hostname is None
        or server.username is not None
    ):
        raise SystemExit("DEPENDENCY_TRACK_URL must be an HTTPS API server URL")
    headers = {"X-Api-Key": setting("DEPENDENCY_TRACK_API_KEY")}
    url = f"{server.path.rstrip('/')}/api/v1/{path}"
    connection = http.client.HTTPSConnection(server.hostname, server.port, timeout=30)
    try:
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload)
        connection.request(method, url, body, headers)
        response = connection.getresponse()
        if response.status == 404 and missing_ok:
            return None
        if not 200 <= response.status < 300:
            raise SystemExit(
                f"Dependency-Track {method} {path}: HTTP {response.status}"
            )
        document = json.load(response)
        if not isinstance(document, dict):
            raise ValueError(f"Dependency-Track {path}: expected a JSON object")
        return document
    finally:
        connection.close()


def child_project(tag: Tag, version: str, parent: str) -> str | None:
    name = PROJECTS[tag]
    query = urlencode({"name": name, "version": version})
    result = request("GET", f"project/lookup?{query}", missing_ok=True)
    if result is None:
        return None
    # The lookup can omit the parent. Uploading with parentUUID only sets
    # the parent at creation, so check the full record before replacing a BOM.
    uuid = str(UUID(result["uuid"]))
    project = request("GET", f"project/{uuid}")
    if (
        project["name"] != name
        or project["version"] != version
        or (project.get("parent") or {}).get("uuid") != parent
        or project.get("collectionLogic")
    ):
        raise SystemExit(f"Unexpected project or parent for {name} / {version}")
    tags = {item["name"] for item in project.get("tags") or []}
    if tags.intersection(PROJECTS) != {tag}:
        raise SystemExit(f"Expected only the {tag} reporting tag on {name} / {version}")
    return uuid


class InventorySummary(NamedTuple):
    name: str
    version: str
    references: set[tuple[str, str]]
    components: list[str]
    files: dict[str, str]
    edges: set[tuple[str, str]]


def inventory(document: JsonObject) -> InventorySummary:
    # Dependency-Track rewrites bom-ref values. Compare package identities,
    # file hashes and the links between them using the exported references.
    root = document["metadata"]["component"]
    references = {
        (ref["type"], ref["url"]) for ref in root.get("externalReferences") or []
    }
    names: dict[str, str] = {root["bom-ref"]: "pygfried"}
    files: dict[str, str] = {}
    for component in document["components"]:
        if component["type"] == "file":
            name = component["name"]
            hashes = {h["alg"]: h["content"] for h in component["hashes"]}
            files[name] = hashes["SHA-256"]
        else:
            name = component["purl"]
        names[component["bom-ref"]] = name
    edges = {
        (names[entry["ref"]], names[dependency])
        for entry in document["dependencies"]
        for dependency in entry.get("dependsOn", [])
    }
    return InventorySummary(
        root["name"], root["version"], references, sorted(names.values()), files, edges
    )


def upload_project(
    tag: Tag,
    version: str,
    parent: str,
    child: str | None,
    data: bytes,
    expected: InventorySummary,
) -> None:
    payload: JsonObject = {"bom": base64.b64encode(data).decode()}
    if child is not None:
        # Sending projectTags for an existing child can replace unrelated tags.
        payload["project"] = child
    else:
        payload.update(
            projectName=PROJECTS[tag],
            projectVersion=version,
            projectTags=[{"name": tag}],
            parentUUID=parent,
            autoCreate=True,
        )
    token = UUID(request("PUT", "bom", payload)["token"])
    for _ in range(60):
        status = request("GET", f"event/token/{token}")
        if not status["processing"]:
            state = status.get("status", "UNKNOWN")
            if state != "COMPLETED":
                raise SystemExit(f"Dependency-Track import failed: {state}")
            break
        time.sleep(5)
    else:
        raise SystemExit("Timed out waiting for Dependency-Track")

    imported = child_project(tag, version, parent)
    if imported is None or (child is not None and imported != child):
        raise SystemExit("Missing or changed Dependency-Track project")
    document = request(
        "GET", f"bom/cyclonedx/project/{imported}?format=json&version=1.6"
    )
    if inventory(document) != expected:
        raise SystemExit("Imported inventory differs from the generated SBOM")
    print(f"Verified {PROJECTS[tag]} / {version} in Dependency-Track ({imported})")


def get_collection(parent: str) -> JsonObject:
    collection = request("GET", f"project/{parent}")
    if (
        collection["name"] != PROJECTS["runtime"]
        or collection.get("version")
        or collection.get("collectionLogic") != "AGGREGATE_DIRECT_CHILDREN_WITH_TAG"
        or (collection.get("collectionTag") or {}).get("name") != "runtime"
    ):
        raise ValueError(
            "Expected the versionless Pygfried collection filtered by runtime"
        )
    return collection


def update_collection_references(parent: str) -> None:
    # PATCH replaces the whole list. Read it again after the asynchronous imports.
    collection = get_collection(parent)
    existing = collection.get("externalReferences") or []
    urls = {ref["url"].rstrip("/") for ref in existing}
    missing = [ref for ref in PROJECT_REFERENCES if ref["url"] not in urls]
    if not missing:
        return

    # Dependency-Track applies defaults for these flags even on partial updates.
    payload = {
        "active": collection["active"],
        "isLatest": collection["isLatest"],
        "externalReferences": [*existing, *missing],
    }
    updated = request("PATCH", f"project/{parent}", payload)
    saved = {ref["url"].rstrip("/") for ref in updated.get("externalReferences") or []}
    if not urls.issubset(saved) or any(ref["url"] not in saved for ref in missing):
        raise SystemExit("Dependency-Track did not retain the collection links")


def upload(directory: Path, version: str) -> None:
    parent = str(UUID(setting("DEPENDENCY_TRACK_PARENT_UUID")))
    get_collection(parent)

    # Check both destinations and documents before replacing either main BOM.
    tags: tuple[Tag, ...] = (
        ("runtime", "tooling") if version == "main" else ("runtime",)
    )
    pending: list[tuple[Tag, str | None, bytes, InventorySummary]] = []
    for tag in tags:
        data = (directory / f"{tag}.cdx.json").read_bytes()
        expected = inventory(json.loads(data))
        if expected.name != PROJECTS[tag] or expected.version != version:
            raise ValueError(f"{tag} SBOM does not match the target project")
        child = child_project(tag, version, parent)
        pending.append((tag, child, data, expected))
    for tag, child, data, expected in pending:
        upload_project(tag, version, parent, child, data, expected)
    if version == "main":
        update_collection_references(parent)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    build = commands.add_parser("generate", help="Inventory a complete build")
    build.add_argument(
        "artifacts", type=Path, help="Directory with the sdist and wheels"
    )
    build.add_argument("--output-dir", type=Path, required=True)
    build.add_argument("--version", default="main", help="main or a release tag")
    build.add_argument("--commit", default="HEAD", help="Git ref used for the build")
    build.add_argument("--pypi", type=Path, help="PyPI release JSON for hash checks")

    report = commands.add_parser("upload", help="Upload and verify saved inventories")
    report.add_argument("directory", type=Path, help="Output directory from generate")
    report.add_argument("--version", required=True, help="main or a release tag")

    args = parser.parse_args()
    try:
        if args.command == "generate":
            generate(
                args.artifacts,
                args.output_dir,
                version=args.version,
                commit=args.commit,
                pypi=args.pypi,
            )
        else:
            upload(args.directory, args.version)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
