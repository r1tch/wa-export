"""Single import point for neonize, so the libmagic workaround lives in one place."""

import sys
import types

try:
    import magic  # noqa: F401
except ImportError:
    # neonize imports python-magic at load time, which needs the native libmagic
    # (not shipped with macOS). It is only used to sniff files being *sent*, which
    # this tool never does, so a stub is enough.
    _stub = types.ModuleType("magic")
    _stub.from_buffer = _stub.from_file = lambda *a, **k: "application/octet-stream"
    sys.modules["magic"] = _stub

from neonize import events  # noqa: E402
from neonize.client import NewClient  # noqa: E402
from neonize.proto import Neonize_pb2 as neo  # noqa: E402
from neonize.proto.waCompanionReg.WAWebProtobufsCompanionReg_pb2 import DeviceProps  # noqa: E402
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message, ProtocolMessage  # noqa: E402
from neonize.proto.waHistorySync.WAWebProtobufsHistorySync_pb2 import (  # noqa: E402
    Conversation,
    HistorySync,
)
from neonize.proto.waMmsRetry.WAMmsRetry_pb2 import MediaRetryNotification  # noqa: E402
from neonize.proto.waWeb.WAWebProtobufsWeb_pb2 import WebMessageInfo  # noqa: E402

__all__ = [
    "Conversation", "DeviceProps", "HistorySync", "MediaRetryNotification", "Message",
    "NewClient", "ProtocolMessage", "WebMessageInfo", "events", "make_jid", "neo", "norm_jid",
]

PN = "s.whatsapp.net"
LID = "lid"


def norm_jid(jid: str) -> str:
    """Drop the device part ("123:4@s.whatsapp.net" -> "123@s.whatsapp.net")."""
    user, at, server = jid.partition("@")
    if not at:
        return jid
    if server == "c.us":
        server = PN
    return f"{user.split(':')[0].split('.')[0] if server in (PN, LID) else user}@{server}"


def make_jid(jid: str) -> neo.JID:
    user, _, server = norm_jid(jid).partition("@")
    return neo.JID(User=user, RawAgent=0, Device=0, Integrator=0, Server=server, IsEmpty=False)


def jid_str(jid: neo.JID) -> str:
    return f"{jid.User}@{jid.Server}" if jid.Server else ""
