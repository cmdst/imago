"""指令参数类型兼容层（纯逻辑，不引入顶层 astrbot 依赖破坏单元测试）。

AstrBot 的 CommandFilter 会按空格截断普通 ``str`` 参数，只取第一个词；
把最后一个参数注解为 ``GreedyStr`` 后，CommandFilter 会把剩余所有片段用
空格拼接后整体传入。真实 AstrBot 环境使用官方 ``GreedyStr``；在没有
AstrBot 运行依赖的环境（纯逻辑测试）下回退到行为等价的 ``str`` 子类，
保证模块仍可导入。
"""

from __future__ import annotations

try:
    from astrbot.core.star.filter.command import GreedyStr
except ImportError:  # 无 AstrBot 运行依赖时的安全兼容占位，行为等价于 str
    class GreedyStr(str):
        """AstrBot GreedyStr 的本地兼容占位（仅缺 AstrBot 运行时生效）。"""

# ---------------------------------------------------------------------------
# v1.4.3：插件指令的**中文功能说明**（宿主面板"指令"页直接读 ``handler_md.desc``）
# ---------------------------------------------------------------------------
# 宿主收集指令时只用两种来源：函数 ``__doc__`` 与装饰器的 ``desc=`` 关键字
# （``astrbot.core.star.register.star_handler.get_handler_or_create``）。这里统一
# 用 ``desc=`` 注入，因此**不改任何处理函数体、不改 docstring**（LLM 工具靠 docstring
# 解析参数说明，不能被污染）。空 desc 会在面板显示"无描述"，因此所有正式指令都登记。
#
# 键 = 宿主拼出的完整指令名（指令组用空格分隔，与 ``CommandGroupFilter.
# get_complete_command_names`` 同口径）；值 = 面向用户的一句话中文说明（含用途与
# 关键参数/权限提示，不含内部实现细节）。
COMMAND_DESCRIPTIONS: dict[str, str] = {
    "imago_fusion": "画图助手总入口：查看帮助、查询状态、按文字描述绘图或为当前人设拍照；所有子指令都挂在这个组下。",
    "imago_fusion quota": "查询与管理出图额度：查看剩余次数、每日签到领取，管理员可增减或设置指定用户的额度。",
    "imago_fusion quota help": "查看额度相关指令的完整用法：查询、签到，以及管理员可用的增加、扣除、设置。",
    "imago_fusion quota show": "查看你自己的额度余额与签到状态（无限额度、功能未启用或账号被停用时分别给出对应提示）。",
    "imago_fusion quota sign": "每日签到：按服务器配置的签到策略领取额度（奖励次数由策略决定，不是固定 1 次）。",
    "imago_fusion quota add": "（管理员）为指定用户增加出图额度，可指定增加次数。",
    "imago_fusion quota del": "（管理员）从指定用户扣减出图额度，可指定扣减次数。",
    "imago_fusion quota set": "（管理员）把指定用户的出图额度直接设置为某次数。",
    "imago_fusion help": "查看画图助手的指令说明与配置要点（按主题显示用法示例）。",
    "imago_fusion status": "查看本会话当前正在处理或最近结束的任务进度；没有任务时明确说没有，不提供准确完成时间。",
    "imago_fusion draw": "按你给出的画面描述直接绘图，可带参考图；后面跟的就是完整提示词。",
    "imago_fusion photo": "为当前会话的人设拍一张照（可选指定已经登记的角色）；后面跟的是动作/场景描述。",
    "imago_fusion summary-show": "显示当前人设已保存的视觉摘要（用于保持人物外观一致）。",
    "imago_fusion summary-rebuild": "重新分析当前人设的参考图并重建视觉摘要（会消耗识图调用）。",
    "imago_fusion summary-set": "手动为当前人设指定视觉摘要文本，覆盖自动生成的结果。",
    "imago_fusion ref-upload": "（管理员）上传参考图到指定角色或当前人设的图库，作为后续拍照的外观依据。",
    "imago_fusion provider-primary": "把指定绘图节点设为优先节点（其余节点保留为回退）。",
    "imago_fusion provider-enable": "（管理员）启用已配置节点，保留配置和凭据绑定。",
    "imago_fusion provider-disable": "（管理员）停用节点，保留配置和凭据绑定。",
    "f画": "绘图快捷指令：等价于 /imago_fusion draw，按描述直接出图。",
    "f拍照": "拍照快捷指令：固定为当前人设拍照，整句为画面描述。",
}

#: 指令组与子指令的完整名清单（面板/自检用的稳定顺序）。
COMMAND_NAMES: tuple[str, ...] = tuple(COMMAND_DESCRIPTIONS)
