import io
import logging
import os
import re
from os.path import exists, join
from threading import Thread
from time import sleep
from typing import Any, BinaryIO

from errbot.backends.base import (
    AWAY,
    DND,
    OFFLINE,
    ONLINE,
    STREAM_TRANSFER_IN_PROGRESS,
    Identifier,
    Message,
    Person,
    Presence,
    Room,
    RoomOccupant,
    Stream,
)
from errbot.core import ErrBot

log = logging.getLogger(__name__)

try:
    import pytox
    from pytox import OperationFailedError, Tox
except ImportError:
    pytox = None

    class OperationFailedError(Exception):
        """Fallback exception used when pytox is not installed."""

    class _MissingTox:
        """Fallback base class providing PyTox constants when pytox is unavailable."""

        USER_STATUS_NONE = 0
        USER_STATUS_AWAY = 1
        USER_STATUS_BUSY = 2

        CHAT_CHANGE_PEER_ADD = 0
        CHAT_CHANGE_PEER_DEL = 1
        CHAT_CHANGE_PEER_NAME = 2

        FILECONTROL_ACCEPT = 0
        FILECONTROL_PAUSE = 1
        FILECONTROL_KILL = 2
        FILECONTROL_FINISHED = 3
        FILECONTROL_RESUME_BROKEN = 4

    Tox = _MissingTox


TOX_MAX_MESS_LENGTH = 1368

_CHATROOM_RE = re.compile(r"^ChatRoom #(\d+)(?::.*)?$", re.DOTALL)

NOT_ADMIN = "You are not recognized as an administrator of this bot"

TOX_TO_ERR_STATUS = {
    Tox.USER_STATUS_NONE: ONLINE,
    Tox.USER_STATUS_AWAY: AWAY,
    Tox.USER_STATUS_BUSY: DND,
}

ERR_TO_TOX_STATUS = {
    ONLINE: Tox.USER_STATUS_NONE,
    AWAY: Tox.USER_STATUS_AWAY,
    DND: Tox.USER_STATUS_BUSY,
}

TOX_GROUP_TO_ERR_STATUS = {
    Tox.CHAT_CHANGE_PEER_ADD: ONLINE,
    Tox.CHAT_CHANGE_PEER_DEL: AWAY,
    Tox.CHAT_CHANGE_PEER_NAME: None,
}


def _require_pytox() -> None:
    if pytox is None:
        raise RuntimeError(
            "The 'pytox' package (and native libtoxcore library) is required to run the Tox backend. "
            "Install libtoxcore and PyTox before starting Errbot with the Tox backend."
        )


class ToxIdentifier(Person):
    def __init__(
        self,
        client_id: str | None = None,
        group_number: str | None = None,
        friend_group_number: str | None = None,
        username: str | None = None,
    ):
        self._client_id = client_id
        self._group_number = group_number
        self._friend_group_number = friend_group_number
        self._username = username

    @property
    def userid(self) -> str | None:
        return self._client_id

    @property
    def person(self) -> str:
        return self._client_id or self._username or ""

    @property
    def client(self) -> str:
        return ""

    @property
    def nick(self) -> str:
        return self._username or self._client_id or ""

    @property
    def fullname(self) -> str | None:
        return self._username

    @property
    def aclattr(self) -> str:
        return self._client_id or self._username or ""

    def __str__(self) -> str:
        return self._client_id or self._username or ""

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Person) or isinstance(other, RoomOccupant):
            return False
        return self.person == other.person

    def __hash__(self) -> int:
        return hash(self.person)


