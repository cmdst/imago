"""节点凭据与目标主机的绑定（v1.4.3 / T8-F2）。

宿主管理页的通用编辑器**没有**跨字段联动：它按 ``_conf_schema.json`` 校验后
直接 ``save_config()`` 再 ``reload``，完全不经过插件的 ``integrations/web_api.py``。
因此"换域必须重填 Key"不能只写在插件页的保存校验里——那条链只保护插件自己的
管理台。本模块把保护放到**真正使用凭据之前**，并且跨重载有效：

* 记录的是 ``(节点 id, 目标主机, Key 指纹)``，**从不**记录、回显或打日志任何
  Key 明文；指纹只用于判断"这把 Key 是不是同一把"。
* 首次见到的节点（老配置升级、宿主直接写入）按"当前主机"登记并放行，不制造
  无谓的阻断。
* 之后如果目标主机变了而 Key 指纹没变，就判定"地址被改走、凭据没换"，拒绝在
  该节点上发送请求（``credential_origin_changed``）；显式换了新 Key（指纹变化）
  视为用户知情，重新绑定并放行。
* 原生节点（AstrBot 托管凭据）与无 Key 节点不受影响；同一主机、用户自填的反代
  地址也不受影响。

状态文件位于插件数据目录（``plugin_data/imago_fusion/``），属运行时状态，不进
安装包、不进配置 Schema：写失败只降级为"本次运行内有效"，绝不让任务失败。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

BINDING_FILE = "node_credentials.json"
BINDING_VERSION = 1
REASON_ORIGIN_CHANGED = "credential_origin_changed"


def origin_of(base_url: str) -> str:
    """把 ``base_url`` 归一成 ``scheme://host:port``；空/相对/非 http(s) 返回空串。

    只比"往哪个主机发"，不比较路径：同一主机上换端点路径（``/v1`` → ``/v1beta``）
    不该被当成换域，也不该逼用户重填 Key。
    """
    raw = str(base_url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        return ""
    port = parts.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}:{port}"


def key_fingerprint(api_keys) -> str:
    """凭据指纹：只输出短哈希，绝不返回明文（空 Key 返回空串）。"""
    keys = [str(item) for item in (api_keys or ()) if str(item).strip()]
    if not keys:
        return ""
    digest = hashlib.sha256("\x00".join(keys).encode("utf-8")).hexdigest()
    return digest[:16]


class CredentialBindings:
    """``plugin_data/imago_fusion/node_credentials.json`` 的读写与判定。"""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / BINDING_FILE
        self.entries: dict[str, dict] = {}
        self.load_error = ""
        self._load()

    # -- 持久化 ---------------------------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:  # 损坏/无权限都不该拦住任务
            self.load_error = type(exc).__name__
            return
        entries = raw.get("nodes") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            self.load_error = "shape"
            return
        for node_id, entry in entries.items():
            if not isinstance(node_id, str) or not isinstance(entry, dict):
                continue
            origin = str(entry.get("origin") or "")
            fingerprint = str(entry.get("key_fingerprint") or "")
            if not origin:
                continue
            self.entries[node_id] = {
                "origin": origin,
                "key_fingerprint": fingerprint,
            }

    def _flush(self) -> None:
        payload = {
            "version": BINDING_VERSION,
            "nodes": self.entries,
        }
        tmp_name = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".node_credentials-", dir=str(self.path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
            tmp_name = ""
        except Exception:
            # 状态文件写不进去只影响"跨重载记忆"，本次进程内的判定仍然有效。
            return
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # -- 判定 -----------------------------------------------------------
    def check(self, provider) -> tuple[bool, str]:
        """判定该节点现在能否使用已保存的凭据：``(allowed, reason)``。"""
        node_id = str(getattr(provider, "id", "") or "")
        fingerprint = key_fingerprint(getattr(provider, "api_keys", ()))
        origin = origin_of(str(getattr(provider, "base_url", "") or ""))
        if not node_id or not fingerprint or not origin:
            # 原生节点（宿主托管凭据）、无 Key 节点、相对/非 http 地址：不属于本
            # 模块的管辖范围，交给既有校验。
            return True, ""
        entry = self.entries.get(node_id)
        if entry is None:
            # 首次见到：按当前主机登记（老配置升级不会因此被拦）。
            self.entries[node_id] = {
                "origin": origin,
                "key_fingerprint": fingerprint,
            }
            self._flush()
            return True, ""
        if entry.get("origin") == origin:
            if entry.get("key_fingerprint") != fingerprint:
                # 同一主机换 Key：用户知情，更新指纹即可。
                entry["key_fingerprint"] = fingerprint
                self._flush()
            return True, ""
        if entry.get("key_fingerprint") != fingerprint:
            # 换了主机**也**换了 Key：显式迁移，重新绑定。
            entry["origin"] = origin
            entry["key_fingerprint"] = fingerprint
            self._flush()
            return True, ""
        # 主机变了、Key 还是原来那把：这正是"悄悄把旧凭据发往新域"。
        return False, REASON_ORIGIN_CHANGED

    def remember(self, node_id: str, base_url: str, api_keys) -> None:
        """插件页保存成功后的显式登记（新 Key / 同主机换 Key 都覆盖写）。"""
        origin = origin_of(base_url)
        fingerprint = key_fingerprint(api_keys)
        if not node_id or not origin or not fingerprint:
            return
        self.entries[str(node_id)] = {
            "origin": origin,
            "key_fingerprint": fingerprint,
        }
        self._flush()

    def forget(self, node_id: str) -> None:
        if str(node_id) in self.entries:
            self.entries.pop(str(node_id), None)
            self._flush()
