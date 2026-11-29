from time import monotonic
from typing import Any, Iterator

import pytest
from b2sdk.v2 import AuthInfoCache, B2Api, B2HttpApiConfig, RawSimulator
from b2sdk.v2.api_config import DEFAULT_HTTP_API_CONFIG
from b2sdk.v2.exception import InvalidAuthToken
from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from django_backblaze_b2 import BackblazeB2Storage, _file_info_cache, cache_account_info
from django_backblaze_b2.cache_account_info import DjangoCacheAccountInfo


class CountingCache(LocMemCache):
    def __init__(self, name: str, params: dict[str, Any]) -> None:
        super().__init__(name, params)
        self.read_keys: list[str] = []

    def get(self, key: str, default: Any = None, version: int | None = None) -> Any:
        self.read_keys.append(key)
        return super().get(key, default, version)


class CountingSimulator(RawSimulator):
    metadata_requests = 0

    def get_file_info_by_name(
        self, api_url: str, account_auth_token: str, bucket_name: str, file_name: str
    ) -> dict[str, Any]:
        self.metadata_requests += 1
        return super().get_file_info_by_name(api_url, account_auth_token, bucket_name, file_name)


class FailedAddCache(LocMemCache):
    def __init__(self, competing_write: bool) -> None:
        super().__init__(__name__, {})
        self.clear()
        self.competing_write = competing_write

    def add(self, key: str, value: Any, timeout: Any = None, version: int | None = None) -> bool:
        if self.competing_write:
            self.set(key, {**value, "size": 9}, timeout, version)
        return False


@pytest.fixture
def counting_cache() -> Iterator[CountingCache]:
    cache_settings = {
        **settings.CACHES,
        "counting-cache": {"BACKEND": f"{__name__}.CountingCache", "LOCATION": __name__},
    }
    with override_settings(CACHES=cache_settings):
        cache = caches["counting-cache"]
        assert isinstance(cache, CountingCache)
        cache.clear()
        yield cache


@pytest.fixture
def b2_storage(counting_cache: CountingCache) -> BackblazeB2Storage:
    return _create_storage("counting-cache")


def _create_storage(cache_name: str) -> BackblazeB2Storage:
    account_info = DjangoCacheAccountInfo(cache_name)
    api = B2Api(
        account_info=account_info,
        cache=AuthInfoCache(account_info),
        api_config=B2HttpApiConfig(_raw_api_class=CountingSimulator),
    )
    key_id, key = api.session.raw_api.create_account()
    api.authorize_account("production", key_id, key)
    api.create_bucket("routesheets", "allPublic")
    b2_storage = BackblazeB2Storage(bucket="routesheets", authorize_on_init=False, allow_file_overwrites=True)
    b2_storage._account_info = account_info
    b2_storage._b2_api = api
    return b2_storage


@pytest.fixture
def account_simulator(counting_cache: CountingCache, monkeypatch: pytest.MonkeyPatch) -> RawSimulator:
    simulator = RawSimulator(None)
    key_id, key = simulator.create_account()
    monkeypatch.setattr(DEFAULT_HTTP_API_CONFIG, "raw_api_class", lambda http: simulator)
    monkeypatch.setattr(
        settings,
        "BACKBLAZE_CONFIG",
        {
            **settings.BACKBLAZE_CONFIG,
            "application_key_id": key_id,
            "application_key": key,
            "bucket": "routesheets",
            "account_info": {"type": "django-cache", "cache": "counting-cache"},
        },
    )
    return simulator


@pytest.fixture
def storage_with_private_file(account_simulator: RawSimulator) -> BackblazeB2Storage:
    storage = BackblazeB2Storage(authorize_on_init=False)
    storage.b2_api.create_bucket("routesheets", "allPrivate")
    storage.save("route.txt", ContentFile(b"route"))
    return storage


def test_two_fresh_storages_download_with_one_authorization(
    storage_with_private_file: BackblazeB2Storage, account_simulator: RawSimulator, counting_cache: CountingCache
) -> None:
    counting_cache.clear()
    tokens_before_downloads = account_simulator.auth_token_counter

    with BackblazeB2Storage().open("route.txt") as first_file:
        first_contents = first_file.read()
    with BackblazeB2Storage().open("route.txt") as second_file:
        second_contents = second_file.read()

    assert first_contents == b"route"
    assert second_contents == b"route"
    assert account_simulator.auth_token_counter - tokens_before_downloads == 1


def test_changed_secret_requires_fresh_authorization(storage_with_private_file: BackblazeB2Storage) -> None:
    storage = BackblazeB2Storage(application_key="incorrect-secret", authorize_on_init=False)

    with pytest.raises(InvalidAuthToken):
        storage.open("route.txt")


def test_missing_cached_auth_token_is_refreshed_once(
    storage_with_private_file: BackblazeB2Storage, account_simulator: RawSimulator, counting_cache: CountingCache
) -> None:
    record = counting_cache.get("cached_account_info")
    del record["auth_token"]
    counting_cache.set("cached_account_info", record)
    tokens_before_downloads = account_simulator.auth_token_counter

    with BackblazeB2Storage().open("route.txt") as opened_file:
        contents = opened_file.read()
    with BackblazeB2Storage().open("route.txt") as reopened_file:
        subsequent_contents = reopened_file.read()

    assert contents == b"route"
    assert subsequent_contents == b"route"
    assert account_simulator.auth_token_counter - tokens_before_downloads == 1


