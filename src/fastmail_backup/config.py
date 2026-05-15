from pathlib import Path

from pydantic import BaseModel, Field


class ExportConfig(BaseModel):
    output: Path
    page_size: int = Field(ge=1)
    dry_run: bool = False
    quiet: bool = False
