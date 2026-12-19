"""No translation may be UTF-8 that was decoded as Latin-1 and saved again.

70 Korean and 70 Chinese texts were, among them the setup dialog and most
entity names; users saw "ì¡°ëª\\x85" instead of "조명".
"""
import json
from pathlib import Path

import pytest

TRANSLATIONS = sorted(
    (Path(__file__).parent.parent / "custom_components/harvia_sauna/translations").glob(
        "*.json"
    )
)


def _texts(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _texts(value, f"{path}/{key}")
    else:
        yield path, node


def _double_encoded(text: str) -> bool:
    for encoding in ("latin-1", "cp1252"):
        try:
            if text.encode(encoding).decode("utf-8") != text:
                return True
        except UnicodeError:
            continue
    return False


def test_the_check_itself() -> None:
    assert TRANSLATIONS
    assert _double_encoded("조명".encode().decode("latin-1"))
    assert not _double_encoded("조명")
    assert not _double_encoded("Tür geöffnet")


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.stem)
def test_no_double_encoded_text(path: Path) -> None:
    texts = _texts(json.loads(path.read_text(encoding="utf-8")))
    assert [key for key, text in texts if _double_encoded(text)] == []