def test_open_file_reauthorizes_after_auth_entry_eviction(
    storage_with_private_file: BackblazeB2Storage, counting_cache: CountingCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When opening a file, there's no actual download until read().
    This validates that if, between open and read, we evict the shared entry and
    expire the local copy, that the download obtains a fresh token
    """
    with storage_with_private_file.open("route.txt") as opened_file:
        old_token = storage_with_private_file.b2_api.account_info.get_account_auth_token()
        counting_cache.delete("cached_account_info")
        _expire_local_auth_data(monkeypatch)

        contents = opened_file.read()

    assert contents == b"route"
    assert counting_cache.get("cached_account_info")["auth_token"] != old_token


def test_open_file_reauthorizes_after_another_instance_clears_cache(
    storage_with_private_file: BackblazeB2Storage, counting_cache: CountingCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second instance clears the shared cache while the first still holds an open file.
    Once its local copy expires, the reader must replace the cleared token to download the file.
    """
    with storage_with_private_file.open("route.txt") as opened_file:
        old_token = storage_with_private_file.b2_api.account_info.get_account_auth_token()
        DjangoCacheAccountInfo("counting-cache").clear()
        _expire_local_auth_data(monkeypatch)

        contents = opened_file.read()

    assert contents == b"route"
    assert counting_cache.get("cached_account_info")["auth_token"] != old_token


def _expire_local_auth_data(monkeypatch: pytest.MonkeyPatch) -> None:
    after_expiry = monotonic() + 10
    monkeypatch.setattr(cache_account_info, "monotonic", lambda: after_expiry)


def test_storage_reads_file_metadata_once_per_file(
    b2_storage: BackblazeB2Storage, counting_cache: CountingCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["first route.txt", "second.txt", "third.txt"]
    for name in names:
        b2_storage.save(name, ContentFile(b"route"))
        b2_storage.size(name)
    after_memos_expire = monotonic() + 10
    monkeypatch.setattr(_file_info_cache, "monotonic", lambda: after_memos_expire)
    monkeypatch.setattr(cache_account_info, "monotonic", lambda: after_memos_expire)
    counting_cache.read_keys.clear()

    descriptions = []
    reads_per_file = []
    for name in names:
        descriptions.append((b2_storage.exists(name), b2_storage.url(name), b2_storage.size(name)))
        reads_per_file.append(counting_cache.read_keys[:])
        counting_cache.read_keys.clear()

    assert descriptions == [
        (True, "http://download.example.com/file/routesheets/first%20route.txt", 5),
        (True, "http://download.example.com/file/routesheets/second.txt", 5),
        (True, "http://download.example.com/file/routesheets/third.txt", 5),
    ]
    assert [len(keys) for keys in reads_per_file] == [2, 1, 1]
    assert [keys.count("cached_account_info") for keys in reads_per_file] == [1, 0, 0]


@pytest.mark.django_db
def test_cold_attachment_metadata_uses_one_database_cache_lookup_per_file() -> None:
    cache_settings = {
        **settings.CACHES,
        "database-cache": {
            "BACKEND": "django.core.cache.backends.db.DatabaseCache",
            "LOCATION": "b2_cache_table",
        },
    }
    with override_settings(CACHES=cache_settings):
        call_command("createcachetable", "b2_cache_table", verbosity=0)
        storage = _create_storage("database-cache")
        simulator = storage.b2_api.session.raw_api
        names = ["card.docx", "sheet.xlsx", "route.gpx"]
        for name in names:
            storage.save(name, ContentFile(b"route"))
        storage.url(names[0])
        simulator.metadata_requests = 0

        with CaptureQueriesContext(connection) as queries:
            descriptions = [(storage.exists(name), storage.url(name), storage.size(name)) for name in names]

        assert descriptions == [
            (True, "http://download.example.com/file/routesheets/card.docx", 5),
            (True, "http://download.example.com/file/routesheets/sheet.xlsx", 5),
            (True, "http://download.example.com/file/routesheets/route.gpx", 5),
        ]
        metadata_lookups = [
            query for query in queries if 'FROM "b2_cache_table"' in query["sql"] and " IN (" in query["sql"]
        ]
        assert len(metadata_lookups) == 3
        assert simulator.metadata_requests == 3


@pytest.mark.parametrize(("competing_write", "expected_size"), [(True, 9), (False, 5)])
def test_file_metadata_after_failed_cache_add(
    b2_storage: BackblazeB2Storage, competing_write: bool, expected_size: int
) -> None:
    b2_storage.save("route.txt", ContentFile(b"route"))
    cache = FailedAddCache(competing_write)
    file_info_cache = _file_info_cache.FileInfoCache()

    metadata = file_info_cache.get(cache, b2_storage.bucket, "route.txt")

    assert metadata is not None
    assert metadata["size"] == expected_size


def test_save_and_delete_invalidate_shared_and_local_metadata(b2_storage: BackblazeB2Storage) -> None:
    b2_storage.save("route.txt", ContentFile(b"old"))
    b2_storage.size("route.txt")

    b2_storage.save("route.txt", ContentFile(b"updated"))
    size_after_save = b2_storage.size("route.txt")
    b2_storage.delete("route.txt")
    size_after_delete = b2_storage.size("route.txt")
    b2_storage.delete("route.txt")
    exists_after_both_deletes = b2_storage.exists("route.txt")

    assert size_after_save == 7
    assert size_after_delete == 3
    assert not exists_after_both_deletes
