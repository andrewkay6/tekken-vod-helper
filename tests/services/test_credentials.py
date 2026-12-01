"""Packet 20 - the credential provider and the store that owns the three slots.

Four things are pinned here, in the order the packet's compatibility rule cares about.

*The targets are the legacy ones, literally.* Every slot is written under the target name
``windows_credentials`` already uses, and the store exposes no method that takes a target,
so "no other way in" is a property of the interface rather than a policy someone has to
remember. The off-Windows round trip goes through ``windows_credentials`` itself in both
directions: a token written by the store is read by the legacy module, and a token written
by the legacy module is read by the store. That is the shared-storage promise the desktop
app depends on, tested against the real file and not a stand-in.

*``status()`` answers booleans.* Three of them and the provider kind. No value, no length,
no prefix, no filename - checked by planting distinctive values and reading the status back
as a string, a repr and a dict.

*The three providers behave as their kinds claim.* ``injected`` keeps values in memory,
``unavailable`` reads nothing and refuses every write, and ``windows``/``file`` delegates
to the legacy module's three functions - asserted by replacing those three functions and
watching which one was called with what. Every assertion here goes through a provider's
public methods, never a private attribute, because the protocol is the contract.

*No error quotes anything.* A provider failure is refused with fixed text whose cause is
suppressed, tested both with a provider that raises a message naming a path and a token and
with the real ``windows_credentials`` error for a credential file that is readable by other
users, whose text is that path.

Nothing here touches ``$HOME/.config/tvh/credentials.json``: an autouse fixture points
``$TVH_CREDENTIALS_FILE`` at each test's own directory first.
"""

import dataclasses
import inspect
import json
import os
import stat
import sys
import traceback
from pathlib import Path

import pytest

from tekken_vod_helper import windows_credentials as wc
from tekken_vod_helper.services import credentials as cred
from tekken_vod_helper.services.credentials import (
    CredentialProvider,
    CredentialStore,
    CredentialStoreError,
    CredentialsUnavailable,
    LegacyCredentialProvider,
    MemoryCredentialProvider,
    UnavailableCredentialProvider,
)

#: Distinctive values, so "absent from this body" cannot mean "coincidentally short".
TOKEN = "SECRET-STARTGG-TOKEN-4f3e2d"
CLIENT_ID = "SECRET-CLIENT-ID-7a8b9c.apps.googleusercontent.com"
CLIENT_SECRET = "SECRET-CLIENT-SECRET-1d2e3f"
REFRESH_TOKEN = "SECRET-REFRESH-TOKEN-6b5a4c"
CREDENTIAL_PATH = "/home/operator/.config/tvh/credentials.json"

#: The four names the legacy app has always used. Retyped on purpose: a change here is a
#: compatibility break, and this file is where it has to be noticed.
LEGACY_TARGETS = (
    "TekkenVodHelper:start.gg-token",
    "TekkenVodHelper:youtube-client-id",
    "TekkenVodHelper:youtube-client-secret",
    "TekkenVodHelper:youtube-refresh-token",
)

ALL_VALUES = (TOKEN, CLIENT_ID, CLIENT_SECRET, REFRESH_TOKEN, CREDENTIAL_PATH)

#: The whole vocabulary of fixed messages this layer may answer with.
STORE_MESSAGE = "The credential store refused that change."
UNAVAILABLE_MESSAGE = "This server cannot store credentials on this machine."
MESSAGES = (STORE_MESSAGE, UNAVAILABLE_MESSAGE)


@pytest.fixture(autouse=True)
def isolated_credential_file(tmp_path, monkeypatch):
    """No test in this file may reach the operator's own credential file."""
    path = tmp_path / "credentials.json"
    monkeypatch.setenv(wc.CREDENTIALS_FILE_ENV, str(path))
    return path


class DictProvider:
    """A provider over a plain dict, so a test can seed and read back stored targets.

    It is a ``CredentialProvider`` by the protocol and nothing more: every assertion below
    goes through ``read``/``write``/``delete``/``kind``, which is the interface the store is
    actually promised, so a change to a real provider's internals cannot make one of these
    checks pass or fail by accident.
    """

    kind = "recording"

    def __init__(self, values=None):
        self.values = dict(values or {})
        self.calls = []

    def read(self, target):
        self.calls.append(("read", target))
        return self.values.get(target)

    def write(self, target, value):
        self.calls.append(("write", target, value))
        self.values[target] = value

    def delete(self, target):
        self.calls.append(("delete", target))
        self.values.pop(target, None)

    def calls_of(self, action):
        return [call for call in self.calls if call[0] == action]


