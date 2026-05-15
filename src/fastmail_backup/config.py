from pathlib import Path

from pydantic import BaseModel, Field


class ExportConfig(BaseModel):
    output: Path
    page_size: int = Field(ge=1)
    download_workers: int = Field(default=8, ge=1)
    checkpoint_interval: int = Field(default=1000, ge=0)
    dry_run: bool = False
    quiet: bool = False
    resume: bool = True
