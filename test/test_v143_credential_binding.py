"""v1.4.3（T8-F2 / R7-F1）：节点凭据与目标主机绑定。

被测对象是**真实代码路径**：

* ``core/credential_binding.CredentialBindings`` —— 出站前的只读复核
  （``check``）与两个保存入口触发的显式登记（``remember``）；
* ``services.scheduler._credential_scoped`` / ``invoke`` —— 运行时闸门与运维探针
  路径同一套判定（拒绝时只停受影响节点，且给无密原因与恢复路径）。

v1.4.3 的边界（R7-F1）：**读与写分开**。

1. 普通加载、重载、任务调度只做只读复核：没有可信记录就拒绝
   （``credential_binding_unregistered``），绝不按"当前配置里的地址"自动登记；
2. 只有插件管理台里**显式保存该节点**（新建 / 重填 Key / 改地址 / 清空）才会调用
   ``remember``，并且写成功才算数（``credential_binding_unpersisted``）；
3. 旧格式按**自己的记录**判定：v1 用旧写入方的整组指纹证明"同一原址 + 精确原组"，
   v2 的每行自带 ``origin + 逐把指纹``；两者都不靠当前配置补历史。

所有 Key 都是合成值，状态文件只写指纹，断言里检查文件**不含明文**。
"""

import hashlib
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from imago_fusion.core import credential_binding as credential_binding_module
from imago_fusion.core.credential_binding import (
    BINDING_FILE,
    BINDING_VERSION,
    FORGET_ABSENT,
    FORGET_DELETED,
    FORGET_UNPERSISTED,
    FORGET_UNREADABLE,
    REASON_ORIGIN_CHANGED,
    REASON_UNPERSISTED,
    REASON_UNREADABLE,
    REASON_UNREGISTERED,
    CredentialBindings,
    group_fingerprint,
    key_digests,
    origin_of,
    recovery_hint,
)
from imago_fusion.core.errors import ConfigurationError, ProviderError
from imago_fusion.core.models import (
    DrawTask,
    GenerationRequest,
    ProviderConfig,
    RuntimeConfig,
)
from imago_fusion.services import scheduler as scheduler_module

HOST_A = "https://host-a.example.invalid/v1"
HOST_B = "https://host-b.example.invalid/v1"
HOST_C = "https://host-c.example.invalid/v1"
KEYS_OLD = ("sk-old-1", "sk-old-2")
KEYS_NEW = ("sk-new-9",)
KEYS_OTHER = ("sk-other-7",)


def _provider(
    node_id: str = "node_a",
    *,
    base_url: str = HOST_A,
    api_keys=KEYS_OLD,
    api_type: str = "custom_endpoint",
    enabled: bool = True,
) -> ProviderConfig:
    return ProviderConfig(
        node_id,
        api_type,
        base_url,
        tuple(api_keys),
        model="model-a",
        enabled=enabled,
    )


def bindings_check(root: pathlib.Path, **kwargs) -> tuple[bool, str]:
    """每次都用**新实例**检查，等价于"重新加载插件后再用一次凭据"。"""
    return CredentialBindings(root).check(_provider(**kwargs))


def write_failure():
    """让状态文件的原子写入失败（目录只读/磁盘满的等价物）。"""
    return mock.patch.object(
        credential_binding_module.tempfile,
        "mkstemp",
        side_effect=PermissionError("read-only file system"),
    )


def legacy_v1_fingerprint(api_keys) -> str:
    """``55613e84790b``（R4 之前的历史 writer）写出的整组指纹：短哈希，不含明文。"""
    keys = [str(item) for item in (api_keys or ()) if str(item).strip()]
    if not keys:
        return ""
    return hashlib.sha256("\x00".join(keys).encode("utf-8")).hexdigest()[:16]


def write_legacy_v1(root: pathlib.Path, nodes: dict) -> str:
    """按历史 writer 的真实结构生成 v1 状态。

    ``{"version": 1, "nodes": {id: {"origin": …, "key_fingerprint": …}}}`` —— 字段名
    与指纹算法都照抄旧实现（生成过程不经过被测模块），否则测的就不是历史形状。
    """
    state = {
        "version": 1,
        "nodes": {
            node_id: {
                "origin": origin_of(base_url),
                "key_fingerprint": legacy_v1_fingerprint(api_keys),
            }
            for node_id, (base_url, api_keys) in nodes.items()
        },
    }
    text = json.dumps(state, ensure_ascii=False, sort_keys=True)
    (root / BINDING_FILE).write_text(text, encoding="utf-8")
    return text


