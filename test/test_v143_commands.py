"""v1.4.3：宿主收集到的**每一条**插件指令都要有中文功能说明。

验收口径不是"我们写了一张表"，而是"宿主真正登记了什么"。因此本文件只读宿主
注册表 ``astrbot.core.star.star_handler.star_handlers_registry``：导入插件后，
按宿主自己的拼名规则（``get_complete_command_names``）构造完整指令名，再读
``handler_md.desc`` / ``handler.desc``（面板 ``plugin_service`` 用的正是这两处）。

两条与宿主实现相关的事实（读源码确认，不是猜测）：

* 普通指令的说明挂在 ``CommandFilter.handler_md.desc`` 上；
* **指令组**的 filter 类 ``CommandGroupFilter`` 根本没有 ``handler_md`` 属性，
  面板对指令组走 ``fallback_desc = handler.desc``，所以指令组的说明必须在
  ``handler.desc`` 上（本文件按此断言，避免"写了 desc 但面板仍显示无描述"）。

同时钉住"只加说明、不改行为"：指令名/别名集合、管理员权限、LLM 工具面都不变。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))

# 宿主导入会读 AstrBot 根目录；显式指到临时目录，避免碰真实安装目录。
_TMP = tempfile.mkdtemp(prefix="imago-v143-commands-")
os.environ.setdefault("ASTRBOT_ROOT", _TMP)
os.environ.setdefault("HOME", _TMP)

import imago_fusion.main as plugin_main  # noqa: E402


def _registry_handlers():
    from astrbot.core.star.star_handler import star_handlers_registry

    return list(star_handlers_registry)


def _host_command_rows():
    """按宿主面板的口径收集 ``(完整指令名, 说明, handler 元数据, filter)``。"""
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.filter.command_group import CommandGroupFilter

    rows = {}
    for handler in _registry_handlers():
        for event_filter in handler.event_filters:
            if isinstance(event_filter, CommandFilter):
                names = event_filter.get_complete_command_names()
                desc = str(getattr(event_filter.handler_md, "desc", "") or "")
            elif isinstance(event_filter, CommandGroupFilter):
                names = event_filter.get_complete_command_names()
                # 指令组没有 handler_md：面板取 handler.desc 作为 fallback。
                desc = str(handler.desc or "")
            else:
                continue
            for name in names:
                name = str(name).strip()
                if not name:
                    continue
                rows.setdefault(name, (desc, handler, event_filter))
    return rows


class CommandDescriptionTests(unittest.TestCase):
    """宿主登记的 21 条主指令/指令组都要有非空中文说明。"""

    #: 冻结清单（契约 §11）：1 个根指令组 + 1 个子指令组 + 6 个额度子指令 +
    #: 11 个组内指令 + 2 个中文快捷指令 = 21；兼容别名单独验证。
    EXPECTED = (
        "imago_fusion",
        "imago_fusion quota",
        "imago_fusion quota help",
        "imago_fusion quota show",
        "imago_fusion quota sign",
        "imago_fusion quota add",
        "imago_fusion quota del",
        "imago_fusion quota set",
        "imago_fusion help",
        "imago_fusion status",
        "imago_fusion draw",
        "imago_fusion photo",
        "imago_fusion summary-show",
        "imago_fusion summary-rebuild",
        "imago_fusion summary-set",
        "imago_fusion ref-upload",
        "imago_fusion provider-primary",
        "imago_fusion provider-enable",
        "imago_fusion provider-disable",
        "f画",
        "f拍照",
    )

    @classmethod
    def setUpClass(cls):
        cls.rows = _host_command_rows()

    def test_every_registered_command_has_chinese_description(self):
        """21 条主指令全部登记，且说明非空、是中文、长度足够解释用途。"""
        missing = [name for name in self.EXPECTED if name not in self.rows]
        self.assertEqual(missing, [], f"宿主没有注册这些指令: {missing}")
        for name in self.EXPECTED:
            desc, _handler, _filter = self.rows[name]
            with self.subTest(command=name):
                self.assertTrue(desc.strip(), f"{name} 没有说明（面板会显示“无描述”）")
                self.assertNotIn("无描述", desc)
                self.assertGreaterEqual(len(desc.strip()), 8, f"{name} 说明过短")
                self.assertTrue(
                    any("\u4e00" <= ch <= "\u9fff" for ch in desc),
                    f"{name} 说明不是中文: {desc!r}",
                )

    def test_no_command_is_missing_from_the_frozen_list(self):
        """反向：本插件登记的指令集合恰好是这 21 条主指令（别名单独核对）。"""
        ours = {
            name
            for name in self.rows
            if name in self.EXPECTED or name.startswith("imago_fusion") or name in {"f画", "f拍照"}
        }
        self.assertEqual(ours, set(self.EXPECTED))

    def test_descriptions_are_distinct_and_come_from_the_single_table(self):
        """说明来自同一张表（`core.commands.COMMAND_DESCRIPTIONS`），且互不重复。"""
        from imago_fusion.core.commands import COMMAND_DESCRIPTIONS

        self.assertEqual(set(COMMAND_DESCRIPTIONS), set(self.EXPECTED))
        self.assertEqual(len(set(COMMAND_DESCRIPTIONS.values())), len(COMMAND_DESCRIPTIONS))
        for name, expected in COMMAND_DESCRIPTIONS.items():
            with self.subTest(command=name):
                self.assertEqual(self.rows[name][0], expected)

    def test_command_names_aliases_and_admin_permissions(self):
        """保留原主指令并验证精确兼容别名和新增角色写入权限。"""
        from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter

        admin_only = {
            "imago_fusion quota add",
            "imago_fusion quota del",
            "imago_fusion quota set",
            "imago_fusion ref-upload",
            "imago_fusion provider-enable",
            "imago_fusion provider-disable",
        }
        for name in self.EXPECTED:
            desc, handler, event_filter = self.rows[name]
            del desc
            with self.subTest(command=name):
                aliases = []
                if name.startswith("imago_fusion"):
                    aliases = ["imago" + name[len("imago_fusion"):]]
                elif name == "f拍照":
                    aliases = ["拍照"]
                self.assertEqual(
                    [str(item).strip() for item in event_filter.get_complete_command_names()],
                    [name, *aliases],
                    "主指令原样保留，兼容别名明确登记",
                )
                has_admin = any(
                    isinstance(item, PermissionTypeFilter)
                    and bool(item.permission_type & PermissionType.ADMIN)
                    for item in handler.event_filters
                )
                self.assertEqual(has_admin, name in admin_only, f"{name} 权限口径变了")

    def test_llm_tools_and_handlers_still_registered(self):
        """既有 LLM 工具及处理器继续登记，同时暴露本地角色查询与节点开关。"""
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.filter.command_group import CommandGroupFilter

        command_handlers = {
            handler.handler_name
            for handler in _registry_handlers()
            if any(
                isinstance(item, (CommandFilter, CommandGroupFilter))
                for item in handler.event_filters
            )
        }
        self.assertTrue(
            {
                "imago_fusion_group",
                "quota_group",
                "quota_help",
                "quota_show",
                "quota_sign",
                "quota_add",
                "quota_del",
                "quota_set",
                "help_command",
                "status_command",
                "draw_command",
                "photo_command",
                "draw_shortcut",
                "photo_shortcut",
                "summary_show",
                "summary_rebuild",
                "summary_set",
                "ref_upload",
                "provider_primary",
                "provider_enable",
                "provider_disable",
            }
            <= command_handlers,
            f"处理器缺失: {sorted(command_handlers)}",
        )
        tool_names = {
            getattr(handler.handler, "__name__", "")
            for handler in _registry_handlers()
        }
        self.assertIn("generate_fusion_image", tool_names)
        self.assertIn("generate_fusion_persona_image", tool_names)
        self.assertIn("list_local_persona", tool_names)

    def test_plugin_uses_star_automatic_registration(self):
        import ast
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        self.assertFalse(any(isinstance(n, ast.alias) and n.name == "register" for n in ast.walk(tree)))
        entry = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "ImagoFusion")
        self.assertFalse(entry.decorator_list)
        self.assertTrue(issubclass(plugin_main.ImagoFusion, plugin_main.Star))
        self.assertNotIn("__del__", plugin_main.ImagoFusion.__dict__)
        for method in ("initialize", "terminate"):
            self.assertIn(method, plugin_main.ImagoFusion.__dict__)



def _our_handler_full_names() -> list[str]:
    """只取本插件注册的处理器（按处理器函数所属模块判断，不猜名字前缀）。"""

    return [
        handler.handler_full_name
        for handler in _registry_handlers()
        if str(getattr(getattr(handler, "handler", None), "__module__", "")).startswith(
            "imago_fusion"
        )
    ]


def _flatten_components(components, prefix: str = "") -> list[tuple[str, str]]:
    """把宿主序列化后的组件树摊平成 ``(完整指令名, 说明)``。"""

    rows: list[tuple[str, str]] = []
    for component in components:
        if not isinstance(component, dict) or component.get("type") != "command":
            continue
        name = f"{prefix}{component.get('name', '')}".strip()
        rows.append((name, str(component.get("description") or "")))
        rows.extend(_flatten_components(component.get("subcommands") or [], prefix=f"{name} "))
    return rows


class HostSerializationTests(unittest.IsolatedAsyncioTestCase):
    """复核 ④：走宿主 ``plugin_service`` 的真实收集 + 合并，而不是只看子方法。

    面板最终看到的是 ``get_plugin_handler_components`` 的返回值
    （``_merge_command_components`` 已在内部调用）：重复指令组件会被按名字合并，
    说明只在"目标说明为空/无描述"时才被补上。因此只有断言**序列化后的结果**，
    才能证明 21 条主指令（含 quota）都带着我们写的中文说明出现在面板里。

    这里不复制宿主的构建逻辑：实例用 ``object.__new__`` 拿到方法，唯一手工设置的是
    构造器里那张事件类型翻译表（本用例不依赖具体译文）。
    """

    async def asyncSetUp(self):
        from astrbot.dashboard.services.plugin_service import PluginService

        self.service = object.__new__(PluginService)
        self.service.translated_event_type = {}
        self.components = await self.service.get_plugin_handler_components(
            _our_handler_full_names()
        )
        self.rows = dict(_flatten_components(self.components))

    async def test_serialized_commands_match_canonical_names(self):
        """序列化结果（含子指令组）恰好是 21 条主指令，quota 的 6 条都在。"""

        expected = set(CommandDescriptionTests.EXPECTED)
        self.assertEqual(set(self.rows), expected)
        quota = {name for name in self.rows if name.startswith("imago_fusion quota")}
        self.assertEqual(len(quota), 7)  # quota 组 + help/show/sign/add/del/set

    async def test_every_serialized_description_is_ours_and_chinese(self):
        """合并后的说明不是"无描述"，且逐条等于 ``COMMAND_DESCRIPTIONS``。"""

        from imago_fusion.core.commands import COMMAND_DESCRIPTIONS

        for name, description in self.rows.items():
            with self.subTest(command=name):
                self.assertTrue(description.strip(), f"{name} 序列化后没有说明")
                self.assertNotIn("无描述", description)
                self.assertEqual(description, COMMAND_DESCRIPTIONS[name])
                self.assertTrue(
                    any("\u4e00" <= ch <= "\u9fff" for ch in description),
                    f"{name} 说明不是中文: {description!r}",
                )

    async def test_merge_keeps_a_single_component_per_command(self):
        """合并语义：同一指令只留一个组件，子指令不重复、不丢。"""

        roots = [item for item in self.components if item.get("type") == "command"]
        names = [item.get("name") for item in roots]
        self.assertEqual(len(names), len(set(names)), f"根级指令组件重复: {names}")
        root = next(item for item in roots if item.get("name") == "imago_fusion")
        sub_names = [item.get("name") for item in root.get("subcommands") or []]
        self.assertEqual(len(sub_names), len(set(sub_names)), f"子指令重复: {sub_names}")
        self.assertIn("quota", sub_names)


if __name__ == "__main__":
    unittest.main()
