"""Downloads media from telegram."""
import asyncio
import logging
import os
import shutil
import sys
import time
from typing import List, Optional, Tuple, Union

import pyrogram
from loguru import logger
from pyrogram.types import Audio, Document, Photo, Video, VideoNote, Voice
from rich.logging import RichHandler

from module.app import Application, ChatDownloadConfig, DownloadStatus, TaskNode
from module.bot import start_download_bot, stop_download_bot
from module.download_stat import finish_download_status, update_download_status
from module.get_chat_history_v2 import get_chat_history_v2
from module.language import _t
from module.pyrogram_extension import (
    HookClient,
    fetch_message,
    get_extension,
    record_download_status,
    report_bot_download_status,
    set_max_concurrent_transmissions,
    set_meta_data,
    update_cloud_upload_stat,
    upload_telegram_chat,
)
from module.web import init_web
from organizer_control.runtime import TelegramRuntime
from organizer_control.errors import NotFoundError
from utils.format import truncate_filename, validate_title
from utils.log import LogFilter
from utils.meta import print_meta
from utils.meta_data import MetaData

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler()],
)

CONFIG_NAME = "config.yaml"
DATA_FILE_NAME = "data.yaml"
APPLICATION_NAME = "media_downloader"
app = Application(CONFIG_NAME, DATA_FILE_NAME, APPLICATION_NAME)

queue: asyncio.Queue = asyncio.Queue()
RETRY_TIME_OUT = 3
_organizer_runtime: Optional[TelegramRuntime] = None


def _organizer_runtime_enabled() -> bool:
    """Live Telegram integration is opt-in; unset means legacy-only startup."""
    return os.environ.get("TDL_ORGANIZER_RUNTIME", "").strip().lower() in ("1", "true", "yes", "on")


def _build_organizer_runtime(client: pyrogram.Client) -> Optional[TelegramRuntime]:
    """Build an isolated organizer state store only after explicit opt-in."""
    if not _organizer_runtime_enabled():
        return None
    from organizer import OrganizerEngine
    from organizer_control.config import ConfigStore
    from organizer_control.jobs import JobStore
    from organizer_control.service import ManagementService

    config_path = os.path.abspath(app.config_file)
    state_dir = os.path.abspath(os.environ.get(
        "TDL_ORGANIZER_STATE_DIR", os.path.join(os.path.dirname(config_path), "organizer-state")
    ))
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    config_store = ConfigStore(config_path, state_dir=state_dir)
    job_store = JobStore(os.path.join(state_dir, "jobs.sqlite3"), secrets_provider=config_store.secret_values)
    service = ManagementService(config_store, OrganizerEngine(state_dir), job_store, state_dir=state_dir)
    try:
        interval = max(1, min(3600, int(os.environ.get("TDL_ORGANIZER_POLL_SECONDS", "30"))))
    except ValueError:
        interval = 30
    runtime = TelegramRuntime(service, client, legacy_app=app,
                              legacy_download=_organizer_legacy_download,
                              legacy_process=_organizer_legacy_process, poll_interval=interval)
    service.runtime = runtime
    if getattr(app, "organizer_config_store", None) is None:
        # Startup-only migration, before web access: never rebind an old task
        # to a future generation that happens to reuse its chat_id.
        identities = {str(channel["chat_id"]): channel["id"] for channel in config_store.channels()}
        for chat_id, task in getattr(app, "chat_download_config", {}).items():
            if not getattr(task, "organizer_channel_id", None):
                task.organizer_channel_id = identities.get(str(chat_id))
    app.organizer_config_store = config_store
    return runtime


async def _organizer_legacy_download(client, message, node):
    """Reuse transfers/progress/uploads; plugin media stage outside legacy folders."""
    node.organizer_managed = True
    policy = getattr(node, "organizer_policy", {})
    node.organizer_media_types = policy.get("media_types") or app.media_types
    status, file_path = await download_task(client, message, node)
    if not file_path and getattr(status, "name", status) in ("SkipDownload", "skip"):
        for media_type in node.organizer_media_types:
            media = getattr(message, media_type, None)
            if media is None:
                continue
            final_path, _temp_path, file_format = await _get_media_meta(
                node.chat_id, message, media, media_type, node=node
            )
            if (_can_download(media_type, app.file_formats, file_format)
                    and os.path.isfile(final_path)):
                file_path = final_path
            break
    return {"status": getattr(status, "name", status), "path": file_path}