def write_legacy_v2(root: pathlib.Path, nodes: dict) -> str:
    """按 ``95668a4b``（format 2 writer）的真实结构生成 v2 状态。

    v2 只写 ``{"version": 2, "nodes": {id: {"origin", "keys"}}}``：``keys`` 是逐把
    短哈希（与 v3 同一算法），但**没有** ``seen`` —— 每条记录的归属只能由它自己
    保存的 ``origin`` 推出。
    """
    state = {
        "version": 2,
        "nodes": {
            node_id: {
                "origin": origin_of(base_url),
                "keys": list(key_digests(api_keys)),
            }
            for node_id, (base_url, api_keys) in nodes.items()
        },
    }
    text = json.dumps(state, ensure_ascii=False, sort_keys=True)
    (root / BINDING_FILE).write_text(text, encoding="utf-8")
    return text


def _runtime(providers=(), **kwargs) -> RuntimeConfig:
    return RuntimeConfig(providers=tuple(providers), **kwargs)


def _task() -> DrawTask:
    return DrawTask("task-0001", "umo", GenerationRequest("画面需求"))


class DummySession:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _Adapter:
    calls = []

    def __init__(self, config):
        self.config = config

    async def generate(self, session, request, key):
        type(self).calls.append((self.config.id, key, len(request.references)))
        return []


class OriginTests(unittest.TestCase):
    def test_origin_normalizes_scheme_host_and_port(self):
        self.assertEqual(origin_of(HOST_A), "https://host-a.example.invalid:443")
        self.assertEqual(origin_of("http://[::1]:8080/v1"), "http://[::1]:8080")
        # 路径/查询不参与：同主机换端点不算换域。
        self.assertEqual(origin_of(HOST_A), origin_of("https://host-a.example.invalid/v1beta"))
        for blank in ("", "   ", "/v1", "ftp://x/y", "not a url"):
            self.assertEqual(origin_of(blank), "")

    def test_key_digests_are_per_key_and_order_independent(self):
        self.assertEqual(key_digests(KEYS_OLD), key_digests(tuple(reversed(KEYS_OLD))))
        self.assertEqual(len(key_digests(KEYS_OLD)), 2)
        self.assertNotEqual(key_digests(KEYS_OLD), key_digests(KEYS_NEW))
        for digest in key_digests(KEYS_OLD):
            self.assertNotIn("sk-", digest)

    def test_group_fingerprint_matches_the_historical_writer(self):
        """v1 整组指纹必须与 ``55613e84790b`` 的算法逐字节一致。"""
        self.assertEqual(group_fingerprint(KEYS_OLD), legacy_v1_fingerprint(KEYS_OLD))
        self.assertEqual(group_fingerprint(("  ", "")), "")
        # 顺序敏感：这正是旧格式"整组"语义，用来区分"精确原组"与"换了新组"。
        self.assertNotEqual(group_fingerprint(KEYS_OLD), group_fingerprint(tuple(reversed(KEYS_OLD))))