class ExplodingProvider:
    """A provider whose failure message is exactly the kind of thing that must not leak."""

    kind = "exploding"

    def __init__(self, message):
        self.message = message

    def read(self, target):
        raise wc.CredentialError(self.message)

    def write(self, target, value):
        raise wc.CredentialError(self.message)

    def delete(self, target):
        raise wc.CredentialError(self.message)


class RefusingSecondWriteProvider(DictProvider):
    """A provider that fails partway through the YouTube client pair."""

    def __init__(self):
        super().__init__()
        self.attempts = []

    def write(self, target, value):
        self.attempts.append(target)
        if len(self.attempts) == 2:
            raise RuntimeError(f"refused for {CREDENTIAL_PATH} holding {TOKEN}")
        super().write(target, value)


def filled_store(**slots):
    """A store over a seeded dict provider, by slot name rather than by target."""
    provider = DictProvider()
    for name, value in slots.items():
        provider.write(TARGETS[name], value)
    provider.calls = []
    return CredentialStore(provider), provider


TARGETS = {
    "startgg": wc.TARGET_STARTGG_TOKEN,
    "client_id": wc.TARGET_YOUTUBE_CLIENT_ID,
    "client_secret": wc.TARGET_YOUTUBE_CLIENT_SECRET,
    "refresh": wc.TARGET_YOUTUBE_REFRESH_TOKEN,
}


def make_data_dir(root: Path, name: str = "data") -> Path:
    data_dir = root / name
    data_dir.mkdir(parents=True)
    return data_dir


# ------------------------------------------------------------------ the slots and targets


def test_every_slot_is_written_under_the_legacy_target_name_it_claims():
    provider = DictProvider()
    store = CredentialStore(provider)
    store.write_startgg_token(TOKEN)
    store.write_youtube_client(CLIENT_ID, CLIENT_SECRET)
    store.write_youtube_refresh_token(REFRESH_TOKEN)
    assert provider.calls == [
        ("write", wc.TARGET_STARTGG_TOKEN, TOKEN),
        ("write", wc.TARGET_YOUTUBE_CLIENT_ID, CLIENT_ID),
        ("write", wc.TARGET_YOUTUBE_CLIENT_SECRET, CLIENT_SECRET),
        ("write", wc.TARGET_YOUTUBE_REFRESH_TOKEN, REFRESH_TOKEN),
    ]
    assert sorted(provider.calls_of("write")[i][1] for i in range(4)) == sorted(LEGACY_TARGETS)


def test_every_slot_is_read_and_cleared_through_its_own_target_only():
    provider = DictProvider()
    store = CredentialStore(provider)
    store.read_startgg_token()
    store.read_youtube_client()
    store.read_youtube_refresh_token()
    store.delete_startgg_token()
    assert provider.calls_of("read") == [
        ("read", wc.TARGET_STARTGG_TOKEN),
        ("read", wc.TARGET_YOUTUBE_CLIENT_ID),
        ("read", wc.TARGET_YOUTUBE_CLIENT_SECRET),
        ("read", wc.TARGET_YOUTUBE_REFRESH_TOKEN),
    ]
    assert provider.calls_of("delete") == [("delete", wc.TARGET_STARTGG_TOKEN)]
    assert provider.calls_of("write") == []


def test_clearing_one_slot_leaves_the_other_three_alone():
    store, provider = filled_store(
        startgg=TOKEN, client_id=CLIENT_ID, client_secret=CLIENT_SECRET, refresh=REFRESH_TOKEN
    )
    store.delete_startgg_token()
    store.delete_youtube_refresh_token()
    assert sorted(provider.values) == sorted(
        [wc.TARGET_YOUTUBE_CLIENT_ID, wc.TARGET_YOUTUBE_CLIENT_SECRET]
    )
    assert store.status().youtube_client is True
    assert store.status().startgg_token is False