async def _organizer_legacy_process(client, group, channel):
    """Ordinary runtime jobs use the real legacy filter and upload helpers.

    Do not route back through add_download_task: that would recurse into the
    organizer queue and lose durable completion/failure ownership.
    """
    from types import SimpleNamespace
    node = TaskNode(chat_id=channel["chat_id"])
    node.organizer_managed = True
    node.organizer_media_types = channel.get("media_types") or app.media_types
    caption_message = next((item for item in group if getattr(item, "caption", None)), None)
    caption = validate_title(caption_message.caption) if caption_message else ""
    if caption_message:
        app.set_caption_name(node.chat_id, caption_message.media_group_id, caption)
        app.set_caption_entities(node.chat_id, caption_message.media_group_id,
                                 getattr(caption_message, "caption_entities", None))
    accepted = 0
    for message in group:
        current = _organizer_channel(channel.get("id", channel["chat_id"])) if _organizer_runtime else channel
        if current is None or not current.get("enabled", True) or current.get("organizer"):
            raise RuntimeError("ordinary download channel policy changed")
        node.organizer_media_types = current.get("media_types") or app.media_types
        metadata = MetaData()
        set_meta_data(metadata, message, caption)
        if not app.exec_filter(SimpleNamespace(download_filter=current.get("download_filter")), metadata):
            node.download_status[message.id] = DownloadStatus.SkipDownload
            if message.media_group_id:
                await upload_telegram_chat(client, node.upload_user, app, node, message, DownloadStatus.SkipDownload)
            continue
        node.total_task += 1
        status, _path = await download_task(client, message, node)
        if status not in (DownloadStatus.SuccessDownload, DownloadStatus.SkipDownload):
            raise RuntimeError("legacy media download failed")
        accepted += 1
    return {"accepted": accepted > 0, "processed": len(group), "downloaded": accepted}


def _organizer_plugin_for(chat_id) -> str:
    current = _organizer_channel(chat_id)
    if current is not None:
        return str(current.get("organizer") or "")
    value = app.chat_download_config.get(chat_id)
    if value is None:
        value = next((config for key, config in app.chat_download_config.items()
                      if str(key) == str(chat_id)), None)
    return str(getattr(value, "organizer_plugin", "") or "") if value else ""


def _organizer_channel(channel_id) -> Optional[dict]:
    if _organizer_runtime is None:
        return None
    try:
        return _organizer_runtime._find_channel(channel_id)
    except (LookupError, NotFoundError):
        return None


logging.getLogger("pyrogram.session.session").addFilter(LogFilter())
logging.getLogger("pyrogram.client").addFilter(LogFilter())

logging.getLogger("pyrogram").setLevel(logging.WARNING)


def _check_download_finish(media_size: int, download_path: str, ui_file_name: str):
    """Check download task if finish

    Parameters
    ----------
    media_size: int
        The size of the downloaded resource
    download_path: str
        Resource download hold path
    ui_file_name: str
        Really show file name

    """
    download_size = os.path.getsize(download_path)
    if media_size == download_size:
        logger.success(f"{_t('Successfully downloaded')} - {ui_file_name}")
    else:
        logger.warning(
            f"{_t('Media downloaded with wrong size')}: "
            f"{download_size}, {_t('actual')}: "
            f"{media_size}, {_t('file name')}: {ui_file_name}"
        )
        os.remove(download_path)
        raise pyrogram.errors.exceptions.bad_request_400.BadRequest()


def _move_to_download_path(temp_download_path: str, download_path: str):
    """Move file to download path

    Parameters
    ----------
    temp_download_path: str
        Temporary download path

    download_path: str
        Download path

    """

    directory, _ = os.path.split(download_path)
    os.makedirs(directory, exist_ok=True)
    shutil.move(temp_download_path, download_path)


def _check_timeout(retry: int, _: int):
    """Check if message download timeout, then add message id into failed_ids

    Parameters
    ----------
    retry: int
        Retry download message times

    message_id: int
        Try to download message 's id

    """
    if retry == 2:
        return True
    return False


