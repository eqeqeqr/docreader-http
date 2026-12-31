from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class PreprocessImageResponse(_message.Message):
    __slots__ = ("image", "fallback_needed", "theta", "residual", "flip", "n_boxes", "n_kept", "status")
    IMAGE_FIELD_NUMBER: _ClassVar[int]
    FALLBACK_NEEDED_FIELD_NUMBER: _ClassVar[int]
    THETA_FIELD_NUMBER: _ClassVar[int]
    RESIDUAL_FIELD_NUMBER: _ClassVar[int]
    FLIP_FIELD_NUMBER: _ClassVar[int]
    N_BOXES_FIELD_NUMBER: _ClassVar[int]
    N_KEPT_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    image: bytes
    fallback_needed: bool
    theta: float
    residual: float
    flip: bool
    n_boxes: int
    n_kept: int
    status: str
    def __init__(self, image: _Optional[bytes] = ..., fallback_needed: bool = ..., theta: _Optional[float] = ..., residual: _Optional[float] = ..., flip: bool = ..., n_boxes: _Optional[int] = ..., n_kept: _Optional[int] = ..., status: _Optional[str] = ...) -> None: ...
