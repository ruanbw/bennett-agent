from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import jinja2

PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent / "prompts"

#: 只把这些后缀当模板。「提示词目录里放一篇 README」不应该被当成模板去编译。
TEMPLATE_SUFFIXES = (".jinja", ".jinja2", ".j2", ".txt")


class PromptTemplateError(ValueError):
    """模板本身有问题（语法错误、找不到、渲染成空）。

    单独一个类型：启动自检要能把它与「数据库连不上」之类的启动故障区分开。
    """


class PromptManager:
    """提示词管理器：基于 Jinja2 加载、缓存与渲染本地模版。"""

    def __init__(self, template_dir: Path | str = PROMPTS_DIR):
        self.template_dir = Path(template_dir)
        self.env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(str(self.template_dir)),
            # 提示词是纯文本：开启自动转义会把引号、尖括号改写成 HTML 实体，污染提示词。
            autoescape=False,
            #: 漏传变量时报错而不是渲染成空串：静默空串会让系统提示词悄悄少掉一整段；
            #: 显式写了 `| default(...)` 的变量不受影响。
            undefined=jinja2.StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
            # 关掉自动重载（Jinja 默认每次 render 都 stat 源文件）：渲染结果一旦装配就被冻进
            # `agent_factory` 的 `lru_cache`，而 `token_budget` 每请求**重新**渲染。两种语义
            # 混用会给出互相矛盾的信号——改了 `.jinja` 后线上模型仍用旧提示词，预算却按新的算。
            # 关掉它 = 「改提示词 = 重启/重新部署」：两条路径都只看到进程启动时加载的那一份。
            auto_reload=False,
        )
        #: 模板指纹缓存：`path` → `(mtime_ns, size, digest)`。
        #: 装配缓存键每轮都问一次指纹，而 `auto_reload=False` 已经定了「内容在进程内不变」；
        #: 不缓存就是每轮对话在事件循环上同步读一次文件并算一遍 sha256。
        #: 用 mtime + size 做失效：模板改了（哪怕重启前的同一进程）指纹跟着变，不会拿旧值当新值。
        self._digest_cache: dict[str, tuple[int, int, str]] = {}

    def render(self, template_name: str, **kwargs: Any) -> str:
        """渲染指定模板，例如 'system_prompt.jinja'；结果为空时抛 `PromptTemplateError`。

        空系统提示词不会报错，只会让模型行为莫名其妙地变，而日志里没有痕迹。
        """
        template = self.env.get_template(template_name)
        rendered = template.render(**kwargs).strip()
        if not rendered:
            raise PromptTemplateError(
                f"提示词模板 {template_name} 渲染结果为空：检查是否把内容写进了 Jinja 注释，"
                "或所有内容都被条件分支挡掉了。"
            )
        return rendered

    def template_names(self) -> list[str]:
        """目录下的模板名（相对路径、按字典序）。"""
        names = [name for name in self.env.list_templates() if Path(name).suffix.lower() in TEMPLATE_SUFFIXES]
        return sorted(names)

    def validate_templates(self) -> list[str]:
        """编译全部模板并返回模板名，语法错误则抛 `PromptTemplateError`（启动自检调用它，见 `app/server.py`）。"""
        names = self.template_names()
        errors: list[str] = []
        for name in names:
            try:
                self.env.get_template(name)
            except jinja2.TemplateError as exc:
                errors.append(f"{name}: {exc}")
        if errors:
            raise PromptTemplateError("提示词模板编译失败：\n  " + "\n  ".join(errors))
        return names

    def digest(self, template_name: str) -> str:
        """模板内容的短指纹（12 位十六进制），排查「同样的提示词行为变了」时先说清用的是哪一版。

        取源码而不是渲染结果：渲染结果里有环境名、工具清单，指纹会随配置失真。
        按 `(mtime, size)` 缓存：`mtime` 精度粗到秒的文件系统上，同一秒内改成等长的内容是唯一
        会漏掉的情形；本仓库的部署路径是「改模板 = 重新部署」，那之前进程已重启。
        """
        path = self.template_dir / template_name
        stat = path.stat()
        cached = self._digest_cache.get(template_name)
        if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]
        source = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]
        self._digest_cache[template_name] = (stat.st_mtime_ns, stat.st_size, digest)
        return digest


# 单例全局管理器
prompt_manager = PromptManager()