class ReadOnlyCheckTests(unittest.TestCase):
    """出站判定是只读的：读不出来的东西不会被"顺手"登记或改写。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def state(self) -> dict:
        return json.loads((self.root / BINDING_FILE).read_text(encoding="utf-8"))

    def raw(self) -> bytes:
        return (self.root / BINDING_FILE).read_bytes()

    def test_unregistered_node_is_refused_without_writing_anything(self):
        """首次绘图（或上次登记没写成）⇒ 拒绝，且不创建状态文件。"""
        self.assertEqual(bindings_check(self.root), (False, REASON_UNREGISTERED))
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_repeated_checks_never_create_a_binding(self):
        for _ in range(3):
            self.assertEqual(bindings_check(self.root), (False, REASON_UNREGISTERED))
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_explicit_registration_then_allows(self):
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (True, ""))
        self.assertEqual(bindings.check(_provider()), (True, ""))
        self.assertEqual(bindings_check(self.root), (True, ""))
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        self.assertEqual(state["nodes"]["node_a"]["origin"], origin_of(HOST_A))
        # 只写指纹，绝不写明文。
        text = self.raw().decode("utf-8")
        for key in KEYS_OLD:
            self.assertNotIn(key, text)

    def test_host_change_after_registration_is_refused(self):
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        self.assertEqual(
            bindings_check(self.root, base_url=HOST_B), (False, REASON_ORIGIN_CHANGED),
        )

    def test_same_host_path_change_is_allowed(self):
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        self.assertEqual(
            bindings_check(self.root, base_url="https://host-a.example.invalid/v1beta"),
            (True, ""),
        )

    def test_multi_key_reorder_is_still_the_same_credentials(self):
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        self.assertEqual(
            bindings_check(self.root, api_keys=tuple(reversed(KEYS_OLD))), (True, ""),
        )

    def test_unseen_key_at_same_host_requires_explicit_save(self):
        """宿主面板直接换 Key：没有显式登记就不放行，也不静默补写。"""
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        before = self.raw()
        self.assertEqual(
            bindings_check(self.root, api_keys=KEYS_OLD + KEYS_NEW), (False, REASON_UNREGISTERED),
        )
        self.assertEqual(self.raw(), before)

    def test_native_and_keyless_nodes_are_not_managed(self):
        for provider in (
            _provider(api_type="astrbot_native"),
            _provider(api_keys=()),
            _provider(base_url="/relative/v1"),
        ):
            bindings = CredentialBindings(self.root)
            self.assertEqual(bindings.check(provider), (True, ""))
            # 原生/无 Key/相对地址：登记入口也不写状态文件。
            self.assertEqual(bindings.remember(provider.id, "", provider.api_keys), (True, ""))
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_state_file_holds_no_plaintext_keys_and_is_private(self):
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        path = self.root / BINDING_FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("sk-old", text)
        self.assertIn(key_digests(KEYS_OLD)[0], text)

    def test_origin_change_blocked_is_a_pure_mirror(self):
        bindings = CredentialBindings(self.root)
        self.assertFalse(bindings.origin_change_blocked("node_a", HOST_A, KEYS_OLD))
        bindings.remember("node_a", HOST_A, KEYS_OLD)
        before = self.raw()
        self.assertFalse(bindings.origin_change_blocked("node_a", HOST_B, KEYS_NEW))
        self.assertTrue(bindings.origin_change_blocked("node_a", HOST_B, KEYS_OLD))
        self.assertEqual(self.raw(), before)


class LegacyStateTests(unittest.TestCase):
    """旧格式按自己的记录判定，绝不靠当前配置补历史。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def state(self) -> dict:
        return json.loads((self.root / BINDING_FILE).read_text(encoding="utf-8"))

    def raw(self) -> bytes:
        return (self.root / BINDING_FILE).read_bytes()

    def test_v1_exact_group_opens_without_writing(self):
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        before = self.raw()
        self.assertEqual(bindings_check(self.root), (True, ""))
        # 只读复核不升级、不改字节：可证的原组不需要任何写入。
        self.assertEqual(self.raw(), before)
        self.assertEqual(self.state()["version"], 1)

    def test_v1_different_group_at_same_host_is_not_authorized(self):
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        before = self.raw()
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_NEW), (False, REASON_UNREGISTERED))
        self.assertEqual(self.raw(), before)

    def test_v1_other_origin_is_refused(self):
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        self.assertEqual(
            bindings_check(self.root, base_url=HOST_B), (False, REASON_ORIGIN_CHANGED),
        )

    def test_v1_sibling_survives_a_registration_write(self):
        """给别的节点登记，不能把尚未使用的 v1 记录改写成半成品。"""
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        original = self.state()["nodes"]["node_a"]
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_b", HOST_B, KEYS_OTHER), (True, ""))
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        self.assertEqual(state["nodes"]["node_a"], original)
        self.assertEqual(bindings_check(self.root), (True, ""))
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_NEW), (False, REASON_UNREGISTERED))

    def test_v2_siblings_keep_their_origin_after_a_registration_write(self):
        write_legacy_v2(
            self.root,
            {
                "node_a": (HOST_A, KEYS_OLD),
                "node_b": (HOST_B, ("sk-v2-b",)),
                "node_c": (HOST_C, ("sk-v2-c",)),
            },
        )
        # 不写盘的读取要原样通过，且文件一字节不变。
        before = self.raw()
        for node_id, host, keys in (
            ("node_a", HOST_A, KEYS_OLD),
            ("node_b", HOST_B, ("sk-v2-b",)),
            ("node_c", HOST_C, ("sk-v2-c",)),
        ):
            self.assertEqual(bindings_check(self.root, node_id=node_id, base_url=host, api_keys=keys), (True, ""))
        self.assertEqual(self.raw(), before)

        # 显式轮换 node_a：整份文件升到 v3，未动的兄弟必须无损升级而不是被当成坏历史。
        bindings = CredentialBindings(self.root)
        self.assertEqual(
            bindings.remember("node_a", HOST_A, ("sk-v2-a1", "sk-v2-a3")), (True, ""),
        )
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        for node_id, host, keys in (
            ("node_b", HOST_B, ("sk-v2-b",)),
            ("node_c", HOST_C, ("sk-v2-c",)),
        ):
            entry = state["nodes"][node_id]
            self.assertEqual(entry["origin"], origin_of(host))
            self.assertEqual(entry["keys"], list(key_digests(keys)))
            self.assertEqual(entry["seen"], {key_digests(keys)[0]: origin_of(host)})
        self.assertNotIn("node_b", CredentialBindings(self.root).broken)
        self.assertEqual(
            bindings_check(self.root, node_id="node_b", base_url=HOST_B, api_keys=("sk-v2-b",)),
            (True, ""),
        )
        # 旧 Key 仍然只能在原主机使用。
        self.assertEqual(
            bindings_check(self.root, node_id="node_b", base_url=HOST_C, api_keys=("sk-v2-b",)),
            (False, REASON_ORIGIN_CHANGED),
        )


    # -- R9（R8-F3）：v1 整组证明不能因合法轮换/正常写盘而丢失 ------------------
    def test_v1_group_stays_pinned_after_a_same_origin_rotation(self):
        """一次成功的同址明示轮换：新组可用，历史精确整组仍绑在它自己的原归属。"""
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        fingerprint = legacy_v1_fingerprint(KEYS_OLD)
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_NEW), (True, ""))
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        # 原组与原归属的关系被留在文件里，而不是随往后的正常写盘消失。
        self.assertEqual(state["nodes"]["node_a"]["groups"][fingerprint], origin_of(HOST_A))
        # 重新实例化（真实重载）后：新组可用，旧精确整组仍只在原归属可用。
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_NEW), (True, ""))
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_OLD), (True, ""))
        self.assertEqual(
            bindings_check(self.root, base_url=HOST_B, api_keys=KEYS_OLD),
            (False, REASON_ORIGIN_CHANGED),
        )
        # 保存镜像与显式登记都按同一保守判据：旧组去别的主机不产生新许可。
        self.assertTrue(
            CredentialBindings(self.root).origin_change_blocked("node_a", HOST_C, KEYS_OLD),
        )
        before = self.raw()
        self.assertEqual(
            CredentialBindings(self.root).remember("node_a", HOST_B, KEYS_OLD),
            (False, REASON_ORIGIN_CHANGED),
        )
        self.assertEqual(self.raw(), before)

    def test_historical_group_survives_reload_and_second_rotation(self):
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        fingerprint = legacy_v1_fingerprint(KEYS_OLD)
        self.assertEqual(
            CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_NEW), (True, ""),
        )
        # 第二次同址轮换（另一次正常写盘）：历史证明仍在，且逐把归属不被改写。
        self.assertEqual(
            CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OTHER), (True, ""),
        )
        entry = self.state()["nodes"]["node_a"]
        self.assertEqual(entry["groups"][fingerprint], origin_of(HOST_A))
        self.assertEqual(
            bindings_check(self.root, api_keys=KEYS_OTHER), (True, ""),
        )
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_OLD), (True, ""))
        self.assertEqual(
            bindings_check(self.root, base_url=HOST_B, api_keys=KEYS_OLD),
            (False, REASON_ORIGIN_CHANGED),
        )

    def test_group_proof_is_not_lost_by_unrelated_writes(self):
        """别的节点登记/轮换写盘，不许把这条历史证明顺手丢掉。"""
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        fingerprint = legacy_v1_fingerprint(KEYS_OLD)
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_b", HOST_B, KEYS_OTHER), (True, ""))
        # node_a 仍是尚未使用的 v1 原对象（原样保留），可证的原组照旧可用。
        self.assertEqual(self.state()["nodes"]["node_a"]["key_fingerprint"], fingerprint)
        self.assertEqual(bindings_check(self.root), (True, ""))
        # 之后真正轮换 node_a，历史证明照样落盘。
        self.assertEqual(
            CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_NEW), (True, ""),
        )
        self.assertEqual(
            self.state()["nodes"]["node_a"]["groups"][fingerprint], origin_of(HOST_A),
        )


