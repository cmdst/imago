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
* 每把 Key **记住它第一次被看到的主机**；目标主机变了而提交的 Key 里有**任何
  一把**属于别的主机，就拒绝在该节点上发送请求（``credential_origin_changed``）。
  只有全部 Key 都没见过时才算"用户知情的新凭据"，而这次登记**不会**抹掉历史：
  正常轮换到新主机之后，旧 Key 仍然只能在它原来的主机上使用。
* 原生节点（AstrBot 托管凭据）与无 Key 节点不受影响；同一主机上换路径（``/v1``
  → ``/v1beta``）不算换域。
* 状态文件里已有该节点、但记录本身不可判定（缺 ``origin``、``keys`` 结构损坏）时，
  **不当作首次登记**：只保守阻断这一条节点（``credential_binding_unreadable``），
  原记录按字节保留以便人工修复；其他健康节点与原生节点不受牵连。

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
BINDING_VERSION = 3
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


def _entry(origin: str, digests) -> dict:
    """新建一条归一化记录：当前主机 + 逐把指纹 + 每把指纹的历史归属。"""
    keys = sorted(set(digests))
    return {
        "origin": origin,
        "keys": keys,
        "seen": {digest: origin for digest in keys},
    }


def _read_history(value) -> dict[str, str] | None:
    """解析 ``seen``：每把指纹到首次归属主机的映射。

    返回 ``None`` 表示这份历史不可判定（类型、键或值损坏）——调用方必须隔离该节点，
    不能用当前主机或 ``keys`` 把它补全。
    """
    if not isinstance(value, dict) or not value:
        return None
    history: dict[str, str] = {}
    for digest, where in value.items():
        if not isinstance(digest, str) or not digest:
            return None
        if not isinstance(where, str) or not where:
            return None
        history[digest] = where
    return history