class ToxRoomOccupant(ToxIdentifier, RoomOccupant):
    def __init__(
        self,
        room: "TOXMUCRoom",
        friend_group_number: int | str | None = None,
        username: str | None = None,
        client_id: str | None = None,
    ):
        super().__init__(
            client_id=client_id,
            group_number=room.node,
            friend_group_number=str(friend_group_number) if friend_group_number is not None else None,
            username=username,
        )
        self._room = room

    @property
    def room(self) -> "TOXMUCRoom":
        return self._room

    @property
    def nick(self) -> str:
        if self._username:
            return self._username
        if self._friend_group_number is not None:
            return self._friend_group_number
        return self._client_id or ""

    @property
    def person(self) -> str:
        return self._client_id or self.nick

    def __str__(self) -> str:
        if self._room.node is not None:
            return f"#{self._room.node}/{self.person}"
        return f"{self._room}/{self.person}"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ToxRoomOccupant):
            return False
        return self._room == other._room and self.person == other.person

    def __hash__(self) -> int:
        return hash((self._room, self.person))


class ToxStreamer(io.BufferedRWPair):
    def __init__(self):
        r, w = os.pipe()
        self.r = io.open(r, "rb", buffering=0)
        self.w = io.open(w, "wb", buffering=0)
        super().__init__(self.r, self.w)


