from pathlib import Path

from pydantic import BaseModel, Field


class ExportConfig(BaseModel):
    output: Path
    page_size: int = Field(ge=1)
    batch_size: int = Field(ge=1)
    dry_run: bool = False