def test_the_store_exposes_no_method_that_takes_a_target():
    """The four names are the whole vocabulary, so nothing else can be addressed."""
    for name in dir(CredentialStore):
        if name.startswith("_"):
            continue
        member = getattr(CredentialStore, name)
        if not callable(member):
            continue
        parameters = list(inspect.signature(member).parameters)
        assert "target" not in parameters and "targets" not in parameters, (name, parameters)
    # And the four frozen names are the only targets this module can reach for at all.
    addressed = {
        value
        for value in vars(cred).values()
        if isinstance(value, str) and value.startswith("TekkenVodHelper:")
    }
    assert addressed == set(LEGACY_TARGETS)


# ------------------------------------------------------------------------ status answers


def test_status_answers_three_booleans_and_the_provider_kind_only():
    store, _ = filled_store()
    status = store.status()
    assert dataclasses.is_dataclass(status)
    assert [field.name for field in dataclasses.fields(status)] == [
        "provider_kind",
        "startgg_token",
        "youtube_client",
        "youtube_authorized",
    ]
    assert status.provider_kind == "recording"
    assert (status.startgg_token, status.youtube_client, status.youtube_authorized) == (
        False,
        False,
        False,
    )


def test_each_boolean_flips_only_when_its_own_slot_holds_something():
    store, provider = filled_store()
    provider.write(wc.TARGET_STARTGG_TOKEN, TOKEN)
    assert (store.status().startgg_token, store.status().youtube_authorized) == (True, False)
    provider.write(wc.TARGET_YOUTUBE_CLIENT_ID, CLIENT_ID)
    assert store.status().youtube_client is False, "half a client authorizes nothing"
    provider.write(wc.TARGET_YOUTUBE_CLIENT_SECRET, CLIENT_SECRET)
    provider.write(wc.TARGET_YOUTUBE_REFRESH_TOKEN, REFRESH_TOKEN)
    status = store.status()
    assert (status.startgg_token, status.youtube_client, status.youtube_authorized) == (
        True,
        True,
        True,
    )


def test_status_never_carries_a_value_a_length_a_prefix_or_a_path():
    store, _ = filled_store(
        startgg=TOKEN,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        refresh=REFRESH_TOKEN,
    )
    status = store.status()
    for rendering in (
        repr(status),
        str(status),
        str(dataclasses.asdict(status)),
        json.dumps(dataclasses.asdict(status)),
    ):
        for value in ALL_VALUES:
            assert value not in rendering, (value, rendering)
            assert value[:10] not in rendering, (value, rendering)
    assert all(
        isinstance(getattr(status, name), bool)
        for name in ("startgg_token", "youtube_client", "youtube_authorized")
    )


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_a_stored_blank_is_not_a_credential(blank):
    store, _ = filled_store(startgg=blank)
    assert store.read_startgg_token() is None
    assert store.status().startgg_token is False


def test_status_reads_the_provider_every_time_rather_than_a_cache():
    """An operator who runs the legacy sign-in script mid-session is seen on the next read."""
    store, provider = filled_store()
    assert store.status().youtube_authorized is False
    provider.write(wc.TARGET_YOUTUBE_REFRESH_TOKEN, REFRESH_TOKEN)
    assert store.status().youtube_authorized is True
    provider.delete(wc.TARGET_YOUTUBE_REFRESH_TOKEN)
    assert store.status().youtube_authorized is False


def test_the_client_pair_is_one_read_and_both_halves_arrive_together():
    store, provider = filled_store()
    assert store.read_youtube_client() is None
    provider.write(wc.TARGET_YOUTUBE_CLIENT_SECRET, CLIENT_SECRET)
    assert store.read_youtube_client() is None
    provider.write(wc.TARGET_YOUTUBE_CLIENT_ID, CLIENT_ID)
    client = store.read_youtube_client()
    assert (client.client_id, client.client_secret) == (CLIENT_ID, CLIENT_SECRET)


# --------------------------------------------------------------------------- providers


def test_all_three_providers_satisfy_the_protocol_structurally():
    for provider in (
        LegacyCredentialProvider(),
        MemoryCredentialProvider(),
        UnavailableCredentialProvider(),
        DictProvider(),
    ):
        assert isinstance(provider, CredentialProvider), provider
        assert isinstance(provider.kind, str) and provider.kind