def _can_download(_type: str, file_formats: dict, file_format: Optional[str]) -> bool:
    """
    Check if the given file format can be downloaded.

    Parameters
    ----------
    _type: str
        Type of media object.
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types
    file_format: str
        Format of the current file to be downloaded.

    Returns
    -------
    bool
        True if the file format can be downloaded else False.
    """
    if _type in ["audio", "document", "video"]:
        allowed_formats: list = file_formats[_type]
        if not file_format in allowed_formats and allowed_formats[0] != "all":
            return False
    return True


def _is_exist(file_path: str) -> bool:
    """
    Check if a file exists and it is not a directory.

    Parameters
    ----------
    file_path: str
        Absolute path of the file to be checked.

    Returns
    -------
    bool
        True if the file exists else False.
    """
    return not os.path.isdir(file_path) and os.path.exists(file_path)


# pylint: disable = R0912


async def _get_media_meta(
    chat_id: Union[int, str],
    message: pyrogram.types.Message,
    media_obj: Union[Audio, Document, Photo, Video, VideoNote, Voice],
    _type: str,
    node: Optional[TaskNode] = None,
) -> Tuple[str, str, Optional[str]]:
    """Extract file name and file id from media object.

    Parameters
    ----------
    media_obj: Union[Audio, Document, Photo, Video, VideoNote, Voice]
        Media object to be extracted.
    _type: str
        Type of media object.

    Returns
    -------
    Tuple[str, str, Optional[str]]
        file_name, file_format
    """
    if _type in ["audio", "document", "video"]:
        # pylint: disable = C0301
        file_format: Optional[str] = media_obj.mime_type.split("/")[-1]  # type: ignore
    else:
        file_format = None

    if (getattr(node, "organizer_policy", None) or {}).get("organizer"):
        # The plugin owns the published author/title layout. Keep reusable raw
        # media outside visible channel folders, on the same download volume so
        # publication can hardlink without creating a second media copy. Use
        # numeric source/message identity, independent of mutable chat titles.
        cache_root = os.path.join(app.save_path, ".organizer-cache")
        cache_dir = os.path.join(cache_root, validate_title(str(chat_id)))
        partial_dir = os.path.join(cache_dir, ".partial")
        for directory in (cache_root, cache_dir, partial_dir):
            os.makedirs(directory, mode=0o700, exist_ok=True)
        original_name = getattr(media_obj, "file_name", None) or ""
        extension = os.path.splitext(os.path.basename(original_name))[1]
        if not extension:
            extension = get_extension(media_obj.file_id, getattr(media_obj, "mime_type", ""))
        cache_name = validate_title(f"{message.id}{extension}")
        caption = getattr(message, "caption", None)
        if caption:
            # Upload/forward helpers still consume the legacy album caption
            # cache even though plugin media no longer use caption filenames.
            app.set_caption_name(chat_id, message.media_group_id, validate_title(caption))
            app.set_caption_entities(chat_id, message.media_group_id,
                                     getattr(message, "caption_entities", None))
        if _type in ["voice", "video_note"]:
            file_format = media_obj.mime_type.split("/")[-1]
        return (truncate_filename(os.path.join(cache_dir, cache_name)),
                truncate_filename(os.path.join(partial_dir, cache_name)), file_format)

    file_name = None
    temp_file_name = None
    dirname = validate_title(f"{chat_id}")
    if message.chat and message.chat.title:
        dirname = validate_title(f"{message.chat.title}")

    if message.date:
        datetime_dir_name = message.date.strftime(app.date_format)
    else:
        datetime_dir_name = "0"

    if _type in ["voice", "video_note"]:
        # pylint: disable = C0209
        file_format = media_obj.mime_type.split("/")[-1]  # type: ignore
        file_save_path = app.get_file_save_path(_type, dirname, datetime_dir_name)
        file_name = "{} - {}_{}.{}".format(
            message.id,
            _type,
            media_obj.date.isoformat(),  # type: ignore
            file_format,
        )
        file_name = validate_title(file_name)
        temp_file_name = os.path.join(app.temp_save_path, dirname, file_name)

        file_name = os.path.join(file_save_path, file_name)
    else:
        file_name = getattr(media_obj, "file_name", None)
        caption = getattr(message, "caption", None)

        file_name_suffix = ".unknown"
        if not file_name:
            file_name_suffix = get_extension(
                media_obj.file_id, getattr(media_obj, "mime_type", "")
            )
        else:
            # file_name = file_name.split(".")[0]
            _, file_name_without_suffix = os.path.split(os.path.normpath(file_name))
            file_name, file_name_suffix = os.path.splitext(file_name_without_suffix)
            if not file_name_suffix:
                file_name_suffix = get_extension(
                    media_obj.file_id, getattr(media_obj, "mime_type", "")
                )

        if caption:
            caption = validate_title(caption)
            app.set_caption_name(chat_id, message.media_group_id, caption)
            app.set_caption_entities(
                chat_id, message.media_group_id, message.caption_entities
            )
        else:
            caption = app.get_caption_name(chat_id, message.media_group_id)

        if not file_name and message.photo:
            file_name = f"{message.photo.file_unique_id}"

        gen_file_name = (
            app.get_file_name(message.id, file_name, caption) + file_name_suffix
        )

        file_save_path = app.get_file_save_path(_type, dirname, datetime_dir_name)

        temp_file_name = os.path.join(app.temp_save_path, dirname, gen_file_name)

        file_name = os.path.join(file_save_path, gen_file_name)
    return truncate_filename(file_name), truncate_filename(temp_file_name), file_format