class CredentialBindings:
    """``plugin_data/imago_fusion/node_credentials.json`` 的读写与判定。"""

    def __init__(self, data_dir):
        self.path = Path(data_dir) / BINDING_FILE
        self.entries: dict[str, dict] = {}
        # 文件里有这个节点、但记录不可判定（缺 origin / keys 结构坏）：保守阻断它，
        # 但绝不把原始形状改写成"全新登记"。
        self.broken: dict[str, str] = {}
        self.load_error = ""
        # 未归一化的原始条目，flush 时原样带回：损坏/未知字段不因我们写别的节点而丢失。
        self._raw_nodes: dict[str, object] = {}
        # 本次进程里**真正被改过**的节点。只有它们会被重新序列化：尚未使用的
        # v1 记录必须保持原形状，否则"用一个节点"就会把兄弟节点的旧格式
        # 改写成半成品新格式（R4-L1）。
        self._dirty: set[str] = set()
        # 载入时**明确来自 format 2** 的条目：v2 只写 ``origin + 逐把指纹``，它自己
        # 就完整表达了"这批 Key 属于这个主机"，因此可以在同一次原子写入里无损补成
        # v3 的 ``seen``（R5-L1）。只在真有写入时随行升级，纯读取不改字节。
        self._legacy_v2_upgrade: set[str] = set()
        self._load()

    # -- 持久化 ---------------------------------------------------------
    def _load(self) -> None:
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except Exception as exc:  # 损坏/无权限都不该拦住任务
            self.load_error = type(exc).__name__
            return
        try:
            raw = json.loads(raw_text)
        except Exception as exc:
            self.load_error = type(exc).__name__
            return
        entries = raw.get("nodes") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            self.load_error = "shape"
            return
        self._raw_nodes = entries
        version = raw.get("version")
        file_version = version if isinstance(version, int) and not isinstance(version, bool) else 0
        for node_id, entry in entries.items():
            if not isinstance(node_id, str) or not node_id:
                continue
            if not isinstance(entry, dict):
                self.broken[node_id] = "shape"
                continue
            origin = str(entry.get("origin") or "").strip()
            keys_raw = entry.get("keys")
            opaque = bool(entry.get("key_fingerprint")) and not keys_raw
            if opaque:
                keys_raw = ()
            elif not isinstance(keys_raw, (list, tuple)):
                if "keys" in entry:
                    # 有记录但 keys 不是列表：结构损坏，不能当"没有记录"。
                    self.broken[node_id] = "keys"
                    continue
                keys_raw = ()
            keys = [item for item in keys_raw if isinstance(item, str) and item]
            if len(keys) != len(keys_raw):
                # 混入非字符串摘要：这份记录无法逐把核对，不能猜。
                self.broken[node_id] = "keys"
                continue
            if not origin:
                # 有记录却没有可用的 origin：无法判定归属 ⇒ 保守阻断，不重写。
                self.broken[node_id] = "origin"
                continue
            # 文件里可能同时存在新记录与**尚未升级**的旧记录：本版本只重写真正被
            # 改动的那几条，所以整文件版本号升到 v3 后，兄弟节点仍可能保持 v1 形状
            # （只有 ``key_fingerprint``，没有 ``keys``/``seen``）。那是明确可辨识的
            # 历史记录，继续按旧语义处理；v3 writer 从不写出这种形状，因此它不可能
            # 是"损坏的新记录"。其余情况下历史必须能自证，缺一把或值不可用就说明
            # 这份记录已被破坏，不能按老格式用「当前 origin」补出来。
            legacy_v1_record = (
                bool(entry.get("key_fingerprint"))
                and "keys" not in entry
                and "seen" not in entry
            )
            if "seen" in entry or (file_version >= 3 and not legacy_v1_record):
                seen = _read_history(entry.get("seen"))
                if seen is None or any(digest not in seen for digest in keys):
                    self.broken[node_id] = "history"
                    continue
            else:
                # 明确识别的旧格式（v1 ``key_fingerprint`` / v2 ``origin + keys``）：
                # 它只记了「这批 Key 属于这个 origin」，按此补齐是当时唯一的语义。
                seen = {}
                raw_seen = entry.get("seen")
                if isinstance(raw_seen, dict):
                    for digest, where in raw_seen.items():
                        if isinstance(digest, str) and digest and isinstance(where, str) and where:
                            seen[digest] = where
                for item in keys:
                    seen.setdefault(item, origin)
                if file_version == 2 and not opaque and keys:
                    # 文件自述是 format 2：这些 ``keys`` 是逐把指纹，配上本行自己的
                    # ``origin`` 就是完整归属（不是从当前配置或当前请求推的）。
                    self._legacy_v2_upgrade.add(node_id)
            normalized: dict[str, object] = {
                "origin": origin,
                "keys": sorted(seen),
                "seen": seen,
            }
            if opaque:
                # v1 状态文件只存了"整串指纹"，无法逐把比对：同主机照常允许并升级
                # 成逐把指纹；换主机一律按旧凭据处理（保守）。
                normalized["opaque"] = True
            self.entries[node_id] = normalized

    def _flush(self) -> None:
        if self.load_error:
            # 状态文件读不出来时**不覆盖**它：覆盖等于把"当前配置里的地址"当成
            # 权威，正好放行"宿主改址 + 重载"这一条。留给人恢复或显式删除。
            return
        if not self._dirty:
            # 没有改动就不写盘：避免无意义地重排/改写别人的记录。
            return
        nodes: dict[str, object] = dict(self._raw_nodes)
        for node_id in sorted(self._dirty | self._legacy_v2_upgrade):
            entry = self.entries.get(node_id)
            if entry is None:
                nodes.pop(node_id, None)
                continue
            payload: dict[str, object] = {
                "origin": str(entry.get("origin") or ""),
                "keys": list(entry.get("keys") or ()),
            }
            seen = entry.get("seen")
            if isinstance(seen, dict) and seen:
                payload["seen"] = dict(seen)
            if entry.get("opaque"):
                payload["opaque"] = True
            nodes[node_id] = payload
        payload_doc = {"version": BINDING_VERSION, "nodes": nodes}
        tmp_name = ""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".node_credentials-", dir=str(self.path.parent),
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload_doc, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
            tmp_name = ""
            # 落盘成功后，磁盘上的形状就是新基线：未改动的条目仍是原始对象。
            self._raw_nodes = nodes
            self._dirty.clear()
            self._legacy_v2_upgrade.clear()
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
        ``check()`` 里被判成换域，而不是被这次初始化顺手登记成新主机。已经在状态
        文件里但记录不可判定的节点**不重新登记**（那等于静默修写原记录）。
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
            if node_id in self.broken or node_id in self.entries:
                continue
            self.entries[node_id] = _entry(origin, digests)
            self._dirty.add(node_id)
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
        if self.load_error or node_id in self.broken:
            # 状态读不出来、或这个节点的记录不可判定 ⇒ 无法证明"这把 Key 以前属于
            # 哪个主机"。保守拒绝：只停这一个节点，恢复路径写在 README。
            return False, REASON_UNREADABLE
        entry = self.entries.get(node_id)
        if entry is None:
            # 首次见到：按当前主机登记（老配置升级不会因此被拦）。
            self.entries[node_id] = _entry(origin, digests)
            self._dirty.add(node_id)
            self._flush()
            return True, ""
        if entry.get("opaque"):
            if entry.get("origin") != origin:
                return False, REASON_ORIGIN_CHANGED
            entry.pop("opaque", None)
            entry["keys"] = sorted(set(entry.get("keys") or ()) | set(digests))
            seen = entry.setdefault("seen", {})
            for digest in digests:
                seen.setdefault(digest, origin)
            # 逐条无损升级：只有这条记录被改写成 v3，兄弟节点的旧格式保持原样。
            self._dirty.add(node_id)
            self._flush()
            return True, ""
        seen = entry.setdefault("seen", {})
        if any(seen.get(digest, origin) != origin for digest in digests):
            # 主机变了，而提交的凭据里有以前绑定在别的主机上的：这正是"悄悄把旧
            # 凭据发往新域"。历史归属不会被合法轮换抹掉。
            return False, REASON_ORIGIN_CHANGED
        changed = False
        for digest in digests:
            if digest not in seen:
                seen[digest] = origin
                changed = True
        if entry.get("origin") != origin:
            # 全部是新凭据 ⇒ 用户知情换域：更新当前主机，但 seen 里旧 Key 的归属原样
            # 保留，它们仍然不能在别的主机出站。
            entry["origin"] = origin
            changed = True
        if changed:
            entry["keys"] = sorted(seen)
            self._dirty.add(node_id)
            self._flush()
        return True, ""

    def origin_change_blocked(self, node_id: str, base_url: str, api_keys) -> bool:
        """保存前的镜像判定：换域且提交的 Key 里有旧凭据就为真（不写状态）。"""
        origin = origin_of(base_url)
        digests = set(key_digests(api_keys))
        node_id = str(node_id or "")
        if not node_id or not origin or not digests:
            return False
        entry = self.entries.get(node_id)
        if entry is None:
            return False
        if entry.get("opaque"):
            return entry.get("origin") != origin
        seen = entry.get("seen") or {}
        return any(seen.get(digest, origin) != origin for digest in digests)

    def remember(self, node_id: str, base_url: str, api_keys) -> None:
        """插件页保存成功后的登记（语义与 ``check`` 相同，绝不静默换域）。

        保存其他设置（地址与凭据都没变）不会移动已有绑定；换域但沿用旧 Key 也不会
        被这次登记"重新授权"——只有全部 Key 都是新凭据时才重新绑定，而且旧 Key 的
        历史归属仍然保留。记录不可判定的节点不在这里被修写。
        """
        origin = origin_of(base_url)
        digests = sorted(set(key_digests(api_keys)))
        if not node_id or not origin or not digests:
            return
        node_id = str(node_id)
        if self.load_error or node_id in self.broken:
            # 读不出/读不懂既有绑定时不登记：否则保存动作本身就成了"重新授权"。
            return
        entry = self.entries.get(node_id)
        if entry is None:
            self.entries[node_id] = _entry(origin, digests)
            self._dirty.add(node_id)
            self._flush()
            return
        if entry.get("opaque"):
            if entry.get("origin") != origin:
                return
            entry.pop("opaque", None)
            entry["keys"] = sorted(set(entry.get("keys") or ()) | set(digests))
            seen = entry.setdefault("seen", {})
            for digest in digests:
                seen.setdefault(digest, origin)
            self._dirty.add(node_id)
            self._flush()
            return
        seen = entry.setdefault("seen", {})
        if any(seen.get(digest, origin) != origin for digest in digests):
            # 换域但仍是旧凭据：保持原绑定不动，交给运行时 ``check`` 拒绝。
            return
        changed = False
        for digest in digests:
            if digest not in seen:
                seen[digest] = origin
                changed = True
        if entry.get("origin") != origin:
            entry["origin"] = origin
            changed = True
        if changed:
            entry["keys"] = sorted(seen)
            self._dirty.add(node_id)
            self._flush()

    def forget(self, node_id: str) -> None:
        node_id = str(node_id)
        if node_id in self.entries:
            self.entries.pop(node_id, None)
            self._dirty.add(node_id)
            self._flush()
