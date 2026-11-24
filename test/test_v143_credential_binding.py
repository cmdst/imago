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

import json
import pathlib
import tempfile
import unittest

from imago_fusion.core.credential_binding import (
    BINDING_FILE,
    BINDING_VERSION,
    REASON_ORIGIN_CHANGED,
    REASON_UNREADABLE,
    CredentialBindings,
    key_digests,
    origin_of,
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
        healthy = {
            "origin": origin_of(HOST_A),
            "keys": list(key_digests(("sk-healthy",))),
        }
        broken = {"origin": "", "keys": list(key_digests(KEYS_OLD))}
        path.write_text(
            json.dumps({"version": BINDING_VERSION, "nodes": {"node_a": broken, "node_b": healthy}}),
            encoding="utf-8",
        )
        before = path.read_text(encoding="utf-8")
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

    async def test_untouched_node_still_generates(self):
        bindings = CredentialBindings(self.root)
        bindings.bind_configured([_provider()])
        scheduler = self._scheduler(_runtime([_provider()]), bindings)
        await scheduler.invoke(_provider(), GenerationRequest("画面需求"))
        self.assertEqual(len(_Adapter.calls), 1)
        self.assertEqual(_Adapter.calls[0][0], "node_a")


if __name__ == "__main__":
    unittest.main()
