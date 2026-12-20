from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import stat as stat_module
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from threading import RLock

from ..core.errors import DuplicateImage, SummaryError
from ..core.images import MAX_DASHBOARD_IMAGE_PIXELS
from ..core.models import ImageInput, TaskState
from ..core.prompt_snapshot import redact_snapshot_text
from ..core.security import redact_debug, safe_component, safe_label

ALLOWED_MIME = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
LOCAL_PERSONA_PREFIX = "local:"
MAX_SUMMARY_CHARS = 1200
_LOCAL_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f-\x9f]')
_OUTPUT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,254}")
_OUTPUT_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_THUMB_DIR = ".reference_thumbnails"
_THUMB_HASH = re.compile(r"[0-9a-f]{64}")
_THUMB_LIMIT = 20
_THUMB_BYTES = 128 * 1024
_SCENE_DIRECTORY = "scene_images"
_SCENE_LOCK = RLock()  # Serialize scene writes across store instances in this process.
_SCENE_LIBRARY_BYTES = 8 * 1024 * 1024
_SCENE_IMAGE_BYTES = 32 * 1024 * 1024
_SCENE_ID = re.compile(r"[0-9a-f]{32}")
_SCENE_NAME = re.compile(r"([0-9a-f]{32})-([0-9a-f]{32})-([0-9a-f]{64})(\.(?:png|jpg|webp|gif))")
_SCENE_TEXT = {"name": 80, "prompt": 16000, "mode": 10, "ratio": 5, "style_override": 64, "main_persona_id": 256}
_SCENE_FIELDS = {*_SCENE_TEXT, "id", "companion_ids", "tags", "note", "candidate", "image"}
_DELIVERED_STATES = (TaskState.SUCCEEDED.value, TaskState.PARTIAL_SUCCESS.value)


