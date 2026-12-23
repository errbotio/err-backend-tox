import importlib.metadata
import io
import pickle
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from errbot.backend_plugin_manager import BackendPluginManager
from errbot.backends.base import (
    AWAY,
    DND,
    OFFLINE,
    ONLINE,
    STREAM_ERROR,
    STREAM_REJECTED,
    STREAM_SUCCESSFULLY_TRANSFERED,
    Message,
    Person,
    Room,
    RoomOccupant,
    Stream,
)
from errbot.bootstrap import CORE_BACKENDS
from errbot.core import ErrBot
from errbot.storage.shelf import ShelfStoragePlugin
from errbot.utils import entry_point_plugins, find_roots

from err_backend_tox import err_tox
from err_backend_tox.err_tox import (
    NOT_ADMIN,
    TOX_MAX_MESS_LENGTH,
    OperationFailedError,
    Tox,
    ToxBackend,
    ToxConnection,
    ToxIdentifier,
    TOXMUCRoom,
    ToxRoomOccupant,
)

ADMIN_PK = "A" * 64
ADMIN_ADDRESS = ADMIN_PK + "0" * 12
USER_PK = "B" * 64
USER_ADDRESS = USER_PK + "1" * 12
BOT_ADDRESS = "C" * 76
BOOTSTRAP_SERVER = ["54.199.139.199", 33445, "7F9C31FE850E97CEFD4C4591DF93FC757C7C12549DDD55F8EEAECC34FE76C029"]


class FakeTox:
    """In-memory mock implementation of pytox.Tox for unit testing."""

    def __init__(self):
        self.address = BOT_ADDRESS
        self.name = ""
        self.loaded_state_file = None
        self.saved_state_file = None
        self.bootstrapped = []
        self.connected = False
        self.do_calls = 0
        self.user_status = None
        self.status_message = None

        self.friends = {
            0: {"client_id": ADMIN_PK, "name": "admin"},
            1: {"client_id": USER_PK, "name": "alice"},
        }
        self.next_friend_id = 2
        self.added_norequest = []
        self.sent_messages = []
        self.group_messages = []
        self.groups = {}
        self.next_group_id = 0
        self.invites = []
        self.file_controls = []
        self.file_data_sent = []
        self.file_senders = []
        self.chunk_size = 4

    def load_from_file(self, path):
        self.loaded_state_file = path

    def save_to_file(self, path):
        self.saved_state_file = path

    def set_name(self, name):
        self.name = name

    def get_address(self):
        return self.address

    def bootstrap_from_address(self, host, port, key):
        self.bootstrapped.append((host, port, key))

    def isconnected(self):
        return self.connected

    def do(self):
        self.do_calls += 1

    def get_client_id(self, friend_number):
        if friend_number not in self.friends:
            raise OperationFailedError("Unknown friend")
        return self.friends[friend_number]["client_id"]

    def get_name(self, friend_number):
        if friend_number not in self.friends:
            raise OperationFailedError("Unknown friend")
        return self.friends[friend_number]["name"]

    def get_friend_id(self, userid):
        for fid, info in self.friends.items():
            if userid.startswith(info["client_id"]):
                return fid
        raise OperationFailedError("Friend not found")

    def add_friend(self, userid, message):
        fid = self.next_friend_id
        self.next_friend_id += 1
        self.friends[fid] = {"client_id": userid[:64], "name": f"friend-{fid}", "invite_msg": message}
        return fid

    def add_friend_norequest(self, friend_pk):
        self.added_norequest.append(friend_pk)

    def send_message(self, friend_number, text):
        self.sent_messages.append((friend_number, text))

    def group_message_send(self, group_number, text):
        self.group_messages.append((group_number, text))

    def join_groupchat(self, friend_number, data):
        gid = self.next_group_id
        self.next_group_id += 1
        self.groups[gid] = {"title": f"Group {gid}", "peers": {0: "admin", 1: "errbot"}}
        return gid

    def add_groupchat(self):
        gid = self.next_group_id
        self.next_group_id += 1
        self.groups[gid] = {"title": "", "peers": {0: "errbot"}}
        return gid

    def del_groupchat(self, group_number):
        self.groups.pop(group_number, None)

    def group_get_title(self, group_number):
        return self.groups[group_number]["title"]

    def group_set_title(self, group_number, title):
        self.groups[group_number]["title"] = title

    def group_get_names(self, group_number):
        return list(self.groups[group_number]["peers"].values())

    def group_peername(self, group_number, peer_number):
        return self.groups[group_number]["peers"][peer_number]

    def invite_friend(self, friend_id, group_number):
        self.invites.append((friend_id, group_number))

    def set_user_status(self, status):
        self.user_status = status

    def set_status_message(self, message):
        self.status_message = message

    def file_send_control(self, friend_number, send_receive, file_number, control_type):
        self.file_controls.append((friend_number, send_receive, file_number, control_type))

    def file_data_size(self, friend_number):
        return self.chunk_size

    def file_send_data(self, friend_number, file_number, data):
        self.file_data_sent.append((friend_number, file_number, data))

    def new_file_sender(self, friend_number, size, name):
        file_number = len(self.file_senders)
        self.file_senders.append((friend_number, size, name))
        return file_number


