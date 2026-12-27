import gc
import os
import subprocess
import sys
import sysconfig
import textwrap
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from shutil import copyfile

import pytest

import pygfried

conftest_path = Path(__file__).parent / "conftest.py"
archivematica_signature = (
    Path(__file__).parent.parent / "internal" / "signatures" / "archivematica.sig"
)


def test_version(siegfried_version):
    assert pygfried.version() == siegfried_version


def test_identify():
    result = pygfried.identify(str(conftest_path))
    assert result == "fmt/938"


@pytest.fixture(params=["module", "default", "archivematica"])
def identify_api(request):
    if request.param == "module":
        return pygfried
    return pygfried.Scanner(profile=request.param)


def test_pathlike_inputs(identify_api, tmp_path):
    path = tmp_path / "資料.py"
    path.write_text("print('hello')\n")

    assert identify_api.identify(path) == identify_api.identify(str(path))
    expected = identify_api.identify(str(path), detailed=True)["files"]
    assert identify_api.identify(path, detailed=True)["files"] == expected
    assert identify_api.identify_dir(tmp_path)["files"] == expected
    assert identify_api.identify_many(tmp_path.glob("*.py"))["files"] == expected


def test_identify_dir_releases_temporary_path(identify_api, tmp_path):
    class PathText(str):
        pass

    resolved = []

    class Directory:
        def __fspath__(self) -> str:
            text = PathText(tmp_path)
            resolved.append(weakref.ref(text))
            return text

    directory = Directory()
    assert identify_api.identify_dir(directory)["files"] == []
    with pytest.raises(TypeError):
        identify_api.identify_dir(directory, workers=None)
    with pytest.raises(ValueError):
        identify_api.identify_dir(directory, workers=0)

    assert len(resolved) == 3
    assert all(ref() is None for ref in resolved)


@pytest.mark.parametrize("path", ["example.png\0ignored", Path("example.png\0ignored")])
def test_paths_reject_embedded_nulls(path):
    with pytest.raises(ValueError, match="embedded null"):
        pygfried.identify(path)
    with pytest.raises(ValueError, match="embedded null"):
        pygfried.identify_dir(path)
    with pytest.raises(pygfried.GoError, match="paths must not contain null bytes"):
        pygfried.identify_many([path])
    with pytest.raises(ValueError, match="embedded null"):
        pygfried.Scanner(signature=path)


class BytesPath:
    def __fspath__(self) -> bytes:
        return b"example.png"


@pytest.mark.parametrize("path", [b"example.png", BytesPath()])
def test_rejects_byte_paths(path):
    with pytest.raises(TypeError):
        pygfried.identify(path)
    with pytest.raises(TypeError):
        pygfried.identify_dir(path)
    with pytest.raises(pygfried.GoError, match="paths must contain only strings"):
        pygfried.identify_many([path])
    with pytest.raises(TypeError):
        pygfried.Scanner(signature=path)


@pytest.mark.parametrize("filename", ["empty", "empty.txt"])
def test_identify_empty_source_error(identify_api, tmp_path, filename):
    path = tmp_path / filename
    path.touch()

    with pytest.raises(pygfried.GoError, match="^empty source$") as exc:
        identify_api.identify(str(path))

    assert type(exc.value) is pygfried.EmptySourceError
    assert isinstance(exc.value, OSError)


def test_identify_missing_file_uses_go_error(identify_api, tmp_path):
    with pytest.raises(pygfried.GoError) as exc:
        identify_api.identify(str(tmp_path / "missing.txt"))

    assert type(exc.value) is pygfried.GoError