def test_the_four_kind_names_are_the_ones_the_contract_freezes():
    assert (cred.KIND_WINDOWS, cred.KIND_FILE, cred.KIND_INJECTED, cred.KIND_UNAVAILABLE) == (
        "windows",
        "file",
        "injected",
        "unavailable",
    )
    assert MemoryCredentialProvider().kind == "injected"
    assert UnavailableCredentialProvider().kind == "unavailable"
    expected = "windows" if sys.platform.startswith("win") else "file"
    assert LegacyCredentialProvider().kind == expected


def test_a_store_with_no_provider_defaults_to_the_legacy_one():
    store = CredentialStore()
    assert isinstance(store.provider, LegacyCredentialProvider)
    assert store.provider.kind == ("windows" if sys.platform.startswith("win") else "file")


def test_memory_provider_round_trips_in_memory_only():
    provider = MemoryCredentialProvider()
    store = CredentialStore(provider)
    store.write_startgg_token(TOKEN)
    assert store.read_startgg_token() == TOKEN
    assert provider.read(wc.TARGET_STARTGG_TOKEN) == TOKEN
    store.write_youtube_client(CLIENT_ID, CLIENT_SECRET)
    assert provider.read(wc.TARGET_YOUTUBE_CLIENT_ID) == CLIENT_ID
    assert provider.read(wc.TARGET_YOUTUBE_CLIENT_SECRET) == CLIENT_SECRET
    store.delete_startgg_token()
    assert provider.read(wc.TARGET_STARTGG_TOKEN) is None
    assert store.read_startgg_token() is None
    store.delete_startgg_token()  # idempotent, and quiet
    assert list(Path.cwd().glob("credentials.json*")) == []


def test_a_memory_provider_can_be_seeded_at_construction():
    provider = MemoryCredentialProvider({wc.TARGET_YOUTUBE_REFRESH_TOKEN: REFRESH_TOKEN})
    store = CredentialStore(provider)
    assert store.status().youtube_authorized is True
    assert store.status().youtube_client is False


def test_unavailable_provider_reads_nothing_and_refuses_every_write():
    store = CredentialStore(UnavailableCredentialProvider())
    assert store.read_startgg_token() is None
    assert store.read_youtube_client() is None
    assert store.read_youtube_refresh_token() is None
    status = store.status()
    assert (status.provider_kind, status.startgg_token, status.youtube_authorized) == (
        "unavailable",
        False,
        False,
    )
    for action in (
        lambda: store.write_startgg_token(TOKEN),
        lambda: store.write_youtube_client(CLIENT_ID, CLIENT_SECRET),
        lambda: store.write_youtube_refresh_token(REFRESH_TOKEN),
    ):
        with pytest.raises(CredentialsUnavailable) as refused:
            action()
        assert isinstance(refused.value, CredentialStoreError)
        assert str(refused.value) == UNAVAILABLE_MESSAGE
        for value in ALL_VALUES:
            assert value not in str(refused.value)
    assert store.status().youtube_client is False, "a refusal wrote nothing"
    store.delete_startgg_token()  # nothing to forget, and it does not raise


def test_legacy_provider_delegates_to_the_three_windows_credentials_functions():
    calls = []

    def fake_read(target):
        calls.append(("read", target))
        return "from-legacy"

    def fake_write(target, secret):
        calls.append(("write", target, secret))

    def fake_delete(target):
        calls.append(("delete", target))

    original = (wc.read_credential, wc.write_credential, wc.delete_credential)
    wc.read_credential, wc.write_credential, wc.delete_credential = (
        fake_read,
        fake_write,
        fake_delete,
    )
    try:
        store = CredentialStore(LegacyCredentialProvider())
        assert store.read_startgg_token() == "from-legacy"
        store.write_youtube_refresh_token(REFRESH_TOKEN)
        store.delete_youtube_client()
    finally:
        wc.read_credential, wc.write_credential, wc.delete_credential = original
    assert calls == [
        ("read", wc.TARGET_STARTGG_TOKEN),
        ("write", wc.TARGET_YOUTUBE_REFRESH_TOKEN, REFRESH_TOKEN),
        ("delete", wc.TARGET_YOUTUBE_CLIENT_ID),
        ("delete", wc.TARGET_YOUTUBE_CLIENT_SECRET),
    ]
    assert (wc.read_credential, wc.write_credential, wc.delete_credential) == original