class ToxConnection(Tox):
    def __init__(self, backend: "ToxBackend", name: str):
        _require_pytox()
        super().__init__()
        self.backend = backend
        self.incoming_streams: dict[tuple[int, int], tuple[ToxStreamer, Stream]] = {}
        self.outgoing_streams: dict[tuple[int, int], Stream] = {}
        self.state_file = getattr(backend.bot_config, "TOX_STATEFILE", None) or join(
            backend.bot_config.BOT_DATA_DIR, "tox.state"
        )
        if exists(self.state_file):
            self.load_from_file(self.state_file)
        self.set_name(name)
        self.rooms: set[TOXMUCRoom] = set()  # keep track of joined rooms

        log.info("TOX: ID %s", self.get_address())

    def connect(self, bootstrap_servers: list[Any] | tuple[Any, ...]) -> None:
        log.info("TOX: connecting...")
        self.bootstrap_from_address(*bootstrap_servers)

    def friend_to_idd(self, friend_number: int) -> ToxIdentifier:
        client_id = self.get_client_id(friend_number)
        try:
            username = self.get_name(friend_number)
        except OperationFailedError:
            username = None
        return ToxIdentifier(client_id=client_id, username=username)

    def idd_to_friend(
        self,
        identifier: Identifier,
        autoinvite: bool = True,
        autoinvite_message: str = "I am just a bot.",
    ) -> int | None:
        """
        Returns the Tox friend number from the roster.

        :exception ValueError: if the identifier is not a valid Tox identifier.
        :param identifier: an Errbot identifier
        :param autoinvite: set to True if you want to invite this identifier if it is not in your roster.
        :return: the tox friend number from the roster, None if it could not be found.
        """
        userid = getattr(identifier, "userid", None)
        if not userid or len(userid) > 76 or len(userid) < 64:
            raise ValueError(f"{identifier} is not a valid Tox Identifier.")
        try:
            return self.get_friend_id(userid)
        except OperationFailedError:
            if autoinvite:
                return self.add_friend(userid, autoinvite_message)
            return None

    def on_friend_request(self, friend_pk: str, message: str) -> None:
        log.info("TOX: Friend request from %s: %s", friend_pk, message)
        self.add_friend_norequest(friend_pk)

    def on_group_invite(self, friend_number: int, type_: int, data: bytes | str) -> None:
        data_hex = data.hex() if isinstance(data, (bytes, bytearray)) else str(data)
        log.info("TOX: Group invite [type %s] from %s : %s", type_, self.get_name(friend_number), data_hex)
        if type_ == 1:
            self.send_message(friend_number, "Err tox backend doesn't support audio groupchat yet.")
            return
        if not self.backend.is_admin(friend_number):
            self.send_message(friend_number, NOT_ADMIN)
            return
        try:
            groupnumber = self.join_groupchat(friend_number, data)
            if groupnumber >= 0:
                self.rooms.add(TOXMUCRoom(self, groupnumber, bot=self.backend))
            else:
                log.error("Error joining room %s", data_hex)
        except OperationFailedError:
            log.exception("Error joining room %s", data_hex)

    def on_friend_message(self, friend_number: int, message: str) -> None:
        msg = Message(message)
        msg.frm = self.friend_to_idd(friend_number)
        log.debug("TOX: %s: %s", msg.frm, message)
        msg.to = self.backend.bot_identifier
        self.backend.callback_message(msg)

    def on_group_namelist_change(self, group_number: int, friend_group_number: int, change: int) -> None:
        log.debug("TOX: user %s changed state in group %s", friend_group_number, group_number)
        newstatus = TOX_GROUP_TO_ERR_STATUS.get(change)
        if newstatus:
            room = self.backend.query_room(str(group_number))
            if room is None:
                room = TOXMUCRoom(self, group_number, bot=self.backend)
                self.rooms.add(room)
            nick = self.group_peername(group_number, friend_group_number)
            occupant = ToxRoomOccupant(room=room, friend_group_number=friend_group_number, username=nick)
            pres = Presence(identifier=occupant, status=newstatus)
            self.backend.callback_presence(pres)

    def on_user_status(self, friend_number: int, kind: int) -> None:
        log.debug("TOX: user %s changed state", friend_number)
        status = TOX_TO_ERR_STATUS.get(kind)
        if status:
            pres = Presence(identifier=self.friend_to_idd(friend_number), status=status)
            self.backend.callback_presence(pres)

    def on_status_message(self, friend_number: int, message: str) -> None:
        pres = Presence(identifier=self.friend_to_idd(friend_number), message=message)
        self.backend.callback_presence(pres)

    def on_connection_status(self, friend_number: int, status: int | bool) -> None:
        log.debug("TOX: user %s changed connection status", friend_number)
        pres = Presence(identifier=self.friend_to_idd(friend_number), status=ONLINE if status else OFFLINE)
        self.backend.callback_presence(pres)

    def on_group_message(self, group_number: int, friend_group_number: int, message: str) -> None:
        log.debug("TOX: Group-%i User-%i: %s", group_number, friend_group_number, message)
        room = self.backend.query_room(str(group_number))
        if room is None:
            room = TOXMUCRoom(self, group_number, bot=self.backend)
            self.rooms.add(room)
        try:
            nick = self.group_peername(group_number, friend_group_number)
        except OperationFailedError:
            nick = None
        msg = Message(message)
        msg.frm = ToxRoomOccupant(room=room, friend_group_number=friend_group_number, username=nick)
        msg.to = room
        self.backend.callback_message(msg)

    # File transfers
    def on_file_send_request(self, friend_number: int, file_number: int, file_size: int, filename: str) -> None:
        log.debug("TOX: incoming file transfer %s : %s", friend_number, filename)
        # make a pipe on which we will be able to write from tox
        pipe = ToxStreamer()
        # make the original stream with all the info
        stream = Stream(self.friend_to_idd(friend_number), pipe.r, filename, file_size)
        # store it for tracking purposes
        self.incoming_streams[(friend_number, file_number)] = (pipe, stream)
        # callback err so it will duplicate the stream and send it to all the plugins
        self.backend.callback_stream(stream)
        # always say ok, and kill it later if finally we don't want it
        self.file_send_control(friend_number, 1, file_number, Tox.FILECONTROL_ACCEPT)

    def on_file_data(self, friend_number: int, file_number: int, data: bytes) -> None:
        log.debug("TOX: file data received : %s, size : %d", friend_number, len(data))
        pipe, _ = self.incoming_streams[(friend_number, file_number)]
        pipe.write(data)
        pipe.flush()

    def on_file_control(
        self, friend_number: int, receive_send: int, file_number: int, control_type: int, data: bytes
    ) -> None:
        log.debug("TOX: file control received : %s, type : %d", friend_number, control_type)
        if receive_send == 0:
            pipe, stream = self.incoming_streams[(friend_number, file_number)]
            if control_type == Tox.FILECONTROL_KILL:
                stream.error("Other party killed the transfer")
                pipe.w.close()
            elif control_type == Tox.FILECONTROL_FINISHED:
                log.debug("Other party signal the end of transfer on %s:%s", friend_number, file_number)
                pipe.flush()
                pipe.w.close()
            log.debug("Receive file control %s", control_type)
        else:
            stream = self.outgoing_streams[(friend_number, file_number)]
            if control_type == Tox.FILECONTROL_ACCEPT:
                log.debug("TOX: file accepted by remote")
                Thread(target=self.send_stream, args=(friend_number, file_number)).start()
            elif control_type == Tox.FILECONTROL_KILL:
                stream.reject()
                stream.close()
            elif control_type == Tox.FILECONTROL_FINISHED:
                log.debug("TOX: cool other party signals the good reception")
                stream.success()
                stream.close()
            else:
                log.warning("This control_type is not supported yet %s", control_type)

    def send_stream(self, friend_number: int, file_number: int) -> None:
        stream = self.outgoing_streams[(friend_number, file_number)]
        try:
            stream.accept()
            chunk_size = self.file_data_size(friend_number)

            while stream.status == STREAM_TRANSFER_IN_PROGRESS:
                log.debug("TOX: read data")
                data = stream.read(chunk_size)
                if not data:
                    break
                log.debug("TOX: send %d bytes", len(data))
                self.file_send_data(friend_number, file_number, data)
            log.debug("TOX: file transfer done")
            if stream.status == STREAM_TRANSFER_IN_PROGRESS:
                log.debug("TOX: send FILECONTROL_FINISHED")
                self.file_send_control(friend_number, 0, file_number, Tox.FILECONTROL_FINISHED)
        except Exception as e:
            log.exception("Error sending stream")
            stream.error(str(e))
            self.file_send_control(friend_number, 0, file_number, Tox.FILECONTROL_KILL)
        finally:
            stream.close()

    def send_stream_request(self, stream: Stream) -> None:
        friend_number = self.idd_to_friend(stream.identifier)
        log.debug(
            "TOX: send file request %s %s %s",
            friend_number,
            stream.size if stream.size else -1,
            stream.name,
        )
        file_number = self.new_file_sender(friend_number, stream.size if stream.size else -1, stream.name)
        self.outgoing_streams[(friend_number, file_number)] = stream


