import json
from pathlib import Path

import pytest

from headless_et.media.receipts import ReceiptExtraction

FIXTURES = Path(__file__).parent / "fixtures"


def load_extraction(name: str) -> ReceiptExtraction:
    return ReceiptExtraction.model_validate(json.loads((FIXTURES / name).read_text()))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
