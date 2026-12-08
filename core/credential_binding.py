"""节点凭据与目标主机的绑定（v1.4.3 / T8-F2）。

宿主管理页的通用编辑器**没有**跨字段联动：它按 ``_conf_schema.json`` 校验后
直接 ``save_config()`` 再 ``reload``，完全不经过插件的 ``integrations/web_api.py``。
因此"换域必须重填 Key"不能只写在插件页的保存校验里——那条链只保护插件自己的
管理台。本模块把保护放到**真正使用凭据之前**，并且跨重载有效：

* 记录的是 ``(节点 id, 目标主机, 每把 Key 的指纹集合)``，**从不**记录、回显或打
  日志任何 Key 明文；指纹只用于判断"这把 Key 以前是不是在这个节点上用过"。
* **读与写分开**（v1.4.3 / R7-F1）：``check()`` 是**只读复核**——普通加载、重载、
  任务调度都只用既有记录判断，绝不新增、改写或"确认"任何归属；真正新增归属的
  只有 ``remember()``，由插件管理台里**显式保存该节点**（新建、重填 Key、改地址）
  触发。这样"启动时还没写成功的登记"不会被一次普通重载或第一次任务当成授权。
* **无从证明就说不清**：一个带 Key 的节点如果在状态文件里没有可信记录（新装、
  首次绘图、上次登记写盘失败、宿主面板直接改过地址），一律按
  ``credential_binding_unregistered`` 拒绝并给出"去插件管理台保存该节点"的恢复
  路径。不靠地址、时间戳、进程内记忆或"现在能写了"去猜它原来属于谁。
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
* **历史整组的证明不随轮换消失**（v1.4.3 / R9）：v1 记录证明过的「精确整组 +
  原 origin」会作为 ``groups`` 长期保留，之后同一节点在原址合法轮换、或任何一次
  正常写盘/重载，都不会丢掉它；这组旧 Key 以后再出现在别的主机，保存与发送都拒绝。
  只证明**整组**关系，不据此推断组里单把 Key 的归属。
* 旧格式（v1 的整组 ``key_fingerprint``，v2 的 ``origin + 逐把指纹``）按**自己的
  记录**判定：v1 用旧写入方的整组指纹逐字节证明"同一原址 + 精确原组"，
  可证即放行且不强制升级；v2 的每行本来就完整表达归属。两类旧记录都**不会**
  被别的节点写盘牵连，也不靠当前配置补历史。
* **先落盘、再放行**（v1.4.3 / R6-F1）：``remember()`` 新增的归属必须在状态文件里
  真的写成功，才算登记完成；写不进去就回滚内存并如实回报失败，本进程、随后
  重新加载的新实例都不会把这条没落盘的归属当成已授权。

状态文件位于插件数据目录（``plugin_data/imago_fusion/node_credentials.json``），属
运行时状态，不进安装包、不进配置 Schema；它可随插件数据一起备份/恢复。写失败只
影响"这一次能不能用新归属出站"，绝不影响任务本身的重试与其它节点。
"""

from __future__ import annotations

import copy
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
REASON_UNPERSISTED = "credential_binding_unpersisted"
REASON_UNREGISTERED = "credential_binding_unregistered"

# ``forget()`` 的结果：删除是第三份持久化，调用方必须能区分「真的删掉了」、
# 「原本就没有这条记录」、「删失败、记录仍在」与「整个文件/该条记录不可判定」。
FORGET_DELETED = "deleted"
FORGET_ABSENT = "absent"
FORGET_UNPERSISTED = "unpersisted"
FORGET_UNREADABLE = "unreadable"


