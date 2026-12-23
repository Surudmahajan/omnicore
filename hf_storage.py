"""
OmniCore — Storage Compatibility Shim
Preserves `hf_storage` import compatibility while routing all reads/writes through
the 2-way FailoverStorageManager (Hugging Face + S3/Backblaze B2/Cloudflare R2).
"""
from storage import (
    FailoverStorageManager as HFStorage,
    HFStorageProvider,
    S3StorageProvider,
    StorageProvider,
    safe_segment as _safe_segment,
    storage_manager as hf_storage,
)

__all__ = [
    "HFStorage",
    "HFStorageProvider",
    "S3StorageProvider",
    "StorageProvider",
    "_safe_segment",
    "hf_storage",
]
