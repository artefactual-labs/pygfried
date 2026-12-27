from collections.abc import Iterable
from os import PathLike
from typing import Literal
from typing import TypedDict
from typing import overload

class GoError(OSError):
    """Exception raised when Go code encounters an error."""

class EmptySourceError(GoError):
    """Exception raised when identifying an empty file without detailed results."""

SimpleIdentifyResult = str | None
_StrPath = str | PathLike[str]

Match = TypedDict(
    "Match",
    {
        "ns": str,
        "id": str,
        "format": str,
        "version": str,
        "mime": str,
        "class": str,
        "basis": str,
        "warning": str,
    },
)

class File(TypedDict):
    filename: str
    filesize: int
    modified: str
    errors: str
    matches: list[Match]

class Identifier(TypedDict):
    name: str
    details: str

class DetailedIdentifyResult(TypedDict):
    siegfried: str
    scandate: str
    signature: str
    created: str
    identifiers: list[Identifier]
    files: list[File]

class Scanner:
    def __init__(
        self,
        *,
        profile: Literal["default", "archivematica"] | None = None,
        signature: _StrPath | None = None,
    ) -> None: ...
    @property
    def profile(self) -> Literal["default", "archivematica"] | None: ...
    @property
    def signature(self) -> str: ...
    @overload
    def identify(
        self,
        path: _StrPath,
        detailed: Literal[True],
    ) -> DetailedIdentifyResult: ...
    @overload
    def identify(
        self,
        path: _StrPath,
        detailed: Literal[False] = False,
    ) -> SimpleIdentifyResult: ...
    def identify_many(
        self,
        paths: Iterable[_StrPath],
        *,
        workers: int = 1,
    ) -> DetailedIdentifyResult: ...
    def identify_dir(
        self,
        path: _StrPath,
        *,
        recursive: bool = True,
        workers: int = 1,
        follow_symlinks: bool = False,
    ) -> DetailedIdentifyResult: ...

@overload
def identify(path: _StrPath, detailed: Literal[True]) -> DetailedIdentifyResult: ...
@overload
def identify(
    path: _StrPath, detailed: Literal[False] = False
) -> SimpleIdentifyResult: ...
def identify_many(
    paths: Iterable[_StrPath],
    *,
    workers: int = 1,
) -> DetailedIdentifyResult: ...
def identify_dir(
    path: _StrPath,
    *,
    recursive: bool = True,
    workers: int = 1,
    follow_symlinks: bool = False,
) -> DetailedIdentifyResult: ...
def version() -> str: ...
