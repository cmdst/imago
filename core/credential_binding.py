"""节点凭据与目标主机的绑定（v1.4.3 / T8-F2）。

宿主管理页的通用编辑器**没有**跨字段联动：它按 ``_conf_schema.json`` 校验后
直接 ``save_config()`` 再 ``reload``，完全不经过插件的 ``integrations/web_api.py``。
因此"换域必须重填 Key"不能只写在插件页的保存校验里——那条链只保护插件自己的
管理台。本模块把保护放到**真正使用凭据之前**，并且跨重载有效：

* 记录的是 ``(节点 id, 目标主机, 每把 Key 的指纹集合)``，**从不**记录、回显或打
  日志任何 Key 明文；指纹只用于判断"这把 Key 以前是不是在这个节点上用过"。
* **先固定、再使用**：``bind_configured()`` 在 ``initialize()`` 里为所有已配置节点
  登记当前主机，因此"老节点从未画过图、宿主只改地址再重载"同样会被发现，不需要
  等第一次真正发请求。
* 判定只看**这一把 Key 是否见过**，不看"整串指纹是否变化"：多 Key 调换顺序、
  只改其中一把、临时加一把，都不会被当成"用户换了一把新 Key"。
* 目标主机变了而提交的 Key 里有**任何一把**以前绑定在该节点上，就拒绝在该节点上
  发送请求（``credential_origin_changed``）；只有当提交的 Key 全部是没见过的
  新凭据时，才视为用户知情并重新绑定。
* 原生节点（AstrBot 托管凭据）与无 Key 节点不受影响；同一主机上换路径（``/v1``
  → ``/v1beta``）不算换域。

状态文件位于插件数据目录（``plugin_data/imago_fusion/node_credentials.json``），属
运行时状态，不进安装包、不进配置 Schema；它可随插件数据一起备份/恢复。写失败只
降级为"本次运行内有效"，绝不让任务失败。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

BINDING_FILE = "node_credentials.json"
BINDING_VERSION = 2
REASON_ORIGIN_CHANGED = "credential_origin_changed"
REASON_UNREADABLE = "credential_binding_unreadable"


RECOVERY_HINTS = {
    REASON_ORIGIN_CHANGED: (
        "地址变更后必须重新填写该主机的 API Key（或先清空再填）才会继续发送"
    ),
    REASON_UNREADABLE: (
        "节点凭据的绑定状态文件读不出来，无法确认这把 Key 的归属；"
        "请恢复 plugin_data/imago_fusion/node_credentials.json 的备份，"
        "或在确认配置无误后删除该文件让插件重新登记"
    ),
}


def recovery_hint(reason: str) -> str:
    """给用户看的恢复路径（不含任何密钥信息）。"""
    return RECOVERY_HINTS.get(str(reason or ""), "请检查该节点的地址与 API Key 后重试")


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
    if ":" in host:
        # IPv6 字面量：``urlsplit`` 去掉方括号，拼回去才是合法且无歧义的 origin。
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}"


def key_digests(api_keys) -> tuple[str, ...]:
    """每把 Key 一个短哈希（排序去重，顺序无关）；绝不返回明文。

    逐把记录是本模块的核心：只要"这一把"以前在该节点上用过，就说明它是旧凭据，
    无论整串有几个、顺序是否变化。
    """
    digests = {
        hashlib.sha256(str(item).encode("utf-8")).hexdigest()[:16]
        for item in (api_keys or ())
        if str(item).strip()
    }
    return tuple(sorted(digests))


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
            if not origin:
                continue
            keys = [
                str(item)
                for item in (entry.get("keys") or ())
                if isinstance(item, str) and item
            ]
            normalized = {"origin": origin, "keys": sorted(set(keys))}
            if not keys and entry.get("key_fingerprint"):
                # v1 状态文件只存了"整串指纹"，无法逐把比对。保留为不透明标记：
                # 同主机照常允许并升级成逐把指纹；换主机一律按旧凭据处理（保守）。
                normalized["opaque"] = True
            self.entries[node_id] = normalized

    def _flush(self) -> None:
        if self.load_error:
            # 状态文件读不出来时**不覆盖**它：覆盖等于把"当前配置里的地址"当成
            # 权威，正好放行"宿主改址 + 重载"这一条。留给人恢复或显式删除。
            return
        payload = {
            "version": BINDING_VERSION,
            "nodes": {
                node_id: {"origin": str(entry.get("origin") or ""), "keys": list(entry.get("keys") or ())}
                for node_id, entry in self.entries.items()
            },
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
    @staticmethod
    def _facts(provider) -> tuple[str, str, tuple[str, ...]]:
        node_id = str(getattr(provider, "id", "") or "")
        origin = origin_of(str(getattr(provider, "base_url", "") or ""))
        if str(getattr(provider, "api_type", "") or "") == "astrbot_native":
            # 原生节点的地址与凭据都由 AstrBot Provider 决定，插件无从判断"这把
            # Key 属于哪个主机"，也不该拦它——原样交给宿主。
            return node_id, "", ()
        return node_id, origin, key_digests(getattr(provider, "api_keys", ()))

    def bind_configured(self, providers) -> None:
        """在 ``initialize()`` 里为已配置节点固定"首次见到的主机 + 凭据指纹"。

        只补登记、绝不覆盖已有绑定：正因为不覆盖，"宿主把地址改走再重载"才会在
        ``check()`` 里被判成换域，而不是被这次初始化顺手登记成新主机。
        """
        if self.load_error:
            # 读不出既有绑定就无法"固定原址"，此时不登记、不落盘：这一轮所有
            # 带 Key 的节点都会在 check() 里被判成不可判定（保守拒绝）。
            return
        changed = False
        for provider in providers or ():
            node_id, origin, digests = self._facts(provider)
            if not node_id or not origin or not digests:
                continue
            if node_id in self.entries:
                continue
            self.entries[node_id] = {"origin": origin, "keys": sorted(digests)}
            changed = True
        if changed:
            self._flush()

    def check(self, provider) -> tuple[bool, str]:
        """判定该节点现在能否使用已保存的凭据：``(allowed, reason)``。"""
        node_id, origin, digests = self._facts(provider)
        if not node_id or not digests or not origin:
            # 原生节点（宿主托管凭据）、无 Key 节点、相对/非 http 地址：不属于本
            # 模块的管辖范围，交给既有校验。
            return True, ""
        if self.load_error:
            # 状态读不出来 ⇒ 无法证明"这把 Key 以前属于哪个主机"。保守拒绝：只停
            # 这一个节点，原因码可归因，恢复路径写在 README（还原备份或删文件重登记）。
            return False, REASON_UNREADABLE
        entry = self.entries.get(node_id)
        if entry is None:
            # 首次见到：按当前主机登记（老配置升级不会因此被拦）。
            self.entries[node_id] = {"origin": origin, "keys": sorted(digests)}
            self._flush()
            return True, ""
        bound_keys = set(entry.get("keys") or ())
        if entry.get("origin") == origin:
            if not bound_keys.issuperset(digests) or entry.get("opaque"):
                entry["keys"] = sorted(bound_keys | set(digests))
                entry.pop("opaque", None)
                self._flush()
            return True, ""
        if bound_keys & set(digests) or entry.get("opaque"):
            # 主机变了，而提交的凭据里有以前绑定过的：这正是"悄悄把旧凭据发往新域"。
            return False, REASON_ORIGIN_CHANGED
        # 主机变了、提交的每把 Key 都是没见过的：用户显式换了新凭据，重新绑定。
        entry["origin"] = origin
        entry["keys"] = sorted(digests)
        self._flush()
        return True, ""

    def origin_change_blocked(self, node_id: str, base_url: str, api_keys) -> bool:
        """保存前的镜像判定：换域且提交的 Key 里有旧凭据就为真（不写状态）。"""
        origin = origin_of(base_url)
        digests = set(key_digests(api_keys))
        if not node_id or not origin or not digests:
            return False
        entry = self.entries.get(str(node_id))
        if entry is None:
            return False
        if entry.get("origin") == origin:
            return False
        return bool(set(entry.get("keys") or ()) & digests or entry.get("opaque"))

    def remember(self, node_id: str, base_url: str, api_keys) -> None:
        """插件页保存成功后的登记（语义与 ``check`` 相同，绝不静默换域）。

        保存其他设置（地址与凭据都没变）不会移动已有绑定；换域但沿用旧 Key 也不会
        被这次登记"重新授权"——只有全部 Key 都是新凭据时才重新绑定。
        """
        origin = origin_of(base_url)
        digests = sorted(set(key_digests(api_keys)))
        if not node_id or not origin or not digests:
            return
        node_id = str(node_id)
        if self.load_error:
            # 读不出既有绑定时不登记：否则保存动作本身就成了"重新授权"。
            return
        entry = self.entries.get(node_id)
        if entry is None:
            self.entries[node_id] = {"origin": origin, "keys": digests}
            self._flush()
            return
        bound_keys = set(entry.get("keys") or ())
        if entry.get("origin") == origin:
            if not bound_keys.issuperset(digests) or entry.get("opaque"):
                entry["keys"] = sorted(bound_keys | set(digests))
                entry.pop("opaque", None)
                self._flush()
            return
        if bound_keys & set(digests) or entry.get("opaque"):
            # 换域但仍是旧凭据：保持原绑定不动，交给运行时 ``check`` 拒绝。
            return
        entry["origin"] = origin
        entry["keys"] = digests
        self._flush()

    def forget(self, node_id: str) -> None:
        if str(node_id) in self.entries:
            self.entries.pop(str(node_id), None)
            self._flush()
