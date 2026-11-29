import pytest

from maitu_photo.config import PhotoPluginConfig
from maitu_photo.gallery import ReferenceGallery
from maitu_photo.models import ReferenceAsset
from maitu_photo.selection import PhotoReferenceInputs, ReferenceSelector
from maitu_photo.storage import SQLiteStorage


@pytest.mark.asyncio
async def test_scene_retrieval_respects_explicit_choice_and_review(tmp_path):
    sample = tmp_path / "sample.jpg"
    sample.touch()
    with SQLiteStorage(tmp_path / "study.sqlite3") as storage:
        private = storage.create_reference_asset(ReferenceAsset(
            category="scene", name="客厅", tags={"privacy_eligible": True},
            source_path=sample, reference_path=sample, sha256="a" * 64,
        ))
        public = storage.create_reference_asset(ReferenceAsset(
            category="scene", name="车站", tags={"privacy_eligible": False},
            source_path=sample, reference_path=sample, sha256="b" * 64,
        ))
        selector = ReferenceSelector(ReferenceGallery(storage), None, PhotoPluginConfig())
        request = dict(description="客厅", limit=3, style="自然光")
        fixed = PhotoReferenceInputs(fixed={"scene": private.id})
        assert [asset.id for asset in await selector.candidates(**request, inputs=fixed)] == [private.id]
        with pytest.raises(ValueError, match="场景参考图已不可用"):
            await selector.candidates(**request, inputs=PhotoReferenceInputs(fixed={"scene": public.id}))
        assert not await selector.candidates(**request, inputs=PhotoReferenceInputs(omitted=("scene",)))
