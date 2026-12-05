"""Request bodies.  Response shapes are plain dicts built in service.py."""
from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field


class RecordingIn(BaseModel):
    id: str = Field(..., examples=["REC-A"])
    title: str = Field("", examples=["《长夜》第一集"])
    characters: List[str] = Field(default_factory=list, examples=[["旁白", "阿澈", "沈姐"]])


class SegmentIn(BaseModel):
    seq: int = Field(..., description="段号，从 1 开始", examples=[1])
    character: str = Field(..., examples=["旁白"])
    line: str = Field(..., examples=["雨落了一整夜。"])
    takes: List[str] = Field(default_factory=list, description="该段的原录音编号",
                            examples=[["A-01", "A-01b"]])


class BleedIn(BaseModel):
    segment_id: str = Field(..., examples=["REC-A-S002"])
    source_take_id: str = Field(..., description="混进该段的其他原录音编号（旧声）",
                                examples=["A-01"])


class RecordingImportIn(BaseModel):
    recording: RecordingIn
    segments: List[SegmentIn]
    bleeding: List[BleedIn] = Field(default_factory=list)


class TakeIn(BaseModel):
    id: str = Field(..., examples=["D-A01"])
    segment_id: str = Field(..., examples=["REC-A-S001"])
    label: str = ""
    is_clean: bool = Field(False, description="是否为干净补录（交付前必须为 true）")


class TakePatch(BaseModel):
    label: Optional[str] = None
    is_clean: Optional[bool] = None


class OrderIn(BaseModel):
    id: str = Field(..., examples=["ADUB-1"])
    selected_take_ids: List[str] = Field(..., description="选中要换掉的原录音",
                                         examples=[["A-01"]])
    note: str = Field("", examples=["A-01 有嘶声"])


class DeliveryItemIn(BaseModel):
    item_id: str = Field(..., examples=["ADUB-1-REC-A-S001"])
    delivered_take_id: str = Field(..., examples=["D-A01"])


class DeliveryIn(BaseModel):
    items: List[DeliveryItemIn] = Field(default_factory=list)