async def add_download_task(
    message: pyrogram.types.Message,
    node: TaskNode,
):
    """Add Download task"""
    if message.empty:
        return False
    current = _organizer_channel(node.chat_id)
    if current is not None and not current.get("enabled", True):
        return False
    if _organizer_plugin_for(node.chat_id):
        if _organizer_runtime is None:
            logger.warning("Organizer channel message ignored: explicit runtime opt-in is disabled")
            return False
        return bool(await _organizer_runtime.submit_message(node.chat_id, message))
    node.download_status[message.id] = DownloadStatus.Downloading
    await queue.put((message, node))
    node.total_task += 1
    return True


async def save_msg_to_file(
    app, chat_id: Union[int, str], message: pyrogram.types.Message
):
    """Write message text into file"""
    dirname = validate_title(
        message.chat.title if message.chat and message.chat.title else str(chat_id)
    )
    datetime_dir_name = message.date.strftime(app.date_format) if message.date else "0"

    file_save_path = app.get_file_save_path("msg", dirname, datetime_dir_name)
    file_name = os.path.join(
        app.temp_save_path,
        file_save_path,
        f"{app.get_file_name(message.id, None, None)}.txt",
    )

    os.makedirs(os.path.dirname(file_name), exist_ok=True)

    if _is_exist(file_name):
        return DownloadStatus.SkipDownload, None

    with open(file_name, "w", encoding="utf-8") as f:
        f.write(message.text or "")

    return DownloadStatus.SuccessDownload, file_name


async def download_task(
    client: pyrogram.Client, message: pyrogram.types.Message, node: TaskNode
):
    """Download and Forward media"""

    try:
        download_status, file_name = await download_media(
            client, message, getattr(node, "organizer_media_types", None) or app.media_types, app.file_formats, node
        )
    except asyncio.CancelledError:
        if getattr(node, "organizer_managed", False):
            # The legacy decorator otherwise leaves this transfer permanently
            # Downloading and rejects an interrupted runtime job's next retry.
            from module.pyrogram_extension import _download_cache
            _download_cache[(node.chat_id, message.id)] = DownloadStatus.FailedDownload
        raise

    if app.enable_download_txt and message.text and not message.media:
        download_status, file_name = await save_msg_to_file(app, node.chat_id, message)

    if not node.bot and not getattr(node, "organizer_managed", False):
        app.set_download_id(node, message.id, download_status)

    node.download_status[message.id] = download_status

    file_size = os.path.getsize(file_name) if file_name else 0

    await upload_telegram_chat(
        client,
        node.upload_user if node.upload_user else client,
        app,
        node,
        message,
        download_status,
        file_name,
    )

    # rclone upload
    if (
        file_name
        and not node.upload_telegram_chat_id
        and download_status is DownloadStatus.SuccessDownload
    ):
        ui_file_name = file_name
        if app.hide_file_name:
            ui_file_name = f"****{os.path.splitext(file_name)[-1]}"
        if (getattr(node, "organizer_policy", None) or {}).get("organizer"):
            uploaded = await app.upload_file(
                file_name, update_cloud_upload_stat, (node, message.id, ui_file_name), retain_source=True
            )
        else:
            uploaded = await app.upload_file(
                file_name, update_cloud_upload_stat, (node, message.id, ui_file_name)
            )
        if uploaded:
            node.upload_success_count += 1

    await report_bot_download_status(
        node.bot,
        node,
        download_status,
        file_size,
    )
    return download_status, file_name