@pytest.mark.parametrize("mode", ["detailed", "batch", "directory"])
def test_empty_source_preserves_detailed_results(identify_api, tmp_path, mode):
    empty = tmp_path / "empty.txt"
    empty.touch()
    normal = tmp_path / "normal.txt"
    normal.write_text("A nonempty text file.\n")

    if mode == "detailed":
        result = identify_api.identify(str(empty), detailed=True)
    elif mode == "batch":
        result = identify_api.identify_many([str(empty), str(normal)], workers=2)
    else:
        result = identify_api.identify_dir(str(tmp_path), workers=2)

    files = {file["filename"]: file for file in result["files"]}
    empty_result = files[str(empty)]
    assert empty_result["filesize"] == 0
    assert empty_result["errors"] == "empty source"
    assert empty_result["matches"][0]["id"] == "x-fmt/111"
    assert empty_result["matches"][0]["basis"] == "extension match txt"
    assert empty_result["matches"][0]["warning"] == "match on extension only"
    if mode == "detailed":
        assert len(files) == 1
    else:
        assert len(files) == 2
        assert files[str(normal)]["errors"] == ""
        assert files[str(normal)]["matches"][0]["id"] == "x-fmt/111"


def test_identify_detailed(siegfried_version):
    result = pygfried.identify(str(conftest_path), detailed=True)

    assert result["siegfried"] == siegfried_version
    datetime.fromisoformat(result["scandate"])
    assert result["signature"] == "default.sig"
    datetime.fromisoformat(result["created"])
    assert len(result["identifiers"]) > 0
    assert len(result["files"]) == 1

    finfo = dict(result["files"][0])
    datetime.fromisoformat(str(finfo.pop("modified")))
    assert finfo == {
        "filename": str(conftest_path),
        "filesize": conftest_path.stat().st_size,
        "errors": "",
        "matches": [
            {
                "ns": "pronom",
                "id": "fmt/938",
                "format": "Python Source Code File",
                "version": "",
                "mime": "",
                "class": "Text (Structured)",
                "basis": "extension match py",
                "warning": "match on extension only",
            }
        ],
    }


def test_identify_detailed_escapes_error_strings():
    path = "C:\\Users\\j472\\Documents\\missing"

    result = pygfried.identify(path, detailed=True)

    assert len(result["files"]) == 1
    assert result["files"][0]["filename"] == path
    assert path in result["files"][0]["errors"]


def test_identify_many(siegfried_version):
    result = pygfried.identify_many(
        [str(conftest_path), str(conftest_path.parent / "__init__.py")],
        workers=2,
    )

    assert result["siegfried"] == siegfried_version
    assert [file["filename"] for file in result["files"]] == [
        str(conftest_path),
        str(conftest_path.parent / "__init__.py"),
    ]


def test_identify_many_empty():
    result = pygfried.identify_many([])

    assert result["files"] == []


def test_identify_many_rejects_bad_workers():
    with pytest.raises(ValueError, match="workers must be between 1 and 1024"):
        pygfried.identify_many([], workers=0)


def test_identify_many_accepts_mixed_paths():
    class CustomPath:
        def __fspath__(self) -> str:
            return str(conftest_path.with_name("__init__.py"))

    paths = [CustomPath(), "README.md", conftest_path]
    result = pygfried.identify_many(iter(paths), workers=2)

    assert [file["filename"] for file in result["files"]] == [
        str(conftest_path.with_name("__init__.py")),
        "README.md",
        str(conftest_path),
    ]


def test_identify_many_rejects_invalid_paths():
    with pytest.raises(pygfried.GoError, match="paths must contain only strings"):
        pygfried.identify_many([42])  # ty: ignore[invalid-argument-type]


def test_identify_many_releases_paths(identify_api):
    class PathText(str):
        pass

    valid = PathText("example.png")
    invalid = PathText("bad\0path")
    refs = weakref.ref(valid), weakref.ref(invalid)

    identify_api.identify_many([valid])
    with pytest.raises(pygfried.GoError):
        identify_api.identify_many([valid, invalid])

    del valid, invalid
    gc.collect()
    assert all(ref() is None for ref in refs)


def test_identify_many_validates_paths_in_order():
    class BrokenPath:
        def __fspath__(self) -> str:
            raise ValueError("path unavailable")

    with pytest.raises(pygfried.GoError, match="paths must not contain null bytes"):
        pygfried.identify_many(["bad\0path", BrokenPath()])
    with pytest.raises(ValueError, match="path unavailable"):
        pygfried.identify_many([conftest_path, BrokenPath()])


