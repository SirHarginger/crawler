from __future__ import annotations

import pytest

from screening_crawler.connectors import load_connector


def test_load_connector_imports_registered_dataset() -> None:
    connector = load_connector("un_sc_consolidated")
    assert connector.metadata.key == "un_sc_consolidated"


def test_load_connector_rejects_unknown_key() -> None:
    with pytest.raises(ValueError, match="no dataset package registered"):
        load_connector("not_a_real_dataset")