# pylint: disable = R0915,R0914


@record_download_status
async def download_media(
    client: pyrogram.client.Client,
    message: pyrogram.types.Message,
    media_types: List[str],
    file_formats: dict,
    node: TaskNode,
):
    """
    Download media from Telegram.

    Each of the files to download are retried 3 times with a
    delay of 5 seconds each.

    Parameters
    ----------
    client: pyrogram.client.Client
        Client to interact with Telegram APIs.
    message: pyrogram.types.Message
        Message object retrieved from telegram.
    media_types: list
        List of strings of media types to be downloaded.
        Ex : `["audio", "photo"]`
        Supported formats:
            * audio
            * document
            * photo
            * video
            * voice
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types.

    Returns
    -------
    int
        Current message id.
    """

    # pylint: disable = R0912

    file_name: str = ""
    ui_file_name: str = ""
    task_start_time: float = time.time()
    media_size = 0
    _media = None
    message = await fetch_message(client, message)
    try:
        for _type in media_types:
            _media = getattr(message, _type, None)
            if _media is None:
                continue
            file_name, temp_file_name, file_format = await _get_media_meta(
                node.chat_id, message, _media, _type, node=node
            )
            media_size = getattr(_media, "file_size", 0)

            ui_file_name = file_name
            if app.hide_file_name:
                ui_file_name = f"****{os.path.splitext(file_name)[-1]}"

            if _can_download(_type, file_formats, file_format):
                if _is_exist(file_name):
                    file_size = os.path.getsize(file_name)
                    if file_size or file_size == media_size:
                        logger.info(
                            f"id={message.id} {ui_file_name} "
                            f"{_t('already download,download skipped')}.\n"
                        )

                        return DownloadStatus.SkipDownload, None
            else:
                return DownloadStatus.SkipDownload, None

            break
    except Exception as e:
        logger.error(
            f"Message[{message.id}]: "
            f"{_t('could not be downloaded due to following exception')}:\n[{e}].",
            exc_info=True,
        )
        return DownloadStatus.FailedDownload, None
    if _media is None:
        return DownloadStatus.SkipDownload, None

    message_id = message.id

    for retry in range(3):
        try:
            temp_download_path = await client.download_media(
                message,
                file_name=temp_file_name,
                progress=update_download_status,
                progress_args=(
                    message_id,
                    ui_file_name,
                    task_start_time,
                    node,
                    client,
                ),
            )

            if temp_download_path and isinstance(temp_download_path, str):
                _check_download_finish(media_size, temp_download_path, ui_file_name)
                await asyncio.sleep(0.5)
                _move_to_download_path(temp_download_path, file_name)
                finish_download_status(node.chat_id, message_id, media_size)
                # TODO: if not exist file size or media
                return DownloadStatus.SuccessDownload, file_name
        except pyrogram.errors.exceptions.bad_request_400.BadRequest:
            logger.warning(
                f"Message[{message.id}]: {_t('file reference expired, refetching')}..."
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            message = await fetch_message(client, message)
            if _check_timeout(retry, message.id):
                # pylint: disable = C0301
                logger.error(
                    f"Message[{message.id}]: "
                    f"{_t('file reference expired for 3 retries, download skipped.')}"
                )
        except pyrogram.errors.exceptions.flood_420.FloodWait as wait_err:
            await asyncio.sleep(wait_err.value)
            logger.warning("Message[{}]: FlowWait {}", message.id, wait_err.value)
            _check_timeout(retry, message.id)
        except TypeError:
            # pylint: disable = C0301
            logger.warning(
                f"{_t('Timeout Error occurred when downloading Message')}[{message.id}], "
                f"{_t('retrying after')} {RETRY_TIME_OUT} {_t('seconds')}"
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            if _check_timeout(retry, message.id):
                logger.error(
                    f"Message[{message.id}]: {_t('Timing out after 3 reties, download skipped.')}"
                )
        except Exception as e:
            # pylint: disable = C0301
            logger.error(
                f"Message[{message.id}]: "
                f"{_t('could not be downloaded due to following exception')}:\n[{e}].",
                exc_info=True,
            )
            break

    return DownloadStatus.FailedDownload, None


def _load_config():
    """Load config"""
    app.load_config()


def _check_config() -> bool:
    """Check config"""
    print_meta(logger)
    try:
        _load_config()
        logger.add(
            os.path.join(app.log_file_path, "tdl.log"),
            rotation="10 MB",
            retention="10 days",
            level=app.log_level,
        )
    except Exception as e:
        logger.exception(f"load config error: {e}")
        return False

    return True


async def worker(client: pyrogram.client.Client):
    """Work for download task"""
    while app.is_running:
        try:
            item = await queue.get()
            message = item[0]
            node: TaskNode = item[1]

            if node.is_stop_transmission:
                continue

            if node.client:
                await download_task(node.client, message, node)
            else:
                await download_task(client, message, node)
        except Exception as e:
            logger.exception(f"{e}")


async def download_chat_task(
    client: pyrogram.Client,
    chat_download_config: ChatDownloadConfig,
    node: TaskNode,
):
    """Download all task"""
    if (getattr(chat_download_config, "startup_history_policy", "legacy_resume") == "explicit_only"
            and not (node.start_offset_id or node.end_offset_id)):
        # A management-created task never authorizes startup history, including
        # retries/limit-only scans, regardless of listener/plugin/runtime flags.
        chat_download_config.need_check = True
        node.is_running = True
        return
    current = _organizer_channel(node.chat_id)
    if not getattr(chat_download_config, "enabled", True) or (current is not None and not current.get("enabled", True)):
        chat_download_config.need_check = True
        node.is_running = True
        return
    if current is not None and current.get("listen") and not (node.start_offset_id or node.end_offset_id):
        chat_download_config.need_check = True
        node.is_running = True
        return
    if _organizer_plugin_for(node.chat_id):
        if _organizer_runtime is None:
            chat_download_config.need_check = True
            logger.warning("Organizer channel skipped: explicit runtime opt-in is disabled")
            return
        if not (node.start_offset_id or node.end_offset_id):
            chat_download_config.need_check = True
            logger.warning("Organizer backfill requires an explicit bounded message ID range")
            return
        channel = _organizer_channel(node.chat_id)
        if not channel:
            chat_download_config.need_check = True
            logger.warning("Organizer channel configuration is unavailable")
            return
        spec = {}
        if node.start_offset_id:
            spec["start_id"] = node.start_offset_id
        if node.end_offset_id:
            spec["end_id"] = node.end_offset_id
        if node.limit:
            spec["limit"] = node.limit
        await _organizer_runtime.enqueue_backfill(channel["id"], spec)
        chat_download_config.need_check = True
        node.is_running = True
        return
    messages_iter = get_chat_history_v2(
        client,
        node.chat_id,
        limit=node.limit,
        max_id=node.end_offset_id,
        offset_id=chat_download_config.last_read_message_id,
        reverse=True,
    )

    chat_download_config.node = node

    if chat_download_config.ids_to_retry:
        logger.info(f"{_t('Downloading files failed during last run')}...")
        skipped_messages: list = await client.get_messages(  # type: ignore
            chat_id=node.chat_id, message_ids=chat_download_config.ids_to_retry
        )

        for message in skipped_messages:
            await add_download_task(message, node)

    async for message in messages_iter:  # type: ignore
        meta_data = MetaData()

        caption = message.caption
        if caption:
            caption = validate_title(caption)
            app.set_caption_name(node.chat_id, message.media_group_id, caption)
            app.set_caption_entities(
                node.chat_id, message.media_group_id, message.caption_entities
            )
        else:
            caption = app.get_caption_name(node.chat_id, message.media_group_id)
        set_meta_data(meta_data, message, caption)

        if app.need_skip_message(chat_download_config, message.id):
            continue

        if app.exec_filter(chat_download_config, meta_data):
            await add_download_task(message, node)
        else:
            node.download_status[message.id] = DownloadStatus.SkipDownload
            if message.media_group_id:
                await upload_telegram_chat(
                    client,
                    node.upload_user,
                    app,
                    node,
                    message,
                    DownloadStatus.SkipDownload,
                )

    chat_download_config.need_check = True
    chat_download_config.total_task = node.total_task
    node.is_running = True


async def download_all_chat(client: pyrogram.Client):
    """Download All chat"""
    for key, value in app.chat_download_config.items():
        value.node = TaskNode(chat_id=key)
        try:
            await download_chat_task(client, value, value.node)
        except Exception as e:
            logger.warning(f"Download {key} error: {e}")
        finally:
            value.need_check = True


async def run_until_all_task_finish():
    """Normal download"""
    while True:
        finish: bool = True
        for _, value in app.chat_download_config.items():
            if not value.need_check or value.total_task != value.finish_task:
                finish = False

        organizer_active = _organizer_runtime is not None and _organizer_runtime.running
        if (not app.bot_token and finish and not organizer_active) or app.restart_program or app.restart_requested:
            break

        await asyncio.sleep(1)


def _exec_loop():
    """Exec loop"""

    app.loop.run_until_complete(run_until_all_task_finish())


async def _cancel_download_tasks(tasks):
    """Finish cancellation before closing the client or saving retry state."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _restart_process():
    """Replace Python in place: keep the PID and the container running."""
    logger.info("Restarting program to apply saved settings...")
    # Werkzeug retains an inheritable listener for its own reloader. Our
    # re-exec must close that descriptor, otherwise the new server cannot bind.
    listener = os.environ.pop("WERKZEUG_SERVER_FD", None)
    if listener is not None:
        os.set_inheritable(int(listener), False)
    sys.stdout.flush()
    sys.stderr.flush()
    # orig_argv also preserves interpreter flags such as -u and -m.
    original = getattr(sys, "orig_argv", [sys.executable] + sys.argv)
    os.execv(sys.executable, [sys.executable] + original[1:])


async def start_server(client: pyrogram.Client):
    """
    Start the server using the provided client.
    """
    await client.start()


async def stop_server(client: pyrogram.Client):
    """
    Stop the server using the provided client.
    """
    await client.stop()


def main():
    """Main function of the downloader."""
    global _organizer_runtime
    tasks = []
    _organizer_runtime = None
    client = HookClient(
        "media_downloader",
        api_id=app.api_id,
        api_hash=app.api_hash,
        proxy=app.proxy,
        workdir=app.session_file_path,
        start_timeout=app.start_timeout,
        no_updates=True,
    )
    try:
        app.pre_run()
        _organizer_runtime = _build_organizer_runtime(client)
        init_web(app, organizer_runtime=_organizer_runtime)

        set_max_concurrent_transmissions(client, app.max_concurrent_transmissions)

        app.loop.run_until_complete(start_server(client))
        if _organizer_runtime is not None:
            # The existing user session stays no_updates=True; runtime uses bounded history polling.
            app.loop.run_until_complete(_organizer_runtime.start())
        logger.success(_t("Successfully started (Press Ctrl+C to stop)"))

        tasks.append(app.loop.create_task(download_all_chat(client)))
        for _ in range(app.max_download_task):
            task = app.loop.create_task(worker(client))
            tasks.append(task)

        if app.bot_token:
            app.loop.run_until_complete(
                start_download_bot(app, client, add_download_task, download_chat_task)
            )
        _exec_loop()
    except KeyboardInterrupt:
        logger.info(_t("KeyboardInterrupt"))
    except Exception as e:
        logger.exception("{}", e)
    finally:
        app.is_running = False
        if _organizer_runtime is not None:
            # Stop organizer workers before the shared Telegram client is closed.
            app.loop.run_until_complete(_organizer_runtime.stop())
        if app.bot_token:
            app.loop.run_until_complete(stop_download_bot())
        app.loop.run_until_complete(_cancel_download_tasks(tasks))
        app.loop.run_until_complete(stop_server(client))
        logger.info(_t("Stopped!"))
        # check_for_updates(app.proxy)
        logger.info(f"{_t('update config')}......")
        app.update_config()
        logger.success(
            f"{_t('Updated last read message_id to config file')},"
            f"{_t('total download')} {app.total_download_task}, "
            f"{_t('total upload file')} "
            f"{app.cloud_drive_config.total_upload_success_file_count}"
        )


def _run_program():
    """Only an explicit one-shot UI request restarts after successful cleanup."""
    if _check_config():
        main()
        if app.restart_requested:
            _restart_process()


if __name__ == "__main__":
    _run_program()
