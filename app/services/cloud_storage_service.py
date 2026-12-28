from datetime import timedelta

from config.firebase_config import storage_bucket
import logging

log = logging.getLogger(__name__)


class CloudStorageService:
    """Cloud Storage operations. Resumes stay private (signed URLs only)."""

    @staticmethod
    def _signed_url(blob):
        return blob.generate_signed_url(expiration=timedelta(hours=1))

    @staticmethod
    def upload_resume(user_id: str, file_path: str, file_name: str):
        if storage_bucket is None:
            return None
        try:
            blob = storage_bucket.blob(f"resumes/{user_id}/{file_name}")
            blob.upload_from_filename(file_path)
            return CloudStorageService._signed_url(blob)
        except Exception as e:
            log.error(f"Error uploading resume: {e}")
            return None

    @staticmethod
    def upload_resume_bytes(user_id: str, file_bytes: bytes, file_name: str):
        if storage_bucket is None:
            return None
        try:
            blob = storage_bucket.blob(f"resumes/{user_id}/{file_name}")
            blob.upload_from_string(file_bytes)
            return CloudStorageService._signed_url(blob)
        except Exception as e:
            log.error(f"Error uploading resume: {e}")
            return None

    @staticmethod
    def download_resume(user_id: str, file_name: str):
        if storage_bucket is None:
            return None
        try:
            blob = storage_bucket.blob(f"resumes/{user_id}/{file_name}")
            return blob.download_as_bytes()
        except Exception as e:
            log.error(f"Error downloading resume: {e}")
            return None

    @staticmethod
    def delete_resume(user_id: str, file_name: str):
        if storage_bucket is None:
            return False
        try:
            blob = storage_bucket.blob(f"resumes/{user_id}/{file_name}")
            blob.delete()
            return True
        except Exception as e:
            log.error(f"Error deleting resume: {e}")
            return False

    @staticmethod
    def list_user_resumes(user_id: str):
        if storage_bucket is None:
            return []
        try:
            blobs = storage_bucket.list_blobs(prefix=f"resumes/{user_id}/")
            return [blob.name for blob in blobs]
        except Exception as e:
            log.error(f"Error listing resumes: {e}")
            return []