class BrokenStateTests(unittest.TestCase):
    """已存在但不可判定的记录：只停这一条，按字节保留，绝不重写。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write_state(self, state: dict) -> str:
        text = json.dumps(state)
        (self.root / BINDING_FILE).write_text(text, encoding="utf-8")
        return text

    def raw(self) -> bytes:
        return (self.root / BINDING_FILE).read_bytes()

    def test_unreadable_file_blocks_managed_nodes_and_is_not_rewritten(self):
        (self.root / BINDING_FILE).write_text("{not json", encoding="utf-8")
        before = self.raw()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (False, REASON_UNREADABLE))
        self.assertEqual(self.raw(), before)
        self.assertEqual(bindings.check(_provider(api_type="astrbot_native")), (True, ""))

    def test_entry_without_origin_is_not_registered_by_save(self):
        self.write_state({"version": 3, "nodes": {"node_a": {"origin": "", "keys": list(key_digests(KEYS_OLD))}}})
        before = self.raw()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.broken.get("node_a"), "origin")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (False, REASON_UNREADABLE))
        self.assertEqual(self.raw(), before)

    def test_broken_keys_shape_is_isolated(self):
        self.write_state({"version": 3, "nodes": {"node_a": {"origin": origin_of(HOST_A), "keys": "nope"}}})
        before = self.raw()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.broken.get("node_a"), "keys")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (False, REASON_UNREADABLE))
        self.assertEqual(self.raw(), before)

    def test_damaged_history_is_isolated_and_never_rebuilt(self):
        self.write_state(
            {
                "version": 3,
                "nodes": {
                    "node_a": {
                        "origin": origin_of(HOST_A),
                        "keys": list(key_digests(KEYS_OLD)),
                        "seen": {key_digests(KEYS_OLD)[0]: ""},
                    },
                    "node_b": {
                        "origin": origin_of(HOST_B),
                        "keys": list(key_digests(KEYS_OTHER)),
                        "seen": {key_digests(KEYS_OTHER)[0]: origin_of(HOST_B)},
                    },
                },
            }
        )
        before = self.raw()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.broken.get("node_a"), "history")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        # 健康兄弟照常，且保存别的节点不会改写坏记录。
        self.assertEqual(
            bindings.check(_provider(node_id="node_b", base_url=HOST_B, api_keys=KEYS_OTHER)),
            (True, ""),
        )
        self.assertEqual(bindings.remember("node_c", HOST_C, KEYS_NEW), (True, ""))
        self.assertEqual(json.loads(self.raw())["nodes"]["node_a"], json.loads(before)["nodes"]["node_a"])

    def test_v3_record_without_history_is_not_rebuilt_from_keys(self):
        self.write_state({"version": 3, "nodes": {"node_a": {"origin": origin_of(HOST_A), "keys": list(key_digests(KEYS_OLD))}}})
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.broken.get("node_a"), "history")
        self.assertEqual(bindings.entries, {})
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))

    def test_deleting_the_state_file_re_registers_via_explicit_save(self):
        (self.root / BINDING_FILE).write_text("{not json", encoding="utf-8")
        (self.root / BINDING_FILE).unlink()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREGISTERED))
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (True, ""))
        self.assertEqual(bindings_check(self.root), (True, ""))


class ForgetTests(unittest.TestCase):
    """删除回执：删掉了、本来没有、删失败、不可判定必须分开。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_deleted_record_is_really_removed_from_disk(self):
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (True, ""))
        self.assertEqual(bindings.forget("node_a"), (FORGET_DELETED, ""))
        reloaded = CredentialBindings(self.root)
        self.assertNotIn("node_a", reloaded.entries)
        self.assertEqual(reloaded.check(_provider()), (False, REASON_UNREGISTERED))
        # 删除也是持久化：文件里不能还留着能出站的记录。
        state = json.loads((self.root / BINDING_FILE).read_text(encoding="utf-8"))
        self.assertNotIn("node_a", state.get("nodes", {}))

    def test_absent_record_is_not_reported_as_deleted_or_failed(self):
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.forget("never_registered"), (FORGET_ABSENT, ""))
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_failed_delete_keeps_the_record_usable(self):
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (True, ""))
        with write_failure():
            self.assertEqual(
                bindings.forget("node_a"), (FORGET_UNPERSISTED, REASON_UNPERSISTED),
            )
        # 内存恢复，磁盘上的记录也还在：下一次出站仍能通过原绑定。
        self.assertIn("node_a", bindings.entries)
        self.assertEqual(bindings_check(self.root), (True, ""))

    def test_unreadable_state_cannot_claim_a_delete(self):
        (self.root / BINDING_FILE).write_text("{not json", encoding="utf-8")
        before = (self.root / BINDING_FILE).read_bytes()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.forget("node_a"), (FORGET_UNREADABLE, REASON_UNREADABLE))
        self.assertEqual((self.root / BINDING_FILE).read_bytes(), before)

    def test_broken_entry_is_isolated_as_unreadable(self):
        state = {
            "version": 3,
            "nodes": {"node_a": {"origin": "", "keys": list(key_digests(KEYS_OLD))}},
        }
        (self.root / BINDING_FILE).write_text(json.dumps(state), encoding="utf-8")
        before = (self.root / BINDING_FILE).read_bytes()
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.forget("node_a"), (FORGET_UNREADABLE, REASON_UNREADABLE))
        self.assertEqual((self.root / BINDING_FILE).read_bytes(), before)