def test_identify_many_rejects_string_path_iterable():
    with pytest.raises(TypeError, match="not a string"):
        pygfried.identify_many(str(conftest_path))


def test_identify_dir_recursive(tmp_path):
    root_file = tmp_path / "a.py"
    root_file.write_text("print('hello')\n")
    nested = tmp_path / "nested"
    nested.mkdir()
    nested_file = nested / "b.py"
    nested_file.write_text("print('hello')\n")

    result = pygfried.identify_dir(str(tmp_path), workers=2)

    assert [file["filename"] for file in result["files"]] == [
        str(root_file),
        str(nested_file),
    ]


def test_identify_dir_non_recursive(tmp_path):
    root_file = tmp_path / "a.py"
    root_file.write_text("print('hello')\n")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "b.py").write_text("print('hello')\n")

    result = pygfried.identify_dir(str(tmp_path), recursive=False)

    assert [file["filename"] for file in result["files"]] == [str(root_file)]


def test_identify_dir_skips_symlinks(tmp_path):
    target = tmp_path / "target.py"
    target.write_text("print('hello')\n")
    link = tmp_path / "link.py"
    try:
        link.symlink_to(target)
    except OSError as err:
        pytest.skip(f"symlink unavailable: {err}")

    result = pygfried.identify_dir(str(tmp_path))

    assert [file["filename"] for file in result["files"]] == [str(target)]


def test_identify_dir_follows_file_symlinks(tmp_path):
    target = tmp_path / "target.py"
    target.write_text("print('hello')\n")
    link = tmp_path / "link.py"
    try:
        link.symlink_to(target)
    except OSError as err:
        pytest.skip(f"symlink unavailable: {err}")

    result = pygfried.identify_dir(str(tmp_path), follow_symlinks=True)

    assert [file["filename"] for file in result["files"]] == [
        str(link),
        str(target),
    ]


def test_identify_dir_follows_directory_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    target = target_dir / "target.py"
    target.write_text("print('hello')\n")
    link = root / "linked"
    try:
        link.symlink_to(target_dir, target_is_directory=True)
    except OSError as err:
        pytest.skip(f"symlink unavailable: {err}")

    result = pygfried.identify_dir(str(root), follow_symlinks=True)

    assert [file["filename"] for file in result["files"]] == [
        str(link / "target.py"),
    ]


def test_identify_dir_skips_symlink_cycles(tmp_path):
    target = tmp_path / "target.py"
    target.write_text("print('hello')\n")
    link = tmp_path / "loop"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except OSError as err:
        pytest.skip(f"symlink unavailable: {err}")

    result = pygfried.identify_dir(str(tmp_path), follow_symlinks=True)

    assert [file["filename"] for file in result["files"]] == [str(target)]