class TOXMUCRoom(Room):
    def __init__(
        self,
        conn: ToxConnection | None = None,
        group_number: int | None = None,
        bot: "ToxBackend | None" = None,
    ):
        self._node = str(group_number) if group_number is not None else None
        self.conn = conn
        self._bot = bot
        self._topic = ""

    def __getstate__(self) -> dict[str, Any]:
        return {
            "_node": self._node,
            "_topic": self.topic if self.joined else "",
        }

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._node = state.get("_node")
        self._topic = state.get("_topic", "")
        self.conn = None
        self._bot = None

    @property
    def node(self) -> str | None:
        return self._node

    @property
    def group_number(self) -> int:
        if self._node is None:
            raise ValueError("This chatgroup is not joined.")
        return int(self._node)

    def join(self, username: str | None = None, password: str | None = None) -> None:
        log.warning("TOX: you need to be invited to be able to join a chatgroup.")

    def leave(self, reason: str | None = None) -> None:
        if reason and self.joined:
            self.conn.group_message_send(self.group_number, f"/me is leaving: {reason}")
        self.destroy()

    def create(self) -> None:
        if self._node is not None:
            raise ValueError("Cannot create an already created chatgroup.")
        gid = self.conn.add_groupchat()
        if gid < 0:
            raise RuntimeError("Error creating chatgroup")
        self._node = str(gid)
        self.conn.rooms.add(self)

    def destroy(self) -> None:
        if self._node is None:
            log.warning("TOX: this chatgroup is already gone.")
            return
        self.conn.del_groupchat(self.group_number)
        self.conn.rooms.discard(self)
        self._node = None

    @property
    def exists(self) -> bool:
        return self._node is not None

    @property
    def joined(self) -> bool:
        return self._node is not None

    @property
    def topic(self) -> str:
        if self.joined and self.conn is not None:
            try:
                return self.conn.group_get_title(self.group_number)
            except (OperationFailedError, KeyError):
                return self._topic
        if self.joined:
            return self._topic
        return "[Not Joined]"

    @topic.setter
    def topic(self, topic: str) -> None:
        self._topic = topic
        if self.joined and self.conn is not None:
            self.conn.group_set_title(self.group_number, topic)

    @property
    def occupants(self) -> list[ToxRoomOccupant]:
        if self.joined and self.conn is not None:
            return [
                ToxRoomOccupant(room=self, friend_group_number=idx, username=name)
                for idx, name in enumerate(self.conn.group_get_names(self.group_number))
            ]
        return []

    def invite(self, *identifiers: Any) -> None:
        if not self.joined:
            raise ValueError("This chatgroup is not joined, you cannot invite anybody.")
        for identifier in identifiers:
            if isinstance(identifier, ToxIdentifier):
                friend_id = self.conn.idd_to_friend(identifier)
            else:
                friend_id = int(identifier)
            log.debug("Invite friend %i in group %i", friend_id, self.group_number)
            self.conn.invite_friend(friend_id, self.group_number)

    def __str__(self) -> str:
        if self.joined:
            return f"ChatRoom #{self._node}: {self.topic}"
        return "Unjoined Room"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, TOXMUCRoom):
            return False
        return self._node == other._node

    def __hash__(self) -> int:
        return hash(self._node)