@pytest.mark.skipif(
    sys.platform.startswith("win"), reason="the JSON file store is the off-Windows branch"
)
def test_the_off_windows_store_is_the_legacy_file_shared_both_ways(isolated_credential_file):
    """The store and ``windows_credentials`` are the same file, read in both directions."""
    store = CredentialStore(LegacyCredentialProvider())
    assert store.provider.kind == "file"

    store.write_startgg_token(TOKEN)
    store.write_youtube_client(CLIENT_ID, CLIENT_SECRET)
    store.write_youtube_refresh_token(REFRESH_TOKEN)
    assert wc.read_startgg_token() == TOKEN
    assert wc.read_youtube_client_id() == CLIENT_ID
    assert wc.read_youtube_client_secret() == CLIENT_SECRET
    assert wc.read_youtube_refresh_token() == REFRESH_TOKEN

    wc.write_startgg_token("written-by-the-legacy-app")
    assert store.read_startgg_token() == "written-by-the-legacy-app"
    wc.delete_startgg_token()
    assert store.read_startgg_token() is None
    assert store.status().startgg_token is False

    document = json.loads(isolated_credential_file.read_text(encoding="utf-8"))
    assert sorted(document) == sorted(
        [
            wc.TARGET_YOUTUBE_CLIENT_ID,
            wc.TARGET_YOUTUBE_CLIENT_SECRET,
            wc.TARGET_YOUTUBE_REFRESH_TOKEN,
        ]
    )
    assert isolated_credential_file.stat().st_mode & 0o077 == 0, "mode 600 or refusal"
    assert isolated_credential_file.parent.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(
    sys.platform.startswith("win"), reason="the JSON file store is the off-Windows branch"
)
def test_the_legacy_file_keeps_mode_600_across_a_whole_flow(isolated_credential_file):
    store = CredentialStore(LegacyCredentialProvider())
    for round_number in range(3):
        store.write_startgg_token(f"{TOKEN}-{round_number}")
        assert stat.S_IMODE(os.stat(isolated_credential_file).st_mode) == 0o600
    store.delete_youtube_refresh_token()
    assert stat.S_IMODE(os.stat(isolated_credential_file).st_mode) == 0o600
    assert store.status().startgg_token is True
    assert store.status().youtube_authorized is False
    assert TOKEN in Path(isolated_credential_file).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- redaction


def assert_quiet(label, error):
    """Fixed text, no cause, and nothing in the formatted traceback that names a value."""
    text = str(error)
    formatted = "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )
    for value in ALL_VALUES:
        assert value not in text, (label, value, text)
        assert value not in formatted, (label, value, formatted[-400:])
    assert CREDENTIAL_PATH not in formatted, label
    assert error.__cause__ is None, (label, error.__cause__)
    assert error.__suppress_context__ is True, label
    assert text in MESSAGES, (label, text)


def test_a_provider_failure_is_refused_in_fixed_text_that_names_no_path_or_value():
    loud = "{} is readable by other users; retry token={}".format(CREDENTIAL_PATH, TOKEN)
    store = CredentialStore(ExplodingProvider(loud))
    for label, action in (
        ("read token", lambda: store.read_startgg_token()),
        ("read client", lambda: store.read_youtube_client()),
        ("read refresh", lambda: store.read_youtube_refresh_token()),
        ("status", lambda: store.status()),
        ("write token", lambda: store.write_startgg_token(TOKEN)),
        ("write client", lambda: store.write_youtube_client(CLIENT_ID, CLIENT_SECRET)),
        ("write refresh", lambda: store.write_youtube_refresh_token(REFRESH_TOKEN)),
        ("delete client", lambda: store.delete_youtube_client()),
        ("delete token", lambda: store.delete_startgg_token()),
    ):
        with pytest.raises(CredentialStoreError) as refused:
            action()
        assert str(refused.value) == STORE_MESSAGE, label
        assert_quiet(label, refused.value)


def test_an_unreadable_credential_file_refuses_without_naming_itself(isolated_credential_file):
    """The real legacy error for a loose file mode, which is a sentence about a path."""
    isolated_credential_file.parent.mkdir(parents=True, exist_ok=True)
    isolated_credential_file.write_text('{"a": 1}', encoding="utf-8")
    os.chmod(isolated_credential_file, 0o644)
    with pytest.raises(wc.CredentialError) as legacy:
        wc.read_credential(wc.TARGET_STARTGG_TOKEN)
    assert str(isolated_credential_file) in str(legacy.value), "the legacy text is a path"

    store = CredentialStore(LegacyCredentialProvider())
    with pytest.raises(CredentialStoreError) as refused:
        store.status()
    assert str(isolated_credential_file) not in str(refused.value)
    assert_quiet("loose file", refused.value)
    with pytest.raises(CredentialStoreError) as refused:
        store.write_startgg_token(TOKEN)
    assert_quiet("loose file write", refused.value)