def _directory_exists(path: Path) -> bool:
    """Reject symlinks, including a direct link to a sibling directory."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat_module.S_ISDIR(mode):
        raise NotADirectoryError(path.name)
    return True


def _regular_info(info: os.stat_result) -> bool:
    return stat_module.S_ISREG(info.st_mode) and info.st_nlink == 1


def _read_regular_at(directory_fd: int, filename: str, max_bytes: int | None = None) -> bytes:
    expected = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
    if not _regular_info(expected):
        raise FileNotFoundError(filename)
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(filename, flags, dir_fd=directory_fd), "rb") as stream:
        actual = os.fstat(stream.fileno())
        if not _regular_info(actual) or not _same_file(expected, actual):
            raise FileNotFoundError(filename)
        if max_bytes is None:
            return stream.read()
        if actual.st_size > max_bytes:
            raise OverflowError("参考图超过读取上限")
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise OverflowError("参考图超过读取上限")
        return data


def _same_file(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


@contextmanager
def _open_dir(name: str | Path, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _manifest_int(value: object) -> int:
    return value if type(value) is int and 0 <= value < 2**63 else 0


def _manifest_label(value: object) -> str:
    return safe_label(value, 64) if isinstance(value, str) else ""


def _atomic_bytes(target: Path, data: bytes) -> None:
    """Write a private same-directory temp and publish by one atomic replace."""
    temporary = None
    try:
        # Use a short fixed prefix; the destination basename can be near NAME_MAX.
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".imago-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_json(target: Path, value: dict) -> None:
    _atomic_bytes(target, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))

#: 本机别名密钥：文件名、长度（字节）、权限。密钥只用于把 Persona 原始 ID
#: 投影成不可枚举的观测别名（见 ``core.diagnostics.persona_alias``）。
#: **不入库、不进配置/schema、不进日志、不进 task.json**；部署/重载只换代码，
#: 数据目录不动 ⇒ 同一部署内别名跨重启保持一致，换机器则自然重生成（旧别名
#: 不再可关联，这是有意的：没有密钥的别名本来就不该跨部署解码）。
ALIAS_SECRET_FILENAME = "persona_alias.key"
ALIAS_SECRET_BYTES = 32
ALIAS_SECRET_MODE = 0o600
#: 可用密钥的最短**原始字节**数（与 ``core.diagnostics._PERSONA_ALIAS_KEY_MIN_BYTES``
#: 同值；短于它就当没有密钥，绝不拿弱口令当 HMAC key）。长度按原始字节算，
#: 不按 ``strip()`` 之后的长度算 —— 空白字节也是密钥的一部分。
ALIAS_SECRET_MIN_BYTES = 16

#: 图库三态 + 故障态。值域与 ``core.diagnostics.PERSONA_LIBRARY_*`` 逐字相同；
#: 这里只留字符串常量，避免 ``services`` 反向依赖 ``core.diagnostics``。
REFERENCE_STATUS_OK = "ok"
REFERENCE_STATUS_EMPTY = "empty"
REFERENCE_STATUS_MISSING = "missing"
REFERENCE_STATUS_ERROR = "error"


# ------------------------------------------------- 降级用「稳定身份文本」凭证
# 参考图被上游拒绝后，纯文字腿（B 腿）只能使用**进入降级前就已经校验过、且绑定
# 本任务与正确 Persona** 的静态身份文本。凭证在 ``_prepare`` 完成人格摘要解析时
# 写入一次，之后只读：缺失、过期（人格提示词变了）、错 Persona、跨任务复用一律
# 视为不可用 —— 既不猜、也不重新识图，宁可不降级（契约 §5.1）。
IDENTITY_SOURCE_CACHE = "cache"
IDENTITY_SOURCE_GENERATED = "generated"
IDENTITY_KINDS = (IDENTITY_SOURCE_CACHE, IDENTITY_SOURCE_GENERATED)


def prompt_digest(prompt: str) -> str:
    """人格提示词的稳定摘要：判定身份文本是否还属于"这个人格这一版设定"。"""
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


def character_identity(
    *,
    task_id: str,
    persona_id: str,
    persona_prompt: str,
    summary: str,
    source: str,
    verified: bool = True,
) -> dict[str, str | bool] | None:
    """构造降级用身份凭证；无法判定"已验证"时返回 ``None``（宁可不降级）。

    ``verified=False`` 用来表达"摘要来自缓存但与当前人格提示词不匹配"这类**过期**
    状态：文本仍可用于本轮正常构图，但**不足以**支撑纯文字重画。
    """
    text = " ".join(str(summary or "").split())
    if not text or not verified or not str(persona_id or "").strip():
        return None
    if str(source or "") not in IDENTITY_KINDS:
        return None
    return {
        "task_id": str(task_id or ""),
        "persona_id": str(persona_id or ""),
        "prompt_digest": prompt_digest(persona_prompt),
        "source": str(source),
        "verified": True,
        "text": text,
    }


def verified_identity_text(task: object) -> str:
    """取本任务**当前仍有效**的静态身份文本；任一条不成立就返回空串。

    四道门：凭证存在且 ``verified``、属于本任务、属于本 Persona、人格提示词摘要
    仍然一致（没被改过/换过）。所有门都是纯比较，**不产生任何模型调用**。
    """
    runtime = getattr(task, "runtime", None)
    if not isinstance(runtime, dict):
        return ""
    identity = runtime.get("character_identity")
    if not isinstance(identity, dict):
        return ""
    if identity.get("verified") is not True:
        return ""
    if str(identity.get("task_id") or "") != str(getattr(task, "id", "") or ""):
        return ""
    if str(identity.get("persona_id") or "") != str(getattr(task, "persona_id", "") or ""):
        return ""
    if str(identity.get("source") or "") not in IDENTITY_KINDS:
        return ""
    if str(identity.get("prompt_digest") or "") != prompt_digest(getattr(task, "persona_prompt", "")):
        return ""
    return " ".join(str(identity.get("text") or "").split())


class PersonaReferenceError(RuntimeError):
    """Persona 图库无法**安全**枚举或读取。

    与"空库"必须分开：空库是正常状态（继续只发显式图或只用 prompt），读取失败
    必须让任务安全失败（0 provider calls），不许静默伪装成"这个人格没有参考图"。
    异常文本只放稳定原因码，不含 Persona ID、文件名、目录或本地路径。
    """

    def __init__(self, reason: str, status: str = REFERENCE_STATUS_ERROR):
        self.reason = str(reason or "unknown")
        self.status = str(status or REFERENCE_STATUS_ERROR)
        super().__init__(f"Persona 参考图读取失败（reason={self.reason}）")


@dataclass(frozen=True, slots=True)
class ReferenceScan:
    """一次图库扫描的结果：状态位 + 可用条目 + 被跳过的条目数。"""

    status: str
    entries: tuple[dict, ...] = ()
    skipped: int = 0
    reason: str = ""

    @property
    def pool(self) -> int:
        #: 可读参考图张数（**不是**任何节点实际发出去的张数）。
        return len(self.entries)


_REFERENCE_METADATA = "reference_metadata"
_METADATA_LIMIT = 8192
_METADATA_FIELDS = {"tags", "note", "pinned"}
_UNSAFE_METADATA = re.compile(
    r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]"
    r"|://|data:|base64,|(?:^|\s)(?:/|[a-z]:\\)|\bsk-[a-z0-9_-]{8,}", re.I
)


def reference_patch(value: dict) -> dict:
    """Use the same conservative schema for edits, vision suggestions and disk reads."""
    def text(item: object, limit: int) -> str:
        if not isinstance(item, str) or len(item) > limit or _UNSAFE_METADATA.search(item):
            raise ValueError("参考图文字格式无效或过长")
        item = " ".join(item.split())
        if redact_debug(item) != item or redact_snapshot_text(item, ()) != item:
            raise ValueError("参考图文字中不能包含凭据、链接、路径或图片数据")
        return item

    if not isinstance(value, dict) or not value or value.keys() - _METADATA_FIELDS:
        raise ValueError("请仅更新参考图的置顶、标签或备注")
    result = {}
    if "pinned" in value:
        if type(value["pinned"]) is not bool:
            raise ValueError("置顶必须为布尔值")
        result["pinned"] = value["pinned"]
    if "tags" in value:
        tags = value["tags"]
        if not isinstance(tags, list) or len(tags) > 12:
            raise ValueError("最多填写 12 个标签")
        result["tags"] = list(dict.fromkeys(text(tag, 24) for tag in tags))
        if "" in result["tags"]:
            raise ValueError("标签不能为空")
    if "note" in value:
        result["note"] = text(value["note"], 160)
    return result


def _metadata_name(filename: str) -> str:
    # Keep arbitrary legacy basenames (including NAME_MAX) out of sidecar paths.
    return hashlib.sha256(os.fsencode(filename)).hexdigest() + ".json"


def _asset_version(info: os.stat_result) -> tuple[int, ...]:
    if not _regular_info(info):
        raise FileNotFoundError("参考图不是独立普通文件")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _metadata_info(fd: int | None, name: str) -> os.stat_result | None:
    if fd is None:
        return None
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not _regular_info(info):
        raise ValueError("无效的参考图元数据文件")
    return info


def _read_metadata(fd: int | None, filename: str) -> tuple[dict, tuple[int, ...] | None]:
    name = _metadata_name(filename)
    info = _metadata_info(fd, name)
    if info is None:
        return {"pinned": False, "tags": [], "note": ""}, None
    raw = _read_regular_at(fd, name, _METADATA_LIMIT)
    fields = reference_patch(json.loads(raw))
    if fields.keys() != _METADATA_FIELDS:
        raise ValueError("参考图元数据不完整")
    return fields, _asset_version(info)


def _write_metadata(fd: int, filename: str, fields: dict) -> None:
    # Keep the same directory handle from validation through atomic publication.
    name = _metadata_name(filename)
    temporary = ".imago-" + secrets.token_hex(16)
    handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(json.dumps(fields, ensure_ascii=False).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=fd)
        except OSError:
            pass
        raise


class PersonaStore:
    def __init__(
        self,
        root: Path,
        max_upload_bytes: int | Callable[[], int] = 20 * 1024 * 1024,
    ):
        self.root = root
        self.summaries = root / "summaries.json"
        self.settings = root / "settings.json"
        self.scene_presets = root / "scene_presets.json"
        self.references = root / "persona_references"
        self.local_personas = root / "local_personas"
        self.task_cache = root / "task_cache"
        self._max_upload_bytes = max_upload_bytes
        self._alias_secret: bytes | None = None
        self._write_lock = RLock()
        self.finished_revision = 0
        self.finished_pending: set[str] = set()
        self.finished_sent: dict[str, int] | None = None

    def _make_root(self) -> None:
        if not _directory_exists(self.root):
            self.root.mkdir(parents=True, exist_ok=True)
        _directory_exists(self.root)

    @staticmethod
    def _scene_row(preset_id: str, row: dict) -> dict:
        # Project old text-only rows in memory; never migrate on a read or infer consent.
        if (not _SCENE_ID.fullmatch(preset_id) or not isinstance(row, dict)
                or row.keys() - _SCENE_FIELDS or row.get("id", preset_id) != preset_id):
            raise ValueError("无效的场景预设")
        item = {"id": preset_id, "prompt": "", "ratio": "", "style_override": "", "main_persona_id": "",
                "companion_ids": [], "tags": [], "note": "", "candidate": False, "image": "", **row}
        if (any(not isinstance(item.get(k), str) or len(item[k]) > n for k, n in _SCENE_TEXT.items())
                or not item["name"].strip() or item["mode"] not in ("t2i", "i2i", "persona")
                or not isinstance(item["companion_ids"], list)
                or any(not isinstance(c, str) or len(c) > 256 for c in item["companion_ids"])
                or type(item["candidate"]) is not bool or not isinstance(item["image"], str)):
            raise ValueError("无效的场景预设字段")
        if item["image"]:
            match = _SCENE_NAME.fullmatch(item["image"])
            if not match or match[1] != preset_id:
                raise ValueError("场景图不属于此预设")
        elif not item["prompt"].strip():
            raise ValueError("请填写提示词或上传场景图")
        item.update(reference_patch({"tags": item["tags"], "note": item["note"]}))
        return item

    def _load_scene_presets(self) -> dict:
        try:
            with _open_dir(self.root) as fd:
                raw = _read_regular_at(fd, self.scene_presets.name, _SCENE_LIBRARY_BYTES)
        except FileNotFoundError:
            # Missing library starts empty; do not treat a nonregular file as absence.
            if self.scene_presets.is_symlink() or self.scene_presets.exists():
                raise ValueError("无效的场景预设库文件") from None
            return {}
        try:
            presets = json.loads(raw)
        except RecursionError:
            raise ValueError("无效的场景预设库") from None
        if not isinstance(presets, dict) or len(presets) > 100:
            raise ValueError("无效的场景预设库")
        return {key: self._scene_row(key, row) for key, row in presets.items()}

    def list_scene_presets(self) -> list[dict]:
        with _SCENE_LOCK:
            return list(reversed(self._load_scene_presets().values()))

    @contextmanager
    def _scene_directory(self, *, create: bool = False) -> Iterator[int]:
        with _open_dir(self.root) as root_fd:
            if create:
                try:
                    os.mkdir(_SCENE_DIRECTORY, mode=0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
            with _open_dir(_SCENE_DIRECTORY, root_fd) as images:
                yield images

    @staticmethod
    def _scene_digest(prefix: str, data: bytes) -> str:
        # Bind bytes to this row and upload, without exposing a stable cross-library fingerprint.
        digest = hashlib.sha256(prefix.encode("ascii"))
        digest.update(data)
        return digest.hexdigest()

    def _read_scene_file(self, item: dict, max_bytes: int) -> ImageInput:
        name = item["image"]
        if not name:
            raise ValueError("预设没有场景图")
        match = _SCENE_NAME.fullmatch(name)  # Checked against the row ID by _scene_row.
        with self._scene_directory() as fd:
            data = _read_regular_at(fd, name, min(max_bytes, self.max_upload_bytes, _SCENE_IMAGE_BYTES))
        if not data or self._scene_digest(f"{match[1]}-{match[2]}{match[4]}", data) != match[3]:
            raise ValueError("场景图已变更")
        mime = next(mime for mime, ext in ALLOWED_MIME.items() if ext == match[4])
        return ImageInput(data, mime, "scene" + match[4])

    def read_scene_image(self, preset: dict, *, max_bytes: int) -> ImageInput:
        """Read only the exact listed row, never a replacement or a client-selected filename."""
        with _SCENE_LOCK:
            if not isinstance(preset, dict) or not isinstance(preset.get("id"), str):
                raise ValueError("无效的场景预设")
            item = self._load_scene_presets()[preset["id"]]
            if preset != item:
                raise ValueError("场景预设已变更")
            return self._read_scene_file(item, max_bytes)

    def _scene_version(self, item: dict) -> tuple:
        # Comparing fields alone misses edit-then-clear while vision is in flight.
        with self._scene_directory() as fd:
            image = os.stat(item["image"], dir_fd=fd, follow_symlinks=False)
        return _asset_version(self.scene_presets.lstat()), _asset_version(image)

    def scene_image_snapshot(self, preset_id: str, *, max_bytes: int, untagged: bool = False) -> tuple | None:
        with _SCENE_LOCK:
            item = self._load_scene_presets()[preset_id]
            if untagged and (not item["image"] or item["tags"] or item["note"]):
                return None
            if not item["image"]:
                raise ValueError("预设没有场景图")
            version = self._scene_version(item)
            image = self._read_scene_file(item, max_bytes)
            if version != self._scene_version(item):
                raise ValueError("场景图已变更")
            return item, image, version

    def tag_scene_preset(self, item: dict, version: tuple, changes: dict) -> dict | None:
        with _SCENE_LOCK:
            presets = self._load_scene_presets()
            key = item["id"]
            if (presets.get(key) != item or not item["image"] or item["tags"] or item["note"]
                    or self._scene_version(item) != version):
                return None
            if changes.keys() != {"tags", "note"}:
                raise ValueError("无效的场景图标注")
            presets[key] = {**item, **reference_patch(changes)}
            self._write_scene_index(presets)
            return presets[key]

    def _write_scene_index(self, presets: dict) -> None:
        if len(json.dumps(presets, ensure_ascii=False, indent=2).encode()) > _SCENE_LIBRARY_BYTES:
            raise OverflowError("预设库已满")
        _atomic_json(self.scene_presets, presets)

    def _publish_scene(self, before: dict, after: dict, old: str, new: str = "", upload: ImageInput | None = None) -> None:
        # A unique immutable file becomes visible only at the atomic JSON commit. Never
        # truncate the current image, even on failure or a same-content replacement.
        self._make_root()
        if old == new:
            self._write_scene_index(after)
            return
        # A lost image must not permanently prevent repair or removal of its preset.
        if upload is None and not _directory_exists(self.root / _SCENE_DIRECTORY):
            self._write_scene_index(after)
            return
        with self._scene_directory(create=upload is not None) as fd:
            if old:
                try:
                    info = os.stat(old, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    old = ""
                else:
                    _asset_version(info)
            if upload is not None:
                handle = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                if upload is not None:
                    with os.fdopen(handle, "wb") as stream:
                        stream.write(upload.data)
                        stream.flush()
                        os.fsync(stream.fileno())
                self._write_scene_index(after)
            except BaseException:
                if upload is not None:
                    os.unlink(new, dir_fd=fd)
                raise
            if old:
                try:
                    os.unlink(old, dir_fd=fd)
                except OSError:
                    # Keep a referenced image intact if cleanup fails. Never remove the new
                    # file until publication of the original index has succeeded.
                    _atomic_json(self.scene_presets, before)
                    if upload is not None:
                        os.unlink(new, dir_fd=fd)
                    raise

    def save_scene_preset(self, preset_id: str, fields: dict) -> dict:
        with _SCENE_LOCK:
            before = self._load_scene_presets()
            presets = before.copy()
            if preset_id:
                previous = presets.pop(preset_id)
            else:
                if len(presets) >= 100:
                    raise OverflowError("预设库已满")
                preset_id = secrets.token_hex(16)
                previous = {}
            old = previous.get("image", "")
            fields = fields.copy()
            if fields.pop("image", old) != old:
                raise ValueError("不能指定场景图文件")
            new = old if "scene_image" not in fields else ""
            upload = fields.pop("scene_image", None)
            if upload is not None:
                if (not isinstance(upload, ImageInput) or upload.mime_type not in ALLOWED_MIME
                        or not upload.data or len(upload.data) > min(self.max_upload_bytes, _SCENE_IMAGE_BYTES)):
                    raise ValueError("无效的场景图")
                ext = ALLOWED_MIME[upload.mime_type]
                prefix = f"{preset_id}-{secrets.token_hex(16)}"
                new = f"{prefix}-{self._scene_digest(prefix + ext, upload.data)}{ext}"
            item = self._scene_row(preset_id, {**previous, **fields, "image": new})
            presets[preset_id] = item
            self._publish_scene(before, presets, old, new, upload)
            return item

    def delete_scene_preset(self, preset_id: str) -> None:
        with _SCENE_LOCK:
            before = self._load_scene_presets()
            presets = before.copy()
            item = presets.pop(preset_id)
            self._publish_scene(before, presets, item["image"])

    @staticmethod
    def _local_name(name: str) -> str:
        text = name.strip() if isinstance(name, str) else ""
        if not text:
            raise ValueError("角色名不能为空")
        if len(text) > 60:
            raise ValueError("角色名不能超过 60 字")
        if (
            _LOCAL_UNSAFE_NAME.search(text)
            or text.startswith(".") or text.endswith(".")
            or " ".join(text.split()) != text
            or re.match(r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", text)
        ):
            raise ValueError("角色名包含不允许的字符、点或空白")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("角色名不是有效的 Unicode 文本") from error
        return text

    @classmethod
    def local_persona_id(cls, name: str) -> str:
        """Map a visible name to a reserved storage ID, without I/O."""
        return LOCAL_PERSONA_PREFIX + cls._local_name(name)

    def _local_dir(self, persona_id: str) -> Path:
        name = self._local_name(persona_id.removeprefix(LOCAL_PERSONA_PREFIX))
        if self.local_persona_id(name) != persona_id:
            raise ValueError("本地角色 ID 不安全")
        return self.local_personas / name

    def _local_exists(self, directory: Path) -> bool:
        return all(_directory_exists(path) for path in (self.root, self.local_personas, directory))

    def list_local_names(self) -> list[str]:
        """List explicitly created local personas, never host pools or symlinks."""
        if not all(_directory_exists(path) for path in (self.root, self.local_personas)):
            return []
        names = []
        for path in self.local_personas.iterdir():
            try:
                if self._local_name(path.name) == path.name and _directory_exists(path):
                    names.append(path.name)
            except (ValueError, NotADirectoryError):
                continue
        return sorted(names)

    def create_local_persona(self, name: str) -> dict[str, str | bool]:
        """Create an empty local persona, idempotently; host-name checks belong to the caller."""
        directory = self._local_dir(self.local_persona_id(name))
        with self._write_lock:
            self._make_root()
            if not _directory_exists(self.local_personas):
                self.local_personas.mkdir(exist_ok=True)
            _directory_exists(self.local_personas)
            try:
                directory.mkdir()
                created = True
            except FileExistsError:
                if not _directory_exists(directory):
                    raise
                created = False
        return {"persona_id": directory.name, "created": created}

    def delete_local_persona(self, name: str) -> None:
        """Atomically remove a persona (including its refs and summary) from the live namespace."""
        directory = self._local_dir(self.local_persona_id(name))
        with self._write_lock:
            if not self._local_exists(directory):
                raise FileNotFoundError(directory.name)
            # If its summary is damaged, save the original bytes and abort; do not erase evidence.
            self._load_summaries(directory / "summaries.json")
            tombstone = self.local_personas / f".deleted-{secrets.token_hex(16)}"
            directory.rename(tombstone)
            shutil.rmtree(tombstone)

    @property
    def max_upload_bytes(self) -> int:
        value = self._max_upload_bytes() if callable(self._max_upload_bytes) else self._max_upload_bytes
        return max(1, int(value))

    @staticmethod
    def _task_id(task_id: str) -> str:
        value = str(task_id).strip().lower()
        if not re.fullmatch(r"[0-9a-f]{16,64}", value):
            raise ValueError("任务 ID 不安全")
        return value

    def task_dir(self, task_id: str) -> Path:
        directory = self.task_cache / self._task_id(task_id)
        for path in (self.root, self.task_cache, directory):
            if not _directory_exists(path):
                break
        return directory

    def _task_subdir(self, task_id: str, name: str) -> Path:
        path = self.task_dir(task_id) / name
        if not _directory_exists(path):
            path.mkdir(parents=True, exist_ok=True)
        _directory_exists(path)
        return path

    def task_output_dir(self, task_id: str) -> Path:
        return self._task_subdir(task_id, "outputs")

    def update_task_manifest(self, task_id: str, **fields) -> dict:
        with self._write_lock:
            directory = self.task_dir(task_id)
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / "task.json"
            try:
                if not _regular_info(target.lstat()):
                    raise ValueError("任务清单不是普通文件")
                value = json.loads(target.read_text("utf-8"))
                value = value if isinstance(value, dict) else {}
            except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
                value = {}
            value.setdefault("created_at", int(time.time()))
            value.update(fields)
            value["task_id"] = self._task_id(task_id)
            value["updated_at"] = int(time.time())
            _atomic_json(target, value)
            return value

    def persist_task_inputs(self, task_id: str, images) -> list[dict]:
        directory = self._task_subdir(task_id, "inputs")
        records = []
        suffixes = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
        for index, image in enumerate(images, start=1):
            digest = hashlib.sha256(image.data).hexdigest()
            suffix = suffixes.get(image.mime_type, ".bin")
            filename = f"{index:02d}_{digest[:16]}{suffix}"
            _atomic_bytes(directory / filename, image.data)
            records.append({"file": filename, "mime_type": image.mime_type, "size": len(image.data), "sha256": digest})
        self.update_task_manifest(task_id, inputs=records, input_count=len(records), input_bytes=sum(item["size"] for item in records))
        return records

    def record_task_outputs(self, task_id: str, paths: list[Path]) -> list[dict]:
        directory = self.task_dir(task_id) / "outputs"
        records = []
        names: set[str] = set()
        if _directory_exists(directory):
            for path in paths:
                name = path.name
                if not self._valid_output_name(name) or name in names or path.absolute() != (directory / name).absolute():
                    continue
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if _regular_info(info) and info.st_size > 0:
                    records.append({"file": name, "size": info.st_size})
                    names.add(name)
        self.update_task_manifest(task_id, outputs=records, output_count=len(records), output_bytes=sum(item["size"] for item in records))
        return records

    @staticmethod
    def _valid_output_name(name: object) -> bool:
        return isinstance(name, str) and bool(_OUTPUT_NAME.fullmatch(name)) and Path(name).suffix.lower() in _OUTPUT_SUFFIXES

    @staticmethod
    def _read_task_manifest(task_fd: int, task_id: str) -> dict:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open("task.json", flags, dir_fd=task_fd), "rb") as stream:
            if not _regular_info(os.fstat(stream.fileno())):
                raise ValueError("任务清单不是普通文件")
            raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("任务清单过大")
            value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict) or value.get("task_id") != task_id:
            raise ValueError("任务清单 ID 不匹配")
        return value

    @classmethod
    def _delivered_outputs(cls, manifest: dict) -> Iterator[tuple[str, int]]:
        delivery = manifest.get("playground_delivery" if manifest.get("kind") == "playground" else "image_delivery")
        if (
            manifest.get("state") not in _DELIVERED_STATES
            or not isinstance(delivery, dict)
            or delivery.get("attempted") is not True
            or delivery.get("success") is not True
        ):
            return
        outputs = manifest.get("outputs")
        if not isinstance(outputs, list):
            return
        # v1.7.1 only recorded batch delivery. New tasks also record the
        # exact post-decoration subset acknowledged by the adapter.
        accepted = manifest.get("accepted_products")
        seen: set[str] = set()
        for item in outputs:
            if not isinstance(item, dict):
                continue
            name, size = item.get("file"), _manifest_int(item.get("size"))
            if (cls._valid_output_name(name) and size > 0 and name not in seen
                    and (accepted is None or isinstance(accepted, dict) and name in accepted)):
                seen.add(name)
                yield name, size

    @staticmethod
    def _output_info(output_fd: int, filename: str, size: int) -> os.stat_result:
        info = os.stat(filename, dir_fd=output_fd, follow_symlinks=False)
        if not _regular_info(info) or info.st_size != size:
            raise FileNotFoundError(filename)
        return info

    @contextmanager
    def _open_task_output(self, task_id: str, filename: str, *, max_bytes: int | None = None):
        task_id = self._task_id(task_id)
        if not self._valid_output_name(filename):
            raise ValueError("文件名不安全")
        with ExitStack() as stack:
            try:
                root_fd = stack.enter_context(_open_dir(self.root))
                cache_fd = stack.enter_context(_open_dir(self.task_cache.name, root_fd))
                task_fd = stack.enter_context(_open_dir(task_id, cache_fd))
                manifest = self._read_task_manifest(task_fd, task_id)
                size = next((size for name, size in self._delivered_outputs(manifest) if name == filename), 0)
                if not size:
                    raise FileNotFoundError(filename)
                output_fd = stack.enter_context(_open_dir("outputs", task_fd))
                expected = self._output_info(output_fd, filename, size)
                if max_bytes is not None and size > max_bytes:
                    raise OverflowError("任务图片超过读取上限")
                flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
                stream = stack.enter_context(os.fdopen(os.open(filename, flags, dir_fd=output_fd), "rb"))
                actual = os.fstat(stream.fileno())
                if not _regular_info(actual) or actual.st_size != size or not _same_file(expected, actual):
                    raise FileNotFoundError(filename)
            except (OSError, ValueError, RecursionError) as error:
                raise FileNotFoundError(filename) from error
            yield stream, size, manifest

    def task_output_file(self, task_id: str, filename: str) -> Path:
        """Validate a delivered, manifest-listed image without creating any paths.

        For serving bytes use ``read_task_output`` so checks and read share the same file descriptor.
        """
        with self._open_task_output(task_id, filename):
            return self.task_cache / self._task_id(task_id) / "outputs" / filename

    def read_task_output(self, task_id: str, filename: str, *, max_bytes: int | None = None) -> bytes:
        with self._open_task_output(task_id, filename, max_bytes=max_bytes) as (stream, size, manifest):
            data = stream.read(size + 1)
            accepted = manifest.get("accepted_products")
            if len(data) != size or (accepted is not None and hashlib.sha256(data).hexdigest() != accepted[filename]):
                raise FileNotFoundError(filename)
            return data

    def gallery_source(self, task_id: str, filename: str, max_bytes: int) -> tuple[dict, bytes]:
        """Copy one confirmed delivery and its cast while cache pruning is excluded."""
        with self._write_lock:
            data = self.read_task_output(task_id, filename, max_bytes=max_bytes)
            with _open_dir(self.task_dir(task_id)) as fd:
                return self._read_task_manifest(fd, self._task_id(task_id)), data

    def read_staged_task_output(self, task_id: str, filename: str, *, max_bytes: int) -> bytes:
        """Internal delivery validation of server-written files before final manifest commit."""
        task_id = self._task_id(task_id)
        if not self._valid_output_name(filename):
            raise ValueError("文件名不安全")
        with _open_dir(self.root) as root_fd, _open_dir(self.task_cache.name, root_fd) as cache_fd:
            with _open_dir(task_id, cache_fd) as task_fd, _open_dir("outputs", task_fd) as output_fd:
                return _read_regular_at(output_fd, filename, max_bytes)

    @staticmethod
    def _encode_reference_thumbnail(data: bytes) -> bytes:
        from PIL import Image, ImageOps

        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP", "GIF", "BMP", "AVIF"]) as source:
            if source.width * source.height > MAX_DASHBOARD_IMAGE_PIXELS:
                raise OverflowError("reference preview is too large")
            image = ImageOps.exif_transpose(source)
            image.thumbnail((280, 280), Image.Resampling.LANCZOS)
            # Create a fresh RGB raster rather than carrying any EXIF, ICC or comment metadata.
            canvas = Image.new("RGB", image.size, "white")
            rgba = image.convert("RGBA")
            canvas.paste(rgba, mask=rgba.getchannel("A"))
            buffer = BytesIO()
            canvas.save(buffer, format="JPEG", quality=58)
            result = buffer.getvalue()
            if len(result) > _THUMB_BYTES:
                raise OverflowError("reference preview is too large")
            return result

    @staticmethod
    def _thumbnail_records(manifest):
        records = manifest.get("reference_thumbnails")
        if isinstance(records, list):
            for pos, item in enumerate(records[:_THUMB_LIMIT], 1):
                if not isinstance(item, dict):
                    continue
                digest, source = item.get("sha256"), item.get("source")
                if isinstance(digest, str) and _THUMB_HASH.fullmatch(digest) and source in ("external", "persona", "identity", "outfit", "scene"):
                    yield digest, source, _manifest_int(item.get("position")) or pos

    def task_diagnostics(self, task, fields: dict) -> None:
        runtime = task.runtime
        references, explicit_count = runtime.get("outbound_references", ((), 0))
        assignment = runtime.get("outbound_assignment", {})
        code, message = "", ""
        if task.state.value not in _DELIVERED_STATES:
            generic = {
                "timed_out": "任务超过总时间预算。", "cancelled": "任务已取消。",
                "delivery_failed": "绘图结果无法投递。", "no_output": "未获得可用成品图。",
                "failed": "绘图任务未完成，请检查节点设置和任务阶段。",
            }
            if task.state.value in generic:
                code, message = (runtime.get("attempt_failure") if task.state in (TaskState.FAILED, TaskState.NO_OUTPUT)
                                 and not runtime.get("succeeded") else None) or (task.state.value, generic[task.state.value])
        if runtime.get("review_block") and task.state == TaskState.NO_OUTPUT:
            code, message = runtime["review_block"]
        from ..core.smart_params import replay_parameters
        from .finished_library import cast_aliases
        fields['cast_aliases'] = cast_aliases(task, self)
        fields['finished_hit'] = bool(runtime.get('finished_hit'))
        playground = task.kind == "playground"
        replay = {
            "mode": runtime.get("playground_mode") if playground else "i2i" if explicit_count else "t2i",
            "prompt": runtime.get("outbound_original", ""),
            **replay_parameters(task),
            "style_override": runtime.get("playground_style" if playground else "requested_style", "") or "",
            "main_persona_id": runtime.get("playground_main", "") if playground else "",
            "companion_ids": list(runtime.get("playground_companions", ())) if playground else [],
            "node_id": runtime.get("playground_node_requested", "") if playground else "",
            "use_optimizer": bool(runtime.get("playground_optimizer" if playground else "optimizer_in_use")),
            "use_baidu": bool(runtime.get("playground_baidu") if playground else runtime.get("enhance") or runtime.get("upscale")),
            "partial": not playground,
        }
        # Keep the validated panel replay identifiers only after the snapshot cleaner
        # (short legitimate ids and custom style text are allowed, credentials are not).
        secret_values = runtime.get("diagnostic_secrets", ())
        from ..core.prompt_snapshot import redact_snapshot_text
        for field in ("style_override", "main_persona_id", "node_id"):
            replay[field] = redact_snapshot_text(str(replay[field] or ""), secret_values, identifier=True)
        replay["companion_ids"] = [redact_snapshot_text(item, secret_values, identifier=True) for item in replay["companion_ids"]]
        with self._write_lock:
            items = []
            if references:
                self.task_dir(task.id).mkdir(parents=True, exist_ok=True)
                directory = self.task_cache / _THUMB_DIR
                if not _directory_exists(directory):
                    directory.mkdir(mode=0o700)
                with _open_dir(directory) as fd:
                    for index, reference in enumerate(references[:_THUMB_LIMIT]):
                        digest = hashlib.sha256(reference.data).hexdigest()
                        name = digest + ".jpg"
                        try:
                            _read_regular_at(fd, name, _THUMB_BYTES)
                        except FileNotFoundError:
                            try:
                                data = self._encode_reference_thumbnail(reference.data)
                                _atomic_bytes(directory / name, data)
                            except (ImportError, OSError, OverflowError, ValueError, SyntaxError, EOFError):
                                continue
                        except (OSError, OverflowError):
                            continue
                        source = next((row["kind"] for row in assignment.get("reference_buckets", ())
                                       if row["first"] <= index + 1 <= row["last"]),
                                      "external" if index < explicit_count else "persona")
                        items.append({"sha256": digest, "source": source, "position": index + 1})
            # Keep prompt-heavy diagnostics out of the 1 MiB list manifest. Publish
            # them first and reference only a complete, private, task-local file.
            timeline = runtime.get("timeline")
            if timeline:
                directory = self.task_dir(task.id)
                directory.mkdir(parents=True, exist_ok=True)
                _atomic_json(directory / "timeline.json", {"task_id": task.id, "timeline": timeline})
            self.update_task_manifest(task.id, **fields, error_code=code, error_message=message,
                                      has_timeline=bool(timeline),
                                      reference_decision=runtime.get("outbound_decision", {}),
                                      outbound_prompt=runtime.get("outbound_prompt", ""),
                                      reference_count=len(references), reference_thumbnails=items, replay=replay, **assignment)

    def task_detail(self, task_id: str, *, registry: dict[str, str] | None = None) -> dict:
        task_id = self._task_id(task_id)
        with self._write_lock, _open_dir(self.root) as root_fd, _open_dir(self.task_cache.name, root_fd) as cache_fd:
            with _open_dir(task_id, cache_fd) as task_fd:
                manifest = self._read_task_manifest(task_fd, task_id)
                timeline = []
                if manifest.get("has_timeline") is True:
                    try:
                        record = json.loads(_read_regular_at(task_fd, "timeline.json", 16 * 1024 * 1024))
                        if isinstance(record, dict) and record.get("task_id") == task_id and isinstance(record.get("timeline"), list):
                            timeline = record["timeline"]
                    except (OSError, OverflowError, ValueError, RecursionError):
                        pass  # Losing optional diagnostics must not hide the task.
            items = []
            try:
                with _open_dir(_THUMB_DIR, cache_fd) as fd:
                    for digest, source, pos in self._thumbnail_records(manifest):
                        try:
                            data = _read_regular_at(fd, digest + ".jpg", _THUMB_BYTES)
                        except (OSError, OverflowError):
                            continue
                        if data.startswith(b"\xff\xd8\xff"):
                            items.append({"sha256": digest, "source": source, "position": pos, "mime_type": "image/jpeg",
                                          "data_url": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")})
            except OSError:
                pass
        replay = manifest.get("replay")
        if not isinstance(replay, dict):
            mode = manifest.get("playground_mode")
            replay = {"mode": mode if mode in ("t2i", "i2i", "persona") else "t2i",
                      "prompt": str(manifest.get("final_prompt") or "")[:16000], "partial": True}
        if registry is not None and manifest.get('kind') == 'persona':
            from .finished_library import resolve_cast
            try:
                cast = resolve_cast(manifest, registry, self)
            except (ValueError, TypeError, AttributeError, KeyError):
                cast = None
            if cast:
                names, _ = cast
                replay.update(mode='persona', main_persona_id=names[0], companion_ids=names[1:])
        from .reference_selection import public_decision
        return {"task_id": task_id, "error_code": _manifest_label(manifest.get("error_code")),
                "finished_hit": manifest.get("finished_hit") is True,
                "state": _manifest_label(manifest.get("state")), "stage": _manifest_label(manifest.get("stage")),
                "parameter_decision": manifest.get("parameter_decision", {}),
                "timeline": timeline, "live": False, "review_warning": manifest.get("review_warning") is True,
                "elapsed_seconds": _manifest_int(manifest["elapsed_ms"]) / 1000 if "elapsed_ms" in manifest else None,
                "fallback_reason": str(manifest.get("fallback_reason") or "")[:256],
                "reference_decision": public_decision(manifest.get("reference_decision")),
                "collage": manifest.get("collage", {}),
                "reference_buckets": manifest.get("reference_buckets", []),
                "reference_relation": str(manifest.get("reference_relation") or "")[:64000],
                "error_message": str(manifest.get("error_message") or "")[:512],
                "outbound_prompt": str(manifest.get("outbound_prompt", manifest.get("final_prompt", "")) or "")[:64000],
                "reference_count": _manifest_int(manifest.get("reference_count")),
                "reference_thumbnails": items, "replay": replay}

    def list_tasks(self, limit: int = 30) -> list[dict]:
        """Project recent manifests; only confirmed delivered files contribute output fields."""
        try:
            limit = max(1, min(200, int(limit)))
        except (TypeError, ValueError, OverflowError):
            limit = 30
        items: list[dict] = []
        try:
            with _open_dir(self.root) as root_fd, _open_dir(self.task_cache.name, root_fd) as cache_fd:
                for task_id in os.listdir(cache_fd):
                    if not re.fullmatch(r"[0-9a-f]{16,64}", task_id):
                        continue
                    try:
                        with _open_dir(task_id, cache_fd) as task_fd:
                            manifest = self._read_task_manifest(task_fd, task_id)
                            outputs = []
                            recorded = list(self._delivered_outputs(manifest))
                            if recorded:
                                try:
                                    with _open_dir("outputs", task_fd) as output_fd:
                                        for name, size in recorded:
                                            try:
                                                self._output_info(output_fd, name, size)
                                            except OSError:
                                                continue
                                            outputs.append((name, size))
                                except OSError:
                                    pass
                    except (OSError, ValueError, RecursionError):
                        continue
                    errors = manifest.get("errors")
                    # Upstream exposes allocation labels, which may be raw persona names.
                    # Keep the response field, but never export those labels from this projection.
                    items.append({
                        "task_id": task_id,
                        "kind": _manifest_label(manifest.get("kind")),
                        "finished_hit": manifest.get("finished_hit") is True,
                        "live": False, "review_warning": manifest.get("review_warning") is True,
                        "elapsed_seconds": _manifest_int(manifest["elapsed_ms"]) / 1000 if "elapsed_ms" in manifest else None,
                        "state": _manifest_label(manifest.get("state")),
                        "stage": _manifest_label(manifest.get("stage")),
                        "created_at": _manifest_int(manifest.get("created_at")),
                        "updated_at": _manifest_int(manifest.get("updated_at")),
                        "error_code": _manifest_label(manifest.get("error_code")),
                        "reference_count": _manifest_int(manifest.get("reference_count")),
                        "input_count": _manifest_int(manifest.get("input_count")),
                        "output_count": len(outputs),
                        "output_bytes": sum(size for _, size in outputs),
                        "output_name": outputs[0][0] if outputs else "",
                        "output_names": [name for name, _ in outputs],
                        "errors": [safe_label(redact_debug(error), 96) for error in errors[:5] if isinstance(error, str)] if isinstance(errors, list) else [],
                        "allocation": {},
                    })
                    if manifest.get("kind") == "playground":
                        items[-1].update(
                            mode=_manifest_label(manifest.get("playground_mode")),
                            node_id=_manifest_label(manifest.get("node_id")),
                            model=_manifest_label(manifest.get("model")),
                            final_prompt=str(manifest.get("final_prompt") or "")[:64000],
                            elapsed_ms=_manifest_int(manifest.get("elapsed_ms")),
                        )
        except OSError:
            return []
        items.sort(key=lambda item: (item["updated_at"], item["task_id"]), reverse=True)
        return items[:limit]

    def _prune_reference_thumbnails(self) -> None:
        try:
            with _open_dir(self.root) as root_fd, _open_dir(self.task_cache.name, root_fd) as cache_fd:
                with _open_dir(_THUMB_DIR, cache_fd) as fd:
                    live = set()
                    for task_id in os.listdir(cache_fd):
                        if not re.fullmatch(r"[0-9a-f]{16,64}", task_id):
                            continue
                        try:
                            with _open_dir(task_id, cache_fd) as task_fd:
                                manifest = self._read_task_manifest(task_fd, task_id)
                        except (OSError, ValueError, RecursionError):
                            continue
                        live.update(digest + ".jpg" for digest, _, _ in self._thumbnail_records(manifest))
                    for name in os.listdir(fd):
                        if name not in live and name.endswith(".jpg") and _THUMB_HASH.fullmatch(name[:-4]):
                            try:
                                os.unlink(name, dir_fd=fd)
                            except FileNotFoundError:
                                pass
        except (FileNotFoundError, NotADirectoryError):
            pass

    def prune_task_cache(self, max_bytes: int, protected: set[str] | None = None) -> None:
        if not all(_directory_exists(path) for path in (self.root, self.task_cache)):
            return
        with self._write_lock:
            self._prune_reference_thumbnails()
            limit = max(16 * 1024 * 1024, int(max_bytes))
            protected = {self._task_id(value) for value in (protected or set())}
            directories = [path for path in self.task_cache.iterdir()
                           if re.fullmatch(r"[0-9a-f]{16,64}", path.name)
                           and not path.is_symlink() and path.is_dir() and path.name not in protected]

            def size(path):
                return sum(item.stat().st_size for item in path.rglob("*") if not item.is_symlink() and item.is_file())

            total = size(self.task_cache)
            for directory in sorted(directories, key=lambda path: path.stat().st_mtime):
                if total <= limit:
                    break
                total -= size(directory)
                shutil.rmtree(directory, ignore_errors=True)
                if (self.task_cache / _THUMB_DIR).is_dir():
                    self._prune_reference_thumbnails()
                    total = size(self.task_cache)

    @staticmethod
    def prompt_hash(prompt: str) -> str:
        return hashlib.sha256(prompt.encode("utf-8")).hexdigest()

    def _summary_file(self, persona_id: str) -> Path:
        if persona_id.strip().casefold().startswith(LOCAL_PERSONA_PREFIX):
            directory = self._local_dir(persona_id)
            if not self._local_exists(directory):
                raise FileNotFoundError(directory.name)
            return directory / "summaries.json"
        _directory_exists(self.root)
        return self.summaries

    @staticmethod
    def _load_summaries(target: Path, *, backup_corrupt: bool = True) -> dict[str, dict]:
        try:
            if not _regular_info(target.lstat()):
                raise ValueError("外观摘要不是独立普通文件")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(target, flags), "rb") as stream:
                if not _regular_info(os.fstat(stream.fileno())):
                    raise ValueError("外观摘要不是独立普通文件")
                raw = stream.read()
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise ValueError(f"无法读取外观摘要文件：{type(error).__name__}") from error
        try:
            value = json.loads(raw.decode("utf-8"))
            if not isinstance(value, dict) or any(not isinstance(item, dict) for item in value.values()):
                raise ValueError("外观摘要文件应为摘要对象的映射")
        except (ValueError, RecursionError) as error:
            if not backup_corrupt:
                raise SummaryError("外观摘要文件损坏") from None
            # Back up the exact bytes that failed, not a second read or a re-serialization.
            try:
                backup = PersonaStore._backup_corrupt_summary(target, raw)
            except OSError as backup_error:
                raise SummaryError("外观摘要损坏，无法备份；原文件未改动") from backup_error
            raise SummaryError(f"外观摘要文件损坏，原字节已备份至 {backup.name}") from error
        return value

    @staticmethod
    def _backup_corrupt_summary(target: Path, raw: bytes) -> Path:
        prefix = f"{target.name}.corrupt-"
        with _open_dir(target.parent) as directory_fd:
            for name in os.listdir(directory_fd):
                if not name.startswith(prefix) or not re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{12}", name.removeprefix(prefix)):
                    continue
                try:
                    if _read_regular_at(directory_fd, name, len(raw)) == raw:
                        return target.with_name(name)
                except (OSError, OverflowError):
                    continue
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup = target.with_name(f"{prefix}{stamp}-{secrets.token_hex(6)}")
        _atomic_bytes(backup, raw)
        return backup

    def get_primary_provider_id(self) -> str:
        try:
            value = json.loads(self.settings.read_text("utf-8"))
            return str(value.get("primary_provider_id", "")).strip() if isinstance(value, dict) else ""
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return ""

    def set_primary_provider_id(self, provider_id: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.settings.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps({"primary_provider_id": provider_id}, ensure_ascii=False, indent=2), "utf-8")
            os.replace(temporary, self.settings)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def get_summary(self, persona_id: str, prompt: str) -> dict | None:
        """取已保存的外观摘要。

        摘要只认用户显式操作（WebUI 重建/保存、`/imago_fusion summary-rebuild`）：
        Persona Prompt 变化或参考图增删都不会让它失效，避免「没动它就没了」。
        prompt 参数仅为兼容调用方签名（只在 set_summary 时记录 source_hash）。
        """
        with self._write_lock:
            try:
                target = self._summary_file(persona_id)
            except FileNotFoundError:
                return None
            return self._load_summaries(target).get(persona_id)

    def peek_summary(self, persona_id: str, prompt: str) -> dict | None:
        """Fully read-only summary lookup (including on corruption) for preview."""
        with self._write_lock:
            try:
                target = self._summary_file(persona_id)
            except FileNotFoundError:
                return None
            return self._load_summaries(target, backup_corrupt=False).get(persona_id)

    def set_summary(self, persona_id: str, prompt: str, summary: str, *, manual: bool, reference_names=None) -> dict:
        summary = " ".join(summary.split())
        if not summary:
            raise ValueError("外观摘要不能为空")
        if len(summary) > MAX_SUMMARY_CHARS:
            raise SummaryError(f"外观摘要过长（{len(summary)} 字），请精简到 {MAX_SUMMARY_CHARS} 字以内")
        reference_names = [str(value) for value in (reference_names or [])]
        with self._write_lock:
            target = self._summary_file(persona_id)
            values = self._load_summaries(target)
            values[persona_id] = item = {
                "summary": summary,
                "source_hash": self.prompt_hash(prompt),
                "reference_hash": self.reference_fingerprint(persona_id, reference_names),
                "reference_names": reference_names,
                "uses_references": bool(reference_names),
                "updated_at": int(time.time()),
                "manual": bool(manual),
            }
            self._make_root()
            _atomic_json(target, values)
            return item

    def reference_fingerprint(self, persona_id: str, names=None) -> str:
        names = sorted(str(value) for value in (names if names is not None else [item["name"] for item in self.list_references(persona_id)]))
        if names:
            for name in names:
                try:
                    self.reference_path(persona_id, name)
                except (ValueError, FileNotFoundError):
                    return "missing"
        return hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest() if names else ""

    def persona_dir(self, persona_id: str) -> Path:
        if persona_id.strip().casefold().startswith(LOCAL_PERSONA_PREFIX):
            return self._local_dir(persona_id) / "references"
        return self.references / safe_component(persona_id)

    def _reference_parents(self, directory: Path) -> tuple[Path, ...]:
        return tuple(reversed(directory.relative_to(self.root).parents))

    def _reference_directory_exists(self, directory: Path) -> bool:
        # Check each component without resolving it; same-root symlinks can cross persona pools.
        return all(_directory_exists(self.root / path) for path in self._reference_parents(directory)) and _directory_exists(directory)

    @contextmanager
    def _open_metadata_dir(self, persona_id: str, *, create: bool = False) -> Iterator[int | None]:
        # Older releases enumerate *every* file under references as an image. For
        # locals keep the sibling directory inside the persona's deletion boundary.
        directory = self.persona_dir(persona_id)
        local = directory.parent.parent == self.local_personas
        with ExitStack() as stack:
            fd = stack.enter_context(_open_dir(self.root))
            if local:
                fd = stack.enter_context(_open_dir(self.local_personas.name, fd))
                fd = stack.enter_context(_open_dir(directory.parent.name, fd))
            for part in ((_REFERENCE_METADATA,) if local else (_REFERENCE_METADATA, directory.name)):
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                try:
                    fd = stack.enter_context(_open_dir(part, fd))
                except FileNotFoundError:
                    if create:
                        raise
                    yield None
                    return
            yield fd

    @staticmethod
    def _image_version(fd: int, filename: str) -> tuple[int, ...]:
        return _asset_version(os.stat(filename, dir_fd=fd, follow_symlinks=False))

    def read_untagged_reference(self, persona_id: str, filename: str, *, max_bytes: int) -> tuple | None:
        """Take a bounded snapshot; never hold the store lock during a vision call."""
        self._validate_reference_name(filename)
        with self._write_lock, self._open_reference_dir(persona_id) as images:
            version = self._image_version(images, filename)
            with self._open_metadata_dir(persona_id) as fd:
                fields, revision = _read_metadata(fd, filename)
            if fields["tags"] or fields["note"]:
                return None
            return _read_regular_at(images, filename, max_bytes), (version, revision)

    def update_reference(self, persona_id: str, filename: str, patch: dict, *, expected: tuple | None = None) -> dict | None:
        """Merge a partial edit; a stale vision result must never undo a human edit."""
        self._validate_reference_name(filename)
        changes = reference_patch(patch)
        with self._write_lock, self._open_reference_dir(persona_id) as images:
            version = self._image_version(images, filename)
            if expected is not None and version != expected[0]:
                return None
            with self._open_metadata_dir(persona_id, create=True) as fd:
                fields, revision = _read_metadata(fd, filename)
                if expected is not None and (revision != expected[1] or fields["tags"] or fields["note"]):
                    return None
                fields.update(changes)
                _write_metadata(fd, filename, fields)
            return {"name": filename, **fields}

    def add_reference(self, persona_id: str, data: bytes, mime_type: str) -> dict[str, str | int]:
        if mime_type not in ALLOWED_MIME or not data or len(data) > self.max_upload_bytes:
            raise ValueError("图片格式或大小不符合要求")
        digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
        directory = self.persona_dir(persona_id)
        with self._write_lock:
            if directory.parent.parent == self.local_personas:
                if not self._local_exists(directory.parent):
                    raise FileNotFoundError(directory.parent.name)
            if not self._reference_directory_exists(directory):
                directory.mkdir(parents=True, exist_ok=True)
            self._reference_directory_exists(directory)
            if any(path.name.startswith(digest + ".") for path in directory.iterdir()):
                raise DuplicateImage("该 Persona 已有相同内容的图片")
            target = directory / f"{digest}{ALLOWED_MIME[mime_type]}"
            # A previous version or a manual removal may have left only a sidecar.
            with self._open_metadata_dir(persona_id) as fd:
                key = _metadata_name(target.name)
                if _metadata_info(fd, key) is not None:
                    os.unlink(key, dir_fd=fd)
            _atomic_bytes(target, data)
            return {"name": target.name, "md5": digest, "size": len(data), "mime_type": mime_type}

    def list_references(self, persona_id: str) -> list[dict]:
        scan = self.scan_references(persona_id)
        if scan.status == REFERENCE_STATUS_ERROR:
            raise PersonaReferenceError(scan.reason)
        return list(scan.entries)

    def scan_references(self, persona_id: str) -> ReferenceScan:
        """区分「目录不存在 / 库为空 / 枚举失败」，并给出可读条目。

        ``list_references`` 对"目录不存在"和"空目录"都返回 ``[]``（历史行为，保留
        给调用方），本方法补上状态位，供 ``_prepare`` 留痕与安全失败使用：缺目录与
        空库都是正常的"没有图"，枚举失败则是故障，不能伪装成前两者。
        符号链接与非普通文件不计入可读条目（与 ``reference_path`` 的拒绝口径一致），
        但计入 ``skipped``，避免"文件在那儿却发不出去"无声无息。
        """
        with self._write_lock:
            return self._scan_references(persona_id)

    def _scan_references(self, persona_id: str) -> ReferenceScan:
        directory = self.persona_dir(persona_id)
        try:
            if not self._reference_directory_exists(directory):
                if directory.parent.parent == self.local_personas and self._local_exists(directory.parent):
                    return ReferenceScan(REFERENCE_STATUS_EMPTY)
                return ReferenceScan(REFERENCE_STATUS_MISSING)
            children = sorted(directory.iterdir())
        except NotADirectoryError:
            return ReferenceScan(REFERENCE_STATUS_ERROR, reason="not_a_directory")
        except OSError as error:
            return ReferenceScan(
                REFERENCE_STATUS_ERROR, reason=f"enum_failed:{type(error).__name__}"
            )
        entries: list[dict] = []
        skipped = 0
        for path in children:
            # ``Path.is_file()``/``is_symlink()`` 会把 OSError 吞成 ``False``：用它
            # 判"是不是普通文件"，一次 stat 被拒（EACCES/EIO/ESTALE）就会被读成
            # "这一条不算数"，整库于是**伪空**，任务照常请求 adapter（t11 R1-09）。
            # 这里改成显式探测：链接/非普通文件是**故意排除**（计入 skipped），
            # 真正的 lstat/stat 故障一律上抛成 ``error``，不再伪装成空库。
            try:
                info = path.lstat()
                if not _regular_info(info):
                    skipped += 1
                    continue
                size = int(info.st_size)
            except OSError as error:
                return ReferenceScan(
                    REFERENCE_STATUS_ERROR,
                    tuple(entries),
                    skipped,
                    reason=f"stat_failed:{type(error).__name__}",
                )
            entries.append({"name": path.name, "size": size})
        try:
            with self._open_metadata_dir(persona_id) as fd:
                for item in entries:
                    fields, _ = _read_metadata(fd, item["name"])
                    item.update(fields)
        except (OSError, ValueError, OverflowError, RecursionError):
            # Do not mask unreadable human edits as an untagged image.
            return ReferenceScan(REFERENCE_STATUS_ERROR, skipped=skipped, reason="metadata_failed")
        status = REFERENCE_STATUS_OK if entries else REFERENCE_STATUS_EMPTY
        return ReferenceScan(status, tuple(entries), skipped)

    def alias_secret(self) -> bytes:
        """读取（首次则生成）本机别名密钥；任何 IO 问题都退化为"没有密钥"。

        持久化按**原始字节**：读回来的是什么字节，参与 HMAC 的就是什么字节
        （不 strip、不 decode、不做换行规整），因此同一把密钥跨重启得到同一别名。

        权限最小化：新文件建出来就是 ``0600``，再补一次 ``chmod`` 兜住 umask
        差异；文件内容只在内存里用，永不写日志、manifest 或异常消息。失败
        （只读盘、权限不对）时返回 ``b""``，调用方据此退化成
        ``persona-unkeyed`` —— 宁可不给可关联别名，也不退回可枚举的公共盐。
        """
        if self._alias_secret is not None:
            return self._alias_secret
        path = self.root / ALIAS_SECRET_FILENAME
        try:
            # 首次调用时文件还不存在：读失败（FileNotFoundError 也是 OSError）
            # 只能说明"该生成一把"，不能直接退化成没有密钥。
            #
            # t11 R2-07：密钥是**二进制**，必须逐字节原样读写。历史实现在这里
            # ``.strip()``，把"首空格/尾换行"这类合法密钥字节吃掉（磁盘 32 字节、
            # 进程里 30 字节）—— 于是持久化的字节与真正参与 HMAC 的 key 不是同一份，
            # 两把不同的密钥也可能被规整成同一把。这里不再做任何文本化处理。
            existing = path.read_bytes() if path.is_file() else b""
            if len(existing) >= ALIAS_SECRET_MIN_BYTES:
                self._alias_secret = existing
                return existing
            self._make_root()
            secret = secrets.token_bytes(ALIAS_SECRET_BYTES)
            handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, ALIAS_SECRET_MODE)
            try:
                written = 0
                while written < len(secret):
                    written += os.write(handle, secret[written:])
            finally:
                os.close(handle)
            try:
                os.chmod(path, ALIAS_SECRET_MODE)
            except OSError:
                pass
            self._alias_secret = secret
            return secret
        except OSError:
            self._alias_secret = b""
            return b""

    @contextmanager
    def _open_reference_dir(self, persona_id: str) -> Iterator[int]:
        directory = self.persona_dir(persona_id)
        with ExitStack() as stack:
            descriptor = stack.enter_context(_open_dir(self.root))
            for part in directory.relative_to(self.root).parts:
                descriptor = stack.enter_context(_open_dir(part, descriptor))
            yield descriptor

    def read_reference(self, persona_id: str, filename: str, *, max_bytes: int | None = None) -> bytes:
        """读取一张参考图字节；IO/路径问题统一转 :class:`PersonaReferenceError`。"""
        try:
            self._validate_reference_name(filename)
            with self._open_reference_dir(persona_id) as directory_fd:
                return _read_regular_at(directory_fd, filename, max_bytes)
        except FileNotFoundError as error:
            raise PersonaReferenceError("read_missing") from error
        except OSError as error:
            raise PersonaReferenceError(f"read_failed:{type(error).__name__}") from error
        except ValueError as error:
            raise PersonaReferenceError("read_unsafe_name") from error

    @staticmethod
    def _validate_reference_name(filename: str) -> None:
        if (
            not isinstance(filename, str) or filename in ("", ".", "..")
            or "/" in filename or "\\" in filename or "\x00" in filename
        ):
            raise ValueError("文件名不安全")

    def reference_path(self, persona_id: str, filename: str) -> Path:
        self._validate_reference_name(filename)
        directory = self.persona_dir(persona_id)
        if not self._reference_directory_exists(directory):
            raise FileNotFoundError(filename)
        path = directory / filename
        if not _regular_info(path.lstat()):
            raise FileNotFoundError(filename)
        return path

    def delete_reference(self, persona_id: str, filename: str) -> None:
        self._validate_reference_name(filename)
        with self._write_lock, self._open_reference_dir(persona_id) as images:
            self._image_version(images, filename)
            with self._open_metadata_dir(persona_id) as fd:
                name = _metadata_name(filename)
                exists = _metadata_info(fd, name) is not None
                os.unlink(filename, dir_fd=images)
                if exists:
                    os.unlink(name, dir_fd=fd)
