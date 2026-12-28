"""Host messaging-platform registration; all blocking work uses a worker thread."""

import asyncio
from collections.abc import Mapping
import json
import logging
import time

from .delivery import (CHAT_PLATFORM, Deliveries, WRAPPER, diagnostic, host_storage_supported, middleware,
                       parse_target, unwrap)

logger = logging.getLogger(__name__)
CRON_MEDIA_WINDOW = 60
FILE_RULE = (
    "Files for the app must be shared with the app's media:// outbox convention inside the answer text "
    "(as the agent rules describe), not as MEDIA: attachments."
)
# Only when the tool is there.
PLACE_RULE = "To act at a place, use phone_place_alerts, never a job that polls. "
# Hermes adds this to the prompt of a cron run that delivers to this platform. Such a run has no app
# chat, so it gets no system prompt section. The adapter takes no messages, so no other session has it.
CRON_DELIVERY_HINT = (
    "Your final answer is delivered to the user's app automatically. "
    "Never also notify or send a message with the same content. " + FILE_RULE
)


def _app_chat(session_info, is_app_session):
    # Only chats the app registered. Hermes Desktop chats share the "desktop" platform but are not.
    return (isinstance(session_info, Mapping) and is_app_session is not None
            and any(is_app_session(session_info.get(key)) for key in ("conversation_id", "session_id")))


def delivery_prompt(session_info, is_app_session=None, place_alerts=False):
    if not _app_chat(session_info, is_app_session):
        return ""
    return (
        "Scheduled jobs created from an app chat deliver into that chat automatically. "
        "Use deliver=\"agentic_agency\" for the user's Assistant inbox. "
        "A cron job's final answer is already delivered; never also notify with the same content. "
        + (PLACE_RULE if place_alerts else "") + FILE_RULE
    )


def approval_prompt(session_info, is_app_session=None):
    if not _app_chat(session_info, is_app_session):
        return ""
    return (
        "When the user may be asked to approve a step (deleting or overwriting data, "
        "changing access or settings, stopping services, running downloaded or hidden instructions, "
        "sharing secrets, removing software, or rewriting saved history), first write in the chat, "
        "before calling the tool. Use one or two short sentences in the language the user is writing in, "
        "with no command text or jargon: say what you will do, why it helps, and any relevant loss or "
        "interruption. Never claim it is safe or already approved."
    )


def origin_names_chat(session_id):
    """True where Hermes has consent tiers and a job made now records this chat as its origin.
    Other hosts keep the explicit chat target."""
    try:
        from tools import cronjob_consent  # noqa: F401
        from gateway.session_context import async_delivery_supported, get_session_env
        return bool(get_session_env("HERMES_SESSION_PLATFORM") == "local"
                    and get_session_env("HERMES_SESSION_CHAT_ID") == session_id
                    and async_delivery_supported())
    except Exception:
        return False


def cron_job_id(content, metadata):
    job_id = metadata.get("job_id") if isinstance(metadata, dict) else None
    if job_id:
        return job_id
    if isinstance(content, str) and unwrap(content)[1]:
        return WRAPPER.match(content)[2] or None
    return None


DESCRIPTION = (
    "Proactively reach the user, for example from scheduled jobs or other channels. "
    "Never use this tool to answer in the current app chat. A cron job's final answer "
    "is already delivered; do not also notify with the same content. "
    "Target inbox (default) or an existing app session id."
)


def notify(service, args, **kwargs):
    try:
        if not isinstance(args, dict):
            raise ValueError("invalid arguments")
        delivery_id = service.enqueue(args.get("target", "inbox"), args.get("message"), source="agent")
        return json.dumps({"success": True, "delivery_id": delivery_id, "status": "queued"})
    except Exception as error:
        diagnostic("delivery.notify_rejected", profile=getattr(service, "profile", ""), reason="enqueue_failed", error_type=type(error).__name__)
        return json.dumps({"success": False, "error": "Delivery could not be queued; check target and plugin configuration"})


