import hashlib
from pathlib import Path

from scripts import build_logo


def test_logo_regeneration_is_idempotent_and_preserves_source() -> None:
    source = build_logo.SOURCE.read_bytes()
    source_expected = "b81e50accf6788974ec85eb80a589f5464b0c11da79897e06b5954f2a5707231"
    expected = "bc069e8f76fc3553a506763fa03d8ac8e28bc0cf3aa6f46b0078ef3887868e23"

    build_logo.main()
    first = [path.read_bytes() for path in build_logo.TARGETS]
    build_logo.main()

    assert hashlib.sha256(source).hexdigest() == source_expected
    assert build_logo.SOURCE.read_bytes() == source
    assert all(hashlib.sha256(data).hexdigest() == expected for data in first)
    assert [path.read_bytes() for path in build_logo.TARGETS] == first
