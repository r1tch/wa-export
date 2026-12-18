"""Turn WhatsApp's E2E message protobufs into something readable."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .wa import Message

# Message type name -> the field download_any() looks at. Video notes (ptvMessage) etc.
# reuse these types under other field names, so match on type, not on field.
MEDIA_FIELDS = {
    "ImageMessage": "imageMessage",
    "VideoMessage": "videoMessage",
    "AudioMessage": "audioMessage",
    "DocumentMessage": "documentMessage",
    "StickerMessage": "stickerMessage",
}
_NOISE = {
    "messageContextInfo",
    "senderKeyDistributionMessage",
    "fastRatchetKeySenderKeyDistributionMessage",
}


@dataclass
class Parsed:
    type: str = "unknown"
    text: str = ""
    quoted_id: str | None = None
    quoted_text: str | None = None
    media_field: str | None = None  # key usable with Message(**{media_field: media})
    media: Any = None


def unwrap(msg: Message) -> Message:
    """Peel off the ephemeral / view-once / caption / edited wrappers."""
    for _ in range(10):
        if msg.HasField("deviceSentMessage"):
            msg = msg.deviceSentMessage.message
            continue
        for fd, value in msg.ListFields():
            if (
                fd.message_type is not None
                and fd.message_type.name == "FutureProofMessage"
                and value.HasField("message")
            ):
                msg = value.message
                break
        else:
            return msg
    return msg


def _get(obj: Any, *path: str) -> Any:
    """Nested getattr that tolerates fields missing from this protobuf version."""
    for name in path:
        obj = getattr(obj, name, None)
        if obj is None:
            return None
    return obj


def _describe(field: str, body: Any) -> str:
    if isinstance(body, str):  # `conversation`
        return body
    if field == "extendedTextMessage":
        return body.text
    if field in ("locationMessage", "liveLocationMessage"):
        label = " ".join(x for x in (_get(body, "name"), _get(body, "address"), _get(body, "caption")) if x)
        return f"{label} https://maps.google.com/?q={body.degreesLatitude},{body.degreesLongitude}".strip()
    if field == "contactMessage":
        return f"{body.displayName}\n{body.vcard}".strip()
    if field == "contactsArrayMessage":
        return "\n".join(f"{c.displayName}\n{c.vcard}".strip() for c in body.contacts)
    if field.startswith("pollCreationMessage"):
        return "\n".join([body.name, *(f"- {o.optionName}" for o in body.options)])
    # Business templates, buttons, lists, events, invites...: take the first text-like
    # fields. Anything not covered is still in the raw protobuf.
    candidates = (
        ("caption",), ("text",), ("contentText",), ("title",), ("description",), ("name",),
        ("body", "text"), ("selectedDisplayText",), ("groupName",), ("hydratedTemplate", "hydratedContentText"),
        ("noteMessage", "extendedTextMessage", "text"), ("message", "conversation"),
        ("message", "extendedTextMessage", "text"),
    )
    parts: list[str] = []
    for path in candidates:
        value = _get(body, *path)
        if isinstance(value, str) and value and value not in parts:
            parts.append(value)
    return "\n".join(parts)


def parse(msg: Message, *, with_quote: bool = True) -> Parsed:
    msg = unwrap(msg)
    for fd, body in msg.ListFields():
        if fd.name in _NOISE:
            continue
        out = Parsed(type=fd.name.removesuffix("Message"), text=_describe(fd.name, body))
        if out.type in ("conversation", "extendedText"):
            out.type = "text"
        if fd.message_type is None:
            return out
        if fd.message_type.name in MEDIA_FIELDS:
            out.media_field, out.media = MEDIA_FIELDS[fd.message_type.name], body
        if with_quote and "contextInfo" in fd.message_type.fields_by_name:
            ctx = body.contextInfo
            if ctx.stanzaID and ctx.HasField("quotedMessage"):
                out.quoted_id = ctx.stanzaID
                quoted = parse(ctx.quotedMessage, with_quote=False)
                out.quoted_text = quoted.text or f"[{quoted.type}]"
        return out
    return Parsed(type="empty")