RECOVERY_HINTS = {
    REASON_ORIGIN_CHANGED: (
        "地址变更后必须重新填写该主机的 API Key（或先清空再填）才会继续发送"
    ),
    REASON_UNREADABLE: (
        "节点凭据的绑定状态文件读不出来，无法确认这把 Key 的归属。请保留该文件、"
        "把它当作需要修复的现场：从可信备份还原"
        " plugin_data/imago_fusion/node_credentials.json（原字节、权限 0600）后再重载；"
        "不要用删除状态文件当默认恢复手段——删掉等于丢失历史归属"
    ),
    REASON_UNPERSISTED: (
        "节点凭据的归属写不进 plugin_data/imago_fusion/node_credentials.json，"
        "无法把这次登记固定下来；请检查插件数据目录是否可写（磁盘、权限、"
        "只读挂载）后重试。恢复之前不会用该节点的凭据发送请求"
    ),
    REASON_UNREGISTERED: (
        "这个节点的地址与 API Key 还没有可信登记（新安装、首次绘图，或上次登记没写成功）。"
        "请先核实该节点原本要用的地址是否正确，再到插件管理台的「节点配置」里"
        "实际重新输入可信的 API Key、明确保存，并确认保存结果里没有绑定写入失败；"
        "空白或掩码原样提交不会登记任何凭据"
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


def group_fingerprint(api_keys) -> str:
    """旧格式（v1）写入方用的**整组**指纹：``sha256("\\x00".join(keys))[:16]``。

    只用于复核已经存在的 v1 记录：它证明"同一原址 + 精确原组"，既不扬弃旧证据，
    也不把"同址换了一组新 Key"误判成可证的原组（R7-F1c）。
    """
    keys = [str(item) for item in (api_keys or ()) if str(item).strip()]
    if not keys:
        return ""
    return hashlib.sha256("\x00".join(keys).encode("utf-8")).hexdigest()[:16]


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


def _read_groups(value) -> dict[str, str] | None:
    """解析 ``groups``：整组指纹 → 首次被证明时的主机。

    ``None`` 表示这份证明不可判定（不是 dict、为空、键值任一不是非空字符串）——调用方
    必须隔离该节点，不能把它当成"没有历史"继续用。
    """
    if not isinstance(value, dict) or not value:
        return None
    groups: dict[str, str] = {}
    for fingerprint, origin in value.items():
        if not isinstance(fingerprint, str) or not fingerprint:
            return None
        if not isinstance(origin, str) or not origin:
            return None
        groups[fingerprint] = origin
    return groups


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
        self._file_version = BINDING_VERSION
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
        self._file_version = file_version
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
            groups: dict[str, str] = {}
            if "groups" in entry:
                loaded_groups = _read_groups(entry.get("groups"))
                if loaded_groups is None:
                    # 有这条证明但读不懂：不能当成"没有历史"继续放行。
                    self.broken[node_id] = "groups"
                    continue
                groups.update(loaded_groups)
            normalized: dict[str, object] = {
                "origin": origin,
                "keys": sorted(seen),
                "seen": seen,
            }
            if opaque:
                # v1 状态文件只存了"整组指纹"：保留它，用旧写入方的同一算法复核
                # "同一原址 + 精确原组"；换主机一律按旧凭据处理（保守）。
                normalized["opaque"] = True
                group = str(entry.get("key_fingerprint") or "")
                normalized["group"] = group
                if group:
                    # 旧写入方的整组指纹本身就证明了「这组 Key 属于这个 origin」：
                    # 把它记进 groups，好让后续合法轮换/写盘/重载都保留这条证据。
                    groups.setdefault(group, origin)
            if groups:
                normalized["groups"] = groups
            self.entries[node_id] = normalized

    def _flush(self) -> bool:
        """把待写节点落到状态文件；返回"磁盘现在是否与内存一致"。

        ``False`` 表示这次改动**没有**持久化（读不出既有文件、目录不可写、写盘
        中途失败……）。调用方必须据此决定还能不能拿这条归属出站——见 ``_commit``。
        """
        if self.load_error:
            # 状态文件读不出来时**不覆盖**它：覆盖等于把"当前配置里的地址"当成
            # 权威，正好放行"宿主改址 + 重载"这一条。留给人恢复或显式删除。
            return False
        if not self._dirty:
            # 没有改动就不写盘：避免无意义地重排/改写别人的记录。
            return True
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
            groups = entry.get("groups")
            if isinstance(groups, dict) and groups:
                payload["groups"] = dict(groups)
            if entry.get("opaque"):
                payload["opaque"] = True
                group = str(entry.get("group") or "")
                if group:
                    # 保持旧写入方读得懂的形状：整组指纹必须留在 ``key_fingerprint``，
                    # 否则下一次加载就再也证不出"同一原组"。
                    payload["key_fingerprint"] = group
            nodes[node_id] = payload
        if not self._write_nodes(nodes, BINDING_VERSION):
            return False
        self._raw_nodes = nodes
        self._file_version = BINDING_VERSION
        self._dirty.clear()
        self._legacy_v2_upgrade.clear()
        return True

    def _write_nodes(self, nodes: dict[str, object], version: int) -> bool:
        payload_doc = {"version": version, "nodes": nodes}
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
        except Exception:
            # 状态文件写不进去 ⇒ 这条归属没有证据：内存由 ``_commit`` 回滚，
            # 运行时按"未持久化"拒绝，绝不靠"当前进程里还记着"放行。
            return False
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return True

    def _commit(
        self, node_id: str, previous: dict | None, *, was_dirty: bool,
    ) -> bool:
        """把本节点的改动落盘；写失败就回滚内存，返回是否已持久化。

        ``previous`` 是调用方在改动**之前**拍的深拷贝（``None`` 表示这条记录是
        本次新建的）。回滚同时清掉 dirty 标记：否则随后一次与它无关的保存会把
        这条没能落盘的归属顺手写进文件，等于绕开本次拒绝。
        """
        if self._flush():
            return True
        if previous is None:
            self.entries.pop(node_id, None)
        else:
            self.entries[node_id] = previous
        if not was_dirty:
            self._dirty.discard(node_id)
        return False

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

    def check(self, provider) -> tuple[bool, str]:
        """只读复核：该节点现在能不能拿已保存的凭据出站。

        这个方法**不写状态文件**。普通加载、重载与任务调度只复核既有记录，绝不新增
        或"确认"任何归属：启动时没写成功的登记不会被一次普通重载或第一次任务当成
        授权（R7-F1a），一次无关保存也不会让失败的提案被激活（R7-F1b）。
        """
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
            # 没有可信记录：新安装、首次绘图、上次登记没写成、宿主面板直接改过地址
            # …… 都无从证明这把 Key 属于当前主机 ⇒ 拒绝，等显式保存登记。
            return False, REASON_UNREGISTERED
        group = group_fingerprint(getattr(provider, "api_keys", ()))
        groups = entry.get("groups") or {}
        if group and group in groups:
            # 这组 Key 曾被证明属于某个主机：只有原主机能用它，与"当前记录指向哪"
            # 无关，也不因为后来在原址合法轮换过就失效（R8-F3）。
            if groups.get(group) == origin:
                return True, ""
            return False, REASON_ORIGIN_CHANGED
        if entry.get("opaque"):
            if entry.get("origin") != origin:
                return False, REASON_ORIGIN_CHANGED
            group = str(entry.get("group") or "")
            if group and group == group_fingerprint(getattr(provider, "api_keys", ())):
                # 旧写入方自己的整组指纹证明：同一原址 + 精确原组。可证就放行，
                # 不强制升级（升级可选，失败也不该停掉一个可证的节点）。
                return True, ""
            # 同址但换了新的一组 Key：没有可信持久化之前按未登记处理（R7-F1c）。
            return False, REASON_UNREGISTERED
        seen = entry.get("seen") or {}
        if entry.get("origin") != origin:
            # 目标主机变了：历史归属不会被合法轮换抹掉，也不接受"当前配置即授权"。
            return False, REASON_ORIGIN_CHANGED
        if any(digest not in seen for digest in digests):
            # 同址出现没登记过的 Key（宿主面板直接换 Key）：需要显式保存。
            return False, REASON_UNREGISTERED
        if any(seen.get(digest) != origin for digest in digests):
            return False, REASON_ORIGIN_CHANGED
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
        group = group_fingerprint(api_keys)
        groups = entry.get("groups") or {}
        if group and group in groups:
            return groups.get(group) != origin
        if entry.get("opaque"):
            return entry.get("origin") != origin
        seen = entry.get("seen") or {}
        return any(seen.get(digest, origin) != origin for digest in digests)

    def remember(self, node_id: str, base_url: str, api_keys) -> tuple[bool, str]:
        """显式登记/轮换：只由插件管理台里**保存该节点**触发。

        返回 ``(persisted, reason)``。``persisted`` 为假表示这条归属**没有**写进状态
        文件；调用方必须如实告诉用户（不能把失败报告成成功），运行时也会按
        ``credential_binding_unpersisted`` 拒绝该节点，直到能写为止。
        """
        node_id = str(node_id or "")
        origin = origin_of(base_url)
        digests = key_digests(api_keys)
        if not node_id or not origin or not digests:
            return True, ""
        if self.load_error or node_id in self.broken:
            # 读不出/读不懂既有绑定：不登记、不改写，交给人工恢复。
            return False, REASON_UNREADABLE
        entry = self.entries.get(node_id)
        if entry is None:
            return self._register_new(node_id, origin, digests)
        group = group_fingerprint(api_keys)
        groups = entry.get("groups") or {}
        if group and group in groups:
            if groups.get(group) == origin:
                # 已能证明的原组：原址上本来就是可信的，不需要任何写入。
                return True, ""
            return False, REASON_ORIGIN_CHANGED
        if entry.get("opaque"):
            group = str(entry.get("group") or "")
            if group and group == group_fingerprint(api_keys):
                if entry.get("origin") == origin:
                    # 已可证明的原组：不需要任何写入。
                    return True, ""
                # 同一组旧凭据被搬到别的主机：不构成"换了新凭据"，保持原绑定不动。
                return False, REASON_ORIGIN_CHANGED
            return self._adopt_keys(node_id, entry, origin, digests, api_keys)
        seen = entry.get("seen") or {}
        if any(seen.get(digest, origin) != origin for digest in digests):
            # 提交的 Key 里有以前绑定在别的主机上的：换域沿用旧凭据，不重新授权。
            return False, REASON_ORIGIN_CHANGED
        if entry.get("origin") == origin and all(digest in seen for digest in digests):
            # 这次保存没有改变归属：一个字节都不写。
            return True, ""
        return self._adopt_keys(node_id, entry, origin, digests, api_keys)

    def _register_new(self, node_id: str, origin: str, digests) -> tuple[bool, str]:
        """首次登记：写成功才算数（先落盘、再放行）。"""
        was_dirty = node_id in self._dirty
        self.entries[node_id] = _entry(origin, digests)
        self._dirty.add(node_id)
        if self._commit(node_id, None, was_dirty=was_dirty):
            return True, ""
        return False, REASON_UNPERSISTED

    def _adopt_keys(
        self, node_id: str, entry: dict, origin: str, digests, submitted_keys=(),
    ) -> tuple[bool, str]:
        """把这次保存的归属并入记录（新 Key / 新主机 / 旧组换新），要求写成功。"""
        previous = copy.deepcopy(entry)
        was_dirty = node_id in self._dirty
        seen = dict(entry.get("seen") or {})
        groups = dict(entry.get("groups") or {})
        entry.pop("opaque", None)
        entry.pop("group", None)
        for digest in digests:
            seen[digest] = origin
        entry["origin"] = origin
        entry["seen"] = seen
        entry["keys"] = sorted(seen)
        submitted_group = group_fingerprint(submitted_keys)
        if submitted_group:
            # 用户在实际保存里明确提交过这一组：连同它落盘的 origin 一起记住。
            groups[submitted_group] = origin
        if groups:
            entry["groups"] = groups
        self._dirty.add(node_id)
        if self._commit(node_id, previous, was_dirty=was_dirty):
            return True, ""
        return False, REASON_UNPERSISTED

    def validate_rename(self, old_id: str, new_id: str) -> None:
        """Preflight both identities without touching on-disk provenance."""
        if not old_id or not new_id or old_id == new_id:
            raise ValueError("节点标识无效")
        if self.load_error or old_id in self.broken:
            raise ValueError("原节点凭据归属不可读取")
        if new_id in self._raw_nodes or new_id in self.entries or new_id in self.broken:
            raise ValueError("目标节点标识已有凭据归属历史")

    def rename(self, old_id: str, new_id: str) -> str:
        """Atomically move persisted provenance without reauthorizing a key."""
        self.validate_rename(old_id, new_id)
        if old_id not in self.entries:
            return "absent"

        # 整条移动原始形状，保留旧版 opaque / 逐把及整组历史、未知字段；不做升级。
        nodes = dict(self._raw_nodes)
        nodes[new_id] = nodes.pop(old_id)
        if not self._write_nodes(nodes, self._file_version):
            raise OSError("节点凭据归属改名未落盘")
        self._raw_nodes = nodes
        self.entries[new_id] = self.entries.pop(old_id)
        if old_id in self._legacy_v2_upgrade:
            self._legacy_v2_upgrade.remove(old_id)
            self._legacy_v2_upgrade.add(new_id)
        return "renamed"

    def forget(self, node_id: str) -> tuple[str, str]:
        """删除一条节点绑定，返回 ``(状态, 原因码)``。

        状态只有四种，调用方不得把「没抛异常」当成删除成功：

        * ``FORGET_DELETED``：记录原本存在，且删除已落盘；
        * ``FORGET_ABSENT``：记录原本就不存在，磁盘未发生删除；
        * ``FORGET_UNPERSISTED``：删除写盘失败，内存记录已恢复，磁盘仍有该条；
        * ``FORGET_UNREADABLE``：整个状态文件或该条记录不可判定，不尝试删除。

        与 ``remember()`` 一样，只有 ``_commit`` 返回真才算数；删除失败必须让调用方
        知道记录还在，不能用「没有异常」冒充已清除。
        """
        node_id = str(node_id)
        if self.load_error or node_id in self.broken:
            return FORGET_UNREADABLE, REASON_UNREADABLE
        entry = self.entries.get(node_id)
        if entry is None:
            return FORGET_ABSENT, ""
        was_dirty = node_id in self._dirty
        self.entries.pop(node_id, None)
        self._dirty.add(node_id)
        # 删除失败就恢复内存里的记录：磁盘上还有这条，内存不该假装它已经没了。
        if self._commit(node_id, copy.deepcopy(entry), was_dirty=was_dirty):
            return FORGET_DELETED, ""
        return FORGET_UNPERSISTED, REASON_UNPERSISTED