def test_a_provider_that_refuses_the_second_half_of_a_client_leaves_no_client():
    """A half-stored client must read as no client: the pair is one operation."""
    provider = RefusingSecondWriteProvider()
    store = CredentialStore(provider)
    with pytest.raises(CredentialStoreError) as refused:
        store.write_youtube_client(CLIENT_ID, CLIENT_SECRET)
    assert_quiet("half client", refused.value)
    assert store.read_youtube_client() is None
    assert store.status().youtube_client is False
    assert provider.attempts == [wc.TARGET_YOUTUBE_CLIENT_ID, wc.TARGET_YOUTUBE_CLIENT_SECRET]


def test_a_store_that_cannot_be_read_is_not_answered_as_an_empty_slot():
    """Refusing and reporting "nothing configured" are different answers, on purpose."""
    store = CredentialStore(ExplodingProvider("boom"))
    with pytest.raises(CredentialStoreError):
        store.status()
    with pytest.raises(CredentialStoreError):
        store.read_startgg_token()
    with pytest.raises(CredentialStoreError):
        store.read_youtube_refresh_token()
    with pytest.raises(CredentialStoreError):
        store.read_youtube_client()


# ----------------------------------------------------------------------- injection


def test_headless_injection_through_server_settings(tmp_path):
    from tekken_vod_helper.server.app import ServerSettings, create_app

    provider = MemoryCredentialProvider(
        {wc.TARGET_STARTGG_TOKEN: TOKEN, wc.TARGET_YOUTUBE_REFRESH_TOKEN: REFRESH_TOKEN}
    )
    app = create_app(
        ServerSettings(data_dir=make_data_dir(tmp_path), credential_provider=provider)
    )
    assert app.state.credentials.provider is provider
    assert app.state.credentials.status().startgg_token is True
    assert app.state.credentials.status().youtube_authorized is True
    assert app.state.youtube_auth.store is app.state.credentials
    assert list((tmp_path / "data").glob("credential*")) == []


def test_the_injected_provider_is_the_one_the_authorizer_writes_through(tmp_path):
    from tekken_vod_helper.server.app import ServerSettings, create_app
    from tekken_vod_helper.services.youtube_auth import YouTubeAuthorizer

    provider = MemoryCredentialProvider()
    app = create_app(
        ServerSettings(data_dir=make_data_dir(tmp_path), credential_provider=provider)
    )
    assert isinstance(app.state.youtube_auth, YouTubeAuthorizer)
    app.state.credentials.write_youtube_refresh_token(REFRESH_TOKEN)
    assert provider.read(wc.TARGET_YOUTUBE_REFRESH_TOKEN) == REFRESH_TOKEN
    assert app.state.youtube_auth.store.read_youtube_refresh_token() == REFRESH_TOKEN


def test_settings_default_to_no_provider_and_the_legacy_one_fills_it(tmp_path):
    from tekken_vod_helper.server.app import ServerSettings, create_app

    settings = ServerSettings(data_dir=make_data_dir(tmp_path))
    assert settings.credential_provider is None
    app = create_app(settings)
    assert isinstance(app.state.credentials.provider, LegacyCredentialProvider)
    assert isinstance(app.state.youtube_auth.store, CredentialStore)


def test_two_applications_do_not_share_an_injected_provider(tmp_path):
    from tekken_vod_helper.server.app import ServerSettings, create_app

    first = MemoryCredentialProvider()
    second = MemoryCredentialProvider()
    one = create_app(
        ServerSettings(data_dir=make_data_dir(tmp_path, "one"), credential_provider=first)
    )
    two = create_app(
        ServerSettings(data_dir=make_data_dir(tmp_path, "two"), credential_provider=second)
    )
    one.state.credentials.write_startgg_token(TOKEN)
    assert one.state.credentials.read_startgg_token() == TOKEN
    assert two.state.credentials.read_startgg_token() is None
    assert second.read(wc.TARGET_STARTGG_TOKEN) is None