def test_identify_dir_skips_repeated_symlink_targets(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    target = target_dir / "target.py"
    target.write_text("print('hello')\n")
    first = root / "a"
    second = root / "b"
    try:
        first.symlink_to(target_dir, target_is_directory=True)
        second.symlink_to(target_dir, target_is_directory=True)
    except OSError as err:
        pytest.skip(f"symlink unavailable: {err}")

    result = pygfried.identify_dir(str(root), follow_symlinks=True)

    assert [file["filename"] for file in result["files"]] == [
        str(first / "target.py"),
    ]


def test_identify_dir_requires_directory():
    with pytest.raises(pygfried.GoError, match="is not a directory"):
        pygfried.identify_dir(str(conftest_path))


def test_identify_dir_validates_path_before_workers():
    with pytest.raises(ValueError, match="embedded null"):
        pygfried.identify_dir("bad\0path", workers=None)  # ty: ignore[invalid-argument-type]


def test_scanner_defaults_to_default_profile():
    scanner = pygfried.Scanner()

    assert scanner.profile == "default"
    assert scanner.signature == "default.sig"
    assert scanner.identify(str(conftest_path)) == pygfried.identify(str(conftest_path))


def test_scanner_accepts_explicit_default_profile():
    scanner = pygfried.Scanner(profile="default")

    assert scanner.profile == "default"
    assert scanner.signature == "default.sig"


def test_scanner_profile_properties_are_read_only():
    scanner = pygfried.Scanner()

    with pytest.raises(AttributeError):
        scanner.profile = "archivematica"  # ty: ignore[invalid-assignment]
    with pytest.raises(AttributeError):
        scanner.signature = "custom.sig"  # ty: ignore[invalid-assignment]


def test_scanner_rejects_positional_profile():
    with pytest.raises(TypeError, match="takes no positional arguments"):
        pygfried.Scanner("archivematica")  # ty: ignore[too-many-positional-arguments]


def test_scanner_rejects_conflicting_sources():
    with pytest.raises(
        ValueError,
        match="profile and signature are mutually exclusive",
    ):
        pygfried.Scanner(
            profile="default",
            signature=str(archivematica_signature),
        )


def test_scanner_rejects_unknown_profile():
    with pytest.raises(ValueError, match='unknown profile "unknown"'):
        pygfried.Scanner(profile="unknown")  # ty: ignore[invalid-argument-type]


def test_scanner_rejects_empty_signature():
    with pytest.raises(ValueError, match="signature must not be empty"):
        pygfried.Scanner(signature="")


def test_archivematica_profile_identifies_extended_signatures(tmp_path):
    ad1 = tmp_path / "sample.ad1"
    ad1.write_bytes(b"ADSEGMENTEDFILE")
    raw = tmp_path / "sample.dd"
    raw.write_bytes(b"small raw image")
    encrypted = tmp_path / "encrypted.ad1"
    encrypted.write_bytes(b"ADCRYPT")
    aff = tmp_path / "sample.aff"
    aff.write_bytes(b"AFF10\r\n\0")

    default = pygfried.Scanner()
    archivematica = pygfried.Scanner(profile="archivematica")

    assert default.identify(str(ad1)) == "fmt/842"
    assert archivematica.identify(str(ad1)) == "archivematica-fmt/2"
    assert default.identify(str(raw)) == "x-fmt/111"
    assert archivematica.identify(str(raw)) == "archivematica-fmt/4"
    assert default.identify(str(encrypted)) == "fmt/843"
    assert archivematica.identify(str(encrypted)) == "archivematica-fmt/3"
    assert default.identify(str(aff)) == "fmt/844"
    assert archivematica.identify(str(aff)) == "archivematica-fmt/5"
    assert archivematica.profile == "archivematica"
    assert archivematica.signature == "archivematica.sig"

    detailed = archivematica.identify(str(ad1), detailed=True)
    assert detailed["signature"] == "archivematica.sig"
    assert detailed["files"][0]["matches"][0]["id"] == "archivematica-fmt/2"


@pytest.mark.parametrize("path_type", [str, Path])
def test_external_signature_is_loaded_eagerly(tmp_path, path_type):
    signature = tmp_path / "custom.sig"
    copyfile(archivematica_signature, signature)
    scanner = pygfried.Scanner(signature=path_type(signature))
    signature.unlink()

    ad1 = tmp_path / "sample.ad1"
    ad1.write_bytes(b"ADSEGMENTEDFILE")

    assert scanner.profile is None
    assert scanner.signature == "custom.sig"
    assert scanner.identify(str(ad1)) == "archivematica-fmt/2"
    assert scanner.identify(str(ad1), detailed=True)["signature"] == "custom.sig"


def test_external_signature_escapes_name_in_detailed_results(tmp_path):
    signature = tmp_path / 'custom"\n.sig'
    try:
        copyfile(archivematica_signature, signature)
    except OSError as err:
        pytest.skip(f"signature filename unavailable: {err}")

    scanner = pygfried.Scanner(signature=str(signature))
    result = scanner.identify(str(conftest_path), detailed=True)

    assert scanner.signature == signature.name
    assert result["signature"] == signature.name


def test_external_signature_rejects_missing_file(tmp_path):
    with pytest.raises(pygfried.GoError, match="error opening signature file"):
        pygfried.Scanner(signature=str(tmp_path / "missing.sig"))


def test_external_signature_rejects_invalid_file(tmp_path):
    signature = tmp_path / "invalid.sig"
    signature.write_bytes(b"not a signature")

    with pytest.raises(pygfried.GoError, match="not a siegfried signature file"):
        pygfried.Scanner(signature=str(signature))


def test_scanner_identify_many():
    scanner = pygfried.Scanner(profile="archivematica")

    result = scanner.identify_many(
        [str(conftest_path), str(conftest_path.parent / "__init__.py")],
        workers=2,
    )

    assert result["signature"] == "archivematica.sig"
    assert [file["filename"] for file in result["files"]] == [
        str(conftest_path),
        str(conftest_path.parent / "__init__.py"),
    ]


def test_scanner_identify_dir(tmp_path):
    scanner = pygfried.Scanner(profile="archivematica")
    root_file = tmp_path / "sample.py"
    root_file.write_text("print('hello')\n")

    result = scanner.identify_dir(str(tmp_path), workers=2)

    assert result["signature"] == "archivematica.sig"
    assert [file["filename"] for file in result["files"]] == [str(root_file)]


@pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED"),
    reason="requires free-threaded CPython",
)
def test_import_keeps_gil_disabled():
    # Import in a fresh interpreter to catch an implicit fallback to the GIL.
    subprocess.run(
        [
            sys.executable,
            "-E",
            "-W",
            "error::RuntimeWarning",
            "-c",
            "import sys, pygfried; assert not sys._is_gil_enabled()",
        ],
        cwd=Path(pygfried.__file__).parent,
        check=True,
        timeout=15,
    )