class MockToxConnection(ToxConnection, FakeTox):
    """Combines real ToxConnection logic with FakeTox native stubs."""


def make_config(tmp_path: Path, **overrides):
    defaults = {
        "BOT_DATA_DIR": str(tmp_path),
        "BOT_LOG_FILE": str(tmp_path / "errbot.log"),
        "BOT_EXTRA_PLUGIN_DIR": None,
        "BOT_IDENTITY": {"username": "errbot"},
        "BOT_ADMINS": [ADMIN_ADDRESS],
        "BOT_PREFIX": "!",
        "BOT_ALT_PREFIXES": (),
        "BOT_ALT_PREFIX_SEPARATORS": (),
        "BOT_ALT_PREFIX_CASEINSENSITIVE": False,
        "BOT_ASYNC": False,
        "BOT_ASYNC_POOLSIZE": 1,
        "BOT_PREFIX_OPTIONAL_ON_CHAT": False,
        "CHATROOM_PRESENCE": (),
        "CHATROOM_FN": "errbot",
        "CHATROOM_RELAY": {},
        "DIVERT_TO_PRIVATE": (),
        "DIVERT_TO_THREAD": (),
        "GROUPCHAT_NICK_PREFIXED": False,
        "HIDE_RESTRICTED_COMMANDS": False,
        "HIDE_RESTRICTED_ACCESS": False,
        "IGNORE_USER_CASE": False,
        "MESSAGE_SIZE_LIMIT": TOX_MAX_MESS_LENGTH,
        "REVERSE_CHATROOM_RELAY": {},
        "SUPPRESS_CMD_NOT_FOUND": False,
        "TOX_BOOTSTRAP_SERVER": BOOTSTRAP_SERVER,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture
def tox_backend(tmp_path):
    config = make_config(tmp_path)
    with (
        patch.object(err_tox, "pytox", object()),
        patch.object(err_tox, "ToxConnection", MockToxConnection),
        patch.object(ErrBot, "__init__", lambda self, cfg: setattr(self, "bot_config", cfg)),
    ):
        backend = ToxBackend(config)
        backend.plugin_manager = MagicMock()
        backend.plugin_manager.get_all_active_plugins.return_value = []
        backend.callback_message = MagicMock()
        backend.callback_presence = MagicMock()
        backend.callback_stream = MagicMock()
        backend.connect_callback = MagicMock()
        backend.disconnect_callback = MagicMock()
        backend.shutdown = MagicMock()
        yield backend


class TestPackaging:
    def test_entry_point_registered(self):
        eps = importlib.metadata.entry_points(group="errbot.backend_plugins")
        names = [ep.name for ep in eps]
        assert "Tox" in names

        ep = next(ep for ep in eps if ep.name == "Tox")
        plugin_cls = ep.load()
        assert plugin_cls is ToxBackend

    def test_entry_point_discovers_plug_file(self):
        paths = entry_point_plugins("errbot.backend_plugins")
        plug_files = [Path(p) / "tox.plug" for p in paths if (Path(p) / "tox.plug").exists()]
        assert plug_files, "Expected tox.plug to be discoverable via errbot.backend_plugins entry point"

    def test_repo_root_discovers_plug_file(self):
        repo_root = Path(__file__).resolve().parent.parent
        roots = find_roots(str(repo_root))
        expected = str(repo_root / "src" / "err_backend_tox")
        assert expected in roots

    def test_backend_plugin_manager_discovers_tox_without_extra_dirs(self, tmp_path):
        config = make_config(tmp_path)
        bpm = BackendPluginManager(config, "errbot.backends", "Tox", ErrBot, CORE_BACKENDS)
        assert bpm.plugin_info is not None
        assert bpm.plugin_info.name == "Tox"
        assert bpm.plugin_info.module == "err_tox"

        plugin_classes = bpm.plugin_info.load_plugin_classes("errbot.backends", ErrBot)
        assert len(plugin_classes) == 1
        cls_name, cls = plugin_classes[0]
        assert cls_name == "ToxBackend"
        assert issubclass(cls, ErrBot)


class TestIdentifiers:
    def test_tox_identifier_properties_and_equality(self):
        idd1 = ToxIdentifier(client_id=USER_PK, username="alice")
        idd2 = ToxIdentifier(client_id=USER_PK, username="alice2")
        idd3 = ToxIdentifier(client_id=ADMIN_PK, username="admin")

        assert isinstance(idd1, Person)
        assert idd1.userid == USER_PK
        assert idd1.person == USER_PK
        assert idd1.nick == "alice"
        assert idd1.fullname == "alice"
        assert idd1.client == ""
        assert idd1.aclattr == USER_PK
        assert str(idd1) == USER_PK
        assert idd1 == idd2
        assert hash(idd1) == hash(idd2)
        assert idd1 != idd3
        assert idd1 != "not-a-person"

    def test_tox_room_occupant_properties_and_equality(self, tox_backend):
        room = TOXMUCRoom(tox_backend.conn, group_number=0, bot=tox_backend)
        occ1 = ToxRoomOccupant(room=room, friend_group_number=1, username="alice")
        occ2 = ToxRoomOccupant(room=room, friend_group_number=1, username="alice")
        occ3 = ToxRoomOccupant(room=room, friend_group_number=2, username="bob")

        assert isinstance(occ1, RoomOccupant)
        assert isinstance(occ1, Person)
        assert occ1.room is room
        assert occ1.nick == "alice"
        assert occ1.person == "alice"
        assert occ1 == occ2
        assert hash(occ1) == hash(occ2)
        assert occ1 != occ3
        assert occ1 != "not-an-occupant"

        fallback_occ = ToxRoomOccupant(room=room, friend_group_number=3)
        assert fallback_occ.nick == "3"

    def test_identifier_equality_symmetry(self, tox_backend):
        room = TOXMUCRoom(tox_backend.conn, group_number=0, bot=tox_backend)
        person = ToxIdentifier(client_id="alice", username="alice")
        occ = ToxRoomOccupant(room=room, username="alice")

        assert person != occ
        assert occ != person
        assert person != room
        assert room != person
        assert occ != room
        assert room != occ

    def test_identifier_round_trips(self, tox_backend):
        # ToxIdentifier round-trips
        for person in (
            tox_backend.bot_identifier,
            ToxIdentifier(client_id=USER_PK, username="alice"),
            ToxIdentifier(client_id=USER_ADDRESS),
            ToxIdentifier(username="alice"),
        ):
            built = tox_backend.build_identifier(str(person))
            assert isinstance(built, ToxIdentifier)
            assert isinstance(built, Person)
            assert built == person
            assert hash(built) == hash(person)

        # Joined TOXMUCRoom round-trips (empty topic, plain topic, topic with '/' and ':')
        room = tox_backend.query_room(None)
        room.create()
        for topic in ("", "Tox Testing", "Dev/Ops: Main"):
            room.topic = topic
            queried = tox_backend.query_room(str(room))
            assert queried == room
            assert isinstance(queried, Room)

            built_room = tox_backend.build_identifier(str(room))
            assert isinstance(built_room, TOXMUCRoom)
            assert isinstance(built_room, Room)
            assert built_room == room

        # Unjoined TOXMUCRoom round-trip
        unjoined = tox_backend.query_room(None)
        assert tox_backend.query_room(str(unjoined)) == unjoined
        built_unjoined = tox_backend.build_identifier(str(unjoined))
        assert isinstance(built_unjoined, TOXMUCRoom)
        assert isinstance(built_unjoined, Room)
        assert built_unjoined == unjoined

        # ToxRoomOccupant round-trips
        for occ in (
            ToxRoomOccupant(room=room, friend_group_number=0, username="admin"),
            ToxRoomOccupant(room=room, friend_group_number=3),
            ToxRoomOccupant(room=room, username="alice/work"),
            ToxRoomOccupant(room=room, username="alice", client_id=USER_PK),
            ToxRoomOccupant(room=unjoined, username="guest"),
        ):
            built_occ = tox_backend.build_identifier(str(occ))
            assert isinstance(built_occ, ToxRoomOccupant)
            assert isinstance(built_occ, RoomOccupant)
            assert isinstance(built_occ, Person)
            assert built_occ == occ
            assert built_occ.room == occ.room
            assert hash(built_occ) == hash(occ)

    @pytest.mark.parametrize("protocol", [2, pickle.HIGHEST_PROTOCOL])
    def test_identifier_pickle_round_trips(self, tox_backend, protocol):
        room = tox_backend.query_room(None)
        room.create()
        room.topic = "Pickle Room"
        unjoined = tox_backend.query_room(None)
        occ = ToxRoomOccupant(room=room, friend_group_number=1, username="alice")
        person = ToxIdentifier(client_id=USER_PK, username="alice")

        # Person
        restored_person = pickle.loads(pickle.dumps(person, protocol=protocol))
        assert restored_person == person
        assert hash(restored_person) == hash(person)
        assert str(restored_person) == str(person)

        # Joined room
        restored_room = pickle.loads(pickle.dumps(room, protocol=protocol))
        assert restored_room == room
        assert hash(restored_room) == hash(room)
        assert restored_room.conn is None
        assert restored_room._bot is None
        assert restored_room.topic == "Pickle Room"
        assert restored_room.occupants == []
        assert str(restored_room) == str(room)
        assert tox_backend.query_room(str(restored_room)) == room
        assert tox_backend.build_identifier(str(restored_room)) == room

        # Unjoined room
        restored_unjoined = pickle.loads(pickle.dumps(unjoined, protocol=protocol))
        assert restored_unjoined == unjoined
        assert restored_unjoined.conn is None
        assert restored_unjoined._bot is None
        assert str(restored_unjoined) == "Unjoined Room"

        # Room occupant
        restored_occ = pickle.loads(pickle.dumps(occ, protocol=protocol))
        assert restored_occ == occ
        assert hash(restored_occ) == hash(occ)
        assert restored_occ.room == room
        assert restored_occ.room.conn is None
        assert restored_occ.room._bot is None
        assert str(restored_occ) == str(occ)
        assert tox_backend.build_identifier(str(restored_occ)) == occ

    def test_shelf_storage_plugin_round_trips(self, tox_backend, tmp_path):
        room = tox_backend.query_room(None)
        room.create()
        room.topic = "Shelf Room"
        occ = ToxRoomOccupant(room=room, friend_group_number=0, username="admin")
        person = ToxIdentifier(client_id=USER_PK, username="alice")

        storage_plugin = ShelfStoragePlugin(tox_backend.bot_config)
        shelf = storage_plugin.open("identifier_test")
        try:
            shelf.set("person", person)
            shelf.set("bot", tox_backend.bot_identifier)
            shelf.set("room", room)
            shelf.set("occupant", occ)
        finally:
            shelf.close()

        reopened = storage_plugin.open("identifier_test")
        try:
            assert reopened.get("person") == person
            assert reopened.get("bot") == tox_backend.bot_identifier
            assert reopened.get("room") == room
            assert reopened.get("occupant") == occ
            assert reopened.get("room").conn is None
            assert reopened.get("room")._bot is None
            assert reopened.get("occupant").room.conn is None
        finally:
            reopened.close()


class TestToxBackendInit:
    def test_missing_pytox_raises_runtime_error(self, tmp_path):
        config = make_config(tmp_path)
        with patch.object(err_tox, "pytox", None):
            with pytest.raises(RuntimeError, match="pytox"):
                ToxBackend(config)

    def test_missing_bootstrap_server_raises_value_error(self, tmp_path):
        config = make_config(tmp_path)
        delattr(config, "TOX_BOOTSTRAP_SERVER")
        with patch.object(err_tox, "pytox", object()):
            with pytest.raises(ValueError, match="TOX_BOOTSTRAP_SERVER"):
                ToxBackend(config)

    def test_loads_existing_state_file(self, tmp_path):
        state_file = tmp_path / "tox.state"
        state_file.write_bytes(b"saved-state")
        config = make_config(tmp_path)
        with (
            patch.object(err_tox, "pytox", object()),
            patch.object(err_tox, "ToxConnection", MockToxConnection),
            patch.object(ErrBot, "__init__", lambda self, cfg: setattr(self, "bot_config", cfg)),
        ):
            backend = ToxBackend(config)

        assert backend.conn.loaded_state_file == str(state_file)
        assert backend.conn.name == "errbot"
        assert backend.bot_identifier.userid == BOT_ADDRESS
        assert backend.bot_identifier.nick == "errbot"
        assert backend.mode == "tox"


class TestToxConnection:
    def test_idd_to_friend_existing_autoinvite_and_invalid(self, tox_backend):
        conn = tox_backend.conn
        assert conn.idd_to_friend(ToxIdentifier(client_id=USER_ADDRESS)) == 1

        new_addr = "D" * 76
        new_id = conn.idd_to_friend(ToxIdentifier(client_id=new_addr), autoinvite=True)
        assert new_id == 2
        assert conn.friends[new_id]["invite_msg"] == "I am just a bot."

        another_addr = "E" * 76
        assert conn.idd_to_friend(ToxIdentifier(client_id=another_addr), autoinvite=False) is None

        with pytest.raises(ValueError, match="not a valid Tox Identifier"):
            conn.idd_to_friend(ToxIdentifier(client_id="too-short"))

    def test_friend_request_accepted(self, tox_backend):
        tox_backend.conn.on_friend_request(USER_PK, "Hello bot!")
        assert tox_backend.conn.added_norequest == [USER_PK]

    def test_on_friend_message_dispatches_direct_message(self, tox_backend):
        tox_backend.conn.on_friend_message(1, "hello")
        tox_backend.callback_message.assert_called_once()
        msg = tox_backend.callback_message.call_args[0][0]
        assert msg.body == "hello"
        assert msg.frm.userid == USER_PK
        assert msg.frm.nick == "alice"
        assert msg.to == tox_backend.bot_identifier
        assert msg.is_direct is True
        assert msg.is_group is False

    def test_on_group_invite_handles_audio_non_admin_and_admin(self, tox_backend):
        conn = tox_backend.conn

        # Audio groupchat rejected
        conn.on_group_invite(0, 1, b"\x01\x02")
        assert conn.sent_messages[-1] == (0, "Err tox backend doesn't support audio groupchat yet.")
        assert len(conn.rooms) == 0

        # Non-admin rejected
        conn.on_group_invite(1, 0, b"\x01\x02")
        assert conn.sent_messages[-1] == (1, NOT_ADMIN)
        assert len(conn.rooms) == 0

        # Admin accepted
        conn.on_group_invite(0, 0, b"\xaa\xbb")
        assert len(conn.rooms) == 1
        room = next(iter(conn.rooms))
        assert room.node == "0"
        assert tox_backend.rooms() == [room]

    def test_on_group_message_and_namelist_change(self, tox_backend):
        conn = tox_backend.conn
        conn.on_group_invite(0, 0, b"\x01")
        room = tox_backend.query_room("0")
        assert room is not None

        conn.on_group_message(0, 0, "hi group")
        tox_backend.callback_message.assert_called_once()
        msg = tox_backend.callback_message.call_args[0][0]
        assert msg.body == "hi group"
        assert msg.is_group is True
        assert msg.to == room
        assert isinstance(msg.frm, ToxRoomOccupant)
        assert msg.frm.nick == "admin"
        assert msg.frm.room == room

        conn.on_group_namelist_change(0, 0, Tox.CHAT_CHANGE_PEER_ADD)
        pres = tox_backend.callback_presence.call_args[0][0]
        assert pres.status == ONLINE
        assert isinstance(pres.identifier, ToxRoomOccupant)
        assert pres.identifier.nick == "admin"

        conn.on_group_namelist_change(0, 0, Tox.CHAT_CHANGE_PEER_DEL)
        pres = tox_backend.callback_presence.call_args[0][0]
        assert pres.status == AWAY

        # Peer rename produces no presence callback
        call_count = tox_backend.callback_presence.call_count
        conn.on_group_namelist_change(0, 0, Tox.CHAT_CHANGE_PEER_NAME)
        assert tox_backend.callback_presence.call_count == call_count

    def test_on_group_message_tracks_unregistered_room(self, tox_backend):
        conn = tox_backend.conn
        conn.groups[5] = {"title": "Implicit Group", "peers": {0: "bob"}}
        assert tox_backend.query_room("5") is None

        conn.on_group_message(5, 0, "hello")
        msg = tox_backend.callback_message.call_args[0][0]
        assert tox_backend.query_room(str(msg.to)) == msg.to
        assert tox_backend.build_identifier(str(msg.to)) == msg.to
        assert tox_backend.build_identifier(str(msg.frm)) == msg.frm

    def test_user_status_message_and_connection_presence(self, tox_backend):
        conn = tox_backend.conn

        conn.on_user_status(1, Tox.USER_STATUS_BUSY)
        assert tox_backend.callback_presence.call_args[0][0].status == DND

        conn.on_status_message(1, "grabbing coffee")
        assert tox_backend.callback_presence.call_args[0][0].message == "grabbing coffee"

        conn.on_connection_status(1, True)
        assert tox_backend.callback_presence.call_args[0][0].status == ONLINE

        conn.on_connection_status(1, False)
        assert tox_backend.callback_presence.call_args[0][0].status == OFFLINE

    def test_incoming_file_transfer_success_and_kill(self, tox_backend):
        conn = tox_backend.conn
        conn.on_file_send_request(1, 0, 11, "greeting.txt")

        tox_backend.callback_stream.assert_called_once()
        stream = tox_backend.callback_stream.call_args[0][0]
        assert stream.name == "greeting.txt"
        assert stream.size == 11
        assert conn.file_controls[-1] == (1, 1, 0, Tox.FILECONTROL_ACCEPT)

        conn.on_file_data(1, 0, b"hello ")
        conn.on_file_data(1, 0, b"world")
        conn.on_file_control(1, 0, 0, Tox.FILECONTROL_FINISHED, b"")
        assert stream.read() == b"hello world"
        stream.close()

        # Killed incoming transfer
        conn.on_file_send_request(1, 1, 10, "aborted.bin")
        aborted_stream = tox_backend.callback_stream.call_args[0][0]
        conn.on_file_control(1, 0, 1, Tox.FILECONTROL_KILL, b"")
        assert aborted_stream.status == STREAM_ERROR
        aborted_stream.close()

    def test_outgoing_file_transfer_send_reject_and_finish(self, tox_backend):
        conn = tox_backend.conn
        recipient = ToxIdentifier(client_id=USER_ADDRESS)

        # Successful transfer
        stream = tox_backend.send_stream_request(recipient, io.BytesIO(b"abcdefgh"), name="data.bin", size=8)
        assert isinstance(stream, Stream)
        assert stream.name == "data.bin"
        assert conn.file_senders[-1] == (1, 8, "data.bin")
        conn.send_stream(1, 0)
        assert conn.file_data_sent == [(1, 0, b"abcd"), (1, 0, b"efgh")]
        assert conn.file_controls[-1] == (1, 0, 0, Tox.FILECONTROL_FINISHED)

        # Remote confirms reception
        stream2 = Stream(recipient, io.BytesIO(b"ok"), "ok.bin", 2)
        stream2.accept()
        conn.outgoing_streams[(1, 1)] = stream2
        conn.on_file_control(1, 1, 1, Tox.FILECONTROL_FINISHED, b"")
        assert stream2.status == STREAM_SUCCESSFULLY_TRANSFERED

        # Remote rejects transfer
        stream3 = Stream(recipient, io.BytesIO(b"no"), "no.bin", 2)
        conn.outgoing_streams[(1, 2)] = stream3
        conn.on_file_control(1, 1, 2, Tox.FILECONTROL_KILL, b"")
        assert stream3.status == STREAM_REJECTED


class TestTOXMUCRoom:
    def test_room_lifecycle_topic_occupants_and_invite(self, tox_backend):
        room = tox_backend.query_room(None)
        assert isinstance(room, Room)
        assert room.exists is False
        assert room.joined is False
        assert room.topic == "[Not Joined]"
        assert room.occupants == []
        assert str(room) == "Unjoined Room"

        with pytest.raises(ValueError, match="not joined"):
            room.invite(1)

        room.create()
        assert room.exists is True
        assert room.joined is True
        assert room.node == "0"
        assert room.group_number == 0
        assert tox_backend.query_room("0") == room
        assert tox_backend.query_room("#0") == room

        with pytest.raises(ValueError, match="already created"):
            room.create()

        room.topic = "Tox Testing"
        assert room.topic == "Tox Testing"
        assert str(room) == "ChatRoom #0: Tox Testing"

        occupants = room.occupants
        assert len(occupants) == 1
        assert occupants[0].nick == "errbot"

        room.invite(1, ToxIdentifier(client_id=ADMIN_ADDRESS))
        assert tox_backend.conn.invites == [(1, 0), (0, 0)]

        room.leave(reason="bye")
        assert tox_backend.conn.group_messages == [(0, "/me is leaving: bye")]
        assert room.joined is False
        assert tox_backend.query_room("0") is None


class TestToxBackendOperations:
    def test_is_admin(self, tox_backend):
        assert tox_backend.is_admin(0) is True
        assert tox_backend.is_admin(1) is False

    def test_send_message_direct_and_group_with_chunking(self, tox_backend):
        long_body = "x" * (TOX_MAX_MESS_LENGTH + 10)
        direct_msg = Message(long_body, frm=tox_backend.bot_identifier, to=ToxIdentifier(client_id=USER_ADDRESS))

        with patch.object(err_tox, "sleep") as mock_sleep:
            tox_backend.send_message(direct_msg)

        assert len(tox_backend.conn.sent_messages) == 2
        assert tox_backend.conn.sent_messages[0] == (1, "x" * TOX_MAX_MESS_LENGTH)
        assert tox_backend.conn.sent_messages[1] == (1, "x" * 10)
        assert mock_sleep.call_count == 2

        room = tox_backend.query_room(None)
        room.create()
        group_msg = Message("hello room", frm=tox_backend.bot_identifier, to=room)

        with patch.object(err_tox, "sleep"):
            tox_backend.send_message(group_msg)

        assert tox_backend.conn.group_messages == [(0, "hello room")]

    def test_change_presence(self, tox_backend):
        tox_backend.change_presence(status=AWAY, message="be right back")
        assert tox_backend.conn.user_status == Tox.USER_STATUS_AWAY
        assert tox_backend.conn.status_message == "be right back"

    def test_build_identifier_and_build_reply_and_is_from_self(self, tox_backend):
        person_id = tox_backend.build_identifier(USER_ADDRESS)
        assert isinstance(person_id, ToxIdentifier)
        assert person_id.userid == USER_ADDRESS

        room = tox_backend.query_room(None)
        room.create()
        assert tox_backend.build_identifier("#0") == room

        occ = tox_backend.build_identifier("#0/alice")
        assert isinstance(occ, ToxRoomOccupant)
        assert occ.room == room
        assert occ.nick == "alice"

        direct_in = Message("hi", frm=person_id, to=tox_backend.bot_identifier)
        direct_reply = tox_backend.build_reply(direct_in, text="hello back")
        assert direct_reply.frm == tox_backend.bot_identifier
        assert direct_reply.to == person_id
        assert direct_reply.body == "hello back"

        # Tox does not support private replies in groupchats
        group_in = Message("hi", frm=occ, to=room)
        group_reply = tox_backend.build_reply(group_in, text="hello group", private=True)
        assert group_reply.to == room

        tox_backend.prefix_groupchat_reply(group_reply, occ)
        assert group_reply.body == "@alice hello group"

        assert tox_backend.is_from_self(Message("self", frm=tox_backend.bot_identifier, to=person_id)) is True
        assert tox_backend.is_from_self(direct_in) is False
        bot_occ = ToxRoomOccupant(room=room, username="errbot")
        assert tox_backend.is_from_self(Message("self", frm=bot_occ, to=room)) is True
        assert tox_backend.is_from_self(group_in) is False

    def test_serve_forever_connect_reconnect_and_shutdown(self, tox_backend):
        conn = tox_backend.conn
        states = iter([False, True, False, True])

        def fake_isconnected():
            try:
                return next(states)
            except StopIteration:
                raise KeyboardInterrupt

        conn.isconnected = fake_isconnected

        with patch.object(err_tox, "sleep"):
            tox_backend.serve_forever()

        assert tox_backend.connect_callback.call_count == 2
        assert len(conn.bootstrapped) == 2
        assert conn.saved_state_file == conn.state_file
        tox_backend.disconnect_callback.assert_called_once()
        tox_backend.shutdown.assert_called_once()
