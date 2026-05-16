from pathlib import Path

from pydantic import BaseModel, Field


class ExportConfig(BaseModel):
    output: Path
    page_size: int = Field(ge=1)
    download_workers: int = Field(default=8, ge=1)
    blob_clients: int = Field(default=1, ge=1)
    http2: bool = True
    checkpoint_interval: int = Field(default=1000, ge=0)
    quiet: bool = False
    resume: bool = True