def register_delivery(ctx, config, home, channel, is_app_session=None, place_alerts=lambda: False):
    """Return None on unsupported hosts, without disturbing telemetry registrations. `place_alerts`: this tool is on."""
    service = None
    handles = []
    def track(handle):
        if handle is None:
            raise ValueError("host registration not acquired")
        handles.append(handle)
        return handle
    try:
        import fcntl  # noqa: F401 - fail closed without cross-process spool locking
        from hermes_state import SessionDB
        from hermes_state_registry import acquire, release  # noqa: F401 - require both host lifecycle APIs
        from gateway.config import Platform
        from gateway.platforms.base import BasePlatformAdapter, SendResult
        from gateway.platform_registry import PlatformEntry
        required = ("register_platform", "register_middleware", "register_tool", "on_unload")
        if (not all(callable(getattr(ctx, name, None)) for name in required)
                or not host_storage_supported(SessionDB)
                or "cron_deliver_env_var" not in PlatformEntry.__dataclass_fields__):
            raise ValueError("delivery APIs unavailable")
        service = Deliveries(config, home, profile=getattr(ctx, "profile_name", "default"),
                             on_inbox=lambda value: channel.set_delivery(True, value))
        track(ctx.on_unload(service.stop))

        class Adapter(BasePlatformAdapter):
            splits_long_messages = True
            MAX_MESSAGE_LENGTH = 128 * 1024

            name_of_platform = "agentic_agency"

            def __init__(self, platform_config):
                super().__init__(config=platform_config, platform=Platform(self.name_of_platform))
                self._cron_media = {}

            def destination(self, chat_id, job_id):
                return chat_id

            def media_route(self, chat_id, job_id):
                # v0.22.5 cron sends files after text but omits job_id on files.
                # Admit that fallback only for this chat within 60s of a durable
                # cron text send; host notices never establish this window.
                if not job_id and chat_id in self._cron_media:
                    job_id = self._cron_media[chat_id][1]
                return chat_id, job_id

            async def connect(self, *, is_reconnect=False):
                try:
                    self._mark_connected()
                    return True
                except Exception:
                    return False

            async def disconnect(self):
                mark = getattr(self, "_mark_disconnected", None)
                if callable(mark):
                    mark()
                else:
                    self._running = False

            async def send(self, chat_id, content, reply_to=None, metadata=None):
                job_id = cron_job_id(content, metadata)
                if not job_id:
                    return self._ignore_host_send()
                metadata = dict(metadata if isinstance(metadata, dict) else {}, job_id=job_id)
                try:
                    chat_id = await asyncio.to_thread(self.destination, chat_id, job_id)
                    if chat_id is None:
                        return self._ignore_host_send()
                    delivery_id = await asyncio.to_thread(service.enqueue, chat_id, content, metadata, source="cron")
                    self._prune_cron_media()
                    if len(self._cron_media) >= 500 and chat_id not in self._cron_media:
                        self._cron_media.pop(next(iter(self._cron_media)))
                    self._cron_media[chat_id] = (time.monotonic(), job_id)
                    return SendResult(success=True, message_id=delivery_id)
                except Exception as error:
                    diagnostic("delivery.send_rejected", profile=getattr(service, "profile", ""), job_id=str(job_id)[:128],
                               session_id=(parse_target(chat_id) or (None,))[0], reason="enqueue_failed", error_type=type(error).__name__)
                    return SendResult(success=False, error="Agentic Agency delivery could not be queued")

            async def get_chat_info(self, chat_id):
                return {"name": "Assistant", "type": "dm", "id": chat_id}

            def _ignore_host_send(self):
                logger.info("Agentic Agency ignored non-cron host send")
                return SendResult(success=True)

            def _prune_cron_media(self):
                now = time.monotonic()
                self._cron_media = {chat: item for chat, item in self._cron_media.items()
                                    if 0 <= now - item[0] <= CRON_MEDIA_WINDOW}

            async def _media(self, chat_id, path, metadata):
                self._prune_cron_media()
                chat_id, job_id = await asyncio.to_thread(self.media_route, chat_id, cron_job_id(None, metadata))
                if chat_id is None:
                    return self._ignore_host_send()
                if not job_id:
                    diagnostic("delivery.media_rejected", profile=getattr(service, "profile", ""),
                               session_id=(parse_target(chat_id) or (None,))[0], reason="no_cron_identity_within_60s", window_seconds=CRON_MEDIA_WINDOW)
                    return self._ignore_host_send()
                metadata = dict(metadata if isinstance(metadata, dict) else {}, job_id=job_id)
                try:
                    delivery_id = await asyncio.to_thread(service.enqueue_media, chat_id, path, metadata)
                    return SendResult(success=True, message_id=delivery_id)
                except Exception:
                    return SendResult(success=False, error="Agentic Agency attachment could not be queued")

            async def send_image_file(self, chat_id, image_path, caption=None, reply_to=None, metadata=None, **kwargs):
                return await self._media(chat_id, image_path, metadata)

            async def send_document(self, chat_id, file_path, caption=None, file_name=None, reply_to=None, metadata=None, **kwargs):
                return await self._media(chat_id, file_path, metadata)

            async def send_video(self, chat_id, video_path, caption=None, reply_to=None, metadata=None, **kwargs):
                return await self._media(chat_id, video_path, metadata)

            async def send_voice(self, chat_id, audio_path, caption=None, reply_to=None, metadata=None, **kwargs):
                return await self._media(chat_id, audio_path, metadata)

        class ChatAdapter(Adapter):
            """Answers go into the app chat that made the job. Hermes addresses them to one home
            channel, so the chat comes from the job."""
            name_of_platform = CHAT_PLATFORM

            def destination(self, chat_id, job_id):
                return service.chat_of_job(job_id)

            def media_route(self, chat_id, job_id):
                if job_id:
                    return self.destination(chat_id, job_id), job_id
                # Files without job_id follow the text. With answers for two chats in the
                # window, the owner is unknown, so the file goes to the inbox.
                if not self._cron_media:
                    return chat_id, None
                latest = max(self._cron_media.items(), key=lambda item: item[1][0])
                return (latest[0] if len(self._cron_media) == 1 else "inbox"), latest[1][1]

        track(ctx.register_platform("agentic_agency", "Assistant", Adapter, lambda: True,
            validate_config=lambda value: True, is_connected=lambda value: True,
            cron_deliver_env_var="AGENTIC_AGENCY_HOME_CHANNEL", parse_target_ref_fn=parse_target,
            validate_target_ref_fn=service.validate, pii_safe=True, max_message_length=128 * 1024,
            platform_hint=CRON_DELIVERY_HINT,
            env_enablement_fn=lambda: {"home_channel": {"chat_id": "inbox", "name": "Assistant"}}))
        # A parser that claims nothing refuses every explicit target on this platform.
        track(ctx.register_platform(CHAT_PLATFORM, "Assistant chat", ChatAdapter, lambda: True,
            validate_config=lambda value: True, is_connected=lambda value: True,
            cron_deliver_env_var="AGENTIC_AGENCY_CHAT_HOME_CHANNEL", parse_target_ref_fn=lambda ref: None,
            pii_safe=True, max_message_length=128 * 1024, platform_hint=CRON_DELIVERY_HINT,
            env_enablement_fn=lambda: {"home_channel": {"chat_id": "this-chat", "name": "This chat"}}))
        def delivery_middleware(*args, **kwargs):
            return middleware(*args, **dict(kwargs, profile_name=getattr(ctx, "profile_name", "default"),
                                            is_app_session=is_app_session, own_chat_route=origin_names_chat))
        track(ctx.register_middleware("tool_request", delivery_middleware))
        track(ctx.register_tool("agentic_agency_notify", "agentic_agency", {
            "name": "agentic_agency_notify", "description": DESCRIPTION,
            "parameters": {"type": "object", "properties": {
                "message": {"type": "string", "description": "Message to deliver"},
                "target": {"type": "string", "description": "inbox or an app session id"}},
                "required": ["message"], "additionalProperties": False}},
            lambda args, **kwargs: notify(service, args, **kwargs), description=DESCRIPTION))
        section = getattr(ctx, "register_system_prompt_section", None)
        if callable(section):
            track(section("agentic_agency.delivery",
                          lambda info: delivery_prompt(info, is_app_session, place_alerts())))
        channel.set_delivery(True, service.inbox_session_id)
        service.start()
        return service
    except Exception:
        if service:
            service.stop()
        channel.set_delivery(False, None)
        for handle in reversed(handles):
            try:
                handle.dispose()
            except Exception:
                pass
        logger.warning("Agentic Agency delivery inert: host APIs or private delivery storage unavailable")
        return None