class ToxBackend(ErrBot):
    def __init__(self, config: Any):
        _require_pytox()

        if not hasattr(config, "TOX_BOOTSTRAP_SERVER"):
            log.fatal(
                "You need to provide a server to bootstrap from in config.TOX_BOOTSTRAP_SERVER.\n"
                'For example:\nTOX_BOOTSTRAP_SERVER = ["54.199.139.199", 33445, '
                '"7F9C31FE850E97CEFD4C4591DF93FC757C7C12549DDD55F8EEAECC34FE76C029"]'
            )
            raise ValueError("Missing required TOX_BOOTSTRAP_SERVER configuration.")

        username = config.BOT_IDENTITY["username"]
        super().__init__(config)
        self.conn = ToxConnection(self, username)
        self.bot_identifier = ToxIdentifier(client_id=str(self.conn.get_address()), username=username)

    def is_admin(self, friend_number: int) -> bool:
        pk = self.conn.get_client_id(int(friend_number))
        log.debug("Check if %s is admin", pk)
        return any(pka.startswith(pk) for pka in self.bot_config.BOT_ADMINS)

    def send_message(self, mess: Message) -> None:
        super().send_message(mess)
        body = mess.body

        subparts = [body[i : i + TOX_MAX_MESS_LENGTH] for i in range(0, len(body), TOX_MAX_MESS_LENGTH)]
        try:
            if mess.is_group:
                number = mess.to.group_number
                log.debug("TOX: sending to group number %i", number)
                for subpart in subparts:
                    self.conn.group_message_send(number, subpart)
                    sleep(0.5)  # antiflood
            else:
                number = self.conn.idd_to_friend(mess.to)
                if number is None:
                    log.warning("TOX: could not resolve friend for %s", mess.to)
                    return
                log.debug("TOX: sending to friend number %i", number)
                for subpart in subparts:
                    self.conn.send_message(number, subpart)
                    sleep(0.5)  # antiflood
        except OperationFailedError:
            log.exception("TOX error.")

    def send_stream_request(
        self,
        identifier: Identifier,
        fsource: BinaryIO,
        name: str | None = None,
        size: int | None = None,
        stream_type: str | None = None,
    ) -> Stream:
        s = Stream(identifier, fsource, name, size, stream_type)
        self.conn.send_stream_request(s)
        return s

    def change_presence(self, status: str = ONLINE, message: str = "") -> None:
        if status in ERR_TO_TOX_STATUS:
            self.conn.set_user_status(ERR_TO_TOX_STATUS[status])
        if message:
            self.conn.set_status_message(message)

    def serve_forever(self) -> None:
        checked = False
        self.connect()

        try:
            while True:
                status = self.conn.isconnected()

                if not checked and status:
                    log.info("TOX: Connected to DHT.")
                    checked = True
                    self.connect_callback()  # notify that the connection occurred

                if checked and not status:
                    log.info("TOX: Disconnected from DHT.")
                    self.conn.connect(self.bot_config.TOX_BOOTSTRAP_SERVER)
                    checked = False

                self.conn.do()
                sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            self.conn.save_to_file(self.conn.state_file)
            self.disconnect_callback()
            self.shutdown()

    def connect(self) -> ToxConnection:
        if not self.conn.isconnected():
            self.conn.connect(self.bot_config.TOX_BOOTSTRAP_SERVER)
        return self.conn

    @staticmethod
    def _parse_room_id(room: str) -> str:
        match = _CHATROOM_RE.match(room)
        if match:
            return match.group(1)
        if room.startswith("#"):
            return room[1:]
        return room

    def build_identifier(self, text_representation: str) -> Identifier:
        if text_representation == "Unjoined Room":
            return TOXMUCRoom(self.conn, bot=self)
        if text_representation.startswith("Unjoined Room/"):
            _, nick = text_representation.split("/", 1)
            return ToxRoomOccupant(room=TOXMUCRoom(self.conn, bot=self), username=nick)
        match = _CHATROOM_RE.match(text_representation)
        if match:
            room_str = match.group(1)
            return self.query_room(room_str) or TOXMUCRoom(self.conn, int(room_str), bot=self)
        if text_representation.startswith("#"):
            rem = text_representation[1:]
            if "/" in rem:
                room_str, nick = rem.split("/", 1)
                room = self.query_room(room_str) or TOXMUCRoom(self.conn, int(room_str), bot=self)
                return ToxRoomOccupant(room=room, username=nick)
            return self.query_room(rem) or TOXMUCRoom(self.conn, int(rem), bot=self)
        return ToxIdentifier(client_id=text_representation)

    def build_reply(
        self,
        msg: Message,
        text: str | None = None,
        private: bool = False,
        threaded: bool = False,
    ) -> Message:
        response = self.build_message(text or "")
        response.frm = self.bot_identifier
        # Tox doesn't support private message in chatrooms
        response.to = msg.frm.room if isinstance(msg.frm, RoomOccupant) else msg.frm
        return response

    def is_from_self(self, msg: Message) -> bool:
        if msg.is_direct:
            return msg.frm == self.bot_identifier
        if msg.is_group:
            return msg.frm.nick == self.bot_identifier.nick
        return False

    @property
    def mode(self) -> str:
        return "tox"

    def rooms(self) -> list[TOXMUCRoom]:
        return list(self.conn.rooms)

    def query_room(self, room: str | None) -> TOXMUCRoom | None:
        if room is None or room == "Unjoined Room":
            return TOXMUCRoom(self.conn, bot=self)  # either it is a new room
        room_id = self._parse_room_id(str(room))
        for gc in self.conn.rooms:  # or it must exist here.
            if gc.node == room_id:
                return gc
        return None

    def prefix_groupchat_reply(self, message: Message, identifier: Identifier) -> None:
        message.body = f"@{identifier.nick} {message.body}"
