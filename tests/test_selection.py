import pytest

from maitu_photo.config import PhotoPluginConfig
from maitu_photo.gallery import ReferenceGallery
from maitu_photo.models import AssetStatus, ReferenceAsset
from maitu_photo.selection import PhotoReferenceInputs, ReferenceSelector
from maitu_photo.storage import SQLiteStorage


@pytest.mark.asyncio
async def test_candidates_use_effective_tags_and_cache_for_the_active_embedding_model(tmp_path):
    sample = tmp_path / "sample.jpg"
    sample.touch()
    calls = []

    class Embeddings:
        model = "one"

        async def embed_texts(self, texts):
            calls.append(texts)
            return [(self.model, [1.0, 0.0] if "银色" in text else [0.0, 1.0]) for text in texts]

    with SQLiteStorage(tmp_path / "test.sqlite3") as storage:
        def add(category, name, sha, **fields):
            return storage.create_reference_asset(ReferenceAsset(
                category=category, name=name, source_path=sample, reference_path=sample, sha256=sha * 64, **fields,
            ))

        ring = add("other", "耳环", "a", tags={"appearance_summary": "金色"}, manual_tags={"appearance_summary": "银色"})
        mug = add("other", "杯子", "b", tags={"appearance_summary": "陶瓷"})
        add("other", "禁用的银色耳环", "c", status=AssetStatus.DISABLED)
        add("scene", "未审核的银色大厅", "d", tags={"privacy_eligible": False})
        llm = Embeddings()
        selector = ReferenceSelector(ReferenceGallery(storage), llm, PhotoPluginConfig())
        request = dict(description="银色", inputs=PhotoReferenceInputs(), limit=1, style="写实")

        assert [asset.id for asset in await selector.candidates(**request)] == [ring.id]
        assert len(calls) == 2 and len(calls[1]) == 2
        assert any("银色" in text for text in calls[1])
        assert all("金色" not in text for text in calls[1])
        assert [asset.id for asset in await selector.candidates(**request)] == [ring.id]
        assert len(calls) == 3
        llm.model = "two"
        excluded = PhotoReferenceInputs(excluded_ids=frozenset({ring.id}))
        assert [asset.id for asset in await selector.candidates(**{**request, "inputs": excluded})] == [mug.id]
        assert len(calls) == 5 and set(storage.reference_vectors("two")) == {mug.id}


@pytest.mark.asyncio
async def test_tags_match_effective_labels_and_preserve_fixed_references(tmp_path):
    sample = tmp_path / "sample.jpg"
    sample.touch()
    config = PhotoPluginConfig.model_validate({"studio": {"reference_search_mode": "tags"}})
    with SQLiteStorage(tmp_path / "test.sqlite3") as storage:
        def add(category, name, digest, **fields):
            return storage.create_reference_asset(ReferenceAsset(
                category=category, name=name, source_path=sample, reference_path=sample, sha256=digest * 64, **fields,
            ))

        silver = add("other", "耳环", "a", tags={"appearance_summary": "金色"}, manual_tags={"appearance_summary": "银色"})
        gold = add("other", "项链", "b", tags={"appearance_summary": "金色"})
        bedroom = add("scene", "小房间", "c", tags={"room_type": "bedroom", "privacy_eligible": True})
        add("scene", "木窗客厅", "d", tags={"room_type": "living room", "privacy_eligible": True})
        add("scene", "车站", "e", tags={"room_type": "bedroom", "privacy_eligible": False})
        selector = ReferenceSelector(ReferenceGallery(storage), object(), config)
        request = dict(description="在卧室靠着窗拍一张", limit=3, style="自然光")
        search = {"other": "银色耳环"}

        inputs = PhotoReferenceInputs(search=search)
        assert {asset.id for asset in await selector.candidates(**request, inputs=inputs)} == {bedroom.id, silver.id}
        fixed = PhotoReferenceInputs(search=search, fixed={"other": gold.id})
        assert {asset.id for asset in await selector.candidates(**request, inputs=fixed)} == {
            bedroom.id, gold.id,
        }
        excluded = PhotoReferenceInputs(search=search, excluded_ids=frozenset({silver.id}))
        assert [asset.id for asset in await selector.candidates(**request, inputs=excluded)] == [bedroom.id]
        assert storage.reference_vectors("embedding") == {}


@pytest.mark.asyncio
async def test_history_and_search_share_the_category_budget(tmp_path):
    sample = tmp_path / "sample.jpg"
    sample.touch()
    config = PhotoPluginConfig.model_validate({"studio": {"reference_search_mode": "tags"}})
    with SQLiteStorage(tmp_path / "test.sqlite3") as storage:
        def add(name, digest, **fields):
            return storage.create_reference_asset(ReferenceAsset(
                category="outfit", name=name, source_path=sample, reference_path=sample, sha256=digest * 64, **fields,
            ))

        newest = add("亚麻外套", "a")
        older = add("短袖衬衫", "b")
        matches_now = add("毛衣", "c")
        disabled = add("风衣", "d", status=AssetStatus.DISABLED)
        selector = ReferenceSelector(ReferenceGallery(storage), object(), config)
        inputs = PhotoReferenceInputs.from_payload({"history": [{"uses": [
            {"role": "outfit", "asset_id": asset.id} for asset in (disabled, newest, newest, older)
        ]}]})
        request = dict(description="一件毛衣", inputs=inputs, style="自然光")
        candidates = await selector.candidates(**request, limit=2)
        assert [asset.id for asset in candidates] == [newest.id, matches_now.id]
        candidates = await selector.candidates(**request, limit=1)
        assert [asset.id for asset in candidates] == [matches_now.id]