def test_scans_release_gil(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("requires a named pipe")

    pipe = tmp_path / "sample.ad1"
    os.mkfifo(pipe)

    # The writer can only send data once Go opens the pipe for reading. If Go
    # holds the GIL while waiting for data, neither thread can proceed. Bound
    # the wait in a subprocess so a regression cannot hang the test suite.
    code = textwrap.dedent("""
        import gc
        import sys
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path

        import pygfried

        pipe = Path(sys.argv[1])

        def send(data):
            with pipe.open("wb") as stream:
                # Even without a GIL, collection needs the blocked reader
                # to have detached its Python thread state.
                gc.collect()
                stream.write(data)

        with ThreadPoolExecutor(max_workers=1) as writer:
            pending = writer.submit(send, Path(sys.argv[2]).read_bytes())
            scanner = pygfried.Scanner(signature=pipe)
            pending.result()

            pending = writer.submit(send, b"ADSEGMENTEDFILE")
            identifier = scanner.identify(pipe)
            assert identifier == "archivematica-fmt/2"
            pending.result()

            pending = writer.submit(send, b"ADSEGMENTEDFILE")
            result = pygfried.identify_many([pipe])
            assert result["files"][0]["matches"][0]["id"] == "fmt/842"
            pending.result()
    """)
    subprocess.run(
        [sys.executable, "-E", "-c", code, str(pipe), str(archivematica_signature)],
        cwd=Path(pygfried.__file__).parent,
        check=True,
        timeout=15,
    )


def test_scanner_can_be_shared_between_threads(tmp_path):
    scanner = pygfried.Scanner(profile="archivematica")
    ad1 = tmp_path / "sample.ad1"
    ad1.write_bytes(b"ADSEGMENTEDFILE")
    empty = tmp_path / "empty"
    empty.touch()

    with ThreadPoolExecutor(max_workers=8) as executor:
        calls = [
            (
                executor.submit(scanner.identify, ad1),
                executor.submit(scanner.identify, empty),
            )
            for _ in range(16)
        ]
        for success, failure in calls:
            assert success.result() == "archivematica-fmt/2"
            with pytest.raises(pygfried.EmptySourceError):
                failure.result()


def test_scanner_releases_type_reference():
    scanner = pygfried.Scanner()
    del scanner
    # Free-threaded CPython merges per-thread type references during collection.
    gc.collect()
    initial_refcount = sys.getrefcount(pygfried.Scanner)

    for _ in range(10):
        scanner = pygfried.Scanner()
        del scanner

    gc.collect()
    final_refcount = sys.getrefcount(pygfried.Scanner)
    assert final_refcount == initial_refcount
