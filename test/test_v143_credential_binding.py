"""v1.4.3（T8-F2）：节点凭据与目标主机绑定。

被测对象是**真实代码路径**：

* ``core/credential_binding.CredentialBindings`` —— 宿主管理页只改地址再重载时，
  插件必须在真正发请求之前发现"主机变了、Key 没换"；
* ``services.scheduler._credential_scoped`` / ``invoke`` —— 运行时闸门与运维探针
  路径同一套判定（拒绝时只停受影响节点，且给无密原因与恢复路径）。

两个保存入口都要保护：

1. 宿主管理页（``save_config`` + ``reload``）—— 绕过插件 WebAPI，插件唯一能插手的
   位置就是 ``initialize()`` 里的 ``bind_configured()`` + 每次使用前的 ``check()``；
2. 插件页（``integrations/web_api.py``）—— 保存时用 ``origin_change_blocked()``
   镜像判定，提交的 Key 若仍是旧主机用过的旧凭据也必须 400（见
   ``test_v143_panel.py``）。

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
    REASON_ORIGIN_CHANGED,
    REASON_UNPERSISTED,
    REASON_UNREADABLE,
    CredentialBindings,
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


def bindings_check(root: pathlib.Path) -> tuple[bool, str]:
    """每次都用**新实例**检查，等价于"重新加载插件后再用一次凭据"。"""
    return CredentialBindings(root).check(_provider())


def legacy_v1_fingerprint(api_keys) -> str:
    """``55613e84790b``（R4 之前的历史 writer）写出的整组指纹：短哈希，不含明文。"""
    keys = [str(item) for item in (api_keys or ()) if str(item).strip()]
    if not keys:
        return ""
    return hashlib.sha256("\x00".join(keys).encode("utf-8")).hexdigest()[:16]


def write_legacy_v1(root: pathlib.Path, nodes: dict) -> str:
    """按历史 writer 的真实结构生成 v1 状态：``{"version": 1, "nodes": {id: {origin, key_fingerprint}}}``。

    这里刻意照抄旧实现的字段名与指纹算法（而不是手写猜测），否则测的就不是"历史
    形状相符的旧绑定"。生成过程不经过被测模块。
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
    保存的 ``origin`` 推出。生成过程不经过被测模块。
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
        self.assertEqual(
            origin_of("http://[::1]:8080/v1"), "http://[::1]:8080",
        )
        # 路径/查询不参与：同主机换端点不算换域。
        self.assertEqual(origin_of(HOST_A), origin_of("https://host-a.example.invalid/v1beta"))
        for blank in ("", "   ", "/v1", "ftp://x/y", "not a url"):
            self.assertEqual(origin_of(blank), "")

    def test_key_digests_are_per_key_and_order_independent(self):
        self.assertEqual(key_digests(KEYS_OLD), key_digests(tuple(reversed(KEYS_OLD))))
        self.assertEqual(len(key_digests(KEYS_OLD)), 2)
        self.assertNotEqual(key_digests(KEYS_OLD), key_digests(KEYS_NEW))
        # 指纹不是明文，也不是明文的直接子串。
        for digest in key_digests(KEYS_OLD):
            self.assertNotIn("sk-", digest)


class BindingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def bindings(self) -> CredentialBindings:
        return CredentialBindings(self.root)

    def state(self) -> dict:
        return json.loads((self.root / BINDING_FILE).read_text(encoding="utf-8"))

    def real_v3_state(self, *providers) -> dict:
        """让**被测模块自己**写一次，拿到格式真实的 v3 记录（含完整 ``seen``）。

        手写"健康 v3"很容易漏掉历史字段，那样测的就不是"健康"而是同一种损坏。
        """
        CredentialBindings(self.root).bind_configured(list(providers) or [_provider()])
        return self.state()

    def write_state(self, state: dict) -> str:
        text = json.dumps(state)
        (self.root / BINDING_FILE).write_text(text, encoding="utf-8")
        return text

    def test_first_use_records_and_allows(self):
        bindings = self.bindings()
        self.assertEqual(bindings.check(_provider()), (True, ""))
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        self.assertEqual(state["nodes"]["node_a"]["origin"], origin_of(HOST_A))

    def test_node_that_never_drew_is_still_protected_after_reload(self):
        """宿主只改地址再重载：初始化登记的是**旧**主机，凭据不能跟过去。"""
        configured = self.bindings()
        configured.bind_configured([_provider()])  # initialize() 时固定原址
        reloaded = self.bindings()  # 新进程/重载后从状态文件恢复
        moved = _provider(base_url=HOST_B)
        self.assertEqual(reloaded.check(moved), (False, REASON_ORIGIN_CHANGED))
        self.assertEqual(reloaded.entries["node_a"]["origin"], origin_of(HOST_A))

    def test_bind_configured_never_overwrites_an_existing_binding(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        bindings.bind_configured([_provider(base_url=HOST_B)])  # 宿主改址后重载
        self.assertEqual(bindings.entries["node_a"]["origin"], origin_of(HOST_A))
        self.assertEqual(bindings.check(_provider(base_url=HOST_B)), (False, REASON_ORIGIN_CHANGED))

    def test_panel_saving_other_settings_does_not_reauthorize(self):
        """插件页只改别的设置：remember(同主机) 不得把绑定挪到新主机。"""
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        bindings.remember("node_a", HOST_A, KEYS_OLD)  # 保存了无关设置
        self.assertEqual(bindings.check(_provider(base_url=HOST_B))[0], False)

    def test_remember_with_old_keys_at_new_host_does_not_reauthorize(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        bindings.remember("node_a", HOST_B, KEYS_OLD)  # 绕过闸门的旧 Key 提交
        self.assertEqual(bindings.entries["node_a"]["origin"], origin_of(HOST_A))
        self.assertEqual(bindings.check(_provider(base_url=HOST_B)), (False, REASON_ORIGIN_CHANGED))

    def test_multi_key_reorder_is_still_the_same_credentials(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        reordered = _provider(base_url=HOST_B, api_keys=tuple(reversed(KEYS_OLD)))
        self.assertEqual(bindings.check(reordered), (False, REASON_ORIGIN_CHANGED))

    def test_partial_key_change_does_not_slip_through(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        partial = _provider(base_url=HOST_B, api_keys=("sk-old-1", "sk-brand-new"))
        self.assertEqual(bindings.check(partial), (False, REASON_ORIGIN_CHANGED))

    def test_adding_one_old_key_keeps_it_blocked(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        mixed = _provider(base_url=HOST_B, api_keys=("sk-brand-new", "sk-old-2"))
        self.assertEqual(bindings.check(mixed), (False, REASON_ORIGIN_CHANGED))

    def test_explicit_brand_new_keys_rebind(self):
        """显式全新 Key 可以在新主机生效，但**不抹掉**旧 Key 的历史归属（F2a）。"""
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        fresh = _provider(base_url=HOST_B, api_keys=KEYS_NEW)
        self.assertFalse(bindings.origin_change_blocked("node_a", HOST_B, KEYS_NEW))
        self.assertEqual(bindings.check(fresh), (True, ""))
        entry = bindings.entries["node_a"]
        self.assertEqual(entry["origin"], origin_of(HOST_B))
        # keys 是历史并集：新凭据在 B，旧凭据仍记着它属于 A。
        self.assertEqual(
            entry["keys"], sorted(set(key_digests(KEYS_NEW)) | set(key_digests(KEYS_OLD)))
        )
        self.assertEqual(entry["seen"][key_digests(KEYS_OLD)[0]], origin_of(HOST_A))
        self.assertEqual(entry["seen"][key_digests(KEYS_NEW)[0]], origin_of(HOST_B))
        # 轮换之后，旧 Key 仍然不能在第三个主机出站（这正是 t20 F2a 的反例）。
        elsewhere = _provider(base_url=HOST_C, api_keys=KEYS_OLD)
        self.assertEqual(bindings.check(elsewhere), (False, REASON_ORIGIN_CHANGED))
        # 同源照常：旧 Key 回到它原来的主机仍可用。
        self.assertEqual(bindings.check(_provider(base_url=HOST_A)), (True, ""))

    def test_rotation_through_both_gates_keeps_old_key_pinned(self):
        """两个保存入口（initialize 的 bind + 插件页 remember）都走同一条历史判定。"""
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        bindings.remember("node_a", HOST_B, KEYS_NEW)
        # 保存后：B 上有新凭据可用，旧凭据在 B/ C 都被拒。
        self.assertEqual(bindings.check(_provider(base_url=HOST_B, api_keys=KEYS_NEW)), (True, ""))
        self.assertEqual(
            bindings.check(_provider(base_url=HOST_B, api_keys=KEYS_OLD)),
            (False, REASON_ORIGIN_CHANGED),
        )
        self.assertTrue(bindings.origin_change_blocked("node_a", HOST_C, KEYS_OLD))
        # 轮换后的新凭据已归属 B，同样不能在 C 使用；只有真正没见过的 Key 不被拦。
        self.assertTrue(bindings.origin_change_blocked("node_a", HOST_C, KEYS_NEW))
        self.assertFalse(bindings.origin_change_blocked("node_a", HOST_C, ("sk-unseen",)))

    def test_entry_without_usable_origin_is_not_treated_as_first_use(self):
        """已有节点记录缺 origin：保守阻断该节点、原记录原样保留（t20 F2b）。"""
        path = self.root / BINDING_FILE
        state = self.real_v3_state(_provider("node_b", api_keys=("sk-healthy",)))
        state["nodes"]["node_a"] = {"origin": "", "keys": list(key_digests(KEYS_OLD))}
        before = self.write_state(state)
        bindings = self.bindings()
        self.assertEqual(bindings.broken.get("node_a"), "origin")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        # 健康节点与原生节点不因局部损坏受牵连。
        self.assertEqual(bindings.check(_provider("node_b", api_keys=("sk-healthy",))), (True, ""))
        self.assertEqual(bindings.check(_provider(api_type="astrbot_native")), (True, ""))
        # 重载时不得把这条记录改写成"全新登记"，也不得覆盖文件。
        bindings.bind_configured([_provider(base_url=HOST_B)])
        bindings.remember("node_a", HOST_B, KEYS_OLD)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.bindings().check(_provider()), (False, REASON_UNREADABLE))

    def test_entry_with_broken_keys_shape_is_not_first_use(self):
        path = self.root / BINDING_FILE
        path.write_text(
            json.dumps(
                {
                    "version": BINDING_VERSION,
                    "nodes": {"node_a": {"origin": origin_of(HOST_A), "keys": "not-a-list"}},
                }
            ),
            encoding="utf-8",
        )
        bindings = self.bindings()
        self.assertEqual(bindings.broken.get("node_a"), "keys")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        self.assertIn("node_a", json.loads(path.read_text(encoding="utf-8"))["nodes"])

    def test_same_host_path_change_is_allowed(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        same_host = _provider(base_url="https://host-a.example.invalid/v1beta")
        self.assertEqual(bindings.check(same_host), (True, ""))

    def test_new_key_on_same_host_is_added_without_touching_origin(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        rotated = _provider(base_url=HOST_A, api_keys=("sk-old-1", "sk-rotated"))
        self.assertEqual(bindings.check(rotated), (True, ""))
        self.assertEqual(bindings.entries["node_a"]["origin"], origin_of(HOST_A))
        self.assertTrue(set(key_digests(KEYS_OLD)) <= set(bindings.entries["node_a"]["keys"]))

    def test_native_and_keyless_nodes_are_not_managed(self):
        bindings = self.bindings()
        native = _provider("native-1", base_url="", api_keys=(), api_type="astrbot_native")
        keyless = _provider("node_b", base_url=HOST_B, api_keys=())
        relative = _provider("node_c", base_url="/v1", api_keys=KEYS_OLD)
        for provider in (native, keyless, relative):
            self.assertEqual(bindings.check(provider), (True, ""))
        self.assertEqual(bindings.entries, {})
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_v1_state_file_is_conservative_and_upgraded_in_place(self):
        (self.root / BINDING_FILE).write_text(
            json.dumps({
                "version": 1,
                "nodes": {
                    "node_a": {
                        "origin": origin_of(HOST_A),
                        "key_fingerprint": "0123456789abcdef",
                    },
                },
            }),
            encoding="utf-8",
        )
        bindings = self.bindings()
        self.assertTrue(bindings.entries["node_a"].get("opaque"))
        # 同主机照样可用（并升级为逐把指纹）
        self.assertEqual(bindings.check(_provider()), (True, ""))
        self.assertNotIn("opaque", bindings.entries["node_a"])
        # 换主机时，v1 只知道"曾经用过某串凭据"，保守按旧凭据处理。
        bindings.remember("node_a", HOST_B, KEYS_OLD)
        self.assertEqual(bindings.check(_provider(base_url=HOST_B)), (False, REASON_ORIGIN_CHANGED))

    def test_state_file_holds_no_plaintext_keys_and_is_private(self):
        bindings = self.bindings()
        bindings.check(_provider())
        raw = (self.root / BINDING_FILE).read_text(encoding="utf-8")
        for secret in KEYS_OLD:
            self.assertNotIn(secret, raw)
        mode = (self.root / BINDING_FILE).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_origin_change_blocked_is_a_pure_mirror(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        before = (self.root / BINDING_FILE).read_text(encoding="utf-8")
        self.assertTrue(bindings.origin_change_blocked("node_a", HOST_B, KEYS_OLD))
        self.assertFalse(bindings.origin_change_blocked("node_a", HOST_B, KEYS_NEW))
        self.assertFalse(bindings.origin_change_blocked("node_a", HOST_A, KEYS_OLD))
        self.assertEqual((self.root / BINDING_FILE).read_text(encoding="utf-8"), before)

    def test_unreadable_state_blocks_only_the_managed_node(self):
        """状态读不出来时不能"当作首次见"直接放行——那等于把旧 Key 送去新域。"""
        path = self.root / BINDING_FILE
        path.write_text("{not json", encoding="utf-8")
        bindings = self.bindings()
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        # 无 Key / 原生节点不归本模块管，照常放行（只停受影响的那一个）。
        self.assertEqual(bindings.check(_provider(api_keys=())), (True, ""))
        self.assertEqual(
            bindings.check(_provider(api_type="astrbot_native")), (True, "")
        )
        # 读不出时不得落盘：否则初始化/保存动作本身就成了"重新授权"。
        bindings.bind_configured([_provider(base_url=HOST_B)])
        bindings.remember("node_a", HOST_B, KEYS_OLD)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_deleting_unreadable_state_re_registers_the_node(self):
        """README 的恢复路径：删掉状态文件 ⇒ 按当前配置重新登记一次。"""
        path = self.root / BINDING_FILE
        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(bindings_check(path.parent), (False, REASON_UNREADABLE))
        path.unlink()
        self.assertEqual(bindings_check(path.parent), (True, ""))
        self.assertEqual(self.state()["nodes"]["node_a"]["origin"], origin_of(HOST_A))

    def test_forget_drops_the_binding(self):
        bindings = self.bindings()
        bindings.bind_configured([_provider()])
        bindings.forget("node_a")
        bindings.remember("node_a", HOST_B, KEYS_OLD)  # 删节点后重新建：视为首次
        self.assertEqual(bindings.check(_provider(base_url=HOST_B)), (True, ""))


    def test_module_written_v3_round_trips_without_being_flagged(self):
        """对照：模块自己写出的 v3 重载后健康，不被新规则误判成损坏。"""
        self.real_v3_state(_provider())
        bindings = self.bindings()
        self.assertEqual(bindings.broken, {})
        self.assertEqual(bindings.check(_provider()), (True, ""))
        self.assertEqual(
            self.state()["nodes"]["node_a"]["seen"],
            {digest: origin_of(HOST_A) for digest in key_digests(KEYS_OLD)},
        )

    def test_v3_record_with_damaged_history_type_is_isolated(self):
        """R3 F2b 之一：``seen`` 类型坏 ⇒ 历史不可判定，只隔离该节点（不当首次登记）。"""
        state = self.real_v3_state(_provider(), _provider("node_b", api_keys=("sk-healthy",)))
        broken_raw = {
            "origin": state["nodes"]["node_a"]["origin"],
            "keys": list(state["nodes"]["node_a"]["keys"]),
            "seen": "not-a-mapping",
        }
        state["nodes"]["node_a"] = broken_raw
        before = self.write_state(state)
        bindings = self.bindings()
        self.assertEqual(bindings.broken.get("node_a"), "history")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        # 健康节点与原生照常。
        self.assertEqual(bindings.check(_provider("node_b", api_keys=("sk-healthy",))), (True, ""))
        self.assertEqual(bindings.check(_provider(api_type="astrbot_native")), (True, ""))
        # 首次登记与保存都不许把它当新节点、不许落盘改它。
        bindings.bind_configured([_provider(base_url=HOST_B)])
        bindings.remember("node_a", HOST_B, KEYS_OLD)
        self.assertEqual((self.root / BINDING_FILE).read_text(encoding="utf-8"), before)
        # 健康节点的合法更新会重写文件，但坏条目必须**原对象**保留，供人恢复。
        self.assertEqual(
            self.bindings().check(_provider("node_b", base_url=HOST_B, api_keys=KEYS_NEW)),
            (True, ""),
        )
        self.assertEqual(self.state()["nodes"]["node_a"], broken_raw)

    def test_v3_record_with_unusable_history_value_is_isolated(self):
        """R3 F2b 之二：一条历史归属为空串 ⇒ 同样不可判定，隔离而非补齐。"""
        state = self.real_v3_state(_provider(), _provider("node_b", api_keys=("sk-healthy",)))
        broken_raw = json.loads(json.dumps(state["nodes"]["node_a"]))
        victim = sorted(broken_raw["seen"])[0]
        broken_raw["seen"][victim] = ""
        state["nodes"]["node_a"] = broken_raw
        self.write_state(state)
        bindings = self.bindings()
        self.assertEqual(bindings.broken.get("node_a"), "history")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        self.assertEqual(bindings.check(_provider("node_b", api_keys=("sk-healthy",))), (True, ""))
        self.assertEqual(
            self.bindings().check(_provider("node_b", base_url=HOST_B, api_keys=KEYS_NEW)),
            (True, ""),
        )
        self.assertEqual(self.state()["nodes"]["node_a"], broken_raw)

    def test_v3_record_missing_a_history_entry_is_isolated(self):
        """现行 keys 里有一把在 ``seen`` 中查不到归属 ⇒ 不能用当前域推出来。"""
        state = self.real_v3_state(_provider(), _provider("node_b", api_keys=("sk-healthy",)))
        broken_raw = json.loads(json.dumps(state["nodes"]["node_a"]))
        broken_raw["seen"].pop(sorted(broken_raw["seen"])[0])
        state["nodes"]["node_a"] = broken_raw
        self.write_state(state)
        self.assertEqual(self.bindings().broken.get("node_a"), "history")

    def test_v3_record_without_history_is_not_rebuilt_from_keys(self):
        """v3 里没有 ``seen`` 的记录不能按 v2 语义用当前 origin 补全。"""
        text = json.dumps({
            "version": 3,
            "nodes": {
                "node_a": {
                    "origin": origin_of(HOST_A),
                    "keys": list(key_digests(KEYS_OLD)),
                },
            },
        })
        (self.root / BINDING_FILE).write_text(text, encoding="utf-8")
        bindings = self.bindings()
        self.assertEqual(bindings.broken.get("node_a"), "history")
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNREADABLE))
        # 不补写、不登记。
        self.assertEqual(bindings.entries, {})
        bindings.bind_configured([_provider()])
        self.assertEqual((self.root / BINDING_FILE).read_text(encoding="utf-8"), text)

    def test_v2_state_file_still_loads_conservatively(self):
        """明确识别的旧格式（v2：origin + keys）仍按既有保守规则兼容。"""
        (self.root / BINDING_FILE).write_text(
            json.dumps({
                "version": 2,
                "nodes": {
                    "node_a": {
                        "origin": origin_of(HOST_A),
                        "keys": list(key_digests(KEYS_OLD)),
                    },
                },
            }),
            encoding="utf-8",
        )
        bindings = self.bindings()
        self.assertEqual(bindings.broken, {})
        self.assertEqual(bindings.check(_provider()), (True, ""))
        # 旧格式只知道"这些 Key 属于这个 origin"：换域一律按旧凭据拒。
        self.assertEqual(
            self.bindings().check(_provider(base_url=HOST_B)), (False, REASON_ORIGIN_CHANGED),
        )

    # -- R4-L1：一份多节点 v1 状态，一个节点正常使用并写盘 -----------------
    def test_untouched_v1_siblings_keep_their_origin_after_a_healthy_write(self):
        """R4-L1 回归：一个 v1 节点正常使用并写盘，其他未用的 v1 节点不得变成损坏。

        R4 的症状是持久化把尚未使用的 v1 条目重序列化（丢掉 ``key_fingerprint``、
        留空 ``keys``、无 ``seen``）却又把整文件标成 v3，重载后被严格读取判成
        ``history`` 损坏。这里用历史 writer 的三节点形状先红后绿。
        """
        nodes = {
            "node_a": (HOST_A, ("sk-legacy-a",)),
            "node_b": (HOST_B, ("sk-legacy-b1", "sk-legacy-b2")),
            "node_c": (HOST_C, ("sk-legacy-c",)),
        }
        write_legacy_v1(self.root, nodes)
        used = self.bindings()
        self.assertEqual(
            used.check(_provider("node_a", base_url=HOST_A, api_keys=("sk-legacy-a",))),
            (True, ""),
        )
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        # 未动节点的原始 v1 记录必须逐字段保留（可继续按旧语义识别）。
        for node_id in ("node_b", "node_c"):
            base_url, api_keys = nodes[node_id]
            self.assertEqual(
                state["nodes"][node_id],
                {
                    "origin": origin_of(base_url),
                    "key_fingerprint": legacy_v1_fingerprint(api_keys),
                },
            )
        # 新实例从磁盘加载（不是复用内存）：未动节点在各自原归属仍各能使用。
        for node_id in ("node_b", "node_c"):
            base_url, api_keys = nodes[node_id]
            self.assertEqual(
                CredentialBindings(self.root).check(
                    _provider(node_id, base_url=base_url, api_keys=api_keys)
                ),
                (True, ""),
            )
        # 同一把旧凭据在非原归属仍拒。
        self.assertEqual(
            CredentialBindings(self.root).check(
                _provider("node_b", base_url=HOST_C, api_keys=nodes["node_b"][1])
            ),
            (False, REASON_ORIGIN_CHANGED),
        )
        self.assertEqual(
            CredentialBindings(self.root).check(
                _provider("node_c", base_url=HOST_A, api_keys=nodes["node_c"][1])
            ),
            (False, REASON_ORIGIN_CHANGED),
        )

    def test_sequential_v1_upgrades_do_not_break_the_remaining_siblings(self):
        """先后升级也不破坏其他记录：每写一次盘，剩余 v1 兄弟仍是可识别的旧绑定。"""
        nodes = {
            "node_a": (HOST_A, ("sk-legacy-a",)),
            "node_b": (HOST_B, ("sk-legacy-b",)),
            "node_c": (HOST_C, ("sk-legacy-c",)),
        }
        write_legacy_v1(self.root, nodes)
        order = ("node_c", "node_a", "node_b")
        for index, node_id in enumerate(order):
            base_url, api_keys = nodes[node_id]
            self.assertEqual(
                CredentialBindings(self.root).check(
                    _provider(node_id, base_url=base_url, api_keys=api_keys)
                ),
                (True, ""),
            )
            fresh = CredentialBindings(self.root)
            self.assertEqual(fresh.broken, {})
            for later in order[index + 1:]:
                # 还没用过的兄弟：仍是"可识别的 v1 记录"，不是损坏记录。
                self.assertIn(later, fresh.entries)
                self.assertTrue(fresh.entries[later].get("opaque"))
            # 已升级的节点不允许被同一把 Key 带去别的域。
            elsewhere = HOST_A if base_url != HOST_A else HOST_B
            self.assertEqual(
                CredentialBindings(self.root).check(
                    _provider(node_id, base_url=elsewhere, api_keys=api_keys)
                ),
                (False, REASON_ORIGIN_CHANGED),
            )
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        for node_id, (base_url, api_keys) in nodes.items():
            record = state["nodes"][node_id]
            self.assertEqual(record["origin"], origin_of(base_url))
            self.assertEqual(
                record["seen"],
                {digest: origin_of(base_url) for digest in key_digests(api_keys)},
            )

    def test_untouched_v2_siblings_keep_their_origin_after_a_healthy_write(self):
        """R5-L1 回归：合法 v2 多节点状态，一个节点正常轮换写盘后兄弟节点仍可用。

        失败形态（R5）：写入分支只重写被改动的那条、却把整文件标成 v3；未动的 v2
        条目没有 ``seen``，重载时被严格读取判成 ``history`` 损坏 ⇒ 兄弟节点在各自
        原归属也拿 ``credential_binding_unreadable``。
        """
        nodes = {
            "node_a": (HOST_A, ("sk-v2-a1", "sk-v2-a2")),
            "node_b": (HOST_B, ("sk-v2-b",)),
            "node_c": (HOST_C, ("sk-v2-c",)),
        }
        write_legacy_v2(self.root, nodes)
        before = (self.root / BINDING_FILE).read_text(encoding="utf-8")
        # 无需写盘时：读取 + 同归属使用不改原字节（v2 语义仍被识别）。
        for node_id, (base_url, api_keys) in nodes.items():
            self.assertEqual(
                CredentialBindings(self.root).check(
                    _provider(node_id, base_url=base_url, api_keys=api_keys)
                ),
                (True, ""),
            )
        self.assertEqual((self.root / BINDING_FILE).read_text(encoding="utf-8"), before)
        # A 在原址合法轮换（新增一把新 Key）：这是真正会写盘的一次使用。
        rotated = _provider("node_a", base_url=HOST_A, api_keys=("sk-v2-a1", "sk-v2-a3"))
        self.assertEqual(CredentialBindings(self.root).check(rotated), (True, ""))
        state = self.state()
        self.assertEqual(state["version"], BINDING_VERSION)
        # 未动节点：序列化外形可以变，但在文件里保存的**归属**必须仍是它们自己的主机。
        for node_id in ("node_b", "node_c"):
            base_url, api_keys = nodes[node_id]
            record = state["nodes"][node_id]
            self.assertEqual(record["origin"], origin_of(base_url))
            self.assertEqual(sorted(record["keys"]), sorted(key_digests(api_keys)))
            self.assertEqual(record.get("seen"), {digest: origin_of(base_url) for digest in key_digests(api_keys)})
        # 新实例从磁盘加载（真实重载语义）：B、C 各自在原归属仍各能用。
        for node_id in ("node_b", "node_c"):
            base_url, api_keys = nodes[node_id]
            self.assertEqual(
                CredentialBindings(self.root).check(
                    _provider(node_id, base_url=base_url, api_keys=api_keys)
                ),
                (True, ""),
            )
        # A 轮换后仍在原址可用（新 Key + 旧 Key 都行）。
        self.assertEqual(CredentialBindings(self.root).check(rotated), (True, ""))
        # 旧归属没有被轮换抹掉：B 的旧 Key 到 C、A 的旧 Key 到 B 都必须拒。
        self.assertEqual(
            CredentialBindings(self.root).check(
                _provider("node_b", base_url=HOST_C, api_keys=nodes["node_b"][1])
            ),
            (False, REASON_ORIGIN_CHANGED),
        )
        self.assertEqual(
            CredentialBindings(self.root).check(
                _provider("node_a", base_url=HOST_B, api_keys=("sk-v2-a1",))
            ),
            (False, REASON_ORIGIN_CHANGED),
        )

    def test_v2_siblings_survive_a_second_write_and_reload(self):
        """再写一次、再重载：已升级的兄弟记录不丢已知旧归属。"""
        nodes = {
            "node_a": (HOST_A, ("sk-v2-a",)),
            "node_b": (HOST_B, ("sk-v2-b",)),
            "node_c": (HOST_C, ("sk-v2-c",)),
        }
        write_legacy_v2(self.root, nodes)
        CredentialBindings(self.root).check(
            _provider("node_a", base_url=HOST_A, api_keys=("sk-v2-a", "sk-v2-a2"))
        )
        # 第二次写盘来自另一个兄弟节点。
        CredentialBindings(self.root).check(
            _provider("node_b", base_url=HOST_B, api_keys=("sk-v2-b", "sk-v2-b2"))
        )
        reloaded = CredentialBindings(self.root)
        self.assertEqual(reloaded.broken, {})
        self.assertEqual(
            reloaded.check(_provider("node_c", base_url=HOST_C, api_keys=("sk-v2-c",))),
            (True, ""),
        )
        self.assertEqual(
            reloaded.check(_provider("node_c", base_url=HOST_A, api_keys=("sk-v2-c",))),
            (False, REASON_ORIGIN_CHANGED),
        )

    def test_v1_sibling_survives_registration_of_a_new_node(self):
        """健康新节点登记（另一次写盘）同样不得改写未用的 v1 兄弟。"""
        write_legacy_v1(self.root, {"node_a": (HOST_A, KEYS_OLD)})
        self.bindings().bind_configured(
            [_provider("node_b", base_url=HOST_B, api_keys=("sk-fresh-b",))]
        )
        state = self.state()
        self.assertEqual(
            state["nodes"]["node_a"],
            {
                "origin": origin_of(HOST_A),
                "key_fingerprint": legacy_v1_fingerprint(KEYS_OLD),
            },
        )
        self.assertIn("seen", state["nodes"]["node_b"])
        reloaded = CredentialBindings(self.root)
        self.assertEqual(reloaded.broken, {})
        self.assertEqual(reloaded.check(_provider()), (True, ""))
        self.assertEqual(
            CredentialBindings(self.root).check(_provider(base_url=HOST_B, api_keys=KEYS_OLD)),
            (False, REASON_ORIGIN_CHANGED),
        )



class SchedulerGateTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_rejected_node_is_skipped_with_keyless_reason(self):
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        scheduler = self._scheduler(_runtime([_provider(base_url=HOST_B)]), bindings)
        task = _task()
        allowed = scheduler._credential_scoped(task, [_provider(base_url=HOST_B)])
        self.assertEqual(allowed, [])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_ORIGIN_CHANGED}"])

    async def test_all_nodes_rejected_raises_configuration_error_without_adapter_calls(self):
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        moved = _provider(base_url=HOST_B)
        scheduler = self._scheduler(_runtime([moved]), bindings)
        with self.assertRaises(ConfigurationError):
            await scheduler._generate(_task())
        self.assertEqual(_Adapter.calls, [])

    async def test_probe_invoke_path_is_gated_too(self):
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        moved = _provider(base_url=HOST_B)
        scheduler = self._scheduler(_runtime([moved]), bindings)
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(moved, GenerationRequest("QA synthetic endpoint check"))
        self.assertEqual(caught.exception.code, REASON_ORIGIN_CHANGED)
        self.assertEqual(_Adapter.calls, [])

    async def test_rotated_old_key_cannot_reach_another_origin(self):
        """F2a 端到端：合法轮换之后再出现旧 Key，必须在发请求之前被拒。"""
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        rotated = _provider(base_url=HOST_B, api_keys=KEYS_NEW)
        await self._scheduler(_runtime([rotated]), bindings).invoke(
            rotated, GenerationRequest("画面需求"),
        )
        self.assertEqual(len(_Adapter.calls), 1)
        stale = _provider(base_url=HOST_C, api_keys=KEYS_OLD)
        scheduler = self._scheduler(_runtime([stale]), bindings)
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(stale, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_ORIGIN_CHANGED)
        # 旧凭据一次都没有出站。
        self.assertEqual([call[1] for call in _Adapter.calls], list(KEYS_NEW))

    async def test_broken_entry_blocks_before_any_request(self):
        """F2b 端到端：局部损坏的节点在发请求之前被拦，状态文件不被改写。"""
        path = self.root / BINDING_FILE
        path.write_text(
            json.dumps(
                {"version": 3, "nodes": {"node_a": {"origin": "", "keys": list(key_digests(KEYS_OLD))}}}
            ),
            encoding="utf-8",
        )
        before = path.read_text(encoding="utf-8")
        provider = _provider(base_url=HOST_B)
        scheduler = self._scheduler(_runtime([provider]), bindings=CredentialBindings(self.root))
        task = _task()
        self.assertEqual(scheduler._credential_scoped(task, [provider]), [])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNREADABLE}"])
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_UNREADABLE)
        self.assertEqual(_Adapter.calls, [])
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    async def test_damaged_history_node_gets_no_request_and_healthy_node_still_draws(self):
        """R3 F2b 端到端：历史不可判定的节点发送前被拦（0 次），健康节点照常出图。"""
        healthy = _provider("node_b", api_keys=("sk-healthy",))
        CredentialBindings(self.root).bind_configured([healthy])
        state = json.loads((self.root / BINDING_FILE).read_text(encoding="utf-8"))
        broken_raw = {
            "origin": origin_of(HOST_A),
            "keys": list(key_digests(KEYS_OLD)),
            "seen": ["not", "a", "mapping"],
        }
        state["nodes"]["node_a"] = broken_raw
        path = self.root / BINDING_FILE
        path.write_text(json.dumps(state), encoding="utf-8")
        providers = [_provider(), healthy]
        scheduler = self._scheduler(_runtime(providers), CredentialBindings(self.root))
        task = _task()
        allowed = scheduler._credential_scoped(task, providers)
        self.assertEqual([item.id for item in allowed], ["node_b"])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNREADABLE}"])
        # 运维探针路径同样被拒，且一次都没有出站。
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(providers[0], GenerationRequest("QA synthetic endpoint check"))
        self.assertEqual(caught.exception.code, REASON_UNREADABLE)
        self.assertEqual(_Adapter.calls, [])
        # 健康 HTTP 后备照常可用。
        await scheduler.invoke(healthy, GenerationRequest("画面需求"))
        self.assertEqual([call[0] for call in _Adapter.calls], ["node_b"])
        # 日志/错误串不带凭据。
        for item in task.errors:
            self.assertNotIn("sk-", item)

    async def test_v2_siblings_still_generate_after_a_rotation_write(self):
        """R5-L1 端到端：v2 三节点，A 轮换写盘重载后，B/C 各自在原归属仍能真正出图。

        "可用"必须是本节点真的把请求发出去（``_Adapter.calls`` 记录到该节点），
        不能靠后备节点替它成功。
        """
        nodes = {
            "node_a": (HOST_A, ("sk-v2-a",)),
            "node_b": (HOST_B, ("sk-v2-b",)),
            "node_c": (HOST_C, ("sk-v2-c",)),
        }
        write_legacy_v2(self.root, nodes)
        rotated = _provider("node_a", base_url=HOST_A, api_keys=("sk-v2-a", "sk-v2-a2"))
        await self._scheduler(
            _runtime([rotated]), CredentialBindings(self.root)
        ).invoke(rotated, GenerationRequest("画面需求"))
        self.assertEqual([call[0] for call in _Adapter.calls], ["node_a"])
        # 真实重载：新实例、新调度器，逐个节点单独发请求。
        for node_id in ("node_b", "node_c"):
            base_url, api_keys = nodes[node_id]
            provider = _provider(node_id, base_url=base_url, api_keys=api_keys)
            _Adapter.calls = []
            await self._scheduler(
                _runtime([provider]), CredentialBindings(self.root)
            ).invoke(provider, GenerationRequest("画面需求"))
            self.assertEqual([call[0] for call in _Adapter.calls], [node_id])
        # 旧凭据仍不能在别人的原归属出站。
        old_b = _provider("node_b", base_url=HOST_C, api_keys=("sk-v2-b",))
        _Adapter.calls = []
        with self.assertRaises(ProviderError) as caught:
            await self._scheduler(
                _runtime([old_b]), CredentialBindings(self.root)
            ).invoke(old_b, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_ORIGIN_CHANGED)
        self.assertEqual(_Adapter.calls, [])

    async def test_untouched_node_still_generates(self):
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        scheduler = self._scheduler(_runtime([_provider()]), bindings)
        await scheduler.invoke(_provider(), GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 1)
        self.assertEqual(_Adapter.calls[0][0], "node_a")


if __name__ == "__main__":
    unittest.main()


class _WriteBlocker:
    """包装真实 ``os``，只让 ``os.replace`` 失败：模拟"状态文件写不进去"。

    只替换模块命名空间里的 ``os`` 引用，不动全局 ``os``，也不碰其它模块。
    """

    def __init__(self, real, *, failures: int | None = None):
        self._real = real
        self._failures = failures

    def __getattr__(self, name):
        return getattr(self._real, name)

    def replace(self, *args, **kwargs):
        if self._failures is None or self._failures > 0:
            if self._failures is not None:
                self._failures -= 1
            raise OSError(28, "No space left on device")
        return self._real.replace(*args, **kwargs)


class PersistenceGateTests(unittest.TestCase):
    """v1.4.3 / R6-F1：新归属必须**先落盘**才产生出站许可。

    基线（t9 复核时）：``_flush()`` 吞掉异常且返回 ``None``，``check()`` /
    ``remember()`` / ``bind_configured()`` 都把"写失败"当成功 ⇒ 内存里的新增归属
    可以让当前实例出站，重新加载后的实例也可能被旧文件误判。下列用例锁住修后语义：
    写失败 ⇒ 内存回滚 + ``credential_binding_unpersisted``，当前实例 / 再次检查 /
    新实例都不授权，且不因为随后一次无关保存而"顺手"写进文件。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    # -- 故障注入 -------------------------------------------------------
    def _block_writes(self, *, failures: int | None = None):
        blocker = _WriteBlocker(credential_binding_module.os, failures=failures)
        patcher = mock.patch.object(credential_binding_module, "os", blocker)
        patcher.start()
        self.addCleanup(patcher.stop)
        return blocker

    def _state_text(self) -> str:
        path = self.root / BINDING_FILE
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def _new_instance(self) -> CredentialBindings:
        return CredentialBindings(self.root)

    # -- 第一次使用 -----------------------------------------------------
    def test_first_use_write_failure_blocks_and_rolls_back_memory(self):
        self._block_writes()
        bindings = CredentialBindings(self.root)
        allowed, reason = bindings.check(_provider())
        self.assertFalse(allowed)
        self.assertEqual(reason, REASON_UNPERSISTED)
        self.assertEqual(bindings.entries, {})
        self.assertEqual(bindings._dirty, set())
        self.assertFalse((self.root / BINDING_FILE).exists())
        # 同一条记录再检查一次仍是拒绝（不会因为"刚才登记过"而放行）。
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNPERSISTED))

    def test_first_use_write_failure_blocks_a_fresh_instance_too(self):
        self._block_writes()
        CredentialBindings(self.root).check(_provider())
        self.assertEqual(self._new_instance().check(_provider()), (False, REASON_UNPERSISTED))
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_reason_and_hint_are_stable_and_keyless(self):
        self.assertEqual(REASON_UNPERSISTED, "credential_binding_unpersisted")
        hint = recovery_hint(REASON_UNPERSISTED)
        self.assertIn("node_credentials.json", hint)
        self.assertIn("可写", hint)
        for secret in KEYS_OLD:
            self.assertNotIn(secret, hint)

    # -- 预绑定与保存登记 -----------------------------------------------
    def test_bind_configured_write_failure_registers_nothing(self):
        self._block_writes()
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        self.assertEqual(bindings.entries, {})
        self.assertEqual(bindings._dirty, set())
        self.assertFalse((self.root / BINDING_FILE).exists())
        self.assertEqual(bindings.check(_provider()), (False, REASON_UNPERSISTED))
        self.assertEqual(self._new_instance().check(_provider()), (False, REASON_UNPERSISTED))

    def test_remember_write_failure_does_not_authorize(self):
        self._block_writes()
        bindings = CredentialBindings(self.root)
        bindings.remember("node_a", HOST_A, KEYS_OLD)
        self.assertEqual(bindings.entries, {})
        self.assertEqual(self._new_instance().check(_provider()), (False, REASON_UNPERSISTED))

    # -- 轮换 / 换域 ----------------------------------------------------
    def test_rotation_write_failure_keeps_the_old_trusted_state(self):
        healthy = CredentialBindings(self.root)
        healthy.bind_configured([_provider()])
        before = self._state_text()
        with mock.patch.object(
            credential_binding_module,
            "os",
            _WriteBlocker(credential_binding_module.os),
        ):
            allowed, reason = healthy.check(_provider(base_url=HOST_B, api_keys=KEYS_NEW))
            self.assertFalse(allowed)
            self.assertEqual(reason, REASON_UNPERSISTED)
            # 内存仍是被证明过的那份：主机 A + 旧 Key 的历史。
            entry = healthy.entries["node_a"]
            self.assertEqual(entry["origin"], origin_of(HOST_A))
            self.assertEqual(set(entry["seen"]), set(key_digests(KEYS_OLD)))
            self.assertEqual(self._state_text(), before)
        # 恢复可写后：旧主机照常可用，旧 Key 仍然不能去新域。
        self.assertEqual(healthy.check(_provider()), (True, ""))
        self.assertEqual(
            healthy.check(_provider(base_url=HOST_B, api_keys=KEYS_OLD)),
            (False, REASON_ORIGIN_CHANGED),
        )

    def test_old_key_to_new_domain_still_reports_origin_change_when_writes_fail(self):
        CredentialBindings(self.root).bind_configured([_provider()])
        self._block_writes()
        self.assertEqual(
            self._new_instance().check(_provider(base_url=HOST_B, api_keys=KEYS_OLD)),
            (False, REASON_ORIGIN_CHANGED),
        )

    # -- 不污染健康节点 / 不被无关保存放行 ------------------------------
    def test_healthy_node_keeps_working_while_unrelated_node_cannot_persist(self):
        CredentialBindings(self.root).bind_configured([_provider()])
        self._block_writes()
        bindings = CredentialBindings(self.root)
        # 已证明过、这次没有改动 ⇒ 不需要写盘，照常放行。
        self.assertEqual(bindings.check(_provider()), (True, ""))
        other = _provider("node_b", api_keys=KEYS_NEW)
        self.assertEqual(bindings.check(other), (False, REASON_UNPERSISTED))

    def test_native_and_keyless_nodes_are_never_affected(self):
        self._block_writes()
        bindings = CredentialBindings(self.root)
        self.assertEqual(
            bindings.check(_provider(api_type="astrbot_native", api_keys=())), (True, ""),
        )
        self.assertEqual(bindings.check(_provider(api_keys=())), (True, ""))
        self.assertEqual(bindings.entries, {})

    def test_later_unrelated_save_does_not_persist_the_blocked_attribution(self):
        # 前两次写盘失败：一次给当前实例、一次给新实例（证明不是"本进程记着"就算数），
        # 之后 node_b 的登记能写成功——文件里**必须**只有 node_b，node_a 的那次归属
        # 不能被这次无关保存顺手写盘。
        blocker = self._block_writes(failures=2)
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.check(_provider("node_a")), (False, REASON_UNPERSISTED))
        # 故障仍在窗口内时，换一个实例也一样拒绝（不是"本进程记着"就算数）。
        self.assertEqual(
            self._new_instance().check(_provider("node_a")), (False, REASON_UNPERSISTED),
        )
        bindings.remember("node_b", HOST_A, KEYS_NEW)
        self.assertEqual(blocker._failures, 0)
        on_disk = json.loads(self._state_text())
        self.assertEqual(set(on_disk["nodes"]), {"node_b"})
        fresh = self._new_instance()
        self.assertEqual(fresh.check(_provider("node_b", api_keys=KEYS_NEW)), (True, ""))
        # 写盘恢复之后重来一次才允许登记：这次是**新的**、成功的落盘，不是继承。
        self.assertEqual(fresh.check(_provider("node_a")), (True, ""))
        self.assertEqual(set(json.loads(self._state_text())["nodes"]), {"node_a", "node_b"})

    def test_failed_write_leaves_no_temp_files_and_no_plaintext(self):
        self._block_writes()
        CredentialBindings(self.root).check(_provider())
        self.assertEqual(list(self.root.glob(".node_credentials-*")), [])
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_writable_control_persists_and_allows(self):
        bindings = CredentialBindings(self.root)
        self.assertEqual(bindings.check(_provider()), (True, ""))
        self.assertTrue((self.root / BINDING_FILE).exists())
        self.assertEqual(self._new_instance().check(_provider()), (True, ""))
        text = self._state_text()
        for secret in KEYS_OLD:
            self.assertNotIn(secret, text)


class PersistenceSchedulerGateTests(unittest.IsolatedAsyncioTestCase):
    """端到端：状态写不进去时，真实调度路径在适配器之前就停住。"""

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

    def _block_writes(self, *, failures: int | None = None):
        patcher = mock.patch.object(
            credential_binding_module, "os", _WriteBlocker(credential_binding_module.os, failures=failures),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_generate_skips_node_and_calls_no_adapter(self):
        self._block_writes()
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), CredentialBindings(self.root))
        task = _task()
        with self.assertRaises(ConfigurationError):
            await scheduler._generate(task)
        self.assertEqual(_Adapter.calls, [])
        self.assertEqual(task.errors, [f"credential:node_a:{REASON_UNPERSISTED}"])

    async def test_invoke_blocks_before_the_adapter_is_built(self):
        self._block_writes()
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), CredentialBindings(self.root))
        with self.assertRaises(ProviderError) as caught:
            await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual(caught.exception.code, REASON_UNPERSISTED)
        self.assertEqual(_Adapter.calls, [])

    async def test_writable_control_draws_once(self):
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), CredentialBindings(self.root))
        await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual([call[0] for call in _Adapter.calls], ["node_a"])

    async def test_one_transient_write_failure_then_recovery(self):
        self._block_writes(failures=1)
        provider = _provider()
        scheduler = self._scheduler(_runtime([provider]), CredentialBindings(self.root))
        with self.assertRaises(ProviderError):
            await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual(_Adapter.calls, [])
        # 第二次写盘成功 ⇒ 归属被证明，正常出站；只发一次。
        await scheduler.invoke(provider, GenerationRequest("画面需求"))
        self.assertEqual([call[0] for call in _Adapter.calls], ["node_a"])