class RegistrationTests(unittest.TestCase):
    """显式登记 / 轮换：写成功才算数，失败如实回报且不留后门。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def state(self) -> dict:
        return json.loads((self.root / BINDING_FILE).read_text(encoding="utf-8"))

    def raw(self) -> bytes:
        return (self.root / BINDING_FILE).read_bytes()

    def test_remember_registers_and_reports_persisted(self):
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_OLD), (True, ""))
        self.assertEqual(bindings.check(_provider()), (True, ""))
        self.assertEqual(self.state()["nodes"]["node_a"]["seen"], {
            digest: origin_of(HOST_A) for digest in key_digests(KEYS_OLD)
        })

    def test_remember_with_old_keys_at_new_host_is_refused_and_keeps_binding(self):
        bindings = CredentialBindings(self.root)
        bindings.remember("node_a", HOST_A, KEYS_OLD)
        before = self.raw()
        self.assertEqual(
            bindings.remember("node_a", HOST_B, KEYS_OLD), (False, REASON_ORIGIN_CHANGED),
        )
        self.assertEqual(self.raw(), before)
        self.assertEqual(bindings.check(_provider()), (True, ""))

    def test_remember_with_brand_new_keys_rebinds_and_keeps_history(self):
        bindings = CredentialBindings(self.root)
        bindings.remember("node_a", HOST_A, KEYS_OLD)
        self.assertEqual(bindings.remember("node_a", HOST_B, KEYS_NEW), (True, ""))
        self.assertEqual(bindings_check(self.root, base_url=HOST_B, api_keys=KEYS_NEW), (True, ""))
        # 历史归属不会被合法轮换抹掉：旧 Key 在任何别的主机（含换回旧地址）都不能出站。
        for host in (HOST_A, HOST_C):
            self.assertEqual(
                bindings_check(self.root, base_url=host, api_keys=KEYS_OLD),
                (False, REASON_ORIGIN_CHANGED),
            )

    def test_remember_write_failure_reports_and_rolls_back(self):
        bindings = CredentialBindings(self.root)
        with write_failure():
            self.assertEqual(
                bindings.remember("node_a", HOST_A, KEYS_OLD), (False, REASON_UNPERSISTED),
            )
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREGISTERED))
        self.assertFalse((self.root / BINDING_FILE).exists())
        self.assertEqual(recovery_hint(REASON_UNPERSISTED), recovery_hint(REASON_UNPERSISTED))
        self.assertNotIn("sk-", recovery_hint(REASON_UNPERSISTED))

    def test_failed_registration_is_not_authorized_by_a_later_reload(self):
        """R7-F1a：首绑没写成，恢复可写后只普通重载也不能把当前地址当成授权。"""
        with write_failure():
            CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        self.assertFalse((self.root / BINDING_FILE).exists())
        # "恢复可写 + 宿主把地址改走 + 普通重载"：只读复核，绝不自动固定新址。
        self.assertEqual(bindings_check(self.root, base_url=HOST_B), (False, REASON_UNREGISTERED))
        self.assertFalse((self.root / BINDING_FILE).exists())
        # 只有显式重新提交（不核对就等于把新址当授权）才会建立归属。
        explicit = CredentialBindings(self.root)
        self.assertEqual(explicit.remember("node_a", HOST_A, KEYS_OLD), (True, ""))
        self.assertEqual(bindings_check(self.root, base_url=HOST_A), (True, ""))
        self.assertEqual(bindings_check(self.root, base_url=HOST_B), (False, REASON_ORIGIN_CHANGED))

    def test_failed_proposal_is_not_activated_by_later_reads(self):
        """R7-F1b：新址+新 Key 的提案写盘失败后，任何普通读取/重载都不能激活它。"""
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        before = self.raw()
        bindings = CredentialBindings(self.root)
        with write_failure():
            self.assertEqual(
                bindings.remember("node_a", HOST_B, KEYS_NEW), (False, REASON_UNPERSISTED),
            )
        self.assertEqual(self.raw(), before)
        # 配置里已经是新址，但归属没落盘：出站拒绝，且不会在读取时补写。
        for _ in range(2):
            self.assertEqual(
                bindings_check(self.root, base_url=HOST_B, api_keys=KEYS_NEW),
                (False, REASON_ORIGIN_CHANGED),
            )
        self.assertEqual(self.raw(), before)
        # 旧归属仍然有效（健康路径不受牵连）。
        self.assertEqual(bindings_check(self.root), (True, ""))
        # 显式重试成功后才允许新址。
        self.assertEqual(CredentialBindings(self.root).remember("node_a", HOST_B, KEYS_NEW), (True, ""))
        self.assertEqual(bindings_check(self.root, base_url=HOST_B, api_keys=KEYS_NEW), (True, ""))

    def test_v1_new_group_after_failed_write_stays_refused(self):
        """R7-F1c：同址换成不同的一组 Key，写盘失败时不能当成"可证的原组"。"""
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        before = self.raw()
        bindings = CredentialBindings(self.root)
        with write_failure():
            self.assertEqual(
                bindings.remember("node_a", HOST_A, KEYS_NEW), (False, REASON_UNPERSISTED),
            )
        self.assertEqual(self.raw(), before)
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_NEW), (False, REASON_UNREGISTERED))
        # 精确原组仍可用（不需要写盘）。
        self.assertEqual(bindings_check(self.root), (True, ""))
        # 写能力恢复后显式保存才登记新组。
        self.assertEqual(CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_NEW), (True, ""))
        self.assertEqual(bindings_check(self.root, api_keys=KEYS_NEW), (True, ""))

    def test_rotation_write_failure_keeps_the_old_trusted_state(self):
        bindings = CredentialBindings(self.root)
        bindings.remember("node_a", HOST_A, KEYS_OLD)
        before = self.raw()
        with write_failure():
            self.assertEqual(
                bindings.remember("node_a", HOST_A, ("sk-old-1", "sk-old-3")),
                (False, REASON_UNPERSISTED),
            )
        self.assertEqual(self.raw(), before)
        self.assertEqual(bindings.check(_provider()), (True, ""))
        self.assertEqual(bindings_check(self.root, api_keys=("sk-old-1", "sk-old-3")), (False, REASON_UNREGISTERED))

    def test_failed_write_leaves_no_temp_files_and_no_plaintext(self):
        with write_failure():
            CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        left = sorted(item.name for item in self.root.iterdir())
        self.assertEqual(left, [])
        # 正常写一次之后，文件里仍然没有明文。
        CredentialBindings(self.root).remember("node_a", HOST_A, KEYS_OLD)
        text = (self.root / BINDING_FILE).read_text(encoding="utf-8")
        for key in KEYS_OLD:
            self.assertNotIn(key, text)


class SchedulerGateTests(unittest.IsolatedAsyncioTestCase):
    """运行时闸门：拒绝只停受影响节点，且调度与运维探针两条路径一致。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        _Adapter.calls = []
        self._saved = scheduler_module.ADAPTERS.get("custom_endpoint")
        scheduler_module.ADAPTERS["custom_endpoint"] = _Adapter

    def tearDown(self):
        if self._saved is not None:
            scheduler_module.ADAPTERS["custom_endpoint"] = self._saved

    def _scheduler(self, runtime: RuntimeConfig, bindings):
        self.runtime = runtime
        self.scheduler = scheduler_module.TaskScheduler(
            lambda: self.runtime,
            DummySession(),
            lambda *_: True,
            lambda *_: None,
            bindings=bindings,
        )
        self.addAsyncCleanup(self.scheduler.close)
        return self.scheduler

    async def test_unregistered_node_is_skipped_with_keyless_reason(self):
        bindings = CredentialBindings(self.root)
        scheduler = self._scheduler(_runtime([_provider()]), bindings)
        task = _task()
        allowed = scheduler._credential_scoped(task, [_provider()])
        self.assertEqual(allowed, [])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNREGISTERED}"])

    async def test_all_nodes_rejected_raises_configuration_error_without_adapter_calls(self):
        bindings = CredentialBindings(self.root)
        scheduler = self._scheduler(_runtime([_provider()]), bindings)
        with self.assertRaises(ConfigurationError):
            await scheduler._generate(_task())
        self.assertEqual(_Adapter.calls, [])

    async def test_probe_invoke_path_is_gated_too(self):
        bindings = CredentialBindings(self.root)
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), bindings)
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(provider, GenerationRequest("QA synthetic endpoint check"))
        self.assertEqual(caught.exception.code, REASON_UNREGISTERED)
        self.assertEqual(_Adapter.calls, [])

    async def test_unregistered_node_gets_no_request_but_healthy_registered_node_draws(self):
        bindings = CredentialBindings(self.root)
        bindings.remember("node_b", HOST_B, KEYS_OTHER)
        moved = _provider()
        healthy = _provider(node_id="node_b", base_url=HOST_B, api_keys=KEYS_OTHER)
        scheduler = self._scheduler(_runtime([moved, healthy]), bindings)
        task = _task()
        self.assertEqual(scheduler._credential_scoped(task, [moved, healthy]), [healthy])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNREGISTERED}"])
        await scheduler.invoke(healthy, GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 1)
        self.assertEqual(_Adapter.calls[0][0], "node_b")

    async def test_registered_node_draws_then_host_change_is_refused(self):
        bindings = CredentialBindings(self.root)
        bindings.remember("node_a", HOST_A, KEYS_OLD)
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), bindings)
        await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 1)
        moved = _provider(base_url=HOST_B)
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(moved, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_ORIGIN_CHANGED)
        self.assertEqual(len(_Adapter.calls), 1)

    async def test_v1_exact_group_draws_once(self):
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), CredentialBindings(self.root))
        await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 1)

    async def test_rotated_v1_group_cannot_reach_another_origin(self):
        """轮换过之后，旧整组在别的主机仍然出站 0 次（调度与探针两条路径）。"""
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.remember("node_a", HOST_A, KEYS_NEW), (True, ""))
        rotated = _provider(api_keys=KEYS_NEW)
        scheduler = self._scheduler(_runtime([rotated]), bindings)
        await scheduler.invoke(rotated, GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 1)
        moved_old = _provider(base_url=HOST_B, api_keys=KEYS_OLD)
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(moved_old, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_ORIGIN_CHANGED)
        self.assertEqual(len(_Adapter.calls), 1)
        # 原址上的旧整组仍可用（历史证明未被轮换抹掉）。
        await scheduler.invoke(_provider(api_keys=KEYS_OLD), GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 2)

    async def test_v1_new_group_after_failed_write_blocks_both_paths(self):
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        before = (self.root / BINDING_FILE).read_bytes()
        switched = _provider(api_keys=KEYS_NEW)
        bindings = CredentialBindings(self.root)
        with write_failure():
            self.assertEqual(
                bindings.remember("node_a", HOST_A, KEYS_NEW), (False, REASON_UNPERSISTED),
            )
        self.assertEqual((self.root / BINDING_FILE).read_bytes(), before)
        task = _task()
        self.assertEqual(bindings.check(switched), (False, REASON_UNREGISTERED))
        scheduler = self._scheduler(_runtime([switched]), bindings)
        self.assertEqual(scheduler._credential_scoped(task, [switched]), [])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNREGISTERED}"])
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(switched, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_UNREGISTERED)
        self.assertEqual(_Adapter.calls, [])

    async def test_broken_entry_blocks_before_any_request_and_keeps_the_file(self):
        state = {"version": 3, "nodes": {"node_a": {"origin": "", "keys": list(key_digests(KEYS_OLD))}}}
        (self.root / BINDING_FILE).write_text(json.dumps(state), encoding="utf-8")
        before = (self.root / BINDING_FILE).read_bytes()
        provider = _provider()
        bindings = CredentialBindings(self.root)
        scheduler = self._scheduler(_runtime([provider]), bindings)
        task = _task()
        self.assertEqual(scheduler._credential_scoped(task, [provider]), [])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNREADABLE}"])
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_UNREADABLE)
        self.assertEqual(_Adapter.calls, [])
        self.assertEqual((self.root / BINDING_FILE).read_bytes(), before)
